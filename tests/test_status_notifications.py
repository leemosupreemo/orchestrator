"""Persistent execution, slice 3: status and notifications say what was actually reached. A part built isn't its job
done, a job's own Part 1 built isn't the job done, and only a passed final check is "Outcome verified"
(docs/superpowers/specs/2026-12-01-persistent-execution-design.md)."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from orchestrator import job_parts, notifier
from orchestrator.web import server
from tests.test_parts_integrity import family

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "orchestrator" / "scripts"))
import final_check  # noqa: E402


class MilestoneTests(unittest.TestCase):
    def test_a_part_built_says_which_part_and_how_far_the_job_is(self):
        jobs = family(p3={"status": "review-needed"})
        got = job_parts.milestone(jobs["p3"], jobs.get)
        self.assertEqual((got["kind"], got["title"]), ("part_built", "Part 3 built"))
        self.assertIn("Multiplayer:", got["body"])
        self.assertIn("isn't done until all its parts are", got["body"])

    def test_a_jobs_own_part_1_and_a_plain_job(self):
        jobs = family()
        self.assertEqual(job_parts.milestone(jobs["mp"], jobs.get)["title"], "Part 1 built")
        self.assertEqual(job_parts.milestone({"job_id": "solo", "title": "Dark mode"}, {}.get),
                         {"kind": "ready_for_review", "title": "Ready for review", "body": "Dark mode is built and its tests pass: review it."})

    def test_a_final_check_is_verified_or_says_what_failed(self):
        job = {"title": "Multiplayer"}
        self.assertEqual(job_parts.verified_notice(job, {"result": "passed"})["title"], "Outcome verified")
        failed = job_parts.verified_notice(job, {"result": "failed", "build_ok": True, "test_ok": True,
                                                 "review": {"failures": ["the review marked 1 of 2 criteria Met"]}})
        self.assertEqual(failed["title"], "Final check failed")
        self.assertIn("1 of 2 criteria Met", failed["body"])
        self.assertIsNone(job_parts.verified_notice(job, {"result": "waiting"}))


class TrackerTests(unittest.TestCase):
    def runs(self, **end):
        return [{"id": "r1", "running": True, "title": "Build", "job": "p3"}], [{"id": "r1", "running": False, "title": "Build", "job": "p3", **end}]

    def test_a_finished_run_is_described_by_what_it_reached(self):
        t = notifier.Tracker()
        before, after = self.runs(exit_code=0)
        t.update([], before)
        events = t.update([], after, describe=lambda run: {"kind": "part_built", "title": "Part 3 built", "body": "Invite is ready."})
        self.assertEqual([(e["kind"], e["title"], e["path"]) for e in events], [("part_built", "Part 3 built", "#/jobs/p3")])

    def test_without_anything_to_say_or_when_describing_fails_it_is_finished(self):
        for describe in (lambda run: None, MagicMock(side_effect=RuntimeError("boom")), None):
            t = notifier.Tracker()
            before, after = self.runs(exit_code=0)
            t.update([], before)
            self.assertEqual([e["title"] for e in t.update([], after, describe=describe)], ["Finished"])

    def test_a_failed_run_isnt_described_the_inbox_carries_it(self):
        t = notifier.Tracker()
        before, after = self.runs(exit_code=1)
        t.update([], before)
        describe = MagicMock(return_value={"title": "x", "body": "y"})
        self.assertEqual(t.update([], after, describe=describe), [])
        describe.assert_not_called()


class ServerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        server.jobs_dir(self.root).mkdir(parents=True)
        for jid, job in family(p3={"status": "review-needed"}).items():
            (server.jobs_dir(self.root) / f"{jid}.json").write_text(json.dumps(job))

    def test_the_push_says_part_built_or_outcome_verified(self):
        self.assertEqual(server.run_outcome_notice(self.root, {"job": "p3", "action": "execute"})["title"], "Part 3 built")
        path = server.jobs_dir(self.root) / "mp.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), "outcome_verification": {"result": "passed"}}))
        self.assertEqual(server.run_outcome_notice(self.root, {"job": "mp", "action": "final_check"})["title"], "Outcome verified")
        self.assertIsNone(server.run_outcome_notice(self.root, {"job": "p2", "action": "execute"}))   # completed: nothing new to say
        self.assertIsNone(server.run_outcome_notice(self.root, {"job": "../x"}))

    def test_a_part_in_review_says_its_job_isnt_done_and_a_verified_outcome_says_so(self):
        from orchestrator import job_lineage
        jobs = family(p3={"status": "review-needed"})
        find = job_lineage.finder(server.runtime_dir(self.root))
        summary = server.with_parts({"id": "p3", "state": {"group": "needs_you", "label": "Ready for review", "reason": "Changes are ready."}},
                                    jobs["p3"], self.root, find)
        self.assertIn("This is one part of “Multiplayer”", summary["state"]["reason"])
        from unittest.mock import patch
        complete = {"headline": "Complete", "done": 4, "required": 4, "complete": True, "blocked": False,
                    "parts_complete": True, "gaps": 0, "verification": {"state": "passed"}}
        with patch.object(job_parts, "outcome", return_value=complete):
            summary = server.with_parts({"id": "mp", "state": {"group": "done", "label": "Completed", "reason": ""}}, jobs["mp"], self.root, find)
        self.assertEqual(summary["state"]["label"], "Outcome verified")
        with patch.object(job_parts, "outcome", return_value={**complete, "complete": False, "parts_complete": False, "headline": "In progress · 3 of 4 parts complete"}):
            summary = server.with_parts({"id": "mp", "state": {"group": "done", "label": "Completed", "reason": ""}}, jobs["mp"], self.root, find)
        self.assertEqual(summary["state"]["label"], "In progress · 3 of 4 parts complete")


class SourceTests(unittest.TestCase):
    def test_the_worker_and_final_check_notify_by_milestone(self):
        worker = (ROOT / "orchestrator" / "scripts" / "worker_run.py").read_text()
        self.assertIn("reached = job_parts.milestone(job, job_lineage.finder(PROJECT_CONFIG.runtime_dir))", worker)
        self.assertNotIn('"Job Complete: SUCCESS"', worker)
        calls = []
        final_check.notify({"job_id": "mp", "title": "Multiplayer"}, {"result": "passed"}, run=lambda argv, **k: calls.append(argv))
        self.assertEqual(calls[0][2:4], ["Outcome verified", "Multiplayer: every part is complete and the combined result passed its final check."])
        final_check.notify({"job_id": "mp"}, {"result": "waiting"}, run=lambda argv, **k: calls.append(argv))
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
