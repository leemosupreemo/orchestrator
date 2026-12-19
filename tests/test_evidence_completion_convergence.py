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

    def test_16_verification_loopholes_closed(self):
        from orchestrator import acceptance, job_parts, living_spec, oversight
        from orchestrator.scripts import final_check, job_actions, review_ready

        # 1. Skipped integrated review cannot produce a passed parent outcome.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            p1 = {
                "job_id": "p1", "title": "Part 1", "status": "completed",
                "story": {"covers": ["FR-1"], "acceptance_criteria": ["Export CSV"]},
                "review_outcome": {"verdict": "approve", "met_criteria": ["Export CSV: Met"], "needs_changes": False},
            }
            parent = {
                "job_id": "mp", "title": "Parent", "status": "completed",
                "subtask_job_ids": ["p1"],
                "spec": {"functional_requirements": [{"id": "FR-1", "text": "Export CSV", "provenance": "explicit"}]},
            }
            jpath = root / "mp.json"
            jpath.write_text(json.dumps(parent), encoding="utf-8")
            with patch.object(final_check, "job_lineage", new=type("JL", (), {"finder": staticmethod(lambda _: lambda i: {"mp": parent, "p1": p1}.get(i))})), \
                 patch.object(final_check, "integrated_commit", return_value=("deadbeef", "")), \
                 patch.object(final_check, "reusable_evidence", return_value="mp"), \
                 patch.object(final_check, "integrated_quality", return_value={"held": False, "blocking": []}):
                rec = final_check.check(
                    jpath,
                    review=lambda j, c: {"skipped": "No starting commit was recorded."},
                    quality_check=lambda j, ps, c: {"held": False, "blocking": []},
                )
            self.assertEqual(rec["result"], "unverified")
            self.assertIn("fingerprint", rec)
            self.assertEqual(rec["fingerprint"], rec["requirements"])
            parent["outcome_verification"] = rec
            gaps = acceptance.missing_completion_evidence(parent, find=lambda i: {"mp": parent, "p1": p1}.get(i))
            self.assertTrue(any("not passed" in g for g in gaps), gaps)

            # Parent scope change invalidates both acceptance and job_parts checks via standardized fingerprint.
            parent_ok = {
                **parent,
                "outcome_verification": {
                    "result": "passed", "requirements": job_parts.fingerprint(parent), "fingerprint": job_parts.fingerprint(parent),
                    "review": {"verdict": "approve", "met_criteria": ["FR-1: Met"]},
                },
            }
            self.assertEqual(acceptance.missing_completion_evidence(parent_ok, find=lambda i: {"mp": parent_ok, "p1": p1}.get(i)), [])
            parent_ok["spec"]["functional_requirements"][0]["text"] = "Export JSON instead"
            self.assertTrue(acceptance.missing_completion_evidence(parent_ok, find=lambda i: {"mp": parent_ok, "p1": p1}.get(i)))
            self.assertEqual(job_parts.verification(parent_ok)["state"], "stale")

        # 2. Cited test names cannot verify outcomes when verified_tests is empty or tests failed.
        expected = [{"id": "FR-1", "text": "Persist queue order"}]
        review_md = """## Blockers
None

## Acceptance criteria
- FR-1: Persist queue order — MET (verified by test_queue_order in src/queue.py)

## Verdict
Approve
"""
        empty_tests_outcome = review_ready.parse_review_outcome(
            review_md, expected_criteria=expected,
            observed_artifacts={"src/queue.py"}, verified_tests=set(), test_passed=False,
        )
        self.assertTrue(empty_tests_outcome["missing_evidence"])
        self.assertEqual(empty_tests_outcome["outcome_verification"][0]["evidence_kind"], "unsupported")

        empty_set_no_status = review_ready.parse_review_outcome(
            review_md, expected_criteria=expected,
            observed_artifacts={"src/queue.py"}, verified_tests=set(), test_passed=None,
        )
        self.assertTrue(empty_set_no_status["missing_evidence"])

        # 3. Empty test runs rejected by missing_completion_evidence across auto + manual paths.
        empty_job = {
            "job_id": "j-empty-tests", "status": "review-needed", "raw_input": "Add feature.",
            "spec": {"functional_requirements": [{"id": "FR-1", "text": "Work", "provenance": "explicit"}]},
            "_test_execution": {"empty_tests": True},
            "review_outcome": {"verdict": "approve", "reviewed_commit": "c1", "criteria": ""},
            "outcome_verification": [{"id": "FR-1", "text": "Work", "status": "met", "evidence": "src/a.py", "evidence_kind": "observed", "reviewed_commit": "c1"}],
        }
        empty_job["review_outcome"]["criteria"] = oversight.criteria_fingerprint(empty_job)
        gaps_empty = acceptance.missing_completion_evidence(empty_job, head="c1")
        self.assertTrue(any("zero tests" in g for g in gaps_empty), gaps_empty)

        # 4. Unbound older review record without reviewed_commit cannot authorize a NEW completion when head is known.
        unbound = {
            "job_id": "j-unbound", "status": "review-needed", "raw_input": "Add feature.",
            "spec": {"functional_requirements": [{"id": "FR-1", "text": "Work", "provenance": "explicit"}]},
            "review_outcome": {"verdict": "approve"},
            "outcome_verification": [{"id": "FR-1", "text": "Work", "status": "met", "evidence": "verified by test_work.py:1", "evidence_kind": "observed"}],
        }
        living_spec.ensure_intent_baseline(unbound)
        unbound_gaps = acceptance.missing_completion_evidence(unbound, head="head123")
        self.assertTrue(any("not bound" in g for g in unbound_gaps), unbound_gaps)
        with tempfile.TemporaryDirectory() as tmp:
            jpath = Path(tmp) / "j-unbound.json"
            jpath.write_text(json.dumps(unbound), encoding="utf-8")
            with patch.object(job_actions.quality_gate, "completion_blocked", return_value=False), \
                 patch.object(job_actions, "_current_git_head", return_value="head123"):
                self.assertEqual(job_actions.complete(jpath), 1)

        # 5. Explicitly non-applicable review skip does not block completion.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            p1 = {
                "job_id": "p1", "title": "Part 1", "status": "completed",
                "story": {"covers": ["FR-1"], "acceptance_criteria": ["Export CSV"]},
                "review_outcome": {"verdict": "approve", "met_criteria": ["Export CSV: Met"], "needs_changes": False},
            }
            parent = {
                "job_id": "mp-na", "title": "Parent", "status": "completed", "subtask_job_ids": ["p1"],
                "spec": {"functional_requirements": [{"id": "FR-1", "text": "Export CSV", "provenance": "explicit"}]},
            }
            jpath = root / "mp-na.json"
            jpath.write_text(json.dumps(parent), encoding="utf-8")
            with patch.object(final_check, "job_lineage", new=type("JL", (), {"finder": staticmethod(lambda _: lambda i: {"mp-na": parent, "p1": p1}.get(i))})), \
                 patch.object(final_check, "integrated_commit", return_value=("deadbeef", "")), \
                 patch.object(final_check, "reusable_evidence", return_value="mp-na"):
                rec_na = final_check.check(
                    jpath,
                    review=lambda j, c: {"skipped": "No UI changes in scope", "not_applicable": True},
                    quality_check=lambda j, ps, c: {"held": False, "blocking": []},
                )
            self.assertEqual(rec_na["result"], "passed")

    def test_17_runtime_vs_static_evidence_unverified_parent_state_and_bounded_retry(self):
        from orchestrator import job_parts
        from orchestrator.scripts import final_check, review_ready

        # 1. Source-file references alone cannot establish runtime behavior when no tests passed.
        runtime_req = [{"id": "FR-1", "text": "Persist invoice total and return HTTP 201"}]
        src_only_review = "## Blockers\nNone\n\n## Acceptance criteria\n- FR-1: Persist invoice total and return HTTP 201 — MET (implemented in src/billing.py)\n\n## Verdict\nApprove\n"
        out_runtime = review_ready.parse_review_outcome(
            src_only_review, expected_criteria=runtime_req,
            observed_artifacts={"src/billing.py"}, verified_tests=set(), test_passed=None,
        )
        self.assertTrue(out_runtime["missing_evidence"])
        self.assertEqual(out_runtime["outcome_verification"][0]["evidence_kind"], "unsupported")

        # Static doc inspection DOES establish documentation requirements without test execution.
        doc_req = [{"id": "DOC-1", "text": "Document CLI flags in docs/cli.md"}]
        doc_review = "## Blockers\nNone\n\n## Acceptance criteria\n- DOC-1: Document CLI flags in docs/cli.md — MET (documented in docs/cli.md)\n\n## Verdict\nApprove\n"
        out_doc = review_ready.parse_review_outcome(
            doc_review, expected_criteria=doc_req,
            observed_artifacts={"docs/cli.md"}, verified_tests=set(), test_passed=None,
        )
        self.assertFalse(out_doc["missing_evidence"])
        self.assertEqual(out_doc["outcome_verification"][0]["evidence_kind"], "observed")

        # Arbitrary handoff_checkpoint tool_evidence must NOT be promoted into verified_tests in review_ready.py.
        rr_src = (ROOT_DIR / "orchestrator" / "scripts" / "review_ready.py").read_text(encoding="utf-8")
        self.assertNotIn("ver_tests.add(str(ev[\"text\"]))", rr_src)

        # 2. Unverified parent outcome is preserved (not converted to 'none') and does not retry indefinitely.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            p1 = {
                "job_id": "p1", "title": "Part 1", "status": "completed", "completed_at": 100.0,
                "story": {"covers": ["FR-1"], "acceptance_criteria": ["Persist invoice"]},
                "review_outcome": {"verdict": "approve", "met_criteria": ["Persist invoice: Met"], "needs_changes": False},
            }
            parent = {
                "job_id": "mp-unv", "title": "Parent", "status": "completed", "subtask_job_ids": ["p1"],
                "spec": {"functional_requirements": [{"id": "FR-1", "text": "Persist invoice", "provenance": "explicit"}]},
            }
            jpath = root / "mp-unv.json"
            jpath.write_text(json.dumps(parent), encoding="utf-8")
            find = lambda i: {"mp-unv": parent, "p1": p1}.get(i)
            with patch.object(final_check, "job_lineage", new=type("JL", (), {"finder": staticmethod(lambda _: find)})), \
                 patch.object(final_check, "integrated_commit", return_value=("deadbeef", "")), \
                 patch.object(final_check, "reusable_evidence", return_value="mp-unv"):
                # Unreadable / unavailable verifier produces result='unverified' (NOT 'failed' or 'passed')
                rec_unreadable = final_check.check(
                    jpath, now=lambda: 200.0,
                    review=lambda j, c: {"verdict": "unknown", "unreadable_review": True, "missing_evidence": False},
                    quality_check=lambda j, ps, c: {"held": False, "blocking": []},
                )
                self.assertEqual(rec_unreadable["result"], "unverified")

                # Missing outcome_base prerequisite produces unverified + missing_outcome_base=True
                rec_missing_base = final_check.check(
                    jpath, now=lambda: 200.0,
                    review=lambda j, c: {"skipped": "No starting commit", "missing_outcome_base": True},
                    quality_check=lambda j, ps, c: {"held": False, "blocking": []},
                )
            self.assertEqual(rec_missing_base["result"], "unverified")
            parent["outcome_verification"] = rec_missing_base
            self.assertEqual(job_parts.verification(parent, now=210.0, latest_part_at=100.0)["state"], "unverified")
            # Prerequisite unresolved -> needs_final_check MUST be False (prevents indefinite retry loop).
            self.assertFalse(job_parts.needs_final_check(parent, find, now=210.0))
            # Once outcome_base prerequisite is resolved, needs_final_check becomes True.
            parent["outcome_base"] = "base123"
            self.assertTrue(job_parts.needs_final_check(parent, find, now=210.0))

    def test_18_unrelated_passing_tests_and_real_missing_outcome_base_recovery(self):
        from orchestrator import job_parts
        from orchestrator.scripts import final_check, review_ready

        # 1. Passing unrelated authentication tests cannot authorize NPC spawning (neither via source file nor unrelated test citation).
        npc_req = [{"id": "FR-1", "text": "Ensure NPC spawning places guards in Camelot Hills"}]
        src_claim = "## Blockers\nNone\n\n## Acceptance criteria\n- FR-1: Ensure NPC spawning places guards in Camelot Hills — MET (verified in src/npc_spawner.py)\n\n## Verdict\nApprove\n"
        res_src = review_ready.parse_review_outcome(
            src_claim, expected_criteria=npc_req,
            observed_artifacts={"src/npc_spawner.py"}, verified_tests={"test_auth_login"}, test_passed=True,
        )
        self.assertTrue(res_src["missing_evidence"])
        self.assertEqual(res_src["outcome_verification"][0]["evidence_kind"], "unsupported")

        unrelated_test_claim = "## Blockers\nNone\n\n## Acceptance criteria\n- FR-1: Ensure NPC spawning places guards in Camelot Hills — MET (verified by test_auth_login in tests/test_auth.py)\n\n## Verdict\nApprove\n"
        res_unrelated = review_ready.parse_review_outcome(
            unrelated_test_claim, expected_criteria=npc_req,
            observed_artifacts={"src/npc_spawner.py", "tests/test_auth.py"}, verified_tests={"test_auth_login"}, test_passed=True,
        )
        self.assertTrue(res_unrelated["missing_evidence"])
        self.assertEqual(res_unrelated["outcome_verification"][0]["evidence_kind"], "unsupported")

        # Applicable passing test DOES authorize the behavioral requirement.
        applicable_claim = "## Blockers\nNone\n\n## Acceptance criteria\n- FR-1: Ensure NPC spawning places guards in Camelot Hills — MET (verified by test_npc_spawning in src/npc_spawner.py)\n\n## Verdict\nApprove\n"
        res_ok = review_ready.parse_review_outcome(
            applicable_claim, expected_criteria=npc_req,
            observed_artifacts={"src/npc_spawner.py"}, verified_tests={"test_npc_spawning"}, test_passed=True,
        )
        self.assertFalse(res_ok["missing_evidence"])
        self.assertEqual(res_ok["outcome_verification"][0]["evidence_kind"], "observed")

        # 2. Real final_check.review() + final_check.check() sets missing_outcome_base=True without mocking review().
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            p1 = {
                "job_id": "p1", "title": "Part 1", "status": "completed", "completed_at": 100.0,
                "story": {"covers": ["FR-1"], "acceptance_criteria": ["Spawn NPCs"]},
                "review_outcome": {"verdict": "approve", "met_criteria": ["Spawn NPCs: Met"], "needs_changes": False},
            }
            parent = {
                "job_id": "mp-real-base", "title": "Parent", "status": "completed", "subtask_job_ids": ["p1"],
                "spec": {"functional_requirements": [{"id": "FR-1", "text": "Spawn NPCs", "provenance": "explicit"}]},
            }
            jpath = root / "mp-real-base.json"
            jpath.write_text(json.dumps(parent), encoding="utf-8")
            find = lambda i: {"mp-real-base": parent, "p1": p1}.get(i)
            real_verdict = final_check.review(parent, "deadbeef")
            self.assertTrue(real_verdict.get("missing_outcome_base"), real_verdict)
            with patch.object(final_check, "job_lineage", new=type("JL", (), {"finder": staticmethod(lambda _: find)})), \
                 patch.object(final_check, "integrated_commit", return_value=("deadbeef", "")), \
                 patch.object(final_check, "reusable_evidence", return_value="mp-real-base"):
                rec = final_check.check(
                    jpath, now=lambda: 200.0,
                    quality_check=lambda j, ps, c: {"held": False, "blocking": []},
                )
            self.assertEqual(rec["result"], "unverified")
            self.assertTrue(rec.get("missing_outcome_base"), rec)
            parent["outcome_verification"] = rec
            self.assertFalse(job_parts.needs_final_check(parent, find, now=210.0))
            parent["outcome_base"] = "base123"
            self.assertTrue(job_parts.needs_final_check(parent, find, now=210.0))

    def test_19_completion_judgment_materiality_stable_ids_and_corrective_review_focus(self):
        import common
        from orchestrator.scripts import new_job, review_ready

        # 1. Architect optional/nonblocking suggestions alone normalize to approved; material blockers stay concerns.
        opt_only = new_job.normalize_verification({
            "status": "concerns",
            "comments": "Plan meets all requirements; one optional rename suggested.",
            "suggested_additions": [],
            "risks_identified": [],
            "optional_improvements": ["Extract a tiny formatting helper later"],
            "findings": [{"id": "opt-1", "kind": "optional_improvement", "summary": "Could use a helper"}],
        }, "test-verifier")
        self.assertEqual(opt_only["status"], "approved")
        self.assertEqual(opt_only["optional_improvements"], ["Extract a tiny formatting helper later"])
        self.assertNotIn("remaining_work", opt_only)

        mat_block = new_job.normalize_verification({
            "status": "concerns",
            "comments": "Missing auth check on endpoint.",
            "suggested_additions": ["Enforce token check in handler"],
            "risks_identified": [],
            "optional_improvements": ["Rename variable x"],
            "findings": [
                {"id": "B-1", "kind": "technical_deficiency", "summary": "Unauthenticated route"},
                {"id": "OPT-1", "kind": "optional_improvement", "summary": "Polish log text"},
            ],
        }, "test-verifier")
        self.assertEqual(mat_block["status"], "concerns")
        self.assertNotIn("Polish log text", " ".join(mat_block.get("remaining_work") or []))

        # 2. Unsupported blockers (fabricated file ref or speculative claim without evidence) fail to count as material blockers.
        expected = [{"id": "FR-1", "text": "Validate webhook signature"}]
        fab_blocker_md = """## Blockers
- [B-1] Missing signature validation in nonexistent_ghost.py:42

## Acceptance criteria
- FR-1: Validate webhook signature — MET (verified by test_webhook_sig in src/webhook.py:12)

## Verdict
Request changes
"""
        fab_blocker_out = review_ready.parse_review_outcome(
            fab_blocker_md, expected_criteria=expected,
            observed_artifacts={"src/webhook.py"}, verified_tests={"test_webhook_sig"}, test_passed=True,
        )
        self.assertFalse(fab_blocker_out["has_blockers"])
        self.assertTrue(fab_blocker_out["unsupported_blockers"])
        self.assertTrue(fab_blocker_out["missing_evidence"])
        self.assertEqual(fab_blocker_out["completion_status"], "verification_incomplete")

        # 3. Stable blocker IDs prevent reworded blockers from faking progress across correction iterations.
        r1_md = """## Blockers
- [B-1] Missing signature check in src/webhook.py:12

## Acceptance criteria
- FR-1: Validate webhook signature — **Not met** (missing check in src/webhook.py:12)

## Verdict
Request changes
"""
        r2_reworded_md = """## Blockers
- [B-1] HMAC signature verification still absent in src/webhook.py lines 10-20

## Acceptance criteria
- FR-1: Validate webhook signature — **Not met** (verification still absent in src/webhook.py)

## Verdict
Request changes
"""
        out1 = review_ready.parse_review_outcome(
            r1_md, expected_criteria=expected, observed_artifacts={"src/webhook.py"}, verified_tests=set(), test_passed=False,
        )
        out2 = review_ready.parse_review_outcome(
            r2_reworded_md, expected_criteria=expected, observed_artifacts={"src/webhook.py"}, verified_tests=set(), test_passed=False,
        )
        self.assertEqual(out1["blocker_ids"], out2["blocker_ids"])
        self.assertEqual(out1["completion_status"], "unable_to_complete")

        job = {"job_id": "j-stable-conv"}
        common.start_correction_attempt(job, kind="implementation", unmet_ids=["FR-1"], blocking_ids=out1["blocker_ids"])
        res_stalled = common.record_correction_iteration(job, kind="implementation", unmet_ids=["FR-1"], blocking_ids=out2["blocker_ids"])
        self.assertFalse(res_stalled["progressed"])

        # 4. Subsequent corrective reviews focus on unresolved findings and preserve verified criteria without leaking optional notes.
        follow_job = {
            "job_id": "j-followup",
            "review_fix_attempts": 1,
            "review_outcome": {
                "needs_changes": True,
                "feedback": "Review blockers:\n- [B-1] Missing signature check in src/webhook.py:12",
                "non_blocking_findings": ["Consider caching parsed headers"],
                "optional_improvements": ["Rename helper foo to bar"],
            },
        }
        focus = review_ready.build_corrective_review_focus(
            follow_job,
            {"FR-2": {"id": "FR-2", "status": "met"}},
            [{"id": "FR-1", "text": "Validate webhook signature"}],
        )
        self.assertIn("Corrective review focus", focus)
        self.assertIn("FR-2", focus)
        self.assertIn("[B-1]", focus)
        self.assertNotIn("caching parsed headers", focus)
        self.assertNotIn("Rename helper foo to bar", focus)

        # 5. Clean verified outcome reports complete_verified vs complete_with_optional_improvements accurately.
        clean_md = """## Blockers
None

## Acceptance criteria
- FR-1: Validate webhook signature — MET (verified by test_webhook_sig in src/webhook.py:12)

## Verdict
Approve
"""
        clean_out = review_ready.parse_review_outcome(
            clean_md, expected_criteria=expected, observed_artifacts={"src/webhook.py"}, verified_tests={"test_webhook_sig"}, test_passed=True,
        )
        self.assertEqual(clean_out["completion_status"], "complete_verified")

        # 6. format_architect_feedback includes material findings only and drops optional notes/nonblocking concerns.
        fb = new_job.format_architect_feedback(mat_block)
        self.assertIn("[B-1] Unauthenticated route", fb)
        self.assertIn("Enforce token check in handler", fb)
        self.assertNotIn("Polish log text", fb)
        self.assertNotIn("Rename variable x", fb)

    def test_20_materiality_and_renamed_or_disappeared_architect_findings(self):
        import common
        from orchestrator.scripts import new_job, review_ready

        expected = [{"id": "FR-1", "text": "Export synced records to CSV"}]

        # 1. Grounded stylistic suggestions citing real files/identifiers under Blockers or Architectural problems
        # must NOT justify implementation changes or architectural replanning.
        stylistic_blocker_md = """## Blockers
- [B-1] Rename helper `to_csv` to `serialize_csv` in src/export.py:14 for readability

## Architectural problems
- [A-1] Consider splitting src/export.py into smaller files for cleaner style

## Acceptance criteria
- FR-1: Export synced records to CSV — MET (verified by test_export_csv in src/export.py:20)

## Verdict
Approve with changes
"""
        sty_out = review_ready.parse_review_outcome(
            stylistic_blocker_md, expected_criteria=expected,
            observed_artifacts={"src/export.py"}, verified_tests={"test_export_csv"}, test_passed=True,
        )
        self.assertFalse(sty_out["has_blockers"])
        self.assertEqual(sty_out["architectural"], [])
        self.assertFalse(sty_out["needs_changes"])
        self.assertEqual(len(sty_out["optional_improvements"]), 2)
        self.assertEqual(sty_out["completion_status"], "complete_with_optional_improvements")

        # Architect grounded stylistic suggestion promotes concerns -> approved without replanning.
        arch_stylistic = new_job.normalize_verification({
            "status": "concerns",
            "comments": "Prefer idiomatic naming in src/export.py.",
            "suggested_additions": ["Rename `to_csv` to `serialize_csv` in src/export.py:14 for clarity"],
            "findings": [{"id": "A-1", "kind": "technical_deficiency", "summary": "Polish helper naming in src/export.py"}],
        }, "test-verifier")
        self.assertEqual(arch_stylistic["status"], "approved")
        self.assertEqual(arch_stylistic["suggested_additions"], [])
        self.assertEqual(len(arch_stylistic["optional_improvements"]), 2)

        # 2. Bare file ref / identifier / blocker label without concrete defect, requirement, standard, or consequence
        # is unsupported and routes to bounded verification rather than architectural replanning or code edits.
        unsupported_arch_md = """## Blockers
- [B-1] src/export.py:14 `to_csv()`

## Architectural problems
- [A-1] Look at `CsvExporter` in src/export.py:30

## Acceptance criteria
- FR-1: Export synced records to CSV — MET (verified by test_export_csv in src/export.py:20)

## Verdict
Request changes
"""
        unsup_arch_out = review_ready.parse_review_outcome(
            unsupported_arch_md, expected_criteria=expected,
            observed_artifacts={"src/export.py"}, verified_tests={"test_export_csv"}, test_passed=True,
        )
        self.assertEqual(unsup_arch_out["architectural"], [])
        self.assertFalse(unsup_arch_out["has_blockers"])
        self.assertTrue(unsup_arch_out["missing_evidence"])
        self.assertEqual(len(unsup_arch_out["unsupported_blockers"]), 2)
        self.assertEqual(unsup_arch_out["completion_status"], "verification_incomplete")

        # Architect unsupported claims set needs_reverification instead of proven technical_deficiency.
        arch_unsup = new_job.normalize_verification({
            "status": "rejected",
            "comments": "Review AuthManager in src/auth.py",
            "findings": [{"id": "F-1", "kind": "technical_deficiency", "summary": "Check `AuthManager` in src/auth.py:10"}],
        }, "test-verifier")
        self.assertTrue(arch_unsup.get("needs_reverification"))
        self.assertNotIn("F-1", new_job.format_architect_feedback(arch_unsup))

        # 3. Renamed finding IDs / wording across reviewer rounds produce identical stable blocker_ids.
        rev_r1 = """## Blockers
- [B-1] Missing signature check in src/webhook.py:12

## Acceptance criteria
- FR-1: Validate signature — **Not met** (missing in src/webhook.py:12)

## Verdict
Request changes
"""
        rev_r2_renamed = """## Blockers
- [SEC-9] HMAC signature verification still absent in src/webhook.py lines 10-20

## Acceptance criteria
- FR-1: Validate signature — **Not met** (absent in src/webhook.py)

## Verdict
Request changes
"""
        ro1 = review_ready.parse_review_outcome(
            rev_r1, expected_criteria=[{"id": "FR-1", "text": "Validate signature"}],
            observed_artifacts={"src/webhook.py"}, verified_tests=set(), test_passed=False,
        )
        ro2 = review_ready.parse_review_outcome(
            rev_r2_renamed, expected_criteria=[{"id": "FR-1", "text": "Validate signature"}],
            observed_artifacts={"src/webhook.py"}, verified_tests=set(), test_passed=False,
        )
        self.assertEqual(ro1["blocker_ids"], ro2["blocker_ids"])

        # 4. Architectural replanning: renamed findings or unconfirmed disappearance cannot authorize extra correction rounds.
        v1 = new_job.normalize_verification({
            "status": "concerns",
            "comments": "Missing auth and rate limit guards.",
            "findings": [
                {"id": "F-1", "kind": "technical_deficiency", "summary": "Missing validation check on payload in api.py"},
                {"id": "F-2", "kind": "technical_deficiency", "summary": "Missing rate limit check in api.py"},
            ],
        }, "test-verifier")
        v2_renamed = new_job.normalize_verification({
            "status": "concerns",
            "comments": "Guards still missing.",
            "findings": [
                {"id": "AUTH-99", "kind": "technical_deficiency", "summary": "Payload validation still absent in api.py"},
                {"id": "RL-88", "kind": "technical_deficiency", "summary": "Rate limit guard still absent in api.py"},
            ],
        }, "test-verifier")
        budget_renamed: dict = {}
        common.start_correction_attempt(budget_renamed, kind="replan", blocking_ids=new_job.architect_material_keys(v1))
        prog_renamed = new_job.evaluate_architect_revision_progress(budget_renamed, v1, v2_renamed, plan_changed=True)
        self.assertFalse(prog_renamed["progressed"])
        self.assertFalse(common.can_attempt_correction(budget_renamed, kind="replan")[0])

        # Disappearance of F-1 from v2 without confirmed resolution in resolved_findings also cannot fake progress.
        v2_disappeared = new_job.normalize_verification({
            "status": "concerns",
            "comments": "Rate limit guard still missing.",
            "findings": [
                {"id": "F-2", "kind": "technical_deficiency", "summary": "Missing rate limit check in api.py"},
            ],
        }, "test-verifier")
        budget_disappear: dict = {}
        common.start_correction_attempt(budget_disappear, kind="replan", blocking_ids=new_job.architect_material_keys(v1))
        prog_disappear = new_job.evaluate_architect_revision_progress(budget_disappear, v1, v2_disappeared, plan_changed=True)
        self.assertFalse(prog_disappear["progressed"])
        self.assertFalse(common.can_attempt_correction(budget_disappear, kind="replan")[0])

        # Genuine resolution (plan changed + explicit resolved_findings confirmation + zero regressions) permits continuation.
        v2_confirmed = new_job.normalize_verification({
            "status": "concerns",
            "comments": "Validation added; rate limit still needed.",
            "resolved_findings": ["F-1"],
            "findings": [
                {"id": "F-2", "kind": "technical_deficiency", "summary": "Missing rate limit check in api.py"},
            ],
        }, "test-verifier")
        budget_confirmed: dict = {}
        common.start_correction_attempt(budget_confirmed, kind="replan", blocking_ids=new_job.architect_material_keys(v1))
        prog_confirmed = new_job.evaluate_architect_revision_progress(budget_confirmed, v1, v2_confirmed, plan_changed=True)
        self.assertTrue(prog_confirmed["progressed"])
        self.assertTrue(common.can_attempt_correction(budget_confirmed, kind="replan")[0])

    def test_optional_only_findings_normalize_request_changes_but_keep_real_blockers(self):
        from orchestrator.scripts import review_ready

        expected = [{"id": "FR-1", "text": "Export synced records to CSV"}]
        optional_only = """## Blockers
None

## Medium-risk concerns
- Consider adding pagination if exports exceed 100k rows later.

## Minor suggestions
- Rename helper `to_csv` to `serialize_csv` for style.

## Acceptance criteria
- FR-1: Export synced records to CSV - MET (verified by test_export_csv in tests/test_export.py:42)

## Verdict
Request changes
"""
        out = review_ready.parse_review_outcome(optional_only, expected_criteria=expected)
        self.assertEqual(out["verdict"], "approve_with_changes")
        self.assertFalse(out["needs_changes"])
        self.assertFalse(out["missing_evidence"])
        self.assertEqual(out["completion_status"], "complete_with_optional_improvements")

        # Missing evidence stays blocking: the MET claim cites nothing concrete, so it is not verified.
        unsupported_met = optional_only.replace(" (verified by test_export_csv in tests/test_export.py:42)", "")
        out = review_ready.parse_review_outcome(
            unsupported_met, expected_criteria=expected,
            observed_artifacts={"src/export.py"}, verified_tests={"test_export_csv"}, test_passed=True,
        )
        self.assertEqual(out["verdict"], "request_changes")
        self.assertTrue(out["unverified_criteria"])

        # A real blocker keeps the verdict, even with every outcome verified and optional notes present.
        with_blocker = optional_only.replace(
            "## Blockers\nNone", "## Blockers\n- Export leaks other users' rows in src/export.py:30"
        )
        out = review_ready.parse_review_outcome(with_blocker, expected_criteria=expected)
        self.assertEqual(out["verdict"], "request_changes")
        self.assertTrue(out["needs_changes"])

        # An unmet outcome keeps the verdict too.
        unmet = optional_only.replace(
            "MET (verified by test_export_csv in tests/test_export.py:42)", "Not met (absent in src/export.py)"
        )
        out = review_ready.parse_review_outcome(unmet, expected_criteria=expected)
        self.assertEqual(out["verdict"], "request_changes")
        self.assertTrue(out["needs_changes"])

    def test_followup_architect_review_gets_unresolved_findings_and_evidence_backed_resolution(self):
        import common
        import new_job

        v1 = new_job.normalize_verification({
            "status": "concerns",
            "comments": "Guards missing.",
            "findings": [
                {"id": "F-1", "kind": "technical_deficiency", "summary": "Missing validation check on payload in api.py"},
                {"id": "F-2", "kind": "technical_deficiency", "summary": "Missing rate limit check in api.py"},
                {"id": "N-1", "kind": "nonblocking_concern", "summary": "Naming in api.py could be clearer"},
            ],
        }, "test-verifier")

        # Round 1 has nothing to follow up; later rounds list only unresolved material findings.
        self.assertEqual(new_job.architect_followup_block(None), "")
        block = new_job.architect_followup_block(v1)
        self.assertIn("[F-1]", block)
        self.assertIn("[F-2]", block)
        self.assertNotIn("N-1", block)
        self.assertIn("resolved_findings", block)
        self.assertIn("evidence", block)

        # With no stored findings, the correction budget's last replan still names what was unresolved.
        budget: dict = {}
        common.start_correction_attempt(budget, kind="replan", blocking_ids=new_job.architect_material_keys(v1))
        wrapper = {"correction_budget": budget["correction_budget"]}
        from_budget = new_job.architect_followup_block({"status": "concerns"}, wrapper)
        for key in new_job.architect_material_keys(v1):
            self.assertIn(key, from_budget)

        # Evidence-backed resolutions are kept; an entry that claims evidence but gives none is dropped.
        v2 = new_job.normalize_verification({
            "status": "concerns",
            "comments": "Validation added.",
            "resolved_findings": [
                {"id": "F-1", "evidence": "task 2 validates the payload schema before saving"},
                {"id": "F-2", "evidence": ""},
            ],
            "findings": [
                {"id": "F-2", "kind": "technical_deficiency", "summary": "Missing rate limit check in api.py"},
            ],
        }, "test-verifier")
        self.assertEqual(v2["resolved_findings"], ["F-1: task 2 validates the payload schema before saving"])

        # String form "<id>: <evidence>" authorizes progress through the correction budget; F-2 stays unresolved.
        budget2: dict = {}
        common.start_correction_attempt(budget2, kind="replan", blocking_ids=new_job.architect_material_keys(v1))
        progress = new_job.evaluate_architect_revision_progress(budget2, v1, v2, plan_changed=True)
        self.assertTrue(progress["progressed"])
        self.assertEqual(len(progress["resolved_ids"]), 1)

        # The same confirmation with an unchanged plan is not progress.
        budget3: dict = {}
        common.start_correction_attempt(budget3, kind="replan", blocking_ids=new_job.architect_material_keys(v1))
        unchanged = new_job.evaluate_architect_revision_progress(budget3, v1, v2, plan_changed=False)
        self.assertFalse(unchanged["progressed"])


