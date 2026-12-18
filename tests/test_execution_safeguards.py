"""Targeted tests for intent preservation, parent purpose retention, stagnation checks, and concise copy."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from orchestrator import design_system, job_lineage, living_spec, task_growth, test_commands, test_setup


class TestExecutionSafeguards(unittest.TestCase):
    def test_intent_comparison_block_preserves_original_outcome_and_assumptions(self) -> None:
        raw = (
            "Make server status clear at a quick glance.\n\n"
            "## Anything left open\n"
            "Where the request doesn't say (approach, UX details), pick the most conventional option."
        )
        spec = {
            "intent": "Users can immediately identify which project servers are running.",
            "expected_outcome": "Servers card shows one status row per server.",
            "assumptions": [
                {"text": "Consolidate service statuses behind row expansion", "reason": "Keep default view flat"},
            ],
        }
        block = living_spec.intent_comparison_block(raw_input=raw, spec=spec)
        self.assertIn("Original request (verbatim):", block)
        self.assertIn("Make server status clear at a quick glance.", block)
        self.assertNotIn("Anything left open", block)
        self.assertIn("Interpreted outcome:", block)
        self.assertIn("Users can immediately identify which project servers are running.", block)
        self.assertIn("Implementation assumptions:", block)
        self.assertIn("Consolidate service statuses behind row expansion", block)

    def test_job_lineage_never_truncates_parent_intent_or_expected_outcome(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runtime = Path(tmp)
            jobs_dir = runtime / "jobs"
            jobs_dir.mkdir(parents=True)
            long_constraints = [f"Constraint {i}: " + ("x" * 180) for i in range(15)]
            parent = {
                "job_id": "JOB-PARENT",
                "title": "Make project creation intuitive",
                "spec": {
                    "intent": "Make project creation intuitive without jargon.",
                    "expected_outcome": "A new user completes setup in under 60 seconds.",
                    "constraints": long_constraints,
                    "non_goals": ["No custom wizard builder"],
                    "functional_requirements": [{"id": "R-1", "text": "Preserve the user's request"}],
                    "success_criteria": [{"text": "Setup completes cleanly"}],
                },
            }
            (jobs_dir / "JOB-PARENT.json").write_text(json.dumps(parent), encoding="utf-8")
            child = {
                "job_id": "JOB-CHILD",
                "parent_job_id": "JOB-PARENT",
                "story": {"covers": ["R-1"]},
            }
            block, _ = job_lineage.context(runtime, child)
            self.assertIn("Parent intent: Make project creation intuitive without jargon.", block)
            self.assertIn("Expected outcome: A new user completes setup in under 60 seconds.", block)

    def test_stagnation_detects_repeated_failure_no_improvement_and_repeated_approach(self) -> None:
        job: dict = {}
        self.assertIsNone(task_growth.check_stagnation(job, failure_signature="AssertionError at test_foo.py:12"))
        stagnant = task_growth.check_stagnation(job, failure_signature="AssertionError at test_foo.py:19")
        self.assertIsNotNone(stagnant)
        self.assertIn("the same failure occurred twice", stagnant["reasons"])

        job2 = {
            "debug_history": [
                {"result": {"build_ok": True, "tests_ok": False}},
                {"result": {"build_ok": True, "tests_ok": False}},
            ],
            "builder_hypothesis": "Retry without changing parser",
        }
        self.assertIsNotNone(task_growth.check_stagnation(job2, build_ok=True, test_ok=False))

        job3: dict = {}
        self.assertIsNone(task_growth.check_stagnation(job3, continuation_reason="Missing tests for button"))
        again = task_growth.check_stagnation(job3, continuation_reason="Missing tests for button")
        self.assertIsNotNone(again)
        self.assertIn("the builder stopped for the same unfinished reason twice", again["reasons"])

    def test_design_system_includes_concise_copy_principles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "docs").mkdir(parents=True)
            (root / "docs" / "design-system.md").write_text("# Design System\nUse --bg-card.\n", encoding="utf-8")
            block = design_system.context_block(root, "planner", job={"title": "Update Settings UI"})
            self.assertIn("Concise copy:", block)
            self.assertIn("fewest words", block)
            self.assertIn("progressive disclosure", block)

    def test_setup_detects_quality_tools_and_only_blocks_new_violations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src").mkdir(parents=True)
            (root / "src" / "app.py").write_text("print('hi')\n", encoding="utf-8")
            (root / "src" / "legacy.py").write_text("x=1\n", encoding="utf-8")
            (root / "ruff.toml").write_text("line-length = 100\n", encoding="utf-8")
            (root / "tsconfig.json").write_text("{}\n", encoding="utf-8")
            (root / "package.json").write_text('{"scripts": {"lint": "eslint ."}}', encoding="utf-8")

            found = test_setup.suggest(root, {})
            ids = {c["id"]: c for c in found["commands"]}
            self.assertIn("ruff-check", ids)
            self.assertEqual(ids["ruff-check"]["tier"], "per-job")
            self.assertTrue(ids["ruff-check"]["new_violations_only"])
            self.assertIn("npm-lint", ids)
            self.assertIn("typecheck", ids)

            changes, problems = test_setup.apply(root, {}, ["ruff-check"])
            self.assertEqual(problems, [])
            self.assertEqual(changes["test_commands"][0]["tier"], "per-job")
            self.assertTrue(changes["test_commands"][0]["new_violations_only"])

            cmd = test_commands.ExtraTestCommand(
                name="ruff-check", command="ruff check .", tier="per-job", new_violations_only=True
            )
            # Pre-existing violation in untouched src/legacy.py -> does NOT block when changing src/app.py
            passed = test_commands.run_one(
                cmd, root,
                requirements=lambda reqs, r: [],
                run=lambda c, p, t: (1, "src/legacy.py:1:1: E501 line too long\n", False),
                changed_files={"src/app.py"},
            )
            self.assertEqual(passed["status"], "passed")
            self.assertIn("existing debt in untouched files ignored", passed["output"])

            # Newly introduced violation in touched src/app.py -> DOES block
            failed = test_commands.run_one(
                cmd, root,
                requirements=lambda reqs, r: [],
                run=lambda c, p, t: (1, "src/app.py:1:1: F401 unused import\n", False),
                changed_files={"src/app.py"},
            )
            self.assertEqual(failed["status"], "failed")


if __name__ == "__main__":
    unittest.main()
