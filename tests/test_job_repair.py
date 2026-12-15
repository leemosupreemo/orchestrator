"""What Orchestrator puts right by itself: only what it can prove needs no decision, once per standstill, never from a page view."""
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from orchestrator import controller_lease, job_repair, job_sync
from orchestrator.web import server as ui

HERE, NOW = controller_lease.machine_name(), 1_000_000.0
CIRCLE = {"tasks": [{"title": "A", "files": ["a"], "depends_on": ["T2"]}, {"title": "B", "files": ["b"], "depends_on": ["T1"]}]}


def cut_off(silent=600.0, now=NOW, **more):
    """A job whose run was killed: still "executing", its lease left behind."""
    return {"job_id": "j", "title": "Grass", "status": "executing", "worker_pid": 999999, "plan": {"tasks": [{"title": "A"}, {"title": "B"}]},
            "controller": {"run_id": "r", "machine": HERE, "pid": 999999, "owner_epoch": 0, "heartbeat_at": now - silent}, **more}


def circular(**more):
    return {"job_id": "j", "title": "Grass", "status": "human-needed", "plan": CIRCLE, "last_error": "The plan's task dependencies can't be scheduled.", **more}


def due(job, alive=False, **more):
    return job_repair.due(job, now=NOW, pid_alive=lambda pid: alive, **more)


class InterruptedTests(unittest.TestCase):
    def test_a_run_that_was_cut_off_is_picked_up(self):
        self.assertEqual(due(cut_off())["kind"], "interrupted")

    def test_nothing_is_restarted_without_proof_that_it_was_cut_off(self):
        lease = cut_off()["controller"]
        cases = {"stopped by the person": cut_off(paused_by_user={"at": NOW}),
                 "ended in an ordinary way (lease given up)": cut_off(controller=None),
                 "just now": cut_off(silent=10), "long ago": cut_off(silent=3 * 24 * 3600),
                 "on another computer": cut_off(controller={**lease, "machine": "Other"}), "moved": cut_off(moved_to="Other"),
                 "unreadable lease": cut_off(controller={**lease, "heartbeat_at": "?"}), "waiting for review": cut_off(status="review-needed")}
        for name, job in cases.items():
            with self.subTest(name):
                self.assertIsNone(due(job))
        self.assertIsNone(due(cut_off(), alive=True))
        self.assertIsNone(due(cut_off(), job_id="j_task_1"))

    def test_the_same_standstill_is_tried_once_and_progress_allows_another(self):
        job = cut_off(completed_task_indices=[])
        job_repair.record(job, due(job), now=NOW)
        self.assertIsNone(due(job))
        self.assertTrue(job_repair.already_restarted(job))
        self.assertIn("already started it again once", ui.job_state({**job, "worker_host": ui.socket.gethostname()})["reason"])
        job["completed_task_indices"] = [0]
        self.assertEqual(due(job)["kind"], "interrupted")


class UnschedulableTests(unittest.TestCase):
    def test_a_plan_that_cannot_run_in_any_order_is_corrected_once(self):
        job = circular()
        before = json.dumps(job)
        repair = due(job)
        self.assertEqual((repair["action"], repair["params"]["corrective"]), ("revise", True))  # corrective: the approved requirements stay
        self.assertIn("circle", repair["params"]["change"])
        self.assertEqual(json.dumps(job), before)  # deciding changes nothing
        job_repair.record(job, repair, now=NOW)
        self.assertIsNone(due(job))

    def test_it_is_left_alone_when_something_else_is_in_the_way_or_the_budget_is_spent(self):
        for more in ({"human_clarification_question": "Which?"}, {"blocker": {"kind": "tool"}}, {"architectural_findings": ["x"]},
                     {"correction_budget": {"total_attempts": 3}}, {"paused_by_user": {"at": 1}}, {"plan": {"tasks": [{"title": "A"}]}}):
            with self.subTest(more):
                self.assertIsNone(due(circular(**more)))

    def test_the_page_offers_the_fix_and_not_a_resume_that_stops_at_the_same_place(self):
        state = ui.job_state(circular())
        self.assertEqual((state["label"], state["next"]["action"]), ("Plan can't be scheduled", "revise"))
        self.assertEqual(state["next"]["params"], due(circular())["params"])


class LoopTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root, self.started, self.start = Path(tmp.name), [], None
        (self.root / ".orchestrator/jobs").mkdir(parents=True)
        self.running = set()

        def start(key, title, argv, *a, **k):
            if self.start:
                raise self.start
            self.started.append((key, argv))
            return SimpleNamespace()

        self.server = SimpleNamespace(sessions=SimpleNamespace(running_job_ids=lambda: self.running, start=start),
                                      _publishing_jobs=set(), child_env=lambda: {}, audit=mock.Mock())

    def put(self, job, name="j"):
        path = self.root / ".orchestrator/jobs" / f"{name}.json"
        path.write_text(json.dumps(job))
        return path

    def repair(self):
        return ui.UIServer.repair_jobs(self.server, self.root)

    def test_each_repair_starts_one_run_and_says_what_it_did(self):
        path = self.put(cut_off(now=time.time()))
        other = self.put(circular(job_id="k"), "k")
        self.assertEqual(self.repair(), ["j", "k"])
        self.assertEqual([key for key, _ in self.started], ["resume", "revise"])
        self.assertIn("--corrective", self.started[1][1])
        self.assertEqual(self.repair(), [])
        saved = json.loads(path.read_text())
        self.assertEqual([r["kind"] for r in saved["repairs"]], ["interrupted"])
        self.assertEqual({k: v for k, v in saved.items() if k != "repairs"}.keys(), cut_off().keys())  # nothing else is touched
        self.assertEqual(json.loads(other.read_text())["plan"], CIRCLE)
        self.assertEqual(self.server.audit.record.call_count, 2)

    def test_a_job_that_is_busy_or_not_allowed_here_is_left_alone(self):
        path = self.put(cut_off(now=time.time()))
        before = path.read_text()
        self.running = {"j"}
        self.assertEqual(self.repair(), [])
        self.running = set()
        with mock.patch("orchestrator.scripts.model_router.local_machine_permitted", return_value=False):
            self.assertEqual(self.repair(), [])
        self.assertEqual(path.read_text(), before)

    def test_a_run_that_cannot_start_is_not_tried_again_and_does_not_hold_up_others(self):
        self.put(cut_off(now=time.time()))
        self.start = OSError("no more processes")
        self.assertEqual(self.repair(), [])
        self.start = None
        self.put(circular(job_id="k"), "k")
        self.assertEqual(self.repair(), ["k"])

    def test_only_the_background_loop_repairs(self):
        source = Path(ui.__file__).read_text(encoding="utf-8")
        self.assertEqual(source.count(".repair_jobs("), 1)
        loop = source[source.index("    def start_notifier("):source.index("    def _plan_inputs(")]
        self.assertIn("self.repair_jobs(self.root)", loop)

    def test_the_other_computer_is_told(self):
        self.assertIn('"repairs"', Path(job_sync.__file__).read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
