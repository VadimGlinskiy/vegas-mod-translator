"""Safe TM provenance, fuzzy TM hints, approved templates, and local response cache (P3.1-P3.5)."""
from __future__ import annotations

import difflib
import hashlib
import json
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

_NEGATION_PAT = re.compile(
    r"\b(?:no|not|never|none|nothing|nobody|neither|nor|cannot|can't|won't|don't|doesn't|didn't|isn't|aren't|wasn't|weren't|shouldn't|wouldn't|couldn't|mustn't|haven't|hasn't|hadn't)\b",
    re.I,
)
_NUM_PAT = re.compile(r'\d+(?:[.,]\d+)?')
_SPEC_PAT = re.compile(r'%%|%[-+0 #]?(?:\d+|\*)?(?:\.(?:\d+|\*))?[hlL]?[diuoxXfFeEgGcsp]|%[A-Za-z_][A-Za-z0-9_]*')
_WORD_PAT = re.compile(r'[A-Za-z0-9_]+')


def _now_utc() -> str:
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())


def _norm(text: str) -> str:
    return re.sub(r'\s+', ' ', (text or '').strip())


# ============================================================================
# P3.1: TM provenance & repeatable migration (FR-07, T32)
# ============================================================================
def migrate_tm_provenance(db_path: Path, *, mark_legacy_trusted: bool = False) -> dict[str, int]:
    """Idempotently migrate `tm.sqlite` to include `tm_provenance` (P3.1, FR-07).

    Existing rows without provenance are recorded as `source='legacy_unverified'`
    with `verified=0` (treated as hints only in strict auto mode) unless
    `mark_legacy_trusted=True` is explicitly passed.
    """
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    migrated = 0
    try:
        with conn:
            conn.execute(
                '''
                CREATE TABLE IF NOT EXISTS tm (
                    grup TEXT,
                    champ TEXT,
                    orig_norm TEXT,
                    trad TEXT,
                    PRIMARY KEY (grup, champ, orig_norm)
                )
                '''
            )
            conn.execute(
                '''
                CREATE TABLE IF NOT EXISTS tm_provenance (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    grup TEXT NOT NULL,
                    champ TEXT NOT NULL,
                    orig_norm TEXT NOT NULL,
                    trad TEXT NOT NULL,
                    source TEXT NOT NULL,
                    status INTEGER NOT NULL,
                    verified INTEGER NOT NULL DEFAULT 0,
                    imported_at TEXT NOT NULL,
                    UNIQUE (grup, champ, orig_norm, trad, source)
                )
                '''
            )
            conn.execute('CREATE INDEX IF NOT EXISTS idx_tm_prov_gc ON tm_provenance(grup, champ)')
            conn.execute('CREATE INDEX IF NOT EXISTS idx_tm_prov_lookup ON tm_provenance(grup, champ, orig_norm)')

            now = _now_utc()
            legacy_verified = 1 if mark_legacy_trusted else 0
            legacy_source = 'legacy_trusted' if mark_legacy_trusted else 'legacy_unverified'
            rows = conn.execute('SELECT grup, champ, orig_norm, trad FROM tm').fetchall()
            for g, c, orig_norm, trad in rows:
                exists = conn.execute(
                    'SELECT 1 FROM tm_provenance WHERE grup=? AND champ=? AND orig_norm=? AND trad=? LIMIT 1',
                    (g, c, orig_norm, trad),
                ).fetchone()
                if exists is None:
                    conn.execute(
                        '''
                        INSERT OR IGNORE INTO tm_provenance
                            (grup, champ, orig_norm, trad, source, status, verified, imported_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        ''',
                        (g, c, orig_norm, trad, legacy_source, 99 if mark_legacy_trusted else 50, legacy_verified, now),
                    )
                    migrated += 1
        total = conn.execute('SELECT COUNT(*) FROM tm_provenance').fetchone()[0]
    finally:
        conn.close()
    return {'migrated': migrated, 'total_provenance': int(total)}


