"""A run's page is a record of one attempt. Picking a job back up from it is checked against the job's own state:
once the job is complete, or has had a newer run, an older run's page can't start more work on it."""
import sys
import time
import unittest
from unittest.mock import patch

from orchestrator import job_runs
from orchestrator.web import server as ui
from tests import test_web_ui as base

JOB = "20260922-bug-1"


def runs(*ids, side=()):
    """`for_job`'s shape: newest first."""
    return [{"id": i, "side": i in side} for i in ids]


class StaleRecoveryRuleTests(unittest.TestCase):
    def test_the_jobs_latest_run_may_be_recovered_from(self):
        self.assertEqual(job_runs.stale_recovery({"status": "human-needed"}, runs("r3", "r2", "r1"), "r3"), "")

    def test_an_older_run_may_not(self):
        self.assertIn("out of date", job_runs.stale_recovery({"status": "human-needed"}, runs("r3", "r2", "r1"), "r2"))

    def test_an_errand_beside_the_job_does_not_make_the_work_run_stale(self):
        self.assertEqual(job_runs.stale_recovery({"status": "human-needed"}, runs("preview", "r2", "r1", side=("preview",)), "r2"), "")

    def test_a_finished_job_has_nothing_to_recover(self):
        for status in ("completed", "archived"):
            self.assertIn("already complete", job_runs.stale_recovery({"status": status}, runs("r1"), "r1"))
        self.assertIn("already complete", job_runs.stale_recovery({"status": "review-needed", "archived": True}, runs("r1"), "r1"))

    def test_a_run_that_is_not_on_record_cannot_be_judged_so_it_is_not_refused_for_that(self):
        self.assertEqual(job_runs.stale_recovery({"status": "human-needed"}, runs("r2", "r1"), "unknown"), "")


class RecoveryFromARunPageTests(base.ServerTestCase):
    def start(self, run_id=None, action="debug"):
        params = {"job": JOB, **({"recovery_of": run_id} if run_id else {})}
        return self.request("POST", "/api/runs", body={"action": action, "params": params}, headers=base.UI_HEADERS)

    def finish(self, sid):
        session = self.server.sessions.get(sid)
        deadline = time.time() + 10
        while session.running and time.time() < deadline:
            time.sleep(0.05)
        time.sleep(0.2)  # the run is recorded as it ends
        return session

    def setUp(self):
        super().setUp()
        quick = ui.Action("Run fix", lambda p, r: [sys.executable, "-c", "pass"], fields=["job"])
        patcher = patch.dict(ui.ACTIONS, {"debug": quick})  # a real job action: an unknown one counts as an errand beside the job
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_recovery_from_the_jobs_latest_run_starts_and_records_which_run_it_continues(self):
        _, first = self.start()
        self.finish(first["run"]["id"])
        res, second = self.start(first["run"]["id"])
        self.assertEqual(res.status, 201, second)
        self.assertEqual(second["run"]["recovery_of_run_id"], first["run"]["id"])
        session = self.finish(second["run"]["id"])
        self.assertNotIn("recovery_of", session.action_params or {}, "bookkeeping is not replayed as a parameter of the action")
        _, detail = self.request("GET", f"/api/jobs/{JOB}")
        recorded = next(r for r in detail["job_runs"] if r["id"] == second["run"]["id"])
        self.assertEqual(recorded["recovery_of_run_id"], first["run"]["id"], "kept with the run after a restart")

    def test_a_recovery_from_an_older_runs_page_is_refused_and_starts_nothing(self):
        _, first = self.start()
        self.finish(first["run"]["id"])
        _, second = self.start()
        self.finish(second["run"]["id"])
        res, refused = self.request("POST", "/api/runs", body={"action": "debug", "params": {"job": JOB, "recovery_of": first["run"]["id"]}},
                                    headers=base.UI_HEADERS)
        self.assertEqual(res.status, 409, refused)
        self.assertIn("out of date", refused["error"])
        self.assertEqual(len([r for r in self.request("GET", f"/api/jobs/{JOB}")[1]["job_runs"]]), 2)

    def test_a_recovery_for_a_job_that_has_since_completed_is_refused(self):
        _, first = self.start()
        self.finish(first["run"]["id"])
        path = ui.resolve_job_path(self.root, JOB)
        ui.update_job_file(path, lambda cur: {**cur, "status": "completed"})
        res, refused = self.start(first["run"]["id"])
        self.assertEqual(res.status, 409, refused)
        self.assertIn("already complete", refused["error"])

    def test_an_ordinary_start_without_recovery_is_unchanged(self):
        res, data = self.start()
        self.assertEqual(res.status, 201, data)
        self.assertNotIn("recovery_of_run_id", data["run"])


if __name__ == "__main__":
    unittest.main()
