"""Transactional SQLite project state for agent and local translation queues (P1.12, A1-A2)."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from pathlib import Path
from typing import Any

STATE_SCHEMA_VERSION = 1


def _now_utc() -> str:
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


class ProjectState:
    """SQLite-backed state store under `<work>/state/project.sqlite`."""

    def __init__(self, work_dir: Path):
        self.work_dir = work_dir.resolve()
        self.state_dir = self.work_dir / 'state'
        self.tasks_dir = self.state_dir / 'tasks'
        self.db_path = self.state_dir / 'project.sqlite'

    def _connect(self) -> sqlite3.Connection:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('PRAGMA foreign_keys=ON')
        return conn

    def init_schema(self, *, source_xml_sha256: str, mod_xml: str, total_esps: int) -> None:
        conn = self._connect()
        try:
            with conn:
                conn.executescript(
                    '''
                    CREATE TABLE IF NOT EXISTS meta (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS records (
                        idx INTEGER PRIMARY KEY,
                        chunk TEXT NOT NULL,
                        output_rel TEXT NOT NULL,
                        status TEXT NOT NULL,
                        translation TEXT,
                        orig_sha256 TEXT NOT NULL,
                        attempts INTEGER NOT NULL DEFAULT 0,
                        last_error TEXT,
                        warnings_json TEXT,
                        updated_at TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS tasks (
                        task_id TEXT PRIMARY KEY,
                        kind TEXT NOT NULL,
                        chunk TEXT NOT NULL,
                        output_rel TEXT NOT NULL,
                        status TEXT NOT NULL,
                        task_file TEXT NOT NULL,
                        source_xml_sha256 TEXT NOT NULL,
                        key_map_json TEXT NOT NULL,
                        response_sha256 TEXT,
                        created_at TEXT NOT NULL,
                        closed_at TEXT
                    );
                    '''
                )
                existing_source = conn.execute(
                    "SELECT value FROM meta WHERE key = 'source_xml_sha256'"
                ).fetchone()
                if existing_source is not None and existing_source['value'] != source_xml_sha256:
                    raise ValueError(
                        f'State DB belongs to a different source XML ({existing_source["value"]} != {source_xml_sha256})'
                    )
                conn.executemany(
                    'INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)',
                    [
                        ('schema_version', str(STATE_SCHEMA_VERSION)),
                        ('source_xml_sha256', source_xml_sha256),
                        ('mod_xml', mod_xml),
                        ('total_esps', str(total_esps)),
                    ],
                )
        finally:
            conn.close()

    def get_meta(self) -> dict[str, str]:
        if not self.db_path.is_file():
            return {}
        conn = self._connect()
        try:
            rows = conn.execute('SELECT key, value FROM meta').fetchall()
            return {row['key']: row['value'] for row in rows}
        finally:
            conn.close()

    def get_open_task(self) -> dict[str, Any] | None:
        if not self.db_path.is_file():
            return None
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM tasks WHERE status = 'open' ORDER BY created_at ASC LIMIT 1"
            ).fetchone()
            return dict(row) if row is not None else None
        finally:
            conn.close()

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        if not self.db_path.is_file():
            return None
        conn = self._connect()
        try:
            row = conn.execute('SELECT * FROM tasks WHERE task_id = ?', (task_id,)).fetchone()
            return dict(row) if row is not None else None
        finally:
            conn.close()

    def create_task(
        self,
        *,
        task_id: str,
        kind: str,
        chunk: str,
        output_rel: str,
        task_file: str,
        source_xml_sha256: str,
        key_map: dict[str, dict[str, Any]],
    ) -> None:
        conn = self._connect()
        try:
            with conn:
                conn.execute(
                    '''
                    INSERT INTO tasks (
                        task_id, kind, chunk, output_rel, status, task_file,
                        source_xml_sha256, key_map_json, response_sha256, created_at, closed_at
                    ) VALUES (?, ?, ?, ?, 'open', ?, ?, ?, NULL, ?, NULL)
                    ''',
                    (
                        task_id,
                        kind,
                        chunk,
                        output_rel,
                        task_file,
                        source_xml_sha256,
                        json.dumps(key_map, ensure_ascii=False, sort_keys=True),
                        _now_utc(),
                    ),
                )
        finally:
            conn.close()

    def get_validated_records(self, output_rel: str | None = None) -> dict[int, str]:
        if not self.db_path.is_file():
            return {}
        conn = self._connect()
        try:
            if output_rel is None:
                rows = conn.execute(
                    "SELECT idx, translation FROM records WHERE status = 'validated'"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT idx, translation FROM records WHERE status = 'validated' AND output_rel = ?",
                    (output_rel,),
                ).fetchall()
            return {int(row['idx']): str(row['translation']) for row in rows if row['translation'] is not None}
        finally:
            conn.close()

    def get_retry_feedback(self, indices: list[int]) -> dict[int, dict[str, Any]]:
        if not self.db_path.is_file() or not indices:
            return {}
        conn = self._connect()
        try:
            placeholders = ','.join('?' for _ in indices)
            rows = conn.execute(
                f"SELECT idx, translation, attempts, last_error FROM records WHERE idx IN ({placeholders}) AND status = 'retry'",
                indices,
            ).fetchall()
            return {
                int(row['idx']): {
                    'previous_translation': row['translation'] or '',
                    'attempts': int(row['attempts']),
                    'error': row['last_error'] or '',
                }
                for row in rows
            }
        finally:
            conn.close()

    def record_task_submission(
        self,
        *,
        task_id: str,
        accepted: dict[int, dict[str, Any]],
        rejected: dict[int, dict[str, Any]],
        close_task: bool,
        response_sha256: str,
    ) -> None:
        now = _now_utc()
        conn = self._connect()
        try:
            with conn:
                for idx, item in accepted.items():
                    conn.execute(
                        '''
                        INSERT INTO records (
                            idx, chunk, output_rel, status, translation, orig_sha256,
                            attempts, last_error, warnings_json, updated_at
                        ) VALUES (?, ?, ?, 'validated', ?, ?, 1, NULL, ?, ?)
                        ON CONFLICT(idx) DO UPDATE SET
                            status = 'validated',
                            translation = CASE WHEN records.status = 'validated' THEN records.translation ELSE excluded.translation END,
                            orig_sha256 = CASE WHEN records.status = 'validated' THEN records.orig_sha256 ELSE excluded.orig_sha256 END,
                            attempts = records.attempts + 1,
                            last_error = NULL,
                            warnings_json = CASE WHEN records.status = 'validated' THEN records.warnings_json ELSE excluded.warnings_json END,
                            updated_at = excluded.updated_at
                        ''',
                        (
                            idx,
                            item['chunk'],
                            item['output_rel'],
                            item['translation'],
                            item['orig_sha256'],
                            json.dumps(item.get('warnings', []), ensure_ascii=False),
                            now,
                        ),
                    )
                for idx, item in rejected.items():
                    conn.execute(
                        '''
                        INSERT INTO records (
                            idx, chunk, output_rel, status, translation, orig_sha256,
                            attempts, last_error, warnings_json, updated_at
                        ) VALUES (?, ?, ?, 'retry', ?, ?, 1, ?, '[]', ?)
                        ON CONFLICT(idx) DO UPDATE SET
                            status = CASE WHEN records.status = 'validated' THEN 'validated' ELSE 'retry' END,
                            translation = CASE WHEN records.status = 'validated' THEN records.translation ELSE excluded.translation END,
                            attempts = records.attempts + 1,
                            last_error = CASE WHEN records.status = 'validated' THEN records.last_error ELSE excluded.last_error END,
                            updated_at = excluded.updated_at
                        ''',
                        (
                            idx,
                            item['chunk'],
                            item['output_rel'],
                            item.get('translation', ''),
                            item['orig_sha256'],
                            item['error'],
                            now,
                        ),
                    )
                if close_task:
                    conn.execute(
                        "UPDATE tasks SET status = 'closed', response_sha256 = ?, closed_at = ? WHERE task_id = ?",
                        (response_sha256, now, task_id),
                    )
                else:
                    conn.execute(
                        "UPDATE tasks SET status = 'partial', response_sha256 = ?, closed_at = ? WHERE task_id = ?",
                        (response_sha256, now, task_id),
                    )
        finally:
            conn.close()

    def count_tasks(self) -> dict[str, int]:
        if not self.db_path.is_file():
            return {'open': 0, 'partial': 0, 'closed': 0}
        conn = self._connect()
        try:
            rows = conn.execute('SELECT status, COUNT(*) AS cnt FROM tasks GROUP BY status').fetchall()
            counts = {'open': 0, 'partial': 0, 'closed': 0}
            for row in rows:
                counts[str(row['status'])] = int(row['cnt'])
            return counts
        finally:
            conn.close()
