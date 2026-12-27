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

    def test_a_requirement_put_back_can_be_planned_from_again(self):
        spec = {"title": "Zone", "functional_requirements": []}
        ls.restore_canonical_requirements(spec, job_with([R1]))
        self.assertEqual(spec["functional_requirements"], [{**R1, "source": "approved_requirement"}])
        self.assertIn(f"- R-1 [explicit] {R1['text']} (source: approved_requirement)", ls.pass_b_context(spec, {}))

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

    def blocked(self, ids=("R-1",), summary="The local spawn dump for the zone is needed so NPCs spawn", **extra):
        return {"verification": {"status": "concerns", "findings": [
            {"id": "E-1", "kind": "external_prerequisite", "summary": summary, "requirement_ids": list(ids)}]}, **extra}

    DROPPED = "Approved requirement R-1 was dropped during replanning: 'Working NPCs spawn in the zone from the local spawn dump'"
    OTHER = "Approved requirement R-2 was dropped during replanning: 'Textures render without missing materials in the zone'"
    REDUCED = "Revised plan substitutes a simpler deliverable (report-only) instead of delivering the requested outcome. Approved scope: R-3."

    def kinds(self, violations, job):
        return [i["kind"] for i in ls.describe_replan_stop(violations, job)["items"]]

    def test_each_violation_is_one_of_three_kinds(self):
        self.assertEqual(self.kinds([self.REDUCED], {}), ["scope"])
        self.assertEqual(self.kinds(["Requirement R-3 was deferred without an assigned part or approved reason."], {}), ["scope"])
        self.assertEqual(self.kinds([self.DROPPED], {}), ["drift"])
        self.assertEqual(self.kinds([self.DROPPED, self.OTHER], self.blocked()), ["feasibility", "drift"])   # only the one it names

    def test_a_prerequisite_that_only_shares_words_never_blocks_a_requirement(self):
        # R-2 is about the same zone and mentions "spawn"/"dump"-ish words, but the review tied the blocker to R-1 alone
        stop = ls.describe_replan_stop([self.OTHER], self.blocked(summary="The local spawn dump for the zone textures is needed"))
        item = stop["items"][0]
        self.assertEqual(item["kind"], "drift")
        self.assertEqual([w["id"] for w in item["suggested"]], ["E-1"])        # offered as a hint, decides nothing
        self.assertIn("may be related", ls.replan_stop_message(stop))
        # naming no requirement at all is not an association either
        self.assertEqual(self.kinds([self.DROPPED], self.blocked(ids=())), ["drift"])
        # an id stated in the finding's own text is
        self.assertEqual(self.kinds([self.DROPPED], self.blocked(ids=(), summary="R-1 needs the local spawn dump")), ["feasibility"])

    def test_a_resolved_prerequisite_turns_a_blocked_requirement_back_into_plan_work(self):
        job = {**self.blocked(), "replan_stop": ls.describe_replan_stop([self.DROPPED], self.blocked())}
        self.assertEqual(ls.replan_stop_action(job), "prerequisite")
        job["confirmed_prerequisites"] = ["E-1"]
        self.assertEqual(ls.replan_stop_action(job), "correction")

    def test_what_a_stop_needs_decides_the_action(self):
        def action(violations, job):
            return ls.replan_stop_action({**job, "replan_stop": ls.describe_replan_stop(violations, job)})
        self.assertEqual(action([self.DROPPED], {}), "correction")
        self.assertEqual(action([self.DROPPED], self.blocked()), "prerequisite")
        self.assertEqual(action([self.DROPPED, self.REDUCED], self.blocked()), "decision")   # only a scope change is the person's
        self.assertEqual(ls.replan_stop_action({}), "")
        # a job saved before the stop was structured is read the same way
        self.assertEqual(ls.replan_stop_action({"plan": {"replan_violations": [self.DROPPED]}}), "correction")

    def test_the_stop_message_says_what_each_kind_needs_and_never_offers_to_reduce_a_blocked_requirement(self):
        msg = ls.replan_stop_message(ls.describe_replan_stop([self.DROPPED], self.blocked()))
        self.assertTrue(msg.startswith("Mid-execution replan cannot silently alter approved product requirements:"))
        self.assertIn("Blocked, not dropped", msg)
        self.assertIn("The local spawn dump for the zone is needed", msg)
        self.assertNotIn("Confirm whether to change these requirements", msg)
        scope = ls.replan_stop_message(ls.describe_replan_stop([self.REDUCED], {}))
        self.assertIn("Confirm whether to change these requirements or keep the original acceptance criteria.", scope)
        self.assertIn("Retry planning", ls.replan_stop_message(ls.describe_replan_stop([self.DROPPED], {})))

    def test_the_job_page_has_a_state_for_each_kind_and_asks_only_for_a_decision(self):
        from orchestrator.web import server
        base = {"job_id": "j", "status": "human-needed", "title": "T", "human_clarification_question": "x", "clarification_asker": "planner",
                "plan": {"tasks": [{"title": "A"}]}}
        drift = {**base, "replan_stop": ls.describe_replan_stop([self.DROPPED], {})}
        card = server.job_state(drift, active_run=None)
        self.assertEqual((card["label"], card["next"]["action"], card["next"]["label"]), ("Plan needs correction", "revise", "Retry planning"))
        self.assertEqual(card.get("issues", []), [])                       # its explanation isn't also listed as an unresolved decision
        scope = {**base, "replan_stop": ls.describe_replan_stop([self.REDUCED], {})}
        card = server.job_state(scope, active_run=None)
        self.assertEqual((card["label"], card["next"]["action"]), ("Decision needed", "answer"))
        self.assertEqual([i["title"] for i in card["issues"]], ["Clarification needed"])   # a real decision keeps its detail
        blocked = {**base, **self.blocked()}
        blocked["replan_stop"] = ls.describe_replan_stop([self.DROPPED], blocked)
        self.assertIn("The local spawn dump for the zone is needed", server.job_state(blocked, active_run=None)["reason"])


