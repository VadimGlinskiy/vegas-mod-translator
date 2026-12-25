from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from translator.transport import detect_transport_corruption, protect_text, restore_text


def run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(ROOT / "eet_tool.py"), *args],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def make_xml(records: list[dict[str, str]]) -> str:
    lines = ['<?xml version="1.0" standalone="yes"?>', "<DocumentElement>"]
    for i, rec in enumerate(records):
        lines.append("  <ESP>")
        lines.append(f"    <ID>{rec.get('id', f'010000{i:02X}')}</ID>")
        lines.append(f"    <GRUP>{rec['grup']}</GRUP>")
        lines.append(f"    <CHAMP>{rec['champ']}</CHAMP>")
        lines.append(f"    <EDID>{rec.get('edid', f'EDID{i}')}</EDID>")
        lines.append(f"    <ORIGINAL>{rec['orig']}</ORIGINAL>")
        lines.append(f"    <TRADUIT>{rec.get('trad', '')}</TRADUIT>")
        lines.append(f"    <STATUS>{rec.get('status', '0')}</STATUS>")
        if rec.get("comm"):
            lines.append(f"    <COMMENTAIRE>{rec['comm']}</COMMENTAIRE>")
        lines.append("  </ESP>")
    lines.extend(["</DocumentElement>", ""])
    return "\n".join(lines)


