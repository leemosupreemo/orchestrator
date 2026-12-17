"""Where each task stands (done, running, queued, ready, waiting on a task or on something outside the job) and how the job page
says it: overall progress first, a wave's queued tasks told apart from running ones, a blocked task shown as waiting, never dropped."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from orchestrator import job_runs, living_spec, task_states
from orchestrator.web import server as ui
from tests.test_web_ui import ServerTestCase, UI_HEADERS

STATIC = Path(__file__).resolve().parents[1] / "orchestrator" / "web" / "static"
APP = (STATIC / "app.js").read_text(encoding="utf-8")
TID = [f"{n:032x}" for n in range(1, 8)]


def task(n, title, files=None, **extra):
    return {"title": title, "description": title, "likely_files": files if files is not None else [f"f{n}.txt"], "run_history_id": TID[n - 1], **extra}


def job(tasks, done=(), **extra):
    return {"job_id": "j", "status": "executing", "plan": {"tasks": tasks}, "completed_task_indices": list(done),
            "spec": {"functional_requirements": [{"id": "R-1", "text": "a"}, {"id": "R-2", "text": "b"}, {"id": "R-3", "text": "c"}]}, **extra}


def run(rid, status="running", attempts=None, run_type="controller", **extra):
    return {"id": rid, "status": status, "run_type": run_type, "side": False, "machine": extra.pop("machine", ""),
            "task_attempts": {"j": attempts or {}}, **extra}


class StateTests(unittest.TestCase):
    def states(self, j, runs=(), prereqs=None):
        out = task_states.compute(j, list(runs), prereqs)
        return [t["state"] for t in out["tasks"]], out

    def test_finished_running_queued_ready_and_waiting_tasks(self):
        tasks = [task(1, "Done"), task(2, "Running"), task(3, "Queued"), task(4, "Later", ["f4.txt"], depends_on=["Running"]), task(5, "Free", ["f5.txt"])]
        runs = [run("ctl"), run("w2", attempts={TID[1]: {"status": "running"}}, run_type="task"),
                run("w3", status="queued", attempts={TID[2]: {"status": "queued"}}, run_type="task")]
        states, out = self.states(job(tasks, done=[0]), runs)
        self.assertEqual(states, ["complete", "running", "queued", "waiting_task", "ready"])
        self.assertEqual(out["tasks"][3]["waiting_on"], ["Task 2"])
        self.assertEqual({k: out["summary"][k] for k in ("total", "done", "running", "queued", "ready", "waiting")},
                         {"total": 5, "done": 1, "running": 1, "queued": 1, "ready": 1, "waiting": 1})

    def test_a_task_waits_on_one_listed_after_it(self):
        states, out = self.states(job([task(1, "Use it", depends_on=["Build it"]), task(2, "Build it")]))
        self.assertEqual(states, ["waiting_task", "ready"])
        self.assertEqual(out["tasks"][0]["waiting_on"], ["Task 2"])

    def test_a_task_waiting_on_an_outside_prerequisite_is_shown_waiting_and_not_dropped(self):
        tasks = [task(1, "Validate gate", covers=["R-1"]), task(2, "Restore assets", covers=["R-2"]), task(3, "Confirm zone", covers=["R-2", "R-3"])]
        prereq = [{"id": "F-1", "summary": "Source assets must be supplied", "requirement_ids": ["R-2"]}]
        states, out = self.states(job(tasks), prereqs=prereq)
        self.assertEqual(states, ["ready", "waiting_prerequisite", "waiting_prerequisite"])
        self.assertEqual(out["tasks"][1]["waiting_on"], ["Source assets must be supplied"])
        self.assertEqual(out["summary"]["waiting_on_prerequisite"], 2)
        self.assertEqual(out["summary"]["total"], 3)  # every task is still there: the job isn't finished by dropping the blocked ones

    def test_a_finished_task_is_not_held_by_a_prerequisite(self):
        tasks = [task(1, "Restore assets", covers=["R-2"])]
        states, _ = self.states(job(tasks, done=[0]), prereqs=[{"id": "F", "summary": "x", "requirement_ids": ["R-2"]}])
        self.assertEqual(states, ["complete"])

    def test_controller_progress_identifies_the_single_task_being_worked_on(self):
        pair = job([task(1, "A"), task(2, "B", depends_on=["A"])])
        progress = {"step_kind": "task", "step": 1}
        self.assertEqual(self.states(pair, [{**run("ctl"), "progress": progress}])[0], ["running", "waiting_task"])
        self.assertEqual(self.states(pair, [run("ctl")])[0], ["ready", "waiting_task"])
        self.assertEqual(self.states(pair)[0], ["ready", "waiting_task"])  # nothing running: nothing is claimed to be
        for status in ("planning", "verifying", "review-needed", "human-needed", "debugging"):
            self.assertEqual(self.states({**pair, "status": status}, [{**run("ctl"), "progress": progress}])[0], ["ready", "waiting_task"], status)  # not building: no task is

    def test_the_computers_working_on_the_job_are_named(self):
        _, out = self.states(job([task(1, "A", ["a"]), task(2, "B", ["b"])]),
                             [run("ctl", machine="Pro"), run("w", attempts={TID[1]: {"status": "running"}}, run_type="task", machine="Air")])
        self.assertEqual(out["summary"]["machines"], ["Air", "Pro"])

    def test_parallel_attempts_keep_their_own_activity(self):
        tasks = [task(i, f"Task {i}") for i in range(1, 5)]
        runs = [
            run("ctl", attempts={TID[1]: {"status": "running"}},
                progress={"step_kind": "task", "step": 1, "step_through": 4}),
            run("t1", run_type="task", attempts={TID[0]: {"status": "running"}}),
            run("t2", run_type="task", status="waiting", attempts={TID[1]: {"status": "running"}}),
            run("t3", run_type="task", attempts={TID[2]: {"status": "running"}}),
            run("t4", run_type="task", status="queued", attempts={TID[3]: {"status": "queued"}}),
        ]
        self.assertEqual(self.states(job(tasks), runs)[0], ["running", "waiting", "running", "queued"])

    def test_a_task_that_states_a_requirement_the_job_does_not_have_is_a_problem_but_a_mention_is_not(self):
        tasks = [task(1, "Real", covers=["R-1"]), task(2, "Ghost", covers=["R-9"]), task(3, "Mentions AC-4 and R-8 in passing")]
        _, out = self.states(job(tasks))
        self.assertEqual(out["problems"], ["Task 2 names R-9, which is not a requirement of this job."])

    def test_requirements_come_from_one_helper_for_both_the_plan_and_the_task(self):
        t = task(1, "Does R-2", covers=["R-1"])
        self.assertEqual(living_spec.task_requirement_ids(t), {"R-1", "R-2"})
        self.assertEqual(living_spec.task_requirement_ids(t, stated_only=True), {"R-1"})
        self.assertEqual(living_spec.task_assigned_ids({"tasks": [t, task(2, "x", covers=["R-3"])]}), {"R-1", "R-2", "R-3"})


class QueuedRunTests(unittest.TestCase):
    def test_a_queued_task_run_is_queued_not_running_and_counts_apart(self):
        rt = Path(tempfile.mkdtemp())
        live = [{"id": "ctl", "job": "j", "action": "execute", "running": True, "pid": None, "started": 1.0},
                {"id": "1-wave-t1", "job": "j", "action": "execute", "running": True, "pid": None, "started": 2.0, "run_type": "task", "queued": True},
                {"id": "2-wave-t2", "job": "j", "action": "execute", "running": True, "pid": None, "started": 3.0, "run_type": "task"}]
        runs = job_runs.for_job(rt, "j", live, now=10.0)
        self.assertEqual({r["id"]: r["status"] for r in runs}, {"ctl": "running", "1-wave-t1": "queued", "2-wave-t2": "running"})
        rel = job_runs.relationship(runs, {})
        self.assertEqual((rel["tasks_active"], rel["tasks_queued"], rel["active"]["id"]), (1, 1, "ctl"))

    def test_the_queued_mark_is_saved_with_a_running_run_and_gone_once_it_starts(self):
        import os
        rt = Path(tempfile.mkdtemp())
        base = {"id": "1-wave-t1", "job": "j", "action": "execute", "running": True, "pid": os.getpid()}
        job_runs.record(rt, {**base, "queued": True})
        self.assertEqual(job_runs.for_job(rt, "j", [])[0]["status"], "queued")
        job_runs.record(rt, base)
        self.assertEqual(job_runs.for_job(rt, "j", [])[0]["status"], "running")


class ServerAndPageTests(ServerTestCase):
    def test_the_job_detail_says_where_each_task_stands(self):
        tasks = [task(1, "Done"), task(2, "Next", ["f2.txt"], depends_on=["Done"]), task(3, "Later", ["f3.txt"], depends_on=["Next"])]
        directory = ui.jobs_dir(self.root)
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "j.json").write_text(json.dumps({**job(tasks, done=[0]), "title": "J", "type": "feature-plan"}))
        data = self.request("GET", "/api/jobs/j", headers=UI_HEADERS)[1]
        self.assertEqual([t["state"] for t in data["task_states"]["tasks"]], ["complete", "ready", "waiting_task"])
        self.assertEqual(data["task_states"]["summary"]["done"], 1)

    def test_the_page_leads_with_overall_progress_and_shows_each_tasks_state(self):
        self.assertIn("of ${tasks.length} complete</p>", APP)
        self.assertIn("data-task-progress", APP)
        self.assertIn("const taskStates = data.task_states", APP)
        for text in ("activityView.taskActivity(ts", "Waiting for ${waitingOn.join", "task-requirements"):
            self.assertIn(text, APP)
        self.assertIn('queued: ["Queued", "neutral"]', APP)

    def test_the_jobs_own_state_is_read_from_its_controller_and_not_a_task_run(self):
        self.assertEqual(APP.count('r.run_type !== "task"'), 4)


if __name__ == "__main__":
    unittest.main()