def record_tm_entry(
    db_path: Path,
    *,
    grup: str,
    champ: str,
    orig_norm: str,
    trad: str,
    source: str,
    status: int,
    verified: bool,
) -> None:
    """Insert a TM record with provenance. STATUS=50 drafts are never auto-trusted."""
    migrate_tm_provenance(db_path)
    is_trusted = 1 if (verified and status != 50) else 0
    conn = sqlite3.connect(str(db_path))
    try:
        with conn:
            conn.execute(
                'INSERT OR REPLACE INTO tm (grup, champ, orig_norm, trad) VALUES (?, ?, ?, ?)',
                (grup, champ, orig_norm, trad),
            )
            conn.execute(
                '''
                INSERT OR REPLACE INTO tm_provenance
                    (grup, champ, orig_norm, trad, source, status, verified, imported_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ''',
                (grup, champ, orig_norm, trad, source, int(status), is_trusted, _now_utc()),
            )
    finally:
        conn.close()


def lookup_trusted_tm_exact(
    db_path: Path,
    *,
    grup: str,
    champ: str,
    orig_norm: str,
    tm_unsafe_fn=None,
) -> dict[str, Any]:
    """Return trusted exact TM decision: `hit`, `conflict`, `unsafe`, or `miss` (FR-07, T32)."""
    if not db_path.is_file():
        return {'status': 'miss', 'translation': None, 'candidates': []}
    conn = sqlite3.connect(f'{db_path.resolve().as_uri()}?mode=ro', uri=True)
    try:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if 'tm_provenance' not in tables:
            return {'status': 'miss', 'translation': None, 'candidates': []}
        rows = conn.execute(
            '''
            SELECT trad, source, status, verified
            FROM tm_provenance
            WHERE grup=? AND champ=? AND orig_norm=? AND verified=1 AND status != 50
            ''',
            (grup, champ, orig_norm),
        ).fetchall()
    finally:
        conn.close()

    if not rows:
        return {'status': 'miss', 'translation': None, 'candidates': []}

    distinct_trads = sorted({r[0] for r in rows})
    candidates = [{'trad': r[0], 'source': r[1], 'status': r[2]} for r in rows]
    if len(distinct_trads) > 1:
        return {'status': 'conflict', 'translation': None, 'candidates': candidates}

    chosen = distinct_trads[0]
    if grup == 'INFO' and champ in ('NAM1', 'NAME', 'RNAM', 'FULL') and tm_unsafe_fn is not None and tm_unsafe_fn(chosen):
        return {'status': 'unsafe', 'translation': None, 'candidates': candidates}
    return {'status': 'hit', 'translation': chosen, 'candidates': candidates}


# ============================================================================
# P3.2: Context-aware fuzzy TM hints (FR-07, T32)
# ============================================================================
def _polarity_signature(text: str) -> tuple[int, list[str], list[str]]:
    neg_count = len(_NEGATION_PAT.findall(text))
    nums = _NUM_PAT.findall(text)
    specs = _SPEC_PAT.findall(text)
    return neg_count, nums, specs


