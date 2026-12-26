#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
eet_tool.py - token-efficient localization toolkit for Fallout: New Vegas mods
(ESP-ESM Translator / EET4 XML).

Commands:
  index-bdd [--bdd PATH] [--dump-xml PATH]  Index a BDD (XML, XML.GZ or EET4) into SQLite.
  lookup <query> [...] [--db PATH]          Instant 1C canon lookup in bdd.sqlite.
  prepare <mod.xml> --work <dir>            Validate XML, auto-match BDD, deduplicate, emit chunks.
  estimate <mod.xml> [--report PATH]        Estimate categories, tokens and requests without model calls.
  translate <mod.xml> --work <dir>          Prepare/resume, validate, and optionally assemble to --output PATH.
  progress --work <dir>                     Show chunk state, remaining indices, validation and usage.
  next-task --work <dir>                    Issue the next compact file-based task for an agent.
  submit-task --work <dir>                  Validate and accept an agent JSON response for an open task.
  export-review --work <dir>                Export pending review items to JSONL.
  import-review --work <dir>                Import and re-validate manual review decisions from JSONL.
  blind-sample / blind-score                Generate and score blind A-vs-B QA samples.
  build-glossary --work <dir>               Compile locked glossary.json and GLOSSARY.md.
  slice-glossary --work <dir> --chunk NAME  Micro-glossary with only terms present in the chunk.
  slice-all --work <dir>                    Micro-glossaries for all non-entity chunks.
  tm-import <mod.xml> [--db PATH]           Import translated pairs into cross-mod tm.sqlite.
  extract-pronouns --work <dir>             Extract existing translated dialogues containing vy/ty.
  audit <mod.xml> --work <dir>              Full QA audit (coverage, glyphs, encoding, tags, gender).
  apply <mod.xml> --work <dir> [--output]   Safely write translations into XML (BOM/CRLF preserved).

Only Python 3.10+ standard library is required.
"""

import argparse
import contextlib
import gzip
import hashlib
import io
import json
import math
import os
import re
import shutil
import sqlite3
import struct
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from decimal import Decimal, InvalidOperation
from pathlib import Path
from xml.sax.saxutils import escape

REPO_DIR = Path(__file__).resolve().parent

# ==== GAME CONFIG (Fallout New Vegas) ====
GAME_ID = 'Fallout New Vegas'
GAME_TITLE = 'Fallout: New Vegas'
GAME_LABEL = '1C Fallout: New Vegas'
CP1251 = True
BDD_FILE_NAME = 'BDD_FalloutNV_Eng-Rus.xml.gz'
BDD_SOURCE = r'D:\Projects\ESP\BDD\BDD_FalloutNV_Eng-Rus.eet'

# Glyph evidence from bdd.sqlite: ё=1, «=4, »=3, —=11, –=0, …=4, “=1, ”=1, ‘=3, ’=4.
# Every paired glyph family occurs -> nothing is forbidden.
FORBIDDEN_GLYPHS = set()

# D:\Projects\ESP\DEFGRUPS.txt, section "Fallout New Vegas".
ENTITY_GROUPS = {
    'ACTI', 'ALCH', 'AMEF', 'AMMO', 'APPA', 'ARMA', 'ARMO', 'AVIF', 'BOOK', 'BPTD', 'CCRD', 'CDCK',
    'CELL', 'CHAL', 'CHIP', 'CLAS', 'CMNY', 'CONT', 'CREA', 'CSNO', 'DOOR', 'ENCH', 'EXPL', 'EYES',
    'FACT', 'FLOR', 'FURN', 'GMST', 'HAIR', 'HDPT', 'IMOD', 'KEYM', 'LSCR', 'MESG', 'MGEF', 'MISC',
    'NOTE', 'NPC_', 'PERK', 'PROJ', 'QUST', 'RACE', 'RCCT', 'RCPE', 'REFR', 'REGN', 'REPU', 'SCPT',
    'SLGM', 'SPEL', 'TACT', 'TERM', 'WATR', 'WEAP', 'WRLD',
}

DIAL_TEXT_FIELDS = {
    ('DIAL', 'FULL'),
}

INFO_TEXT_FIELDS = {
    ('INFO', 'FULL'), ('INFO', 'NAM1'), ('INFO', 'RNAM'),
}

SCRIPT_FIELDS = set()

BOOK_TEXT_FIELDS = {
    ('BOOK', 'DESC'), ('MESG', 'DESC'), ('MESG', 'ITXT'), ('NOTE', 'TNAM'), ('PERK', 'DESC'),
    ('PERK', 'EPF2'), ('PERK', 'EPFD'), ('TERM', 'DESC'), ('TERM', 'ITXT'), ('TERM', 'RNAM'),
}

QUEST_TEXT_FIELDS = {
    ('QUST', 'CNAM'), ('QUST', 'NNAM'),
}

SKIP_FIELDS = {
    ('INFO', 'SCTX'), ('PERK', 'SCTX'), ('QUST', 'SCTX'),
    ('REFR', 'SCTX'), ('SCPT', 'SCTX'), ('TERM', 'SCTX'),
}
BOOK_PROSE_CHAMP = 'DESC'
BOOK_TITLE_CHAMP = 'FULL'
QUEST_TITLE_CHAMP = 'FULL'
TAG_CHECK_ALL = False
# ==== END GAME CONFIG ====

BUNDLED_BDD_GZ = REPO_DIR / 'data' / BDD_FILE_NAME
DEFAULT_BDD = BUNDLED_BDD_GZ if BUNDLED_BDD_GZ.exists() else (Path(BDD_SOURCE) if BDD_SOURCE else None)
DEFAULT_DB = REPO_DIR / 'data' / 'bdd.sqlite'

INTERNAL_EMPTY_DIALS = {
    'HELLO', 'GOODBYE', 'GREETING', 'ServiceRefusal', 'Question',
    'Assault', 'BarterBuyItem', 'BarterFail', 'BarterSellItem',
}
TAG_PAT = re.compile(r'<[^>]+>')
TAG_TOKEN = re.compile(r'<[^<>]+>|(?i:\[pagebreak\])|%[A-Za-z0-9_.]+%|(?<!\d)%[0-9.]*[a-zA-Z]')
_XML_BAD = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f]')
_EET_MAGIC = b'EET_'


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def _write_json_atomic(path: Path, data: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f'.{path.name}.', suffix='.tmp', dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            stream.write(json.dumps(data, ensure_ascii=False, indent=2) + '\n')
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink()
        raise


def _loads_json_no_duplicate_keys(text: str, path_label: str):
    def _reject_duplicates(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError(f'duplicate JSON key {key!r} in {path_label}')
            obj[key] = value
        return obj
    return json.loads(text, object_pairs_hook=_reject_duplicates)


def norm_text(s: str) -> str:
    return re.sub(r'\s+', ' ', (s or '').strip())


def has_forbidden(s: str) -> list:
    return [ch for ch in s if ch in FORBIDDEN_GLYPHS]


def strip_noisy_comm(comm: str) -> str:
    """Drop noisy Audio/Meshes lines from COMMENTAIRE, keep Sex/Race/Quest/Emotion/NPC."""
    if not comm:
        return ''
    kept = []
    for line in comm.splitlines():
        l = line.strip()
        if not l:
            continue
        if l.startswith(('Audio :', 'Meshes :')):
            continue
        kept.append(l)
    return ' | '.join(kept)


_FORMID_BRACKET = re.compile(r'\s*\[[0-9A-Fa-f]{8}\]')
_FORMID_PAREN = re.compile(r'\(\[[0-9A-Fa-f]{8}\]')
_COMM_SUFFIX = re.compile(r'\s*\((?:mod|file)\)\s*', re.I)
_SCTX_KEEP = re.compile(r'(?i)(setstage|addtopic|additem|removeitem|moddisposition|setav|forcegreet|messagebox|\bsay\b|disposition|reward|gold)')


def _clean_comm_value(v: str) -> str:
    v = _FORMID_BRACKET.sub('', v or '')
    v = _FORMID_PAREN.sub('(', v)
    v = _COMM_SUFFIX.sub('', v)
    return re.sub(r'\s+', ' ', v).strip(' ()')


def _parse_comm(comm: str) -> dict:
    d = {}
    for part in (comm or '').split(' | '):
        if ' : ' in part:
            k, v = part.split(' : ', 1)
        elif ':' in part:
            k, v = part.split(':', 1)
        else:
            continue
        d.setdefault(k.strip(), []).append(v.strip())
    return d


def _short_quest(q: str) -> str:
    q = q or ''
    q = re.sub(r'\(\[[0-9A-Fa-f]{8}\]\s*([^)]*)\)', r'\1', q)
    q = _FORMID_BRACKET.sub('', q)
    return re.sub(r'\s+', ' ', q).strip(' ()')


def _dominant_quest(quests: list[str]) -> str:
    """Return the most common quest, using a stable lexical tie-break."""
    counts = Counter(quests)
    if not counts:
        return '(General)'
    return min(counts, key=lambda quest: (-counts[quest], quest))


def _compact_meta(comm: str, header_quest: str = '') -> str:
    """Compress COMMENTAIRE to `Name | F | Race | Anger` (FormID and Quest dropped)."""
    d = _parse_comm(comm)
    bits = []
    npcs = [_clean_comm_value(x) for x in d.get('NPC', [])]
    npcs = [x for x in npcs if x]
    if len(npcs) == 1:
        bits.append(npcs[0])
    elif len(npcs) > 1:
        bits.append('MULTI (%d NPC)' % len(npcs))
    sex = (d.get('Sex') or [''])[0]
    sx = {'Мужчина': 'M', 'Женщина': 'F', 'Male': 'M', 'Female': 'F'}.get(sex)
    if sx:
        bits.append(sx)
    race = (d.get('Race') or [''])[0]
    if race:
        bits.append(race)
    emo = (d.get('EmotionType') or [''])[0]
    if emo:
        bits.append(emo)
    q = _short_quest((d.get('Quest') or [''])[0])
    if q and q != _short_quest(header_quest):
        bits.append('Q:' + q)
    nam2 = (d.get('Comment (NAM2)') or [''])[0].strip()
    if nam2:
        bits.append(nam2[:80])
    return ' | '.join(bits)


def _meaningful_sctx(sctx: str) -> str:
    if not sctx:
        return ''
    lines = [l.strip() for l in re.split(r'\s*;\s*', sctx) if l.strip()]
    keep = [l for l in lines if _SCTX_KEEP.search(l)]
    return ' ; '.join(keep)[:120]


# ============================================================================
# 1. index-bdd (XML / XML.GZ / EET4)
# ============================================================================
def _read_exact(fh, n: int) -> bytes:
    data = fh.read(n)
    if len(data) != n:
        raise ValueError('unexpected end of file')
    return data


def _read_u32(fh) -> int:
    return struct.unpack('<I', _read_exact(fh, 4))[0]


def _read_u16(fh) -> int:
    return struct.unpack('<H', _read_exact(fh, 2))[0]


def _body_string(body: bytes, pos: int):
    if pos + 4 > len(body):
        raise ValueError('truncated string length')
    n = struct.unpack_from('<I', body, pos)[0]
    pos += 4
    if pos + n > len(body):
        raise ValueError('truncated string data')
    return body[pos:pos + n].decode('utf-8'), pos + n


def _read_string(fh) -> str:
    return _read_exact(fh, _read_u32(fh)).decode('utf-8')


def _iter_eet_entries(path: Path):
    """Yield (GRUP, FORMID, EDID, CHAMP, ORIGINAL, TRADUIT) from an EET4 binary database.

    Two layouts exist in the wild: the modern size-prefixed records (with a
    GAME header) and the legacy sequential records (LINE header, fixed tail).
    """
    with open(path, 'rb') as fh:
        if _read_exact(fh, 4) != _EET_MAGIC:
            raise ValueError(f'not an EET4 file: {path}')
        _read_u32(fh)  # format version
        _read_u32(fh)  # format sub-version
        marker = _read_exact(fh, 4)
        legacy = marker != b'GAME'
        if not legacy:
            _read_u16(fh)  # game id
            marker = _read_exact(fh, 4)
        if marker != b'LINE':
            raise ValueError('EET4: missing LINE section')
        count = _read_u32(fh)
        for _ in range(count):
            if legacy:
                vals = [_read_string(fh) for _ in range(6)]
                _read_u32(fh); _read_u32(fh); _read_u16(fh); _read_u32(fh); _read_u32(fh)
            else:
                size = _read_u32(fh)
                body = _read_exact(fh, size)
                pos = 0
                vals = []
                for _ in range(6):
                    value, pos = _body_string(body, pos)
                    vals.append(value)
            grup, formid, edid, champ, original, traduit = vals
            yield grup, formid, edid, champ, original, traduit


def _iter_bdd_xml(path: Path):
    opener = gzip.open if path.suffix.lower() in ('.gz', '.gzip') else open
    with opener(str(path), 'rb') as fh:
        for _, elem in ET.iterparse(fh, events=('end',)):
            if elem.tag == 'BDD':
                yield (
                    elem.findtext('GRUP') or '',
                    elem.findtext('ID') or '',
                    elem.findtext('EDID') or '',
                    elem.findtext('CHAMP') or '',
                    elem.findtext('ORIGINAL') or '',
                    elem.findtext('TRADUIT') or '',
                )
                elem.clear()


def _iter_bdd_entries(path: Path):
    if path.suffix.lower() == '.eet':
        yield from _iter_eet_entries(path)
    else:
        yield from _iter_bdd_xml(path)


def _xml_text(value: str) -> str:
    return escape(_XML_BAD.sub('', value or ''))


def _dump_bdd_xml_gz(src: Path, dst: Path) -> int:
    """Normalize any supported BDD into the EET BDD XML schema, gzip-compressed."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + '.tmp')
    total = 0
    try:
        with gzip.open(tmp, 'wt', encoding='utf-8', newline='\n', compresslevel=9) as fh:
            fh.write('<?xml version="1.0" standalone="yes"?>\n<DocumentElement>\n')
            for idx, (grup, formid, edid, champ, original, traduit) in enumerate(_iter_bdd_entries(src), 1):
                if not original.strip() or not traduit.strip() or original.strip() == traduit.strip():
                    continue
                total += 1
                fh.write('  <BDD>\n')
                for tag, value in (
                    ('GRUP', grup), ('ID', formid), ('EDID', edid), ('CHAMP', champ),
                    ('ORIGINAL', original), ('TRADUIT', traduit),
                ):
                    if value:
                        fh.write(f'    <{tag}>{_xml_text(value)}</{tag}>\n')
                    else:
                        fh.write(f'    <{tag} />\n')
                fh.write('    <PERSO />\n')
                fh.write(f'    <INDEX>{idx}</INDEX>\n')
                fh.write('  </BDD>\n')
            fh.write('</DocumentElement>\n')
        os.replace(tmp, dst)
    except Exception:
        if tmp.exists():
            tmp.unlink()
        raise
    return total


def _index_bdd_file(bdd_path: Path, db_path: Path):
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()

    conn = sqlite3.connect(str(db_path))
    cur = conn.cursor()
    cur.execute('''
        CREATE TABLE bdd (
            grup TEXT,
            champ TEXT,
            edid TEXT,
            orig TEXT,
            orig_norm TEXT,
            orig_lower TEXT,
            trad TEXT
        )
    ''')

    batch = []
    total = 0
    for grup, _formid, edid, champ, original, traduit in _iter_bdd_entries(bdd_path):
        on = norm_text(original)
        if on and traduit.strip() and original.strip() != traduit.strip():
            batch.append((grup, champ, edid, original, on, on.lower(), traduit))
            total += 1
            if len(batch) >= 5000:
                cur.executemany('INSERT INTO bdd VALUES (?,?,?,?,?,?,?)', batch)
                batch.clear()
    if batch:
        cur.executemany('INSERT INTO bdd VALUES (?,?,?,?,?,?,?)', batch)

    cur.execute('CREATE INDEX idx_exact ON bdd(grup, champ, edid, orig_norm)')
    cur.execute('CREATE INDEX idx_gcn ON bdd(grup, champ, orig_norm)')
    cur.execute('CREATE INDEX idx_lower ON bdd(orig_lower)')
    conn.commit()
    conn.close()
    print(f'Indexed {total:,} BDD entries -> {db_path} ({db_path.stat().st_size:,} bytes)')


def _ensure_db(db_path: Path):
    if db_path.exists():
        return
    if db_path.resolve() == DEFAULT_DB.resolve() and BUNDLED_BDD_GZ.exists():
        print(f'First run: building {db_path} from bundled {BUNDLED_BDD_GZ.name}...')
        _index_bdd_file(BUNDLED_BDD_GZ, db_path)


def cmd_index_bdd(args):
    bdd = Path(args.bdd) if args.bdd else None
    if bdd is None or not bdd.exists():
        sys.exit('BDD not found. Put the BDD file into data/ or pass --bdd PATH.')
    if args.dump_xml:
        dst = Path(args.dump_xml)
        if bdd.resolve() == dst.resolve():
            sys.exit('--dump-xml must differ from --bdd')
        count = _dump_bdd_xml_gz(bdd, dst)
        print(f'Wrote {count:,} BDD entries -> {dst} ({dst.stat().st_size:,} bytes)')
        bdd = dst
    _index_bdd_file(bdd, Path(args.db))


# ============================================================================
# 2. lookup
# ============================================================================
def cmd_lookup(args):
    db_path = Path(args.db)
    _ensure_db(db_path)
    if not db_path.exists():
        sys.exit(f'BDD SQLite not found: {db_path}. Run `index-bdd` first.')
    conn = sqlite3.connect(str(db_path))
    cur = conn.cursor()
    for q in args.queries:
        ql = norm_text(q).lower()
        rows = cur.execute(
            'SELECT DISTINCT grup, champ, orig_norm, trad FROM bdd WHERE orig_lower = ? LIMIT 8',
            (ql,)
        ).fetchall()
        if not rows:
            rows = cur.execute(
                'SELECT DISTINCT grup, champ, orig_norm, trad FROM bdd WHERE orig_lower LIKE ? AND length(orig_norm) < 70 LIMIT 8',
                (f'%{ql}%',)
            ).fetchall()
        print(f'=== {q} ===')
        if not rows:
            print('  (no match)')
        for g, c, o, t in rows:
            print(f'  [{g}.{c}] {o} -> {t[:120]}')
    conn.close()


# ============================================================================
# 3. prepare
# ============================================================================
_BDD_CACHE = {}


def _sqlite_readonly_connection(db_path: Path):
    return sqlite3.connect(f'{db_path.resolve().as_uri()}?mode=ro', uri=True)


def _load_bdd_dicts(db_path: Path, need=('exact', 'gcn', 'terms'), *, readonly=False, allow_create=True):
    """Load (and memoize) lookup maps from bdd.sqlite.

    `need` limits which maps are built: prepare only needs exact/gcn,
    slice-glossary only needs terms.
    """
    if allow_create:
        _ensure_db(db_path)
    if not db_path.exists():
        return {}, {}, {}
    mtime = db_path.stat().st_mtime
    cache_key = (str(db_path.resolve()), mtime, tuple(sorted(need)))
    if cache_key in _BDD_CACHE:
        return _BDD_CACHE[cache_key]

    exact, gcn, term_map = {}, {}, {}
    term_exclude = DIAL_TEXT_FIELDS | INFO_TEXT_FIELDS | SCRIPT_FIELDS | BOOK_TEXT_FIELDS | QUEST_TEXT_FIELDS
    conn = _sqlite_readonly_connection(db_path) if readonly else sqlite3.connect(str(db_path))
    cur = conn.cursor()
    try:
        for g, c, ed, on, trad in cur.execute('SELECT grup, champ, edid, orig_norm, trad FROM bdd'):
            if has_forbidden(trad):
                continue
            if 'exact' in need:
                exact.setdefault((g, c, ed, on), trad)
            if 'gcn' in need:
                gcn.setdefault((g, c, on), trad)
            if 'terms' in need and (g, c) not in term_exclude and 3 <= len(on) <= 55:
                term_map.setdefault(on.lower(), (on, trad.replace('~', ''), g))
    finally:
        conn.close()
    result = (exact, gcn, term_map)
    _BDD_CACHE[cache_key] = result
    return result


def _load_bdd_book_refs(db_path: Path):
    by_edid, by_plain, anchors = {}, {}, []
    _ensure_db(db_path)
    if not db_path.exists():
        return by_edid, by_plain, anchors
    conn = sqlite3.connect(str(db_path))
    for ed, orig, trad in conn.execute(
        'SELECT edid, orig, trad FROM bdd WHERE grup = ? AND champ = ?',
        ('BOOK', BOOK_PROSE_CHAMP),
    ):
        if has_forbidden(trad):
            continue
        if ed:
            by_edid.setdefault(ed.lower(), (ed, trad))
        plain = norm_text(TAG_PAT.sub(' ', orig)).lower()
        if len(plain) >= 40:
            by_plain.setdefault(plain, (ed, trad))
        if len(plain) >= 300:
            mid = len(plain) // 2
            anchors.append((ed, trad, len(plain), (plain[120:240], plain[mid:mid + 120])))
    conn.close()
    return by_edid, by_plain, anchors


def _match_bdd_book_ref(edid: str, orig: str, by_edid: dict, by_plain: dict, anchors=()):
    plain = norm_text(TAG_PAT.sub(' ', orig)).lower()
    if len(plain) >= 40 and plain in by_plain:
        bed, trad = by_plain[plain]
        return {'match': 'text', 'edid': bed, 'ru': trad}
    el = (edid or '').lower()
    if el in by_edid:
        bed, trad = by_edid[el]
        return {'match': 'edid', 'edid': bed, 'ru': trad}
    base = re.sub(r'\d+$', '', el)
    if len(base) >= 6 and base in by_edid:
        bed, trad = by_edid[base]
        return {'match': 'edid', 'edid': bed, 'ru': trad}
    if len(plain) >= 300 and anchors:
        plen = len(plain)
        for bed, trad, blen, snips in anchors:
            if 0.5 <= plen / blen <= 2.0 and any(s in plain for s in snips):
                return {'match': 'partial', 'edid': bed, 'ru': trad}
    return None