class Opt01ReliabilityTests(unittest.TestCase):
    def test_restore_text_rejects_unknown_markers_and_allows_literal_original(self) -> None:
        restored, errors = restore_text("[[T9]]", [])
        self.assertIsNone(restored)
        self.assertEqual(errors, ["unknown_marker:[[T9]]"])

        orig = "Literal [[T0]] and <FONT>hello</FONT>"
        masked, markers = protect_text(orig)
        self.assertIn("{{T0}}", masked)
        ok_text, ok_errors = restore_text(masked.replace("hello", "привет"), markers, original_text=orig)
        self.assertEqual(ok_errors, [])
        self.assertEqual(ok_text, "Literal [[T0]] and <FONT>привет</FONT>")

        bad_text, bad_errors = restore_text(masked + " [[P9]]", markers, original_text=orig)
        self.assertIsNone(bad_text)
        self.assertEqual(bad_errors, ["unknown_marker:[[P9]]"])

    def test_detect_transport_corruption_catches_powershell_question_marks(self) -> None:
        self.assertEqual(
            detect_transport_corruption("Hello friend", "?????? ????"),
            "transport_corruption_question_marks",
        )
        self.assertIsNone(detect_transport_corruption("What???", "Что???"))
        self.assertIsNone(detect_transport_corruption("Who are you?", "Кто ты?"))

    def test_submit_task_envelope_mismatch_corruption_warnings_and_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mod_path = root / "opt01.xml"
            work = root / "work"
            mod_path.write_text(
                make_xml([
                    {"grup": "DIAL", "champ": "FULL", "edid": "TopicA", "orig": "Greeting", "status": "50", "trad": "Приветствие"},
                    {"grup": "INFO", "champ": "NAM1", "edid": "Line1", "orig": "Hello friend.", "comm": "NPC : Bob | Sex : Male"},
                    {"grup": "INFO", "champ": "NAM1", "edid": "Line2", "orig": "Good day to you.", "comm": "NPC : Bob | Sex : Male"},
                ]),
                encoding="utf-8-sig",
            )

            prep = run_cli("prepare", str(mod_path), "--work", str(work))
            self.assertEqual(prep.returncode, 0, prep.stderr)

            nt = json.loads(run_cli("next-task", "--work", str(work)).stdout)
            tid = nt["task_id"]

            # 1) Mismatched task_id inside response envelope must fail with exit code 3
            bad_env = root / "bad_env.json"
            bad_env.write_text(
                json.dumps({"task_id": "wrong_task_id", "translations": {"1": "Привет.", "2": "Добрый день."}}, ensure_ascii=False),
                encoding="utf-8",
            )
            r_bad = run_cli("submit-task", "--work", str(work), "--task-id", tid, "--response", str(bad_env))
            self.assertEqual(r_bad.returncode, 3)
            self.assertIn("TASK MISMATCH", r_bad.stderr)

            # 2) Partial submit: key 1 has ?????? corruption (rejected), key 2 has "вы" warning (accepted)
            part_ans = root / "part_ans.json"
            part_ans.write_text(
                json.dumps({"task_id": tid, "dispatch_id": nt["dispatch_id"], "project_id": nt["project_id"], "translations": {"1": "??????", "2": "Добрый день вам."}}, ensure_ascii=False),
                encoding="utf-8",
            )
            sub_part = json.loads(run_cli("submit-task", "--work", str(work), "--task-id", tid, "--response", str(part_ans)).stdout)
            self.assertEqual(sub_part["status"], "partial")
            self.assertEqual(sub_part["accepted"], 1)
            self.assertEqual(sub_part["rejected"], 1)
            self.assertIn("transport_corruption_question_marks", sub_part["rejected_keys"]["1"])
            self.assertIn("warnings", sub_part)
            self.assertGreaterEqual(sub_part["warnings"].get("dialogue_vy", 0), 1)

            # 3) Identical re-submit of partial task is idempotent (already_partial, exit 0)
            sub_part_again = run_cli("submit-task", "--work", str(work), "--task-id", tid, "--response", str(part_ans))
            self.assertEqual(sub_part_again.returncode, 0, sub_part_again.stderr)
            self.assertEqual(json.loads(sub_part_again.stdout)["status"], "already_partial")

            # 4) Retry remaining key 1 cleanly and close chunk
            nt2 = json.loads(run_cli("next-task", "--work", str(work)).stdout)
            tid2 = nt2["task_id"]
            ok_ans = root / "ok_ans.json"
            ok_ans.write_text(
                json.dumps({"task_id": tid2, "dispatch_id": nt2["dispatch_id"], "project_id": nt2["project_id"], "translations": {"1": "Привет, друг."}}, ensure_ascii=False),
                encoding="utf-8",
            )
            sub_ok = json.loads(run_cli("submit-task", "--work", str(work), "--task-id", tid2, "--response", str(ok_ans)).stdout)
            self.assertEqual(sub_ok["status"], "closed")
            self.assertTrue(sub_ok["output_published"])

            # 5) Simulate crash before out/dial_01.json write: delete out/dial_01.json and re-submit same response
            out_file = work / "out" / "dial_01.json"
            self.assertTrue(out_file.is_file())
            out_file.unlink()
            self.assertFalse(out_file.is_file())
            sub_recover = run_cli("submit-task", "--work", str(work), "--task-id", tid2, "--response", str(ok_ans))
            self.assertEqual(sub_recover.returncode, 0, sub_recover.stderr)
            self.assertEqual(json.loads(sub_recover.stdout)["status"], "already_closed")
            self.assertTrue(out_file.is_file())


