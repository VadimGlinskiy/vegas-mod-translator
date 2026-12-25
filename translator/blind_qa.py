"""Blind quality-evaluation sampler and threshold scorer (TASK.md section 9, P3.8)."""
from __future__ import annotations

import json
import math
import random
import xml.etree.ElementTree as ET
from collections import defaultdict
from pathlib import Path
from typing import Any


def _load_json_if_exists(path: Path) -> Any:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None


def _collect_work_special_indices(work_dir: Path | None) -> tuple[set[int], set[int], set[int]]:
    """Return `(template_indices, disputed_indices, auto_indices)` from a work folder."""
    if work_dir is None or not work_dir.is_dir():
        return set(), set(), set()

    template_idx: set[int] = set()
    tpl = _load_json_if_exists(work_dir / 'out' / '_template_auto.json')
    if isinstance(tpl, dict):
        template_idx.update(int(k) for k in tpl if str(k).isdecimal())

    disputed_idx: set[int] = set()
    rev_path = work_dir / 'reports' / 'review.jsonl'
    if rev_path.is_file():
        for line in rev_path.read_text(encoding='utf-8').splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                if isinstance(row, dict) and str(row.get('idx', '')).isdecimal():
                    disputed_idx.add(int(row['idx']))
            except json.JSONDecodeError:
                continue
    conflicts = _load_json_if_exists(work_dir / 'glossary_conflicts.json')
    if isinstance(conflicts, list):
        for item in conflicts:
            if not isinstance(item, dict):
                continue
            for variant in item.get('variants', []):
                for rec in variant.get('records', []):
                    if isinstance(rec, dict) and str(rec.get('idx', '')).isdecimal():
                        disputed_idx.add(int(rec['idx']))

    auto_idx: set[int] = set()
    for fname in ('_bdd_auto.json', '_tm_auto.json'):
        data = _load_json_if_exists(work_dir / 'out' / fname)
        if isinstance(data, dict):
            auto_idx.update(int(k) for k in data if str(k).isdecimal())

    return template_idx, disputed_idx, auto_idx


