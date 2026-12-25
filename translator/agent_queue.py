"""File-based agent task queue: next-task, submit-task, and progress --json (A1-A3, FR-03a)."""
from __future__ import annotations

import hashlib
import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from translator.state import ProjectState
from translator.transport import (
    detect_transport_corruption,
    loads_strict_json,
    normalize_prose_outside_markers,
    protect_text,
    restore_text,
)

BASE_1C_RULES = (
    'EN->RU (1C Oblivion, cp1251). Переведи только targets; context только для чтения. '
    'Сохрани смысл, числа, отрицания и все маркеры ([[T0]], [[P1]]) в том же порядке. '
    'Без ё/Ё/«»/—/–/… и пробелов перед !/?. '
    'Ответ: JSON {"task_id":"<id>","translations":{"1":"..."}}.'
)


def build_base_rules(tool) -> str:
    game_label = getattr(tool, 'GAME_LABEL', '1C Oblivion')
    enc = 'cp1251' if getattr(tool, 'CP1251', True) else 'UTF-8'
    forb = getattr(tool, 'FORBIDDEN_GLYPHS', set('ёЁ«»—–…“”‘’'))
    forb_str = ''.join(sorted(forb)) if forb else ''
    glyph_clause = f'Без {forb_str} и пробелов перед !/?. ' if forb_str else 'Без пробелов перед !/?. '
    return (
        f'EN->RU ({game_label}, {enc}). Переведи только targets; context только для чтения. '
        f'Сохрани смысл, числа, отрицания и все маркеры ([[T0]], [[P1]]) в том же порядке. '
        f'{glyph_clause}'
        'Ответ: JSON {"task_id":"<id>","translations":{"1":"..."}}.'
    )

KIND_RULES = {
    'status_review': 'Проверь старый перевод (STATUS=80/98) и верни исправленный 1C-вариант.',
    'entity': 'Названия сущностей, локаций, предметов и имен в стиле 1С.',
    'script': 'Только текст сообщений/кнопок скрипта; формат и маркеры без изменений.',
    'quest': 'Журнал квеста: строго нейтральный род игрока, стиль 1С.',
    'book': 'Книга: литературный русский 1С, маркеры HTML-тегов 1-в-1.',
    'dialogue': 'Диалог: на «ты» (если не группа), нейтральный род игрока, учитывай говорящего.',
    'manual': 'Особое поле: сохрани маркеры и формат.',
}


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _load_project_context(tool, work_dir: Path) -> tuple[dict, dict, list]:
    manifest_path = work_dir / 'manifest.json'
    if not manifest_path.is_file():
        tool._modern_fail(6, f'INCOMPATIBLE WORK: project manifest is missing: {manifest_path}')
    try:
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as ex:
        tool._modern_fail(6, f'INCOMPATIBLE WORK: cannot read manifest {manifest_path}: {ex}')
    if not isinstance(manifest, dict) or not isinstance(manifest.get('chunks'), dict):
        tool._modern_fail(6, f'INCOMPATIBLE WORK: manifest has no valid chunk plan: {manifest_path}')
    try:
        registry = tool._read_output_registry(work_dir)
    except SystemExit as ex:
        tool._modern_fail(6, str(ex))
    if registry is None:
        tool._modern_fail(6, f'INCOMPATIBLE WORK: output registry is missing from {work_dir}')
    backup = work_dir / 'orig_backup.xml'
    try:
        esps = ET.parse(backup).getroot().findall('ESP')
    except (OSError, ET.ParseError) as ex:
        tool._modern_fail(6, f'INCOMPATIBLE WORK: cannot read source backup {backup}: {ex}')
    return manifest, registry, esps


def _ordered_work_units(manifest: dict, registry: dict) -> list[dict[str, Any]]:
    """Return ordered units according to FR-02 stage order."""
    outputs = registry['outputs']
    units: list[dict[str, Any]] = []

    if 'out/status_fixes.json' in outputs and outputs['out/status_fixes.json']['expected_indices']:
        units.append({
            'kind': 'status_review',
            'chunk': 'status_fixes',
            'output_rel': 'out/status_fixes.json',
            'expected_indices': list(outputs['out/status_fixes.json']['expected_indices']),
        })

    stage_order = ('entity', 'script', 'quest', 'book', 'dialogue')
    chunks = manifest.get('chunks', {})
    for stage in stage_order:
        for chunk_name, info in chunks.items():
            if info.get('type') != stage:
                continue
            rel = f'out/{chunk_name}.json'
            if rel in outputs and outputs[rel]['expected_indices']:
                units.append({
                    'kind': stage,
                    'chunk': chunk_name,
                    'output_rel': rel,
                    'expected_indices': list(outputs[rel]['expected_indices']),
                })

    if 'out/manual.json' in outputs and outputs['out/manual.json']['expected_indices']:
        units.append({
            'kind': 'manual',
            'chunk': 'manual',
            'output_rel': 'out/manual.json',
            'expected_indices': list(outputs['out/manual.json']['expected_indices']),
        })
    return units


def _select_relevant_terms(tool, work_dir: Path, haystack: str, db_path: Path | None = None) -> dict[str, str]:
    if not haystack:
        return {}
    hay_lower = haystack.lower()
    terms: dict[str, str] = {}
    seen_lower: set[str] = set()

    # 1. Mod's locked glossary.json has highest priority.
    gpath = work_dir / 'glossary.json'
    if gpath.is_file():
        try:
            mod_gloss = json.loads(gpath.read_text(encoding='utf-8'))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            mod_gloss = {}
        for ol, info in mod_gloss.items():
            if len(ol) >= 3 and ol in hay_lower:
                if re.search(r'(?<!\w)' + re.escape(ol) + r'(?!\w)', hay_lower):
                    terms[info['orig']] = info['ru']
                    seen_lower.add(ol)

    # 2. Supplement with relevant 1C BDD lore terms present in this task (read-only, never creates DB).
    if db_path is not None and db_path.is_file():
        _, _, bdd_terms = tool._load_bdd_dicts(db_path, need=('terms',), readonly=True, allow_create=False)
        for ol, (orig, trad, _grup) in bdd_terms.items():
            if ol not in seen_lower and (len(ol) >= 6 or ' ' in ol) and ol in hay_lower:
                if re.search(r'(?<!\w)' + re.escape(ol) + r'(?!\w)', hay_lower):
                    terms[orig] = trad
                    seen_lower.add(ol)

    return terms


