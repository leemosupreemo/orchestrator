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


def control_events(*runs) -> list[dict]:
    """The run's own diagnostics export, built from what the worker printed: the events of who controlled the job and how tasks went."""
    from orchestrator.web.run_timeline import RunTimeline
    timeline = RunTimeline()
    for r in runs:
        timeline.feed((r if isinstance(r, str) else r.stdout).encode())
    return timeline.diagnostics()["run_events"]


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

    def test_the_diagnostics_tell_the_story_in_order(self):
        events = control_events(self.build_run)
        story = [e["action"] for e in events if e["action"] != "task_attempt"]
        self.assertEqual(story[0], "ownership_acquired", story)
        self.assertEqual(story[-1], "ownership_released", story)
        self.assertEqual(story.count("task_dispatched"), 3)
        self.assertEqual(story.count("result_accepted"), 3)
        self.assertLess(max(i for i, a in enumerate(story) if a == "task_dispatched"), min(i for i, a in enumerate(story) if a == "result_accepted"))
        acquired = events[[e["action"] for e in events].index("ownership_acquired")]
        self.assertEqual({"job_id", "run_id", "machine", "owner_epoch"} <= set(acquired), True, acquired)
        dispatched = [e for e in events if e["action"] == "task_dispatched"]
        self.assertEqual({e["mode"] for e in dispatched}, {"wave"})
        self.assertEqual(len({e["task_id"] for e in dispatched}), 3)
        accepted = {e["task_id"]: e["files"] for e in events if e["action"] == "result_accepted"}
        self.assertEqual(sorted(sum(accepted.values(), [])), [f"docs/notes-{n}.md" for n in "abc"])

    def test_every_task_attempt_ends_in_a_recorded_state(self):
        ends = {}
        for e in control_events(self.build_run):
            if e["action"] == "task_attempt":
                ends[e["task_id"]] = e["outcome"]
        self.assertEqual(len(ends), 3)
        self.assertEqual(set(ends.values()), {"passed"})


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

    def test_the_task_that_stopped_is_a_recorded_attempt_and_the_resume_dispatches_only_it(self):
        first = {e["task_id"]: e["outcome"] for e in control_events(self.first) if e["action"] == "task_attempt" and e["outcome"] != "running"}
        self.assertEqual(sorted(first.values()), ["incomplete", "passed", "passed"], first)
        dispatched = [e for e in control_events(self.second) if e["action"] == "task_dispatched"]
        self.assertEqual(len(dispatched), 1, dispatched)
        incomplete = next(t for t, o in first.items() if o == "incomplete")
        self.assertEqual(dispatched[0]["task_id"], incomplete)

    def test_finished_tasks_keep_their_commits_and_the_job_holds_each_note_once(self):
        for index in ("0", "2"):
            self.assertEqual(self.final["task_commits"][index], self.after_first["task_commits"][index])
        for letter in "abc":
            text = self.project.git("show", f"{self.final['branch']}:docs/notes-{letter}.md")
            self.assertEqual(text.count("written."), 1, text)


