"""Unit and benchmark evaluation tests for the Adaptive Specification & Planning Pipeline:
- Living Feature Spec normalization, provenance, and decision-completeness depth (orchestrator/living_spec.py)
- Deterministic Ambiguity & Risk Engine and lightweight gates (orchestrator/risk_engine.py)
- Two-pass planning, rolling-wave deferred backlog jobs, and mid-execution replan invariants
- 5-scenario planner benchmark suite (sparse, partial, detailed, contradictory, outdated)
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))
if str(ROOT_DIR / "orchestrator" / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT_DIR / "orchestrator" / "scripts"))

from orchestrator import experience_loop, living_spec, plan_notes, prd, risk_engine  # noqa: E402


class LivingSpecTests(unittest.TestCase):
    def test_merging_notes_into_new_plan_stores_plain_unique_text(self):
        assumption = {"text": "Focus on grass.", "reason": "The user delegated scope."}
        constraint = {"text": "Keep the existing renderer."}
        plan = {"assumptions": [assumption], "constraints": [constraint]}
        spec = {"assumptions": [assumption], "constraints": [constraint]}
        living_spec.merge_spec_into_plan(plan, spec, {})
        self.assertEqual(plan["assumptions"], ["Focus on grass. (The user delegated scope.)"])
        self.assertEqual(plan["constraints"], ["Keep the existing renderer."])

    def test_provenance_tags_are_normalized_from_dicts_and_prefixed_strings(self):
        explicit = living_spec.normalize_item("[explicit] Players can view top 50 scores")
        derived = living_spec.normalize_item({"text": "Uses ScoreStore", "provenance": "code-derived", "source": "Sources/ScoreStore.swift"})
        inferred = living_spec.normalize_item("Show loading spinner while fetching")
        self.assertEqual((explicit["provenance"], explicit["source"]), ("explicit", "user_prompt"))
        self.assertEqual((derived["provenance"], derived["source"]), ("code_derived", "Sources/ScoreStore.swift"))
        self.assertEqual((inferred["provenance"], inferred["source"]), ("inferred", "agent_inference"))

    def test_input_depth_measures_decision_resolution_not_just_length(self):
        sparse = living_spec.assess_input_depth("Add a global leaderboard for Photo mode.")
        self.assertEqual(sparse["depth"], "sparse")
        self.assertEqual(sparse["resolved_count"], 0)

        detailed_short = living_spec.assess_input_depth(
            "Update `wordgame/scoring.py` function `score()`.\n"
            "Acceptance Criteria:\n- 7+ letter words add 10 points -> returns total\n"
            "Constraints: Must not add external dependencies.\n"
            "Reference: https://www.figma.com/design/abc/Scoreboard"
        )
        self.assertEqual(detailed_short["depth"], "detailed")
        self.assertGreaterEqual(detailed_short["resolved_count"], 3)

    def test_conflicts_with_prd_non_goals_and_approved_architecture_are_flagged(self):
        doc = prd.replace_section(
            prd.replace_section(prd.template("WordGame"), "pitch", "A solo word puzzle."),
            "not",
            "- No network play: offline only\n- No live chat",
        )
        arch = {"status": "approved", "stack": {"primary_language": "Swift"}}
        conflicts = living_spec.detect_conflicts(
            "Add live chat and rewrite with Flutter for network play.",
            prd_text=doc,
            arch_record=arch,
        )
        sources = {(c["source_a"], c["source_b"]) for c in conflicts}
        self.assertIn(("user_request", "prd.md#Not this"), sources)
        self.assertIn(("user_request", "docs/architecture.json"), sources)

    def test_negated_phrases_in_request_do_not_trigger_false_prd_conflict(self):
        doc = prd.replace_section(prd.template("WordGame"), "not", "- No network play")
        conflicts = living_spec.detect_conflicts("Add a local high-score list with no network play.", prd_text=doc)
        self.assertEqual(conflicts, [])


class RiskEngineTests(unittest.TestCase):
    def test_costly_migration_waits_for_a_decision_in_the_job_notes(self):
        decision = {
            "question": "How should this schema migration handle existing records?",
            "proposed_default": "Keep a copy of the old records during rollout.",
            "confidence": "low",
            "impact": "low",
            "reversibility": "easy",
            "resolvable_by": "default_assumption",
        }
        spec = {"decisions": [decision]}
        risk = risk_engine.evaluate(spec)

        self.assertFalse(risk["intent_gate_passed"])
        self.assertEqual(risk["decisions"][0]["reversibility"], "costly")
        self.assertEqual(risk["decisions"][0]["action"], "clarify")
        self.assertEqual(plan_notes.for_page({"spec": spec, "risk_assessment": risk}), [
            {"kind": "decisions", "label": "Decisions to confirm", "items": [{
                "summary": decision["question"],
                "detail": f"Proposed answer: {decision['proposed_default']}",
            }]},
        ])

    def test_low_impact_reversible_decisions_choose_defaults_and_become_assumptions(self):
        spec = living_spec.normalize({
            "pass": "spec",
            "title": "[UI] Leaderboard button",
            "intent": "Add leaderboard button",
            "decisions": [{
                "question": "Which button style and loading state should be used?",
                "proposed_default": "Use existing primary button style and skeleton loading state",
                "confidence": "low",
                "impact": "low",
                "reversibility": "easy",
                "resolvable_by": "default_assumption",
            }],
        }, raw_input="Add leaderboard button")
        res = risk_engine.evaluate(spec)
        self.assertTrue(res["intent_gate_passed"])
        self.assertEqual(res["behavior"], "assume_default")
        self.assertEqual(res["clarification_question"], "")
        self.assertTrue(any("existing primary button style" in a["text"] for a in spec["assumptions"]))

    def test_high_impact_privacy_or_fairness_decisions_require_human_clarification(self):
        # Even if a model mislabels exposing private account data or tie-breaker fairness as low impact,
        # the deterministic guardrail upgrades it to high impact and pauses at the Intent Gate.
        spec = living_spec.normalize({
            "pass": "spec",
            "title": "[Leaderboard] Global rankings",
            "intent": "Add a global leaderboard for Photo mode",
            "decisions": [
                {
                    "question": "Should the leaderboard expose private account email addresses?",
                    "proposed_default": "Show display name only",
                    "confidence": "low",
                    "impact": "low",  # intentionally mislabelled by model
                    "reversibility": "easy",
                    "resolvable_by": "default_assumption",
                },
                {
                    "question": "How should ties be resolved and do retries count toward ranking?",
                    "proposed_default": "Earliest timestamp wins",
                    "confidence": "low",
                    "impact": "low",  # intentionally mislabelled by model
                    "reversibility": "easy",
                    "resolvable_by": "default_assumption",
                },
            ],
        }, raw_input="Add a global leaderboard for Photo mode")
        res = risk_engine.evaluate(spec)
        self.assertFalse(res["intent_gate_passed"])
        self.assertEqual(res["behavior"], "clarify")
        self.assertEqual(len(res["clarifications_needed"]), 2)
        self.assertIn("expose private account", res["clarification_question"])
        self.assertIn("How should ties be resolved", res["clarification_question"])

    def test_technically_investigable_decisions_are_resolved_from_repo_definitions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init"], cwd=root, capture_output=True, check=True)
            pkg = root / "wordgame"
            pkg.mkdir()
            (pkg / "scoring.py").write_text("def calculate_photo_score(points: int) -> int:\n    return points * 2\n")
            spec = living_spec.normalize({
                "pass": "spec",
                "title": "[Photo] Leaderboard",
                "intent": "Use existing photo score calculation",
                "decisions": [{
                    "question": "Where is the existing photo score calculation function located?",
                    "proposed_default": "Use calculate_photo_score",
                    "confidence": "low",
                    "impact": "low",
                    "reversibility": "easy",
                    "resolvable_by": "repo_inspection",
                }],
            }, raw_input="Add photo score leaderboard", root=root)
            res = risk_engine.evaluate(spec, root=root)
            self.assertTrue(res["intent_gate_passed"])
            self.assertEqual(res["behavior"], "investigate")
            self.assertEqual(len(res["investigations"]), 1)
            self.assertIn("wordgame/scoring.py", res["investigations"][0]["evidence"])


class RollingWaveAndEvidenceTests(unittest.TestCase):
    def test_outdated_file_paths_are_flagged_with_real_repo_replacements(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init"], cwd=root, capture_output=True, check=True)
            (root / "src" / "leaderboard").mkdir(parents=True)
            (root / "src" / "leaderboard" / "score_service.py").write_text("def rank_scores(): pass\n")
            spec = living_spec.normalize(
                {"pass": "spec", "title": "Update score service"},
                raw_input="Update `legacy/old_dir/score_service.py` to sort descending.",
                root=root,
            )
            self.assertEqual(len(spec["stale_references"]), 1)
            self.assertEqual(spec["stale_references"][0]["path"], "legacy/old_dir/score_service.py")
            self.assertIn("src/leaderboard/score_service.py", spec["stale_references"][0]["replacements"])

    def test_deferred_slices_create_waiting_backlog_jobs_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime = Path(tmp) / ".orchestrator"
            parent_job = {
                "job_id": "20261118-feature-1",
                "title": "[Leaderboard] Global Photo Leaderboard",
                "feature": "photo-leaderboard",
                "plan": {
                    "tasks": [{"title": "Show top 10 photo scores"}],
                    "deferred": [
                        "Friends-only leaderboard filter: Filter scores by followed friends",
                        "Weekly season reset and badges",
                    ],
                },
            }
            created_first = living_spec.create_deferred_backlog_jobs(runtime, parent_job)
            self.assertEqual(len(created_first), 2)
            created_second = living_spec.create_deferred_backlog_jobs(runtime, parent_job)
            self.assertEqual(created_first, created_second)

            backlog_job = json.loads((runtime / "jobs" / f"{created_first[0]}.json").read_text())
            self.assertEqual(backlog_job["status"], "backlog")
            self.assertEqual(backlog_job["deferred_from"], "20261118-feature-1")
            self.assertEqual(backlog_job["feature"], "photo-leaderboard")

    def test_mid_execution_replan_blocks_dropping_explicit_acceptance_criteria(self):
        spec = living_spec.normalize({
            "pass": "spec",
            "title": "Leaderboard",
            "acceptance_criteria": [
                {"text": "Displays top 50 player scores sorted descending", "provenance": "explicit", "source": "user_prompt"},
                {"text": "Highlights the current player's row", "provenance": "explicit", "source": "user_prompt"},
            ],
            "non_goals": [
                {"text": "No real-money wagering", "provenance": "explicit", "source": "prd.md#Not this"},
            ],
        }, raw_input="Leaderboard with top 50 scores and current player highlight")

        # Valid replan that keeps both explicit criteria (or defers one)
        valid_plan = {
            "summary": "Show top 50 player scores sorted descending",
            "tasks": [{"title": "Render top 50 scores and highlight current player row", "acceptance_criteria": ["Top 50 scores", "Current player row"]}],
        }
        self.assertEqual(living_spec.validate_replan_invariants(spec, valid_plan), [])

        # Invalid replan that silently drops "Highlights the current player's row" and adds "real-money wagering"
        bad_plan = {
            "summary": "Show top 50 player scores and add real-money wagering",
            "tasks": [{"title": "Render top 50 scores", "acceptance_criteria": ["Top 50 scores sorted descending"]}],
        }
        violations = living_spec.validate_replan_invariants(spec, bad_plan)
        self.assertEqual(len(violations), 2)
        self.assertTrue(any("Highlights the current player's row" in v for v in violations))
        self.assertTrue(any("real-money wagering" in v for v in violations))


class PlanGateAndTwoPassTests(unittest.TestCase):
    def test_small_clean_low_risk_plan_auto_passes_plan_gate(self):
        spec = living_spec.normalize({"pass": "spec", "title": "Add badge", "intent": "Show bonus badge"}, raw_input="Show bonus badge")
        risk = risk_engine.evaluate(spec)
        small_plan = {
            "tasks": [{
                "title": "Render bonus badge on score screen",
                "description": "Show badge when bonus > 0",
                "acceptance_criteria": ["Badge is visible when bonus > 0"],
                "likely_files": ["wordgame/scoring.py", "tests/test_scoring.py"],
            }],
        }
        gate = risk_engine.evaluate_plan_gate(spec, risk, small_plan, verification={"status": "approved", "comments": "ok"})
        self.assertTrue(gate["plan_gate_passed"])
        self.assertTrue(gate["auto_pass"])
        self.assertEqual(gate["gate_policy"], "auto_pass")

    def test_manifest_changes_or_architect_concerns_disable_auto_pass(self):
        spec = living_spec.normalize({"pass": "spec", "title": "Add dep", "intent": "Add package"}, raw_input="Add package")
        risk = risk_engine.evaluate(spec)
        manifest_plan = {
            "tasks": [{
                "title": "Add dependency and wire screen",
                "acceptance_criteria": ["Screen renders"],
                "likely_files": ["Package.swift", "Sources/Screen.swift"],
            }],
        }
        gate = risk_engine.evaluate_plan_gate(spec, risk, manifest_plan, verification={"status": "approved", "comments": "ok"})
        self.assertTrue(gate["plan_gate_passed"])
        self.assertFalse(gate["auto_pass"])
        self.assertEqual(gate["gate_policy"], "human_approval")

    def test_a_manifest_change_that_is_already_built_does_not_stop_a_replan(self):
        spec = {"intent": "Finish the game", "decisions": [], "conflicts": []}
        risk = risk_engine.evaluate(spec)
        plan = {"likely_files": ["package.json", "src/game.ts"], "tasks": [
            {"title": "Set up the project", "acceptance_criteria": ["It builds"], "likely_files": ["package.json"]},
            {"title": "Check it all", "acceptance_criteria": ["Checks pass"], "likely_files": ["src/game.ts"]},
        ]}
        gate = lambda done: risk_engine.evaluate_plan_gate(spec, risk, plan, verification={"status": "approved"}, yolo=True, done=done)
        self.assertEqual(gate(())["stop_reason"], "This plan changes a project manifest.")
        self.assertTrue(gate({0})["auto_pass"])
        plan["tasks"][1]["likely_files"].append("package.json")  # still to change: still asks
        self.assertFalse(gate({0})["auto_pass"])

    def test_medium_low_risk_plan_auto_passes_under_yolo_when_architect_approved(self):
        spec = {"intent": "Build a standalone retro snake browser game", "decisions": [], "conflicts": []}
        risk = risk_engine.evaluate(spec)
        medium_plan = {
            "tasks": [
                {"title": "Game engine", "description": "Loop and board", "acceptance_criteria": ["Snake moves"],
                 "likely_files": [f"src/game_{i}.js" for i in range(4)], "tests": ["test_game"], "complexity": "small"},
                {"title": "Controls and scoring", "description": "Keyboard/touch and score", "acceptance_criteria": ["Score increments"],
                 "likely_files": [f"src/ui_{i}.js" for i in range(4)], "tests": ["test_ui"], "complexity": "small"},
                {"title": "Retro LCD styling", "description": "Screen and layout", "acceptance_criteria": ["Renders cleanly"],
                 "likely_files": [f"src/style_{i}.css" for i in range(4)], "tests": ["test_style"], "complexity": "small"},
            ],
        }
        approved = {"status": "approved", "comments": "Low-risk standalone game"}
        self.assertFalse(risk_engine.evaluate_plan_gate(spec, risk, medium_plan, verification=approved, yolo=False)["auto_pass"])
        self.assertTrue(risk_engine.evaluate_plan_gate(spec, risk, medium_plan, verification=approved, yolo=True)["auto_pass"])
        self.assertFalse(risk_engine.evaluate_plan_gate(spec, risk, medium_plan, verification=None, yolo=True)["auto_pass"])
        risky_spec = {"intent": "Auth refactor", "decisions": [{"question": "Change auth token format?", "impact": "high", "reversibility": "costly", "confidence": "high", "proposed_default": "JWT"}], "conflicts": []}
        risky = risk_engine.evaluate(risky_spec)
        self.assertFalse(risk_engine.evaluate_plan_gate(risky_spec, risky, medium_plan, verification=approved, yolo=True)["auto_pass"])

    def test_normalize_items_deduplicates_equivalent_assumptions(self):
        # Nonbinding assumptions (fuzzy_dedup=True) collapse identical content tokens
        raw = [
            "Use TypeScript, Vite, and Vitest.",
            "Stack uses TypeScript, Vite, and Vitest",
            "Wall collision ends the game immediately.",
            "Wall collision ends the game immediately",
            "Keyboard arrow keys control movement.",
        ]
        deduped = living_spec._normalize_items(raw, fuzzy_dedup=True)
        self.assertEqual(len(deduped), 3, deduped)
        # Binding requirements/constraints/non-goals (default fuzzy_dedup=False) preserve contradictions & overlaps
        contradictions = [
            ("Allow guest access", "Do not allow guest access"),
            ("Use runtime dependencies", "Use no runtime dependencies"),
            ("Support iOS", "Support iOS and Android"),
            ("Save progress locally", "Save progress locally and remotely"),
        ]
        for a, b in contradictions:
            kept_binding = living_spec._normalize_items([a, b])
            self.assertEqual([x["text"] for x in kept_binding], [a, b], (a, b))
            kept_fuzzy = living_spec._normalize_items([a, b], fuzzy_dedup=True)
            self.assertEqual([x["text"] for x in kept_fuzzy], [a, b], (a, b))

    def test_two_pass_execution_runs_pass_a_then_pass_b_and_stops_early_on_intent_gate(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as state_tmp:
            root = Path(tmp)
            old_env = os.environ.copy()
            old_modules = dict(sys.modules)
            try:
                os.environ["ORCHESTRATOR_PROJECT_ROOT"] = str(root)
                os.environ["ORCHESTRATOR_RUNTIME_DIR"] = ".orchestrator"
                os.environ["ORCHESTRATOR_USER_STATE_DIR"] = state_tmp
                subprocess.run(["git", "init"], cwd=root, capture_output=True, check=True)
                (root / "README.md").write_text("# Test")
                for mod in [m for m in sys.modules if m.startswith("orchestrator") or m in ("common", "new_job", "probe_machine")]:
                    del sys.modules[mod]
                from orchestrator import cli
                cli.main(["init", "--root", str(root), "--project-name", "Test", "--base-branch", "main"])
                for mod in [m for m in sys.modules if m.startswith("orchestrator") or m in ("common", "new_job", "probe_machine")]:
                    del sys.modules[mod]

                from orchestrator.scripts import common, new_job

                def make_paths(job_id: str):
                    jdir = root / ".orchestrator" / "jobs"
                    odir = root / ".orchestrator" / "output" / job_id
                    jdir.mkdir(parents=True, exist_ok=True)
                    odir.mkdir(parents=True, exist_ok=True)
                    return common.JobPaths(job_file=jdir / f"{job_id}.json", brief_file=odir / "brief.md", output_dir=odir)

                # Case 1: Pass A raises a high-impact decision -> stops at Intent Gate after 1 LLM call (Pass B skipped!)
                calls_blocking: list[str] = []

                def fake_llm_intent_stop(model, prompt, *a, **k):
                    calls_blocking.append(prompt)
                    return (json.dumps({
                        "pass": "spec",
                        "title": "[Leaderboard] Photo Mode",
                        "intent": "Add a global leaderboard for Photo mode",
                        "decisions": [{
                            "question": "What constitutes an eligible score and how should ties be resolved?",
                            "proposed_default": "Highest score wins, earliest timestamp breaks ties",
                            "confidence": "low",
                            "impact": "high",
                            "reversibility": "costly",
                            "resolvable_by": "human_decision",
                        }],
                    }), "mock-model", "sid-a")

                with patch.object(new_job, "ROOT", root), \
                     patch.object(new_job, "make_job_paths", side_effect=make_paths), \
                     patch.object(new_job, "run_llm", side_effect=fake_llm_intent_stop), \
                     patch("sys.stdin", io.StringIO("")):
                    new_job.main(["feature", "--summary", "Add a global leaderboard for Photo mode", "--branch-mode", "manual",
                                  "--no-dispatch", "--allowed-models", "gemini", "--allowed-machines", "local"])

                self.assertEqual(len(calls_blocking), 1, "Pass B must not run when Pass A stops at the Intent Gate")
                job_file = next((root / ".orchestrator" / "jobs").glob("*.json"))
                paused_job = json.loads(job_file.read_text())
                self.assertEqual(paused_job["status"], "human-needed")
                self.assertIn("What constitutes an eligible score", paused_job["human_clarification_question"])
                self.assertEqual(paused_job["risk_assessment"]["gate_policy"], "intent_gate")
                job_file.unlink()

                # Case 2: Pass A resolves low-impact assumptions -> chains into Pass B (2 LLM calls) -> produces tasks & spec artifacts
                calls_two_pass: list[str] = []
                replies = [
                    json.dumps({
                        "pass": "spec",
                        "title": "[Leaderboard] Photo Mode Slice 1",
                        "intent": "Show top 10 photo scores",
                        "functional_requirements": [{"text": "Display top 10 photo scores", "provenance": "explicit", "source": "user_prompt"}],
                        "acceptance_criteria": [{"text": "Top 10 scores render in descending order", "provenance": "explicit", "source": "user_prompt"}],
                        "decisions": [{
                            "question": "Which loading state style should be used?",
                            "proposed_default": "Use existing skeleton loader",
                            "confidence": "low",
                            "impact": "low",
                            "reversibility": "easy",
                            "resolvable_by": "default_assumption",
                        }],
                        "stories": [
                            {"id": "story-1", "title": "Top 10 scores list", "summary": "Show top 10 scores", "slice": "MVP",
                             "acceptance_criteria": ["Top 10 scores render in descending order"]},
                            {"id": "story-2", "title": "Friends filter", "summary": "Filter by friends", "slice": "Next",
                             "acceptance_criteria": ["Friends tab filters list"]},
                        ],
                        "ready_story_id": "story-1",
                    }),
                    json.dumps({
                        "title": "[Leaderboard] Photo Mode Slice 1",
                        "summary": "Show top 10 photo scores",
                        "tasks": [{
                            "title": "Render top 10 photo scores on leaderboard screen",
                            "description": "Query top 10 scores and render list",
                            "acceptance_criteria": ["Top 10 scores render in descending order"],
                            "likely_files": ["README.md"],
                            "tests": ["test_top_10_scores"],
                            "complexity": "small",
                        }],
                        "test_cases": [{
                            "title": "Top 10 scores render descending",
                            "type": "unit",
                            "expected": "10 scores sorted descending",
                            "covers": ["Top 10 scores render in descending order"],
                            "tests": ["test_top_10_scores"],
                        }],
                    }),
                ]

                def fake_llm_two_pass(model, prompt, *a, **k):
                    if k.get("role") == "verifier":  # the Senior Architect reviews this multi-story plan (oversight): not a planning pass
                        return (json.dumps({"status": "approved", "comments": "Fits"}), "mock-verifier", "sid-v")
                    calls_two_pass.append(prompt)
                    return (replies[min(len(calls_two_pass) - 1, len(replies) - 1)], "mock-model", f"sid-{len(calls_two_pass)}")

                with patch.object(new_job, "ROOT", root), \
                     patch.object(new_job, "make_job_paths", side_effect=make_paths), \
                     patch.object(new_job, "run_llm", side_effect=fake_llm_two_pass), \
                     patch("sys.stdin", io.StringIO("")):
                    new_job.main(["feature", "--summary", "Add a global leaderboard for Photo mode", "--branch-mode", "manual",
                                  "--no-dispatch", "--allowed-models", "gemini", "--allowed-machines", "local"])

                self.assertEqual(len(calls_two_pass), 2, "Expected Pass A followed by Pass B")
                self.assertIn("### PASS A: LIVING FEATURE SPEC", calls_two_pass[0])
                self.assertIn("### PASS B: EXECUTION PLAN FROM LIVING FEATURE SPEC ###", calls_two_pass[1])
                planned_job = json.loads(next((root / ".orchestrator" / "jobs").glob("*.json")).read_text())
                self.assertEqual(planned_job["status"], "planned")
                self.assertTrue(planned_job["auto_passed_gates"])
                self.assertIn("Friends filter: Filter by friends", planned_job["plan"]["deferred"])
                self.assertTrue(any("existing skeleton loader" in a for a in planned_job["plan"]["assumptions"]))
                out_dir = root / ".orchestrator" / "output" / planned_job["job_id"]
                self.assertTrue((out_dir / "spec.json").is_file())
                self.assertTrue((out_dir / "spec.md").is_file())
            finally:
                sys.modules.clear()
                sys.modules.update(old_modules)
                os.environ.clear()
                os.environ.update(old_env)


class SimplicityInPlanningTests(unittest.TestCase):
    """The real planner and architect-review prompts of a job, with a repository that already has similar code."""

    def plan_a_leaderboard(self, likely_files, setup=None, declared=True, verdicts=(), args=(), branch=("--branch-mode", "manual"), retry_from=None, corrective=False, replan_title=None):
        """Run new_job.main with fake models; (planner prompts, verifier prompts). `setup(root)` prepares the project first.
        `retry_from`: then save these fields on the job (or change it, for a function) and press Retry planning, giving its command
        line to the same planner. `corrective`: as the button does for a plan its review sent back, keeping the saved spec.
        `replan_title`: the one task the re-plan comes back with."""
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as state_tmp:
            root = Path(tmp)
            old_env, old_modules = os.environ.copy(), dict(sys.modules)
            try:
                os.environ.update(ORCHESTRATOR_PROJECT_ROOT=str(root), ORCHESTRATOR_RUNTIME_DIR=".orchestrator",
                                  ORCHESTRATOR_USER_STATE_DIR=state_tmp)
                subprocess.run(["git", "init"], cwd=root, capture_output=True, check=True)
                (root / "README.md").write_text("# Test")
                (root / "src").mkdir()
                (root / "src" / "scoring.py").write_text("def charge_saved_card(card):\n    return card\n")
                for mod in [m for m in sys.modules if m.startswith("orchestrator") or m in ("common", "new_job", "probe_machine")]:
                    del sys.modules[mod]
                from orchestrator import cli
                cli.main(["init", "--root", str(root), "--project-name", "Test", "--base-branch", "main"])
                if setup:
                    setup(root)
                for mod in [m for m in sys.modules if m.startswith("orchestrator") or m in ("common", "new_job", "probe_machine")]:
                    del sys.modules[mod]
                from orchestrator.scripts import common, new_job

                def make_paths(job_id: str):
                    jdir, odir = root / ".orchestrator" / "jobs", root / ".orchestrator" / "output" / job_id
                    jdir.mkdir(parents=True, exist_ok=True)
                    odir.mkdir(parents=True, exist_ok=True)
                    return common.JobPaths(job_file=jdir / f"{job_id}.json", brief_file=odir / "brief.md", output_dir=odir)

                replies = [
                    json.dumps({"pass": "spec", "title": "[Leaderboard] Photo Mode Slice 1", "intent": "Show top 10 photo scores",
                                "functional_requirements": [{"text": "Display top 10 photo scores", "provenance": "explicit", "source": "user_prompt"}],
                                "acceptance_criteria": [{"text": "Top 10 scores render in descending order", "provenance": "explicit", "source": "user_prompt"}],
                                "decisions": [{"question": "Which loading state style should be used?", "proposed_default": "Use existing skeleton loader",
                                               "confidence": "low", "impact": "low", "reversibility": "easy", "resolvable_by": "default_assumption"}],
                                "stories": [{"id": "story-1", "title": "Top 10 scores list", "summary": "Show top 10 scores", "slice": "MVP",
                                             "acceptance_criteria": ["Top 10 scores render in descending order"]},
                                            {"id": "story-2", "title": "Friends filter", "summary": "Filter by friends", "slice": "Next",
                                             "acceptance_criteria": ["Friends tab filters list"]}],
                                "ready_story_id": "story-1"}),
                    json.dumps({"title": "[Leaderboard] Photo Mode Slice 1", "summary": "Show top 10 photo scores",
                                "tasks": [{"title": "Render top 10 photo scores on leaderboard screen", "description": "Query top 10 scores and render list",
                                           "acceptance_criteria": ["Top 10 scores render in descending order"],
                                           "likely_files": likely_files, "tests": ["test_top_10_scores"], "complexity": "small",
                                           "creates": [f for f in likely_files if declared and f != "src/scoring.py"]}],
                                "test_cases": [{"title": "Top 10 scores render descending", "type": "unit", "expected": "10 scores sorted descending",
                                                "covers": ["Top 10 scores render in descending order"], "tests": ["test_top_10_scores"]}]}),
                ]
                planner_prompts, verifier_prompts, retried = [], [], []

                def fake(model, prompt, *a, **k):
                    if k.get("role") == "verifier":
                        verifier_prompts.append(prompt)
                        said = verdicts[len(verifier_prompts) - 1] if len(verifier_prompts) <= len(verdicts) else {"status": "approved", "comments": "Fits"}
                        return json.dumps(said), "mock-verifier", "sid-v"
                    planner_prompts.append(prompt)
                    if replan_title and retried:
                        plan = json.loads(replies[1])
                        plan["tasks"][0].update(title=replan_title, description=f"{replan_title} (version {len(planner_prompts)})", creates=[])
                        return json.dumps(plan), "mock-model", f"sid-r{len(planner_prompts)}"
                    return replies[min(len(planner_prompts) - 1, 1)], "mock-model", f"sid-{len(planner_prompts)}"

                with patch.object(new_job, "ROOT", root), patch.object(new_job, "make_job_paths", side_effect=make_paths), \
                     patch.object(new_job, "run_llm", side_effect=fake), patch("sys.stdin", io.StringIO("")):
                    new_job.main(["feature", "--summary", "Add a photo leaderboard", *branch, "--no-dispatch",
                                  "--allowed-models", "gemini", "--allowed-machines", "local", *args])
                    job_file = next((root / ".orchestrator" / "jobs").glob("*.json"))
                    if retry_from is not None:
                        from orchestrator.scripts import job_actions
                        saved = json.loads(job_file.read_text(encoding="utf-8"))
                        saved.update(retry_from(saved) or {} if callable(retry_from) else retry_from)
                        job_file.write_text(json.dumps(saved), encoding="utf-8")
                        planner_prompts.clear()
                        retried.append(True)
                        self.started = []  # the scripts a retry runs after planning, such as starting the build

                        def run_script(name, argv):
                            return new_job.main(argv) or 0 if name == "new_job.py" else self.started.append(name) or 0

                        with patch.object(job_actions, "run_script", side_effect=run_script):
                            self.assertEqual(job_actions.revise(job_file, "Use the smaller font", "", "", corrective=corrective, record_user_scope=not corrective), 0)
                self.planned = json.loads(job_file.read_text(encoding="utf-8"))
                return planner_prompts, verifier_prompts
            finally:
                sys.modules.clear()
                sys.modules.update(old_modules)
                os.environ.clear()
                os.environ.update(old_env)

    def test_a_job_saved_with_the_menus_wording_can_be_planned_again(self):
        """Older jobs saved "new (creates a new branch automatically)" as their setting, and Retry planning passes it back."""
        for saved, mode in (("new (creates a new branch automatically)", "new"), ("manual (no git actions; skip checkout/pull)", "manual")):
            with self.subTest(saved):
                self.plan_a_leaderboard(["src/scoring.py"], args=["--branch-mode", saved])
                self.assertEqual(self.planned["branch_mode"], mode, "and the plain setting is what is saved")

    def test_retry_planning_works_from_the_button_to_the_planner_for_an_older_job(self):
        """The two halves passed their own tests while the setting one handed over was refused by the other."""
        label = "new (creates a new branch automatically)"
        prompts, _ = self.plan_a_leaderboard(["src/scoring.py"], retry_from={"branch_mode": label})
        self.assertTrue(any("Use the smaller font" in p for p in prompts), "the planner ran, with the feedback")
        self.assertEqual(self.planned["branch_mode"], "new")

    def test_retry_planning_corrects_a_plan_whose_saved_requirements_say_less_than_they_should(self):
        """A requirement put back after a re-plan dropped it was saved without its source, and the next Retry planning stopped on it.
        Any detail may be missing from a job saved by an earlier version: only a requirement's words are needed to plan."""
        concern = {"status": "concerns", "comments": "The ties are never tested.", "findings": [
            {"id": "ties", "kind": "technical_deficiency", "summary": "Task 1 has no test for equal scores, so a wrong order can pass."}]}

        def wear(job):
            for items in job["spec"].values():
                for item in items if isinstance(items, list) else []:
                    if isinstance(item, dict) and item.get("text"):
                        for detail in ("source", "provenance", "reason", "summary"):
                            item.pop(detail, None)
            self.assertNotIn("source", job["spec"]["functional_requirements"][0])
            job.update(status="human-needed", clarification_asker="architect", human_clarification_question="Plan couldn't pass review.")

        prompts, reviews = self.plan_a_leaderboard(["src/scoring.py"], args=["--yolo"], verdicts=[concern] * 3, retry_from=wear, corrective=True)
        plan_prompts = [p for p in prompts if "### PASS B" in p]
        self.assertTrue(plan_prompts, "the plan is corrected from the saved spec")
        self.assertFalse([p for p in prompts if "### PASS A" in p], "which is not written again")
        self.assertIn("Display top 10 photo scores", plan_prompts[0])
        self.assertEqual(self.planned["verification"]["status"], "approved")
        self.assertFalse(self.planned.get("human_clarification_question"))
        self.assertEqual(self.started, ["schedule_job.py"], "and YOLO starts the build")

    def test_a_new_job_that_takes_the_branch_menus_default_saves_the_plain_setting(self):
        self.plan_a_leaderboard(["src/scoring.py"], branch=())
        self.assertEqual(self.planned["branch_mode"], "new")

    def test_an_unknown_branch_setting_is_still_refused(self):
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()) as said:
            self.plan_a_leaderboard(["src/scoring.py"], args=["--branch-mode", "sideways"])
        self.assertIn("invalid choice: 'sideways'", said.getvalue())

    ORDER = {"status": "concerns", "comments": "The last task could run early.", "suggested_additions": ["Set Task 2 depends_on to [1]."], "findings": [
        {"id": "order", "kind": "technical_deficiency", "summary": "Task 2 has depends_on [] so it can race the task before it."}]}
    LOOSE = {"status": "concerns", "comments": "The score test proves too little.", "findings": [
        {"id": "loose", "kind": "technical_deficiency", "summary": "Task 2 has no test that equal scores keep their order, so a wrong order can pass."}]}

    def replan_a_built_job(self, verdicts, replan_title="Verify the finished leaderboard passes all checks", **fields):
        """A YOLO job whose one task is built, re-planned after building used up the corrections and left an old error."""
        def built(job):
            job.update(completed_task_indices=[0], last_error="INTENT  — Verify with intent evidence for .gitignore.", **{
                "correction_budget": {"total_attempts": 2, "correction_attempts": 2, "verification_retries": 1, "continuations": 0, "strategy_pivot_used": True, "active_attempt": None,
                                      "history": [{"kind": "implementation", "progressed": False}]}, **fields})
        approved = {"status": "approved", "comments": "Fits"}
        return self.plan_a_leaderboard(["src/scoring.py"], args=["--yolo"], verdicts=[approved, *verdicts], retry_from=built, corrective=True, replan_title=replan_title)

    def test_a_replan_of_a_built_job_has_its_own_corrections_whatever_the_build_used(self):
        prompts, reviews = self.replan_a_built_job([self.LOOSE])
        self.assertEqual(len(reviews), 3, "the concern was corrected and reviewed again")
        self.assertEqual(self.planned["verification"]["status"], "approved")
        self.assertEqual(self.planned["verification"]["planning"]["used"], 1)
        self.assertEqual(self.started, ["schedule_job.py"])
        budget = self.planned["correction_budget"]
        self.assertEqual((budget["total_attempts"], budget["strategy_pivot_used"], budget["earlier_attempts"]), (2, True, 1), "the build's own count is as it was")
        self.assertNotIn("set_aside", budget)
        self.assertFalse(self.planned.get("last_error"), "an error from before this review is history")

    def test_the_reviewer_of_a_replan_is_told_what_is_already_built(self):
        _, reviews = self.replan_a_built_job([self.LOOSE])
        self.assertNotIn("ALREADY BUILT", reviews[0])
        for prompt in reviews[1:]:
            self.assertIn("never run again:\n1. Render top 10 photo scores on leaderboard screen\n", prompt)

    def test_concerns_left_when_only_checks_remain_go_to_the_final_check(self):
        both = {**self.LOOSE, "findings": [*self.LOOSE["findings"], *self.ORDER["findings"]], "suggested_additions": self.ORDER["suggested_additions"]}
        _, reviews = self.replan_a_built_job([both] * 4)
        self.assertGreater(len(reviews), 2, "fixing them is tried first")
        review = self.planned["verification"]
        self.assertEqual((review["status"], review["reviewed_as"], self.planned["status"]), ("approved", "concerns", "planned"))
        self.assertEqual(review["builder_notes"], [self.LOOSE["findings"][0]["summary"]], "the code review answers for it; the order of finished tasks is dropped")
        self.assertNotIn("recovery", review)
        self.assertFalse(self.planned.get("human_clarification_question"))
        self.assertEqual(self.started, ["schedule_job.py"])

    def test_concerns_still_stop_a_replan_that_builds_something_or_was_rejected(self):
        for title, verdict in (("Add a friends filter", self.LOOSE), ("Verify the finished leaderboard passes all checks", {**self.LOOSE, "status": "rejected"})):
            with self.subTest(title, status=verdict["status"]):
                self.replan_a_built_job([verdict] * 5, replan_title=title)
                self.assertEqual((self.planned["status"], self.planned["verification"]["status"]), ("human-needed", verdict["status"]))
                self.assertEqual(self.started, [])

    def test_a_file_the_plan_got_wrong_goes_to_the_architect_and_builder_not_the_person(self):
        planner_prompts, verifier_prompts = self.plan_a_leaderboard([".gitignore", "src/gone.py"], declared=False)
        self.assertTrue(any("not found in repository (.gitignore, src/gone.py)" in p for p in planner_prompts), "the planner is told to look")
        self.assertTrue(verifier_prompts, "still reviewed, not held for an answer")
        self.assertFalse([k for k, v in self.planned.items() if "clarification" in k and v], self.planned.get("status"))
        self.assertNotIn("cannot start yet", json.dumps(self.planned))
        gaps = self.planned["plan"]["grounding_gaps"]
        self.assertEqual([(g["kind"], g["material"]) for g in gaps if "src/gone.py" in g["text"]], [("path", True)])
        self.assertIn("src/gone.py", living_spec.grounding_brief_part(self.planned["plan"]))

    def test_the_file_check_leaves_yolos_corrections_for_what_the_architect_finds(self):
        concern = {"status": "concerns", "comments": "The ties are never tested.", "findings": [
            {"id": "ties", "kind": "technical_deficiency", "summary": "Task 1 has no test for equal scores, so a wrong order can pass."}]}
        prompts, reviews = self.plan_a_leaderboard(["src/gone.py"], declared=False, verdicts=[concern], args=["--yolo"])
        self.assertTrue(any("not found in repository (src/gone.py)" in p for p in prompts), "the file check had its try")
        self.assertEqual(len(reviews), 2, "and the architect's concern was still corrected and reviewed again")
        self.assertEqual(self.planned["verification"]["status"], "approved")
        self.assertNotEqual(self.planned["status"], "human-needed")
        self.assertEqual(self.planned["correction_budget"]["total_attempts"], 1)

    def test_planners_and_the_architect_review_carry_the_policy_and_the_repository_evidence(self):
        planner_prompts, verifier_prompts = self.plan_a_leaderboard(["src/payment_gateway.py", "src/feature_flags.py", "package.json"])
        passes = [p for p in planner_prompts if "### PASS A: LIVING FEATURE SPEC" in p or "### PASS B: EXECUTION PLAN" in p]
        self.assertEqual(len(passes), 2)
        for prompt in passes:                     # the planning passes (a targeted JSON patch is not a planning decision)
            self.assertIn("### SIMPLICITY", prompt)
            self.assertIn("1. Reuse existing functionality.", prompt)
            self.assertIn("A *material addition* is", prompt)
            self.assertIn("An ordinary change inside existing code needs no such sentence", prompt)
        self.assertGreaterEqual(len(verifier_prompts), 1)
        review = verifier_prompts[0]
        self.assertIn("**Unnecessary complexity**", review)
        self.assertIn("does it already exist in another form?", review)
        self.assertIn("Raise a `technical_deficiency` only for consequential unnecessary complexity", review)
        self.assertIn("`optional_improvement` and never blocks an otherwise valid plan", review)
        self.assertIn("### WHAT THE PLAN ADDS", review)
        self.assertIn("New dependency or build settings: package.json", review)
        self.assertIn("New configuration or settings: src/feature_flags.py", review)
        self.assertIn("New file `src/payment_gateway.py`; nothing with matching names was found", review)

    def test_a_plan_that_changes_existing_code_gets_no_extra_evidence_or_justification_request(self):
        planner_prompts, verifier_prompts = self.plan_a_leaderboard(["src/scoring.py"])
        self.assertGreaterEqual(len(planner_prompts), 2)
        for prompt in planner_prompts + verifier_prompts:   # a small, grounded plan may not even need the architect
            self.assertNotIn("### WHAT THE PLAN ADDS", prompt)