PLAN_CATEGORY_ORDER = (
    'excluded_technical',
    'status_review',
    'already_translated',
    'bdd',
    'tm',
    'duplicate',
    'template',
    'model',
    'unsupported',
)


def _status_review_reason(e) -> str | None:
    status = e.findtext('STATUS') or ''
    if status not in ('80', '98', '99'):
        return None
    grup = e.findtext('GRUP') or ''
    champ = e.findtext('CHAMP') or ''
    edid = e.findtext('EDID') or ''
    translated = e.findtext('TRADUIT') or ''
    if status == '80':
        return 'status_80_requires_review'
    if not translated.strip() and not (grup == 'DIAL' and (grup, champ) in DIAL_TEXT_FIELDS and edid in INTERNAL_EMPTY_DIALS):
        return 'empty_translation'
    if ' !' in translated or ' ?' in translated or 'Begr' in translated:
        return 'suspect_translation_text'
    if has_forbidden(translated):
        return 'forbidden_glyph'
    return None


def _status_review_row(idx: int, e) -> dict:
    return {
        'idx': idx,
        'status': e.findtext('STATUS') or '',
        'grup': e.findtext('GRUP') or '',
        'champ': e.findtext('CHAMP') or '',
        'edid': e.findtext('EDID') or '',
        'orig': e.findtext('ORIGINAL') or '',
        'trad': e.findtext('TRADUIT') or '',
        'comm': strip_noisy_comm(e.findtext('COMMENTAIRE') or ''),
    }


def _has_prepare_handler(grup: str, champ: str) -> bool:
    # In New Vegas prepare, every non-excluded STATUS=0 field is routed to scripts,
    # books, quests, dialogues, or entities (fallback).
    return True


def build_translation_plan(esps: list, bdd_exact: dict, bdd_gcn: dict, tm: dict) -> dict:
    """Return the shared, in-memory index plan used by prepare, estimate, and translate."""
    indices_by_category = {category: [] for category in PLAN_CATEGORY_ORDER}
    category_by_idx = {}
    bdd_auto, tm_auto, duplicate_map = {}, {}, {}
    status_issues, uncovered_fields = [], []
    tm_skipped = 0
    seen_books, seen_info = {}, {}

    def assign(idx: int, category: str) -> None:
        if idx in category_by_idx:
            raise ValueError(f'Index {idx} was assigned to more than one plan category')
        category_by_idx[idx] = category
        indices_by_category[category].append(idx)

    for idx, e in enumerate(esps):
        grup = e.findtext('GRUP') or ''
        champ = e.findtext('CHAMP') or ''
        status = e.findtext('STATUS') or ''
        edid = e.findtext('EDID') or ''
        original = e.findtext('ORIGINAL') or ''
        translated = e.findtext('TRADUIT') or ''
        normalized = norm_text(original)

        if status == '-1' or grup == 'TES4' or (grup, champ) in SKIP_FIELDS:
            assign(idx, 'excluded_technical')
            continue

        if _status_review_reason(e):
            assign(idx, 'status_review')
            status_issues.append(_status_review_row(idx, e))
            continue

        if status != '0' or translated.strip():
            assign(idx, 'already_translated')
            continue

        if grup == 'DIAL' and (grup, champ) in DIAL_TEXT_FIELDS and edid in INTERNAL_EMPTY_DIALS:
            assign(idx, 'already_translated')
            continue

        hit = bdd_exact.get((grup, champ, edid, normalized))
        if not hit:
            hit = bdd_gcn.get((grup, champ, normalized))
        if hit and not _validate_record_translation(e, hit)[0]:
            bdd_auto[idx] = hit
            assign(idx, 'bdd')
            continue

        tm_hit = tm.get((grup, champ, normalized)) if tm else None
        if tm_hit:
            if (grup, champ) in INFO_TEXT_FIELDS and _tm_unsafe(tm_hit):
                tm_skipped += 1
            elif not _validate_record_translation(e, tm_hit)[0]:
                tm_auto[idx] = tm_hit
                assign(idx, 'tm')
                continue
            else:
                tm_skipped += 1

        if (grup, champ) in BOOK_TEXT_FIELDS:
            if normalized in seen_books:
                duplicate_map[idx] = seen_books[normalized]
                assign(idx, 'duplicate')
                continue
            seen_books[normalized] = idx
        elif (grup, champ) in INFO_TEXT_FIELDS:
            comm = strip_noisy_comm(e.findtext('COMMENTAIRE') or '')
            speaker_match = re.search(r'NPC : ([^|]+)', comm)
            speaker = speaker_match.group(1).strip() if speaker_match else ''
            if speaker and len(original) > 25:
                dedup_key = (speaker, normalized)
                if dedup_key in seen_info:
                    duplicate_map[idx] = seen_info[dedup_key]
                    assign(idx, 'duplicate')
                    continue
                seen_info[dedup_key] = idx

        if _has_prepare_handler(grup, champ):
            assign(idx, 'model')
        else:
            assign(idx, 'unsupported')
            uncovered_fields.append({
                'idx': idx,
                'grup': grup,
                'champ': champ,
                'reason': f'unsupported field {grup}.{champ}',
            })

    context_indices = set()
    dialogue_unit = []

    def mark_context(unit: list[int]) -> None:
        if unit and any(category_by_idx[idx] in ('model', 'template') for idx in unit):
            context_indices.update(unit)

    for idx, e in enumerate(esps):
        grup = e.findtext('GRUP') or ''
        champ = e.findtext('CHAMP') or ''
        if (grup, champ) in DIAL_TEXT_FIELDS:
            mark_context(dialogue_unit)
            dialogue_unit = [idx]
        elif ((grup, champ) in INFO_TEXT_FIELDS or (grup == 'INFO' and champ == 'SCTX')) and dialogue_unit:
            dialogue_unit.append(idx)
    mark_context(dialogue_unit)

    context_set = set(context_indices)
    category_counts = {category: len(indices_by_category[category]) for category in PLAN_CATEGORY_ORDER}
    if sum(category_counts.values()) != len(esps) or len(category_by_idx) != len(esps):
        raise ValueError('Translation plan did not assign every ESP index exactly once')

    return {
        'schema_version': 1,
        'total_esps': len(esps),
        'indices_by_category': indices_by_category,
        'category_by_idx': category_by_idx,
        'category_counts': category_counts,
        'bdd_auto': bdd_auto,
        'tm_auto': tm_auto,
        'tm_skipped': tm_skipped,
        'duplicate_map': duplicate_map,
        'status_issues': status_issues,
        'context_indices': sorted(context_indices),
        'context_by_idx': {idx: idx in context_set for idx in range(len(esps))},
        'uncovered_fields': uncovered_fields,
    }


def _translation_plan_summary(plan: dict) -> dict:
    indices = plan['indices_by_category']
    index_hashes = {
        category: _sha256_bytes(json.dumps(values, separators=(',', ':')).encode('ascii'))
        for category, values in indices.items()
    }
    required_categories = ('status_review', 'bdd', 'tm', 'duplicate', 'template', 'model')
    required = sorted({idx for category in required_categories for idx in indices[category]})
    return {
        'schema_version': plan['schema_version'],
        'total_esps': plan['total_esps'],
        'category_counts': plan['category_counts'],
        'category_idx_sha256': index_hashes,
        'context_count': len(plan['context_indices']),
        'context_idx_sha256': _sha256_bytes(json.dumps(plan['context_indices'], separators=(',', ':')).encode('ascii')),
        'required_indices': required,
        'uncovered_fields': plan['uncovered_fields'],
    }


_ONLY_KIND_ALIASES = {
    'entity': 'entity', 'entities': 'entity', 'ent': 'entity',
    'script': 'script', 'scripts': 'script',
    'quest': 'quest', 'quests': 'quest',
    'book': 'book', 'books': 'book',
    'dialogue': 'dialogue', 'dialogues': 'dialogue', 'dial': 'dialogue',
}


def _parse_only_kinds(raw: str | None) -> set[str] | None:
    if not raw or not str(raw).strip():
        return None
    out: set[str] = set()
    bad: list[str] = []
    for part in str(raw).split(','):
        token = part.strip().lower()
        if not token:
            continue
        mapped = _ONLY_KIND_ALIASES.get(token)
        if mapped is None:
            bad.append(token)
        else:
            out.add(mapped)
    if bad:
        _modern_fail(2, f'ARGUMENT ERROR: unknown --only kind(s): {", ".join(bad)}. Allowed: entity, script, quest, book, dialogue')
    return out or None


def _kind_for_esp(e) -> str:
    g, c = e.findtext('GRUP') or '', e.findtext('CHAMP') or ''
    if (g, c) in SCRIPT_FIELDS:
        return 'script'
    if (g, c) in BOOK_TEXT_FIELDS:
        return 'book'
    if (g, c) in QUEST_TEXT_FIELDS:
        return 'quest'
    if (g, c) in DIAL_TEXT_FIELDS or (g, c) in INFO_TEXT_FIELDS:
        return 'dialogue'
    if g in ENTITY_GROUPS or (g in ('BOOK', 'QUST') and c == 'FULL'):
        return 'entity'
    return 'other'


