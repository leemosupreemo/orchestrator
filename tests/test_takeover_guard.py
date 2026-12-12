"""A computer that takes a job over can't ask the one it comes from whether it is still running it, so the job's sync carries a small
marker of who controls it, and a takeover is refused (changing nothing) while that marker is recent."""
from __future__ import annotations

import json
import os
import sys
import time
import unittest
from http import HTTPStatus
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from orchestrator import controller_lease as lease  # noqa: E402
from tests.test_job_sync import TwoComputers  # noqa: E402


def marker(machine="studio-mac", age=30.0, run_id="run-1", now=10_000.0):
    return {"machine": machine, "run_id": run_id, "at": now - age}


class MarkerTests(unittest.TestCase):
    NOW = 10_000.0

    def conflict(self, snapshot, **kw):
        return lease.takeover_conflict(snapshot, machine="laptop-mac", now=self.NOW, **kw)

    def test_a_recent_marker_from_another_computer_blocks_the_takeover(self):
        self.assertEqual(self.conflict({"controlled_by": marker(age=30)})["machine"], "studio-mac")
        self.assertIsNotNone(self.conflict({"controlled_by": marker(age=lease.TAKEOVER_GRACE - 1)}))

    def test_an_old_marker_does_not_a_computer_that_stopped_is_not_waited_for_forever(self):
        self.assertIsNone(self.conflict({"controlled_by": marker(age=lease.TAKEOVER_GRACE + 1)}))

    def test_no_marker_and_this_computers_own_marker_say_nothing_but_an_unreadable_one_counts_as_a_run_still_going(self):
        self.assertIsNone(self.conflict({}))
        self.assertIsNone(self.conflict({"controlled_by": None}))
        self.assertIsNone(self.conflict({"controlled_by": marker(machine="laptop-mac")}))  # its own: the lease here decides
        for junk in ("x", 5, ["a"], {}, {"machine": "studio-mac"}):  # shared, but not something that can be read: never "no run"
            self.assertIsNotNone(self.conflict({"controlled_by": junk}), junk)
        for at in (None, "soon", [1]):
            self.assertIsNotNone(self.conflict({"controlled_by": {"machine": "studio-mac", "run_id": "r", "at": at}}), at)  # fail closed

    def test_the_marker_of_a_reconstructed_shared_record_counts_too(self):
        self.assertIsNotNone(self.conflict({"_shared_origin": {"controlled_by": marker(age=5)}}))

    def test_the_marker_is_only_made_for_a_live_run_and_does_not_change_with_every_heartbeat(self):
        mine = lease.machine_name()
        job = lambda beat_at, pid=os.getpid(): {"controller": {"run_id": "r", "machine": mine, "pid": pid, "owner_epoch": 1,
                                                              "started_at": 0, "heartbeat_at": beat_at}}
        a, b = lease.public_marker(job(1000.0), now=1010.0), lease.public_marker(job(1030.0), now=1040.0)
        self.assertEqual((a, a == b), ({"machine": mine, "run_id": "r", "at": 900}, True))  # the 30-second beat isn't news
        self.assertNotEqual(a, lease.public_marker(job(1000.0 + lease.MARKER_BUCKET), now=1310.0))
        self.assertIsNone(lease.public_marker({}, now=1.0))
        self.assertIsNone(lease.public_marker(job(1000.0, pid=2 ** 22 + 999), now=1010.0))  # its process is gone


class TakeoverThroughTheRepositoryTests(TwoComputers):
    def running_on_studio(self, beat_age=10.0):
        job = self.job("studio", controller={"run_id": "run-1", "machine": "studio-mac", "pid": 1, "owner_epoch": 1,
                                             "started_at": time.time() - 60, "heartbeat_at": time.time() - beat_age})
        self.sync("studio")
        return job

    def test_the_shared_job_names_who_runs_it_and_not_the_lease_itself(self):
        self.running_on_studio()
        entry = self.remote_entry()
        self.assertEqual((entry["controlled_by"]["machine"], entry["controlled_by"]["run_id"]), ("studio-mac", "run-1"))
        self.assertNotIn("controller", entry["authoritative_job"])
        self.assertNotIn("controller", json.dumps(entry.get("extra") or {}))

    def test_a_job_nobody_is_running_is_shared_without_a_marker(self):
        self.job("studio")
        self.sync("studio")
        self.assertIsNone(self.remote_entry()["controlled_by"])

    def test_taking_over_a_job_another_computer_is_running_is_refused_and_nothing_is_imported(self):
        from orchestrator.web.server import UIError, import_remote_job
        self.running_on_studio()
        with self.assertRaises(UIError) as raised:
            import_remote_job(self.root["laptop"], {"job": self.remote_entry(), "source_machine_name": "Studio"})
        self.assertEqual(raised.exception.status, HTTPStatus.CONFLICT)
        self.assertIn("studio-mac", str(raised.exception))
        self.assertIn("Nothing was moved", str(raised.exception))
        self.assertEqual(self.read_job("laptop"), (None, None))

    def test_once_the_marker_is_old_the_takeover_goes_ahead_and_raises_the_ownership_number(self):
        from orchestrator.web.server import import_remote_job
        self.running_on_studio()
        entry = self.remote_entry()
        entry["controlled_by"]["at"] = time.time() - lease.TAKEOVER_GRACE - 60  # nothing has been heard from it since
        import_remote_job(self.root["laptop"], {"job": entry, "source_machine_name": "Studio"})
        imported, _ = self.read_job("laptop")
        self.assertEqual(imported["owner_epoch"], 2)
        self.assertNotIn("controller", imported)

    def test_a_job_with_no_marker_is_taken_over_as_before(self):
        from orchestrator.web.server import import_remote_job
        self.job("studio")
        self.sync("studio")
        import_remote_job(self.root["laptop"], {"job": self.remote_entry(), "source_machine_name": "Studio"})
        self.assertEqual(self.read_job("laptop")[0]["owner_epoch"], 2)


if __name__ == "__main__":
    unittest.main()
