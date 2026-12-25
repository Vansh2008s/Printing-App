# SmartMath Tutoring desktop app

The Python desktop app prepares worksheet packets from the tutoring schedule, uses physical shelf stock, and submits the remaining copies through portable SumatraPDF. The app saves its queue, stock, history and approved shorthand matches in the inventory database beside the executable.

## First installation with the updater

1. Download `master_app.exe` from the latest **SmartMath Desktop** release.
2. Close the existing app and replace its executable with this download.
3. Keep portable `SumatraPDF.exe` in that folder. An existing `inventory.db` and `config.json` are loaded automatically. Settings and packet paths can be configured from the app.
4. Open the app. Its header displays version 2.0.0 and a **Check for Updates** button.

The first updater-equipped version needs this manual replacement. Later releases can be installed from inside the app.

## Publish an update

1. Edit `desktop/master_app.py` locally and increase `APP_VERSION`, for example from `2.0.0` to `2.0.1`.
2. Commit and push the changes to `master`. The Windows build, tests and packaged app check run automatically.
3. When the checks pass, the workflow publishes the new version as `desktop-v2.0.1` with `master_app.exe` and `update-manifest.json` attached. If that version already has a release, the build succeeds and publication is skipped.
4. On the tutoring laptop, click **Check for Updates** and approve installation.

To rerun a build manually, open **Actions**, choose **Build and release desktop app**, and click **Run workflow**. Select `master`. The publish checkbox controls whether a new version is released for a manual run.

Published versions have unique tags. Increase `APP_VERSION` before publishing another release. An existing published version is never overwritten by the workflow. Keep the repository public for update checks and downloads without GitHub credentials on the tutoring laptop.

## How an in-app update works

The app reads the latest public GitHub release from `Vansh2008s/Printing-App`. It selects releases containing this desktop app's update manifest, compares numeric version numbers, and checks the expected repository, asset name, size and SHA-256 checksum. The download happens after the user approves installation.

The current executable is copied to an update helper in `.updates`. The helper starts through the app's explicit update command and waits for the original process to exit. After acquiring the app folder lock, it creates an `update-backups` subfolder with the previous EXE and a consistent SQLite backup of `inventory.db`. It replaces the executable and starts the updated app from the same folder.

The queue is saved on every edit and submission. Settings, inventory, packet PDFs and SumatraPDF stay in the app folder. Failed downloads leave the running app available. Replacement errors leave a diagnostic in `update-error.txt`. Backups are retained in `update-backups` so an earlier executable and database can be restored if needed.

The app needs a writable extracted folder on the local Windows drive. Close it on other sessions before updating. Published files contain the app executable and update metadata. Worksheets, tracking workbooks, API keys, databases and logs are local files.

## Norton and Windows prompts

These builds are unsigned. A Norton or Windows reputation warning may recur for a new build. Opening a particular build does not establish that later versions will be allowed. If a warning recurs, record the exact detection and affected file. Norton provides a review process for an incorrectly detected application.

[Norton guidance for incorrect detections](https://support.norton.com/sp/en/us/home/current/solutions/kb20100222230832EN)

## Local build and tests

Run these commands from `desktop` in a Windows Python 3.15 environment.

```powershell
python -m pip install -r requirements.txt
python -m unittest discover -s tests -p "test_*.py" -v
python -m PyInstaller --clean --noconfirm --noconsole --onefile --hidden-import=openpyxl master_app.py
python -c "import subprocess; subprocess.run(['dist/master_app.exe', '--smoke-test'], check=True, timeout=60)"
python build_release.py
```

The tests use synthetic worksheets, temporary databases and simulated printer submissions. Windows builds also exercise process waiting and the update folder lock. The packaged smoke test creates its data in a temporary directory, opens the Tkinter interface without making a Gemini request, and exits. Physical printing should be checked on the target Brother printer.
