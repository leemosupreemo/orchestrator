"""Each model's track record on this project, learned from step timings (compute placement milestone 6)."""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from orchestrator import model_stats

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "orchestrator/scripts"))
import model_router  # noqa: E402


def task_rows(job, task, model, passed, reasoning="low", at=0.0, build_ok=True, tested=True):
    rows = [{"job": job, "task": task, "step": "ai", "attempt": "first", "model": model, "reasoning": reasoning,
             "seconds": 60, "at": at},
            {"job": job, "task": task, "step": "build", "ok": build_ok, "at": at + 1}]
    if tested and build_ok:
        rows.append({"job": job, "task": task, "step": "test", "ok": passed, "at": at + 2})
    rows.append({"job": job, "task": task, "step": "test", "ok": True, "at": at + 9})  # after a fix: doesn't count
    return rows


class TrackRecordTests(unittest.TestCase):
    def test_first_time_rate_per_model_and_reasoning_level(self):
        history = []
        for n, passed in enumerate([True, False, False, True]):
            history += task_rows("j", n + 1, "cheap", passed, at=n * 100)
        history += task_rows("j", 9, "cheap", True, reasoning="medium", at=900)
        record = model_stats.track_record(history)
        self.assertEqual(record["cheap"]["low"], {"tasks": 4, "first_time": 0.5, "ai_seconds": 60.0})
        self.assertEqual(record["cheap"]["medium"]["tasks"], 1)

    def test_a_failed_build_counts_as_failed_and_no_test_falls_back_to_the_build(self):
        record = model_stats.track_record(task_rows("j", 1, "m", True, build_ok=False) + task_rows("j", 2, "m", True, tested=False, at=50))
        self.assertEqual((record["m"]["low"]["tasks"], record["m"]["low"]["first_time"]), (2, 0.5))

    def test_rows_without_a_task_or_a_first_turn_teach_nothing(self):
        self.assertEqual(model_stats.track_record([{"job": "j", "task": None, "step": "test", "ok": False},
                                                  {"job": "j", "task": 1, "step": "test", "ok": False}]), {})

    def test_a_model_is_ruled_out_only_with_enough_poor_results(self):
        record = {"cheap": {"low": {"tasks": 6, "first_time": 0.5}, "medium": {"tasks": 2, "first_time": 0.0}}}
        self.assertTrue(model_stats.unproven_for(record, "cheap", "low"))
        self.assertFalse(model_stats.unproven_for(record, "cheap", "medium"))   # too few samples to judge
        self.assertFalse(model_stats.unproven_for(record, "new-model", "low"))  # no record: given a chance


class BuilderChoiceTests(unittest.TestCase):
    PRIORITY = ["claude-opus-4-8", "opencode/big-pickle"]

    def choose(self, record):
        job = {"builder": "claude-opus-4-8", "model_track_record": record}
        task = {"title": "Tweak the list", "complexity": "small", "acceptance_criteria": ["works"], "likely_files": ["a.py"]}
        with patch.object(model_router, "get_prioritized_models", return_value=self.PRIORITY):
            return model_router.builder_for_task(task, job)

    def test_a_cheap_model_that_keeps_failing_small_tasks_here_is_passed_over(self):
        self.assertEqual(self.choose({}), "opencode/big-pickle")
        poor = {"opencode/big-pickle": {"low": {"tasks": 8, "first_time": 0.25}}}
        self.assertEqual(self.choose(poor), "claude-opus-4-8")
        good = {"opencode/big-pickle": {"low": {"tasks": 8, "first_time": 0.9}}}
        self.assertEqual(self.choose(good), "opencode/big-pickle")


if __name__ == "__main__":
    unittest.main()