def find_fuzzy_tm_hint(
    db_path: Path,
    *,
    grup: str,
    champ: str,
    original: str,
    threshold: float = 0.90,
    max_prefilter: int = 20,
) -> dict[str, Any] | None:
    """Return at most ONE fuzzy TM hint (never auto-applied!) when safe and >= threshold (P3.2, FR-07).

    Pre-filters up to `max_prefilter` candidates by GRUP, CHAMP, length band, and shared tokens,
    then ranks with `difflib.SequenceMatcher(autojunk=False)`. Blocks candidates whose negation
    count, numbers, or format specifiers differ.
    """
    norm_orig = _norm(original)
    if not norm_orig or not db_path.is_file():
        return None
    orig_words = {w.lower() for w in _WORD_PAT.findall(norm_orig) if len(w) >= 3}
    if not orig_words:
        return None

    conn = sqlite3.connect(f'{db_path.resolve().as_uri()}?mode=ro', uri=True)
    try:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if 'tm_provenance' in tables:
            raw_rows = conn.execute(
                'SELECT orig_norm, trad, source, verified FROM tm_provenance WHERE grup=? AND champ=?',
                (grup, champ),
            ).fetchall()
        elif 'tm' in tables:
            raw_rows = [
                (r[0], r[1], 'legacy_tm', 0)
                for r in conn.execute('SELECT orig_norm, trad FROM tm WHERE grup=? AND champ=?', (grup, champ)).fetchall()
            ]
        else:
            raw_rows = []
    finally:
        conn.close()

    orig_len = len(norm_orig)
    orig_sig = _polarity_signature(norm_orig)
    prefiltered: list[tuple[int, str, str, str, int]] = []
    for cand_orig, cand_trad, source, verified in raw_rows:
        if cand_orig == norm_orig:
            continue
        clen = len(cand_orig)
        if clen == 0 or not (0.75 <= clen / orig_len <= 1.33):
            continue
        cand_words = {w.lower() for w in _WORD_PAT.findall(cand_orig) if len(w) >= 3}
        overlap = len(orig_words & cand_words)
        if overlap == 0:
            continue
        prefiltered.append((overlap, cand_orig, cand_trad, source, int(verified)))

    prefiltered.sort(key=lambda item: (-item[0], abs(len(item[1]) - orig_len), item[1]))
    top_candidates = prefiltered[:max_prefilter]

    best: dict[str, Any] | None = None
    best_ratio = 0.0
    for _, cand_orig, cand_trad, source, verified in top_candidates:
        if _polarity_signature(cand_orig) != orig_sig:
            # Negation, number, or format specifier changed -> unsafe even as a hint
            continue
        ratio = difflib.SequenceMatcher(None, norm_orig.lower(), cand_orig.lower(), autojunk=False).ratio()
        if ratio >= threshold and ratio > best_ratio:
            best_ratio = ratio
            best = {
                'orig': cand_orig,
                'trad': cand_trad,
                'similarity': round(ratio, 4),
                'source': source,
                'verified': bool(verified),
                'auto_apply_allowed': False,
            }
    return best


# ============================================================================
# P3.3-P3.4: Approved declarative templates for items (FR-08, T15)
# ============================================================================
DEFAULT_TEMPLATE_FIELDS = frozenset({
    'ARMO.FULL', 'WEAP.FULL', 'CLOT.FULL', 'AMMO.FULL',
    'ALCH.FULL', 'INGR.FULL', 'MISC.FULL', 'KEYM.FULL',
    'SLGM.FULL', 'APPA.FULL',
})
FORBIDDEN_TEMPLATE_FIELDS = frozenset({'BOOK.DESC', 'INFO.NAM1', 'INFO.NAME', 'INFO.RNAM', 'INFO.FULL', 'DIAL.FULL', 'SCPT.SCDA', 'QUST.CNAM', 'QUST.NNAM', 'NOTE.TNAM', 'TERM.DESC', 'TERM.ITXT', 'TERM.RNAM', 'MESG.DESC', 'MESG.ITXT'})


def russian_plural_form(n: int, forms: tuple[str, str, str] | list[str]) -> str:
    """Return Russian plural form for integer n using `(one, few, many)` (1/2/5/11/21)."""
    if len(forms) != 3:
        raise ValueError('Russian plural forms must have exactly 3 entries: [one, few, many]')
    n_abs = abs(int(n))
    mod100 = n_abs % 100
    mod10 = n_abs % 10
    if 11 <= mod100 <= 14:
        return forms[2]
    if mod10 == 1:
        return forms[0]
    if 2 <= mod10 <= 4:
        return forms[1]
    return forms[2]


