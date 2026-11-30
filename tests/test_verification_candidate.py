import subprocess
import os
import tempfile
import unittest
from pathlib import Path

from orchestrator import verification_candidate as candidate


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


class CandidateTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.remote = self.root / "remote.git"
        self.owner = self.root / "owner"
        self.helper = self.root / "helper"
        git(self.root, "init", "--bare", str(self.remote))
        git(self.root, "clone", str(self.remote), str(self.owner))
        git(self.owner, "config", "user.name", "Test")
        git(self.owner, "config", "user.email", "test@example.com")
        for path in ("changed", "deleted", "unrelated"):
            (self.owner / path).write_text(f"base {path}")
        git(self.owner, "add", ".")
        git(self.owner, "commit", "-m", "Base")
        git(self.owner, "push", "origin", "HEAD")
        git(self.root, "clone", str(self.remote), str(self.helper))
        self.base = git(self.owner, "rev-parse", "HEAD")

    def test_publish_exact_job_tree_and_keep_owner_index(self):
        (self.owner / "changed").write_text("changed by job")
        (self.owner / "literal[1]").write_text("added by job")
        (self.owner / "deleted").unlink()
        (self.owner / "unrelated").write_text("staged by user")
        git(self.owner, "add", "unrelated")
        index = git(self.owner, "write-tree")
        snapshot = candidate.create(self.owner, self.base, ["changed", "literal[1]", "deleted"])
        self.assertEqual(git(self.owner, "rev-parse", "HEAD"), self.base)
        self.assertEqual(git(self.owner, "write-tree"), index)

        with candidate.publish(self.owner, "origin", snapshot) as ref:
            worktree = self.root / "attempt"
            with candidate.checkout(self.helper, "origin", ref, snapshot, worktree):
                self.assertEqual(git(worktree, "rev-parse", "HEAD^{tree}"), snapshot.tree)
                self.assertEqual((worktree / "changed").read_text(), "changed by job")
                self.assertEqual((worktree / "literal[1]").read_text(), "added by job")
                self.assertEqual((worktree / "unrelated").read_text(), "base unrelated")
                self.assertFalse((worktree / "deleted").exists())
            self.assertFalse(worktree.exists())
        self.assertEqual(git(self.owner, "ls-remote", "origin", ref), "")

    def test_moved_ref_cannot_be_used_as_the_candidate(self):
        (self.owner / "changed").write_text("job change")
        snapshot = candidate.create(self.owner, self.base, ["changed"])
        other_ref = "refs/orchestrator/verification/" + "1" * 32
        git(self.owner, "push", "origin", f"{self.base}:{other_ref}")
        worktree = self.root / "attempt"
        with self.assertRaisesRegex(candidate.CandidateError, "revision does not match"):
            with candidate.checkout(self.helper, "origin", other_ref, snapshot, worktree):
                self.fail("A different commit was accepted")
        self.assertFalse(worktree.exists())

    def test_reuses_clean_commit_and_rejects_unsafe_paths(self):
        self.assertEqual(candidate.create(self.owner, self.base, []).commit, self.base)
        for path in ("../outside", ".", "/absolute", "missing"):
            with self.subTest(path=path), self.assertRaises(candidate.CandidateError):
                candidate.create(self.owner, self.base, [path])

    def test_missing_ref_leaves_no_temporary_checkout_or_local_ref(self):
        snapshot = candidate.create(self.owner, self.base, [])
        missing_ref = candidate.REF_PREFIX + "2" * 32
        worktree = self.root / "attempt"
        with self.assertRaises(candidate.CandidateError):
            with candidate.checkout(self.helper, "origin", missing_ref, snapshot, worktree):
                self.fail("A missing ref was accepted")
        self.assertFalse(worktree.exists())
        self.assertEqual(git(self.helper, "for-each-ref", candidate.REF_PREFIX), "")

    def test_unmaterialized_lfs_input_rejects_checkout_and_cleans_up(self):
        (self.owner / ".gitattributes").write_text("asset filter=lfs\n")
        (self.owner / "asset").write_text("version https://git-lfs.github.com/spec/v1\noid sha256:" + "0" * 64 + "\nsize 10\n")
        snapshot = candidate.create(self.owner, self.base, [".gitattributes", "asset"])
        worktree = self.root / "attempt"
        with candidate.publish(self.owner, "origin", snapshot) as ref:
            with self.assertRaises(candidate.CandidateError):
                with candidate.checkout(self.helper, "origin", ref, snapshot, worktree):
                    self.fail("An unmaterialized asset was accepted")
        self.assertFalse(worktree.exists())
        self.assertEqual(git(self.helper, "for-each-ref", candidate.REF_PREFIX), "")


