"""The one place worktrees are made (worktrees.py), used by the integration check, both previews and jobs at once.
Git runs only in throwaway repositories."""
from __future__ import annotations

import os
import signal
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from orchestrator import worktrees

ROOT = Path(__file__).resolve().parents[1]


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True).stdout.strip()


class WorktreeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.email", "test@example.invalid")
        git(self.repo, "config", "user.name", "Test")
        (self.repo / "a.txt").write_text("a")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "first")
        git(self.repo, "branch", "feature")

    def test_a_scratch_checkout_is_removed_even_when_the_work_fails(self):
        with self.assertRaises(ValueError):
            with worktrees.scratch(self.repo, "main") as work:
                seen = work
                self.assertTrue((work / "a.txt").exists())
                raise ValueError("the build failed")
        self.assertFalse(seen.exists())
        self.assertEqual(len(git(self.repo, "worktree", "list").splitlines()), 1)

    def test_analyzer_scratch_checkout_skips_post_checkout_hooks(self):
        hook = self.repo / ".git" / "hooks" / "post-checkout"
        hook.write_text("#!/bin/sh\ntouch checkout-hook-ran\n")
        hook.chmod(0o700)
        with worktrees.scratch(self.repo, "main") as work:
            self.assertTrue((work / "checkout-hook-ran").exists())
        with worktrees.scratch(self.repo, "main", disable_hooks=True) as work:
            self.assertTrue((work / "a.txt").exists())
            self.assertFalse((work / "checkout-hook-ran").exists())

    def test_a_bad_ref_says_so(self):
        with self.assertRaises(worktrees.WorktreeError):
            with worktrees.scratch(self.repo, "no-such-branch"):
                pass

    def test_a_kept_checkout_is_reused_and_a_branch_checked_out_elsewhere_still_works(self):
        kept = self.tmp / "kept"
        self.assertEqual(worktrees.ensure(self.repo, kept, "main"), kept)  # main is checked out in the repo: detached, so fine
        (kept / "note.txt").write_text("work")
        self.assertEqual(worktrees.ensure(self.repo, kept, "main"), kept)
        self.assertTrue((kept / "note.txt").exists())
        self.assertFalse(worktrees.remove(self.repo, kept))  # uncommitted work: kept
        self.assertTrue(worktrees.remove(self.repo, kept, force=True))
        self.assertFalse(kept.exists())

    def test_a_checkout_killed_while_git_was_making_it_is_made_again(self):
        started = self.tmp / "checking-out"
        (self.repo / ".gitattributes").write_text("b.txt filter=stall\n")
        (self.repo / "b.txt").write_text("b")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "second")
        git(self.repo, "config", "filter.stall.smudge", f"touch '{started}'; sleep 60")  # holds the checkout part way
        kept = self.tmp / "kept"
        making = subprocess.Popen(["git", "worktree", "add", "--detach", str(kept), "main"], cwd=self.repo,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        deadline = time.time() + 30
        while not started.exists() and time.time() < deadline:
            time.sleep(0.02)
        os.killpg(making.pid, signal.SIGKILL)
        making.wait()
        git(self.repo, "config", "--unset", "filter.stall.smudge")
        self.assertTrue((kept / ".git").exists())  # it looks like a checkout
        self.assertFalse((kept / "b.txt").exists())  # but isn't a whole one
        worktrees.ensure(self.repo, kept, "main")
        self.assertEqual((kept / "b.txt").read_text(), "b")

    def test_what_a_killed_removal_left_is_moved_aside_and_the_checkout_made_again(self):
        kept = worktrees.ensure(self.repo, self.tmp / "kept", "main")
        (kept / "half.txt").write_text("left behind")
        (kept / ".git").unlink()
        self.assertFalse(worktrees.remove(self.repo, kept, force=True))  # what a build does first: git can't remove it
        worktrees.ensure(self.repo, kept, "main")
        self.assertTrue((kept / "a.txt").exists())
        self.assertFalse((kept / "half.txt").exists())
        [aside] = self.tmp.glob("kept.leftover-*")
        self.assertEqual((aside / "half.txt").read_text(), "left behind")

    def test_where_a_branch_is_checked_out(self):
        self.assertEqual(worktrees.checked_out_in(self.repo, "main").resolve(), self.repo.resolve())
        self.assertIsNone(worktrees.checked_out_in(self.repo, "feature"))

    def test_nothing_else_makes_its_own_worktrees(self):
        # verification_candidate.py is the one exception: it checks the exact commit and tree it was sent, and refuses
        # checkouts that need submodules or Git LFS files, around its own `worktree add`. The shared helper does neither.
        allowed = {"worktrees.py", "verification_candidate.py"}
        for path in (ROOT / "orchestrator").rglob("*.py"):
            if path.name not in allowed and "__pycache__" not in path.parts:
                self.assertNotIn('"worktree", "add"', path.read_text(encoding="utf-8"), path)

    def test_a_checkout_another_task_is_still_making_is_waited_for(self):
        """Tasks built side by side make their checkouts at the same moment; git gives up on an entry it finds half written."""
        real, adds = worktrees._git, []
        busy = "fatal: failed to read .git/worktrees/job_task_2/commondir: Undefined error: 0"

        def racing(cwd, *args):
            if "add" in args:
                adds.append(args)
                if len(adds) < 3:
                    return subprocess.CompletedProcess(args, 128, "", busy)
            return real(cwd, *args)
        with mock.patch.object(worktrees, "_git", racing), mock.patch.object(worktrees.time, "sleep"):
            self.assertTrue((worktrees.ensure(self.repo, self.tmp / "task") / ".git").exists())
        self.assertEqual(len(adds), 3)
        for error, tries in ((busy, 5), ("fatal: invalid reference: nope", 1)):
            with mock.patch.object(worktrees, "_git", return_value=subprocess.CompletedProcess([], 128, "", error)) as git_call, \
                    mock.patch.object(worktrees.time, "sleep"), self.assertRaises(worktrees.WorktreeError):
                worktrees.ensure(self.repo, self.tmp / "other")
            self.assertEqual(sum("add" in c.args for c in git_call.call_args_list), tries, error)



if __name__ == "__main__":
    unittest.main()
