"""A helper computer's result is read from its commit into a folder of its own (remote_tasks.stage_result), never patched into the
working folder: a parallel stage then integrates it with every other task's result (wave_integration)."""
from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from orchestrator import remote_tasks, wave_integration as wi


def git(cwd, *args, input_text=None):
    return subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True, input=input_text).stdout.strip()


class StageResultTests(unittest.TestCase):
    REF = "refs/orchestrator/tasks/test"

    def setUp(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        self.tmp, self.staging = tmp, tmp / "staging"
        git(tmp, "init", "-q", "--bare", "-b", "main", str(tmp / "origin.git"))
        self.owner, self.helper = tmp / "owner", tmp / "helper"
        git(tmp, "clone", "-q", str(tmp / "origin.git"), str(self.owner))
        for repo in (self.owner,):
            git(repo, "config", "user.email", "t@example.invalid")
            git(repo, "config", "user.name", "T")
        (self.owner / "docs").mkdir()
        for name, text in (("a.txt", "base a"), ("old.txt", "old"), ("docs/guide.md", "guide"), ("run.sh", "echo")):
            (self.owner / name).write_text(text)
        (self.owner / "docs" / "latest").symlink_to("guide.md")
        git(self.owner, "add", "-A")
        git(self.owner, "commit", "-q", "-m", "base")
        git(self.owner, "push", "-q", "origin", "main")
        self.base = git(self.owner, "rev-parse", "HEAD")
        git(tmp, "clone", "-q", str(tmp / "origin.git"), str(self.helper))
        git(self.helper, "config", "user.email", "t@example.invalid")
        git(self.helper, "config", "user.name", "T")

    def publish(self, message="the task", add_all=True):
        if add_all:
            git(self.helper, "add", "-A")
        git(self.helper, "commit", "-q", "-m", message)
        commit = git(self.helper, "rev-parse", "HEAD")
        git(self.helper, "push", "-q", "-f", "origin", f"HEAD:{self.REF}")
        return commit

    def stage(self, commit):
        return remote_tasks.stage_result(self.owner, self.base, self.REF, commit, self.staging)

    def test_changes_additions_and_deletions_come_back_as_a_result_and_the_working_folder_is_untouched(self):
        (self.helper / "a.txt").write_text("helper a")
        (self.helper / "deep" / "er").mkdir(parents=True)
        (self.helper / "deep" / "er" / "new.txt").write_bytes(b"new \x00\xff bytes")
        (self.helper / "old.txt").unlink()
        before = git(self.owner, "status", "--porcelain")
        got = self.stage(self.publish())
        self.assertEqual(sorted(got), ["a.txt", "deep/er/new.txt", "old.txt"])
        self.assertEqual(got["a.txt"].read_text(), "helper a")
        self.assertEqual(got["deep/er/new.txt"].read_bytes(), b"new \x00\xff bytes")
        self.assertIsNone(got["old.txt"])
        self.assertEqual((git(self.owner, "status", "--porcelain"), (self.owner / "a.txt").read_text()), (before, "base a"))
        self.assertEqual(git(self.owner, "for-each-ref", "refs/orchestrator/fetched"), "")  # the temporary ref is gone

    def test_modes_and_links_are_kept(self):
        (self.helper / "run.sh").chmod(0o755)
        (self.helper / "docs" / "latest").unlink()
        (self.helper / "docs" / "latest").symlink_to("../a.txt")
        got = self.stage(self.publish())
        self.assertTrue(os.access(got["run.sh"], os.X_OK))
        self.assertTrue(got["docs/latest"].is_symlink())
        self.assertEqual(os.readlink(got["docs/latest"]), "../a.txt")

    def test_a_rename_is_a_deletion_and_a_new_file(self):
        git(self.helper, "mv", "old.txt", "renamed.txt")
        got = self.stage(self.publish())
        self.assertEqual((got["old.txt"], got["renamed.txt"].read_text()), (None, "old"))

    def test_a_result_that_changes_nothing_is_an_empty_result(self):
        git(self.helper, "commit", "-q", "--allow-empty", "-m", "nothing")
        git(self.helper, "push", "-q", "origin", f"HEAD:{self.REF}")
        self.assertEqual(self.stage(git(self.helper, "rev-parse", "HEAD")), {})

    def test_a_link_that_leaves_the_project_is_refused(self):
        for target in ("/etc/passwd", "../../elsewhere"):
            (self.helper / "evil").unlink(missing_ok=True)
            (self.helper / "evil").symlink_to(target)
            commit = self.publish(target)
            with self.assertRaises(wi.UnsafeResult):
                self.stage(commit)
            git(self.helper, "reset", "-q", "--hard", self.base)

    def test_a_path_inside_dot_git_is_refused(self):
        blob = git(self.helper, "hash-object", "-w", "--stdin", input_text="[core]\n")
        inner = git(self.helper, "mktree", input_text=f"100644 blob {blob}\tconfig\n")
        tree = git(self.helper, "mktree", input_text=f"040000 tree {inner}\t.git\n100644 blob {blob}\ta.txt\n")
        commit = git(self.helper, "commit-tree", tree, "-p", self.base, "-m", "crafted")
        git(self.helper, "push", "-q", "origin", f"{commit}:{self.REF}")
        with self.assertRaises(wi.UnsafeResult):
            self.stage(commit)

    def test_a_submodule_change_is_refused(self):
        sha = git(self.helper, "rev-parse", "HEAD")
        git(self.helper, "update-index", "--add", "--cacheinfo", f"160000,{sha},vendor")
        with self.assertRaises(wi.UnsafeResult):
            self.stage(self.publish(add_all=False))

    def test_a_commit_that_isnt_the_reported_one_or_isnt_on_the_starting_code_is_refused(self):
        (self.helper / "a.txt").write_text("x")
        commit = self.publish()
        with self.assertRaises(RuntimeError):
            remote_tasks.stage_result(self.owner, self.base, self.REF, "0" * 40, self.staging)
        git(self.helper, "commit", "-q", "--allow-empty", "-m", "a second commit")
        git(self.helper, "push", "-q", "-f", "origin", f"HEAD:{self.REF}")
        with self.assertRaises(RuntimeError):
            remote_tasks.stage_result(self.owner, self.base, self.REF, git(self.helper, "rev-parse", "HEAD"), self.staging)
        self.assertEqual(git(self.owner, "for-each-ref", "refs/orchestrator/fetched"), "")
        self.assertNotEqual(commit, "")

    def test_what_comes_back_goes_through_the_integrator_like_any_other_result(self):
        (self.helper / "a.txt").write_text("helper a")
        (self.helper / "old.txt").unlink()
        changes = self.stage(self.publish())
        it = wi.Integrator(self.owner, lambda: "h", lambda: {}, before={})
        self.assertTrue(it.offer(1, changes).accepted)
        self.assertEqual(((self.owner / "a.txt").read_text(), (self.owner / "old.txt").exists()), ("helper a", False))


if __name__ == "__main__":
    unittest.main()
