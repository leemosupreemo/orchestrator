"""One controlling run per job: the lease it holds, task runs that sit beside it, and the writes of a controller that lost the job."""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from orchestrator import controller_lease as lease, job_runs

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "orchestrator" / "scripts"))
import worker_run as worker  # noqa: E402

ME, OTHER = "this-mac", "other-mac"


class LeaseTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp()) / "jobs"
        self.dir.mkdir()
        self.path = self.dir / "j1.json"
        self.write({"job_id": "j1", "status": "scheduled", "owner_epoch": 3})

    def write(self, data):
        self.path.write_text(json.dumps(data))

    def read(self):
        return json.loads(self.path.read_text())

    def take(self, run, machine=ME, pid=1234, now=1000.0):
        with mock.patch.object(lease, "_pid_alive", return_value=True):
            return lease.acquire(self.path, run, machine=machine, pid=pid, now=now)

    def test_the_first_start_takes_the_lease_and_records_who_holds_it(self):
        got = self.take("run-a")
        self.assertTrue(got["acquired"])
        self.assertEqual(self.read()["controller"], {"run_id": "run-a", "machine": ME, "pid": 1234, "owner_epoch": 3,
                                                      "started_at": 1000.0, "heartbeat_at": 1000.0})

    def test_a_second_start_while_the_first_lives_is_refused_and_names_the_first(self):
        self.take("run-a")
        got = self.take("run-b", pid=999)
        self.assertEqual((got["acquired"], got["reason"], got["holder"]["run_id"]), (False, "running", "run-a"))
        self.assertEqual(self.read()["controller"]["run_id"], "run-a")  # still the first

    def test_asking_again_with_the_same_run_keeps_the_lease(self):
        self.take("run-a")
        self.assertTrue(self.take("run-a", now=1050.0)["acquired"])
        self.assertEqual(self.read()["controller"]["heartbeat_at"], 1050.0)

    def test_two_starts_at_once_give_exactly_one_controller(self):
        results = []
        barrier = threading.Barrier(8)

        def start(n):
            barrier.wait()
            results.append(lease.acquire(self.path, f"run-{n}", machine=ME, pid=100 + n, now=1000.0)["acquired"])
        with mock.patch.object(lease, "_pid_alive", return_value=True):  # patched once: the threads must not race the patch itself
            threads = [threading.Thread(target=start, args=(n,)) for n in range(8)]
            [t.start() for t in threads]
            [t.join() for t in threads]
        self.assertEqual(results.count(True), 1)

    def test_a_lease_whose_process_died_is_taken_over(self):
        self.take("run-a")
        with mock.patch.object(lease, "_pid_alive", return_value=False):
            got = lease.acquire(self.path, "run-b", machine=ME, pid=5, now=1001.0)
        self.assertTrue(got["acquired"])
        self.assertEqual(self.read()["controller"]["run_id"], "run-b")

    def test_hard_killed_controller_can_be_taken_over_without_its_cleanup(self):
        import os
        import signal
        import subprocess

        code = ("import os, sys, time\n"
                "from pathlib import Path\n"
                "from orchestrator import controller_lease as lease\n"
                "result = lease.acquire(Path(sys.argv[1]), 'crashed', machine=sys.argv[2], pid=os.getpid())\n"
                "print('ready' if result['acquired'] else 'refused', flush=True)\n"
                "time.sleep(60)\n")
        proc = subprocess.Popen([sys.executable, "-c", code, str(self.path), ME], cwd=ROOT,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            self.assertEqual(proc.stdout.readline().strip(), "ready")
            self.assertEqual(self.read()["controller"]["pid"], proc.pid)
            os.kill(proc.pid, signal.SIGKILL)
            proc.wait(timeout=10)
            self.assertEqual(self.read()["controller"]["run_id"], "crashed")
            result = lease.acquire(self.path, "recovery", machine=ME, pid=os.getpid())
            self.assertTrue(result["acquired"], result)
            self.assertEqual(self.read()["controller"]["run_id"], "recovery")
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.communicate(timeout=10)

    def test_another_computers_lease_holds_while_it_beats_and_lapses_when_it_stops(self):
        self.take("run-a", machine=OTHER, now=1000.0)
        fresh = lease.acquire(self.path, "run-b", machine=ME, pid=5, now=1000.0 + lease.STALE_AFTER - 1)
        self.assertEqual((fresh["acquired"], fresh["reason"]), (False, "running"))
        stale = lease.acquire(self.path, "run-b", machine=ME, pid=5, now=1000.0 + lease.STALE_AFTER + 1)
        self.assertTrue(stale["acquired"])

    def test_continuing_the_job_here_takes_it_from_the_old_controller(self):
        self.take("run-a", machine=OTHER)
        self.write({**self.read(), "owner_epoch": 4})  # Continue here raised the ownership number
        got = self.take("run-b")
        self.assertTrue(got["acquired"])
        self.assertEqual(got["took_over"]["run_id"], "run-a")
        self.assertEqual(self.read()["controller"]["owner_epoch"], 4)

    def test_a_copy_that_was_continued_elsewhere_cannot_start_even_if_the_lease_is_old(self):
        self.take("run-a", machine=OTHER, now=1.0)
        self.write({**self.read(), "controller": {**self.read()["controller"], "owner_epoch": 5}})
        got = self.take("run-b", now=99999.0)
        self.assertEqual((got["acquired"], got["reason"]), (False, "superseded"))

    def test_a_job_that_moved_is_never_started_here(self):
        self.write({**self.read(), "moved_to": "MacBook Air"})
        self.assertEqual(self.take("run-a")["reason"], "moved")
        self.assertNotIn("controller", self.read())

    def test_giving_up_frees_the_job_only_for_the_run_that_holds_it(self):
        self.take("run-a")
        lease.release(self.path, "run-z")
        self.assertIn("controller", self.read())
        lease.release(self.path, "run-a")
        self.assertNotIn("controller", self.read())

    def test_a_controller_that_lost_the_job_finds_out_when_it_beats(self):
        self.take("run-a")
        self.assertTrue(lease.beat(self.path, "run-a", now=1010.0))
        self.write({**self.read(), "controller": {**self.read()["controller"], "run_id": "run-b"}})
        self.assertFalse(lease.beat(self.path, "run-a", now=1020.0))

    def test_a_new_start_is_blocked_only_by_a_live_lease_of_the_jobs_current_ownership(self):
        job = {"owner_epoch": 3, "controller": {"run_id": "a", "machine": OTHER, "pid": 1, "owner_epoch": 3, "heartbeat_at": 1000.0}}
        self.assertIsNotNone(lease.blocking_holder(job, ME, now=1010.0))
        self.assertIsNone(lease.blocking_holder(job, ME, now=1000.0 + lease.STALE_AFTER + 1))
        self.assertIsNone(lease.blocking_holder({**job, "owner_epoch": 4}, ME, now=1010.0))  # taken over since
        self.assertIsNone(lease.blocking_holder({"owner_epoch": 3}, ME, now=1010.0))


class ControllingTests(unittest.TestCase):
    def setUp(self):
        lease.HELD.clear()
        self.addCleanup(lease.HELD.clear)
        self.dir = Path(tempfile.mkdtemp()) / "jobs"
        self.dir.mkdir()
        self.path = self.dir / "j1.json"
        self.path.write_text(json.dumps({"job_id": "j1", "owner_epoch": 1}))

    def read(self):
        return json.loads(self.path.read_text())

    def test_the_lease_is_held_for_the_run_and_given_up_after(self):
        with lease.controlling(self.path, say=lambda t: None) as started:
            self.assertTrue(started)
            self.assertEqual(self.read()["controller"]["pid"], __import__("os").getpid())
            with lease.controlling(self.path, say=lambda t: None) as again:  # a worker resuming itself
                self.assertTrue(again)
            self.assertIn("controller", self.read())  # the inner one gave nothing up
        self.assertNotIn("controller", self.read())
        self.assertEqual(lease.HELD, {})

    def test_a_start_against_a_live_controller_says_so_and_runs_nothing(self):
        self.path.write_text(json.dumps({"job_id": "j1", "owner_epoch": 1, "controller": {
            "run_id": "run-a", "machine": "other-mac", "pid": 1, "owner_epoch": 1, "heartbeat_at": __import__("time").time()}}))
        said = []
        with lease.controlling(self.path, say=said.append) as started:
            self.assertFalse(started)
        self.assertIn("already being run (run run-a on other-mac)", said[0])
        self.assertEqual(self.read()["controller"]["run_id"], "run-a")

    def test_an_unreadable_job_is_not_started(self):
        self.path.write_text("{ not json")
        said = []
        with lease.controlling(self.path, say=said.append) as started:
            self.assertFalse(started)
        self.assertIn("couldn't be read", said[0])

    def test_execute_job_does_nothing_for_a_job_someone_else_controls(self):
        self.path.write_text(json.dumps({"job_id": "j1", "owner_epoch": 1, "controller": {
            "run_id": "run-a", "machine": "other-mac", "pid": 1, "owner_epoch": 1, "heartbeat_at": __import__("time").time()}}))
        with mock.patch.object(worker, "_execute_job") as body:
            worker.execute_job(self.path)
        body.assert_not_called()

    def test_a_controller_that_was_taken_over_stops_writing_to_the_job(self):
        with lease.controlling(self.path, say=lambda t: None):
            data = self.read()
            worker.write_json(self.path, {**data, "title": "mine"})  # holding the lease: allowed
            self.path.write_text(json.dumps({**self.read(), "controller": {**data["controller"], "run_id": "run-b"}}))
            with self.assertRaises(worker.OwnershipTransferredError):
                worker.write_json(self.path, {**data, "title": "stale"})
        self.assertNotEqual(self.read().get("title"), "stale")

    def test_a_second_start_is_turned_away_before_it_waits_for_the_project_folder(self):
        import os
        import time
        self.path.write_text(json.dumps({"job_id": "job-1", "owner_epoch": 1, "controller": {
            "run_id": "run-a", "machine": lease.machine_name(), "pid": os.getpid(), "owner_epoch": 1, "heartbeat_at": time.time()}}))
        before = self.path.read_text()
        with mock.patch.object(worker, "hold_project_folder", side_effect=AssertionError("it queued for the folder")), \
             mock.patch.object(worker, "execute_job", side_effect=AssertionError("it ran the job")), \
             mock.patch("builtins.print") as said:
            code = worker.run_local(self.path, resume=True)
        self.assertEqual(code, 2)
        lines = [str(c.args[0]) for c in said.call_args_list]
        self.assertIn("already being run", " ".join(lines))
        from orchestrator import run_events
        event = next(run_events.parse(t) for t in lines if run_events.parse(t))
        self.assertEqual((event["event"], event["reason"], event["holder_run_id"]), ("ownership_refused", "running", "run-a"))
        self.assertEqual(self.path.read_text(), before)  # the running job's record was not written over

    def test_a_run_that_already_holds_the_lease_is_not_turned_away_by_it(self):
        import os
        import time
        self.path.write_text(json.dumps({"job_id": "job-1", "owner_epoch": 1, "controller": {
            "run_id": "run-a", "machine": lease.machine_name(), "pid": os.getpid(), "owner_epoch": 1, "heartbeat_at": time.time()}}))
        with mock.patch.dict(lease.HELD, {"run_id": "run-a"}), mock.patch.object(worker, "own_worktree", return_value=(None, None)), \
             mock.patch.object(worker, "hold_project_folder", side_effect=RuntimeError("got past the lease check")):
            with self.assertRaises(RuntimeError):
                worker.run_local(self.path)


class RunTypeTests(unittest.TestCase):
    def setUp(self):
        self.rt = Path(tempfile.mkdtemp())

    def runs(self, live):
        return job_runs.for_job(self.rt, "job-1", live, now=1000.0)

    def live(self, rid, action="execute", **extra):
        return {"id": rid, "job": "job-1", "action": action, "running": True, "pid": None, "started": 900.0, **extra}

    def test_task_runs_beside_a_controller_never_stand_in_for_it(self):
        runs = self.runs([self.live("ctl", started=800.0), self.live("1-wave-t1", started=900.0, run_type="task", parent_run_id="ctl"),
                          self.live("2-wave-t2", started=910.0, run_type="task", parent_run_id="ctl")])
        rel = job_runs.relationship(runs, {})
        self.assertEqual((rel["active"]["id"], rel["count"], rel["single"], rel["tasks_active"]), ("ctl", 1, True, 2))

    def test_runs_recorded_before_the_type_existed_are_told_apart_by_their_ids(self):
        types = {r["id"]: r["run_type"] for r in self.runs([self.live("ctl"), self.live("17-wave-t3"), self.live("p", action="web_preview")])}
        self.assertEqual(types, {"ctl": "controller", "17-wave-t3": "task", "p": "side"})

    def test_the_type_parent_and_tasks_are_recorded_and_travel_with_the_run(self):
        run = {"id": "5-wave-t1", "job": "job-1", "action": "execute", "run_type": "task", "parent_run_id": "ctl", "task_ids": ["a" * 32]}
        job_runs.record(self.rt, run)
        saved = job_runs.recorded(self.rt, "job-1")[0]
        self.assertEqual((saved["run_type"], saved["parent_run_id"], saved["task_ids"]), ("task", "ctl", ["a" * 32]))
        synced = job_runs.export_for_sync(self.rt, "job-1")[0]
        self.assertEqual((synced["run_type"], synced["parent_run_id"]), ("task", "ctl"))

    def test_the_jobs_wave_records_its_task_runs_as_task_runs_of_the_controlling_run(self):
        sub = []
        with mock.patch.object(job_runs, "record", side_effect=lambda rt, s: sub.append(s)), \
             mock.patch.dict("os.environ", {"ORCHESTRATOR_RUN_ID": "ctl"}), \
             mock.patch.object(worker, "PROJECT_CONFIG", mock.Mock(runtime_dir=self.rt)):
            worker._record_parallel_subrun({"job_id": "job-1"}, "9-wave-t2", {"title": "T", "run_history_id": "b" * 32}, 1, 5.0, running=True)
        self.assertEqual((sub[0]["run_type"], sub[0]["parent_run_id"], sub[0]["task_ids"]), ("task", "ctl", ["b" * 32]))


if __name__ == "__main__":
    unittest.main()
