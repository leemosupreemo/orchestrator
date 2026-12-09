import json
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


class EvidenceBasedCompletionAndConvergenceTests(unittest.TestCase):
    def test_1_and_10_verified_with_optional_findings_completes_without_extra_correction(self):
        from orchestrator import acceptance, living_spec, oversight
        from orchestrator.scripts import job_actions, review_ready

        job = {
            "job_id": "j-ev-1",
            "status": "review-needed",
            "test_status": "passed",
            "raw_input": "Export CSV of synced records.",
            "spec": {
                "functional_requirements": [{"id": "FR-1", "text": "Export synced records to CSV", "provenance": "explicit"}],
            },
        }
        living_spec.ensure_intent_baseline(job)
        expected = acceptance.criteria(job, limit=None)
        review_md = """## Blockers
None

## Medium-risk concerns
- Consider adding pagination if exports exceed 100k rows later.

## Minor suggestions
- Rename helper `to_csv` to `serialize_csv` for style.

## Acceptance criteria
- FR-1: Export synced records to CSV — MET (verified by test_export_csv in tests/test_export.py:42)

## Verdict
Approve with changes
"""
        outcome = review_ready.parse_review_outcome(review_md, expected_criteria=expected)
        self.assertFalse(outcome["needs_changes"])
        self.assertFalse(outcome["missing_evidence"])
        self.assertEqual(len(outcome["non_blocking_findings"]), 1)
        self.assertEqual(len(outcome["optional_improvements"]), 1)
        job["review_outcome"] = {**outcome, "criteria": oversight.criteria_fingerprint(job), "reviewed_commit": "abc123"}
        job["outcome_verification"] = [{**r, "reviewed_commit": "abc123"} for r in outcome["outcome_verification"]]
        self.assertEqual(acceptance.missing_completion_evidence(job, head="abc123"), [])

        with tempfile.TemporaryDirectory() as tmp:
            jpath = Path(tmp) / "j-ev-1.json"
            jpath.write_text(json.dumps(job), encoding="utf-8")
            with patch.object(job_actions.quality_gate, "completion_blocked", return_value=False), \
                 patch.object(job_actions, "_current_git_head", return_value="abc123"), \
                 patch.object(job_actions, "drop_worktree"):
                rc = job_actions.complete(jpath)
            self.assertEqual(rc, 0)

    def test_2_and_12_passing_tests_cannot_complete_when_outcome_missing_across_all_paths(self):
        from orchestrator import acceptance, living_spec
        from orchestrator.scripts import job_actions

        job = {
            "job_id": "j-ev-2",
            "status": "review-needed",
            "test_status": "passed",
            "raw_input": "Add search and export.",
            "spec": {
                "functional_requirements": [
                    {"id": "FR-1", "text": "Filter jobs by query", "provenance": "explicit"},
                    {"id": "FR-2", "text": "Export filtered jobs to CSV", "provenance": "explicit"},
                ],
            },
            "outcome_verification": [
                {"id": "FR-1", "text": "Filter jobs by query", "status": "met", "evidence": "verified by test_filter.py:12", "evidence_kind": "observed"},
            ],
            "review_outcome": {"verdict": "approve", "needs_changes": False},
        }
        living_spec.ensure_intent_baseline(job)
        gaps = acceptance.missing_completion_evidence(job)
        self.assertTrue(any("FR-2" in g for g in gaps), gaps)

        with tempfile.TemporaryDirectory() as tmp:
            jpath = Path(tmp) / "j-ev-2.json"
            jpath.write_text(json.dumps(job), encoding="utf-8")
            with patch.object(job_actions.quality_gate, "completion_blocked", return_value=False):
                self.assertEqual(job_actions.complete(jpath), 1)
                self.assertEqual(job_actions.merge(jpath), 1)

    def test_3_unsupported_met_assertion_without_evidence_remains_unverified(self):
        from orchestrator.scripts import review_ready

        expected = [{"id": "FR-1", "text": "Persist queue order"}]
        review_md = """## Blockers
None

## Acceptance criteria
- FR-1: Persist queue order — MET (looks good)

## Verdict
Approve
"""
        outcome = review_ready.parse_review_outcome(review_md, expected_criteria=expected)
        self.assertTrue(outcome["missing_evidence"])
        self.assertEqual(outcome["outcome_verification"][0]["status"], "unverified")
        self.assertEqual(outcome["outcome_verification"][0]["evidence_kind"], "unsupported")

        # Fabricated file references or unverified test names must NOT establish observed evidence
        fabricated_md = """## Blockers
None

## Acceptance criteria
- FR-1: Persist queue order — MET (verified by test_fake_queue in nonexistent_queue.py:99)

## Verdict
Approve
"""
        fab_outcome = review_ready.parse_review_outcome(
            fabricated_md,
            expected_criteria=expected,
            observed_artifacts={"orchestrator/scripts/worker_run.py"},
            verified_tests={"test_real_queue"},
            test_passed=True,
        )
        self.assertTrue(fab_outcome["missing_evidence"])
        self.assertEqual(fab_outcome["outcome_verification"][0]["status"], "unverified")
        self.assertEqual(fab_outcome["outcome_verification"][0]["evidence_kind"], "unsupported")

    def test_4_stale_code_or_requirement_changes_invalidate_evidence(self):
        from orchestrator import acceptance, living_spec, oversight

        job = {
            "job_id": "j-ev-4",
            "status": "review-needed",
            "raw_input": "Encrypt tokens.",
            "spec": {
                "functional_requirements": [{"id": "FR-1", "text": "Encrypt tokens", "provenance": "explicit"}],
            },
        }
        living_spec.ensure_intent_baseline(job)
        fp = oversight.criteria_fingerprint(job)
        job["review_outcome"] = {"verdict": "approve", "criteria": fp, "reviewed_commit": "commit-old"}
        job["outcome_verification"] = [{
            "id": "FR-1", "text": "Encrypt tokens", "status": "met",
            "evidence": "verified by test_enc.py:10", "evidence_kind": "observed", "reviewed_commit": "commit-old",
        }]
        self.assertEqual(acceptance.missing_completion_evidence(job, head="commit-old"), [])
        # New commit invalidates evidence
        stale_code_gaps = acceptance.missing_completion_evidence(job, head="commit-new")
        self.assertTrue(any("changed after it was reviewed" in g or "stale" in g for g in stale_code_gaps), stale_code_gaps)

        # Production callers (complete + merge) reject stale evidence using _current_git_head
        from orchestrator.scripts import job_actions
        with tempfile.TemporaryDirectory() as tmp:
            jpath = Path(tmp) / "j-ev-4.json"
            jpath.write_text(json.dumps(job), encoding="utf-8")
            with patch.object(job_actions.quality_gate, "completion_blocked", return_value=False), \
                 patch.object(job_actions, "_current_git_head", return_value="commit-new"):
                self.assertEqual(job_actions.complete(jpath), 1)
                self.assertEqual(job_actions.merge(jpath), 1)

        # Requirement amendment invalidates previous criteria fingerprint
        living_spec.record_user_intent_amendment(
            job, kind="scope_change", summary="Add FR-2",
            added_requirements=[{"id": "FR-2", "text": "Rotate keys weekly", "provenance": "explicit"}],
        )
        stale_req_gaps = acceptance.missing_completion_evidence(job, head="commit-old")
        self.assertTrue(any("changed after it was reviewed" in g or "stale" in g for g in stale_req_gaps), stale_req_gaps)

    def test_5_incomplete_verification_retries_verification_without_consuming_implementation_budget(self):
        import common

        job = {"job_id": "j-ev-5", "review_retry_attempts": 0, "review_fix_attempts": 0}
        can_v, _ = common.can_attempt_correction(job, kind="verification")
        self.assertTrue(can_v)
        common.start_correction_attempt(job, kind="verification", unmet_ids=["FR-1"], verified_ids=[])
        common.record_correction_iteration(job, kind="verification", unmet_ids=["FR-1"], verified_ids=[])
        self.assertEqual(job["correction_budget"]["verification_retries"], 1)
        self.assertEqual(job["correction_budget"]["correction_attempts"], 0)
        can_v2, _ = common.can_attempt_correction(job, kind="verification")
        self.assertFalse(can_v2)
        can_impl, _ = common.can_attempt_correction(job, kind="implementation")
        self.assertTrue(can_impl)

    def test_6_and_7_measurable_progress_permits_retry_while_stagnation_stops(self):
        import common

        # First correction that accomplishes nothing cannot authorize an identical second attempt.
        job_stall = {"job_id": "j-ev-7"}
        self.assertTrue(common.can_attempt_correction(job_stall, kind="implementation")[0])
        common.start_correction_attempt(job_stall, kind="implementation", unmet_ids=["FR-1"], blocking_ids=["b1"])
        # Post-correction result shows zero reduction in unmet/blocking sets (only reworded b1)
        res_stall = common.record_correction_iteration(
            job_stall, kind="implementation", unmet_ids=["FR-1"], blocking_ids=["b1-reworded"],
        )
        self.assertFalse(res_stall["progressed"])
        can_more, why_no = common.can_attempt_correction(job_stall, kind="implementation")
        self.assertFalse(can_more, why_no)
        # Strategy pivot is permitted once after stall within shared ceiling
        can_pivot, pivot_why = common.can_attempt_correction(job_stall, kind="strategy_pivot")
        self.assertTrue(can_pivot, pivot_why)

        # Measurable post-correction progress permits another necessary implementation attempt.
        job_prog = {"job_id": "j-ev-6"}
        common.start_correction_attempt(job_prog, kind="implementation", unmet_ids=["FR-1", "FR-2"], verified_ids=[])
        res_prog = common.record_correction_iteration(
            job_prog, kind="implementation", unmet_ids=["FR-2"], verified_ids=["FR-1"],
        )
        self.assertTrue(res_prog["progressed"])
        can_next, reason = common.can_attempt_correction(job_prog, kind="implementation")
        self.assertTrue(can_next, reason)
        self.assertEqual(reason, "measurable_progress")

        # Switching between debugging, replanning, and implementation cannot bypass shared ceiling (3).
        from orchestrator.scripts import job_actions
        job_shared = {
            "job_id": "j-shared",
            "architectural_findings": ["Wrong layer"],
            "correction_budget": {"verification_retries": 0, "correction_attempts": 3, "total_attempts": 3, "history": []},
        }
        with tempfile.TemporaryDirectory() as tmp:
            spath = Path(tmp) / "j-shared.json"
            spath.write_text(json.dumps(job_shared), encoding="utf-8")
            self.assertEqual(job_actions.replan_from_review(spath), 1)
        self.assertFalse(common.can_attempt_correction(job_shared, kind="debug")[0])

    def test_8_and_9_budget_persists_across_sync_and_resource_interruption_does_not_consume_it(self):
        import common
        from orchestrator import job_sync
        from orchestrator.scripts import worker_run

        self.assertIn("correction_budget", job_sync.EXTRA_JOB_FIELDS)
        job = {"job_id": "j-ev-8", "title": "Quota job", "status": "executing"}
        # Real resource interruption via worker_run.pause_on_blocker preserves existing budget
        with tempfile.TemporaryDirectory() as tmp:
            jpath = Path(tmp) / "j-ev-8.json"
            jpath.write_text(json.dumps(job), encoding="utf-8")
            with patch.object(worker_run, "update_issue_status"), \
                 patch.object(worker_run, "send_notifications"):
                worker_run.pause_on_blocker(
                    jpath, job, {"kind": "usage_limit", "scope": "machine", "key": "usage", "title": "Usage limit", "detail": "Quota"},
                    issue_number=None,
                )
            saved = json.loads(jpath.read_text(encoding="utf-8"))
        self.assertEqual(saved["correction_budget"]["correction_attempts"], 0)
        self.assertEqual(saved["correction_budget"]["total_attempts"], 0)
        self.assertTrue(saved["correction_budget"]["history"][-1]["resource_interrupted"])
        self.assertTrue(common.can_attempt_correction(saved, kind="implementation")[0])

    def test_11_child_parts_pass_individually_but_integrated_parent_fails_blocks_completion(self):
        from orchestrator import acceptance, living_spec
        from orchestrator.scripts import job_actions

        parent = {
            "job_id": "p-ev-11",
            "status": "review-needed",
            "raw_input": "Build auth and billing.",
            "spec": {
                "functional_requirements": [
                    {"id": "FR-1", "text": "Auth", "provenance": "explicit"},
                    {"id": "FR-2", "text": "Billing", "provenance": "explicit"},
                ],
            },
            "subtask_job_ids": ["p-1", "p-2"],
            "outcome_verification": {"result": "failed", "summary": "Integration test failed"},
        }
        living_spec.ensure_intent_baseline(parent)
        parts = {
            "p-1": {"job_id": "p-1", "status": "completed", "story": {"covers": ["FR-1"]},
                    "review_outcome": {"verdict": "approve", "criteria_evidence": {"met": ["FR-1 met in test_auth.py:5"]}}},
            "p-2": {"job_id": "p-2", "status": "completed", "story": {"covers": ["FR-2"]},
                    "review_outcome": {"verdict": "approve", "criteria_evidence": {"met": ["FR-2 met in test_bill.py:9"]}}},
        }
        gaps = acceptance.missing_completion_evidence(parent, find=lambda pid: parts.get(pid))
        self.assertTrue(any("Integrated parent verification" in g for g in gaps), gaps)

        with tempfile.TemporaryDirectory() as tmp:
            jpath = Path(tmp) / "p-ev-11.json"
            jpath.write_text(json.dumps(parent), encoding="utf-8")
            with patch.object(job_actions.quality_gate, "completion_blocked", return_value=False):
                self.assertEqual(job_actions.complete(jpath), 1)

    def test_13_corrective_revisions_cannot_silently_waive_mandatory_requirements(self):
        from orchestrator import living_spec

        job = {
            "job_id": "j-ev-13",
            "raw_input": "Support OAuth and SAML.",
            "spec": {
                "functional_requirements": [
                    {"id": "FR-1", "text": "Support OAuth", "provenance": "explicit"},
                    {"id": "FR-2", "text": "Support SAML", "provenance": "explicit"},
                ],
            },
        }
        living_spec.ensure_intent_baseline(job)
        drifted_spec = {"functional_requirements": [{"id": "FR-1", "text": "Support OAuth", "provenance": "explicit"}]}
        living_spec.apply_user_scope_amendment(job, drifted_spec, summary="Fix failing tests during automated correction")
        violations = living_spec.validate_replan_invariants(job["spec"], {"summary": "OAuth", "tasks": [{"title": "OAuth"}]}, drifted_spec, job=job)
        self.assertTrue(any("FR-2" in v for v in violations), violations)

    def test_14_worker_authorized_correction_enters_debugging_without_double_charge_or_reject(self):
        import common

        # Even on attempt #3 (total_attempts reaches 3 when started), debugging joins the same active_attempt.
        job = {
            "job_id": "j-ev-14",
            "correction_budget": {"verification_retries": 0, "correction_attempts": 2, "total_attempts": 2, "history": [
                {"kind": "implementation", "is_baseline": False, "unmet_ids": ["FR-1", "FR-2", "FR-3"], "blocking_ids": [], "failing_tests": [], "verified_ids": [], "progressed": True},
            ]},
        }
        self.assertTrue(common.can_attempt_correction(job, kind="implementation")[0])
        common.start_correction_attempt(job, kind="implementation", unmet_ids=["FR-2", "FR-3"], verified_ids=["FR-1"])
        self.assertEqual(job["correction_budget"]["total_attempts"], 3)
        self.assertIsNotNone(job["correction_budget"]["active_attempt"])

        # Debugging stage participates in the same authorized attempt without being rejected at total_attempts==3 or charged twice.
        self.assertTrue(common.can_attempt_correction(job, kind="debug")[0])
        common.start_correction_attempt(job, kind="debug", failing_tests=["test_x"])
        self.assertEqual(job["correction_budget"]["total_attempts"], 3)
        self.assertIn("debug", job["correction_budget"]["active_attempt"]["stages"])

        # Resource interruption during active_attempt preserves active_attempt & budget on resume.
        common.record_correction_iteration(job, kind="implementation", resource_interrupted=True)
        self.assertIsNotNone(job["correction_budget"]["active_attempt"])
        self.assertEqual(job["correction_budget"]["active_attempt"]["resumed_count"], 1)
        self.assertEqual(job["correction_budget"]["total_attempts"], 3)

        # Post-correction evaluation clears active_attempt and records convergence.
        res = common.record_correction_iteration(job, kind="implementation", unmet_ids=[], verified_ids=["FR-1", "FR-2", "FR-3"])
        self.assertTrue(res["progressed"])
        self.assertIsNone(job["correction_budget"]["active_attempt"])

    def test_15_requirement_wording_change_and_empty_observed_evidence_and_keep_original_answer(self):
        from orchestrator import acceptance, living_spec
        from orchestrator.scripts import job_actions, review_ready

        # 1. Empty observed_artifacts + empty verified_tests cannot validate fabricated test/file claims.
        expected = [{"id": "FR-1", "text": "Sync offline data"}]
        fab_md = """## Blockers
None

## Acceptance criteria
- FR-1: Sync offline data — MET (verified by test_sync_offline in sync.py:44)

## Verdict
Approve
"""
        fab_out = review_ready.parse_review_outcome(
            fab_md, expected_criteria=expected, observed_artifacts=set(), verified_tests=set(), test_passed=True,
        )
        self.assertTrue(fab_out["missing_evidence"])
        self.assertEqual(fab_out["outcome_verification"][0]["status"], "unverified")

        # 2. Changing requirement wording invalidates prior observed evidence even on the exact same Git commit/tree.
        job = {
            "job_id": "j-ev-15",
            "status": "review-needed",
            "raw_input": "Sync offline data and encrypt it.",
            "spec": {"functional_requirements": [{"id": "FR-1", "text": "Sync offline data and encrypt it", "provenance": "explicit"}]},
            "review_outcome": {"verdict": "approve", "reviewed_commit": "same-commit", "reviewed_tree": "same-tree"},
            "outcome_verification": [{
                "id": "FR-1", "text": "Sync offline data", "status": "met",
                "evidence": "verified by test_sync.py:10", "evidence_kind": "observed",
                "reviewed_commit": "same-commit", "reviewed_tree": "same-tree",
            }],
        }
        living_spec.ensure_intent_baseline(job)
        reusable, pending = review_ready.select_pending_criteria(
            job, acceptance.criteria(job, limit=None), "same-commit", "same-tree",
        )
        self.assertEqual(reusable, {})
        self.assertEqual([c["id"] for c in pending], ["FR-1"])
        gaps = acceptance.missing_completion_evidence(job, head="same-commit")
        self.assertTrue(any("wording changed" in g for g in gaps), gaps)

        # 3. Answering "keep the original requirements" cannot authorize their removal.
        with tempfile.TemporaryDirectory() as tmp:
            jpath = Path(tmp) / "j-keep.json"
            jpath.write_text(json.dumps({
                "job_id": "j-keep",
                "status": "human-needed",
                "human_clarification_question": "Confirm whether to change FR-2 or keep the original acceptance criteria.",
                "plan": {"replan_violations": ["Approved requirement FR-2 was dropped during replanning."]},
            }), encoding="utf-8")
            with patch.object(job_actions, "run_script", return_value=0), \
                 patch.object(job_actions, "_maybe_auto_schedule_yolo", return_value=0):
                rc = job_actions.answer(jpath, "Please keep the original requirements and do not drop FR-2.")
            self.assertEqual(rc, 0)
            saved = json.loads(jpath.read_text(encoding="utf-8"))
            self.assertFalse(saved.get("user_scope_amendment_pending"))
            self.assertFalse(saved.get("confirmed_scope_ids"))


if __name__ == "__main__":
    unittest.main()