class PlannerBenchmarkEvaluationTests(unittest.TestCase):
    """5-scenario evaluation suite measuring the Adaptive Specification & Planning Pipeline across:
    1) Sparse input
    2) Partial input
    3) Detailed input
    4) Contradictory input
    5) Outdated input (stale file references)
    """

    def test_scenario_1_sparse_input_separates_low_risk_defaults_from_material_decisions(self):
        raw = "Add a global leaderboard for Photo mode."
        spec = living_spec.normalize({
            "pass": "spec",
            "title": "[Leaderboard] Global Photo Leaderboard",
            "intent": "Allow players to view a global leaderboard for Photo mode",
            "functional_requirements": [
                {"text": "Global leaderboard view for Photo mode", "provenance": "explicit", "source": "user_prompt"},
                {"text": "Follow existing UI design patterns and provide loading, empty, and error states", "provenance": "inferred", "source": "agent_inference"},
            ],
            "acceptance_criteria": [
                {"text": "Photo mode players can open the global leaderboard screen", "provenance": "explicit", "source": "user_prompt"},
            ],
            "decisions": [
                {
                    "question": "Which loading, empty, and error UI pattern should the leaderboard use?",
                    "proposed_default": "Follow existing list loading/empty/error state components",
                    "confidence": "low",
                    "impact": "low",
                    "reversibility": "easy",
                    "resolvable_by": "default_assumption",
                },
                {
                    "question": "What constitutes an eligible Photo mode score and how should ties be resolved?",
                    "proposed_default": "Completed rounds only; ties broken by earliest completion timestamp",
                    "confidence": "low",
                    "impact": "high",
                    "reversibility": "costly",
                    "resolvable_by": "human_decision",
                },
            ],
        }, raw_input=raw)
        self.assertEqual(spec["planning_depth"], "sparse")
        res = risk_engine.evaluate(spec)
        # Low-risk UI pattern became a documented assumption, while material scoring fairness paused at the Intent Gate
        self.assertFalse(res["intent_gate_passed"])
        self.assertEqual(res["behavior"], "clarify")
        self.assertEqual(len(res["auto_assumed"]), 1)
        self.assertEqual(len(res["clarifications_needed"]), 1)
        self.assertIn("eligible Photo mode score", res["clarification_question"])

    def test_scenario_2_partial_input_investigates_repo_and_proceeds_without_unnecessary_questions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init"], cwd=root, capture_output=True, check=True)
            (root / "wordgame").mkdir()
            (root / "wordgame" / "scoring.py").write_text("def score_word(word: str) -> int:\n    return len(word)\n")
            raw = (
                "Add a long-word bonus in Photo mode.\n"
                "Acceptance Criteria:\n"
                "- Words with 7+ letters award 10 bonus points\n"
                "- Bonus points appear in the round summary"
            )
            spec = living_spec.normalize({
                "pass": "spec",
                "title": "[Scoring] Long-Word Bonus",
                "intent": "Award 10 bonus points for 7+ letter words",
                "acceptance_criteria": [
                    {"text": "Words with 7+ letters award 10 bonus points", "provenance": "explicit", "source": "user_prompt"},
                    {"text": "Bonus points appear in the round summary", "provenance": "explicit", "source": "user_prompt"},
                ],
                "decisions": [{
                    "question": "Which scoring module calculates word points?",
                    "proposed_default": "Use score_word in wordgame/scoring.py",
                    "confidence": "low",
                    "impact": "low",
                    "reversibility": "easy",
                    "resolvable_by": "repo_inspection",
                }],
            }, raw_input=raw, root=root)
            self.assertEqual(spec["planning_depth"], "partial")
            res = risk_engine.evaluate(spec, root=root)
            self.assertTrue(res["intent_gate_passed"])
            self.assertEqual(res["clarification_question"], "")
            self.assertEqual(len(res["investigations"]), 1)

    def test_scenario_3_detailed_prd_produces_high_precision_plan_with_zero_unnecessary_assumptions(self):
        raw = (
            "Update `wordgame/scoring.py` function `score_word()`.\n"
            "Acceptance Criteria:\n"
            "- Given a 7-letter word -> `score_word` adds 10 bonus points\n"
            "- Given a 6-letter word -> `score_word` adds 0 bonus points\n"
            "Constraints: Must not modify external dependencies or network behavior.\n"
            "Reference: https://github.com/example/wordgame/issues/42"
        )
        spec = living_spec.normalize({
            "pass": "spec",
            "title": "[Scoring] 7-Letter Bonus in score_word",
            "intent": "Add 10 bonus points for words with 7+ letters in score_word()",
            "functional_requirements": [
                {"text": "Add 10 bonus points in wordgame/scoring.py score_word() when len(word) >= 7", "provenance": "explicit", "source": "user_prompt"},
            ],
            "acceptance_criteria": [
                {"text": "7-letter word adds 10 bonus points", "provenance": "explicit", "source": "user_prompt"},
                {"text": "6-letter word adds 0 bonus points", "provenance": "explicit", "source": "user_prompt"},
            ],
            "constraints": [
                {"text": "Must not modify external dependencies or network behavior", "provenance": "explicit", "source": "user_prompt"},
            ],
            "decisions": [],
        }, raw_input=raw)
        self.assertEqual(spec["planning_depth"], "detailed")
        res = risk_engine.evaluate(spec)
        self.assertTrue(res["intent_gate_passed"])
        self.assertEqual(res["behavior"], "proceed")
        self.assertEqual(spec["assumptions"], [])

    def test_scenario_4_contradictory_input_halts_at_intent_gate_and_names_both_sources(self):
        doc = prd.replace_section(prd.template("WordGame"), "not", "- No network play\n- No user accounts")
        raw = "Add online multiplayer matchmaking with network play and user accounts."
        spec = living_spec.normalize({
            "pass": "spec",
            "title": "[Multiplayer] Online Matchmaking",
            "intent": "Add network play matchmaking",
        }, raw_input=raw, prd_text=doc)
        res = risk_engine.evaluate(spec)
        self.assertFalse(res["intent_gate_passed"])
        self.assertEqual(res["behavior"], "stop_conflict")
        self.assertIn("prd.md#Not this", res["clarification_question"])
        self.assertNotIn("..", res["clarification_question"])

    def test_readme_vs_verified_manifest_conflict_auto_resolves_to_assumption_without_blocking(self):
        spec = living_spec.normalize({
            "pass": "spec",
            "title": "[World] CamelotHills foliage tuning",
            "intent": "Tune CamelotHills foliage density",
            "conflicts": [{
                "requirement_a": "README lists zone 0 under another label",
                "source_a": "README.md",
                "requirement_b": "Manifest defines CamelotHills as region 1, zone 0",
                "source_b": "DaocUnity/Assets/Resources/AssetPack/World/CamelotHills/zone-manifest.json",
                "description": "Use the verified CamelotHills asset folder and manifest identity for tuning and validation. The README label could direct work to the wrong zone.",
            }],
        }, raw_input="Tune CamelotHills foliage density")
        res = risk_engine.evaluate(spec)
        self.assertTrue(res["intent_gate_passed"])
        self.assertEqual(res["conflicts"], [])
        self.assertEqual(res["clarification_question"], "")
        self.assertEqual(len(spec.get("resolved_conflicts") or []), 1)
        self.assertTrue(any("CamelotHills" in a["text"] for a in spec["assumptions"]))

    def test_a_parts_own_assignment_wins_over_what_it_inherited_but_not_over_a_non_goal(self):
        # Job 21's Part 4 (2026-11-30): its job's constraints said the Cotswold visit, its own assignment said the city.
        def gate(source_a, description):
            spec = living_spec.normalize({"pass": "spec", "title": "[Albion Cities] Enter Camelot", "intent": "Enter Camelot city",
                                          "conflicts": [{"requirement_a": "Visit the Cotswold forge", "source_a": source_a,
                                                         "requirement_b": "Visit the city merchant", "source_b": "user_prompt: assigned R-4 and final override",
                                                         "description": description}]}, raw_input="Enter Camelot")
            return risk_engine.evaluate(spec), spec
        res, spec = gate("user_prompt: inherited constraints",
                         "A single visit cannot have both destinations. The explicit child assignment and final override select the city.")
        self.assertTrue(res["intent_gate_passed"])
        self.assertEqual(spec["resolved_conflicts"][0]["resolved_by"], "user_prompt: assigned R-4 and final override")
        self.assertTrue(any("own assignment" in a["text"] for a in spec["assumptions"]))
        res, _ = gate("user_prompt: inherited non-goals", "The job says the city is out of scope for now.")
        self.assertFalse(res["intent_gate_passed"])                         # a job's non-goal still needs a person
        res, _ = gate("user_prompt: original request", "Which destination?")
        self.assertFalse(res["intent_gate_passed"])                         # nothing inherited: unchanged

    def test_scenario_5_outdated_input_flags_stale_paths_and_records_real_candidates(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init"], cwd=root, capture_output=True, check=True)
            (root / "wordgame" / "engine").mkdir(parents=True)
            (root / "wordgame" / "engine" / "rules.py").write_text("def check_word(): return True\n")
            raw = "Update `old_pkg/rules.py` so `check_word()` rejects hyphenated words."
            spec = living_spec.normalize({
                "pass": "spec",
                "title": "[Rules] Reject Hyphenated Words",
                "intent": "Reject hyphenated words in check_word()",
            }, raw_input=raw, root=root)
            risk_engine.evaluate(spec, root=root)
            self.assertEqual(len(spec["stale_references"]), 1)
            self.assertEqual(spec["stale_references"][0]["path"], "old_pkg/rules.py")
            self.assertIn("wordgame/engine/rules.py", spec["stale_references"][0]["replacements"])
            self.assertTrue(any("old_pkg/rules.py" in a["text"] for a in spec["assumptions"]))


class JobStateAndDefaultTests(unittest.TestCase):
    def test_job_state_follows_deferred_slices_conflicts_and_replan_violations(self):
        from orchestrator.web import server

        deferred_state = server.job_state({
            "status": "backlog",
            "deferred_from": "20261118-feature-1",
            "plan": {"tasks": []},
        })
        self.assertEqual(deferred_state["label"], "Deferred slice · no plan yet")
        self.assertIn("Deferred from an earlier slice", deferred_state["reason"])
        self.assertEqual(deferred_state["next"]["action"], "plan_epic")

        conflict_state = server.job_state({
            "status": "human-needed",
            "human_clarification_question": "Conflicting requirements detected: network play vs prd.md#Not this",
            "risk_assessment": {"behavior": "stop_conflict"},
            "plan": {"tasks": []},
        })
        self.assertEqual(conflict_state["label"], "Question for you")
        self.assertIn("conflicting requirements", conflict_state["reason"])

        replan_state = server.job_state({
            "status": "human-needed",
            "human_clarification_question": "Mid-execution replan cannot silently alter approved product requirements",
            "plan": {"tasks": [], "replan_violations": ["Dropped explicit requirement"]},
        })
        # a job saved before stops were structured is read the same way: a requirement the re-plan lost is plan work, not a question
        self.assertEqual(replan_state["label"], "Plan needs correction")
        self.assertEqual(replan_state["next"]["action"], "revise")
        scope_state = server.job_state({
            "status": "human-needed",
            "human_clarification_question": "Mid-execution replan cannot silently alter approved product requirements",
            "plan": {"tasks": [], "replan_violations": ["Revised plan substitutes a simpler deliverable (report-only) instead of the requested outcome."]},
        })
        self.assertEqual((scope_state["label"], scope_state["next"]["action"]), ("Decision needed", "answer"))   # only a scope change is asked

    def test_every_feature_has_success_criteria_and_kpi_guardrails_respect_recommend_once_then_ignore(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runtime = root / ".orchestrator"

            # 1) First feature with no connected analytics app:
            #    - Has implied success_criteria
            #    - Recommends KPI / analytics setup ONCE
            spec_1 = living_spec.normalize(
                {"pass": "spec", "title": "[Photo] Global Leaderboard", "intent": "Show global scores in Photo mode"},
                raw_input="Add a global leaderboard for Photo mode.",
                root=root,
            )
            self.assertTrue(spec_1["success_criteria"], "Every feature must have success criteria (explicit or implied)")
            self.assertEqual(spec_1["success_criteria"][0]["provenance"], "inferred")
            self.assertEqual(spec_1["kpi_metrics"]["status"], "recommend_setup_once")
            self.assertIn("No analytics app is connected yet", spec_1["kpi_metrics"]["recommendation"])
            plan_1 = living_spec.merge_spec_into_plan({"tasks": []}, spec_1, {"gate_policy": "human_approval"})
            self.assertIn("kpi_setup_recommendation", plan_1)

            # 2) Second feature while analytics is STILL not connected:
            #    - Still has success_criteria
            #    - Silently ignores KPIs (no repeated recommendation)
            spec_2 = living_spec.normalize(
                {"pass": "spec", "title": "[Photo] Daily Challenge", "intent": "Add daily challenge prompt"},
                raw_input="Add daily challenge prompt.",
                root=root,
            )
            self.assertTrue(spec_2["success_criteria"])
            self.assertEqual(spec_2["kpi_metrics"]["status"], "ignored_until_connected")
            self.assertEqual(spec_2["kpi_metrics"]["recommendation"], "")
            self.assertIsNone(spec_2["kpi_metrics"]["primary_kpi"])
            self.assertEqual(spec_2["kpi_metrics"]["guardrail_kpis"], [])
            plan_2 = living_spec.merge_spec_into_plan({"tasks": []}, spec_2, {"gate_policy": "human_approval"})
            self.assertNotIn("kpi_setup_recommendation", plan_2)

            # 3) Connect Mixpanel + Sentry in Setup (.orchestrator/config/settings.json):
            #    - KPIs + guardrail / counter-KPI metrics activate automatically and tie to success_criteria
            cfg_dir = runtime / "config"
            cfg_dir.mkdir(parents=True, exist_ok=True)
            (cfg_dir / "settings.json").write_text(json.dumps({
                "analytics_provider": "mixpanel",
                "analytics_key": "MP_SECRET",
                "analytics_region": "us",
                "integrations": {"sentry": {"token": "SENTRY_SECRET"}},
                "kpi_setup_recommended_once": True,
            }))
            spec_3 = living_spec.normalize(
                {
                    "pass": "spec",
                    "title": "[Photo] Share Score Card",
                    "intent": "Allow players to share their Photo mode score card",
                    "success_criteria": [
                        {"text": "At least 25% of completed Photo rounds trigger a score card share", "provenance": "explicit", "source": "user_prompt"},
                    ],
                },
                raw_input="Allow players to share their Photo mode score card. Success Criteria: 25% share rate.",
                root=root,
            )
            self.assertEqual(spec_3["success_criteria"][0]["provenance"], "explicit")
            km = spec_3["kpi_metrics"]
            self.assertEqual(km["status"], "active")
            self.assertTrue(km["analytics_connected"])
            self.assertEqual(km["connected_apps"], ["Mixpanel", "Sentry"])
            self.assertIsNotNone(km["primary_kpi"])
            self.assertEqual(km["primary_kpi"]["analytics_app"], "Mixpanel")
            self.assertIn("25% of completed Photo rounds", km["primary_kpi"]["tied_to_success_criterion"])
            self.assertTrue(km["guardrail_kpis"], "Must include guardrail / counter-KPI metric alongside primary KPI")
            self.assertEqual(km["guardrail_kpis"][0]["direction"], "down")
            self.assertEqual(km["guardrail_kpis"][0]["analytics_app"], "Sentry")
            pass_b_text = living_spec.pass_b_context(spec_3, {})
            self.assertIn("Feature Success Criteria (Explicit or Implied):", pass_b_text)
            self.assertIn("**Guardrail / Counter-KPI**:", pass_b_text)


class PrototypeFirstExperienceLoopTests(unittest.TestCase):
    """Tests for the Prototype-First Progressive Specification ('Build -> Experience -> Refine') upgrades:
    1) TTFE Risk Engine re-tuning (reversible product hypotheses vs unsafe/irreversible blockers)
    2) Human Experience Loop (v0.1 -> v0.2 -> v0.3) and 5-way Change-Impact Classifier
    3) Architectural Decay / Cruft & Refactor Guardrail after >= 3 patches to the same file
    4) Safe Undo reverting git commits and restoring prior LivingFeatureSpec snapshot
    5) Intent-Convergence Metrics (TTFE, Time per Iteration, Iterations to Acceptance, Rework Rate, Interaction Burden)
    """

    def test_prototype_first_mode_acts_by_default_on_scoring_hypotheses_but_blocks_on_privacy(self):
        # Reversible scoring/tie-breaker rule with a proposed default acts by default in prototype_first mode
        scoring_spec = living_spec.normalize({
            "pass": "spec",
            "title": "[Leaderboard] Photo Mode",
            "intent": "Add a global leaderboard for Photo mode",
            "decisions": [{
                "question": "How should ties be resolved and do retries count toward ranking?",
                "proposed_default": "Highest score wins; retries allowed in v0.1; earliest timestamp breaks ties",
                "confidence": "low",
                "impact": "high",
                "reversibility": "easy",
                "resolvable_by": "human_decision",
            }],
        }, raw_input="Add a global leaderboard for Photo mode")
        res = risk_engine.evaluate(scoring_spec, prototype_first=True)
        self.assertTrue(res["intent_gate_passed"], "Reversible scoring hypothesis should not block v0.1 TTFE")
        self.assertEqual(res["decisions"][0]["action"], "assume_hypothesis")
        self.assertEqual(len(scoring_spec["product_hypotheses"]), 1)
        self.assertIn("retries allowed in v0.1", scoring_spec["product_hypotheses"][0]["chosen_default"])

        # Unsafe privacy/PII decision MUST still block even in prototype_first mode
        privacy_spec = living_spec.normalize({
            "pass": "spec",
            "title": "[Leaderboard] Photo Mode",
            "intent": "Add a global leaderboard for Photo mode",
            "decisions": [{
                "question": "Should the leaderboard expose private account email addresses?",
                "proposed_default": "Show display name only",
                "confidence": "low",
                "impact": "low",
                "reversibility": "easy",
                "resolvable_by": "default_assumption",
            }],
        }, raw_input="Add a global leaderboard for Photo mode")
        res_priv = risk_engine.evaluate(privacy_spec, prototype_first=True)
        self.assertFalse(res_priv["intent_gate_passed"], "Privacy/PII risk must always pause at Intent Gate")
        self.assertEqual(res_priv["behavior"], "clarify")

    def test_change_impact_classifier_covers_all_five_feedback_types(self):
        self.assertEqual(
            experience_loop.classify_feedback("Make the header font smaller and adjust button padding")["feedback_type"],
            "visual_or_copy",
        )
        self.assertEqual(
            experience_loop.classify_feedback("This shouldn't count retries. Also normalize scores so harder puzzles aren't penalized.")["feedback_type"],
            "behavior_change",
        )
        self.assertEqual(
            experience_loop.classify_feedback("This should also work for Abstract mode")["feedback_type"],
            "new_capability",
        )
        self.assertEqual(
            experience_loop.classify_feedback("Scrap this approach and redesign from scratch with a new architecture")["feedback_type"],
            "fundamental_rethink",
        )
        self.assertEqual(
            experience_loop.classify_feedback("Undo that last change")["feedback_type"],
            "undo",
        )

    def test_experience_loop_evolves_spec_locks_behaviors_triggers_refactor_guardrail_and_undoes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runtime = root / ".orchestrator"
            subprocess.run(["git", "init"], cwd=root, capture_output=True, check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=root, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=root, check=True)
            (root / "scoring.py").write_text("def score(): return 10\n")
            subprocess.run(["git", "add", "scoring.py"], cwd=root, check=True)
            subprocess.run(["git", "commit", "-m", "v0.1 initial"], cwd=root, capture_output=True, check=True)
            v1_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()

            spec = living_spec.normalize({
                "pass": "spec",
                "title": "[Leaderboard] Photo Mode",
                "intent": "Add a global leaderboard for Photo mode",
                "acceptance_criteria": [
                    {"text": "Displays player names and scores sorted descending", "provenance": "explicit", "source": "user_prompt"},
                    {"text": "Retries count toward leaderboard ranking", "provenance": "inferred", "source": "prototype_hypothesis"},
                ],
                "assumptions": [
                    {"text": "Retries count toward leaderboard ranking", "provenance": "inferred", "source": "prototype_hypothesis"},
                ],
            }, raw_input="Add a global leaderboard for Photo mode", root=root)
            job = {
                "job_id": "20261118-feature-lb",
                "title": "[Leaderboard] Photo Mode",
                "status": "review-needed",
                "created_at": "2026-11-18T20:00:00+00:00",
                "ai_modified_files": ["scoring.py"],
                "spec": spec,
                "plan": {"summary": "Photo leaderboard", "likely_files": ["scoring.py"], "tasks": [{"title": "Build leaderboard", "likely_files": ["scoring.py"]}]},
            }

            # 1) Record first playable experience (v0.1) -> computes TTFE (120s)
            experience_loop.record_first_experience(job, commit_sha=v1_sha, now_iso="2026-11-18T20:02:00+00:00")
            self.assertEqual(job["iteration_version"], "0.1")
            self.assertEqual(job["ttfe_seconds"], 120.0)

            # 2) User reacts to v0.1: "This shouldn't count retries. Also normalize scores." -> v0.2 behavior_change
            out_v2 = experience_loop.apply_experience_feedback(
                job,
                "This shouldn't count retries. Also normalize scores so harder puzzles aren't penalized.",
                root=root,
                runtime_dir=runtime,
                now_iso="2026-11-18T20:03:00+00:00",
            )
            self.assertEqual(out_v2["version"], "0.2")
            self.assertEqual(out_v2["classification"]["feedback_type"], "behavior_change")
            self.assertEqual(out_v2["next_execution"], "build_refinement")
            ac_texts = [a["text"] for a in job["spec"]["acceptance_criteria"]]
            # Old inferred "Retries count toward leaderboard ranking" is superseded; explicit criterion is locked
            self.assertNotIn("Retries count toward leaderboard ranking", ac_texts)
            self.assertTrue(any("shouldn't count retries" in a.lower() for a in ac_texts))
            self.assertTrue(any("Displays player names and scores" in b["text"] for b in job["spec"]["locked_behaviors"]))

            # Commit v0.2 change in git so we can test Undo and Churn
            (root / "scoring.py").write_text("def score(first_attempt=True): return 10 if first_attempt else 0\n")
            subprocess.run(["git", "add", "scoring.py"], cwd=root, check=True)
            subprocess.run(["git", "commit", "-m", "v0.2 first attempt only"], cwd=root, capture_output=True, check=True)
            v2_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
            job["experience_versions"][-1]["commit"] = v2_sha

            # 3) Being in the plan is not a change: nothing says scoring.py was patched three times (v0.3)
            out_v3 = experience_loop.apply_experience_feedback(
                job,
                "Adjust score multiplier calculation for time bonus",
                root=root,
                runtime_dir=runtime,
                now_iso="2026-11-18T20:04:00+00:00",
            )
            self.assertEqual(out_v3["version"], "0.3")
            self.assertFalse(out_v3["refactor_recommended"], "planned files are not patches")
            self.assertEqual(job["churn_guardrail"]["hot_files"], [])
            prompt_v3 = experience_loop.format_refinement_prompt(job, "Adjust score multiplier", out_v3)
            self.assertNotIn("ARCHITECTURAL REFACTOR GUARDRAIL", prompt_v3)
            self.assertIn("LOCKED BEHAVIORS FROM PREVIOUS ITERATIONS", prompt_v3)

            # 4) User asks for a new capability ("This should also work for Abstract mode") -> creates backlog slice (v0.4)
            out_v4 = experience_loop.apply_experience_feedback(
                job,
                "This should also work for Abstract mode",
                root=root,
                runtime_dir=runtime,
                now_iso="2026-11-18T20:05:00+00:00",
            )
            self.assertEqual(out_v4["classification"]["feedback_type"], "new_capability")
            self.assertEqual(out_v4["next_execution"], "backlog_slice_created")
            self.assertTrue(out_v4["created_backlog_jobs"])

            # 5) User says "Undo that last change" -> reverts to previous spec snapshot (v0.5)
            out_v5 = experience_loop.apply_experience_feedback(
                job,
                "Undo that last change",
                root=root,
                runtime_dir=runtime,
                now_iso="2026-11-18T20:06:00+00:00",
            )
            self.assertEqual(out_v5["classification"]["feedback_type"], "undo")
            self.assertEqual(out_v5["next_execution"], "reverted")

            # 6) Verify Intent-Convergence Metrics calculation
            job["status"] = "completed"
            metrics = experience_loop.compute_convergence_metrics([job])
            self.assertEqual(metrics["avg_ttfe_seconds"], 120.0)
            self.assertEqual(metrics["avg_iteration_seconds"], 60.0)
            self.assertEqual(metrics["avg_iterations_to_accept"], 5.0)
            self.assertGreater(metrics["rework_regression_rate"], 0.0)


class RefactorGuardrailTests(unittest.TestCase):
    def history(self, root, feedback=("", "Make it faster", "Make it bigger", "Make it louder"), files=("scoring.py",)):
        """A job with one committed attempt per item of `feedback`, each really changing `files` (and one file that isn't the job's)."""
        git = lambda *a: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *a], cwd=root, capture_output=True, text=True, check=True).stdout.strip()
        git("init", "-q")
        job = {"title": "Score", "ai_modified_files": list(files), "ai_untracked_files": [],
               "plan": {"summary": "Score", "likely_files": ["scoring.py", "planned.py"], "tasks": []},
               "spec": {"intent": "Score", "acceptance_criteria": [{"text": "Scores show", "provenance": "explicit"}]}}
        for n, said in enumerate(feedback):
            if n:
                experience_loop.apply_experience_feedback(job, said, root=root)
            for f in (*files, "someone_elses.py"):
                (root / f).write_text(f"{n}\n")
            git("add", "-A"); git("commit", "-qm", str(n))
            if n:
                experience_loop.record_version_commit(job, root, git("rev-parse", "HEAD"))
            else:
                experience_loop.record_first_experience(job, commit_sha=git("rev-parse", "HEAD"))
        return job

    def test_three_real_changes_recommend_tidying_only_those_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            job = self.history(Path(tmp))
            churn = experience_loop.assess_iteration_churn(job)
            self.assertEqual(churn["hot_files"], ["scoring.py"])
            self.assertEqual(churn["file_touch_counts"], {"scoring.py": 4})
            self.assertIn("at least 4 attempts", churn["directive"])
            out = experience_loop.apply_experience_feedback(job, "Make it rounder", root=Path(tmp))
            self.assertIn("ARCHITECTURAL REFACTOR GUARDRAIL", experience_loop.format_refinement_prompt(job, "Make it rounder", out))

    def test_cleanup_attempts_and_two_changes_do_not(self):
        from orchestrator import scope_check
        trim = scope_check.trim_request([{"title": "New files", "detail": "x", "files": ["x.py"]}], "Score")
        with tempfile.TemporaryDirectory() as tmp:
            job = self.history(Path(tmp), ("", trim, trim, "Make it louder"))
            self.assertEqual(experience_loop.assess_iteration_churn(job)["file_touch_counts"], {"scoring.py": 2})
            self.assertFalse(experience_loop.assess_iteration_churn(job)["refactor_recommended"])

    def test_a_notice_saved_from_planned_files_is_not_shown(self):
        old = {"feedback": "x", "feedback_type": "behavior_change", "files_changed": ["a.py"]}
        job = {"experience_versions": [{**old, "feedback_type": "initial_prototype"}, old, dict(old)],
               "churn_guardrail": {"refactor_recommended": True, "hot_files": ["a.py"], "directive": "old"}}
        self.assertEqual(experience_loop.experience_summary(job)["churn_guardrail"], {"refactor_recommended": False, "hot_files": [], "directive": ""})