def cmd_prepare(args):
    mod_path = Path(args.mod_xml)
    work_dir = Path(args.work)
    chunks_dir = work_dir / 'chunks'
    out_dir = work_dir / 'out'
    chunks_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)

    # Backup original (guard against reusing --work for a different mod XML)
    backup = work_dir / 'orig_backup.xml'
    manifest_path = work_dir / 'manifest.json'
    previous_manifest = {}
    if manifest_path.exists():
        try:
            previous_manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        except (json.JSONDecodeError, UnicodeDecodeError) as ex:
            sys.exit(f'ABORTED: Invalid manifest {manifest_path}: {ex}')
        if not isinstance(previous_manifest, dict):
            sys.exit(f'ABORTED: Manifest must be a JSON object: {manifest_path}')
    if backup.exists() and previous_manifest:
        prev_mod = previous_manifest.get('mod_xml')
        if prev_mod and Path(prev_mod).resolve() != mod_path.resolve():
            sys.exit(f'ABORTED: {work_dir} was prepared for {prev_mod}, not {mod_path}. Use a separate --work dir.')
        # Guard against accidentally wiping/re-bucketing a work/ folder that already has translations
        if not getattr(args, 'force', False):
            existing_out_files = [
                p for p in out_dir.glob('*.json')
                if p.name not in ('_bdd_auto.json', '_tm_auto.json') and p.stat().st_size > 4
            ]
            has_db = (work_dir / 'state' / 'project.sqlite').is_file()
            if existing_out_files or has_db:
                sys.exit(
                    f'ABORTED: {work_dir} already contains existing translation progress '
                    f'({len(existing_out_files)} out/*.json file(s), state_db={has_db}). '
                    'Refusing to overwrite chunks/manifest. Use progress/next-task to continue, '
                    'choose a new --work dir, or pass --force.'
                )
    if not backup.exists():
        shutil.copy2(mod_path, backup)

    raw = backup.read_bytes()
    has_bom = raw.startswith(b'\xef\xbb\xbf')
    has_crlf = b'\r\n' in raw
    try:
        root = ET.parse(backup).getroot()
    except ET.ParseError as ex:
        sys.exit(f'ERROR: XML is truncated or malformed! ({ex}) Re-export from ESP-ESM Translator.')
    if root.tag != 'DocumentElement':
        sys.exit(f'ERROR: Unsupported XML schema root <{root.tag}>; expected EET4 <DocumentElement>.')
    esps = root.findall('ESP')
    if not esps:
        sys.exit('ERROR: XML contains 0 <ESP> records; nothing to prepare.')

    try:
        bdd_exact, bdd_gcn, _ = _load_bdd_dicts(Path(args.db), need=('exact', 'gcn'))
        tm_path = Path(args.tm) if getattr(args, 'tm', None) else REPO_DIR / 'data' / 'tm.sqlite'
        tm = _load_tm(tm_path)
    except sqlite3.DatabaseError as ex:
        sys.exit(f'ERROR: Corrupt or unreadable SQLite database ({ex}).')
    plan = build_translation_plan(esps, bdd_exact, bdd_gcn, tm)

    q_titles = {e.findtext('ID'): (e.findtext('ORIGINAL') or '') for e in esps if e.findtext('GRUP') == 'QUST' and e.findtext('CHAMP') == QUEST_TITLE_CHAMP}
    b_titles = {e.findtext('ID'): (e.findtext('ORIGINAL') or '') for e in esps if e.findtext('GRUP') == 'BOOK' and e.findtext('CHAMP') == BOOK_TITLE_CHAMP}

    bdd_auto = {str(idx): text for idx, text in plan['bdd_auto'].items()}
    tm_auto = {str(idx): text for idx, text in plan['tm_auto'].items()}
    tm_skipped = plan['tm_skipped']
    status_issues = plan['status_issues']
    ent_items, scpt_items, qcnam_items, book_items = [], [], [], []
    dups_map = {str(duplicate): str(primary) for duplicate, primary in plan['duplicate_map'].items()}

    # First pass: emit model tasks from the shared classification plan.
    for i, e in enumerate(esps):
        g, c = e.findtext('GRUP') or '', e.findtext('CHAMP') or ''
        ed = e.findtext('EDID') or ''
        o = e.findtext('ORIGINAL') or ''
        if plan['category_by_idx'][i] != 'model':
            continue

        comm_clean = strip_noisy_comm(e.findtext('COMMENTAIRE') or '')
        if (g, c) in SCRIPT_FIELDS:
            scpt_items.append({'idx': i, 'grup': g, 'champ': c, 'edid': ed, 'orig': o, 'comm': comm_clean})
        elif (g, c) in BOOK_TEXT_FIELDS:
            book_items.append({'idx': i, 'edid': ed, 'title': b_titles.get(e.findtext('ID'), ''), 'words': len(o.split()), 'orig': o})
        elif (g, c) in QUEST_TEXT_FIELDS:
            qcnam_items.append({'idx': i, 'edid': ed, 'quest_title': q_titles.get(e.findtext('ID'), ''), 'orig': o, 'comm': comm_clean})
        elif (g, c) in DIAL_TEXT_FIELDS or (g, c) in INFO_TEXT_FIELDS:
            continue  # handled by the dialogue pass
        else:
            ent_items.append({'idx': i, 'grup': g, 'champ': c, 'edid': ed, 'orig': o, 'comm': comm_clean})

    # Second pass: dialogues grouped by quest.
    dial_units, cur_entries = [], []
    for i, e in enumerate(esps):
        g, c = e.findtext('GRUP') or '', e.findtext('CHAMP') or ''
        ed = e.findtext('EDID') or ''
        o = e.findtext('ORIGINAL') or ''
        if (g, c) in DIAL_TEXT_FIELDS:
            if cur_entries and any(x['translate'] for x in cur_entries):
                qs = [x['quest'] for x in cur_entries if x.get('quest')]
                dom_q = _dominant_quest(qs)
                w = sum(len(x['orig'].split()) for x in cur_entries if x['translate'])
                dial_units.append({'quest': dom_q, 'entries': cur_entries, 'words': w})
            cur_entries = [{
                'idx': i, 'grup': g, 'champ': c, 'edid': ed, 'orig': o,
                'trad': e.findtext('TRADUIT') or '',
                'translate': plan['category_by_idx'][i] in ('model', 'template'),
                'quest': '',
            }]
        elif (g, c) in INFO_TEXT_FIELDS:
            comm_clean = strip_noisy_comm(e.findtext('COMMENTAIRE') or '')
            mq = re.search(r'Quest : ([^|]+)', comm_clean)
            q = mq.group(1).strip() if mq else ''
            need_tr = plan['category_by_idx'][i] in ('model', 'template')
            cur_entries.append({
                'idx': i, 'grup': g, 'champ': c, 'id': e.findtext('ID'), 'edid': ed,
                'index': e.findtext('INDEX'), 'orig': o, 'trad': e.findtext('TRADUIT') or '',
                'translate': need_tr, 'comm': comm_clean, 'quest': q
            })
        elif g == 'INFO' and c == 'SCTX' and cur_entries:
            txt = (e.findtext('ORIGINAL') or '').strip()
            if txt:
                cur_entries[-1]['sctx'] = ' ; '.join(l.strip() for l in txt.splitlines() if l.strip() and not l.strip().startswith(';'))[:120]

    if cur_entries and any(x['translate'] for x in cur_entries):
        qs = [x['quest'] for x in cur_entries if x.get('quest')]
        dom_q = _dominant_quest(qs)
        w = sum(len(x['orig'].split()) for x in cur_entries if x['translate'])
        dial_units.append({'quest': dom_q, 'entries': cur_entries, 'words': w})

    # Split huge DIALs (GREETING/HELLO) by quest.
    expanded = []
    for u in dial_units:
        if u['words'] > args.chunk_words:
            hdr = u['entries'][0]
            by_q = defaultdict(list)
            for x in u['entries'][1:]:
                by_q[x.get('quest') or '(General)'].append(x)
            first = True
            for qk, elist in sorted(by_q.items()):
                h = dict(hdr)
                if not first:
                    h['translate'] = False
                first = False
                sub = [h] + elist
                w = sum(len(x['orig'].split()) for x in sub if x['translate'])
                if any(x['translate'] for x in sub):
                    expanded.append({'quest': qk, 'entries': sub, 'words': w})
        else:
            expanded.append(u)
    expanded.sort(key=lambda x: x['quest'])

    prepared_model_indices = {
        item['idx'] for item in ent_items + scpt_items + qcnam_items + book_items
    }
    prepared_model_indices.update(
        item['idx']
        for unit in expanded
        for item in unit['entries']
        if item['translate']
    )
    planned_model_indices = set(plan['indices_by_category']['model'])
    if prepared_model_indices != planned_model_indices:
        missing = sorted(planned_model_indices - prepared_model_indices)
        extra = sorted(prepared_model_indices - planned_model_indices)
        sys.exit(f'ERROR: prepare output does not match translation plan (missing={missing[:10]}, extra={extra[:10]})')

    (out_dir / '_bdd_auto.json').write_text(json.dumps(bdd_auto, ensure_ascii=False, indent=2), encoding='utf-8')
    (out_dir / '_tm_auto.json').write_text(json.dumps(tm_auto, ensure_ascii=False, indent=2), encoding='utf-8')
    (work_dir / 'dups.json').write_text(json.dumps(dups_map, ensure_ascii=False, indent=2), encoding='utf-8')
    (work_dir / 'status_issues.json').write_text(json.dumps(status_issues, ensure_ascii=False, indent=2), encoding='utf-8')

    manifest = {
        'schema_version': 1,
        'mod_xml': str(mod_path),
        'source_xml_sha256': _sha256_bytes(raw),
        'total_esps': len(esps),
        'bom': has_bom,
        'crlf': has_crlf,
        'bdd_auto': len(bdd_auto),
        'tm_auto': len(tm_auto),
        'tm_skipped': tm_skipped,
        'deduplicated': len(dups_map),
        'status_issues': len(status_issues),
        'translation_plan': _translation_plan_summary(plan),
        'chunks': {},
    }
    if (
        previous_manifest
        and not previous_manifest.get('source_xml_sha256')
        and mod_path.exists()
        and _sha256_bytes(mod_path.read_bytes()) != manifest['source_xml_sha256']
    ):
        manifest['legacy_target_unverified'] = True

    def write_ent_chunk(name, items):
        if not items:
            return
        lines = []
        for x in items:
            meta = f" ({x['comm']})" if x['comm'] else ''
            lines.append(f"[{x['idx']}] {x['grup']}.{x['champ']} {x['edid']}{meta}: {x['orig']}")
        (chunks_dir / f'{name}.txt').write_text('\n'.join(lines) + '\n', encoding='utf-8')
        (chunks_dir / f'{name}.meta.json').write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding='utf-8')
        manifest['chunks'][name] = {'type': 'entity', 'count': len(items), 'words': sum(len(x['orig'].split()) for x in items)}

    for ci in range(0, len(ent_items), 900):
        sub = ent_items[ci:ci + 900]
        write_ent_chunk(f'ent_{ci // 900 + 1:02d}', sub)

    if scpt_items:
        s_batches, cur_s, cur_sw = [], [], 0
        for x in scpt_items:
            w = len(x['orig'].split())
            if cur_s and (cur_sw + w > args.chunk_words or len(cur_s) >= 600):
                s_batches.append((cur_sw, cur_s)); cur_s, cur_sw = [], 0
            cur_s.append(x); cur_sw += w
        if cur_s:
            s_batches.append((cur_sw, cur_s))
        for si, (sw, batch) in enumerate(s_batches, 1):
            name = 'scripts' if len(s_batches) == 1 else f'scripts_{si:02d}'
            lines = [f"[{x['idx']}] {x['grup']}.{x['champ']} {x['edid']} | {x['comm']}\n  {x['orig']}" for x in batch]
            (chunks_dir / f'{name}.txt').write_text('\n'.join(lines) + '\n', encoding='utf-8')
            (chunks_dir / f'{name}.meta.json').write_text(json.dumps(batch, ensure_ascii=False, indent=2), encoding='utf-8')
            manifest['chunks'][name] = {'type': 'script', 'count': len(batch), 'words': sw}

    if qcnam_items:
        q_batches, cur_qb, cur_qw = [], [], 0
        for x in qcnam_items:
            w = len(x['orig'].split())
            if cur_qb and (cur_qw + w > args.chunk_words or len(cur_qb) >= 450) and x['edid'] != cur_qb[-1]['edid']:
                q_batches.append((cur_qw, cur_qb)); cur_qb, cur_qw = [], 0
            cur_qb.append(x); cur_qw += w
        if cur_qb:
            q_batches.append((cur_qw, cur_qb))
        for qi, (qw, batch) in enumerate(q_batches, 1):
            name = 'quests' if len(q_batches) == 1 else f'quests_{qi:02d}'
            lines, cur_q = [], None
            for x in batch:
                if x['edid'] != cur_q:
                    cur_q = x['edid']
                    lines.append(f"\n=== QUEST {cur_q}: {x['quest_title']} ===")
                lines.append(f"[{x['idx']}] ({x['comm']}) {x['orig']}")
            (chunks_dir / f'{name}.txt').write_text('\n'.join(lines) + '\n', encoding='utf-8')
            (chunks_dir / f'{name}.meta.json').write_text(json.dumps(batch, ensure_ascii=False, indent=2), encoding='utf-8')
            manifest['chunks'][name] = {'type': 'quest', 'count': len(batch), 'words': qw}

    book_refs = {}
    if book_items:
        b_edid, b_plain, b_anchors = _load_bdd_book_refs(Path(args.db))
        for b in book_items:
            ref = _match_bdd_book_ref(b['edid'], b['orig'], b_edid, b_plain, b_anchors)
            if ref:
                b['1c_ref'] = f"{ref['match']}:{ref['edid']}"
                book_refs[str(b['idx'])] = ref

    b_batches, cur_b, cur_w = [], [], 0
    for b in book_items:
        if cur_b and cur_w + b['words'] > args.chunk_words:
            b_batches.append((cur_w, cur_b)); cur_b, cur_w = [], 0
        cur_b.append(b); cur_w += b['words']
    if cur_b:
        b_batches.append((cur_w, cur_b))
    for bi, (bw, batch) in enumerate(b_batches, 1):
        name = f'books_{bi:02d}'
        (chunks_dir / f'{name}.json').write_text(json.dumps(batch, ensure_ascii=False, indent=2), encoding='utf-8')
        refs_in_batch = {str(b['idx']): book_refs[str(b['idx'])] for b in batch if str(b['idx']) in book_refs}
        if refs_in_batch:
            (chunks_dir / f'{name}_1c_refs.json').write_text(json.dumps(refs_in_batch, ensure_ascii=False, indent=2), encoding='utf-8')
        manifest['chunks'][name] = {'type': 'book', 'count': len(batch), 'words': bw}

    d_batches, cur_d, cur_dw = [], [], 0
    for u in expanded:
        if cur_d and cur_dw + u['words'] > args.chunk_words:
            d_batches.append((cur_dw, cur_d)); cur_d, cur_dw = [], 0
        cur_d.append(u); cur_dw += u['words']
    if cur_d:
        d_batches.append((cur_dw, cur_d))

    for di, (dw, batch) in enumerate(d_batches, 1):
        name = f'dial_{di:02d}'
        lines = []
        tr_idxs = []
        for u in batch:
            lines.append(f"\n## QUEST: {_short_quest(u['quest']) or '(General)'}")
            for x in u['entries']:
                tag = '' if x['translate'] else '[CTX] '
                if x['translate']:
                    tr_idxs.append(x['idx'])
                if x['grup'] == 'DIAL':
                    lines.append(f"{tag}[{x['idx']}] DIAL ({x['edid']}): {x['orig']}")
                else:
                    meta = _compact_meta(x.get('comm', ''), u['quest'])
                    sctx = _meaningful_sctx(x.get('sctx', ''))
                    head = ' | '.join(p for p in (meta, ('SCTX: ' + sctx) if sctx else '') if p)
                    lines.append(f"{tag}[{x['idx']}] {head}: {x['orig']}" if head else f"{tag}[{x['idx']}]: {x['orig']}")
        (chunks_dir / f'{name}.txt').write_text('\n'.join(lines) + '\n', encoding='utf-8')
        (chunks_dir / f'{name}.keys.json').write_text(json.dumps(tr_idxs), encoding='utf-8')
        manifest['chunks'][name] = {'type': 'dialogue', 'count': len(tr_idxs), 'words': dw}

    only_kinds = _parse_only_kinds(getattr(args, 'only', None))
    if only_kinds is not None:
        manifest['only_kinds'] = sorted(only_kinds)
        kept_chunks = {}
        for cname, cinfo in manifest['chunks'].items():
            ctype = cinfo['type']
            if ctype in only_kinds or (ctype == 'script_message' and 'script' in only_kinds):
                kept_chunks[cname] = cinfo
            else:
                for suffix in ('.txt', '.json', '.meta.json', '.keys.json', '_1c_refs.json'):
                    p = chunks_dir / f'{cname}{suffix}'
                    if p.exists():
                        p.unlink()
        manifest['chunks'] = kept_chunks
        bdd_auto = {k: v for k, v in bdd_auto.items() if _kind_for_esp(esps[int(k)]) in only_kinds}
        tm_auto = {k: v for k, v in tm_auto.items() if _kind_for_esp(esps[int(k)]) in only_kinds}
        dups_map = {
            k: v for k, v in dups_map.items()
            if _kind_for_esp(esps[int(k)]) in only_kinds and _kind_for_esp(esps[int(v)]) in only_kinds
        }
        status_issues = [row for row in status_issues if _kind_for_esp(esps[int(row['idx'])]) in only_kinds]
        (out_dir / '_bdd_auto.json').write_text(json.dumps(bdd_auto, ensure_ascii=False, indent=2), encoding='utf-8')
        (out_dir / '_tm_auto.json').write_text(json.dumps(tm_auto, ensure_ascii=False, indent=2), encoding='utf-8')
        (work_dir / 'dups.json').write_text(json.dumps(dups_map, ensure_ascii=False, indent=2), encoding='utf-8')
        (work_dir / 'status_issues.json').write_text(json.dumps(status_issues, ensure_ascii=False, indent=2), encoding='utf-8')
        plan['bdd_auto'] = {k: v for k, v in plan['bdd_auto'].items() if k in bdd_auto}
        plan['tm_auto'] = {k: v for k, v in plan['tm_auto'].items() if k in tm_auto}
        plan['uncovered_fields'] = [f for f in plan['uncovered_fields'] if _kind_for_esp(esps[int(f['idx'])]) in only_kinds]
        tp = manifest['translation_plan']
        tp['required_indices'] = sorted(
            int(idx) for idx in tp.get('required_indices', [])
            if _kind_for_esp(esps[int(idx)]) in only_kinds
        )
        tp['uncovered_fields'] = plan['uncovered_fields']

    output_registry = {
        'schema_version': 1,
        'project': {
            'mod_xml': str(mod_path.resolve()),
            'source_xml_sha256': manifest['source_xml_sha256'],
            'total_esps': len(esps),
        },
        'outputs': {
            'out/_bdd_auto.json': {
                'kind': 'bdd_auto', 'expected_indices': sorted(int(idx) for idx in plan['bdd_auto']),
                'required': True, 'allow_partial': True,
            },
            'out/_tm_auto.json': {
                'kind': 'tm_auto', 'expected_indices': sorted(int(idx) for idx in plan['tm_auto']),
                'required': True, 'allow_partial': True,
            },
            'out/status_fixes.json': {
                'kind': 'status_fixes', 'expected_indices': sorted(int(row['idx']) for row in status_issues),
                'required': False, 'allow_partial': True,
            },
            'out/manual.json': {
                'kind': 'manual',
                'expected_indices': sorted(int(row['idx']) for row in plan['uncovered_fields']),
                'required': False,
                'allow_partial': True,
            },
        },
    }
    for chunk_name, chunk_info in manifest['chunks'].items():
        if chunk_info['type'] == 'dialogue':
            expected_path = chunks_dir / f'{chunk_name}.keys.json'
        elif chunk_info['type'] == 'book':
            expected_path = chunks_dir / f'{chunk_name}.json'
        else:
            expected_path = chunks_dir / f'{chunk_name}.meta.json'
        chunk_rows = json.loads(expected_path.read_text(encoding='utf-8'))
        expected_indices = chunk_rows if chunk_info['type'] == 'dialogue' else [int(row['idx']) for row in chunk_rows]
        output_registry['outputs'][f'out/{chunk_name}.json'] = {
            'kind': 'chunk',
            'chunk': chunk_name,
            'expected_indices': sorted(int(idx) for idx in expected_indices),
            'required': True,
            'allow_partial': True,
        }
    output_registry_path = work_dir / 'output_registry.json'
    _write_json_atomic(output_registry_path, output_registry)
    manifest['output_registry'] = {
        'path': output_registry_path.name,
        'sha256': _sha256_file(output_registry_path),
    }
    (work_dir / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
    print(f'Prepared {mod_path.name} -> {work_dir}')
    if only_kinds is not None:
        print(f"  Scope (--only): {', '.join(sorted(only_kinds))}")
    print(f"  Total ESP: {len(esps)} | Auto-BDD: {len(bdd_auto)} | Auto-TM: {len(tm_auto)} | Deduped: {len(dups_map)} | Status80/98 issues: {len(status_issues)}")
    if plan['uncovered_fields']:
        print(f"  Unsupported translation fields: {len(plan['uncovered_fields'])} (must be translated or assembly is blocked)")
        for field in plan['uncovered_fields'][:20]:
            print(f"    [{field['idx']}] {field['grup']}.{field['champ']}: {field['reason']}")
        if len(plan['uncovered_fields']) > 20:
            print(f"    ... and {len(plan['uncovered_fields']) - 20} more; see manifest.json translation_plan.uncovered_fields")
    if tm_skipped:
        print(f'  TM skipped for gendered INFO text: {tm_skipped}')
    if book_refs:
        print(f'  Vanilla BDD book refs (see chunks/books_*_1c_refs.json): {len(book_refs)}')
    done_chunks = 0
    for k, v in manifest['chunks'].items():
        progress = _chunk_completion(work_dir, k)
        if progress['status'] == 'DONE':
            done_chunks += 1
        mark = f"[{progress['status']}]"
        remaining = f", {progress['missing']} remaining" if progress.get('missing') else ''
        reason = f" — {progress['reason']}" if progress.get('reason') else ''
        print(f"  chunk {k:12}: {v['count']:4} entries ({v['words']:,} words) {mark}{remaining}{reason}")
    if done_chunks:
        print(f"  Resume: {done_chunks}/{len(manifest['chunks'])} chunks done, {len(manifest['chunks']) - done_chunks} remaining")


# ============================================================================
# 4. build-glossary
# ============================================================================
def cmd_build_glossary(args):
    work_dir = Path(args.work)
    out_dir = work_dir / 'out'
    esps = ET.parse(work_dir / 'orig_backup.xml').getroot().findall('ESP')
    tr_map = _load_all_outputs(work_dir)

    def read_auto_map(name):
        path = out_dir / name
        return _parse_output_map(path) if path.exists() else {}

    bdd_map = read_auto_map('_bdd_auto.json')
    tm_map = read_auto_map('_tm_auto.json')
    entity_maps = {}
    for path in sorted(out_dir.glob('ent_*.json')):
        for idx, text in _parse_output_map(path).items():
            entity_maps[idx] = text

    candidates = defaultdict(list)
    excluded = BOOK_TEXT_FIELDS | QUEST_TEXT_FIELDS | SCRIPT_FIELDS
    for i, e in enumerate(esps):
        g, c = e.findtext('GRUP') or '', e.findtext('CHAMP') or ''
        if g in ENTITY_GROUPS and (g, c) not in excluded:
            ru = tr_map.get(i) or e.findtext('TRADUIT') or ''
            orig = (e.findtext('ORIGINAL') or '').strip()
            if orig and ru.strip() and 2 <= len(orig) <= 70:
                comm = e.findtext('COMMENTAIRE') or ''
                sex = 'М' if 'Sex : Мужчина' in comm else ('Ж' if 'Sex : Женщина' in comm else '')
                source = (
                    'tm' if tm_map.get(i) == ru else
                    'bdd' if bdd_map.get(i) == ru else
                    'entity_output' if entity_maps.get(i) == ru else
                    'existing_translation'
                )
                key = norm_text(orig).casefold()
                candidate = {
                    'idx': i, 'orig': orig, 'ru': ru.strip(), 'grup': g,
                    'edid': e.findtext('EDID') or '', 'sex': sex, 'source': source,
                }
                signature = (candidate['idx'], candidate['ru'], candidate['grup'], candidate['edid'], candidate['sex'], source)
                if all((x['idx'], x['ru'], x['grup'], x['edid'], x['sex'], x['source']) != signature for x in candidates[key]):
                    candidates[key].append(candidate)

    glossary, conflicts = {}, []
    for key, entries in sorted(candidates.items()):
        translations = defaultdict(list)
        for entry in entries:
            translations[entry['ru']].append(entry)
        identities = {(entry['grup'], entry['edid'], entry['sex']) for entry in entries}
        if len(translations) > 1:
            conflicts.append({
                'term': entries[0]['orig'],
                'normalized': key,
                'kind': 'translation_conflict',
                'variants': [
                    {'ru': ru, 'records': rows}
                    for ru, rows in sorted(translations.items())
                ],
            })
            continue
        rows = next(iter(translations.values()))
        first = rows[0]
        glossary[key] = {
            'orig': first['orig'],
            'ru': first['ru'],
            'grup': first['grup'],
            'sex': first['sex'] if len({entry['sex'] for entry in rows}) == 1 else '',
            'indices': sorted(entry['idx'] for entry in rows),
            'sources': sorted({entry['source'] for entry in rows}),
        }
        if len(identities) > 1:
            conflicts.append({
                'term': entries[0]['orig'],
                'normalized': key,
                'kind': 'homonym',
                'variants': [
                    {
                        'ru': ru,
                        'records': [
                            {name: entry[name] for name in ('idx', 'grup', 'edid', 'sex', 'source')}
                            for entry in rows_for_ru
                        ],
                    }
                    for ru, rows_for_ru in sorted(translations.items())
                ],
            })

    (work_dir / 'glossary.json').write_text(json.dumps(glossary, ensure_ascii=False, indent=2), encoding='utf-8')
    md = ['# Mod Master Glossary\n']
    for item in sorted(glossary.values(), key=lambda x: (x['grup'], x['orig'])):
        sx = f" [{item['sex']}]" if item['sex'] else ''
        source = ', '.join(item['sources'])
        md.append(f"- [{item['grup']}] {item['orig']}{sx} -> {item['ru']} ({source})")
    if conflicts:
        md.extend(['', '## Conflicts and homonyms', '', 'These terms are excluded from the locked glossary when translations disagree.'])
        for conflict in conflicts:
            if conflict['kind'] == 'translation_conflict':
                variants = '; '.join(
                    f"{item['ru']} at idx {','.join(str(row['idx']) for row in item['records'])}"
                    for item in conflict['variants']
                )
                md.append(f"- {conflict['term']}: translation conflict — {variants}")
            else:
                places = ', '.join(
                    f"idx {row['idx']} {row['grup']}.{row['edid']}"
                    for item in conflict['variants'] for row in item['records']
                )
                md.append(f"- {conflict['term']}: homonym — {places}")
    (work_dir / 'glossary_conflicts.json').write_text(json.dumps(conflicts, ensure_ascii=False, indent=2), encoding='utf-8')
    (work_dir / 'GLOSSARY.md').write_text('\n'.join(md) + '\n', encoding='utf-8')
    translation_conflicts = sum(item['kind'] == 'translation_conflict' for item in conflicts)
    homonyms = sum(item['kind'] == 'homonym' for item in conflicts)
    print(
        f'Built glossary.json & GLOSSARY.md with {len(glossary)} locked terms; '
        f'{translation_conflicts} translation conflict(s), {homonyms} homonym(s).'
    )


# ============================================================================
# 5. slice-glossary / slice-all
# ============================================================================
def _slice_one(work_dir: Path, chunk_name: str, db_path: Path):
    chunks_dir = work_dir / 'chunks'
    txt_file = chunks_dir / f'{chunk_name}.txt'
    json_file = chunks_dir / f'{chunk_name}.json'
    if txt_file.exists():
        chunk_text = txt_file.read_text(encoding='utf-8')
    elif json_file.exists():
        chunk_text = json_file.read_text(encoding='utf-8')
    else:
        return None

    chunk_lower = chunk_text.lower()
    hits = {}

    gpath = work_dir / 'glossary.json'
    if gpath.exists():
        mod_gloss = json.loads(gpath.read_text(encoding='utf-8'))
        for ol, info in mod_gloss.items():
            if len(ol) >= 3 and re.search(r'(?<!\w)' + re.escape(ol) + r'(?!\w)', chunk_lower):
                hits[ol] = info

    _, _, bdd_terms = _load_bdd_dicts(db_path, need=('terms',))
    for ol, (orig, trad, g) in bdd_terms.items():
        if ol not in hits and (len(ol) >= 6 or ' ' in ol) and ol in chunk_lower:
            if re.search(r'(?<!\w)' + re.escape(ol) + r'(?!\w)', chunk_lower):
                hits[ol] = {'orig': orig, 'ru': trad, 'grup': f'BDD:{g}', 'sex': ''}

    out_md = [f'# Micro-Glossary for {chunk_name} ({len(hits)} relevant terms)\n']
    for item in sorted(hits.values(), key=lambda x: (x['grup'], x['orig'])):
        sx = f" [{item['sex']}]" if item.get('sex') else ''
        out_md.append(f"- {item['orig']}{sx} -> {item['ru']} ({item['grup']})")

    out_path = chunks_dir / f'{chunk_name}_glossary.md'
    out_path.write_text('\n'.join(out_md) + '\n', encoding='utf-8')
    return len(hits), out_path.stat().st_size


def cmd_slice_glossary(args):
    res = _slice_one(Path(args.work), args.chunk, Path(args.db))
    if res is None:
        sys.exit(f'Chunk not found: {args.chunk}')
    cnt, size = res
    out_path = Path(args.work) / 'chunks' / f'{args.chunk}_glossary.md'
    print(f'Sliced micro-glossary for {args.chunk}: {cnt} terms -> {out_path} ({size:,} bytes)')


def cmd_slice_all(args):
    work_dir = Path(args.work)
    manifest = json.loads((work_dir / 'manifest.json').read_text(encoding='utf-8'))
    names = [n for n in manifest['chunks'] if not n.startswith('ent_')]
    total_terms = 0
    done = 0
    for name in names:
        res = _slice_one(work_dir, name, Path(args.db))
        if res is None:
            continue
        cnt, size = res
        total_terms += cnt
        done += 1
        print(f'{name:12} {cnt:4} terms {size:7,} bytes')
    print(f'slice-all: {done} chunks, {total_terms} terms total')


# ============================================================================
# 6. tm-import / estimate / translate
# ============================================================================
def _load_tm(db_path: Path, *, readonly=False) -> dict:
    if not db_path.exists():
        return {}
    conn = _sqlite_readonly_connection(db_path) if readonly else sqlite3.connect(str(db_path))
    try:
        rows = conn.execute('SELECT grup, champ, orig_norm, trad FROM tm').fetchall()
    except sqlite3.OperationalError as ex:
        if 'no such table' in str(ex).lower():
            rows = []
        else:
            raise
    finally:
        conn.close()
    return {(g, c, o): t for g, c, o, t in rows}


ESTIMATE_ALGORITHM_VERSION = '2.0'


def _estimate_config(config_path: Path | None) -> dict:
    config = {
        'schema_version': 1,
        'profiles': {'local': {'context_tokens': 8192, 'max_output_tokens': 3072}},
        'batch': {'reserve_tokens': 512, 'max_rows': 32, 'prompt_tokens': 1200},
        'quality': {'max_repair_attempts': 2, 'sample_percent': 5},
    }
    if config_path is not None:
        from translator import cost as cost_mod
        try:
            loaded = json.loads(config_path.read_text(encoding='utf-8-sig'))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as ex:
            raise ValueError(f'Cannot read estimate config {config_path}: {ex}') from ex
        cost_mod.validate_config_schema(loaded)
        config.update(loaded)

    profiles = config.get('profiles')
    local = profiles.get('local') if isinstance(profiles, dict) else None
    batch = config.get('batch')
    quality = config.get('quality', {})
    if not isinstance(local, dict) or not isinstance(batch, dict) or not isinstance(quality, dict):
        raise ValueError('Estimate config requires object sections profiles.local, batch, and quality')
    try:
        context_tokens = int(local.get('context_tokens', 8192))
        max_output_tokens = int(local.get('max_output_tokens', 3072))
        reserve_tokens = int(batch.get('reserve_tokens', 512))
        max_rows = int(batch.get('max_rows', 32))
        prompt_tokens = int(batch.get('prompt_tokens', batch.get('prompt_overhead_tokens', 1200)))
        repair_attempts = int(quality.get('max_repair_attempts', 2))
        sample_percent = Decimal(str(quality.get('sample_percent', 5)))
    except (TypeError, ValueError, InvalidOperation) as ex:
        raise ValueError('Estimate token, batch, and quality settings must be numeric') from ex
    if min(context_tokens, max_output_tokens, max_rows) <= 0 or min(reserve_tokens, prompt_tokens, repair_attempts) < 0:
        raise ValueError('Estimate settings must be positive (reserve, prompt, and repair values may be zero)')
    effective_output_tokens = (
        min(max_output_tokens, (context_tokens * 1600) // 4096)
        if 4096 <= context_tokens < 8192
        else max_output_tokens
    )
    capacity = context_tokens - effective_output_tokens - reserve_tokens - prompt_tokens
    if capacity <= 0:
        raise ValueError(
            'No input capacity remains: context_tokens must exceed max_output_tokens + '
            'reserve_tokens + prompt_tokens'
        )
    if sample_percent < 0 or sample_percent > 100:
        raise ValueError('quality.sample_percent must be between 0 and 100')
    return {
        'context_tokens': context_tokens,
        'max_output_tokens': max_output_tokens,
        'effective_output_tokens': effective_output_tokens,
        'reserve_tokens': reserve_tokens,
        'max_rows': max_rows,
        'prompt_tokens': prompt_tokens,
        'input_capacity': capacity,
        'repair_attempts': repair_attempts,
        'sample_percent': sample_percent,
        'local': local,
    }


def _estimate_model_stage(grup: str, champ: str) -> str:
    if (grup, champ) in SCRIPT_FIELDS:
        return 'script'
    if (grup, champ) in BOOK_TEXT_FIELDS:
        return 'book'
    if (grup, champ) in QUEST_TEXT_FIELDS:
        return 'quest'
    if (grup, champ) in DIAL_TEXT_FIELDS or (grup, champ) in INFO_TEXT_FIELDS:
        return 'dialogue'
    return 'entity'


def _token_bounds(text: str) -> tuple[int, int]:
    if not text:
        return 0, 0
    return max(1, math.ceil(len(text) / 4.5)), max(1, math.ceil(len(text) / 3.0))


def _output_token_estimate(text: str, *, upper: bool) -> int:
    if not text:
        return 0
    words = len(text.split())
    lower_in, high_in = _token_bounds(text)
    if upper:
        return max(8, math.ceil(words * 1.8 + 8), math.ceil(high_in * 1.15 + 6))
    return max(4, math.ceil(words * 1.1 + 4), math.ceil(lower_in * 0.85 + 4))


def _pack_flat_batches(
    rows: list[tuple[str, int]],
    *,
    capacity: int,
    output_reserve: int,
    max_rows: int,
    prompt_tokens: int,
    upper: bool,
) -> list[dict]:
    batches = []
    cur_targets = []
    used_in = 0
    used_out = 0
    used_rows = 0

    def flush():
        nonlocal cur_targets, used_in, used_out, used_rows
        if not used_rows:
            return
        batches.append({
            'target_indices': cur_targets,
            'context_indices': [],
            'payload_tokens': used_in,
            'context_tokens': 0,
            'repeated_context_tokens': 0,
            'input_tokens': prompt_tokens + used_in,
            'output_tokens': used_out,
            'output_reserve': output_reserve,
        })
        cur_targets = []
        used_in = used_out = used_rows = 0

    for text, idx in rows:
        lower, high = _token_bounds(text)
        row_in = (high if upper else lower) + (12 if upper else 6)
        row_out = _output_token_estimate(text, upper=upper)
        pieces = max(1, math.ceil(row_in / capacity), math.ceil(row_out / output_reserve))
        for _ in range(pieces):
            piece_in = min(capacity, max(1, math.ceil(row_in / pieces)))
            piece_out = min(output_reserve, max(1, math.ceil(row_out / pieces)))
            if used_rows and (
                used_rows >= max_rows
                or used_in + piece_in > capacity
                or used_out + piece_out > output_reserve
            ):
                flush()
            cur_targets.append(idx)
            used_in += piece_in
            used_out += piece_out
            used_rows += 1
    flush()
    return batches


def _extract_dialogue_scenes(esps: list, plan: dict) -> list[dict]:
    """Group dialogue rows into isolated scenes (one DIAL topic + its INFO lines/SCTX)."""
    scenes = []
    current = None

    def close_scene():
        nonlocal current
        if current and any(row['is_target'] for row in current['rows']):
            scenes.append(current)
        current = None

    for idx, esp in enumerate(esps):
        grup = esp.findtext('GRUP') or ''
        champ = esp.findtext('CHAMP') or ''
        if (grup, champ) in DIAL_TEXT_FIELDS:
            close_scene()
            current = {
                'scene_idx': idx,
                'rows': [{
                    'idx': idx,
                    'grup': grup,
                    'is_target': plan['category_by_idx'][idx] == 'model',
                    'text': esp.findtext('ORIGINAL') or '',
                    'sctx': '',
                }],
            }
        elif (grup, champ) in INFO_TEXT_FIELDS and current is not None:
            current['rows'].append({
                'idx': idx,
                'grup': grup,
                'is_target': plan['category_by_idx'][idx] == 'model',
                'text': esp.findtext('ORIGINAL') or '',
                'sctx': '',
            })
        elif grup == 'INFO' and champ == 'SCTX' and current is not None and current['rows']:
            sctx = _meaningful_sctx(esp.findtext('ORIGINAL') or '')
            if sctx:
                current['rows'][-1]['sctx'] = sctx
    close_scene()
    return scenes


def _pack_dialogue_scenes(
    scenes: list[dict],
    *,
    capacity: int,
    output_reserve: int,
    max_rows: int,
    prompt_tokens: int,
    upper: bool,
) -> list[dict]:
    """Pack dialogue scenes without leaking context across scenes."""
    batches = []

    def row_ctx_tokens(row: dict) -> int:
        text = row['text'] + (f" | SCTX: {row['sctx']}" if row['sctx'] else '')
        low, high = _token_bounds(text)
        return (high if upper else low) + (8 if upper else 4)

    for scene in scenes:
        rows = scene['rows']
        header = rows[0]
        header_is_ctx = not header['is_target'] and bool(header['text'].strip())

        scene_batches = []
        seen_ctx_ids = set()
        recent_rows = []
        pending_ctx = []

        cur_targets = []
        cur_ctx_ids = []
        cur_ctx_tok = 0
        cur_rep_tok = 0
        cur_payload_tok = 0
        cur_out_tok = 0
        cur_target_count = 0

        def init_continuation():
            nonlocal cur_ctx_ids, cur_ctx_tok, cur_rep_tok
            carry = []
            if header_is_ctx and header['idx'] not in [r['idx'] for r in recent_rows[-2:]]:
                carry.append(header)
            carry.extend(recent_rows[-2:])
            max_carry = max(0, capacity // 2)
            for crow in carry:
                ctok = row_ctx_tokens(crow)
                if cur_ctx_tok + ctok > max_carry:
                    continue
                cur_ctx_ids.append(crow['idx'])
                cur_ctx_tok += ctok
                if crow['idx'] in seen_ctx_ids:
                    cur_rep_tok += ctok
                else:
                    seen_ctx_ids.add(crow['idx'])

        def flush_scene_batch():
            nonlocal cur_targets, cur_ctx_ids, cur_ctx_tok, cur_rep_tok
            nonlocal cur_payload_tok, cur_out_tok, cur_target_count
            if not cur_target_count:
                return
            scene_batches.append({
                'scene_idx': scene['scene_idx'],
                'target_indices': cur_targets,
                'context_indices': cur_ctx_ids,
                'payload_tokens': cur_payload_tok,
                'context_tokens': cur_ctx_tok,
                'repeated_context_tokens': cur_rep_tok,
                'input_tokens': prompt_tokens + cur_payload_tok + cur_ctx_tok,
                'output_tokens': cur_out_tok,
                'output_reserve': output_reserve,
            })
            cur_targets = []
            cur_ctx_ids = []
            cur_ctx_tok = cur_rep_tok = cur_payload_tok = cur_out_tok = cur_target_count = 0

        for row in rows:
            if not row['is_target']:
                if row['text'].strip() or row['sctx']:
                    pending_ctx.append(row)
                recent_rows.append(row)
                continue

            text_for_in = row['text'] + (f" | SCTX: {row['sctx']}" if row['sctx'] else '')
            low, high = _token_bounds(text_for_in)
            row_in = (high if upper else low) + (12 if upper else 6)
            row_out = _output_token_estimate(row['text'], upper=upper)

            if cur_target_count == 0 and scene_batches:
                init_continuation()

            if pending_ctx:
                max_ctx_budget = max(0, capacity - cur_payload_tok - min(row_in, capacity))
                for crow in pending_ctx:
                    if crow['idx'] in cur_ctx_ids:
                        continue
                    ctok = row_ctx_tokens(crow)
                    if cur_ctx_tok + ctok <= max_ctx_budget:
                        cur_ctx_ids.append(crow['idx'])
                        cur_ctx_tok += ctok
                        if crow['idx'] in seen_ctx_ids:
                            cur_rep_tok += ctok
                        else:
                            seen_ctx_ids.add(crow['idx'])
                pending_ctx = []

            pieces = max(1, math.ceil(row_in / capacity), math.ceil(row_out / output_reserve))
            for _ in range(pieces):
                piece_in = min(capacity, max(1, math.ceil(row_in / pieces)))
                piece_out = min(output_reserve, max(1, math.ceil(row_out / pieces)))
                if cur_target_count and (
                    cur_target_count >= max_rows
                    or cur_payload_tok + cur_ctx_tok + piece_in > capacity
                    or cur_out_tok + piece_out > output_reserve
                ):
                    flush_scene_batch()
                    init_continuation()
                    if cur_ctx_tok + piece_in > capacity:
                        cur_ctx_ids = []
                        cur_ctx_tok = cur_rep_tok = 0
                cur_targets.append(row['idx'])
                cur_payload_tok += piece_in
                cur_out_tok += piece_out
                cur_target_count += 1
            seen_ctx_ids.add(row['idx'])
            recent_rows.append(row)

        flush_scene_batch()
        batches.extend(scene_batches)
    return batches


def _pack_estimate_requests(rows: list[tuple[str, int]], capacity: int, max_rows: int, *, upper: bool,
                            output_reserve: int = 3072, prompt_tokens: int = 1200) -> int:
    return len(_pack_flat_batches(
        rows,
        capacity=capacity,
        output_reserve=output_reserve,
        max_rows=max_rows,
        prompt_tokens=prompt_tokens,
        upper=upper,
    ))


def _estimate_cost(min_input: int, max_input: int, min_output: int, max_output: int, local_profile: dict) -> dict:
    pricing = local_profile.get('pricing')
    if not isinstance(pricing, dict) or 'input' not in pricing or 'output' not in pricing:
        return {'status': 'unknown', 'display': 'цена неизвестна', 'min_usd': None, 'max_usd': None, 'currency': 'USD'}
    try:
        input_rate = Decimal(str(pricing['input']))
        cached_rate = Decimal(str(pricing.get('cached_input', pricing['input'])))
        output_rate = Decimal(str(pricing['output']))
    except (InvalidOperation, TypeError, ValueError):
        return {'status': 'unknown', 'display': 'цена неизвестна', 'min_usd': None, 'max_usd': None, 'currency': 'USD'}
    if min(input_rate, cached_rate, output_rate) < 0:
        return {'status': 'unknown', 'display': 'цена неизвестна', 'min_usd': None, 'max_usd': None, 'currency': 'USD'}
    min_cost = (Decimal(min_input) * cached_rate + Decimal(min_output) * output_rate) / Decimal(1_000_000)
    max_cost = (Decimal(max_input) * input_rate + Decimal(max_output) * output_rate) / Decimal(1_000_000)
    return {
        'status': 'estimated',
        'display': f"${format(min_cost, 'f')}..${format(max_cost, 'f')}",
        'min_usd': format(min_cost, 'f'),
        'max_usd': format(max_cost, 'f'),
        'currency': 'USD',
        'rates_usd_per_million': {
            'input': format(input_rate, 'f'),
            'cached_input': format(cached_rate, 'f'),
            'output': format(output_rate, 'f'),
        },
    }


def _build_estimate_report(esps: list, bdd_exact: dict, bdd_gcn: dict, tm: dict, *, source_path: Path,
                           source_sha256: str, config: dict, bdd_source: dict, tm_source: dict) -> dict:
    plan = build_translation_plan(esps, bdd_exact, bdd_gcn, tm)
    cat_rows = {}
    for category, indices in plan['indices_by_category'].items():
        texts = [(esps[idx].findtext('ORIGINAL') or '') for idx in indices]
        chars = sum(len(text) for text in texts)
        words = sum(len(text.split()) for text in texts)
        token_ranges = [_token_bounds(text) for text in texts]
        cat_rows[category] = {
            'records': len(indices),
            'words': words,
            'characters': chars,
            'source_tokens_range': {
                'min': sum(bounds[0] for bounds in token_ranges),
                'max': sum(bounds[1] for bounds in token_ranges),
            },
        }

    settings = _estimate_config(None)
    settings.update(config)
    capacity = settings['input_capacity']
    output_reserve = settings.get('effective_output_tokens', settings['max_output_tokens'])
    max_rows = settings['max_rows']
    prompt_tokens = settings['prompt_tokens']

    stages = defaultdict(list)
    model_indices = plan['indices_by_category']['model']
    for idx in model_indices:
        esp = esps[idx]
        stage = _estimate_model_stage(esp.findtext('GRUP') or '', esp.findtext('CHAMP') or '')
        if stage != 'dialogue':
            stages[stage].append((esp.findtext('ORIGINAL') or '', idx))

    dialogue_scenes = _extract_dialogue_scenes(esps, plan)
    dialogue_target_count = sum(
        1 for scene in dialogue_scenes for row in scene['rows'] if row['is_target']
    )

    batches_low = {}
    batches_high = {}
    requests = {}
    stage_summaries = {}
    for stage in ('entity', 'script', 'quest', 'book', 'other'):
        rows = stages.get(stage, [])
        low_b = _pack_flat_batches(
            rows, capacity=capacity, output_reserve=output_reserve,
            max_rows=max_rows, prompt_tokens=prompt_tokens, upper=False,
        )
        high_b = _pack_flat_batches(
            rows, capacity=capacity, output_reserve=output_reserve,
            max_rows=max_rows, prompt_tokens=prompt_tokens, upper=True,
        )
        batches_low[stage] = low_b
        batches_high[stage] = high_b
        requests[stage] = {'min': len(low_b), 'max': len(high_b), 'records': len(rows)}

    dial_low = _pack_dialogue_scenes(
        dialogue_scenes, capacity=capacity, output_reserve=output_reserve,
        max_rows=max_rows, prompt_tokens=prompt_tokens, upper=False,
    )
    dial_high = _pack_dialogue_scenes(
        dialogue_scenes, capacity=capacity, output_reserve=output_reserve,
        max_rows=max_rows, prompt_tokens=prompt_tokens, upper=True,
    )
    batches_low['dialogue'] = dial_low
    batches_high['dialogue'] = dial_high
    requests['dialogue'] = {'min': len(dial_low), 'max': len(dial_high), 'records': dialogue_target_count}

    status_rows = []
    for idx in plan['indices_by_category']['status_review']:
        esp = esps[idx]
        text = '\n'.join((esp.findtext('ORIGINAL') or '', esp.findtext('TRADUIT') or '')).strip()
        status_rows.append((text, idx))
    status_low = _pack_flat_batches(
        status_rows, capacity=capacity, output_reserve=output_reserve,
        max_rows=max_rows, prompt_tokens=prompt_tokens, upper=False,
    )
    status_high = _pack_flat_batches(
        status_rows, capacity=capacity, output_reserve=output_reserve,
        max_rows=max_rows, prompt_tokens=prompt_tokens, upper=True,
    )
    batches_low['status_review'] = status_low
    batches_high['status_review'] = status_high

    all_stages = ('entity', 'script', 'quest', 'book', 'dialogue', 'other', 'status_review')
    for stage in all_stages:
        stage_summaries[stage] = {
            'baseline': {
                'requests': len(batches_low[stage]),
                'input_tokens': sum(b['input_tokens'] for b in batches_low[stage]),
                'output_tokens': sum(b['output_tokens'] for b in batches_low[stage]),
                'context_tokens': sum(b['context_tokens'] for b in batches_low[stage]),
                'repeated_context_tokens': sum(b['repeated_context_tokens'] for b in batches_low[stage]),
            },
            'upper_base': {
                'requests': len(batches_high[stage]),
                'input_tokens': sum(b['input_tokens'] for b in batches_high[stage]),
                'output_tokens': sum(b['output_tokens'] for b in batches_high[stage]),
                'context_tokens': sum(b['context_tokens'] for b in batches_high[stage]),
                'repeated_context_tokens': sum(b['repeated_context_tokens'] for b in batches_high[stage]),
            },
        }

    translation_min = sum(requests[s]['min'] for s in ('entity', 'script', 'quest', 'book', 'dialogue', 'other'))
    translation_max = sum(requests[s]['max'] for s in ('entity', 'script', 'quest', 'book', 'dialogue', 'other'))
    status_min = len(status_low)
    status_max = len(status_high)

    base_input_min = sum(stage_summaries[s]['baseline']['input_tokens'] for s in all_stages)
    base_output_min = sum(stage_summaries[s]['baseline']['output_tokens'] for s in all_stages)
    context_repeat_min = sum(stage_summaries[s]['baseline']['repeated_context_tokens'] for s in all_stages)

    trans_stages = ('entity', 'script', 'quest', 'book', 'dialogue', 'other')
    upper_trans_input = sum(stage_summaries[s]['upper_base']['input_tokens'] for s in trans_stages)
    upper_trans_output = sum(stage_summaries[s]['upper_base']['output_tokens'] for s in trans_stages)
    upper_status_input = stage_summaries['status_review']['upper_base']['input_tokens']
    upper_status_output = stage_summaries['status_review']['upper_base']['output_tokens']
    upper_repeat_base = sum(stage_summaries[s]['upper_base']['repeated_context_tokens'] for s in all_stages)

    repair_attempts = settings['repair_attempts']
    repair_max_requests = translation_max * repair_attempts
    repair_max_input = (upper_trans_input + upper_trans_output) * repair_attempts
    repair_max_output = upper_trans_output * repair_attempts

    sample_count = math.ceil(len(model_indices) * settings['sample_percent'] / Decimal(100))
    proof_max_requests = math.ceil(sample_count / max_rows) if sample_count else 0
    proof_input_max = (
        proof_max_requests * prompt_tokens
        + math.ceil(cat_rows['model']['source_tokens_range']['max'] * settings['sample_percent'] / Decimal(100))
    ) if proof_max_requests else 0
    proof_output_max = math.ceil(upper_trans_output * settings['sample_percent'] / Decimal(100)) if proof_max_requests else 0

    requests_total_min = translation_min + status_min
    requests_total_max = translation_max + status_max + repair_max_requests + proof_max_requests
    input_min = base_input_min
    input_max = upper_trans_input + upper_status_input + repair_max_input + proof_input_max
    output_min = base_output_min
    output_max = upper_trans_output + upper_status_output + repair_max_output + proof_output_max
    context_repeat_max = upper_repeat_base * (1 + repair_attempts)

    max_batch_input = max(
        (b['input_tokens'] for s in all_stages for b in batches_high[s]),
        default=0,
    )
    max_batch_total = max(
        (b['input_tokens'] + b['output_reserve'] + settings['reserve_tokens'] for s in all_stages for b in batches_high[s]),
        default=0,
    )

    context_non_targets = [idx for idx in plan['context_indices'] if plan['category_by_idx'][idx] != 'model']
    plan_summary = _translation_plan_summary(plan)
    return {
        'schema_version': 1,
        'algorithm_version': ESTIMATE_ALGORITHM_VERSION,
        'source': {'path': str(source_path), 'sha256': source_sha256, 'records': len(esps)},
        'inputs': {'bdd': bdd_source, 'tm': tm_source},
        'plan': plan_summary,
        'categories': cat_rows,
        'volumes': {
            'records': len(esps),
            'words': sum(item['words'] for item in cat_rows.values()),
            'characters': sum(item['characters'] for item in cat_rows.values()),
            'unique_translation_targets': len(model_indices),
            'context_records': len(plan['context_indices']),
            'context_non_target_records': len(context_non_targets),
            'dialogue_scenes': len(dialogue_scenes),
        },
        'tokens': {
            'method': 'approximate; scene-scoped packing, source chars / 4.5..3.0, output words * 1.1..1.8 plus per-record JSON overhead',
            'input_range': {'min': input_min, 'max': input_max},
            'output_range': {'min': output_min, 'max': output_max},
            'repeated_context_range': {'min': context_repeat_min, 'max': context_repeat_max},
            'context_tokens': settings['context_tokens'],
            'effective_output_reserve': output_reserve,
            'reserve_tokens': settings['reserve_tokens'],
            'input_capacity_per_request': capacity,
            'prompt_tokens_per_request': prompt_tokens,
            'max_request_input_tokens': max_batch_input,
            'max_request_window_tokens': max_batch_total,
        },
        'scenarios': {
            'baseline': {
                'requests': requests_total_min,
                'input_tokens': input_min,
                'output_tokens': output_min,
                'repeated_context_tokens': context_repeat_min,
                'by_stage': {s: stage_summaries[s]['baseline'] for s in all_stages},
            },
            'upper': {
                'requests': requests_total_max,
                'input_tokens': input_max,
                'output_tokens': output_max,
                'repeated_context_tokens': context_repeat_max,
                'repair_input_tokens': repair_max_input,
                'repair_output_tokens': repair_max_output,
                'proofreading_input_tokens': proof_input_max,
                'proofreading_output_tokens': proof_output_max,
                'by_stage': {s: stage_summaries[s]['upper_base'] for s in all_stages},
            },
        },
        'requests': {
            'by_type': requests,
            'status_review': {'min': status_min, 'max': status_max, 'records': len(status_rows)},
            'repair_attempts': {'min': 0, 'max': repair_max_requests, 'configured_attempts_per_request': repair_attempts},
            'sampled_proofreading': {'min': 0, 'max': proof_max_requests, 'records': sample_count},
            'total_range': {'min': requests_total_min, 'max': requests_total_max},
        },
        'cost': _estimate_cost(input_min, input_max, output_min, output_max, settings['local']),
        'execution': {'model_requests': 0, 'server_contacted': False},
        'assumptions': [
            'No tokenizer or selected model is available; token counts and request packing are ranges.',
            'Dialogue context is strictly isolated per DIAL scene; only up to 2 preceding lines and non-target header repeat on scene splits.',
            'Every packed request satisfies input_tokens + effective_output_reserve + reserve_tokens <= context_tokens.',
            'Repair calls and sampled proofreading are shown in the upper scenario only.',
            'Unknown glossary, plot-summary, and manual review volume is excluded until their inputs exist.',
            'Time and electricity are omitted because no measured profile data is configured.',
        ],
        'warnings': [
            {'idx': row['idx'], 'field': f"{row['grup']}.{row['champ']}", 'reason': row['reason']}
            for row in plan['uncovered_fields']
        ],
    }


def _modern_fail(code: int, message: str):
    print(message, file=sys.stderr)
    raise SystemExit(code)


def cmd_estimate(args):
    source_path = Path(args.mod_xml).resolve()
    config_path = Path(args.config).resolve() if getattr(args, 'config', None) else None
    db_path = Path(args.db).resolve()
    tm_path = Path(args.tm).resolve() if getattr(args, 'tm', None) else (REPO_DIR / 'data' / 'tm.sqlite').resolve()
    report_path = Path(args.report).resolve() if getattr(args, 'report', None) else None
    if report_path is not None:
        protected = {source_path, db_path, tm_path}
        if config_path is not None:
            protected.add(config_path)
        work_root = (REPO_DIR / 'work').resolve()
        if report_path in protected or report_path == work_root or work_root in report_path.parents:
            _modern_fail(2, 'ERROR: --report must not overwrite an input/database/config file or write inside project work/')
        if not report_path.parent.is_dir():
            _modern_fail(2, f'ERROR: report directory does not exist: {report_path.parent}')

    try:
        raw = source_path.read_bytes()
        esps = ET.fromstring(raw).findall('ESP')
    except (OSError, ET.ParseError) as ex:
        _modern_fail(3, f'ERROR: cannot read or parse XML {source_path}: {ex}')
    try:
        settings = _estimate_config(config_path)
    except ValueError as ex:
        _modern_fail(2, f'ERROR: {ex}')

    temp_context = None
    effective_db = db_path
    bdd_source = {'path': str(db_path), 'mode': 'read_only', 'sha256': None}
    if not db_path.exists() and db_path == DEFAULT_DB.resolve() and BUNDLED_BDD_GZ.exists():
        temp_context = tempfile.TemporaryDirectory(prefix='eet-estimate-bdd-')
        effective_db = Path(temp_context.name) / 'bdd.sqlite'
        with contextlib.redirect_stdout(io.StringIO()):
            _index_bdd_file(BUNDLED_BDD_GZ, effective_db)
        bdd_source = {
            'path': str(BUNDLED_BDD_GZ),
            'mode': 'temporary_read_only_index',
            'sha256': _sha256_bytes(BUNDLED_BDD_GZ.read_bytes()),
        }
    elif db_path.exists():
        bdd_source['sha256'] = _sha256_file(db_path)
    else:
        bdd_source['mode'] = 'missing_empty_index'

    tm_source = {
        'path': str(tm_path),
        'mode': 'read_only' if tm_path.exists() else 'missing_empty_memory',
        'sha256': _sha256_file(tm_path) if tm_path.exists() else None,
    }
    try:
        bdd_exact, bdd_gcn, _ = _load_bdd_dicts(effective_db, need=('exact', 'gcn'), readonly=True, allow_create=False)
        tm = _load_tm(tm_path, readonly=True)
        report = _build_estimate_report(
            esps, bdd_exact, bdd_gcn, tm, source_path=source_path,
            source_sha256=_sha256_bytes(raw), config=settings, bdd_source=bdd_source, tm_source=tm_source,
        )
    except sqlite3.Error as ex:
        _modern_fail(3, f'ERROR: cannot read BDD/TM in read-only mode: {ex}')
    finally:
        if temp_context is not None:
            temp_context.cleanup()

    rendered = json.dumps(report, ensure_ascii=False, indent=2)
    if report_path is not None:
        _write_json_atomic(report_path, report)
    print(rendered)


def _translation_profile_fingerprint(config_path: Path | None, mode: str) -> str:
    if config_path is not None:
        return _sha256_file(config_path)
    return _sha256_bytes(f'builtin-local-defaults-v1:{mode}'.encode('utf-8'))


def _translation_dependencies(db_path: Path, tm_path: Path) -> dict:
    def fingerprint(path: Path) -> dict:
        resolved = path.resolve()
        return {'path': str(resolved), 'sha256': _sha256_file(resolved) if resolved.is_file() else None}
    return {'bdd': fingerprint(db_path), 'tm': fingerprint(tm_path)}


def _read_translate_manifest(work_dir: Path, mod_path: Path, profile_sha256: str, dependencies: dict) -> dict:
    manifest_path = work_dir / 'manifest.json'
    if not manifest_path.is_file():
        _modern_fail(6, f'INCOMPATIBLE WORK: resume requested but manifest is missing: {manifest_path}')
    try:
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as ex:
        _modern_fail(6, f'INCOMPATIBLE WORK: cannot read manifest {manifest_path}: {ex}')
    if not isinstance(manifest, dict):
        _modern_fail(6, f'INCOMPATIBLE WORK: manifest must be a JSON object: {manifest_path}')
    expected_mod = manifest.get('mod_xml')
    if not expected_mod or Path(expected_mod).resolve() != mod_path.resolve():
        _modern_fail(6, f'INCOMPATIBLE WORK: {work_dir} belongs to a different source XML')
    backup = work_dir / 'orig_backup.xml'
    if not backup.is_file():
        _modern_fail(6, f'INCOMPATIBLE WORK: source backup is missing: {backup}')
    backup_hash = _sha256_file(backup)
    manifest_source = str(manifest.get('source_xml_sha256') or '').casefold().removeprefix('sha256:')
    if not manifest_source or backup_hash != manifest_source:
        _modern_fail(6, f'INCOMPATIBLE WORK: backup fingerprint does not match manifest: {backup}')
    if not mod_path.is_file():
        _modern_fail(3, f'ERROR: source XML is missing: {mod_path}')
    current_hash = _sha256_file(mod_path)
    allowed_current = {manifest_source}
    applied_hash = str(manifest.get('applied_xml_sha256') or '').casefold().removeprefix('sha256:')
    if applied_hash:
        allowed_current.add(applied_hash)
    if current_hash not in allowed_current:
        _modern_fail(6, f'INCOMPATIBLE WORK: source XML changed since prepare: {mod_path}')
    if manifest.get('translation_profile_sha256') != profile_sha256:
        _modern_fail(6, f'INCOMPATIBLE WORK: configuration fingerprint changed for {work_dir}')
    if manifest.get('translation_dependencies') != dependencies:
        _modern_fail(6, f'INCOMPATIBLE WORK: BDD or TM fingerprint changed for {work_dir}')
    try:
        if _read_output_registry(work_dir) is None:
            _modern_fail(6, f'INCOMPATIBLE WORK: output registry is missing from {work_dir}')
    except SystemExit as ex:
        _modern_fail(6, str(ex))
    return manifest


def _validate_safe_output_path(output_path: Path, mod_path: Path, work_dir: Path) -> None:
    resolved_output = output_path.resolve()
    backup_path = (work_dir / 'orig_backup.xml').resolve()
    if resolved_output in (mod_path.resolve(), backup_path):
        raise ValueError('--output must be different from the source XML and orig_backup.xml.')
    if output_path.exists():
        raise ValueError(f'--output already exists and will not be overwritten: {output_path}')
    if not output_path.parent.is_dir():
        raise ValueError(f'--output directory does not exist: {output_path.parent}')


def _read_usage_summary(work_dir: Path) -> dict:
    usage = work_dir / 'reports' / 'usage.jsonl'
    if not usage.exists():
        return {
            'path': usage,
            'exists': False,
            'corrupt': False,
            'error': '',
            'requests': 0,
            'input_tokens': 0,
            'cached_tokens': 0,
            'output_tokens': 0,
            'cost_usd': Decimal('0'),
            'reserved_usd': Decimal('0'),
            'cost_known': True,
            'estimated': False,
        }
    requests = input_tokens = cached_tokens = output_tokens = 0
    cost_total = Decimal('0')
    reserved_total = Decimal('0')
    cost_known = True
    estimated = False
    try:
        for line_number, line in enumerate(usage.read_text(encoding='utf-8').splitlines(), 1):
            if not line.strip():
                continue
            row = json.loads(line)
            if not isinstance(row, dict):
                raise ValueError(f'line {line_number} is not a JSON object')
            requests += 1
            input_tokens += int(row.get('input_tokens', 0) or 0)
            cached_tokens += int(row.get('cached_input_tokens', 0) or 0)
            output_tokens += int(row.get('output_tokens', 0) or 0)
            if row.get('cost_usd') is None:
                cost_known = False
            else:
                cost_total += Decimal(str(row['cost_usd']))
            if row.get('reserved_usd') is not None:
                reserved_total += Decimal(str(row['reserved_usd']))
            estimated = estimated or bool(row.get('estimated', False))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, InvalidOperation, TypeError, ValueError) as ex:
        return {
            'path': usage,
            'exists': True,
            'corrupt': True,
            'error': str(ex),
            'requests': requests,
            'input_tokens': input_tokens,
            'cached_tokens': cached_tokens,
            'output_tokens': output_tokens,
            'cost_usd': None,
            'reserved_usd': Decimal('0'),
            'cost_known': False,
            'estimated': estimated,
        }
    return {
        'path': usage,
        'exists': True,
        'corrupt': False,
        'error': '',
        'requests': requests,
        'input_tokens': input_tokens,
        'cached_tokens': cached_tokens,
        'output_tokens': output_tokens,
        'cost_usd': cost_total,
        'reserved_usd': reserved_total,
        'cost_known': cost_known,
        'estimated': estimated,
    }


def _read_pending_review_entries(work_dir: Path) -> list[dict]:
    review_path = work_dir / 'reports' / 'review.jsonl'
    if not review_path.is_file():
        return []
    pending = []
    try:
        for line_number, line in enumerate(review_path.read_text(encoding='utf-8').splitlines(), 1):
            if not line.strip():
                continue
            row = json.loads(line)
            if not isinstance(row, dict):
                raise ValueError(f'line {line_number} is not a JSON object')
            status = str(row.get('status') or '').lower()
            decision = str(row.get('decision') or '').lower()
            if status in ('review', 'blocked', 'error') and decision not in ('resolved', 'accepted', 'fixed'):
                pending.append(row)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as ex:
        raise ValueError(f'cannot read review log {review_path}: {ex}') from ex
    return pending


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, f'Redirect blocked ({newurl})', headers, fp)


def _check_local_server_available(base_url: str, timeout: float = 3.0) -> None:
    parsed = urllib.parse.urlparse(base_url)
    host = (parsed.hostname or '').lower()
    if parsed.scheme not in ('http', 'https') or host not in ('127.0.0.1', 'localhost', '::1'):
        raise ValueError(f'local profile base_url must use a loopback address, got: {base_url!r}')
    url = base_url.rstrip('/') + '/models'
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())
    request = urllib.request.Request(url, method='GET')
    try:
        with opener.open(request, timeout=timeout) as response:
            if response.status >= 400:
                raise ConnectionError(f'HTTP {response.status} from {url}')
    except (urllib.error.URLError, OSError, TimeoutError) as ex:
        raise ConnectionError(f'Local server unavailable at {url}: {ex}') from ex


