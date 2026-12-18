"""Copies of a project kept on a helper between checks, so build caches stay warm."""
import json
import tempfile
import threading
import unittest
from pathlib import Path

from orchestrator import verification_candidate as candidate
from orchestrator import workspaces
from orchestrator.verification_transport import repository_identity

from tests import test_verification_candidate as candidate_tests
from tests.test_verification_candidate import git


class LeaseTests(unittest.TestCase):
    def test_a_copy_belongs_to_one_check_at_a_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            with workspaces.lease("abc123", base) as first:
                self.assertEqual(first, base / "abc123" / "0")
                with workspaces.lease("abc123", base) as second:
                    self.assertIsNone(second)                      # busy: the check uses a throwaway checkout
                with workspaces.lease("def456", base) as other:
                    self.assertIsNotNone(other)                    # another project has its own copies
            with workspaces.lease("abc123", base) as again:
                self.assertEqual(again, first)                     # free again afterwards
            self.assertTrue(json.loads((base / "abc123" / "0.json").read_text())["last_used"] > 0)

    def test_a_project_without_an_identity_gets_no_copy(self):
        with self.assertRaises(ValueError):
            workspaces.project_dir("", Path("/tmp"))
        with self.assertRaises(ValueError):
            workspaces.project_dir("../x", Path("/tmp"))


class KeptCopyTests(unittest.TestCase):
    setUp = candidate_tests.CandidateTests.setUp

    def candidate_with(self, name, text):
        (self.owner / name).write_text(text)
        return candidate.create(self.owner, self.base, [name])

    def test_switching_the_copy_keeps_ignored_caches_and_removes_stray_files(self):
        repository = repository_identity(self.owner)
        base = self.root / "workspaces"
        first = self.candidate_with("app.txt", "one")
        with candidate.publish(self.owner, "origin", first) as ref, workspaces.lease(repository, base) as kept:
            with candidate.checkout_into(self.helper, "origin", ref, first, kept) as copy:
                self.assertEqual((copy / "app.txt").read_text(), "one")
                (copy / "build-cache").mkdir()
                (copy / "build-cache" / "lib.o").write_text("compiled")   # ignored by the copy's exclude below
                (copy / "stray.txt").write_text("left by the last check")
        git(kept, "config", "core.excludesFile", str(self.root / "excludes"))
        (self.root / "excludes").write_text("build-cache/\n")
        second = self.candidate_with("app.txt", "two")
        with candidate.publish(self.owner, "origin", second) as ref, workspaces.lease(repository, base) as kept_again:
            self.assertEqual(kept_again, kept)
            with candidate.checkout_into(self.helper, "origin", ref, second, kept_again) as copy:
                self.assertEqual((copy / "app.txt").read_text(), "two")
                self.assertTrue((copy / "build-cache" / "lib.o").exists())   # the warm cache survived
                self.assertFalse((copy / "stray.txt").exists())              # stray files didn't
        self.assertTrue(kept.is_dir())                                       # the copy stays for the next check

    def test_a_tampered_candidate_is_refused_in_a_kept_copy_too(self):
        good = self.candidate_with("app.txt", "one")
        wrong = candidate.Candidate(good.commit, "0" * 40)
        with candidate.publish(self.owner, "origin", good) as ref, \
             workspaces.lease(repository_identity(self.owner), self.root / "ws") as kept:
            with self.assertRaises(candidate.CandidateError):
                with candidate.checkout_into(self.helper, "origin", ref, wrong, kept):
                    pass


class PruneTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        for name, used in (("old", 1000.0), ("new", 2_000_000.0)):  # old: three weeks before "now"
            folder = self.base / "proj" / name
            folder.mkdir(parents=True)
            (self.base / "proj" / f"{name}.json").write_text(json.dumps({"last_used": used}))

    def tearDown(self):
        self.tmp.cleanup()

    def test_copies_unused_for_two_weeks_are_removed(self):
        now = 2_000_000.0 + 3600
        removed = workspaces.prune(self.base, base=self.base, now=now, free_gb=100)
        self.assertEqual([p.name for p in removed], ["old"])
        self.assertTrue((self.base / "proj" / "new").is_dir())

    def test_short_on_disk_removes_every_copy_not_in_use(self):
        import fcntl
        lock = open(self.base / "proj" / "new.lock", "a+")
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            removed = workspaces.prune(self.base, base=self.base, now=2_000_100.0, free_gb=5)
        finally:
            lock.close()
        self.assertEqual([p.name for p in removed], ["old"])  # "new" is leased: never removed under a running check
        self.assertEqual([s["in_use"] for s in workspaces.state("proj", self.base)], [False])


if __name__ == "__main__":
    unittest.main()
