"""Placement's estimates against what actually happened, and the margin that follows (milestone 6)."""
import unittest

from orchestrator import calibration


def decided(job_id, task, computer, predicted, chosen=None):
    return {"job_id": job_id, "placement": {"decisions": [{
        "task": task, "chosen": chosen or computer, "ran_on": computer if chosen else None,
        "estimates": [{"name": computer, "parts": {"execution": predicted}}]}]}}


def ran(job_id, task, computer, seconds):
    return [{"job": job_id, "task": task, "computer": computer, "step": "ai", "attempt": "first", "seconds": seconds / 2},
            {"job": job_id, "task": task, "computer": computer, "step": "test", "seconds": seconds / 2},
            {"job": job_id, "task": task, "computer": computer, "step": "ai", "attempt": "repair", "seconds": 999}]


class CalibrationTests(unittest.TestCase):
    def test_each_decided_task_that_ran_is_compared_with_its_estimate(self):
        jobs = [decided("j1", 1, "Pro", 100), decided("j2", 1, "Mac", 200, chosen="Pro"), decided("j3", 1, "Pro", 50)]
        history = ran("j1", 1, "Pro", 125) + ran("j2", 1, "Mac", 200)   # j3 hasn't run
        rows = calibration.compared(jobs, history)
        self.assertEqual([(r["computer"], r["predicted"], r["actual"]) for r in rows], [("Pro", 100.0, 125.0), ("Mac", 200.0, 200.0)])
        self.assertEqual(rows[0]["error"], 0.2)                           # repairs don't count as the task's own time
        self.assertEqual(calibration.summary(rows), {"Pro": {"tasks": 1, "typical_error": 0.2}, "Mac": {"tasks": 1, "typical_error": 0.0}})

    def test_the_margin_follows_the_typical_error_once_there_are_enough_comparisons(self):
        few = [{"computer": "Pro", "error": 0.4}] * 5
        self.assertEqual(calibration.margin_share(few), calibration.BASE_SHARE)
        noisy = [{"computer": "Pro", "error": 0.3}] * 12
        self.assertEqual(calibration.margin_share(noisy), 0.3)
        accurate = [{"computer": "Pro", "error": 0.05}] * 12
        self.assertEqual(calibration.margin_share(accurate), calibration.BASE_SHARE)  # never under 15%
        wild = [{"computer": "Pro", "error": 2.0}] * 12
        self.assertEqual(calibration.margin_share(wild), calibration.MAX_SHARE)        # never over half


class CalibratedPlacementTests(unittest.TestCase):
    def test_a_larger_margin_keeps_work_here(self):
        from tests.test_placement import HEAVY, NOW, computer
        from orchestrator import placement
        pro = computer("Pro", here=True, busy={"builds": 1})
        air = {**computer("Air"), "readiness": "ready"}
        history = [{"computer": n, "compute": "high", "task": 1, "job": f"{n}{i}", "step": "build", "seconds": s}
                   for n, s in (("Pro", 600), ("Air", 600)) for i in range(4)]
        # Here: 300 queue + 600; the Air: 5 setup + 600 + 30 handoff. Saving about 265 s of 905: 29%.
        self.assertEqual(placement.decide(HEAVY, [pro, air], history, NOW)["chosen"], "Air")
        self.assertEqual(placement.decide(HEAVY, [pro, air], history, NOW, margin_share=0.35)["chosen"], "Pro")


if __name__ == "__main__":
    unittest.main()
