#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
eet_tool.py - token-efficient localization toolkit for Fallout: New Vegas mods
(ESP-ESM Translator / EET4 XML).

Commands:
  index-bdd [--bdd PATH] [--dump-xml PATH]  Index a BDD (XML, XML.GZ or EET4) into SQLite.
  lookup <query> [...] [--db PATH]          Instant 1C canon lookup in bdd.sqlite.
  prepare <mod.xml> --work <dir>            Validate XML, auto-match BDD, deduplicate, emit chunks.
  build-glossary --work <dir>               Compile locked glossary.json and GLOSSARY.md.
  slice-glossary --work <dir> --chunk NAME  Micro-glossary with only terms present in the chunk.
  slice-all --work <dir>                   Micro-glossaries for all non-entity chunks.
  tm-import <mod.xml> [--db PATH]           Import translated pairs into cross-mod tm.sqlite.
  audit <mod.xml> --work <dir>              Full QA audit (coverage, glyphs, encoding, tags, gender).
  apply <mod.xml> --work <dir>              Safely write translations into XML (BOM/CRLF preserved).

Only Python 3.10+ standard library is required.
"""

import argparse
import gzip
import json
import os
import re
import shutil
import sqlite3
import struct
import sys
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from pathlib import Path
from xml.sax.saxutils import escape

REPO_DIR = Path(__file__).resolve().parent

# ==== GAME CONFIG (Fallout New Vegas) ====
GAME_ID = 'Fallout New Vegas'
GAME_TITLE = 'Fallout: New Vegas'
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
        for i in range(count):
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


def _load_bdd_dicts(db_path: Path, need=('exact', 'gcn', 'terms')):
    """Load (and memoize) lookup maps from bdd.sqlite.

    `need` limits which maps are built: prepare only needs exact/gcn,
    slice-glossary only needs terms.
    """
    _ensure_db(db_path)
    if not db_path.exists():
        return {}, {}, {}
    mtime = db_path.stat().st_mtime
    cache_key = (str(db_path.resolve()), mtime, tuple(sorted(need)))
    if cache_key in _BDD_CACHE:
        return _BDD_CACHE[cache_key]

    exact, gcn, term_map = {}, {}, {}
    term_exclude = DIAL_TEXT_FIELDS | INFO_TEXT_FIELDS | SCRIPT_FIELDS | BOOK_TEXT_FIELDS | QUEST_TEXT_FIELDS
    conn = sqlite3.connect(str(db_path))
    cur = conn.cursor()
    for g, c, ed, on, trad in cur.execute('SELECT grup, champ, edid, orig_norm, trad FROM bdd'):
        if has_forbidden(trad):
            continue
        if 'exact' in need:
            exact.setdefault((g, c, ed, on), trad)
        if 'gcn' in need:
            gcn.setdefault((g, c, on), trad)
        if 'terms' in need and (g, c) not in term_exclude and 3 <= len(on) <= 55:
            term_map.setdefault(on.lower(), (on, trad.replace('~', ''), g))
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
    if backup.exists() and manifest_path.exists():
        prev_mod = json.loads(manifest_path.read_text(encoding='utf-8')).get('mod_xml')
        if prev_mod and Path(prev_mod).resolve() != mod_path.resolve():
            sys.exit(f'ABORTED: {work_dir} was prepared for {prev_mod}, not {mod_path}. Use a separate --work dir.')
    if not backup.exists():
        shutil.copy2(mod_path, backup)

    raw = backup.read_bytes()
    has_bom = raw.startswith(b'\xef\xbb\xbf')
    has_crlf = b'\r\n' in raw
    try:
        esps = ET.parse(backup).getroot().findall('ESP')
    except ET.ParseError as ex:
        sys.exit(f'ERROR: XML is truncated or malformed! ({ex}) Re-export from ESP-ESM Translator.')

    bdd_exact, bdd_gcn, _ = _load_bdd_dicts(Path(args.db), need=('exact', 'gcn'))
    tm_path = Path(args.tm) if getattr(args, 'tm', None) else REPO_DIR / 'data' / 'tm.sqlite'
    tm = _load_tm(tm_path)
    tm_auto, tm_skipped = {}, 0

    q_titles = {e.findtext('ID'): (e.findtext('ORIGINAL') or '') for e in esps if e.findtext('GRUP') == 'QUST' and e.findtext('CHAMP') == QUEST_TITLE_CHAMP}
    b_titles = {e.findtext('ID'): (e.findtext('ORIGINAL') or '') for e in esps if e.findtext('GRUP') == 'BOOK' and e.findtext('CHAMP') == BOOK_TITLE_CHAMP}

    bdd_auto = {}
    status_issues = []
    ent_items, scpt_items, qcnam_items, book_items = [], [], [], []
    seen_books = {}
    seen_info = {}
    dups_map = {}

    # First pass: entities, scripts, quests, books and STATUS=80/98/99 issues.
    for i, e in enumerate(esps):
        g, c, s = e.findtext('GRUP') or '', e.findtext('CHAMP') or '', e.findtext('STATUS') or ''
        ed = e.findtext('EDID') or ''
        o = e.findtext('ORIGINAL') or ''
        t = e.findtext('TRADUIT') or ''
        on = norm_text(o)

        if s in ('80', '98', '99'):
            bad = (
                s == '80'
                or (not t.strip() and not (g == 'DIAL' and c in {x[1] for x in DIAL_TEXT_FIELDS} and ed in INTERNAL_EMPTY_DIALS))
                or (' !' in t or ' ?' in t or 'Begr' in t)
                or bool(has_forbidden(t))
            )
            if bad:
                status_issues.append({
                    'idx': i, 'status': s, 'grup': g, 'champ': c, 'edid': ed,
                    'orig': o, 'trad': t, 'comm': strip_noisy_comm(e.findtext('COMMENTAIRE') or '')
                })
            continue

        if s != '0' or g == 'TES4' or (g, c) in SKIP_FIELDS:
            continue

        hit = bdd_exact.get((g, c, ed, on))
        if not hit:
            hit = bdd_gcn.get((g, c, on))
        if hit:
            bdd_auto[str(i)] = hit
            continue

        tm_hit = tm.get((g, c, on)) if tm else None
        if tm_hit:
            if (g, c) in INFO_TEXT_FIELDS and _tm_unsafe(tm_hit):
                tm_skipped += 1
            else:
                tm_auto[str(i)] = tm_hit
                continue

        comm_clean = strip_noisy_comm(e.findtext('COMMENTAIRE') or '')
        if (g, c) in SCRIPT_FIELDS:
            scpt_items.append({'idx': i, 'grup': g, 'champ': c, 'edid': ed, 'orig': o, 'comm': comm_clean})
        elif (g, c) in BOOK_TEXT_FIELDS:
            if on in seen_books:
                dups_map[str(i)] = str(seen_books[on])
            else:
                seen_books[on] = i
                book_items.append({'idx': i, 'edid': ed, 'title': b_titles.get(e.findtext('ID'), ''), 'words': len(o.split()), 'orig': o})
        elif (g, c) in QUEST_TEXT_FIELDS:
            qcnam_items.append({'idx': i, 'edid': ed, 'quest_title': q_titles.get(e.findtext('ID'), ''), 'orig': o, 'comm': comm_clean})
        elif (g, c) in DIAL_TEXT_FIELDS or (g, c) in INFO_TEXT_FIELDS:
            continue  # handled by the dialogue pass
        else:
            ent_items.append({'idx': i, 'grup': g, 'champ': c, 'edid': ed, 'orig': o, 'comm': comm_clean})

    # Second pass: dialogues grouped by quest, exact INFO deduplication.
    dial_units, cur_entries = [], []
    for i, e in enumerate(esps):
        g, c, s = e.findtext('GRUP') or '', e.findtext('CHAMP') or '', e.findtext('STATUS') or ''
        ed = e.findtext('EDID') or ''
        o = e.findtext('ORIGINAL') or ''
        if (g, c) in DIAL_TEXT_FIELDS:
            if cur_entries and any(x['translate'] for x in cur_entries):
                qs = [x['quest'] for x in cur_entries if x.get('quest')]
                dom_q = max(set(qs), key=qs.count) if qs else '(General)'
                w = sum(len(x['orig'].split()) for x in cur_entries if x['translate'])
                dial_units.append({'quest': dom_q, 'entries': cur_entries, 'words': w})
            cur_entries = [{
                'idx': i, 'grup': g, 'champ': c, 'edid': ed, 'orig': o,
                'trad': e.findtext('TRADUIT') or '', 'translate': (s == '0' and str(i) not in bdd_auto and str(i) not in tm_auto), 'quest': ''
            }]
        elif (g, c) in INFO_TEXT_FIELDS:
            comm_clean = strip_noisy_comm(e.findtext('COMMENTAIRE') or '')
            mq = re.search(r'Quest : ([^|]+)', comm_clean)
            q = mq.group(1).strip() if mq else ''
            need_tr = (s == '0' and str(i) not in bdd_auto and str(i) not in tm_auto)
            if need_tr:
                mnpc = re.search(r'NPC : ([^|]+)', comm_clean)
                spk = mnpc.group(1).strip() if mnpc else ''
                dedup_key = (spk, norm_text(o))
                if spk and len(o) > 25 and dedup_key in seen_info:
                    dups_map[str(i)] = str(seen_info[dedup_key])
                    need_tr = False
                elif spk and len(o) > 25:
                    seen_info[dedup_key] = i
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
        dom_q = max(set(qs), key=qs.count) if qs else '(General)'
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

    (out_dir / '_bdd_auto.json').write_text(json.dumps(bdd_auto, ensure_ascii=False, indent=2), encoding='utf-8')
    (out_dir / '_tm_auto.json').write_text(json.dumps(tm_auto, ensure_ascii=False, indent=2), encoding='utf-8')
    (work_dir / 'dups.json').write_text(json.dumps(dups_map, ensure_ascii=False, indent=2), encoding='utf-8')
    (work_dir / 'status_issues.json').write_text(json.dumps(status_issues, ensure_ascii=False, indent=2), encoding='utf-8')

    manifest = {
        'mod_xml': str(mod_path),
        'total_esps': len(esps),
        'bom': has_bom,
        'crlf': has_crlf,
        'bdd_auto': len(bdd_auto),
        'tm_auto': len(tm_auto),
        'tm_skipped': tm_skipped,
        'deduplicated': len(dups_map),
        'status_issues': len(status_issues),
        'chunks': {},
    }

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

    (work_dir / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
    print(f'Prepared {mod_path.name} -> {work_dir}')
    print(f"  Total ESP: {len(esps)} | Auto-BDD: {len(bdd_auto)} | Auto-TM: {len(tm_auto)} | Deduped: {len(dups_map)} | Status80/98 issues: {len(status_issues)}")
    if tm_skipped:
        print(f'  TM skipped for gendered INFO text: {tm_skipped}')
    if book_refs:
        print(f'  Vanilla BDD book refs (see chunks/books_*_1c_refs.json): {len(book_refs)}')
    done_chunks = 0
    for k, v in manifest['chunks'].items():
        done = (out_dir / f'{k}.json').exists() and (out_dir / f'{k}.json').stat().st_size > 2
        if done:
            done_chunks += 1
        mark = '[DONE]' if done else '[TODO]'
        print(f"  chunk {k:12}: {v['count']:4} entries ({v['words']:,} words) {mark}")
    if done_chunks:
        print(f"  Resume: {done_chunks}/{len(manifest['chunks'])} chunks done, {len(manifest['chunks']) - done_chunks} remaining")


# ============================================================================
# 4. build-glossary
# ============================================================================
def cmd_build_glossary(args):
    work_dir = Path(args.work)
    out_dir = work_dir / 'out'
    esps = ET.parse(work_dir / 'orig_backup.xml').getroot().findall('ESP')

    tr_map = {}
    for p in [out_dir / '_bdd_auto.json'] + sorted(out_dir.glob('ent_*.json')):
        if p.exists():
            data = json.loads(p.read_text(encoding='utf-8'))
            if isinstance(data, dict):
                tr_map.update(data)

    glossary = {}
    excluded = BOOK_TEXT_FIELDS | QUEST_TEXT_FIELDS | SCRIPT_FIELDS
    for i, e in enumerate(esps):
        k = str(i)
        g, c = e.findtext('GRUP') or '', e.findtext('CHAMP') or ''
        if g in ENTITY_GROUPS and (g, c) not in excluded:
            ru = tr_map.get(k) or e.findtext('TRADUIT') or ''
            orig = (e.findtext('ORIGINAL') or '').strip()
            if orig and ru.strip() and 2 <= len(orig) <= 70:
                comm = e.findtext('COMMENTAIRE') or ''
                sex = 'М' if 'Sex : Мужчина' in comm else ('Ж' if 'Sex : Женщина' in comm else '')
                glossary[orig.lower()] = {'orig': orig, 'ru': ru.strip(), 'grup': g, 'sex': sex}

    (work_dir / 'glossary.json').write_text(json.dumps(glossary, ensure_ascii=False, indent=2), encoding='utf-8')
    md = ['# Mod Master Glossary\n']
    for item in sorted(glossary.values(), key=lambda x: (x['grup'], x['orig'])):
        sx = f" [{item['sex']}]" if item['sex'] else ''
        md.append(f"- [{item['grup']}] {item['orig']}{sx} -> {item['ru']}")
    (work_dir / 'GLOSSARY.md').write_text('\n'.join(md) + '\n', encoding='utf-8')
    print(f'Built glossary.json & GLOSSARY.md with {len(glossary)} locked terms.')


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
# 6. tm-import
# ============================================================================
def _load_tm(db_path: Path) -> dict:
    if not db_path.exists():
        return {}
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute('SELECT grup, champ, orig_norm, trad FROM tm').fetchall()
    except sqlite3.OperationalError:
        rows = []
    finally:
        conn.close()
    return {(g, c, o): t for g, c, o, t in rows}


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
def _load_all_outputs(work_dir: Path):
    out_dir = work_dir / 'out'
    merged = {}
    for p in sorted(out_dir.glob('*.json')):
        try:
            data = json.loads(p.read_text(encoding='utf-8'))
        except json.JSONDecodeError:
            continue
        if not isinstance(data, dict):
            continue
        for k, v in data.items():
            try:
                merged[int(k)] = v
            except (TypeError, ValueError):
                continue
    dups_file = work_dir / 'dups.json'
    if dups_file.exists():
        for dup_k, prim_k in json.loads(dups_file.read_text(encoding='utf-8')).items():
            if int(prim_k) in merged:
                merged[int(dup_k)] = merged[int(prim_k)]
    return merged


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
    vy_pat = re.compile(r'\b(вы|вас|вам|вами|ваш\w*)\b', re.I)

    for i, e in enumerate(esps):
        g, c, s = e.findtext('GRUP') or '', e.findtext('CHAMP') or '', e.findtext('STATUS') or ''
        ed = e.findtext('EDID') or ''
        o = e.findtext('ORIGINAL') or ''
        t = merged.get(i, e.findtext('TRADUIT') or '')

        if s == '-1' or g == 'TES4' or (g, c) in SKIP_FIELDS:
            continue

        if s == '80' and i not in merged:
            unreviewed_80.append((i, g, c, ed, t[:70]))

        if not t.strip():
            if g == 'DIAL' and (g, c) in DIAL_TEXT_FIELDS and ed in INTERNAL_EMPTY_DIALS:
                continue
            missing.append((i, g, c, ed, o[:60]))
            continue

        if has_forbidden(t):
            glyph_err.append((i, g, c, has_forbidden(t), t[:80]))
        try:
            t.encode('cp1251')
        except UnicodeEncodeError as ex:
            cp_err.append((i, g, c, str(ex)))
        if c != 'SCTX' and (g, c) not in BOOK_TEXT_FIELDS and (' !' in t or ' ?' in t):
            space_err.append((i, g, c, t[:80]))
        if i in merged and ((g, c) in BOOK_TEXT_FIELDS or TAG_CHECK_ALL):
            ot, tt = _tag_tokens(o), _tag_tokens(t)
            if ot != tt:
                tag_err.append((i, ed, dict(ot - tt), dict(tt - ot)))
        if i in merged and g in ('DIAL', 'INFO') and vy_pat.search(t):
            vy_err.append((i, g, t[:100]))
        if i in merged and g in ('INFO', 'QUST', 'DIAL'):
            eff_g = 'DIAL' if (g == 'INFO' and c == 'RNAM') else g
            for kind, hit in _gender_issues(t, eff_g, e.findtext('COMMENTAIRE') or ''):
                ya_err.append((i, g, c, kind, hit))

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
    return esps, merged, (missing, glyph_err, cp_err, space_err, tag_err, unreviewed_80)


def cmd_audit(args):
    run_audit(Path(args.work))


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
    work_dir = Path(args.work)
    mod_path = Path(args.mod_xml)
    manifest_path = work_dir / 'manifest.json'
    if manifest_path.exists():
        expected_mod = json.loads(manifest_path.read_text(encoding='utf-8')).get('mod_xml')
        if expected_mod and Path(expected_mod).resolve() != mod_path.resolve() and not args.force:
            sys.exit(f'ABORTED: {work_dir} was prepared for {expected_mod}, not {mod_path} (pass --force to override).')
    esps, merged, (missing, glyph_err, cp_err, space_err, tag_err, unreviewed_80) = run_audit(work_dir)
    if (missing or glyph_err or cp_err or space_err or tag_err or unreviewed_80) and not args.force:
        sys.exit('ABORTED: Fix audit errors first (or pass --force).')

    backup = work_dir / 'orig_backup.xml'
    raw_bytes = backup.read_bytes()
    has_bom = raw_bytes.startswith(b'\xef\xbb\xbf')
    raw = raw_bytes.decode('utf-8-sig')
    matches = list(re.finditer(r'[ \t]*<ESP>.*?</ESP>', raw, flags=re.S))
    assert len(matches) == len(esps)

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
            assert nt == 1
            nb, ns = stat_pat.subn(f'<STATUS>{target_status}</STATUS>', nb, count=1)
            assert ns == 1
            out_parts.append(nb)
            updated += 1
        else:
            out_parts.append(block)
        last_pos = m.end()
    out_parts.append(raw[last_pos:])

    out_bytes = (b'\xef\xbb\xbf' if has_bom else b'') + ''.join(out_parts).encode('utf-8')
    tmp_path = mod_path.with_suffix(mod_path.suffix + '.tmp')
    try:
        tmp_path.write_bytes(out_bytes)
        new_esps = ET.parse(tmp_path).getroot().findall('ESP')
        assert len(new_esps) == len(esps)
        preserved = ['GRUP', 'ID', 'FORMID', 'EDID', 'CHAMP', 'ORIGINAL', 'PERSO', 'INDEX', 'IDSTEXTE', 'COMMENTAIRE', 'ICON']
        for i, (oe, ne) in enumerate(zip(esps, new_esps)):
            for tag in preserved:
                assert oe.findtext(tag) == ne.findtext(tag), f'Tag {tag} mutated at {i}!'
        os.replace(tmp_path, mod_path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink()
        raise
    print(f'SUCCESS: Wrote {mod_path} ({len(out_bytes):,} bytes, updated {updated} entries -> STATUS={target_status}, BOM={has_bom})')


def main():
    p = argparse.ArgumentParser(description=f'Token-efficient {GAME_TITLE} mod translation toolkit (EET4 XML)')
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

    p7 = sub.add_parser('apply')
    p7.add_argument('mod_xml')
    p7.add_argument('--work', required=True)
    p7.add_argument('--status', type=int, default=50, help='EET4 STATUS for translated lines (default 50 = under review, NOT 99)')
    p7.add_argument('--force', action='store_true')

    args = p.parse_args()
    {
        'index-bdd': cmd_index_bdd,
        'lookup': cmd_lookup,
        'prepare': cmd_prepare,
        'build-glossary': cmd_build_glossary,
        'slice-glossary': cmd_slice_glossary,
        'slice-all': cmd_slice_all,
        'tm-import': cmd_tm_import,
        'extract-pronouns': cmd_extract_pronouns,
        'audit': cmd_audit,
        'apply': cmd_apply,
    }[args.cmd](args)


if __name__ == '__main__':
    main()
