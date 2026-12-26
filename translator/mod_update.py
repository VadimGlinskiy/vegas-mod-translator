"""Read-only mod version comparison and safe translation carry-over (P2: U01-U05).

Never modifies the old project directory and does not depend on QA installation.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

_MARKER_RE = re.compile(r'\[\[[TPC]\d+\]\]')
_TAG_RE = re.compile(r'<[^>]+>')
_ANY_DROPCAP_RE = re.compile(r'<IMG\s+src="Book(?:_rus)?/fancy_font/[^"]+"[^>]*>', re.I)
_ENG_DROPCAP_RE = re.compile(r'<IMG\s+src="Book/fancy_font/[^"]+"[^>]*>', re.I)
_RUS_DROPCAP_RE = re.compile(r'<IMG\s+src="Book_rus/fancy_font/[^"]+"[^>]*>', re.I)
_PLACEHOLDER_RE = re.compile(
    r'%(?:\[\d+\])?[-+0 #]*\d*(?:\.\d+)?[hlL]?[bcdeEfFgGiosuxX%]'
    r'|\{\d+(?:[:!][^}]*)?\}'
    r'|\[(?:PCName|PCRace|PCClass|Name|Global=[^\]]+)\]'
)
_YO_RE = re.compile(r'[ёЁ]')
_SPEAKER_RE = re.compile(r'NPC\s*:\s*([^|]+)')
_QUEST_RE = re.compile(r'Quest\s*:\s*([^|]+)')
_FORMID_BRACKET_RE = re.compile(r'\s*\[[0-9A-Fa-f]{8}\]\s*')


@dataclass(frozen=True)
class ModRecord:
    idx: int
    grup: str
    form_id: str
    edid: str
    champ: str
    index: str
    original: str
    translation: str = ''
    comment: str = ''
    speaker: str = ''
    quest: str = ''
    source_file: str = ''

    def identity_key(self) -> tuple[str, str, str, str, str]:
        return (
            self.grup.strip().upper(),
            self.form_id.strip().upper(),
            self.edid.strip(),
            self.champ.strip().upper(),
            self.index.strip(),
        )

    def context_signature(self) -> str:
        raw = f'{self.speaker.strip()}|{self.quest.strip()}|{self.comment.strip()}'
        return hashlib.sha256(raw.encode('utf-8')).hexdigest()


@dataclass
class VersionDiff:
    unchanged: list[tuple[ModRecord, ModRecord]] = field(default_factory=list)
    changed: list[tuple[ModRecord, ModRecord, str]] = field(default_factory=list)
    new: list[ModRecord] = field(default_factory=list)
    removed: list[ModRecord] = field(default_factory=list)
    ambiguous: list[ModRecord] = field(default_factory=list)


@dataclass
class CarryOverResult:
    applied: dict[int, str] = field(default_factory=dict)
    conflicts: list[dict[str, object]] = field(default_factory=list)
    rejected_validation: list[dict[str, object]] = field(default_factory=list)
    skipped_ambiguous: int = 0
    remaining_queue_indices: list[int] = field(default_factory=list)


def _extract_placeholders(text: str) -> list[str]:
    return [m.group(0) for m in _PLACEHOLDER_RE.finditer(text or '') if m.group(0) != '%%']


def default_record_validator(
    record: ModRecord,
    candidate: str,
    *,
    forbid_yo: bool = True,
    encoding: str | None = 'cp1251',
) -> list[str]:
    """Mandatory baseline validator for carried-over translations (U03)."""
    errors: list[str] = []
    if not isinstance(candidate, str) or not candidate.strip():
        return ['empty_translation']

    if _MARKER_RE.search(candidate):
        errors.append('residual_marker')

    if forbid_yo and _YO_RE.search(candidate):
        errors.append('forbidden_yo')

    if encoding:
        try:
            candidate.encode(encoding)
        except UnicodeEncodeError as ex:
            bad = candidate[ex.start] if ex.start < len(candidate) else '?'
            errors.append(f'{encoding}_encoding:{bad!r}(U+{ord(bad):04X})')

    orig_ph = _extract_placeholders(record.original)
    cand_ph = _extract_placeholders(candidate)
    if Counter(orig_ph) != Counter(cand_ph):
        errors.append('placeholder_mismatch')
    elif orig_ph != cand_ph and len(orig_ph) > 1:
        errors.append('placeholder_order_mismatch')

    if record.grup.strip().upper() == 'BOOK' and record.champ.strip().upper() == 'DESC':
        orig_eng_dc = _ENG_DROPCAP_RE.findall(record.original)
        cand_dc = _ANY_DROPCAP_RE.findall(candidate)
        if len(orig_eng_dc) != len(cand_dc):
            errors.append('book_dropcap_mismatch')
        elif orig_eng_dc and any(_RUS_DROPCAP_RE.fullmatch(t) is None for t in cand_dc):
            # Reject unlocalized English dropcap image or broken dropcap replacement
            errors.append('book_dropcap_unlocalized')
        _norm_tag = lambda v: '<DROPCAP>' if _ANY_DROPCAP_RE.fullmatch(v) else v.lower()
        if [_norm_tag(t) for t in _TAG_RE.findall(record.original)] != [
            _norm_tag(t) for t in _TAG_RE.findall(candidate)
        ]:
            errors.append('book_html_tags_mismatch')
    elif _TAG_RE.findall(record.original) != _TAG_RE.findall(candidate):
        # Preserve non-book tags (e.g. UI / MCM tags) in exact count/order
        if Counter(_TAG_RE.findall(record.original)) != Counter(_TAG_RE.findall(candidate)):
            errors.append('html_tags_mismatch')

    return errors


def _change_reason(old_rec: ModRecord, new_rec: ModRecord) -> str:
    if old_rec.original != new_rec.original:
        return 'original_changed'
    if old_rec.speaker.strip() != new_rec.speaker.strip():
        return 'speaker_changed'
    if old_rec.quest.strip() != new_rec.quest.strip():
        return 'quest_changed'
    return 'context_changed'


def diff_mod_versions(old_records: list[ModRecord], new_records: list[ModRecord]) -> VersionDiff:
    """Compare old and new mod exports by EET identity, ORIGINAL, and significant context (U01, U04)."""
    old_by_id: dict[tuple[str, str, str, str, str], list[ModRecord]] = defaultdict(list)
    new_by_id: dict[tuple[str, str, str, str, str], list[ModRecord]] = defaultdict(list)

    for rec in old_records:
        old_by_id[rec.identity_key()].append(rec)
    for rec in new_records:
        new_by_id[rec.identity_key()].append(rec)

    diff = VersionDiff()
    seen_old_keys: set[tuple[str, str, str, str, str]] = set()

    for key, n_list in new_by_id.items():
        o_list = old_by_id.get(key, [])
        if not o_list:
            if len(n_list) > 1:
                diff.ambiguous.extend(n_list)
            else:
                diff.new.append(n_list[0])
            continue

        seen_old_keys.add(key)
        # Duplicate identical identity keys in either version are ambiguous — never guess by row index.
        if len(o_list) > 1 or len(n_list) > 1:
            diff.ambiguous.extend(n_list)
            continue

        old_rec = o_list[0]
        new_rec = n_list[0]
        if old_rec.original != new_rec.original or old_rec.context_signature() != new_rec.context_signature():
            diff.changed.append((old_rec, new_rec, _change_reason(old_rec, new_rec)))
        else:
            diff.unchanged.append((old_rec, new_rec))

    for key, o_list in old_by_id.items():
        if key not in seen_old_keys:
            diff.removed.extend(o_list)

    return diff


def carry_over_translations(
    diff: VersionDiff,
    *,
    validator: Callable[[ModRecord, str], list[str]] | None = None,
    forbid_yo: bool = True,
    encoding: str | None = 'cp1251',
) -> CarryOverResult:
    """Carry over ONLY unambiguous unchanged, validated matches into the new project (U02, U03).

    Validation is MANDATORY: when ``validator`` is None, ``default_record_validator`` is enforced.
    """
    res = CarryOverResult(skipped_ambiguous=len(diff.ambiguous))
    queue_set: set[int] = set()

    for old_rec, new_rec in diff.unchanged:
        cand = old_rec.translation
        if not cand or not cand.strip():
            queue_set.add(new_rec.idx)
            continue

        # Check conflict if new version already contains a different non-empty translation
        if new_rec.translation and new_rec.translation.strip() and new_rec.translation != cand:
            res.conflicts.append({
                'new_idx': new_rec.idx,
                'identity': new_rec.identity_key(),
                'old_translation': cand,
                'new_translation': new_rec.translation,
                'reason': 'existing_translation_conflict',
                'source_file': old_rec.source_file,
            })
            queue_set.add(new_rec.idx)
            continue

        try:
            baseline_errs = default_record_validator(
                new_rec,
                cand,
                forbid_yo=forbid_yo,
                encoding=encoding,
            )
            custom_errs = list(validator(new_rec, cand)) if validator is not None else []
        except Exception as exc:
            res.rejected_validation.append({
                'new_idx': new_rec.idx,
                'reason': f'validator_error:{type(exc).__name__}',
                'errors': [str(exc)],
            })
            queue_set.add(new_rec.idx)
            continue

        all_errs = list(dict.fromkeys([*baseline_errs, *custom_errs]))
        if all_errs:
            res.rejected_validation.append({
                'new_idx': new_rec.idx,
                'reason': all_errs[0],
                'errors': all_errs,
            })
            queue_set.add(new_rec.idx)
            continue

        res.applied[new_rec.idx] = cand

    for _old_rec, new_rec, _reason in diff.changed:
        queue_set.add(new_rec.idx)
    for new_rec in diff.new:
        queue_set.add(new_rec.idx)
    for new_rec in diff.ambiguous:
        queue_set.add(new_rec.idx)

    res.remaining_queue_indices = sorted(queue_set)
    return res


def _strip_comment_noise(comm: str) -> str:
    return re.sub(r'\s*\|\s*', ' | ', (comm or '').strip())


def _extract_speaker_quest(comm: str) -> tuple[str, str]:
    c = _strip_comment_noise(comm)
    sm = _SPEAKER_RE.search(c)
    qm = _QUEST_RE.search(c)
    speaker = _FORMID_BRACKET_RE.sub(' ', sm.group(1)).strip() if sm else ''
    quest = _FORMID_BRACKET_RE.sub(' ', qm.group(1)).strip() if qm else ''
    return speaker, quest


def extract_mod_records_from_esps(
    esps: list[ET.Element],
    *,
    translations_by_idx: dict[int, str] | None = None,
    source_label: str = '',
) -> list[ModRecord]:
    """Build ModRecord list from parsed EET <ESP> elements without mutating input."""
    tmap = translations_by_idx or {}
    records: list[ModRecord] = []
    for idx, e in enumerate(esps):
        comm = e.findtext('COMMENTAIRE') or ''
        speaker, quest = _extract_speaker_quest(comm)
        xml_trad = e.findtext('TRADUIT') or ''
        trad = tmap.get(idx, xml_trad)
        records.append(ModRecord(
            idx=idx,
            grup=e.findtext('GRUP') or '',
            form_id=e.findtext('ID') or '',
            edid=e.findtext('EDID') or '',
            champ=e.findtext('CHAMP') or '',
            index=e.findtext('INDEX') or '',
            original=e.findtext('ORIGINAL') or '',
            translation=trad,
            comment=comm,
            speaker=speaker,
            quest=quest,
            source_file=source_label,
        ))
    return records


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def load_previous_work_snapshot(previous_work: Path) -> tuple[dict, list[ModRecord], dict[str, object]]:
    """Read-only loader for a previous translator work dir (U04-U05).

    Verifies manifest.json and orig_backup.xml integrity; never modifies previous_work.
    """
    prev_dir = previous_work.resolve()
    manifest_path = prev_dir / 'manifest.json'
    backup_path = prev_dir / 'orig_backup.xml'
    if not manifest_path.is_file() or not backup_path.is_file():
        raise ValueError(f'INCOMPATIBLE WORK: previous work missing manifest.json or orig_backup.xml: {prev_dir}')

    try:
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ValueError(f'INCOMPATIBLE WORK: cannot read previous manifest {manifest_path}: {exc}') from exc
    if not isinstance(manifest, dict) or not manifest.get('source_xml_sha256'):
        raise ValueError(f'INCOMPATIBLE WORK: previous manifest missing source_xml_sha256: {manifest_path}')

    actual_sha = _sha256_file(backup_path)
    expected_sha = str(manifest.get('source_xml_sha256') or '')
    if actual_sha != expected_sha:
        raise ValueError(
            f'INCOMPATIBLE WORK: previous backup SHA-256 mismatch ({actual_sha[:12]} != {expected_sha[:12]})'
        )

    try:
        esps = ET.parse(backup_path).getroot().findall('ESP')
    except (OSError, ET.ParseError) as exc:
        raise ValueError(f'INCOMPATIBLE WORK: cannot parse previous backup XML {backup_path}: {exc}') from exc

    translations: dict[int, str] = {}
    out_dir = prev_dir / 'out'
    sources_used: list[str] = []
    if out_dir.is_dir():
        for p in sorted(out_dir.glob('*.json')):
            try:
                raw = json.loads(p.read_text(encoding='utf-8'))
            except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                continue
            if not isinstance(raw, dict):
                continue
            used = False
            for k, v in raw.items():
                if str(k).isdecimal() and isinstance(v, str) and v.strip():
                    idx = int(k)
                    if 0 <= idx < len(esps):
                        translations[idx] = v
                        used = True
            if used:
                sources_used.append(f'out/{p.name}')

    state_db = prev_dir / 'state' / 'project.sqlite'
    if state_db.is_file():
        try:
            conn = sqlite3.connect(f'file:{state_db.as_posix()}?mode=ro', uri=True)
            try:
                rows = conn.execute('SELECT idx, translation FROM translations WHERE translation IS NOT NULL').fetchall()
            finally:
                conn.close()
            for idx, val in rows:
                if isinstance(idx, int) and 0 <= idx < len(esps) and isinstance(val, str) and val.strip():
                    translations.setdefault(idx, val)
            if rows:
                sources_used.append('state/project.sqlite')
        except sqlite3.Error:
            pass

    meta: dict[str, object] = {
        'previous_work': str(prev_dir),
        'previous_mod_xml': str(manifest.get('mod_xml') or ''),
        'previous_source_xml_sha256': expected_sha,
        'previous_total_esps': len(esps),
        'previous_translated_count': len(translations),
        'translation_sources': sources_used,
    }
    records = extract_mod_records_from_esps(
        esps,
        translations_by_idx=translations,
        source_label=str(prev_dir),
    )
    return manifest, records, meta
