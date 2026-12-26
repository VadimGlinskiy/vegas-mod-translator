"""Tests for U03 (mandatory validation), U04 (update-preview CLI), and U05 (update CLI)."""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from translator.mod_update import (
    ModRecord,
    carry_over_translations,
    diff_mod_versions,
)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_eet_xml(path: Path, records: list[dict[str, str]]) -> None:
    lines = ['<?xml version="1.0" encoding="UTF-8"?>', '<DocumentElement>']
    for r in records:
        lines.append('<ESP>')
        for tag in ('EDID', 'ID', 'GRUP', 'CHAMP', 'INDEX', 'STATUS', 'COMMENTAIRE', 'ORIGINAL', 'TRADUIT'):
            val = (
                r.get(tag, '')
                .replace('&', '&amp;')
                .replace('<', '&lt;')
                .replace('>', '&gt;')
            )
            lines.append(f'<{tag}>{val}</{tag}>')
        lines.append('</ESP>')
    lines.append('</DocumentElement>')
    path.write_text('\n'.join(lines) + '\n', encoding='utf-8')


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(REPO / 'eet_tool.py'), *args],
        cwd=str(REPO),
        capture_output=True,
        text=True,
        encoding='utf-8',
    )


class TestU03MandatoryValidation(unittest.TestCase):
    def _pair(self, orig: str, old_trad: str, *, grup: str = 'INFO', champ: str = 'NAM1', new_trad: str = ''):
        old_r = ModRecord(0, grup, '00000100', 'e1', champ, '0', orig, translation=old_trad)
        new_r = ModRecord(0, grup, '00000100', 'e1', champ, '0', orig, translation=new_trad)
        return diff_mod_versions([old_r], [new_r])

    def test_no_validator_rejects_lost_added_and_reordered_placeholders(self) -> None:
        # Lost placeholder
        r_lost = carry_over_translations(self._pair('Hello %s', 'Привет'))
        self.assertEqual(r_lost.applied, {})
        self.assertEqual(r_lost.rejected_validation[0]['new_idx'], 0)
        self.assertEqual(r_lost.rejected_validation[0]['reason'], 'placeholder_mismatch')

        # Added placeholder
        r_add = carry_over_translations(self._pair('Hello', 'Привет %s'))
        self.assertEqual(r_add.applied, {})
        self.assertEqual(r_add.rejected_validation[0]['reason'], 'placeholder_mismatch')

        # Reordered typed placeholders
        r_ord = carry_over_translations(self._pair('%s has %d gold', '%d золота у %s'))
        self.assertEqual(r_ord.applied, {})
        self.assertEqual(r_ord.rejected_validation[0]['reason'], 'placeholder_order_mismatch')

        # Valid translation passes
        r_ok = carry_over_translations(self._pair('%s has %d gold', '%s имеет %d золота'))
        self.assertEqual(r_ok.applied, {0: '%s имеет %d золота'})

    def test_no_validator_rejects_dropcap_yo_cp1251_and_marker(self) -> None:
        orig_book = '<IMG src="Book/fancy_font/a.dds" width=64 height=64>nce upon a time.'
        # Missing dropcap
        r_dc_miss = carry_over_translations(self._pair(orig_book, 'Однажды давным-давно.', grup='BOOK', champ='DESC'))
        self.assertEqual(r_dc_miss.applied, {})
        self.assertIn('book_dropcap_mismatch', r_dc_miss.rejected_validation[0]['errors'])

        # Unlocalized English dropcap
        r_dc_eng = carry_over_translations(self._pair(orig_book, '<IMG src="Book/fancy_font/a.dds" width=64 height=64>днажды.', grup='BOOK', champ='DESC'))
        self.assertEqual(r_dc_eng.applied, {})
        self.assertIn('book_dropcap_unlocalized', r_dc_eng.rejected_validation[0]['errors'])

        # Proper Russian dropcap passes
        r_dc_ok = carry_over_translations(self._pair(orig_book, '<IMG src="Book_rus/fancy_font/r_14.dds" width=72 height=64>днажды.', grup='BOOK', champ='DESC'))
        self.assertEqual(len(r_dc_ok.applied), 1)

        # Forbidden yo
        r_yo = carry_over_translations(self._pair('Tree', 'Елка ёлка'))
        self.assertEqual(r_yo.applied, {})
        self.assertIn('forbidden_yo', r_yo.rejected_validation[0]['errors'])

        # Non-cp1251 symbol
        r_cp = carry_over_translations(self._pair('Sword', 'Меч ★'))
        self.assertEqual(r_cp.applied, {})
        self.assertTrue(any('cp1251_encoding' in e for e in r_cp.rejected_validation[0]['errors']))

        # Leftover transport marker
        r_mk = carry_over_translations(self._pair('Hello', 'Привет [[T0]]'))
        self.assertEqual(r_mk.applied, {})
        self.assertIn('residual_marker', r_mk.rejected_validation[0]['errors'])

    def test_validator_exception_blocks_carry_over(self) -> None:
        def _boom(_rec: ModRecord, _text: str) -> list[str]:
            raise RuntimeError('boom')

        res = carry_over_translations(self._pair('Hello', 'Привет'), validator=_boom)
        self.assertEqual(res.applied, {})
        self.assertEqual(res.rejected_validation[0]['reason'], 'validator_error:RuntimeError')
        self.assertEqual(res.rejected_validation[0]['new_idx'], 0)


