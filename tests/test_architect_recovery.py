"""YOLO plan-gate recovery: the Senior Architect's correctable concerns are corrected without the person.

Reproduces the run that stopped for planning in YOLO: two architect reviews, each with correctable concerns about acceptance
criteria. Only the model calls are faked; the correction budget, the progress measure and the finding identities are the real
ones (common, new_job).
"""
import json
import sys
import unittest
from pathlib import Path

from orchestrator import architect_recovery as ar

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "orchestrator" / "scripts"))


def scripts():
    """common and new_job, imported when a test runs (not at collection): they read the project's config as they load, and
    other suites expect to be the ones to load them."""
    import common
    import new_job
    return common, new_job


def finding(fid, summary, kind="technical_deficiency"):
    return {"id": fid, "kind": kind, "summary": summary}


def review(status="concerns", findings=(), resolved=(), comments="Core direction is right."):
    return {"status": status, "comments": comments, "findings": list(findings), "suggested_additions": [], "risks_identified": [],
            **({"resolved_findings": list(resolved)} if resolved else {}), "verifier_model": "fake"}


STALE = finding("F-1", "Task 2 acceptance criteria miss stale claims in the CamelotHills record.")
UNBACKED = finding("F-2", "Task 2 acceptance criteria miss unbacked claims about the texture gate.")


class Harness:
    """The model calls of one planning run, scripted: reviews[i] is the architect's i-th review, revisions[i] the outcome of
    the i-th revision."""

    def __init__(self, reviews, revisions=None):
        self.reviews, self.revisions = list(reviews), list(revisions or [])
        self.budget, self.verified, self.revised = {}, [], []

    def verify(self, round_no, prior):
        self.verified.append(round_no)
        return {**self.reviews[len(self.verified) - 1], "round": round_no}

    def revise(self, found, strategy):
        self.revised.append((strategy, [f["summary"] for f in found["findings"]]))
        return self.revisions[len(self.revised) - 1] if len(self.revised) <= len(self.revisions) else "changed"

    def run(self, first_review, **kw):
        common, new_job = scripts()
        return ar.recover(
            {**first_review, "round": 1}, 1, budget=self.budget, verify=self.verify, revise=self.revise,
            material_keys=new_job.architect_material_keys, progress=new_job.evaluate_architect_revision_progress,
            can_attempt=common.can_attempt_correction, start_attempt=common.start_correction_attempt, **kw)


