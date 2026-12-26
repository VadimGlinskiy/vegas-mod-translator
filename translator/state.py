"""Transactional SQLite project state for agent and local translation queues (P1.12, A1-A2)."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any

STATE_SCHEMA_VERSION = 2


def _now_utc() -> str:
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


class TaskConflictError(RuntimeError):
    """Raised when another active worker already holds one or more requested indices (W01)."""


class LeaseConflictError(RuntimeError):
    """Raised when a late/stale worker attempts to submit after lease expiry or owner change (W02)."""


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
                        dispatch_id TEXT,
                        worker_id TEXT,
                        lease_until REAL,
                        created_at TEXT NOT NULL,
                        closed_at TEXT
                    );
                    CREATE TABLE IF NOT EXISTS book_parts (
                        idx INTEGER NOT NULL,
                        part_idx INTEGER NOT NULL,
                        orig_sha256 TEXT NOT NULL,
                        total_parts INTEGER NOT NULL,
                        masked TEXT NOT NULL,
                        sep TEXT NOT NULL,
                        open_tags_json TEXT NOT NULL,
                        part_markers_json TEXT NOT NULL,
                        all_markers_json TEXT NOT NULL,
                        boundary_note TEXT,
                        book_meta_json TEXT NOT NULL,
                        status TEXT NOT NULL,
                        translation TEXT,
                        updated_at TEXT NOT NULL,
                        PRIMARY KEY (idx, part_idx)
                    );
                    '''
                )
                # Backward-compatible migration: add dispatch_id, worker_id, lease_until to pre-existing tasks table
                cols = {row['name'] for row in conn.execute('PRAGMA table_info(tasks)').fetchall()}
                if 'dispatch_id' not in cols:
                    conn.execute('ALTER TABLE tasks ADD COLUMN dispatch_id TEXT')
                if 'worker_id' not in cols:
                    conn.execute('ALTER TABLE tasks ADD COLUMN worker_id TEXT')
                if 'lease_until' not in cols:
                    conn.execute('ALTER TABLE tasks ADD COLUMN lease_until REAL')

                existing_source = conn.execute(
                    "SELECT value FROM meta WHERE key = 'source_xml_sha256'"
                ).fetchone()
                if existing_source is not None and existing_source['value'] != source_xml_sha256:
                    raise ValueError(
                        f'State DB belongs to a different source XML ({existing_source["value"]} != {source_xml_sha256})'
                    )
                existing_proj = conn.execute(
                    "SELECT value FROM meta WHERE key = 'project_id'"
                ).fetchone()
                project_id = (
                    existing_proj['value']
                    if existing_proj is not None
                    else f'{source_xml_sha256[:12]}_{uuid.uuid4().hex[:8]}'
                )
                conn.executemany(
                    'INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)',
                    [
                        ('schema_version', str(STATE_SCHEMA_VERSION)),
                        ('source_xml_sha256', source_xml_sha256),
                        ('project_id', project_id),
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

    def expire_stale_leases(self, now_ts: float | None = None) -> int:
        if not self.db_path.is_file():
            return 0
        now = time.time() if now_ts is None else float(now_ts)
        conn = self._connect()
        try:
            with conn:
                cur = conn.execute(
                    "UPDATE tasks SET status = 'expired', closed_at = ? "
                    "WHERE status = 'open' AND lease_until IS NOT NULL AND lease_until < ?",
                    (_now_utc(), now),
                )
                return cur.rowcount
        finally:
            conn.close()

    def get_open_task(self, worker_id: str | None = None) -> dict[str, Any] | None:
        if not self.db_path.is_file():
            return None
        self.expire_stale_leases()
        conn = self._connect()
        try:
            if worker_id is None or worker_id == 'default':
                row = conn.execute(
                    "SELECT * FROM tasks WHERE status = 'open' AND (worker_id IS NULL OR worker_id = 'default') "
                    "ORDER BY created_at ASC LIMIT 1"
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM tasks WHERE status = 'open' AND worker_id = ? "
                    "ORDER BY created_at ASC LIMIT 1",
                    (worker_id,),
                ).fetchone()
            return dict(row) if row is not None else None
        finally:
            conn.close()

    def get_locked_indices(self, exclude_worker: str | None = None) -> set[int]:
        if not self.db_path.is_file():
            return set()
        self.expire_stale_leases()
        conn = self._connect()
        try:
            if exclude_worker is None:
                rows = conn.execute("SELECT key_map_json FROM tasks WHERE status = 'open'").fetchall()
            else:
                rows = conn.execute(
                    "SELECT key_map_json FROM tasks WHERE status = 'open' AND COALESCE(worker_id, 'default') != ?",
                    (exclude_worker,),
                ).fetchall()
            locked: set[int] = set()
            for row in rows:
                try:
                    km = json.loads(row['key_map_json'])
                    if isinstance(km, dict):
                        for meta in km.values():
                            if isinstance(meta, dict) and str(meta.get('idx', '')).isdecimal():
                                locked.add(int(meta['idx']))
                except (json.JSONDecodeError, ValueError):
                    continue
            return locked
        finally:
            conn.close()

    def get_active_worker_tasks(self) -> list[dict[str, Any]]:
        if not self.db_path.is_file():
            return []
        self.expire_stale_leases()
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT task_id, worker_id, chunk, kind, lease_until FROM tasks WHERE status = 'open' ORDER BY created_at ASC"
            ).fetchall()
            return [dict(r) for r in rows]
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
        dispatch_id: str | None = None,
        worker_id: str = 'default',
        lease_seconds: int = 1800,
    ) -> None:
        conn = self._connect()
        now_ts = time.time()
        lease_until = now_ts + max(1, int(lease_seconds)) if lease_seconds > 0 else None
        requested_indices = {int(v['idx']) for v in key_map.values() if isinstance(v, dict) and 'idx' in v}
        try:
            conn.execute('BEGIN IMMEDIATE')
            # W01: expire stale leases and re-check overlap atomically before inserting
            conn.execute(
                "UPDATE tasks SET status = 'expired', closed_at = ? "
                "WHERE status = 'open' AND lease_until IS NOT NULL AND lease_until < ?",
                (_now_utc(), now_ts),
            )
            open_rows = conn.execute(
                "SELECT task_id, worker_id, key_map_json FROM tasks "
                "WHERE status = 'open' AND COALESCE(worker_id, 'default') != ?",
                (worker_id,),
            ).fetchall()
            for row in open_rows:
                try:
                    km = json.loads(row['key_map_json'])
                except (TypeError, ValueError):
                    continue
                if isinstance(km, dict):
                    taken = {int(v['idx']) for v in km.values() if isinstance(v, dict) and 'idx' in v}
                    overlap = requested_indices & taken
                    if overlap:
                        raise TaskConflictError(
                            f'Indices {sorted(overlap)[:5]} already leased by worker {row["worker_id"]!r} (task {row["task_id"]})'
                        )
            conn.execute(
                '''
                INSERT INTO tasks (
                    task_id, kind, chunk, output_rel, status, task_file,
                    source_xml_sha256, key_map_json, response_sha256, dispatch_id,
                    worker_id, lease_until, created_at, closed_at
                ) VALUES (?, ?, ?, ?, 'open', ?, ?, ?, NULL, ?, ?, ?, ?, NULL)
                ''',
                (
                    task_id,
                    kind,
                    chunk,
                    output_rel,
                    task_file,
                    source_xml_sha256,
                    json.dumps(key_map, ensure_ascii=False, sort_keys=True),
                    dispatch_id,
                    worker_id,
                    lease_until,
                    _now_utc(),
                ),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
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
        expected_worker_id: str | None = None,
        expected_dispatch_id: str | None = None,
        book_part_accepts: list[dict[str, Any]] | None = None,
        clear_book_indices: list[int] | None = None,
    ) -> str:
        now = _now_utc()
        now_ts = time.time()
        conn = self._connect()
        try:
            conn.execute('BEGIN IMMEDIATE')
            task_row = conn.execute(
                'SELECT status, response_sha256, worker_id, dispatch_id, lease_until FROM tasks WHERE task_id = ?',
                (task_id,),
            ).fetchone()
            if task_row is None:
                # Synthetic callers (local/cloud pipeline, legacy migration) do not pass worker/dispatch guards.
                if expected_worker_id is not None or expected_dispatch_id is not None:
                    raise LeaseConflictError(f'Unknown task_id {task_id!r}')
            else:
                t_status = str(task_row['status'] or '')
                if t_status == 'closed':
                    if task_row['response_sha256'] == response_sha256:
                        conn.rollback()
                        return 'replay_closed'
                    raise LeaseConflictError(f'Task {task_id!r} is already closed with a different response')
                if t_status == 'expired':
                    raise LeaseConflictError(f'Lease expired for task {task_id!r}')
                if task_row['lease_until'] is not None and float(task_row['lease_until']) < now_ts:
                    conn.execute(
                        "UPDATE tasks SET status = 'expired', closed_at = ? WHERE task_id = ? AND status = 'open'",
                        (now, task_id),
                    )
                    conn.commit()
                    raise LeaseConflictError(f'Lease expired for task {task_id!r}')
                if expected_worker_id is not None and (task_row['worker_id'] or 'default') != expected_worker_id:
                    raise LeaseConflictError(
                        f'Owner mismatch for task {task_id!r}: expected {task_row["worker_id"]!r}, got {expected_worker_id!r}'
                    )
                if expected_dispatch_id is not None and task_row['dispatch_id'] is not None and task_row['dispatch_id'] != expected_dispatch_id:
                    raise LeaseConflictError(
                        f'Dispatch mismatch for task {task_id!r}: expected {task_row["dispatch_id"]!r}, got {expected_dispatch_id!r}'
                    )

            # B01: Accept book parts in the SAME transaction as final record & task closure
            for bp in book_part_accepts or []:
                b_idx = int(bp['idx'])
                p_idx = int(bp['part_idx'])
                tr = str(bp['translation'])
                prev = conn.execute(
                    'SELECT status, translation FROM book_parts WHERE idx = ? AND part_idx = ?',
                    (b_idx, p_idx),
                ).fetchone()
                changed_earlier = (
                    prev is not None
                    and prev['status'] == 'accepted'
                    and prev['translation'] is not None
                    and prev['translation'] != tr
                )
                conn.execute(
                    "UPDATE book_parts SET status = 'accepted', translation = ?, updated_at = ? WHERE idx = ? AND part_idx = ?",
                    (tr, now, b_idx, p_idx),
                )
                if changed_earlier:
                    conn.execute(
                        "UPDATE book_parts SET status = 'stale', updated_at = ? WHERE idx = ? AND part_idx > ? AND status = 'accepted'",
                        (now, b_idx, p_idx),
                    )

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

            # B01: Clear book parts ONLY inside this same transaction AFTER validated record insert
            for b_idx in clear_book_indices or []:
                conn.execute('DELETE FROM book_parts WHERE idx = ?', (int(b_idx),))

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
            conn.commit()
            return 'closed' if close_task else 'partial'
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def count_tasks(self) -> dict[str, int]:
        if not self.db_path.is_file():
            return {'open': 0, 'partial': 0, 'closed': 0, 'expired': 0}
        conn = self._connect()
        try:
            rows = conn.execute('SELECT status, COUNT(*) AS cnt FROM tasks GROUP BY status').fetchall()
            counts = {'open': 0, 'partial': 0, 'closed': 0, 'expired': 0}
            for row in rows:
                counts[str(row['status'])] = int(row['cnt'])
            return counts
        finally:
            conn.close()

    def get_book_parts(self, idx: int, orig_sha256: str) -> list[dict[str, Any]]:
        if not self.db_path.is_file():
            return []
        conn = self._connect()
        try:
            rows = conn.execute(
                'SELECT * FROM book_parts WHERE idx = ? AND orig_sha256 = ? ORDER BY part_idx ASC',
                (idx, orig_sha256),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for row in rows:
                item = dict(row)
                item['open_tags'] = json.loads(item['open_tags_json'])
                item['part_markers'] = json.loads(item['part_markers_json'])
                item['all_markers'] = json.loads(item['all_markers_json'])
                item['book_meta'] = json.loads(item['book_meta_json'])
                out.append(item)
            return out
        finally:
            conn.close()

    def save_book_parts(
        self,
        *,
        idx: int,
        orig_sha256: str,
        all_markers: list[dict[str, str]],
        book_meta: dict[str, Any],
        parts: list[dict[str, Any]],
    ) -> None:
        now = _now_utc()
        conn = self._connect()
        all_m_json = json.dumps(all_markers, ensure_ascii=False)
        meta_json = json.dumps(book_meta, ensure_ascii=False)
        try:
            with conn:
                conn.execute('DELETE FROM book_parts WHERE idx = ?', (idx,))
                for p in parts:
                    conn.execute(
                        '''
                        INSERT INTO book_parts (
                            idx, part_idx, orig_sha256, total_parts, masked, sep,
                            open_tags_json, part_markers_json, all_markers_json,
                            boundary_note, book_meta_json, status, translation, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', NULL, ?)
                        ''',
                        (
                            idx,
                            int(p['part_idx']),
                            orig_sha256,
                            int(p['total_parts']),
                            p['masked'],
                            p['sep'],
                            json.dumps(p.get('open_tags', []), ensure_ascii=False),
                            json.dumps(p.get('part_markers', []), ensure_ascii=False),
                            all_m_json,
                            p.get('boundary_note'),
                            meta_json,
                            now,
                        ),
                    )
        finally:
            conn.close()

    def accept_book_part(self, *, idx: int, part_idx: int, translation: str) -> dict[str, Any]:
        """Accept a translated book part; if an earlier accepted part changed, mark later parts stale."""
        now = _now_utc()
        conn = self._connect()
        try:
            with conn:
                prev = conn.execute(
                    'SELECT status, translation FROM book_parts WHERE idx = ? AND part_idx = ?',
                    (idx, part_idx),
                ).fetchone()
                changed_earlier = (
                    prev is not None
                    and prev['status'] == 'accepted'
                    and prev['translation'] is not None
                    and prev['translation'] != translation
                )
                conn.execute(
                    "UPDATE book_parts SET status = 'accepted', translation = ?, updated_at = ? WHERE idx = ? AND part_idx = ?",
                    (translation, now, idx, part_idx),
                )
                stale_marked = 0
                if changed_earlier:
                    cur = conn.execute(
                        "UPDATE book_parts SET status = 'stale', updated_at = ? WHERE idx = ? AND part_idx > ? AND status = 'accepted'",
                        (now, idx, part_idx),
                    )
                    stale_marked = cur.rowcount
                rows = conn.execute(
                    'SELECT part_idx, status, translation, sep FROM book_parts WHERE idx = ? ORDER BY part_idx ASC',
                    (idx,),
                ).fetchall()
                total = len(rows)
                done = sum(1 for r in rows if r['status'] == 'accepted' and r['translation'] is not None)
                return {
                    'done': done,
                    'total': total,
                    'all_accepted': total > 0 and done == total,
                    'stale_marked': stale_marked,
                }
        finally:
            conn.close()

    def clear_book_parts(self, idx: int) -> None:
        if not self.db_path.is_file():
            return
        conn = self._connect()
        try:
            with conn:
                conn.execute('DELETE FROM book_parts WHERE idx = ?', (idx,))
        finally:
            conn.close()

    def mark_record_review(
        self,
        *,
        idx: int,
        chunk: str,
        output_rel: str,
        orig_sha256: str,
        reason: str,
    ) -> None:
        now = _now_utc()
        conn = self._connect()
        try:
            with conn:
                conn.execute(
                    '''
                    INSERT INTO records (
                        idx, chunk, output_rel, status, translation, orig_sha256,
                        attempts, last_error, warnings_json, updated_at
                    ) VALUES (?, ?, ?, 'review', '', ?, 1, ?, '[]', ?)
                    ON CONFLICT(idx) DO UPDATE SET
                        status = CASE WHEN records.status = 'validated' THEN 'validated' ELSE 'review' END,
                        last_error = CASE WHEN records.status = 'validated' THEN records.last_error ELSE excluded.last_error END,
                        updated_at = excluded.updated_at
                    ''',
                    (idx, chunk, output_rel, orig_sha256, reason, now),
                )
        finally:
            conn.close()

    def get_review_records(self) -> dict[int, dict[str, Any]]:
        if not self.db_path.is_file():
            return {}
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT idx, chunk, output_rel, last_error, updated_at FROM records WHERE status = 'review'"
            ).fetchall()
            return {int(row['idx']): dict(row) for row in rows}
        finally:
            conn.close()
