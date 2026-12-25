"""Safe hierarchical prose book splitter for the Oblivion agent queue (P0.1a-g).

Never splits by arbitrary character count or random whitespace.
Splits strictly by:
  1. Chapters / diary entries / pagebreaks
  2. Paragraphs (double newline or <BR><BR> / <P> / <DIV> markers)
  3. Complete sentences (only when a paragraph exceeds budget)

Preserves exact separators, open HTML tag state, dropcap-to-word attachment,
and detects verse/poetry/riddles that must not be split when oversized.
"""
from __future__ import annotations

import re
from typing import Any

_HTML_TAG_RE = re.compile(r'<\s*(/?)\s*([A-Za-z][A-Za-z0-9]*)([^>]*)>', re.IGNORECASE)
_SELF_CLOSING_TAGS = {'br', 'img', 'hr'}

_TAMRIEL_MONTHS = (
    r"Morning Star|Sun's Dawn|First Seed|Rain's Hand|Second Seed|Midyear|"
    r"Sun's Height|Last Seed|Hearthfire|Frostfall|Sun's Dusk|Evening Star"
)
_TAMRIEL_DAYS = r"Morndas|Tirdas|Middas|Turdas|Fredas|Loredas|Sundas"

_BOUNDARY_HEADING_RE = re.compile(
    rf'^(?:'
    rf'(?:Chapter|Part|Book|Volume|Entry|Day|Log|Letter|Note)\s+[A-Za-z0-9IVXLCDM]+.*|'
    rf'(?:{_TAMRIEL_DAYS}),?\s+\d{{1,2}}(?:st|nd|rd|th)?\s+of\s+(?:{_TAMRIEL_MONTHS}).*|'
    rf'\d{{1,2}}(?:st|nd|rd|th)?\s+of\s+(?:{_TAMRIEL_MONTHS}).*|'
    rf'(?:{_TAMRIEL_MONTHS})\s+\d{{1,2}}(?:st|nd|rd|th)?.*'
    rf')$',
    re.IGNORECASE,
)

_BY_AUTHOR_RE = re.compile(r'^\s*by\s+([A-Z][A-Za-z\'\-\.\s]{1,48}?)\s*$', re.IGNORECASE)

_MARKER_TOKEN_RE = re.compile(r'\[\[[A-Z]\d+\]\]|\{\{[A-Z]\d+\}\}|<<[A-Z]\d+>>|\[@[A-Z]\d+@\]|\[#[A-Z]\d+#\]')


def _strip_tags_for_inspection(text: str) -> str:
    no_tags = re.sub(r'<br\s*/?>', '\n', text, flags=re.IGNORECASE)
    no_tags = re.sub(r'<[^>]+>', '', no_tags)
    return no_tags


def detect_unsplitable_literary_form(raw_text: str) -> str | None:
    """Detect verse/poems/riddles where splitting destroys rhyme, meter, or whole-text meaning."""
    plain = _strip_tags_for_inspection(raw_text)
    lines = [ln.strip() for ln in plain.splitlines() if ln.strip()]
    if len(lines) < 8:
        return None
    # Verse heuristic: majority of lines are short (<= 62 chars), with multiple stanzas or poetic cadence
    short_lines = sum(1 for ln in lines if len(ln) <= 62)
    avg_len = sum(len(ln) for ln in lines) / len(lines)
    if short_lines / len(lines) >= 0.75 and avg_len <= 52:
        # Exclude simple bullet/list logs or diary entries with dates
        date_lines = sum(1 for ln in lines if _BOUNDARY_HEADING_RE.match(ln))
        if date_lines / len(lines) < 0.25:
            return 'book_unsplitable_verse'
    return None


def extract_book_metadata(raw_text: str, title: str = '') -> dict[str, Any]:
    """Extract title, author (if explicitly stated), and narrator/style hints without guessing gender."""
    meta: dict[str, Any] = {}
    if title and title.strip():
        meta['title'] = title.strip()
    plain = _strip_tags_for_inspection(raw_text)
    lines = [ln.strip() for ln in plain.splitlines() if ln.strip()]
    for ln in lines[:4]:
        m = _BY_AUTHOR_RE.match(ln)
        if m:
            meta['author'] = m.group(1).strip()
            break
    has_diary_dates = any(_BOUNDARY_HEADING_RE.match(ln) for ln in lines)
    if has_diary_dates:
        meta['form'] = 'diary_or_chapters'
    return meta


