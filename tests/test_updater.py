"""Tests for ios_label_printer.updater. Run with: python -m unittest discover -s tests"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

from ios_label_printer import __version__, updater


class VersionTests(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(updater.parse_version("v1.2.3"), ((1, 2, 3), True))
        self.assertEqual(updater.parse_version("1.2"), ((1, 2, 0), True))
        self.assertEqual(updater.parse_version("1.3.0-beta.1"), ((1, 3, 0), False))
        with self.assertRaises(ValueError):
            updater.parse_version("latest")

    def test_is_newer(self):
        self.assertTrue(updater.is_newer("v1.1.4", "1.1.3"))
        self.assertTrue(updater.is_newer("1.2", "1.1.3"))
        self.assertTrue(updater.is_newer("1.10.0", "1.9.9"))
        self.assertTrue(updater.is_newer("2.0.0", "1.99.99"))
        self.assertFalse(updater.is_newer("v1.1.3", "1.1.3"))
        self.assertFalse(updater.is_newer("1.1.3.0", "1.1.3"))
        self.assertFalse(updater.is_newer("1.1.2", "1.1.3"))
        self.assertFalse(updater.is_newer("1.2.0-beta", "1.2.0"))
        self.assertTrue(updater.is_newer("1.2.0", "1.2.0-beta"))
        self.assertFalse(updater.is_newer("nightly", "1.1.3"))

    def test_default_is_running_version(self):
        self.assertFalse(updater.is_newer(__version__))
        self.assertTrue(updater.is_newer("999.0.0"))


class ReleaseJsonTests(unittest.TestCase):
    def test_finds_windows_asset(self):
        release = updater.release_from_json(
            {
                "tag_name": "v1.2.0",
                "name": "1.2.0",
                "body": "Notes",
                "html_url": "https://example.invalid/r",
                "assets": [
                    {"name": "other.zip", "browser_download_url": "x", "size": 1},
                    {"name": updater.ASSET_NAME, "browser_download_url": "https://dl/a.zip", "size": 42},
                ],
            }
        )
        self.assertEqual(release.version, "1.2.0")
        self.assertEqual(release.asset_url, "https://dl/a.zip")
        self.assertEqual(release.asset_size, 42)

    def test_missing_asset(self):
        release = updater.release_from_json({"tag_name": "1.2.0", "assets": []})
        self.assertIsNone(release.asset_url)
        with self.assertRaises(updater.UpdateError):
            updater.prepare_update(release)


class ExtractTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _zip(self, entries: dict[str, str]) -> Path:
        path = self.tmp / "a.zip"
        with zipfile.ZipFile(path, "w") as zf:
            for name, data in entries.items():
                zf.writestr(name, data)
        return path

    def test_flat_layout(self):
        z = self._zip({updater.EXE_NAME: "exe", "_internal/x.dll": "dll"})
        self.assertEqual(updater.extract_app(z, self.tmp / "out"), (self.tmp / "out").resolve())

    def test_wrapped_layout(self):
        z = self._zip({f"ios-label-printer/{updater.EXE_NAME}": "exe"})
        out = updater.extract_app(z, self.tmp / "out")
        self.assertEqual(out.name, "ios-label-printer")

    def test_missing_exe(self):
        z = self._zip({"README.txt": "hi"})
        with self.assertRaises(updater.UpdateError):
            updater.extract_app(z, self.tmp / "out")

    def test_rejects_path_traversal(self):
        z = self._zip({"../evil.txt": "x", updater.EXE_NAME: "exe"})
        with self.assertRaises(updater.UpdateError):
            updater.extract_app(z, self.tmp / "out")
        self.assertFalse((self.tmp / "evil.txt").exists())

    def test_not_a_zip(self):
        bad = self.tmp / "bad.zip"
        bad.write_text("not a zip")
        with self.assertRaises(updater.UpdateError):
            updater.extract_app(bad, self.tmp / "out")


class HelperScriptTests(unittest.TestCase):
    def test_paths_are_quoted(self):
        script = updater.build_helper_script(
            1234, Path(r"C:\Temp\new"), Path(r"C:\Users\O'Neil\App"), Path(r"C:\Temp"), log_path=Path(r"C:\l.log")
        )
        self.assertIn("$AppPid   = 1234", script)
        self.assertIn(r"$Target   = 'C:\Users\O''Neil\App'", script)
        self.assertIn("$ExeName  = 'ios-label-printer.exe'", script)
        self.assertNotIn("__", script.replace("__version__", ""))


@unittest.skipUnless(sys.platform == "win32", "helper is a Windows PowerShell script")
class HelperEndToEndTests(unittest.TestCase):
    """Run the generated helper against a fake install folder."""

    EXE = "fake-app.exe"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.stub_exe = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "hostname.exe"
        self.target = self.tmp / "Label Printer's App"
        (self.target / "_internal").mkdir(parents=True)
        shutil.copy(self.stub_exe, self.target / self.EXE)
        (self.target / "_internal" / "old.dll").write_text("old")
        (self.target / "my-notes.txt").write_text("keep me")
        self.staging = self.tmp / "staging"
        self.source = self.staging / "new"
        (self.source / "_internal").mkdir(parents=True)
        (self.source / "_internal" / "new.dll").write_text("new")
        (self.source / "README.txt").write_text("v2")
        self.log = self.tmp / "update.log"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run(self, wait_for_pid: int | None = None) -> None:
        expected = 0 if (self.source / self.EXE).exists() else 1
        pid = wait_for_pid or 999999
        script = updater.build_helper_script(
            pid, self.source, self.target, self.staging, exe_name=self.EXE, log_path=self.log, wait_seconds=30
        )
        helper = self.staging / updater.HELPER_NAME
        updater.write_helper_script(helper, script)
        proc = updater.start_helper(helper, env=dict(os.environ))
        self.assertEqual(proc.wait(timeout=90), expected, self.log.read_text())

    def test_swaps_folder_after_app_exits(self):
        shutil.copy(self.stub_exe, self.source / self.EXE)
        app = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(2)"])
        self._run(wait_for_pid=app.pid)
        self.assertIsNotNone(app.poll(), "helper must wait for the app to exit")
        self.assertTrue((self.target / "_internal" / "new.dll").exists())
        self.assertFalse((self.target / "_internal" / "old.dll").exists(), "stale program files must go")
        self.assertEqual((self.target / "my-notes.txt").read_text(), "keep me")
        self.assertEqual((self.target / "README.txt").read_text(), "v2")
        self.assertFalse(Path(str(self.target) + ".old-update").exists())
        self.assertFalse(self.staging.exists(), "staging folder should be cleaned up")
        self.assertIn("Update installed", self.log.read_text())

    def test_copies_in_place_when_folder_is_held_open(self):
        shutil.copy(self.stub_exe, self.source / self.EXE)
        # A process whose working directory is the install folder blocks the rename.
        holder = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(20)"], cwd=self.target)
        try:
            self._run()
        finally:
            holder.kill()
            holder.wait()
        self.assertIn("copying files in place", self.log.read_text())
        self.assertTrue((self.target / "_internal" / "new.dll").exists())
        self.assertEqual((self.target / "README.txt").read_text(), "v2")
        self.assertEqual((self.target / "my-notes.txt").read_text(), "keep me")
        self.assertFalse(self.staging.exists())

    def test_rolls_back_when_new_build_is_broken(self):
        # No exe in the new build -> helper must restore the old folder untouched.
        self._run()
        self.assertTrue((self.target / "_internal" / "old.dll").exists())
        self.assertFalse((self.target / "_internal" / "new.dll").exists())
        self.assertTrue((self.target / self.EXE).exists())
        self.assertFalse(Path(str(self.target) + ".old-update").exists())
        self.assertIn("restoring the previous version", self.log.read_text())


if __name__ == "__main__":
    unittest.main()
