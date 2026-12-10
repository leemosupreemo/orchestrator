"""A re-plan keeps what was already decided: the approved requirements, the accepted test cases, the current facts.

Reproduces the run that spent four AI calls and ended on "replan invariant violation" without saying which requirement:
the corrective re-plan regenerated the spec, the drift fix regenerated the plan, coverage had to be fixed twice, and a
carried-over assumption contradicted the new one.
"""
import sys
import unittest
from pathlib import Path

from orchestrator import living_spec as ls

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "orchestrator" / "scripts"))


def tc():
    import test_cases
    return test_cases


def job_with(requirements, waived=()):
    return {"job_id": "j", "intent_baseline": {"requirements": requirements, "acceptance_criteria": []},
            "waived": {rid: {"by": "user"} for rid in waived}}


R1 = {"id": "R-1", "text": "Working NPCs spawn in the zone from the local spawn dump", "provenance": "explicit"}
R2 = {"id": "R-2", "text": "Textures render without missing materials in the zone", "provenance": "explicit"}


class ApprovedRequirementsTests(unittest.TestCase):
    def test_a_dropped_or_reworded_requirement_goes_back_to_its_approved_text(self):
        spec = {"functional_requirements": [{"id": "R-2", "text": "Document that textures are not delivered"}]}
        lines = ls.restore_canonical_requirements(spec, job_with([R1, R2]))
        texts = {r["id"]: r["text"] for r in spec["functional_requirements"]}
        self.assertEqual(texts["R-1"], R1["text"])
        self.assertEqual(texts["R-2"], R2["text"])
        self.assertEqual(spec["restored_requirement_ids"], ["R-1", "R-2"])
        self.assertIn("Approved: 'Working NPCs spawn", lines[0] + lines[1])
        self.assertIn("Re-planned as: 'Document that textures are not delivered'", " ".join(lines))

    def test_a_waived_requirement_and_one_that_is_intact_are_left_alone(self):
        spec = {"functional_requirements": [dict(R2)]}
        self.assertEqual(ls.restore_canonical_requirements(spec, job_with([R1, R2], waived=["R-1"])), [])
        self.assertEqual(spec["functional_requirements"], [R2])
        self.assertEqual(ls.restore_canonical_requirements({}, {"job_id": "no baseline"}), [])

    def test_restoring_the_text_does_not_excuse_a_plan_that_does_not_deliver_it(self):
        job = job_with([R1, R2])
        spec = {"functional_requirements": []}
        ls.restore_canonical_requirements(spec, job)
        documenting = {"summary": "Document why NPCs are not delivered", "tasks": [{"title": "Write the report", "description": "Document"}]}
        found = ls.validate_replan_invariants(None, documenting, spec, job=job)
        self.assertTrue(any("R-1 is not delivered by the revised plan" in v and R1["text"] in v for v in found), found)
        delivering = {"summary": "Working NPCs spawn in the zone from the local spawn dump; textures render without missing materials in the zone",
                      "tasks": [{"title": "Spawn NPCs in the zone", "description": "Textures render without missing materials in the zone"}]}
        self.assertEqual(ls.validate_replan_invariants(None, delivering, spec, job=job), [])

    def test_a_violation_names_the_requirement_with_its_approved_text_and_the_proposed_one(self):
        job = job_with([{"id": "R-1", "text": "Keep the legacy 2019 texture set", "provenance": "explicit"}])
        spec = {"functional_requirements": [{"id": "R-1", "text": "Remove the legacy 2019 texture set"}]}
        found = ls.validate_replan_invariants(None, {"summary": "x", "tasks": []}, spec, job=job)
        weakened = next(v for v in found if "weakened" in v)
        self.assertIn("R-1", weakened)
        self.assertIn("Approved: 'Keep the legacy 2019 texture set'", weakened)
        self.assertIn("Proposed: 'Remove the legacy 2019 texture set'", weakened)


