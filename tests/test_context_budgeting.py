"""Behavioral tests for Context Prioritization & Budgeting (MVP)."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT / "orchestrator" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import llm as llm_mod
import model_registry as reg
from model_router import ModelRole


class ContextBudgetingTests(unittest.TestCase):
    def _sample_prompt(self, *, request: str = "Update backend API route") -> str:
        return (
            f"### ORIGINAL REQUEST ###\n{request}\n"
            "\n### ACCEPTANCE CRITERIA ###\n- AC1: Must validate input.\n"
            "\n### CURRENT TASK ###\nImplement handler.\n"
            "\n### PRODUCT REQUIREMENTS ###\n- Req A: API returns 400 on bad input.\n"
            "\n### ARCHITECTURE ###\n- Server routes in orchestrator/web/server.py.\n"
            "\n### DESIGN SYSTEM ###\n- Use 12px card radius and primary blue buttons.\n"
            "\n### PROJECT DOCS ###\n- Large background documentation.\n"
            "\n### AVAILABLE TESTS ###\n- tests/test_a.py\n- tests/test_b.py\n"
        )

    def test_small_jobs_exclude_supplementary_and_large_jobs_retain_essential(self) -> None:
        prompt = self._sample_prompt()
        small_out, small_stats = llm_mod.budget_prompt_context(
            prompt, role=ModelRole.BUILDER, complexity="small", is_ui=False,
        )
        self.assertIn("AC1: Must validate input.", small_out)
        self.assertNotIn("Large background documentation.", small_out)
        self.assertNotIn("tests/test_a.py", small_out)
        self.assertIn("project_docs", small_stats["omitted"])

        large_out, _ = llm_mod.budget_prompt_context(
            prompt, role=ModelRole.BUILDER, complexity="high", is_ui=False,
        )
        self.assertIn("AC1: Must validate input.", large_out)
        self.assertIn("Large background documentation.", large_out)

    def test_ui_vs_backend_design_context_filtering(self) -> None:
        ui_prompt = self._sample_prompt(request="Redesign SwiftUI settings screen layout")
        ui_out, _ = llm_mod.budget_prompt_context(ui_prompt, role=ModelRole.BUILDER)
        self.assertIn("Use 12px card radius", ui_out)

        backend_prompt = self._sample_prompt(request="Fix database lock timeout in worker")
        backend_out, backend_stats = llm_mod.budget_prompt_context(backend_prompt, role=ModelRole.BUILDER)
        self.assertNotIn("Use 12px card radius", backend_out)
        self.assertIn("design_system", backend_stats["omitted"])

    def test_duplicate_and_semantic_source_sections_removed_preserving_unique_reqs(self) -> None:
        prompt = (
            "### ORIGINAL REQUEST ###\nBuild X\n"
            "\n### PRODUCT REQUIREMENTS ###\n<!-- ctx:source=prd_1 -->\n- Req 1\n"
            "\n### PRODUCT REQUIREMENTS ###\n<!-- ctx:source=prd_1 -->\n- Req 1 duplicate\n"
            "\n### ACCEPTANCE CRITERIA ###\n- AC Unique\n"
            "\n### ACCEPTANCE CRITERIA ###\n- AC Unique\n"
        )
        out, stats = llm_mod.budget_prompt_context(prompt, role=ModelRole.PLANNER)
        self.assertEqual(out.count("AC Unique"), 1)
        self.assertEqual(out.count("Req 1"), 1)
        self.assertIn("deduplicated", stats["reason"])

    def test_unclassified_content_is_protected_even_when_over_budget(self) -> None:
        unclassified = "Core invariant: never drop user data.\n"
        supp = "\n### PROJECT DOCS ###\n" + ("X" * 3000) + "\n"
        with mock.patch.object(llm_mod, "model_context_budget_chars", return_value={"known": True, "budget_chars": 500, "source": "metadata"}):
            out, stats = llm_mod.budget_prompt_context(unclassified + supp, model_id="fake-small", role=ModelRole.BUILDER)
        self.assertIn("Core invariant: never drop user data.", out)
        self.assertNotIn("XXXX", out)
        self.assertFalse(stats["essential_exceeded"])

    def test_unknown_context_capacity_handled_conservatively(self) -> None:
        budget = reg.model_context_budget_chars("gpt-5.4", role="planner")
        self.assertFalse(budget["known"])
        self.assertIsNone(budget["budget_chars"])
        out, stats = llm_mod.budget_prompt_context(self._sample_prompt(), model_id="gpt-5.4", role=ModelRole.PLANNER, is_ui=False)
        self.assertFalse(stats["known_budget"])
        self.assertNotIn("Use 12px card radius", out)

    def test_ollama_window_chars_and_correction_reserve_applied(self) -> None:
        ollama_meta = reg.ModelMetadata(id="qwen3-coder:30b", family="ollama", tier=reg.ModelTier.LOW, required_clis=["ollama"])
        with mock.patch.object(reg, "get_model", return_value=ollama_meta), \
             mock.patch("orchestrator.ollama_api.window_chars", return_value=12000):
            normal = reg.model_context_budget_chars("qwen3-coder:30b", role="builder", correction=False)
            corr = reg.model_context_budget_chars("qwen3-coder:30b", role="builder", correction=True)
        self.assertTrue(normal["known"])
        self.assertEqual(normal["source"], "ollama")
        self.assertEqual(normal["budget_chars"], 12000)
        self.assertLess(corr["budget_chars"], normal["budget_chars"])

    def test_fallback_recalculates_budget_and_essential_exceeded_recovers_or_fails_explicitly(self) -> None:
        essential_prompt = "### ORIGINAL REQUEST ###\n" + ("R" * 4000) + "\n### PROJECT DOCS ###\n" + ("D" * 1000)
        small_meta = reg.ModelMetadata(id="small-local", family="claude", tier=reg.ModelTier.LOW, required_clis=["claude"], context_tokens=5000)
        large_meta = reg.ModelMetadata(id="large-cloud", family="openai", tier=reg.ModelTier.HIGH, required_clis=["codex"], context_tokens=64000)

        def fake_budget(mid: str, **kw):
            if mid == "small-local":
                return {"known": True, "budget_chars": 2000, "source": "metadata"}
            return {"known": True, "budget_chars": 50000, "source": "metadata"}

        seen_prompts: list[tuple[str, int]] = []

        def fake_single(mid: str, p: str, *a, **kw):
            seen_prompts.append((mid, len(p)))
            return json.dumps({"ok": True})

        with mock.patch.object(llm_mod, "get_model", side_effect=lambda mid: {"small-local": small_meta, "large-cloud": large_meta}.get(mid)), \
             mock.patch.object(llm_mod, "get_all_models", return_value=[small_meta, large_meta]), \
             mock.patch.object(llm_mod, "model_usable", return_value=True), \
             mock.patch.object(llm_mod, "runnable_here", return_value=True), \
             mock.patch.object(llm_mod, "get_prioritized_models", side_effect=lambda **kw: [m for m in ["small-local", "large-cloud"] if not kw.get("allowed_models") or m in kw["allowed_models"]]), \
             mock.patch.object(llm_mod, "model_context_budget_chars", side_effect=fake_budget), \
             mock.patch.object(llm_mod, "_run_llm_single", side_effect=fake_single), \
             mock.patch.object(llm_mod, "LOGS_DIR", Path(tempfile.mkdtemp())):
            out, used, _ = llm_mod.run_llm("small-local", essential_prompt, allowed_models=["small-local", "large-cloud"], role=ModelRole.BUILDER)
            self.assertEqual(used, "large-cloud")
            self.assertEqual(seen_prompts[0][0], "large-cloud")

            # When only small-local is allowed, raises explicit recovery RuntimeError rather than leaving allowlist.
            with self.assertRaises(RuntimeError) as ctx:
                llm_mod.run_llm("small-local", essential_prompt, allowed_models=["small-local"], role=ModelRole.BUILDER)
            self.assertIn("exceeds", str(ctx.exception))

    def test_free_only_mode_stays_within_free_pool(self) -> None:
        free_meta = reg.ModelMetadata(id="free-m", family="opencode", tier=reg.ModelTier.LOW, cost_factor=0.0, required_clis=["opencode"])
        paid_meta = reg.ModelMetadata(id="paid-m", family="claude", tier=reg.ModelTier.EXTREME, cost_factor=10.0, required_clis=["claude"])
        with mock.patch.dict(os.environ, {"ORCHESTRATOR_FREE_ONLY": "1"}), \
             mock.patch("orchestrator.project_setup.models_ready_here", return_value=["free-m"]), \
             mock.patch.object(reg, "get_free_models", return_value=[free_meta]), \
             mock.patch.object(reg, "runnable_here", return_value=True), \
             mock.patch.object(llm_mod, "get_model", side_effect=lambda mid: {"free-m": free_meta, "paid-m": paid_meta}.get(mid)), \
             mock.patch.object(llm_mod, "get_all_models", return_value=[free_meta, paid_meta]), \
             mock.patch.object(llm_mod, "get_free_models", return_value=[free_meta]), \
             mock.patch.object(llm_mod, "model_usable", return_value=True), \
             mock.patch.object(llm_mod, "runnable_here", return_value=True), \
             mock.patch.object(llm_mod, "get_prioritized_models", return_value=["free-m"]), \
             mock.patch.object(llm_mod, "_run_llm_single", return_value=json.dumps({"ok": True})), \
             mock.patch.object(llm_mod, "LOGS_DIR", Path(tempfile.mkdtemp())):
            _out, used, _ = llm_mod.run_llm("paid-m", "### ORIGINAL REQUEST ###\nFree task", role=ModelRole.PLANNER)
            self.assertEqual(used, "free-m")


if __name__ == "__main__":
    unittest.main()
