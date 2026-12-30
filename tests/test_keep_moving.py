"""While the strong model is out of usage a job builds what lighter ones do well, and saves the rest for its return."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from orchestrator import blockers, comeback, keep_moving, opencode_providers, project_chat, step_up, task_states
from orchestrator.scripts import model_registry, model_router

ROOT = Path(__file__).resolve().parents[1]
NOW = 1_800_000_000.0
HOUR = 3600.0
TIER = model_registry.ModelTier
SMALL = {"title": "Rename a button", "complexity": "small", "likely_files": ["a.js"]}
MEDIUM = {"title": "Add a filter", "complexity": "medium", "likely_files": ["b.js"]}
LARGE = {"title": "Rework the game loop", "complexity": "large", "likely_files": ["c.js"]}


def model(name: str, tier: model_registry.ModelTier, cost: float, family: str = "claude") -> model_registry.ModelMetadata:
    return model_registry.ModelMetadata(id=name, family=family, api_model_id=name, tier=tier, cost_factor=cost,
                                        capabilities=[model_router.ModelCapability.CODING], required_clis=["claude"])


MODELS = {m.id: m for m in (model("strong", TIER.HIGH, 3), model("other-strong", TIER.HIGH, 3, "codex"), model("middle", TIER.MEDIUM, 1),
                            model("light", TIER.LOW, 0, "opencode"), model("free-strong", TIER.HIGH, 0, "opencode"))}


class Case(unittest.TestCase):
    def setUp(self):
        self.out: dict[str, float] = {"strong": NOW + HOUR}  # model -> when it is back
        hold = lambda mid, checks=None, now=NOW: {"until": self.out[mid], "family": MODELS[mid].family} if mid in self.out else None  # noqa: E731
        for target, name, value in ((model_registry, "get_model", MODELS.get), (model_router, "get_model", MODELS.get),
                                    (model_registry, "get_all_models", lambda: list(MODELS.values())),
                                    (model_registry, "runnable_here", lambda m: True), (model_registry, "model_usable", lambda m: True),
                                    (model_router, "model_usable", lambda m: True), (project_chat, "out_of_usage", hold)):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        patch = mock.patch("orchestrator.capability_checks.lacks", return_value=frozenset())
        patch.start()
        self.addCleanup(patch.stop)

    def job(self, *tasks: dict[str, Any], allowed: tuple[str, ...] = ("strong", "light"), **more) -> dict[str, Any]:
        return {"job_id": "j", "status": "executing", "builder": "strong", "allowed_models": list(allowed), "plan": {"tasks": [dict(t) for t in tasks]}, **more}

    def saved(self, job: dict[str, Any]) -> list[int]:
        return [n for wait in keep_moving.waits(job, NOW) for n in wait["tasks"]]


class WhatWaitsTests(Case):
    def test_only_the_tasks_a_light_model_should_not_build_are_saved(self):
        self.assertEqual(self.saved(self.job(SMALL, MEDIUM, LARGE)), [1, 2])
        risky = {**SMALL, "title": "Add sign-in", "description": "Store the password and the session token", "likely_files": ["auth/login.py"]}
        self.assertEqual(self.saved(self.job(SMALL, risky)), [1], "small, but it is sign-in")

    def test_nothing_waits_while_the_strong_model_can_be_asked(self):
        self.out = {}
        self.assertEqual(self.saved(self.job(SMALL, LARGE)), [])

    def test_nothing_waits_when_another_model_is_up_to_it(self):
        self.assertEqual(self.saved(self.job(SMALL, LARGE, allowed=("strong", "other-strong", "light"))), [])
        self.assertEqual(self.saved(self.job(SMALL, MEDIUM, LARGE, allowed=("strong", "middle", "light"))), [2], "a medium model builds the medium task")

    def test_a_job_whose_own_builder_is_light_never_waits_for_a_stronger_one(self):
        self.out = {"light": NOW + HOUR, "strong": NOW + HOUR}
        self.assertEqual(self.saved(self.job(SMALL, LARGE, builder="light", allowed=("light", "middle"))), [])

    def test_a_free_job_never_waits_for_a_paid_model(self):
        self.out = {"free-strong": NOW + HOUR}
        job = self.job(SMALL, LARGE, builder="free-strong", allowed=("free-strong", "strong", "light"), free_only=True)
        wait = keep_moving.waits(job, NOW)[0]
        self.assertEqual((wait["tasks"], wait["models"], wait["tools"]), ([1], ["free-strong"], ["OpenCode"]))
        self.assertEqual(self.saved({**job, "free_only": False}), [], "a paid one the person allowed builds it now")

    def test_it_goes_on_with_whichever_strong_model_is_back_first(self):
        self.out["other-strong"] = NOW + 600
        wait = keep_moving.waits(self.job(SMALL, LARGE, allowed=("strong", "other-strong", "light")), NOW)[0]
        self.assertEqual((sorted(wait["models"]), wait["until"]), (["other-strong", "strong"], NOW + 600))
        self.assertEqual(sorted(wait["tools"]), sorted({comeback.tool_name("claude"), comeback.tool_name("codex")}))

    def test_a_task_waits_a_day_at_most(self):
        self.out["strong"] = NOW + 5 * 24 * HOUR
        self.assertEqual(self.saved(self.job(SMALL, LARGE)), [])

    def test_finish_fastest_a_single_task_and_finished_tasks_never_wait(self):
        self.assertEqual(self.saved(self.job(SMALL, LARGE, compute_strategy="fastest")), [])
        self.assertEqual(self.saved(self.job(LARGE)), [])
        self.assertEqual(self.saved(self.job(SMALL, LARGE, completed_task_indices=[1])), [])

    def test_a_task_that_failed_twice_waits_for_nobody_new(self):
        job = self.job(SMALL, SMALL)
        for _ in range(step_up.TAKES_OVER_AFTER):
            step_up.failed(job, 0, "light")
        self.assertEqual(self.saved(job), [], "a small task never waits")

    def test_tasks_that_build_on_a_saved_one_wait_with_it(self):
        after = {**SMALL, "title": "Tune the loop", "depends_on": [1]}
        job = self.job(LARGE, SMALL, after)
        self.assertEqual(sorted(task_states.partition_ready_and_blocked(job, keep_moving.waits(job, NOW))["blocked"]), [0, 2])


class PauseTests(Case):
    def pause(self, job: dict[str, Any], held: list[int]) -> dict[str, Any]:
        found = keep_moving.pause(job, held, keep_moving.waits(job, NOW))
        assert found is not None
        return found

    def test_it_says_what_is_built_what_waits_and_for_which_ai(self):
        said = self.pause(self.job(SMALL, LARGE, completed_task_indices=[0]), [1])
        self.assertEqual((said["kind"], said["title"], said["until"], said["waits_for"]), ("usage_limit", "Waiting for Claude", NOW + HOUR, ["strong"]))
        self.assertTrue(said["detail"].startswith("1 of 2 tasks are built. Task 2 needs a stronger AI than those available now"), said["detail"])
        self.assertTrue(said["detail"].endswith("Resume to build with what is available instead."), said["detail"])
        several = self.pause(self.job(LARGE, MEDIUM, LARGE), [0, 1, 2])["detail"]
        self.assertTrue(several.startswith("Tasks 1, 2 and 3 need a stronger AI"), several)

    def test_no_blocker_when_something_else_holds_the_task(self):
        self.assertIsNone(keep_moving.pause(self.job(SMALL, LARGE), [0], keep_moving.waits(self.job(SMALL, LARGE), NOW)))
        self.assertIsNone(keep_moving.pause(self.job(SMALL, LARGE), [1], []))

    def test_it_goes_on_when_that_model_is_back_not_when_any_ai_is(self):
        blocker = self.pause(self.job(SMALL, LARGE), [1])
        job = {**self.job(SMALL, LARGE), "status": "human-needed", "blocker": blocker}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(model_router, "local_machine_permitted", return_value=True):
            self.assertIs(blockers.is_cleared(blocker, Path(tmp), job=job), False, "the light model is available, and it is not enough")
            self.out = {}
            self.assertIs(blockers.is_cleared(blocker, Path(tmp), job=job), True)
        self.assertIn("Or resume it now to build with the AI that is available.", blockers.steps(blocker, ROOT))

    def test_the_job_page_does_not_say_another_ai_can_carry_on(self):
        job = {**self.job(SMALL, LARGE), "status": "human-needed", "blocker": self.pause(self.job(SMALL, LARGE), [1])}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(model_router, "local_machine_permitted", return_value=True), \
                mock.patch.object(opencode_providers, "has_available_route", return_value=True):
            state = opencode_providers.quota_recovery_state(job, {}, Path(tmp))
            self.assertEqual((state["free_ai_exhausted"], state["auto_resume_enabled"]), (True, True))
            ordinary = {**job, "blocker": {k: v for k, v in job["blocker"].items() if k != "waits_for"}}
            self.assertEqual(opencode_providers.quota_recovery_state(ordinary, {}, Path(tmp)), {}, "an ordinary limit: the other AI is enough")
            self.out = {}
            self.assertEqual(opencode_providers.quota_recovery_state(job, {}, Path(tmp)), {}, "it is back")

    def test_home_names_the_tool_it_waits_for(self):
        self.out["light"] = NOW + 60  # back sooner, and no help to this job
        job = {**self.job(SMALL, LARGE, completed_task_indices=[0]), "title": "Snake", "status": "human-needed"}
        job["blocker"] = self.pause(job, [1])
        plan = comeback.plan([("j", job)], NOW)
        assert plan is not None
        self.assertEqual([(t["name"], t["until"]) for t in plan["tools"]], [("Claude", NOW + HOUR)])
        self.assertEqual(plan["jobs"], [{"id": "j", "title": "Snake", "next": "task 2 of 2"}])


class WorkerTests(unittest.TestCase):
    def test_the_worker_checks_before_every_task_and_never_builds_a_saved_one(self):
        source = (ROOT / "orchestrator" / "scripts" / "worker_run.py").read_text(encoding="utf-8")
        loop = source.index("for i, task in ((n, tasks[n]) for n in order):")
        check = source.index("if save_for_a_stronger_ai():\n                    batch_indices = []", loop)
        self.assertLess(check, source.index("if i in blocked_task_indices:", loop))
        self.assertLess(source.index("            save_for_a_stronger_ai()\n"), loop)
        self.assertIn("[] if use_what_is_here else", source)


if __name__ == "__main__":
    unittest.main()
