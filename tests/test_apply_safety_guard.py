"""Regression test: apply must require --output or explicit --in-place."""
from __future__ import annotations

import hashlib
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

REPO = Path(__file__).resolve().parents[1]


class TestApplySafetyGuard(unittest.TestCase):
    def test_apply_requires_output_or_in_place(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            xml = root / 'mod.xml'
            xml.write_text(
                '<?xml version="1.0" encoding="UTF-8"?>\n'
                '<DocumentElement><ESP><GRUP>INFO</GRUP><ID>0001</ID><EDID>e1</EDID>'
                '<CHAMP>NAM1</CHAMP><INDEX>0</INDEX><STATUS>0</STATUS>'
                '<ORIGINAL>Hello.</ORIGINAL><TRADUIT></TRADUIT></ESP></DocumentElement>\n',
                encoding='utf-8',
            )
            before_sha = hashlib.sha256(xml.read_bytes()).hexdigest()
            work = root / 'work'

            no_flag = subprocess.run(
                [sys.executable, str(REPO / 'eet_tool.py'), 'apply', str(xml), '--work', str(work)],
                capture_output=True,
                text=True,
                encoding='utf-8',
            )
            self.assertEqual(no_flag.returncode, 2, no_flag.stderr)
            self.assertIn('--output', no_flag.stderr)
            self.assertIn('--in-place', no_flag.stderr)
            self.assertEqual(hashlib.sha256(xml.read_bytes()).hexdigest(), before_sha)

            both_flags = subprocess.run(
                [
                    sys.executable, str(REPO / 'eet_tool.py'), 'apply', str(xml),
                    '--work', str(work), '--output', str(root / 'out.xml'), '--in-place',
                ],
                capture_output=True,
                text=True,
                encoding='utf-8',
            )
            self.assertEqual(both_flags.returncode, 2, both_flags.stderr)
            self.assertIn('cannot combine', both_flags.stderr)
            self.assertEqual(hashlib.sha256(xml.read_bytes()).hexdigest(), before_sha)


if __name__ == '__main__':
    unittest.main()
