import json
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


class ContextGroundedDecisionMakingTests(unittest.TestCase):
    def test_1_existing_implementation_discovered_before_proposing_new_one(self):
        from orchestrator import living_spec, reuse_brief

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=root, check=True, capture_output=True)
            (root / "orchestrator").mkdir()
            (root / "orchestrator" / "recovery_helper.py").write_text(
                "def recover_interrupted_job(job_id: str) -> bool:\n    return True\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=root, check=True, capture_output=True)
            plan = {
                "summary": "Create new recovery helper for interrupted jobs",
                "new_files": ["orchestrator/new_recovery.py"],
                "likely_files": ["orchestrator/new_recovery.py"],
                "tasks": [{"title": "Create orchestrator/new_recovery.py", "creates": ["orchestrator/new_recovery.py"], "description": "Add helper to recover interrupted job state"}],
            }
            spec = {"raw_input": "Add helper to recover interrupted job state"}
            # Planner receives reuse candidates via boundaries.planning_block before material implementation decisions.
            from orchestrator import boundaries
            planner_block = boundaries.planning_block(root, "recover interrupted job")
            self.assertIn("recover_interrupted_job", planner_block)

            gaps = living_spec.evaluate_context_grounding(plan, spec, root)
            self.assertTrue(any("recover_interrupted_job" in g for g in gaps), gaps)

            # Unrelated similar name must NOT block an otherwise valid plan editing an existing file.
            valid_plan = {
                "summary": "Update orchestrator/recovery_helper.py",
                "likely_files": ["orchestrator/recovery_helper.py"],
                "tasks": [{"title": "Extend recover_interrupted_job", "files": ["orchestrator/recovery_helper.py"]}],
            }
            self.assertEqual(living_spec.evaluate_context_grounding(valid_plan, spec, root), [])

            # Declaring one legitimate new file must NOT excuse another invalid/missing file reference.
            mixed_plan = {
                "summary": "Create new file orchestrator/new_ok.py and edit missing file",
                "new_files": ["orchestrator/new_ok.py"],
                "likely_files": ["orchestrator/new_ok.py", "orchestrator/missing_bad.py"],
                "tasks": [{"title": "Create new_ok.py", "creates": ["orchestrator/new_ok.py"], "files": ["orchestrator/new_ok.py", "orchestrator/missing_bad.py"]}],
            }
            mixed_gaps = living_spec.evaluate_context_grounding(mixed_plan, spec, root)
            self.assertTrue(any("missing_bad.py" in g for g in mixed_gaps), mixed_gaps)
            self.assertFalse(any("new_ok.py" in g for g in mixed_gaps), mixed_gaps)

    def test_2_and_3_file_or_function_name_and_stale_replacement_require_inspection(self):
        from orchestrator import living_spec

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src").mkdir()
            (root / "src" / "job_recovery.py").write_text("def resume_job():\n    pass\n", encoding="utf-8")

            # Even if model JSON sets inspected=True or mentions candidate name, without tool_evidence it is NOT observed_fact.
            spec = {
                "evidence": [
                    {"path": "src/old_recovery.py", "kind": "code", "note": "Handles recovery"},
                    {"path": "src/job_recovery.py", "kind": "code", "note": "Mentioned", "inspected": True},
                ],
            }
            verified = living_spec.verify_evidence_paths(spec, root)
            self.assertEqual(len(verified["stale_references"]), 1)
            self.assertFalse(verified["stale_references"][0]["inspected"])
            self.assertEqual(verified["evidence"][0]["status"], "discovered_candidate")
            self.assertFalse(verified["evidence"][0]["inspected"])
            self.assertEqual(verified["assumptions"][-1]["status"], "unverified_candidate")

            # Plan mentioning replacement resume_job without tool_evidence is STILL flagged as ungrounded.
            plan = {"summary": "Replace src/old_recovery.py with resume_job", "tasks": [{"title": "Call resume_job in src/old_recovery.py", "files": ["src/old_recovery.py"]}]}
            gaps = living_spec.evaluate_context_grounding(plan, verified, root)
            self.assertTrue(any("stale path" in g for g in gaps), gaps)

            # Once tool_evidence actually records inspecting src/job_recovery.py, it becomes observed_fact.
            verified_obs = living_spec.verify_evidence_paths(
                spec, root, tool_evidence=[{"files": ["src/job_recovery.py"], "text": "Read src/job_recovery.py"}],
            )
            obs_entry = next(e for e in verified_obs["evidence"] if e.get("path") == "src/job_recovery.py")
            self.assertEqual(obs_entry["status"], "observed_fact")
            self.assertTrue(obs_entry["inspected"])

    def test_4_ui_change_retains_surrounding_design_context(self):
        from orchestrator import design_system

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "docs").mkdir(parents=True)
            (root / "docs" / "design-system.md").write_text(
                "# Design\nUse `.btn.primary` and `--accent` tokens.\n",
                encoding="utf-8",
            )
            block = design_system.context_block(
                root, "builder",
                job={"type": "feature", "raw_input": "Update the job hero button layout"},
                changed_files=["orchestrator/web/static/app.js"],
            )
            self.assertIn(".btn.primary", block)

    def test_5_shared_module_change_checks_affected_callers(self):
        from orchestrator import living_spec

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "pkg").mkdir()
            (root / "pkg" / "shared.py").write_text("def shared_fn():\n    return 1\n", encoding="utf-8")
            (root / "pkg" / "caller_a.py").write_text("from pkg import shared\n", encoding="utf-8")
            (root / "pkg" / "caller_b.py").write_text("from pkg import shared\n", encoding="utf-8")

            # Even a small 1-task, 1-file edit to a shared module (>= 2 callers) flags caller inspection.
            plan = {
                "summary": "Update shared_fn return value",
                "likely_files": ["pkg/shared.py"],
                "tasks": [{"title": "T1", "files": ["pkg/shared.py"]}],
            }
            gaps = living_spec.evaluate_context_grounding(plan, {}, root)
            self.assertTrue(any("callers" in g for g in gaps), gaps)

    def test_6_and_7_repo_changes_invalidate_stale_observations_and_fallback_separates_facts(self):
        from orchestrator.scripts import llm

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=root, check=True, capture_output=True)
            (root / "src").mkdir()
            (root / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
            (root / "src" / "b.py").write_text("y = 2\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=root, check=True, capture_output=True)

            jobs_dir = root / ".orchestrator" / "jobs"
            jobs_dir.mkdir(parents=True)
            jpath = jobs_dir / "j-cg.json"
            jpath.write_text(json.dumps({"job_id": "j-cg", "plan": {"tasks": [{"title": "T1"}]}}), encoding="utf-8")

            with patch.object(llm, "JOBS_DIR", jobs_dir):
                llm._persist_handoff_checkpoint(
                    "j-cg", root,
                    findings=["Edited src/a.py", "Edited src/b.py"],
                    raw_output='{"confirmed_findings": ["Model thinks src/a.py is safe"]}',
                    reuse_candidates=["helper_b (src/b.py)"],
                    integration_points=["caller_b imports src/b.py"],
                )
                handoff_builder = llm.build_handoff([("m1", "timed out")], cwd=root, job_id="j-cg", edits_files=True, independent_review=False)
                self.assertIn("Observed tool evidence:", handoff_builder)
                self.assertIn("Prior model conclusions (unverified", handoff_builder)
                self.assertIn("Reuse candidates:", handoff_builder)
                self.assertIn("Affected integration points:", handoff_builder)

                # Independent reviewer does NOT receive unverified model conclusions.
                handoff_rev = llm.build_handoff([("m1", "timed out")], cwd=root, job_id="j-cg", edits_files=False, independent_review=True)
                self.assertIn("Observed tool evidence:", handoff_rev)
                self.assertNotIn("Model thinks src/a.py is safe", handoff_rev)

                # Modifying src/a.py invalidates observations referencing src/a.py while keeping src/b.py valid.
                (root / "src" / "a.py").write_text("x = 99\n", encoding="utf-8")
                handoff_after_dirty = llm.build_handoff([("m1", "timed out")], cwd=root, job_id="j-cg", edits_files=True)
                self.assertNotIn("Edited src/a.py", handoff_after_dirty)
                self.assertIn("Edited src/b.py", handoff_after_dirty)

    def test_8_and_9_and_10_small_localized_change_and_grounded_completion(self):
        from orchestrator import acceptance, living_spec, oversight

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "app.py").write_text("def run():\n    return 1\n", encoding="utf-8")

            # Small localized change (1 task, 1 existing file) does NOT trigger exhaustive caller sweeps.
            plan = {
                "summary": "Return 2 in app.py",
                "likely_files": ["app.py"],
                "tasks": [{"title": "Update return value", "files": ["app.py"]}],
            }
            self.assertEqual(living_spec.evaluate_context_grounding(plan, {}, root), [])

            # Sufficiently grounded and verified job completes with zero gaps.
            job = {
                "job_id": "j-cg-done",
                "status": "review-needed",
                "raw_input": "Return 2 in app.py",
                "spec": {"functional_requirements": [{"id": "FR-1", "text": "Return 2 in app.py", "provenance": "explicit"}]},
                "plan": plan,
            }
            living_spec.ensure_intent_baseline(job)
            job["review_outcome"] = {"verdict": "approve", "criteria": oversight.criteria_fingerprint(job), "reviewed_commit": "c1"}
            job["outcome_verification"] = [{
                "id": "FR-1", "text": "Return 2 in app.py", "status": "met",
                "evidence": "verified by test_app.py:5", "evidence_kind": "observed", "reviewed_commit": "c1",
            }]
            self.assertEqual(acceptance.missing_completion_evidence(job, head="c1"), [])


if __name__ == "__main__":
    unittest.main()
