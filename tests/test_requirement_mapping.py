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


if __name__ == "__main__":
    unittest.main()
