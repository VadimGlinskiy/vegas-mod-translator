"""Tag/placeholder marker protection and strict JSON response parsing (FR-06)."""
from __future__ import annotations

import json
import re
from typing import Any

# Ordered patterns for protected constructs in Oblivion XML strings:
# - HTML tags (<FONT ...>, <BR>, <IMG ...>, <DIV ...>, </...>)
# - Percent escape (%%) before printf-style format specifiers (%s, %d, %.0f, %+2.1f, etc.)
# - Named Oblivion/EET4 placeholders (%PCName, %PCRank, etc.)
_CLOSE_TAG_RE = re.compile(r'</([A-Za-z][A-Za-z0-9:_-]*)\s*>')
_PROTECTED_PATTERNS = re.compile(
    r'(?P<tag>(?i:'
    r'</[A-Za-z][A-Za-z0-9:_-]*\s*>'
    r'|<[A-Za-z][A-Za-z0-9:_-]*\s+[^>]+>'
    r'|<[A-Za-z][A-Za-z0-9:_-]*=[^>]+>'
    r'|<[A-Za-z][A-Za-z0-9:_-]*\s*/>'
    r'|<(?:br|hr|p|b|i|u|s|em|strong|div|span|font|img|a|h[1-6]|ul|ol|li|center|left|right|table|tr|td|th|small|big|sup|sub|pre|code|pagebreak|mag|dur|area|val|name|token)\s*>'
    r'))'
    r'|(?P<pct>%%)'
    r'|(?P<fmt>%[-+0 #]?(?:\d+|\*)?(?:\.(?:\d+|\*))?[hlL]?[diuoxXfFeEgGcsp])'
    r'|(?P<named>%[A-Za-z_][A-Za-z0-9_]*)'
)


def _choose_delimiter(text: str) -> tuple[str, str]:
    """Choose marker delimiters that do not collide with any substring in `text`."""
    candidates = (
        ('[[', ']]'),
        ('{{', '}}'),
        ('<<', '>>'),
        ('[@', '@]'),
        ('[#', '#]'),
    )
    for left, right in candidates:
        if left not in text and right not in text:
            return left, right
    idx = 0
    while True:
        left, right = f'[[M{idx}:', f':M{idx}]]'
        if left not in text and right not in text:
            return left, right
        idx += 1


def protect_text(text: str) -> tuple[str, list[dict[str, str]]]:
    """Replace HTML tags and format specifiers with non-colliding markers.

    Returns `(masked_text, markers)` where each marker entry is
    `{"token": "[[T0]]", "kind": "T"|"P", "original": "..."}`.
    """
    if not text:
        return text, []
    left, right = _choose_delimiter(text)
    markers: list[dict[str, str]] = []

    def _replace(match: re.Match[str]) -> str:
        raw = match.group(0)
        kind = 'T' if match.group('tag') is not None else 'P'
        token = f'{left}{kind}{len(markers)}{right}'
        markers.append({'token': token, 'kind': kind, 'original': raw})
        return token

    paired_names = {m.group(1).lower() for m in _CLOSE_TAG_RE.finditer(text)}
    if paired_names:
        paired_alt = '|'.join(re.escape(n) for n in sorted(paired_names, key=len, reverse=True))
        pattern = re.compile(
            f'(?P<paired>(?i:<(?:{paired_alt})\\s*>))|{_PROTECTED_PATTERNS.pattern}'
        )
        def _replace_any(match: re.Match[str]) -> str:
            raw = match.group(0)
            kind = 'T' if (match.group('paired') is not None or match.group('tag') is not None) else 'P'
            token = f'{left}{kind}{len(markers)}{right}'
            markers.append({'token': token, 'kind': kind, 'original': raw})
            return token
        masked = pattern.sub(_replace_any, text)
    else:
        masked = _PROTECTED_PATTERNS.sub(_replace, text)
    return masked, markers


_ANY_MARKER_RE = re.compile(
    r'(?:\[\[|\{\{|<<|\[@|\[#)[TP]\d+(?:\]\]|\}\}|>>|@\]|#\])'
    r'|\[\[M\d+:[TP]\d+:M\d+\]\]'
)