def _stop_message(prefix: str, reason: str, report_path: Path, resume_cmd: str) -> str:
    return f'{prefix}: {reason}\n  Diagnostic: {report_path}\n  Continue: {resume_cmd}'


def cmd_translate(args):
    from translator import pipeline

    mod_path = Path(args.mod_xml).resolve()
    work_dir = Path(args.work).resolve()
    config_path = Path(args.config).resolve() if getattr(args, 'config', None) else None
    output_arg = getattr(args, 'output', None)
    output_path = Path(output_arg) if output_arg else None

    manifest_mode = None
    if args.resume and (work_dir / 'manifest.json').is_file():
        try:
            prev_m = json.loads((work_dir / 'manifest.json').read_text(encoding='utf-8'))
            if isinstance(prev_m, dict) and isinstance(prev_m.get('translation_profile'), dict):
                manifest_mode = prev_m['translation_profile'].get('mode')
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            manifest_mode = None

    try:
        mode = pipeline.resolve_executor_mode(
            getattr(args, 'mode', None),
            manifest_mode=manifest_mode,
            resume=bool(args.resume),
        )
    except ValueError as ex:
        msg = str(ex)
        _modern_fail(6 if 'INCOMPATIBLE WORK' in msg else 2, msg)

    if mode not in ('agent', 'local', 'cloud', 'hybrid'):
        _modern_fail(2, f'CONFIGURATION ERROR: unsupported mode={mode!r}.')
    if config_path is not None and not config_path.is_file():
        _modern_fail(2, f'CONFIGURATION ERROR: config file not found: {config_path}')
    try:
        settings = _estimate_config(config_path)
    except ValueError as ex:
        _modern_fail(2, f'CONFIGURATION ERROR: {ex}')
    if output_path is not None:
        try:
            _validate_safe_output_path(output_path, mod_path, work_dir)
        except ValueError as ex:
            _modern_fail(2, f'ARGUMENT ERROR: {ex}')
    try:
        max_cost = Decimal(str(args.max_cost_usd)) if args.max_cost_usd is not None else None
    except (InvalidOperation, TypeError, ValueError):
        _modern_fail(2, 'ARGUMENT ERROR: --max-cost-usd must be a non-negative decimal amount.')
    if max_cost is not None and (not max_cost.is_finite() or max_cost < 0):
        _modern_fail(2, 'ARGUMENT ERROR: --max-cost-usd must be a non-negative decimal amount.')

    cloud_profile = None
    effective_budget_limit = max_cost
    if mode in ('cloud', 'hybrid'):
        loaded_cfg = json.loads(config_path.read_text(encoding='utf-8-sig')) if config_path is not None else None
        try:
            cloud_profile, effective_budget_limit = pipeline.validate_cloud_mode_preflight(
                mode, loaded_cfg, max_cost
            )
        except ValueError as ex:
            _modern_fail(2, str(ex))

    profile_sha256 = _translation_profile_fingerprint(config_path, mode)
    db_path = Path(args.db).resolve()
    tm_path = Path(args.tm).resolve()
    resume_cmd = f'python eet_tool.py translate "{mod_path}" --work "{work_dir}" --mode {mode} --resume'
    if config_path is not None:
        resume_cmd += f' --config "{config_path}"'
    if output_path is not None:
        resume_cmd += f' --output "{output_path}"'

    if args.resume:
        manifest = _read_translate_manifest(
            work_dir, mod_path, profile_sha256, _translation_dependencies(db_path, tm_path)
        )
    else:
        if work_dir.exists() and (not work_dir.is_dir() or any(work_dir.iterdir())):
            _modern_fail(6, _stop_message(
                'INCOMPATIBLE WORK',
                f'{work_dir} already contains project data; use --resume or choose a new work folder.',
                work_dir / 'manifest.json',
                resume_cmd,
            ))
        if not mod_path.is_file():
            _modern_fail(3, f'ERROR: source XML is missing: {mod_path}')
        prepare_args = argparse.Namespace(
            mod_xml=str(mod_path),
            work=str(work_dir),
            db=getattr(args, 'db', str(DEFAULT_DB)),
            tm=getattr(args, 'tm', str(REPO_DIR / 'data' / 'tm.sqlite')),
            chunk_words=getattr(args, 'chunk_words', 8000),
        )
        try:
            cmd_prepare(prepare_args)
        except SystemExit as ex:
            if isinstance(ex.code, str):
                _modern_fail(3, ex.code)
            raise
        manifest_path = work_dir / 'manifest.json'
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        manifest['translation_profile'] = {'mode': mode, 'config_sha256': profile_sha256}
        manifest['translation_profile_sha256'] = profile_sha256
        manifest['translation_dependencies'] = _translation_dependencies(db_path, tm_path)
        _write_json_atomic(manifest_path, manifest)

    if not isinstance(manifest.get('translation_plan'), dict):
        _modern_fail(6, f'INCOMPATIBLE WORK: translation plan is missing from {work_dir / "manifest.json"}')

    usage = _read_usage_summary(work_dir)
    if max_cost is not None and usage['exists']:
        if usage['corrupt']:
            _modern_fail(5, _stop_message(
                'BUDGET STOP',
                f"usage log is unreadable ({usage['error']}); cannot verify --max-cost-usd={max_cost}.",
                usage['path'],
                resume_cmd,
            ))
        spent_plus_reserved = (usage['cost_usd'] or Decimal('0')) + usage['reserved_usd']
        if not usage['cost_known'] or spent_plus_reserved >= max_cost:
            _modern_fail(5, _stop_message(
                'BUDGET STOP',
                f'spent+reserved ({spent_plus_reserved}) reached --max-cost-usd ({max_cost}).',
                usage['path'],
                resume_cmd,
            ))

    if mode == 'local':
        try:
            pipeline.run_local_translation(
                sys.modules[__name__],
                work_dir=work_dir,
                mod_path=mod_path,
                manifest=manifest,
                settings=settings,
                db_path=db_path,
            )
        except RuntimeError as ex:
            msg = str(ex)
            _modern_fail(6 if 'INCOMPATIBLE WORK' in msg else 3, msg)
    elif mode == 'cloud':
        try:
            pipeline.run_cloud_translation(
                sys.modules[__name__],
                work_dir=work_dir,
                mod_path=mod_path,
                manifest=manifest,
                cloud_profile=cloud_profile,
                budget_limit_usd=effective_budget_limit,
                settings=settings,
                db_path=db_path,
            )
        except RuntimeError as ex:
            msg = str(ex)
            _modern_fail(6 if 'INCOMPATIBLE WORK' in msg else 3, msg)
    elif mode == 'hybrid':
        try:
            pipeline.run_cloud_translation(
                sys.modules[__name__],
                work_dir=work_dir,
                mod_path=mod_path,
                manifest=manifest,
                cloud_profile=cloud_profile,
                budget_limit_usd=effective_budget_limit,
                settings=settings,
                db_path=db_path,
                stage_filter={'book'},
            )
            pipeline.run_local_translation(
                sys.modules[__name__],
                work_dir=work_dir,
                mod_path=mod_path,
                manifest=manifest,
                settings=settings,
                db_path=db_path,
            )
        except RuntimeError as ex:
            msg = str(ex)
            _modern_fail(6 if 'INCOMPATIBLE WORK' in msg else 3, msg)

    esps = ET.parse(work_dir / 'orig_backup.xml').getroot().findall('ESP')
    try:
        valid_merged, invalid_by_file, _ = _load_validated_outputs(work_dir, esps)
    except SystemExit as ex:
        _modern_fail(3, _stop_message('DATA ERROR', str(ex), work_dir / 'manifest.json', f'python eet_tool.py progress --work "{work_dir}"'))

    plan = manifest['translation_plan']
    required = plan.get('required_indices', [])
    uncovered = plan.get('uncovered_fields', [])
    if not isinstance(required, list) or not isinstance(uncovered, list):
        _modern_fail(6, f'INCOMPATIBLE WORK: required index list is invalid in {work_dir / "manifest.json"}')
    all_required = []
    for value in required:
        if isinstance(value, bool) or not str(value).isdecimal():
            _modern_fail(6, f'INCOMPATIBLE WORK: invalid required index {value!r}')
        all_required.append(int(value))
    for field in uncovered:
        if not isinstance(field, dict) or not str(field.get('idx', '')).isdecimal():
            _modern_fail(6, f'INCOMPATIBLE WORK: invalid uncovered field {field!r}')
        all_required.append(int(field['idx']))
    missing = sorted({idx for idx in all_required if idx not in valid_merged})

    if missing:
        print(f'Prepared work at {work_dir}; {len(missing)} required indices remain.')
        if invalid_by_file:
            print(f'Invalid records pending repair in {len(invalid_by_file)} file(s).')
        next_cmd = (
            f'python eet_tool.py next-task --work "{work_dir}"'
            if mode == 'agent'
            else f'python eet_tool.py progress --work "{work_dir}"'
        )
        _modern_fail(3, _stop_message(
            'TRANSLATION INCOMPLETE',
            f'{len(missing)} required index(es) still need validated translations.',
            work_dir / 'manifest.json',
            next_cmd,
        ))

    try:
        pending_reviews = _read_pending_review_entries(work_dir)
    except ValueError as ex:
        _modern_fail(3, _stop_message('REVIEW ERROR', str(ex), work_dir / 'reports' / 'review.jsonl', resume_cmd))
    if pending_reviews:
        _modern_fail(3, _stop_message(
            'REVIEW REQUIRED',
            f'{len(pending_reviews)} mandatory review item(s) must be resolved before assembly.',
            work_dir / 'reports' / 'review.jsonl',
            f'python eet_tool.py export-review --work "{work_dir}" --output "{work_dir / "reports" / "review_edit.jsonl"}"',
        ))

    if output_path is not None:
        cmd_apply(argparse.Namespace(mod_xml=str(mod_path), work=str(work_dir), status=50, force=False, output=str(output_path)))
        return
    try:
        _, _, audit_report = run_audit(work_dir)
    except SystemExit as ex:
        _modern_fail(3, _stop_message('VALIDATION ERROR', str(ex), work_dir / 'audit_report.json', resume_cmd))
    summary = audit_report['summary']
    if summary['blocking_count']:
        _modern_fail(3, _stop_message(
            'VALIDATION INCOMPLETE',
            f"{summary['blocking_count']} blocking issue(s) must be fixed.",
            work_dir / 'audit_report.json',
            f'python eet_tool.py audit "{mod_path}" --work "{work_dir}" --report "{work_dir / "audit_report.json"}"',
        ))
    if summary['warning_count']:
        print(f"Note: {summary['warning_count']} non-blocking warning(s) recorded for optional editor review.")
    print(f'Translation outputs validated for {mod_path}; use --output PATH to assemble a new XML.')


