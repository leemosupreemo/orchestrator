"""A job completes only while its planned test cases still account for every acceptance criterion, judged on the plan as
it is at completion (plans are edited and re-planned after they were checked, and can be approved with known problems)."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from orchestrator import acceptance, living_spec, oversight

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "orchestrator" / "scripts"))

CRITERION = "Tokens are encrypted at rest"


def case(**fields):
    return {"id": "TC-1-01", "title": "Encrypts tokens", "expected": "Stored value is ciphertext", "method": "automated",
            "covers": [CRITERION], "tests": ["test_encrypts_tokens"], **fields}


def job(plan=None):
    job = {"job_id": "j", "status": "review-needed", "raw_input": "Encrypt tokens.",
           "spec": {"functional_requirements": [{"id": "FR-1", "text": "Encrypt tokens", "provenance": "explicit"}]}}
    if plan is not None:
        job["plan"] = plan
    living_spec.ensure_intent_baseline(job)
    job["review_outcome"] = {"verdict": "approve", "criteria": oversight.criteria_fingerprint(job), "reviewed_commit": "c1"}
    job["outcome_verification"] = [{"id": c["id"], "text": c["text"], "status": "met", "evidence": "test_enc.py:10",
                                    "evidence_kind": "observed", "reviewed_commit": "c1"}
                                   for c in acceptance.criteria(job, limit=None)]
    return job


def gaps(plan):
    return acceptance.missing_completion_evidence(job(plan), head="c1")


class RequirementsStayMappedToTestCasesTests(unittest.TestCase):
    def test_a_plan_whose_cases_cover_every_criterion_completes(self):
        self.assertEqual(gaps({"acceptance_criteria": [CRITERION], "test_cases": [case()]}), [])

    def test_a_criterion_no_case_covers_blocks_completion_and_is_named(self):
        found = gaps({"acceptance_criteria": [CRITERION, "Tokens expire after a day"], "test_cases": [case()]})
        self.assertEqual(len(found), 1)
        self.assertIn("do not account for its requirements", found[0])
        self.assertIn("Tokens expire after a day", found[0])

    def test_an_automated_case_with_no_test_assigned_blocks_completion(self):
        found = gaps({"acceptance_criteria": [CRITERION], "test_cases": [case(tests=[])]})
        self.assertEqual(len(found), 1)
        self.assertIn("no `tests` assigned", found[0])

    def test_approved_with_recorded_problems_that_were_since_fixed_completes(self):
        plan = {"acceptance_criteria": [CRITERION], "test_cases": [case()],
                "test_case_problems": ["These acceptance criteria are not covered by any test case:\n- Tokens expire"]}
        self.assertEqual(gaps(plan), [])

    def test_recorded_problems_with_no_cases_block_completion(self):
        plan = {"acceptance_criteria": [CRITERION], "test_case_problems": ["`test_cases` is malformed: bad."]}
        self.assertEqual(len(gaps(plan)), 1)

    def test_a_job_planned_without_test_cases_is_not_judged(self):
        self.assertEqual(gaps({"acceptance_criteria": [CRITERION]}), [])
        self.assertEqual(acceptance.missing_completion_evidence(job(), head="c1"), [])

    def test_the_manual_completion_action_refuses_and_changes_nothing(self):
        from orchestrator.scripts import job_actions
        unmapped = job({"acceptance_criteria": [CRITERION, "Tokens expire after a day"], "test_cases": [case()]})
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "j.json"
            path.write_text(json.dumps(unmapped), encoding="utf-8")
            before = path.read_bytes()
            with patch.object(job_actions.quality_gate, "completion_blocked", return_value=False), \
                 patch.object(job_actions, "_current_git_head", return_value="c1"), \
                 patch.object(job_actions, "drop_worktree") as drop, \
                 patch("builtins.print") as said:
                self.assertEqual(job_actions.complete(path), 1)
            drop.assert_not_called()
            self.assertEqual(path.read_bytes(), before)
            self.assertIn("test cases do not account", " ".join(str(c.args[0]) for c in said.call_args_list))


class BugFixesKeepTheirReproductionTests(unittest.TestCase):
    PLAN = {"acceptance_criteria": [CRITERION]}

    def bug_gaps(self, *cases, kind="bug"):
        return acceptance.missing_completion_evidence({**job({**self.PLAN, "test_cases": list(cases)}), "type": kind}, head="c1")

    def regression(self, **fields):
        return case(purpose="regression", steps=["Store a token", "Read the file"], **fields)

    def test_a_bug_with_an_automated_regression_case_that_has_steps_completes(self):
        self.assertEqual(self.bug_gaps(self.regression()), [])

    def test_a_bug_whose_cases_do_not_keep_the_reproduction_is_refused(self):
        for label, cases in (("functional only", [case(steps=["a"])]),
                             ("regression without steps", [case(purpose="regression")]),
                             ("manual regression", [self.regression(method="manual")]),
                             ("regression without an expected result", [self.regression(expected="")])):
            with self.subTest(label):
                found = self.bug_gaps(*cases)
                self.assertEqual(len(found), 1, found)
                if label in ("functional only", "regression without steps"):
                    self.assertIn("regression test case", found[0])  # the others are already refused as unmapped or malformed

    def test_any_one_regression_case_among_others_is_enough(self):
        self.assertEqual(self.bug_gaps(case(id="TC-1-02", covers=["Tokens are encrypted at rest"], steps=["a"]), self.regression()), [])

    def test_a_feature_needs_no_regression_case(self):
        self.assertEqual(self.bug_gaps(case(), kind="feature"), [])

    def test_the_planners_bug_fix_label_counts_as_a_bug(self):
        self.assertEqual(len(self.bug_gaps(case(), kind="bug-fix")), 1)


class ReproductionIsRecordedHonestlyTests(unittest.TestCase):
    PLAN = {"acceptance_criteria": [CRITERION]}

    def bug(self, *cases, plan_extra=None, **job_fields):
        plan = {**self.PLAN, "test_cases": list(cases), **(plan_extra or {})}
        return {**job(plan), "type": "bug", **job_fields}

    def regression(self, **fields):
        return case(purpose="regression", steps=["Store a token", "Read the file"], **fields)

    def test_a_reason_for_not_reproducing_stands_in_for_the_regression_case(self):
        for status in ("unable_to_reproduce", "not_applicable", "Unable to reproduce", "not-applicable"):
            with self.subTest(status):
                bug = self.bug(case(), plan_extra={"reproduction": {"status": status, "reason": "Fixed a typo in the label."}})
                self.assertEqual(acceptance.missing_completion_evidence(bug, head="c1"), [])
                self.assertEqual(acceptance.reproduction(bug)["reason"], "Fixed a typo in the label.")

    def test_a_claim_with_no_reason_or_an_unknown_status_is_not_evidence(self):
        for declared in ({"status": "not_applicable", "reason": " "}, {"status": "reproduced", "reason": "It did."}, {"reason": "x"}, "n/a"):
            with self.subTest(declared):
                bug = self.bug(case(), plan_extra={"reproduction": declared})
                self.assertEqual(len(acceptance.missing_completion_evidence(bug, head="c1")), 1)

    def test_a_test_only_run_after_the_fix_is_never_called_a_reproduction(self):
        found = acceptance.reproduction(self.bug(self.regression(), test_status="passed"))
        self.assertEqual(found["status"], "verified_after_fix")
        self.assertIn("not shown failing first", found["label"])

    def test_a_regression_test_recorded_failing_before_the_fix_and_passing_now_was_reproduced(self):
        history = {"history": [{"kind": "baseline", "failing_tests": ["tests.test_tokens.TokenTests.test_encrypts_tokens"]}]}
        found = acceptance.reproduction(self.bug(self.regression(tests=["TokenTests.test_encrypts_tokens"]),
                                                 test_status="passed", correction_budget=history))
        self.assertEqual(found["status"], "reproduced_before_fix")

    def test_an_unrelated_earlier_failure_does_not_count(self):
        history = {"history": [{"failing_tests": ["test_something_else"]}]}
        found = acceptance.reproduction(self.bug(self.regression(), test_status="passed", correction_budget=history))
        self.assertEqual(found["status"], "verified_after_fix")

    def test_before_the_tests_pass_nothing_is_claimed_and_other_jobs_have_no_reproduction(self):
        self.assertEqual(acceptance.reproduction(self.bug(self.regression(), test_status="failed"))["status"], "unrecorded")
        self.assertEqual(acceptance.reproduction(self.bug(case()))["status"], "unrecorded")
        self.assertIsNone(acceptance.reproduction({**self.bug(case()), "type": "feature"}))


if __name__ == "__main__":
    unittest.main()
