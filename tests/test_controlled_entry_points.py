"""Every command that changes a job takes its controlling-run lease first: while another run controls the job it is refused and
changes nothing, and a process the controlling run started works under that run's lease (it neither takes it over nor gives it up)."""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from orchestrator import controller_lease as lease

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "orchestrator" / "scripts"
sys.path.insert(0, str(SCRIPTS))
import checkpoint, final_check, job_actions, new_job, schedule_job, splinter_job  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.dir, ignore_errors=True))
        self.path = self.dir / "j1.json"
        self.path.write_text(json.dumps({"job_id": "j1", "title": "T", "status": "human-needed", "owner_epoch": 1}))
        self.owner_pid = os.getppid()  # a live process that is not this one: the run that controls the job
        self.assertTrue(lease.acquire(self.path, "run-owner", pid=self.owner_pid)["acquired"])
        self.before = self.path.read_text()
        self.assertEqual(lease.HELD, {})

    def run_quietly(self, fn, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            try:
                return fn(*args), out.getvalue()
            except SystemExit as exc:
                return exc.code, out.getvalue()


class RefusedWhileAnotherRunControlsTests(Base):
    def test_every_job_action_that_changes_a_job_is_refused_and_leaves_it_untouched(self):
        for action in sorted(job_actions.CONTROLLED_ACTIONS):
            argv = {"quality-accept": ["--reason", "r"], "revise": ["--change", "c", "--where", "w", "--done-when", "d"],
                    "refine": ["--feedback", "f"], "answer": ["--answer", "a"], "check-resource": ["--id", "N-1"],
                    "add-task": ["--request", "r"]}.get(action, [])
            with self.subTest(action=action), mock.patch.object(job_actions, "read_json", side_effect=AssertionError("read the job")):
                code, out = self.run_quietly(job_actions.main, [action, str(self.path), *argv])
            self.assertEqual(code, 2, (action, out))
            self.assertIn("already being run", out)
            self.assertEqual(self.path.read_text(), self.before)

    def test_discarding_is_not_refused_so_a_stuck_job_can_be_cleared_away(self):
        with mock.patch.object(job_actions, "discard", return_value=0) as discarded:
            self.assertEqual(self.run_quietly(job_actions.main, ["discard", str(self.path)])[0], 0)
        discarded.assert_called_once()

    def test_a_replan_of_an_existing_job_is_refused_before_anything_is_read_or_planned(self):
        with mock.patch.object(new_job, "_plan", side_effect=AssertionError("planned")):
            code, out = self.run_quietly(new_job.main, ["feature", "--update", str(self.path), "--no-dispatch"])
        self.assertEqual(code, 2)
        self.assertIn("already being run", out)
        self.assertEqual(self.path.read_text(), self.before)

    def test_a_new_job_without_an_existing_job_is_not_held_up(self):
        with mock.patch.object(new_job, "_plan", return_value=None) as planned:
            new_job.main(["feature", "--update", str(self.dir / "missing.json")])
            new_job.main(["feature"])
        self.assertEqual(planned.call_count, 2)

    def test_final_check_checkpoint_and_splitting_are_refused(self):
        for module, argv in ((final_check, [str(self.path)]), (checkpoint, [str(self.path)]), (splinter_job, [str(self.path)])):
            with self.subTest(module=module.__name__):
                code, out = self.run_quietly(module.main, argv)
                self.assertEqual(code, 2, out)
                self.assertEqual(self.path.read_text(), self.before)

    def test_scheduling_is_refused_and_starts_nothing(self):
        with mock.patch.object(sys, "argv", ["schedule_job.py", str(self.path)]), mock.patch.object(schedule_job, "_schedule", side_effect=AssertionError("scheduled")):
            code, out = self.run_quietly(schedule_job.main)
        self.assertEqual(code, 2)
        self.assertIn("already being run", out)

    def test_a_job_on_its_own_run_can_be_changed_by_that_run(self):
        with mock.patch.dict(os.environ, {lease.LEASE_ENV: "run-owner"}), mock.patch.object(job_actions, "complete", return_value=0) as done:
            self.assertEqual(self.run_quietly(job_actions.main, ["complete", str(self.path)])[0], 0)  # a child of the owner: the owner's id was handed down
        done.assert_called_once()
        self.assertEqual(json.loads(self.path.read_text())["controller"]["run_id"], "run-owner")  # and it did not give the lease up


class HandedDownTests(Base):
    def test_a_start_made_for_the_run_that_holds_the_lease_is_not_blocked_by_it(self):
        job = json.loads(self.path.read_text())
        self.assertEqual(lease.blocking_holder(job)["run_id"], "run-owner")  # a stranger is
        self.assertIsNone(lease.blocking_holder(job, run_id="run-owner"))  # its own run is not
        self.assertEqual(lease.blocking_holder(job, run_id="someone-else")["run_id"], "run-owner")
        self.assertEqual(lease.blocking_holder(job, run_id="")["run_id"], "run-owner")

    def test_a_process_works_for_the_run_it_holds_then_the_one_handed_down_then_the_one_the_app_started_it_as(self):
        clean = {k: v for k, v in os.environ.items() if k not in (lease.LEASE_ENV, "ORCHESTRATOR_RUN_ID")}
        with mock.patch.dict(os.environ, clean, clear=True):
            self.assertIsNone(lease.current_run_id())
            os.environ["ORCHESTRATOR_RUN_ID"] = "from-app"
            self.assertEqual(lease.current_run_id(), "from-app")
            os.environ[lease.LEASE_ENV] = "handed-down"
            self.assertEqual(lease.current_run_id(), "handed-down")
            with mock.patch.dict(lease.HELD, {"run_id": "held"}):
                self.assertEqual(lease.current_run_id(), "held")


class ArchivedWhileHeldTests(Base):
    def test_a_job_archived_by_the_run_that_holds_it_is_not_brought_back_by_giving_the_lease_up_or_a_heartbeat(self):
        path = self.dir / "j9.json"
        path.write_text(json.dumps({"job_id": "j9", "status": "reviewed"}))
        with lease.controlling(path, say=lambda text: None) as held:
            self.assertTrue(held)
            path.unlink()  # archived: merge and complete move the job file away
            with self.assertRaises(FileNotFoundError):
                lease.beat(path, lease.HELD["run_id"])
        self.assertFalse(path.exists())  # neither the heartbeat nor the release recreated it
        lease.release(path, "anyone")
        self.assertFalse(path.exists())


class RunsStartedByTheControllerTests(Base):
    def child(self, code, env=None):
        return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60, cwd=str(ROOT),
                              env={**os.environ, "PYTHONPATH": str(ROOT), **(env or {})})

    def test_a_process_the_owner_started_keeps_the_owners_lease_and_does_not_release_it(self):
        code = ("import sys; from pathlib import Path; from orchestrator import controller_lease as l\n"
                "with l.controlling(Path(sys.argv[1])) as held: print('held' if held else 'refused')\n")
        done = subprocess.run([sys.executable, "-c", code, str(self.path)], capture_output=True, text=True, timeout=60, cwd=str(ROOT),
                              env={**os.environ, "PYTHONPATH": str(ROOT), lease.LEASE_ENV: "run-owner"})
        self.assertEqual(done.stdout.strip(), "held", done.stderr)
        held = json.loads(self.path.read_text())["controller"]
        self.assertEqual((held["run_id"], held["pid"]), ("run-owner", self.owner_pid))  # still the owner's, still its process

    def test_a_process_with_another_run_id_is_still_refused(self):
        code = ("import sys; from pathlib import Path; from orchestrator import controller_lease as l\n"
                "with l.controlling(Path(sys.argv[1])) as held: print('held' if held else 'refused')\n")
        done = subprocess.run([sys.executable, "-c", code, str(self.path)], capture_output=True, text=True, timeout=60, cwd=str(ROOT),
                              env={**{k: v for k, v in os.environ.items() if k != lease.LEASE_ENV}, "PYTHONPATH": str(ROOT)})
        self.assertEqual(done.stdout.strip().splitlines()[-1], "refused", done.stderr)

    def test_the_run_that_takes_the_lease_hands_its_id_to_the_processes_it_starts_and_takes_it_back(self):
        path = self.dir / "j2.json"
        path.write_text(json.dumps({"job_id": "j2", "status": "planned"}))
        seen = {}
        with lease.controlling(path, say=lambda text: None) as held:
            seen["inside"] = os.environ.get(lease.LEASE_ENV)
            seen["held"] = held
            seen["run"] = lease.HELD.get("run_id")
        self.assertTrue(seen["held"])
        self.assertEqual(seen["inside"], seen["run"])
        self.assertNotIn(lease.LEASE_ENV, os.environ)
        self.assertNotIn("controller", json.loads(path.read_text()))  # released
        self.assertEqual(lease.HELD, {})

    def test_a_dead_owners_lease_with_the_same_id_is_taken_over_and_not_treated_as_a_parent(self):
        path = self.dir / "j3.json"
        path.write_text(json.dumps({"job_id": "j3", "owner_epoch": 1, "controller": {
            "run_id": "run-x", "machine": lease.machine_name(), "pid": 2 ** 22 + 12345, "owner_epoch": 1, "started_at": 1, "heartbeat_at": 1}}))
        got = lease.acquire(path, "run-x", pid=os.getpid())
        self.assertEqual((got["acquired"], got.get("inherited")), (True, None))
        self.assertEqual(json.loads(path.read_text())["controller"]["pid"], os.getpid())


if __name__ == "__main__":
    unittest.main()
