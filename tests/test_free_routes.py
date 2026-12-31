"""Free routes must preserve provider IDs, quotas, model capabilities and independent judgments."""
import importlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from orchestrator import model_stats, project_chat
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "orchestrator" / "scripts"))
llm = importlib.import_module("llm")
registry = importlib.import_module("model_registry")
router = importlib.import_module("model_router")

ZEN = "opencode/nemotron-3.5-lightning-free"
VISION = "opencode/mimo-v2.6-flash-free"
NAMED_VL = "opencode/nemotron-3.5-super-vl-free"  # OpenCode passes it no images, whatever its name says
ROUTER = "openrouter/nvidia/nemotron-3.5-lightning:free"
GLM = "openrouter/z-ai/glm-5.3:free"


class FreeRoutes(unittest.TestCase):
    def test_curated_routes(self):
        models = {m.id: m for m in registry.load_bundled_models() if m.family == "opencode" and m.context_tokens}
        self.assertTrue({ZEN, VISION, NAMED_VL, ROUTER, GLM, "openrouter/prime-intellect/intellect-4:free",
                         "openrouter/recursive/flint-v1.1:free", "opencode/deepseek-v4.1-flash-free",
                         "openrouter/google/gemma-4-31b-it:free"} <= models.keys())
        for mid, m in models.items():
            self.assertTrue(registry.free_endpoint(mid))
            self.assertEqual(m.cost_factor, 0)
        self.assertEqual(models[GLM].context_tokens, 1048576)
        self.assertIn("vision", registry.abilities(models[VISION]))
        self.assertNotIn("vision", registry.abilities(models[ZEN]))
        self.assertNotIn("vision", registry.abilities(models[NAMED_VL]))
        self.assertTrue(models[NAMED_VL].text_input_only)
        self.assertEqual(llm.model_cli(GLM), "opencode")
        self.assertIn("--model " + GLM + " ", llm.get_llm_command(GLM, "input"))

    def test_visual_filter_and_performance_tiebreaker_stay_within_allowlist(self):
        with patch.object(router, "model_usable", return_value=True):
            self.assertEqual(router.get_prioritized_models("reviewer", [GLM, VISION], required_abilities={"vision"}, free_only=True), [VISION])
            with patch.object(model_stats, "builder_preferences", return_value={ROUTER: 1, GLM: 1}):
                self.assertEqual(router.get_prioritized_models("builder", [ZEN, ROUTER], free_only=True), [ROUTER, ZEN])

    def test_cache_prices_and_retirement(self):
        paid = ["openrouter/vendor/paid", "opencode/not-free-preview", "google/foo-free", "opencode/carefree"]
        with patch.object(registry, "read_provider_cache", return_value={"opencode": [GLM, *paid, "groq/x-free"]}):
            found = {m.id: m.cost_factor for m in registry.opencode_models_metadata()}
            self.assertNotIn("groq/x-free", found)
            self.assertEqual(found[GLM], 0)
            self.assertTrue(all(found[m] > 0 for m in paid))
            self.assertEqual(router.get_prioritized_models("builder", [ZEN], free_only=True), [])

    def test_only_the_same_provider_can_retire_an_openrouter_route(self):
        with patch.object(registry, "read_provider_cache", return_value={"opencode": [ZEN]}):
            self.assertTrue(registry.model_usable(registry.get_model(GLM)))
        with patch.object(registry, "read_provider_cache", return_value={"opencode": [ZEN, ROUTER]}):
            self.assertFalse(registry.model_usable(registry.get_model(GLM)))

    def test_opencode_silent_free_limit_log_error_is_detected_immediately(self):
        from datetime import datetime, timezone
        import time

        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp)
            log_file = log_dir / "2026-12-29T000000.log"
            now_wall = time.time()
            old_ts = datetime.fromtimestamp(now_wall - 60, tz=timezone.utc).isoformat().replace("+00:00", "Z")
            new_ts = datetime.fromtimestamp(now_wall + 0.5, tz=timezone.utc).isoformat().replace("+00:00", "Z")
            old_line = (
                f'timestamp={old_ts} level=ERROR run=old message="stream error" '
                'providerID=opencode modelID=deepseek-v4.1-flash-free '
                'error.error="AI_APICallError: Free usage limit reached."\n'
            )
            log_file.write_text(old_line, encoding="utf-8")
            offsets = llm._opencode_log_offsets(log_dir)
            # Pre-existing error line before the call started must be ignored.
            self.assertIsNone(llm._find_opencode_fatal_log_error(
                "opencode/deepseek-v4.1-flash-free", offsets, since_wall=now_wall, log_dir=log_dir,
            ))
            # Error for another model must be ignored.
            other_line = (
                f'timestamp={new_ts} level=ERROR run=new message="stream error" '
                'providerID=opencode modelID=other-model '
                'error.error="AI_APICallError: Free usage limit reached."\n'
            )
            with log_file.open("a", encoding="utf-8") as fh:
                fh.write(other_line)
            self.assertIsNone(llm._find_opencode_fatal_log_error(
                "opencode/deepseek-v4.1-flash-free", offsets, since_wall=now_wall, log_dir=log_dir,
            ))
            # Matching fatal quota error written after start is returned immediately.
            hit_line = (
                f'timestamp={new_ts} level=ERROR run=new message="stream error" '
                'providerID=opencode modelID=deepseek-v4.1-flash-free '
                'error.error="AI_APICallError: Free usage limit reached. Subscribe to OpenCode Go."\n'
            )
            with log_file.open("a", encoding="utf-8") as fh:
                fh.write(hit_line)
            found = llm._find_opencode_fatal_log_error(
                "opencode/deepseek-v4.1-flash-free", offsets, since_wall=now_wall, log_dir=log_dir,
            )
            self.assertIn("Free usage limit reached", found or "")
            self.assertTrue(llm.is_quota_error(found or ""))

            # Upstream OpenRouter rate-limits and provider safety outages also abort immediately instead of burning ~80s.
            upstream_line = (
                f'timestamp={new_ts} level=ERROR run=new2 message="stream error" '
                'providerID=openrouter modelID=nvidia/nemotron-3.5-super-vl:free '
                'error.error="AI_APICallError: [Nvidia] content safety screening is temporarily unavailable"\n'
            )
            rate_line = (
                f'timestamp={new_ts} level=ERROR run=new3 message="stream error" '
                'providerID=openrouter modelID=prime-intellect/intellect-4:free '
                'error.error="AI_APICallError: [PrimeIntellect] prime-intellect/intellect-4:free is temporarily rate-limited upstream."\n'
            )
            with log_file.open("a", encoding="utf-8") as fh:
                fh.write(upstream_line + rate_line)
            self.assertIn("safety screening", llm._find_opencode_fatal_log_error(
                "openrouter/nvidia/nemotron-3.5-super-vl:free", dict(offsets), since_wall=now_wall, log_dir=log_dir,
            ) or "")
            self.assertIn("rate-limited upstream", llm._find_opencode_fatal_log_error(
                "openrouter/prime-intellect/intellect-4:free", dict(offsets), since_wall=now_wall, log_dir=log_dir,
            ) or "")

    def test_first_output_limit_caps_silent_hangs_without_cutting_short_timeouts(self):
        self.assertEqual(llm._first_output_limit(1200, "openrouter/z-ai/glm-5.3:free"), 180)
        self.assertEqual(llm._first_output_limit(900, "ollama/qwen3:32b"), 240)
        self.assertEqual(llm._first_output_limit(60, "openrouter/z-ai/glm-5.3:free"), 60)

    def test_quota_skips_siblings_even_when_persistent_hold_cannot_be_saved(self):
        candidates = [ZEN, VISION, GLM]
        with patch.object(llm, "get_prioritized_models", return_value=candidates.copy()), \
             patch.object(llm, "_out_of_usage", return_value=None), \
             patch("orchestrator.project_chat.record_out_of_usage", side_effect=OSError), \
             patch.object(llm, "_run_llm_single", side_effect=[RuntimeError("Free usage limit reached"), '{"ok": true}']) as run:
            _, used, _ = llm.run_llm(ZEN, "Check the plan", role="planner", allowed_models=candidates)
        self.assertEqual(used, GLM)
        self.assertEqual([c.args[0] for c in run.call_args_list], [ZEN, GLM])

    def test_what_was_never_asked_is_named_with_when_it_is_back(self):
        """The reported review: eight OpenCode models were left out without a word, and only the last model's own error was shown."""
        import contextlib
        import io
        import time
        from datetime import datetime
        from orchestrator import blockers, usage_limits
        until = (time.time() // 60 + 90) * 60
        zen = {"family": project_chat._family_of(ZEN), "kind": "usage", "until": until, "reason": "out of usage"}
        checks = {f"limit:{zen['family']}": zen, VISION: {"ok": False, "reason": "it isn't available from this provider", "at": time.time()}}
        said = io.StringIO()
        with patch.object(project_chat, "load_checks", return_value=checks), patch.object(llm, "get_prioritized_models", return_value=[GLM]), \
             patch.object(llm, "_run_llm_single", side_effect=RuntimeError("400 Bad Request: Model version x is deactivated")), \
             patch("orchestrator.project_chat.record_model_failure"), contextlib.redirect_stdout(said), self.assertRaises(RuntimeError) as failed:
            llm.run_llm(GLM, "Review it", role="reviewer", allowed_models=[ZEN, GLM])
        self.assertIn("OpenCode is out of usage (1 model); its limit resets", said.getvalue())
        self.assertIn("deactivated", str(failed.exception))
        self.assertEqual(usage_limits.until(str(failed.exception)), until)
        self.assertEqual((blockers.detect(str(failed.exception)) or {}).get("until"), until)
        with patch.object(project_chat, "load_checks", return_value={}):
            self.assertEqual(llm.left_out([ZEN, GLM], [GLM]), [])
        self.assertTrue(datetime.fromtimestamp(until))

    def test_a_reset_on_another_day_is_still_read_as_a_usage_limit(self):
        import time
        from orchestrator import blockers
        until = (time.time() // 60 + 26 * 60) * 60
        checks = {f"limit:{project_chat._family_of(ZEN)}": {"family": project_chat._family_of(ZEN), "until": until}}
        with patch.object(project_chat, "load_checks", return_value=checks):
            line = llm.left_out([ZEN, GLM], [GLM])[0]
        self.assertEqual((blockers.detect(f"No model could answer. {line}") or {}).get("until"), until)

    def test_performance_uses_independent_evidence(self):
        trial = dict(builder=ZEN, judge=GLM, used=True, verdict="met", case="one", verified=True, minutes=2)
        self.assertFalse(model_stats.benchmark_results([{**trial, "judge": ROUTER}], "met", "miss"))
        records = model_stats.benchmark_results([trial] * 4 + [{**trial, "case": "two", "verdict": "miss"}], "met", "miss")
        self.assertEqual(records[ZEN]["false_completions"], 1)
        with tempfile.TemporaryDirectory() as tmp, patch("orchestrator.project_config.user_state_dir", return_value=Path(tmp)):
            path = Path(tmp) / "builder-benchmark.json"
            path.write_text(json.dumps(records))
            self.assertGreater(model_stats.builder_preferences()[ZEN], 0)
            records[ZEN]["samples"] = 4
            path.write_text(json.dumps(records))
            self.assertEqual(model_stats.builder_preferences(), {})
