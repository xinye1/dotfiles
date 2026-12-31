#!/usr/bin/env python3
"""Tests for bin/.local/bin/claude-scratch-clean. Only ever runs on a throwaway --root.

CLAUDE_SCRATCH_CLEAN_BIN points the suite at another copy (the mutation check).
"""
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
TOOL = Path(os.environ.get("CLAUDE_SCRATCH_CLEAN_BIN",
                           REPO / "bin/.local/bin/claude-scratch-clean"))
# ctime cannot be set back, so "idle" is a tiny --days and a short wait.
IDLE = str(0.2 / 86400)


class Clean(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name, "s")
        self.app = self.root / "111/scratchpad/app"
        for d in ("node_modules/x/node_modules/y", ".next/cache"):
            (self.app / d).mkdir(parents=True)
            (self.app / d / "f").write_text("x" * 5000)
        for f in ("package.json", "pnpm-lock.yaml", "notes.md"):
            (self.app / f).write_text("keep")

    def run_tool(self, *args, days=IDLE):
        time.sleep(0.4)
        r = subprocess.run([TOOL, "--root", self.root, "--days", days, *args],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def left(self):
        return sorted(p.name for p in self.app.iterdir())

    def test_idle_session_loses_only_rebuildable_folders(self):
        self.run_tool()
        self.assertEqual(self.left(), ["notes.md", "package.json", "pnpm-lock.yaml"])

    def test_recent_session_is_kept(self):
        self.run_tool(days="2")
        self.assertIn("node_modules", self.left())

    def test_dry_run_deletes_nothing(self):
        self.assertIn("would delete", self.run_tool("--dry-run"))
        self.assertIn("node_modules", self.left())

    def test_session_in_use_is_kept(self):
        p = subprocess.Popen([sys.executable, "-c", "input()"], cwd=self.app,
                             stdin=subprocess.PIPE)
        try:
            self.run_tool()
        finally:
            p.communicate(b"\n")
        self.assertIn("node_modules", self.left())

    def test_no_lockfile_keeps_node_modules(self):
        (self.app / "pnpm-lock.yaml").unlink()
        self.run_tool()
        self.assertIn("node_modules", self.left())

    def test_symlinks_are_not_followed(self):
        with tempfile.TemporaryDirectory() as out:
            real = Path(out, "node_modules")
            real.mkdir()
            (real / "f").write_text("keep")
            web = self.root / "111/web"
            web.mkdir()
            for f in ("package.json", "yarn.lock"):
                (web / f).write_text("{}")
                Path(out, f).write_text("{}")  # so only the symlink check saves it
            (web / "node_modules").symlink_to(real)
            (self.root / "222").symlink_to(out)
            self.run_tool()
            self.assertTrue((real / "f").exists())

    def test_unreadable_folder_does_not_block_the_session(self):
        locked = self.root / "111/locked"
        locked.mkdir(mode=0)
        self.addCleanup(locked.chmod, 0o700)
        self.run_tool()
        self.assertNotIn("node_modules", self.left())

    def test_bad_days_is_refused(self):
        for days in ("nan", "inf", "0", "-1"):
            r = subprocess.run([TOOL, "--root", self.root, f"--days={days}"],
                               capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 2, days)
        self.assertIn("node_modules", self.left())

    def test_missing_root_is_fine(self):
        self.root = self.root / "absent"
        self.assertIn("nothing to do", self.run_tool())


if __name__ == "__main__":
    unittest.main()
