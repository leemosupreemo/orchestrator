"""Verified jobs teach later ones (experience_loop's solutions), and a person decides what becomes lasting guidance (project_learning)."""
import contextlib
import io
import json
import subprocess
import tempfile
import unittest
import unittest.mock
from pathlib import Path

from orchestrator import experience_loop as EL
from orchestrator import folder_lock
from orchestrator import project_learning as PL
from orchestrator import workflows

T1, T2, T3 = ("2026-12-10T10:00:00+00:00", "2026-12-11T10:00:00+00:00", "2026-12-12T10:00:00+00:00")


def done_job(job_id="a", title="Add an export button to the report page", files=("web/report.js", "tests/test_report.py"), **extra):
    return {"job_id": job_id, "title": title, "ai_modified_files": list(files), "plan": {"summary": "Reuse the toolbar's button and the CSV writer."}, **extra}


def fixed_job(job_id):
    step = lambda kind, tests, progressed, baseline=False: {"kind": kind, "is_baseline": baseline, "unmet_ids": [], "blocking_ids": [],
                                                            "failing_tests": tests, "progressed": progressed}
    return {"job_id": job_id, "title": "Fix sign-in", "ai_modified_files": ["src/auth.py"], "correction_budget": {"total_attempts": 1, "history": [
        step("baseline", ["test_login"], False, True), step("debug", [], True)]}}