def propose_item_templates(records: list[dict[str, Any]], *, min_group_size: int = 2) -> list[dict[str, Any]]:
    """Suggest unapproved candidate templates from repeated item naming series (separate from apply)."""
    by_suffix: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for rec in records:
        field = f"{rec.get('grup', '')}.{rec.get('champ', '')}"
        if field not in DEFAULT_TEMPLATE_FIELDS:
            continue
        orig = _norm(rec.get('orig', ''))
        m = re.fullmatch(r'([A-Za-z][A-Za-z -]+?)\s+of\s+([A-Za-z][A-Za-z -]+)', orig)
        if m:
            key = (field, f'of {m.group(2)}')
            by_suffix.setdefault(key, []).append({'idx': rec.get('idx'), 'orig': orig, 'base': m.group(1), 'effect': m.group(2)})
    proposals = []
    for (field, suffix), items in sorted(by_suffix.items()):
        if len(items) < min_group_size:
            continue
        proposals.append({
            'id': f"proposal_{field.replace('.', '_').lower()}_{re.sub(r'[^a-z0-9]+', '_', suffix.lower()).strip('_')}",
            'version': 1,
            'approved': False,
            'allowed_fields': [field],
            'pattern': rf'(?P<base>.+?)\s+{re.escape(suffix)}',
            'examples': [it['orig'] for it in items[:5]],
            'count': len(items),
        })
    return proposals


def _render_template_rule(rule: dict[str, Any], text: str) -> str | None:
    pattern = rule.get('pattern')
    if not isinstance(pattern, str):
        return None
    m = re.fullmatch(pattern, text)
    if not m:
        return None
    slots = rule.get('slots', {})
    ru_template = rule.get('ru_template', '')
    rendered_slots: dict[str, str] = {}
    for name, raw_val in m.groupdict().items():
        spec = slots.get(name)
        if not isinstance(spec, dict):
            return None
        stype = spec.get('type')
        if stype == 'choice':
            mapping = spec.get('ru_forms', {})
            if raw_val not in mapping:
                return None
            rendered_slots[name] = str(mapping[raw_val])
        elif stype == 'int':
            if not re.fullmatch(r'\d+', raw_val):
                return None
            rendered_slots[name] = raw_val
        elif stype == 'plural_ru':
            if not re.fullmatch(r'\d+', raw_val):
                return None
            forms = spec.get('ru_forms')
            if not isinstance(forms, (list, tuple)) or len(forms) != 3:
                return None
            rendered_slots[name] = f'{raw_val} {russian_plural_form(int(raw_val), forms)}'
        else:
            return None
    try:
        return ru_template.format(**rendered_slots)
    except (KeyError, ValueError):
        return None


def validate_template_rule(rule: dict[str, Any]) -> tuple[bool, str]:
    """Validate an approved declarative template rule against its own positive and negative tests."""
    if not isinstance(rule, dict):
        return False, 'rule must be a dict'
    if rule.get('approved') is not True:
        return False, 'rule is not explicitly approved'
    for req in ('id', 'version', 'allowed_fields', 'pattern', 'slots', 'ru_template', 'positive_tests', 'negative_tests'):
        if req not in rule:
            return False, f'missing required field {req}'
    allowed = set(rule['allowed_fields'])
    if not allowed or (allowed & FORBIDDEN_TEMPLATE_FIELDS):
        return False, 'rule targets forbidden non-item field(s)'
    if not rule['positive_tests'] or not rule['negative_tests']:
        return False, 'rule must include both positive_tests and negative_tests'
    for case in rule['positive_tests']:
        got = _render_template_rule(rule, case['input'])
        if got != case['expected']:
            return False, f"positive test failed for {case['input']!r}: got {got!r}, expected {case['expected']!r}"
    for neg in rule['negative_tests']:
        got = _render_template_rule(rule, neg)
        if got is not None:
            return False, f'negative test unexpectedly matched {neg!r} -> {got!r}'
    return True, ''