def cmd_tm_import(args):
    db_path = Path(args.db)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    esps = ET.parse(args.mod_xml).getroot().findall('ESP')
    min_status = int(args.min_status)
    conn = sqlite3.connect(str(db_path))
    conn.execute('CREATE TABLE IF NOT EXISTS tm (grup TEXT, champ TEXT, orig_norm TEXT, trad TEXT, PRIMARY KEY (grup, champ, orig_norm))')
    added = skipped = 0
    for e in esps:
        s = e.findtext('STATUS') or ''
        try:
            if int(s) < min_status:
                continue
        except ValueError:
            continue
        orig = e.findtext('ORIGINAL') or ''
        trad = e.findtext('TRADUIT') or ''
        if not trad.strip() or norm_text(trad) == norm_text(orig):
            skipped += 1
            continue
        if has_forbidden(trad):
            skipped += 1
            continue
        if CP1251:
            try:
                trad.encode('cp1251')
            except UnicodeEncodeError:
                skipped += 1
                continue
        conn.execute('INSERT OR REPLACE INTO tm VALUES (?,?,?,?)',
                     (e.findtext('GRUP') or '', e.findtext('CHAMP') or '', norm_text(orig), trad))
        added += 1
    conn.commit()
    total = conn.execute('SELECT count(*) FROM tm').fetchone()[0]
    conn.close()
    print(f'tm-import: +{added} pairs ({skipped} skipped), {total} total -> {db_path}')