class ViolationKindTests(unittest.TestCase):
    """Drift, a feasibility limit and a scope reduction are different problems and are handled differently."""

    BLOCKED = {"verification": {"status": "concerns", "findings": [
        {"id": "E-1", "kind": "external_prerequisite", "summary": "The local spawn dump for the zone is needed so NPCs spawn"}]}}
    DROPPED = "Approved requirement R-1 was dropped during replanning: 'Working NPCs spawn in the zone from the local spawn dump'"

    def test_each_violation_is_one_of_three_kinds(self):
        reduced = "Revised plan substitutes a simpler deliverable (report-only) instead of delivering the requested outcome."
        self.assertEqual(ls.classify_replan_violation(reduced, {}), "scope")
        self.assertEqual(ls.classify_replan_violation("Requirement R-3 was deferred without an assigned part or approved reason.", {}), "scope")
        self.assertEqual(ls.classify_replan_violation(self.DROPPED, {}), "drift")
        self.assertEqual(ls.classify_replan_violation(self.DROPPED, self.BLOCKED), "feasibility")      # the dump it needs is unresolved
        other = "Approved requirement R-2 was dropped during replanning: 'Textures render without missing materials'"
        self.assertEqual(ls.classify_replan_violation(other, self.BLOCKED), "drift")                     # an unrelated prerequisite is no excuse

    def test_a_confirmed_prerequisite_no_longer_excuses_a_dropped_requirement(self):
        job = {**self.BLOCKED, "confirmed_prerequisites": ["E-1"]}
        self.assertEqual(ls.classify_replan_violation(self.DROPPED, job), "drift")

    def test_the_stop_message_says_what_each_kind_needs_and_never_offers_to_reduce_a_blocked_requirement(self):
        msg = ls.replan_stop_message([self.DROPPED], self.BLOCKED)
        self.assertTrue(msg.startswith("Mid-execution replan cannot silently alter approved product requirements:"))
        self.assertIn("Blocked, not dropped", msg)
        self.assertIn("The local spawn dump for the zone is needed", msg)
        self.assertNotIn("Confirm whether to change these requirements", msg)
        scope = ls.replan_stop_message(["Revised plan substitutes a simpler deliverable (report-only) instead of delivering the requested outcome."], {})
        self.assertIn("Confirm whether to change these requirements or keep the original acceptance criteria.", scope)
        self.assertIn("Retry planning", ls.replan_stop_message([self.DROPPED], {}))

    def test_the_job_page_names_what_a_blocked_requirement_waits_on(self):
        from orchestrator.web import server
        job = {"job_id": "j", "status": "human-needed", "title": "T", "human_clarification_question": "x", "clarification_asker": "planner",
               **self.BLOCKED, "plan": {"tasks": [], "replan_violations": [self.DROPPED]}}
        self.assertIn("The local spawn dump for the zone is needed", server.job_state(job, active_run=None)["reason"])


class CorrectiveReplanTests(unittest.TestCase):
    """Only Orchestrator's own correction keeps the approved spec: the flag travels from the page to new_job."""

    def test_the_flag_goes_from_the_page_to_the_replan_only_for_a_system_correction(self):
        from unittest import mock
        from orchestrator.web import server
        with mock.patch.object(server, "_job_path", return_value=Path("/tmp/none/j-1.json")):
            argv = server.build_revise({"job": "j-1", "change": "Address all review findings", "corrective": True}, ROOT)
            self.assertIn("--corrective", argv)
            self.assertNotIn("--corrective", server.build_revise({"job": "j-1", "change": "Add a retry button"}, ROOT))
        # Resume / Retry planning / Fix plan are Orchestrator's own words
        job = {"job_id": "j-1", "status": "human-needed", "verification": {"status": "concerns", "comments": "Tighten.",
                                                                             "findings": [{"id": "F", "kind": "technical_deficiency", "summary": "x"}]},
               "paused_by_user": {"at": 1.0, "run_id": "r", "action": "revise"}}
        action, params = server._resolve_interrupted_resume(job)
        self.assertEqual((action, params.get("corrective")), ("revise", True))

    def test_job_actions_passes_it_on_and_the_review_driven_replan_is_corrective(self):
        from unittest import mock
        from orchestrator.scripts import job_actions
        calls = []
        with mock.patch.object(job_actions, "run_script", side_effect=lambda name, args: calls.append(args) or 1), \
             mock.patch.object(job_actions, "read_json", return_value={"job_id": "j", "type": "feature-plan"}):
            job_actions.revise(Path("/tmp/none/j.json"), "Address all review findings", "", "", corrective=True)
            job_actions.revise(Path("/tmp/none/j.json"), "Add a retry button", "", "")
        self.assertIn("--corrective", calls[0])
        self.assertNotIn("--corrective", calls[1])