_SPACE_BEFORE_PUNCT_RE = re.compile(r'[ \t]+([!?])')
_PROSE_GLYPH_MAP = str.maketrans({
    'ё': 'е',
    'Ё': 'Е',
    '«': '"',
    '»': '"',
    '“': '"',
    '”': '"',
    '‘': "'",
    '’': "'",
    '—': '-',
    '–': '-',
})


def normalize_prose_outside_markers(
    translated: str,
    markers: list[dict[str, str]],
    *,
    grup: str = '',
    champ: str = '',
    forbidden_glyphs: set[str] | frozenset[str] | None = None,
) -> tuple[str, bool]:
    """Deterministically normalize game-forbidden prose glyphs ONLY outside protected markers.

    Skipped for script records (SCPT / SCTX) so script syntax and quotes are never altered.
    """
    if grup == 'SCPT' or champ == 'SCTX' or not translated:
        return translated, False

    forb = set('ёЁ«»—–…“”‘’') if forbidden_glyphs is None else set(forbidden_glyphs)
    active_map = {ord(k): v for k, v in {
        'ё': 'е', 'Ё': 'Е', '«': '"', '»': '"', '“': '"', '”': '"', '‘': "'", '’': "'", '—': '-', '–': '-',
    }.items() if k in forb}
    replace_ellipsis = '…' in forb

    def _norm_segment(seg: str) -> str:
        out = seg.replace('…', '...') if replace_ellipsis else seg
        if active_map:
            out = out.translate(active_map)
        out = _SPACE_BEFORE_PUNCT_RE.sub(r'\1', out)
        return out

    if not markers:
        normed = _norm_segment(translated)
        return normed, normed != translated

    tokens = [item['token'] for item in markers if item.get('token')]
    if not tokens:
        normed = _norm_segment(translated)
        return normed, normed != translated

    split_re = re.compile('(' + '|'.join(re.escape(tok) for tok in tokens) + ')')
    parts = split_re.split(translated)
    token_set = set(tokens)
    rebuilt = [part if part in token_set else _norm_segment(part) for part in parts]
    normed = ''.join(rebuilt)
    return normed, normed != translated


def detect_transport_corruption(original: str, translated: str) -> str | None:
    """Detect shell/encoding transport mangling such as PowerShell us-ascii turning Cyrillic into '????'."""
    s = translated.strip()
    if not s:
        return None
    if '???' in s and '???' not in (original or ''):
        return 'transport_corruption_question_marks'
    non_ws = [ch for ch in s if not ch.isspace()]
    if len(non_ws) >= 4:
        q_ratio = non_ws.count('?') / len(non_ws)
        orig_non_ws = [ch for ch in (original or '') if not ch.isspace()]
        orig_q_ratio = (orig_non_ws.count('?') / len(orig_non_ws)) if orig_non_ws else 0.0
        if q_ratio >= 0.5 and orig_q_ratio < 0.25:
            return 'transport_corruption_question_marks'
    return None


def _same_delimiter_family(token: str, chosen_sample: str) -> bool:
    for left, right in (('[[', ']]'), ('{{', '}}'), ('<<', '>>'), ('[@', '@]'), ('[#', '#]')):
        if chosen_sample.startswith(left) and chosen_sample.endswith(right):
            return token.startswith(left) and token.endswith(right)
    return token.startswith('[[M') and token.endswith(']]')


def restore_text(
    translated: str,
    markers: list[dict[str, str]],
    original_text: str | None = None,
) -> tuple[str | None, list[str]]:
    """Validate marker presence, count, order, and absence of hallucinated markers, then restore.

    Returns `(restored_text, errors)`. When `errors` is non-empty, `restored_text` is None.
    """
    expected_tokens = {item['token'] for item in markers}
    # Reject unknown/hallucinated marker tokens not present in expected_tokens or literal original_text
    found_any = _ANY_MARKER_RE.findall(translated)
    if found_any:
        from collections import Counter
        found_counts = Counter(found_any)
        orig_counts = Counter(_ANY_MARKER_RE.findall(original_text)) if original_text is not None else Counter()
        chosen_sample = markers[0]['token'] if markers else ''
        unknown_errors: list[str] = []
        for tok, cnt in found_counts.items():
            if tok in expected_tokens:
                continue
            if original_text is not None:
                if cnt > orig_counts.get(tok, 0):
                    unknown_errors.append(f'unknown_marker:{tok}')
            elif not chosen_sample or _same_delimiter_family(tok, chosen_sample):
                unknown_errors.append(f'unknown_marker:{tok}')
        if unknown_errors:
            return None, sorted(unknown_errors)

    if not markers:
        return translated, []

    errors: list[str] = []
    positions: list[tuple[int, str]] = []
    for item in markers:
        token = item['token']
        count = translated.count(token)
        if count == 0:
            errors.append(f'missing_marker:{token}')
        elif count > 1:
            errors.append(f'duplicate_marker:{token}')
        else:
            positions.append((translated.index(token), token))

    if errors:
        return None, errors

    # Verify order matches the original marker order for tags and positional format specifiers.
    expected_order = [item['token'] for item in markers]
    actual_order = [tok for _, tok in sorted(positions, key=lambda pair: pair[0])]
    if actual_order != expected_order:
        return None, ['marker_order_changed']

    restored = translated
    for item in markers:
        restored = restored.replace(item['token'], item['original'], 1)
    return restored, []