# ============================================================================
# 7. audit & 8. apply
# ============================================================================
def _read_output_registry(work_dir: Path):
    registry_path = work_dir / 'output_registry.json'
    manifest_path = work_dir / 'manifest.json'
    manifest = None
    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as ex:
            sys.exit(f'ERROR: invalid project manifest in {work_dir}: {ex}')
        if not isinstance(manifest, dict):
            sys.exit(f'ERROR: project manifest must be a JSON object: {manifest_path}')
    if not registry_path.exists():
        if isinstance(manifest, dict) and manifest.get('output_registry') is not None:
            sys.exit(f'ERROR: bound output registry is missing: {registry_path}')
        return None
    if manifest is None:
        sys.exit(f'ERROR: project manifest is missing for output registry: {manifest_path}')
    try:
        registry = json.loads(registry_path.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as ex:
        sys.exit(f'ERROR: invalid project output registry in {work_dir}: {ex}')
    if not isinstance(registry, dict) or registry.get('schema_version') != 1:
        sys.exit(f'ERROR: unsupported output registry schema: {registry_path}')
    project = registry.get('project')
    entries = registry.get('outputs')
    if not isinstance(project, dict) or not isinstance(entries, dict):
        sys.exit(f'ERROR: malformed output registry: {registry_path}')
    binding = manifest.get('output_registry')
    if not isinstance(binding, dict) or binding.get('path') != registry_path.name:
        sys.exit(f'ERROR: output registry is not bound to the project manifest: {manifest_path}')
    if str(binding.get('sha256') or '').casefold() != _sha256_file(registry_path):
        sys.exit(f'ERROR: output registry checksum does not match manifest: {registry_path}')
    backup = work_dir / 'orig_backup.xml'
    if not backup.is_file():
        sys.exit(f'ERROR: project backup is missing: {backup}')
    source_hash = _sha256_file(backup)
    manifest_hash = str(manifest.get('source_xml_sha256') or '').casefold().removeprefix('sha256:')
    registry_hash = str(project.get('source_xml_sha256') or '').casefold().removeprefix('sha256:')
    if not manifest_hash or source_hash != manifest_hash or registry_hash != manifest_hash:
        sys.exit(f'ERROR: project source fingerprint does not match output registry: {work_dir}')
    manifest_mod = manifest.get('mod_xml')
    registry_mod = project.get('mod_xml')
    if not manifest_mod or not registry_mod or Path(manifest_mod).resolve() != Path(registry_mod).resolve():
        sys.exit(f'ERROR: output registry belongs to a different project path: {registry_path}')
    total = registry.get('project', {}).get('total_esps')
    if isinstance(total, bool) or not isinstance(total, int) or total < 0 or total != manifest.get('total_esps'):
        sys.exit(f'ERROR: output registry record count does not match manifest: {registry_path}')
    for relative, entry in entries.items():
        relative_path = Path(relative)
        if (
            not isinstance(relative, str)
            or relative_path.is_absolute()
            or len(relative_path.parts) != 2
            or relative_path.parts[0] != 'out'
            or relative_path.parts[1] in ('.', '..')
            or relative_path.suffix.lower() != '.json'
        ):
            sys.exit(f'ERROR: invalid output registry path: {relative!r}')
        if not isinstance(entry, dict) or not isinstance(entry.get('expected_indices'), list):
            sys.exit(f'ERROR: invalid output registry entry for {relative}')
        expected = entry['expected_indices']
        if any(isinstance(idx, bool) or not isinstance(idx, int) or idx < 0 or idx >= total for idx in expected):
            sys.exit(f'ERROR: output registry has invalid expected index for {relative}')
        if len(set(expected)) != len(expected):
            sys.exit(f'ERROR: output registry repeats an expected index for {relative}')
    return registry


def _parse_output_map(path: Path, expected_indices=None, total_esps=None) -> dict:
    try:
        data = _loads_json_no_duplicate_keys(path.read_text(encoding='utf-8'), str(path))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError, ValueError) as ex:
        sys.exit(f'ERROR: invalid JSON in translator output {path}: {ex}')
    if not isinstance(data, dict):
        sys.exit(f'ERROR: translator output must be an index-to-text JSON object: {path}')
    parsed = {}
    for key, value in data.items():
        if not isinstance(key, str) or not key.isdecimal() or str(int(key)) != key or not isinstance(value, str):
            sys.exit(f'ERROR: translator output entries must map canonical numeric indices to text in {path}: {key!r}')
        idx = int(key)
        if total_esps is not None and idx >= total_esps:
            sys.exit(f'ERROR: translator output index {idx} is outside this project in {path}')
        if not value.strip():
            sys.exit(f'ERROR: translator output for index {idx} is empty in {path}')
        if expected_indices is not None and idx not in expected_indices:
            sys.exit(f'ERROR: unexpected index {idx} in {path}; it is not registered for this output')
        parsed[idx] = value
    return parsed


def _resolve_duplicate_outputs(work_dir: Path, merged: dict, owners: dict, total_esps=None) -> dict:
    dups_file = work_dir / 'dups.json'
    if not dups_file.exists():
        return merged
    try:
        duplicates = _loads_json_no_duplicate_keys(dups_file.read_text(encoding='utf-8'), str(dups_file))
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as ex:
        sys.exit(f'ERROR: invalid duplicate map {dups_file}: {ex}')
    if not isinstance(duplicates, dict):
        sys.exit(f'ERROR: duplicate map must be a JSON object: {dups_file}')
    duplicate_map = {}
    for dup_key, primary_key in duplicates.items():
        if (
            not isinstance(dup_key, str) or not dup_key.isdecimal() or str(int(dup_key)) != dup_key
            or not isinstance(primary_key, str) or not primary_key.isdecimal() or str(int(primary_key)) != primary_key
        ):
            sys.exit(f'ERROR: duplicate map indices must be canonical numeric strings in {dups_file}')
        duplicate, primary = int(dup_key), int(primary_key)
        if total_esps is not None and (duplicate >= total_esps or primary >= total_esps):
            sys.exit(f'ERROR: duplicate map index is outside this project in {dups_file}: {duplicate} -> {primary}')
        duplicate_map[duplicate] = primary

    resolved = {}
    visiting = []

    def resolve(index):
        if index in resolved:
            return resolved[index]
        if index in visiting:
            cycle = visiting[visiting.index(index):] + [index]
            chain = ' -> '.join(str(item) for item in cycle)
            sys.exit(f'ERROR: duplicate cycle in {dups_file}: {chain}')
        if index not in duplicate_map:
            return merged.get(index)
        visiting.append(index)
        value = resolve(duplicate_map[index])
        visiting.pop()
        resolved[index] = value
        return value

    for duplicate in duplicate_map:
        value = resolve(duplicate)
        if value is None:
            continue
        if duplicate in merged and merged[duplicate] != value:
            existing = owners.get(duplicate, 'another output file')
            sys.exit(
                f'ERROR: conflicting translation for index {duplicate}: {existing} and {dups_file.name}'
            )
        merged[duplicate] = value
        owners.setdefault(duplicate, dups_file.name)
    return merged


def _load_all_outputs(work_dir: Path):
    out_dir = work_dir / 'out'
    if not out_dir.is_dir():
        sys.exit(f'ERROR: translator output folder is missing: {out_dir}')
    registry = _read_output_registry(work_dir)
    merged, owners = {}, {}
    if registry is not None:
        registered = registry['outputs']
        expected_paths = {Path(relative).as_posix() for relative in registered}
        actual_paths = {path.relative_to(work_dir).as_posix() for path in out_dir.glob('*.json')}
        unregistered = sorted(actual_paths - expected_paths)
        if unregistered:
            sys.exit('ERROR: unregistered translator output file(s): ' + ', '.join(unregistered))
        total_esps = registry['project']['total_esps']
        for relative, entry in sorted(registered.items()):
            path = work_dir / Path(relative)
            if not path.exists():
                continue
            values = _parse_output_map(path, set(entry['expected_indices']), total_esps)
            for idx, value in values.items():
                if idx in merged and merged[idx] != value:
                    sys.exit(
                        f'ERROR: conflicting translations for index {idx}: {owners[idx]} and {path.name}'
                    )
                merged[idx] = value
                owners.setdefault(idx, path.name)
        return _resolve_duplicate_outputs(work_dir, merged, owners, total_esps)

    for path in sorted(out_dir.glob('*.json')):
        values = _parse_output_map(path)
        for idx, value in values.items():
            if idx in merged and merged[idx] != value:
                sys.exit(f'ERROR: conflicting translations for index {idx}: {owners[idx]} and {path.name}')
            merged[idx] = value
            owners.setdefault(idx, path.name)
    return _resolve_duplicate_outputs(work_dir, merged, owners)


def _outputs_sha256(work_dir: Path) -> str:
    """Deterministic SHA-256 over sorted out/*.json and dups.json (if present)."""
    digest = hashlib.sha256()
    out_dir = work_dir / 'out'
    for path in sorted(out_dir.glob('*.json')):
        digest.update(path.name.encode('utf-8'))
        digest.update(b'\0')
        digest.update(path.read_bytes())
        digest.update(b'\0')
    dups_path = work_dir / 'dups.json'
    if dups_path.is_file():
        digest.update(b'dups.json\0')
        digest.update(dups_path.read_bytes())
        digest.update(b'\0')
    return digest.hexdigest()


def is_audit_report_current(work_dir: Path, report: dict) -> bool:
    """Return True iff `report` matches the current orig_backup.xml, out/*.json, and dups.json."""
    if not isinstance(report, dict) or report.get('schema_version') != '1.0':
        return False
    backup = work_dir / 'orig_backup.xml'
    if not backup.is_file():
        return False
    if report.get('source_xml_sha256') != _sha256_file(backup):
        return False
    if report.get('outputs_sha256') != _outputs_sha256(work_dir):
        return False
    dups_path = work_dir / 'dups.json'
    current_dups_sha = _sha256_file(dups_path) if dups_path.is_file() else None
    if 'dups_sha256' in report and report.get('dups_sha256') != current_dups_sha:
        return False
    return True


_SECOND_SUBJECT = re.compile(r'\bты\b', re.I)
_FIRST = re.compile(r'\bя\b', re.I)
_THIRD = re.compile(r'\b(?:он|она|они|его|ее|ей|ему|их|им)\b', re.I)
_GENDERED_PAST = re.compile(r'\b[а-яА-Я]+(?:л|ла|лся|лась|ел|ела|ил|ила|ал|ала|ул|ула|ыл|ыла|нул|нула)\b')
_MASC_SHORT = re.compile(r'\b(?:готов|должен|рад|уверен|обязан|способен|вынужден|виноват|прав|доволен|нужен)\b', re.I)
_FEM_SHORT = re.compile(r'\b(?:готова|должна|рада|уверена|обязана|способна|вынуждена|виновата|права|довольна|нужна)\b', re.I)
_GENDERED_SHORT = re.compile(r'\b(?:готов|готова|должен|должна|рад|рада|уверен|уверена|обязан|обязана|способен|способна|вынужден|вынуждена|виноват|виновата|прав|права|доволен|довольна|нужен|нужна)\b', re.I)


def _form_gender(word: str) -> str:
    w = (word or '').lower()
    if _FEM_SHORT.fullmatch(w) or w.endswith(('лась', 'ла')):
        return 'F'
    if _MASC_SHORT.fullmatch(w) or w.endswith(('лся', 'л')):
        return 'M'
    return ''


def _speaker_sex(comm: str) -> str:
    d = _parse_comm(comm)
    npcs = [x for x in d.get('NPC', []) if x]
    sexes = [x for x in d.get('Sex', []) if x]
    if len(npcs) > 1 or len(sexes) > 1:
        return 'MULTI'
    s = ' '.join(sexes).lower()
    if 'женщина' in s or 'female' in s:
        return 'F'
    if 'мужчина' in s or 'male' in s:
        return 'M'
    return 'U'


def _gender_issues(text: str, grup: str, comm: str = '') -> list:
    """Heuristically flag gendered forms that may refer to the player character."""
    hits = []

    def scan(rx, kind, sex=None):
        for m in rx.finditer(text):
            window = text[m.end():m.end() + 70]
            cut = re.split(r'[.!?;]', window, maxsplit=1)[0]
            cand = _GENDERED_PAST.search(cut) or _GENDERED_SHORT.search(cut)
            if not cand:
                continue
            before = cut[:cand.start()]
            if _THIRD.search(before):
                continue
            if rx is _SECOND_SUBJECT and _FIRST.search(before):
                continue
            if rx is _FIRST and _SECOND_SUBJECT.search(before):
                continue
            if sex in ('M', 'F') and _form_gender(cand.group(0)) == sex:
                continue
            hits.append((kind, text[max(0, m.start() - 20):m.end() + cand.end() + 10].replace('\n', ' ')))

    if grup == 'INFO':
        scan(_SECOND_SUBJECT, '2nd-PC')
        sx = _speaker_sex(comm)
        if sx == 'MULTI':
            scan(_FIRST, '1st-MULTI')
        elif sx in ('M', 'F'):
            scan(_FIRST, '1st-SPK', sex=sx)
    elif grup in ('QUST', 'DIAL'):
        scan(_FIRST, '1st-PC')
    return hits


def _tm_unsafe(text: str) -> bool:
    return bool(_gender_issues(text, 'INFO', '') or _gender_issues(text, 'QUST', ''))


_TAG_QUOTES = str.maketrans('“”‘’', '""\'\'')


def _tag_tokens(text: str) -> Counter:
    return Counter(tok.translate(_TAG_QUOTES) for tok in TAG_TOKEN.findall(text or ''))


def run_audit(work_dir: Path):
    backup = work_dir / 'orig_backup.xml'
    esps = ET.parse(backup).getroot().findall('ESP')
    merged = _load_all_outputs(work_dir)

    missing, glyph_err, cp_err, space_err, tag_err, vy_err, ya_err, unreviewed_80 = [], [], [], [], [], [], [], []
    issues = []
    vy_pat = re.compile(r'\b(вы|вас|вам|вами|ваш\w*)\b', re.I)

    def add_issue(rule_id, severity, idx, element, message, details=None):
        issues.append({
            'record_index': idx,
            'record_id': ':'.join((
                element.findtext('GRUP') or '',
                element.findtext('ID') or '',
                element.findtext('EDID') or '',
                element.findtext('CHAMP') or '',
                element.findtext('INDEX') or '',
            )),
            'grup': element.findtext('GRUP') or '',
            'champ': element.findtext('CHAMP') or '',
            'edid': element.findtext('EDID') or '',
            'rule_id': rule_id,
            'severity': severity,
            'message': message,
            'original': element.findtext('ORIGINAL') or '',
            'translation': merged.get(idx, element.findtext('TRADUIT') or ''),
            'details': details or {},
        })

    manifest_scope = None
    manifest_file = work_dir / 'manifest.json'
    if manifest_file.is_file():
        try:
            mdata = json.loads(manifest_file.read_text(encoding='utf-8'))
            if isinstance(mdata, dict) and mdata.get('only_kinds'):
                req_list = (mdata.get('translation_plan') or {}).get('required_indices') or []
                manifest_scope = {int(x) for x in req_list} | set(merged.keys())
        except (OSError, json.JSONDecodeError, UnicodeDecodeError, ValueError):
            manifest_scope = None

    for i, e in enumerate(esps):
        g, c, s = e.findtext('GRUP') or '', e.findtext('CHAMP') or '', e.findtext('STATUS') or ''
        ed = e.findtext('EDID') or ''
        o = e.findtext('ORIGINAL') or ''
        t = merged.get(i, e.findtext('TRADUIT') or '')

        if s == '-1' or g == 'TES4' or (g, c) in SKIP_FIELDS:
            continue

        if manifest_scope is not None and i not in manifest_scope:
            continue

        if s == '80' and i not in merged:
            unreviewed_80.append((i, g, c, ed, t[:70]))
            add_issue('unreviewed_status_80', 'error', i, e, 'Перевод имеет статус 80 и требует проверки.', {'status': s})

        if not t.strip():
            if g == 'DIAL' and (g, c) in DIAL_TEXT_FIELDS and ed in INTERNAL_EMPTY_DIALS:
                continue
            missing.append((i, g, c, ed, o[:60]))
            add_issue('missing_translation', 'error', i, e, 'Отсутствует перевод.')
            continue

        if has_forbidden(t):
            glyph_err.append((i, g, c, has_forbidden(t), t[:80]))
            add_issue('forbidden_glyph', 'error', i, e, 'Найдены запрещённые символы.', {'glyphs': has_forbidden(t)})
        if CP1251:
            try:
                t.encode('cp1251')
            except UnicodeEncodeError as ex:
                cp_err.append((i, g, c, str(ex)))
                add_issue('cp1251_encoding', 'error', i, e, 'Перевод не кодируется в cp1251.', {'error': str(ex)})
        if c != 'SCTX' and (g, c) not in BOOK_TEXT_FIELDS and (' !' in t or ' ?' in t):
            space_err.append((i, g, c, t[:80]))
            add_issue('space_before_punctuation', 'error', i, e, 'Перед ! или ? стоит пробел.')
        if i in merged and ((g, c) in BOOK_TEXT_FIELDS or TAG_CHECK_ALL):
            ot, tt = _tag_tokens(o), _tag_tokens(t)
            if ot != tt:
                tag_err.append((i, ed, dict(ot - tt), dict(tt - ot)))
                add_issue(
                    'tag_format_mismatch', 'error', i, e, 'Теги или подстановки не совпадают с оригиналом.',
                    {'missing_tags': dict(ot - tt), 'extra_tags': dict(tt - ot)},
                )
        if i in merged and g in ('DIAL', 'INFO') and vy_pat.search(t):
            vy_err.append((i, g, t[:100]))
            add_issue('dialogue_vy', 'warning', i, e, 'В диалоге найдено обращение на «вы»; проверьте, не требуется ли «ты».')
        if i in merged and g in ('INFO', 'QUST', 'DIAL'):
            eff_g = 'DIAL' if (g == 'INFO' and c == 'RNAM') else g
            for kind, hit in _gender_issues(t, eff_g, e.findtext('COMMENTAIRE') or ''):
                ya_err.append((i, g, c, kind, hit))
                add_issue('player_gender_suspect', 'warning', i, e, 'Возможна форма, указывающая пол игрока.', {'kind': kind, 'excerpt': hit})

    print(f'=== AUDIT REPORT ({len(merged)} merged / {len(esps)} total ESP) ===')
    print(f'  Missing translations  : {len(missing)}')
    for x in missing[:10]: print('    MISS:', x)
    print(f'  Forbidden glyphs      : {len(glyph_err)}')
    for x in glyph_err[:10]: print('    GLYPH:', x)
    print(f'  cp1251 errors         : {len(cp_err)}')
    for x in cp_err[:10]: print('    CP1251:', x)
    print(f'  Space before !/?      : {len(space_err)}')
    for x in space_err[:10]: print('    SPACE:', x)
    print(f'  Tag/format mismatches : {len(tag_err)}')
    for x in tag_err[:10]: print('    TAGS:', x)
    print(f'  Unreviewed STATUS=80  : {len(unreviewed_80)}')
    for x in unreviewed_80[:10]: print('    S80:', x)
    print(f'  Dialogue "вы/вас"     : {len(vy_err)} (verify plural!)')
    for x in vy_err[:10]: print('    VY:', x)
    print(f'  Player-gender suspects: {len(ya_err)} (verify manually!)')
    for x in ya_err[:10]: print('    YA:', x)
    blocking_issues = [issue for issue in issues if issue['severity'] == 'error']
    warning_issues = [issue for issue in issues if issue['severity'] == 'warning']
    counts = lambda entries: dict(sorted(Counter(issue['rule_id'] for issue in entries).items()))
    manifest_path = work_dir / 'manifest.json'
    manifest = json.loads(manifest_path.read_text(encoding='utf-8')) if manifest_path.exists() else {}
    dups_path = work_dir / 'dups.json'
    report = {
        'schema_version': '1.0',
        'producer': 'vegas-mod-translator',
        'mod_xml': manifest.get('mod_xml', ''),
        'source_xml_sha256': _sha256_bytes(backup.read_bytes()),
        'outputs_sha256': _outputs_sha256(work_dir),
        'dups_sha256': _sha256_file(dups_path) if dups_path.is_file() else None,
        'summary': {
            'records_total': len(esps),
            'translations_merged': len(merged),
            'blocking_count': len(blocking_issues),
            'warning_count': len(warning_issues),
            'blocking_by_rule': counts(blocking_issues),
            'warning_by_rule': counts(warning_issues),
        },
        'issues': issues,
    }
    return esps, merged, report


def _validate_record_translation(element, text: str) -> tuple[list[str], list[str]]:
    errors, warnings = [], []
    vy_pat = re.compile(r'\b(вы|вас|вам|вами|ваш\w*)\b', re.I)
    grup = element.findtext('GRUP') or ''
    champ = element.findtext('CHAMP') or ''
    if not text.strip():
        errors.append('empty_translation')
    if has_forbidden(text):
        errors.append('forbidden_glyph')
    if CP1251:
        try:
            text.encode('cp1251')
        except UnicodeEncodeError as ex:
            bad_ch = text[ex.start] if ex.start < len(text) else '?'
            errors.append(f'cp1251_encoding:{bad_ch!r}(U+{ord(bad_ch):04X})')
    if champ != 'SCTX' and (grup, champ) not in BOOK_TEXT_FIELDS and (' !' in text or ' ?' in text):
        errors.append('space_before_punctuation')
    if (grup, champ) in BOOK_TEXT_FIELDS or TAG_CHECK_ALL:
        original = element.findtext('ORIGINAL') or ''
        if _tag_tokens(original) != _tag_tokens(text):
            errors.append('tag_format_mismatch')
    if grup in ('DIAL', 'INFO') and vy_pat.search(text):
        warnings.append('dialogue_vy')
    if grup in ('INFO', 'QUST', 'DIAL'):
        eff_g = 'DIAL' if (grup == 'INFO' and champ == 'RNAM') else grup
        warnings.extend(kind for kind, _ in _gender_issues(text, eff_g, element.findtext('COMMENTAIRE') or ''))
    return errors, warnings


def _validate_chunk_translations(esps: list, values: dict) -> tuple[list, list]:
    errors, warnings = [], []
    for idx, text in values.items():
        rec_errors, rec_warnings = _validate_record_translation(esps[idx], text)
        errors.extend((idx, code) for code in rec_errors)
        warnings.extend((idx, code) for code in rec_warnings)
    return errors, warnings