def _build_dialogue_scene_lookup(esps: list, expected_set: set[int]) -> dict[int, dict[str, Any]]:
    """Map each dialogue target idx to its isolated DIAL scene (header + ordered rows)."""
    scenes = []
    current = None
    for idx, esp in enumerate(esps):
        g = esp.findtext('GRUP') or ''
        c = esp.findtext('CHAMP') or ''
        if g == 'DIAL' and c == 'FULL':
            if current is not None:
                scenes.append(current)
            current = {'scene_idx': idx, 'rows': [idx]}
        elif g == 'INFO' and c in ('NAM1', 'NAME', 'RNAM', 'FULL', 'SCTX') and current is not None:
            current['rows'].append(idx)
    if current is not None:
        scenes.append(current)

    by_idx: dict[int, dict[str, Any]] = {}
    for scene in scenes:
        if any(i in expected_set for i in scene['rows']):
            for i in scene['rows']:
                if i in expected_set:
                    by_idx[i] = scene
    return by_idx


def _is_output_copy_current(tool, work_dir: Path, manifest: dict) -> bool:
    output_xml = manifest.get('output_xml')
    output_sha = manifest.get('output_xml_sha256')
    output_inputs = manifest.get('output_inputs_sha256')
    if not output_xml or not output_sha or not output_inputs:
        return False
    out_path = Path(output_xml)
    if not out_path.is_file():
        return False
    return (
        tool._sha256_file(out_path) == output_sha
        and tool._outputs_sha256(work_dir) == output_inputs
    )


def _get_validated_map(tool, work_dir: Path, esps: list, registry: dict, state: ProjectState) -> tuple[dict[int, str], dict, str]:
    """Merge validated translations from out/*.json and state/project.sqlite."""
    try:
        valid_from_files, invalid_by_file, _ = tool._load_validated_outputs(work_dir, esps, registry=registry)
        output_error = ''
    except SystemExit as ex:
        valid_from_files, invalid_by_file = {}, {}
        output_error = str(ex)
    merged = dict(valid_from_files)
    for idx, text in state.get_validated_records().items():
        merged.setdefault(idx, text)
    # Also resolve duplicates on top of combined validated records when no output error
    if not output_error:
        owners = {idx: 'validated' for idx in merged}
        try:
            merged = tool._resolve_duplicate_outputs(work_dir, merged, owners, registry['project']['total_esps'])
        except SystemExit as ex:
            output_error = str(ex)
    return merged, invalid_by_file, output_error


