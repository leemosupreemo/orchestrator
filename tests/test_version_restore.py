import subprocess
import tempfile
import unittest
from pathlib import Path

from orchestrator.experience_loop import restore_version


class VersionRestoreTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.git("init", "-b", "job")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.org")
        self.file = self.root / "app"
        self.versions = []
        for i in range(1, 4):
            self.file.write_text(str(i))
            self.git("add", "app")
            self.git("commit", "-m", str(i))
            self.versions.append(dict(version=f"0.{i}", commit=self.git("rev-parse", "HEAD"), spec_snapshot={"title": str(i)}))
        self.job = dict(branch="job", experience_versions=self.versions, spec={"title": "3"})

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.root, text=True).strip()

    def restore(self, i=0):
        return restore_version(self.root, self.job, self.versions[i]["version"], self.versions[-1]["version"], self.versions[i]["commit"])

    def test_restore_then_return_to_later_version(self):
        self.restore()
        self.assertEqual(self.file.read_text(), "1")
        self.assertEqual(self.job["spec"]["title"], "1")
        self.assertEqual(self.git("rev-parse", "HEAD^"), self.versions[2]["commit"])
        self.restore(2)
        self.assertEqual(self.file.read_text(), "3")
        self.assertEqual(len(self.versions), 5)

    def test_dirty_or_stale(self):
        with self.assertRaises(ValueError):
            restore_version(self.root, self.job, "0.1", "0.2", self.versions[0]["commit"])
        self.file.write_text("unsaved")
        with self.assertRaises(ValueError):
            self.restore()
        self.assertEqual(self.file.read_text(), "unsaved")
        self.assertEqual(len(self.versions), 3)

    def test_same_commit_only_changes_requirements(self):
        head = self.git("rev-parse", "HEAD")
        self.versions[1]["commit"] = head
        self.restore(1)
        self.assertEqual(self.job["spec"]["title"], "2")
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        with self.assertRaises(ValueError):
            self.restore(1)