def _detect_boundary_note(segment: str, marker_lookup: dict[str, str]) -> str | None:
    """Check if a segment opens with a chapter heading or diary date / voice shift."""
    # Expand markers to inspect visible leading line
    expanded = segment
    for tok, orig in marker_lookup.items():
        if tok in expanded:
            expanded = expanded.replace(tok, orig)
    plain = _strip_tags_for_inspection(expanded)
    for ln in plain.splitlines():
        s = ln.strip()
        if not s:
            continue
        if _BOUNDARY_HEADING_RE.match(s):
            return f'boundary:{s[:80]}'
        break
    return None


def _compute_open_tags_progression(parts: list[tuple[str, str]], marker_lookup: dict[str, str]) -> list[list[str]]:
    """Track HTML tag stack open at the START of each part."""
    stack: list[str] = []
    result: list[list[str]] = []
    for seg, sep in parts:
        result.append(list(stack))
        combined = seg + sep
        for m in _MARKER_TOKEN_RE.finditer(combined):
            orig = marker_lookup.get(m.group(0), '')
            if not orig or '<' not in orig:
                continue
            for tm in _HTML_TAG_RE.finditer(orig):
                is_close = bool(tm.group(1))
                tag_name = tm.group(2).lower()
                if tag_name in _SELF_CLOSING_TAGS:
                    continue
                if is_close:
                    for idx in range(len(stack) - 1, -1, -1):
                        if stack[idx].split()[0].lower() == tag_name:
                            del stack[idx]
                            break
                else:
                    attrs = tm.group(3).strip()
                    label = f'{tag_name} {attrs}'.strip() if attrs else tag_name
                    stack.append(label)
    return result


def _has_detached_dropcap(seg: str, marker_lookup: dict[str, str]) -> bool:
    """True if segment ends with an <IMG ...> dropcap marker detached from the word that follows."""
    stripped = seg.rstrip()
    if not stripped:
        return False
    m = re.search(r'(\[\[[A-Z]\d+\]\]|\{\{[A-Z]\d+\}\}|<<[A-Z]\d+>>|\[@[A-Z]\d+@\]|\[#[A-Z]\d+#\])$', stripped)
    if not m:
        return False
    orig = marker_lookup.get(m.group(1), '')
    return bool(re.match(r'<\s*img\b', orig, re.IGNORECASE))


def _split_into_atomic_units(masked_text: str, marker_lookup: dict[str, str], max_chars: int) -> list[tuple[str, str]] | None:
    """Split masked_text into safe atomic (seg, sep) pairs <= max_chars without ever breaking phrases/tags/dropcaps."""
    # Level 1 & 2: split by paragraph breaks (\r\n\r\n, \n\n) or single newlines (\r\n, \n)
    para_tokens = re.split(r'(\r\n\r\n|\n\n)', masked_text)
    raw_paras: list[tuple[str, str]] = []
    i = 0
    while i < len(para_tokens):
        seg = para_tokens[i]
        sep = para_tokens[i + 1] if i + 1 < len(para_tokens) else ''
        raw_paras.append((seg, sep))
        i += 2

    # Merge any paragraph that ends with a detached dropcap <IMG> with the next paragraph
    paras: list[tuple[str, str]] = []
    for seg, sep in raw_paras:
        if paras and _has_detached_dropcap(paras[-1][0], marker_lookup):
            prev_seg, prev_sep = paras[-1]
            paras[-1] = (prev_seg + prev_sep + seg, sep)
        else:
            paras.append((seg, sep))

    # Expand oversized paragraphs first on single newlines (\r\n|\n), then on complete sentences (?<=[.!?])(\s+)
    units: list[tuple[str, str]] = []
    for seg, sep in paras:
        if len(seg) <= max_chars:
            units.append((seg, sep))
            continue

        # Try single-newline split (e.g. diary entries or <BR>\n paragraphs)
        line_tokens = re.split(r'(\r\n|\n)', seg)
        line_pairs: list[tuple[str, str]] = []
        j = 0
        while j < len(line_tokens):
            ls = line_tokens[j]
            lsp = line_tokens[j + 1] if j + 1 < len(line_tokens) else ''
            if j + 2 >= len(line_tokens):
                lsp = lsp + sep
            if line_pairs and _has_detached_dropcap(line_pairs[-1][0], marker_lookup):
                p_ls, p_lsp = line_pairs[-1]
                line_pairs[-1] = (p_ls + p_lsp + ls, lsp)
            else:
                line_pairs.append((ls, lsp))
            j += 2

        for ls, lsp in line_pairs:
            if len(ls) <= max_chars:
                units.append((ls, lsp))
                continue
            # Level 3: complete sentence boundaries ONLY (never random whitespace!)
            sent_tokens = re.split(r'(?<=[.!?])(\s+)', ls)
            sent_pairs: list[tuple[str, str]] = []
            k = 0
            while k < len(sent_tokens):
                ss = sent_tokens[k]
                ssp = sent_tokens[k + 1] if k + 1 < len(sent_tokens) else ''
                if k + 2 >= len(sent_tokens):
                    ssp = ssp + lsp
                if sent_pairs and _has_detached_dropcap(sent_pairs[-1][0], marker_lookup):
                    p_ss, p_ssp = sent_pairs[-1]
                    sent_pairs[-1] = (p_ss + p_ssp + ss, ssp)
                else:
                    sent_pairs.append((ss, ssp))
                k += 2
            for ss, ssp in sent_pairs:
                if len(ss) > max_chars:
                    # Unsafe: single unbroken sentence exceeds budget -> signal no safe boundary!
                    return None
                units.append((ss, ssp))
    return units


