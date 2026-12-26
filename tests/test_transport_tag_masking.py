"""Regression test: transport.protect_text masks real tags, not dialogue sound/stage cues."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from translator.transport import protect_text, restore_text


class TestTransportTagMasking(unittest.TestCase):
    def test_sound_cues_and_comparisons_not_masked(self) -> None:
        for cue in ('<meow>', '<trill>', '<purr>', '<sigh>', '<laughs>', '<coughs>'):
            masked, markers = protect_text(cue)
            self.assertEqual(masked, cue, f'{cue} should remain translatable')
            self.assertEqual(markers, [])

        expr = 'if a < b and c > d'
        masked, markers = protect_text(expr)
        self.assertEqual(masked, expr)
        self.assertEqual(markers, [])

    def test_real_html_and_engine_tags_remain_masked(self) -> None:
        samples = [
            '<BR>',
            '<br/>',
            '<FONT face=1>Hello</FONT>',
            '<IMG src="Book/fancy_font/a.dds" width=64 height=64>Once',
            '<Alias=Speaker> says hi',
            '<Global=MyCount> items',
            'Deals <mag> damage for <dur> sec in <area> ft',
            'Page 1<pagebreak>Page 2',
        ]
        for s in samples:
            masked, markers = protect_text(s)
            self.assertTrue(len(markers) >= 1, f'Expected marker for {s!r}')
            restored, errs = restore_text(masked, markers, s)
            self.assertEqual(errs, [], f'Errors for {s!r}: {errs}')
            self.assertEqual(restored, s)

    def test_mixed_cue_and_real_tag(self) -> None:
        s = '<meow><br>Hello %PCName!'
        masked, markers = protect_text(s)
        self.assertIn('<meow>', masked)
        self.assertEqual(len(markers), 2)
        restored, errs = restore_text(masked, markers, s)
        self.assertEqual(errs, [])
        self.assertEqual(restored, s)


    def test_paired_plugin_xml_tags_both_masked(self) -> None:
        s = '<CSEBlock><CSECaretPos>hello</CSECaretPos></CSEBlock>'
        masked, markers = protect_text(s)
        self.assertEqual(len(markers), 4)
        self.assertNotIn('<CSEBlock>', masked)
        self.assertNotIn('</CSEBlock>', masked)
        restored, errs = restore_text(masked, markers, s)
        self.assertEqual(errs, [])
        self.assertEqual(restored, s)

if __name__ == '__main__':
    unittest.main()