class RegressionTests(unittest.TestCase):
    def test_two_reviews_with_correctable_concerns_do_not_immediately_stop_a_yolo_job(self):
        """The reported run: review 1 and review 2 both have correctable concerns, and the revision between them made no
        measurable progress. YOLO used to stop for the person there; it now changes its approach and tries once more."""
        h = Harness([review("concerns", [STALE, finding("F-3", "Task 2 still gives no way to check the record is evidence-true.")]),
                     review("approved", resolved=["F-1: criterion added", "F-3: criterion added"])])
        out = h.run(review(findings=[STALE, UNBACKED]))
        self.assertEqual(out["verification"]["status"], "approved")
        self.assertEqual(out["stopped"], "")
        self.assertEqual(h.verified, [2, 3])                        # a third review happened without the person
        self.assertEqual([s for s, _ in h.revised], ["full", "targeted"])  # and the second revision used a different approach

    def test_a_job_whose_corrections_went_on_the_file_check_gets_them_back(self):
        common, _ = scripts()
        gap = "Plan references stale path 'gitignore' without observed inspection of its replacement."
        h = Harness([review("approved")])
        common.start_correction_attempt(h.budget, kind="replan", blocking_ids=[gap])          # as planning used to
        common.record_correction_iteration(h.budget, kind="replan", blocking_ids=[gap])
        self.assertFalse(common.can_attempt_correction(h.budget, kind="replan")[0])
        self.assertEqual(common.refund_file_check_corrections(h.budget), 1)
        self.assertEqual(common.refund_file_check_corrections(h.budget), 0, "once")
        self.assertEqual(h.run(review(findings=[STALE]))["verification"]["status"], "approved")
        self.assertEqual(h.budget["correction_budget"]["total_attempts"], 1)

    def test_only_the_file_checks_corrections_are_given_back(self):
        common, _ = scripts()
        real: dict = {}
        common.start_correction_attempt(real, kind="replan", blocking_ids=["ties"])
        common.record_correction_iteration(real, kind="replan", blocking_ids=["ties"])
        before = json.dumps(real, sort_keys=True)
        self.assertEqual(common.refund_file_check_corrections(real), 0)
        self.assertEqual(json.dumps(real, sort_keys=True), before)
        under_way: dict = {}
        common.start_correction_attempt(under_way, kind="replan", blocking_ids=["Shared module 'a.py' has 2 callers"])
        self.assertEqual(common.refund_file_check_corrections(under_way), 0, "one under way is left alone")
        self.assertEqual(common.refund_file_check_corrections({}), 0)

    def test_a_plan_still_being_corrected_gets_no_second_allowance(self):
        common, _ = scripts()
        spent = lambda kind, **extra: {"correction_budget": {"total_attempts": 2, "history": [{"kind": kind, "progressed": False}], **extra}}  # noqa: E731
        waiting = spent("implementation", active_attempt={"kind": "replan", "stages": ["replan"]})
        for job, settled, opens in ((spent("implementation"), False, True), (spent("replan"), False, False), (spent("replan"), True, True), (waiting, True, False), ({}, True, False)):
            before = json.dumps(job, sort_keys=True)
            self.assertEqual(common.open_planning_allowance(job, settled=settled), opens, before)
            if opens:
                self.assertEqual(common.can_attempt_correction(job, kind="replan"), (True, "initial_correction"))
                self.assertFalse(common.open_planning_allowance(job, settled=settled), "not twice")
            else:
                self.assertEqual(job.get("correction_budget", {}).get("total_attempts"), json.loads(before).get("correction_budget", {}).get("total_attempts"))
            common.close_planning_allowance(job)
            if job:
                self.assertEqual(job["correction_budget"]["total_attempts"], 2)

    def test_only_what_the_code_review_can_settle_is_left_to_it(self):
        check, build = {"title": "Verify the game passes all checks"}, {"title": "Verify and fix the score"}
        self.assertTrue(ar.only_checks_left({"tasks": [{"title": "Build it"}, check]}, 1))
        for tasks, finished in (([check], 0), ([{"title": "Build it"}], 1), ([{"title": "a"}, check, build], 1), ([{"title": "a"}, {**check, "new_files": ["x.py"]}], 1)):
            self.assertFalse(ar.only_checks_left({"tasks": tasks}, finished), tasks)
        self.assertEqual((ar.leave_to_final_check(review(findings=[STALE])) or {})["builder_notes"], [STALE["summary"]])
        for kept in (review("rejected", [STALE]), review(findings=[STALE, finding("D", "Which one?", "human_decision")]),
                     review(findings=[STALE, finding("E", "Needs a key.", "external_prerequisite")]), review(comments="Something is off.")):
            self.assertIsNone(ar.leave_to_final_check(kept))

    def test_the_file_checks_wording_is_the_one_that_is_recognised(self):
        """`refund_file_check_corrections` knows a file check's finding by its wording, so the two have to agree."""
        import inspect
        import re
        common, _ = scripts()
        from orchestrator import living_spec
        said = re.findall(r'"((?:Plan references|Referenced path|Existing candidate|Shared module)[^"]*)', inspect.getsource(living_spec.grounding_gaps).replace('f"', '"'))
        self.assertEqual(len(said), 4, said)
        self.assertTrue(all(common._FILE_CHECK_FINDING.match(t) for t in said), said)

    def test_the_second_attempt_is_a_focused_edit_not_the_same_prompt_again(self):
        h = Harness([review("concerns", [STALE]), review("approved")])
        h.run(review(findings=[STALE, UNBACKED]))
        self.assertEqual([s for s, _ in h.revised], ["full", "targeted"])
        self.assertEqual(h.revised[0][1], [STALE["summary"], UNBACKED["summary"]])
        self.assertEqual(h.revised[1][1], [STALE["summary"]])       # only what is still unresolved

    def test_progress_earns_another_attempt_within_the_same_approach(self):
        h = Harness([review("concerns", [STALE], resolved=["F-2: fixed"]), review("approved")])
        out = h.run(review(findings=[STALE, UNBACKED]))
        self.assertEqual([s for s, _ in h.revised], ["full", "full"])
        self.assertTrue(out["attempts"][0]["progressed"])
        self.assertEqual(out["verification"]["status"], "approved")

    def test_third_revision_requires_progress_and_never_grants_a_fourth(self):
        third = finding("F-3", "Task 3 misses a validation test.")
        fourth = finding("F-4", "Task 4 misses a regression test.")
        h = Harness([review(findings=[STALE, UNBACKED, third], resolved=["F-4: fixed"]),
                     review(findings=[STALE, UNBACKED], resolved=["F-3: fixed"]),
                     review(findings=[STALE], resolved=["F-2: fixed"])])
        out = h.run(review(findings=[STALE, UNBACKED, third, fourth]))
        self.assertEqual(len(h.revised), 3)
        self.assertEqual(out["stopped"], ar.STOPPED_EXHAUSTED)

    def test_approval_on_last_allowed_review_is_accepted(self):
        third = finding("F-3", "Task 3 misses a validation test.")
        h = Harness([review(findings=[STALE, UNBACKED], resolved=["F-3: fixed"]),
                     review(findings=[STALE], resolved=["F-2: fixed"]),
                     review("approved", resolved=["F-1: fixed"])])
        out = h.run(review(findings=[STALE, UNBACKED, third]))
        self.assertEqual(h.verified, [2, 3, 4])
        self.assertEqual(out["verification"]["status"], "approved")
        self.assertFalse(out["stopped"])

    def test_it_is_bounded_and_then_explains_itself(self):
        h = Harness([review("concerns", [STALE]), review("concerns", [STALE])])
        out = h.run(review(findings=[STALE]))
        self.assertEqual(len(h.revised), 2)                         # one revision, one change of approach: never an endless loop
        self.assertEqual(out["round"], 3)  # stop after a stalled pivot even with a round left
        self.assertEqual(out["stopped"], ar.STOPPED_EXHAUSTED)
        text = ar.explain_stop(out)
        self.assertIn("Plan couldn't pass review", text)
        self.assertIn("revised the plan 2 times", text)
        self.assertIn("a focused edit of only what was still unresolved", text)
        self.assertIn(STALE["summary"], text)                       # what remains, in the architect's words
        self.assertIn("Retry planning, or Approve to build this plan as it is", text)  # the action

    def test_approve_is_offered_only_when_it_would_build(self):
        """After one review Approve is another revision (job_actions.approve), so the message doesn't promise a build."""
        stopped = {"verification": review(findings=[STALE]), "attempts": [], "stopped": ar.STOPPED_BUDGET}
        self.assertNotIn("Approve", ar.explain_stop({**stopped, "round": 1}))
        self.assertIn("Approve to build this plan as it is", ar.explain_stop({**stopped, "round": 2}))

    def test_a_genuine_decision_stops_immediately_and_says_so(self):
        decision = finding("D-1", "Should the CamelotHills record keep the legacy 2019 texture set?", "human_decision")
        h = Harness([review("approved")])
        out = h.run(review(findings=[STALE, decision]))
        self.assertEqual((out["stopped"], h.revised), (ar.STOPPED_DECISION, []))
        self.assertIn("needs a decision only you can make", ar.explain_stop(out))
        self.assertIn(decision["summary"], ar.explain_stop(out))

    def test_an_external_prerequisite_is_not_guessed_but_correctable_concerns_are_fixed_first(self):
        external = finding("E-1", "A Unity license key is needed to run the texture gate.", "external_prerequisite")
        h = Harness([review("concerns", [external]), review("approved")])
        out = h.run(review(findings=[STALE, external]))
        self.assertEqual(h.revised[0][1], [STALE["summary"]])       # the planner is only asked to fix what a plan can fix
        self.assertEqual(out["stopped"], ar.STOPPED_EXTERNAL)
        text = ar.explain_stop(out)
        self.assertIn("outside Orchestrator", text)
        self.assertIn(external["summary"], text)

    def test_advisory_notes_never_start_a_revision(self):
        note = finding("N-1", "Consider renaming the helper.", "nonblocking_concern")
        out = Harness([]).run(review(findings=[note]))
        self.assertEqual((out["stopped"], out["attempts"]), (ar.STOPPED_EXHAUSTED, []))
        self.assertEqual(ar.classify_findings(review(findings=[note]))[ar.ADVISORY], [note["summary"]])

    def test_a_revision_that_cannot_be_made_or_would_change_requirements_is_reported_not_retried(self):
        for result, stopped in (("failed", ar.STOPPED_FAILED), ("blocked", ar.STOPPED_BLOCKED)):
            with self.subTest(result=result):
                h = Harness([], [result])
                out = h.run(review(findings=[STALE]))
                self.assertEqual((out["stopped"], len(h.revised)), (stopped, 1))
                self.assertIn("Plan couldn't pass review", ar.explain_stop(out))

    def test_no_available_ai_is_a_resource_stop_not_a_failed_review(self):
        """The architect's concerns are known and correctable; every allowed AI is out of usage. That says so, and doesn't
        claim the plan failed review."""
        h = Harness([], ["resource"])
        out = h.run(review(findings=[STALE]))
        self.assertEqual((out["stopped"], len(h.revised)), (ar.STOPPED_RESOURCE, 1))
        text = ar.explain_stop(out)
        self.assertIn("AI usage limit reached", text)
        self.assertIn("no eligible AI is available to apply them", text)
        self.assertIn(STALE["summary"], text)
        self.assertIn("Saved work is reused", text)
        self.assertNotIn("couldn't pass review", text)

    def test_a_decision_says_what_to_choose_between_what_it_means_and_what_is_recommended(self):
        decision = {**finding("D-1", "Keep the legacy texture set or drop it?", "human_decision"),
                    "options": ["Keep it", "Drop it"], "consequences": "Dropping it removes 40 MB.", "recommendation": "Keep it for now."}
        out = Harness([]).run(review(findings=[decision]))
        text = ar.explain_stop(out)
        for part in ("Keep the legacy texture set or drop it?", "Options: Keep it; Drop it", "If you choose differently: Dropping it removes 40 MB.",
                     "Recommended: Keep it for now."):
            self.assertIn(part, text)

    def test_it_does_not_run_past_the_job_correction_ceiling(self):
        h = Harness([review("concerns", [STALE])])
        h.budget["correction_budget"] = {"total_attempts": 3, "correction_attempts": 3, "history": []}
        out = h.run(review(findings=[STALE]))
        self.assertEqual((out["stopped"], h.revised), (ar.STOPPED_BUDGET, []))
        self.assertIn("allowance is used up", ar.explain_stop(out))

    def test_unsupported_claims_are_re_checked_once_before_anything_is_changed(self):
        claim = {**review("concerns"), "needs_reverification": True}
        h = Harness([review("approved")])
        out = h.run(claim)
        self.assertEqual((h.verified, h.revised, out["verification"]["status"]), ([2], [], "approved"))


