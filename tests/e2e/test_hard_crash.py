"""The controlling run is killed outright (SIGKILL: no cleanup runs), end to end, offline.

What must hold afterwards: nothing it started carries on without it (task workers and model processes), nothing it left behind can
change the job or the project, the job is not held by a dead run, the work that was already finished stays, and resuming builds
what is left in fresh checkouts, once.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tests.e2e.test_parallel_wave import builds, events, resume, start_project, tail  # noqa: E402
from tests.e2e.test_pipeline_offline import action, plan_job  # noqa: E402


def process_table() -> dict[int, dict]:
    out = subprocess.run(["ps", "-axo", "pid=,ppid=,pgid=,command="], capture_output=True, text=True, check=True).stdout
    table = {}
    for line in out.splitlines():
        parts = line.split(None, 3)
        if len(parts) == 4 and parts[0].isdigit():
            table[int(parts[0])] = {"ppid": int(parts[1]), "pgid": int(parts[2]), "command": parts[3]}
    return table


def descendants(table: dict[int, dict], root: int) -> set[int]:
    found, todo = set(), [root]
    while todo:
        pid = todo.pop()
        for child, info in table.items():
            if info["ppid"] == pid and child not in found:
                found.add(child)
                todo.append(child)
    return found


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:  # a zombie is gone as far as anything is concerned
        state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    except OSError:
        return True
    return bool(state) and not state.startswith("Z")


def kill_the_controlling_chain(first: subprocess.Popen, project_root: Path) -> tuple[list[int], list[int]]:
    """SIGKILL every process from the command that started the run down to (not including) the task workers: the controlling run and
    what started it. Returns (killed, the task workers and everything below them, which nothing killed)."""
    table = process_table()
    workers = [pid for pid in descendants(table, first.pid) if "--run-task-view" in table[pid]["command"]]
    chain: set[int] = set()
    for worker in workers:
        pid = table[worker]["ppid"]
        while pid and pid != 1 and pid in table:
            chain.add(pid)
            if pid == first.pid:
                break
            pid = table[pid]["ppid"]
    orphans = set(workers)
    for worker in workers:
        orphans |= descendants(table, worker)
    for pid in sorted(chain):
        os.kill(pid, signal.SIGKILL)
    return sorted(chain), sorted(orphans)


def kill_the_chain_above_the_models(first: subprocess.Popen) -> tuple[list[int], list[int]]:
    """SIGKILL the run and everything that started it, leaving only the model supervisors (and what they started) as they were."""
    table = process_table()
    supervisors = [pid for pid in descendants(table, first.pid) if "llm_supervisor.py" in table[pid]["command"]]
    chain: set[int] = {first.pid}
    for supervisor in supervisors:
        pid = table[supervisor]["ppid"]
        while pid and pid != 1 and pid in table and pid != first.pid:
            chain.add(pid)
            pid = table[pid]["ppid"]
    orphans = set(supervisors)
    for supervisor in supervisors:
        orphans |= descendants(table, supervisor)
    for pid in sorted(chain):
        os.kill(pid, signal.SIGKILL)
    return sorted(chain), sorted(orphans)


class ControllerKilledDuringAWaveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.project = p = start_project("parallel_tasks")
        (p.llm_state.parent / "hang-builds").write_text("abc")  # no build finishes by itself: only the crash can end them
        plan_job(p)
        cls.job = job = str(p.jobs()[-1])
        first = subprocess.Popen([sys.executable, "-P", "-m", "orchestrator", "script", "job_actions.py", "approve", job], cwd=p.root,
                                 env=p.env(), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
        deadline = time.time() + 60
        while len([e for e in events(p) if e["event"] == "start"]) < 3 and time.time() < deadline:
            time.sleep(0.2)
        time.sleep(1)  # the models are running inside the workers now
        cls.before = json.loads(Path(job).read_text())
        cls.head_before = p.git("rev-parse", "HEAD")
        cls.killed, cls.orphans = kill_the_controlling_chain(first, p.root)
        first.wait(timeout=30)
        cls.table_after_kill = process_table()
        cls.survivors_at = {}
        deadline = time.time() + 30
        while time.time() < deadline and any(alive(pid) for pid in cls.orphans):
            time.sleep(0.25)
        cls.still_running = [pid for pid in cls.orphans if alive(pid)]
        cls.left_alone_for = 6
        time.sleep(cls.left_alone_for)  # anything abandoned that could still reach the job would have by now
        cls.after = json.loads(Path(job).read_text())
        cls.status_after = p.git("status", "--porcelain")
        cls.head_after = p.git("rev-parse", "HEAD")
        cls.builds_before_resume = {n: builds(p, n) for n in "abc"}
        cls.ends_before_resume = [e for e in events(p) if e["event"] == "end"]
        (p.llm_state.parent / "hang-builds").unlink()
        cls.again = resume(p, job)
        cls.final = json.loads(Path(job).read_text())

    @classmethod
    def tearDownClass(cls):
        for pid in cls.orphans:  # whatever a failing run left behind must not outlive the test
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        cls.project.cleanup()

    def test_the_test_really_killed_a_controlling_run_that_had_task_workers_and_models_below_it(self):
        self.assertTrue(self.killed, "nothing was killed")
        commands = " ".join(info["command"] for pid, info in self.table_after_kill.items() if pid in self.orphans) if self.orphans else ""
        self.assertGreaterEqual(len(self.orphans), 3, f"fewer than three task workers were running: {self.orphans} {commands[:300]}")

    def test_no_task_worker_or_model_carries_on_once_the_controlling_run_is_gone(self):
        self.assertEqual(self.still_running, [], [self.table_after_kill.get(pid, {}).get("command", "")[:120] for pid in self.still_running])

    def test_no_build_got_as_far_as_finishing_so_nothing_abandoned_wrote_its_result(self):
        self.assertEqual(self.ends_before_resume, [])  # the builds were still going when they were cut off

    def test_the_abandoned_run_changed_neither_the_job_nor_the_project(self):
        self.assertEqual(self.after.get("completed_task_indices") or [], [])
        self.assertEqual(self.head_after, self.head_before)
        self.assertEqual(self.status_after.strip(), "")
        self.assertEqual(self.after.get("title"), self.before.get("title"))

    def test_the_dead_run_does_not_hold_the_job(self):
        from orchestrator import controller_lease
        self.assertIn("controller", self.after)  # nothing was left to clean it up
        self.assertIsNone(controller_lease.blocking_holder(self.after))

    def test_what_the_crash_left_behind_is_recognised_as_cut_off_and_a_finished_job_is_not(self):
        from orchestrator import job_repair
        later = time.time() + job_repair.SETTLED_AFTER
        self.assertEqual(job_repair.due(self.after, now=later)["kind"], "interrupted")
        self.assertIsNone(job_repair.due(self.final, now=later))

    def test_resuming_builds_every_unfinished_task_again_once_in_a_fresh_checkout_and_finishes_the_job(self):
        self.assertEqual(self.final["status"], "review-needed", tail(self.again))
        self.assertEqual(sorted(self.final["completed_task_indices"]), [0, 1, 2])
        self.assertEqual({n: builds(self.project, n) for n in "abc"}, {n: self.builds_before_resume[n] + 1 for n in "abc"})
        for letter in "abc":
            self.assertEqual(self.project.git("show", f"{self.final['branch']}:docs/notes-{letter}.md").count("written."), 1)
        self.assertNotIn("controller", self.final)

    def test_the_resume_says_it_took_over_from_a_run_that_did_not_finish_and_is_not_refused(self):
        self.assertNotIn("already being run", self.again.stdout, tail(self.again))
        self.assertIn("ownership_acquired", self.again.stdout)


class ControllerKilledAfterSomeTasksFinishedTests(unittest.TestCase):
    """Tasks A and C are finished and committed; B is being built when the controlling run is killed. What was finished stays, the
    model working on B does not carry on, and picking the job up again builds B once, from a fresh start."""

    @classmethod
    def setUpClass(cls):
        cls.project = p = start_project("parallel_tasks,parallel_b_stops")
        plan_job(p)
        action(p, "approve")  # A and C are built and committed; B stopped for want of an answer
        cls.job = job = str(p.jobs()[-1])
        cls.finished = json.loads(Path(job).read_text())
        cls.branch_head = p.git("rev-parse", cls.finished["branch"])
        (p.llm_state.parent / "allow-b").write_text("")
        (p.llm_state.parent / "hang-builds").write_text("b")
        first = subprocess.Popen([sys.executable, "-P", "-m", "orchestrator", "script", "worker_run.py", job, "--resume"], cwd=p.root,
                                 env=p.env(), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
        deadline = time.time() + 60
        while builds(p, "b") < 2 and time.time() < deadline:
            time.sleep(0.2)
        time.sleep(1)
        cls.killed, cls.orphans = kill_the_chain_above_the_models(first)
        first.wait(timeout=30)
        deadline = time.time() + 30
        while time.time() < deadline and any(alive(pid) for pid in cls.orphans):
            time.sleep(0.25)
        cls.still_running = [pid for pid in cls.orphans if alive(pid)]
        time.sleep(3)
        cls.after_crash = json.loads(Path(job).read_text())
        cls.branch_head_after_crash = p.git("rev-parse", cls.finished["branch"])
        cls.ends_before_resume = [e for e in events(p) if e["event"] == "end" and e["task"] == "b"]
        (p.llm_state.parent / "hang-builds").unlink()
        cls.again = resume(p, job)
        cls.final = json.loads(Path(job).read_text())

    @classmethod
    def tearDownClass(cls):
        for pid in cls.orphans:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        cls.project.cleanup()

    def test_the_crash_happened_while_a_model_was_building_the_remaining_task(self):
        self.assertTrue(self.killed)
        self.assertTrue(self.orphans, "no model process was running when the run was killed")
        self.assertEqual(self.ends_before_resume, [])

    def test_the_model_does_not_carry_on_without_its_run(self):
        self.assertEqual(self.still_running, [])

    def test_the_finished_tasks_and_their_commits_were_not_touched_by_the_crash(self):
        self.assertEqual(sorted(self.after_crash["completed_task_indices"]), [0, 2])
        self.assertEqual(self.after_crash["task_commits"], self.finished["task_commits"])
        self.assertEqual(self.branch_head_after_crash, self.branch_head)

    def test_resuming_builds_only_the_unfinished_task_fresh_and_keeps_the_finished_commits(self):
        self.assertEqual(self.final["status"], "review-needed", tail(self.again))
        self.assertEqual(sorted(self.final["completed_task_indices"]), [0, 1, 2])
        for index in ("0", "2"):
            self.assertEqual(self.final["task_commits"][index], self.finished["task_commits"][index])
        self.assertEqual({n: builds(self.project, n) for n in "abc"}, {"a": 1, "b": 3, "c": 1})  # B: stopped, cut off, built
        for letter in "abc":
            self.assertEqual(self.project.git("show", f"{self.final['branch']}:docs/notes-{letter}.md").count("written."), 1)


if __name__ == "__main__":
    unittest.main()