class CompoundRecoveryTests(unittest.TestCase):
    def test_remote_loss_quota_and_architect_finding_preserve_finished_work_through_resume(self):
        import subprocess
        from unittest.mock import patch
        from orchestrator import blockers, private_files, remote_tasks, verification_candidate
        from tests.test_remote_tasks import HelperTaskWorkerTests
        from orchestrator.scripts import job_actions

        p = start_project("parallel_tasks,parallel_b_stops")
        self.addCleanup(p.cleanup)
        self.assertEqual(plan_job(p).returncode, 0)
        first = action(p, "approve")
        before = p.job()
        self.assertEqual(before["status"], "human-needed", tail(first))
        self.assertEqual(sorted(before["completed_task_indices"]), [0, 2])
        checkpoints = set(before["task_commits"].values())
        path = p.jobs()[-1]
        base = p.git("rev-parse", before["branch"])
        snapshot = verification_candidate.Candidate(base, p.git("rev-parse", f"{base}^{{tree}}"))
        helper = p.base / "helper"
        subprocess.run(["git", "clone", "-q", str(p.remote), str(helper)], check=True)
        helper_worker = HelperTaskWorkerTests("run")
        helper_worker.owner, helper_worker.helper = p.root, helper
        messages, lost, starts, disconnected = [], [], [], [False]
        finding = {"id": "arch-1", "kind": "technical_deficiency", "summary": "Finish note B safely"}

        def transport(_machine, wire):
            if wire["operation"] == "task-start":
                starts.append(wire["attempt"])
                reply = helper_worker.call(wire)
                helper_worker.wait(wire["attempt"], until=("running",))
                def disconnect_and_take_over(job):
                    job["owner_epoch"] = int(job.get("owner_epoch") or 0) + 1
                    job["verification"] = {"status": "concerns", "comments": "Preserve verified notes and finish note B",
                                           "findings": [finding]}
                    blockers.record(job, {"kind": "usage_limit", "scope": "machine", "key": "usage",
                                          "title": "AI usage limit reached", "detail": "Quota hit"})
                private_files.update_json(path, disconnect_and_take_over)
                return reply
            if not disconnected[0]:
                disconnected[0] = True
                return {"status": "unreachable"}
            return helper_worker.wait(wire["attempt"])

        with patch.object(remote_tasks, "_call", side_effect=transport), patch.object(remote_tasks, "RemoteLease") as lease:
            lease.return_value.__enter__.return_value.granted = True
            result = remote_tasks.run(p.root, {"name": "offline-helper"}, {"write": "stale", "sleep": 1},
                                      job_id=before["job_id"], task_number=2, compute="low", snapshot=snapshot,
                                      epoch=lambda: int(json.loads(path.read_text()).get("owner_epoch") or 0),
                                      asker="owner", sleep=lambda _: None, say=messages.append,
                                      lost=lambda reason, _: lost.append(reason))
        self.assertIsNone(result)
        self.assertEqual((len(starts), lost), (1, ["set_aside"]))
        self.assertEqual(p.job()["verification"]["findings"], [finding])
        self.assertEqual(set(p.job()["task_commits"].values()), checkpoints)
        self.assertFalse((p.root / "feature.txt").exists())

        calls = []
        def run_script(name, args):
            run = p.orchestrator("script", name, *args)
            calls.append((name, run))
            return run.returncode

        with patch.object(job_actions, "ROOT", p.root), patch.object(job_actions, "run_script", side_effect=run_script), \
             patch.object(job_actions, "_maybe_auto_schedule_yolo", return_value=0), \
             patch("orchestrator.project_setup.models_ready_here", return_value=[FREE]), \
             patch("orchestrator.project_chat.load_checks", return_value={}), \
             patch("orchestrator.project_chat.out_of_usage", return_value=False), \
             patch.object(blockers, "is_cleared", return_value=False):
            self.assertEqual(job_actions.confirm_prerequisite(path), 0)
            self.assertEqual(calls, [])
            self.assertEqual(p.job()["verification"]["findings"], [finding])
            with patch.object(blockers, "is_cleared", return_value=True):
                self.assertEqual(job_actions.confirm_prerequisite(path), 0)
        self.assertEqual([name for name, _ in calls], ["new_job.py"])
        planners = [c["prompt"] for c in p.llm_calls() if c["role"] == "planner"]
        self.assertTrue(any("Finish note B safely" in prompt for prompt in planners))
        revised = p.job()
        self.assertTrue(checkpoints <= set(revised["task_commits"].values()))
        self.assertNotEqual(revised["status"], "completed")

        # The changed plan needs approval; after it, only the interrupted task is built again.
        (p.llm_state.parent / "allow-b").write_text("")
        final_run = action(p, "approve")
        final = p.job()
        self.assertEqual(final["status"], "review-needed", tail(final_run))
        self.assertTrue(checkpoints <= set(final["task_commits"].values()))
        self.assertEqual([builds(p, letter) for letter in "abc"], [1, 2, 1])
        self.assertEqual({call["model"] for call in p.llm_calls()}, {FREE})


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

    def test_the_diagnostics_say_what_was_set_aside_and_why(self):
        events = control_events(self.run_)
        deferred = [e for e in events if e["action"] == "result_deferred"]
        self.assertEqual(len(deferred), 1, [e["action"] for e in events])
        self.assertEqual((deferred[0]["task_number"], deferred[0]["files"]), (2, ["docs/notes-a.md"]))
        self.assertIn("also changed", deferred[0]["reason"])
        accepted = [e["task_number"] for e in events if e["action"] == "result_accepted"]
        self.assertEqual(sorted(accepted), [1, 3])  # B's wave result was not accepted; it is built again after
        b_dispatches = [e for e in events if e["action"] == "task_dispatched" and e["task_number"] == 2]
        self.assertEqual(len(b_dispatches), 2)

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

    def test_the_refusal_is_in_the_diagnostics_naming_who_holds_the_job(self):
        refused = [e for e in control_events(self.second) if e["action"] == "ownership_refused"]
        self.assertEqual(len(refused), 1)
        holder = next(e for e in control_events(self.first_output) if e["action"] == "ownership_acquired")
        self.assertEqual((refused[0]["reason"], refused[0]["holder_run_id"], refused[0]["holder_machine"]),
                         ("running", holder["run_id"], holder["machine"]))
        self.assertEqual([e["action"] for e in control_events(self.second)].count("ownership_acquired"), 0)  # it never took part

    def test_it_did_not_write_over_the_running_jobs_own_record(self):
        self.assertNotIn("waiting_for", self.mid_run)
        self.assertNotIn("waiting_for", self.final)

    def test_nothing_was_built_twice_and_the_first_run_finished_the_job(self):
        self.assertEqual([builds(self.project, n) for n in "abc"], [1, 1, 1])
        self.assertEqual(self.final["status"], "review-needed", self.first_output[-1500:])
        self.assertEqual(sorted(self.final["completed_task_indices"]), [0, 1, 2])
        self.assertNotIn("controller", self.final)