class SubmoduleTests(unittest.TestCase):
    """A project with submodules (DAoC-Mobile has three) can be checked on a helper: they are checked out at exactly
    the commits the verified candidate records."""

    def setUp(self):
        from unittest.mock import patch
        patcher = patch.dict(os.environ, {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "protocol.file.allow",
                                          "GIT_CONFIG_VALUE_0": "always"})  # local file submodules, in tests only
        patcher.start()
        self.addCleanup(patcher.stop)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        lib = self.root / "lib"
        git(self.root, "init", str(lib))
        for repo in (lib,):
            git(repo, "config", "user.name", "Test")
            git(repo, "config", "user.email", "test@example.com")
        (lib / "core.txt").write_text("core v1")
        git(lib, "add", ".")
        git(lib, "commit", "-m", "lib v1")
        self.remote = self.root / "remote.git"
        self.owner, self.helper = self.root / "owner", self.root / "helper"
        git(self.root, "init", "--bare", str(self.remote))
        git(self.root, "clone", str(self.remote), str(self.owner))
        git(self.owner, "config", "user.name", "Test")
        git(self.owner, "config", "user.email", "test@example.com")
        git(self.owner, "submodule", "add", str(lib), "Core")
        (self.owner / "app.txt").write_text("app")
        git(self.owner, "add", ".")
        git(self.owner, "commit", "-m", "Base with a submodule")
        git(self.owner, "push", "origin", "HEAD")
        git(self.root, "clone", str(self.remote), str(self.helper))
        self.base = git(self.owner, "rev-parse", "HEAD")
        self.lib = lib

    def test_a_fresh_checkout_has_the_submodule_at_the_recorded_commit_and_is_cleaned_up(self):
        snapshot = candidate.Candidate(self.base, git(self.owner, "rev-parse", "HEAD^{tree}"))
        destination = self.root / "check"
        with candidate.publish(self.owner, "origin", snapshot) as ref:
            with candidate.checkout(self.helper, "origin", ref, snapshot, destination) as tree:
                self.assertEqual((tree / "Core" / "core.txt").read_text(), "core v1")
        self.assertFalse(destination.exists())
        self.assertNotIn(str(destination), git(self.helper, "worktree", "list"))

    def test_a_kept_copy_keeps_its_submodule_and_follows_a_newer_one(self):
        snapshot = candidate.Candidate(self.base, git(self.owner, "rev-parse", "HEAD^{tree}"))
        kept = self.root / "kept"
        with candidate.publish(self.owner, "origin", snapshot) as ref:
            with candidate.checkout_into(self.helper, "origin", ref, snapshot, kept):
                pass
        (self.lib / "core.txt").write_text("core v2")
        git(self.lib, "commit", "-am", "lib v2")
        git(self.owner / "Core", "pull", "-q", "origin", git(self.lib, "branch", "--show-current"))
        git(self.owner, "commit", "-am", "Use lib v2")
        newer = candidate.Candidate(git(self.owner, "rev-parse", "HEAD"), git(self.owner, "rev-parse", "HEAD^{tree}"))
        with candidate.publish(self.owner, "origin", newer) as ref:
            with candidate.checkout_into(self.helper, "origin", ref, newer, kept) as tree:
                self.assertEqual((tree / "Core" / "core.txt").read_text(), "core v2")
