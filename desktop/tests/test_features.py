from test_revisions import app, ROOT
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch
import sqlite3
from contextlib import closing
import tempfile
import threading
import types
import unittest

class FeatureTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.folder = Path(self.directory.name)
        self.db = self.folder / "inventory.db"
        with closing(sqlite3.connect(self.db)) as old, old:
            old.execute("CREATE TABLE inventory (file_name TEXT PRIMARY KEY, file_path TEXT, stock_count INTEGER DEFAULT 0)")
            for name, stock in [("A.pdf", 2), ("B.pdf", 0)]:
                packet = self.folder / name
                packet.touch()
                old.execute("INSERT INTO inventory VALUES (?, ?, ?)", (name, str(packet), stock))
        exe = self.folder / "SumatraPDF.exe"
        exe.touch()
        for key, value in {"DB_FILE": str(self.db), "SUMATRA_EXE": str(exe), "CONFIG_FILE": str(self.folder / 'config.json'),
                           "get_base_path": lambda: str(self.folder)}.items():
            patcher = patch.object(app, key, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.engine = self.launch()
        self.submission = Mock(return_value=app.PrintResult(1))
        self.engine._print_via_sumatra = self.submission

    def launch(self):
        engine = app.TutoringPrintEngine()
        self.addCleanup(engine.close)
        return engine

    def add(self, copies, name="A.pdf", student="Test Student", date="2026-10-22", restock=False):
        self.engine.add_manual_task(student, name, copies, date, restock)

    def test_migration_and_queued_items_are_available_offline(self):
        self.add(3)
        next_engine = self.launch()
        self.assertIsNone(next_engine.ai_client)
        self.assertEqual(dict(next_engine.get_inventory_items())["A.pdf"], 2)
        self.assertEqual(next_engine.preview_totals(), (2, 1))
        self.assertEqual(next_engine.last_parsed_schedule[0]["date"], "2026-10-22")

    def test_stop_after_one_copy_persists_completed_work_and_history(self):
        self.add(5)
        stop = threading.Event()
        def progress(packet, ordinal, total, submitted):
            if submitted == 1:
                stop.set()
        self.assertEqual(self.engine.execute_prints("Brother", stop, progress), {"stock_used": 2, "submitted": 1})
        self.assertEqual(self.submission.call_count, 1)
        new_session = self.launch()
        self.assertEqual(new_session.preview_totals(), (0, 2))
        self.assertEqual(new_session.reprint_warnings(), [])
        self.assertEqual(new_session.print_history()[0][1:8],
                         ("2026-10-22", "Test Student", "A.pdf", 1, 2, "Brother", "Submitted"))

    def test_uncertain_inflight_marker_exists_before_spooler_call(self):
        self.add(3)
        def interrupted(*_):
            probe = self.launch()
            self.assertEqual(probe.last_parsed_schedule[0]["uncertain_copies"], 1)
            self.assertEqual(dict(probe.get_inventory_items())["A.pdf"], 2)
            raise RuntimeError("Simulated abrupt interruption")
        self.engine._print_via_sumatra = interrupted
        with self.assertRaisesRegex(RuntimeError, "interruption"):
            self.engine.execute_prints("Brother")
        restored = self.launch()
        self.assertEqual(restored.last_parsed_schedule[0]["pending_printer"], "Brother")
        with self.assertRaisesRegex(RuntimeError, "previous submission"):
            restored.execute_prints("Brother")
        restored.resolve_uncertain_task(0, True)
        self.assertEqual(restored.preview_totals(), (2, 0))
        self.assertEqual(restored.print_history()[0][-1], "Confirmed printed")

    def test_stale_queue_revision_cannot_submit_a_duplicate(self):
        self.add(3)
        stale = self.launch()
        stale._print_via_sumatra = Mock(return_value=app.PrintResult(1))
        self.engine.execute_prints("Brother")
        with self.assertRaisesRegex(RuntimeError, "changed in another window"):
            stale.execute_prints("Brother")
        stale._print_via_sumatra.assert_not_called()

    def test_reprint_detected_for_same_date_and_student(self):
        self.add(3)
        self.engine.execute_prints("Brother")
        self.add(1, student="test student")
        self.add(1, date="2026-10-23")
        self.assertEqual(self.engine.reprint_warnings(), ["test student / A.pdf"])

    def test_restock_does_not_use_existing_stock_and_counts_physical_packets_once(self):
        self.add(3, restock=True)
        self.assertEqual(self.engine.preview_totals(), (0, 3))
        self.assertEqual(self.engine.execute_prints("Brother")["submitted"], 3)
        new_session = self.launch()
        self.assertEqual(new_session.pending_restock(), [("A.pdf", 3)])
        self.assertEqual(dict(new_session.get_inventory_items())["A.pdf"], 2)
        new_session.confirm_restock("A.pdf", 3, 2)
        self.assertEqual(dict(new_session.get_inventory_items())["A.pdf"], 4)
        self.assertFalse(new_session.pending_restock())
        with self.assertRaises(RuntimeError):
            new_session.confirm_restock("A.pdf", 3, 2)
        self.assertEqual(dict(new_session.get_inventory_items())["A.pdf"], 4)

    def test_approval_uses_only_same_context_and_conflicts_return_to_review(self):
        self.engine._parse_with_ai = Mock(return_value=[{"student": "Eva", "file_name": "A.pdf", "copies_needed": 1}])
        original = [{"students": "Eva", "shorthand": "6.005", "original": "6.005 ", "row_num": 2}]
        self.engine.match_context = "Algebra"
        task = self.engine._map_assignments(original, ["A.pdf", "B.pdf"])[0]
        self.assertEqual(task["original_shorthand"], "6.005 ")
        self.assertEqual(task["source_row"], 2)
        self.assertTrue(self.engine.remember_match(task))
        self.engine._parse_with_ai.reset_mock()
        self.assertTrue(self.engine._map_assignments(original, ["A.pdf", "B.pdf"])[0]["learned"])
        self.engine._parse_with_ai.assert_not_called()
        self.engine.match_context = "Calculus"
        self.engine._map_assignments(original, ["A.pdf", "B.pdf"])
        self.engine._parse_with_ai.assert_called_once()
        self.assertFalse(self.engine.remember_match(dict(task, file_name="B.pdf")))
        self.engine.match_context = "Algebra"
        self.engine._parse_with_ai.reset_mock()
        self.engine._map_assignments(original, ["A.pdf", "B.pdf"])
        self.engine._parse_with_ai.assert_called_once()

    def test_preview_restores_source_verbatim_and_preserves_restock(self):
        df = app.pd.DataFrame([[datetime(2026, 10, 22), "", "", "", "", "", "", "", "A;B", "a; b + cont"]])
        workbook = self.folder / "classes.xlsx"
        df.to_excel(workbook, sheet_name="Data Entry", index=False)
        self.engine.configure(str(workbook), "", "Algebra")
        self.add(2, restock=True)
        self.engine._parse_with_ai = Mock(return_value=[
            {"student": "B", "file_name": "B.pdf", "copies_needed": 1, "row_num": 2, "matched_shorthand": "b + cont"}
        ])
        self.engine.preview_daily_prints("10/22/2026")
        persisted = self.launch().last_parsed_schedule
        self.assertEqual(persisted[0]["shorthand"], "b + cont")
        self.assertEqual(persisted[0]["original_shorthand"], "a; b + cont")
        self.assertEqual(persisted[1]["kind"], "restock")

if __name__ == "__main__":
    unittest.main(verbosity=2)