class PersonRetryTests(unittest.TestCase):
    """Retry on a plan its review sent back: the button's real request, through the command it runs."""

    def sent_back(self, stopped="budget"):
        return {"job_id": "j", "type": "feature", "status": "human-needed", "yolo": True, "plan": {"tasks": [{"title": "a"}]}, "clarification_asker": "architect",
                "human_clarification_question": "Plan couldn't pass review.",
                "correction_budget": {"total_attempts": 2, "correction_attempts": 2, "verification_retries": 1, "continuations": 0, "strategy_pivot_used": True,
                                      "active_attempt": None, "history": [{"kind": "replan", "progressed": False}]},
                "verification": {"status": "concerns", "round": 2, "comments": "Fix the test.", "suggested_additions": ["Change TC-07."],
                                 "findings": [{"id": "a", "kind": "technical_deficiency", "summary": "TC-07 reverses the snake."},
                                              {"id": "b", "kind": "nonblocking_concern", "summary": "Pick a colour."}],
                                 "recovery": {"attempts": [], "stopped": stopped}}}

    def retry(self, job, change=None, *flags):
        import tempfile
        from unittest import mock
        from orchestrator.scripts import job_actions
        from orchestrator.web import server
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "j.json"
            path.write_text(json.dumps(job))
            change = change or server.job_state(job)["next"]["params"]["change"]
            with mock.patch.object(job_actions, "run_script", return_value=1) as ran, \
                    mock.patch.object(sys, "argv", ["job_actions.py", "revise", str(path), "--change", change, *flags]):
                job_actions.main()
            args = ran.call_args[0][1]
            return args[args.index("--feedback") + 1], json.loads(path.read_text())["correction_budget"]

    def test_the_planner_gets_the_findings_behind_the_fixes(self):
        asked, _ = self.retry(self.sent_back(), None, "--corrective")
        for said in ("Fix the test.", "Change TC-07.", "TC-07 reverses the snake."):
            self.assertEqual(asked.count(said), 1, said)
        self.assertNotIn("Pick a colour", asked, "only what blocks the plan")
        other, _ = self.retry(self.sent_back(), "Correct only the task dependencies.", "--corrective")
        self.assertNotIn("TC-07", other, "a request that isn't about the review stays as it is")

    def test_a_persons_retry_gives_yolo_its_automatic_fixes_back(self):
        can_attempt_correction = scripts()[0].can_attempt_correction
        job = self.sent_back()
        self.assertFalse(can_attempt_correction(job, kind="replan")[0])
        _, budget = self.retry(job, None, "--corrective")
        self.assertTrue(can_attempt_correction({"correction_budget": budget}, kind="replan")[0])
        self.assertEqual((budget["earlier_attempts"], len(budget["history"])), (2, 1), "what was spent is still counted")
        from orchestrator import execution_measures
        self.assertEqual(execution_measures.corrections({"correction_budget": budget}), 2)
        # An attempt that only waited for an AI is still open; a request of the person's own isn't this retry.
        for unchanged, flags in ((self.sent_back("resource"), ["--corrective"]), (self.sent_back("decision"), ["--corrective"]), (self.sent_back(), [])):
            self.assertEqual(self.retry(unchanged, "Fix the test.", *flags)[1], unchanged["correction_budget"])