def _inspect_output_map(path: Path, esps: list, *, expected_indices=None, total_esps=None) -> dict:
    """Unified validator for output JSON maps across prepare, progress, submit-task, and apply."""
    expected_set = set(expected_indices) if expected_indices is not None else None
    try:
        values = _parse_output_map(path, expected_set, total_esps)
    except SystemExit as ex:
        return {
            'ok': False,
            'valid': {},
            'invalid': {},
            'warnings': {},
            'missing': sorted(expected_set) if expected_set is not None else [],
            'reason': str(ex),
        }
    valid, invalid, warnings = {}, {}, {}
    for idx, text in values.items():
        rec_errors, rec_warnings = _validate_record_translation(esps[idx], text)
        if rec_errors:
            invalid[idx] = rec_errors
        else:
            valid[idx] = text
        if rec_warnings:
            warnings[idx] = rec_warnings
    missing = sorted(expected_set - set(valid)) if expected_set is not None else sorted(invalid)
    return {
        'ok': True,
        'valid': valid,
        'invalid': invalid,
        'warnings': warnings,
        'missing': missing,
        'reason': '',
    }


def _load_validated_outputs(work_dir: Path, esps: list, registry=None) -> tuple[dict, dict, dict]:
    """Load all registered outputs separating valid translations from per-record invalid items."""
    out_dir = work_dir / 'out'
    if not out_dir.is_dir():
        sys.exit(f'ERROR: translator output folder is missing: {out_dir}')
    if registry is None:
        registry = _read_output_registry(work_dir)
    valid_merged, owners = {}, {}
    invalid_by_file, warnings_by_file = {}, {}
    if registry is not None:
        registered = registry['outputs']
        expected_paths = {Path(relative).as_posix() for relative in registered}
        actual_paths = {path.relative_to(work_dir).as_posix() for path in out_dir.glob('*.json')}
        unregistered = sorted(actual_paths - expected_paths)
        if unregistered:
            sys.exit('ERROR: unregistered translator output file(s): ' + ', '.join(unregistered))
        total_esps = registry['project']['total_esps']
        for relative, entry in sorted(registered.items()):
            path = work_dir / Path(relative)
            if not path.exists():
                continue
            inspected = _inspect_output_map(
                path, esps, expected_indices=entry['expected_indices'], total_esps=total_esps
            )
            if not inspected['ok']:
                sys.exit(inspected['reason'])
            for idx, value in inspected['valid'].items():
                if idx in valid_merged and valid_merged[idx] != value:
                    sys.exit(
                        f'ERROR: conflicting translations for index {idx}: {owners[idx]} and {path.name}'
                    )
                valid_merged[idx] = value
                owners.setdefault(idx, path.name)
            if inspected['invalid']:
                invalid_by_file[relative] = inspected['invalid']
            if inspected['warnings']:
                warnings_by_file[relative] = inspected['warnings']
        valid_merged = _resolve_duplicate_outputs(work_dir, valid_merged, owners, total_esps)
        return valid_merged, invalid_by_file, warnings_by_file

    for path in sorted(out_dir.glob('*.json')):
        inspected = _inspect_output_map(path, esps, total_esps=len(esps))
        if not inspected['ok']:
            sys.exit(inspected['reason'])
        for idx, value in inspected['valid'].items():
            if idx in valid_merged and valid_merged[idx] != value:
                sys.exit(f'ERROR: conflicting translations for index {idx}: {owners[idx]} and {path.name}')
            valid_merged[idx] = value
            owners.setdefault(idx, path.name)
        if inspected['invalid']:
            invalid_by_file[path.name] = inspected['invalid']
        if inspected['warnings']:
            warnings_by_file[path.name] = inspected['warnings']
    valid_merged = _resolve_duplicate_outputs(work_dir, valid_merged, owners, len(esps))
    return valid_merged, invalid_by_file, warnings_by_file


def _chunk_completion(work_dir: Path, chunk_name: str, *, esps: list | None = None, registry: dict | None = None) -> dict:
    if registry is None:
        try:
            registry = _read_output_registry(work_dir)
        except SystemExit as ex:
            return {'status': 'INVALID', 'missing': 0, 'valid_count': 0, 'invalid_indices': [], 'remaining_indices': [], 'reason': str(ex)}
    if registry is None:
        return {'status': 'INVALID', 'missing': 0, 'valid_count': 0, 'invalid_indices': [], 'remaining_indices': [], 'reason': 'project output registry is missing'}
    relative = f'out/{chunk_name}.json'
    entry = registry['outputs'].get(relative)
    if not isinstance(entry, dict) or entry.get('kind') != 'chunk':
        return {'status': 'INVALID', 'missing': 0, 'valid_count': 0, 'invalid_indices': [], 'remaining_indices': [], 'reason': 'chunk is not registered for this project'}
    expected = set(entry['expected_indices'])
    output_path = work_dir / relative
    if not output_path.is_file():
        return {'status': 'TODO', 'missing': len(expected), 'valid_count': 0, 'invalid_indices': [], 'remaining_indices': sorted(expected), 'reason': ''}
    if esps is None:
        try:
            esps = ET.parse(work_dir / 'orig_backup.xml').getroot().findall('ESP')
        except (OSError, ET.ParseError) as ex:
            return {'status': 'INVALID', 'missing': 0, 'valid_count': 0, 'invalid_indices': [], 'remaining_indices': [], 'reason': f'validation failed: {ex}'}
    inspected = _inspect_output_map(output_path, esps, expected_indices=expected, total_esps=registry['project']['total_esps'])
    if not inspected['ok']:
        return {'status': 'INVALID', 'missing': len(expected), 'valid_count': 0, 'invalid_indices': [], 'remaining_indices': [], 'reason': inspected['reason']}
    valid_count = len(inspected['valid'])
    invalid_indices = sorted(inspected['invalid'])
    present_keys = set(inspected['valid']) | set(inspected['invalid'])
    remaining_indices = sorted(expected - set(inspected['valid']))
    unprovided = expected - present_keys
    if unprovided:
        reason = f'{len(invalid_indices)} invalid record(s) excluded from completed keys' if invalid_indices else ''
        return {
            'status': 'PARTIAL',
            'missing': len(remaining_indices),
            'valid_count': valid_count,
            'invalid_indices': invalid_indices,
            'remaining_indices': remaining_indices,
            'reason': reason,
        }
    if invalid_indices:
        return {
            'status': 'INVALID',
            'missing': len(invalid_indices),
            'valid_count': valid_count,
            'invalid_indices': invalid_indices,
            'remaining_indices': remaining_indices,
            'reason': f'{len(invalid_indices)} blocking validation issue(s)',
        }
    if inspected['warnings']:
        return {
            'status': 'REVIEW',
            'missing': 0,
            'valid_count': valid_count,
            'invalid_indices': [],
            'remaining_indices': [],
            'reason': f"{len(inspected['warnings'])} warning(s) need review",
        }
    return {
        'status': 'DONE',
        'missing': 0,
        'valid_count': valid_count,
        'invalid_indices': [],
        'remaining_indices': [],
        'reason': '',
    }


def cmd_next_task(args):
    from translator import agent_queue
    agent_queue.cmd_next_task(sys.modules[__name__], args)


def cmd_submit_task(args):
    from translator import agent_queue
    agent_queue.cmd_submit_task(sys.modules[__name__], args)


def cmd_export_review(args):
    from translator import pipeline
    pipeline.cmd_export_review(sys.modules[__name__], args)


def cmd_import_review(args):
    from translator import pipeline
    pipeline.cmd_import_review(sys.modules[__name__], args)


def cmd_blind_sample(args):
    from translator import blind_qa
    res = blind_qa.build_blind_qa_sample(
        sys.modules[__name__],
        xml_a=Path(args.xml_a),
        xml_b=Path(args.xml_b),
        out_dir=Path(args.out_dir),
        work_b=Path(args.work_b) if getattr(args, 'work_b', None) else None,
        seed=int(args.seed),
        min_per_type=int(args.min_per_type),
        auto_sample_percent=float(args.auto_percent),
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))


