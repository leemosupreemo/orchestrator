from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT_DIR))
sys.path.insert(0, str(ROOT_DIR / "orchestrator" / "scripts"))

import llm  # noqa: E402
from model_router import ModelRole  # noqa: E402

MODEL = "opencode/nemotron-3-ultra-free"
PROSE = "I analysed the code and saved the plan to plan.json. One clarification: should length count punctuation?"
PLAN = '```json\n{"title": "Add bonus", "tasks": []}\n```'


class JsonRetryTests(unittest.TestCase):
    def test_a_model_with_two_unusable_replies_is_asked_last_for_the_rest_of_the_run(self):
        other = "gpt-5.5"
        asked = []
        def reply(model, *_, **__):
            asked.append(model)
            return PROSE if model == MODEL and len(asked) % 2 else PLAN      # each first reply is unreadable, each correction is fine
        def plan(models, **more):
            asked.clear()
            with patch.object(llm, "get_prioritized_models", return_value=list(models)), patch.object(llm, "_run_llm_single", side_effect=reply), \
                 patch.object(llm.AttemptAudit, "recent_cooldowns", return_value={}):
                return llm.run_llm(MODEL, "PLAN IT", allowed_models=models, role=ModelRole.PLANNER, **more)[1]
        self.assertEqual([plan([MODEL, other]), plan([MODEL, other])], [MODEL, MODEL])
        self.assertEqual(plan([MODEL, other], preferred_model=MODEL), other)  # even when the last step preferred it
        self.assertEqual(asked, [other])
        self.assertEqual(plan([MODEL]), MODEL)                               # the only model allowed is still used
        with patch.object(llm, "get_prioritized_models", return_value=[MODEL]), patch.object(llm, "_run_llm_single", return_value=PLAN):
            llm.run_llm(MODEL, "PLAN IT", allowed_models=[MODEL], role=ModelRole.PLANNER)
        self.assertEqual(plan([MODEL, other]), MODEL)                        # a clean answer earns its place back

    def test_outdated_codex_updates_once_and_retries_same_model(self):
        model = "gpt-5.5"
        error = RuntimeError("Please update your CLI to version 2.0 or newer")
        with patch.object(llm, "get_prioritized_models", return_value=[model]), \
             patch.object(llm, "_run_llm_single", side_effect=[error, PLAN]) as run, \
             patch.object(llm.ai_tool_updates, "update_tool", return_value=(True, "Updated codex.")) as update:
            _, used, _ = llm.run_llm(model, "PLAN IT", allowed_models=[model], role=ModelRole.PLANNER)
        self.assertEqual(used, model)
        self.assertEqual(run.call_count, 2)
        update.assert_called_once_with("codex")

    def test_deactivated_pool_model_does_not_trigger_tool_update(self):
        with patch.object(llm, "get_prioritized_models", return_value=["pool"]), \
             patch.object(llm, "_run_llm_single", side_effect=RuntimeError("Model version qvml0p9 is deactivated")), \
             patch.object(llm.ai_tool_updates, "update_tool") as update, \
             patch.object(llm, "_auth_fallback_models", return_value=[]):
            with self.assertRaises(RuntimeError):
                llm.run_llm("pool", "PLAN IT", allowed_models=["pool"], role=ModelRole.PLANNER)
        update.assert_not_called()

    def test_outdated_opencode_is_upgraded_once_and_same_model_retried(self):
        error = RuntimeError("Error: OpenCode 1.18.0 or newer is required to use the free tier")
        with patch.object(llm, "get_prioritized_models", return_value=[MODEL]), \
             patch.object(llm, "_run_llm_single", side_effect=[error, PLAN]) as run, \
             patch.object(llm, "upgrade_opencode", return_value=True) as upgrade:
            out, used, _ = llm.run_llm(MODEL, "PLAN IT", allowed_models=[MODEL], role=ModelRole.PLANNER)
        self.assertEqual((out, used), (PLAN, MODEL))
        self.assertEqual(run.call_count, 2)
        upgrade.assert_called_once()

    def test_failed_upgrade_skips_other_opencode_models_and_uses_allowed_fallback(self):
        other = "opencode/beam-free"
        fallback = "gpt-5.5"
        error = RuntimeError("Error: OpenCode 1.18.0 or newer is required to use the free tier")
        with patch.object(llm, "get_prioritized_models", return_value=[MODEL, other, fallback]), \
             patch.object(llm, "_run_llm_single", side_effect=[error, PLAN]) as run, \
             patch.object(llm, "upgrade_opencode", return_value=False) as upgrade:
            _, used, _ = llm.run_llm(MODEL, "PLAN IT", allowed_models=[MODEL, other, fallback], role=ModelRole.PLANNER)
        self.assertEqual(used, fallback)
        self.assertEqual([call.args[0] for call in run.call_args_list], [MODEL, fallback])
        upgrade.assert_called_once()

    def test_failed_free_models_report_distinct_causes_concisely(self):
        models = [MODEL, "deepseek", "pool"]
        errors = [RuntimeError("Error: OpenCode 1.18.0 or newer is required to use the free tier"),
                  "not JSON", "still not JSON",
                  RuntimeError("400 Bad Request: Model version qvml0p9 is deactivated")]
        with patch.object(llm, "get_prioritized_models", return_value=models), \
             patch.object(llm, "_run_llm_single", side_effect=errors), \
             patch.object(llm, "upgrade_opencode", return_value=False), \
             patch.object(llm, "_auth_fallback_models", return_value=[]):
            with self.assertRaises(RuntimeError) as ctx:
                llm.run_llm(MODEL, "PLAN IT", allowed_models=models, role=ModelRole.PLANNER)
        self.assertEqual(str(ctx.exception), "No model could answer. OpenCode needs an update; DeepSeek returned invalid JSON; Poolside's model is deactivated. See the run log for details.")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {"ORCHESTRATOR_USER_STATE_DIR": self.tmp.name})
        self.env.start()
        llm._unusable_replies.clear()
        self.addCleanup(llm._unusable_replies.clear)

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def run_llm(self, replies, role=ModelRole.PLANNER, allowed=None):
        prompts = []

        def fake(model, prompt, cwd, timeout, role=None, session_id=None, images=None, **_options):  # on_chunk, protected_paths, web, raw
            prompts.append(prompt)
            return replies.pop(0)

        with patch.object(llm, "_run_llm_single", side_effect=fake):
            return llm.run_llm(MODEL, "PLAN IT", allowed_models=allowed or [MODEL], role=role), prompts

    def test_a_model_that_answers_in_prose_is_asked_once_to_restate_it_as_json(self):
        (out, model, _), prompts = self.run_llm([PROSE, PLAN])
        self.assertEqual((out, model), (PLAN, MODEL))
        self.assertEqual(len(prompts), 2)
        self.assertTrue(prompts[0].startswith("PLAN IT"))  # then the project's instructions
        self.assertTrue(prompts[1].startswith("PLAN IT"))
        self.assertIn("FORMAT CORRECTION", prompts[1])
        self.assertIn("Do not write it to a file", prompts[1])

    def test_valid_json_costs_no_extra_call(self):
        (_, _, _), prompts = self.run_llm([PLAN])
        self.assertEqual(len(prompts), 1)

    def test_login_fragment_is_retried_then_one_allowed_fallback_plans_the_request(self):
        from new_job import execution_plan_problem
        fragment = '{"title":"Checking Login Functionality","area":"Lobby"}'
        valid = '{"tasks":[{"description":"Check Camelot Hills NPC placements","tests":["Compare zone spawns"]}]}'
        fallback = "gpt-5.5"
        with patch.object(llm, "get_prioritized_models", return_value=[MODEL, fallback, "deepseek"]), \
             patch.object(llm, "model_usable", return_value=True), patch.object(llm, "runnable_here", return_value=True), \
             patch.object(llm, "_run_llm_single", side_effect=[fragment, fragment, valid]) as call:
            reply, used, _ = llm.run_llm(MODEL, "Check Camelot Hills NPC placements", role=ModelRole.PLANNER,
                                         allowed_models=[MODEL, fallback], response_problem=execution_plan_problem)
        self.assertEqual((reply, used), (valid, fallback))
        self.assertEqual([c.args[0] for c in call.call_args_list], [MODEL, MODEL, fallback])
        self.assertIn("actionable implementation task", call.call_args_list[1].args[1])

    def test_invalid_reviews_exhaust_three_attempts_without_acceptance(self):
        from new_job import review_problem
        fallback = "gpt-5.5"
        with patch.object(llm, "get_prioritized_models", return_value=[MODEL, fallback]), \
             patch.object(llm, "model_usable", return_value=True), patch.object(llm, "runnable_here", return_value=True), \
             patch.object(llm, "_run_llm_single", return_value='{"comments":"Looks good"}') as call:
            with self.assertRaisesRegex(RuntimeError, "comments"):
                llm.run_llm(MODEL, "Review this existing plan", role=ModelRole.VERIFIER,
                            allowed_models=[MODEL, fallback], response_problem=review_problem)
        self.assertEqual([c.args[0] for c in call.call_args_list], [MODEL, MODEL, fallback])

    def test_a_job_logs_format_failure_and_the_actual_fallback(self):
        fallback = "gpt-5.5"  # shipped with the app, so the test doesn't depend on this computer's sign-ins
        logs = Path(self.tmp.name)
        with patch.object(llm, "LOGS_DIR", logs), patch.object(llm, "runnable_here", return_value=True), \
             patch.object(llm, "model_usable", return_value=True), \
             patch.object(llm, "get_prioritized_models", return_value=[MODEL, fallback]), \
             patch.object(llm, "_run_llm_single", side_effect=[PROSE, PROSE, PLAN]):
            _, used, _ = llm.run_llm(MODEL, "PRIVATE BRIEF", allowed_models=[MODEL, fallback],
                                     role=ModelRole.PLANNER, job_type="feature", job_id="job-1")
        raw = (logs / "model-attempts.jsonl").read_text()
        first, second, comparison = map(json.loads, raw.splitlines())
        self.assertEqual(used, fallback)
        self.assertEqual((first["model"], first["result"], first["format_retry"]), (MODEL, "invalid_json", True))
        self.assertEqual((second["model"], second["result"]), (fallback, "response_accepted"))
        self.assertEqual((comparison["requested_model"], comparison["actual_model"]), (MODEL, fallback))
        self.assertEqual({first["call_id"], second["call_id"], comparison["call_id"]}, {first["call_id"]})
        self.assertNotIn("PRIVATE BRIEF", raw)
        self.assertNotIn(PROSE, raw)

    def test_a_job_logs_provider_and_execution_failures_without_raw_errors(self):
        cases = (
            (RuntimeError("401 OAuth access token has expired"), "auth"),
            (RuntimeError("Claude AI usage limit reached. Try again in 2 hours"), "quota"),
            (RuntimeError("model not found"), "unavailable"),
            (llm.LLMTimeoutError(MODEL, 30, 30.0, 100, 0, ""), "timeout"),
            (RuntimeError("CLI exited unexpectedly"), "execution_error"),
        )
        for error, result in cases:
            with self.subTest(result=result), tempfile.TemporaryDirectory() as tmp:
                logs = Path(tmp)
                with patch.object(llm, "LOGS_DIR", logs), patch.object(llm, "runnable_here", return_value=True), \
                     patch.object(llm, "get_prioritized_models", return_value=[MODEL]), \
                     patch.object(llm, "_auth_fallback_models", return_value=[]), \
                     patch.object(llm, "SIGN_IN_RETRY_AFTER", 0), \
                     patch.object(llm, "_run_llm_single", side_effect=error):
                    with self.assertRaisesRegex(RuntimeError, "No model could answer"):
                        llm.run_llm(MODEL, "PRIVATE BRIEF", allowed_models=[MODEL],
                                    role=ModelRole.PLANNER, job_type="feature")
                raw = (logs / "model-attempts.jsonl").read_text()
                attempt, comparison = map(json.loads, raw.splitlines())
                self.assertEqual((attempt["model"], attempt["result"]), (MODEL, result))
                self.assertIsNone(comparison["actual_model"])
                self.assertNotIn(str(error), raw)

    def test_shadow_can_recommend_another_model_without_changing_the_live_pick(self):
        fallback = "gpt-5.5"  # shipped with the app, so the test doesn't depend on this computer's sign-ins
        logs = Path(self.tmp.name)
        path = logs / "model-attempts.jsonl"
        audit = llm.AttemptAudit(path, ModelRole.PLANNER, "feature", [MODEL, fallback])
        for _ in range(3):
            audit.record(MODEL, "invalid_json", 1.0)
            audit.record(fallback, "response_accepted", 1.0)
        with patch.object(llm, "LOGS_DIR", logs), patch.object(llm, "runnable_here", return_value=True), \
             patch.object(llm, "model_usable", return_value=True), \
             patch.object(llm, "get_prioritized_models", return_value=[MODEL, fallback]), \
             patch.object(llm, "_run_llm_single", return_value=PLAN) as runner:
            _, used, _ = llm.run_llm(MODEL, "PLAN IT", allowed_models=[MODEL, fallback],
                                     role=ModelRole.PLANNER, job_type="feature")
        comparison = json.loads(path.read_text().splitlines()[-1])
        self.assertEqual((comparison["recommended_model"], comparison["actual_model"]), (fallback, MODEL))
        self.assertEqual(used, MODEL)
        self.assertEqual(runner.call_count, 1)
        self.assertEqual(runner.call_args.args[0], MODEL)

    def test_a_model_that_still_fails_after_the_retry_is_reported_not_looped(self):
        with self.assertRaises(RuntimeError) as ctx:
            self.run_llm([PROSE, PROSE, PROSE])
        self.assertIn("produced invalid JSON", str(ctx.exception))

    def test_roles_that_do_not_need_json_are_left_alone(self):
        (out, _, _), prompts = self.run_llm([PROSE], role=ModelRole.REVIEWER)
        self.assertEqual((out, len(prompts)), (PROSE, 1))

    def test_extract_json_block_prioritizes_dict_over_preceding_list_block(self):
        text = (
            "Here are the files I examined:\n"
            "```json\n"
            '["Tests/AuthTests.swift", "Sources/Auth.swift"]\n'
            "```\n\n"
            "Here is the plan:\n"
            "```json\n"
            '{"title": "Expand Auth Coverage", "summary": "Audit auth", "tasks": []}\n'
            "```"
        )
        extracted = llm.extract_json_block(text)
        self.assertIn('"title": "Expand Auth Coverage"', extracted)

    def test_extract_json_block_balanced_braces_with_preceding_brackets(self):
        text = (
            "In [Tests/AppTests.swift] we found gaps.\n"
            'Plan: {"title": "Coverage Plan", "summary": "Audit", "tasks": []}'
        )
        extracted = llm.extract_json_block(text)
        self.assertEqual(extracted, '{"title": "Coverage Plan", "summary": "Audit", "tasks": []}')

    def test_json_comments_preserve_urls_and_source_inside_strings(self):
        payload = {"files": [{"content": '<svg xmlns="http://www.w3.org/2000/svg"/> // literal'}]}
        encoded = json.dumps(payload)
        for text in (encoded, "```json\n" + encoded + "\n```", "Here is the output: " + encoded):
            with self.subTest(text=text):
                self.assertEqual(json.loads(llm.extract_json_block(text)), payload)
        self.assertEqual(json.loads(llm.extract_json_block('{"url": "https://example.com", // comment\n "ok": true}')),
                         {"url": "https://example.com", "ok": True})

    def test_protected_paths_apply_to_the_json_restatement(self):
        protected = [Path("/project")]
        with patch.object(llm, "_run_llm_single", side_effect=[PROSE, PLAN]) as single:
            llm.run_llm(MODEL, "PLAN IT", allowed_models=[MODEL], role=ModelRole.BUILDER,
                        protected_paths=protected)
        self.assertEqual(single.call_count, 2)
        self.assertTrue(all(call.kwargs["protected_paths"] == protected for call in single.call_args_list))

    def test_extract_json_block_strips_ansi_escapes(self):
        # ANSI color codes and cursor movement codes (e.g. from Ollama or terminal output)
        text = (
            "\x1b[32m```json\n"
            '{\x1b[1m"title"\x1b[0m: "Coverage Plan", "summary": "Audit persistence\x1b[3D\x1b[K and state", "tasks": []}\n'
            "```\x1b[0m"
        )
        extracted = llm.extract_json_block(text)
        self.assertNotIn("\x1b", extracted)
        parsed = json.loads(extracted)
        self.assertEqual(parsed["title"], "Coverage Plan")
        self.assertEqual(parsed["summary"], "Audit persistence and state")


