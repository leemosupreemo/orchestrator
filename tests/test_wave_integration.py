"""A parallel wave's results reach the project one at a time, from the controlling run: no task writes over another's files, a
deleted file stays deleted, and every task's result is handled even when a sibling stops the job."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from orchestrator import job_runs, wave_integration as wi

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "orchestrator" / "scripts"))
import worker_run  # noqa: E402


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True).stdout.strip()


class IntegratorTests(unittest.TestCase):
    def setUp(self):
        tmp = Path(tempfile.mkdtemp())
        self.root, self.stage = tmp / "project", tmp / "stage"
        self.root.mkdir()
        self.stage.mkdir()
        (self.root / "keep.txt").write_text("old")
        self.head, self.dirty = ["h1"], {}
        self.it = wi.Integrator(self.root, lambda: self.head[0], lambda: dict(self.dirty), before={})

    def result(self, **files):
        out = {}
        for rel, text in files.items():
            rel = rel.replace("__", "/")
            if text is None:
                out[rel] = None
            else:
                p = self.stage / f"{len(list(self.stage.rglob('*')))}-{Path(rel).name}"
                p.write_text(text)
                out[rel] = p
        return out

    def test_a_clean_result_is_applied_including_new_nested_files(self):
        self.assertTrue(self.it.offer(1, self.result(**{"a__b__new.txt": "x", "keep.txt": "y"})).accepted)
        self.assertEqual(self.it.offer(2, self.result(**{"sub__c.txt": "new"})).accepted, True)
        self.assertEqual((self.root / "sub" / "c.txt").read_text(), "new")
        self.assertEqual(((self.root / "a" / "b" / "new.txt").read_text(), (self.root / "keep.txt").read_text()), ("x", "y"))

    def test_a_deleted_file_is_deleted_in_the_project(self):
        (self.root / "gone.txt").write_text("bye")
        self.assertTrue(self.it.offer(1, {"gone.txt": None}).accepted)
        self.assertFalse((self.root / "gone.txt").exists())

    def test_two_results_changing_one_file_differently_overlap_and_the_second_applies_nothing(self):
        self.assertTrue(self.it.offer(1, self.result(**{"shared.txt": "one"})).accepted)
        got = self.it.offer(2, self.result(**{"shared.txt": "two", "other.txt": "o"}))
        self.assertEqual((got.accepted, got.kind, got.paths), (False, wi.OVERLAP, ["shared.txt"]))
        self.assertIn("task 1 also changed", got.reason)
        self.assertEqual((self.root / "shared.txt").read_text(), "one")
        self.assertFalse((self.root / "other.txt").exists())  # all of it or none of it

    def test_two_results_making_the_same_change_do_not_clash(self):
        self.assertTrue(self.it.offer(1, self.result(**{"s.txt": "same"})).accepted)
        self.assertTrue(self.it.offer(2, self.result(**{"s.txt": "same"})).accepted)

    def test_a_file_changed_in_the_project_since_the_wave_began_is_not_overwritten(self):
        (self.root / "keep.txt").write_text("the person's edit")
        self.dirty["keep.txt"] = "hash-now"
        got = self.it.offer(1, self.result(**{"keep.txt": "task's version"}))
        self.assertEqual((got.accepted, got.kind), (False, wi.WORKSPACE))
        self.assertEqual((self.root / "keep.txt").read_text(), "the person's edit")

    def test_files_that_were_already_changed_before_the_wave_began_are_not_a_surprise(self):
        it = wi.Integrator(self.root, lambda: "h1", lambda: {"keep.txt": "h"}, before={"keep.txt": "h"})
        self.assertTrue(it.offer(1, self.result(**{"keep.txt": "built on it"})).accepted)

    def link(self, name, target):
        path = self.stage / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to(target)
        return path

    def test_a_path_outside_the_project_or_inside_git_is_refused_and_nothing_is_written(self):
        outside = self.root.parent / "escaped.txt"
        for rel in ("../escaped.txt", "a/../../escaped.txt", "/etc/orchestrator-test", ".git/hooks/pre-commit", "docs/.GIT/config", ""):
            got = self.it.offer(1, {rel: self.stage / "x"} if rel else {"": None})
            self.assertEqual((got.accepted, got.kind), (False, wi.UNSAFE), rel)
        self.assertFalse(outside.exists())

    def test_a_refused_result_applies_none_of_its_files(self):
        got = self.it.offer(1, {**self.result(**{"good.txt": "fine"}), "../bad.txt": self.stage / "good.txt"})
        self.assertEqual(got.kind, wi.UNSAFE)
        self.assertFalse((self.root / "good.txt").exists())

    def test_a_link_is_applied_as_a_link_and_one_that_leaves_the_project_is_refused(self):
        self.assertTrue(self.it.offer(1, {"docs/current": self.link("docs/current", "../a.txt")}).accepted)
        applied = self.root / "docs" / "current"
        self.assertTrue(applied.is_symlink())
        self.assertEqual(os.readlink(applied), "../a.txt")
        for target in ("/etc/passwd", "../../outside", "../.."):
            got = self.it.offer(2, {"docs/bad": self.link("docs/bad", target)})
            self.assertEqual((got.kind, (self.root / "docs" / "bad").exists()), (wi.UNSAFE, False), target)
            (self.stage / "docs" / "bad").unlink()

    def test_a_result_is_never_written_through_a_linked_folder_that_leads_outside(self):
        outside = Path(tempfile.mkdtemp())
        (self.root / "linked").symlink_to(outside)
        got = self.it.offer(1, self.result(**{"linked/new.txt": "x"}))
        self.assertEqual(got.kind, wi.UNSAFE)
        self.assertEqual(list(outside.iterdir()), [])

    def test_a_file_written_over_a_link_replaces_the_link_and_not_what_it_points_at(self):
        target = self.root.parent / "target.txt"
        target.write_text("untouched")
        (self.root / "a.txt").symlink_to(target)
        self.assertTrue(self.it.offer(1, self.result(**{"a.txt": "task's version"})).accepted)
        self.assertEqual(((self.root / "a.txt").is_symlink(), (self.root / "a.txt").read_text(), target.read_text()), (False, "task's version", "untouched"))

    def test_a_change_of_mode_alone_is_a_change_that_can_clash(self):
        plain, runnable = self.result(**{"run.sh": "echo"})["run.sh"], self.stage / "run-x.sh"
        runnable.write_text("echo")
        runnable.chmod(0o755)
        self.assertTrue(self.it.offer(1, {"run.sh": plain}).accepted)
        self.assertEqual(self.it.offer(2, {"run.sh": runnable}).kind, wi.OVERLAP)

    def test_collect_keeps_links_as_links_keeps_modes_and_refuses_unsafe_paths(self):
        wt = Path(tempfile.mkdtemp())
        (wt / "run.sh").write_text("echo")
        (wt / "run.sh").chmod(0o755)
        (wt / "docs").mkdir()
        (wt / "docs" / "latest").symlink_to("a.txt")
        got = wi.collect(wt, ["run.sh", "docs/latest"], self.stage)
        self.assertTrue(os.access(got["run.sh"], os.X_OK))
        self.assertTrue(got["docs/latest"].is_symlink() and os.readlink(got["docs/latest"]) == "a.txt")
        for bad in ("../x", "/etc/passwd", ".git/config"):
            with self.assertRaises(wi.UnsafeResult):
                wi.collect(wt, [bad], self.stage)
        (wt / "out").symlink_to("/etc/passwd")
        with self.assertRaises(wi.UnsafeResult):
            wi.collect(wt, ["out"], self.stage)  # never copied as the file it points at

    def test_a_branch_that_moved_underneath_the_wave_refuses_every_result_until_its_own_commit_is_noted(self):
        self.head[0] = "someone-elses-commit"
        self.assertEqual(self.it.offer(1, self.result(**{"a.txt": "a"})).kind, wi.STALE)
        self.assertFalse((self.root / "a.txt").exists())
        self.head[0] = "h1"
        self.assertTrue(self.it.offer(1, self.result(**{"a.txt": "a"})).accepted)
        self.head[0] = "h2"  # the wave's own checkpoint commit
        self.it.committed()
        self.assertTrue(self.it.offer(2, self.result(**{"b.txt": "b"})).accepted)

    def test_collect_keeps_new_content_and_marks_deletions(self):
        wt = Path(tempfile.mkdtemp())
        (wt / "d").mkdir()
        (wt / "d" / "x.txt").write_text("x")
        got = wi.collect(wt, ["d/x.txt", "removed.txt", "d"], self.stage / "t1")
        self.assertEqual(got["d/x.txt"].read_text(), "x")
        self.assertIsNone(got["removed.txt"])
        self.assertNotIn("d", got)  # a folder isn't a file


class WaveTests(unittest.TestCase):
    """execute_parallel_task_wave in a real throwaway repository, its tasks' checkouts played by a fake worker process."""

    def setUp(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        self.repo = tmp / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.email", "t@example.invalid")
        git(self.repo, "config", "user.name", "T")
        for name in ("a.txt", "b.txt", "old.txt", "shared.txt"):
            (self.repo / name).write_text("base")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "base")
        self.tmp = tmp
        self.jobs = tmp / "jobs"
        self.jobs.mkdir()
        self.behaviour: dict[int, object] = {}
        self.checkpoints: list[int] = []
        self.subruns: list[tuple[int, str]] = []
        self.events: list[tuple[int, str]] = []
        self.checkouts: dict[str, Path] = {}
        real_run = subprocess.run

        def fake_run(argv, *a, **kw):
            if "--run-task-view" not in argv:
                return real_run(argv, *a, **kw)
            view = Path(argv[argv.index("--run-task-view") + 1])
            n = int(json.loads(view.read_text())["job_id"].rsplit("_task_", 1)[1])
            wt = Path(kw["cwd"])
            result = self.behaviour[n](wt)
            view.with_suffix(".result.json").write_text(json.dumps(result))
            return SimpleNamespace(stdout="", stderr="", returncode=0)

        def ensure(root, path, ref="HEAD"):
            Path(path).mkdir(parents=True, exist_ok=True)
            return Path(path)

        def checkpoint(job, idx, total, title, files):
            self.checkpoints.append(idx)
            git(self.repo, "add", "-A")
            subprocess.run(["git", "commit", "-q", "-m", title, "--allow-empty"], cwd=str(self.repo), check=True, capture_output=True)

        runner = mock.MagicMock()
        runner.__module__ = "run_builder"
        self.runner = runner
        from orchestrator import parallel_jobs, worktrees
        patches = [
            mock.patch.object(worker_run, "ROOT", self.repo),
            mock.patch.object(worker_run, "PROJECT_CONFIG", SimpleNamespace(runtime_dir=tmp / "rt")),
            mock.patch.object(worker_run, "run_builder", runner),
            mock.patch.object(worker_run.subprocess, "run", side_effect=fake_run),
            mock.patch.object(worker_run, "checkpoint_task", side_effect=checkpoint),
            mock.patch.object(worker_run, "wave_slots", return_value=(3, [])),
            mock.patch.object(worker_run, "get_repo_state", return_value={"modified": [], "untracked": []}),
            mock.patch.object(worker_run, "emit_progress"), mock.patch.object(worker_run, "print_phase"),
            mock.patch.object(worker_run, "link_run_to_tasks"), mock.patch.object(worker_run, "report_task_attempt"),
            mock.patch.object(worker_run, "builder_for_task", return_value=None),
            mock.patch.object(worker_run, "_record_parallel_subrun", side_effect=self.note_subrun),
            mock.patch.object(parallel_jobs, "worktree_for", side_effect=lambda root, name: tmp / "wt" / name),
            mock.patch.object(parallel_jobs, "worker_env", return_value={}),
            mock.patch.object(worktrees, "ensure", side_effect=ensure),
            mock.patch.object(worktrees, "remove", return_value=True),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def note_subrun(self, job, rid, task, idx, started, *, running, exit_code=None, status="running", detail="", queued=False):
        self.events.append((idx, "queued" if queued else "running" if running else status))
        if not running:
            self.subruns.append((idx, status))

    def worker_does(self, writes=None, deletes=(), ok=True, error=None):
        """A fake task process: changes files in its own checkout and reports what it touched."""
        def behave(wt):
            if error:
                return {"error": error}
            for rel, text in (writes or {}).items():
                (wt / rel).parent.mkdir(parents=True, exist_ok=True)
                (wt / rel).write_text(text)
            return {"build_ok": ok, "test_ok": ok, "task_output": {"action": "patch"}, "files_touched": [*(writes or {}), *deletes]}
        return behave

    def run_wave(self, count=2, **kw):
        tasks = [{"title": f"Task {n}", "description": "d", "acceptance_criteria": ["ac"], "likely_files": [f"f{n}.txt"]} for n in range(1, count + 1)]
        job = {"job_id": "j", "title": "J", "status": "executing", "branch_mode": "new", "plan": {"tasks": tasks, "test_cases": []}, "completed_task_indices": []}
        job_runs.ensure_task_ids(tasks)
        path = self.jobs / "j.json"
        path.write_text(json.dumps(job))
        result = worker_run.execute_parallel_task_wave(path, job, tasks, list(range(count)), None, "job j", {"modified": [], "untracked": []}, {}, False, **kw)
        return result, job

    def test_independent_tasks_are_both_applied_checkpointed_and_completed(self):
        self.behaviour = {1: self.worker_does({"a.txt": "one"}), 2: self.worker_does({"b.txt": "two"})}
        (ok, touched, paused), job = self.run_wave()
        self.assertEqual((ok, paused), (True, False))
        self.assertEqual((self.repo / "a.txt").read_text() + (self.repo / "b.txt").read_text(), "onetwo")
        self.assertEqual(sorted(job["completed_task_indices"]), [0, 1])
        self.assertEqual(self.checkpoints, [0, 1])
        self.assertEqual(sorted(self.subruns), [(0, "passed"), (1, "passed")])
        self.assertEqual(touched, {"a.txt", "b.txt"})

    def test_a_task_is_recorded_queued_until_it_starts_and_every_attempt_ends_in_a_recorded_state(self):
        self.behaviour = {1: self.worker_does({"a.txt": "one"}), 2: self.worker_does({"shared.txt": "two"}), 3: self.worker_does(error="boom")}
        self.run_wave(count=3)
        for idx in range(3):
            seen = [state for i, state in self.events if i == idx]
            self.assertEqual(seen[:2], ["queued", "running"], seen)  # queued when planned, running only once it started
            self.assertIn(seen[-1], {"passed", "failed", "deferred"}, seen)  # and it ends in one of the terminal states

    def test_nothing_reaches_the_project_from_a_tasks_own_thread(self):
        seen = {}

        def probing(wt):
            seen["project_a"] = (self.repo / "a.txt").read_text()  # while the task builds, the project is untouched
            return self.worker_does({"a.txt": "one"})(wt)
        self.behaviour = {1: probing, 2: self.worker_does({"b.txt": "two"})}
        self.run_wave()
        self.assertEqual(seen["project_a"], "base")

    def test_a_file_a_task_deleted_is_deleted_in_the_project(self):
        self.behaviour = {1: self.worker_does({"a.txt": "one"}, deletes=["old.txt"]), 2: self.worker_does({"b.txt": "two"})}
        self.run_wave()
        self.assertFalse((self.repo / "old.txt").exists())

    def test_two_tasks_changing_the_same_file_do_not_overwrite_each_other_and_the_second_runs_again(self):
        self.behaviour = {1: self.worker_does({"shared.txt": "from one"}), 2: self.worker_does({"shared.txt": "from two", "b.txt": "b"})}
        (ok, _, paused), job = self.run_wave()
        self.assertEqual((ok, paused), (True, False))
        self.assertEqual((self.repo / "shared.txt").read_text(), "from one")
        self.assertEqual((self.repo / "b.txt").read_text(), "base")  # none of the second's changes were applied
        self.assertEqual(job["completed_task_indices"], [0])  # the second is not done: it is run again by the job
        self.assertIn((1, "deferred"), self.subruns)  # and its attempt ended in a recorded state

    # --- a task that ran on a helper computer: its result is kept apart and goes through the same integration as a local one

    def helper_result(self, writes=None, deletes=(), machine="Air"):
        """What run_on_helper gives back: the task's changes kept apart (not applied), as stage_result makes them."""
        staging = self.tmp / "helper-staging" / f"{len(list((self.tmp / 'helper-staging').glob('*'))) if (self.tmp / 'helper-staging').exists() else 0}"
        staging.mkdir(parents=True)
        staged = {}
        for rel, text in (writes or {}).items():
            (staging / rel).parent.mkdir(parents=True, exist_ok=True)
            (staging / rel).write_text(text)
            staged[rel] = staging / rel
        staged.update({rel: None for rel in deletes})
        return {"build_ok": True, "test_ok": True, "task_output": {"action": "patch"}, "files": sorted(staged), "staged": staged, "machine": machine}

    def run_with_helper(self, helper_tasks, result, count=2):
        """Run a wave in which the tasks numbered `helper_tasks` go to a helper that answers `result`."""
        seen = {"offers": [], "project_when_helper_answered": {}}
        real_offer = wi.Integrator.offer

        def spy(it, number, changes):
            seen["offers"].append(number)
            return real_offer(it, number, changes)

        def helper(job_path, job, view, index, machine, snapshot=None, staging=None):
            seen["staging"] = staging
            seen["project_when_helper_answered"] = {n: (self.repo / n).read_text() for n in ("a.txt", "b.txt", "shared.txt")}
            return result() if callable(result) else result
        with mock.patch.object(worker_run, "remote_task_targets", return_value=({n - 1: {"name": "Air"} for n in helper_tasks}, None)), \
             mock.patch.object(worker_run, "run_on_helper", side_effect=helper), \
             mock.patch.object(wi.Integrator, "offer", spy), \
             mock.patch.object(worker_run.run_events, "emit") as emitted:
            outcome = self.run_wave(count=count)
        seen["events"] = [(c.args[0], c.kwargs) for c in emitted.call_args_list]
        return outcome, seen

    def test_a_helpers_result_is_kept_apart_and_integrated_with_the_local_ones_in_plan_order(self):
        self.behaviour = {1: self.worker_does({"a.txt": "local one"})}
        (outcome, seen) = self.run_with_helper([2], self.helper_result({"b.txt": "from the Air"}))
        (ok, touched, paused), job = outcome
        self.assertEqual((ok, paused), (True, False))
        self.assertEqual(seen["offers"], [1, 2])  # both results went through the one gate, in the plan's order
        self.assertEqual(seen["project_when_helper_answered"]["b.txt"], "base")  # the helper's answer did not touch the project
        self.assertEqual((self.repo / "a.txt").read_text() + (self.repo / "b.txt").read_text(), "local onefrom the Air")
        self.assertEqual(sorted(job["completed_task_indices"]), [0, 1])
        self.assertEqual(touched, {"a.txt", "b.txt"})
        accepted = {kw["task_number"]: kw["computer"] for kind, kw in seen["events"] if kind == "result_accepted"}
        self.assertEqual(accepted[2], "Air")
        self.assertNotEqual(accepted[1], "Air")

    def test_a_helpers_result_that_overlaps_a_local_one_is_set_aside_and_the_task_runs_again(self):
        self.behaviour = {1: self.worker_does({"shared.txt": "local"})}
        (outcome, seen) = self.run_with_helper([2], self.helper_result({"shared.txt": "from the Air", "b.txt": "b"}))
        (ok, _, paused), job = outcome
        self.assertEqual((self.repo / "shared.txt").read_text(), "local")  # nothing of the helper's was laid over it
        self.assertEqual((self.repo / "b.txt").read_text(), "base")
        self.assertEqual(job["completed_task_indices"], [0])
        self.assertIn(("result_deferred", 2), [(k, kw["task_number"]) for k, kw in seen["events"] if k == "result_deferred"])

    def test_a_helper_listed_first_does_not_beat_a_local_task_to_the_file_either(self):
        self.behaviour = {2: self.worker_does({"shared.txt": "local"})}
        (outcome, _) = self.run_with_helper([1], self.helper_result({"shared.txt": "from the Air"}))
        self.assertEqual((self.repo / "shared.txt").read_text(), "from the Air")  # plan order decides, not who answered first
        self.assertEqual(outcome[1]["completed_task_indices"], [0])

    def test_a_file_changed_in_the_project_while_the_helper_built_is_not_overwritten_by_its_result(self):
        def late():
            (self.repo / "b.txt").write_text("the person's edit")  # while the helper was working
            return self.helper_result({"b.txt": "from the Air"})
        self.behaviour = {2: self.worker_does({"a.txt": "local"})}
        (outcome, _) = self.run_with_helper([1], late)  # offered first: nothing of the wave has been committed yet
        self.assertEqual((self.repo / "b.txt").read_text(), "the person's edit")
        self.assertFalse(outcome[0][0])

    def test_a_helpers_unsafe_path_is_refused_whole_and_recorded_as_an_integration_failure(self):
        self.behaviour = {1: self.worker_does({"a.txt": "local"})}
        bad = self.helper_result({"b.txt": "ok"})
        bad["staged"]["../escaped.txt"] = bad["staged"]["b.txt"]
        (outcome, seen) = self.run_with_helper([2], bad)
        self.assertFalse(outcome[0][0])
        self.assertFalse((self.repo.parent / "escaped.txt").exists())
        self.assertEqual((self.repo / "b.txt").read_text(), "base")
        failed = [kw for k, kw in seen["events"] if k == "integration_failed"]
        self.assertEqual((failed[0]["task_number"], failed[0]["refusal"]), (2, "unsafe"))

    def test_a_stage_gives_the_helper_a_folder_of_its_own_to_keep_the_result_in(self):
        self.behaviour = {1: self.worker_does({"a.txt": "local"})}
        (_, seen) = self.run_with_helper([2], self.helper_result({"b.txt": "x"}))
        self.assertTrue(str(seen["staging"]).endswith("task-2"))

    def test_a_task_that_stops_the_job_does_not_lose_the_results_of_the_tasks_after_it(self):
        self.behaviour = {1: self.worker_does(error="the worker crashed"), 2: self.worker_does({"b.txt": "two"})}
        (ok, touched, paused), job = self.run_wave()
        self.assertEqual((ok, paused), (False, True))
        self.assertEqual(job["completed_task_indices"], [1])  # task 2 was integrated, checkpointed and counted
        self.assertEqual((self.repo / "b.txt").read_text(), "two")
        self.assertEqual(self.checkpoints, [1])
        self.assertIn((0, "failed"), self.subruns)
        self.assertIn((1, "passed"), self.subruns)
        self.assertEqual(job["status"], "human-needed")

    def test_a_task_that_fails_its_checks_leaves_the_others_standing(self):
        self.behaviour = {1: self.worker_does({"a.txt": "one"}, ok=False), 2: self.worker_does({"b.txt": "two"})}
        (ok, _, _), job = self.run_wave()
        self.assertFalse(ok)
        self.assertEqual(job["completed_task_indices"], [1])

    def test_a_file_changed_in_the_project_while_a_task_built_is_not_overwritten(self):
        def edits_meanwhile(wt):
            (self.repo / "a.txt").write_text("the person's edit")
            return self.worker_does({"a.txt": "task's version"})(wt)
        self.behaviour = {1: edits_meanwhile, 2: self.worker_does({"b.txt": "two"})}
        (ok, _, _), job = self.run_wave()
        self.assertFalse(ok)
        self.assertEqual((self.repo / "a.txt").read_text(), "the person's edit")
        self.assertEqual(job["completed_task_indices"], [1])

    def test_a_branch_that_moved_while_the_wave_built_applies_nothing(self):
        def commits_meanwhile(wt):
            (self.repo / "moved.txt").write_text("m")
            git(self.repo, "add", "-A")
            git(self.repo, "commit", "-q", "-m", "elsewhere")
            return self.worker_does({"a.txt": "one"})(wt)
        self.behaviour = {1: commits_meanwhile, 2: self.worker_does({"b.txt": "two"})}
        (ok, _, _), job = self.run_wave()
        self.assertFalse(ok)
        self.assertEqual(job["completed_task_indices"], [])
        self.assertEqual((self.repo / "a.txt").read_text() + (self.repo / "b.txt").read_text(), "basebase")

    def test_without_a_checkout_of_their_own_tasks_never_build_in_the_project_at_the_same_time(self):
        self.runner.__module__ = "something_else"  # isolation can't be set up
        active, most = [0], [0]
        lock = threading.Lock()

        def build(path, resume=False):
            with lock:
                active[0] += 1
                most[0] = max(most[0], active[0])
            time.sleep(0.05)
            with lock:
                active[0] -= 1
            return True, True, Path("s.md"), {"action": "patch"}
        self.runner.side_effect = build
        self.run_wave(count=3)
        self.assertEqual(most[0], 1)


if __name__ == "__main__":
    unittest.main()