class ExperienceApiAndUiTests(unittest.TestCase):
    """End-to-end API, CLI action, and UI rendering tests for the Prototype-First Experience Loop."""

    def test_server_experience_endpoint_and_analytics_convergence_metrics(self):
        from orchestrator.web import server as ui

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init"], cwd=root, capture_output=True, check=True)
            jdir = ui.jobs_dir(root)
            jdir.mkdir(parents=True, exist_ok=True)
            job_id = "20261118-feature-photo-lb"
            job_path = jdir / f"{job_id}.json"

            spec = living_spec.normalize({
                "pass": "spec",
                "title": "[Leaderboard] Photo Mode",
                "intent": "Add a global leaderboard for Photo mode",
                "acceptance_criteria": [
                    {"text": "Shows top 50 scores", "provenance": "explicit", "source": "user_prompt"},
                    {"text": "Counts retries toward ranking", "provenance": "inferred", "source": "prototype_hypothesis"},
                ],
            }, raw_input="Add a global leaderboard for Photo mode", root=root)
            job = {
                "job_id": job_id,
                "type": "feature-plan",
                "title": "[Leaderboard] Photo Mode",
                "status": "review-needed",
                "approved": True,
                "auto_passed_gates": True,
                "created_at": "2026-11-18T20:00:00+00:00",
                "ai_modified_files": ["wordgame/scoring.py"],
                "spec": spec,
                "plan": {
                    "summary": "Photo mode leaderboard",
                    "likely_files": ["wordgame/scoring.py"],
                    "tasks": [{"title": "Build leaderboard", "likely_files": ["wordgame/scoring.py"]}],
                },
            }
            experience_loop.record_first_experience(job, commit_sha="abc1234", now_iso="2026-11-18T20:01:30+00:00")
            ui.write_json_file(job_path, job)

            # 1) job_detail exposes experience workspace state and spec
            detail = ui.job_detail(root, job_id)
            self.assertEqual(detail["experience"]["version"], "0.1")
            self.assertTrue(detail["experience"]["preview_ready"])
            self.assertEqual(detail["experience"]["ttfe_seconds"], 90.0)
            self.assertEqual(detail["summary"]["iteration_version"], "0.1")

            # 2) Run job_actions.refine for new_capability and undo
            from orchestrator.scripts import job_actions
            rc_cap = job_actions.refine(job_path, "This should also work for Abstract mode")
            self.assertEqual(rc_cap, 0)
            after_cap = ui.read_json_file(job_path)
            self.assertEqual(after_cap["iteration_version"], "0.2")
            self.assertTrue(after_cap.get("deferred_job_ids"))

            rc_undo = job_actions.refine(job_path, "Undo that last change")
            self.assertEqual(rc_undo, 0)
            after_undo = ui.read_json_file(job_path)
            self.assertEqual(after_undo["iteration_version"], "0.3")
            self.assertEqual(after_undo["experience_versions"][-1]["feedback_type"], "undo")

            # 3) Mark completed and verify analytics_overview -> performance includes all 5 Intent-Convergence Metrics
            after_undo["status"] = "completed"
            ui.write_json_file(job_path, after_undo)
            overview = ui.analytics_overview(root)
            perf = overview["performance"]
            self.assertEqual(perf["avg_ttfe_seconds"], 90.0)
            self.assertEqual(perf["avg_iterations_to_accept"], 3.0)
            self.assertIsNotNone(perf["rework_regression_rate"])
            self.assertEqual(perf["avg_interaction_burden"], 0.0)

    def test_only_real_guesses_are_offered_as_assumed_defaults(self):
        def guess(category, status="active_hypothesis"):
            return {"id": category + status, "question": "Q?", "chosen_default": "A", "category": category, "status": status}
        spec = {"assumptions": [{"text": "Use the existing zone id", "reason": "Verified"}],
                "product_hypotheses": [guess("convention"), guess("high_confidence"), guess("product_hypothesis"),
                                       guess("default_assumption"), guess("product_hypothesis", "refined_by_user")]}
        shown = experience_loop.experience_summary({"spec": spec})["product_hypotheses"]
        self.assertEqual([h["category"] for h in shown], ["product_hypothesis", "default_assumption"])
        sure = {**spec, "product_hypotheses": [guess("convention")]}
        self.assertEqual(experience_loop.experience_summary({"spec": sure})["product_hypotheses"], [])  # no stand-ins

    def test_ui_includes_experience_workspace_and_convergence_metrics(self):
        app_js = (ROOT_DIR / "orchestrator" / "web" / "static" / "app.js").read_text(encoding="utf-8")
        for expected in (
            'class="job-stepper-history"',
            'pages["job-versions"]',
            "data-restore-version",
            "data-experience-edit",
            "The next attempt will also tidy up",
            "data-run-experience-version",
            "data-run-feedback-impact",
        ):
            self.assertIn(expected, app_js)
        for removed in (
            "Time to first experience (TTFE)",
            "Time per feedback iteration",
            "Iterations to acceptance",
            "Rework &amp; regression rate",
            "User interaction burden",
        ):
            self.assertNotIn(removed, app_js)
        self.assertNotIn('id="experience-workspace"', app_js)
        self.assertNotIn("Experience &amp; Refine · Version", app_js)
        self.assertNotIn("continue setup", app_js)