class AssumptionTests(unittest.TestCase):
    def merge(self, plan_assumptions, spec_assumptions):
        plan = {"assumptions": plan_assumptions}
        ls.merge_spec_into_plan(plan, {"assumptions": spec_assumptions}, {})
        return plan

    def test_a_carried_over_assumption_that_the_plan_contradicts_is_superseded_and_recorded(self):
        plan = self.merge(["The local spawn dump exists."], ["The local spawn dump is absent.", "Unity 2022 is the editor."])
        self.assertEqual(plan["assumptions"], ["The local spawn dump exists.", "Unity 2022 is the editor."])
        self.assertEqual(plan["superseded_assumptions"], ["The local spawn dump is absent."])

    def test_assumptions_about_different_things_or_that_agree_are_all_kept(self):
        plan = self.merge(["The build tool is installed."], ["The local spawn dump is absent.", "The build tool is installed."])
        self.assertEqual(sorted(plan["assumptions"]), ["The build tool is installed.", "The local spawn dump is absent."])
        self.assertNotIn("superseded_assumptions", plan)


class AcceptedTestCasesTests(unittest.TestCase):
    PREVIOUS = {"acceptance_criteria": ["Stale claims are removed from the record", "Counts are marked unverified"],
                "test_cases": [{"title": "Stale claims removed", "covers": ["Stale claims are removed from the record"], "tests": ["t1"]},
                               {"title": "Counts unverified", "covers": ["Counts are marked unverified"], "tests": ["t2"]}]}

    def test_cases_a_revision_lost_come_back_when_their_criterion_is_still_uncovered(self):
        revised = {"acceptance_criteria": ["Stale claims are removed from the record", "Counts are marked unverified"],
                   "test_cases": [{"title": "Counts unverified", "covers": ["Counts are marked unverified"], "tests": ["t2"]}]}
        self.assertEqual(tc().carry_over_cases(self.PREVIOUS, revised), ["Stale claims removed"])
        self.assertEqual(tc().uncovered_criteria(revised), [])

    def test_a_case_whose_criterion_was_changed_on_purpose_stays_gone_and_nothing_is_duplicated(self):
        revised = {"acceptance_criteria": ["Counts are marked unverified"],
                   "test_cases": [{"title": "Counts unverified", "covers": ["Counts are marked unverified"], "tests": ["t2"]}]}
        self.assertEqual(tc().carry_over_cases(self.PREVIOUS, revised), [])
        self.assertEqual(len(revised["test_cases"]), 1)
        self.assertEqual(tc().carry_over_cases(None, revised), [])


class RunLogTests(unittest.TestCase):
    def test_the_run_log_lists_each_requirement_the_re_plan_would_change(self):
        import io
        from contextlib import redirect_stdout
        import new_job
        out = io.StringIO()
        with redirect_stdout(out):
            new_job.report_replan_violations(["Approved requirement R-1 was dropped during replanning: 'X'"], restored=["R-1: put back"])
        text = out.getvalue()
        self.assertIn("Requirement R-1: put back", text)
        self.assertIn("The re-plan would change approved requirements (1)", text)
        self.assertIn("Approved requirement R-1 was dropped during replanning: 'X'", text)


if __name__ == "__main__":
    unittest.main()
