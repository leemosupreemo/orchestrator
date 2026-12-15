"""What is left of a job, per requirement (requirement_status.py), and that it never disagrees with the completion gate."""
import json
import subprocess
import unittest
from pathlib import Path

from orchestrator import acceptance, oversight, requirement_status, verification_status

APP = Path(requirement_status.__file__).parent / "web" / "static" / "app.js"
TEXTS = {"AC-1": "The gate fails closed", "AC-2": "The record matches the check"}


def job(status="human-needed", done=(0, 1), records=None, **over):
    base = {"job_id": "j", "status": status, "completed_task_indices": list(done),
            "spec": {"acceptance_criteria": [{"id": i, "text": t} for i, t in TEXTS.items()]},
            "plan": {"tasks": [{"title": "Gate", "requirement_ids": ["AC-1"]}, {"title": "Record", "requirement_ids": ["AC-2"]}]}, **over}
    if records is not None:
        base["outcome_verification"] = [{"id": i, "text": TEXTS[i], "evidence": "tests/test_gate.py passed", **r} for i, r in records.items()]
        base["review_outcome"] = {"verdict": "approve", "criteria": oversight.criteria_fingerprint(base)}
    return base


def status(of, **kw):
    return {r["id"]: r["status"] for r in requirement_status.rows(of, **kw)}


class RequirementStatusTests(unittest.TestCase):
    def test_work_that_isnt_built_remains_and_what_is_built_is_only_unverified(self):
        self.assertEqual(status(job(done=())), {"AC-1": "not_implemented", "AC-2": "not_implemented"})
        self.assertEqual(status(job(done=(0,))), {"AC-1": "unverified", "AC-2": "not_implemented"})  # the task that names it is done
        self.assertEqual(status(job(status="review-needed", done=())), {"AC-1": "unverified", "AC-2": "unverified"})

    def test_a_failed_check_is_failed_and_one_that_never_ran_is_not(self):
        rows = requirement_status.rows(job(records={"AC-1": {"status": "unmet", "evidence": "The gate passes a symlink"}, "AC-2": {"status": "unverified"}}))
        self.assertEqual([(r["id"], r["status"]) for r in rows], [("AC-1", "failed"), ("AC-2", "unverified")])
        self.assertEqual(rows[0]["why"], "The gate passes a symlink")
        tally = acceptance.canonical_completion_state(job(records={"AC-1": {"status": "unmet"}, "AC-2": {"status": "met"}}))["requirements"]
        self.assertEqual(tally, {"total": 2, "met": 1, "blocked": 0, "failed": 1, "unverified": 0})

    def test_verified_only_while_the_evidence_holds(self):
        met = {"AC-1": {"status": "met", "reviewed_commit": "c1"}, "AC-2": {"status": "met", "reviewed_commit": "c1"}}
        self.assertEqual(set(status(job(records=met)).values()), {"verified"})
        self.assertEqual(acceptance.missing_completion_evidence(job(records=met)), [])
        for kw, over in (({"head": "c2"}, {}), ({}, {"test_status": "failed"})):
            stale = job(records=met, **over)
            self.assertNotIn("verified", status(stale, **kw).values())
            self.assertTrue(acceptance.missing_completion_evidence(stale, **kw))
        unsupported = job(records={"AC-1": {"status": "met", "evidence": ""}, "AC-2": {"status": "met"}})
        self.assertEqual(status(unsupported), {"AC-1": "unverified", "AC-2": "verified"})

    def test_a_missing_prerequisite_blocks_only_the_requirements_it_names(self):
        found = requirement_status.rows(job(), prerequisites=[{"id": "P", "summary": "128 textures are missing", "requirement_ids": ["AC-2"]}])
        self.assertEqual([(r["id"], r["status"], r["why"]) for r in found],
                         [("AC-2", "blocked", "128 textures are missing"), ("AC-1", "unverified", "No check has looked at it yet.")])

    def test_a_waived_requirement_is_listed_with_its_reason_and_not_counted(self):
        waived = job(waived={"AC-2": {"reason": "Not needed"}})
        self.assertEqual(status(waived)["AC-2"], "waived")
        self.assertEqual(acceptance.canonical_completion_state(waived)["requirements"]["total"], 1)

    def test_a_job_of_parts_uses_its_parts_evidence(self):
        parent = {"job_id": "p", "status": "executing", "deferred_job_ids": ["a"],
                  "spec": {"functional_requirements": [{"id": "R-1", "text": "Invite"}, {"id": "R-2", "text": "Rejoin"}]}}
        parts = {"a": {"job_id": "a", "status": "executing", "story": {"covers": ["R-1"]}}}
        self.assertEqual(status(parent, find=parts.get), {"R-1": "not_implemented", "R-2": "not_implemented"})
        whys = {r["id"]: r["why"] for r in requirement_status.rows(parent, find=parts.get)}
        self.assertEqual(whys["R-2"], "No part owns it.")

    def test_unfinished_work_is_not_offered_a_check(self):
        unfinished = verification_status.summarize(job(done=()))
        self.assertEqual((unfinished["action"], unfinished["why"]), (None, "Work on 2 requirements isn't finished, so there is nothing to verify yet."))
        self.assertEqual(verification_status.summarize(job())["action"], verification_status.RETRY)

    def test_the_job_page_lists_what_remains_first_and_folds_what_is_settled(self):
        summary = verification_status.summarize(job(records={"AC-1": {"status": "met"}, "AC-2": {"status": "unmet", "evidence": "It says <PASS>"}}))
        source = APP.read_text(encoding="utf-8")
        start, end = source.index("const REQUIREMENT_STATUS = {"), source.index("function recoveryPolicyHtml(")
        script = ("const esc = (s) => String(s).replace(/</g, '&lt;'), act = (a) => a, plural = (n, w) => `${n} ${w}${n === 1 ? '' : 's'}`;\n"
                  + source[start:end] + f"\nconsole.log(verificationStatusHtml({json.dumps(summary)}, 'j'));")
        html = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout
        self.assertIn("1 of 2 requirements verified", html)
        self.assertLess(html.index('data-requirement-status="failed"'), html.index('data-requirement-status="verified"'))
        self.assertIn("It says &lt;PASS>", html)


if __name__ == "__main__":
    unittest.main()
