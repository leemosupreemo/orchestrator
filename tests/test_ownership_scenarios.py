"""The ownership scenarios of the reliability initiative, one test each, through the real pieces: the lease on a job file, two
computers sharing jobs through a bare repository, the parallel wave, and a helper computer's task worker.

What these establish, and what they cannot: a heartbeat that has gone quiet is evidence that a run may be gone, never proof. The
lease is atomic on one computer only; between computers a takeover is refused while the other was recently heard from, and a
computer that was cut off is stopped from changing the job or integrating results when it next looks, not at the instant of the
takeover (see docs/workflow-reliability-testing.md, "Known limitations").
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from orchestrator import controller_lease as lease, private_files, remote_tasks, verification_candidate as candidate

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "orchestrator" / "scripts"))
import worker_run  # noqa: E402
from tests import test_remote_tasks as remote_tests, test_wave_integration as wave_tests  # noqa: E402
from tests.test_job_sync import TwoComputers  # noqa: E402
from tests.test_verification_candidate import git  # noqa: E402

LIVE_PID = os.getppid()


def other_computers_lease(run_id="run-far", machine="far-mac", epoch=2, beat_age=10.0):
    return {"run_id": run_id, "machine": machine, "pid": 4242, "owner_epoch": epoch, "started_at": time.time() - 300,
            "heartbeat_at": time.time() - beat_age}


class OneJobFile(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.dir, ignore_errors=True))
        self.path = self.dir / "j1.json"

    def write(self, **fields):
        self.path.write_text(json.dumps({"job_id": "j1", "status": "executing", "owner_epoch": 2, **fields}))

    def read(self):
        return json.loads(self.path.read_text())

    def unchanged(self, before):
        self.assertEqual(self.read(), before)  # (a refused start may rewrite the file with the same content)

    def say(self):
        spoken: list[str] = []
        return spoken, spoken.append


class ARefusedStartWritesNothingTests(OneJobFile):
    """Found by the two-computer trial: two Continues at the same instant, and the one that was refused wrote the job file back from
    what it had just read, which could overwrite what the winner saved in between. A refusal must not touch the file at all."""

    def snapshot(self):
        info = self.path.stat()
        return self.path.read_bytes(), info.st_ino, info.st_mtime_ns

    def assert_untouched(self, act):
        before = self.snapshot()
        time.sleep(0.02)
        act()
        self.assertEqual(self.snapshot(), before, "the file was rewritten")
        self.assertEqual([p.name for p in self.dir.iterdir() if p.name.startswith(".j1.json-")], [])

    def test_every_kind_of_refusal_leaves_the_file_exactly_as_it_was(self):
        cases = {
            "running": dict(controller=other_computers_lease(beat_age=5)),
            "superseded": dict(owner_epoch=1, controller=other_computers_lease(epoch=3, beat_age=5)),
            "moved": dict(moved_to="far-mac"),
            "unreadable": dict(controller={"run_id": "x"}),
        }
        for reason, fields in cases.items():
            with self.subTest(reason):
                self.write(**fields)
                got = {}
                self.assert_untouched(lambda: got.update(lease.acquire(self.path, "run-near", machine="near-mac", pid=LIVE_PID)))
                self.assertEqual((got["acquired"], got["reason"]), (False, reason))

    def test_a_process_the_owner_started_leaves_the_file_exactly_as_it_was(self):
        self.write(controller={"run_id": "run-a", "machine": "near-mac", "pid": LIVE_PID, "owner_epoch": 2,
                               "started_at": time.time(), "heartbeat_at": time.time()})
        got = {}
        self.assert_untouched(lambda: got.update(lease.acquire(self.path, "run-a", machine="near-mac", pid=os.getpid())))
        self.assertTrue(got["inherited"])

    def test_giving_up_or_refreshing_a_lease_one_does_not_hold_writes_nothing(self):
        self.write(controller=other_computers_lease(beat_age=5))
        self.assert_untouched(lambda: lease.release(self.path, "run-near"))
        self.assert_untouched(lambda: self.assertFalse(lease.beat(self.path, "run-near")))

    def test_nothing_is_created_for_a_job_that_is_not_there(self):
        gone = self.dir / "gone.json"
        with self.assertRaises(FileNotFoundError):
            lease.beat(gone, "run-near")
        self.assertFalse(gone.exists())


class WatchingTheOwnerEndsWithTheWorkTests(OneJobFile):
    def test_the_watcher_stops_when_the_work_under_the_owners_lease_is_over(self):
        """Found by the full suite: a watcher that outlived its block read a later test's patched process calls as "the owner is gone" and
        ended the whole test runner. In a long-lived process (the UI server) it would have ended the server when the owner did."""
        self.write(controller={"run_id": "run-a", "machine": lease.machine_name(), "pid": LIVE_PID, "owner_epoch": 2,
                               "started_at": time.time(), "heartbeat_at": time.time()})
        with mock.patch.dict(os.environ, {lease.LEASE_ENV: "run-a"}), mock.patch.object(lease, "_started_by", return_value=True), \
                mock.patch.object(lease, "end_with_owner") as watching, mock.patch.dict(lease.HELD, clear=True):
            with lease.controlling(self.path, say=lambda text: None) as held:
                self.assertTrue(held)
                watching.assert_called_once_with(LIVE_PID)
                watching.return_value.stop.assert_not_called()
            watching.return_value.stop.assert_called_once_with()

    def test_an_owner_that_did_not_start_this_process_is_not_watched(self):
        self.write(controller={"run_id": "run-a", "machine": lease.machine_name(), "pid": LIVE_PID, "owner_epoch": 2,
                               "started_at": time.time(), "heartbeat_at": time.time()})
        with mock.patch.dict(os.environ, {lease.LEASE_ENV: "run-a"}), mock.patch.object(lease, "_started_by", return_value=False), \
                mock.patch.object(lease, "end_with_owner") as watching, mock.patch.dict(lease.HELD, clear=True):
            with lease.controlling(self.path, say=lambda text: None):
                pass
        watching.assert_not_called()


class TwoComputersContinueTests(OneJobFile):
    def test_a_second_computer_is_refused_while_the_first_has_a_fresh_heartbeat_and_nothing_is_written(self):
        self.write(controller=other_computers_lease(beat_age=5))
        before = self.read()
        got = lease.acquire(self.path, "run-near", machine="near-mac", pid=LIVE_PID)
        self.assertEqual((got["acquired"], got["reason"], got["holder"]["machine"]), (False, "running", "far-mac"))
        self.unchanged(before)

    def test_even_just_inside_the_staleness_limit_it_is_still_refused(self):
        self.write(controller=other_computers_lease(beat_age=lease.STALE_AFTER - 5))
        self.assertEqual(lease.acquire(self.path, "run-near", machine="near-mac", pid=LIVE_PID)["reason"], "running")

    def test_continuing_it_where_the_other_copy_is_newer_is_refused_even_with_no_live_lease(self):
        self.write(owner_epoch=2)
        self.assertTrue(lease.acquire(self.path, "run-new", machine="near-mac", pid=LIVE_PID)["acquired"])
        self.write(owner_epoch=3, controller=other_computers_lease(epoch=3, beat_age=1000))
        got = lease.acquire(self.path, "run-old", machine="near-mac", pid=LIVE_PID)  # a copy at epoch 3 holds it; this one is 3 too
        self.assertTrue(got["acquired"])  # an old lease of the job's own number is stale, not a block
        self.write(owner_epoch=2, controller=other_computers_lease(epoch=3, beat_age=1000))
        self.assertEqual(lease.acquire(self.path, "run-older", machine="near-mac", pid=LIVE_PID)["reason"], "superseded")


class UnreadableOwnershipFailsConservativelyTests(OneJobFile):
    JUNK = ("a string", 7, ["run"], {"machine": "far-mac"}, {"run_id": "r"}, {"run_id": "r", "machine": "far-mac", "heartbeat_at": "soon"},
            {"run_id": "r", "machine": "far-mac", "heartbeat_at": None}, {"run_id": "r", "machine": lease.machine_name(), "pid": "x"})

    def test_a_damaged_lease_is_not_taken_over_and_the_job_is_left_alone(self):
        for junk in self.JUNK:
            with self.subTest(junk=junk):
                self.write(controller=junk)
                before = self.read()
                got = lease.acquire(self.path, "run-new", machine="near-mac", pid=LIVE_PID)
                self.assertEqual((got["acquired"], got.get("reason")), (False, "unreadable"))
                self.unchanged(before)

    def test_the_refusal_says_what_is_wrong_and_what_to_do(self):
        self.write(controller="damaged")
        spoken, say = self.say()
        with lease.controlling(self.path, say=say) as held:
            self.assertFalse(held)
        self.assertTrue(any("damaged" in line and 'remove its "controller" entry' in line for line in spoken), spoken)

    def test_a_damaged_lease_of_a_lower_ownership_number_does_not_block_a_deliberate_takeover(self):
        self.write(owner_epoch=3, controller={"run_id": "r", "owner_epoch": 2})  # continued here since: the old one has no authority
        self.assertTrue(lease.acquire(self.path, "run-new", machine="near-mac", pid=LIVE_PID)["acquired"])

    def test_a_job_whose_lease_is_simply_absent_starts_normally(self):
        self.write()
        self.assertTrue(lease.acquire(self.path, "run-new", machine="near-mac", pid=LIVE_PID)["acquired"])

    def test_shared_ownership_information_that_cannot_be_read_stops_a_takeover(self):
        for junk in ("x", 5, {}, {"machine": "far-mac"}, {"machine": "far-mac", "run_id": "r", "at": "never"}):
            self.assertIsNotNone(lease.takeover_conflict({"controlled_by": junk}, machine="near-mac"), junk)


class StaleHeartbeatIsNotProofOfTerminationTests(OneJobFile):
    def test_a_silent_run_is_replaced_but_only_ever_called_abandoned_never_stopped(self):
        self.write(controller=other_computers_lease(beat_age=lease.STALE_AFTER + 60))
        spoken, say = self.say()
        with lease.controlling(self.path, say=say) as held:
            self.assertTrue(held)
            mine = lease.HELD["run_id"]
        text = " ".join(spoken)
        self.assertIn("treated as abandoned", text)
        self.assertIn("not confirmation that it stopped", text)
        self.assertIn("cut off from this job", text)
        for claim in ("has stopped", "was stopped", "terminated", "is dead", "has ended", "no longer running"):
            self.assertNotIn(claim, text)
        self.assertNotEqual(mine, "run-far")

    def test_the_event_names_the_run_that_was_presumed_abandoned(self):
        from orchestrator import run_events
        self.write(controller=other_computers_lease(beat_age=lease.STALE_AFTER + 60))
        with mock.patch.object(run_events, "emit") as emitted, lease.controlling(self.path, say=lambda t: None):
            pass
        acquired = next(kw for args, kw in emitted.call_args_list if args[0] == "ownership_acquired")
        self.assertEqual((acquired["presumed_abandoned_run_id"], acquired["presumed_abandoned_machine"]), ("run-far", "far-mac"))

    def test_the_original_run_still_working_is_cut_off_when_it_next_looks(self):
        self.write(controller=other_computers_lease(run_id="run-far", beat_age=lease.STALE_AFTER + 60))
        got = lease.acquire(self.path, "run-new", machine="near-mac", pid=LIVE_PID)
        self.assertTrue(got["acquired"])
        self.assertFalse(lease.beat(self.path, "run-far"))  # its heartbeat finds the lease gone
        self.assertIsNotNone(lease.superseded(self.read(), "run-far"))  # and its writes to the job are refused
        jobs = self.dir / "jobs"
        jobs.mkdir(exist_ok=True)
        (jobs / "j1.json").write_text(self.path.read_text())
        with mock.patch.dict(lease.HELD, {"run_id": "run-far"}), self.assertRaises(worker_run.OwnershipTransferredError):
            worker_run.write_json(jobs / "j1.json", {"job_id": "j1", "owner_epoch": 2, "status": "executing"})


class ProcessesStartedByARunEndWithItTests(unittest.TestCase):
    CHILD = ("import pathlib, sys, time; sys.path.insert(0, %r)\n"
             "from orchestrator import controller_lease\n"
             "controller_lease.end_with_parent(poll=0.1)\n"
             "pathlib.Path(sys.argv[1]).write_text(str(__import__('os').getpid()))\n"
             "time.sleep(60)\n") % str(ROOT)

    def start_chain(self, keep_parent_alive):
        import subprocess
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(folder, ignore_errors=True))
        pid_file = folder / "child.pid"
        parent_code = ("import subprocess, sys, time\n"
                       "subprocess.Popen([sys.executable, '-c', sys.argv[1], sys.argv[2]])\n"
                       "time.sleep(%s)\n") % ("30" if keep_parent_alive else "1.5")
        parent = subprocess.Popen([sys.executable, "-c", parent_code, self.CHILD, str(pid_file)])
        self.addCleanup(lambda: parent.poll() is None and parent.kill())
        deadline = time.time() + 15
        while not pid_file.exists() and time.time() < deadline:
            time.sleep(0.05)
        self.assertTrue(pid_file.exists(), "the child did not start")
        child = int(pid_file.read_text())
        self.addCleanup(lambda: self.kill(child))
        return parent, child

    @staticmethod
    def kill(pid):
        try:
            os.kill(pid, 9)
        except OSError:
            pass

    @staticmethod
    def running(pid):
        import subprocess
        state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
        return bool(state) and not state.startswith("Z")

    def test_a_task_process_ends_soon_after_the_run_that_started_it_is_gone(self):
        parent, child = self.start_chain(keep_parent_alive=False)
        self.assertTrue(self.running(child))
        parent.wait(timeout=15)  # the run exits (or is killed) while the task is still working
        deadline = time.time() + 10
        while self.running(child) and time.time() < deadline:
            time.sleep(0.1)
        self.assertFalse(self.running(child), "the task carried on without its run")

    def test_a_scheduler_ends_when_the_run_that_holds_the_lease_is_killed(self):
        """The trial's finding: killing only the process that holds the lease (the command the run was started with) left the scheduler
        it started running on, as an owner-less controller that nothing renewed, still driving tasks and helpers."""
        import json, subprocess
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(folder, ignore_errors=True))
        job = folder / "job.json"
        job.write_text(json.dumps({"job_id": "job", "status": "executing", "owner_epoch": 1}))
        pid_file = folder / "scheduler.pid"
        scheduler = ("import os, pathlib, sys, time; sys.path.insert(0, %r)\n"
                     "from orchestrator import controller_lease as c\n"
                     "with c.controlling(pathlib.Path(sys.argv[1]), say=print) as held:\n"
                     "    assert held\n"
                     "    pathlib.Path(sys.argv[2]).write_text(str(os.getpid()))\n"
                     "    time.sleep(60)\n") % str(ROOT)
        owner = ("import subprocess, sys, time; sys.path.insert(0, %r)\n"
                 "from orchestrator import controller_lease as c\n"
                 "import pathlib\n"
                 "with c.controlling(pathlib.Path(sys.argv[1]), say=print) as held:\n"
                 "    assert held\n"
                 "    subprocess.Popen([sys.executable, '-c', sys.argv[3], sys.argv[1], sys.argv[2]])\n"
                 "    time.sleep(60)\n") % str(ROOT)
        run = subprocess.Popen([sys.executable, "-c", owner, str(job), str(pid_file), scheduler])
        self.addCleanup(lambda: run.poll() is None and run.kill())
        deadline = time.time() + 20
        while not pid_file.exists() and time.time() < deadline:
            time.sleep(0.05)
        self.assertTrue(pid_file.exists(), "the scheduler did not start under the run's lease")
        child = int(pid_file.read_text())
        self.addCleanup(lambda: self.kill(child))
        self.assertTrue(self.running(child))
        time.sleep(1.5)
        self.assertTrue(self.running(child), "ended while the run that holds the lease was still alive")
        run.kill()
        run.wait(timeout=15)
        deadline = time.time() + 10
        while self.running(child) and time.time() < deadline:
            time.sleep(0.1)
        self.assertFalse(self.running(child), "the scheduler carried on after the run that holds its lease was killed")

    def test_a_replaced_ps_never_ends_the_process(self):
        """Found by the full suite: a test that replaces subprocess.run made a leftover watcher read "no answer" as "the owner is gone"
        and exit the whole test runner."""
        with mock.patch("subprocess.run", return_value=mock.MagicMock(stdout=mock.MagicMock())):
            self.assertFalse(lease._gone(os.getpid()))
            self.assertFalse(lease._started_by(os.getpid()))

    def test_a_watcher_stopped_while_it_is_checking_never_acts(self):
        """The race a review found: the work ends and stop() is called while the watcher is inside its check; when the check then says
        "gone" the watcher must not act (the consequence is ending the UI server or the test runner)."""
        import threading
        inside, release, acted = threading.Event(), threading.Event(), threading.Event()

        def slow_check():
            inside.set()
            release.wait(10)
            return True  # the owner is gone, as far as the check can tell

        watcher = lease._end_when(slow_check, 0.01, acted.set, "race-test")
        self.assertTrue(inside.wait(10), "the watcher never started its check")
        watcher.stop()  # the work under the lease is over, while the check is still running
        release.set()
        watcher.join(10)
        self.assertFalse(watcher.is_alive())
        self.assertFalse(acted.is_set(), "a stopped watcher acted")

    def test_a_watcher_that_was_not_stopped_does_act(self):
        import threading
        acted = threading.Event()
        watcher = lease._end_when(lambda: True, 0.01, acted.set, "acts-test")
        self.assertTrue(acted.wait(10))
        watcher.join(10)

    def test_it_is_left_alone_while_the_run_lives(self):
        parent, child = self.start_chain(keep_parent_alive=True)
        time.sleep(1.5)
        self.assertTrue(self.running(child))


class OwnershipTransferTests(TwoComputers):
    def test_the_new_owners_job_is_not_overwritten_by_the_old_computers_snapshot_when_it_reconnects(self):
        from orchestrator.web.server import import_remote_job
        self.job("studio")
        self.sync("studio")
        import_remote_job(self.root["laptop"], {"job": self.remote_entry(), "source_machine_name": "Studio"})
        laptop_job = self.read_job("laptop")[0]
        self.assertEqual(laptop_job["owner_epoch"], 2)
        path = self.root["laptop"] / ".orchestrator" / "jobs" / "job-1.json"
        private_files.update_json(path, lambda job: {**job, "title": "Edited by the new owner", "status": "executing"})
        after_edit = path.read_text()
        import_remote_job(self.root["laptop"], {"job": self.remote_entry(), "source_machine_name": "Studio"})  # the old snapshot again
        self.assertEqual(path.read_text(), after_edit)

    def test_the_old_computer_is_told_the_job_moved_and_never_runs_it(self):
        from orchestrator.web.server import import_remote_job
        self.job("studio")
        self.sync("studio")
        import_remote_job(self.root["laptop"], {"job": self.remote_entry(), "source_machine_name": "Studio"})
        self.sync("laptop")
        self.sync("studio")
        old = self.read_job("studio")[0]
        self.assertTrue(old.get("moved_to"), old)
        path = self.root["studio"] / ".orchestrator" / "jobs" / "job-1.json"
        self.assertEqual(lease.acquire(path, "run-old", machine="studio-mac", pid=LIVE_PID)["reason"], "moved")


class ReconnectedControllerCannotIntegrateTests(unittest.TestCase):
    """A controller that was cut off while its tasks built (its machine dropped off, another took the job) comes back with finished
    results in hand. Nothing more of them may go into the project or the job."""
    setUp = wave_tests.WaveTests.setUp
    note_subrun = wave_tests.WaveTests.note_subrun
    worker_does = wave_tests.WaveTests.worker_does

    def run_controlled_wave(self, takeover_after_checkpoint=None, takeover_before_any=False, count=2):
        tasks = [{"title": f"Task {n}", "description": "d", "acceptance_criteria": ["ac"], "likely_files": [f"f{n}.txt"]} for n in range(1, count + 1)]
        job = {"job_id": "j", "title": "J", "status": "executing", "branch_mode": "new", "owner_epoch": 1,
               "plan": {"tasks": tasks, "test_cases": []}, "completed_task_indices": []}
        wave_tests.job_runs.ensure_task_ids(tasks)
        path = self.jobs / "j.json"
        path.write_text(json.dumps(job))

        def take_over():
            private_files.update_json(path, lambda on_disk: {**on_disk, "controller": other_computers_lease(epoch=1, beat_age=1)})
        original = worker_run.checkpoint_task
        done = []

        def checkpoint(*args, **kwargs):
            original(*args, **kwargs)
            done.append(args[1])
            if takeover_after_checkpoint is not None and args[1] == takeover_after_checkpoint:
                take_over()
        out: dict = {}
        with lease.controlling(path, say=lambda t: None) as held:
            assert held
            if takeover_before_any:
                take_over()
            with mock.patch.object(worker_run, "checkpoint_task", side_effect=checkpoint):
                try:
                    out["result"] = worker_run.execute_parallel_task_wave(path, job, tasks, list(range(count)), None, "job j",
                                                                         {"modified": [], "untracked": []}, {}, False)
                except worker_run.OwnershipTransferredError as exc:
                    out["error"] = str(exc)
        out["job"] = json.loads(path.read_text())
        out["checkpointed"] = done
        return out

    def test_a_task_integrated_and_checkpointed_before_the_cut_stays_and_the_rest_are_dropped(self):
        self.behaviour = {1: self.worker_does({"a.txt": "one"}), 2: self.worker_does({"b.txt": "two"})}
        out = self.run_controlled_wave(takeover_after_checkpoint=0)
        self.assertIn("run-far", out["error"])  # stopped, naming who took the job (by the fence on the job's record or the check before integrating)
        self.assertEqual((self.repo / "a.txt").read_text(), "one")  # the work that was checkpointed is intact
        self.assertEqual((self.repo / "b.txt").read_text(), "base")  # the obsolete result never went in
        self.assertEqual(out["checkpointed"], [0])
        self.assertEqual(out["job"]["controller"]["run_id"], "run-far")  # and this run did not write over the new owner's record
        self.assertNotIn(1, out["job"].get("completed_task_indices", []))

    def test_a_controller_cut_off_before_anything_integrated_puts_nothing_in(self):
        self.behaviour = {1: self.worker_does({"a.txt": "one"}), 2: self.worker_does({"b.txt": "two"})}
        out = self.run_controlled_wave(takeover_before_any=True)
        self.assertIn("no longer controls the job", out["error"])  # caught by the check before integrating, before any write could be
        self.assertIn("were not integrated", out["error"])
        self.assertEqual((self.repo / "a.txt").read_text() + (self.repo / "b.txt").read_text(), "basebase")
        self.assertEqual(out["checkpointed"], [])

    def test_the_run_that_still_controls_the_job_integrates_as_before(self):
        self.behaviour = {1: self.worker_does({"a.txt": "one"}), 2: self.worker_does({"b.txt": "two"})}
        out = self.run_controlled_wave()
        self.assertNotIn("error", out)
        self.assertEqual((self.repo / "a.txt").read_text() + (self.repo / "b.txt").read_text(), "onetwo")

    def test_a_helpers_result_staged_by_a_cut_off_controller_is_dropped_too(self):
        self.behaviour = {1: self.worker_does({"a.txt": "one"})}
        staged_by_helper = {}

        def helper(job_path, job, view, index, machine, snapshot=None, staging=None):
            staging.mkdir(parents=True)
            (staging / "b.txt").write_text("from the helper")
            staged_by_helper["done"] = True
            return {"build_ok": True, "test_ok": True, "task_output": {}, "files": ["b.txt"], "staged": {"b.txt": staging / "b.txt"}, "machine": "Air"}
        with mock.patch.object(worker_run, "remote_task_targets", return_value=({1: {"name": "Air"}}, None)), \
             mock.patch.object(worker_run, "run_on_helper", side_effect=helper):
            out = self.run_controlled_wave(takeover_after_checkpoint=0)
        self.assertTrue(staged_by_helper["done"])
        self.assertIn("error", out)
        self.assertEqual((self.repo / "b.txt").read_text(), "base")


class LateHelperResultTests(unittest.TestCase):
    """A helper that finishes after the job moved is turned away whether results are applied at once or kept apart for a wave."""
    setUp = remote_tests.HelperTaskWorkerTests.setUp
    call = remote_tests.HelperTaskWorkerTests.call
    wire = remote_tests.HelperTaskWorkerTests.wire
    wait = remote_tests.HelperTaskWorkerTests.wait

    def run_late(self, staging):
        snapshot = candidate.Candidate(self.base, git(self.owner, "rev-parse", "HEAD^{tree}"))
        epoch, messages, lost = [3], [], []

        def transport(_machine, wire):
            if wire["operation"] == "task-start":
                reply = self.call(wire)
                self.wait(wire["attempt"], until=("running",))
                epoch[0] = 4  # the job moved while it executed
                return reply
            return self.wait(wire["attempt"])
        with mock.patch.object(remote_tasks, "_call", side_effect=transport), mock.patch.object(remote_tasks, "RemoteLease") as lease_:
            lease_.return_value.__enter__.return_value.granted = True
            result = remote_tasks.run(self.owner, {"name": "helper"}, {"write": "late result", "sleep": 1}, job_id="j", task_number=2,
                                      compute="low", epoch=lambda: epoch[0], asker="owner", snapshot=snapshot, sleep=lambda _: None,
                                      say=messages.append, lost=lambda reason, _: lost.append(reason), staging=staging)
        return result, lost, messages

    def test_a_late_result_for_a_wave_is_not_staged_and_the_checkout_is_untouched(self):
        staging = Path(tempfile.mkdtemp()) / "task-2"
        before = git(self.owner, "status", "--porcelain")
        result, lost, messages = self.run_late(staging)
        self.assertIsNone(result)
        self.assertEqual(lost, ["set_aside"])
        self.assertFalse(staging.exists() and any(staging.rglob("*")), "the late result was kept")
        self.assertEqual((git(self.owner, "rev-parse", "HEAD"), git(self.owner, "status", "--porcelain")), (self.base, before))
        self.assertTrue(any("moved to another computer" in m for m in messages), messages)


if __name__ == "__main__":
    unittest.main()