class JobPageCardTests(unittest.TestCase):
    """What the job page says when YOLO recovery stopped: a review that couldn't be satisfied, a resource problem and a
    decision are three different things, and only the last is a question."""

    def job(self, stopped, findings=(), **extra):
        return {"job_id": "j-1", "status": "human-needed", "title": "T", "verification_required": True,
                "verification": {"status": "concerns", "round": 3, "comments": "Tighten the criteria.", "findings": list(findings),
                                 "recovery": {"attempts": [], "stopped": stopped}},
                "human_clarification_question": "YOLO stopped: ...", "clarification_asker": "architect",
                "plan": {"tasks": [{"title": "A"}]}, **extra}

    def card(self, job):
        from orchestrator.web import server
        return server.job_state(job, active_run=None)

    def test_revisions_that_did_not_clear_the_concerns_say_so_and_offer_retry_planning(self):
        st = self.card(self.job("exhausted", [STALE]))
        self.assertEqual((st["label"], st["next"]["action"], st["next"]["label"]), ("Plan couldn't pass review", "revise", "Retry planning"))
        self.assertIn("Repeated revisions haven't resolved verification gaps", st["reason"])
        self.assertNotEqual(st["label"], "Question for you")

    def test_no_available_ai_is_a_usage_limit_card_and_the_old_limit_error_is_not_the_blocker_when_a_review_followed(self):
        st = self.card(self.job("resource", [STALE], last_error="out of usage"))
        self.assertEqual((st["label"], st["blocker_headline"], st["next"]["label"], st["next"]["action"]),
                         ("Run interrupted", "AI usage limit reached", "Retry planning", "revise"))  # never "answer": nothing is asked
        self.assertEqual(st["review_stop"], "resource")
        # a review that completed after an old provider error: the card is about the review, never the old error
        later = self.card({**self.job("exhausted", [STALE]), "last_error": "You have reached your usage limit"})
        self.assertEqual(later["label"], "Plan couldn't pass review")

    def test_only_a_decision_is_a_question_and_it_carries_its_options_and_recommendation(self):
        decision = {**finding("D-1", "Keep the legacy texture set or drop it?", "human_decision"),
                    "options": ["Keep it", "Drop it"], "consequences": "Dropping it removes 40 MB.", "recommendation": "Keep it for now."}
        st = self.card(self.job("decision", [decision]))
        self.assertEqual((st["label"], st["next"]["action"]), ("Question for you", "answer"))
        for part in ("Keep the legacy texture set or drop it?", "Options: Keep it; Drop it", "What it means: Dropping it removes 40 MB.",
                     "Recommended: Keep it for now."):
            self.assertIn(part, st["reason"])

    def test_the_verifier_keeps_the_options_it_gives_for_a_decision(self):
        _common, new_job = scripts()
        out = new_job.normalize_verification({"status": "concerns", "comments": "c", "findings": [
            {"id": "D", "kind": "human_decision", "summary": "Pick one", "options": ["a", "b", ""], "recommendation": "a",
             "consequences": "x"}]}, "fake-verifier")
        kept = next(f for f in out["findings"] if f["id"] == "D")
        self.assertEqual((kept["options"], kept["recommendation"], kept["consequences"]), (["a", "b"], "a", "x"))