def build_blind_qa_sample(
    tool,
    *,
    xml_a: Path,
    xml_b: Path,
    out_dir: Path,
    work_b: Path | None = None,
    seed: int = 42,
    min_per_type: int = 50,
    auto_sample_percent: float = 5.0,
) -> dict[str, Any]:
    """Generate a deterministic, blind A-vs-B review sample per TASK.md section 9."""
    esps_a = ET.parse(xml_a).getroot().findall('ESP')
    esps_b = ET.parse(xml_b).getroot().findall('ESP')
    if len(esps_a) != len(esps_b):
        raise ValueError(f'XML record count mismatch: {len(esps_a)} != {len(esps_b)}')

    rng = random.Random(seed)
    by_stage: dict[str, list[int]] = defaultdict(list)
    for idx, (ea, eb) in enumerate(zip(esps_a, esps_b)):
        orig_a = ea.findtext('ORIGINAL') or ''
        orig_b = eb.findtext('ORIGINAL') or ''
        if orig_a != orig_b:
            raise ValueError(f'ORIGINAL text mismatch at idx {idx}')
        g = ea.findtext('GRUP') or ''
        c = ea.findtext('CHAMP') or ''
        s_a = ea.findtext('STATUS') or ''
        if s_a == '-1' or g == 'TES4' or (g in ('SCPT', 'QUST', 'INFO') and c == 'SCTX'):
            continue
        ta = (ea.findtext('TRADUIT') or '').strip()
        tb = (eb.findtext('TRADUIT') or '').strip()
        if not ta and not tb:
            continue
        stage = tool._estimate_model_stage(g, c)
        by_stage[stage].append(idx)

    template_idx, disputed_idx, auto_idx = _collect_work_special_indices(work_b)
    reasons_by_idx: dict[int, list[str]] = defaultdict(list)

    # 1. Stratified sample per record type (min_per_type or all if fewer)
    for stage in sorted(by_stage):
        pool = list(by_stage[stage])
        take = min(min_per_type, len(pool))
        chosen = sorted(rng.sample(pool, take)) if take < len(pool) else pool
        for idx in chosen:
            reasons_by_idx[idx].append(f'stratified:{stage}')

    # 2. 100% of template hits and disputed cases
    for idx in sorted(template_idx):
        if 0 <= idx < len(esps_a):
            reasons_by_idx[idx].append('template_hit')
    for idx in sorted(disputed_idx):
        if 0 <= idx < len(esps_a):
            reasons_by_idx[idx].append('disputed')

    # 3. 5% (deterministic seed) of auto-accepted BDD/TM rows
    auto_pool = sorted(idx for idx in auto_idx if 0 <= idx < len(esps_a))
    if auto_pool and auto_sample_percent > 0:
        auto_take = max(1, math.ceil(len(auto_pool) * (auto_sample_percent / 100.0)))
        auto_take = min(auto_take, len(auto_pool))
        for idx in sorted(rng.sample(auto_pool, auto_take)):
            reasons_by_idx[idx].append('auto_sample')

    selected_indices = sorted(reasons_by_idx.keys())
    rng.shuffle(selected_indices)

    out_dir.mkdir(parents=True, exist_ok=True)
    sample_rows = []
    key_map: dict[str, dict[str, str]] = {}
    md_lines = [
        '# Blind QA Review Sample',
        '',
        f'- Total items: **{len(selected_indices)}** (seed=`{seed}`)',
        '- Rate each item blindly in `blind_sample.jsonl` (`winner`: `"1"`, `"2"`, or `"tie"`; set `option_*_critical` / `option_*_major_edit` booleans).',
        '',
    ]

    for pos, idx in enumerate(selected_indices, 1):
        sample_id = f'S{pos:04d}'
        ea, eb = esps_a[idx], esps_b[idx]
        ta = ea.findtext('TRADUIT') or ''
        tb = eb.findtext('TRADUIT') or ''
        swap = rng.choice((False, True))
        opt1, opt2 = (tb, ta) if swap else (ta, tb)
        key_map[sample_id] = {
            'idx': str(idx),
            'option_1': 'B' if swap else 'A',
            'option_2': 'A' if swap else 'B',
        }
        g = ea.findtext('GRUP') or ''
        c = ea.findtext('CHAMP') or ''
        edid = ea.findtext('EDID') or ''
        orig = ea.findtext('ORIGINAL') or ''
        stage = tool._estimate_model_stage(g, c)
        reasons = reasons_by_idx[idx]
        row = {
            'sample_id': sample_id,
            'idx': idx,
            'grup': g,
            'champ': c,
            'edid': edid,
            'stage': stage,
            'reasons': reasons,
            'original': orig,
            'option_1': opt1,
            'option_2': opt2,
            'option_1_critical': False,
            'option_2_critical': False,
            'option_1_major_edit': False,
            'option_2_major_edit': False,
            'winner': '',
            'notes': '',
        }
        sample_rows.append(row)
        md_lines.extend([
            f'## {sample_id} — `{g}.{c}` `{edid}` ({stage}; {", ".join(reasons)})',
            f'- **ORIG:** {orig}',
            f'- **Option 1:** {opt1}',
            f'- **Option 2:** {opt2}',
            '',
        ])

    sample_jsonl = out_dir / 'blind_sample.jsonl'
    sample_md = out_dir / 'blind_sample.md'
    key_json = out_dir / 'blind_key.json'

    sample_jsonl.write_text(
        '\n'.join(json.dumps(r, ensure_ascii=False) for r in sample_rows) + ('\n' if sample_rows else ''),
        encoding='utf-8',
    )
    sample_md.write_text('\n'.join(md_lines), encoding='utf-8')
    key_payload = {
        'schema_version': 1,
        'seed': seed,
        'xml_a': str(xml_a.resolve()),
        'xml_b': str(xml_b.resolve()),
        'total_items': len(sample_rows),
        'counts_by_stage': {s: sum(1 for r in sample_rows if r['stage'] == s) for s in sorted({r['stage'] for r in sample_rows})},
        'template_hits_included': sum(1 for r in sample_rows if 'template_hit' in r['reasons']),
        'disputed_included': sum(1 for r in sample_rows if 'disputed' in r['reasons']),
        'auto_sample_included': sum(1 for r in sample_rows if 'auto_sample' in r['reasons']),
        'mapping': key_map,
    }
    key_json.write_text(json.dumps(key_payload, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return {
        'sample_jsonl': str(sample_jsonl),
        'sample_md': str(sample_md),
        'key_json': str(key_json),
        'total_items': len(sample_rows),
        'counts_by_stage': key_payload['counts_by_stage'],
        'template_hits_included': key_payload['template_hits_included'],
        'disputed_included': key_payload['disputed_included'],
        'auto_sample_included': key_payload['auto_sample_included'],
    }


def score_blind_qa(
    *,
    sample_jsonl: Path,
    key_json: Path,
    review_time_a_min: float | None = None,
    review_time_b_min: float | None = None,
) -> dict[str, Any]:
    """Unblind reviewer annotations and evaluate TASK.md section 9 promotion thresholds."""
    key_data = json.loads(key_json.read_text(encoding='utf-8'))
    mapping = key_data['mapping']

    checked = 0
    critical = {'A': 0, 'B': 0}
    major_edit = {'A': 0, 'B': 0}
    wins = {'A': 0, 'B': 0, 'tie': 0}
    template_critical_b = 0
    disputed_critical_b = 0

    for line in sample_jsonl.read_text(encoding='utf-8').splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        sid = row['sample_id']
        if sid not in mapping:
            raise ValueError(f'Unknown sample_id {sid!r} not in {key_json}')
        m = mapping[sid]
        opt1_var = m['option_1']
        opt2_var = m['option_2']
        checked += 1

        if row.get('option_1_critical'):
            critical[opt1_var] += 1
            if opt1_var == 'B' and 'template_hit' in row.get('reasons', []):
                template_critical_b += 1
            if opt1_var == 'B' and 'disputed' in row.get('reasons', []):
                disputed_critical_b += 1
        if row.get('option_2_critical'):
            critical[opt2_var] += 1
            if opt2_var == 'B' and 'template_hit' in row.get('reasons', []):
                template_critical_b += 1
            if opt2_var == 'B' and 'disputed' in row.get('reasons', []):
                disputed_critical_b += 1
        if row.get('option_1_major_edit'):
            major_edit[opt1_var] += 1
        if row.get('option_2_major_edit'):
            major_edit[opt2_var] += 1

        w = str(row.get('winner') or '').strip().lower()
        if w == '1':
            wins[opt1_var] += 1
        elif w == '2':
            wins[opt2_var] += 1
        elif w == 'tie':
            wins['tie'] += 1

    if checked == 0:
        raise ValueError('No reviewed rows found in blind sample')

    rate_a = (major_edit['A'] / checked) * 100.0
    rate_b = (major_edit['B'] / checked) * 100.0
    delta_pp = round(rate_b - rate_a, 2)
    crit_per_100_a = round((critical['A'] / checked) * 100.0, 2)
    crit_per_100_b = round((critical['B'] / checked) * 100.0, 2)

    failures = []
    if critical['B'] > 0:
        failures.append(f"B has {critical['B']} critical error(s) (threshold: 0)")
    if delta_pp > 2.0:
        failures.append(f'B major-edit rate exceeds A by {delta_pp:.2f} pp (threshold: <= 2.00 pp)')
    time_delta_pct = None
    if review_time_a_min is not None and review_time_b_min is not None and review_time_a_min > 0:
        time_delta_pct = round(((review_time_b_min - review_time_a_min) / review_time_a_min) * 100.0, 2)
        if time_delta_pct > 10.0:
            failures.append(f'B review time increased by {time_delta_pct:.2f}% (threshold: <= 10.00%)')

    return {
        'schema_version': 1,
        'checked_items': checked,
        'critical_errors': critical,
        'critical_per_100': {'A': crit_per_100_a, 'B': crit_per_100_b},
        'major_edit_count': major_edit,
        'major_edit_rate_pct': {'A': round(rate_a, 2), 'B': round(rate_b, 2)},
        'major_edit_delta_pp': delta_pp,
        'review_time_delta_pct': time_delta_pct,
        'wins': wins,
        'template_critical_errors_b': template_critical_b,
        'disputed_critical_errors_b': disputed_critical_b,
        'passed_threshold': len(failures) == 0,
        'threshold_failures': failures,
    }