class TestU04U05CliUpdate(unittest.TestCase):
    def test_update_preview_and_update_workflow(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            v1_xml = root / 'Mod_v1.xml'
            v2_xml = root / 'Mod_v2.xml'
            work_v1 = root / 'work_v1'
            work_v2 = root / 'work_v2'

            v1_records = [
                {'EDID': 'npc1', 'ID': '01000001', 'GRUP': 'NPC_', 'CHAMP': 'FULL', 'INDEX': '0', 'STATUS': '0', 'ORIGINAL': 'Guard'},
                {'EDID': 'dlg_same', 'ID': '01000010', 'GRUP': 'INFO', 'CHAMP': 'NAM1', 'INDEX': '0', 'STATUS': '0', 'COMMENTAIRE': 'NPC : Alice | Quest : Q1', 'ORIGINAL': 'Stay safe.'},
                {'EDID': 'dlg_npc_chg', 'ID': '01000011', 'GRUP': 'INFO', 'CHAMP': 'NAM1', 'INDEX': '0', 'STATUS': '0', 'COMMENTAIRE': 'NPC : Alice | Quest : Q1', 'ORIGINAL': 'Follow me.'},
                {'EDID': 'dlg_removed', 'ID': '01000012', 'GRUP': 'INFO', 'CHAMP': 'NAM1', 'INDEX': '0', 'STATUS': '0', 'COMMENTAIRE': 'NPC : Bob | Quest : Q1', 'ORIGINAL': 'Goodbye.'},
                {'EDID': 'dup_id', 'ID': '01000020', 'GRUP': 'MISC', 'CHAMP': 'FULL', 'INDEX': '0', 'STATUS': '0', 'ORIGINAL': 'Ring A'},
                {'EDID': 'dup_id', 'ID': '01000020', 'GRUP': 'MISC', 'CHAMP': 'FULL', 'INDEX': '0', 'STATUS': '0', 'ORIGINAL': 'Ring B'},
            ]
            _write_eet_xml(v1_xml, v1_records)

            prep_v1 = _run_cli('prepare', str(v1_xml), '--work', str(work_v1))
            self.assertEqual(prep_v1.returncode, 0, prep_v1.stderr)
            # Simulate completed translations in v1
            (work_v1 / 'out' / 'manual_v1.json').write_text(
                json.dumps({
                    '0': 'Стражник',
                    '1': 'Береги себя.',
                    '2': 'Идем за мной.',
                    '3': 'Прощай.',
                    '4': 'Кольцо А',
                }, ensure_ascii=False),
                encoding='utf-8',
            )

            # v2: reordered, npc changed on dlg_npc_chg, dlg_removed gone, duplicate kept, new item added, conflict on npc1
            v2_records = [
                {'EDID': 'dlg_same', 'ID': '01000010', 'GRUP': 'INFO', 'CHAMP': 'NAM1', 'INDEX': '0', 'STATUS': '0', 'COMMENTAIRE': 'NPC : Alice | Quest : Q1', 'ORIGINAL': 'Stay safe.'},
                {'EDID': 'npc1', 'ID': '01000001', 'GRUP': 'NPC_', 'CHAMP': 'FULL', 'INDEX': '0', 'STATUS': '50', 'ORIGINAL': 'Guard', 'TRADUIT': 'Охранник'},
                {'EDID': 'dlg_npc_chg', 'ID': '01000011', 'GRUP': 'INFO', 'CHAMP': 'NAM1', 'INDEX': '0', 'STATUS': '0', 'COMMENTAIRE': 'NPC : Charlie | Quest : Q1', 'ORIGINAL': 'Follow me.'},
                {'EDID': 'dup_id', 'ID': '01000020', 'GRUP': 'MISC', 'CHAMP': 'FULL', 'INDEX': '0', 'STATUS': '0', 'ORIGINAL': 'Ring A'},
                {'EDID': 'dup_id', 'ID': '01000020', 'GRUP': 'MISC', 'CHAMP': 'FULL', 'INDEX': '0', 'STATUS': '0', 'ORIGINAL': 'Ring B'},
                {'EDID': 'new_item', 'ID': '01000099', 'GRUP': 'MISC', 'CHAMP': 'FULL', 'INDEX': '0', 'STATUS': '0', 'ORIGINAL': 'Silver Cup'},
            ]
            _write_eet_xml(v2_xml, v2_records)
            v1_sha = _sha256(v1_xml)
            v2_sha = _sha256(v2_xml)

            # U04: read-only preview must NOT create work_v2 or alter input hashes
            prev = _run_cli('update-preview', str(v2_xml), '--previous-work', str(work_v1))
            self.assertEqual(prev.returncode, 0, prev.stderr)
            self.assertFalse(work_v2.exists())
            data = json.loads(prev.stdout)
            self.assertEqual(data['counts']['unchanged'], 2)
            self.assertEqual(data['counts']['changed'], 1)
            self.assertEqual(data['changed'][0]['reason'], 'speaker_changed')
            self.assertEqual(data['counts']['removed'], 1)
            self.assertEqual(data['counts']['ambiguous'], 2)
            self.assertEqual(data['counts']['new'], 1)
            self.assertEqual(data['counts']['carry_over_applied'], 1)
            self.assertEqual(data['counts']['carry_over_conflicts'], 1)

            # Reject same directory
            same = _run_cli('update', str(v2_xml), '--previous-work', str(work_v1), '--work', str(work_v1))
            self.assertEqual(same.returncode, 2)

            # Reject broken/foreign previous work
            bad_prev = _run_cli('update-preview', str(v2_xml), '--previous-work', str(root))
            self.assertEqual(bad_prev.returncode, 6)

            # U05: run update into new work_v2, verify resume is idempotent, apply --output
            upd = _run_cli('update', str(v2_xml), '--previous-work', str(work_v1), '--work', str(work_v2))
            self.assertEqual(upd.returncode, 0, upd.stderr)
            upd_data = json.loads(upd.stdout)
            self.assertEqual(upd_data['counts']['carry_over_applied'], 1)
            update_auto = json.loads((work_v2 / 'out' / '_update_auto.json').read_text(encoding='utf-8'))
            self.assertEqual(update_auto, {'0': 'Береги себя.'})

            # Conflict recorded for npc1 without overwriting 'Охранник'
            conflicts = json.loads((work_v2 / 'update_conflicts.json').read_text(encoding='utf-8'))
            self.assertEqual(len(conflicts['conflicts']), 1)
            self.assertEqual(conflicts['conflicts'][0]['new_translation'], 'Охранник')

            # Idempotent re-run (resume)
            upd2 = _run_cli('update', str(v2_xml), '--previous-work', str(work_v1), '--work', str(work_v2))
            self.assertEqual(upd2.returncode, 0, upd2.stderr)

            # progress --json works cleanly
            prog = _run_cli('progress', '--work', str(work_v2), '--json')
            self.assertEqual(prog.returncode, 0, prog.stderr)

            # Source XML hashes untouched
            self.assertEqual(_sha256(v1_xml), v1_sha)
            self.assertEqual(_sha256(v2_xml), v2_sha)


if __name__ == '__main__':
    unittest.main()
