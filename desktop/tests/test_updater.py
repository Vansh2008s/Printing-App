"""Updater checks exercise downloads, replacement, backup and failures without a network."""
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
from contextlib import closing
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from test_revisions import app


class UpdateTests(unittest.TestCase):
    def setUp(self):
        # Keep the simulated installed version fixed across future app releases.
        installed = patch.object(app, "APP_VERSION", "2.0.0")
        installed.start()
        self.addCleanup(installed.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name) / "Tutoring App's folder"
        self.base.mkdir()
        self.current = self.base / "master_app.exe"
        self.current.write_bytes(b"MZold app")
        self.data = b"MZnew app contents"
        self.update = {"version": "2.0.1", "asset": "master_app.exe", "size": len(self.data),
                       "sha256": hashlib.sha256(self.data).hexdigest(),
                       "download_url": f"https://github.com/{app.UPDATE_REPOSITORY}/releases/download/desktop-v2.0.1/master_app.exe"}
        self.stage = self.base / ".updates" / "test-session"

    def download(self, data=None, update=None):
        response = io.BytesIO(self.data if data is None else data)
        response.geturl = lambda: "https://release-assets.githubusercontent.com/test-binary"
        with patch.object(app, "github_request", return_value=response):
            return app.download_update(update or self.update, self.stage)

    def plan(self):
        self.download()
        helper, plan = app.prepare_update_helper(self.stage, self.update, self.current)
        return helper, plan

    def release(self):
        return {"tag_name": "desktop-v2.0.1", "assets": [
            {"name": name, "browser_download_url": f"https://github.com/{app.UPDATE_REPOSITORY}/releases/download/desktop-v2.0.1/{name}",
             "size": self.update["size"] if name == "master_app.exe" else 250}
            for name in ["master_app.exe", "update-manifest.json"]]}

    def test_release_version_order_is_numeric(self):
        self.assertGreater(app.version_tuple("desktop-v2.0.10"), app.version_tuple("2.0.9"))
        with self.assertRaises(ValueError):
            app.version_tuple("2.0.2-preview")

    def test_new_release_matches_manifest_and_configured_repository(self):
        with patch.object(app, "read_update_json", side_effect=[self.release(), self.update]):
            update = app.check_github_update()
        self.assertEqual(update["version"], "2.0.1")

    def test_legacy_release_is_ignored(self):
        with patch.object(app, "read_update_json", return_value={"tag_name": "1.0.6", "assets": []}):
            self.assertIsNone(app.check_github_update())

    def test_downgrade_is_ignored(self):
        release = self.release()
        release["tag_name"] = "desktop-v1.9.0"
        with patch.object(app, "read_update_json", return_value=release):
            self.assertIsNone(app.check_github_update())

    def test_manifest_version_mismatch_is_rejected(self):
        manifest = dict(self.update, version="9.9.9")
        with patch.object(app, "read_update_json", side_effect=[self.release(), manifest]):
            with self.assertRaises(ValueError):
                app.check_github_update()

    def test_downloads_from_different_repository_are_rejected(self):
        release = self.release()
        release["assets"][0]["browser_download_url"] = "https://github.com/other/repo/update.exe"
        with patch.object(app, "read_update_json", return_value=release):
            with self.assertRaises(ValueError):
                app.check_github_update()

    def test_valid_download_is_written_and_verified(self):
        progress = Mock()
        response = io.BytesIO(self.data)
        response.geturl = lambda: "https://release-assets.githubusercontent.com/binary"
        with patch.object(app, "github_request", return_value=response):
            output = app.download_update(self.update, self.stage, progress)
        self.assertEqual(output.read_bytes(), self.data)
        progress.assert_called_with(len(self.data), len(self.data))

    def test_incomplete_and_wrong_hash_downloads_are_removed(self):
        for blob in [self.data[:-1], b"X" * len(self.data), self.data + b"extra"]:
            with self.subTest(blob=blob):
                with self.assertRaises(ValueError):
                    self.download(blob)
                self.assertFalse(self.stage.exists())

    def test_unexpected_redirect_is_rejected(self):
        response = io.BytesIO(self.data)
        response.geturl = lambda: "https://example.com/binary"
        with patch.object(app, "github_request", return_value=response):
            with self.assertRaises(ValueError):
                app.download_update(self.update, self.stage)

    def test_plan_can_only_replace_an_app_in_its_parent_folder(self):
        helper, path = self.plan()
        plan, base, target, candidate = app.validate_update_plan(path, helper)
        self.assertEqual(target, self.current.resolve())
        self.assertEqual(base, self.base.resolve())
        self.assertEqual(candidate.read_bytes(), self.data)
        contents = json.loads(path.read_text())
        contents["target_name"] = "../outside.exe"
        path.write_text(json.dumps(contents))
        with self.assertRaises(ValueError):
            app.validate_update_plan(path, helper)

    def test_staged_file_changes_are_rejected(self):
        helper, path = self.plan()
        (self.stage / "master_app.exe").write_bytes(b"X" * len(self.data))
        with self.assertRaises(ValueError):
            app.validate_update_plan(path, helper)

    def test_install_backs_up_database_and_preserves_local_files(self):
        helper, path = self.plan()
        plan, base, target, candidate = app.validate_update_plan(path, helper)
        config = self.base / "config.json"
        config.write_text('{"excel_file_path": "Z:/tracking.xlsx"}')
        pdf = self.base / "worksheet.pdf"
        pdf.write_bytes(b"test pdf")
        sumatra = self.base / "SumatraPDF.exe"
        sumatra.write_bytes(b"MZportable viewer")
        with closing(sqlite3.connect(self.base / "inventory.db")) as db, db:
            db.execute("CREATE TABLE inventory (file_name TEXT, stock_count INTEGER)")
            db.execute("INSERT INTO inventory VALUES ('packet.pdf', 7)")
            db.execute("CREATE TABLE print_queue (tasks TEXT)")
            db.execute("INSERT INTO print_queue VALUES ('saved unfinished queue')")
        backup = app.install_staged_update(plan, base, target, candidate)
        self.assertEqual(target.read_bytes(), self.data)
        self.assertEqual((backup / "master_app.exe").read_bytes(), b"MZold app")
        with closing(sqlite3.connect(backup / "inventory.db")) as db, db:
            self.assertEqual(db.execute("SELECT stock_count FROM inventory").fetchone(), (7,))
            self.assertEqual(db.execute("SELECT tasks FROM print_queue").fetchone(), ("saved unfinished queue",))
        self.assertEqual(config.read_text(), '{"excel_file_path": "Z:/tracking.xlsx"}')
        self.assertEqual(pdf.read_bytes(), b"test pdf")
        self.assertEqual(sumatra.read_bytes(), b"MZportable viewer")

    def test_install_failure_leaves_old_exe_and_backup(self):
        helper, path = self.plan()
        plan, base, target, candidate = app.validate_update_plan(path, helper)
        with patch.object(app.os, "replace", side_effect=PermissionError("Windows blocked replacement")), \
             patch.object(app.time, "monotonic", side_effect=[0, 21]):
            with self.assertRaises(PermissionError):
                app.install_staged_update(plan, base, target, candidate)
        self.assertEqual(target.read_bytes(), b"MZold app")
        backups = list((self.base / "update-backups").iterdir())
        self.assertEqual((backups[0] / "master_app.exe").read_bytes(), b"MZold app")

    @unittest.skipUnless(sys.platform == "win32", "Windows process and byte-range locks")
    def test_windows_parent_wait_and_directory_lock(self):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.2)"])
        try:
            app.wait_for_parent(child.pid, timeout=10)
            child.wait(timeout=1)
        finally:
            if child.poll() is None:
                child.kill()
        with app.app_directory_lock(self.base):
            with self.assertRaises(OSError):
                with app.app_directory_lock(self.base):
                    pass
        with app.app_directory_lock(self.base):
            pass


if __name__ == "__main__":
    unittest.main()
