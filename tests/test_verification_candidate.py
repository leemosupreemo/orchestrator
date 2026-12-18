import os
import signal
import subprocess
import sys
import tempfile
import shutil
import unittest
from pathlib import Path
from unittest.mock import patch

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

    @unittest.skipUnless(shutil.which("git-lfs"), "git-lfs not installed")
    def test_unmaterialized_lfs_input_rejects_checkout_and_cleans_up(self):
        (self.owner / ".gitattributes").write_text("asset filter=lfs\n")
        (self.owner / "asset").write_text("version https://git-lfs.github.com/spec/v1\noid sha256:" + "0" * 64 + "\nsize 10\n")
        snapshot = candidate.create(self.owner, self.base, [".gitattributes", "asset"])
        # The object was never uploaded, on purpose: an installed git-lfs would refuse the push before the checkout.
        git(self.owner, "config", "core.hooksPath", "/dev/null")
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


class LeftoverRefTests(unittest.TestCase):
    """Temporary candidate refs never pile up on the remote, even when a run is stopped mid-check."""
    setUp = CandidateTests.setUp

    def remote_refs(self):
        listing = git(self.owner, "ls-remote", "--refs", "origin", candidate.REF_PREFIX + "*")
        return {line.split("\t")[1]: line.split("\t")[0] for line in listing.splitlines() if line}

    def put(self, name):
        ref = candidate.REF_PREFIX + name
        git(self.owner, "push", "-q", "origin", f"{self.base}:{ref}")
        return ref

    def snapshot(self):
        return candidate.Candidate(self.base, git(self.owner, "rev-parse", "HEAD^{tree}"))

    def test_a_published_ref_is_dated_and_gone_afterwards(self):
        with candidate.publish(self.owner, "origin", self.snapshot()) as ref:
            created, _, ident = ref[len(candidate.REF_PREFIX):].partition("-")
            self.assertTrue(created.isdigit() and len(created) == 10 and len(ident) == 32)
            self.assertIn(ref, self.remote_refs())
        self.assertEqual(self.remote_refs(), {})

    def test_only_dated_refs_older_than_a_day_are_swept(self):
        now = 2_000_000_000
        old = self.put(f"{now - candidate.STALE_AFTER - 60}-{'a' * 32}")
        fresh = self.put(f"{now - 600}-{'b' * 32}")
        undated = self.put("c" * 32)
        self.assertEqual(candidate.sweep(self.owner, "origin", now=now), [old])
        self.assertEqual(set(self.remote_refs()), {fresh, undated})

    def test_publishing_sweeps_leftovers_first(self):
        old = self.put(f"{1_000_000_000}-{'d' * 32}")
        with candidate.publish(self.owner, "origin", self.snapshot()):
            self.assertNotIn(old, self.remote_refs())

    def test_a_ref_that_moved_after_it_was_listed_is_not_deleted(self):
        ref = self.put(f"{1_000_000_000}-{'e' * 32}")
        real_git = candidate._git

        def listing_says_another_commit(root, *args, **kwargs):
            out = real_git(root, *args, **kwargs)
            return out.replace(self.base, "1" * 40) if args[0] == "ls-remote" else out
        with patch.object(candidate, "_git", side_effect=listing_says_another_commit):
            self.assertEqual(candidate.sweep(self.owner, "origin"), [])
        self.assertIn(ref, self.remote_refs())

    def test_an_unreachable_remote_sweeps_nothing_and_never_raises(self):
        self.assertEqual(candidate.sweep(self.owner, str(self.root / "missing.git")), [])

    def test_checkouts_accept_both_ref_formats_and_nothing_else(self):
        snapshot = self.snapshot()
        for name in (f"{1_900_000_000}-{'f' * 32}", "f" * 32):
            ref = self.put(name)
            destination = self.root / name
            with candidate.checkout(self.helper, "origin", ref, snapshot, destination) as tree:
                self.assertTrue((tree / "changed").exists())
        for bad in ("../../heads/main", "123-" + "f" * 32, "x" * 32):
            with self.assertRaises(candidate.CandidateError):
                with candidate.checkout(self.helper, "origin", candidate.REF_PREFIX + bad, snapshot, self.root / "bad"):
                    pass

    def test_a_stop_signal_mid_check_still_deletes_the_ref(self):
        script = (
            "import os, signal, sys\n"
            "from pathlib import Path\n"
            "from orchestrator import verification_candidate as c\n"
            "snap = c.Candidate(sys.argv[2], sys.argv[3])\n"
            "with c.publish(Path(sys.argv[1]), 'origin', snap) as ref:\n"
            "    print(ref, flush=True)\n"
            "    os.kill(os.getpid(), signal.SIGTERM)\n"
            "    signal.pause()\n"
        )
        snapshot = self.snapshot()
        handler_before = signal.getsignal(signal.SIGTERM)
        done = subprocess.run([sys.executable, "-c", script, str(self.owner), snapshot.commit, snapshot.tree],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 128 + signal.SIGTERM, done.stderr)
        self.assertTrue(done.stdout.startswith(candidate.REF_PREFIX))
        self.assertEqual(self.remote_refs(), {})
        self.assertIs(signal.getsignal(signal.SIGTERM), handler_before)  # this process's own handler untouched
