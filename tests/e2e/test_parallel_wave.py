"""Tasks that run at once, end to end, offline.

The real planner, scheduler, worker, per-task checkouts and git run against a throwaway project; only the model is scripted
(`parallel_tasks` in fake_opencode.py: three independent tasks, each build taking a few seconds and logging when it started and
ended). These are the scenarios the review asked for: really overlapping, a task that stops, results that conflict, a second
Continue while one is running, and picking up again without doing finished work twice.
"""
from __future__ import annotations

import json
import os
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tests.e2e.harness import DummyProject  # noqa: E402
from tests.e2e.test_pipeline_offline import FREE, action, plan_job  # noqa: E402


class ParallelProject(DummyProject):
    """A project whose free model gets three AI slots (instead of its usual one), so tasks really build at the same time: the slot
    count is a constant of orchestrator/ai_slots.py, so a `sitecustomize` on the subprocesses' path changes it for this test only."""

    def env(self) -> dict[str, str]:
        hook = self.base / "slots-hook"
        hook.mkdir(exist_ok=True)
        (hook / "sitecustomize.py").write_text("import os\nif os.environ.get('E2E_FREE_SLOTS'):\n    from orchestrator import ai_slots\n"
                                              "    ai_slots.FREE_SLOTS = int(os.environ['E2E_FREE_SLOTS'])\n")
        env = super().env()
        env["PYTHONPATH"] = f"{hook}{os.pathsep}{env['PYTHONPATH']}"
        env["E2E_FREE_SLOTS"] = "3"
        return env


def events(project: DummyProject) -> list[dict]:
    log = project.llm_state.parent / "parallel-log.jsonl"
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def window(project: DummyProject, letter: str, run: int = 0) -> tuple[float, float]:
    """When the run-th build of this task started and ended."""
    mine = [e for e in events(project) if e["task"] == letter]
    starts = [e["at"] for e in mine if e["event"] == "start"]
    ends = [e["at"] for e in mine if e["event"] in ("end", "stopped")]
    return starts[run], ends[run]


def tail(*runs) -> str:
    return "\n".join(re.sub(chr(27) + r"\[[0-9;?]*[a-zA-Z]", "", r.stdout)[-3500:] + r.stderr[-800:] for r in runs)


def start_project(behaviour: str) -> ParallelProject:
    project = ParallelProject([FREE]).create(code_host="git").fake_models(behaviour)
    (project.root / "docs").mkdir(exist_ok=True)
    for letter in "abc":  # the three notes exist already: each task adds its line to its own
        (project.root / "docs" / f"notes-{letter}.md").write_text(f"# Notes {letter.upper()}\n")
    project.git("add", "-A")
    project.git("commit", "-q", "-m", "Add the notes")
    return project


def resume(project: DummyProject, job: str | None = None):
    """What Continue does on the job page: the worker again, in resume mode."""
    return project.orchestrator("script", "worker_run.py", job or str(project.jobs()[-1]), "--resume")


def builds(project: DummyProject, letter: str) -> int:
    return sum(1 for e in events(project) if e["task"] == letter and e["event"] == "start")


def task_records(project: DummyProject) -> list[dict]:
    folder = project.root / ".orchestrator" / "logs" / "ui"
    records = [json.loads(p.read_text()) for p in sorted(folder.glob("*-wave-t*.json"))] if folder.exists() else []
    return [r for r in records if r.get("run_type") == "task"]


class ThreeIndependentTasksTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.project = p = start_project("parallel_tasks")
        cls.plan_run = plan_job(p)
        cls.build_run = action(p, "approve")
        cls.job = p.job()

    @classmethod
    def tearDownClass(cls):
        cls.project.cleanup()

    def explain(self):
        return tail(self.plan_run, self.build_run) + f"\n{self.job.get('status')} {self.job.get('last_error')}"

    def test_the_three_tasks_really_build_at_the_same_time(self):
        windows = [window(self.project, letter) for letter in "abc"]
        self.assertLess(max(start for start, _ in windows), min(end for _, end in windows), windows)

    def test_each_builds_in_a_checkout_of_its_own_and_none_in_the_project_folder(self):
        cwds = {e["task"]: e["cwd"] for e in events(self.project) if e["event"] == "start"}
        self.assertEqual(len(set(cwds.values())), 3, cwds)
        self.assertTrue(all(not Path(c).resolve().is_relative_to(self.project.root.resolve()) for c in cwds.values()), cwds)

    def test_every_task_is_finished_once_with_a_commit_of_its_own(self):
        self.assertEqual(self.job["status"], "review-needed", self.explain())
        self.assertEqual(self.job["completed_task_indices"], [0, 1, 2])
        self.assertEqual(sorted(self.job["task_commits"]), ["0", "1", "2"])
        self.assertEqual([builds(self.project, n) for n in "abc"], [1, 1, 1])
        subjects = self.project.git("log", "--format=%s", f"main..{self.job['branch']}").splitlines()
        for number, letter in ((1, "A"), (2, "B"), (3, "C")):
            self.assertTrue(any(f"task {number}/3: Write note {letter}" in s for s in subjects), subjects)

    def test_each_result_reached_the_jobs_branch_and_the_project_folder_is_untouched(self):
        branch = self.job["branch"]
        for letter in "abc":
            text = self.project.git("show", f"{branch}:docs/notes-{letter}.md")
            self.assertIn(f"Note {letter.upper()} written.", text)
            self.assertEqual(text.count("written."), 1)  # applied once, not twice
        self.assertEqual(self.project.git("status", "--porcelain").strip(), "")

    def test_the_tasks_are_recorded_as_task_runs_under_the_one_controlling_run(self):
        records = task_records(self.project)
        self.assertEqual(len(records), 3, self.explain())
        self.assertEqual({(r["exit_code"], r.get("ended") is not None) for r in records}, {(0, True)}, records)  # each ended, none left running
        parents = {r.get("parent_run_id") for r in records}
        self.assertEqual(len(parents), 1)
        self.assertTrue(all(len(r.get("task_ids") or []) == 1 for r in records), records)

    def test_the_run_leaves_no_controller_behind(self):
        self.assertNotIn("controller", self.job)


class OneTaskStopsTests(unittest.TestCase):
    """B stops for lack of an answer. The others' work stays, and picking the job up again builds only B."""

    @classmethod
    def setUpClass(cls):
        cls.project = p = start_project("parallel_tasks,parallel_b_stops")
        plan_job(p)
        cls.first = action(p, "approve")
        cls.after_first = p.job()
        cls.builds_after_first = {n: builds(p, n) for n in "abc"}
        (p.llm_state.parent / "allow-b").write_text("")
        cls.second = resume(p)
        cls.final = p.job()

    @classmethod
    def tearDownClass(cls):
        cls.project.cleanup()

    def test_the_task_that_stopped_leaves_the_others_finished_and_the_job_waiting(self):
        self.assertEqual(self.after_first["status"], "human-needed", tail(self.first))
        self.assertEqual(sorted(self.after_first["completed_task_indices"]), [0, 2])
        self.assertEqual(sorted(self.after_first["task_commits"]), ["0", "2"])
        self.assertIn("note B", self.after_first["last_error"])
        self.assertNotIn("controller", self.after_first)  # the run that stopped let go of the job

    def test_picking_it_up_again_builds_only_the_task_that_was_left(self):
        self.assertEqual(self.builds_after_first, {"a": 1, "b": 1, "c": 1})
        self.assertEqual({n: builds(self.project, n) for n in "abc"}, {"a": 1, "b": 2, "c": 1})
        self.assertEqual(self.final["status"], "review-needed", tail(self.second))
        self.assertEqual(sorted(self.final["completed_task_indices"]), [0, 1, 2])

    def test_finished_tasks_keep_their_commits_and_the_job_holds_each_note_once(self):
        for index in ("0", "2"):
            self.assertEqual(self.final["task_commits"][index], self.after_first["task_commits"][index])
        for letter in "abc":
            text = self.project.git("show", f"{self.final['branch']}:docs/notes-{letter}.md")
            self.assertEqual(text.count("written."), 1, text)