def split_book_prose(
    masked_text: str,
    markers: list[dict[str, str]],
    max_chars: int,
) -> list[dict[str, Any]] | None:
    """Split masked prose into ordered parts with separators, open HTML tags, and boundary notes.

    Returns None if no safe boundary exists (e.g. a single sentence exceeds max_chars).
    """
    marker_lookup = {m['token']: m['original'] for m in markers}
    units = _split_into_atomic_units(masked_text, marker_lookup, max_chars)
    if units is None:
        return None

    # Greedily pack units into parts <= max_chars, preferring to start a new part on chapter/diary boundaries
    packed: list[tuple[str, str]] = []
    acc_seg = ''
    acc_sep = ''
    for seg, sep in units:
        is_boundary = bool(_detect_boundary_note(seg, marker_lookup))
        if not acc_seg:
            acc_seg, acc_sep = seg, sep
            continue
        candidate_len = len(acc_seg) + len(acc_sep) + len(seg)
        # Prefer clean chapter/diary split if current part already has >= 35% of budget
        if (is_boundary and len(acc_seg) >= max_chars * 0.35) or candidate_len > max_chars:
            packed.append((acc_seg, acc_sep))
            acc_seg, acc_sep = seg, sep
        else:
            acc_seg = acc_seg + acc_sep + seg
            acc_sep = sep
    if acc_seg or acc_sep:
        packed.append((acc_seg, acc_sep))

    # Assert exact byte-for-byte round-trip
    reassembled = ''.join(s + sp for s, sp in packed)
    if reassembled != masked_text:
        return None

    open_tags_list = _compute_open_tags_progression(packed, marker_lookup)
    parts: list[dict[str, Any]] = []
    for idx, ((seg, sep), open_tags) in enumerate(zip(packed, open_tags_list)):
        part_marker_tokens = set(_MARKER_TOKEN_RE.findall(seg))
        part_markers = [m for m in markers if m['token'] in part_marker_tokens]
        parts.append({
            'part_idx': idx,
            'total_parts': len(packed),
            'masked': seg,
            'sep': sep,
            'open_tags': open_tags,
            'part_markers': part_markers,
            'boundary_note': _detect_boundary_note(seg, marker_lookup),
        })
    return parts


def _split_sentences_plain(text: str) -> list[str]:
    cleaned = _MARKER_TOKEN_RE.sub(' ', text)
    cleaned = re.sub(r'\s+', ' ', cleaned).strip()
    if not cleaned:
        return []
    return [s.strip() for s in re.split(r'(?<=[.!?])\s+', cleaned) if s.strip()]


def tail_sentences(text: str, count: int = 2, max_chars: int = 320) -> str:
    sents = _split_sentences_plain(text)
    if not sents:
        return ''
    chosen = sents[-count:]
    out = ' '.join(chosen)
    if len(out) > max_chars:
        out = sents[-1][:max_chars].strip()
    return out


def head_sentences(text: str, count: int = 2, max_chars: int = 320) -> str:
    sents = _split_sentences_plain(text)
    if not sents:
        return ''
    chosen = sents[:count]
    out = ' '.join(chosen)
    if len(out) > max_chars:
        out = sents[0][:max_chars].strip()
    return out