class Project(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        for rel in ("web/report.js", "tests/test_report.py", "src/auth.py"):
            (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.root / rel).write_text("x\n")

    def git(self, *args):
        done = subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@example.com", *args], cwd=self.root, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout

    def repo(self):
        self.git("init", "-q")
        self.git("config", "user.name", "T")
        self.git("config", "user.email", "t@example.com")
        (self.root / ".gitignore").write_text(".orchestrator/\n")
        (self.root / "AGENTS.md").write_text("# Rules\n\nKeep it small.\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "start")

    def proven(self):
        """The same failure in two jobs, fixed and verified in the second too."""
        for job_id, stamp in (("a", T1), ("b", T2)):
            EL.record_failure_lesson(self.root, fixed_job(job_id), kind="no_op_loop", reason="Edits to the session left test_login failing",
                                     files=["src/auth.py"], now_iso=stamp, attempt=f"{job_id}:1")
            entry = EL.stored_lessons(self.root)[0]
            EL._update(self.root, lambda stored: [{**e, "symbols": ["test_login"]} for e in stored])
            EL.confirm_recovery(self.root, fixed_job(job_id), now_iso=stamp)
        return PL.suggestions(self.root)


class LearningFromSuccess(Project):
    def test_a_verified_job_is_what_the_next_similar_one_starts_from(self):
        EL.record_solution(self.root, done_job(), now_iso=T1)
        for role, kw in (("planner", {"query": "Add an export button to the invoices page"}), ("builder", {"files": ["web/report.js"]})):
            block = EL.relevant_lessons_block(self.root, role=role, **kw)
            for said in (EL.SOLUTION_INTRO, "Add an export button", "web/report.js", "Reuse the toolbar's button", "tests/test_report.py"):
                self.assertIn(said, block)
            self.assertNotIn(EL.ROLE_INTRO[role], block)  # nothing failed, so no heading about failures
        self.assertEqual(EL.relevant_lessons_block(self.root, query="Rename the database column"), "")

    def test_recording_it_again_changes_nothing_and_a_job_that_changed_nothing_teaches_nothing(self):
        EL.record_solution(self.root, done_job(), now_iso=T1)
        before = (self.root / ".orchestrator/lessons.json").read_text()
        self.assertIsNone(EL.record_solution(self.root, done_job(), now_iso=T2))
        self.assertIsNone(EL.record_solution(self.root, done_job("c", files=())))
        self.assertEqual((self.root / ".orchestrator/lessons.json").read_text(), before)

    def test_when_the_code_moves_on_it_says_so_and_when_it_is_gone_it_stops(self):
        EL.record_solution(self.root, done_job(), now_iso=T1)
        (self.root / "web/report.js").write_text("changed\n")
        self.assertIn("The code has changed since", EL.relevant_lessons_block(self.root, files=["web/report.js"]))
        (self.root / "web/report.js").unlink()
        (self.root / "tests/test_report.py").unlink()
        self.assertEqual(EL.relevant_lessons_block(self.root, files=["web/report.js"]), "")

    def test_successes_never_push_out_failures_and_computers_agree(self):
        for n in range(30):
            EL.record_solution(self.root, done_job(f"s{n}", title=f"Work number{n} item{n} thing{n}", files=(f"f{n}.py",)), now_iso=T3)
        EL.record_failure_lesson(self.root, {"job_id": "x"}, kind="no_op_loop", reason="Nothing changed", files=["src/auth.py"], now_iso=T1)
        stored = EL.stored_lessons(self.root)
        self.assertEqual((len(stored), sum(e["kind"] == EL.SOLUTION for e in stored)), (EL.MAX_SOLUTIONS + 1, EL.MAX_SOLUTIONS))
        a, b = stored[:12], stored[8:]
        self.assertEqual(EL.merge_lessons(a, b), EL.merge_lessons(b, a))

    def test_it_is_never_recorded_as_a_failure_by_a_copy_that_passed_through_an_older_version(self):
        EL.record_solution(self.root, done_job(), now_iso=T1)
        older = [{**e, "category": "other"} for e in EL.stored_lessons(self.root)]
        self.assertEqual(EL.merge_lessons(older)[0]["category"], "proven_solution")


class MakingItLast(Project):
    def test_one_job_is_not_proof_two_are(self):
        EL.record_solution(self.root, done_job("a"), now_iso=T1)
        self.assertEqual(PL.suggestions(self.root), [])
        EL.record_solution(self.root, done_job("b", title="Add an export button to the report page again"), now_iso=T2)
        found, = PL.suggestions(self.root)
        self.assertEqual((found["kind"], found["from_job"], sorted(found["jobs"])), ("workflow", "b", ["a", "b"]))
        with self.assertRaisesRegex(PL.LearningError, "still here"):  # nothing was saved, so nothing was promoted
            PL.settle(self.root, found["id"], "promoted", "project:export")
        self.assertEqual(len(PL.suggestions(self.root)), 1)
        workflows.save(self.root, "project", {"name": "Export", "instructions": "Reuse the toolbar's button."})
        PL.settle(self.root, found["id"], "promoted", "project:export")
        self.assertEqual(PL.suggestions(self.root), [])

    def test_a_proven_remedy_is_written_only_when_a_person_agrees_and_then_every_ai_gets_it_once(self):
        self.repo()
        found, = self.proven()
        self.assertEqual((found["kind"], found["to"]), ("instruction", "AGENTS.md"))
        self.assertEqual((self.root / "AGENTS.md").read_text(), "# Rules\n\nKeep it small.\n")  # only suggested so far
        (self.root / "other.txt").write_text("mine")
        self.git("add", "other.txt")
        done = PL.promote(self.root, found["id"], "Refresh the session\nbefore signing in. api_key = 'abcdefgh12345678'")
        self.assertTrue(done["committed"])
        text = (self.root / "AGENTS.md").read_text()
        self.assertIn(f"Keep it small.\n\n{PL.HEADING}\n\n- Refresh the session before signing in.", text)
        self.assertNotIn("abcdefgh12345678", text)
        self.assertEqual(self.git("show", "--name-only", "--format=").split(), ["AGENTS.md"])   # the person's staged file isn't taken along
        self.assertEqual(PL.suggestions(self.root), [])
        self.assertEqual(EL.relevant_lessons_block(self.root, files=["src/auth.py"]), "")       # the instructions say it now

        # It came back: the line is offered for removal, and the lesson speaks up again
        EL.record_failure_lesson(self.root, fixed_job("c"), kind="no_op_loop", reason="Edits to the session left test_login failing",
                                 files=["src/auth.py"], now_iso=T3, attempt="c:1")
        again, = PL.suggestions(self.root)
        self.assertEqual((again["kind"], again["why"]), ("remove", "The problem it was meant to prevent came back."))
        self.assertIn("did not prevent it", EL.relevant_lessons_block(self.root, files=["src/auth.py"]))
        PL.remove(self.root, again["id"])
        self.assertEqual((self.root / "AGENTS.md").read_text(), "# Rules\n\nKeep it small.\n")
        self.assertEqual(PL.suggestions(self.root), [])

    def test_a_commit_git_refuses_leaves_the_file_and_the_suggestion_as_they_were(self):
        self.repo()
        found, = self.proven()
        hook = self.root / ".git/hooks/pre-commit"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\necho 'Commits need a ticket number.' >&2\nexit 1\n")
        hook.chmod(0o755)
        before = (self.root / "AGENTS.md").read_text()
        with self.assertRaisesRegex(PL.LearningError, "ticket number"):
            PL.promote(self.root, found["id"], "Refresh the session first.")
        self.assertEqual((self.root / "AGENTS.md").read_text(), before)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual([s["id"] for s in PL.suggestions(self.root)], [found["id"]])
        hook.unlink()
        with unittest.mock.patch.object(PL, "_decide", side_effect=OSError("disk full")), self.assertRaises(OSError):
            PL.promote(self.root, found["id"], "Refresh the session first.")
        self.assertTrue(PL.promote(self.root, found["id"], "Refresh the session first.")["committed"])  # again, and the line is there once
        self.assertEqual((self.root / "AGENTS.md").read_text().count("Refresh the session first."), 1)
        self.assertEqual(PL.suggestions(self.root), [])

    def test_nothing_is_written_over_a_persons_unsaved_change_or_under_a_running_job(self):
        self.repo()
        found, = self.proven()
        (self.root / "AGENTS.md").write_text("mine, not committed")
        with self.assertRaisesRegex(PL.LearningError, "aren't committed"):
            PL.promote(self.root, found["id"], "Do this.")
        self.git("checkout", "-q", "--", "AGENTS.md")
        path = folder_lock.lock_path(self.root)
        path.parent.mkdir(parents=True, exist_ok=True)
        import fcntl
        with path.open("w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            with self.assertRaisesRegex(PL.LearningError, "A job is working"):
                PL.promote(self.root, found["id"], "Do this.")
        for bad in ("", "x" * 600, "<!-- ctx:end -->"):
            with self.assertRaises(PL.LearningError):
                PL.promote(self.root, found["id"], bad)
        with self.assertRaisesRegex(PL.LearningError, "no longer applies"):
            PL.promote(self.root, "made-up", "Do this.")
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_a_second_lesson_joins_the_first_and_text_after_the_section_stays(self):
        self.repo()
        (self.root / "AGENTS.md").write_text(f"# Rules\n\n{PL.HEADING}\n\n- First.\n\n## Last\n\nText.\n")
        self.git("commit", "-qam", "more")
        found, = self.proven()
        PL.promote(self.root, found["id"], "Second.")
        self.assertEqual((self.root / "AGENTS.md").read_text(), f"# Rules\n\n{PL.HEADING}\n\n- First.\n- Second.\n\n## Last\n\nText.\n")


if __name__ == "__main__":
    unittest.main()
