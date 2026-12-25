import os
import sys
import sqlite3
import json
import threading
import subprocess
import time
from functools import wraps
from typing import NamedTuple
from datetime import datetime, timedelta
# The updater uses only the Python standard library so its helper can run
# before Tkinter, the AI client, or the inventory engine starts.
import hashlib
import re
import shutil
import uuid
from contextlib import closing, contextmanager
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse, quote
from urllib.request import Request, urlopen

APP_VERSION = "2.0.1"
UPDATE_REPOSITORY = "Vansh2008s/Printing-App"
RELEASE_PAGE = f"https://github.com/{UPDATE_REPOSITORY}/releases"
MAX_UPDATE_BYTES = 180 * 1024 * 1024


def version_tuple(value):
    match = re.fullmatch(r"(?:desktop-v|v)?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)", value)
    if match is None:
        raise ValueError("Use a release version such as 2.0.1.")
    return tuple(int(part) for part in match.groups())


def file_sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def release_asset_url(url, tag, name):
    expected = f"https://github.com/{UPDATE_REPOSITORY}/releases/download/{quote(tag, safe='')}/{name}"
    if url != expected:
        raise ValueError("The release download does not belong to the configured GitHub repository.")
    return url


def github_request(url):
    return urlopen(Request(url, headers={"User-Agent": f"SmartMath-Print-Manager/{APP_VERSION}",
                                         "Accept": "application/vnd.github+json"}), timeout=30)


def read_update_json(url):
    with github_request(url) as response:
        raw = response.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise ValueError("GitHub returned an oversized update description.")
    return json.loads(raw)


def check_github_update():
    url = f"https://api.github.com/repos/{UPDATE_REPOSITORY}/releases/latest"
    try:
        release = read_update_json(url)
    except HTTPError as exc:
        if exc.code == 404:
            return None
        if exc.code in (403, 429):
            raise RuntimeError("GitHub is limiting update checks. Try again later.") from exc
        raise
    if release.get("draft") or release.get("prerelease"):
        return None
    assets = {asset["name"]: asset for asset in release.get("assets", [])}
    # Earlier releases in this repository belong to the legacy C# app.
    if "update-manifest.json" not in assets:
        return None
    tag = release["tag_name"]
    remote_version = version_tuple(tag)
    if remote_version <= version_tuple(APP_VERSION):
        return None
    manifest_url = release_asset_url(assets["update-manifest.json"]["browser_download_url"], tag, "update-manifest.json")
    manifest = read_update_json(manifest_url)
    if manifest.get("version") != ".".join(map(str, remote_version)):
        raise ValueError("The release version and update description disagree.")
    if manifest.get("asset") != "master_app.exe":
        raise ValueError("This release does not contain the expected app.")
    if not re.fullmatch(r"[a-f0-9]{64}", manifest.get("sha256", "")):
        raise ValueError("The release is missing a valid file checksum.")
    size = manifest.get("size")
    if type(size) is not int or not 0 < size <= MAX_UPDATE_BYTES:
        raise ValueError("The release has an invalid download size.")
    asset = assets.get("master_app.exe", {})
    if asset.get("size") != size:
        raise ValueError("The release asset size does not match its description.")
    download_url = release_asset_url(asset.get("browser_download_url", ""), tag, "master_app.exe")
    return dict(manifest, download_url=download_url, tag=tag)


def download_update(update, directory, progress=None):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=False)
    target = directory / "master_app.exe"
    expected_size = update["size"]
    received = 0
    try:
        with github_request(update["download_url"]) as response, open(target, "xb") as output:
            final_url = urlparse(response.geturl())
            if final_url.scheme != "https" or final_url.hostname not in {
                    "github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com"}:
                raise ValueError("GitHub redirected the download to an unexpected host.")
            while True:
                block = response.read(1024 * 1024)
                if not block:
                    break
                received += len(block)
                if received > expected_size or received > MAX_UPDATE_BYTES:
                    raise ValueError("The update download exceeded its expected size.")
                output.write(block)
                if progress:
                    progress(received, expected_size)
        if received != expected_size or file_sha256(target) != update["sha256"]:
            raise ValueError("The downloaded file failed verification. Check for updates again.")
        with open(target, "rb") as stream:
            if stream.read(2) != b"MZ":
                raise ValueError("The download is not a Windows application.")
        return target
    except Exception:
        shutil.rmtree(directory, ignore_errors=True)
        raise


def prepare_update_helper(directory, update, executable):
    directory = Path(directory).resolve()
    executable = Path(executable).resolve()
    if directory.parent != executable.parent / ".updates":
        raise ValueError("The update must be staged beside the installed application.")
    helper = directory / "update-helper.exe"
    shutil.copy2(executable, helper)
    plan = {"target_name": executable.name, "sha256": update["sha256"], "size": update["size"],
            "version": update["version"], "parent_pid": os.getpid()}
    path = directory / "plan.json"
    path.write_text(json.dumps(plan), encoding="utf-8")
    return helper, path


def validate_update_plan(plan_path, helper_executable):
    helper = Path(helper_executable).resolve()
    plan_path = Path(plan_path).resolve()
    session = helper.parent
    if (helper.name != "update-helper.exe" or session.parent.name != ".updates"
            or plan_path != session / "plan.json"):
        raise ValueError("The update helper was started with an invalid plan location.")
    base = session.parent.parent
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    name = plan.get("target_name", "")
    if not re.fullmatch(r"[A-Za-z0-9_(). -]+\.exe", name, flags=re.IGNORECASE):
        raise ValueError("The update plan contains an invalid app filename.")
    target = base / name
    if target.is_symlink() or not target.is_file():
        raise ValueError("The original application is missing or is a file link.")
    version_tuple(plan["version"])
    if type(plan.get("parent_pid")) is not int or plan["parent_pid"] <= 0:
        raise ValueError("The update plan contains an invalid app process.")
    candidate = session / "master_app.exe"
    size = plan.get("size")
    if type(size) is not int or not 0 < size <= MAX_UPDATE_BYTES:
        raise ValueError("The staged update has an invalid size.")
    if candidate.is_symlink() or candidate.stat().st_size != size or file_sha256(candidate) != plan["sha256"]:
        raise ValueError("The staged update failed verification.")
    with open(candidate, "rb") as stream:
        if stream.read(2) != b"MZ":
            raise ValueError("The staged file is not a Windows application.")
    return plan, base, target, candidate


def wait_for_parent(pid, timeout=120):
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.OpenProcess(0x00100000, False, pid)
    if not handle:
        if ctypes.get_last_error() == 87:  # Parent already exited.
            return
        raise OSError("Windows could not wait for the running app to close.")
    try:
        if kernel.WaitForSingleObject(handle, timeout * 1000) != 0:
            raise RuntimeError("The app is still running. Close it before trying the update again.")
    finally:
        kernel.CloseHandle(handle)


@contextmanager
def app_directory_lock(base):
    import msvcrt
    with open(Path(base) / ".print-manager.lock", "a+b") as lock:
        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        try:
            yield
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


def install_staged_update(plan, base, target, candidate):
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8]
    backup = base / "update-backups" / stamp
    backup.mkdir(parents=True, exist_ok=False)
    shutil.copy2(target, backup / target.name)
    database = base / "inventory.db"
    if database.exists():
        with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as source:
            with closing(sqlite3.connect(backup / "inventory.db")) as destination:
                source.backup(destination)
    # Both paths are on the app's volume. The replacement either succeeds as
    # one rename or leaves the old executable in place.
    if file_sha256(candidate) != plan["sha256"]:
        raise ValueError("The staged update changed before installation.")
    deadline = time.monotonic() + 20
    while True:
        try:
            os.replace(candidate, target)
            break
        except PermissionError:
            # A one-file bootloader may need a moment to release its mapping
            # after the Python child exits. Leave the old app intact on failure.
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.5)
    return backup


def apply_staged_update(plan_path):
    import ctypes
    base = target = None
    try:
        plan, base, target, candidate = validate_update_plan(plan_path, sys.executable)
        wait_for_parent(plan["parent_pid"])
        with app_directory_lock(base):
            backup = install_staged_update(plan, base, target, candidate)
        subprocess.Popen([str(target)], cwd=str(base))
        return 0
    except Exception as exc:
        if base is not None:
            try:
                (base / "update-error.txt").write_text(str(exc), encoding="utf-8")
            except OSError:
                pass
        ctypes.windll.user32.MessageBoxW(None,
            f"The update could not finish.\n\n{exc}\n\nYour local data is saved. You can reopen the app from its folder.",
            "Daily Print Manager Update", 0x10)
        return 1


if __name__ == "__main__" and len(sys.argv) == 2 and sys.argv[1] == "--version":
    print(APP_VERSION)
    raise SystemExit(0)

if __name__ == "__main__" and len(sys.argv) == 3 and sys.argv[1] == "--apply-update":
    raise SystemExit(apply_staged_update(sys.argv[2]))


import tkinter as tk
from tkinter import messagebox, filedialog, ttk, scrolledtext, simpledialog

import pandas as pd
import win32print
from google import genai

# Determine base path so it works perfectly as a standalone .exe
def get_base_path():
    if getattr(sys, 'frozen', False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))

CONFIG_FILE = os.path.join(get_base_path(), "config.json")
DB_FILE = os.path.join(get_base_path(), "inventory.db")
# Place SumatraPDF.exe (portable, no install needed) next to this script/exe.
SUMATRA_EXE = os.path.join(get_base_path(), "SumatraPDF.exe")

def open_file_externally(file_path):
    """Safely opens a local file using the system's default application."""
    if not file_path or not os.path.exists(file_path):
        raise FileNotFoundError(f"PDF file not found at path:\n{file_path}")

    if sys.platform == "win32":
        os.startfile(file_path)
    elif sys.platform == "darwin":
        subprocess.run(["open", file_path])
    else:
        subprocess.run(["xdg-open", file_path])

# ==========================================
# 1. THE ENGINE CORE
# ==========================================
class PrintResult(NamedTuple):
    submitted: int
    uncertain: int = 0
    detail: str = ""


def synchronized(method):
    """Serialize access to the engine's connection, cursor and current plan."""
    @wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return wrapper


def when_idle(method):
    @wraps(method)
    def wrapper(self, *args, **kwargs):
        if self._busy:
            return
        return method(self, *args, **kwargs)
    return wrapper


