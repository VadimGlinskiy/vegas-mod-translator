from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from translator.mod_update import ModRecord, carry_over_translations, diff_mod_versions
from translator.state import LeaseConflictError, ProjectState, TaskConflictError


class TestBookWorkerAndUpdateFixes(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.work_dir = Path(self._tmp.name) / 'work'
        self.work_dir.mkdir(parents=True)
        self.state = ProjectState(self.work_dir)
        self.state.init_schema(source_xml_sha256='a' * 64, mod_xml='test.xml', total_esps=20)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_b01_atomic_book_completion_and_replay_idempotency(self) -> None:
        parts = [
            {'part_idx': 0, 'total_parts': 2, 'masked': 'Part 1.', 'sep': '\n', 'open_tags': [], 'part_markers': []},
            {'part_idx': 1, 'total_parts': 2, 'masked': 'Part 2.', 'sep': '', 'open_tags': [], 'part_markers': []},
        ]
        self.state.save_book_parts(idx=10, orig_sha256='b' * 64, all_markers=[], book_meta={'title': 'Book'}, parts=parts)
        self.state.accept_book_part(idx=10, part_idx=0, translation='Часть 1.')

        self.state.create_task(
            task_id='t_book_2',
            kind='book',
            chunk='books_01',
            output_rel='out/books_01.json',
            task_file='t_book_2.json',
            source_xml_sha256='a' * 64,
            key_map={'1': {'idx': 10, 'chunk': 'books_01', 'output_rel': 'out/books_01.json', 'orig_sha256': 'b' * 64}},
            dispatch_id='d2',
            worker_id='default',
            lease_seconds=300,
        )
        # B01: final part, validated record, clear book_parts, and close task happen in ONE transaction
        status = self.state.record_task_submission(
            task_id='t_book_2',
            accepted={
                10: {
                    'chunk': 'books_01',
                    'output_rel': 'out/books_01.json',
                    'orig_sha256': 'b' * 64,
                    'translation': 'Часть 1.\nЧасть 2.',
                    'warnings': [],
                }
            },
            rejected={},
            close_task=True,
            response_sha256='resp_sha_1',
            expected_worker_id='default',
            expected_dispatch_id='d2',
            book_part_accepts=[{'idx': 10, 'part_idx': 1, 'translation': 'Часть 2.'}],
            clear_book_indices=[10],
        )
        self.assertEqual(status, 'closed')
        self.assertEqual(self.state.get_book_parts(10, 'b' * 64), [])
        self.assertEqual(self.state.get_validated_records()[10], 'Часть 1.\nЧасть 2.')

        # Replay of identical response is safe and does not duplicate or throw
        replay = self.state.record_task_submission(
            task_id='t_book_2',
            accepted={},
            rejected={},
            close_task=True,
            response_sha256='resp_sha_1',
            expected_worker_id='default',
            expected_dispatch_id='d2',
        )
        self.assertEqual(replay, 'replay_closed')
        self.assertEqual(self.state.get_validated_records()[10], 'Часть 1.\nЧасть 2.')

    def test_w01_atomic_task_reservation_prevents_double_issue(self) -> None:
        km = {'1': {'idx': 5, 'chunk': 'dial_01', 'output_rel': 'out/dial_01.json', 'orig_sha256': 'c' * 64}}
        self.state.create_task(
            task_id='t_w1',
            kind='dialogue',
            chunk='dial_01',
            output_rel='out/dial_01.json',
            task_file='t_w1.json',
            source_xml_sha256='a' * 64,
            key_map=km,
            dispatch_id='d_w1',
            worker_id='worker_A',
            lease_seconds=300,
        )
        with self.assertRaises(TaskConflictError):
            self.state.create_task(
                task_id='t_w2',
                kind='dialogue',
                chunk='dial_01',
                output_rel='out/dial_01.json',
                task_file='t_w2.json',
                source_xml_sha256='a' * 64,
                key_map=km,
                dispatch_id='d_w2',
                worker_id='worker_B',
                lease_seconds=300,
            )

    def test_w02_late_worker_submission_rejected_after_lease_change(self) -> None:
        km = {'1': {'idx': 7, 'chunk': 'dial_01', 'output_rel': 'out/dial_01.json', 'orig_sha256': 'd' * 64}}
        # Worker A gets task with expired lease
        self.state.create_task(
            task_id='t_a',
            kind='dialogue',
            chunk='dial_01',
            output_rel='out/dial_01.json',
            task_file='t_a.json',
            source_xml_sha256='a' * 64,
            key_map=km,
            dispatch_id='d_a',
            worker_id='worker_A',
            lease_seconds=1,
        )
        # Force expiry in DB
        conn = self.state._connect()
        try:
            with conn:
                conn.execute("UPDATE tasks SET lease_until = 1.0 WHERE task_id = 't_a'")
        finally:
            conn.close()

        # Worker B legally claims same index
        self.state.create_task(
            task_id='t_b',
            kind='dialogue',
            chunk='dial_01',
            output_rel='out/dial_01.json',
            task_file='t_b.json',
            source_xml_sha256='a' * 64,
            key_map=km,
            dispatch_id='d_b',
            worker_id='worker_B',
            lease_seconds=300,
        )

        # Late Worker A must be rejected
        with self.assertRaises(LeaseConflictError):
            self.state.record_task_submission(
                task_id='t_a',
                accepted={7: {'chunk': 'dial_01', 'output_rel': 'out/dial_01.json', 'orig_sha256': 'd' * 64, 'translation': 'OLD_A'}},
                rejected={},
                close_task=True,
                response_sha256='sha_a',
                expected_worker_id='worker_A',
                expected_dispatch_id='d_a',
            )
        self.assertNotIn(7, self.state.get_validated_records())

        # Worker B succeeds
        st_b = self.state.record_task_submission(
            task_id='t_b',
            accepted={7: {'chunk': 'dial_01', 'output_rel': 'out/dial_01.json', 'orig_sha256': 'd' * 64, 'translation': 'NEW_B'}},
            rejected={},
            close_task=True,
            response_sha256='sha_b',
            expected_worker_id='worker_B',
            expected_dispatch_id='d_b',
        )
        self.assertEqual(st_b, 'closed')
        self.assertEqual(self.state.get_validated_records()[7], 'NEW_B')

    def test_u01_u02_mod_update_diff_and_safe_carry_over(self) -> None:
        old = [
            ModRecord(0, 'INFO', '01000001', 'D1', 'NAM1', '1', 'Hello.', 'Привет.', speaker='Alice'),
            ModRecord(1, 'INFO', '01000002', 'D2', 'NAM1', '1', 'Hello.', 'Привет!', speaker='Bob'),
            ModRecord(2, 'INFO', '01000003', 'D3', 'NAM1', '1', 'Old.', 'Старое.', speaker='Alice'),
            ModRecord(3, 'INFO', '01000004', 'D4', 'NAM1', '1', 'Removed.', 'Удалено.'),
            ModRecord(4, 'INFO', '01000005', 'D5', 'NAM1', '1', 'Dup.', 'Дубль1.'),
            ModRecord(5, 'INFO', '01000005', 'D5', 'NAM1', '1', 'Dup.', 'Дубль2.'),
            ModRecord(6, 'INFO', '01000006', 'D6', 'NAM1', '1', 'Bad.', 'Битый [[T0]].'),
        ]
        new = [
            # Reordered unchanged
            ModRecord(10, 'INFO', '01000001', 'D1', 'NAM1', '1', 'Hello.', '', speaker='Alice'),
            # Same text, different speaker -> changed!
            ModRecord(11, 'INFO', '01000002', 'D2', 'NAM1', '1', 'Hello.', '', speaker='Charlie'),
            # Changed original
            ModRecord(12, 'INFO', '01000003', 'D3', 'NAM1', '1', 'New text.', '', speaker='Alice'),
            # New record
            ModRecord(13, 'INFO', '01000009', 'D9', 'NAM1', '1', 'Brand new.', ''),
            # Duplicate identity -> ambiguous
            ModRecord(14, 'INFO', '01000005', 'D5', 'NAM1', '1', 'Dup.', ''),
            # Residual marker rejected during carry-over
            ModRecord(15, 'INFO', '01000006', 'D6', 'NAM1', '1', 'Bad.', ''),
        ]
        diff = diff_mod_versions(old, new)
        self.assertEqual(len(diff.unchanged), 2)
        self.assertEqual(len(diff.changed), 2)
        self.assertEqual(len(diff.new), 1)
        self.assertEqual(len(diff.removed), 1)
        self.assertEqual(len(diff.ambiguous), 1)

        carry = carry_over_translations(diff)
        self.assertEqual(carry.applied, {10: 'Привет.'})
        self.assertEqual(len(carry.rejected_validation), 1)
        self.assertEqual(carry.rejected_validation[0]['new_idx'], 15)
        self.assertEqual(carry.skipped_ambiguous, 1)
        self.assertEqual(carry.remaining_queue_indices, [11, 12, 13, 14, 15])


if __name__ == '__main__':
    unittest.main()