class ReviewFeedbackGateTests(unittest.TestCase):
    """A job that needs more work is not a job that needs a person. One gate, `review_feedback_only`, decides, and every place
    that would ask goes through it."""

    def paused_job(self, **extra):
        """A job as the old code left it: the architect's concerns saved as its question, and the person had pressed Stop."""
        return {"job_id": "j-1", "status": "human-needed", "title": "Fix CamelotHills", "yolo": True, "verification_required": True,
                "verification": {"status": "concerns", "round": 2, "comments": "Tighten the acceptance criteria.",
                                 "findings": [finding("F-1", "Task 2 acceptance criteria keep stale evidence claims.")]},
                "human_clarification_question": "The Senior Architect still raised concerns after one revision: Tighten the criteria. "
                                                "Approve to go ahead with this plan as it is, or Revise it.",
                "clarification_asker": "architect", "plan": {"tasks": [{"title": "A"}, {"title": "B"}]},
                "paused_by_user": {"at": 1_800_000_000.0, "run_id": "r1", "action": "revise", "reason": "user"}, **extra}

    def gate(self, job):
        return ar.review_feedback_only(job)

    @staticmethod
    def stop(kind, waits=()):
        return {"items": [{"text": "Approved requirement R-1 was dropped: 'x'", "requirement_ids": ["R-1"], "kind": kind,
                           "waits_on": [{"id": w, "summary": "the dump"} for w in waits], "suggested": []}]}

    def test_a_replan_that_lost_a_requirement_is_plan_work_not_a_question(self):
        self.assertTrue(self.gate(self.paused_job(replan_stop=self.stop("drift"), clarification_asker="planner")))
        stuck = self.paused_job(replan_stop=self.stop("feasibility", ["E-1"]), clarification_asker="planner",
                                verification={"status": "concerns", "findings": [finding("E-1", "the dump", "external_prerequisite")]})
        self.assertTrue(self.gate(stuck))                 # waiting on its prerequisite: that card has its own button, not an answer box
        self.assertFalse(self.gate(self.paused_job(replan_stop=self.stop("scope"), clarification_asker="planner")))

    def test_the_architects_feedback_is_not_a_question_for_the_person(self):
        self.assertTrue(self.gate(self.paused_job()))

    def test_anything_that_does_need_a_person_still_is_one(self):
        decision = finding("D", "Keep or drop the legacy textures?", "human_decision")
        cases = {
            "a decision the architect could not settle": self.paused_job(verification={"status": "concerns", "findings": [decision]}),
            "the plan would reduce approved requirements": self.paused_job(replan_stop=self.stop("scope")),
            "the job it belongs to rules it out": self.paused_job(plan={"tasks": [], "lineage_violations": ["x"]}),
            "conflicting requirements": self.paused_job(risk_assessment={"behavior": "stop_conflict"}),
            "the scope check asked": self.paused_job(clarification_asker="scope"),
            "the builder asked": self.paused_job(clarification_asker="builder"),
        }
        for name, job in cases.items():
            with self.subTest(name):
                self.assertFalse(self.gate(job))
        self.assertFalse(self.gate({"status": "human-needed"}))   # no question, nothing to hide

    def test_the_job_page_shows_no_question_and_counts_none_for_review_feedback_but_keeps_a_real_one(self):
        from orchestrator.web import server
        path = ROOT / ".orchestrator" / "jobs" / "j-1.json"
        self.assertIsNone(server.job_summary(path, self.paused_job())["question"])
        decision = finding("D", "Keep or drop the legacy textures?", "human_decision")
        real = self.paused_job(verification={"status": "concerns", "findings": [decision]})
        self.assertEqual(server.job_summary(path, real)["question"], real["human_clarification_question"])

    def test_resume_on_a_paused_yolo_job_revises_the_plan_instead_of_asking_for_an_answer(self):
        from orchestrator.web import server
        job = self.paused_job()
        action, params = server._resolve_interrupted_resume(job)
        self.assertEqual(action, "revise")
        self.assertIn("Address all review findings", params["change"])
        st = server.job_state(job, active_run=None)
        self.assertEqual((st["label"], st["next"]["action"], st["next"]["label"]), ("Paused by you", "revise", "Resume run"))
        self.assertIn("Resuming revises the plan to address the remaining review concerns", st["reason"])
        self.assertNotIn("Task", st["reason"])                    # nothing was interrupted mid-build: no "task 1 of 2" noise

    def test_resume_on_a_job_with_a_real_decision_still_asks(self):
        from orchestrator.web import server
        decision = finding("D", "Keep or drop the legacy textures?", "human_decision")
        action, _ = server._resolve_interrupted_resume(self.paused_job(verification={"status": "concerns", "findings": [decision]}))
        self.assertEqual(action, "answer")

    def test_the_run_summary_names_what_happened_and_asks_nothing_for_review_feedback(self):
        from orchestrator import run_result
        job = self.paused_job(verification={"status": "concerns", "round": 3, "comments": "Tighten.",
                                            "findings": [finding("F", "x")], "recovery": {"stopped": "exhausted", "attempts": []}})
        out = run_result.planning_outcome("revise", ["Skipping dispatch (--no-dispatch)"], 0, job=job)
        self.assertIn("couldn't pass review", out["headline"])
        limit = self.paused_job(verification={"status": "concerns", "round": 2, "comments": "Tighten.",
                                              "findings": [finding("F", "x")], "recovery": {"stopped": "resource", "attempts": []}})
        self.assertIn("AI usage limit reached", run_result.planning_outcome("revise", ["Skipping dispatch (--no-dispatch)"], 0, job=limit)["headline"])
        self.assertIsNone(run_result.question_outcome(self.paused_job(), ["x"], "answer", 0))

    def test_the_answer_dialog_never_opens_a_free_text_box_for_review_feedback(self):
        js = (ROOT / "orchestrator" / "web" / "static" / "app.js").read_text(encoding="utf-8")
        answer = js[js.index("async answer(params)"):js.index("async revise(params)")]
        self.assertIn('job.summary?.question || ""', answer)       # only the server's gated question, never the raw field
        self.assertNotIn("human_clarification_question", answer)
        self.assertLess(answer.index("!question && fix"), answer.index("formDialog"))   # the way on comes before any form
        self.assertIn("carries on by itself (YOLO)", js)           # and a YOLO job isn't told it will be asked to approve