class TutoringPrintEngine:
    def __init__(self, excel_file_path="", gemini_api_key=""):
        self._lock = threading.RLock()
        self.configure(excel_file_path, gemini_api_key)
        self.last_in_stock_schedule = []
        self.last_print_schedule = []
        self.conn = sqlite3.connect(DB_FILE, check_same_thread=False)
        self.cursor = self.conn.cursor()
        self._setup_db()
        self._load_queue()
        self.recalculate_preview_groups()

    @synchronized
    def _setup_db(self):
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS inventory (
                file_name TEXT PRIMARY KEY, file_path TEXT, stock_count INTEGER DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS print_queue (
                id INTEGER PRIMARY KEY CHECK(id = 1), revision INTEGER NOT NULL, tasks TEXT NOT NULL
            );
            INSERT OR IGNORE INTO print_queue VALUES (1, 0, '[]');
            CREATE TABLE IF NOT EXISTS print_history (
                id INTEGER PRIMARY KEY, recorded_at TEXT NOT NULL, assignment_date TEXT NOT NULL,
                student TEXT NOT NULL, packet TEXT NOT NULL, shorthand TEXT NOT NULL,
                copies INTEGER NOT NULL, stock INTEGER NOT NULL, printer TEXT NOT NULL,
                action TEXT NOT NULL, pending INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS history_assignment ON print_history(assignment_date, student COLLATE NOCASE);
            CREATE TABLE IF NOT EXISTS approved_matches (
                scope TEXT NOT NULL, shorthand TEXT NOT NULL, packet TEXT NOT NULL,
                PRIMARY KEY (scope, shorthand, packet)
            );
        """)

    def configure(self, excel_path, api_key, match_context=""):
        client = genai.Client(api_key=api_key) if api_key else None
        self.excel_file_path = excel_path
        self.ai_client = client
        self.match_context = match_context.strip()
        self.gemini_status = "Key entered" if api_key else "Add API key"

    def _load_queue(self):
        row = self.conn.execute("SELECT revision, tasks FROM print_queue WHERE id = 1").fetchone()
        self.queue_revision, payload = row
        self.last_parsed_schedule = json.loads(payload)

    def _write_queue(self, tasks):
        # Caller commits the queue together with any stock and history changes.
        payload = json.dumps([task for task in tasks if task["copies_needed"] > 0], ensure_ascii=False)
        result = self.conn.execute(
            "UPDATE print_queue SET revision = revision + 1, tasks = ? WHERE id = 1 AND revision = ?",
            (payload, self.queue_revision))
        if result.rowcount != 1:
            raise RuntimeError("The saved queue changed in another window. Close and reopen the app.")

    @synchronized
    def save_queue(self, tasks):
        try:
            with self.conn:
                self._write_queue(tasks)
        except Exception:
            self._load_queue()
            self.recalculate_preview_groups()
            raise
        self.queue_revision += 1
        self.last_parsed_schedule = tasks
        self.recalculate_preview_groups()

    def _record_progress(self, task, updated, *, stock=0, copies=0, printer="", action=""):
        with self.conn:
            # Take the SQLite write lock before changing other tables.
            self._write_queue(updated)
            if stock:
                result = self.conn.execute(
                    "UPDATE inventory SET stock_count = stock_count - ? WHERE file_name = ? AND stock_count >= ?",
                    (stock, task["file_name"], stock))
                if result.rowcount != 1:
                    raise RuntimeError("Stock changed during printing. Check the saved queue before continuing.")
            if action:
                self.conn.execute("""
                    INSERT INTO print_history
                    (recorded_at, assignment_date, student, packet, shorthand, copies, stock, printer, action, pending)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (datetime.now().isoformat(timespec="seconds"), task.get("date", ""),
                      task["student"], task["file_name"], task.get("match_key", ""), copies, stock, printer,
                      action, copies if task.get("kind") == "restock" else 0))
        self.queue_revision += 1
        self.last_parsed_schedule = updated

    @synchronized
    def print_history(self):
        return self.conn.execute("""
            SELECT recorded_at, assignment_date, student, packet, copies, stock, printer, action
            FROM print_history ORDER BY id DESC LIMIT 500
        """).fetchall()

    @synchronized
    def reprint_warnings(self):
        warnings = set()
        needs_print = {item["task_index"] for item in self.last_print_schedule}
        for index, task in enumerate(self.last_parsed_schedule):
            if index not in needs_print or task.get("kind") == "restock" or task.get("started"):
                continue
            previous = self.conn.execute("""
                SELECT 1 FROM print_history
                WHERE assignment_date = ? AND student = ? COLLATE NOCASE AND copies > 0
                  AND (packet = ? OR (shorthand <> '' AND shorthand = ?))
                  AND action IN ('Submitted', 'Confirmed printed') LIMIT 1
            """, (task.get("date", ""), task["student"], task["file_name"], task.get("match_key", ""))).fetchone()
            if previous:
                warnings.add(f"{task['student']} / {task['file_name']}")
        return sorted(warnings)

    @synchronized
    def pending_restock(self):
        return self.conn.execute("""
            SELECT packet, SUM(pending) FROM print_history WHERE pending > 0 GROUP BY packet ORDER BY packet
        """).fetchall()

    @synchronized
    def confirm_restock(self, packet, expected, confirmed):
        if type(confirmed) is not int or not 0 <= confirmed <= expected:
            raise ValueError("Enter the number of complete copies that made it to the shelf.")
        with self.conn:
            result = self.conn.execute("""
                UPDATE print_history SET pending = 0 WHERE packet = ? AND pending > 0
                RETURNING copies
            """, (packet,))
            if sum(row[0] for row in result) != expected:
                raise RuntimeError("Restock submissions changed. Refresh and check the printed copies again.")
            result = self.conn.execute("UPDATE inventory SET stock_count = stock_count + ? WHERE file_name = ?",
                                       (confirmed, packet))
            if result.rowcount != 1:
                raise ValueError("The packet is no longer in inventory.")
            self.conn.execute("""
                INSERT INTO print_history (recorded_at, assignment_date, student, packet, shorthand,
                copies, stock, printer, action, pending) VALUES (?, '', 'Shelf restock', ?, '', 0, ?, '', ?, 0)
            """, (datetime.now().isoformat(timespec="seconds"), packet, confirmed, "Added to shelf"))
        self.recalculate_preview_groups()

    @staticmethod
    def shorthand_key(text):
        return " ".join(text.casefold().split())

    @synchronized
    def remember_match(self, task):
        scope = self.shorthand_key(task.get("context", ""))
        key = task.get("match_key", "")
        if not scope or not key or task["copies_needed"] != 1 or task.get("started"):
            raise ValueError("Approve a fresh one-copy assignment with one student, one shorthand and a matching context.")
        with self.conn:
            self.conn.execute("INSERT OR IGNORE INTO approved_matches VALUES (?, ?, ?)",
                              (scope, key, task["file_name"]))
        return self.conn.execute("SELECT COUNT(*) FROM approved_matches WHERE scope = ? AND shorthand = ?",
                                 (scope, key)).fetchone()[0] == 1

    @synchronized
    def forget_matches(self, task):
        with self.conn:
            self.conn.execute("DELETE FROM approved_matches WHERE scope = ? AND shorthand = ?",
                              (self.shorthand_key(task.get("context", "")), task.get("match_key", "")))

    @staticmethod
    def simple_source(row):
        student = row["students"].strip()
        shorthand = row.get("original", row["shorthand"]).strip()
        if (student and ";" not in student and shorthand and ";" not in shorthand and "+" not in shorthand
                and not shorthand.startswith("(")
                and not {"cont", "contd", "due", "sb", "sd"}.intersection(shorthand.casefold().split())):
            return student, shorthand
        return None

    def _source_for_task(self, task, rows):
        student = self.shorthand_key(task["student"])
        candidates = [row for row in rows if student in
                      {self.shorthand_key(name) for name in row["students"].split(";")}]
        row = next((row for row in candidates if row["row_num"] == task.get("row_num")), None)
        if row is None and len(candidates) == 1:
            row = candidates[0]
        if row is None:
            return {"shorthand": "Source row could not be verified"}
        original = row.get("original", row["shorthand"])
        part = task.get("matched_shorthand")
        parts = [text.strip() for text in original.split(";")]
        result = {"shorthand": part if isinstance(part, str) and part in parts else original,
                  "original_shorthand": original, "source_row": row["row_num"]}
        if self.simple_source(row):
            result["match_key"] = self.shorthand_key(original)
        return result

    def _map_assignments(self, rows, filenames):
        unresolved, mapped = [], []
        available = set(filenames)
        scope = self.shorthand_key(self.match_context)
        for row in rows:
            simple = self.simple_source(row)
            if scope and simple:
                student, shorthand = simple
                approved = self.conn.execute(
                    "SELECT packet FROM approved_matches WHERE scope = ? AND shorthand = ?",
                    (scope, self.shorthand_key(shorthand))).fetchall()
                if len(approved) == 1 and approved[0][0] in available:
                    mapped.append({"student": student, "file_name": approved[0][0], "copies_needed": 1,
                                   "row_num": row["row_num"], "learned": True})
                    continue
            unresolved.append(row)
        if unresolved:
            mapped.extend(self._parse_with_ai(unresolved, filenames))
        enriched = [dict(task, **self._source_for_task(task, rows), context=self.match_context)
                    for task in mapped]
        return sorted(enriched, key=lambda task: task.get("source_row", float("inf")))

    @synchronized
    def close(self):
        self.conn.close()

    @synchronized
    def sync_folders(self, root_directory):
        if not os.path.isdir(root_directory):
            raise FileNotFoundError(f"Packet folder not found:\n{root_directory}")
        discovered = {}
        for dirpath, _, filenames in os.walk(root_directory):
            for file in filenames:
                if file.lower().endswith('.pdf'):
                    discovered.setdefault(file.casefold(), []).append(
                        (file, os.path.abspath(os.path.join(dirpath, file))))
        duplicates = []
        with self.conn:
            for matches in discovered.values():
                if len(matches) > 1:
                    duplicates.append(matches[0][0])
                    continue  # A filename alone cannot identify these safely.
                file_name, full_path = matches[0]
                self.cursor.execute('''
                    INSERT INTO inventory (file_name, file_path, stock_count)
                    VALUES (?, ?, 0)
                    ON CONFLICT(file_name) DO UPDATE SET file_path = excluded.file_path
                ''', (file_name, full_path))
        self.recalculate_preview_groups()
        if duplicates:
            self._append_log("Folder sync skipped ambiguous duplicate filenames: " + repr(duplicates))
        return duplicates

    @synchronized
    def get_inventory_items(self, search_query=""):
        self.cursor.execute(
            "SELECT file_name, stock_count FROM inventory WHERE file_name LIKE ? ORDER BY file_name ASC",
            (f"%{search_query}%",))
        return self.cursor.fetchall()

    @synchronized
    def get_item_path(self, file_name):
        self.cursor.execute("SELECT file_path FROM inventory WHERE file_name = ?", (file_name,))
        row = self.cursor.fetchone()
        return row[0] if row else None

    @synchronized
    def update_packet_stock(self, file_name, new_stock):
        if type(new_stock) is not int or new_stock < 0:
            raise ValueError("Stock must be a non-negative whole number.")
        with self.conn:
            self.cursor.execute("UPDATE inventory SET stock_count = ? WHERE file_name = ?",
                                (new_stock, file_name))
            if self.cursor.rowcount != 1:
                raise ValueError(f"Packet is not in inventory: {file_name}")
        self.recalculate_preview_groups()

    @synchronized
    def _append_log(self, text):
        try:
            with open(os.path.join(get_base_path(), "test_print_log.txt"), "a", encoding="utf-8") as log:
                log.write(text + "\n")
        except OSError:
            # The database remains the record of submitted copies and shelf use.
            return

    @synchronized
    def preview_daily_prints(self, target_date_input):
        if any(task.get("uncertain_copies") for task in self.last_parsed_schedule):
            raise RuntimeError("Resolve the previous submission before creating another preview.")
        if not os.path.isfile(self.excel_file_path):
            raise FileNotFoundError("Choose the tracking workbook in Settings.")
        try:
            df = pd.read_excel(self.excel_file_path, sheet_name="Data Entry")
        except Exception:
            df = pd.read_excel(self.excel_file_path, sheet_name=0)

        df = df.fillna("")
        all_rows = df.values.tolist()

        raw_tasks = []
        matched_debug_lines = []

        target_dt_obj = None
        for fmt in ("%b %d, %Y", "%Y-%m-%d", "%m/%d/%Y", "%B %d, %Y"):
            try:
                target_dt_obj = datetime.strptime(target_date_input.strip(), fmt).date()
                break
            except Exception:
                pass

        for idx, row in enumerate(all_rows, start=2):
            if len(row) > 0 and str(row[0]).strip():
                raw_val = row[0]
                date_str = str(raw_val).strip()

                is_target_date = False

                if isinstance(raw_val, (datetime, pd.Timestamp)):
                    if target_dt_obj and raw_val.date() == target_dt_obj:
                        is_target_date = True
                else:
                    if target_date_input.lower() in date_str.lower():
                        is_target_date = True
                    else:
                        for fmt in ("%b %d, %Y", "%Y-%m-%d", "%m/%d/%Y", "%B %d, %Y", "%Y-%m-%d %H:%M:%S"):
                            try:
                                row_dt = datetime.strptime(date_str, fmt).date()
                                if target_dt_obj and row_dt == target_dt_obj:
                                    is_target_date = True
                                    break
                            except Exception:
                                pass

                if not is_target_date:
                    continue

                students = str(row[8]).strip() if len(row) > 8 else "Unknown Students"
                shorthand_raw = str(row[9]).strip() if len(row) > 9 else ""

                matched_debug_lines.append(f"[ROW {idx}] Date: '{date_str}' | Students: '{students}' | Shorthand: '{shorthand_raw}'")

                if not shorthand_raw:
                    continue

                parts = shorthand_raw.split(';')
                valid_parts = []
                for part in parts:
                    p_lower = part.strip().lower()
                    if p_lower in ["cont", "contd", "due", "sb"]:
                        continue
                    for tag in ["+sb", "+cont", "+contd", "+due", "+sd", " sb", " cont", " due"]:
                        p_lower = p_lower.replace(tag, "")

                    cleaned_part = p_lower.strip()
                    if cleaned_part:
                        valid_parts.append(part.strip())

                if not valid_parts:
                    continue

                cleaned_shorthand = "; ".join(valid_parts)
                raw_tasks.append({"row_num": idx, "students": students, "shorthand": cleaned_shorthand, "original": shorthand_raw})

        log_path = os.path.join(get_base_path(), "test_print_log.txt")
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(f"\n=== PRINT PREVIEW LOG FOR TARGET DATE: {target_date_input} ===\n\n")
            f.write("--- ROWS FOUND MATCHING DATE IN EXCEL ---\n")
            if matched_debug_lines:
                for line in matched_debug_lines:
                    f.write(line + "\n")
            else:
                f.write("No matching rows found in the sheet for this date.\n")
            f.write("\n----------------------------------------------\n\n")

        if not raw_tasks:
            raise ValueError(f"No valid print tasks found for target date: '{target_date_input}'. Check Column A or your date format.")

        self.cursor.execute("SELECT file_name FROM inventory ORDER BY file_name ASC")
        master_files = [row[0] for row in self.cursor.fetchall()]

        assignments = self._map_assignments(raw_tasks, master_files)
        date = target_dt_obj.isoformat() if target_dt_obj else target_date_input.strip()
        for task in assignments:
            task["date"] = date
        restocks = [task for task in self.last_parsed_schedule if task.get("kind") == "restock"]
        self.save_queue(assignments + restocks)

    @synchronized
    def validate_schedule(self, tasks, allow_progress=False):
        if not isinstance(tasks, list):
            raise ValueError("The packet mapping must be a JSON list. Generate the preview again.")
        known = {name for name, _ in self.get_inventory_items()}
        validated = []
        for index, task in enumerate(tasks, start=1):
            if not isinstance(task, dict):
                raise ValueError(f"Assignment {index} is not an object.")
            student = task.get('student')
            file_name = task.get('file_name')
            copies = task.get('copies_needed', 1)
            if not isinstance(student, str) or not student.strip():
                raise ValueError(f"Assignment {index} has no valid student name.")
            if not isinstance(file_name, str) or file_name not in known:
                raise ValueError(f"Assignment {index} refers to a packet outside inventory: {file_name!r}")
            if type(copies) is not int or copies < (0 if allow_progress else 1):
                raise ValueError(f"Assignment {index} needs a positive whole-number copy count.")
            uncertain = task.get('uncertain_copies', 0) if allow_progress else 0
            if type(uncertain) is not int or not 0 <= uncertain <= copies:
                raise ValueError(f"Assignment {index} has invalid pending submission information.")
            item = {'student': student.strip(), 'file_name': file_name, 'copies_needed': copies}
            if allow_progress:
                for field in ("shorthand", "original_shorthand", "source_row", "match_key", "context", "date",
                              "kind", "started", "learned", "pending_printer"):
                    if field in task:
                        item[field] = task[field]
            if uncertain:
                item['uncertain_copies'] = uncertain
            validated.append(item)
        return validated

    @synchronized
    def add_manual_task(self, student_name, file_name, copies_needed, date="", restock=False):
        task = self.validate_schedule([{
            "student": "Shelf restock" if restock else (student_name or "General / Manual Print"),
            "file_name": file_name, "copies_needed": copies_needed}])[0]
        task["date"] = date or datetime.now().date().isoformat()
        if restock:
            task["kind"] = "restock"
        self.save_queue(self.last_parsed_schedule + [task])

    @synchronized
    def recalculate_preview_groups(self):
        self.last_print_schedule = []
        self.last_in_stock_schedule = []
        self.cursor.execute("SELECT file_name, stock_count FROM inventory")
        stock_map = {row[0]: max(0, int(row[1] or 0)) for row in self.cursor.fetchall()}
        for idx, task in enumerate(self.last_parsed_schedule):
            needed = task.get('copies_needed', 1)
            if needed <= 0:
                continue
            file_name = task['file_name']
            available = stock_map.get(file_name, 0)
            from_stock = 0 if task.get("kind") == "restock" else min(needed, available)
            deficit = needed - from_stock
            entry = {'task_index': idx, 'student': task.get('student', 'General / Manual Print'),
                     'file_name': file_name, 'uncertain_copies': task.get('uncertain_copies', 0)}
            if from_stock:
                self.last_in_stock_schedule.append(dict(entry, copies=from_stock))
            if deficit:
                self.last_print_schedule.append(dict(entry, copies=deficit))
            stock_map[file_name] = available - from_stock

    @synchronized
    def resolve_uncertain_task(self, task_index, was_printed):
        task = self.last_parsed_schedule[task_index]
        uncertain = task.get("uncertain_copies", 0)
        if not uncertain:
            return
        updated = self.last_parsed_schedule.copy()
        revised = dict(task)
        revised.pop("uncertain_copies", None)
        revised.pop("pending_printer", None)
        if was_printed:
            revised["copies_needed"] -= uncertain
            revised["started"] = True
        updated[task_index] = revised
        self._record_progress(task, updated, copies=uncertain if was_printed else 0,
                              printer=task.get("pending_printer", ""),
                              action="Confirmed printed" if was_printed else "Cleared for retry")
        self.recalculate_preview_groups()

    _sumatra_unblocked = False

    def _ensure_sumatra_ready(self):
        if TutoringPrintEngine._sumatra_unblocked:
            return
        TutoringPrintEngine._sumatra_unblocked = True

        if not os.path.exists(SUMATRA_EXE):
            return

        escaped_path = SUMATRA_EXE.replace("'", "''")
        try:
            subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", f"Unblock-File -LiteralPath '{escaped_path}'"],
                capture_output=True, timeout=15,
            )
        except Exception:
            pass

        settings_path = os.path.join(os.path.dirname(SUMATRA_EXE), "SumatraPDF-settings.txt")
        try:
            if not os.path.exists(settings_path):
                with open(settings_path, "w", encoding="utf-8") as f:
                    f.write("CheckForUpdates = false\n")
            else:
                with open(settings_path, "r", encoding="utf-8") as f:
                    content = f.read()
                if "CheckForUpdates" not in content:
                    with open(settings_path, "a", encoding="utf-8") as f:
                        f.write("\nCheckForUpdates = false\n")
        except Exception:
            pass

    def _print_via_sumatra(self, file_path, printer_name, copies=1):
        """Submit complete single-copy documents; works with portable Sumatra 3.6.1.

        A nonzero exit or timeout may occur after pages reached the spooler.
        Report that copy as uncertain instead of automatically printing it again.
        """
        if not os.path.isfile(SUMATRA_EXE):
            return PrintResult(0, 0, f"SumatraPDF.exe not found at {SUMATRA_EXE}")
        self._ensure_sumatra_ready()
        submitted = 0
        for _ in range(copies):
            try:
                proc = subprocess.run(
                    [SUMATRA_EXE, "-print-to", printer_name,
                     "-print-settings", "1x,duplex", "-silent", "-exit-when-done", file_path],
                    capture_output=True, text=True, errors="replace", timeout=60,
                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            except subprocess.TimeoutExpired:
                return PrintResult(submitted, 1, "SumatraPDF timed out. Check the printer queue/output for the last copy before retrying.")
            except OSError as exc:
                return PrintResult(submitted, 0, f"Could not start SumatraPDF: {exc}")
            if proc.returncode != 0:
                return PrintResult(submitted, 1,
                    f"SumatraPDF exit code {proc.returncode}: {(proc.stderr or '').strip() or '(no detail)'}. "
                    "Check the printer queue/output for the last copy before retrying.")
            submitted += 1
            if submitted < copies:
                time.sleep(2.0)
        return PrintResult(submitted, 0, "Submitted complete copies with duplex requested.")

    def _print_via_shell_verb(self, file_path, printer_name, copies=1):
        # Kept as a compatibility entry point. Shell verbs cannot reliably pass
        # quantity/duplex to arbitrary PDF handlers or establish submission status.
        return False, "Use SumatraPDF.exe beside the app to preserve copy count, packet order and duplex settings."

    @synchronized
    def _resolve_packet_path(self, file_name):
        path = self.get_item_path(file_name)
        if path and os.path.isfile(path):
            return path
        matches = []
        for root, _, files in os.walk(get_base_path()):
            if file_name in files:
                matches.append(os.path.join(root, file_name))
        if len(matches) == 1:
            with self.conn:
                self.cursor.execute("UPDATE inventory SET file_path = ? WHERE file_name = ?",
                                    (matches[0], file_name))
            return matches[0]
        reason = "Multiple matching PDFs" if matches else "PDF not found"
        raise FileNotFoundError(f"{reason}: {file_name}\nUse Sync Folders to select the current master packet folder.")

    @synchronized
    def execute_prints(self, selected_printer=None, stop=None, progress=None):
        stop = stop or threading.Event()
        progress = progress or (lambda *args: None)
        schedule = self.validate_schedule(self.last_parsed_schedule, allow_progress=True)
        if any(task.get("uncertain_copies") for task in schedule):
            raise RuntimeError("Check the previous submission's printer output before retrying it.")
        self.recalculate_preview_groups()
        _, to_print = self.preview_totals()
        printer = selected_printer or (win32print.GetDefaultPrinter() if to_print else "")
        names = {item["file_name"] for item in self.last_print_schedule}
        paths = {name: self._resolve_packet_path(name) for name in names}
        if paths and not os.path.isfile(SUMATRA_EXE):
            raise FileNotFoundError(f"Place portable SumatraPDF.exe beside the app:\n{SUMATRA_EXE}")
        submitted_total = stock_total = 0
        self._append_log(f"\n--- Print run {datetime.now():%Y-%m-%d %H:%M:%S} | {printer} ---")
        index = 0
        try:
            while index < len(self.last_parsed_schedule) and not stop.is_set():
                tasks = self.last_parsed_schedule
                task = tasks[index]
                name = task["file_name"]
                needed = task["copies_needed"]
                if needed <= 0:
                    index += 1
                    continue
                row = self.conn.execute("SELECT stock_count FROM inventory WHERE file_name = ?", (name,)).fetchone()
                on_shelf = max(0, int(row[0] or 0))
                allocation = min(needed, on_shelf) if task.get("kind") != "restock" else 0
                if allocation == needed:
                    updated = tasks.copy()
                    updated[index] = dict(task, copies_needed=0)
                    self._record_progress(task, updated, stock=allocation, action="Used shelf stock")
                    stock_total += allocation
                    index += 1
                    continue

                if name not in paths:
                    paths[name] = self._resolve_packet_path(name)
                copy_number = submitted_total + 1
                progress(name, copy_number, to_print, submitted_total)
                if stop.is_set():
                    break

                # Persist the in-flight copy before calling Windows. A restart can
                # then reconcile an interrupted submission without resending it.
                staged = tasks.copy()
                staged[index] = dict(task, uncertain_copies=1, pending_printer=printer)
                self._record_progress(task, staged)
                result = self._print_via_sumatra(paths[name], printer, 1)
                if result.uncertain:
                    raise RuntimeError(f"{name}\n{result.detail}")

                updated = tasks.copy()
                used_stock = allocation if result.submitted else 0
                updated[index] = dict(task, copies_needed=needed - used_stock - result.submitted)
                if result.submitted:
                    updated[index]["started"] = True
                self._record_progress(
                    task, updated, stock=used_stock, copies=result.submitted, printer=printer,
                    action="Submitted" if result.submitted else "Failed to launch")
                self._append_log(f"{name} | {task['student']} | submitted {result.submitted} | stock {used_stock} | {result.detail}")
                if not result.submitted:
                    raise RuntimeError(f"{name}\n{result.detail}")
                submitted_total += result.submitted
                stock_total += used_stock
                progress(name, copy_number, to_print, submitted_total)
        finally:
            self.last_parsed_schedule = [task for task in self.last_parsed_schedule if task["copies_needed"] > 0]
            self.recalculate_preview_groups()
        self._append_log(f"Copies submitted: {submitted_total} | shelf stock used: {stock_total}")
        return {"submitted": submitted_total, "stock_used": stock_total}

    def preview_totals(self):
        return (sum(item["copies"] for item in self.last_in_stock_schedule),
                sum(item["copies"] for item in self.last_print_schedule))

    @synchronized
    def _parse_with_ai(self, raw_tasks, master_files):
        if self.ai_client is None:
            raise ValueError("Enter the Gemini API key in Settings to interpret unmatched assignments.")
        prompt = f"""
        Map the following daily tutoring tasks to the exact file names from the master file list.
        Master File List: {master_files}

        Raw Daily Tasks:
        {raw_tasks}

        Instructions:
        1. Analyze the student list (separated by semicolons) and the shorthand instructions (separated by semicolons) for each row.
        2. Handle hybrid shorthand mapping rules:
           - Default / untagged shorthand items map positionally to the next unassigned student in order.
           - Shorthand items preceded by explicit name tags in parentheses (e.g., `(Ma-Aleen) packet_name`) apply ONLY to those specific named students, regardless of position, and do not consume the positional slot for other students.
        3. Match shorthand abbreviations accurately to the closest matching master file name. Avoid false abbreviation matches (e.g., do not map partial initials like 'M-A' to unrelated files like 'Math-Aids').
        4. Carefully analyze student names and shorthand instructions. If a student has 'cont', 'contd', or 'due' indicated for them, exclude them from needing a new print job for that item.

        5. Include the original row_num for each assignment. Copy the exact matching segment from the original
           shorthand cell into matched_shorthand. If no single segment can be identified, leave that field empty.

        Output ONLY valid JSON as a list of objects in this exact format:
        [
            {{"student": "Student Name", "file_name": "exact_file_from_master_list.pdf", "copies_needed": 1, "row_num": 2, "matched_shorthand": "exact segment"}}
        ]
        """
        try:
            response = self.ai_client.models.generate_content(
                model='gemini-3.6-flash', contents=prompt, config={'temperature': 0.0})
            if not response.text:
                raise ValueError("Gemini returned no packet mapping. Generate the preview again.")
            parsed = json.loads(response.text.replace("```json", "").replace("```", "").strip())
            result = self.validate_schedule(parsed)
            for task, original in zip(result, parsed):
                task["row_num"] = original.get("row_num")
                task["matched_shorthand"] = original.get("matched_shorthand")
        except Exception:
            self.gemini_status = "Last request or mapping failed"
            raise
        self.gemini_status = "Last request succeeded"
        return result



# ==========================================
# 2. THE GUI WRAPPER
# ==========================================
class TutoringAppGUI:
    def __init__(self, root):
        self._busy = False
        self._stop_print = None
        self.packet_folder = ""
        self.engine = None
        self.root = root
        root.protocol("WM_DELETE_WINDOW", self._on_close)
        root.title("SmartMath Tutoring Print Manager")
        width = min(1000, root.winfo_screenwidth() - 60)
        height = min(770, root.winfo_screenheight() - 105)
        root.geometry(f"{width}x{height}")
        root.minsize(680, 510)
        root.config(padx=14, pady=12)

        header = ttk.Frame(root)
        header.pack(fill="x", pady=(0, 6))
        ttk.Label(header, text="Daily Print Manager", font=("Segoe UI", 19, "bold")).pack(side="left")
        self.settings_btn = ttk.Button(header, text="Settings", command=self.toggle_settings)
        self.settings_btn.pack(side="right")
        self.update_btn = ttk.Button(header, text="Check for Updates", command=self.check_for_updates)
        self.update_btn.pack(side="right", padx=(0, 6))
        ttk.Label(header, text=f"v{APP_VERSION}").pack(side="right", padx=8)

        self.settings_frame = ttk.LabelFrame(root, text="Setup", padding=8)
        form = self.settings_frame
        form.columnconfigure(1, weight=1)
        ttk.Label(form, text="Tracking workbook").grid(row=0, column=0, sticky="w", padx=(0, 8))
        self.excel_entry = ttk.Entry(form)
        self.excel_entry.grid(row=0, column=1, sticky="ew", pady=2)
        self.browse_excel_btn = ttk.Button(form, text="Browse…", command=self.browse_excel_file)
        self.browse_excel_btn.grid(row=0, column=2, padx=(6, 0))
        ttk.Label(form, text="Gemini API key").grid(row=1, column=0, sticky="w")
        self.key_entry = ttk.Entry(form, show="*")
        self.key_entry.grid(row=1, column=1, sticky="ew", pady=2)
        ttk.Label(form, text="Matching context").grid(row=2, column=0, sticky="w")
        self.context_entry = ttk.Entry(form)
        self.context_entry.grid(row=2, column=1, sticky="ew", pady=2)
        ttk.Label(form, text="Optional class or course for approved matches. Leave blank for mixed schedules.",
                  wraplength=570).grid(row=3, column=1, columnspan=2, sticky="w", pady=(2, 4))
        self.save_btn = ttk.Button(form, text="Save Settings", command=self.save_and_init)
        self.save_btn.grid(row=4, column=1, sticky="w")

        self.daily_controls = ttk.Frame(root)
        self.daily_controls.pack(fill="x", pady=(0, 5))
        daily = self.daily_controls
        daily.columnconfigure(4, weight=1)
        ttk.Label(daily, text="Date").grid(row=0, column=0, padx=(0, 6))
        self.prev_btn = ttk.Button(daily, text="◀", width=3, command=self.prev_day)
        self.prev_btn.grid(row=0, column=1)
        self.date_entry = ttk.Entry(daily, width=16)
        self.date_entry.grid(row=0, column=2, padx=3)
        self.date_entry.insert(0, datetime.now().strftime("%b %d, %Y"))
        self.next_btn = ttk.Button(daily, text="▶", width=3, command=self.next_day)
        self.next_btn.grid(row=0, column=3, padx=(0, 12))
        self.printer_combo = ttk.Combobox(daily, state="readonly", width=32)
        self.printer_combo.grid(row=0, column=4, sticky="ew")
        self.printer_combo.bind("<<ComboboxSelected>>", lambda _: self.refresh_setup_status())
        self.load_available_printers()

        self.setup_status = ttk.Label(root, justify="left")
        self.setup_status.pack(anchor="w", pady=(0, 6))
        actions = ttk.Frame(root)
        actions.pack(fill="x", pady=(0, 7))
        for attr, title, command in (
            ("sync_btn", "Sync Folders", self.run_sync), ("preview_btn", "Preview Day", self.run_preview),
            ("manual_btn", "+ Manual Task", self.open_manual_task_dialog),
            ("inventory_btn", "Inventory", self.open_inventory_window),
            ("restock_btn", "Restock", lambda: self.open_manual_task_dialog(restock=True)),
            ("history_btn", "History", self.open_print_history), ("log_btn", "View Log", self.open_log_viewer),
        ):
            button = ttk.Button(actions, text=title, command=command)
            button.pack(side="left", padx=(0, 4))
            setattr(self, attr, button)

        footer = ttk.Frame(root)
        footer.pack(side="bottom", fill="x", pady=(7, 0))
        self.status_label = tk.Label(footer, text="", anchor="w", justify="left", wraplength=max(640, width - 40))
        self.status_label.pack(fill="x")
        self.print_progress = ttk.Progressbar(footer, mode="determinate")
        self.print_progress.pack(fill="x", pady=(3, 6))
        self.stop_btn = ttk.Button(footer, text="Stop after current copy", command=self.stop_printing)
        self.stop_btn.pack(side="right", padx=(6, 0))
                self.execute_print_btn = tk.Button(
            footer,
            text="Confirm & Print Now (Double-Sided)",
            bg="#217550",
            fg="white",
            disabledforeground="#E2E8F0",
            activebackground="#185A3C",
            activeforeground="white",
            font=("Segoe UI", 11, "bold"),
            command=self.execute_prints,
        )
        self.execute_print_btn.pack(side="right")

        self.summary_label = ttk.Label(root, font=("Segoe UI", 11, "bold"))
        self.summary_label.pack(anchor="w", pady=(0, 3))
        search_bar = ttk.Frame(root)
        search_bar.pack(fill="x", pady=(0, 6))
        ttk.Label(search_bar, text="Filter preview").pack(side="left", padx=(0, 8))
        self.preview_search_entry = ttk.Entry(search_bar)
        self.preview_search_entry.pack(side="left", expand=True, fill="x", padx=(0, 6))
        self.preview_search_entry.bind("<KeyRelease>", lambda _: self.refresh_preview_trees())
        self.review_btn = ttk.Button(search_bar, text="Review Assignments", command=self.open_assignment_review)
        self.review_btn.pack(side="right")

        columns = ttk.Frame(root)
        columns.pack(fill="both", expand=True)
        columns.columnconfigure((0, 1), weight=1, uniform="preview")
        columns.rowconfigure(0, weight=1)

        def packet_panel(column, title, color):
            panel = ttk.Frame(columns)
            panel.grid(row=0, column=column, sticky="nsew", padx=(0, 4) if column == 0 else (4, 0))
            ttk.Label(panel, text=title, foreground=color, font=("Segoe UI", 10, "bold")).pack(anchor="w")
            tree_frame = ttk.Frame(panel)
            tree_frame.pack(fill="both", expand=True, pady=(3, 0))
            tree = ttk.Treeview(tree_frame, columns=("copies",), show="tree headings", height=5, selectmode="browse")
            tree.heading("#0", text="Packet / Student")
            tree.heading("copies", text="Copies")
            tree.column("#0", width=255)
            tree.column("copies", width=63, stretch=False, anchor="center")
            scrollbar = ttk.Scrollbar(tree_frame, command=tree.yview)
            tree.configure(yscrollcommand=scrollbar.set)
            scrollbar.pack(side="right", fill="y")
            tree.pack(side="left", fill="both", expand=True)
            return panel, tree

        _, self.in_stock_tree = packet_panel(0, "Use From Stock", "#21643E")
        print_panel, self.print_tree = packet_panel(1, "Needs Printing", "#A33D24")
        for button in ("<Button-3>", "<Button-2>"):
            self.in_stock_tree.bind(button, self.show_in_stock_context_menu)
            self.print_tree.bind(button, self.show_print_context_menu)
        self.print_tree.bind("<Double-1>", lambda _: self.handle_print_tree_double_click())
        edits = ttk.Frame(print_panel)
        edits.pack(fill="x", pady=(4, 0))
        self.change_copies_btn = ttk.Button(edits, text="Change Copies", command=self.open_edit_copies_dialog)
        self.change_copies_btn.pack(side="left", padx=(0, 5))
        self.change_packet_btn = ttk.Button(edits, text="Change Packet", command=self.open_change_packet_dialog)
        self.change_packet_btn.pack(side="left")
        try:
            self.engine = TutoringPrintEngine()
            self.load_existing_config()
            if any(task.get("uncertain_copies") for task in self.engine.last_parsed_schedule):
                self.status_label.config(text="Queue restored. Check the previous printer submission before retrying.")
            elif self.engine.last_parsed_schedule:
                self.status_label.config(text="Saved queue restored.")
        except Exception as exc:
            self.status_label.config(text=f"Could not open the app data. {exc}", fg="#A33D24")
        self.refresh_preview_trees()
        self.refresh_setup_status()

    def browse_excel_file(self):
        filename = filedialog.askopenfilename(
            title="Select Excel Tracking File",
            filetypes=[("Excel Files", "*.xlsx *.xls"), ("All Files", "*.*")]
        )
        if filename:
            self.excel_entry.delete(0, tk.END)
            self.excel_entry.insert(0, filename)

    def load_available_printers(self):
        printers = []
        try:
            flags = win32print.PRINTER_ENUM_LOCAL | win32print.PRINTER_ENUM_CONNECTIONS
            for p in win32print.EnumPrinters(flags):
                printers.append(p[2])
        except Exception:
            pass

        if not printers:
            try:
                printers = [win32print.GetDefaultPrinter()]
            except Exception:
                printers = []

        self.printer_combo['values'] = printers
        try:
            default_p = win32print.GetDefaultPrinter()
            if default_p in printers:
                self.printer_combo.set(default_p)
            elif printers:
                self.printer_combo.current(0)
        except Exception:
            if printers:
                self.printer_combo.current(0)

    def prev_day(self):
        current_text = self.date_entry.get().strip()
        try:
            dt = datetime.strptime(current_text, "%b %d, %Y")
            new_dt = dt - timedelta(days=1)
            self.date_entry.delete(0, tk.END)
            self.date_entry.insert(0, new_dt.strftime("%b %d, %Y"))
        except Exception:
            pass

    def next_day(self):
        current_text = self.date_entry.get().strip()
        try:
            dt = datetime.strptime(current_text, "%b %d, %Y")
            new_dt = dt + timedelta(days=1)
            self.date_entry.delete(0, tk.END)
            self.date_entry.insert(0, new_dt.strftime("%b %d, %Y"))
        except Exception:
            pass

    def open_log_viewer(self):
        log_win = tk.Toplevel(self.root)
        log_win.title("Activity & Print Log Viewer")
        log_win.geometry("650x500")
        log_win.config(padx=12, pady=12)

        tk.Label(log_win, text="System Log & Audit Trail (`test_print_log.txt`):", font=("Arial", 9, "bold")).pack(anchor="w", pady=(0, 4))

        txt_box = scrolledtext.ScrolledText(log_win, wrap=tk.WORD, font=("Consolas", 9))
        txt_box.pack(fill="both", expand=True, pady=(0, 8))

        log_path = os.path.join(get_base_path(), "test_print_log.txt")

        def refresh_log_text():
            txt_box.config(state="normal")
            txt_box.delete("1.0", tk.END)
            if os.path.exists(log_path):
                with open(log_path, "r", encoding="utf-8") as f:
                    txt_box.insert(tk.END, f.read())
            else:
                txt_box.insert(tk.END, "No log file found yet. Run a preview or execute prints to generate activity logs.")
            txt_box.config(state="disabled")

        refresh_log_text()
        tk.Button(log_win, text="Refresh Log", bg="#2196F3", fg="white", font=("Arial", 9, "bold"), command=refresh_log_text).pack(fill="x")

    @when_idle
    def open_manual_task_dialog(self, restock=False):
        if not self.engine or not self._can_edit_queue():
            return

        dialog = tk.Toplevel(self.root)
        dialog.transient(self.root)
        dialog.grab_set()
        dialog.title("Restock Shelf Copies" if restock else "Add Manual Print Task")
        dialog.geometry("520x480")
        dialog.config(padx=12, pady=12)

        student_entry = tk.Entry(dialog, width=50)
        if restock:
            ttk.Label(dialog, text="Print extra copies for the shelf. Count them afterward in History.",
                      wraplength=475).pack(anchor="w", pady=(0, 8))
        else:
            ttk.Label(dialog, text="Student name (optional)").pack(anchor="w", pady=(0, 2))
            student_entry.pack(fill="x", pady=(0, 8))

        search_frame = tk.Frame(dialog)
        search_frame.pack(fill="x", pady=(0, 4))
        tk.Label(search_frame, text="Search Packet:", font=("Arial", 9, "bold")).pack(side="left", padx=(0, 5))
        search_entry = tk.Entry(search_frame)
        search_entry.pack(side="left", expand=True, fill="x", padx=5)

        columns = ("file_name", "stock")
        tree = ttk.Treeview(dialog, columns=columns, show="headings", height=10)
        tree.heading("file_name", text="Packet File Name")
        tree.heading("stock", text="In Stock")
        tree.column("file_name", width=380, anchor="w")
        tree.column("stock", width=90, anchor="center")
        tree.pack(fill="both", expand=True, pady=5)

        tree.tag_configure("out_stock", foreground="#c62828", font=("Arial", 9, "bold"))
        tree.tag_configure("low_stock", foreground="#ef6c00", font=("Arial", 9, "bold"))
        tree.tag_configure("normal", foreground="#000000")

        def load_data(query=""):
            for row in tree.get_children():
                tree.delete(row)
            items = self.engine.get_inventory_items(query)
            for item in items:
                try:
                    stock_val = int(item[1])
                except ValueError:
                    stock_val = 0

                tag = "normal"
                if stock_val == 0:
                    tag = "out_stock"
                elif stock_val <= 2:
                    tag = "low_stock"

                tree.insert("", tk.END, values=item, tags=(tag,))

        load_data()
        search_entry.bind("<KeyRelease>", lambda event: load_data(search_entry.get().strip()))

        bottom_frame = tk.Frame(dialog)
        bottom_frame.pack(fill="x", pady=(8, 0))

        tk.Label(bottom_frame, text="Copies Needed:", font=("Arial", 9, "bold")).pack(side="left", padx=(0, 4))
        copies_spin = tk.Spinbox(bottom_frame, from_=1, to=50, width=5)
        copies_spin.pack(side="left", padx=(0, 10))

        def submit_manual_task(event=None):
            selected_item = tree.selection()
            if not selected_item:
                messagebox.showwarning("Selection Error", "Please select a packet from the list first.", parent=dialog)
                return

            item_values = tree.item(selected_item[0], "values")
            p_file = item_values[0]

            s_name = student_entry.get().strip()
            if not s_name:
                s_name = "General / Manual Print"

            try:
                c_needed = int(copies_spin.get().strip())
                if c_needed < 1:
                    raise ValueError()
            except ValueError:
                messagebox.showerror("Error", "Please enter a valid whole number for copies.", parent=dialog)
                return

            try:
                self.engine.add_manual_task(s_name, p_file, c_needed, self._selected_date(), restock)
            except Exception as exc:
                messagebox.showerror("Queue", str(exc), parent=dialog)
                return
            self.refresh_preview_trees()
            dialog.destroy()

        tree.bind("<Double-1>", submit_manual_task)
        tk.Button(bottom_frame, text="Add to Queue", bg="#9C27B0", fg="white", font=("Arial", 9, "bold"), command=submit_manual_task).pack(side="right", fill="x")

    @when_idle
    def handle_print_tree_double_click(self):
        selected_items = self.print_tree.selection()
        if not selected_items:
            return
        item_id = selected_items[0]
        parent_id = self.print_tree.parent(item_id)

        if not parent_id:
            self.open_change_packet_dialog()
        else:
            self.open_edit_copies_dialog()

    @when_idle
    def open_edit_copies_dialog(self):
        if not self._can_edit_queue():
            return
        selected_items = self.print_tree.selection()
        if not selected_items:
            messagebox.showwarning("Selection Error", "Please select a student row under a packet from the 'Needs Printing' tree first.")
            return

        item_id = selected_items[0]
        parent_id = self.print_tree.parent(item_id)
        if not parent_id:
            messagebox.showwarning("Selection Error", "Please select an individual student row (child node) to edit their specific print copies, or use the parent row to change the packet for all students.")
            return

        item_tags = self.print_tree.item(item_id, "tags")
        if not item_tags or not item_tags[0].isdigit():
            messagebox.showwarning("Selection Error", "Please select a valid student row.")
            return

        task_index = int(item_tags[0])
        task_info = self.engine.last_parsed_schedule[task_index]
        student_name = task_info['student']
        packet_name = task_info['file_name']
        current_copies = task_info.get('copies_needed', 1)

        dialog = tk.Toplevel(self.root)
        dialog.transient(self.root)
        dialog.grab_set()
        dialog.title("Edit Print Copies")
        dialog.geometry("380x200")
        dialog.config(padx=15, pady=15)

        tk.Label(dialog, text=f"Student: {student_name}", font=("Arial", 10, "bold")).pack(anchor="w", pady=(0, 2))
        tk.Label(dialog, text=f"Packet: {packet_name}", font=("Arial", 9), fg="#555555").pack(anchor="w", pady=(0, 10))

        input_frame = tk.Frame(dialog)
        input_frame.pack(fill="x", pady=(0, 15))

        tk.Label(input_frame, text="Copies Needed:", font=("Arial", 9, "bold")).pack(side="left", padx=(0, 8))
        copies_spin = tk.Spinbox(input_frame, from_=1, to=99, width=6, font=("Arial", 10))
        copies_spin.pack(side="left")
        copies_spin.delete(0, tk.END)
        copies_spin.insert(0, str(current_copies))

        def save_copies_change():
            try:
                new_copies = int(copies_spin.get().strip())
                if new_copies < 1:
                    raise ValueError()
            except ValueError:
                messagebox.showerror("Error", "Please enter a valid whole number for copies.", parent=dialog)
                return

            updated = self.engine.last_parsed_schedule.copy()
            updated[task_index] = dict(updated[task_index], copies_needed=new_copies)
            if self._save_edited_queue(updated, dialog):
                dialog.destroy()

        save_btn = tk.Button(dialog, text="Update Copies", bg="#009688", fg="white", font=("Arial", 9, "bold"), command=save_copies_change)
        save_btn.pack(fill="x")

    @when_idle
    def open_change_packet_dialog(self):
        if not self._can_edit_queue():
            return
        selected_items = self.print_tree.selection()
        if not selected_items:
            messagebox.showwarning("Selection Error", "Please select a packet group or student row from the 'Needs Printing' tree first.")
            return

        item_id = selected_items[0]
        parent_id = self.print_tree.parent(item_id)

        if not parent_id:
            current_packet, is_restock = self._preview_group(self.print_tree, item_id)
            task_indices = [idx for idx, task in enumerate(self.engine.last_parsed_schedule)
                            if task["file_name"] == current_packet
                            and (task.get("kind") == "restock") == is_restock]
            target_student_label = (f"Shelf restocks for {current_packet} ({len(task_indices)})" if is_restock
                                    else f"All students assigned {current_packet} ({len(task_indices)})")
            is_bulk = True
        else:
            item_tags = self.print_tree.item(item_id, "tags")
            if not item_tags or not item_tags[0].isdigit():
                messagebox.showwarning("Selection Error", "Please select a valid student row.")
                return
            task_index = int(item_tags[0])
            task_info = self.engine.last_parsed_schedule[task_index]
            current_packet = task_info['file_name']
            target_student_label = f"Student: {task_info['student']}"
            task_indices = [task_index]
            is_bulk = False

        dialog = tk.Toplevel(self.root)
        dialog.transient(self.root)
        dialog.grab_set()
        dialog.title("Change Packet Assignment")
        dialog.geometry("520x450")
        dialog.config(padx=12, pady=12)

        tk.Label(dialog, text=target_student_label, font=("Arial", 10, "bold"), wraplength=480).pack(anchor="w", pady=(0, 2))
        tk.Label(dialog, text=f"Current Packet: {current_packet}", font=("Arial", 9), fg="#c62828").pack(anchor="w", pady=(0, 8))

        search_frame = tk.Frame(dialog)
        search_frame.pack(fill="x", pady=(0, 4))
        tk.Label(search_frame, text="Search Packet:", font=("Arial", 9, "bold")).pack(side="left", padx=(0, 5))
        search_entry = tk.Entry(search_frame)
        search_entry.pack(side="left", expand=True, fill="x", padx=5)

        columns = ("file_name", "stock")
        tree = ttk.Treeview(dialog, columns=columns, show="headings", height=10)
        tree.heading("file_name", text="Packet File Name")
        tree.heading("stock", text="In Stock")
        tree.column("file_name", width=380, anchor="w")
        tree.column("stock", width=90, anchor="center")
        tree.pack(fill="both", expand=True, pady=5)

        tree.tag_configure("out_stock", foreground="#c62828", font=("Arial", 9, "bold"))
        tree.tag_configure("low_stock", foreground="#ef6c00", font=("Arial", 9, "bold"))
        tree.tag_configure("normal", foreground="#000000")

        def load_data(query=""):
            for row in tree.get_children():
                tree.delete(row)
            items = self.engine.get_inventory_items(query)
            for item in items:
                try:
                    stock_val = int(item[1])
                except ValueError:
                    stock_val = 0

                tag = "normal"
                if stock_val == 0:
                    tag = "out_stock"
                elif stock_val <= 2:
                    tag = "low_stock"

                item_id_in_tree = tree.insert("", tk.END, values=item, tags=(tag,))
                if item[0] == current_packet:
                    tree.selection_set(item_id_in_tree)
                    tree.see(item_id_in_tree)

        load_data()
        search_entry.bind("<KeyRelease>", lambda event: load_data(search_entry.get().strip()))

        def save_packet_change(event=None):
            selected_item = tree.selection()
            if not selected_item:
                messagebox.showwarning("Selection Error", "Please select a packet from the list first.", parent=dialog)
                return

            item_values = tree.item(selected_item[0], "values")
            new_packet = item_values[0]

            updated = self.engine.last_parsed_schedule.copy()
            for idx in task_indices:
                task = updated[idx]
                updated[idx] = dict(task, file_name=new_packet)
                if task["file_name"] != new_packet:
                    updated[idx].pop("learned", None)
                    updated[idx].pop("started", None)
            if not self._save_edited_queue(updated, dialog):
                return
            dialog.destroy()
            if is_bulk:
                messagebox.showinfo("Success", f"Updated packet assignment for all students under '{current_packet}' to '{new_packet}'.")
            else:
                messagebox.showinfo("Success", f"Updated packet assignment to '{new_packet}'.")

        tree.bind("<Double-1>", save_packet_change)
        tk.Button(dialog, text="Update Assignment", bg="#4CAF50", fg="white", font=("Arial", 9, "bold"), command=save_packet_change).pack(fill="x", pady=(8, 0))

    @when_idle
    def open_inventory_window(self):
        if not self.engine:
            return

        inv_win = tk.Toplevel(self.root)
        inv_win.transient(self.root)
        inv_win.grab_set()
        inv_win.title("Packet Inventory Manager")
        inv_win.geometry("620x480")
        inv_win.config(padx=12, pady=12)

        search_frame = tk.Frame(inv_win)
        search_frame.pack(fill="x", pady=(0, 8))
        tk.Label(search_frame, text="Search Packet:", font=("Arial", 9, "bold")).pack(side="left", padx=(0, 5))
        search_entry = tk.Entry(search_frame)
        search_entry.pack(side="left", expand=True, fill="x", padx=5)

        columns = ("file_name", "stock")
        tree = ttk.Treeview(inv_win, columns=columns, show="headings", height=13)
        tree.heading("file_name", text="Packet File Name")
        tree.heading("stock", text="In Stock")
        tree.column("file_name", width=420, anchor="w")
        tree.column("stock", width=100, anchor="center")
        tree.pack(fill="both", expand=True, pady=5)

        tree.tag_configure("out_stock", foreground="#c62828", font=("Arial", 9, "bold"))
        tree.tag_configure("low_stock", foreground="#ef6c00", font=("Arial", 9, "bold"))
        tree.tag_configure("normal", foreground="#000000")

        def load_data(query=""):
            for row in tree.get_children():
                tree.delete(row)
            items = self.engine.get_inventory_items(query)
            for item in items:
                try:
                    stock_val = int(item[1])
                except ValueError:
                    stock_val = 0

                tag = "normal"
                if stock_val == 0:
                    tag = "out_stock"
                elif stock_val <= 2:
                    tag = "low_stock"

                tree.insert("", tk.END, values=item, tags=(tag,))

        load_data()
        search_entry.bind("<KeyRelease>", lambda event: load_data(search_entry.get().strip()))

        def preview_selected_pdf(event=None):
            selected_item = tree.selection()
            if not selected_item:
                if event is not None:
                    return
                messagebox.showwarning("Selection Error", "Please select a packet from the list to preview.", parent=inv_win)
                return

            item_values = tree.item(selected_item[0], "values")
            file_name = item_values[0]
            file_path = self.engine.get_item_path(file_name)

            try:
                open_file_externally(file_path)
            except Exception as e:
                messagebox.showerror("Preview Error", f"Could not open PDF:\n{e}", parent=inv_win)

        tree.bind("<Double-1>", preview_selected_pdf)

        edit_frame = tk.Frame(inv_win)
        edit_frame.pack(fill="x", pady=(10, 0))

        tk.Label(edit_frame, text="Stock:", font=("Arial", 9, "bold")).pack(side="left", padx=(0, 4))

        def adjust_stock(delta):
            selected_item = tree.selection()
            if not selected_item:
                messagebox.showwarning("Selection Error", "Please select a packet from the list first.", parent=inv_win)
                return
            item_values = tree.item(selected_item[0], "values")
            file_name = item_values[0]
            try:
                current_stock = int(item_values[1])
            except ValueError:
                current_stock = 0

            new_stock = max(0, current_stock + delta)
            self.engine.update_packet_stock(file_name, new_stock)
            self.refresh_preview_trees()

            current_query = search_entry.get().strip()
            load_data(current_query)
            for child in tree.get_children():
                if tree.item(child, "values")[0] == file_name:
                    tree.selection_set(child)
                    tree.see(child)
                    break
            stock_entry.delete(0, tk.END)
            stock_entry.insert(0, str(new_stock))

        tk.Button(edit_frame, text="-1", width=3, font=("Arial", 9, "bold"), command=lambda: adjust_stock(-1)).pack(side="left", padx=2)
        stock_entry = tk.Entry(edit_frame, width=6, justify="center")
        stock_entry.pack(side="left", padx=2)
        tk.Button(edit_frame, text="+1", width=3, font=("Arial", 9, "bold"), command=lambda: adjust_stock(1)).pack(side="left", padx=2)

        def update_selected_stock():
            selected_item = tree.selection()
            if not selected_item:
                messagebox.showwarning("Selection Error", "Please select a packet from the list first.", parent=inv_win)
                return
            try:
                new_stock = int(stock_entry.get().strip())
                if new_stock < 0:
                    raise ValueError()
            except ValueError:
                messagebox.showerror("Invalid Input", "Please enter a valid non-negative whole number for stock.", parent=inv_win)
                return

            item_values = tree.item(selected_item[0], "values")
            file_name = item_values[0]

            self.engine.update_packet_stock(file_name, new_stock)
            self.refresh_preview_trees()
            load_data(search_entry.get().strip())
            stock_entry.delete(0, tk.END)
            messagebox.showinfo("Success", f"Updated stock for '{file_name}' to {new_stock}.", parent=inv_win)

        tk.Button(edit_frame, text="Set Stock", bg="#4CAF50", fg="white", font=("Arial", 9, "bold"), command=update_selected_stock).pack(side="left", padx=(8, 2))
        tk.Button(edit_frame, text="Preview PDF", bg="#2196F3", fg="white", font=("Arial", 9, "bold"), command=preview_selected_pdf).pack(side="right", padx=(2, 0))

        def on_select(event):
            selected_item = tree.selection()
            if selected_item:
                item_values = tree.item(selected_item[0], "values")
                stock_entry.delete(0, tk.END)
                stock_entry.insert(0, item_values[1])

        tree.bind("<<TreeviewSelect>>", on_select)

    def load_existing_config(self):
        self.settings = {}
        if not os.path.isfile(CONFIG_FILE):
            return
        with open(CONFIG_FILE, encoding="utf-8") as stream:
            self.settings = json.load(stream)
        workbook = self.settings.get("excel_file_path", "")
        key = self.settings.get("gemini_api_key", "")
        context = self.settings.get("match_context", "")
        self.excel_entry.insert(0, workbook)
        self.key_entry.insert(0, key)
        self.context_entry.insert(0, context)
        self.packet_folder = self.settings.get("packet_folder", "")
        saved = self.settings.get("printer_name", "")
        if saved in self.printer_combo["values"]:
            self.printer_combo.set(saved)
        elif saved:
            self.printer_combo.set("")
        self.engine.configure(workbook, key, context)
        dates = {task.get("date") for task in self.engine.last_parsed_schedule if task.get("date")}
        if len(dates) == 1:
            try:
                date = datetime.fromisoformat(dates.pop())
            except ValueError:
                return
            self.date_entry.delete(0, tk.END)
            self.date_entry.insert(0, date.strftime("%b %d, %Y"))

    def _write_settings(self, options):
        with open(CONFIG_FILE + ".tmp", "w", encoding="utf-8") as stream:
            json.dump(options, stream)
        os.replace(CONFIG_FILE + ".tmp", CONFIG_FILE)
        self.settings = options

    @when_idle
    def save_and_init(self, silent=False):
        if not self.engine:
            return
        options = dict(self.settings, excel_file_path=self.excel_entry.get().strip(),
                       gemini_api_key=self.key_entry.get().strip(), printer_name=self.printer_combo.get(),
                       match_context=self.context_entry.get().strip(), packet_folder=self.packet_folder)
        try:
            self.engine.configure(options["excel_file_path"], options["gemini_api_key"], options["match_context"])
            self._write_settings(options)
        except Exception as exc:
            messagebox.showerror("Settings", str(exc), parent=self.root)
            return
        self.refresh_setup_status()
        self.status_label.config(text="Settings saved.", fg="#21643E")
        if self.settings_frame.winfo_manager():
            self.toggle_settings()

    def _selected_date(self):
        value = self.date_entry.get().strip()
        for format_string in ("%b %d, %Y", "%Y-%m-%d", "%m/%d/%Y", "%B %d, %Y"):
            try:
                return datetime.strptime(value, format_string).date().isoformat()
            except ValueError:
                continue
        return value

    @when_idle
    def run_sync(self):
        if not self.engine:
            return
        folder = filedialog.askdirectory(title="Select Master Packets Folder")
        if not folder:
            return
        self._set_busy(True)
        self.status_label.config(text="Status: Syncing folders...", fg="blue")
        self.root.update_idletasks()
        try:
            duplicates = self.engine.sync_folders(folder)
            self.packet_folder = folder
            self._write_settings(dict(self.settings, packet_folder=folder))
            self.refresh_setup_status()
            text = "Folder sync complete! Existing packet paths were refreshed and stock counts preserved."
            if duplicates:
                text += f"\n\nSkipped {len(duplicates)} duplicate filenames. See View Log for details; rename these PDFs so each packet has a unique filename."
            messagebox.showinfo("Folder Sync", text)
            self.status_label.config(text="Status: Sync Complete (Engine Ready)", fg="green")
        except Exception as exc:
            messagebox.showerror("Error", f"Sync failed: {exc}")
        finally:
            self._set_busy(False)
            self.refresh_preview_trees()

    @when_idle
    def run_preview(self):
        if not self.engine or not self._can_edit_queue():
            return
        date = self.date_entry.get().strip()
        if not date:
            messagebox.showerror("Error", "Please specify a target date.")
            return
        if not os.path.isfile(self.engine.excel_file_path):
            messagebox.showinfo("Tracking Workbook", "Open Settings, choose the workbook and save.", parent=self.root)
            return
        if any(task.get("kind") != "restock" and task["copies_needed"] > 0
               for task in self.engine.last_parsed_schedule):
            if not messagebox.askyesno("Replace Assignments?",
                    "Create a new preview and replace your remaining student and manual tasks? "
                    "Queued shelf restocks and print history will be kept.", parent=self.root):
                return
        self._set_busy(True)
        self.status_label.config(text="Reading the workbook and matching assignments…", fg="#174F7F")
        threading.Thread(target=self._execute_preview_thread, args=(date,), daemon=True).start()

    def _execute_preview_thread(self, target_date_input):
        try:
            self.engine.preview_daily_prints(target_date_input)
            self.root.after(0, self._preview_success)
        except Exception as e:
            error_msg = str(e)
            self.root.after(0, lambda err=error_msg: self._preview_error(err))

    def _preview_success(self):
        self._set_busy(False)
        self.refresh_preview_trees()
        self.refresh_setup_status()
        self.status_label.config(text="Review the assignments before printing.", fg="#174F7F")

    @when_idle
    def show_in_stock_context_menu(self, event):
        item_id = self.in_stock_tree.identify_row(event.y)
        if item_id:
            self.in_stock_tree.selection_set(item_id)
            menu = tk.Menu(self.root, tearoff=0)
            menu.add_command(label="Open PDF", command=lambda: self._open_preview_pdf(self.in_stock_tree, item_id))
            menu.add_command(label="Delete Task", command=lambda: self.delete_selected_preview_task(self.in_stock_tree, item_id))
            menu.tk_popup(event.x_root, event.y_root)

    @when_idle
    def show_print_context_menu(self, event):
        item_id = self.print_tree.identify_row(event.y)
        if item_id:
            self.print_tree.selection_set(item_id)
            parent_id = self.print_tree.parent(item_id)
            menu = tk.Menu(self.root, tearoff=0)
            if not parent_id:
                menu.add_command(label="Change Packet (All Students)", command=self.open_change_packet_dialog)
            else:
                menu.add_command(label="Edit Copies", command=self.open_edit_copies_dialog)
                menu.add_command(label="Change Packet", command=self.open_change_packet_dialog)
            menu.add_command(label="Open PDF", command=lambda: self._open_preview_pdf(self.print_tree, item_id))
            menu.add_command(label="Delete Task", command=lambda: self.delete_selected_preview_task(self.print_tree, item_id))
            menu.tk_popup(event.x_root, event.y_root)

    @when_idle
    def delete_selected_preview_task(self, tree, item_id):
        if not self._can_edit_queue():
            return
        item_tags = tree.item(item_id, "tags")
        parent_id = tree.parent(item_id)
        task_indices = []

        if item_tags and item_tags[0].isdigit():
            task_indices.append(int(item_tags[0]))
        elif not parent_id:
            packet, is_restock = self._preview_group(tree, item_id)
            schedule = (self.engine.last_print_schedule if tree is self.print_tree
                        else self.engine.last_in_stock_schedule)
            task_indices = [item["task_index"] for item in schedule if item["file_name"] == packet
                            and (self.engine.last_parsed_schedule[item["task_index"]].get("kind") == "restock") == is_restock]

        if task_indices:
            updated = [task for idx, task in enumerate(self.engine.last_parsed_schedule) if idx not in task_indices]
            self._save_edited_queue(updated)

    def _save_edited_queue(self, tasks, parent=None):
        try:
            self.engine.save_queue(tasks)
        except Exception as exc:
            messagebox.showerror("Save Queue", str(exc), parent=parent or self.root)
            return False
        self.refresh_preview_trees()
        return True

    def refresh_preview_trees(self):
        if self._busy:
            return
        self._refresh_controls()
        self.refresh_summary()
        query = self.preview_search_entry.get().strip().casefold()
        for tree in (self.in_stock_tree, self.print_tree):
            for row in tree.get_children():
                tree.delete(row)
        if not self.engine:
            return
        for tree, schedule in ((self.in_stock_tree, self.engine.last_in_stock_schedule),
                               (self.print_tree, self.engine.last_print_schedule)):
            groups = {}
            for item in schedule:
                task = self.engine.last_parsed_schedule[item["task_index"]]
                packet = item["file_name"]
                source = task.get("shorthand", "")
                if query and not any(query in text.casefold() for text in (packet, item["student"], source)):
                    continue
                key = (packet, task.get("kind") == "restock")
                groups.setdefault(key, []).append(item)
            for (packet, restock), items in groups.items():
                total = sum(item["copies"] for item in items)
                parent = tree.insert("", tk.END, text=f"{packet} (restock)" if restock else packet,
                                     values=(f"x{total}",), open=True,
                                     tags=("restock_group",) if restock else ())
                for item in items:
                    tree.insert(parent, tk.END, text=self._task_label(item), values=(f"x{item['copies']}",),
                                tags=(str(item["task_index"]),))

    @staticmethod
    def _preview_group(tree, item):
        packet = tree.item(item, "text")
        restock = "restock_group" in tree.item(item, "tags")
        return (packet.removesuffix(" (restock)") if restock else packet), restock

    def _preview_error(self, error_msg):
        self._set_busy(False)
        self.refresh_preview_trees()
        messagebox.showerror("Preview Error", f"An error occurred:\n{error_msg}\n\nAny previous preview has been retained.")
        self.refresh_setup_status()
        self.status_label.config(text="Preview failed. Your saved queue is available.", fg="#A33D24")

    @when_idle
    def execute_prints(self):
        if not self.engine or not self._resolve_uncertain_submissions():
            return
        self.engine.recalculate_preview_groups()
        self.refresh_preview_trees()
        if not self.engine.last_parsed_schedule:
            return
        shelf, print_count = self.engine.preview_totals()
        printer = self.printer_combo.get().strip()
        if print_count and not printer:
            messagebox.showerror("Target Printer", "Select the Windows printer before printing.", parent=self.root)
            return
        warnings = self.engine.reprint_warnings()
        warning_text = ""
        if warnings:
            examples = "\n".join(warnings[:6])
            more = f"\n… and {len(warnings) - 6} more" if len(warnings) > 6 else ""
            warning_text = f"\n\nPreviously submitted for the same date\n{examples}{more}\nProceed only if you want another copy."
        details = f"Use {shelf} copies from stock and submit {print_count} duplex copies."
        if print_count:
            details += f"\nPrinter  {printer}"
        if not messagebox.askyesno("Confirm Print", details + warning_text, parent=self.root):
            return
        self._stop_print = threading.Event()
        self._set_busy(True)
        self.print_progress.config(maximum=max(print_count, 1), value=0)
        self.status_label.config(text="Preparing print run…", fg="#174F7F")
        threading.Thread(target=self._execute_prints_thread, args=(printer,), daemon=True).start()

    def _execute_prints_thread(self, selected_printer):
        def update_progress(*values):
            self.root.after(0, self._update_progress, *values)
        try:
            result = self.engine.execute_prints(selected_printer, self._stop_print, update_progress)
            self.root.after(0, self._prints_success, selected_printer, result)
        except Exception as exc:
            self.root.after(0, self._prints_error, str(exc))

    def _prints_success(self, selected_printer, result):
        stopped = self._finish_printing()
        if stopped:
            self.status_label.config(text="Stopped. Remaining tasks are saved.", fg="#174F7F")
        else:
            self.status_label.config(text="Print run recorded.", fg="#21643E")
        pending = self.engine.pending_restock()
        messagebox.showinfo("Print Run Stopped" if stopped else "Print Run Recorded",
            f"Copies submitted  {result['submitted']}\nCopies used from stock  {result['stock_used']}"
            + ("\n\nCheck the printer for output." if result['submitted'] else "")
            + ("\n\nOpen History → Confirm shelf copies once the restock jobs have finished." if pending else ""),
            parent=self.root)

    def _prints_error(self, error_msg):
        self._finish_printing()
        messagebox.showerror("Print Run", f"{error_msg}\n\nRemaining work is saved. Check View Log for details.",
                             parent=self.root)
        self.status_label.config(text="Review remaining tasks before retrying.", fg="#A33D24")

    def _refresh_controls(self):
        ready = self.engine is not None and not self._busy
        queued = ready and any(t["copies_needed"] > 0 for t in self.engine.last_parsed_schedule)
        uncertain = queued and any(t.get("uncertain_copies") for t in self.engine.last_parsed_schedule)
        for widget in (self.sync_btn, self.preview_btn, self.manual_btn, self.inventory_btn,
                       self.restock_btn, self.history_btn):
            widget.config(state="normal" if ready else "disabled")
        for widget in (self.execute_print_btn, self.review_btn):
            widget.config(state="normal" if queued else "disabled")
        for widget in (self.change_packet_btn, self.change_copies_btn):
            widget.config(state="normal" if queued and not uncertain and self.engine.last_print_schedule else "disabled")
        self.stop_btn.config(state="normal" if self._stop_print is not None else "disabled")
        state = "disabled" if self._busy else "normal"
        for widget in (self.update_btn, self.settings_btn, self.save_btn, self.browse_excel_btn, self.excel_entry, self.key_entry,
                       self.context_entry, self.date_entry, self.prev_btn, self.next_btn, self.preview_search_entry):
            widget.config(state=state)
        self.printer_combo.config(state="disabled" if self._busy else "readonly")

    def refresh_summary(self):
        if not self.engine:
            self.summary_label.config(text="Inventory unavailable")
            return
        shelf, to_print = self.engine.preview_totals()
        tasks = self.engine.last_parsed_schedule
        restock = sum(t["copies_needed"] for t in tasks if t.get("kind") == "restock")
        summary = f"{shelf + to_print} packets queued   •   {shelf} from stock   •   {to_print} to print"
        if restock:
            summary += f" ({restock} for restock)"
        dates = sorted({t["date"] for t in tasks if t.get("date") and t["copies_needed"] > 0})
        if dates:
            summary += f"   •   {', '.join(dates) if len(dates) <= 2 else 'Multiple dates'}"
        self.summary_label.config(text=summary)

    def _set_busy(self, busy):
        self._busy = busy
        self._refresh_controls()

    def _can_edit_queue(self):
        if self.engine and any(t.get('uncertain_copies') for t in self.engine.last_parsed_schedule):
            messagebox.showwarning('Check Previous Submission',
                'Use Confirm & Print Now to check the previous submission before editing or replacing this queue.',
                parent=self.root)
            return False
        return True

    def _resolve_uncertain_submissions(self):
        for index, task in enumerate(self.engine.last_parsed_schedule):
            count = task.get('uncertain_copies', 0)
            if not count:
                continue
            answer = messagebox.askyesnocancel('Check Previous Submission',
                f"Student: {task['student']}\nPacket: {task['file_name']}\n"
                f"Printer: {task.get('pending_printer', '') or 'Previous printer'}\n"
                f"Copies with unknown status: {count}\n\n"
                'Check the printer output and Windows print queue. Have these complete copies printed?\n\n'
                'Yes: count them as completed.\n'
                'No: retry only after cancelling any old job and removing partial copies.\n'
                'Cancel: keep the remaining queue without printing.', parent=self.root)
            if answer is None:
                self.refresh_preview_trees()
                return False
            try:
                self.engine.resolve_uncertain_task(index, answer)
            except Exception as exc:
                messagebox.showerror("Queue Recovery", str(exc), parent=self.root)
                return False
        self.engine.last_parsed_schedule = [t for t in self.engine.last_parsed_schedule if t['copies_needed'] > 0]
        self.engine.recalculate_preview_groups()
        self.refresh_preview_trees()
        return True

    @staticmethod
    def _task_label(task):
        name = task['student']
        if task.get('uncertain_copies'):
            name += f" [check printer: x{task['uncertain_copies']}]"
        return name

    def _on_close(self):
        if self._busy:
            messagebox.showinfo('Work In Progress', 'Please wait for the current preview or print run to finish.', parent=self.root)
            return
        if self.engine:
            self.engine.close()
        self.root.destroy()


    @when_idle
    def check_for_updates(self):
        self._set_busy(True)
        self.status_label.config(text="Checking GitHub for updates…", fg="#174F7F")
        def check():
            try:
                update = check_github_update()
                self.root.after(0, self._update_available, update)
            except Exception as exc:
                self.root.after(0, self._update_failed, str(exc))
        threading.Thread(target=check, daemon=True).start()

    def _update_available(self, update):
        if update is None:
            self._set_busy(False)
            self.status_label.config(text=f"Version {APP_VERSION}. No newer desktop release is published.", fg="#21643E")
            return
        if not getattr(sys, "frozen", False):
            self._set_busy(False)
            messagebox.showinfo("App Update", "Run the packaged EXE to install updates. "
                                f"Version {update['version']} is available on GitHub.", parent=self.root)
            return
        if self.engine is None:
            self._update_failed("The local database could not be opened. Resolve that error before updating.")
            return
        if not messagebox.askyesno("App Update",
                f"Version {update['version']} is available. Install it and restart the app?\n\n"
                "Your queue and inventory will be saved and a database backup will be created.", parent=self.root):
            self._set_busy(False)
            self.status_label.config(text="Update postponed.")
            return
        session = Path(get_base_path()) / ".updates" / uuid.uuid4().hex
        self.status_label.config(text="Downloading update…", fg="#174F7F")
        def download():
            try:
                download_update(update, session,
                    lambda received, size: self.root.after(0, self._update_download_progress, received, size))
                helper, plan = prepare_update_helper(session, update, sys.executable)
                self.root.after(0, self._start_update_helper, helper, plan)
            except Exception as exc:
                self.root.after(0, self._update_failed, str(exc))
        threading.Thread(target=download, daemon=True).start()

    def _update_download_progress(self, received, size):
        self.print_progress.config(maximum=size, value=received)
        self.status_label.config(text=f"Downloading update  {received * 100 // size}%", fg="#174F7F")

    def _start_update_helper(self, helper, plan):
        try:
            subprocess.Popen([str(helper), "--apply-update", str(plan)], cwd=get_base_path(),
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError as exc:
            self._update_failed(str(exc))
            return
        # The saved queue is committed on every edit and print submission.
        # The helper waits until this process releases its Windows locks.
        self.engine.close()
        self.engine = None
        self.root.destroy()

    def _update_failed(self, detail):
        self.print_progress.config(value=0)
        self._set_busy(False)
        self.status_label.config(text="Update could not finish. Try again after checking the connection or security alert.",
                                 fg="#A33D24")
        messagebox.showerror("App Update", detail, parent=self.root)

    @when_idle
    def toggle_settings(self):
        if self.settings_frame.winfo_manager():
            self.settings_frame.pack_forget()
            self.settings_btn.config(text="Settings")
        else:
            self.settings_frame.pack(fill="x", pady=(4, 6), before=self.daily_controls)
            self.settings_btn.config(text="Hide Settings")
            self.excel_entry.focus_set()

    def refresh_setup_status(self):
        if not self.engine:
            self.setup_status.config(text="Inventory unavailable")
            return
        workbook = "Available" if os.path.isfile(self.engine.excel_file_path) else "Choose in Settings"
        folder = "Linked" if os.path.isdir(self.packet_folder) else "Sync Folders to link"
        printer = "Selected" if self.printer_combo.get() else "Choose a printer"
        self.setup_status.config(text=f"Workbook   {workbook}    •    PDF folder   {folder}\n"
                                     f"Printer   {printer}    •    Gemini   {self.engine.gemini_status}")

    @when_idle
    def _open_packet(self, packet, parent=None):
        try:
            open_file_externally(self.engine._resolve_packet_path(packet))
        except Exception as exc:
            messagebox.showerror("Open PDF", str(exc), parent=parent or self.root)

    def _open_preview_pdf(self, tree, item):
        parent = tree.parent(item)
        packet, _ = self._preview_group(tree, parent or item)
        self._open_packet(packet)

    @staticmethod
    def _table(parent, columns, height=12):
        frame = ttk.Frame(parent)
        frame.pack(fill="both", expand=True)
        names = [column[0] for column in columns]
        tree = ttk.Treeview(frame, columns=names, show="headings", selectmode="browse", height=height)
        for key, label, width in columns:
            tree.heading(key, text=label)
            tree.column(key, width=width, minwidth=min(width, 65), stretch=width >= 100)
        vertical = ttk.Scrollbar(frame, command=tree.yview)
        horizontal = ttk.Scrollbar(frame, orient="horizontal", command=tree.xview)
        tree.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        vertical.pack(side="right", fill="y")
        horizontal.pack(side="bottom", fill="x")
        tree.pack(fill="both", expand=True)
        return tree

    @when_idle
    def open_assignment_review(self):
        if not self.engine or not self.engine.last_parsed_schedule:
            return
        dialog = tk.Toplevel(self.root)
        dialog.title("Review Assignments")
        dialog.geometry("960x470")
        dialog.transient(self.root)
        dialog.grab_set()
        outer = ttk.Frame(dialog, padding=12)
        outer.pack(fill="both", expand=True)
        search = tk.StringVar()
        search_bar = ttk.Frame(outer)
        search_bar.pack(fill="x", pady=(0, 8))
        ttk.Label(search_bar, text="Filter").pack(side="left", padx=(0, 8))
        ttk.Entry(search_bar, textvariable=search).pack(side="left", fill="x", expand=True)
        details = ttk.Label(outer, wraplength=860, text="Select a row to see its source and matching context.")
        details.pack(side="bottom", fill="x", pady=(8, 0))
        buttons = ttk.Frame(outer)
        buttons.pack(side="bottom", fill="x", pady=(8, 0))
        tree = self._table(outer, [("student", "Student / purpose", 145),
                                   ("source", "Excel shorthand", 175), ("packet", "Selected PDF", 290),
                                   ("stock", "From shelf", 80), ("print", "To print", 65),
                                   ("date", "Date", 100)])
        allocations = {item["task_index"]: item["copies"] for item in self.engine.last_in_stock_schedule}
        deficits = {item["task_index"]: item["copies"] for item in self.engine.last_print_schedule}

        def select_task():
            selected = tree.selection()
            return self.engine.last_parsed_schedule[int(selected[0])] if selected else None

        def load(*_):
            for item in tree.get_children():
                tree.delete(item)
            query = search.get().strip().casefold()
            for idx, task in enumerate(self.engine.last_parsed_schedule):
                if task["copies_needed"] <= 0:
                    continue
                shorthand = task.get("shorthand", "Shelf restock" if task.get("kind") == "restock" else "Manual task")
                values = (self._task_label(task), shorthand, task["file_name"],
                          allocations.get(idx, 0), deficits.get(idx, 0), task.get("date", ""))
                if not query or any(query in str(value).casefold() for value in values):
                    tree.insert("", "end", iid=str(idx), values=values)
            selection_changed()

        def selection_changed(_=None):
            task = select_task()
            if not task:
                details.config(text="Select a row to see its source and matching context.")
            else:
                source = task.get("original_shorthand", task.get("shorthand", "Entered manually"))
                row = task.get("source_row")
                context = task.get("context") or "None selected"
                method = " • Used an approved match" if task.get("learned") else ""
                details.config(text=f"Excel row {row or '—'}  •  {source}\nMatching context  {context}{method}")
            state = "normal" if task else "disabled"
            open_button.config(state=state)
            can_manage = task and task.get("match_key") and task.get("context")
            can_learn = can_manage and task["copies_needed"] == 1 and not task.get("started")
            remember_button.config(state="normal" if can_learn else "disabled")
            forget_button.config(state="normal" if can_manage else "disabled")

        def open_selected(_=None):
            task = select_task()
            if task:
                self._open_packet(task["file_name"], dialog)

        def remember():
            task = select_task()
            if task is None:
                return
            unique = self.engine.remember_match(task)
            text = ("Saved for future previews in this context." if unique else
                    "This shorthand now has conflicting approvals. Future previews will ask Gemini to match it for review. "
                    "Use Forget matches and approve the correct packet if an earlier approval was wrong.")
            messagebox.showinfo("Approved Match", text, parent=dialog)

        def forget():
            task = select_task()
            if task and messagebox.askyesno("Forget Matches", "Remove all approvals for this shorthand in this context?",
                                            parent=dialog):
                self.engine.forget_matches(task)
                messagebox.showinfo("Approved Match", "Saved approvals removed.", parent=dialog)

        open_button = ttk.Button(buttons, text="Open PDF", command=open_selected)
        remember_button = ttk.Button(buttons, text="Remember match", command=remember)
        forget_button = ttk.Button(buttons, text="Forget matches", command=forget)
        for button in (open_button, remember_button, forget_button):
            button.pack(side="left", padx=(0, 8))
        ttk.Button(buttons, text="Close", command=dialog.destroy).pack(side="right")
        tree.bind("<<TreeviewSelect>>", selection_changed)
        tree.bind("<Double-1>", open_selected)
        search.trace_add("write", load)
        load()

    @when_idle
    def open_print_history(self):
        if not self.engine:
            return
        dialog = tk.Toplevel(self.root)
        dialog.title("Print History")
        dialog.geometry("980x500")
        dialog.transient(self.root)
        dialog.grab_set()
        frame = ttk.Frame(dialog, padding=12)
        frame.pack(fill="both", expand=True)
        search = tk.StringVar()
        ttk.Label(frame, text="Filter the most recent 500 entries").pack(anchor="w")
        ttk.Entry(frame, textvariable=search).pack(fill="x", pady=(2, 8))
        controls = ttk.Frame(frame)
        controls.pack(side="bottom", fill="x", pady=(8, 0))
        tree = self._table(frame, [
            ("time", "Recorded", 145), ("date", "Schedule date", 102),
            ("student", "Student / purpose", 145), ("packet", "Packet", 230),
            ("copies", "Copies", 62), ("stock", "Shelf", 52),
            ("printer", "Printer", 140), ("action", "Result", 125)])

        def refresh(*_):
            for item in tree.get_children():
                tree.delete(item)
            query = search.get().casefold().strip()
            for row in self.engine.print_history():
                if not query or any(query in str(value).casefold() for value in row):
                    tree.insert("", "end", values=(row[0].replace("T", " "), *row[1:]))
            pending = sum(count for _, count in self.engine.pending_restock())
            restock.config(text=f"Confirm shelf copies ({pending})", state="normal" if pending else "disabled")

        def confirm_shelf():
            self.open_restock_receipts(dialog)
            refresh()

        restock = ttk.Button(controls, command=confirm_shelf)
        restock.pack(side="left")
        ttk.Button(controls, text="Close", command=dialog.destroy).pack(side="right")
        search.trace_add("write", refresh)
        refresh()

    @when_idle
    def open_restock_receipts(self, parent=None):
        parent = parent or self.root
        batches = self.engine.pending_restock()
        if not batches:
            messagebox.showinfo("Confirm Shelf Copies", "There are no submitted restock copies to count.", parent=parent)
            return
        for packet, count in batches:
            answer = simpledialog.askinteger("Confirm Shelf Copies",
                f"{packet}\n\n{count} restock copies were submitted or confirmed printed. "
                "Once printing has finished, enter the number of complete copies you put on the shelf. "
                "Cancel to count them later.",
                minvalue=0, maxvalue=count, parent=parent)
            if answer is None:
                break
            try:
                self.engine.confirm_restock(packet, count, answer)
            except Exception as exc:
                messagebox.showerror("Restock", str(exc), parent=parent)
                break
        self.refresh_preview_trees()

    def _update_progress(self, packet, copy_number, total, submitted):
        if self._busy and self._stop_print and not self._stop_print.is_set():
            self.print_progress.config(maximum=max(total, 1), value=submitted)
            self.status_label.config(text=f"Copy {copy_number} of {total}  •  {submitted} submitted\n{packet}", fg="#174F7F")

    def stop_printing(self):
        if self._stop_print is not None:
            self._stop_print.set()
            self.stop_btn.config(state="disabled")
            self.status_label.config(text="Stopping after the current copy. Remaining work will be saved.", fg="#174F7F")

    def _finish_printing(self):
        stopped = self._stop_print is not None and self._stop_print.is_set()
        self._stop_print = None
        self.print_progress.config(value=0)
        self._set_busy(False)
        self.refresh_preview_trees()
        return stopped




# ==========================================
# 3. RUN APP
# ==========================================
if __name__ == "__main__" and len(sys.argv) == 2 and sys.argv[1] == "--smoke-test":
    import tempfile
    with tempfile.TemporaryDirectory(prefix="smartmath-smoke-") as temporary:
        smoke_base = Path(temporary)
        get_base_path = lambda: temporary
        DB_FILE = str(smoke_base / "inventory.db")
        CONFIG_FILE = str(smoke_base / "config.json")
        SUMATRA_EXE = str(smoke_base / "SumatraPDF.exe")
        smoke_root = tk.Tk()
        smoke_root.withdraw()
        try:
            smoke_app = TutoringAppGUI(smoke_root)
            smoke_root.update_idletasks()
            assert smoke_app.engine is not None
            assert str(smoke_app.update_btn.cget("state")) == "normal"
            assert str(smoke_app.manual_btn.cget("state")) == "normal"
            smoke_app.engine.close()
        finally:
            smoke_root.destroy()
    raise SystemExit(0)


if __name__ == "__main__":
    root = tk.Tk()
    # Windows releases the byte lock if the application closes or crashes.
    # Keep the lock handle open for the entire desktop session.
    import msvcrt

    lock_path = os.path.join(get_base_path(), ".print-manager.lock")
    try:
        lock = open(lock_path, "a+b")
    except OSError as exc:
        root.withdraw()
        messagebox.showerror("App Folder", f"Choose a writable folder for the extracted app.\n{exc}", parent=root)
        root.destroy()
    else:
        with lock:
            lock.seek(0)
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                root.withdraw()
                messagebox.showinfo("Daily Print Manager", "The app is already open in this folder.", parent=root)
                root.destroy()
            else:
                app = TutoringAppGUI(root)
                root.mainloop()