class DeferralCheckTests(unittest.TestCase):
    """A requirement is deferred only when a deferred entry says so by id: words are not ownership, ids are matched whole, and a
    requirement the plan builds is not deferred. (The CamelotHills run failed on false positives from this check.)"""

    BASELINE = {"requirements": [
        {"id": "R-1", "text": "State explicitly that the original request cannot be proven with current evidence"},
        {"id": "R-3", "text": "Rewrite the CamelotHills acceptance document so every texture and NPC claim matches fresh verify output"},
        {"id": "R-9", "text": "Add a build-integrity test proving texture assets fail closed when a converted texture is a symlink"},
        {"id": "R-10", "text": "Record fresh verify_zone output artifacts only"},
        {"id": "R-11", "text": "Publish the spawn database summary"}]}

    def job(self, **extra):
        return {"intent_baseline": self.BASELINE, **extra}

    def violations(self, plan, job=None):
        return ls.validate_replan_invariants(None, plan, None, job=job or self.job())

    def test_the_planners_own_not_these_clause_is_not_a_deferral(self):
        # verbatim from the CamelotHills plan: two entries that say they are NOT these requirements
        plan = {"tasks": [{"title": "Correct CamelotHills evidence"}], "deferred": [
            "Regenerate missing CamelotHills converted textures after an authorized local client source is provided (blocked follow-up; not R-1/R-3/R-8/R-9).",
            "Collect private spawn dump/runtime/device NPC placement evidence and rerun full zone acceptance (blocked follow-up; not R-1/R-3/R-8/R-9)."]}
        self.assertEqual(self.violations(plan), [])
        self.assertEqual({f["status"] for f in ls.deferral_findings(plan, self.job())} - {"possible"}, set())

    def test_unrelated_requirements_that_share_terminology_are_not_deferred(self):
        plan = {"tasks": [], "deferred": ["Verify converted texture symlink behavior for CamelotHills texture assets after the client source arrives"]}
        self.assertEqual(self.violations(plan), [])
        possible = [f for f in ls.deferral_findings(plan, self.job()) if f["status"] == "possible"]
        self.assertTrue(possible and all(len(f["words"]) >= 2 for f in possible))     # logged as a possible link, decides nothing

    def test_an_id_is_matched_whole(self):
        for entry in ("Defer R-10 and R-11 until the spawn database is ready", "Defer FR-1 for later", "Revisit R-100 next quarter"):
            with self.subTest(entry=entry):
                found = {v.split()[1] for v in self.violations({"tasks": [], "deferred": [entry]})}
                self.assertNotIn("R-1", found)
        self.assertEqual({v.split()[1] for v in self.violations({"tasks": [], "deferred": ["Defer R-10 and R-11 until later"]})},
                         {"R-10", "R-11"})

    def test_a_requirement_deferred_without_authorization_is_still_blocked_and_the_entry_is_named(self):
        plan = {"tasks": [{"title": "Something else"}], "deferred": ["Document the CamelotHills findings later (R-3)"]}
        (violation,) = self.violations(plan)
        self.assertIn("Requirement R-3 was deferred without an assigned part or approved reason.", violation)
        self.assertIn("Deferred entry [0]", violation)
        self.assertIn("Document the CamelotHills findings later (R-3)", violation)       # the exact field to fix
        self.assertEqual(self.violations(plan, self.job(waived={"R-3": {"by": "user"}})), [])   # an approved reason clears it

    def test_a_stale_inherited_deferral_loses_to_the_current_task_assignment(self):
        spec = {"deferred": ["Verify R-9 symlink behavior later", "Publish the dashboard later"], "assumptions": [], "constraints": []}
        plan = {"tasks": [{"title": "Symlink fail-closed test", "description": "Delivers R-9"}]}
        ls.merge_spec_into_plan(plan, spec, {})
        self.assertEqual(plan["deferred"], ["Publish the dashboard later"])
        self.assertEqual(plan["reconciled_deferrals"], ["Verify R-9 symlink behavior later"])
        # a deferral the plan itself wrote for something it also builds is not a violation either: the plan builds it
        both = {"tasks": [{"title": "Build R-9 test"}], "deferred": ["R-9 follow-up polish"]}
        self.assertEqual(self.violations(both), [])
        self.assertEqual([f["status"] for f in ls.deferral_findings(both, self.job()) if f["requirement_id"] == "R-9"], ["assigned"])

    def test_a_requirement_waiting_on_an_external_asset_stays_required(self):
        job = self.job(verification={"status": "concerns", "findings": [
            {"id": "E-1", "kind": "external_prerequisite", "summary": "An authorized local client source is needed", "requirement_ids": ["R-9"]}]})
        plan = {"tasks": [], "deferred": ["Run the symlink test once the client source is provided (R-9)"]}
        stop = ls.describe_replan_stop(self.violations(plan, job), job)
        self.assertEqual([(i["requirement_ids"], i["kind"]) for i in stop["items"]], [(["R-9"], "feasibility")])
        self.assertEqual(ls.replan_stop_action({**job, "replan_stop": stop}), "prerequisite")   # kept, blocked, named: never dropped

    def test_the_same_finding_is_reported_once(self):
        plan = {"tasks": [], "deferred": ["Defer R-3 for now", "Also defer R-3 until the docs land", "R-3 and R-9 wait"]}
        violations = self.violations(plan)
        self.assertEqual(sorted(v.split()[1] for v in violations), ["R-3", "R-9"])
        self.assertEqual(len(violations), len(set(violations)))
        self.assertEqual(len(self.violations(plan) + self.violations(plan)), 4)

    def test_a_set_aside_candidate_can_be_replayed_without_an_ai_call(self):
        candidate = {"tasks": [{"title": "T"}], "deferred": ["Collect evidence (blocked follow-up; not R-1/R-3)."]}
        old = ["Requirement R-1 was deferred without an assigned part or approved reason."] * 2
        job = self.job(rejected_candidates=[{"at": "2026-12-10T18:46:06", "violations": old, "plan": candidate}])
        replay = ls.replay_rejected_candidate(job)
        self.assertEqual((replay["would_pass"], replay["violations"], len(replay["candidate"]["recorded_violations"])), (True, [], 2))
        job["rejected_candidates"][0]["plan"] = {"tasks": [], "deferred": ["Defer R-3 for now"]}
        self.assertFalse(ls.replay_rejected_candidate(job)["would_pass"])
        self.assertIsNone(ls.replay_rejected_candidate({})["candidate"])

    def test_a_stop_recorded_by_the_old_check_is_plan_work_not_a_decision_once_its_candidate_passes(self):
        from orchestrator.web import server
        candidate = {"tasks": [{"title": "T"}], "deferred": ["Collect evidence (blocked follow-up; not R-1/R-3)."]}
        wrong = ["Requirement R-1 was deferred without an assigned part or approved reason."]
        job = self.job(job_id="j", status="human-needed", title="T", human_clarification_question="Mid-execution replan ...",
                       clarification_asker="planner", plan={"tasks": [{"title": "A"}]},
                       replan_stop=ls.describe_replan_stop(wrong, {}),
                       rejected_candidates=[{"at": "t", "violations": wrong, "plan": candidate}])
        self.assertEqual(ls.describe_replan_stop(wrong, {})["items"][0]["kind"], "scope")        # what the old check recorded
        self.assertEqual(ls.replan_stop_action(job), "correction")
        self.assertTrue(ls.replan_stop(job)["superseded"])
        card = server.job_state(job, active_run=None)
        self.assertEqual((card["label"], card["next"]["action"], card["next"]["label"]), ("Plan needs correction", "revise", "Retry planning"))
        self.assertTrue(card["next"]["params"]["corrective"])
        self.assertNotIn("R-1", card["next"]["params"]["change"])                  # the planner isn't sent the wrong finding
        from orchestrator import architect_recovery
        self.assertTrue(architect_recovery.review_feedback_only(job))                 # and it is no question for the person
        # a candidate that still fails keeps its decision: nothing is superseded
        job["rejected_candidates"][0]["plan"] = {"tasks": [], "deferred": ["Defer R-1 for now"]}
        self.assertEqual(ls.replan_stop_action(job), "decision")
        self.assertNotIn("superseded", ls.replan_stop(job))

    def test_the_replay_command_reports_and_changes_nothing(self):
        import io, json, tempfile
        from contextlib import redirect_stdout
        from orchestrator.scripts import job_actions
        job = self.job(job_id="j", rejected_candidates=[{"at": "t", "violations": ["x"], "plan": {"tasks": [], "deferred": ["Defer R-3 for now"]}}])
        path = Path(tempfile.mkdtemp()) / "j.json"
        path.write_text(json.dumps(job))
        before = path.read_text()
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(job_actions.replay_candidate(path), 0)
        self.assertIn("deferred[0]: Defer R-3 for now", out.getvalue())
        self.assertIn("1 violation(s)", out.getvalue())
        self.assertEqual(path.read_text(), before)


