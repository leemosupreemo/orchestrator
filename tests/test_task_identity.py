"""Tasks are told apart by id, not position: a re-plan keeps finished work, dependencies name real tasks, and a plan that can't be
scheduled is refused before anything runs."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from orchestrator import job_runs, plan_edit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "orchestrator" / "scripts"))
import worker_run  # noqa: E402


def task(title, files=None, **extra):
    return {"title": title, "description": title, "acceptance_criteria": [title], "likely_files": files or [], **extra}


def job_with(tasks, done, **extra):
    job = {"job_id": "j", "status": "executing", "plan": {"tasks": tasks}, "completed_task_indices": list(done), **extra}
    plan_edit.completed_keys(job)  # gives each task its id, as the worker does
    return job


class DependencyTests(unittest.TestCase):
    def test_a_reference_to_a_task_that_is_not_in_the_plan_is_a_problem_not_ignored(self):
        problems = job_runs.dependency_problems([task("A", ["a"]), task("B", ["b"], depends_on=["Missing task", "T9"])])
        self.assertEqual(len(problems), 2)
        self.assertIn("Task 2 depends on 'Missing task'", problems[0])

    def test_a_task_waiting_on_itself_and_a_circle_are_problems(self):
        self.assertIn("Task 1 depends on itself.", job_runs.dependency_problems([task("A", ["a"], depends_on=["T1"])]))
        circle = job_runs.dependency_problems([task("A", ["a"], depends_on=["T2"]), task("B", ["b"], depends_on=["T1"]), task("C", ["c"])])
        self.assertEqual(len(circle), 1)
        self.assertIn("Tasks 1, 2 wait on each other in a circle", circle[0])

    def test_a_circle_made_with_the_files_two_tasks_share_is_found_too(self):
        # task 1 waits for task 2 by name; task 2 shares files with the earlier task 1, so it waits for it as well
        problems = job_runs.dependency_problems([task("A", ["x.py"], depends_on=["B"]), task("B", ["x.py"])])
        self.assertTrue(any("circle" in p for p in problems))

    def test_a_plan_that_can_be_scheduled_has_no_problems(self):
        tasks = [task("A", ["a"]), task("B", ["b"], depends_on=["A"]), task("C", ["c"], depends_on=["T1", "B"])]
        self.assertEqual(job_runs.dependency_problems(tasks), [])
        self.assertEqual(job_runs.breakdown({"type": "feature-plan", "plan": {"tasks": tasks}})["problems"], [])

    def test_a_dependency_listed_later_runs_first(self):
        tasks = [task("Use it", ["use.py"], depends_on=["Build it"]), task("Build it", ["build.py"]), task("Docs", ["docs.md"])]
        self.assertEqual(job_runs.execution_order(tasks), [1, 0, 2])

    def test_tasks_run_in_plan_order_when_nothing_says_otherwise(self):
        self.assertEqual(job_runs.execution_order([task("A", ["a"]), task("B", ["a"]), task("C", ["c"])]), [0, 1, 2])

    def test_unknown_or_shared_files_run_one_after_another_and_disjoint_files_in_parallel(self):
        self.assertEqual(job_runs.dependency_graph([task("A"), task("B", ["b"])]), [set(), {0}])  # A's files unknown
        self.assertEqual(job_runs.dependency_graph([task("A", ["x"]), task("B", ["x"])]), [set(), {0}])
        self.assertEqual(job_runs.dependency_graph([task("A", ["a"]), task("B", ["b"])]), [set(), set()])
        self.assertEqual(job_runs.dependency_graph([task("A", ["a"]), task("B", ["b"])], shared=True), [set(), {0}])


class ReplanTests(unittest.TestCase):
    def test_finished_tasks_that_were_not_the_first_ones_stay_finished_after_a_replan(self):
        # tasks 1 and 3 finished (a parallel wave); the re-plan lists the work in a different order
        old = [task("Schema", ["s"]), task("API", ["a"]), task("UI", ["u"]), task("Docs", ["d"])]
        job = job_with(old, [0, 2], task_commits={"0": "c0", "2": "c2"})
        ids = {t["title"]: t["run_history_id"] for t in old}
        plan = {"tasks": [task("Docs", ["d"]), task("Tests", ["t"]), task("UI", ["u"]), task("API v2", ["a"]), task("Schema", ["s"])]}
        before_tasks, before_done = (job["plan"]["tasks"], set(plan_edit._done(job)))
        plan_edit.carry_completed(job, plan)
        job["plan"] = plan
        plan_edit.realign_completed(job, before_tasks, before_done)
        titles = [t["title"] for t in plan["tasks"]]
        self.assertEqual(titles, ["Schema", "UI", "Docs", "Tests", "API v2"])  # finished first, once each
        self.assertEqual(job["completed_task_indices"], [0, 1])
        self.assertEqual([plan["tasks"][i]["run_history_id"] for i in job["completed_task_indices"]], [ids["Schema"], ids["UI"]])
        self.assertEqual(job["task_commits"], {"0": "c0", "1": "c2"})  # each task's commit followed it

    def test_a_revised_unfinished_task_keeps_its_id_and_new_work_gets_one(self):
        job = job_with([task("Schema", ["s"]), task("API", ["a"])], [0])
        api_id = job["plan"]["tasks"][1]["run_history_id"]
        plan = {"tasks": [task("Schema", ["s"]), task("API", ["a"], description="reworded"), task("Brand new", ["n"])]}
        plan_edit.carry_completed(job, plan)
        job_runs.ensure_task_ids(plan["tasks"])
        self.assertEqual(plan["tasks"][1]["run_history_id"], api_id)
        new_id = plan["tasks"][2]["run_history_id"]
        self.assertNotIn(new_id, {t["run_history_id"] for t in job["plan"]["tasks"]})

    def test_dependencies_and_test_cases_follow_their_tasks_through_a_replan(self):
        job = job_with([task("Schema", ["s"]), task("API", ["a"])], [0])
        schema_id = job["plan"]["tasks"][0]["run_history_id"]
        plan = {"tasks": [task("API", ["a"]), task("UI", ["u"], depends_on=["API", "T9"]), task("Schema", ["s"])],
                "test_cases": [{"id": "TC-1", "task": 2}, {"id": "TC-2", "task": 3}, {"id": "TC-3", "task": None}]}
        plan_edit.carry_completed(job, plan)
        self.assertEqual([t["title"] for t in plan["tasks"]], ["Schema", "API", "UI"])
        ui = plan["tasks"][2]
        self.assertEqual(ui["depends_on"], [plan["tasks"][1]["run_history_id"], "T9"])  # a real task became its id; the unknown one stays visible
        self.assertEqual([c["task"] for c in plan["test_cases"]], [3, 1, None])  # UI is now task 3, Schema task 1
        self.assertEqual(schema_id, plan["tasks"][0]["run_history_id"])

    def test_carrying_a_plan_that_already_carries_the_finished_tasks_changes_nothing(self):
        job = job_with([task("Schema", ["s"]), task("API", ["a"])], [0])
        plan = {"tasks": [task("Schema", ["s"]), task("API", ["a"]), task("UI", ["u"])], "test_cases": [{"task": 3}]}
        plan_edit.carry_completed(job, plan)
        first = json.dumps(plan, sort_keys=True)
        plan_edit.carry_completed(job, plan)
        self.assertEqual(json.dumps(plan, sort_keys=True), first)

    def test_a_job_with_nothing_finished_is_replaced_whole(self):
        job = job_with([task("A", ["a"])], [])
        plan = {"tasks": [task("Z", ["z"])]}
        self.assertEqual(plan_edit.carry_completed(job, plan), [])
        self.assertEqual([t["title"] for t in plan["tasks"]], ["Z"])

    def test_a_task_kept_in_a_revision_keeps_its_runs_with_nothing_finished(self):
        job = job_with([task("A", ["a"]), task("B", ["b"])], [])
        plan_edit.completed_keys(job)
        before = [t["run_history_id"] for t in job["plan"]["tasks"]]
        plan = {"tasks": [task("A", ["a"]), task("B", ["b"]), task("New", ["n"])]}
        plan_edit.carry_completed(job, plan)
        self.assertEqual([t["run_history_id"] for t in plan["tasks"]][:2], before)
        self.assertNotIn(plan["tasks"][2]["run_history_id"], before)

    def test_tasks_of_an_older_plan_without_ids_are_matched_by_title(self):
        job = {"plan": {"tasks": ["Schema", "API"]}, "completed_task_indices": [1]}
        self.assertEqual(plan_edit.completed_keys(job), ["title:api"])
        plan = {"tasks": [task("API", ["a"]), task("Schema", ["s"])]}
        plan_edit.carry_completed(job, plan)
        self.assertEqual([t["title"] if isinstance(t, dict) else t for t in plan["tasks"]], ["API", "Schema"])

    def test_the_replan_in_new_job_uses_these_helpers_and_not_its_own_title_matching(self):
        src = (ROOT / "orchestrator" / "scripts" / "new_job.py").read_text(encoding="utf-8")
        self.assertEqual(src.count("plan_edit.carry_completed("), 5)  # first draft, retry, file check, each revision for the architect, and the plan that is saved
        self.assertIn("plan_edit.realign_completed(job,", src)
        self.assertNotIn("done_titles", src)
        self.assertIn("job_runs.replan_request(dependency_problems)", src)


class DispatchTests(unittest.TestCase):
    def run_job(self, tasks):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        out_dir = root / ".orchestrator" / "output"
        jobs = root / ".orchestrator" / "jobs"
        jobs.mkdir(parents=True)
        (out_dir / "j-dep").mkdir(parents=True)
        path = jobs / "j-dep.json"
        path.write_text(json.dumps({"job_id": "j-dep", "title": "T", "type": "feature-plan", "approved": True, "status": "approved",
                                    "branch": "job/j-dep", "base_branch": "main", "plan": {"tasks": tasks}}))
        patches = [mock.patch.object(worker_run, name, **kw) for name, kw in [
            ("ROOT", {"new": root}), ("OUTPUT_DIR", {"new": out_dir}), ("StatusBar", {"return_value": mock.MagicMock()}),
            ("require_build_space", {}), ("missing_build_tool_blocker", {"return_value": None}), ("other_job_in_folder", {"return_value": None}),
            ("prepare_git_branch", {"return_value": ("job/j-dep", "main")}), ("get_repo_state", {"return_value": {"modified": [], "untracked": []}}),
            ("dirty_file_hashes", {"return_value": {}}), ("project_config_hash", {"return_value": "h"}), ("send_notifications", {}),
            ("update_issue_status", {}), ("gh_comment", {}), ("backup_push", {}), ("record_placement", {}),
            ("run_builder", {}), ("run_shell", {"return_value": mock.MagicMock(returncode=0, stdout="", stderr="")})]]
        mocks = {p.attribute: p.start() for p in patches}
        for p in patches:
            self.addCleanup(p.stop)
        worker_run.execute_job(path, resume=True)
        return json.loads(path.read_text()), mocks

    def test_a_plan_whose_tasks_wait_on_each_other_is_not_dispatched(self):
        job, mocks = self.run_job([task("A", ["a"], depends_on=["T2"]), task("B", ["b"], depends_on=["T1"])])
        mocks["run_builder"].assert_not_called()
        self.assertEqual(job["status"], "human-needed")
        self.assertIn("can't be scheduled", job["last_error"])
        self.assertIn("circle", job["last_error"])
        self.assertIsNone(job["worker_pid"])
        self.assertNotIn("controller", job)  # and the lease is given up

    def test_a_dependency_on_a_task_that_is_not_in_the_plan_is_not_dispatched(self):
        job, mocks = self.run_job([task("A", ["a"]), task("B", ["b"], depends_on=["Ghost"])])
        mocks["run_builder"].assert_not_called()
        self.assertEqual(job["status"], "human-needed")
        self.assertIn("'Ghost'", job["last_error"])


if __name__ == "__main__":
    unittest.main()