class ChangesWhileRunningTests(unittest.TestCase):
    """Anything that would change the job while a run is building it is turned away, changing nothing: a re-plan, a revision, an
    answer, a second approval, a final check. The run carries on and finishes every task exactly once."""

    @classmethod
    def setUpClass(cls):
        import subprocess
        import time
        cls.project = p = start_project("parallel_tasks")
        plan_job(p)
        cls.job = job = str(p.jobs()[-1])
        first = subprocess.Popen([sys.executable, "-P", "-m", "orchestrator", "script", "job_actions.py", "approve", job], cwd=p.root,
                                 env=p.env(), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        deadline = time.time() + 60
        while len([e for e in events(p) if e["event"] == "start"]) < 3 and time.time() < deadline:
            time.sleep(0.2)  # the three tasks are building now
        cls.mid_run = json.loads(Path(job).read_text())
        script = p.orchestrator
        cls.attempts = {
            "re-plan": script("script", "new_job.py", "feature", "--update", job, "--no-dispatch", "--feedback", "Make it bigger"),
            "revise": script("script", "job_actions.py", "revise", job, "--change", "Do something else entirely"),
            "answer": script("script", "job_actions.py", "answer", job, "--answer", "yes"),
            "approve again": script("script", "job_actions.py", "approve", job),
            "final check": script("script", "final_check.py", job),
            "checkpoint": script("script", "checkpoint.py", job),
        }
        cls.after_attempts = json.loads(Path(job).read_text())
        cls.first_output = first.communicate(timeout=300)[0]
        cls.final = p.job()

    @classmethod
    def tearDownClass(cls):
        cls.project.cleanup()

    def test_every_change_is_turned_away_and_says_which_run_has_the_job(self):
        for name, result in self.attempts.items():
            with self.subTest(name):
                self.assertEqual(result.returncode, 2, tail(result))
                self.assertIn("already being run", result.stdout, tail(result))

    def test_the_job_file_was_not_changed_by_any_of_them_except_the_runs_own_heartbeat(self):
        self.assertEqual(self.after_attempts["plan"], self.mid_run["plan"])
        self.assertEqual(self.after_attempts["controller"]["run_id"], self.mid_run["controller"]["run_id"])
        for key in ("title", "plan_approval", "spec", "verification", "human_clarification_question"):
            self.assertEqual(self.after_attempts.get(key), self.mid_run.get(key), key)
        self.assertNotIn("replan_stop", self.after_attempts)

    def test_the_running_job_carried_on_and_built_each_task_once(self):
        self.assertEqual([builds(self.project, n) for n in "abc"], [1, 1, 1])
        self.assertEqual(self.final["status"], "review-needed", self.first_output[-1500:])
        self.assertEqual(sorted(self.final["completed_task_indices"]), [0, 1, 2])
        self.assertNotIn("controller", self.final)

    def test_the_run_is_not_held_up_by_the_scripts_it_started_itself(self):
        self.assertNotIn("already being run", self.first_output)  # its own final check, checkpoint and scheduler worked under its lease
        self.assertEqual([e["action"] for e in control_events(self.first_output)].count("ownership_refused"), 0)

    def test_after_the_run_the_same_commands_are_accepted_again(self):
        again = self.project.orchestrator("script", "final_check.py", self.job)
        self.assertNotIn("already being run", again.stdout, tail(again))

    def test_what_another_computer_would_be_told_while_it_ran_names_the_run_and_stops_a_takeover(self):
        from orchestrator import account, controller_lease
        from unittest import mock
        with mock.patch.object(controller_lease, "_pid_alive", return_value=True):  # the worker was alive when this was read
            entry = account._job_entry(self.mid_run, Path(self.job).stem, self.project.root, None)
        self.assertEqual(entry["controlled_by"]["run_id"], self.mid_run["controller"]["run_id"])
        now = self.mid_run["controller"]["heartbeat_at"] + 60
        self.assertIsNotNone(controller_lease.takeover_conflict(entry, machine="another-mac", now=now))
        self.assertIsNone(controller_lease.takeover_conflict(entry, machine="another-mac", now=now + controller_lease.TAKEOVER_GRACE + 600))
        self.assertIsNone(controller_lease.takeover_conflict(entry, machine=self.mid_run["controller"]["machine"], now=now))


class StoppedWaveTests(unittest.TestCase):
    """Stop a wave while its three tasks are building (what the page's Stop does): every task run ends in a recorded state, and
    Continue builds them again, once each, from where they were."""

    @classmethod
    def setUpClass(cls):
        import subprocess
        import time
        cls.project = p = start_project("parallel_tasks")
        plan_job(p)
        job = str(p.jobs()[-1])
        first = subprocess.Popen([sys.executable, "-P", "-m", "orchestrator", "script", "job_actions.py", "approve", job], cwd=p.root, env=p.env(),
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
        deadline = time.time() + 60
        while len([e for e in events(p) if e["event"] == "start"]) < 3 and time.time() < deadline:
            time.sleep(0.1)
        # Use the same descendant and process-group stop path as the web action.
        from orchestrator.web.server import PtySession
        session = PtySession.__new__(PtySession)
        session._proc, session.exit_code = first, None
        session.stopping, session.stop_requested_at, session.stop_reason = False, None, None
        session.job_id, session.result_job = None, None
        session.stop(reason="user")
        cls.stopped_output = first.communicate(timeout=60)[0]
        session.exit_code = first.returncode
        # A git command the stopped run had just started can outlive it, still deleting a task's checkout: wait for the whole group.
        deadline = time.time() + 30
        while time.time() < deadline:
            try:
                os.killpg(first.pid, 0)
            except OSError:
                break
            time.sleep(0.05)
        cls.leftovers = cls.leave_half_finished_edits(p, Path(job).stem)
        cls.after_stop = json.loads(Path(job).read_text())
        from orchestrator import job_runs
        cls.stopped_runs = [r for r in job_runs.for_job(p.root / ".orchestrator", cls.after_stop["job_id"], []) if r["run_type"] == "task"]
        cls.builds_after_stop = {n: builds(p, n) for n in "abc"}
        cls.again = resume(p, job)
        cls.final = json.loads(Path(job).read_text())
        cls.job = job

    @staticmethod
    def leave_half_finished_edits(project, job_stem):
        """What a builder killed part way leaves in its task's checkout: an edit that was never applied, on the head it was cut from."""
        from unittest import mock
        from orchestrator import parallel_jobs, worktrees
        left = []
        with mock.patch.dict(os.environ, {"ORCHESTRATOR_USER_STATE_DIR": str(project.user_state)}):
            for number, letter in enumerate("abc", 1):
                checkout = worktrees.ensure(project.root, parallel_jobs.worktree_for(project.root, f"{job_stem}_task_{number}"))
                note = checkout / "docs" / f"notes-{letter}.md"
                if "written." not in note.read_text():
                    note.write_text(note.read_text() + f"Note {letter.upper()} written.\n")
                left.append(str(note))
        return left

    @classmethod
    def tearDownClass(cls):
        cls.project.cleanup()

    def test_every_task_run_of_the_stopped_wave_ends_as_stopped_not_as_running_or_unseen(self):
        runs = self.stopped_runs
        self.assertEqual(len(runs), 3, self.stopped_output[-1500:])
        self.assertEqual({r["status"] for r in runs}, {"stopped"}, [(r["id"], r["status"]) for r in runs])
        self.assertTrue(all(r.get("ended") for r in runs))

    def test_the_diagnostics_record_each_task_as_stopped(self):
        events = control_events(self.stopped_output)
        self.assertEqual(sorted(e["task_number"] for e in events if e["action"] == "task_stopped"), [1, 2, 3])
        ended = {e["task_id"]: e["outcome"] for e in events if e["action"] == "task_attempt" and e["outcome"] != "running"}
        self.assertEqual(set(ended.values()), {"paused"}, ended)
        self.assertEqual(len(ended), 3)

    def test_nothing_was_finished_so_nothing_was_applied_and_the_stopped_job_is_not_held(self):
        from orchestrator import controller_lease
        self.assertEqual(self.after_stop.get("completed_task_indices") or [], [])
        self.assertIsNone(controller_lease.blocking_holder(self.after_stop))  # the stopped run's lease is not live
        self.assertEqual(self.project.git("status", "--porcelain").strip(), "")

    def test_the_stop_left_edits_in_the_task_checkouts_and_continue_did_not_build_on_them(self):
        self.assertTrue(self.leftovers, "the stopped builds left nothing behind, so this test would prove nothing")
        for letter in "abc":  # each note holds its line once: the leftover edit was not carried into the new build
            self.assertEqual(self.project.git("show", f"{self.final['branch']}:docs/notes-{letter}.md").count("written."), 1)

    def test_continue_after_the_stop_builds_each_task_once_more_and_finishes_the_job(self):
        self.assertEqual(self.builds_after_stop, {"a": 1, "b": 1, "c": 1})
        self.assertEqual({n: builds(self.project, n) for n in "abc"}, {"a": 2, "b": 2, "c": 2})
        self.assertEqual(self.final["status"], "review-needed", tail(self.again))
        self.assertEqual(sorted(self.final["completed_task_indices"]), [0, 1, 2])
        for letter in "abc":
            self.assertEqual(self.project.git("show", f"{self.final['branch']}:docs/notes-{letter}.md").count("written."), 1)


if __name__ == "__main__":
    unittest.main()
