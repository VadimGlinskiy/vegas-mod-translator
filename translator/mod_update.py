"""Read-only mod version comparison and safe translation carry-over (P2: U01, U02).

Never modifies the old project directory and does not depend on QA installation.
"""
from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Callable

_MARKER_RE = re.compile(r'\[\[[TPC]\d+\]\]')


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


def diff_mod_versions(old_records: list[ModRecord], new_records: list[ModRecord]) -> VersionDiff:
    """Compare old and new mod exports by EET identity, ORIGINAL, and significant context (U01)."""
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
        if old_rec.original != new_rec.original:
            diff.changed.append((old_rec, new_rec, 'original_changed'))
        elif old_rec.context_signature() != new_rec.context_signature():
            diff.changed.append((old_rec, new_rec, 'context_changed'))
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
) -> CarryOverResult:
    """Carry over ONLY unambiguous unchanged matches into the new project (U02)."""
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
            })
            queue_set.add(new_rec.idx)
            continue

        # Reject leftover transport markers
        if _MARKER_RE.search(cand):
            res.rejected_validation.append({
                'new_idx': new_rec.idx,
                'reason': 'residual_marker',
            })
            queue_set.add(new_rec.idx)
            continue

        if validator is not None:
            errs = validator(new_rec, cand)
            if errs:
                res.rejected_validation.append({
                    'new_idx': new_rec.idx,
                    'errors': errs,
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
