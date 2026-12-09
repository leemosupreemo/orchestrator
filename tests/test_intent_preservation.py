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


class UserIntentPreservationTests(unittest.TestCase):
    def test_1_multiple_replans_cannot_gradually_remove_original_requirement(self):
        from orchestrator import living_spec

        job = {
            "job_id": "j-intent-1",
            "raw_input": "Build offline-first sync with conflict resolution and export to CSV.",
            "spec": {
                "intent": "Offline sync with conflict resolution and CSV export",
                "expected_outcome": "Users can sync offline, resolve conflicts, and export CSV.",
                "functional_requirements": [
                    {"id": "FR-1", "text": "Support offline-first sync with conflict resolution", "provenance": "explicit"},
                    {"id": "FR-2", "text": "Export synced records to CSV", "provenance": "explicit"},
                ],
                "acceptance_criteria": [
                    {"id": "AC-1", "text": "Offline edits merge with conflict resolution", "provenance": "explicit"},
                    {"id": "AC-2", "text": "Export produces valid CSV file", "provenance": "explicit"},
                ],
                "constraints": ["Must not require external database"],
                "non_goals": [],
            },
        }
        baseline = living_spec.ensure_intent_baseline(job, source="spec_generation")
        self.assertEqual(baseline["source"], "spec_generation")
        self.assertEqual(len(baseline["requirements"]), 2)

        # Even if spec is later overwritten by an AI revision dropping FR-2, baseline keeps FR-2.
        drifted_spec = {
            "functional_requirements": [
                {"id": "FR-1", "text": "Support offline-first sync with conflict resolution", "provenance": "explicit"},
            ],
            "acceptance_criteria": [
                {"id": "AC-1", "text": "Offline edits merge with conflict resolution", "provenance": "explicit"},
            ],
        }
        drifted_plan = {
            "summary": "Sync offline edits",
            "tasks": [{"title": "Implement sync", "description": "Offline edits merge with conflict resolution"}],
            "acceptance_criteria": ["Offline edits merge with conflict resolution"],
        }
        violations = living_spec.validate_replan_invariants(drifted_spec, drifted_plan, drifted_spec, job=job)
        self.assertTrue(any("FR-2" in v for v in violations), violations)
        self.assertEqual(len(job["intent_baseline"]["requirements"]), 2)

    def test_2_retaining_requirement_id_while_weakening_meaning_is_detected(self):
        from orchestrator import living_spec

        job = {
            "job_id": "j-intent-2",
            "raw_input": "Encrypt user tokens with AES-256 and retry 3 times.",
            "spec": {
                "functional_requirements": [
                    {"id": "FR-1", "text": "Encrypt user tokens with AES-256 and retry 3 times", "provenance": "explicit"},
                ],
                "acceptance_criteria": [
                    {"id": "AC-1", "text": "Tokens encrypted with AES-256 and retried 3 times", "provenance": "explicit"},
                ],
            },
        }
        living_spec.ensure_intent_baseline(job)

        weakened_spec = {
            "functional_requirements": [
                {"id": "FR-1", "text": "Optionally encrypt user tokens as best-effort stub", "provenance": "explicit"},
            ],
        }
        weakened_plan = {
            "summary": "Add token storage",
            "tasks": [{"title": "Store tokens", "description": "Optionally encrypt user tokens as best-effort stub"}],
            "acceptance_criteria": ["Tokens encrypted with AES-256 and retried 3 times"],
        }
        violations = living_spec.validate_replan_invariants(job["spec"], weakened_plan, weakened_spec, job=job)
        self.assertTrue(any("FR-1" in v and "weakened" in v for v in violations), violations)

    def test_3_switching_implementation_approach_without_changing_outcome_is_permitted(self):
        from orchestrator import living_spec

        job = {
            "job_id": "j-intent-3",
            "raw_input": "Add search filter to the jobs list.",
            "spec": {
                "functional_requirements": [
                    {"id": "FR-1", "text": "Filter jobs list by search query", "provenance": "explicit"},
                ],
                "acceptance_criteria": [
                    {"id": "AC-1", "text": "Typing a query filters the jobs list", "provenance": "explicit"},
                ],
            },
        }
        living_spec.ensure_intent_baseline(job)

        # Different internal implementation (client-side index vs server endpoint) preserves outcome.
        revised_spec = {
            "functional_requirements": [
                {"id": "FR-1", "text": "Filter jobs list by search query", "provenance": "explicit"},
            ],
        }
        revised_plan = {
            "summary": "Use in-memory search index instead of SQLite FTS",
            "tasks": [{"title": "Build in-memory filter", "description": "Typing a query filters the jobs list immediately"}],
            "acceptance_criteria": ["Typing a query filters the jobs list"],
        }
        violations = living_spec.validate_replan_invariants(job["spec"], revised_plan, revised_spec, job=job)
        self.assertEqual(violations, [])

    def test_4_debugging_and_model_fallback_preserve_original_intent(self):
        from orchestrator import living_spec
        from orchestrator.scripts import llm, worker_run

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jobs_dir = root / ".orchestrator" / "jobs"
            jobs_dir.mkdir(parents=True)
            job = {
                "job_id": "j-handoff-intent",
                "raw_input": "Must preserve offline queue order across restarts.",
                "spec": {
                    "intent": "Preserve offline queue order",
                    "functional_requirements": [
                        {"id": "FR-1", "text": "Persist offline queue order on disk", "provenance": "explicit"},
                    ],
                    "constraints": ["Never drop queued events on crash"],
                },
                "plan": {"summary": "Queue persistence", "tasks": [{"title": "T1"}]},
            }
            living_spec.ensure_intent_baseline(job)
            (jobs_dir / "j-handoff-intent.json").write_text(json.dumps(job), encoding="utf-8")

            obj_block = worker_run._objective_block(job)
            self.assertIn("Must preserve offline queue order across restarts.", obj_block)
            self.assertIn("FR-1: Persist offline queue order on disk", obj_block)
            self.assertIn("Never drop queued events on crash", obj_block)

            with patch.object(llm, "JOBS_DIR", jobs_dir):
                handoff = llm.build_handoff([("m1", "timed out")], cwd=root, job_id="j-handoff-intent", edits_files=True)
            self.assertIn("Must preserve offline queue order across restarts.", handoff)
            self.assertIn("FR-1: Persist offline queue order on disk", handoff)

    def test_5_child_parts_collectively_cover_all_parent_requirements_and_scope_context(self):
        from orchestrator import job_parts, living_spec

        parent = {
            "job_id": "p-parent",
            "status": "decomposed",
            "raw_input": "Build auth and billing.",
            "spec": {
                "intent": "Auth and billing",
                "functional_requirements": [
                    {"id": "FR-1", "text": "Implement OAuth login", "provenance": "explicit"},
                    {"id": "FR-2", "text": "Implement Stripe checkout", "provenance": "explicit"},
                ],
                "constraints": ["Use HTTPS only"],
            },
            "subtask_job_ids": ["p-1", "p-2"],
        }
        living_spec.ensure_intent_baseline(parent)
        parts_map = {
            "p-1": {"job_id": "p-1", "status": "completed", "story": {"covers": ["FR-1"]},
                    "review_outcome": {"verdict": "approve", "criteria_evidence": {"met": ["FR-1 verified by test_oauth"]}}},
            "p-2": {"job_id": "p-2", "status": "executing", "story": {"covers": ["FR-2"]}},
        }
        rows = job_parts.fulfilment(parent, lambda pid: parts_map.get(pid))
        self.assertEqual([r["id"] for r in rows], ["FR-1", "FR-2"])
        self.assertEqual([r["state"] for r in rows], ["fulfilled", "pending"])

        # Child part context block scopes to its assigned requirement IDs without duplicating FR-2.
        part1_block = living_spec.intent_comparison_block(job=parent, assigned_requirement_ids=["FR-1"])
        self.assertIn("FR-1: Implement OAuth login", part1_block)
        self.assertNotIn("FR-2: Implement Stripe checkout", part1_block)
        self.assertIn("Use HTTPS only", part1_block)

    def test_6_passing_tests_cannot_mark_job_complete_when_original_outcome_missing(self):
        from orchestrator.scripts import job_actions, review_ready

        expected = [
            {"id": "FR-1", "text": "Sync offline edits"},
            {"id": "FR-2", "text": "Export synced records to CSV"},
        ]
        # Reviewer only verified FR-1 and omitted FR-2.
        review_md = """## Blockers
None

## Acceptance criteria
- FR-1: Sync offline edits — MET (verified by test_sync.py)

## Verdict
Approve
"""
        outcome = review_ready.parse_review_outcome(review_md, expected_criteria=expected)
        self.assertTrue(outcome["missing_evidence"])
        ov = {r["id"]: r["status"] for r in outcome["outcome_verification"]}
        self.assertEqual(ov["FR-1"], "met")
        self.assertEqual(ov["FR-2"], "unverified")

        with tempfile.TemporaryDirectory() as tmp:
            jpath = Path(tmp) / "j-comp.json"
            jpath.write_text(json.dumps({
                "job_id": "j-comp",
                "status": "review-needed",
                "test_status": "passed",
                "outcome_verification": outcome["outcome_verification"],
                "review_outcome": outcome,
            }), encoding="utf-8")
            with patch.object(job_actions.quality_gate, "completion_blocked", return_value=False):
                rc = job_actions.complete(jpath)
            self.assertEqual(rc, 1)

    def test_7_explicit_user_approved_scope_changes_are_respected(self):
        from orchestrator import living_spec

        job = {
            "job_id": "j-amend",
            "raw_input": "Build iOS and Android widgets.",
            "spec": {
                "functional_requirements": [
                    {"id": "FR-1", "text": "Build iOS widget", "provenance": "explicit"},
                    {"id": "FR-2", "text": "Build Android widget", "provenance": "explicit"},
                ],
                "acceptance_criteria": [
                    {"id": "AC-1", "text": "iOS widget renders", "provenance": "explicit"},
                    {"id": "AC-2", "text": "Android widget renders", "provenance": "explicit"},
                ],
            },
        }
        living_spec.ensure_intent_baseline(job)
        living_spec.record_user_intent_amendment(
            job, kind="scope_change", summary="User waived Android widget for v1", waived_ids=["FR-2", "AC-2"],
        )
        # Original request remains immutable, while effective baseline excludes waived FR-2/AC-2.
        self.assertEqual(job["intent_baseline"]["original_request"], "Build iOS and Android widgets.")
        revised_spec = {"functional_requirements": [{"id": "FR-1", "text": "Build iOS widget", "provenance": "explicit"}]}
        revised_plan = {
            "summary": "iOS widget only per user waiver",
            "tasks": [{"title": "Build iOS widget", "description": "iOS widget renders"}],
            "acceptance_criteria": ["iOS widget renders"],
        }
        self.assertEqual(living_spec.validate_replan_invariants(job["spec"], revised_plan, revised_spec, job=job), [])

    def test_8_context_budgeting_cannot_silently_remove_mandatory_intent(self):
        from orchestrator import living_spec
        from orchestrator.scripts import llm

        job = {
            "job_id": "j-budget",
            "raw_input": "Never alter auth tokens without re-signing.",
            "spec": {
                "functional_requirements": [{"id": "FR-1", "text": "Re-sign auth tokens on rotation", "provenance": "explicit"}],
                "constraints": ["Never log raw tokens"],
            },
        }
        intent_block = living_spec.intent_comparison_block(job=job)
        supplementary = (
            "<!-- ctx:begin priority=supplementary category=project_docs source=docs -->\n"
            + ("Supplementary background text. " * 250)
            + "\n<!-- ctx:end -->\n"
        )
        budgeted, meta = llm.budget_prompt_context(
            "Task: Implement rotation.\n\n" + intent_block + supplementary,
            role="builder",
            model_id="qwen2.5-coder",
        )
        self.assertIn("Never alter auth tokens without re-signing.", budgeted)
        self.assertIn("FR-1: Re-sign auth tokens on rotation", budgeted)
        self.assertIn("Never log raw tokens", budgeted)
        self.assertIn("intent", meta["retained"])

    def test_9_intent_drift_triggers_bounded_automatic_correction(self):
        from orchestrator import living_spec

        # Verify bounded drift correction wiring exists in new_job.py and catches drift.
        new_job_src = (ROOT_DIR / "orchestrator" / "scripts" / "new_job.py").read_text(encoding="utf-8")
        self.assertIn("Intent drift detected; automatically revising plan within approved scope", new_job_src)
        job = {
            "job_id": "j-drift",
            "raw_input": "Deliver working CSV exporter.",
            "spec": {
                "functional_requirements": [{"id": "FR-1", "text": "Deliver working CSV exporter", "provenance": "explicit"}],
            },
        }
        living_spec.ensure_intent_baseline(job)
        report_only_plan = {"summary": "Write report", "execution_scope": "report-only", "tasks": [{"title": "Analyze"}]}
        violations = living_spec.validate_replan_invariants(job["spec"], report_only_plan, job["spec"], job=job)
        self.assertTrue(any("simpler deliverable" in v for v in violations), violations)

    def test_10_optional_improvements_do_not_trigger_extra_correction_cycles(self):
        from orchestrator.scripts import review_ready

        expected = [{"id": "FR-1", "text": "Export synced records to CSV"}]
        review_md = """## Blockers
None

## Acceptance criteria
- FR-1: Export synced records to CSV — MET (verified by test_export_csv in tests/test_export.py)

## Suggestions
- Consider adding a dark-mode icon to the export button in a future polish pass.

## Verdict
Approve with changes
"""
        outcome = review_ready.parse_review_outcome(review_md, expected_criteria=expected)
        self.assertFalse(outcome["needs_changes"])
        self.assertFalse(outcome["missing_evidence"])
        self.assertEqual(outcome["outcome_verification"][0]["status"], "met")


if __name__ == "__main__":
    unittest.main()
