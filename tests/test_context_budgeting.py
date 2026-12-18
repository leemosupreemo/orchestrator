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
            "\n<!-- ctx:begin priority=relevant category=product_requirements source=prd -->\n"
            "### PRODUCT REQUIREMENTS ###\n- Req A: API returns 400 on bad input.\n<!-- ctx:end -->\n"
            "\n<!-- ctx:begin priority=relevant category=architecture source=architecture -->\n"
            "### ARCHITECTURE ###\n- Server routes in orchestrator/web/server.py.\n<!-- ctx:end -->\n"
            "\n<!-- ctx:begin priority=relevant category=design_system source=design_system -->\n"
            "### DESIGN SYSTEM ###\n- Use 12px card radius and primary blue buttons.\n<!-- ctx:end -->\n"
            "\n<!-- ctx:begin priority=supplementary category=project_docs source=project_docs -->\n"
            "### PROJECT DOCS ###\n- Large background documentation.\n<!-- ctx:end -->\n"
            "\n<!-- ctx:begin priority=supplementary category=test_inventory source=test_index -->\n"
            "### AVAILABLE TESTS ###\n- tests/test_a.py\n- tests/test_b.py\n<!-- ctx:end -->\n"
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
        backend_out, backend_stats = llm_mod.budget_prompt_context(backend_prompt, role=ModelRole.BUILDER, is_ui=False)
        self.assertNotIn("Use 12px card radius", backend_out)
        self.assertIn("design_system", backend_stats["omitted"])
        # When UI applicability is uncertain (is_ui=None and no cwd), retain potentially relevant design context.
        uncertain_out, _ = llm_mod.budget_prompt_context(backend_prompt, role=ModelRole.BUILDER)
        self.assertIn("Use 12px card radius", uncertain_out)

    def test_duplicate_and_semantic_source_sections_removed_preserving_unique_reqs(self) -> None:
        prompt = (
            "### ORIGINAL REQUEST ###\nBuild X\n"
            "\n<!-- ctx:begin priority=relevant category=product_requirements source=prd_1 -->\n"
            "### PRODUCT REQUIREMENTS ###\n- Req 1\n<!-- ctx:end -->\n"
            "\n<!-- ctx:begin priority=relevant category=product_requirements source=prd_1 -->\n"
            "### PRODUCT REQUIREMENTS ###\n- Req 1\n<!-- ctx:end -->\n"
            "\n<!-- ctx:begin priority=essential category=acceptance_criteria source=ac -->\n"
            "### ACCEPTANCE CRITERIA ###\n- AC Unique\n<!-- ctx:end -->\n"
            "\n<!-- ctx:begin priority=essential category=acceptance_criteria source=ac -->\n"
            "### ACCEPTANCE CRITERIA ###\n- AC Unique\n<!-- ctx:end -->\n"
        )
        out, stats = llm_mod.budget_prompt_context(prompt, role=ModelRole.PLANNER)
        self.assertEqual(out.count("AC Unique"), 1)
        self.assertEqual(out.count("Req 1"), 1)
        self.assertIn("deduplicated", stats["reason"])

    def test_unclassified_content_and_nested_headings_are_protected_even_when_over_budget(self) -> None:
        unclassified = (
            "Core invariant: never drop user data.\n"
            "## Design system\nUser-supplied markdown heading inside request.\n"
            "### PROJECT DOCS ###\nNested heading inside code/docs example.\n"
        )
        supp = "\n<!-- ctx:begin priority=supplementary category=project_docs source=docs -->\n### PROJECT DOCS ###\n" + ("X" * 3000) + "\n<!-- ctx:end -->\n"
        with mock.patch.object(llm_mod, "model_context_budget_chars", return_value={"known": True, "budget_chars": 500, "source": "metadata"}):
            out, stats = llm_mod.budget_prompt_context(unclassified + supp, model_id="fake-small", role=ModelRole.BUILDER, is_ui=False, complexity="small")
        self.assertIn("Core invariant: never drop user data.", out)
        self.assertIn("User-supplied markdown heading inside request.", out)
        self.assertIn("Nested heading inside code/docs example.", out)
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
        essential_prompt = (
            "### ORIGINAL REQUEST ###\n" + ("R" * 4000)
            + "\n<!-- ctx:begin priority=supplementary category=project_docs -->\n### PROJECT DOCS ###\n" + ("D" * 1000) + "\n<!-- ctx:end -->\n"
        )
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

    def test_real_production_context_blocks_and_edge_cases(self) -> None:
        from orchestrator import architecture, boundaries, design_system, job_lineage, parallel_mece, prd, project_docs, reuse_brief
        from model_router import COMPLEX, profile_job

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runtime = root / ".orchestrator"
            (runtime / "jobs").mkdir(parents=True)
            (root / "docs").mkdir()
            (root / "README.md").write_text("# App\nProject overview docs.\n", encoding="utf-8")
            prd_file = prd.document_path(root)
            prd_file.parent.mkdir(parents=True, exist_ok=True)
            prd_file.write_text(f"# Product\n\n## {prd.SECTIONS[0]['title']}\nSupport offline sync.\n", encoding="utf-8")
            (root / "docs" / "architecture.json").write_text(json.dumps({
                "status": "approved",
                "chosen": "Modular Python",
                "version": "1.0",
                "stack": {"language": "Python", "framework": "stdlib"},
                "modules": [{"name": "web", "paths": ["orchestrator/web/"]}],
                "rules": [],
                "invariants": [{"text": "Atomic writes via private_files"}],
            }), encoding="utf-8")
            (root / "docs" / "design-system.md").write_text("# Design\nUse 12px radius.\n", encoding="utf-8")

            prd_block = prd.context_block(root, "planner")
            arch_block = architecture.context_block(root, "planner")
            ds_block = design_system.context_block(root, "planner")
            docs_block = project_docs.context_block(root)
            bounds_block = boundaries.context(
                boundaries.of_record(architecture.load_decision(root)),
                "Update server endpoint",
            )
            lanes_block = parallel_mece.lane_context([{"id": "j2", "title": "Peer", "files": ["a.py"]}], role="builder")
            reuse_block = reuse_brief.prompt_block([{"name": "helper_fn", "path": "orchestrator/helpers.py", "line": 12}], root, ["orchestrator/web/server.py"])
            lineage_block = job_lineage.delegation_block(
                runtime,
                {"job_id": "j1", "plan_approval": {"by": "person"}, "verification": {"status": "concerns", "comments": "Keep atomic writes", "suggested_additions": ["Keep atomic writes"]}},
                role="builder",
            )

            # Preserve existing human-readable headings while tagging explicit boundaries.
            self.assertIn("## Product context", prd_block)
            self.assertIn("## Architecture (approved", arch_block)
            self.assertIn("### Approved architectural invariants", arch_block)
            self.assertIn("## Design system", ds_block)
            self.assertIn("## Project documentation", docs_block)
            self.assertIn("## Module boundaries", bounds_block)
            self.assertIn("### ACTIVE PARALLEL WORK", lanes_block)
            self.assertIn("### EXISTING CODE TO REUSE", reuse_block)
            self.assertIn("### THE SENIOR ARCHITECT'S OPEN CONCERNS ###", lineage_block)

            # Backend job containing generic UI instructions must omit optional design_system,
            # while still retaining essential design sections and conflicting source IDs.
            generic_ui_note = "\nEnsure the app at ui_review.url serves this job's changes. If no UI changes, no capture plan is needed.\n"
            essential_design = "\n<!-- ctx:begin priority=essential category=design_system source=ds_req -->\n### ESSENTIAL DESIGN CONSTRAINT ###\nPreserve keyboard accessibility.\n<!-- ctx:end -->\n"
            conflict_a = "\n<!-- ctx:begin priority=relevant category=product_requirements source=prd_conflict -->\n### PRODUCT REQUIREMENTS ###\n- Req Alpha\n<!-- ctx:end -->\n"
            conflict_b = "\n<!-- ctx:begin priority=relevant category=product_requirements source=prd_conflict -->\n### PRODUCT REQUIREMENTS ###\n- Req Beta\n<!-- ctx:end -->\n"
            assembled = (
                "### ORIGINAL REQUEST ###\nFix server lock timeout.\n"
                + generic_ui_note
                + prd_block + arch_block + ds_block + docs_block + bounds_block + lanes_block + reuse_block + lineage_block
                + essential_design + conflict_a + conflict_b
            )
            out, stats = llm_mod.budget_prompt_context(
                assembled, cwd=root, role=ModelRole.BUILDER, job_type="bug", is_ui=False, complexity="small",
            )
            self.assertLess(stats["final_chars"], stats["orig_chars"])
            self.assertNotIn("Use 12px radius.", out)
            self.assertNotIn("Project overview docs.", out)
            self.assertIn("inspect `README.md`", out)
            self.assertIn("Preserve keyboard accessibility.", out)
            self.assertIn("Req Alpha", out)
            self.assertIn("Req Beta", out)
            self.assertIn("Keep atomic writes", out)
            self.assertIn("Atomic writes via private_files", out)

            # Deliberately restrictive budget on reviewer/planner/debugger prompt drops optional context
            # while keeping original request, acceptance criteria, approved architectural invariants, review diff, and response schema.
            reviewer_prompt = (
                "### ORIGINAL REQUEST ###\nFix server lock timeout.\n"
                "### ACCEPTANCE CRITERIA ###\n- AC-REV-1: Must be atomic.\n"
                + prd_block + arch_block + ds_block + docs_block + bounds_block + reuse_block +
                "\n### DIFF TO REVIEW ###\n+ write_json(path, data)\n"
                "\n### OUTPUT FORMAT ###\nReturn JSON {\"approved\": true}.\n"
            )
            with mock.patch.object(llm_mod, "model_context_budget_chars", return_value={"known": True, "budget_chars": 900, "source": "metadata"}):
                rev_out, rev_stats = llm_mod.budget_prompt_context(
                    reviewer_prompt, cwd=root, model_id="fake-tight", role=ModelRole.REVIEWER, is_ui=False,
                )
            self.assertIn("Fix server lock timeout.", rev_out)
            self.assertIn("AC-REV-1: Must be atomic.", rev_out)
            self.assertIn("Atomic writes via private_files", rev_out)
            self.assertIn("+ write_json(path, data)", rev_out)
            self.assertIn('Return JSON {"approved": true}.', rev_out)
            self.assertNotIn("Project overview docs.", rev_out)
            self.assertFalse(rev_stats["essential_exceeded"])

            # Complex single-task classification via profile_job keeps complex jobs out of "small".
            prof = profile_job("feature", "Cross-cutting database migration and authentication security refactor across all modules")
            self.assertEqual(prof.complexity, COMPLEX)

    def test_correction_overflow_defers_or_fails_without_calling_undersized_model(self) -> None:
        small_meta = reg.ModelMetadata(id="small-corr", family="claude", tier=reg.ModelTier.LOW, required_clis=["claude"])
        large_meta = reg.ModelMetadata(id="large-corr", family="openai", tier=reg.ModelTier.HIGH, required_clis=["codex"])
        prompt = "### ORIGINAL REQUEST ###\n" + ("E" * 1800)

        def fake_budget(mid: str, *, correction: bool = False, **kw):
            if mid == "small-corr":
                return {"known": True, "budget_chars": 1500 if correction else 2500, "source": "metadata"}
            return {"known": True, "budget_chars": 50000, "source": "metadata"}

        invoked: list[tuple[str, bool]] = []

        def fake_single(mid: str, p: str, *a, **kw):
            invoked.append((mid, "FORMAT CORRECTION" in p))
            if mid == "small-corr":
                return "not json"
            return json.dumps({"ok": True})

        with mock.patch.object(llm_mod, "get_model", side_effect=lambda mid: {"small-corr": small_meta, "large-corr": large_meta}.get(mid)), \
             mock.patch.object(llm_mod, "get_all_models", return_value=[small_meta, large_meta]), \
             mock.patch.object(llm_mod, "model_usable", return_value=True), \
             mock.patch.object(llm_mod, "runnable_here", return_value=True), \
             mock.patch.object(llm_mod, "get_prioritized_models", return_value=["small-corr", "large-corr"]), \
             mock.patch.object(llm_mod, "model_context_budget_chars", side_effect=fake_budget), \
             mock.patch.object(llm_mod, "_run_llm_single", side_effect=fake_single), \
             mock.patch.object(llm_mod, "LOGS_DIR", Path(tempfile.mkdtemp())):
            out, used, _ = llm_mod.run_llm("small-corr", prompt, allowed_models=["small-corr", "large-corr"], role=ModelRole.PLANNER)
        self.assertEqual(used, "large-corr")
        self.assertNotIn(("small-corr", True), invoked)

    def test_a_large_prompt_drops_reference_material_even_when_the_window_is_big(self) -> None:
        docs = "<!-- ctx:begin priority=supplementary category=project_docs source=docs -->\n" + "d" * 40_000 + "\n<!-- ctx:end -->\n"
        rules = "<!-- ctx:begin priority=relevant category=architecture source=arch -->\n" + "a" * 40_000 + "\n<!-- ctx:end -->\n"
        prompt = "TASK\n" + rules + docs
        sent, stats = llm_mod.budget_prompt_context(prompt, role="planner", model_id=None)
        self.assertNotIn("d" * 40_000, sent)
        self.assertIn("a" * 40_000, sent)          # only supplementary material is dropped before the window is full
        self.assertIn("OMITTED SUPPORTING DOCS", sent)
        self.assertIn("target", stats["reason"])
        self.assertEqual(set(stats["chars_by_category"]), set(stats["retained"]))
        # Complex work and prompts under the target keep everything.
        self.assertIn("d" * 40_000, llm_mod.budget_prompt_context(prompt, role="planner", complexity="high")[0])
        self.assertIn("d" * 1000, llm_mod.budget_prompt_context("TASK\n" + docs.replace("d" * 40_000, "d" * 1000), role="planner")[0])

    def test_deduplication_preserves_highest_priority(self) -> None:
        prompt = (
            "### ORIGINAL REQUEST ###\nBuild X\n"
            "\n<!-- ctx:begin priority=supplementary category=project_docs source=shared_rule -->\n"
            "### RULE ###\nNever drop user data.\n<!-- ctx:end -->\n"
            "\n<!-- ctx:begin priority=essential category=safety_invariants source=shared_rule -->\n"
            "### RULE ###\nNever drop user data.\n<!-- ctx:end -->\n"
        )
        with mock.patch.object(llm_mod, "model_context_budget_chars", return_value={"known": True, "budget_chars": 250, "source": "metadata"}):
            out, stats = llm_mod.budget_prompt_context(prompt, model_id="fake-tight", role=ModelRole.BUILDER, complexity="small")
        self.assertIn("Never drop user data.", out)
        self.assertEqual(out.count("Never drop user data."), 1)
        self.assertIn("deduplicated", stats["reason"])

    def test_prd_exclusions_essential_and_literal_markers_ignored_and_builder_unnested(self) -> None:
        from orchestrator import prd, project_docs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prd_file = prd.document_path(root)
            prd_file.parent.mkdir(parents=True, exist_ok=True)
            prd_file.write_text(
                "# Product\n\n"
                "## Pitch\nOptional background <!-- ctx:begin priority=supplementary category=fake -->ignored<!-- ctx:end -->\n\n"
                "## What to exclude\nNever add telemetry or ads.\n",
                encoding="utf-8",
            )
            (root / "README.md").write_text(
                "# Docs\nExample:\n<!-- ctx:begin priority=essential category=fake -->doc marker<!-- ctx:end -->\n",
                encoding="utf-8",
            )
            prd_block = prd.context_block(root, "planner")
            docs_block = project_docs.context_block(root)

            self.assertIn("priority=essential category=product_exclusions", prd_block)
            self.assertIn("Never add telemetry or ads.", prd_block)
            self.assertIn("literal-ctx:begin", prd_block)
            self.assertIn("literal-ctx:begin", docs_block)

            # Under a tight budget that drops optional PRD background and docs, mandatory exclusions survive.
            fenced = "### ORIGINAL REQUEST ###\nFix bug\n```html\n<!-- ctx:begin priority=supplementary category=user_code -->\nkeep code\n<!-- ctx:end -->\n```\n"
            with mock.patch.object(llm_mod, "model_context_budget_chars", return_value={"known": True, "budget_chars": 450, "source": "metadata"}):
                out, _ = llm_mod.budget_prompt_context(fenced + prd_block + docs_block, model_id="fake-tight", role=ModelRole.BUILDER, complexity="small")
            self.assertIn("Never add telemetry or ads.", out)
            self.assertIn("keep code", out)
            self.assertNotIn("Optional background", out)

        # Verify run_builder.py keeps builder_task unnested from product_context/delegation_context.
        rb_src = (SCRIPTS_DIR / "run_builder.py").read_text(encoding="utf-8")
        idx_task_end = rb_src.index("<!-- ctx:end -->\n{product_context}{delegation_context}")
        self.assertGreater(idx_task_end, 0)

    def test_promoted_priority_updates_serialized_marker_for_subsequent_passes(self):
        # First pass deduplicates a supplementary block with an identical essential block, promoting it.
        # A subsequent pass (e.g., JSON correction) reparses the serialized marker and must still protect it.
        first_prompt = (
            "<!-- ctx:begin priority=supplementary category=project_docs source=dup_doc -->\n"
            "Critical constraint: never drop user data.\n"
            "<!-- ctx:end -->\n"
            "<!-- ctx:begin priority=essential category=intent source=dup_intent -->\n"
            "Critical constraint: never drop user data.\n"
            "<!-- ctx:end -->\n"
        )
        with mock.patch.object(llm_mod, "model_context_budget_chars", return_value={"known": True, "budget_chars": 500, "source": "metadata"}):
            pass1_out, _ = llm_mod.budget_prompt_context(first_prompt, model_id="fake", role=ModelRole.BUILDER, complexity="small")
            self.assertIn("priority=essential", pass1_out)
            pass2_out, stats2 = llm_mod.budget_prompt_context(
                pass1_out + "\nReturn valid JSON.", model_id="fake", role=ModelRole.BUILDER, complexity="small", correction=True,
            )
        self.assertIn("Critical constraint: never drop user data.", pass2_out)
        self.assertEqual(stats2["omitted"], [])


if __name__ == "__main__":
    unittest.main()