DETAIL = finding("clock", "TC-2-2 must keep the scheduled clock from running while it steps the snake by hand.", "test_detail")
LOOSE = {**review(findings=[DETAIL]), "only_builder_details": True, "suggested_additions": ["Define a manual clock."], "risks_identified": ["Steps can race the timer."]}


class TestDetailTests(unittest.TestCase):
    def test_a_plan_with_only_details_open_goes_ahead_without_a_correction(self):
        h = Harness([])
        out = h.run(LOOSE)
        self.assertEqual((out["stopped"], out["verification"]["status"], out["verification"]["reviewed_as"]), ("", "approved", "concerns"))
        self.assertEqual((h.revised, h.budget), ([], {}), "nothing to correct first, and no allowance spent")
        self.assertEqual(ar.builder_notes({"verification": out["verification"]}), ["Define a manual clock.", "Steps can race the timer.", DETAIL["summary"]])
        self.assertEqual(ar.classify_findings(out["verification"])["correctable"], [], "nothing still reads as blocking")

    def test_the_reported_snake_plan_builds(self):
        """The run that stopped after three reviews over a start position, a timer and a full-board fixture."""
        start = finding("start", "The snake's exact starting coordinates are not stated.", "build_detail")
        fixture = finding("board", "The full-board test needs a fixture for its starting state.", "test_detail")
        read = scripts()[1].normalize_verification({"status": "concerns", "comments": "Sound plan.", "findings": [start, DETAIL, fixture], "only_builder_details": True}, "m")
        out = Harness([]).run(read)
        self.assertEqual((out["stopped"], out["verification"]["status"]), ("", "approved"))
        self.assertEqual(len(ar.builder_notes({"verification": out["verification"]})), 3)

    def test_delegation_does_not_erase_an_omitted_blocker(self):
        detail = finding("F-2", "Use a controlled clock.", "test_detail")
        latest = dict(review(findings=[detail]), only_builder_details=True)
        result = Harness([latest]).run(review(findings=[STALE]), cap=2)
        self.assertIn(STALE, result["verification"]["findings"])
        self.assertTrue(result["stopped"])
        fixed = dict(latest, resolved_findings=["F-1: Task 2 now checks stale claims."])
        result = Harness([fixed]).run(review(findings=[STALE]), cap=2)
        self.assertEqual(result["verification"]["builder_obligations"], [detail])

    def test_a_real_problem_is_corrected_then_the_details_go_to_the_builder(self):
        h = Harness([dict(LOOSE, resolved_findings=["F-1: Task 2 checks stale claims."])])
        out = h.run({**LOOSE, "only_builder_details": False, "findings": [DETAIL, STALE]})
        self.assertEqual((len(h.revised), out["stopped"], out["verification"]["status"]), (1, "", "approved"))

    def test_a_costly_choice_is_never_a_build_detail(self):
        normalize = scripts()[1].normalize_verification
        cheap = finding("a", "The starting speed is not stated.", "build_detail")
        for summary in ("The database schema for saved scores is left open.", "Which payment provider to charge with is not stated."):
            read = normalize({"status": "concerns", "comments": "c", "findings": [finding("s", summary, "build_detail")], "only_builder_details": True}, "m")
            self.assertEqual(read["findings"][0]["kind"], "technical_deficiency", summary)
            self.assertFalse(ar.only_builder_details(read))
            said = normalize({"status": "concerns", "comments": "c", "findings": [cheap], "suggested_additions": [summary.replace("is ", "is missing: ")], "only_builder_details": True}, "m")
            self.assertFalse(ar.only_builder_details(said), "nor one only listed beside the findings")

    def test_anything_else_open_still_stops_the_plan(self):
        for name, stays in {"a real gap": {**LOOSE, "findings": [DETAIL, STALE]}, "the reviewer didn't say so": {**LOOSE, "only_builder_details": False},
                            "rejected": {**LOOSE, "status": "rejected"}, "a claim without evidence": {**LOOSE, "findings": [DETAIL, {**STALE, "unsupported_claim": True}]},
                            "nothing named": {**LOOSE, "findings": []}}.items():
            with self.subTest(name):
                out = Harness([stays, stays]).run(stays)
                self.assertNotEqual((out["stopped"], out["verification"]["status"]), ("", "approved"))
                self.assertEqual(ar.builder_notes({"verification": out["verification"]}), [])
        decision = {**LOOSE, "findings": [DETAIL, finding("d", "Which colour?", "human_decision")]}
        self.assertEqual(Harness([]).run(decision)["stopped"], "decision")

    def test_the_review_is_read_strictly(self):
        normalize = scripts()[1].normalize_verification
        read = lambda **extra: normalize({"status": "concerns", "comments": "Loose tests.", "findings": [DETAIL], "only_builder_details": True, **extra}, "m")
        self.assertTrue(ar.only_builder_details(read()))
        self.assertFalse(ar.only_builder_details(read(only_builder_details="true")))
        self.assertFalse(ar.only_builder_details(read(findings=[DETAIL] * 9)), "a list cut short can't show nothing else is open")

    def test_a_plan_without_yolo_waits_for_the_person_to_read_them(self):
        from orchestrator import risk_engine
        plan = {"tasks": [{"title": "Steer the snake", "description": "Arrow keys turn it", "acceptance_criteria": ["It turns when an arrow key is pressed"], "likely_files": ["snake.py"], "tests": ["test_turn"]}]}
        passes = lambda review, yolo: risk_engine.evaluate_plan_gate({}, {"intent_gate_passed": True}, plan, review, yolo=yolo)["auto_pass"]
        self.assertEqual([passes(ar.leave_to_builder(LOOSE), True), passes(ar.leave_to_builder(LOOSE), False), passes({"status": "approved"}, False)], [True, False, True])