class PipelineDebloatingTests(unittest.TestCase):
    """Tests for the 6 LLM prompt & step de-bloating optimizations."""

    def test_conditional_architect_verifier_skips_clean_grounded_high_tier_plans(self):
        from types import SimpleNamespace
        spec = living_spec.normalize({
            "pass": "combined",
            "title": "[Scoring] Bonus badge",
            "intent": "Add bonus badge",
            "stories": [{"id": "story-1", "title": "Bonus badge", "summary": "Show bonus badge"}],
        }, raw_input="Add bonus badge")
        risk = risk_engine.evaluate(spec)
        grounded_plan = {
            "tasks": [{
                "title": "Render bonus badge when score bonus applies",
                "description": "Add badge to score view",
                "acceptance_criteria": ["Badge renders when bonus > 0"],
                "likely_files": ["wordgame/scoring.py", "tests/test_scoring.py"],
                "tests": ["test_bonus_badge"],
                "complexity": "small",
            }],
        }
        high_paid = SimpleNamespace(tier=2, cost_factor=1.0)
        free_model = SimpleNamespace(tier=3, cost_factor=0.0)
        extreme_model = SimpleNamespace(tier=1, cost_factor=2.0)

        # Clean, grounded, single-slice plan from High-tier paid model skips redundant verifier call
        self.assertFalse(risk_engine.should_run_architect_verifier(spec, risk, grounded_plan, high_paid))
        # Extreme model always skips
        self.assertFalse(risk_engine.should_run_architect_verifier(spec, risk, grounded_plan, extreme_model))
        # Free model still runs verifier
        self.assertTrue(risk_engine.should_run_architect_verifier(spec, risk, grounded_plan, free_model))
        # Ungrounded plan (missing likely_files/tests) still runs verifier
        ungrounded_plan = {"tasks": [{"title": "Task 1", "acceptance_criteria": ["AC"], "likely_files": [], "tests": []}]}
        self.assertTrue(risk_engine.should_run_architect_verifier(spec, risk, ungrounded_plan, high_paid))

    def test_single_pass_collapse_and_combined_quality_retry_minimize_planner_calls(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as state_tmp:
            root = Path(tmp)
            old_env = os.environ.copy()
            old_modules = dict(sys.modules)
            try:
                os.environ["ORCHESTRATOR_PROJECT_ROOT"] = str(root)
                os.environ["ORCHESTRATOR_RUNTIME_DIR"] = ".orchestrator"
                os.environ["ORCHESTRATOR_USER_STATE_DIR"] = state_tmp
                subprocess.run(["git", "init"], cwd=root, capture_output=True, check=True)
                (root / "README.md").write_text("# Test")
                for mod in [m for m in sys.modules if m.startswith("orchestrator") or m in ("common", "new_job", "probe_machine")]:
                    del sys.modules[mod]
                from orchestrator import cli
                cli.main(["init", "--root", str(root), "--project-name", "Test", "--base-branch", "main"])
                for mod in [m for m in sys.modules if m.startswith("orchestrator") or m in ("common", "new_job", "probe_machine")]:
                    del sys.modules[mod]

                from orchestrator.scripts import common, new_job

                def make_paths(job_id: str):
                    jdir = root / ".orchestrator" / "jobs"
                    odir = root / ".orchestrator" / "output" / job_id
                    jdir.mkdir(parents=True, exist_ok=True)
                    odir.mkdir(parents=True, exist_ok=True)
                    return common.JobPaths(job_file=jdir / f"{job_id}.json", brief_file=odir / "brief.md", output_dir=odir)

                # 1) Single-Pass Collapse ("pass": "combined" with tasks & test_cases) completes in 1 LLM call (Pass B skipped)
                single_pass_calls: list[str] = []

                def fake_single_pass(model, prompt, *a, **k):
                    single_pass_calls.append(prompt)
                    if k.get("role") == "verifier":
                        return (json.dumps({"status": "approved", "comments": "The plan matches the request."}), "mock-verifier", "sid-v")
                    return (json.dumps({
                        "pass": "combined",
                        "title": "[Scoring] Long-word bonus",
                        "summary": "Add 10-point bonus",
                        "intent": "Add 10-point bonus for 7+ letter words",
                        "acceptance_criteria": [{"text": "7+ letters add 10 points", "provenance": "explicit", "source": "user_prompt"}],
                        "tasks": [{
                            "title": "A 7-letter word scores 10 extra points end to end",
                            "description": "Add bonus to score()",
                            "acceptance_criteria": ["7+ letters add 10 points"],
                            "likely_files": ["README.md"],
                            "tests": ["test_bonus"],
                            "complexity": "small",
                        }],
                        "test_cases": [{
                            "title": "Seven letters get bonus",
                            "type": "unit",
                            "expected": "10 extra points",
                            "covers": ["7+ letters add 10 points"],
                            "tests": ["test_bonus"],
                        }],
                    }), "mock-model", "sid-1")

                with patch.object(new_job, "ROOT", root), \
                     patch.object(new_job, "make_job_paths", side_effect=make_paths), \
                     patch.object(new_job, "run_llm", side_effect=fake_single_pass), \
                     patch("sys.stdin", io.StringIO("")):
                    new_job.main(["feature", "--summary", "Add 10-point bonus", "--branch-mode", "manual",
                                  "--no-dispatch", "--allowed-models", "gemini", "--allowed-machines", "local"])
                self.assertEqual(len(single_pass_calls), 2, "A combined plan skips Pass B and receives an intent review")
                self.assertIn("Add 10-point bonus", single_pass_calls[1])
                for jf in (root / ".orchestrator" / "jobs").glob("*.json"):
                    jf.unlink()

                # 2) Combined quality retry: a plan with BOTH missing test cases AND layered tasks makes only 1 retry call
                combined_retry_calls: list[str] = []
                bad_then_good = [
                    json.dumps({
                        "pass": "combined",
                        "title": "Layered & Untested",
                        "summary": "Bad plan",
                        "tasks": [
                            {"title": "Database schema for scores", "description": "Schema", "acceptance_criteria": ["AC1"], "likely_files": ["README.md"], "tests": [], "complexity": "small"},
                            {"title": "Scores API endpoint", "description": "API", "acceptance_criteria": ["AC1"], "likely_files": ["README.md"], "tests": [], "complexity": "small"},
                            {"title": "Scores UI screen", "description": "UI", "acceptance_criteria": ["AC1"], "likely_files": ["README.md"], "tests": [], "complexity": "small"},
                        ],
                        "test_cases": [],  # missing test cases AND layered tasks!
                    }),
                    json.dumps({
                        "title": "Sliced & Tested",
                        "summary": "Fixed plan",
                        "tasks": [{
                            "title": "Player sees top scores end to end",
                            "description": "End to end slice",
                            "acceptance_criteria": ["AC1"],
                            "likely_files": ["README.md"],
                            "tests": ["test_ac1"],
                            "complexity": "small",
                        }],
                        "test_cases": [{
                            "title": "AC1 holds",
                            "type": "unit",
                            "expected": "Top scores render",
                            "covers": ["AC1"],
                            "tests": ["test_ac1"],
                        }],
                    }),
                ]

                def fake_combined_retry(model, prompt, *a, **k):
                    combined_retry_calls.append(prompt)
                    if k.get("role") == "verifier":
                        return (json.dumps({"status": "approved", "comments": "The plan matches the request."}), "mock-verifier", "sid-v")
                    return (bad_then_good[min(len(combined_retry_calls) - 1, 1)], "mock-model", f"sid-{len(combined_retry_calls)}")

                with patch.object(new_job, "ROOT", root), \
                     patch.object(new_job, "make_job_paths", side_effect=make_paths), \
                     patch.object(new_job, "run_llm", side_effect=fake_combined_retry), \
                     patch("sys.stdin", io.StringIO("")):
                    new_job.main(["feature", "--summary", "Show top scores", "--branch-mode", "manual",
                                  "--no-dispatch", "--allowed-models", "gemini", "--allowed-machines", "local"])

                self.assertEqual(len(combined_retry_calls), 3, "Combine quality retries and review the resulting plan")
                self.assertIn("TEST CASES", combined_retry_calls[1])
                self.assertIn("PLAN SHAPE (re-plan requested)", combined_retry_calls[1])
            finally:
                sys.modules.clear()
                sys.modules.update(old_modules)
                os.environ.clear()
                os.environ.update(old_env)

    def test_cohesive_task_batching_combines_overlapping_small_tasks_and_separates_disjoint_tasks(self):
        from orchestrator.scripts import worker_run
        overlapping = [
            {"title": "Add bonus constant", "description": "Define constant", "acceptance_criteria": ["AC1"],
             "likely_files": ["wordgame/scoring.py", "tests/test_scoring.py"], "tests": ["test_1"], "complexity": "small"},
            {"title": "Apply bonus in score()", "description": "Update score()", "acceptance_criteria": ["AC2"],
             "likely_files": ["wordgame/scoring.py", "tests/test_scoring.py"], "tests": ["test_2"], "complexity": "small"},
        ]
        self.assertEqual(worker_run.can_batch_cohesive_tasks(overlapping, []), [0, 1])
        merged = worker_run.merge_batched_tasks(overlapping, [0, 1])
        self.assertIn("Add bonus constant + Apply bonus in score()", merged["title"])
        self.assertEqual(merged["acceptance_criteria"], ["AC1", "AC2"])
        self.assertEqual(merged["tests"], ["test_1", "test_2"])

        disjoint = [
            {"title": "Update scoring", "likely_files": ["wordgame/scoring.py"], "complexity": "small"},
            {"title": "Document in README", "likely_files": ["README.md"], "complexity": "small"},
        ]
        self.assertEqual(worker_run.can_batch_cohesive_tasks(disjoint, []), [])

    def test_deterministic_failure_summary_and_prd_skip_guardrails(self):
        from orchestrator.scripts import run_build_and_tests as runner
        summary = runner.analyze_failure("test", "Running suite...\nFAIL: test_score (tests.TestScoring)\nAssertionError: 10 != 20\n")
        self.assertIn("Deterministic Test Failure Summary", summary)
        self.assertIn("FAIL: test_score", summary)

        # prd.should_check skips visual_or_copy and undo refinements, and YOLO-only autoresponses on bug jobs
        self.assertFalse(prd.should_check({
            "type": "feature-plan",
            "experience_feedback": [{"feedback_type": "visual_or_copy"}],
        }))
        self.assertFalse(prd.should_check({
            "type": "feature-plan",
            "experience_feedback": [{"feedback_type": "undo"}],
        }))
        self.assertFalse(prd.should_check({
            "type": "bug-fix",
            "clarification_history": [{"question": "Q?", "answer": "A", "auto": True}],
        }))
        self.assertTrue(prd.should_check({
            "type": "bug-fix",
            "clarification_history": [{"question": "Q?", "answer": "A", "auto": False}],
        }))
        self.assertTrue(prd.should_check({"type": "feature-plan"}))


if __name__ == "__main__":
    unittest.main()