class Opt02PackingTests(unittest.TestCase):
    def test_whole_scene_packing_avoids_splits_and_persists_settings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mod_path = root / "opt02.xml"
            work = root / "work"
            mod_path.write_text(
                make_xml([
                    # Scene 1: 2 targets
                    {"grup": "DIAL", "champ": "FULL", "edid": "Sc1", "orig": "Topic One", "status": "50", "trad": "Тема 1"},
                    {"grup": "INFO", "champ": "NAM1", "edid": "Sc1", "orig": "Line 1A.", "comm": "NPC : Alice | Sex : Female"},
                    {"grup": "INFO", "champ": "NAM1", "edid": "Sc1", "orig": "Line 1B.", "comm": "NPC : Alice | Sex : Female"},
                    # Scene 2: 2 targets
                    {"grup": "DIAL", "champ": "FULL", "edid": "Sc2", "orig": "Topic Two", "status": "50", "trad": "Тема 2"},
                    {"grup": "INFO", "champ": "NAM1", "edid": "Sc2", "orig": "Line 2A.", "comm": "NPC : Bob | Sex : Male"},
                    {"grup": "INFO", "champ": "NAM1", "edid": "Sc2", "orig": "Line 2B.", "comm": "NPC : Bob | Sex : Male"},
                    # Scene 3: 2 targets (would split if naive row packing with max-rows=5, must defer whole to batch 2!)
                    {"grup": "DIAL", "champ": "FULL", "edid": "Sc3", "orig": "Topic Three", "status": "50", "trad": "Тема 3"},
                    {"grup": "INFO", "champ": "NAM1", "edid": "Sc3", "orig": "Line 3A.", "comm": "NPC : Cara | Sex : Female"},
                    {"grup": "INFO", "champ": "NAM1", "edid": "Sc3", "orig": "Line 3B.", "comm": "NPC : Cara | Sex : Female"},
                ]),
                encoding="utf-8-sig",
            )
            prep = run_cli("prepare", str(mod_path), "--work", str(work))
            self.assertEqual(prep.returncode, 0, prep.stderr)

            nt1 = json.loads(run_cli("next-task", "--work", str(work), "--pack-scenes", "--max-rows", "5").stdout)
            self.assertEqual(nt1["target_count"], 4)
            ans1 = root / "ans1.json"
            ans1.write_text(
                json.dumps({"task_id": nt1["task_id"], "dispatch_id": nt1["dispatch_id"], "project_id": nt1["project_id"], "translations": {"1": "Строка 1А.", "2": "Строка 1Б.", "3": "Строка 2А.", "4": "Строка 2Б."}}, ensure_ascii=False),
                encoding="utf-8",
            )
            sub1 = json.loads(run_cli("submit-task", "--work", str(work), "--task-id", nt1["task_id"], "--response", str(ans1)).stdout)
            self.assertEqual(sub1["status"], "closed")

            nt2 = json.loads(run_cli("next-task", "--work", str(work)).stdout)
            self.assertEqual(nt2["target_count"], 2)
            settings_file = work / "state" / "queue_settings.json"
            self.assertTrue(settings_file.is_file())
            saved = json.loads(settings_file.read_text(encoding="utf-8"))
            self.assertTrue(saved["pack_scenes"])
            self.assertEqual(saved["max_rows"], 5)


