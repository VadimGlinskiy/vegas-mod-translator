from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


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
        lines.append("  </ESP>")
    lines.extend(["</DocumentElement>", ""])
    return "\n".join(lines)


class P02ConflictSafeRecoveryTests(unittest.TestCase):
    def test_missing_out_recovered_and_manual_edit_preserved_with_conflict_stop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mod = root / "p02.xml"
            work = root / "work"
            out_xml = root / "p02_ru.xml"
            mod.write_text(
                make_xml([
                    {"grup": "WEAP", "champ": "FULL", "edid": "W1", "orig": "Frostblade of Zylor"},
                ]),
                encoding="utf-8-sig",
            )
            self.assertEqual(run_cli("prepare", str(mod), "--work", str(work)).returncode, 0)
            nt_res = run_cli("next-task", "--work", str(work))
            self.assertEqual(nt_res.returncode, 0, nt_res.stderr)
            nt = json.loads(nt_res.stdout)
            ans = root / "ans.json"
            ans.write_text(
                json.dumps(
                    {
                        "task_id": nt["task_id"],
                        "dispatch_id": nt["dispatch_id"],
                        "project_id": nt["project_id"],
                        "translations": {"1": "Клинок Зилора"},
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            sub = json.loads(run_cli("submit-task", "--work", str(work), "--task-id", nt["task_id"], "--response", str(ans)).stdout)
            self.assertEqual(sub["status"], "closed")
            ent_out = work / "out" / "ent_01.json"
            self.assertTrue(ent_out.is_file())

            # 1) Simulate crash between DB commit and out/ publish: delete out/ent_01.json -> next-task recovers it!
            ent_out.unlink()
            nt_resume = json.loads(run_cli("next-task", "--work", str(work)).stdout)
            self.assertEqual(nt_resume["state"], "complete")
            self.assertTrue(ent_out.is_file())
            self.assertEqual(json.loads(ent_out.read_text(encoding="utf-8")), {"0": "Клинок Зилора"})

            # 2) Simulate manual edit to out/ent_01.json -> resubmit & apply must keep manual edit, save DB copy outside out/, and block!
            ent_out.write_text(json.dumps({"0": "Морозный клинок Зилора (ручная правка)"}, ensure_ascii=False), encoding="utf-8")
            sub_again = json.loads(run_cli("submit-task", "--work", str(work), "--task-id", nt["task_id"], "--response", str(ans)).stdout)
            self.assertEqual(sub_again["status"], "already_closed")
            self.assertIn("conflict", sub_again)
            # Manual edit in out/ MUST remain untouched!
            self.assertEqual(
                json.loads(ent_out.read_text(encoding="utf-8")),
                {"0": "Морозный клинок Зилора (ручная правка)"},
            )
            db_copy = Path(sub_again["conflict"]["db_copy"])
            self.assertTrue(db_copy.is_file())
            self.assertNotIn((work / "out").resolve(), db_copy.resolve().parents)
            self.assertEqual(json.loads(db_copy.read_text(encoding="utf-8")), {"0": "Клинок Зилора"})

            # Assembly must be stopped while conflict exists!
            ap = run_cli("apply", str(mod), "--work", str(work), "--output", str(out_xml))
            self.assertNotEqual(ap.returncode, 0)
            self.assertIn("output conflict", ap.stderr.lower() + ap.stdout.lower())
            self.assertFalse(out_xml.exists())


class P03DispatchAndProjectBindingTests(unittest.TestCase):
    def test_cross_mod_substitution_rejected_and_idempotent_resubmit_keeps_next_task(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mod_a, work_a = root / "mod_a.xml", root / "work_a"
            mod_b, work_b = root / "mod_b.xml", root / "work_b"
            mod_a.write_text(
                make_xml([
                    {"grup": "WEAP", "champ": "FULL", "edid": "W1", "orig": "Frostblade of Zylor"},
                    {"grup": "BOOK", "champ": "DESC", "edid": "B1", "orig": "Short note from Mod A."},
                ]),
                encoding="utf-8-sig",
            )
            mod_b.write_text(
                make_xml([
                    {"grup": "WEAP", "champ": "FULL", "edid": "W1", "orig": "Sunblade of Korin"},
                ]),
                encoding="utf-8-sig",
            )
            self.assertEqual(run_cli("prepare", str(mod_a), "--work", str(work_a)).returncode, 0)
            self.assertEqual(run_cli("prepare", str(mod_b), "--work", str(work_b)).returncode, 0)

            nt_a = json.loads(run_cli("next-task", "--work", str(work_a)).stdout)
            nt_b = json.loads(run_cli("next-task", "--work", str(work_b)).stdout)
            # Both have identical task_id ent_01_t0001 and key "1", but different project_id & dispatch_id!
            self.assertEqual(nt_a["task_id"], nt_b["task_id"])
            self.assertNotEqual(nt_a["project_id"], nt_b["project_id"])
            self.assertNotEqual(nt_a["dispatch_id"], nt_b["dispatch_id"])

            ans_a = root / "ans_a.json"
            ans_a.write_text(
                json.dumps(
                    {
                        "task_id": nt_a["task_id"],
                        "dispatch_id": nt_a["dispatch_id"],
                        "project_id": nt_a["project_id"],
                        "translations": {"1": "Клинок Зилора"},
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            # Cross-mod submission MUST be rejected!
            bad_sub = run_cli("submit-task", "--work", str(work_b), "--task-id", nt_b["task_id"], "--response", str(ans_a))
            self.assertEqual(bad_sub.returncode, 3)
            self.assertIn("TASK MISMATCH", bad_sub.stderr)

            # Flat answer without dispatch_id MUST be rejected for newly issued task!
            flat_ans = root / "flat.json"
            flat_ans.write_text(json.dumps({"1": "Клинок Корина"}, ensure_ascii=False), encoding="utf-8")
            bad_flat = run_cli("submit-task", "--work", str(work_b), "--task-id", nt_b["task_id"], "--response", str(flat_ans))
            self.assertEqual(bad_flat.returncode, 3)

            # Valid submit with --next on Mod A, then identical resubmit with --next does NOT skip the next task!
            sub1 = json.loads(run_cli("submit-task", "--work", str(work_a), "--task-id", nt_a["task_id"], "--response", str(ans_a), "--next").stdout)
            self.assertEqual(sub1["status"], "closed")
            self.assertEqual(sub1["accepted"], 1)
            next_id_1 = sub1["next_task"]["task_id"]

            sub2 = json.loads(run_cli("submit-task", "--work", str(work_a), "--task-id", nt_a["task_id"], "--response", str(ans_a), "--next").stdout)
            self.assertEqual(sub2["status"], "already_closed")
            self.assertEqual(sub2["accepted"], 0)
            self.assertEqual(sub2["next_task"]["task_id"], next_id_1)

    def test_legacy_task_without_dispatch_id_accepts_old_flat_format(self) -> None:
        import sqlite3
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mod, work = root / "leg.xml", root / "work"
            mod.write_text(
                make_xml([{"grup": "WEAP", "champ": "FULL", "edid": "W1", "orig": "Arcane Mace of Krel"}]),
                encoding="utf-8-sig",
            )
            self.assertEqual(run_cli("prepare", str(mod), "--work", str(work)).returncode, 0)
            nt_res = run_cli("next-task", "--work", str(work))
            self.assertEqual(nt_res.returncode, 0, nt_res.stderr)
            nt = json.loads(nt_res.stdout)
            # Simulate pre-P0.3 legacy task with dispatch_id = NULL in SQLite
            conn = sqlite3.connect(str(work / "state" / "project.sqlite"))
            with conn:
                conn.execute("UPDATE tasks SET dispatch_id = NULL WHERE task_id = ?", (nt["task_id"],))
            conn.close()
            flat = root / "legacy_ans.json"
            flat.write_text(json.dumps({"1": "Булава Крела"}, ensure_ascii=False), encoding="utf-8")
            sub = json.loads(run_cli("submit-task", "--work", str(work), "--task-id", nt["task_id"], "--response", str(flat)).stdout)
            self.assertEqual(sub["status"], "closed")
            self.assertEqual(sub["accepted"], 1)


class P11ExactInlineUtf8BoundaryTests(unittest.TestCase):
    def test_exact_8191_8192_8193_utf8_cyrillic_boundary_for_next_and_submit_next(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mod, work = root / "p11.xml", root / "work"
            # Cyrillic text (2 bytes per char in UTF-8) inside targets so we test multi-byte UTF-8 boundary
            cyr_text = "Проверка кириллицы " + ("АБВГДЕЖЗ " * 80)
            mod.write_text(
                make_xml([
                    {"grup": "WEAP", "champ": "FULL", "edid": "W1", "orig": "Frostblade of Zylor"},
                    {"grup": "BOOK", "champ": "DESC", "edid": "B1", "orig": cyr_text},
                ]),
                encoding="utf-8-sig",
            )
            self.assertEqual(run_cli("prepare", str(mod), "--work", str(work)).returncode, 0)

            # 1) Measure exact UTF-8 byte length of next-task --inline always (including trailing \n)
            nt_always = run_cli("next-task", "--work", str(work), "--inline", "always")
            self.assertEqual(nt_always.returncode, 0)
            exact_bytes = len((nt_always.stdout.rstrip("\r\n") + "\n").encode("utf-8"))
            nt_obj = json.loads(nt_always.stdout)

            # At exact_bytes -> inline included; at exact_bytes - 1 -> inline omitted; idempotent same task_id!
            nt_fit = run_cli("next-task", "--work", str(work), "--inline", "auto", "--inline-max-bytes", str(exact_bytes))
            self.assertIn("task_payload", json.loads(nt_fit.stdout))
            self.assertLessEqual(len((nt_fit.stdout.rstrip("\r\n") + "\n").encode("utf-8")), exact_bytes)

            nt_over = run_cli("next-task", "--work", str(work), "--inline", "auto", "--inline-max-bytes", str(exact_bytes - 1))
            nt_over_obj = json.loads(nt_over.stdout)
            self.assertNotIn("task_payload", nt_over_obj)
            self.assertTrue(nt_over_obj.get("inline_omitted"))
            self.assertEqual(nt_over_obj["task_id"], nt_obj["task_id"])

            # 2) Submit task 1 with --next and test exact 8191 / 8192 / 8193 boundary with Cyrillic on task 2!
            ans1 = root / "ans1.json"
            ans1.write_text(
                json.dumps(
                    {
                        "task_id": nt_obj["task_id"],
                        "dispatch_id": nt_obj["dispatch_id"],
                        "project_id": nt_obj["project_id"],
                        "translations": {"1": "Клинок Зилора"},
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            sub_always = run_cli(
                "submit-task", "--work", str(work), "--task-id", nt_obj["task_id"],
                "--response", str(ans1), "--next", "--inline", "always",
            )
            self.assertEqual(sub_always.returncode, 0, sub_always.stderr)
            exact_sub_bytes = len((sub_always.stdout.rstrip("\r\n") + "\n").encode("utf-8"))
            self.assertIn("task_payload", json.loads(sub_always.stdout)["next_task"])

            # Re-submit identical answer with exact limit vs limit - 1 (tests exact UTF-8 byte boundary for submit-task --next!)
            sub_fit = run_cli(
                "submit-task", "--work", str(work), "--task-id", nt_obj["task_id"],
                "--response", str(ans1), "--next", "--inline", "auto", "--inline-max-bytes", str(exact_sub_bytes),
            )
            sub_fit_obj = json.loads(sub_fit.stdout)
            # Note: status is 'already_closed' (slightly longer than 'closed'), so re-measure on already_closed!
            sub_ac_always = run_cli(
                "submit-task", "--work", str(work), "--task-id", nt_obj["task_id"],
                "--response", str(ans1), "--next", "--inline", "always",
            )
            ac_bytes = len((sub_ac_always.stdout.rstrip("\r\n") + "\n").encode("utf-8"))

            sub_ac_fit = run_cli(
                "submit-task", "--work", str(work), "--task-id", nt_obj["task_id"],
                "--response", str(ans1), "--next", "--inline", "auto", "--inline-max-bytes", str(ac_bytes),
            )
            self.assertIn("task_payload", json.loads(sub_ac_fit.stdout)["next_task"])
            self.assertEqual(len((sub_ac_fit.stdout.rstrip("\r\n") + "\n").encode("utf-8")), ac_bytes)

            sub_ac_over = run_cli(
                "submit-task", "--work", str(work), "--task-id", nt_obj["task_id"],
                "--response", str(ans1), "--next", "--inline", "auto", "--inline-max-bytes", str(ac_bytes - 1),
            )
            sub_ac_over_obj = json.loads(sub_ac_over.stdout)
            self.assertNotIn("task_payload", sub_ac_over_obj["next_task"])
            self.assertTrue(sub_ac_over_obj["next_task"].get("inline_omitted"))
            self.assertLessEqual(len((sub_ac_over.stdout.rstrip("\r\n") + "\n").encode("utf-8")), ac_bytes - 1)


class LegacyWorkAutoMigrationTests(unittest.TestCase):
    def test_legacy_work_without_registry_and_state_auto_migrates_preserving_out(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mod, work, out_xml = root / "legacy_mod.xml", root / "work", root / "legacy_mod_ru.xml"
            mod.write_text(
                make_xml([
                    {"grup": "WEAP", "champ": "FULL", "edid": "W1", "orig": "Frostblade of Zylor"},
                    {"grup": "BOOK", "champ": "DESC", "edid": "B1", "orig": "Short note from legacy work."},
                ]),
                encoding="utf-8-sig",
            )
            self.assertEqual(run_cli("prepare", str(mod), "--work", str(work)).returncode, 0)
            # Simulate a pre-migration legacy work/ folder:
            # 1) Already-translated out/ent_01.json exists
            (work / "out" / "ent_01.json").write_text(json.dumps({"0": "Клинок Зилора"}, ensure_ascii=False), encoding="utf-8")
            # 2) Strip output_registry.json, state/, source_xml_sha256, and translation_plan
            (work / "output_registry.json").unlink()
            mdata = json.loads((work / "manifest.json").read_text(encoding="utf-8"))
            mdata.pop("source_xml_sha256", None)
            mdata.pop("translation_plan", None)
            (work / "manifest.json").write_text(json.dumps(mdata, ensure_ascii=False, indent=2), encoding="utf-8")

            # Running next-task on the legacy folder must auto-migrate, preserve out/ent_01.json, and issue ONLY the remaining book!
            nt_res = run_cli("next-task", "--work", str(work))
            self.assertEqual(nt_res.returncode, 0, nt_res.stderr)
            nt = json.loads(nt_res.stdout)
            self.assertEqual(nt["state"], "ready")
            self.assertEqual(nt["kind"], "book")
            self.assertTrue((work / "output_registry.json").is_file())
            self.assertTrue((work / "state" / "project.sqlite").is_file())

            # Finish the remaining book and assemble -> BOTH the preserved legacy entity and new book must be in output!
            ans = root / "ans_book.json"
            ans.write_text(
                json.dumps(
                    {
                        "task_id": nt["task_id"],
                        "dispatch_id": nt["dispatch_id"],
                        "project_id": nt["project_id"],
                        "translations": {"1": "Короткая записка из старой папки."},
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            sub = json.loads(run_cli("submit-task", "--work", str(work), "--task-id", nt["task_id"], "--response", str(ans), "--next").stdout)
            self.assertEqual(sub["status"], "closed")
            self.assertEqual(sub["next_task"]["state"], "complete")

            ap = run_cli("apply", str(mod), "--work", str(work), "--output", str(out_xml))
            self.assertEqual(ap.returncode, 0, ap.stderr)
            out_text = out_xml.read_text(encoding="utf-8-sig")
            self.assertIn("<TRADUIT>Клинок Зилора</TRADUIT>", out_text)
            self.assertIn("<TRADUIT>Короткая записка из старой папки.</TRADUIT>", out_text)

            # Re-running prepare on a work/ folder with existing translations MUST refuse unless --force is passed!
            reprep = run_cli("prepare", str(mod), "--work", str(work))
            self.assertNotEqual(reprep.returncode, 0)
            self.assertIn("already contains existing translation progress", reprep.stderr + reprep.stdout)


class ParallelWorkerLeaseTests(unittest.TestCase):
    def test_parallel_workers_claim_disjoint_batches_respect_stage_barrier_and_expire_leases(self) -> None:
        import sqlite3
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mod, work = root / "pw.xml", root / "work"
            mod.write_text(
                make_xml([
                    {"grup": "WEAP", "champ": "FULL", "edid": "W1", "orig": "Frostblade of Zylor"},
                    {"grup": "WEAP", "champ": "FULL", "edid": "W2", "orig": "Sunblade of Korin"},
                    {"grup": "BOOK", "champ": "DESC", "edid": "B1", "orig": "Short book after entities."},
                ]),
                encoding="utf-8-sig",
            )
            self.assertEqual(run_cli("prepare", str(mod), "--work", str(work)).returncode, 0)

            # Worker 1 claims 1 entity row (max-rows=1)
            w1 = json.loads(run_cli("next-task", "--work", str(work), "--worker", "w1", "--max-rows", "1").stdout)
            self.assertEqual(w1["state"], "ready")
            self.assertEqual(w1["worker_id"], "w1")
            self.assertEqual(w1["kind"], "entity")

            # Worker 2 claims the OTHER entity row (zero overlap!)
            w2 = json.loads(run_cli("next-task", "--work", str(work), "--worker", "w2", "--max-rows", "1").stdout)
            self.assertEqual(w2["state"], "ready")
            self.assertEqual(w2["worker_id"], "w2")
            self.assertEqual(w2["kind"], "entity")
            self.assertNotEqual(w1["task_id"], w2["task_id"])
            pl1 = json.loads(Path(w1["task_file"]).read_text(encoding="utf-8"))
            pl2 = json.loads(Path(w2["task_file"]).read_text(encoding="utf-8"))
            self.assertNotEqual(pl1["targets"]["1"], pl2["targets"]["1"])

            # Worker 3 asks while all entity rows are leased -> MUST get state='waiting' (stage barrier blocks jumping to BOOK!)
            w3 = json.loads(run_cli("next-task", "--work", str(work), "--worker", "w3").stdout)
            self.assertEqual(w3["state"], "waiting")
            self.assertEqual(w3["stop_reason"], "all_current_stage_tasks_leased")

            # Expire w2's lease in SQLite -> w3 can now claim w2's abandoned row!
            conn = sqlite3.connect(str(work / "state" / "project.sqlite"))
            with conn:
                conn.execute("UPDATE tasks SET lease_until = 1.0 WHERE task_id = ?", (w2["task_id"],))
            conn.close()
            w3_retry = json.loads(run_cli("next-task", "--work", str(work), "--worker", "w3", "--max-rows", "1").stdout)
            self.assertEqual(w3_retry["state"], "ready")
            pl3 = json.loads(Path(w3_retry["task_file"]).read_text(encoding="utf-8"))
            self.assertEqual(pl3["targets"]["1"], pl2["targets"]["1"])


if __name__ == "__main__":
    unittest.main()
