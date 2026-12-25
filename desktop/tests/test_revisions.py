"""Recovery regression checks using synthetic data and simulated Windows printing."""
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
windows = types.ModuleType('win32print')
windows.GetDefaultPrinter = Mock(return_value='SIMULATED')
windows.EnumPrinters = Mock(return_value=[(0, '', 'SIMULATED', '')])
windows.PRINTER_ENUM_LOCAL = 2
windows.PRINTER_ENUM_CONNECTIONS = 4
genai = types.ModuleType('google.genai')
genai.Client = Mock()
google = types.ModuleType('google')
google.genai = genai
with patch.dict(sys.modules, {'win32print': windows, 'google': google, 'google.genai': genai}):
    spec = importlib.util.spec_from_file_location('printing_update', ROOT / 'master_app.py')
    app = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(app)


class FakeWidget:
    def __init__(self, *args, **kwargs):
        self.options = dict(kwargs)
        self.value = ''
        self.bindings = {}
    def config(self, **kwargs): self.options.update(kwargs)
    configure = config
    def pack(self, **kwargs): pass
    def title(self, *args): pass
    def geometry(self, *args): pass
    def transient(self, *args): pass
    def grab_set(self): pass
    def destroy(self): self.options['destroyed'] = True
    def get(self): return self.value
    def insert(self, index, value): self.value = str(value)
    def delete(self, *args): self.value = ''
    def bind(self, event, callback): self.bindings[event] = callback


class FakeTree(FakeWidget):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.rows = {}
        self.selected = ()
        self.counter = 0
    def heading(self, *args, **kwargs): pass
    def column(self, *args, **kwargs): pass
    def tag_configure(self, *args, **kwargs): pass
    def see(self, *args): pass
    def selection(self): return self.selected
    def selection_set(self, item): self.selected = (item,)
    def parent(self, item): return self.rows[item]['parent']
    def item(self, item, option=None, **kwargs):
        self.rows[item].update(kwargs)
        return self.rows[item][option] if option else self.rows[item]
    def get_children(self, item=''):
        return tuple(k for k, row in self.rows.items() if row['parent'] == item)
    def insert(self, parent, position, **kwargs):
        self.counter += 1
        key = str(self.counter)
        self.rows[key] = {'parent': parent, 'tags': (), **kwargs}
        return key
    def delete(self, item):
        for child in self.get_children(item): self.delete(child)
        del self.rows[item]
        if item in self.selected: self.selected = ()


class UpdateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='print_fix_test_')
        self.path = Path(self.temp.name)
        self.patchers = [
            patch.object(app, 'DB_FILE', str(self.path / 'inventory.db')),
            patch.object(app, 'SUMATRA_EXE', str(self.path / 'SumatraPDF.exe')),
            patch.object(app, 'get_base_path', return_value=str(self.path)),
            patch.object(app.time, 'sleep'),
        ]
        for p in self.patchers: p.start()
        (self.path / 'SumatraPDF.exe').write_bytes(b'placeholder; never launched')
        (self.path / 'schedule.xlsx').touch()
        self.engine = app.TutoringPrintEngine(str(self.path / 'schedule.xlsx'), 'test-key')
        for name, stock in [('a.pdf', 2), ('b.pdf', 0)]:
            packet = self.path / name
            packet.write_bytes(b'placeholder; never printed')
            self.engine.cursor.execute('INSERT INTO inventory VALUES (?,?,?)', (name, str(packet), stock))
        self.engine.conn.commit()
        self.engine._ensure_sumatra_ready = Mock()
        self.engine._print_via_shell_verb = Mock(side_effect=AssertionError('Uncontrolled fallback must not run'))
    def tearDown(self):
        self.engine.close()
        for p in reversed(self.patchers): p.stop()
        self.temp.cleanup()
    def stock(self, name='a.pdf'):
        return dict(self.engine.get_inventory_items())[name]
    def add(self, student='Student A', name='a.pdf', copies=3):
        self.engine.add_manual_task(student, name, copies)
    def gui(self):
        gui = app.TutoringAppGUI.__new__(app.TutoringAppGUI)
        gui._busy = False
        gui._stop_print = None
        gui.engine = self.engine
        gui.root = FakeWidget()
        gui.in_stock_tree = FakeTree()
        gui.print_tree = FakeTree()
        names = ['sync_btn', 'preview_btn', 'manual_btn', 'inventory_btn', 'execute_print_btn',
                 'change_packet_btn', 'change_copies_btn', 'save_btn', 'browse_excel_btn', 'excel_entry',
                 'key_entry', 'date_entry', 'prev_btn', 'next_btn', 'preview_search_entry', 'printer_combo']
        names += ['restock_btn', 'history_btn', 'review_btn', 'stop_btn', 'settings_btn', 'context_entry',
                  'summary_label', 'status_label', 'print_progress', 'update_btn']
        for name in names: setattr(gui, name, FakeWidget())
        return gui

    def test_partial_stock_visible_in_both_panels(self):
        self.add()
        self.assertEqual(self.engine.last_in_stock_schedule[0]['copies'], 2)
        self.assertEqual(self.engine.last_print_schedule[0]['copies'], 1)
        self.assertEqual(self.stock(), 2)  # Preview never consumes stock.
    def test_shared_stock_not_allocated_twice(self):
        self.add('A', copies=1)
        self.add('B', copies=3)
        self.assertEqual(sum(t['copies'] for t in self.engine.last_in_stock_schedule), 2)
        self.assertEqual(sum(t['copies'] for t in self.engine.last_print_schedule), 2)
    def test_resync_updates_path_preserves_stock(self):
        folder = self.path / 'moved'; folder.mkdir()
        (folder / 'a.pdf').write_bytes(b'x')
        self.engine.sync_folders(str(folder))
        self.assertEqual(self.engine.get_item_path('a.pdf'), str(folder / 'a.pdf'))
        self.assertEqual(self.stock(), 2)
    def test_duplicate_names_not_arbitrarily_overwritten(self):
        for sub in ['left', 'right']:
            folder = self.path / 'duplicates' / sub; folder.mkdir(parents=True)
            (folder / 'a.pdf').write_bytes(b'x')
        old = self.engine.get_item_path('a.pdf')
        duplicates = self.engine.sync_folders(str(self.path / 'duplicates'))
        self.assertEqual(duplicates, ['a.pdf'])
        self.assertEqual(self.engine.get_item_path('a.pdf'), old)
    def test_stock_edit_recalculates_plan(self):
        self.add()
        self.engine.update_packet_stock('a.pdf', 10)
        self.assertFalse(self.engine.last_print_schedule)
        self.assertEqual(self.engine.last_in_stock_schedule[0]['copies'], 3)
        self.assertEqual(self.engine.execute_prints('SIMULATED'), {'submitted': 0, 'stock_used': 3})
        self.assertEqual(self.stock(), 7)
    def test_stock_only_works_without_sumatra(self):
        (self.path / 'SumatraPDF.exe').unlink()
        self.add(copies=2)
        self.engine.execute_prints('SIMULATED')
        self.assertEqual(self.stock(), 0)
        self.assertFalse(self.engine.last_parsed_schedule)
    def test_missing_pdf_preflight_keeps_stock_and_queue(self):
        self.add(copies=1)
        self.add('B', 'b.pdf', 1)
        (self.path / 'b.pdf').unlink()
        with self.assertRaises(FileNotFoundError): self.engine.execute_prints('SIMULATED')
        self.assertEqual(self.stock(), 2)
        self.assertEqual(len(self.engine.last_parsed_schedule), 2)
    def test_missing_sumatra_retains_tasks(self):
        self.add()
        (self.path / 'SumatraPDF.exe').unlink()
        with self.assertRaises(FileNotFoundError): self.engine.execute_prints('SIMULATED')
        self.assertEqual(self.stock(), 2)
        self.assertEqual(self.engine.last_parsed_schedule[0]['copies_needed'], 3)
    def test_total_known_failure_keeps_stock(self):
        self.add()
        self.engine._print_via_sumatra = Mock(return_value=app.PrintResult(0, 0, 'launch failed'))
        with self.assertRaises(RuntimeError): self.engine.execute_prints('SIMULATED')
        self.assertEqual(self.stock(), 2)
        self.assertEqual(self.engine.last_parsed_schedule[0]['copies_needed'], 3)
        self.engine._print_via_shell_verb.assert_not_called()
    def test_partial_submission_retries_only_outstanding_copies(self):
        self.add(copies=5)
        self.engine._print_via_sumatra = Mock(side_effect=[app.PrintResult(1), app.PrintResult(0, 0, 'could not launch next copy')])
        with self.assertRaises(RuntimeError): self.engine.execute_prints('SIMULATED')
        self.assertEqual(self.stock(), 0)
        self.assertEqual(self.engine.last_parsed_schedule[0]['copies_needed'], 2)
        self.engine._print_via_sumatra = Mock(return_value=app.PrintResult(1))
        result = self.engine.execute_prints('SIMULATED')
        self.assertEqual(result['submitted'], 2)
        self.assertEqual(self.engine._print_via_sumatra.call_count, 2)
        self.assertFalse(self.engine.last_parsed_schedule)
    def test_mixed_success_failure_retains_only_failed_task(self):
        self.add(copies=3)
        self.add('B', 'b.pdf', 2)
        self.engine._print_via_sumatra = Mock(side_effect=[app.PrintResult(1), app.PrintResult(0, 0, 'failed')])
        with self.assertRaises(RuntimeError): self.engine.execute_prints('SIMULATED')
        self.assertEqual([t['student'] for t in self.engine.last_parsed_schedule], ['B'])
        self.assertEqual(self.stock(), 0)
    def test_uncertain_submission_blocks_automatic_retry(self):
        self.add()
        self.engine._print_via_sumatra = Mock(return_value=app.PrintResult(0, 1, 'timeout'))
        with self.assertRaises(RuntimeError): self.engine.execute_prints('SIMULATED')
        with self.assertRaises(RuntimeError): self.engine.execute_prints('SIMULATED')
        self.assertEqual(self.engine._print_via_sumatra.call_count, 1)
        self.assertEqual(self.stock(), 2)
    def test_uncertain_yes_reduces_remaining_work(self):
        self.add()
        self.engine.last_parsed_schedule[0]['uncertain_copies'] = 1
        self.engine.resolve_uncertain_task(0, True)
        self.assertEqual(self.engine.last_parsed_schedule[0]['copies_needed'], 2)
        self.engine.execute_prints('SIMULATED')
        self.assertEqual(self.stock(), 0)
    def test_uncertain_no_keeps_remaining_work(self):
        self.add()
        self.engine.last_parsed_schedule[0]['uncertain_copies'] = 1
        self.engine.resolve_uncertain_task(0, False)
        self.assertEqual(self.engine.last_parsed_schedule[0]['copies_needed'], 3)
        self.assertNotIn('uncertain_copies', self.engine.last_parsed_schedule[0])
    def test_full_document_per_copy_requests_duplex(self):
        with patch.object(app.subprocess, 'run', return_value=types.SimpleNamespace(returncode=0, stderr='')) as run:
            result = self.engine._print_via_sumatra(str(self.path / 'a.pdf'), 'SIMULATED', copies=4)
        self.assertEqual(result.submitted, 4)
        self.assertEqual(run.call_count, 4)
        for call in run.call_args_list:
            argv = call.args[0]
            self.assertEqual(argv[argv.index('-print-settings') + 1], '1x,duplex')
            self.assertEqual(argv[-1], str(self.path / 'a.pdf'))
    def test_sumatra_partial_timeout_tracks_copy_in_flight(self):
        with patch.object(app.subprocess, 'run', side_effect=[types.SimpleNamespace(returncode=0), subprocess.TimeoutExpired('sumatra', 60)]) as run:
            result = self.engine._print_via_sumatra(str(self.path / 'a.pdf'), 'SIMULATED', copies=4)
        self.assertEqual((result.submitted, result.uncertain), (1, 1))
        self.assertEqual(run.call_count, 2)
    def test_nonzero_exit_is_uncertain(self):
        with patch.object(app.subprocess, 'run', return_value=types.SimpleNamespace(returncode=1, stderr='error')):
            result = self.engine._print_via_sumatra(str(self.path / 'a.pdf'), 'SIMULATED', copies=4)
        self.assertEqual((result.submitted, result.uncertain), (0, 1))
    def test_launch_failure_not_reported_as_submission(self):
        with patch.object(app.subprocess, 'run', side_effect=OSError('not executable')):
            result = self.engine._print_via_sumatra(str(self.path / 'a.pdf'), 'SIMULATED', copies=4)
        self.assertEqual((result.submitted, result.uncertain), (0, 0))
    def test_invalid_ai_outputs_rejected(self):
        bad = [None, {}, ['bad'], [{'student': '', 'file_name': 'a.pdf', 'copies_needed': 1}],
               [{'student': 'A', 'file_name': 'missing.pdf', 'copies_needed': 1}]]
        for copies in [-1, 0, 1.5, '2', True, None]:
            bad.append([{'student': 'A', 'file_name': 'a.pdf', 'copies_needed': copies}])
        for value in bad:
            with self.subTest(value=value):
                with self.assertRaises(ValueError): self.engine.validate_schedule(value)
    def test_ai_mapping_prompt_and_model_preserved(self):
        response = [{'student': 'A', 'file_name': 'a.pdf', 'copies_needed': 1}]
        self.engine.ai_client = types.SimpleNamespace(models=types.SimpleNamespace(
            generate_content=Mock(return_value=types.SimpleNamespace(text='```json\n' + json.dumps(response) + '\n```'))))
        self.assertEqual({k: v for k, v in self.engine._parse_with_ai([], ['a.pdf'])[0].items() if k in response[0]}, response[0])
        args = self.engine.ai_client.models.generate_content.call_args.kwargs
        self.assertEqual(args['model'], 'gemini-3.6-flash')
        self.assertIn('hybrid shorthand mapping', args['contents'])
    def test_excel_date_columns_cont_and_log_history(self):
        data = [[datetime(2026, 8, 18), '', '', '', '', '', '', '', 'Student A', '6.005'],
                [datetime(2026, 8, 19), '', '', '', '', '', '', '', 'Student B', '7.002'],
                [datetime(2026, 8, 18), '', '', '', '', '', '', '', 'Student C', 'cont']]
        pd.DataFrame(data).to_excel(self.path / 'schedule.xlsx', sheet_name='Data Entry', index=False)
        self.engine._append_log('OLD PRINT HISTORY')
        self.engine._parse_with_ai = Mock(return_value=[{'student': 'Student A', 'file_name': 'a.pdf', 'copies_needed': 1}])
        self.engine.preview_daily_prints('Aug 18, 2026')
        tasks = self.engine._parse_with_ai.call_args.args[0]
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]['students'], 'Student A')
        self.assertEqual(tasks[0]['shorthand'], '6.005')
        self.assertIn('OLD PRINT HISTORY', (self.path / 'test_print_log.txt').read_text())
    def test_failed_preview_retains_prior_queue(self):
        self.add()
        with patch.object(app.pd, 'read_excel', side_effect=RuntimeError('read failed')):
            with self.assertRaises(RuntimeError): self.engine.preview_daily_prints('Aug 18, 2026')
        self.assertEqual(self.engine.last_parsed_schedule[0]['copies_needed'], 3)
    def test_engine_access_serialized_across_threads(self):
        errors = []
        def reader():
            try:
                for _ in range(100):
                    self.engine.get_inventory_items()
                    self.engine.get_item_path('a.pdf')
            except Exception as exc: errors.append(exc)
        threads = [threading.Thread(target=reader) for _ in range(4)]
        for t in threads: t.start()
        for t in threads: t.join(10)
        self.assertFalse(errors)
        self.assertFalse(any(t.is_alive() for t in threads))
    def test_inventory_schema_preserved(self):
        columns = [row[1] for row in self.engine.cursor.execute('PRAGMA table_info(inventory)')]
        self.assertEqual(columns, ['file_name', 'file_path', 'stock_count'])
    def test_gui_busy_guards_edit_callbacks(self):
        gui = self.gui(); gui._set_busy(True)
        self.assertEqual(gui.save_btn.options['state'], 'disabled')
        self.assertEqual(gui.inventory_btn.options['state'], 'disabled')
        self.assertIsNone(gui.open_change_packet_dialog())
        self.assertIsNone(gui.open_manual_task_dialog())
        self.assertIsNone(gui.delete_selected_preview_task(gui.print_tree, 'invalid'))
    def test_gui_stock_and_deficit_counts(self):
        self.add()
        gui = self.gui(); gui.refresh_preview_trees()
        parent = gui.in_stock_tree.get_children()[0]
        child = gui.in_stock_tree.get_children(parent)[0]
        self.assertEqual(gui.in_stock_tree.item(child, 'values'), ('x2',))
        parent = gui.print_tree.get_children()[0]
        self.assertEqual(gui.print_tree.item(parent, 'values'), ('x1',))
    def test_filtered_bulk_change_updates_hidden_and_stock_students(self):
        self.add('A', copies=1)
        self.add('B', copies=3)
        self.add('C', copies=1)
        gui = self.gui(); gui.preview_search_entry.value = 'B'
        gui.refresh_preview_trees()
        parent = gui.print_tree.get_children()[0]
        self.assertEqual(len(gui.print_tree.get_children(parent)), 1)
        gui.print_tree.selection_set(parent)
        chooser = FakeTree()
        with patch.object(app.tk, 'Toplevel', FakeWidget), patch.object(app.tk, 'Label', FakeWidget), \
             patch.object(app.tk, 'Frame', FakeWidget), patch.object(app.tk, 'Entry', FakeWidget), \
             patch.object(app.tk, 'Button', FakeWidget), patch.object(app.ttk, 'Treeview', return_value=chooser), \
             patch.object(app.messagebox, 'showinfo'):
            gui.open_change_packet_dialog()
            target = next(row for row in chooser.rows if chooser.item(row, 'values')[0] == 'b.pdf')
            chooser.selection_set(target)
            chooser.bindings['<Double-1>']()
        self.assertEqual([t['file_name'] for t in self.engine.last_parsed_schedule], ['b.pdf'] * 3)
    def test_child_change_affects_only_one_student(self):
        self.engine.update_packet_stock('a.pdf', 0)
        self.add('A', copies=1); self.add('B', copies=1)
        gui = self.gui(); gui.refresh_preview_trees()
        parent = gui.print_tree.get_children()[0]
        gui.print_tree.selection_set(gui.print_tree.get_children(parent)[0])
        chooser = FakeTree()
        with patch.object(app.tk, 'Toplevel', FakeWidget), patch.object(app.tk, 'Label', FakeWidget), \
             patch.object(app.tk, 'Frame', FakeWidget), patch.object(app.tk, 'Entry', FakeWidget), \
             patch.object(app.tk, 'Button', FakeWidget), patch.object(app.ttk, 'Treeview', return_value=chooser), \
             patch.object(app.messagebox, 'showinfo'):
            gui.open_change_packet_dialog()
            target = next(row for row in chooser.rows if chooser.item(row, 'values')[0] == 'b.pdf')
            chooser.selection_set(target); chooser.bindings['<Double-1>']()
        self.assertEqual([t['file_name'] for t in self.engine.last_parsed_schedule], ['b.pdf', 'a.pdf'])
    def test_uncertain_gui_cancel_submits_nothing(self):
        self.add()
        self.engine.last_parsed_schedule[0]['uncertain_copies'] = 1
        gui = self.gui()
        with patch.object(app.messagebox, 'askyesnocancel', return_value=None):
            self.assertFalse(gui._resolve_uncertain_submissions())
        self.assertEqual(self.engine.last_parsed_schedule[0]['uncertain_copies'], 1)
    def test_reconnection_preserves_queue(self):
        self.add()
        gui = self.gui()
        gui.excel_entry.value = str(self.path / 'schedule.xlsx')
        gui.key_entry.value = 'test-key'
        gui.printer_combo.value = 'SIMULATED'
        gui.settings_frame = types.SimpleNamespace(winfo_manager=lambda: "")
        gui.settings = {}
        gui.packet_folder = ""
        gui.setup_status = FakeWidget()
        with patch.object(app, 'CONFIG_FILE', str(self.path / 'config.json')):
            gui.save_and_init(silent=True)
        self.engine = gui.engine
        self.assertEqual(self.engine.last_parsed_schedule[0]['copies_needed'], 3)


if __name__ == '__main__':
    unittest.main(verbosity=2)