class FormatRepairTests(unittest.TestCase):
    """A reply in the wrong format is reformatted, not rebuilt, and what it cost is recorded."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patches = [patch.dict(os.environ, {"ORCHESTRATOR_USER_STATE_DIR": self.tmp.name}),
                        patch.object(llm, "LOGS_DIR", Path(self.tmp.name))]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    BUILD = 'Build it.\nReply with a single JSON object with these fields:\n{"summary": "what changed", "test_command": "how"}\n'

    def run_build(self, replies, prompt=None, role=ModelRole.BUILDER):
        calls = []

        def fake(model, sent, cwd, timeout, **options):
            calls.append((sent, cwd, options))
            return replies.pop(0)

        with patch.object(llm, "_run_llm_single", side_effect=fake):
            out, _, _ = llm.run_llm(MODEL, prompt or self.BUILD, allowed_models=[MODEL], role=role)
        return out, calls

    def test_a_finished_build_reported_in_prose_is_reformatted_not_rebuilt(self):
        out, calls = self.run_build(["Done: added the button and ran the tests.", '{"summary": "added the button"}'])
        self.assertEqual(out, '{"summary": "added the button"}')
        sent, cwd, options = calls[1]
        self.assertIn("FORMAT CORRECTION", sent)
        self.assertIn('"test_command": "how"', sent)
        self.assertIn("added the button and ran the tests", sent)
        self.assertNotIn("Build it.", sent)  # the task isn't sent again
        # In an empty folder, without the right to edit, and with the project read-only.
        self.assertTrue(cwd and cwd != llm.ROOT)
        self.assertIsNone(options.get("role"))
        self.assertTrue(options["protected_paths"])

    def test_broken_json_is_reformatted_for_any_role_but_a_cut_off_or_described_answer_is_asked_again(self):
        broken = '{"summary": "a "quoted" word"}'
        _, calls = self.run_build([broken, '{"summary": "a quoted word"}'], role=ModelRole.PLANNER)
        self.assertNotIn("Build it.", calls[1][0])
        for reply in ('{"summary": "cut off", "tasks": [{"title": "x"', "I wrote the plan to plan.json."):
            _, calls = self.run_build([reply, '{"summary": "ok"}'], role=ModelRole.PLANNER)
            self.assertTrue(calls[1][0].startswith("Build it."), reply)

    def test_a_reformat_that_finds_nothing_falls_back_to_asking_again(self):
        out, calls = self.run_build(["I saved my answer to a file.", "{}", '{"summary": "ok"}'])
        self.assertEqual(out, '{"summary": "ok"}')
        self.assertEqual(len(calls), 3)
        self.assertTrue(calls[2][0].startswith("Build it."))

    def test_a_trailing_comma_costs_no_extra_call(self):
        reply = '{"summary": "ok, ]", "files": ["a",],}'
        self.assertEqual(json.loads(llm.extract_json_block(reply)), {"summary": "ok, ]", "files": ["a"]})  # text is left alone
        _, calls = self.run_build([reply])
        self.assertEqual(len(calls), 1)

    def test_the_attempt_log_counts_every_call_and_keeps_reported_tokens_apart_from_estimates(self):
        def fake(model, sent, cwd, timeout, **options):
            llm._note_call("codex exec", "not json", "tokens used\n12,345\n")
            return replies.pop(0)

        replies = ["I saved my answer to a file.", "{}", '{"summary": "ok"}']
        with patch.object(llm, "_run_llm_single", side_effect=fake):
            llm.run_llm(MODEL, self.BUILD, allowed_models=[MODEL], role=ModelRole.BUILDER)
        rows = [json.loads(line) for line in (llm.LOGS_DIR / "model-attempts.jsonl").read_text().splitlines()]
        usage = next(r for r in rows if r["kind"] == "attempt")["usage"]
        self.assertEqual((usage["calls"], usage["provider_tokens"], usage["provider_calls"]), (3, 37035, 3))
        self.assertGreater(usage["prompt_chars"], 2 * len(self.BUILD))
        self.assertGreater(usage["est_input_tokens"], 0)


if __name__ == "__main__":
    unittest.main()