def apply_approved_templates(
    records: list[dict[str, Any]],
    rules: list[dict[str, Any]],
) -> dict[str, Any]:
    """Safely apply ONLY validated approved rules to allowed fields (FR-08, T15).

    - Unapproved or invalid rules are skipped.
    - If two rules match the same record, it is sent to `conflicts` for manual review.
    - Every hit is logged in `hits`.
    """
    active_rules = []
    rejected_rules = []
    for rule in rules:
        ok, reason = validate_template_rule(rule)
        if ok:
            active_rules.append(rule)
        else:
            rejected_rules.append({'id': rule.get('id', '?'), 'reason': reason})

    translations: dict[int, str] = {}
    hits: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []

    for rec in records:
        idx = int(rec['idx'])
        field = f"{rec.get('grup', '')}.{rec.get('champ', '')}"
        if field in FORBIDDEN_TEMPLATE_FIELDS:
            continue
        orig = _norm(rec.get('orig', ''))
        matched = []
        for rule in active_rules:
            if field not in rule['allowed_fields']:
                continue
            rendered = _render_template_rule(rule, orig)
            if rendered is not None:
                matched.append((rule, rendered))
        if len(matched) == 1:
            rule, rendered = matched[0]
            translations[idx] = rendered
            hits.append({'idx': idx, 'rule_id': rule['id'], 'version': rule['version'], 'orig': orig, 'ru': rendered})
        elif len(matched) > 1:
            conflicts.append({
                'idx': idx,
                'orig': orig,
                'matched_rules': [r['id'] for r, _ in matched],
                'candidates': [txt for _, txt in matched],
            })

    return {
        'translations': translations,
        'hits': hits,
        'conflicts': conflicts,
        'rejected_rules': rejected_rules,
    }


# ============================================================================
# P3.5: Local response cache with full version key & re-validation (FR-05, T18)
# ============================================================================
def compute_response_cache_key(
    *,
    targets: dict[str, str],
    context: list[dict[str, Any]],
    terms: dict[str, str],
    model: str,
    model_version: str,
    generation_params: dict[str, Any],
    transport_format: str,
    target_language: str,
    rules_version: str,
    project_id: str,
) -> str:
    """Compute a full deterministic SHA-256 key for local response caching (FR-05, P3.5)."""
    canonical = json.dumps(
        {
            'project_id': project_id,
            'model': model,
            'model_version': model_version,
            'generation_params': generation_params,
            'transport_format': transport_format,
            'target_language': target_language,
            'rules_version': rules_version,
            'terms': terms,
            'context': context,
            'targets': targets,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(',', ':'),
    ).encode('utf-8')
    return hashlib.sha256(canonical).hexdigest()


class ResponseCache:
    """Project-scoped SQLite response cache that re-validates every hit before returning (FR-05, P3.5)."""

    def __init__(self, work_dir: Path):
        self.db_path = work_dir.resolve() / 'state' / 'project.sqlite'
        self._init_table()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA journal_mode=WAL')
        return conn

    def _init_table(self) -> None:
        conn = self._connect()
        try:
            with conn:
                conn.execute(
                    '''
                    CREATE TABLE IF NOT EXISTS response_cache (
                        cache_key TEXT PRIMARY KEY,
                        response_json TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    )
                    '''
                )
        finally:
            conn.close()

    def put(self, cache_key: str, response_map: dict[str, str]) -> None:
        conn = self._connect()
        try:
            with conn:
                conn.execute(
                    'INSERT OR REPLACE INTO response_cache (cache_key, response_json, created_at) VALUES (?, ?, ?)',
                    (cache_key, json.dumps(response_map, ensure_ascii=False, sort_keys=True), _now_utc()),
                )
        finally:
            conn.close()

    def get_validated(self, cache_key: str, *, validator_fn) -> dict[str, str] | None:
        """Return cached response ONLY if `validator_fn(response_map)` succeeds; otherwise return None."""
        conn = self._connect()
        try:
            row = conn.execute(
                'SELECT response_json FROM response_cache WHERE cache_key = ?',
                (cache_key,),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            return None
        try:
            parsed = json.loads(row['response_json'])
        except json.JSONDecodeError:
            return None
        if not isinstance(parsed, dict):
            return None
        if not validator_fn(parsed):
            return None
        return parsed
