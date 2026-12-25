"""Local OpenAI-compatible translation pipeline, E4 mode selection, plot notes, and review import/export."""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import os
import re
import time
import xml.etree.ElementTree as ET
from decimal import Decimal
from pathlib import Path
from typing import Any

from translator import agent_queue
from translator.cost import (
    BudgetExceededError,
    BudgetLedger,
    calculate_call_cost,
    resolve_effective_budget,
    upper_bound_call_cost,
    validate_config_schema,
)
from translator.providers import (
    OpenAICompatClient,
    ProviderAuthOrModelError,
    ProviderConfigError,
    ProviderUnavailableError,
)
from translator.state import ProjectState
from translator.transport import loads_strict_json, protect_text, restore_text


def resolve_executor_mode(
    explicit_mode: str | None,
    *,
    env_value: str | None = None,
    manifest_mode: str | None = None,
    resume: bool = False,
) -> str:
    """Resolve executor mode per TASK.md section 3.2 and E4.

    - Explicit `--mode` overrides `EET_TRANSLATOR_MODE`.
    - When resuming without explicit `--mode`, keep `manifest_mode` regardless of env.
    - Explicit incompatible switch on `--resume` raises ValueError with 'INCOMPATIBLE WORK'.
    - Valid env values: '', None, 'agent', 'local'. Anything else without explicit `--mode` raises ValueError (code 2).
    """
    if resume and manifest_mode:
        if explicit_mode is None:
            return manifest_mode
        if explicit_mode != manifest_mode:
            raise ValueError(
                f'INCOMPATIBLE WORK: project was started in mode={manifest_mode!r}, cannot resume with --mode {explicit_mode!r}.'
            )
        return explicit_mode

    if explicit_mode is not None:
        return explicit_mode

    raw_env = (env_value if env_value is not None else os.environ.get('EET_TRANSLATOR_MODE', '')).strip()
    if not raw_env:
        return 'agent'
    if raw_env in ('agent', 'local'):
        return raw_env
    raise ValueError(
        f'CONFIGURATION ERROR: invalid EET_TRANSLATOR_MODE={raw_env!r}; allowed values are "agent" or "local".'
    )


