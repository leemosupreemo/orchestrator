"""Every free AI model a job may use is tried before it stops, and a job stopped by a limit says so and waits for the reset."""
from __future__ import annotations

import contextlib
import importlib
import io
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from orchestrator import blockers, capability_checks, project_chat, usage_limits

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "orchestrator" / "scripts"))
llm = importlib.import_module("llm")
router = importlib.import_module("model_router")

ZEN, ZEN2 = "opencode/nemotron-3.5-lightning-free", "opencode/nemotron-3.5-super-vl-free"
OPEN, OPEN2 = "openrouter/nvidia/nemotron-3.5-lightning:free", "openrouter/z-ai/glm-5.3:free"
LOCAL = "deepseek"  # runs on this computer, and can't open files itself
DAILY = ("Error: Rate limit exceeded: free-models-per-day. Add 10 credits to unlock 1000 free model requests per day: "
         "https://openrouter.ai/settings/credits")
UPSTREAM = "Error: 429 glm-5.3:free is temporarily rate-limited upstream. Please retry shortly."
SPENT = "Error: Free usage limit reached."


class Models(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for mock in (patch.object(project_chat, "checks_path", return_value=Path(tmp.name) / "checks.json"),
                     patch.object(router, "runnable_here", return_value=True), patch.object(llm, "LOGS_DIR", Path(tmp.name)),
                     patch("orchestrator.permissions.enforceable", return_value=True), patch.object(llm, "_ready_ids", return_value=[]),
                     patch("orchestrator.project_setup.models_ready_here", side_effect=lambda *_: list(self.ready))):
            mock.start()
            self.addCleanup(mock.stop)
        self.ready: list[str] = []

    def ask(self, answers: dict[str, str], models: list[str], *, automatic: bool = False) -> tuple[list[str], str, str]:
        """Runs a review: (the models asked, the one that answered, the error). `answers` maps a model to its error; others answer."""
        asked: list[str] = []

        def single(model, *_args, **_kwargs):
            asked.append(model)
            if model in answers:
                raise RuntimeError(answers[model])
            return "Looks right."
        job = {"free_only": True, "models_automatic": automatic}
        with patch.object(llm, "_run_llm_single", side_effect=single), patch.object(llm, "_job_record", return_value=job), \
                contextlib.redirect_stdout(io.StringIO()):
            try:
                _, used, _ = llm.run_llm(models[0], "Review it", role="reviewer", allowed_models=models, raw=True)
                return asked, used, ""
            except RuntimeError as exc:
                return asked, "", str(exc)


class CyclingTests(Models):
    def test_one_models_limit_does_not_leave_out_the_others_of_its_service(self):
        asked, used, _ = self.ask({OPEN: UPSTREAM}, [OPEN, OPEN2])
        self.assertEqual((asked, used), ([OPEN, OPEN2], OPEN2))
        self.assertIsNotNone(project_chat.out_of_usage(OPEN))
        self.assertIsNone(project_chat.out_of_usage(OPEN2))
        self.assertEqual(project_chat.usage_holds(), [], "the service itself has usage left")

    def test_a_spent_allowance_skips_the_rest_of_that_service_only(self):
        asked, used, _ = self.ask({OPEN: DAILY}, [OPEN, OPEN2, ZEN])
        self.assertEqual((asked, used), ([OPEN, ZEN], ZEN))
        self.assertIsNotNone(project_chat.out_of_usage(OPEN2))

    def test_every_free_model_is_asked_before_giving_up(self):
        everyone = [OPEN, OPEN2, ZEN, ZEN2, LOCAL]
        asked, _, error = self.ask(dict.fromkeys(everyone, UPSTREAM) | {LOCAL: "connection refused"}, everyone)
        self.assertEqual((sorted(asked), asked[-1]), (sorted(everyone), LOCAL))
        self.assertEqual((blockers.detect(error) or {}).get("kind"), "usage_limit")

    def test_the_model_on_this_computer_is_last_and_steps_in_when_the_rest_are_held(self):
        self.assertEqual(router.get_prioritized_models("reviewer", [LOCAL, ZEN], free_only=True), [ZEN, LOCAL])
        project_chat.record_out_of_usage(ZEN, SPENT)
        self.assertEqual(self.ask({}, [LOCAL, ZEN])[:2], ([LOCAL], LOCAL))
        self.assertEqual(router.get_prioritized_models("builder", [LOCAL, ZEN], free_only=True), [], "it can't change files")
        self.assertEqual(router.get_prioritized_models("reviewer", [LOCAL, ZEN]), [], "with paid models allowed, nothing changes")

    def test_a_free_model_connected_later_is_used_unless_the_person_chose_the_list(self):
        project_chat.record_out_of_usage(ZEN, SPENT)
        self.ready = [ZEN, OPEN]
        self.assertEqual(self.ask({}, [ZEN], automatic=True)[:2], ([OPEN], OPEN))
        asked, _, error = self.ask({}, [ZEN])
        self.assertEqual(asked, [])
        self.assertIn("usage limit", error)


class LimitNotMissingSetupTests(Models):
    def test_the_reported_job_waits_for_the_limit_instead_of_asking_to_install_something(self):
        project_chat.record_out_of_usage(ZEN, SPENT)
        project_chat.record_out_of_usage(OPEN, DAILY)
        with patch.object(router, "runnable_here", return_value=False):  # the local model isn't set up
            asked, _, error = self.ask({}, [LOCAL, ZEN, ZEN2, OPEN])
        self.assertEqual(asked, [])
        self.assertNotRegex(error, "can't|Install|Kilo")
        self.assertIn("OpenCode is out of usage (2 models)", error)
        found = blockers.detect(f"The review couldn't run. {error}") or {}
        self.assertEqual((found["kind"], found["title"]), ("usage_limit", "AI usage limit reached"))
        first = min(float(hold["until"]) for hold in project_chat.usage_holds())
        self.assertTrue(0 <= found["until"] - first <= 60, "the first one back, never before it is")

    def test_a_limit_that_resets_tomorrow_is_still_a_limit(self):
        tomorrow = (time.time() // 60 + 60 * 30) * 60
        with patch.object(project_chat, "load_checks", return_value={"limit:openrouter": {"family": "openrouter", "until": tomorrow}}):
            line = llm.left_out([OPEN], [])[0]
        found = blockers.detect(f"No model could answer (tried: x). Last error: 400 Bad Request Not asked: {line}.") or {}
        self.assertEqual((found.get("kind"), found.get("until")), ("usage_limit", tomorrow))

    def test_a_task_is_not_missing_a_prerequisite_while_its_models_are_out_of_usage(self):
        job = {"free_only": True, "allowed_models": [ZEN], "plan": {"tasks": [{"title": "Build it"}]}}
        project_chat.record_out_of_usage(ZEN, SPENT)
        self.assertEqual(capability_checks.task_blocks(job), [])
        self.assertEqual(len(capability_checks.task_blocks({**job, "allowed_models": [LOCAL]})), 1)

    def test_a_model_that_can_do_the_work_is_never_said_to_be_unable(self):
        needed = capability_checks.needs("reviewer")
        said = capability_checks.explain(needed, "reviewer", [LOCAL, ZEN], True, [])
        self.assertIn(f"{ZEN} can, but can't be used on this computer at the moment.", said)
        self.assertNotIn(LOCAL, said)
        self.assertIn(f"{LOCAL} can't", capability_checks.explain(needed, "reviewer", [LOCAL], True, []))


class ResetTests(unittest.TestCase):
    def test_openrouters_daily_allowance_is_back_at_midnight_utc(self):
        now = datetime.fromisoformat("2026-12-30T06:50:00+00:00").timestamp()
        self.assertEqual(usage_limits.until(DAILY, now), datetime.fromisoformat("2026-12-31T00:00:00+00:00").timestamp())
        self.assertEqual(usage_limits.detect(DAILY), "usage")
        self.assertEqual(usage_limits.until("Rate limit exceeded: free-models-per-min.", now), now + usage_limits.DEFAULT_RATE_HOLD)

    def test_opencodes_own_words_are_read(self):
        text = "Free usage exceeded, subscribe to Go. Retrying in 50427s"
        self.assertEqual((usage_limits.detect(text), usage_limits.until(text, 1000.0)), ("usage", 51427.0))

    def test_only_a_services_passing_limit_is_one_models_alone(self):
        for model, message, alone in ((OPEN, UPSTREAM, True), (ZEN, "Rate limit exceeded. Please try again later.", True), (OPEN, DAILY, False),
                                      (OPEN, "Rate limit exceeded: free-models-per-min.", False), (ZEN, SPENT, False),
                                      ("claude-sonnet-5", "429 Too Many Requests", False), (OPEN, "connection refused", False)):
            with self.subTest(message, model=model):
                self.assertEqual(usage_limits.one_model_only(model, message), alone)

    def test_the_wait_named_in_an_error_is_read_back(self):
        soon, later = (time.time() // 60 + 5) * 60, (time.time() // 60 + 60 * 40) * 60
        checks = {f"limit:{OPEN}": {"family": "openrouter", "one_model": True, "until": soon}, "limit:opencode-zen": {"family": "opencode-zen", "until": later}}
        with patch.object(project_chat, "load_checks", return_value=checks):
            lines = llm.left_out([OPEN, ZEN], [])
        self.assertRegex(lines[0], r"^OpenRouter rate limited 1 model; try again ")
        self.assertEqual([usage_limits.until(line) for line in lines], [soon, later])


if __name__ == "__main__":
    unittest.main()