def cmd_blind_score(args):
    from translator import blind_qa
    res = blind_qa.score_blind_qa(
        sample_jsonl=Path(args.sample),
        key_json=Path(args.key),
        review_time_a_min=args.time_a,
        review_time_b_min=args.time_b,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    if not res['passed_threshold']:
        raise SystemExit(3)


def cmd_progress(args):
    work_dir = Path(args.work).resolve()
    chunk_filter = getattr(args, 'chunk', None)
    if getattr(args, 'json', False):
        from translator import agent_queue
        snapshot = agent_queue.build_progress_snapshot(sys.modules[__name__], work_dir, chunk_name=chunk_filter)
        print(json.dumps(snapshot, ensure_ascii=False, indent=2))
        return
    manifest_path = work_dir / 'manifest.json'
    if not manifest_path.is_file():
        _modern_fail(6, f'INCOMPATIBLE WORK: project manifest is missing: {manifest_path}')
    try:
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as ex:
        _modern_fail(6, f'INCOMPATIBLE WORK: cannot read manifest {manifest_path}: {ex}')
    if not isinstance(manifest, dict) or not isinstance(manifest.get('chunks'), dict):
        _modern_fail(6, f'INCOMPATIBLE WORK: manifest has no valid chunk plan: {manifest_path}')
    try:
        registry = _read_output_registry(work_dir)
    except SystemExit as ex:
        _modern_fail(6, str(ex))
    if registry is None:
        _modern_fail(6, f'INCOMPATIBLE WORK: output registry is missing from {work_dir}')
    backup = work_dir / 'orig_backup.xml'
    try:
        esps = ET.parse(backup).getroot().findall('ESP')
    except (OSError, ET.ParseError) as ex:
        _modern_fail(6, f'INCOMPATIBLE WORK: cannot read source backup {backup}: {ex}')

    chunk_statuses = {
        name: _chunk_completion(work_dir, name, esps=esps, registry=registry)
        for name in manifest['chunks']
    }
    done_count = sum(item['status'] == 'DONE' for item in chunk_statuses.values())
    remaining_count = sum(item['status'] != 'DONE' for item in chunk_statuses.values())
    plan = manifest.get('translation_plan') if isinstance(manifest.get('translation_plan'), dict) else {}
    try:
        valid_merged, invalid_by_file, _ = _load_validated_outputs(work_dir, esps, registry=registry)
        output_error = ''
    except SystemExit as ex:
        valid_merged, invalid_by_file = {}, {}
        output_error = str(ex)

    status_indices = set()
    status_issues_path = work_dir / 'status_issues.json'
    if status_issues_path.is_file():
        try:
            status_rows = json.loads(status_issues_path.read_text(encoding='utf-8'))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as ex:
            _modern_fail(6, f'INCOMPATIBLE WORK: cannot read status issues {status_issues_path}: {ex}')
        if not isinstance(status_rows, list):
            _modern_fail(6, f'INCOMPATIBLE WORK: invalid status issue list: {status_issues_path}')
        status_indices = {
            row['idx'] for row in status_rows
            if isinstance(row, dict) and isinstance(row.get('idx'), int)
        }
    pending_status = sorted(idx for idx in status_indices if idx not in valid_merged)
    required_indices = plan.get('required_indices', [])
    if not isinstance(required_indices, list):
        _modern_fail(6, 'INCOMPATIBLE WORK: required index list is invalid in project manifest.')
    if any(isinstance(idx, bool) or not str(idx).isdecimal() for idx in required_indices):
        _modern_fail(6, 'INCOMPATIBLE WORK: required index list has invalid values in project manifest.')
    uncovered = plan.get('uncovered_fields', [])
    pending_uncovered = [
        row for row in uncovered
        if isinstance(row, dict) and str(row.get('idx', '')).isdecimal() and int(row['idx']) not in valid_merged
    ]
    pending_required = sorted(
        {
            *(int(idx) for idx in required_indices if int(idx) not in valid_merged),
            *(int(row['idx']) for row in pending_uncovered),
        }
    )
    try:
        pending_reviews = _read_pending_review_entries(work_dir)
    except ValueError as ex:
        pending_reviews = []
        output_error = (output_error + '; ' if output_error else '') + str(ex)

    if pending_status:
        current_stage = 'status review'
    elif pending_reviews:
        current_stage = 'mandatory review'
    else:
        current_stage = next(
            (name for name, result in chunk_statuses.items() if result['status'] not in ('DONE', 'REVIEW')),
            'audit and safe assembly',
        )

    if chunk_filter is not None:
        if chunk_filter not in chunk_statuses:
            _modern_fail(2, f'ARGUMENT ERROR: unknown chunk {chunk_filter!r} in {work_dir}')
        result = chunk_statuses[chunk_filter]
        print(f"Chunk {chunk_filter}: {result['status']}")
        print(f"  Valid keys     : {result.get('valid_count', 0)}")
        print(f"  Remaining keys : {result.get('missing', 0)}")
        if result.get('invalid_indices'):
            print(f"  Invalid idx    : {result['invalid_indices']}")
        if result.get('remaining_indices'):
            print(f"  Remaining idx  : {result['remaining_indices']}")
        if result.get('reason'):
            print(f"  Reason         : {result['reason']}")
        return

    print(f"Project: {manifest.get('mod_xml', '(unknown)')}")
    print(f"Source SHA-256: {manifest.get('source_xml_sha256', '(missing)')}")
    print(f"Current stage: {current_stage}")
    print(f"Chunks: {done_count}/{len(chunk_statuses)} DONE; {remaining_count} remaining")
    for name, result in chunk_statuses.items():
        detail = f" ({result['missing']} keys remain)" if result.get('missing') else ''
        remaining = result.get('remaining_indices', [])
        if remaining:
            preview = ', '.join(str(idx) for idx in remaining[:20])
            detail += f"; remaining idx [{preview}{'…' if len(remaining) > 20 else ''}]"
        if result.get('reason'):
            detail += f" — {result['reason']}"
        print(f"  {name:16} {result['status']}{detail}")
    if pending_status:
        preview = ', '.join(str(idx) for idx in pending_status[:20])
        suffix = '…' if len(pending_status) > 20 else ''
        print(f"Status review pending: {len(pending_status)} indices [{preview}{suffix}]")
    if pending_reviews:
        print(f"Mandatory review pending: {len(pending_reviews)} item(s)")
    if pending_required:
        print(f"Required indices without validated output: {len(pending_required)}")
    if pending_uncovered:
        print(f"Unsupported fields blocking assembly: {len(pending_uncovered)}")
    if invalid_by_file:
        print(f"Invalid records pending repair: {sum(len(v) for v in invalid_by_file.values())}")
    if output_error:
        print(f"Output registry issue: {output_error}")
    report_candidates = (
        work_dir / 'reports' / 'estimate.json',
        work_dir / 'audit_report.json',
        work_dir / 'reports' / 'summary.json',
        work_dir / 'reports' / 'summary.md',
        work_dir / 'reports' / 'usage.jsonl',
        work_dir / 'reports' / 'review.jsonl',
    )
    reports = [path for path in report_candidates if path.exists()]
    print('Reports: ' + (', '.join(str(path) for path in reports) if reports else 'none recorded'))
    usage = _read_usage_summary(work_dir)
    if not usage['exists']:
        print('Spend: 0 request(s), $0.000000 (no usage recorded)')
        return
    if usage['corrupt']:
        print(f"Spend: unknown (usage log needs repair: {usage['error']}); {usage['path']}")
        return
    cost_label = f"${usage['cost_usd']:.6f}" if usage['cost_known'] else 'unknown'
    if usage['estimated'] and usage['cost_known']:
        cost_label += ' (estimated)'
    print(
        f"Spend: {usage['requests']} request(s), {usage['input_tokens']:,} input tokens "
        f"({usage['cached_tokens']:,} cached), {usage['output_tokens']:,} output tokens, {cost_label}; {usage['path']}"
    )


def cmd_audit(args):
    _, _, report = run_audit(Path(args.work))
    report_path = getattr(args, 'report', None)
    if report_path:
        output = Path(report_path)
        _write_json_atomic(output, report)
        print(f'Audit JSON: {output}')
    if report['summary']['blocking_count']:
        raise SystemExit(2)


def cmd_extract_pronouns(args):
    work_dir = Path(args.work)
    backup = work_dir / 'orig_backup.xml'
    if not backup.exists():
        sys.exit(f'Backup not found: {backup}. Run `prepare` first.')
    esps = ET.parse(backup).getroot().findall('ESP')
    pat = (
        re.compile(r'\b(вы|вас|вам|вами|ваш\w*)\b', re.I)
        if args.mode == 'vy'
        else re.compile(r'\b(ты|тебя|тебе|тобой|тобою|тво\w*)\b', re.I)
    )
    lines = []
    for i, e in enumerate(esps):
        g, c, s = e.findtext('GRUP') or '', e.findtext('CHAMP') or '', e.findtext('STATUS') or ''
        if g not in ('DIAL', 'INFO') or c == 'SCTX' or s in ('0', '-1', ''):
            continue
        t = (e.findtext('TRADUIT') or '').strip()
        if not t or not pat.search(t):
            continue
        o = norm_text(e.findtext('ORIGINAL') or '')
        meta = _compact_meta(strip_noisy_comm(e.findtext('COMMENTAIRE') or ''))
        head = f'[{i}] {g}.{c} ({meta})' if meta else f'[{i}] {g}.{c}'
        lines.append(f'{head}: {norm_text(t)}  ||  ORIG: {o}')
    out_path = work_dir / 'chunks' / 'pronouns.txt'
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text('\n'.join(lines) + ('\n' if lines else ''), encoding='utf-8')
    print(f'Extracted {len(lines)} existing {args.mode!r} dialogue lines -> {out_path}')


def cmd_apply(args):
    if args.status == 99:
        sys.exit('ABORTED: STATUS=99 is reserved for the final human validation step and cannot be set by cmd_apply.')
    work_dir = Path(args.work)
    mod_path = Path(args.mod_xml)
    output_arg = getattr(args, 'output', None)
    output_path = Path(output_arg) if output_arg else None
    in_place = bool(getattr(args, 'in_place', False))
    if output_path is not None and in_place:
        _modern_fail(2, 'ARGUMENT ERROR: cannot combine --output and --in-place.')
    if output_path is None and not in_place:
        _modern_fail(2, 'ARGUMENT ERROR: apply requires --output PATH (or explicit --in-place to overwrite the source XML).')
    if output_path is not None:
        if args.force:
            sys.exit('ABORTED: --force cannot be used with --output in safe assembly mode.')
        try:
            _validate_safe_output_path(output_path, mod_path, work_dir)
        except ValueError as ex:
            sys.exit(f'ABORTED: {ex}')
        try:
            pending_reviews = _read_pending_review_entries(work_dir)
        except ValueError as ex:
            sys.exit(f'ABORTED: {ex}')
        if pending_reviews:
            sys.exit(
                f'ABORTED: {len(pending_reviews)} mandatory review item(s) must be resolved in '
                f"{work_dir / 'reports' / 'review.jsonl'} before safe assembly."
            )
    manifest_path = work_dir / 'manifest.json'
    manifest_data = {}
    if manifest_path.exists():
        manifest_data = json.loads(manifest_path.read_text(encoding='utf-8'))
        expected_mod = manifest_data.get('mod_xml')
        if expected_mod and Path(expected_mod).resolve() != mod_path.resolve() and not args.force:
            sys.exit(f'ABORTED: {work_dir} was prepared for {expected_mod}, not {mod_path} (pass --force to override).')
    if (work_dir / 'state' / 'project.sqlite').is_file() and (work_dir / 'output_registry.json').is_file():
        from translator import agent_queue
        from translator.state import ProjectState
        _m, _reg, _esps = agent_queue._load_project_context(sys.modules[__name__], work_dir)
        _rec = agent_queue.reconcile_completed_outputs(sys.modules[__name__], work_dir, _m, _reg, _esps, ProjectState(work_dir))
        if _rec['conflicts']:
            details = '; '.join(f"{c['output_rel']} (DB copy: {c['db_copy']})" for c in _rec['conflicts'])
            sys.exit(f'ABORTED: output conflict between out/ and SQLite — resolve before assembly: {details}')
    esps, merged, audit_report = run_audit(work_dir)
    plan = manifest_data.get('translation_plan')
    if plan is not None:
        if not isinstance(plan, dict) or not isinstance(plan.get('required_indices'), list) or not isinstance(plan.get('uncovered_fields'), list):
            sys.exit(f'ABORTED: invalid translation plan in {manifest_path}')
        missing_indices = set()
        for idx in plan['required_indices']:
            try:
                parsed_idx = int(idx)
            except (TypeError, ValueError):
                sys.exit(f'ABORTED: invalid translation-plan index in {manifest_path}: {idx!r}')
            if parsed_idx not in merged:
                missing_indices.add(parsed_idx)
        for field in plan['uncovered_fields']:
            if not isinstance(field, dict) or not str(field.get('idx', '')).isdecimal():
                sys.exit(f'ABORTED: invalid uncovered field in translation plan: {field!r}')
            parsed_idx = int(field['idx'])
            if parsed_idx not in merged:
                missing_indices.add(parsed_idx)
        if missing_indices:
            details = []
            for idx in sorted(missing_indices)[:10]:
                if 0 <= idx < len(esps):
                    e = esps[idx]
                    field_name = f"{e.findtext('GRUP') or ''}.{e.findtext('CHAMP') or ''}"
                else:
                    field_name = 'unknown index'
                details.append(f'{idx} ({field_name})')
            sys.exit('ABORTED: uncovered translation index(es): ' + ', '.join(details))
    if audit_report['summary']['blocking_count'] and not args.force:
        sys.exit('ABORTED: Fix audit errors first (or pass --force).')

    backup = work_dir / 'orig_backup.xml'
    raw_bytes = backup.read_bytes()
    source_sha256 = _sha256_bytes(raw_bytes)
    expected_source_sha256 = str(manifest_data.get('source_xml_sha256') or '').casefold() if manifest_path.exists() else ''
    if expected_source_sha256 and source_sha256 != expected_source_sha256.removeprefix('sha256:'):
        sys.exit(f'ABORTED: orig_backup.xml does not match manifest source hash: {backup}')
    allowed_current_hashes = {source_sha256}
    has_manifest_hash_binding = bool(expected_source_sha256)
    if manifest_path.exists():
        applied_hash = str(manifest_data.get('applied_xml_sha256') or '').casefold().removeprefix('sha256:')
        if applied_hash:
            allowed_current_hashes.add(applied_hash)
            has_manifest_hash_binding = True
    legacy_target_unverified = bool(manifest_data.get('legacy_target_unverified')) if manifest_path.exists() else False
    if mod_path.exists() and has_manifest_hash_binding and not legacy_target_unverified and _sha256_bytes(mod_path.read_bytes()) not in allowed_current_hashes and not args.force:
        sys.exit('ABORTED: target XML changed since prepare/apply; inspect it or pass --force to override.')
    has_bom = raw_bytes.startswith(b'\xef\xbb\xbf')
    raw = raw_bytes.decode('utf-8-sig')
    matches = list(re.finditer(r'[ \t]*<ESP>.*?</ESP>', raw, flags=re.S))
    if len(matches) != len(esps):
        sys.exit(f'ABORTED: XML block count mismatch during assembly ({len(matches)} != {len(esps)}).')

    trad_pat = re.compile(r'(<TRADUIT\s*/>|<TRADUIT>.*?</TRADUIT>)', flags=re.S)
    stat_pat = re.compile(r'<STATUS>(-?\d+)</STATUS>')

    out_parts, last_pos, updated = [], 0, 0
    target_status = str(args.status)
    for idx, m in enumerate(matches):
        out_parts.append(raw[last_pos:m.start()])
        block = m.group(0)
        if idx in merged:
            txt = merged[idx].replace('\r\n', '\n').replace('\n', '\r\n')
            esc = escape(txt)
            nb, nt = trad_pat.subn(lambda _: f'<TRADUIT>{esc}</TRADUIT>', block, count=1)
            if nt != 1:
                sys.exit(f'ABORTED: could not replace TRADUIT cleanly at index {idx} (matches={nt}).')
            nb, ns = stat_pat.subn(f'<STATUS>{target_status}</STATUS>', nb, count=1)
            if ns != 1:
                sys.exit(f'ABORTED: could not replace STATUS cleanly at index {idx} (matches={ns}).')
            out_parts.append(nb)
            updated += 1
        else:
            out_parts.append(block)
        last_pos = m.end()
    out_parts.append(raw[last_pos:])

    out_bytes = (b'\xef\xbb\xbf' if has_bom else b'') + ''.join(out_parts).encode('utf-8')
    target_path = output_path if output_path is not None else mod_path
    fd, tmp_name = tempfile.mkstemp(
        prefix=f'.{target_path.name}.',
        suffix='.tmp',
        dir=str(target_path.parent),
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        tmp_path.write_bytes(out_bytes)
        new_esps = ET.parse(tmp_path).getroot().findall('ESP')
        if len(new_esps) != len(esps):
            raise RuntimeError(f'Assembled XML record count mismatch: {len(new_esps)} != {len(esps)}')
        preserved = ['GRUP', 'ID', 'FORMID', 'EDID', 'CHAMP', 'ORIGINAL', 'PERSO', 'INDEX', 'IDSTEXTE', 'COMMENTAIRE', 'ICON']
        for i, (oe, ne) in enumerate(zip(esps, new_esps)):
            for tag in preserved:
                if oe.findtext(tag) != ne.findtext(tag):
                    raise RuntimeError(f'Tag {tag} mutated at index {i}!')
        if output_path is None:
            os.replace(tmp_path, target_path)
        else:
            try:
                os.link(tmp_path, target_path)
            except FileExistsError:
                if tmp_path.exists():
                    tmp_path.unlink()
                sys.exit(f'ABORTED: --output appeared during assembly and was not overwritten: {target_path}')
            tmp_path.unlink()
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink()
        raise
    manifest = json.loads(manifest_path.read_text(encoding='utf-8')) if manifest_path.exists() else {}
    manifest.setdefault('schema_version', 1)
    manifest.setdefault('mod_xml', str(mod_path))
    manifest['source_xml_sha256'] = source_sha256
    out_sha256 = _sha256_bytes(out_bytes)
    if output_path is None:
        manifest['applied_xml_sha256'] = out_sha256
    else:
        manifest['output_xml'] = str(target_path.resolve())
        manifest['output_xml_sha256'] = out_sha256
        manifest['output_inputs_sha256'] = audit_report['outputs_sha256']
    manifest.pop('legacy_target_unverified', None)
    _write_json_atomic(manifest_path, manifest)
    print(f'SUCCESS: Wrote {target_path} ({len(out_bytes):,} bytes, updated {updated} entries -> STATUS={target_status}, BOM={has_bom})')


# ============================================================================
# P2: Mod version update (U04 update-preview, U05 update)
# ============================================================================
def _make_eet_update_validator(esps: list):
    def _validate(rec, candidate: str) -> list[str]:
        errs, _warns = _validate_record_translation(esps[rec.idx], candidate)
        return errs
    return _validate


def _summarize_version_diff(diff, carry, prev_meta: dict, new_path: Path, new_sha: str) -> dict:
    return {
        'schema_version': 1,
        'previous': prev_meta,
        'new_mod_xml': str(new_path.resolve()),
        'new_source_xml_sha256': new_sha,
        'counts': {
            'unchanged': len(diff.unchanged),
            'changed': len(diff.changed),
            'new': len(diff.new),
            'removed': len(diff.removed),
            'ambiguous': len(diff.ambiguous),
            'carry_over_applied': len(carry.applied),
            'carry_over_conflicts': len(carry.conflicts),
            'carry_over_rejected': len(carry.rejected_validation),
            'remaining_queue': len(carry.remaining_queue_indices),
        },
        'unchanged_indices': [new_r.idx for _old_r, new_r in diff.unchanged],
        'changed': [
            {'old_idx': old_r.idx, 'new_idx': new_r.idx, 'identity': list(new_r.identity_key()), 'reason': reason}
            for old_r, new_r, reason in diff.changed
        ],
        'new_indices': [r.idx for r in diff.new],
        'removed': [
            {'old_idx': r.idx, 'identity': list(r.identity_key())}
            for r in diff.removed
        ],
        'ambiguous_indices': [r.idx for r in diff.ambiguous],
        'conflicts': carry.conflicts,
        'rejected_validation': carry.rejected_validation,
    }


def cmd_update_preview(args):
    from translator.mod_update import (
        carry_over_translations,
        diff_mod_versions,
        extract_mod_records_from_esps,
        load_previous_work_snapshot,
    )

    new_path = Path(args.mod_xml)
    if not new_path.is_file():
        _modern_fail(2, f'ARGUMENT ERROR: new XML file not found: {new_path}')
    prev_dir = Path(args.previous_work)
    try:
        _prev_manifest, old_records, prev_meta = load_previous_work_snapshot(prev_dir)
    except ValueError as ex:
        _modern_fail(6, str(ex))

    new_sha = _sha256_file(new_path)
    try:
        new_esps = ET.parse(new_path).getroot().findall('ESP')
    except (OSError, ET.ParseError) as ex:
        _modern_fail(3, f'Cannot parse new XML {new_path}: {ex}')

    new_records = extract_mod_records_from_esps(new_esps, source_label=str(new_path.resolve()))
    diff = diff_mod_versions(old_records, new_records)
    carry = carry_over_translations(
        diff,
        validator=_make_eet_update_validator(new_esps),
        forbid_yo=True,
        encoding='cp1251',
    )
    report = _summarize_version_diff(diff, carry, prev_meta, new_path, new_sha)
    if getattr(args, 'report', None):
        _write_json_atomic(Path(args.report), report)
    print(json.dumps(report, ensure_ascii=False, indent=2))


def cmd_update(args):
    from translator.mod_update import (
        carry_over_translations,
        diff_mod_versions,
        extract_mod_records_from_esps,
        load_previous_work_snapshot,
    )

    new_path = Path(args.mod_xml).resolve()
    if not new_path.is_file():
        _modern_fail(2, f'ARGUMENT ERROR: new XML file not found: {new_path}')
    prev_dir = Path(args.previous_work).resolve()
    work_dir = Path(args.work).resolve()
    if prev_dir == work_dir:
        _modern_fail(2, 'ARGUMENT ERROR: --previous-work and --work must be different directories.')

    try:
        _prev_manifest, old_records, prev_meta = load_previous_work_snapshot(prev_dir)
    except ValueError as ex:
        _modern_fail(6, str(ex))

    new_sha = _sha256_file(new_path)
    manifest_path = work_dir / 'manifest.json'
    if manifest_path.is_file():
        try:
            existing_manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as ex:
            _modern_fail(6, f'INCOMPATIBLE WORK: cannot read target manifest {manifest_path}: {ex}')
        if existing_manifest.get('source_xml_sha256') != new_sha:
            _modern_fail(6, 'INCOMPATIBLE WORK: target --work was prepared for a different XML.')
    else:
        prep_args = argparse.Namespace(
            mod_xml=str(new_path),
            work=str(work_dir),
            db=getattr(args, 'db', str(DEFAULT_DB)),
            tm=getattr(args, 'tm', None),
            chunk_words=getattr(args, 'chunk_words', 8000),
            only=getattr(args, 'only', None),
            force=False,
        )
        with contextlib.redirect_stdout(io.StringIO()):
            cmd_prepare(prep_args)

    backup_path = work_dir / 'orig_backup.xml'
    new_esps = ET.parse(backup_path).getroot().findall('ESP')
    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    registry = _read_output_registry(work_dir)
    if registry is None:
        _modern_fail(6, f'INCOMPATIBLE WORK: output registry missing from {work_dir}')

    # Collect existing translations already present in work_dir/out/ so update NEVER overwrites them
    existing_out: dict[int, str] = {}
    out_dir = work_dir / 'out'
    if out_dir.is_dir():
        for p in sorted(out_dir.glob('*.json')):
            if p.name == '_update_auto.json':
                continue
            try:
                raw = json.loads(p.read_text(encoding='utf-8'))
            except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                continue
            if not isinstance(raw, dict):
                continue
            for k, v in raw.items():
                if str(k).isdecimal() and isinstance(v, str) and v.strip():
                    existing_out[int(k)] = v

    new_records = extract_mod_records_from_esps(
        new_esps,
        translations_by_idx=existing_out,
        source_label=str(new_path),
    )
    diff = diff_mod_versions(old_records, new_records)
    carry = carry_over_translations(
        diff,
        validator=_make_eet_update_validator(new_esps),
        forbid_yo=True,
        encoding='cp1251',
    )

    update_auto_path = out_dir / '_update_auto.json'
    update_map = {str(idx): text for idx, text in sorted(carry.applied.items())}
    _write_json_atomic(update_auto_path, update_map)

    registry.setdefault('outputs', {})['out/_update_auto.json'] = {
        'kind': 'update_auto',
        'expected_indices': sorted(carry.applied.keys()),
        'required': True,
        'allow_partial': True,
    }
    registry_path = work_dir / 'output_registry.json'
    _write_json_atomic(registry_path, registry)
    manifest['output_registry'] = {
        'path': registry_path.name,
        'sha256': _sha256_file(registry_path),
    }

    report = _summarize_version_diff(diff, carry, prev_meta, new_path, new_sha)
    manifest['update'] = {
        'previous_work': str(prev_dir),
        'previous_source_xml_sha256': prev_meta['previous_source_xml_sha256'],
        'applied_count': len(carry.applied),
        'conflicts_count': len(carry.conflicts),
        'rejected_count': len(carry.rejected_validation),
    }
    _write_json_atomic(manifest_path, manifest)
    _write_json_atomic(work_dir / 'update_report.json', report)
    _write_json_atomic(work_dir / 'update_conflicts.json', {'conflicts': carry.conflicts, 'rejected': carry.rejected_validation})
    print(json.dumps(report, ensure_ascii=False, indent=2))


def main():
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, 'reconfigure'):
            try:
                _stream.reconfigure(encoding='utf-8', errors='replace')
            except (OSError, ValueError):
                pass
    p = argparse.ArgumentParser(
        description=f'Token-efficient {GAME_TITLE} mod translation toolkit (EET4 XML)',
        epilog='Exit codes for estimate/translate/progress and safe apply: 0 success, 2 arguments/config, '
               '3 data or review incomplete, 4 server unavailable, 5 budget stop, 6 incompatible work.',
    )
    sub = p.add_subparsers(dest='cmd', required=True)

    p1 = sub.add_parser('index-bdd')
    p1.add_argument('--bdd', default=str(DEFAULT_BDD) if DEFAULT_BDD else None)
    p1.add_argument('--db', default=str(DEFAULT_DB))
    p1.add_argument('--dump-xml', default=None, help='write normalized BDD XML.gz (useful for .eet input)')

    p2 = sub.add_parser('lookup')
    p2.add_argument('queries', nargs='+')
    p2.add_argument('--db', default=str(DEFAULT_DB))

    p3 = sub.add_parser('prepare')
    p3.add_argument('mod_xml')
    p3.add_argument('--work', required=True)
    p3.add_argument('--db', default=str(DEFAULT_DB))
    p3.add_argument('--tm', default=None, help='translation memory sqlite (default: data/tm.sqlite if it exists)')
    p3.add_argument('--chunk-words', type=int, default=8000)
    p3.add_argument('--only', default=None, help='translate only selected categories: comma-separated entity,script,quest,book,dialogue')
    p3.add_argument('--force', action='store_true', help='allow re-preparing a work directory that already has translations')

    estimate = sub.add_parser('estimate', help='estimate plan and model volume without contacting a model')
    estimate.add_argument('mod_xml')
    estimate.add_argument('--config', default=None)
    estimate.add_argument('--report', type=Path, default=None)
    estimate.add_argument('--db', default=str(DEFAULT_DB))
    estimate.add_argument('--tm', default=str(REPO_DIR / 'data' / 'tm.sqlite'))

    translate = sub.add_parser('translate', help='prepare, resume, validate, and optionally assemble a translation project')
    translate.add_argument('mod_xml')
    translate.add_argument('--work', required=True)
    translate.add_argument('--mode', choices=['agent', 'local', 'cloud', 'hybrid'], default=None)
    translate.add_argument('--config', default=None)
    translate.add_argument('--resume', action='store_true')
    translate.add_argument('--output', default=None, help='assemble to a new XML path after successful validation')
    translate.add_argument('--max-cost-usd', default=None)
    translate.add_argument('--db', default=str(DEFAULT_DB))
    translate.add_argument('--tm', default=str(REPO_DIR / 'data' / 'tm.sqlite'))
    translate.add_argument('--chunk-words', type=int, default=8000)

    progress = sub.add_parser('progress', help='show project stage, completed keys, remaining work, and reports')
    progress.add_argument('--work', required=True)
    progress.add_argument('--json', action='store_true', help='emit compact machine-readable JSON status')
    progress.add_argument('--chunk', default=None, help='show details for a single chunk')

    next_task = sub.add_parser('next-task', help='issue the next compact file-based task for an agent')
    next_task.add_argument('--work', required=True)
    next_task.add_argument('--max-rows', type=int, default=None)
    next_task.add_argument('--pack-scenes', dest='pack_scenes', action='store_true', default=None, help='pack consecutive small dialogue scenes whole into one batch')
    next_task.add_argument('--no-pack-scenes', dest='pack_scenes', action='store_false', help='disable scene packing (strict 1 scene per task)')
    next_task.add_argument('--context-tokens', type=int, default=None)
    next_task.add_argument('--inline', nargs='?', const='auto', default='off', choices=['off', 'auto', 'always'], help='embed task JSON in stdout when within --inline-max-bytes (always writes task_file backup)')
    next_task.add_argument('--inline-max-bytes', type=int, default=8192)
    next_task.add_argument('--worker', default=None, help='optional worker ID for parallel subagent leases')
    next_task.add_argument('--chunk', default=None, help='optional chunk name to restrict this worker to')
    next_task.add_argument('--lease-seconds', type=int, default=1800, help='lease TTL in seconds for worker tasks')
    next_task.add_argument('--db', default=str(DEFAULT_DB))

    submit_task = sub.add_parser('submit-task', help='validate and accept an agent JSON response for an open task')
    submit_task.add_argument('--work', required=True)
    submit_task.add_argument('--task-id', required=True)
    submit_task.add_argument('--response', required=True)
    submit_task.add_argument('--next', action='store_true', help='immediately issue the next task in the same CLI call')
    submit_task.add_argument('--inline', nargs='?', const='auto', default='off', choices=['off', 'auto', 'always'], help='when used with --next, embed next task JSON in stdout up to --inline-max-bytes')
    submit_task.add_argument('--inline-max-bytes', type=int, default=8192)
    submit_task.add_argument('--worker', default=None, help='optional worker ID for parallel subagent leases with --next')
    submit_task.add_argument('--chunk', default=None, help='optional chunk name for this worker with --next')
    submit_task.add_argument('--lease-seconds', type=int, default=1800, help='lease TTL in seconds for --next')
    submit_task.add_argument('--db', default=str(DEFAULT_DB))

    export_rev = sub.add_parser('export-review', help='export pending review items to JSONL')
    export_rev.add_argument('--work', required=True)
    export_rev.add_argument('--output', required=True)

    import_rev = sub.add_parser('import-review', help='import and re-validate manual review decisions from JSONL')
    import_rev.add_argument('--work', required=True)
    import_rev.add_argument('--input', required=True)
    import_rev.add_argument('--author', default='editor')

    bsample = sub.add_parser('blind-sample', help='generate a blind A-vs-B QA sample with fixed seed')
    bsample.add_argument('--xml-a', required=True)
    bsample.add_argument('--xml-b', required=True)
    bsample.add_argument('--out-dir', required=True)
    bsample.add_argument('--work-b', default=None)
    bsample.add_argument('--seed', type=int, default=42)
    bsample.add_argument('--min-per-type', type=int, default=50)
    bsample.add_argument('--auto-percent', type=float, default=5.0)

    bscore = sub.add_parser('blind-score', help='unblind and score a completed blind_sample.jsonl')
    bscore.add_argument('--sample', required=True)
    bscore.add_argument('--key', required=True)
    bscore.add_argument('--time-a', type=float, default=None)
    bscore.add_argument('--time-b', type=float, default=None)

    upd_prev = sub.add_parser('update-preview', help='read-only diff preview of new mod XML against previous work dir (U04)')
    upd_prev.add_argument('mod_xml')
    upd_prev.add_argument('--previous-work', required=True)
    upd_prev.add_argument('--report', default=None, help='optional JSON report output path')

    upd = sub.add_parser('update', help='prepare/resume new work dir and carry over validated unchanged translations (U05)')
    upd.add_argument('mod_xml')
    upd.add_argument('--previous-work', required=True)
    upd.add_argument('--work', required=True)
    upd.add_argument('--db', default=str(DEFAULT_DB))
    upd.add_argument('--tm', default=None)
    upd.add_argument('--chunk-words', type=int, default=8000)
    upd.add_argument('--only', default=None)

    p4 = sub.add_parser('build-glossary')
    p4.add_argument('--work', required=True)

    p5 = sub.add_parser('slice-glossary')
    p5.add_argument('--work', required=True)
    p5.add_argument('--chunk', required=True)
    p5.add_argument('--db', default=str(DEFAULT_DB))

    p5b = sub.add_parser('slice-all')
    p5b.add_argument('--work', required=True)
    p5b.add_argument('--db', default=str(DEFAULT_DB))

    p8 = sub.add_parser('tm-import')
    p8.add_argument('mod_xml')
    p8.add_argument('--db', default=str(REPO_DIR / 'data' / 'tm.sqlite'))
    p8.add_argument('--min-status', type=int, default=50)

    p9 = sub.add_parser('extract-pronouns')
    p9.add_argument('--work', required=True)
    p9.add_argument('--mode', choices=['vy', 'ty'], default='vy', help='extract existing translated dialogues containing vy or ty')

    p6 = sub.add_parser('audit')
    p6.add_argument('mod_xml')
    p6.add_argument('--work', required=True)
    p6.add_argument('--report', type=Path, default=None, help='write full audit_report.json to this path')

    p7 = sub.add_parser('apply')
    p7.add_argument('mod_xml')
    p7.add_argument('--work', required=True)
    p7.add_argument('--status', type=int, default=50, help='EET4 STATUS for translated lines; 99 is prohibited (default 50 = special status)')
    p7.add_argument('--force', action='store_true')
    p7.add_argument('--output', default=None, help='write a new verified XML without overwriting the source')
    p7.add_argument('--in-place', action='store_true', help='explicitly overwrite the source XML in place')

    args = p.parse_args()
    handlers = {
        'index-bdd': cmd_index_bdd,
        'lookup': cmd_lookup,
        'prepare': cmd_prepare,
        'estimate': cmd_estimate,
        'translate': cmd_translate,
        'progress': cmd_progress,
        'next-task': cmd_next_task,
        'submit-task': cmd_submit_task,
        'export-review': cmd_export_review,
        'import-review': cmd_import_review,
        'blind-sample': cmd_blind_sample,
        'blind-score': cmd_blind_score,
        'update-preview': cmd_update_preview,
        'update': cmd_update,
        'build-glossary': cmd_build_glossary,
        'slice-glossary': cmd_slice_glossary,
        'slice-all': cmd_slice_all,
        'tm-import': cmd_tm_import,
        'extract-pronouns': cmd_extract_pronouns,
        'audit': cmd_audit,
        'apply': cmd_apply,
    }
    modern = args.cmd in ('estimate', 'translate', 'progress', 'next-task', 'submit-task', 'export-review', 'import-review', 'blind-sample', 'blind-score', 'update-preview', 'update') or args.cmd == 'apply'
    try:
        handlers[args.cmd](args)
    except SystemExit as ex:
        if not modern or not isinstance(ex.code, str):
            raise
        message = ex.code
        print(message, file=sys.stderr)
        if any(marker in message for marker in (
            'INCOMPATIBLE WORK', 'prepared for ', 'source XML changed', 'target XML changed',
            'source fingerprint', 'output registry belongs', 'record count does not match',
            'bound output registry is missing', 'output registry checksum',
        )):
            raise SystemExit(6)
        if any(marker in message for marker in ('--output', '--force cannot be used', 'STATUS=99', 'ARGUMENT ERROR', 'CONFIGURATION ERROR')):
            raise SystemExit(2)
        raise SystemExit(3)
    except OSError as ex:
        if modern:
            print(f'ERROR: {ex}', file=sys.stderr)
            raise SystemExit(3)
        raise


if __name__ == '__main__':
    main()