def loads_strict_json(raw_text: str, label: str = 'response') -> Any:
    """Parse JSON while rejecting duplicate keys before dict construction."""
    def _no_dups(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        obj: dict[str, Any] = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError(f'duplicate JSON key {key!r} in {label}')
            obj[key] = value
        return obj

    return json.loads(raw_text, object_pairs_hook=_no_dups)


# ============================================================================
# P3.6: Compact line transport (1|text) with reversible escaping (FR-06, T09)
# ============================================================================
def compact_allowed_for_kind(kind: str, targets: dict[str, str] | None = None) -> bool:
    """Compact transport is disabled for books and HTML-heavy markup (FR-06)."""
    if kind == 'book':
        return False
    if targets and any('<' in v and '>' in v for v in targets.values()):
        return False
    return True


def escape_compact_value(text: str) -> str:
    """Escape backslash, pipe, CR, and LF reversibly for `key|value` lines."""
    return (
        text
        .replace('\\', '\\\\')
        .replace('|', '\\|')
        .replace('\r', '\\r')
        .replace('\n', '\\n')
    )


def unescape_compact_value(encoded: str) -> str:
    """Reverse `escape_compact_value`, raising ValueError on malformed escape sequences."""
    out: list[str] = []
    i = 0
    n = len(encoded)
    while i < n:
        ch = encoded[i]
        if ch == '\\':
            if i + 1 >= n:
                raise ValueError('dangling backslash in compact response')
            nxt = encoded[i + 1]
            if nxt == '\\':
                out.append('\\')
            elif nxt == '|':
                out.append('|')
            elif nxt == 'n':
                out.append('\n')
            elif nxt == 'r':
                out.append('\r')
            else:
                raise ValueError(f'unsupported escape \\{nxt} in compact response')
            i += 2
        elif ch == '|':
            raise ValueError('unescaped pipe separator inside compact value')
        else:
            out.append(ch)
            i += 1
    return ''.join(out)


def encode_compact_targets(targets: dict[str, str]) -> str:
    """Encode `{short_key: text}` into `key|escaped_text` lines."""
    lines = []
    for key, value in targets.items():
        if not isinstance(key, str) or not key.isdecimal() or str(int(key)) != key:
            raise ValueError(f'compact key must be a canonical numeric string, got {key!r}')
        lines.append(f'{key}|{escape_compact_value(value)}')
    return '\n'.join(lines)


def decode_compact_response(raw_text: str, *, expected_keys: set[str] | None = None) -> dict[str, str]:
    """Decode `key|escaped_text` response, rejecting missing keys, duplicates, and unknown keys."""
    result: dict[str, str] = {}
    for line_no, raw_line in enumerate(raw_text.splitlines(), 1):
        line = raw_line.strip('\r')
        if not line.strip():
            continue
        sep_idx = line.find('|')
        if sep_idx <= 0:
            raise ValueError(f'line {line_no}: missing required "<key>|" prefix')
        key = line[:sep_idx].strip()
        if not key.isdecimal() or str(int(key)) != key:
            raise ValueError(f'line {line_no}: non-numeric key {key!r}')
        if key in result:
            raise ValueError(f'line {line_no}: duplicate compact key {key!r}')
        if expected_keys is not None and key not in expected_keys:
            raise ValueError(f'line {line_no}: unexpected compact key {key!r}')
        val = unescape_compact_value(line[sep_idx + 1:])
        result[key] = val
    return result