class PlanningLimitTests(unittest.TestCase):
    """A request gets corrections and time by its size."""

    def test_corrections_stop_at_the_ceiling_and_say_so(self):
        h = Harness([review(findings=[STALE], resolved=["F-2: fixed"])])
        out = h.run(review(findings=[STALE, UNBACKED]), limits={"corrections": 1, "minutes": 5})
        self.assertEqual((len(h.revised), out["stopped"], out["limit"]), (1, ar.STOPPED_BUDGET, "corrections"))
        self.assertIn("all its automatic corrections", ar.explain_stop(out))
        self.assertIn(STALE["summary"], ar.explain_stop(out))

    def run_slowly(self, *reviews):
        times = iter([0, *[3600] * 20])
        h = Harness(reviews)
        return h, h.run(review(findings=[STALE, UNBACKED]), limits={"corrections": 3, "minutes": 10}, clock=lambda: next(times))

    def test_past_the_time_only_progress_earns_another(self):
        h, out = self.run_slowly(review(findings=[STALE, UNBACKED]))
        self.assertEqual((len(h.revised), out["limit"], out["elapsed_s"]), (1, "minutes", 3600), "the first correction always runs")
        self.assertIn("planning time is used up", ar.explain_stop(out))
        h, out = self.run_slowly(review(findings=[STALE], resolved=["F-2: fixed"]), review("approved"))
        self.assertEqual((len(h.revised), out["verification"]["status"], out["limit"]), (2, "approved", ""))

    def test_a_later_review_is_told_what_may_still_block(self):
        told = scripts()[1].architect_followup_block(review(findings=[STALE]))
        self.assertIn("blocks the plan only when the revision broke", told)
        self.assertEqual(scripts()[1].architect_followup_block(None), "")