class Opt03UnifiedLoopAndSafeApplyTests(unittest.TestCase):
    def test_submit_next_inline_max_bytes_and_safe_apply_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mod_path = root / "opt03.xml"
            out_xml = root / "opt03.ru.xml"
            work = root / "work"
            mod_path.write_text(
                make_xml([
                    {"grup": "WEAP", "champ": "FULL", "edid": "W1", "orig": "Mojave Custom Repeater"},
                    {"grup": "DIAL", "champ": "FULL", "edid": "T1", "orig": "Topic One", "status": "50", "trad": "Тема 1"},
                    {"grup": "INFO", "champ": "NAM1", "edid": "T1", "orig": "Hello there, Courier.", "comm": "NPC : Ranger | Sex : Male"},
                ]),
                encoding="utf-8-sig",
            )
            orig_bytes = mod_path.read_bytes()
            prep = run_cli("prepare", str(mod_path), "--work", str(work))
            self.assertEqual(prep.returncode, 0, prep.stderr)

            # 1) next-task --inline auto embeds task_payload AND writes task_file backup
            nt1 = json.loads(run_cli("next-task", "--work", str(work), "--inline", "auto").stdout)
            self.assertEqual(nt1["state"], "ready")
            self.assertIn("task_payload", nt1)
            self.assertIn("1C Fallout: New Vegas", nt1["task_payload"]["rules"])
            self.assertTrue(Path(nt1["task_file"]).is_file())
            self.assertEqual(nt1["task_payload"]["targets"]["1"], "Mojave Custom Repeater")

            # 2) submit-task --next --inline auto with tiny --inline-max-bytes triggers inline_omitted fallback
            ans1 = root / "ans1.json"
            ans1.write_text(json.dumps({"task_id": nt1["task_id"], "dispatch_id": nt1["dispatch_id"], "project_id": nt1["project_id"], "translations": {"1": "Мохавский заказной карабин"}}, ensure_ascii=False), encoding="utf-8")
            sub1 = json.loads(run_cli(
                "submit-task", "--work", str(work), "--task-id", nt1["task_id"],
                "--response", str(ans1), "--next", "--inline", "auto", "--inline-max-bytes", "1024",
            ).stdout)
            self.assertEqual(sub1["status"], "closed")
            self.assertIn("next_task", sub1)
            nt2 = sub1["next_task"]
            self.assertEqual(nt2["state"], "ready")
            self.assertTrue(Path(nt2["task_file"]).is_file())
            if nt2.get("inline_omitted"):
                self.assertNotIn("task_payload", nt2)

            # 3) submit-task --next on final task returns next_task.state == "complete"
            ans2 = root / "ans2.json"
            ans2.write_text(json.dumps({"task_id": nt2["task_id"], "dispatch_id": nt2["dispatch_id"], "project_id": nt2["project_id"], "translations": {"1": "Привет, Курьер."}}, ensure_ascii=False), encoding="utf-8")
            sub2 = json.loads(run_cli(
                "submit-task", "--work", str(work), "--task-id", nt2["task_id"],
                "--response", str(ans2), "--next", "--inline", "auto",
            ).stdout)
            self.assertEqual(sub2["status"], "closed")
            self.assertEqual(sub2["next_task"]["state"], "complete")
            self.assertEqual(sub2["next_action"]["action"], "apply-output")

            # 4) Safe apply --output writes new XML and leaves original untouched
            app = run_cli("apply", str(mod_path), "--work", str(work), "--output", str(out_xml))
            self.assertEqual(app.returncode, 0, app.stderr)
            self.assertTrue(out_xml.is_file())
            self.assertEqual(mod_path.read_bytes(), orig_bytes)
            out_text = out_xml.read_text(encoding="utf-8-sig")
            self.assertIn("Мохавский заказной карабин", out_text)
            self.assertIn("Привет, Курьер.", out_text)
            self.assertIn("<STATUS>50</STATUS>", out_text)