class WorkLock:
    """Exclusive lock file `<work>/state/.lock` preventing concurrent writers (FR-10, T11)."""

    def __init__(self, work_dir: Path):
        self.lock_path = work_dir / 'state' / '.lock'
        self._acquired = False

    def __enter__(self) -> WorkLock:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(str(self.lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError as ex:
            raise RuntimeError(
                f'INCOMPATIBLE WORK: another translation process holds lock {self.lock_path}'
            ) from ex
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            stream.write(json.dumps({'pid': os.getpid(), 'ts': time.time()}) + '\n')
        self._acquired = True
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._acquired and self.lock_path.exists():
            try:
                self.lock_path.unlink()
            except OSError:
                pass
        self._acquired = False


def _append_jsonl(path: Path, row: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a', encoding='utf-8') as stream:
        stream.write(json.dumps(row, ensure_ascii=False) + '\n')


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def split_long_text_preserving_separators(text: str, max_chars: int) -> list[tuple[str, str]]:
    """Split a long masked string into `(segment, separator)` pairs without breaking markers.

    Each `segment` has length <= `max_chars` when possible; concatenating
    `''.join(seg + sep for seg, sep in parts)` reproduces `text` byte-for-byte.
    """
    if len(text) <= max_chars:
        return [(text, '')]

    # Step 1: split on paragraph breaks (\r\n\r\n, \n\n, \r\n, \n) keeping separators intact.
    raw_tokens = re.split(r'(\r\n\r\n|\n\n|\r\n|\n)', text)
    chunks: list[tuple[str, str]] = []
    i = 0
    while i < len(raw_tokens):
        seg = raw_tokens[i]
        sep = raw_tokens[i + 1] if i + 1 < len(raw_tokens) else ''
        chunks.append((seg, sep))
        i += 2

    # Step 2: further split any oversized segment on sentence boundaries, then whitespace (never inside [[...]]/{{...}}).
    marker_or_word = re.compile(r'(\[\[[^\]]+\]\]|\{\{[^}]+\}\}|<<[^>]+>>|\[@[^\]]+@\]|\[#[^\]]+#\]|\S+)')
    fine: list[tuple[str, str]] = []
    for seg, sep in chunks:
        if len(seg) <= max_chars:
            fine.append((seg, sep))
            continue
        # Sentence split
        sent_tokens = re.split(r'(?<=[.!?])(\s+)', seg)
        sub_pairs: list[tuple[str, str]] = []
        j = 0
        while j < len(sent_tokens):
            s = sent_tokens[j]
            sp = sent_tokens[j + 1] if j + 1 < len(sent_tokens) else ''
            if j + 2 >= len(sent_tokens):
                sp = sp + sep
            sub_pairs.append((s, sp))
            j += 2
        for s, sp in sub_pairs:
            if len(s) <= max_chars:
                fine.append((s, sp))
                continue
            # Word/marker-safe split
            parts = []
            cur = ''
            last = 0
            for m in marker_or_word.finditer(s):
                prefix = s[last:m.start()]
                tok = m.group(0)
                if cur and len(cur) + len(prefix) + len(tok) > max_chars:
                    parts.append((cur, prefix))
                    cur = tok
                else:
                    cur += prefix + tok
                last = m.end()
            tail = s[last:]
            if cur or not parts:
                parts.append((cur + tail, sp))
            else:
                prev_s, prev_sp = parts[-1]
                parts[-1] = (prev_s, prev_sp + tail + sp)
            fine.extend(parts)

    # Step 3: greedily merge adjacent fine pieces up to max_chars.
    merged: list[tuple[str, str]] = []
    acc_seg = ''
    acc_sep = ''
    for seg, sep in fine:
        if not acc_seg and not acc_sep:
            acc_seg, acc_sep = seg, sep
        elif len(acc_seg) + len(acc_sep) + len(seg) <= max_chars:
            acc_seg = acc_seg + acc_sep + seg
            acc_sep = sep
        else:
            merged.append((acc_seg, acc_sep))
            acc_seg, acc_sep = seg, sep
    if acc_seg or acc_sep:
        merged.append((acc_seg, acc_sep))
    return merged


def build_plot_summary_python(work_dir: Path, esps: list, valid_merged: dict[int, str]) -> dict[str, Any] | None:
    """Build factual PLOT_SUMMARY.md and state/plot_notes.json purely in Python from completed QUST.CNAM (P1.6)."""
    q_titles = {
        e.findtext('ID') or '': valid_merged.get(idx) or e.findtext('TRADUIT') or e.findtext('ORIGINAL') or ''
        for idx, e in enumerate(esps)
        if e.findtext('GRUP') == 'QUST' and e.findtext('CHAMP') == 'FULL'
    }
    by_edid: dict[str, list[dict[str, Any]]] = {}
    for idx, e in enumerate(esps):
        if e.findtext('GRUP') == 'QUST' and e.findtext('CHAMP') == 'CNAM':
            ru = valid_merged.get(idx) or (e.findtext('TRADUIT') or '').strip()
            if not ru:
                continue
            edid = e.findtext('EDID') or f'QUST_{idx}'
            by_edid.setdefault(edid, []).append({
                'idx': idx,
                'quest_id': e.findtext('ID') or '',
                'title': q_titles.get(e.findtext('ID') or '', ''),
                'text': ru,
            })
    if not by_edid:
        return None

    notes = {
        'schema_version': 1,
        'generated_by': 'python',
        'quests': by_edid,
    }
    state_dir = work_dir / 'state'
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / 'plot_notes.json').write_text(
        json.dumps(notes, ensure_ascii=False, indent=2) + '\n', encoding='utf-8'
    )
    lines = ['# Plot Summary (generated by Python from verified quest journal)\n']
    for edid, stages in by_edid.items():
        title = stages[0]['title']
        lines.append(f'## {edid}: {title}' if title else f'## {edid}')
        for st in stages:
            lines.append(f"- [{st['idx']}] {st['text']}")
        lines.append('')
    (work_dir / 'PLOT_SUMMARY.md').write_text('\n'.join(lines), encoding='utf-8')
    return notes


def _summarize_usage_by_profile_and_stage(work_dir: Path) -> dict[str, Any]:
    usage_path = work_dir / 'reports' / 'usage.jsonl'
    by_profile: dict[str, dict[str, Any]] = {}
    by_stage: dict[str, dict[str, Any]] = {}
    if not usage_path.is_file():
        return {'by_profile': {}, 'by_stage': {}}
    for line in usage_path.read_text(encoding='utf-8').splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(row, dict):
            continue
        prof = str(row.get('profile') or 'unknown')
        stg = str(row.get('stage') or 'unknown')
        for bucket, key in ((by_profile, prof), (by_stage, stg)):
            entry = bucket.setdefault(key, {
                'requests': 0,
                'input_tokens': 0,
                'cached_input_tokens': 0,
                'output_tokens': 0,
                'cost_usd': Decimal('0'),
                'retries': 0,
            })
            entry['requests'] += 1
            entry['input_tokens'] += int(row.get('input_tokens', 0) or 0)
            entry['cached_input_tokens'] += int(row.get('cached_input_tokens', 0) or 0)
            entry['output_tokens'] += int(row.get('output_tokens', 0) or 0)
            if row.get('cost_usd') is not None:
                try:
                    entry['cost_usd'] += Decimal(str(row['cost_usd']))
                except Exception:
                    pass
            if row.get('is_retry'):
                entry['retries'] += 1
    for bucket in (by_profile, by_stage):
        for entry in bucket.values():
            entry['cost_usd'] = format(entry['cost_usd'], 'f')
    return {'by_profile': by_profile, 'by_stage': by_stage}


def _write_summary_reports(tool, work_dir: Path, manifest: dict, *, model_id: str,
                           context_tokens: int, context_source: str,
                           structured_output: bool, audit_report: dict | None) -> None:
    reports_dir = work_dir / 'reports'
    reports_dir.mkdir(parents=True, exist_ok=True)
    usage = tool._read_usage_summary(work_dir)
    pending_reviews = tool._read_pending_review_entries(work_dir)
    plan = manifest.get('translation_plan', {})
    breakdown = _summarize_usage_by_profile_and_stage(work_dir)
    ledger_totals = BudgetLedger(work_dir).totals() if (work_dir / 'state' / 'project.sqlite').is_file() else None
    summary = {
        'schema_version': 1,
        'mod_xml': manifest.get('mod_xml', ''),
        'source_xml_sha256': manifest.get('source_xml_sha256', ''),
        'output_xml': manifest.get('output_xml'),
        'output_xml_sha256': manifest.get('output_xml_sha256'),
        'model': model_id,
        'context_tokens': context_tokens,
        'context_source': context_source,
        'structured_output_supported': structured_output,
        'ready_for_import': (
            len(pending_reviews) == 0
            and (audit_report is not None and audit_report['summary']['blocking_count'] == 0)
        ),
        'review_pending_count': len(pending_reviews),
        'category_counts': plan.get('category_counts', {}),
        'usage': {
            'requests': usage['requests'],
            'input_tokens': usage['input_tokens'],
            'cached_tokens': usage['cached_tokens'],
            'output_tokens': usage['output_tokens'],
            'cost_usd': format(usage['cost_usd'], 'f') if usage['cost_known'] and usage['cost_usd'] is not None else None,
            'by_profile': breakdown['by_profile'],
            'by_stage': breakdown['by_stage'],
        },
        'budget_ledger': (
            {
                'spent_usd': format(ledger_totals['spent_usd'], 'f'),
                'held_reserved_usd': format(ledger_totals['held_reserved_usd'], 'f'),
                'committed_usd': format(ledger_totals['committed_usd'], 'f'),
                'held_timeout_count': ledger_totals['held_timeout_count'],
            }
            if ledger_totals is not None
            else None
        ),
        'audit_summary': audit_report['summary'] if audit_report is not None else None,
    }
    tool._write_json_atomic(reports_dir / 'summary.json', summary)
    md = [
        '# Translation Summary',
        '',
        f"- Ready for EET4 import: **{'YES' if summary['ready_for_import'] else 'NO'}**",
        f"- Output XML: `{summary['output_xml'] or '(not assembled yet)'}`",
        f"- Mandatory review items: **{summary['review_pending_count']}**",
        f"- Model: `{model_id}` (context: `{context_tokens}` from `{context_source}`, structured JSON: `{structured_output}`)",
        f"- Requests: **{usage['requests']}**, input tokens: **{usage['input_tokens']:,}** (cached: {usage['cached_tokens']:,}), output tokens: **{usage['output_tokens']:,}**",
        '',
    ]
    if breakdown['by_profile']:
        md.append('## Spend by profile')
        md.append('| Profile | Requests | Input | Cached | Output | Cost (USD) |')
        md.append('|---|---:|---:|---:|---:|---:|')
        for prof, row in sorted(breakdown['by_profile'].items()):
            md.append(f"| {prof} | {row['requests']} | {row['input_tokens']:,} | {row['cached_input_tokens']:,} | {row['output_tokens']:,} | ${row['cost_usd']} |")
        md.append('')
    if breakdown['by_stage']:
        md.append('## Spend by stage')
        md.append('| Stage | Requests | Input | Output | Retries | Cost (USD) |')
        md.append('|---|---:|---:|---:|---:|---:|')
        for stg, row in sorted(breakdown['by_stage'].items()):
            md.append(f"| {stg} | {row['requests']} | {row['input_tokens']:,} | {row['output_tokens']:,} | {row['retries']} | ${row['cost_usd']} |")
        md.append('')
    (reports_dir / 'summary.md').write_text('\n'.join(md), encoding='utf-8')


def validate_cloud_mode_preflight(
    mode: str,
    loaded_config: dict[str, Any] | None,
    cli_max_cost_usd: Decimal | None,
    *,
    env: dict[str, str] | None = None,
) -> tuple[dict[str, Any], Decimal]:
    """Enforce all 4 P2.4/FR-09 preconditions before any cloud/hybrid call."""
    if mode not in ('cloud', 'hybrid'):
        raise ValueError(f'CONFIGURATION ERROR: expected cloud or hybrid mode, got {mode!r}')
    if not isinstance(loaded_config, dict):
        raise ValueError('CONFIGURATION ERROR: cloud/hybrid mode requires --config with profiles.cloud and budget.')
    validated = validate_config_schema(
        loaded_config,
        require_cloud=True,
        require_cloud_api_key=True,
        env=env,
    )
    allow_cloud, effective_limit = resolve_effective_budget(loaded_config.get('budget'), cli_max_cost_usd)
    if not allow_cloud:
        raise ValueError('CONFIGURATION ERROR: cloud/hybrid calls require budget.allow_cloud=true in config.')
    if effective_limit <= 0:
        raise ValueError('CONFIGURATION ERROR: cloud/hybrid calls require a positive budget limit (max_cost_usd > 0).')
    return validated['cloud'], effective_limit


def should_route_to_cloud(mode: str, unit_kind: str, *, failed_locally: bool = False) -> bool:
    """Explicit complexity routing for hybrid mode (P2.5, FR-09)."""
    if mode == 'cloud':
        return True
    if mode == 'hybrid':
        return unit_kind == 'book' or failed_locally
    return False


def run_cloud_translation(
    tool,
    *,
    work_dir: Path,
    mod_path: Path,
    manifest: dict,
    cloud_profile: dict[str, Any],
    budget_limit_usd: Decimal,
    settings: dict,
    db_path: Path,
    client_override=None,
    stage_filter: set[str] | None = None,
) -> dict[str, Any]:
    """Execute paid cloud calls with strict per-call reservation and timeout hold (P2.3-P2.6)."""
    manifest, registry, esps = agent_queue._load_project_context(tool, work_dir)
    state = ProjectState(work_dir)
    state.init_schema(
        source_xml_sha256=manifest['source_xml_sha256'],
        mod_xml=str(mod_path.resolve()),
        total_esps=len(esps),
    )
    ledger = BudgetLedger(work_dir)
    usage_path = work_dir / 'reports' / 'usage.jsonl'
    review_path = work_dir / 'reports' / 'review.jsonl'

    with WorkLock(work_dir):
        valid_merged, _, output_error = agent_queue._get_validated_map(tool, work_dir, esps, registry, state)
        if output_error:
            tool._modern_fail(3, f'DATA ERROR: {output_error}')

        units = agent_queue._ordered_work_units(manifest, registry)
        if stage_filter is not None:
            units = [u for u in units if u['kind'] in stage_filter]
        pending_total = sum(
            1 for u in units for idx in u['expected_indices'] if idx not in valid_merged
        )
        if pending_total == 0:
            return {'requests': 0, 'model': cloud_profile['model'], 'skipped_server': True}

        client = client_override or OpenAICompatClient(
            base_url=cloud_profile['base_url'],
            timeout_seconds=cloud_profile['timeout_seconds'],
            max_http_retries=0,  # Never auto-retry paid cloud calls without idempotency guarantee (FR-09)
            local_only=False,
            api_key=cloud_profile['api_key'],
        )
        pricing = cloud_profile['pricing']
        max_out = int(cloud_profile['max_output_tokens'])
        ctx_tokens = int(cloud_profile['context_tokens'])
        max_rows_cfg = int(settings['max_rows'])
        max_repair_attempts = int(settings.get('repair_attempts', 2))

        # Pre-flight disclosure before the first paid cloud call (FR-09, P2.5)
        committed_before = ledger.totals()['committed_usd']
        print(
            f"Cloud execution plan: url={cloud_profile['base_url']} model={cloud_profile['model']} "
            f"targets={pending_total} committed=${format(committed_before, 'f')} limit=${format(budget_limit_usd, 'f')}"
        )

        req_seq = 0
        attempts_by_idx: dict[int, int] = {}
        review_logged: set[int] = set()
        ent_rels = [
            f'out/{name}.json'
            for name, info in manifest.get('chunks', {}).items()
            if info.get('type') == 'entity'
        ]
        quest_rels = [
            f'out/{name}.json'
            for name, info in manifest.get('chunks', {}).items()
            if info.get('type') == 'quest'
        ]

        def log_cloud_review(idx: int, reason: str, candidate: str = '') -> None:
            if idx in review_logged:
                return
            review_logged.add(idx)
            esp = esps[idx]
            orig = esp.findtext('ORIGINAL') or ''
            _append_jsonl(review_path, {
                'idx': idx,
                'grup': esp.findtext('GRUP') or '',
                'champ': esp.findtext('CHAMP') or '',
                'edid': esp.findtext('EDID') or '',
                'orig_sha256': _sha256_text(orig),
                'original': orig,
                'translation': candidate,
                'status': 'review',
                'reason': reason,
            })

        for unit in units:
            output_rel = unit['output_rel']
            expected_indices = list(unit['expected_indices'])
            while True:
                valid_merged, _, _ = agent_queue._get_validated_map(tool, work_dir, esps, registry, state)
                remaining = [i for i in expected_indices if i not in valid_merged and i not in review_logged]
                if not remaining:
                    break
                selected, base_context = agent_queue._pack_next_batch(
                    tool, unit, remaining, esps,
                    context_tokens=ctx_tokens,
                    max_rows=max_rows_cfg,
                )
                scene_context = agent_queue._enrich_task_context(
                    tool, work_dir, unit, selected, esps, valid_merged, base_context
                )
                targets, key_map, haystack_parts = {}, {}, []
                for pos, idx in enumerate(selected, 1):
                    sk = str(pos)
                    orig = esps[idx].findtext('ORIGINAL') or ''
                    masked, markers = protect_text(orig)
                    targets[sk] = masked
                    haystack_parts.append(orig)
                    key_map[sk] = {
                        'idx': idx,
                        'orig_sha256': _sha256_text(orig),
                        'markers': markers,
                        'chunk': unit['chunk'],
                        'output_rel': output_rel,
                    }
                terms = agent_queue._select_relevant_terms(tool, work_dir, '\n'.join(haystack_parts), db_path=db_path)
                sys_prompt = agent_queue.BASE_1C_RULES + '\n' + agent_queue.KIND_RULES.get(unit['kind'], '')
                user_payload = json.dumps({'terms': terms, 'context': scene_context, 'targets': targets}, ensure_ascii=False)

                _, high_in = tool._token_bounds(sys_prompt + '\n' + user_payload)
                reserve_usd = upper_bound_call_cost(high_in + 64, max_out, pricing)
                req_seq += 1
                req_id = f'cloud_{int(time.time() * 1000)}_{req_seq:04d}'

                try:
                    ledger.reserve(
                        request_id=req_id,
                        profile='cloud',
                        stage=unit['kind'],
                        reserve_usd=reserve_usd,
                        limit_usd=budget_limit_usd,
                    )
                except BudgetExceededError as ex:
                    tool._modern_fail(5, f'BUDGET STOP: {ex}')

                try:
                    resp = client.chat_completion(
                        model=cloud_profile['model'],
                        system_prompt=sys_prompt,
                        user_payload=user_payload,
                        max_tokens=max_out,
                        temperature=cloud_profile['temperature'],
                    )
                except ProviderAuthOrModelError as ex:
                    ledger.release(req_id)
                    tool._modern_fail(2, f'CONFIGURATION ERROR: {ex}')
                except ProviderUnavailableError as ex:
                    # Unknown provider billing on timeout/disconnect -> retain reservation until reconciliation (FR-09, T14)
                    ledger.hold_timeout(req_id)
                    _append_jsonl(usage_path, {
                        'request_id': req_id,
                        'profile': 'cloud',
                        'model': cloud_profile['model'],
                        'stage': unit['kind'],
                        'targets': len(selected),
                        'input_tokens': 0,
                        'cached_input_tokens': 0,
                        'output_tokens': 0,
                        'reserved_usd': format(reserve_usd, 'f'),
                        'cost_usd': None,
                        'estimated': True,
                        'result': 'timeout_held',
                    })
                    tool._modern_fail(4, f'SERVER UNAVAILABLE (reservation held for reconciliation): {ex}')

                cost_info = calculate_call_cost(
                    resp['usage'],
                    pricing,
                    fallback_input_tokens=high_in,
                    fallback_output_tokens=max(1, len(resp['content']) // 3),
                )
                ledger.settle(req_id, cost_info['cost_usd'])
                _append_jsonl(usage_path, {
                    'request_id': req_id,
                    'profile': 'cloud',
                    'model': cloud_profile['model'],
                    'stage': unit['kind'],
                    'targets': len(selected),
                    'input_tokens': cost_info['usage']['input_tokens'],
                    'cached_input_tokens': cost_info['usage']['cached_input_tokens'],
                    'output_tokens': cost_info['usage']['output_tokens'],
                    'latency_ms': resp['latency_ms'],
                    'cost_usd': format(cost_info['cost_usd'], 'f'),
                    'estimated': cost_info['estimated'],
                    'result': resp['finish_reason'],
                })

                accepted, rejected = {}, {}
                try:
                    parsed_map = loads_strict_json(resp['content'], req_id)
                    if not isinstance(parsed_map, dict) or any(k not in key_map for k in parsed_map):
                        parsed_map = None
                except (json.JSONDecodeError, ValueError):
                    parsed_map = None

                if parsed_map is None:
                    for meta in key_map.values():
                        idx = meta['idx']
                        attempts_by_idx[idx] = attempts_by_idx.get(idx, 0) + 1
                        rejected[idx] = {**meta, 'translation': '', 'error': 'invalid_json'}
                        if attempts_by_idx[idx] > max_repair_attempts:
                            log_cloud_review(idx, 'invalid_json')
                else:
                    for sk, meta in key_map.items():
                        idx = meta['idx']
                        val = parsed_map.get(sk)
                        if not isinstance(val, str) or not val.strip():
                            attempts_by_idx[idx] = attempts_by_idx.get(idx, 0) + 1
                            rejected[idx] = {**meta, 'translation': '', 'error': 'empty_translation'}
                            if attempts_by_idx[idx] > max_repair_attempts:
                                log_cloud_review(idx, 'empty_translation')
                            continue
                        restored, m_errs = restore_text(val, meta['markers'])
                        if m_errs or restored is None:
                            err_str = ','.join(m_errs)
                            attempts_by_idx[idx] = attempts_by_idx.get(idx, 0) + 1
                            rejected[idx] = {**meta, 'translation': val, 'error': err_str}
                            if attempts_by_idx[idx] > max_repair_attempts:
                                log_cloud_review(idx, err_str, val)
                            continue
                        rec_errs, rec_warns = tool._validate_record_translation(esps[idx], restored)
                        if rec_errs:
                            err_str = ','.join(rec_errs)
                            attempts_by_idx[idx] = attempts_by_idx.get(idx, 0) + 1
                            rejected[idx] = {**meta, 'translation': restored, 'error': err_str}
                            if attempts_by_idx[idx] > max_repair_attempts:
                                log_cloud_review(idx, err_str, restored)
                            continue
                        accepted[idx] = {**meta, 'translation': restored, 'warnings': rec_warns}

                state.record_task_submission(
                    task_id=req_id,
                    accepted=accepted,
                    rejected=rejected,
                    close_task=not rejected,
                    response_sha256=_sha256_text(resp['content']),
                )

            validated_for_output = state.get_validated_records(output_rel)
            if expected_indices and all(i in validated_for_output for i in expected_indices):
                tool._write_json_atomic(work_dir / Path(output_rel), {str(i): validated_for_output[i] for i in expected_indices})
                if output_rel in ent_rels and all((work_dir / Path(rel)).is_file() for rel in ent_rels):
                    with contextlib.redirect_stdout(io.StringIO()):
                        tool.cmd_build_glossary(argparse.Namespace(work=str(work_dir)))
                if output_rel in quest_rels and all((work_dir / Path(rel)).is_file() for rel in quest_rels):
                    all_valid, _, _ = agent_queue._get_validated_map(tool, work_dir, esps, registry, state)
                    build_plot_summary_python(work_dir, esps, all_valid)

        audit_report = None
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                _, _, audit_report = tool.run_audit(work_dir)
        except SystemExit:
            audit_report = None
        _write_summary_reports(
            tool, work_dir, manifest,
            model_id=cloud_profile['model'],
            context_tokens=ctx_tokens,
            context_source=f'cloud_config={ctx_tokens}',
            structured_output=client.structured_output_supported,
            audit_report=audit_report,
        )
        return {'requests': req_seq, 'model': cloud_profile['model'], 'skipped_server': False}


def run_local_translation(
    tool,
    *,
    work_dir: Path,
    mod_path: Path,
    manifest: dict,
    settings: dict,
    db_path: Path,
) -> dict[str, Any]:
    """Execute the full local OpenAI-compatible translation loop over all pending work units."""
    manifest, registry, esps = agent_queue._load_project_context(tool, work_dir)
    state = ProjectState(work_dir)
    state.init_schema(
        source_xml_sha256=manifest['source_xml_sha256'],
        mod_xml=str(mod_path.resolve()),
        total_esps=len(esps),
    )

    with WorkLock(work_dir):
        valid_merged, _, output_error = agent_queue._get_validated_map(tool, work_dir, esps, registry, state)
        if output_error:
            tool._modern_fail(3, f'DATA ERROR: {output_error}')

        units = agent_queue._ordered_work_units(manifest, registry)
        has_pending = any(
            idx not in valid_merged
            for u in units
            for idx in u['expected_indices']
        )
        if not has_pending:
            # Zero pending targets -> skip all server calls including /models and probe (section 3.1, T18, T31).
            return {'requests': 0, 'model': None, 'skipped_server': True}

        local_cfg = settings['local']
        base_url = str(local_cfg.get('base_url') or 'http://127.0.0.1:1234/v1')
        configured_model = str(local_cfg.get('model') or 'auto')
        configured_ctx = int(settings['context_tokens'])
        max_output_tokens = int(settings['max_output_tokens'])
        reserve_tokens = int(settings['reserve_tokens'])
        max_rows_cfg = int(settings['max_rows'])
        temperature = float(local_cfg.get('temperature', 0.2))
        timeout_seconds = float(local_cfg.get('timeout_seconds', 300))
        max_repair_attempts = int(settings.get('repair_attempts', 2))

        if configured_ctx < 4096:
            tool._modern_fail(2, f'CONFIGURATION ERROR: context_tokens={configured_ctx} is below minimum 4096.')

        try:
            client = OpenAICompatClient(
                base_url=base_url,
                timeout_seconds=timeout_seconds,
                local_only=True,
            )
            model_id, server_ctx = client.resolve_model(configured_model)
        except ProviderConfigError as ex:
            tool._modern_fail(2, f'CONFIGURATION ERROR: {ex}')
        except ProviderAuthOrModelError as ex:
            tool._modern_fail(2, f'CONFIGURATION ERROR: {ex}')
        except ProviderUnavailableError as ex:
            tool._modern_fail(4, f'SERVER UNAVAILABLE: {ex}')

        if server_ctx is not None:
            effective_ctx = min(configured_ctx, server_ctx)
            context_source = f'min(config={configured_ctx}, server={server_ctx})'
        else:
            effective_ctx = configured_ctx
            context_source = f'config={configured_ctx}'

        if effective_ctx < 4096:
            tool._modern_fail(
                2,
                f'CONFIGURATION ERROR: available context window {effective_ctx} ({context_source}) is below minimum 4096.',
            )

        effective_out_reserve = (
            min(max_output_tokens, (effective_ctx * 1600) // 4096)
            if 4096 <= effective_ctx < 8192
            else max_output_tokens
        )
        prompt_tokens = min(int(settings['prompt_tokens']), max(256, effective_ctx // 4))
        input_capacity = effective_ctx - effective_out_reserve - reserve_tokens - prompt_tokens
        if input_capacity <= 128:
            # Auto-shrink reserve for 4096-token windows so the default 8192/3072 profile works out of the box (FR-04).
            reserve_tokens = min(reserve_tokens, 384)
            prompt_tokens = min(prompt_tokens, 900)
            input_capacity = effective_ctx - effective_out_reserve - reserve_tokens - prompt_tokens
        if input_capacity <= 0:
            tool._modern_fail(
                2,
                f'CONFIGURATION ERROR: no input capacity remains for context_tokens={effective_ctx}.',
            )

        usage_path = work_dir / 'reports' / 'usage.jsonl'
        review_path = work_dir / 'reports' / 'review.jsonl'

        # Single synthetic probe before sending any mod text (P1.2, FR-03a).
        try:
            probe = client.run_synthetic_probe(model_id, max_tokens=min(256, effective_out_reserve))
            _append_jsonl(usage_path, {
                'request_id': 'probe_0001',
                'profile': 'local',
                'model': model_id,
                'stage': 'probe',
                'targets': 2,
                'input_tokens': probe['usage']['input_tokens'],
                'cached_input_tokens': probe['usage']['cached_input_tokens'],
                'output_tokens': probe['usage']['output_tokens'],
                'latency_ms': probe['latency_ms'],
                'cost_usd': '0',
                'estimated': False,
                'result': 'ok',
            })
        except ProviderConfigError as ex:
            tool._modern_fail(2, f'CONFIGURATION ERROR: {ex}')
        except ProviderAuthOrModelError as ex:
            tool._modern_fail(2, f'CONFIGURATION ERROR: {ex}')
        except ProviderUnavailableError as ex:
            tool._modern_fail(4, f'SERVER UNAVAILABLE: {ex}')

        req_seq = 0
        attempts_by_idx: dict[int, int] = {}
        review_logged: set[int] = set()
        ent_rels = [
            f'out/{name}.json'
            for name, info in manifest.get('chunks', {}).items()
            if info.get('type') == 'entity'
        ]
        quest_rels = [
            f'out/{name}.json'
            for name, info in manifest.get('chunks', {}).items()
            if info.get('type') == 'quest'
        ]

        def log_review(idx: int, reason: str, candidate: str = '') -> None:
            if idx in review_logged:
                return
            review_logged.add(idx)
            esp = esps[idx]
            orig = esp.findtext('ORIGINAL') or ''
            _append_jsonl(review_path, {
                'idx': idx,
                'grup': esp.findtext('GRUP') or '',
                'champ': esp.findtext('CHAMP') or '',
                'edid': esp.findtext('EDID') or '',
                'orig_sha256': _sha256_text(orig),
                'original': orig,
                'translation': candidate,
                'status': 'review',
                'reason': reason,
            })

        for unit in units:
            output_rel = unit['output_rel']
            expected_indices = list(unit['expected_indices'])
            cur_max_rows = max_rows_cfg

            while True:
                valid_merged, _, _ = agent_queue._get_validated_map(tool, work_dir, esps, registry, state)
                remaining = [
                    idx for idx in expected_indices
                    if idx not in valid_merged and idx not in review_logged
                ]
                if not remaining:
                    break

                selected, base_context = agent_queue._pack_next_batch(
                    tool, unit, remaining, esps,
                    context_tokens=effective_ctx,
                    max_rows=cur_max_rows,
                )
                scene_context = agent_queue._enrich_task_context(
                    tool, work_dir, unit, selected, esps, valid_merged, base_context
                )

                # Special case: single record whose masked text exceeds input_capacity -> split into parts (T08, T29)
                if len(selected) == 1:
                    single_idx = selected[0]
                    orig_single = esps[single_idx].findtext('ORIGINAL') or ''
                    masked_single, markers_single = protect_text(orig_single)
                    _, high_tok = tool._token_bounds(masked_single)
                    est_out = tool._output_token_estimate(orig_single, upper=True)
                    if high_tok + 24 > input_capacity or est_out > effective_out_reserve:
                        max_seg_chars = max(120, int(min(input_capacity, effective_out_reserve) * 2.2))
                        parts = split_long_text_preserving_separators(masked_single, max_seg_chars)
                        if len(parts) > 1:
                            translated_parts: list[str] = []
                            part_failed = False
                            for part_num, (seg, sep) in enumerate(parts, 1):
                                if not seg.strip():
                                    translated_parts.append(seg + sep)
                                    continue
                                req_seq += 1
                                terms = agent_queue._select_relevant_terms(tool, work_dir, seg, db_path=db_path)
                                sys_p = agent_queue.BASE_1C_RULES + '\n' + agent_queue.KIND_RULES.get(unit['kind'], '')
                                user_p = json.dumps({
                                    'part': f'{part_num}/{len(parts)}',
                                    'terms': terms,
                                    'targets': {'1': seg},
                                }, ensure_ascii=False)
                                try:
                                    resp = client.chat_completion(
                                        model=model_id,
                                        system_prompt=sys_p,
                                        user_payload=user_p,
                                        max_tokens=effective_out_reserve,
                                        temperature=temperature,
                                    )
                                except ProviderAuthOrModelError as ex:
                                    tool._modern_fail(2, f'CONFIGURATION ERROR: {ex}')
                                except ProviderUnavailableError as ex:
                                    tool._modern_fail(4, f'SERVER UNAVAILABLE: {ex}')
                                _append_jsonl(usage_path, {
                                    'request_id': f'req_{req_seq:04d}',
                                    'profile': 'local',
                                    'model': model_id,
                                    'stage': unit['kind'],
                                    'targets': 1,
                                    'input_tokens': resp['usage']['input_tokens'],
                                    'cached_input_tokens': resp['usage']['cached_input_tokens'],
                                    'output_tokens': resp['usage']['output_tokens'],
                                    'latency_ms': resp['latency_ms'],
                                    'cost_usd': '0',
                                    'estimated': False,
                                    'result': resp['finish_reason'],
                                })
                                if resp['finish_reason'] == 'length':
                                    part_failed = True
                                    break
                                try:
                                    parsed = loads_strict_json(resp['content'], f'req_{req_seq:04d}')
                                except (json.JSONDecodeError, ValueError):
                                    part_failed = True
                                    break
                                if not isinstance(parsed, dict) or set(parsed.keys()) != {'1'} or not isinstance(parsed['1'], str) or not parsed['1'].strip():
                                    part_failed = True
                                    break
                                translated_parts.append(parsed['1'] + sep)

                            attempts_by_idx[single_idx] = attempts_by_idx.get(single_idx, 0) + 1
                            if not part_failed:
                                joined_masked = ''.join(translated_parts)
                                restored, m_errs = restore_text(joined_masked, markers_single)
                                if not m_errs and restored is not None:
                                    rec_errs, rec_warns = tool._validate_record_translation(esps[single_idx], restored)
                                    if not rec_errs:
                                        state.record_task_submission(
                                            task_id=f'local_parts_{req_seq:04d}',
                                            accepted={
                                                single_idx: {
                                                    'chunk': unit['chunk'],
                                                    'output_rel': output_rel,
                                                    'orig_sha256': _sha256_text(orig_single),
                                                    'translation': restored,
                                                    'warnings': rec_warns,
                                                }
                                            },
                                            rejected={},
                                            close_task=True,
                                            response_sha256=_sha256_text(restored),
                                        )
                                        continue
                            if attempts_by_idx[single_idx] > max_repair_attempts:
                                log_review(single_idx, 'long_record_split_failed')
                            continue

                # Standard batch request
                retry_feedback = state.get_retry_feedback(selected)
                targets: dict[str, str] = {}
                key_map: dict[str, dict[str, Any]] = {}
                haystack_parts: list[str] = []
                feedback_by_key: dict[str, dict[str, Any]] = {}

                for pos, idx in enumerate(selected, 1):
                    sk = str(pos)
                    orig = esps[idx].findtext('ORIGINAL') or ''
                    masked, markers = protect_text(orig)
                    targets[sk] = masked
                    haystack_parts.append(orig)
                    key_map[sk] = {
                        'idx': idx,
                        'orig_sha256': _sha256_text(orig),
                        'markers': markers,
                        'chunk': unit['chunk'],
                        'output_rel': output_rel,
                    }
                    if idx in retry_feedback:
                        feedback_by_key[sk] = retry_feedback[idx]

                for crow in scene_context:
                    haystack_parts.append(crow.get('orig', ''))

                terms = agent_queue._select_relevant_terms(tool, work_dir, '\n'.join(haystack_parts), db_path=db_path)
                sys_prompt = agent_queue.BASE_1C_RULES + '\n' + agent_queue.KIND_RULES.get(unit['kind'], '')
                user_obj: dict[str, Any] = {
                    'terms': terms,
                    'context': scene_context,
                    'targets': targets,
                }
                if feedback_by_key:
                    user_obj['repair_feedback'] = feedback_by_key

                req_seq += 1
                try:
                    resp = client.chat_completion(
                        model=model_id,
                        system_prompt=sys_prompt,
                        user_payload=json.dumps(user_obj, ensure_ascii=False),
                        max_tokens=effective_out_reserve,
                        temperature=temperature,
                    )
                except ProviderAuthOrModelError as ex:
                    tool._modern_fail(2, f'CONFIGURATION ERROR: {ex}')
                except ProviderUnavailableError as ex:
                    tool._modern_fail(4, f'SERVER UNAVAILABLE: {ex}')

                _append_jsonl(usage_path, {
                    'request_id': f'req_{req_seq:04d}',
                    'profile': 'local',
                    'model': model_id,
                    'stage': unit['kind'],
                    'targets': len(selected),
                    'input_tokens': resp['usage']['input_tokens'],
                    'cached_input_tokens': resp['usage']['cached_input_tokens'],
                    'output_tokens': resp['usage']['output_tokens'],
                    'latency_ms': resp['latency_ms'],
                    'cost_usd': '0',
                    'estimated': False,
                    'result': resp['finish_reason'],
                })

                # Truncated output -> do NOT accept; shrink batch size and retry (FR-04, T16)
                if resp['finish_reason'] == 'length':
                    if len(selected) > 1:
                        cur_max_rows = max(1, len(selected) // 2)
                        continue
                    idx = selected[0]
                    attempts_by_idx[idx] = attempts_by_idx.get(idx, 0) + 1
                    if attempts_by_idx[idx] > max_repair_attempts:
                        log_review(idx, 'finish_reason_length')
                    continue

                # Parse JSON strictly (rejects duplicate keys, extra keys, malformed JSON)
                parse_error = ''
                parsed_map = None
                try:
                    parsed_map = loads_strict_json(resp['content'], f'req_{req_seq:04d}')
                    if not isinstance(parsed_map, dict):
                        parse_error = 'response_not_json_object'
                        parsed_map = None
                    else:
                        extra = [k for k in parsed_map if k not in key_map]
                        if extra:
                            parse_error = f'unexpected_keys:{",".join(extra[:5])}'
                            parsed_map = None
                except (json.JSONDecodeError, ValueError) as ex:
                    parse_error = f'invalid_json:{ex}'
                    parsed_map = None

                accepted: dict[int, dict[str, Any]] = {}
                rejected: dict[int, dict[str, Any]] = {}

                if parsed_map is None:
                    for sk, meta in key_map.items():
                        idx = meta['idx']
                        attempts_by_idx[idx] = attempts_by_idx.get(idx, 0) + 1
                        rejected[idx] = {
                            'chunk': meta['chunk'],
                            'output_rel': meta['output_rel'],
                            'orig_sha256': meta['orig_sha256'],
                            'translation': '',
                            'error': parse_error,
                        }
                        if attempts_by_idx[idx] > max_repair_attempts:
                            log_review(idx, parse_error)
                else:
                    for sk, meta in key_map.items():
                        idx = meta['idx']
                        if sk not in parsed_map:
                            attempts_by_idx[idx] = attempts_by_idx.get(idx, 0) + 1
                            rejected[idx] = {
                                'chunk': meta['chunk'],
                                'output_rel': meta['output_rel'],
                                'orig_sha256': meta['orig_sha256'],
                                'translation': '',
                                'error': 'missing_key',
                            }
                            if attempts_by_idx[idx] > max_repair_attempts:
                                log_review(idx, 'missing_key')
                            continue
                        val = parsed_map[sk]
                        if not isinstance(val, str) or not val.strip():
                            attempts_by_idx[idx] = attempts_by_idx.get(idx, 0) + 1
                            rejected[idx] = {
                                'chunk': meta['chunk'],
                                'output_rel': meta['output_rel'],
                                'orig_sha256': meta['orig_sha256'],
                                'translation': '' if not isinstance(val, str) else val,
                                'error': 'empty_translation',
                            }
                            if attempts_by_idx[idx] > max_repair_attempts:
                                log_review(idx, 'empty_translation')
                            continue
                        restored, m_errs = restore_text(val, meta['markers'])
                        if m_errs or restored is None:
                            err_str = ','.join(m_errs)
                            attempts_by_idx[idx] = attempts_by_idx.get(idx, 0) + 1
                            rejected[idx] = {
                                'chunk': meta['chunk'],
                                'output_rel': meta['output_rel'],
                                'orig_sha256': meta['orig_sha256'],
                                'translation': val,
                                'error': err_str,
                            }
                            if attempts_by_idx[idx] > max_repair_attempts:
                                log_review(idx, err_str, val)
                            continue
                        rec_errs, rec_warns = tool._validate_record_translation(esps[idx], restored)
                        if rec_errs:
                            err_str = ','.join(rec_errs)
                            attempts_by_idx[idx] = attempts_by_idx.get(idx, 0) + 1
                            rejected[idx] = {
                                'chunk': meta['chunk'],
                                'output_rel': meta['output_rel'],
                                'orig_sha256': meta['orig_sha256'],
                                'translation': restored,
                                'error': err_str,
                            }
                            if attempts_by_idx[idx] > max_repair_attempts:
                                log_review(idx, err_str, restored)
                            continue
                        accepted[idx] = {
                            'chunk': meta['chunk'],
                            'output_rel': meta['output_rel'],
                            'orig_sha256': meta['orig_sha256'],
                            'translation': restored,
                            'warnings': rec_warns,
                        }

                state.record_task_submission(
                    task_id=f'local_{req_seq:04d}',
                    accepted=accepted,
                    rejected=rejected,
                    close_task=not rejected,
                    response_sha256=_sha256_text(resp['content']),
                )

            # Publish chunk file atomically once all expected_indices are validated
            validated_for_output = state.get_validated_records(output_rel)
            if expected_indices and all(idx in validated_for_output for idx in expected_indices):
                out_payload = {str(idx): validated_for_output[idx] for idx in expected_indices}
                tool._write_json_atomic(work_dir / Path(output_rel), out_payload)

                if output_rel in ent_rels and all((work_dir / Path(rel)).is_file() for rel in ent_rels):
                    with contextlib.redirect_stdout(io.StringIO()):
                        tool.cmd_build_glossary(argparse.Namespace(work=str(work_dir)))
                if output_rel in quest_rels and all((work_dir / Path(rel)).is_file() for rel in quest_rels):
                    all_valid, _, _ = agent_queue._get_validated_map(tool, work_dir, esps, registry, state)
                    build_plot_summary_python(work_dir, esps, all_valid)

        # Build summary report
        audit_report = None
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                _, _, audit_report = tool.run_audit(work_dir)
        except SystemExit:
            audit_report = None
        _write_summary_reports(
            tool, work_dir, manifest,
            model_id=model_id,
            context_tokens=effective_ctx,
            context_source=context_source,
            structured_output=client.structured_output_supported,
            audit_report=audit_report,
        )
        return {
            'requests': req_seq,
            'model': model_id,
            'context_tokens': effective_ctx,
            'structured_output_supported': client.structured_output_supported,
            'skipped_server': False,
        }


def cmd_export_review(tool, args) -> None:
    """Export pending review items into a portable JSONL file (P1.15, E3)."""
    work_dir = Path(args.work).resolve()
    out_path = Path(args.output).resolve()
    manifest, _, esps = agent_queue._load_project_context(tool, work_dir)
    pending = tool._read_pending_review_entries(work_dir)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    for row in pending:
        idx = int(row['idx'])
        esp = esps[idx]
        orig = esp.findtext('ORIGINAL') or ''
        lines.append(json.dumps({
            'schema_version': 1,
            'source_xml_sha256': manifest['source_xml_sha256'],
            'idx': idx,
            'grup': esp.findtext('GRUP') or '',
            'champ': esp.findtext('CHAMP') or '',
            'edid': esp.findtext('EDID') or '',
            'orig_sha256': _sha256_text(orig),
            'original': orig,
            'current_translation': row.get('translation', ''),
            'proposed_translation': '',
            'reason': row.get('reason', ''),
            'decision': '',
        }, ensure_ascii=False))
    out_path.write_text('\n'.join(lines) + ('\n' if lines else ''), encoding='utf-8')
    print(f'Exported {len(lines)} review item(s) -> {out_path}')


def cmd_import_review(tool, args) -> None:
    """Import reviewed JSONL decisions, re-validate every text, and update state/out (P1.15, E3)."""
    work_dir = Path(args.work).resolve()
    in_path = Path(args.input).resolve()
    author = str(getattr(args, 'author', 'editor') or 'editor')
    if not in_path.is_file():
        tool._modern_fail(2, f'ARGUMENT ERROR: review input file not found: {in_path}')

    manifest, registry, esps = agent_queue._load_project_context(tool, work_dir)
    state = ProjectState(work_dir)
    state.init_schema(
        source_xml_sha256=manifest['source_xml_sha256'],
        mod_xml=str(Path(manifest['mod_xml']).resolve()),
        total_esps=len(esps),
    )

    idx_to_output: dict[int, tuple[str, str]] = {}
    for rel, entry in registry['outputs'].items():
        chunk = entry.get('chunk') or Path(rel).stem
        for idx in entry['expected_indices']:
            idx_to_output[int(idx)] = (rel, chunk)

    accepted: dict[int, dict[str, Any]] = {}
    resolved_indices: set[int] = set()
    touched_outputs: set[str] = set()

    for line_no, line in enumerate(in_path.read_text(encoding='utf-8').splitlines(), 1):
        if not line.strip():
            continue
        row = json.loads(line)
        if row.get('source_xml_sha256') and row['source_xml_sha256'] != manifest['source_xml_sha256']:
            tool._modern_fail(6, f'INCOMPATIBLE WORK: line {line_no} belongs to a different source_xml_sha256')
        idx = int(row['idx'])
        orig = esps[idx].findtext('ORIGINAL') or ''
        if row.get('orig_sha256') != _sha256_text(orig):
            tool._modern_fail(6, f'INCOMPATIBLE WORK: original text mismatch at idx {idx}')
        new_text = str(row.get('proposed_translation') or row.get('current_translation') or '')
        rec_errs, rec_warns = tool._validate_record_translation(esps[idx], new_text)
        if rec_errs:
            tool._modern_fail(
                3,
                f'VALIDATION ERROR: cannot accept review decision for idx {idx}; structural errors remain: {", ".join(rec_errs)}',
            )
        output_rel, chunk = idx_to_output.get(idx, ('out/manual.json', 'manual'))
        accepted[idx] = {
            'chunk': chunk,
            'output_rel': output_rel,
            'orig_sha256': _sha256_text(orig),
            'translation': new_text,
            'warnings': rec_warns,
        }
        resolved_indices.add(idx)
        touched_outputs.add(output_rel)

    if accepted:
        state.record_task_submission(
            task_id=f'review_import_{int(time.time())}',
            accepted=accepted,
            rejected={},
            close_task=True,
            response_sha256=_sha256_text(in_path.read_text(encoding='utf-8')),
        )
        for output_rel in touched_outputs:
            expected_indices = list(registry['outputs'][output_rel]['expected_indices'])
            validated = state.get_validated_records(output_rel)
            if expected_indices and all(i in validated for i in expected_indices):
                tool._write_json_atomic(work_dir / Path(output_rel), {str(i): validated[i] for i in expected_indices})

        # Mark matching rows in reports/review.jsonl as resolved with author & history
        review_path = work_dir / 'reports' / 'review.jsonl'
        if review_path.is_file():
            updated_lines = []
            for line in review_path.read_text(encoding='utf-8').splitlines():
                if not line.strip():
                    continue
                row = json.loads(line)
                if int(row.get('idx', -1)) in resolved_indices:
                    row['previous_translation'] = row.get('translation', '')
                    row['translation'] = accepted[int(row['idx'])]['translation']
                    row['decision'] = 'resolved'
                    row['author'] = author
                updated_lines.append(json.dumps(row, ensure_ascii=False))
            review_path.write_text('\n'.join(updated_lines) + '\n', encoding='utf-8')

    print(f'Imported and validated {len(accepted)} review decision(s) by {author}.')