class SimplicityFindingsUseTheExistingMaterialityPolicyTests(unittest.TestCase):
    """Complexity found in the plan review follows the same rules as every other finding: consequential ones are corrected
    (within the shared budget), preferences never start another round."""

    def verdict(self, findings, **extra):
        from orchestrator.scripts import new_job
        return new_job.normalize_verification({"status": "concerns", "comments": "Complexity review.", "suggested_additions": [],
                                               "risks_identified": [], "findings": findings, **extra}, "test-verifier")

    def test_a_second_source_of_truth_is_a_material_finding_that_reaches_the_replan(self):
        from orchestrator.scripts import new_job
        found = self.verdict([{"id": "SIMP-1", "kind": "technical_deficiency",
                               "summary": "The plan persists job eligibility in a new `eligible` field; orchestrator/eligibility.py already decides it"}])
        self.assertEqual(found["status"], "concerns")
        self.assertEqual(len(new_job.architect_material_keys(found)), 1)
        feedback = new_job.format_architect_feedback(found)
        self.assertIn("Material Blocking Findings", feedback)
        self.assertIn("orchestrator/eligibility.py already decides it", feedback)

    def test_an_optional_simplification_neither_blocks_the_plan_nor_starts_a_corrective_round(self):
        from orchestrator.scripts import new_job
        found = self.verdict([{"id": "SIMP-2", "kind": "optional_improvement", "summary": "A helper could be inlined"},
                              {"id": "SIMP-3", "kind": "nonblocking_concern", "summary": "Two similar names for one concept"}],
                             optional_improvements=["Inline the one-use helper"])
        self.assertEqual(found["status"], "approved")           # the loop only revises on rejected/concerns
        self.assertEqual(new_job.architect_material_keys(found), [])
        self.assertNotIn("Material Blocking Findings", new_job.format_architect_feedback(found))

    def test_a_necessary_new_dependency_with_a_stated_need_is_not_a_finding_at_all(self):
        found = self.verdict([], status="approved", comments="The new parser dependency serves R-2; nothing existing parses this format.")
        self.assertEqual(found["status"], "approved")

    def test_complexity_findings_spend_the_shared_correction_budget_like_any_other(self):
        import common
        from orchestrator.scripts import new_job
        first = self.verdict([{"id": "SIMP-1", "kind": "technical_deficiency", "summary": "A parallel settings store duplicates config.json handling"}])
        budget = {}
        common.start_correction_attempt(budget, kind="replan", blocking_ids=new_job.architect_material_keys(first))
        unchanged = new_job.evaluate_architect_revision_progress(budget, first, first, plan_changed=False)
        self.assertFalse(unchanged["progressed"])               # asking again without removing the duplicate is not progress

    def test_consequential_complexity_is_material_and_taste_is_not(self):
        import common
        for text in ("The plan adds a second source of truth for eligibility that orchestrator/rabbit_hole.py already decides",
                     "A parallel implementation of the retry routing duplicates recovery decisions",
                     "The new compatibility wrapper is redundant for this feature",
                     "The superseded loader is kept beside its replacement"):
            self.assertEqual(common.classify_finding_materiality(text), "material", text)
        for text in ("Consider extracting this block for clarity", "Prefer a shorter name for readability", "Tidy the docstring wording"):
            self.assertEqual(common.classify_finding_materiality(text), "stylistic", text)

    def test_shared_retry_ceiling_bounds_continuations_verification_and_corrections(self):
        import common
        job: dict = {}
        # 2 continuations + 1 verification retry + 1 implementation correction = 4 (MAX_SHARED_RETRIES)
        for _ in range(2):
            ok, _ = common.can_attempt_correction(job, kind="continuation")
            self.assertTrue(ok)
            common.start_correction_attempt(job, kind="continuation")
        self.assertFalse(common.can_attempt_correction(job, kind="continuation")[0])
        self.assertTrue(common.can_attempt_correction(job, kind="verification")[0])
        common.start_correction_attempt(job, kind="verification")
        self.assertTrue(common.can_attempt_correction(job, kind="implementation")[0])
        common.start_correction_attempt(job, kind="implementation", blocking_ids=["B-1"])
        common.record_correction_iteration(job, kind="implementation", blocking_ids=[], verified_ids=["AC-1"])
        # Shared ceiling (4) is now reached even though implementation attempts < 3.
        can_more, reason = common.can_attempt_correction(job, kind="implementation")
        self.assertFalse(can_more)
        self.assertIn("shared retry ceiling", reason.lower())

    def test_preserve_intent_context_anchors_original_request_and_criteria(self):
        import common
        long_suffix = "END_OF_LONG_USER_REQUEST_MUST_NOT_TRUNCATE"
        long_request = ("Add dark mode toggle in Settings. " * 25) + long_suffix
        plan_criteria = [f"Plan criterion {i}" for i in range(1, 11)]
        anchor = common.preserve_intent_context({
            "user_request": long_request,
            "intent_resolution": {"interpreted_outcome": "Persist dark mode preference across sessions"},
            "acceptance_criteria": ["Toggle switches theme immediately", "Preference persists after reload"],
            "plan": {"acceptance_criteria": plan_criteria},
        })
        self.assertIn(long_suffix, anchor)
        self.assertIn("Persist dark mode preference across sessions", anchor)
        self.assertIn("Toggle switches theme immediately", anchor)
        self.assertIn("Preference persists after reload", anchor)
        for c in plan_criteria:
            self.assertIn(c, anchor)

    def test_reviewer_rejection_delivers_intent_findings_and_criteria_to_debugger_prompt(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        import common, debug_job, worker_run

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            out_dir = root / ".orchestrator" / "output" / "job-conv-1"
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / "brief.md").write_text("# Brief\nImplement dark mode.\n", encoding="utf-8")
            (out_dir / "builder_summary.md").write_text("Updated toggle component.\n", encoding="utf-8")
            job_path = root / ".orchestrator" / "jobs" / "job-conv-1.json"
            job_path.parent.mkdir(parents=True, exist_ok=True)
            job = {
                "job_id": "job-conv-1",
                "title": "Add dark mode",
                "type": "feature",
                "status": "review-needed",
                "reviewer": "codex/gpt-5.4",
                "user_request": "Add dark mode toggle in Settings with full persistence.",
                "acceptance_criteria": ["Toggle switches theme immediately"],
                "spec": {"acceptance_criteria": ["Plan criterion 9: Persist across reload"]},
                "plan": {"acceptance_criteria": ["Plan criterion 9: Persist across reload"]},
            }
            common.write_json(job_path, job)
            captured_prompts: list[str] = []

            def fake_run_llm(model, prompt, **kwargs):
                captured_prompts.append(prompt)
                return ('{"hypothesis":"Missing persistence","action":"Save setting","implementation_plan":"Persist to config","expected_signal":"Reload keeps dark mode"}', model, "sess-1")

            feedback = "Review blockers:\n[B-1] src/theme.js:12 does not persist theme after reload."
            import llm
            with patch.object(worker_run, "ROOT", root), \
                 patch.object(worker_run, "OUTPUT_DIR", root / ".orchestrator" / "output"), \
                 patch.object(worker_run, "find_latest_runtime_log", return_value=None), \
                 patch.object(debug_job, "ROOT", root), \
                 patch.object(debug_job, "OUTPUT_DIR", root / ".orchestrator" / "output"), \
                 patch.object(llm, "run_llm", side_effect=fake_run_llm), \
                 patch.object(debug_job, "run_llm", side_effect=fake_run_llm), \
                 patch.object(debug_job, "run_implement", return_value=None):
                worker_run.trigger_followup_iteration(job_path, job, feedback)

            self.assertEqual(len(captured_prompts), 1)
            prompt = captured_prompts[0]
            self.assertIn("Add dark mode toggle in Settings with full persistence.", prompt)
            self.assertIn("[B-1] src/theme.js:12 does not persist theme after reload.", prompt)
            self.assertIn("Toggle switches theme immediately", prompt)
            self.assertIn("Plan criterion 9: Persist across reload", prompt)
            # Original intent anchor must not be duplicated across brief and refinement_context
            self.assertEqual(prompt.count("Original request: Add dark mode toggle in Settings with full persistence."), 1)

            # Fallback: run_propose(feedback=None) must recover saved job["debug_feedback"]
            captured_prompts.clear()
            saved_job = common.read_json(job_path)
            saved_job["debug_feedback"] = "Saved fallback blocker: [B-2] Missing persistence test."
            saved_job["refinement_context"] = ""
            common.write_json(job_path, saved_job)
            with patch.object(worker_run, "ROOT", root), \
                 patch.object(debug_job, "ROOT", root), \
                 patch.object(debug_job, "OUTPUT_DIR", root / ".orchestrator" / "output"), \
                 patch.object(llm, "run_llm", side_effect=fake_run_llm), \
                 patch.object(debug_job, "run_llm", side_effect=fake_run_llm), \
                 patch.object(debug_job, "run_implement", return_value=None):
                debug_job.run_propose(saved_job, job_path, None, None)
            self.assertEqual(len(captured_prompts), 1)
            self.assertIn("Saved fallback blocker: [B-2] Missing persistence test.", captured_prompts[0])

    def test_adaptive_retry_limit_and_iteration_economics_metrics(self):
        import common
        self.assertEqual(common.adaptive_retry_limit({"type": "quick", "complexity": "simple"}), 1)
        self.assertEqual(common.adaptive_retry_limit({"type": "feature", "complexity": "medium"}), 2)
        self.assertEqual(common.adaptive_retry_limit({"type": "feature", "complexity": "complex"}), 3)
        self.assertEqual(common.adaptive_retry_limit({"type": "feature"}), 3)

        # Atomic job stops after 1 implementation correction even with progress
        atomic_job = {"type": "quick", "complexity": "simple"}
        common.start_correction_attempt(atomic_job, kind="implementation", blocking_ids=["B-1", "B-2"], verified_ids=[])
        res = common.record_correction_iteration(atomic_job, kind="implementation", blocking_ids=["B-2"], verified_ids=["AC-1"])
        self.assertTrue(res["progressed"])
        last = res["budget"]["history"][-1]
        self.assertEqual(last["verified_delta"], 1)
        self.assertEqual(last["blockers_resolved"], 1)
        self.assertEqual(last["blockers_introduced"], 0)
        self.assertIn("elapsed_s", last)
        can_more, why = common.can_attempt_correction(atomic_job, kind="implementation")
        self.assertFalse(can_more)
        self.assertIn("adaptive", why.lower())


if __name__ == "__main__":
    unittest.main()
