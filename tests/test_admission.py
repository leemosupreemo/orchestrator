import json
import os
import tempfile
import time
import unittest
from pathlib import Path

from orchestrator import admission

GB = 1024 ** 3
CALM = {"hardware": {"cores": 8, "memory_bytes": 16 * GB}, "memory": {"pressure": "normal", "swapouts_per_minute": 0},
        "thermal": "nominal", "disk": [{"free_bytes": 100 * GB}]}


class RefusalTests(unittest.TestCase):
    def refuse(self, request, held=(), **changes):
        snapshot = json.loads(json.dumps(CALM))
        for key, value in changes.items():
            if isinstance(value, dict):
                snapshot[key].update(value)
            else:
                snapshot[key] = value
        return admission.refusal(request, list(held), snapshot)

    def test_a_calm_computer_takes_work(self):
        self.assertEqual(self.refuse(admission.demand("high")), "")

    def test_nearly_full_memory_swapping_or_low_disk_refuses_anything(self):
        light = admission.demand("low")
        self.assertIn("nearly full", self.refuse(light, memory={"pressure": "critical"}))
        self.assertIn("swapping", self.refuse(light, memory={"swapouts_per_minute": 900}))
        self.assertIn("15 GB", self.refuse(light, disk=[{"free_bytes": 5 * GB}]))

    def test_pressure_or_heat_holds_back_only_heavy_work(self):
        self.assertIn("under pressure", self.refuse(admission.demand("high"), memory={"pressure": "warning"}))
        self.assertEqual(self.refuse(admission.demand("low"), memory={"pressure": "warning"}), "")
        self.assertIn("heat", self.refuse(admission.demand("high"), thermal="throttled"))
        self.assertEqual(self.refuse(admission.demand("medium"), thermal="throttled"), "")

    def test_cores_and_memory_already_leased_count(self):
        held = [admission.demand("high"), admission.demand("high")]  # 8 cores, 12 GB
        self.assertIn("All 8 cores", self.refuse(admission.demand("low"), held))
        self.assertIn("memory this work needs", self.refuse(admission.demand("medium"), [{"cores": 1, "memory_gb": 10.0}]))

    def test_one_unity_editor_per_project(self):
        held = [{**admission.demand("high", ["unity_editor"], "/p/game"), "label": "Flora tuning"}]
        self.assertEqual(self.refuse(admission.demand("low", ["unity_editor"], "/p/game"), held),
                         "Unity editor is in use by Flora tuning.")
        self.assertEqual(self.refuse(admission.demand("low", ["unity_editor"], "/p/other"), held), "")


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def reserve(self, compute="high", **kwargs):
        return admission.reserve("task", admission.demand(compute), snapshot=CALM, base=self.base, **kwargs)

    def test_two_heavy_jobs_dont_fit_in_16_gb(self):
        self.assertIsNotNone(self.reserve()[0])
        lease, why = self.reserve()
        self.assertIsNone(lease)
        self.assertIn("memory", why)

    def test_leases_add_up_and_a_refusal_says_why(self):
        big = {**CALM, "hardware": {"cores": 8, "memory_bytes": 64 * GB}}
        reserve = lambda: admission.reserve("task", admission.demand("high"), snapshot=big, base=self.base)  # noqa: E731
        first, _ = reserve()
        second, _ = reserve()
        third, why = reserve()
        self.assertTrue(first and second)
        self.assertIsNone(third)
        self.assertIn("cores", why)
        admission.release(first["id"], base=self.base)
        self.assertIsNotNone(reserve()[0])

    def test_force_always_grants_so_one_job_is_never_blocked_by_its_own_computer(self):
        busy = {**CALM, "memory": {"pressure": "critical"}}
        lease, why = admission.reserve("job", admission.demand("high"), force=True, snapshot=busy, base=self.base)
        self.assertTrue(lease)
        self.assertEqual(why, "")

    def test_expired_leases_and_leases_of_dead_processes_free_their_capacity(self):
        now = time.time()
        self.reserve(now=now - 120)              # expired long ago
        self.reserve(pid=999_999_9)              # a process that isn't running
        self.assertEqual(admission.active(base=self.base), [])

    def test_renewing_keeps_a_lease_and_holding_releases_it_however_the_work_ends(self):
        lease, _ = self.reserve(now=time.time() - 50)
        self.assertTrue(admission.renew(lease["id"], base=self.base))
        self.assertEqual(len(admission.active(base=self.base, now=time.time() + 30)), 1)
        self.assertFalse(admission.renew("missing", base=self.base))
        with self.assertRaises(RuntimeError):
            with admission.holding(lease, base=self.base):
                raise RuntimeError("the work failed")
        self.assertEqual(admission.active(base=self.base), [])
        with admission.holding(None, base=self.base) as nothing:
            self.assertIsNone(nothing)

    def test_the_ledger_survives_a_broken_file(self):
        (self.base / "admission.json").write_text("not json")
        self.assertIsNotNone(self.reserve()[0])


if __name__ == "__main__":
    unittest.main()