class ConflictingResultsTests(unittest.TestCase):
    """B also writes the file task A was given. A's result is applied first; B's overlapping one is not laid over it."""

    @classmethod
    def setUpClass(cls):
        cls.project = p = start_project("parallel_tasks,parallel_b_clashes")
        plan_job(p)
        cls.run_ = action(p, "approve")
        cls.job = p.job()

    @classmethod
    def tearDownClass(cls):
        cls.project.cleanup()

    def test_the_overlapping_result_is_set_aside_and_that_task_runs_again_on_top(self):
        out = self.run_.stdout
        self.assertIn("Task 2 changed docs/notes-a.md, which task 1 also changed. It runs again once that task is in.", out, tail(self.run_))
        self.assertEqual({n: builds(self.project, n) for n in "abc"}, {"a": 1, "b": 2, "c": 1})  # B: once in the wave, once again after it
        self.assertEqual(self.job["status"], "review-needed")
        self.assertEqual(sorted(self.job["completed_task_indices"]), [0, 1, 2])

    def test_neither_tasks_work_on_the_shared_file_is_lost(self):
        text = self.project.git("show", f"{self.job['branch']}:docs/notes-a.md")
        self.assertEqual(text.count("Note A written."), 1, text)
        self.assertEqual(text.count("Also touched by task B."), 1, text)

    def test_the_tasks_that_did_not_clash_were_not_rebuilt(self):
        for letter in "bc":
            text = self.project.git("show", f"{self.job['branch']}:docs/notes-{letter}.md")
            self.assertEqual(text.count("written."), 1, text)
        self.assertEqual(self.project.git("status", "--porcelain").strip(), "")


class SecondContinueTests(unittest.TestCase):
    """Continue again while the job is already being worked on: the second one is turned away, and nothing is built twice."""

    @classmethod
    def setUpClass(cls):
        import subprocess
        import time
        cls.project = p = start_project("parallel_tasks")
        plan_job(p)
        job = str(p.jobs()[-1])
        first = subprocess.Popen([sys.executable, "-P", "-m", "orchestrator", "script", "job_actions.py", "approve", job], cwd=p.root,
                                 env=p.env(), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        deadline = time.time() + 60
        while len([e for e in events(p) if e["event"] == "start"]) < 3 and time.time() < deadline:
            time.sleep(0.2)  # the three tasks are building now
        cls.mid_run = json.loads(Path(job).read_text())
        cls.second = resume(p, job)
        cls.first_output = first.communicate(timeout=300)[0]
        cls.final = p.job()

    @classmethod
    def tearDownClass(cls):
        cls.project.cleanup()

    def test_the_job_names_the_run_that_controls_it_while_it_works(self):
        self.assertEqual(set(self.mid_run["controller"]), {"run_id", "machine", "pid", "owner_epoch", "started_at", "heartbeat_at"}, self.mid_run.get("controller"))

    def test_the_second_continue_is_turned_away_and_says_why(self):
        self.assertEqual(self.second.returncode, 2, tail(self.second))
        self.assertIn("This job is already being run", self.second.stdout, tail(self.second))
        self.assertIn("Nothing was started", self.second.stdout)
        self.assertNotIn("Waiting for", self.second.stdout)  # not queued behind the run it duplicates

    def test_it_did_not_write_over_the_running_jobs_own_record(self):
        self.assertNotIn("waiting_for", self.mid_run)
        self.assertNotIn("waiting_for", self.final)

    def test_nothing_was_built_twice_and_the_first_run_finished_the_job(self):
        self.assertEqual([builds(self.project, n) for n in "abc"], [1, 1, 1])
        self.assertEqual(self.final["status"], "review-needed", self.first_output[-1500:])
        self.assertEqual(sorted(self.final["completed_task_indices"]), [0, 1, 2])
        self.assertNotIn("controller", self.final)


if __name__ == "__main__":
    unittest.main()
