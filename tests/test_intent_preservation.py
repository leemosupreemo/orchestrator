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

        # 1b. Original acceptance criterion removed from mutable spec remains mandatory in acceptance.criteria & acceptance.block
        from orchestrator import acceptance
        job["spec"]["acceptance_criteria"] = [
            {"id": "AC-1", "text": "Offline edits merge with conflict resolution", "provenance": "explicit"},
        ]
        resolved_ids = [c["id"] for c in acceptance.criteria(job, limit=None)]
        self.assertIn("FR-2", resolved_ids)
        self.assertIn("AC-2", resolved_ids)
        block_text = acceptance.block(job, limit=None)
        for cid in resolved_ids:
            self.assertIn(f"[{cid}]", block_text)

    def test_2_retaining_requirement_id_while_weakening_meaning_is_detected(self):
        from orchestrator import living_spec

        job = {
            "job_id": "j-intent-2",
            "raw_input": "Encrypt user tokens with AES-256 and preserve offline data after logout.",
            "spec": {
                "functional_requirements": [
                    {"id": "FR-1", "text": "Encrypt user tokens with AES-256 and retry 3 times", "provenance": "explicit"},
                    {"id": "FR-2", "text": "Preserve offline data after logout", "provenance": "explicit"},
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
                {"id": "FR-2", "text": "Delete offline data after logout", "provenance": "explicit"},
            ],
        }
        weakened_plan = {
            "summary": "Add token storage",
            "tasks": [{"title": "Store tokens", "description": "Optionally encrypt user tokens as best-effort stub"}],
            "acceptance_criteria": ["Tokens encrypted with AES-256 and retried 3 times"],
        }
        violations = living_spec.validate_replan_invariants(job["spec"], weakened_plan, weakened_spec, job=job)
        self.assertTrue(any("FR-1" in v and "weakened" in v for v in violations), violations)
        self.assertTrue(any("FR-2" in v and "inverted" in v for v in violations), violations)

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

        # Even if spec drops FR-2, parent intent_baseline still requires FR-2 for outcome completion.
        parent["spec"]["functional_requirements"] = [
            {"id": "FR-1", "text": "Implement OAuth login", "provenance": "explicit"},
        ]
        parts_map["p-2"] = {"job_id": "p-2", "status": "completed", "story": {"covers": []},
                            "review_outcome": {"verdict": "approve", "criteria_evidence": {"met": ["done"]}}}
        rows_missing = job_parts.fulfilment(parent, lambda pid: parts_map.get(pid))
        self.assertEqual([r["state"] for r in rows_missing], ["fulfilled", "unowned"])
        self.assertFalse(job_parts.outcome_done(parent, lambda pid: parts_map.get(pid)))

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

            # Missing outcome_verification records entirely must also block complete() and merge().
            jpath_missing = Path(tmp) / "j-missing-ov.json"
            jpath_missing.write_text(json.dumps({
                "job_id": "j-missing-ov",
                "status": "review-needed",
                "test_status": "passed",
                "spec": {"acceptance_criteria": [{"id": "AC-1", "text": "Export CSV", "provenance": "explicit"}]},
            }), encoding="utf-8")
            with patch.object(job_actions.quality_gate, "completion_blocked", return_value=False):
                self.assertEqual(job_actions.complete(jpath_missing), 1)
                self.assertEqual(job_actions.merge(jpath_missing), 1)

    def test_7_explicit_user_approved_scope_changes_are_respected(self):
        from orchestrator import living_spec
        from orchestrator.scripts import job_actions

        job = {
            "job_id": "j-amend",
            "status": "planned",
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
        with tempfile.TemporaryDirectory() as tmp:
            jpath = Path(tmp) / "j-amend.json"
            jpath.write_text(json.dumps(job), encoding="utf-8")

            # Ordinary implementation revision ("Simplify the implementation approach") must NOT authorize dropping FR-2.
            with patch.object(job_actions, "run_script", return_value=0):
                rc_impl = job_actions.revise(jpath, "Simplify the implementation approach", "", "")
            self.assertEqual(rc_impl, 0)
            after_impl = json.loads(jpath.read_text(encoding="utf-8"))
            self.assertFalse(after_impl.get("user_scope_amendment_pending"))
            revised_spec = {"functional_requirements": [{"id": "FR-1", "text": "Build iOS widget", "provenance": "explicit"}]}
            living_spec.apply_user_scope_amendment(after_impl, revised_spec, summary="Simplify the implementation approach")
            self.assertTrue(any("FR-2" in v for v in living_spec.validate_replan_invariants(
                after_impl["spec"], {"summary": "iOS only", "tasks": [{"title": "iOS"}]}, revised_spec, job=after_impl,
            )))

            # Keyword-containing free text without explicit scope confirmation must NOT waive FR-2.
            with patch.object(job_actions, "run_script", return_value=0):
                rc_kw = job_actions.revise(jpath, "Drop Android widget without confirmed scope", "", "")
            self.assertEqual(rc_kw, 0)
            after_kw = json.loads(jpath.read_text(encoding="utf-8"))
            self.assertFalse(after_kw.get("user_scope_amendment_pending"))

            # Explicit user-authorized scope change (confirmed_scope_ids=["FR-2"]) updates effective baseline for FR-2 only.
            with patch.object(job_actions, "run_script", return_value=0):
                rc = job_actions.revise(
                    jpath, "Drop Android widget and focus on iOS only", "", "",
                    confirmed_scope_ids=["FR-2"],
                )
            self.assertEqual(rc, 0)
            saved = json.loads(jpath.read_text(encoding="utf-8"))
            self.assertTrue(saved.get("user_scope_amendment_pending"))
            living_spec.apply_user_scope_amendment(
                saved, revised_spec,
                summary=saved.get("user_amendment_summary", ""),
                confirmed_violation_ids=saved.get("confirmed_scope_ids"),
            )
            saved.pop("user_scope_amendment_pending", None)
            # Original request remains immutable, while effective baseline excludes waived FR-2.
            self.assertEqual(saved["intent_baseline"]["original_request"], "Build iOS and Android widgets.")
            revised_plan = {
                "summary": "iOS widget only per user revision",
                "tasks": [{"title": "Build iOS widget", "description": "iOS widget renders"}],
                "acceptance_criteria": ["iOS widget renders"],
            }
            self.assertEqual(living_spec.validate_replan_invariants(saved["spec"], revised_plan, revised_spec, job=saved), [])

    def test_8_context_budgeting_cannot_silently_remove_mandatory_intent(self):
        from orchestrator import living_spec
        from orchestrator.scripts import llm

        reqs = [{"id": f"FR-{i}", "text": f"Mandatory requirement number {i}", "provenance": "explicit"} for i in range(1, 16)]
        job = {
            "job_id": "j-budget",
            "raw_input": "Never alter auth tokens without re-signing.",
            "spec": {
                "functional_requirements": reqs,
                "constraints": ["Never log raw tokens"],
            },
        }
        living_spec.ensure_intent_baseline(job)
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
        self.assertIn("FR-15: Mandatory requirement number 15", budgeted)
        self.assertIn("Never log raw tokens", budgeted)
        self.assertIn("intent", meta["retained"])

    def test_9_intent_drift_triggers_bounded_automatic_correction_and_invalidates_stale_approval(self):
        from orchestrator import living_spec, oversight

        job = {
            "job_id": "j-drift",
            "raw_input": "Deliver working CSV exporter.",
            "verification_required": True,
            "spec": {
                "functional_requirements": [{"id": "FR-1", "text": "Deliver working CSV exporter", "provenance": "explicit"}],
                "acceptance_criteria": [{"id": "AC-1", "text": "Exports valid CSV", "provenance": "explicit"}],
            },
            "plan": {"summary": "CSV exporter", "tasks": [{"title": "Export CSV"}]},
        }
        living_spec.ensure_intent_baseline(job)
        oversight.approve(job, "architect", ROOT_DIR, "2026-12-09T00:00:00Z")
        self.assertEqual(oversight.dispatch_block(job, ROOT_DIR), "")

        # Replacing with report-only plan triggers drift detection and stale approval block.
        report_only_plan = {"summary": "Write report", "execution_scope": "report-only", "tasks": [{"title": "Analyze"}]}
        violations = living_spec.validate_replan_invariants(job["spec"], report_only_plan, job["spec"], job=job)
        self.assertTrue(any("simpler deliverable" in v for v in violations), violations)
        job["plan"] = report_only_plan
        self.assertTrue(oversight.dispatch_block(job, ROOT_DIR))

        # Verify new_job.py handles verification=None after breaking out of architect revision loop on drift (no TypeError).
        new_job_src = (ROOT_DIR / "orchestrator" / "scripts" / "new_job.py").read_text(encoding="utf-8")
        self.assertIn("if isinstance(verification, dict):", new_job_src)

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

    def test_11_builder_replan_and_final_check_receive_canonical_intent(self):
        from orchestrator import living_spec
        from orchestrator.scripts import final_check

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parent = {
                "job_id": "j-parent",
                "title": "Build export pipeline",
                "outcome_base": "main",
                "raw_input": "Export all records as CSV without third-party telemetry.",
                "spec": {
                    "functional_requirements": [{"id": "FR-1", "text": "Export all records as CSV", "provenance": "explicit"}],
                    "acceptance_criteria": [{"id": "AC-1", "text": "CSV file contains all rows", "provenance": "explicit"}],
                    "constraints": [{"text": "Do not add third-party telemetry", "provenance": "explicit"}],
                    "non_goals": [{"text": "Do not add Excel export", "provenance": "explicit"}],
                },
                "waived": {"FR-2": {"reason": "User deferred"}},
                "user_intent_amendments": [{"kind": "waive", "summary": "Waived FR-2"}],
            }
            living_spec.ensure_intent_baseline(parent)

            seen_job_payload = {}

            def fake_run(argv, **kwargs):
                jf = Path(argv[argv.index("--job-file") + 1])
                seen_job_payload.update(json.loads(jf.read_text(encoding="utf-8")))
                seen_job_payload["review_outcome"] = {"verdict": "approve", "needs_changes": False}
                jf.write_text(json.dumps(seen_job_payload), encoding="utf-8")
                return type("Res", (), {"returncode": 0, "stderr": ""})()

            with patch.object(final_check, "OUTPUT_DIR", root):
                final_check.review(parent, "abc123", run=fake_run)

            self.assertEqual(seen_job_payload["raw_input"], parent["raw_input"])
            self.assertEqual(seen_job_payload["intent_baseline"]["original_request"], parent["raw_input"])
            self.assertEqual(seen_job_payload["spec"]["constraints"], parent["spec"]["constraints"])
            self.assertEqual(seen_job_payload["spec"]["non_goals"], parent["spec"]["non_goals"])
            self.assertEqual(seen_job_payload["waived"], parent["waived"])
            self.assertEqual(seen_job_payload["user_intent_amendments"], parent["user_intent_amendments"])
            brief_text = (root / "j-parent" / "final_review_brief.md").read_text(encoding="utf-8")
            self.assertIn("Export all records as CSV without third-party telemetry.", brief_text)
            self.assertIn("Do not add third-party telemetry", brief_text)

        # Verify run_builder.py and new_job.py propagate intent_comparison_block to builder and replanning prompts.
        rb_src = (ROOT_DIR / "orchestrator" / "scripts" / "run_builder.py").read_text(encoding="utf-8")
        self.assertIn("intent_context = living_spec.intent_comparison_block(", rb_src)
        nj_src = (ROOT_DIR / "orchestrator" / "scripts" / "new_job.py").read_text(encoding="utf-8")
        self.assertIn("planner_intent_block = living_spec.intent_comparison_block(", nj_src)
        self.assertIn("rev_intent = living_spec.intent_comparison_block(", nj_src)
        self.assertIn("clar_intent = living_spec.intent_comparison_block(", nj_src)

    def test_12_intent_comparison_prioritizes_baseline_and_broader_fallback_and_clarification_prompts(self):
        from orchestrator import living_spec
        from orchestrator.scripts import new_job

        job = {
            "job_id": "j-p12",
            "raw_input": "Build offline sync for iOS.",
            "spec": {
                "functional_requirements": [{"id": "FR-1", "text": "Sync offline queue on reconnect", "provenance": "explicit"}],
                "constraints": [{"text": "Never delete unsynced local records", "provenance": "explicit"}],
            },
        }
        living_spec.ensure_intent_baseline(job)
        living_spec.record_user_intent_amendment(job, kind="clarification", summary="Also support manual retry button")

        block = living_spec.intent_comparison_block(
            raw_input="Simplify retry UX and add manual button",
            spec=job["spec"],
            job=job,
        )
        self.assertIn("Original request (verbatim):\nBuild offline sync for iOS.", block)
        self.assertIn("Subsequent guidance:\nSimplify retry UX and add manual button", block)
        self.assertIn("Approved user scope changes:\n- Also support manual retry button", block)
        self.assertIn("FR-1: Sync offline queue on reconnect", block)
        self.assertIn("Never delete unsynced local records", block)

        # Broader corrective planning fallback path in run_targeted_or_full_correction must include canonical intent.
        seen_prompts: list[str] = []

        def fake_run_llm(model, prompt, **kwargs):
            seen_prompts.append(prompt)
            return json.dumps({
                "summary": "Sync offline queue",
                "tasks": [{"title": "Sync queue", "description": "Sync", "likely_files": ["sync.py"]}],
                "test_cases": [{"title": "Sync test", "covers": ["AC-1"]}],
            }), model, "sess-1"

        new_job.run_targeted_or_full_correction(
            {"summary": "Old plan", "tasks": [{"title": "Old"}]},
            llm_output='{"summary":"Old plan"}',
            tc_problems=[],
            unowned_reqs=[],
            size_reasons=["oversized"],
            slice_problems=[],
            replan_blocks=["Shrink plan to 1 slice."],
            run_llm_fn=fake_run_llm,
            planner="m1",
            actual_planner="m1",
            allowed_models=["m1"],
            job_type="feature",
            active_job_id="j-p12",
            prompt_template="TEMPLATE",
            raw_input_text="Follow-up guidance",
            extra_input="",
            title_input="Sync",
            spec=job["spec"],
            risk_result={},
            strict_plan_check=None,
            job=job,
        )
        self.assertEqual(len(seen_prompts), 1)
        self.assertIn("Original request (verbatim):\nBuild offline sync for iOS.", seen_prompts[0])
        self.assertIn("FR-1: Sync offline queue on reconnect", seen_prompts[0])
        self.assertIn("Never delete unsynced local records", seen_prompts[0])
        self.assertIn("Subsequent guidance:\nFollow-up guidance", seen_prompts[0])

        # Clarification-driven replanning path in new_job.py must also include clar_intent.
        nj_src = (ROOT_DIR / "orchestrator" / "scripts" / "new_job.py").read_text(encoding="utf-8")
        self.assertIn('recursive_input = f"{active_template}\\n\\n{clar_intent}### ORIGINAL REQUEST ###', nj_src)


if __name__ == "__main__":
    unittest.main()