class Opt04CompactAndNewVegasGlyphTests(unittest.TestCase):
    def test_compact_speakers_scenes_and_new_vegas_glyph_preservation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mod_path = root / "opt04.xml"
            work = root / "work"
            mod_path.write_text(
                make_xml([
                    {"grup": "NOTE", "champ": "TNAM", "edid": "Note1", "orig": '&lt;FONT face="3"&gt;Black horse!&lt;/FONT&gt;'},
                    {"grup": "DIAL", "champ": "FULL", "edid": "ScA", "orig": "Topic A", "status": "50", "trad": "Тема А"},
                    {"grup": "INFO", "champ": "NAM1", "edid": "ScA", "orig": "First line.", "comm": "NPC : Sunny | Sex : Female"},
                    {"grup": "INFO", "champ": "NAM1", "edid": "ScA", "orig": "Second line.", "comm": "NPC : Sunny | Sex : Female"},
                ]),
                encoding="utf-8-sig",
            )
            prep = run_cli("prepare", str(mod_path), "--work", str(work))
            self.assertEqual(prep.returncode, 0, prep.stderr)

            # 1) New Vegas has FORBIDDEN_GLYPHS = set(): ё and «» MUST be preserved while space before ! is normalized!
            nt1 = json.loads(run_cli("next-task", "--work", str(work), "--pack-scenes", "--inline", "auto").stdout)
            self.assertEqual(nt1["kind"], "book")
            ans1 = root / "ans1.json"
            ans1.write_text(
                json.dumps({"task_id": nt1["task_id"], "dispatch_id": nt1["dispatch_id"], "project_id": nt1["project_id"], "translations": {"1": "[[T0]]«Чёрная лошадь» ![[T1]]"}}, ensure_ascii=False),
                encoding="utf-8",
            )
            sub1 = json.loads(run_cli(
                "submit-task", "--work", str(work), "--task-id", nt1["task_id"],
                "--response", str(ans1), "--next", "--inline", "auto",
            ).stdout)
            self.assertEqual(sub1["status"], "closed")
            self.assertEqual(sub1["accepted"], 1)
            self.assertEqual(sub1["normalized"], 1)
            book_out = json.loads((work / "out" / "books_01.json").read_text(encoding="utf-8"))
            self.assertEqual(next(iter(book_out.values())), '<FONT face="3">«Чёрная лошадь»!</FONT>')

            # 2) Dialogue task: speakers deduplicated into speakers table, scenes grouped explicitly
            nt2 = sub1["next_task"]
            pl2 = nt2["task_payload"]
            self.assertIn("speakers", pl2)
            self.assertEqual(len(pl2["speakers"]), 1)
            self.assertIn("scenes", pl2)
            self.assertEqual(pl2["scenes"][0]["keys"], ["1", "2"])
            self.assertEqual(pl2["default_meta"], {"grup": "INFO", "champ": "NAM1"})



    def test_prepare_only_entity_skips_dialogue_and_applies_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mod_path = root / "only_ent.xml"
            work = root / "work"
            out_xml = root / "only_ent_ru.xml"
            mod_path.write_text(
                make_xml([
                    {"grup": "WEAP", "champ": "FULL", "edid": "W1", "orig": "Arcane Frostblade of Zylor"},
                    {"grup": "DIAL", "champ": "FULL", "edid": "T1", "orig": "Greeting", "status": "50", "trad": "Приветствие"},
                    {"grup": "INFO", "champ": "NAM1", "edid": "T1", "orig": "Leave me alone.", "comm": "NPC : Guard | Sex : Male"},
                ]),
                encoding="utf-8-sig",
            )
            prep = run_cli("prepare", str(mod_path), "--work", str(work), "--only", "entity")
            self.assertEqual(prep.returncode, 0, prep.stderr)
            self.assertIn("Scope (--only): entity", prep.stdout)

            nt1 = json.loads(run_cli("next-task", "--work", str(work), "--inline", "auto").stdout)
            self.assertEqual(nt1["kind"], "entity")
            self.assertEqual(nt1["target_count"], 1)

            ans1 = root / "ans1.json"
            ans1.write_text(json.dumps({"task_id": nt1["task_id"], "dispatch_id": nt1["dispatch_id"], "project_id": nt1["project_id"], "translations": {"1": "Магический клинок Зилора"}}, ensure_ascii=False), encoding="utf-8")
            sub1 = json.loads(run_cli(
                "submit-task", "--work", str(work), "--task-id", nt1["task_id"],
                "--response", str(ans1), "--next", "--inline", "auto",
            ).stdout)
            self.assertEqual(sub1["status"], "closed")
            self.assertEqual(sub1["next_task"]["state"], "complete")

            app = run_cli("apply", str(mod_path), "--work", str(work), "--output", str(out_xml))
            self.assertEqual(app.returncode, 0, app.stderr)
            out_text = out_xml.read_text(encoding="utf-8-sig")
            self.assertIn("<TRADUIT>Магический клинок Зилора</TRADUIT>", out_text)
            self.assertIn("<ORIGINAL>Leave me alone.</ORIGINAL>\n    <TRADUIT></TRADUIT>\n    <STATUS>0</STATUS>", out_text)


if __name__ == "__main__":
    unittest.main()