class StopRecordTests(unittest.TestCase):
    """A stop is recorded once, read from one place, and keeps the job from starting."""

    def test_the_review_names_the_requirements_a_prerequisite_blocks_and_only_valid_ids_are_kept(self):
        import new_job
        out = new_job.normalize_verification({"status": "concerns", "comments": "c", "findings": [
            {"id": "E-1", "kind": "external_prerequisite", "summary": "The dump is needed", "requirement_ids": ["R-1", "not an id", "FR-2"]},
            {"id": "T-1", "kind": "technical_deficiency", "summary": "Tighten the tests", "requirement_ids": ["R-9"]}]}, "m")
        by_id = {f["id"]: f for f in out["findings"]}
        self.assertEqual(by_id["E-1"]["requirement_ids"], ["R-1", "FR-2"])
        self.assertNotIn("requirement_ids", by_id["T-1"])             # only a prerequisite says what it blocks

    def test_nothing_starts_while_a_replan_is_waiting_on_a_decision_or_a_correction(self):
        from orchestrator import oversight
        self.assertEqual(oversight.dispatch_block({"status": "planned", "plan": {"tasks": [{"title": "A"}]}}), "")
        held = oversight.dispatch_block({"status": "human-needed", "plan": {"tasks": [{"title": "A"}]},
                                         "replan_stop": ls.describe_replan_stop(["Approved requirement R-1 was dropped: 'x'"], {})})
        self.assertIn("approved requirements", held)

    def test_a_job_saved_with_a_stop_syncs_it_to_the_other_computers(self):
        from orchestrator import job_sync
        self.assertIn("replan_stop", job_sync.EXTRA_JOB_FIELDS)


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
