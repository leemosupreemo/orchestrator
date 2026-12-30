"""A lighter model tries first; a strong one works out why it failed; the strongest builds it only when that fails too."""
from __future__ import annotations

import importlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from orchestrator import project_chat, step_up
from orchestrator.scripts import model_registry, model_router

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "orchestrator" / "scripts"))
TIER = model_registry.ModelTier


def model(name: str, tier: model_registry.ModelTier, cost: float = 1.0, **more) -> model_registry.ModelMetadata:
    return model_registry.ModelMetadata(id=name, family=more.pop("family", "claude"), api_model_id=name, tier=tier, cost_factor=cost,
                                        capabilities=[model_router.ModelCapability.CODING], required_clis=more.pop("clis", ["claude"]), **more)


MODELS = {m.id: m for m in (model("top", TIER.EXTREME, 10), model("strong", TIER.HIGH, 3), model("middle", TIER.MEDIUM, 1), model("light", TIER.LOW, 0.1),
                            model("free-strong", TIER.HIGH, 0, family="opencode"), model("free-light", TIER.LOW, 0, family="opencode"))}


class Case(unittest.TestCase):
    out: tuple[str, ...] = ()  # models whose tool is out of usage

    def setUp(self):
        for target, name, value in ((model_registry, "get_model", MODELS.get), (model_registry, "runnable_here", lambda m: True),
                                    (project_chat, "out_of_usage", lambda mid, *a: {"until": 1} if mid in self.out else None)):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        patch = mock.patch("orchestrator.capability_checks.lacks", return_value=frozenset())
        patch.start()
        self.addCleanup(patch.stop)

    def job(self, *tried: str, whole: bool = False, **more) -> dict:
        job = {"job_id": "j", "status": "debugging", "builder": "strong", "planner": "strong", "architect": "top", "reviewer": "light",
               "plan": {"tasks": [{"title": "a", "complexity": "small"}, {"title": "b"}]}, **more}
        for name in tried:
            step_up.failed(job, None if whole else 0, name)
        return job


class LadderTests(Case):
    def test_the_cause_is_found_by_a_model_strong_enough_not_by_the_light_reviewer(self):
        self.assertEqual(step_up.diagnoser(self.job("light"), 0), "strong", "strong enough, and cheaper than the strongest")
        self.assertEqual(step_up.diagnoser(self.job("light", "light"), 0), "top", "the second time, the strongest")

    def test_the_strongest_of_the_jobs_models_takes_over_after_two_failures(self):
        self.assertEqual(step_up.builder(self.job("light"), 0), "", "the light one applies the fix first")
        self.assertEqual(step_up.builder(self.job("light", "light"), 0), "top")
        self.assertEqual(step_up.builder(self.job("light", "light", "top"), 0), "top", "it keeps the task")

    def test_nothing_changes_when_nobody_stronger_can_be_asked(self):
        only: dict[str, Any] = {"planner": "light", "architect": "light", "builder": "light"}
        self.assertEqual(step_up.builder(self.job("light", "light", **only), 0), "light")
        self.assertEqual(step_up.one_more_try(self.job("light", "light", **only)), "")
        self.assertEqual(step_up.diagnoser(self.job("light", **only), 0), "light")

    def test_a_tool_that_is_out_of_usage_is_passed_over(self):
        self.out = ("top",)
        self.assertEqual(step_up.builder(self.job("light", "light"), 0), "strong")
        self.out = ("top", "strong", "light")
        self.assertEqual(step_up.diagnoser(self.job("light"), 0), "light", "run_llm finds the stand-in")

    def test_a_free_job_stays_free(self):
        job = self.job("free-light", "free-light", free_only=True, architect="top", planner="free-strong", builder="free-light")
        self.assertEqual((step_up.builder(job, 0), step_up.diagnoser(job, 0)), ("free-strong", "free-strong"))

    def test_failures_are_counted_per_task_and_forgotten_when_it_passes(self):
        job = self.job("light", "light")
        self.assertEqual((step_up.failures(job, 0), step_up.failures(job, 1), step_up.failures(job)), (2, 0, 0))
        self.assertEqual(step_up.builder(job, 1), "")
        step_up.failed(job, 1, "light")
        self.assertEqual((step_up.failures(job, 0), step_up.failures(job, 1)), (0, 1), "in a row")
        step_up.passed(job)
        self.assertNotIn("build_failures", job)

    def test_the_strong_model_gets_one_try_of_its_own_without_being_asked(self):
        self.assertEqual(step_up.one_more_try(self.job("light")), "")
        self.assertEqual(step_up.one_more_try(self.job("light", "light")), "top")
        self.assertEqual(step_up.one_more_try(self.job("light", "light", "top")), "", "once")
        states: list[dict[str, Any]] = [{"status": "human-needed"}, {"status": "review-needed"}, {"debug_phase": "paused"}]
        for stopped in states:
            self.assertEqual(step_up.one_more_try(self.job("light", "light", **stopped)), "", stopped)
        self.assertEqual(step_up.one_more_try(self.job("light", "light", whole=True)), "top", "work built in one piece too")
        self.assertEqual(step_up.one_more_try(self.job()), "")


class RoutingTests(Case):
    def test_the_task_and_the_whole_job_go_to_whoever_took_over(self):
        with mock.patch.object(model_router, "get_model", MODELS.get), mock.patch.object(model_router, "get_prioritized_models", return_value=["light"]):
            for tried, expected in ((("light",), "light"), (("light", "light"), "top")):
                job = self.job(*tried)
                self.assertEqual(model_router.builder_for_task(job["plan"]["tasks"][0], job, 0), expected)
            self.assertEqual(model_router.builder_for_task(job["plan"]["tasks"][0], job, 1), "light", "another task keeps its own")
        self.assertEqual(model_router.resolve_builder_model(self.job("strong", "strong", whole=True)), "top")
        self.assertEqual(model_router.resolve_builder_model(self.job("light", "light")), "strong", "a task's copy already names its builder")

    def test_the_worker_counts_a_failure_and_starts_the_last_try(self):
        source = (ROOT / "orchestrator" / "scripts" / "worker_run.py").read_text(encoding="utf-8")
        counted = source.index("            step_up.failed(job, failed_task,")
        self.assertLess(source.index("                    pause_on_blocker(job_path, job, blocker, issue_number)\n                    return\n"), counted,
                        "a missing tool or a limit is not the model's failure")
        last = source.index("step_up.one_more_try(read_json(job_path))")
        self.assertLess(source.index("            run_debug_iteration(job_path)\n"), last)
        self.assertIn("builder_for_task(active_task, job, i)", source)
        self.assertIn("builder_for_task(task, job, idx)", source)

    def test_a_fix_attempt_asks_the_strong_model_first(self):
        debug_job = importlib.import_module("debug_job")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "j.json"
            path.write_text(json.dumps(self.job("light", title="Pause", type="feature-plan", iteration=0, debug_phase="propose")))
            with mock.patch.object(debug_job, "run_llm", side_effect=RuntimeError("stop here")) as asked, mock.patch.object(debug_job, "OUTPUT_DIR", Path(tmp)):
                try:
                    debug_job.run_debug_iteration(path)
                except RuntimeError:
                    pass
        self.assertEqual(asked.call_args.args[0], "strong")


if __name__ == "__main__":
    unittest.main()
