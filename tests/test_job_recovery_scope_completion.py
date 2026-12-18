"""Regression tests for P0.1–P0.10: job recovery, scope preservation, and canonical completion."""
from __future__ import annotations

import json
import sys
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from orchestrator import (
    acceptance,
    architect_recovery,
    dependency_discovery,
    job_reconcile,
    living_spec,
    recovery_policy,
    scope_check,
    task_states,
    verification_status,
)


class JobRecoveryScopeCompletionTests(unittest.TestCase):
    def test_01_plan_revision_removes_mandatory_requirement_detected_as_scope_change(self):
        job = {
            "job_id": "j-scope-1",
            "raw_input": "Implement texture gate and convert 128 CamelotHills textures.",
            "spec": {
                "intent": "Implement texture gate and convert textures",
                "expected_outcome": "Gate implemented and textures converted",
                "functional_requirements": [
                    {"id": "FR-1", "text": "Implement texture verification gate", "provenance": "explicit"},
                    {"id": "FR-2", "text": "Convert and verify 128 CamelotHills textures", "provenance": "explicit"},
                ],
                "acceptance_criteria": [
                    {"id": "AC-1", "text": "Texture gate detects missing textures", "provenance": "explicit"},
                    {"id": "AC-2", "text": "All 128 textures converted and verified", "provenance": "explicit"},
                ],
            },
        }
        living_spec.ensure_intent_baseline(job, source="spec_generation")
        stop = living_spec.describe_replan_stop(
            ["FR-2 substitutes a simpler deliverable without approval"],
            job,
        )
        job["replan_stop"] = stop
        self.assertEqual(living_spec.replan_stop_action(job), "decision")
        policy = recovery_policy.build_recovery_policy(job)
        self.assertFalse(policy["complete"])
        self.assertEqual(policy["escalations"][0]["kind"], "scope_change")
        self.assertIsNone(policy["escalations"][0]["primary_action"])  # the header's button opens the decision, not this entry

    def test_02_verification_expected_fail_completes_gate_task_only_when_grounded(self):
        criteria = [{"id": "AC-1", "text": "Texture gate fails closed when textures are missing"}]
        grounded = verification_status.evaluate_verification_outcomes(
            {
                "status": "failed",
                "exit_code": 1,
                "expected_negative": True,
                "expected_outcome": "missing_assets",
                "test_contract": "tests/test_texture_gate.py::test_fails_closed_on_missing",
                "acceptance_criterion_id": "AC-1",
                "missing_assets": True,
            },
            criteria=criteria,
        )
        self.assertEqual(grounded["implementation_result"], "complete")
        self.assertEqual(grounded["execution_result"], "passed")
        self.assertEqual(grounded["subject_result"], "missing_assets")

        # Ungrounded failure is never automatically excused.
        ungrounded = verification_status.evaluate_verification_outcomes(
            {"status": "failed", "exit_code": 1, "expected_negative": True},
            criteria=criteria,
        )
        self.assertEqual(ungrounded["implementation_result"], "failed")
        self.assertFalse(ungrounded["grounded"])

    def test_03_product_fails_verification_keeps_original_requirement_unresolved(self):
        job = {
            "job_id": "j-prod-fail",
            "status": "review-needed",
            "intent_baseline": {
                "requirements": [{"id": "FR-1", "text": "Verify 128 converted textures"}],
                "acceptance_criteria": [{"id": "AC-1", "text": "All 128 textures pass verification"}],
            },
            "outcome_verification": [
                {"id": "FR-1", "status": "failed", "evidence": "Missing 128 converted textures"},
            ],
            "completed_task_indices": [0],
            "plan": {"tasks": [{"title": "Texture verification gate", "requirement_ids": ["FR-1"]}]},
        }
        state = acceptance.canonical_completion_state(job)
        self.assertFalse(state["complete"])
        self.assertEqual(state["requirements"]["failed"], 1)

    def test_04_previous_run_completed_work_but_failed_to_finalize_reconciles_without_reimplementation(self):
        job = {
            "job_id": "j-reconcile",
            "status": "executing",
            "completed_task_indices": [],
            "task_commits": {"0": "abc1234", "1": "def5678"},
            "plan": {
                "tasks": [
                    {"title": "Implement gate", "requirement_ids": ["FR-1"]},
                    {"title": "Add symlink test", "requirement_ids": ["FR-2"]},
                ]
            },
            "intent_baseline": {
                "requirements": [
                    {"id": "FR-1", "text": "Implement gate"},
                    {"id": "FR-2", "text": "Add symlink test"},
                ],
                "acceptance_criteria": [],
            },
            "outcome_verification": [
                {"id": "FR-1", "text": "Implement gate", "status": "met", "evidence": "Gate passed", "reviewed_commit": "head123"},
                {"id": "FR-2", "text": "Add symlink test", "status": "met", "evidence": "Test passed", "reviewed_commit": "head123"},
            ],
            "review_outcome": {"reviewed_commit": "head123", "needs_changes": False},
        }
        report = job_reconcile.reconcile(job, head="head123", commit_exists=lambda _s: True)
        self.assertTrue(report["can_finalize"])
        self.assertEqual(report["completed_tasks"], [0, 1])
        self.assertEqual(report["remaining_tasks"], [])
        self.assertEqual(job["completed_task_indices"], [0, 1])

    def _finished_elsewhere(self, root: Path) -> dict:
        """A job whose only task is committed, reviewed and met, but isn't in its list of finished tasks."""
        run = lambda *a: subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *a], check=True,  # noqa: E731
                                        capture_output=True, text=True).stdout.strip()
        run("init", "-q")
        (root / "a.py").write_text("a")
        run("add", "-A")
        run("commit", "-qm", "task")
        head = run("rev-parse", "HEAD")
        return {"job_id": "j", "completed_task_indices": [], "task_commits": {"0": head},
                "plan": {"tasks": [{"title": "A", "requirement_ids": ["FR-1"]}]},
                "outcome_verification": [{"id": "FR-1", "status": "met", "reviewed_commit": head}],
                "review_outcome": {"reviewed_commit": head, "needs_changes": False}}

    def test_work_is_reused_only_for_the_code_that_was_reviewed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            job = self._finished_elsewhere(root)
            done = lambda **change: job_reconcile.reconcile({**job, **change}, root=root)["completed_tasks"]  # noqa: E731
            self.assertEqual(done(), [0])
            self.assertEqual(done(review_outcome={}), [])                                                  # never reviewed
            self.assertEqual(done(outcome_verification=[{"id": "FR-1", "status": "met"}]), [])             # evidence for no known code
            self.assertEqual(done(task_commits={"0": "0" * 40}), [])                                       # its commit isn't here
            self.assertEqual(done(review_outcome={**job["review_outcome"], "criteria": "older"}), [])      # judged by other criteria
            (root / "a.py").write_text("b")
            subprocess.run(["git", "-C", tmp, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "more"], check=True)
            self.assertEqual(done(), [])                                                                   # the code moved on

    def test_a_task_added_for_a_requirement_already_met_is_still_done(self):
        with tempfile.TemporaryDirectory() as tmp:
            job = self._finished_elsewhere(Path(tmp))
            job["plan"]["tasks"].append({"title": "Change it again", "requirement_ids": ["FR-1"]})
            self.assertEqual(job_reconcile.reconcile(job, root=Path(tmp))["remaining_tasks"], [1])

    def test_05_dependency_exists_on_another_eligible_computer_discovered_and_cached(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            job = {"job_id": "j-disc-1", "account_id": "acct-1"}
            machines = [
                {"id": "m-restricted", "name": "Other Acct", "account_id": "acct-2", "online": True, "assets": ["textures/pack.pak"]},
                {"id": "m-studio", "name": "Studio Mac", "account_id": "acct-1", "online": True, "enabled": True, "allow_transfer": True, "assets": ["textures/pack.pak"]},
            ]
            res1 = dependency_discovery.investigate_missing_dependency(
                ["textures/pack.pak"], root=root, job=job, fleet_machines=machines
            )
            self.assertEqual(res1["status"], "found_remote")
            self.assertEqual(len(res1["remote_candidates"]), 1)
            self.assertEqual(res1["remote_candidates"][0]["machine_id"], "m-studio")
            self.assertFalse(res1["cached"])

            # Repeated call with unchanged environment uses cache.
            res2 = dependency_discovery.investigate_missing_dependency(
                ["textures/pack.pak"], root=root, job=job, fleet_machines=machines
            )
            self.assertTrue(res2["cached"])

    def test_06_dependency_unavailable_everywhere_displays_actionable_blocker(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            job = {
                "job_id": "j-unavail",
                "status": "human-needed",
                "blocker": {
                    "kind": "missing_source",
                    "title": "Missing texture files",
                    "detail": "128 converted textures are missing. Original client assets are required.",
                    "requirement_ids": ["FR-2"],
                },
            }
            disc = dependency_discovery.investigate_missing_dependency(
                ["assets/textures/128.pak"], root=root, job=job, fleet_machines=[]
            )
            self.assertEqual(disc["status"], "unavailable")
            policy = recovery_policy.build_recovery_policy(job)
            self.assertEqual(policy["status"], "blocked")
            self.assertIsNone(policy["escalations"][0]["primary_action"])  # files only the person has: said in words, no button that can't help
            self.assertEqual(policy["escalations"][0]["kind"], "missing_source")
            self.assertIn("Original client assets are required", policy["escalations"][0]["user_action"])

    def test_07_one_requirement_blocked_independent_work_continues(self):
        job = {
            "job_id": "j-indep",
            "branch_mode": "per_task",
            "completed_task_indices": [],
            "plan": {
                "tasks": [
                    {"title": "Verify 128 textures", "requirement_ids": ["FR-1"], "likely_files": ["assets/textures.json"]},
                    {"title": "Texture verification gate", "requirement_ids": ["FR-2"], "likely_files": ["src/texture_gate.py"]},
                    {"title": "Symlink regression test", "requirement_ids": ["FR-3"], "depends_on": [2], "likely_files": ["tests/test_symlink.py"]},
                ]
            },
        }
        prereqs = [{"id": "p-1", "summary": "Missing 128 textures", "requirement_ids": ["FR-1"]}]
        part = task_states.partition_ready_and_blocked(job, prereqs)
        self.assertEqual(part["blocked"], [0])
        self.assertEqual(part["ready"], [1, 2])

    def test_08_yolo_with_missing_external_dependency_preserves_scope(self):
        job = {
            "job_id": "j-yolo-ext",
            "yolo": True,
            "verification": {
                "status": "concerns",
                "findings": [
                    {"id": "f-ext", "kind": "external_prerequisite", "summary": "Original client assets for FR-2 are missing", "requirement_ids": ["FR-2"]},
                ],
            },
        }
        outcome = architect_recovery.recover(
            job["verification"], 1, budget={}, verify=lambda r, p: p, revise=lambda f, s: "unchanged",
            material_keys=lambda v: [], progress=lambda b, p, n, **k: {"progressed": False},
            can_attempt=lambda b, **k: (True, ""), start_attempt=lambda b, **k: None,
        )
        self.assertEqual(outcome["stopped"], architect_recovery.STOPPED_EXTERNAL)
        policy = recovery_policy.build_recovery_policy(job)
        self.assertFalse(policy["complete"])

    def test_09_unrelated_dirty_files_preserved_and_excluded_from_job_changes(self):
        pre_state = {"modified": ["docs/design-system.md"], "untracked": ["notes.tmp"]}
        post_state = {"modified": ["docs/design-system.md", "orchestrator/texture_gate.py"], "untracked": ["notes.tmp", "tests/test_texture_gate.py"]}
        attr = scope_check.attribute_workspace_changes(pre_state, post_state)
        self.assertEqual(attr["job_modified"], ["orchestrator/texture_gate.py"])
        self.assertEqual(attr["job_untracked"], ["tests/test_texture_gate.py"])
        self.assertEqual(attr["unrelated_dirty"], ["docs/design-system.md", "notes.tmp"])

    def test_10_multiple_successive_plan_revisions_deduplicate_constraints_and_findings(self):
        job = {
            "job_id": "j-dedup",
            "spec": {"constraints": ["Preserve existing API", "preserve existing api"]},
            "plan": {
                "constraints": ["Preserve existing API"],
                "assumptions": ["Client assets live in /assets", "Client assets live in  /assets "],
            },
            "verification": {
                "findings": [
                    {"id": "F-1", "summary": "Old concern", "resolved": False},
                    {"id": "F-1", "summary": "Old concern", "resolved": True, "disposition": "Fixed in commit abc"},
                ]
            },
        }
        ctx = living_spec.deduplicate_planning_context(job)
        self.assertEqual(len(ctx["constraints"]), 1)
        self.assertEqual(len(ctx["assumptions"]), 1)
        self.assertEqual(len(ctx["open_findings"]), 0)
        self.assertEqual(len(ctx["resolved_findings"]), 1)

    def test_11_historical_architect_concern_resolved_no_longer_blocks_completion(self):
        job = {
            "job_id": "j-resolved",
            "status": "review-needed",
            "verification": {
                "status": "approved",
                "findings": [
                    {"id": "F-1", "kind": "technical_deficiency", "summary": "Missing null check", "resolved": True},
                ],
            },
            "intent_baseline": {
                "requirements": [{"id": "FR-1", "text": "Handle null input"}],
                "acceptance_criteria": [],
            },
            "outcome_verification": [{"id": "FR-1", "text": "Handle null input", "status": "met", "evidence": "Verified", "reviewed_commit": "c1"}],
            "review_outcome": {"reviewed_commit": "c1", "needs_changes": False},
        }
        groups = architect_recovery.classify_findings(job["verification"])
        self.assertEqual(groups[architect_recovery.CORRECTABLE], [])
        state = acceptance.canonical_completion_state(job, head="c1")
        self.assertTrue(state["complete"])
        self.assertEqual(state["resolved_findings_count"], 1)
        self.assertEqual(state["active_findings_count"], 0)

    def test_12_job_and_run_screens_share_canonical_recovery_policy(self):
        from orchestrator.web import server
        src = Path(server.__file__).read_text(encoding="utf-8")
        self.assertIn('"recovery_policy": _recovery_policy_for(root, job)', src)
        # Both job detail and _job_runs_view call _recovery_policy_for.
        self.assertGreaterEqual(src.count("_recovery_policy_for(root, job)"), 2)

    def test_13_camelot_hills_supporting_work_complete_parent_remains_blocked(self):
        job = {
            "job_id": "camelot-27",
            "title": "CamelotHills textures and NPCs",
            "status": "human-needed",
            "completed_task_indices": [0, 1, 2],
            "plan": {
                "tasks": [
                    {"title": "Texture verification gate", "requirement_ids": ["FR-1"], "expected_negative": True, "expected_outcome": "missing_assets"},
                    {"title": "Symlink regression test", "requirement_ids": ["FR-2"]},
                    {"title": "Acceptance documentation", "requirement_ids": ["FR-3"]},
                    {"title": "Verify 128 converted textures", "requirement_ids": ["FR-4"]},
                    {"title": "Verify NPC spawn behavior", "requirement_ids": ["FR-5"]},
                ]
            },
            "intent_baseline": {
                "requirements": [
                    {"id": "FR-1", "text": "Texture verification gate"},
                    {"id": "FR-2", "text": "Symlink regression test"},
                    {"id": "FR-3", "text": "Acceptance documentation"},
                    {"id": "FR-4", "text": "Verify 128 converted textures"},
                    {"id": "FR-5", "text": "Verify NPC spawn behavior"},
                ],
                "acceptance_criteria": [],
            },
            "outcome_verification": [
                {"id": "FR-1", "status": "met", "evidence": "Gate fails closed on missing textures"},
                {"id": "FR-2", "status": "met", "evidence": "Symlink regression test passes"},
                {"id": "FR-3", "status": "met", "evidence": "Acceptance docs updated"},
                {"id": "FR-4", "status": "blocked", "evidence": "128 converted textures are missing"},
                {"id": "FR-5", "status": "blocked", "evidence": "Spawn data and runtime evidence required"},
            ],
            "verification": {
                "findings": [
                    {"id": "P-TEX", "kind": "external_prerequisite", "summary": "128 converted textures are missing. Original client assets are required.", "requirement_ids": ["FR-4"]},
                    {"id": "P-NPC", "kind": "external_prerequisite", "summary": "NPC verification incomplete: spawn data and runtime evidence are required.", "requirement_ids": ["FR-5"]},
                ]
            },
        }
        policy = recovery_policy.build_recovery_policy(job)
        self.assertFalse(policy["complete"])
        self.assertEqual(policy["status"], "blocked")
        self.assertEqual(policy["completed_work"], [
            "Texture verification gate",
            "Symlink regression test",
            "Acceptance documentation",
        ])
        self.assertTrue(policy["preserved"])
        self.assertEqual(len(policy["escalations"]), 2)
        self.assertEqual([(e["kind"], e["primary_action"]["action"], e["primary_action"]["params"]) for e in policy["escalations"]],
                         [("missing_source", "confirm_prerequisite", {"id": "P-TEX"}), ("provide_evidence", "confirm_prerequisite", {"id": "P-NPC"})])
        self.assertEqual(policy["blocked_tasks"], [3, 4])


if __name__ == "__main__":
    unittest.main()