def _enrich_task_context(
    tool,
    work_dir: Path,
    unit: dict[str, Any],
    selected: list[int],
    esps: list,
    valid_merged: dict[int, str],
    base_context: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Attach stage-specific read-only context without leaking unrelated scenes or future stages."""
    ctx = list(base_context)
    kind = unit['kind']

    if kind == 'quest':
        q_titles = {
            (e.findtext('ID') or ''): (valid_merged.get(i) or e.findtext('TRADUIT') or e.findtext('ORIGINAL') or '')
            for i, e in enumerate(esps)
            if e.findtext('GRUP') == 'QUST' and e.findtext('CHAMP') == 'FULL'
        }
        seen_edids: set[str] = set()
        for idx in selected:
            esp = esps[idx]
            edid = esp.findtext('EDID') or ''
            if not edid or edid in seen_edids:
                continue
            seen_edids.add(edid)
            title = q_titles.get(esp.findtext('ID') or '', '')
            # Up to 2 preceding verified stages of this same quest (never future stages)
            prev_stages = []
            for p_idx in range(idx):
                pe = esps[p_idx]
                if pe.findtext('GRUP') == 'QUST' and pe.findtext('CHAMP') == 'CNAM' and (pe.findtext('EDID') or '') == edid:
                    ru = valid_merged.get(p_idx) or (pe.findtext('TRADUIT') or '').strip()
                    if ru:
                        prev_stages.append(ru)
            if title or prev_stages:
                ctx.append({
                    'role': 'quest_context',
                    'edid': edid,
                    'quest_title': title,
                    'previous_stages': prev_stages[-2:],
                })

    elif kind == 'book':
        refs_path = work_dir / 'chunks' / f"{unit['chunk']}_1c_refs.json"
        if refs_path.is_file():
            try:
                refs = json.loads(refs_path.read_text(encoding='utf-8'))
            except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                refs = {}
            if isinstance(refs, dict):
                for pos, idx in enumerate(selected, 1):
                    ref = refs.get(str(idx))
                    if isinstance(ref, dict) and ref.get('ru'):
                        ctx.append({
                            'role': '1c_book_ref',
                            'for_target': str(pos),
                            'match': ref.get('match', ''),
                            'edid': ref.get('edid', ''),
                            'ru_1c': ref['ru'],
                        })

    elif kind == 'dialogue':
        notes_path = work_dir / 'state' / 'plot_notes.json'
        if notes_path.is_file():
            try:
                notes = json.loads(notes_path.read_text(encoding='utf-8'))
            except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                notes = {}
            quests_map = notes.get('quests') if isinstance(notes, dict) else None
            if isinstance(quests_map, dict) and quests_map:
                # Match only quests referenced in COMMENTAIRE of the selected lines
                mentioned = set()
                for idx in selected:
                    comm = tool.strip_noisy_comm(esps[idx].findtext('COMMENTAIRE') or '')
                    mq = re.search(r'Quest\s*:\s*([^|]+)', comm)
                    if mq:
                        q_raw = tool._short_quest(mq.group(1)).lower()
                        for q_edid, stages in quests_map.items():
                            q_title = (stages[0].get('title') or '').lower() if stages else ''
                            if q_edid.lower() in q_raw or (q_title and q_title in q_raw):
                                mentioned.add(q_edid)
                for q_edid in sorted(mentioned):
                    stages = quests_map[q_edid]
                    ctx.append({
                        'role': 'quest_plot_summary',
                        'quest_edid': q_edid,
                        'quest_title': stages[0].get('title', '') if stages else '',
                        'stages': [st.get('text', '') for st in stages[:5]],
                    })

    return ctx


def _adjacent_sctx(tool, esps: list, idx: int) -> str:
    """Return compact meaningful SCTX immediately following an INFO.NAM1 record, if any."""
    if idx + 1 < len(esps):
        nxt = esps[idx + 1]
        if nxt.findtext('GRUP') == 'INFO' and nxt.findtext('CHAMP') == 'SCTX':
            return tool._meaningful_sctx(nxt.findtext('ORIGINAL') or '')
    return ''


DEFAULT_MAX_ROWS_BY_KIND: dict[str, int] = {
    'entity': 100,
    'script': 30,
    'quest': 24,
    'dialogue': 45,
    'book': 4,
    'status_review': 32,
    'manual': 32,
}


def _queue_settings_path(work_dir: Path) -> Path:
    return work_dir / 'state' / 'queue_settings.json'


def _load_queue_settings(work_dir: Path) -> dict[str, Any]:
    path = _queue_settings_path(work_dir)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return {}


def _resolve_queue_settings(tool, work_dir: Path, args, kind: str) -> dict[str, Any]:
    saved = _load_queue_settings(work_dir)
    changed = False

    arg_pack = getattr(args, 'pack_scenes', None)
    if arg_pack is not None:
        pack_scenes = bool(arg_pack)
        if saved.get('pack_scenes') != pack_scenes:
            saved['pack_scenes'] = pack_scenes
            changed = True
    else:
        pack_scenes = bool(saved.get('pack_scenes', False))

    arg_ctx = getattr(args, 'context_tokens', None)
    if arg_ctx is not None:
        context_tokens = max(2048, int(arg_ctx))
        if saved.get('context_tokens') != context_tokens:
            saved['context_tokens'] = context_tokens
            changed = True
    else:
        context_tokens = int(saved.get('context_tokens', 8192) or 8192)

    arg_rows = getattr(args, 'max_rows', None)
    if arg_rows is not None:
        max_rows = max(1, int(arg_rows))
        if saved.get('max_rows') != max_rows:
            saved['max_rows'] = max_rows
            changed = True
    elif isinstance(saved.get('max_rows'), int) and saved['max_rows'] > 0:
        max_rows = int(saved['max_rows'])
    else:
        max_rows = DEFAULT_MAX_ROWS_BY_KIND.get(kind, 32)

    if changed:
        _queue_settings_path(work_dir).parent.mkdir(parents=True, exist_ok=True)
        tool._write_json_atomic(_queue_settings_path(work_dir), saved)

    return {
        'pack_scenes': pack_scenes,
        'context_tokens': context_tokens,
        'max_rows': max_rows,
    }


def _pack_next_batch(
    tool,
    unit: dict[str, Any],
    remaining: list[int],
    esps: list,
    *,
    context_tokens: int,
    max_rows: int,
    pack_scenes: bool = False,
    valid_merged: dict[int, str] | None = None,
) -> tuple[list[int], list[dict[str, Any]]]:
    """Select the next batch of target indices and read-only scene context within window budget."""
    cfg = tool._estimate_config(None)
    cfg['context_tokens'] = context_tokens
    eff_out = min(cfg['max_output_tokens'], (context_tokens * 1600) // 4096) if 4096 <= context_tokens < 8192 else cfg['max_output_tokens']
    capacity = max(256, context_tokens - eff_out - cfg['reserve_tokens'] - cfg['prompt_tokens'])
    limit_rows = max(1, max_rows)
    merged = valid_merged or {}

    if unit['kind'] == 'dialogue':
        scene_lookup = _build_dialogue_scene_lookup(esps, set(unit['expected_indices']))
        if pack_scenes:
            # Group remaining indices into ordered scene groups so small scenes are never split.
            scene_groups: list[tuple[dict[str, Any] | None, list[int]]] = []
            group_pos: dict[int, int] = {}
            for idx in remaining:
                sc = scene_lookup.get(idx)
                sc_key = sc['scene_idx'] if sc is not None else -idx - 1
                if sc_key in group_pos:
                    scene_groups[group_pos[sc_key]][1].append(idx)
                else:
                    group_pos[sc_key] = len(scene_groups)
                    scene_groups.append((sc, [idx]))

            selected: list[int] = []
            used_in = used_out = 0
            for sc, rows in scene_groups:
                sc_in = 0
                sc_out = 0
                for idx in rows:
                    text = esps[idx].findtext('ORIGINAL') or ''
                    _, high_in = tool._token_bounds(text)
                    sc_in += high_in + 12
                    sc_out += tool._output_token_estimate(text, upper=True)
                fits_current = (
                    len(selected) + len(rows) <= limit_rows
                    and used_in + sc_in <= capacity
                    and used_out + sc_out <= eff_out
                )
                if fits_current:
                    selected.extend(rows)
                    used_in += sc_in
                    used_out += sc_out
                    continue
                if selected:
                    # Defer this whole scene to the next batch (0 split!).
                    break
                # Single scene larger than one batch: take as many rows as fit (at least 1).
                for idx in rows:
                    text = esps[idx].findtext('ORIGINAL') or ''
                    _, high_in = tool._token_bounds(text)
                    row_in = high_in + 12
                    row_out = tool._output_token_estimate(text, upper=True)
                    if selected and (len(selected) >= limit_rows or used_in + row_in > capacity or used_out + row_out > eff_out):
                        break
                    selected.append(idx)
                    used_in += row_in
                    used_out += row_out
                break

            context_rows: list[dict[str, Any]] = []
            selected_set = set(selected)
            seen_headers: set[int] = set()
            # If the first selected scene is a continuation of a split scene, attach up to 2 previous lines.
            first_scene = scene_lookup.get(selected[0]) if selected else None
            if first_scene is not None and selected[0] in first_scene['rows']:
                first_pos = first_scene['rows'].index(selected[0])
                h_idx = first_scene['scene_idx']
                preceding = [
                    i for i in first_scene['rows'][:first_pos]
                    if i != h_idx and (esps[i].findtext('CHAMP') or '') in ('NAM1', 'NAME', 'RNAM', 'FULL')
                ][-2:]
                for pidx in preceding:
                    meta = tool._compact_meta(tool.strip_noisy_comm(esps[pidx].findtext('COMMENTAIRE') or ''))
                    prev_entry: dict[str, Any] = {
                        'role': 'previous_line',
                        'edid': esps[h_idx].findtext('EDID') or '',
                        'speaker': meta,
                        'orig': esps[pidx].findtext('ORIGINAL') or '',
                    }
                    if pidx in merged:
                        prev_entry['trad'] = merged[pidx]
                    context_rows.append(prev_entry)
            for idx in selected:
                sc = scene_lookup.get(idx)
                if sc is None:
                    continue
                header_idx = sc['scene_idx']
                if header_idx not in selected_set and header_idx not in seen_headers:
                    seen_headers.add(header_idx)
                    orig_h = (esps[header_idx].findtext('ORIGINAL') or '').strip()
                    if orig_h:
                        context_rows.append({
                            'role': 'scene_header',
                            'edid': esps[header_idx].findtext('EDID') or '',
                            'orig': orig_h,
                            'trad': merged.get(header_idx) or esps[header_idx].findtext('TRADUIT') or '',
                        })
            return selected, context_rows
        first_idx = remaining[0]
        scene = scene_lookup.get(first_idx)
        if scene is not None:
            # Restrict batch strictly to this single DIAL scene (no cross-scene leakage!)
            scene_remaining = [i for i in scene['rows'] if i in set(remaining)]
            selected: list[int] = []
            used_in = used_out = 0
            for idx in scene_remaining:
                text = esps[idx].findtext('ORIGINAL') or ''
                _, high_in = tool._token_bounds(text)
                row_in = high_in + 12
                row_out = tool._output_token_estimate(text, upper=True)
                if selected and (len(selected) >= limit_rows or used_in + row_in > capacity or used_out + row_out > eff_out):
                    break
                selected.append(idx)
                used_in += row_in
                used_out += row_out

            # Build read-only context from THIS scene only: non-target header + up to 2 preceding lines
            context_rows: list[dict[str, Any]] = []
            first_pos = scene['rows'].index(selected[0])
            header_idx = scene['scene_idx']
            if header_idx not in selected and (esps[header_idx].findtext('ORIGINAL') or '').strip():
                context_rows.append({
                    'role': 'scene_header',
                    'grup': 'DIAL',
                    'orig': esps[header_idx].findtext('ORIGINAL') or '',
                    'trad': merged.get(header_idx) or esps[header_idx].findtext('TRADUIT') or '',
                })
            # Up to 2 preceding INFO.NAM1 lines in the same scene
            preceding = [
                i for i in scene['rows'][:first_pos]
                if i != header_idx and (esps[i].findtext('CHAMP') or '') in ('NAM1', 'NAME', 'RNAM', 'FULL')
            ][-2:]
            for pidx in preceding:
                meta = tool._compact_meta(tool.strip_noisy_comm(esps[pidx].findtext('COMMENTAIRE') or ''))
                prev_entry = {
                    'role': 'previous_line',
                    'speaker': meta,
                    'orig': esps[pidx].findtext('ORIGINAL') or '',
                }
                if pidx in merged:
                    prev_entry['trad'] = merged[pidx]
                context_rows.append(prev_entry)
            return selected, context_rows

    # Flat stage packing (entity, script, quest, book, status_review, manual)
    selected = []
    used_in = used_out = 0
    for idx in remaining:
        text = esps[idx].findtext('ORIGINAL') or ''
        _, high_in = tool._token_bounds(text)
        row_in = high_in + 12
        row_out = tool._output_token_estimate(text, upper=True)
        if selected and (len(selected) >= limit_rows or used_in + row_in > capacity or used_out + row_out > eff_out):
            break
        selected.append(idx)
        used_in += row_in
        used_out += row_out
    return selected, []


def build_progress_snapshot(
    tool,
    work_dir: Path,
    *,
    chunk_name: str | None = None,
    loaded: tuple[dict[str, Any], dict[str, Any], list, ProjectState] | None = None,
) -> dict[str, Any]:
    if loaded is not None:
        manifest, registry, esps, state = loaded
    else:
        manifest, registry, esps = _load_project_context(tool, work_dir)
        state = ProjectState(work_dir)
    valid_merged, invalid_by_file, output_error = _get_validated_map(tool, work_dir, esps, registry, state)

    chunk_statuses = {
        name: tool._chunk_completion(work_dir, name, esps=esps, registry=registry)
        for name in manifest['chunks']
    }
    plan = manifest.get('translation_plan') if isinstance(manifest.get('translation_plan'), dict) else {}
    required_indices = plan.get('required_indices', [])
    uncovered = plan.get('uncovered_fields', [])
    if not isinstance(required_indices, list) or any(isinstance(i, bool) or not str(i).isdecimal() for i in required_indices):
        tool._modern_fail(6, 'INCOMPATIBLE WORK: required index list is invalid in project manifest.')

    status_indices = set()
    status_issues_path = work_dir / 'status_issues.json'
    if status_issues_path.is_file():
        status_rows = json.loads(status_issues_path.read_text(encoding='utf-8'))
        status_indices = {row['idx'] for row in status_rows if isinstance(row, dict) and isinstance(row.get('idx'), int)}

    pending_status = sorted(idx for idx in status_indices if idx not in valid_merged)
    pending_uncovered = [
        row for row in uncovered
        if isinstance(row, dict) and str(row.get('idx', '')).isdecimal() and int(row['idx']) not in valid_merged
    ]
    pending_required = sorted({
        *(int(idx) for idx in required_indices if int(idx) not in valid_merged),
        *(int(row['idx']) for row in pending_uncovered),
    })

    try:
        pending_reviews = tool._read_pending_review_entries(work_dir)
        review_error = ''
    except ValueError as ex:
        pending_reviews = []
        review_error = str(ex)

    units = _ordered_work_units(manifest, registry)
    ready_units = [
        u for u in units
        if any(idx not in valid_merged for idx in u['expected_indices'])
    ]
    open_task = state.get_open_task()

    blocked_reasons = []
    if output_error:
        blocked_reasons.append(output_error)
    if review_error:
        blocked_reasons.append(review_error)
    blocked_count = len(blocked_reasons) + sum(len(v) for v in invalid_by_file.values())
    review_count = len(pending_reviews)
    pending_count = len(pending_required)
    ready_count = len(ready_units)

    if blocked_count > 0:
        stage = 'blocked'
        stop_reason = blocked_reasons[0] if blocked_reasons else 'invalid_records_in_outputs'
        next_action = {'action': 'fix-work', 'work': str(work_dir)}
    elif review_count > 0 and pending_count == 0:
        stage = 'review'
        stop_reason = 'mandatory_review_pending'
        next_action = {'action': 'review', 'work': str(work_dir), 'review_file': str(work_dir / 'reports' / 'review.jsonl')}
    elif open_task is not None and Path(open_task['task_file']).is_file():
        stage = open_task['kind']
        stop_reason = None
        next_action = {
            'action': 'submit-task',
            'work': str(work_dir),
            'task_id': open_task['task_id'],
            'task_file': open_task['task_file'],
        }
    elif pending_count > 0:
        stage = 'status review' if pending_status else (ready_units[0]['kind'] if ready_units else 'translation')
        stop_reason = None
        next_action = {'action': 'next-task', 'work': str(work_dir)}
    else:
        if _is_output_copy_current(tool, work_dir, manifest):
            stage = 'complete'
            stop_reason = None
            next_action = {'action': 'done', 'output_xml': manifest['output_xml']}
        else:
            stage = 'audit and safe assembly'
            stop_reason = None
            next_action = {
                'action': 'apply-output',
                'work': str(work_dir),
                'mod_xml': manifest.get('mod_xml', ''),
            }

    report_candidates = (
        work_dir / 'reports' / 'estimate.json',
        work_dir / 'audit_report.json',
        work_dir / 'reports' / 'summary.json',
        work_dir / 'reports' / 'summary.md',
        work_dir / 'reports' / 'usage.jsonl',
        work_dir / 'reports' / 'review.jsonl',
    )
    reports = [str(p) for p in report_candidates if p.exists()]
    usage_raw = tool._read_usage_summary(work_dir)
    usage_json = {
        'requests': usage_raw['requests'],
        'input_tokens': usage_raw['input_tokens'],
        'cached_tokens': usage_raw['cached_tokens'],
        'output_tokens': usage_raw['output_tokens'],
        'cost_usd': format(usage_raw['cost_usd'], 'f') if usage_raw['cost_known'] and usage_raw['cost_usd'] is not None else None,
        'cost_known': usage_raw['cost_known'] and not usage_raw['corrupt'],
        'corrupt': usage_raw['corrupt'],
    }

    snapshot: dict[str, Any] = {
        'schema_version': 1,
        'mod_xml': manifest.get('mod_xml', ''),
        'source_xml_sha256': manifest.get('source_xml_sha256', ''),
        'stage': stage,
        'ready_count': ready_count,
        'pending_count': pending_count,
        'review_count': review_count,
        'blocked_count': blocked_count,
        'stop_reason': stop_reason,
        'next_action': next_action,
        'usage': usage_json,
        'reports': reports,
        'chunks_summary': {
            'total': len(chunk_statuses),
            'done': sum(item['status'] == 'DONE' for item in chunk_statuses.values()),
            'remaining': sum(item['status'] != 'DONE' for item in chunk_statuses.values()),
        },
    }
    if chunk_name is not None:
        if chunk_name not in chunk_statuses:
            tool._modern_fail(2, f'ARGUMENT ERROR: unknown chunk {chunk_name!r} in {work_dir}')
        snapshot['chunk'] = {'name': chunk_name, **chunk_statuses[chunk_name]}
    return snapshot


def _attach_inline_payload(
    resp: dict[str, Any],
    payload: dict[str, Any],
    *,
    inline_mode: str,
    inline_max_bytes: int,
) -> None:
    if inline_mode not in ('auto', 'always'):
        return
    raw_bytes = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    resp['inline_bytes'] = len(raw_bytes)
    if inline_mode == 'always' or len(raw_bytes) <= inline_max_bytes:
        resp['task_payload'] = payload
    else:
        resp['inline_omitted'] = True


def _issue_next_task(
    tool,
    work_dir: Path,
    args,
    *,
    loaded: tuple[dict[str, Any], dict[str, Any], list, ProjectState] | None = None,
) -> dict[str, Any]:
    if loaded is not None:
        manifest, registry, esps, state = loaded
    else:
        manifest, registry, esps = _load_project_context(tool, work_dir)
        state = ProjectState(work_dir)
        loaded = (manifest, registry, esps, state)
    try:
        state.init_schema(
            source_xml_sha256=manifest['source_xml_sha256'],
            mod_xml=str(Path(manifest['mod_xml']).resolve()),
            total_esps=len(esps),
        )
    except ValueError as ex:
        tool._modern_fail(6, f'INCOMPATIBLE WORK: {ex}')

    inline_mode = str(getattr(args, 'inline', 'off') or 'off')
    inline_max_bytes = max(1024, int(getattr(args, 'inline_max_bytes', 8192) or 8192))

    # Check blockers / reviews first (reusing already-loaded project context!)
    snapshot = build_progress_snapshot(tool, work_dir, loaded=loaded)
    if snapshot['blocked_count'] > 0:
        return {
            'schema_version': 1,
            'state': 'blocked',
            'blocked_count': snapshot['blocked_count'],
            'stop_reason': snapshot['stop_reason'],
            'next_action': snapshot['next_action'],
        }

    # Idempotency: return existing open task if still valid
    open_task = state.get_open_task()
    if open_task is not None:
        task_path = Path(open_task['task_file'])
        if open_task['source_xml_sha256'] == manifest['source_xml_sha256'] and task_path.is_file():
            key_map = json.loads(open_task['key_map_json'])
            resp: dict[str, Any] = {
                'schema_version': 1,
                'state': 'ready',
                'task_id': open_task['task_id'],
                'kind': open_task['kind'],
                'chunk': open_task['chunk'],
                'task_file': str(task_path),
                'target_count': len(key_map),
                'next_action': {
                    'action': 'submit-task',
                    'work': str(work_dir),
                    'task_id': open_task['task_id'],
                },
            }
            if inline_mode in ('auto', 'always'):
                try:
                    existing_payload = json.loads(task_path.read_text(encoding='utf-8'))
                    _attach_inline_payload(resp, existing_payload, inline_mode=inline_mode, inline_max_bytes=inline_max_bytes)
                except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                    resp['inline_omitted'] = True
            return resp

    valid_merged, _, _ = _get_validated_map(tool, work_dir, esps, registry, state)
    units = _ordered_work_units(manifest, registry)
    next_unit = None
    remaining: list[int] = []
    for unit in units:
        rem = [idx for idx in unit['expected_indices'] if idx not in valid_merged]
        if rem:
            next_unit = unit
            remaining = rem
            break

    if next_unit is None:
        if snapshot['review_count'] > 0:
            return {
                'schema_version': 1,
                'state': 'review',
                'review_count': snapshot['review_count'],
                'stop_reason': 'mandatory_review_pending',
                'next_action': snapshot['next_action'],
            }
        return {
            'schema_version': 1,
            'state': 'complete',
            'next_action': snapshot['next_action'],
        }

    q_settings = _resolve_queue_settings(tool, work_dir, args, next_unit['kind'])
    context_tokens = q_settings['context_tokens']
    max_rows = q_settings['max_rows']
    pack_scenes = q_settings['pack_scenes']

    selected, base_context = _pack_next_batch(
        tool,
        next_unit,
        remaining,
        esps,
        context_tokens=context_tokens,
        max_rows=max_rows,
        pack_scenes=pack_scenes,
        valid_merged=valid_merged,
    )

    cfg = tool._estimate_config(None)
    cfg['context_tokens'] = context_tokens
    eff_out = min(cfg['max_output_tokens'], (context_tokens * 1600) // 4096) if 4096 <= context_tokens < 8192 else cfg['max_output_tokens']
    final_in_budget = max(512, context_tokens - eff_out - cfg['reserve_tokens'])
    db_arg = getattr(args, 'db', None)
    db_path = Path(db_arg).resolve() if db_arg else None
    task_counts = state.count_tasks()
    seq = task_counts['open'] + task_counts['partial'] + task_counts['closed'] + 1
    task_id = f"{next_unit['chunk']}_t{seq:04d}"

    def _assemble_payload(sel: list[int], base_ctx: list[dict[str, Any]]) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
        s_ctx = _enrich_task_context(tool, work_dir, next_unit, sel, esps, valid_merged, base_ctx)
        r_fb = state.get_retry_feedback(sel)
        t_map: dict[str, str] = {}
        raw_meta: dict[str, dict[str, Any]] = {}
        k_map: dict[str, dict[str, Any]] = {}
        h_parts: list[str] = []
        fb_by_key: dict[str, dict[str, Any]] = {}
        speakers_rev: dict[str, str] = {}
        speakers_dict: dict[str, str] = {}
        scene_groups_out: list[dict[str, Any]] = []
        last_scene_edid: str | None = None

        grups = {esps[i].findtext('GRUP') or '' for i in sel}
        champs = {esps[i].findtext('CHAMP') or '' for i in sel}
        default_meta: dict[str, str] = {}
        if len(grups) == 1:
            default_meta['grup'] = next(iter(grups))
        if len(champs) == 1:
            default_meta['champ'] = next(iter(champs))

        for pos, idx in enumerate(sel, 1):
            sk = str(pos)
            esp = esps[idx]
            orig = esp.findtext('ORIGINAL') or ''
            masked, markers = protect_text(orig)
            t_map[sk] = masked
            h_parts.append(orig)
            grup = esp.findtext('GRUP') or ''
            champ = esp.findtext('CHAMP') or ''
            edid = esp.findtext('EDID') or ''
            comm = tool._compact_meta(tool.strip_noisy_comm(esp.findtext('COMMENTAIRE') or ''))

            me: dict[str, Any] = {}
            if 'grup' not in default_meta:
                me['grup'] = grup
            if 'champ' not in default_meta:
                me['champ'] = champ
            if next_unit['kind'] != 'dialogue' or not pack_scenes:
                me['edid'] = edid
            if comm:
                sp_id = speakers_rev.get(comm)
                if sp_id is None:
                    sp_id = f'S{len(speakers_dict) + 1}'
                    speakers_rev[comm] = sp_id
                    speakers_dict[sp_id] = comm
                me['sp'] = sp_id
            if next_unit['kind'] == 'dialogue':
                sctx = _adjacent_sctx(tool, esps, idx)
                if sctx:
                    me['sctx'] = sctx
                if pack_scenes:
                    if last_scene_edid != edid or not scene_groups_out:
                        scene_groups_out.append({'edid': edid, 'keys': [sk]})
                        last_scene_edid = edid
                    else:
                        scene_groups_out[-1]['keys'].append(sk)
            if next_unit['kind'] == 'status_review':
                me['existing_translation'] = esp.findtext('TRADUIT') or ''
            if me:
                raw_meta[sk] = me

            k_map[sk] = {
                'idx': idx,
                'orig_sha256': _sha256_text(orig),
                'markers': markers,
                'chunk': next_unit['chunk'],
                'output_rel': next_unit['output_rel'],
            }
            if idx in r_fb:
                fb_by_key[sk] = r_fb[idx]
        for crow in s_ctx:
            h_parts.append(crow.get('orig', ''))
        t_terms = _select_relevant_terms(tool, work_dir, '\n'.join(h_parts), db_path=db_path)
        pl: dict[str, Any] = {
            'schema_version': 1,
            'task_id': task_id,
            'kind': next_unit['kind'],
            'chunk': next_unit['chunk'],
            'rules': build_base_rules(tool) + ' ' + KIND_RULES.get(next_unit['kind'], ''),
        }
        if default_meta:
            pl['default_meta'] = default_meta
        if t_terms:
            pl['terms'] = t_terms
        if speakers_dict:
            pl['speakers'] = speakers_dict
        if scene_groups_out:
            pl['scenes'] = scene_groups_out
        if s_ctx:
            pl['context'] = s_ctx
        if raw_meta:
            pl['target_meta'] = raw_meta
        pl['targets'] = t_map
        if fb_by_key:
            pl['repair_feedback'] = fb_by_key
        return pl, k_map

    # Final serialized JSON budget check: shrink batch if rendered payload exceeds token budget.
    scene_lookup_for_shrink = (
        _build_dialogue_scene_lookup(esps, set(next_unit['expected_indices']))
        if next_unit['kind'] == 'dialogue' and pack_scenes
        else {}
    )
    payload, key_map = _assemble_payload(selected, base_context)
    while len(selected) > 1:
        serialized = json.dumps(payload, ensure_ascii=False, separators=(',', ':'))
        _, actual_in = tool._token_bounds(serialized)
        actual_out = sum(tool._output_token_estimate(esps[i].findtext('ORIGINAL') or '', upper=True) for i in selected)
        if actual_in <= final_in_budget and actual_out <= eff_out:
            break
        if scene_lookup_for_shrink:
            last_sc = scene_lookup_for_shrink.get(selected[-1])
            last_sc_id = last_sc['scene_idx'] if last_sc is not None else None
            trimmed = [
                i for i in selected
                if (scene_lookup_for_shrink.get(i) or {}).get('scene_idx') != last_sc_id
            ]
            if trimmed:
                selected = trimmed
            else:
                selected = selected[:max(1, (len(selected) * 3) // 4)]
        else:
            selected = selected[:max(1, (len(selected) * 3) // 4)]
        sel_edids = {esps[i].findtext('EDID') or '' for i in selected}
        base_context = [
            c for c in base_context
            if c.get('role') != 'scene_header' or not c.get('edid') or c.get('edid') in sel_edids
        ]
        payload, key_map = _assemble_payload(selected, base_context)

    targets = payload['targets']
    state.tasks_dir.mkdir(parents=True, exist_ok=True)
    task_file = state.tasks_dir / f'{task_id}.json'

    tool._write_json_atomic(task_file, payload)
    state.create_task(
        task_id=task_id,
        kind=next_unit['kind'],
        chunk=next_unit['chunk'],
        output_rel=next_unit['output_rel'],
        task_file=str(task_file),
        source_xml_sha256=manifest['source_xml_sha256'],
        key_map=key_map,
    )
    resp = {
        'schema_version': 1,
        'state': 'ready',
        'task_id': task_id,
        'kind': next_unit['kind'],
        'chunk': next_unit['chunk'],
        'task_file': str(task_file),
        'target_count': len(targets),
        'next_action': {
            'action': 'submit-task',
            'work': str(work_dir),
            'task_id': task_id,
        },
    }
    _attach_inline_payload(resp, payload, inline_mode=inline_mode, inline_max_bytes=inline_max_bytes)
    return resp


def cmd_next_task(tool, args) -> None:
    work_dir = Path(args.work).resolve()
    resp = _issue_next_task(tool, work_dir, args)
    if 'task_payload' in resp:
        print(json.dumps(resp, ensure_ascii=False, separators=(',', ':')))
    else:
        print(json.dumps(resp, ensure_ascii=False, indent=2))


def _ensure_derived_outputs(
    tool,
    work_dir: Path,
    manifest: dict[str, Any],
    registry: dict[str, Any],
    esps: list,
    state: ProjectState,
    output_rel: str,
) -> bool:
    """Publish out/<file>.json and rebuild glossary/plot_notes if all required records are validated."""
    expected_indices = list(registry['outputs'][output_rel]['expected_indices'])
    validated_for_output = state.get_validated_records(output_rel)
    published = False
    if expected_indices and all(idx in validated_for_output for idx in expected_indices):
        out_path = work_dir / Path(output_rel)
        out_payload = {str(idx): validated_for_output[idx] for idx in expected_indices}
        need_write = True
        if out_path.is_file():
            try:
                existing = json.loads(out_path.read_text(encoding='utf-8'))
                if existing == out_payload:
                    need_write = False
            except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                need_write = True
        if need_write:
            tool._write_json_atomic(out_path, out_payload)
        published = True

        # Rebuild glossary.json once all entity chunks are published.
        ent_rels = [
            f'out/{name}.json'
            for name, info in manifest.get('chunks', {}).items()
            if info.get('type') == 'entity'
        ]
        if output_rel in ent_rels and all((work_dir / Path(rel)).is_file() for rel in ent_rels):
            if need_write or not (work_dir / 'glossary.json').is_file():
                import argparse, contextlib, io
                with contextlib.redirect_stdout(io.StringIO()):
                    tool.cmd_build_glossary(argparse.Namespace(work=str(work_dir)))

        # Rebuild plot_notes.json once all quest chunks are published.
        quest_rels = [
            f'out/{name}.json'
            for name, info in manifest.get('chunks', {}).items()
            if info.get('type') == 'quest'
        ]
        if output_rel in quest_rels and all((work_dir / Path(rel)).is_file() for rel in quest_rels):
            if need_write or not (work_dir / 'state' / 'plot_notes.json').is_file():
                from translator import pipeline
                all_valid, _, _ = _get_validated_map(tool, work_dir, esps, registry, state)
                pipeline.build_plot_summary_python(work_dir, esps, all_valid)

    return published


def _extract_response_translations(tool, raw_response: Any, expected_task_id: str) -> dict[str, Any]:
    """Support both flat {"1": "..."} and envelope {"task_id": "...", "translations": {"1": "..."}}."""
    if not isinstance(raw_response, dict):
        tool._modern_fail(3, 'INVALID RESPONSE: response must be a JSON object mapping target keys to strings')
    if 'translations' in raw_response and isinstance(raw_response.get('translations'), dict):
        declared_id = raw_response.get('task_id') or raw_response.get('task')
        if declared_id is not None and str(declared_id) != expected_task_id:
            tool._modern_fail(
                3,
                f'TASK MISMATCH: response declares task_id {declared_id!r}, expected {expected_task_id!r}',
            )
        extra_env = set(raw_response.keys()) - {'task_id', 'task', 'translations'}
        if extra_env:
            tool._modern_fail(3, f'INVALID RESPONSE: unexpected envelope key(s): {", ".join(sorted(extra_env))}')
        return raw_response['translations']
    # Flat format: check if caller accidentally included mismatched task_id metadata
    if 'task_id' in raw_response and str(raw_response['task_id']) != expected_task_id:
        tool._modern_fail(
            3,
            f'TASK MISMATCH: response declares task_id {raw_response["task_id"]!r}, expected {expected_task_id!r}',
        )
    return raw_response


def _summarize_warnings(warnings_list: list[str]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for w in warnings_list:
        key = w.split(':', 1)[0] if ':' in w else w
        counts[key] = counts.get(key, 0) + 1
    return counts


def cmd_submit_task(tool, args) -> None:
    work_dir = Path(args.work).resolve()
    response_path = Path(args.response).resolve()
    out_dir = (work_dir / 'out').resolve()
    if response_path == out_dir or out_dir in response_path.parents:
        tool._modern_fail(2, f'ARGUMENT ERROR: --response must be stored outside {out_dir}')
    if not response_path.is_file():
        tool._modern_fail(2, f'ARGUMENT ERROR: response file not found: {response_path}')

    manifest, registry, esps = _load_project_context(tool, work_dir)
    state = ProjectState(work_dir)
    loaded = (manifest, registry, esps, state)
    want_next = bool(getattr(args, 'next', False))
    task = state.get_task(args.task_id)
    if task is None:
        tool._modern_fail(3, f'TASK ERROR: unknown task_id {args.task_id!r} for project {work_dir}')
    if task['source_xml_sha256'] != manifest['source_xml_sha256']:
        tool._modern_fail(6, f'INCOMPATIBLE WORK: task {args.task_id!r} belongs to a different source fingerprint')

    try:
        raw_obj = loads_strict_json(response_path.read_text(encoding='utf-8-sig'), str(response_path))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as ex:
        tool._modern_fail(3, f'INVALID RESPONSE: {ex}')
    raw_response = _extract_response_translations(tool, raw_obj, args.task_id)

    canonical_sha = hashlib.sha256(
        json.dumps(raw_response, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')
    ).hexdigest()

    def _emit_submit_result(res: dict[str, Any]) -> None:
        if want_next:
            nt_res = _issue_next_task(tool, work_dir, args, loaded=loaded)
            res['next_task'] = nt_res
            res['next_action'] = nt_res.get('next_action', res.get('next_action'))
        if want_next and isinstance(res.get('next_task'), dict) and 'task_payload' in res['next_task']:
            print(json.dumps(res, ensure_ascii=False, separators=(',', ':')))
        else:
            print(json.dumps(res, ensure_ascii=False, indent=2))

    key_map: dict[str, dict[str, Any]] = json.loads(task['key_map_json'])
    output_rel = task['output_rel']
    if task['status'] == 'closed':
        if task['response_sha256'] == canonical_sha:
            published = _ensure_derived_outputs(tool, work_dir, manifest, registry, esps, state, output_rel)
            snapshot = build_progress_snapshot(tool, work_dir, loaded=loaded)
            _emit_submit_result({
                'schema_version': 1,
                'task_id': args.task_id,
                'status': 'already_closed',
                'accepted': 0,
                'already_accepted': len(key_map),
                'rejected': 0,
                'output_published': published,
                'next_action': snapshot['next_action'],
            })
            return
        tool._modern_fail(
            3,
            f'STALE RESPONSE: task {args.task_id!r} is already closed with a different response; '
            'explicit review edit is required to change accepted translations.',
        )
    if task['status'] == 'partial' and task['response_sha256'] == canonical_sha:
        published = _ensure_derived_outputs(tool, work_dir, manifest, registry, esps, state, output_rel)
        snapshot = build_progress_snapshot(tool, work_dir, loaded=loaded)
        _emit_submit_result({
            'schema_version': 1,
            'task_id': args.task_id,
            'status': 'already_partial',
            'accepted': 0,
            'rejected': 0,
            'output_published': published,
            'next_action': snapshot['next_action'],
        })
        return
    if task['status'] != 'open':
        tool._modern_fail(
            3,
            f"STALE RESPONSE: task {args.task_id!r} has status {task['status']!r}; request a fresh task via next-task.",
        )

    extra_keys = sorted(k for k in raw_response if k not in key_map)
    if extra_keys:
        tool._modern_fail(3, f'INVALID RESPONSE: unexpected key(s) not in targets: {", ".join(extra_keys[:10])}')

    accepted: dict[int, dict[str, Any]] = {}
    rejected: dict[int, dict[str, Any]] = {}
    rejected_details: dict[str, list[str]] = {}
    all_warnings: list[str] = []
    normalized_count = 0

    for short_key, value in raw_response.items():
        meta = key_map[short_key]
        idx = int(meta['idx'])
        orig_now = esps[idx].findtext('ORIGINAL') or ''
        if _sha256_text(orig_now) != meta['orig_sha256']:
            tool._modern_fail(6, f'INCOMPATIBLE WORK: source text changed for index {idx}')
        if not isinstance(value, str) or not value.strip():
            rejected[idx] = {
                'chunk': meta['chunk'],
                'output_rel': meta['output_rel'],
                'orig_sha256': meta['orig_sha256'],
                'translation': '' if not isinstance(value, str) else value,
                'error': 'empty_or_non_string_translation',
            }
            rejected_details[short_key] = ['empty_or_non_string_translation']
            continue

        # Safe prose normalization strictly outside protected markers (skipped for SCPT/SCTX)
        norm_val, was_norm = normalize_prose_outside_markers(
            value,
            meta['markers'],
            grup=esps[idx].findtext('GRUP') or '',
            champ=esps[idx].findtext('CHAMP') or '',
            forbidden_glyphs=getattr(tool, 'FORBIDDEN_GLYPHS', None),
        )
        restored, marker_errors = restore_text(norm_val, meta['markers'], original_text=orig_now)
        if marker_errors or restored is None:
            rejected[idx] = {
                'chunk': meta['chunk'],
                'output_rel': meta['output_rel'],
                'orig_sha256': meta['orig_sha256'],
                'translation': value,
                'error': ','.join(marker_errors),
            }
            rejected_details[short_key] = marker_errors
            continue

        corruption = detect_transport_corruption(orig_now, restored)
        if corruption:
            rejected[idx] = {
                'chunk': meta['chunk'],
                'output_rel': meta['output_rel'],
                'orig_sha256': meta['orig_sha256'],
                'translation': restored,
                'error': corruption,
            }
            rejected_details[short_key] = [corruption]
            continue

        rec_errors, rec_warnings = tool._validate_record_translation(esps[idx], restored)
        if rec_errors:
            rejected[idx] = {
                'chunk': meta['chunk'],
                'output_rel': meta['output_rel'],
                'orig_sha256': meta['orig_sha256'],
                'translation': restored,
                'error': ','.join(rec_errors),
            }
            rejected_details[short_key] = rec_errors
            continue

        if was_norm:
            normalized_count += 1
        accepted[idx] = {
            'chunk': meta['chunk'],
            'output_rel': meta['output_rel'],
            'orig_sha256': meta['orig_sha256'],
            'translation': restored,
            'warnings': rec_warnings,
        }
        all_warnings.extend(rec_warnings)

    missing_keys = [k for k in key_map if k not in raw_response]
    close_task = (len(accepted) == len(key_map)) and not rejected and not missing_keys
    state.record_task_submission(
        task_id=args.task_id,
        accepted=accepted,
        rejected=rejected,
        close_task=close_task,
        response_sha256=canonical_sha,
    )

    published = _ensure_derived_outputs(tool, work_dir, manifest, registry, esps, state, output_rel)

    snapshot = build_progress_snapshot(tool, work_dir, loaded=loaded)
    result: dict[str, Any] = {
        'schema_version': 1,
        'task_id': args.task_id,
        'status': 'closed' if close_task else 'partial',
        'accepted': len(accepted),
        'rejected': len(rejected),
        'missing_keys': len(missing_keys),
        'output_published': published,
        'next_action': snapshot['next_action'],
    }
    if normalized_count:
        result['normalized'] = normalized_count
    if all_warnings:
        result['warnings'] = _summarize_warnings(all_warnings)
    if rejected_details:
        result['rejected_keys'] = rejected_details
    _emit_submit_result(result)