class StrongerPlannerTests(unittest.TestCase):
    def pick(self, writer, allowed, **kw):
        from unittest import mock
        new_job = scripts()[1]
        with mock.patch("model_router.model_usable", return_value=True), mock.patch("model_registry.runnable_here", side_effect=lambda m: m.id not in kw.get("missing", ())), \
                mock.patch("llm._out_of_usage", side_effect=lambda mid: {"until": 1} if mid in kw.get("used_up", ()) else None):
            return new_job.stronger_planner(writer, allowed, free_only=kw.get("free_only", False))

    def test_the_strongest_other_model_the_job_allows(self):
        free, strong, equal, weak = "openrouter/z-ai/glm-5.3:free", "claude-opus-4-8", "openrouter/prime-intellect/intellect-4:free", "claude-haiku-4-5"
        get_model = scripts()[1].get_model
        if not all(get_model(m) for m in (free, equal)):
            self.skipTest("the free models this computer lists have changed")
        self.assertEqual(self.pick(free, [free, equal, strong, weak]), strong)
        self.assertEqual(self.pick(free, [free, equal, strong], free_only=True), equal, "Free AI only stays free")
        self.assertEqual(self.pick(free, [free, equal, strong], used_up=[strong]), equal)
        self.assertEqual(self.pick(free, [free, equal, strong], missing=[strong]), equal)
        self.assertIsNone(self.pick(free, [free, weak]), "never a weaker one")
        self.assertIsNone(self.pick(free, [free]))


class PlainProblemTests(unittest.TestCase):
    def test_each_fix_keeps_its_plain_words_and_a_partial_list_is_not_guessed_at(self):
        normalize_verification = scripts()[1].normalize_verification
        review = lambda plain, fixes=("Change TC-07 in tests/snake.spec.js so the snake cannot reverse.", "Specify how tests control time in index.html."): normalize_verification(
            {"status": "concerns", "comments": "Two gaps.", "suggested_additions": list(fixes), "plain_problems": plain}, "m")
        both = ["One test makes the snake\n reverse.", "The plan doesn't say how time works."]
        self.assertEqual(review(both)["plain_problems"], ["One test makes the snake reverse.", both[1]])
        for bad in ([both[0]], [both[0], ""], None, "text"):
            self.assertNotIn("plain_problems", review(bad))


class ClassificationTests(unittest.TestCase):
    def test_every_kind_lands_in_one_of_the_four_groups(self):
        groups = ar.classify_findings(review(findings=[
            finding("a", "Missing test"), finding("b", "No evidence", "missing_evidence"),
            finding("c", "Needs a key", "external_prerequisite"), finding("d", "Pick one", "human_decision"),
            finding("e", "Nice to have", "optional_improvement"), finding("f", "Minor", "nonblocking_concern")]))
        self.assertEqual({k: len(v) for k, v in groups.items()}, {"correctable": 2, "advisory": 2, "external": 1, "decision": 1})

    def test_unstructured_additions_and_risks_are_correctable_and_prose_asking_the_user_is_a_decision(self):
        plain = {"status": "concerns", "comments": "x", "suggested_additions": ["Add a test"], "risks_identified": ["Race"]}
        self.assertEqual(ar.classify_findings(plain)[ar.CORRECTABLE], ["Add a test", "Race"])
        ask = {"status": "concerns", "comments": "Please confirm with the user which store to keep."}
        self.assertTrue(ar.classify_findings(ask)[ar.DECISION])

    def test_the_planner_only_sees_what_a_revision_can_fix(self):
        view = ar.correctable_view(review(findings=[STALE, finding("d", "Pick", "human_decision"), finding("e", "Key", "external_prerequisite"),
                                                    finding("f", "Minor", "nonblocking_concern")]))
        self.assertEqual([f["id"] for f in view["findings"]], ["F-1"])


class ExecutionModeTests(unittest.TestCase):
    """The job's mode is the saved job's, in every run that re-plans it."""

    def source(self, name):
        return (ROOT / "orchestrator" / "scripts" / name).read_text(encoding="utf-8")

    def test_the_issue_and_the_questions_follow_the_jobs_mode_not_only_the_flag(self):
        src = self.source("new_job.py")
        self.assertRegex(src, r"yolo_enabled = bool\(args\.yolo or saved\.get\(\"yolo\"\) or saved\.get\(\"is_yolo\"\)\)")
        self.assertNotRegex(src, r"yolo=args\.yolo")
        self.assertIn("yolo_on = yolo_enabled", src)

    def test_an_issue_body_says_on_for_a_yolo_job_re_planned_without_the_flag(self):
        _common, new_job = scripts()
        body = new_job.build_feature_issue_body({"title": "t", "summary": "s", "tasks": []}, None, True)
        self.assertIn("YOLO Mode**: ✅ ON", body)

    def test_the_summary_other_computers_see_reads_both_spellings(self):
        from orchestrator import account
        entry = account._job_entry({"job_id": "j", "status": "planned", "is_yolo": True}, "j", ROOT, ROOT, None)
        self.assertTrue(entry["yolo"])

    def test_every_no_dispatch_revision_hands_back_to_the_yolo_scheduler(self):
        src = self.source("job_actions.py")
        for call in ("run_script(\"new_job.py\", [replan_type(job), \"--no-dispatch\"", "run_script(\"new_job.py\", [\"feature\", \"--no-dispatch\"",
                     "run_script(\"new_job.py\", args)"):
            self.assertIn(call, src)
        # every place job_actions runs new_job.py with --no-dispatch is followed by the hand-back (or is the answer path that has it)
        starts = [i for i in range(len(src)) if src.startswith('run_script("new_job.py"', i)]
        for i in starts:
            tail = src[i:i + 700]
            self.assertIn("_maybe_auto_schedule_yolo", tail, tail[:120])


if __name__ == "__main__":
    unittest.main()
