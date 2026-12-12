"""The four words a person reads for a job's verification: Complete, Verifying, Verification incomplete, Decision needed.
It is a view over the job's existing state, never a second authority: Complete only when the completion gate has no gaps."""
import unittest

from orchestrator import acceptance, job_parts, living_spec, oversight, test_commands, verification_status as vs


def single(**fields):
    job = {"job_id": "j", "status": "review-needed", "test_status": "passed", "raw_input": "Encrypt tokens.",
           "spec": {"functional_requirements": [{"id": "FR-1", "text": "Encrypt tokens", "provenance": "explicit"}]}, **fields}
    living_spec.ensure_intent_baseline(job)
    job["review_outcome"] = {"verdict": "approve", "criteria": oversight.criteria_fingerprint(job), "reviewed_commit": "c1"}
    job["outcome_verification"] = [{"id": c["id"], "text": c["text"], "status": "met", "evidence": "test_enc.py:10",
                                    "evidence_kind": "observed", "reviewed_commit": "c1"} for c in acceptance.criteria(job, limit=None)]
    return job


def parent(result="passed", **fields):
    job = {"job_id": "mp", "title": "Parent", "status": "review-needed", "subtask_job_ids": ["p1"],
           "spec": {"functional_requirements": [{"id": "FR-1", "text": "Export CSV", "provenance": "explicit"}]}, **fields}
    fp = job_parts.fingerprint(job)
    job["outcome_verification"] = {"result": result, "requirements": fp, "fingerprint": fp, "at": 10.0, "finished_at": 11.0,
                                   "review": {"verdict": "approve", "met_criteria": ["FR-1: Met"]}}
    return job


PART = {"job_id": "p1", "title": "Part 1", "status": "completed", "completed_at": 5.0,
        "story": {"covers": ["FR-1"], "acceptance_criteria": ["Export CSV"]},
        "review_outcome": {"verdict": "approve", "met_criteria": ["Export CSV: Met"], "needs_changes": False}}


def summary(job, **kw):
    return vs.summarize(job, find=lambda i: {"mp": job, "p1": PART}.get(i), head="c1", **kw)


class FourStatesTests(unittest.TestCase):
    def test_a_verified_job_is_complete_and_says_how_many_checks_passed(self):
        checks = [{"name": f"c{n}", "status": "passed"} for n in range(8)] + [{"name": "ui", "status": "blocked", "required": False}]
        found = vs.summarize(single(), head="c1", checks=checks)
        self.assertEqual((found["state"], found["headline"], found["why"]), ("complete", "Complete", "All required checks passed."))
        self.assertEqual(found["counts"], "8 checks passed · 1 optional check skipped")

    def test_complete_is_never_shown_while_the_completion_gate_has_a_gap(self):
        for label, job, head in (("code changed since the review", single(), "c2"),
                                 ("no verification record", {**single(), "outcome_verification": []}, "c1")):
            with self.subTest(label):
                found = vs.summarize(job, head=head)
                self.assertNotEqual(found["state"], "complete")
                self.assertTrue(found["details"], "the raw reasons stay available")

    def test_a_job_whose_checks_changed_asks_for_one_retry_in_plain_words(self):
        from types import SimpleNamespace
        old = SimpleNamespace(build_command="a", test_command="b", verification_mode="off", test_commands=[])
        new = SimpleNamespace(build_command="a", test_command="b", verification_mode="off", test_commands=[{"name": "x", "command": "true", "required": True}])
        job = single(verification_setup=test_commands.setup_fingerprint(old))
        found = vs.summarize(job, head="c1", config=new)
        self.assertEqual(found["state"], "incomplete")
        self.assertEqual(found["why"], "The project's build or checks changed after this job was verified.")
        self.assertIn("Retry verification", found["next"])

    def test_requirements_without_a_test_case_are_explained_without_jargon(self):
        job = single(plan={"acceptance_criteria": ["Tokens are encrypted"], "test_cases": [
            {"id": "TC-1-01", "title": "t", "expected": "e", "method": "automated", "covers": ["Other"], "tests": ["test_a"]}]})
        found = vs.summarize(job, head="c1")
        self.assertEqual(found["state"], "incomplete")
        self.assertEqual(found["why"], "Some requirements have no test case that proves them.")
        self.assertNotIn("TC-", found["why"] + found["next"])

    def test_a_job_still_being_built_or_planned_says_nothing(self):
        for status in ("planned", "executing", "designing"):
            self.assertIsNone(vs.summarize(single(status=status), head="c1"), status)

    def test_a_finished_job_with_nothing_to_vouch_for_says_nothing(self):
        self.assertIsNone(vs.summarize({**single(), "status": "completed", "outcome_verification": []}, head="c1"))
        self.assertEqual(vs.summarize(single(status="completed"), head="c1")["state"], "complete")


class JobsWithPartsTests(unittest.TestCase):
    def test_a_passed_final_verification_is_complete(self):
        self.assertEqual(summary(parent())["state"], "complete")

    def test_a_running_final_verification_is_verifying_and_handled_automatically(self):
        job = parent()
        job["outcome_verification"] = {"result": "running", "at": 1e12}
        found = summary(job, now=1e12 + 5)
        self.assertEqual((found["state"], found["automatic"], found["action"]), ("verifying", True, None))

    def test_a_requirements_change_reruns_the_check_by_itself(self):
        job = parent()
        job["spec"]["functional_requirements"][0]["text"] = "Export JSON instead"
        found = summary(job)
        self.assertEqual((found["state"], found["automatic"]), ("verifying", True))

    def test_an_incomplete_final_verification_offers_one_retry(self):
        job = parent("unverified")
        job["outcome_verification"]["reason"] = "No starting commit was recorded."
        found = summary(job)
        self.assertEqual(found["state"], "incomplete")
        self.assertEqual(found["action"], {"action": "final_check", "label": "Retry verification"})

    def test_a_check_that_did_not_finish_is_retried_by_itself_once_before_asking(self):
        job = parent("unverified")
        job["outcome_verification"].update(reason="The review didn't run.", recoverable=True, review={"error": "timeout"})
        found = summary(job)
        self.assertEqual((found["state"], found["automatic"], found["action"]), ("verifying", True, None))
        self.assertTrue(job_parts.needs_final_check(job, lambda i: {"mp": job, "p1": PART}.get(i), now=1e12))
        job["verification_retries"] = job_parts.AUTO_RETRIES  # it already tried again
        found = summary(job)
        self.assertEqual(found["state"], "incomplete")
        self.assertEqual(found["action"]["action"], "final_check")
        self.assertIn("already tried again", found["next"])
        self.assertFalse(job_parts.needs_final_check(job, lambda i: {"mp": job, "p1": PART}.get(i), now=1e12))

    def test_a_review_that_ran_and_found_it_incomplete_is_not_retried_by_itself(self):
        job = parent("unverified")
        job["outcome_verification"].update(reason="Criteria lack evidence.", review={"missing_evidence": True})
        self.assertFalse(job_parts.needs_final_check(job, lambda i: {"mp": job, "p1": PART}.get(i), now=1e12))
        self.assertEqual(summary(job)["state"], "incomplete")

    def test_a_failed_final_verification_offers_a_fixing_part(self):
        found = summary(parent("failed"))
        self.assertEqual(found["state"], "incomplete")
        self.assertEqual(found["action"]["action"], "fix_part")

    def test_a_requirement_set_aside_with_nothing_to_build_it_needs_a_decision_and_says_what_it_costs(self):
        job = parent(subtask_job_ids=["p1"], parts_set_aside={"p1": {"reason": "later"}})
        dropped = {**PART, "status": "discarded"}
        found = vs.summarize(job, find=lambda i: {"mp": job, "p1": dropped}.get(i), head="c1")
        self.assertEqual(found["state"], "decision")
        self.assertIn("Export CSV", found["why"])
        self.assertIn("Waive it", found["next"])
        self.assertIn("more work", found["next"])

    def test_an_unresolved_blocker_is_a_decision_for_the_person(self):
        job = {**single(), "blocker": {"kind": "needs_person", "title": "Pick a payment provider"}}
        found = vs.summarize(job, head="c1", root=None)
        self.assertEqual(found["state"], "decision")
        self.assertIn("Pick a payment provider", found["why"])


class PartsCardNeverContradictsTheSummaryTests(unittest.TestCase):
    def test_parts_do_not_say_complete_while_the_summary_says_otherwise(self):
        parts = {"complete": True, "headline": "Complete", "parts": []}
        incomplete = {"state": "incomplete", "headline": "Verification incomplete"}
        found = vs.reconcile_parts(parts, incomplete)
        self.assertEqual((found["complete"], found["headline"]), (False, "All parts built · verification incomplete"))
        self.assertTrue(parts["complete"], "the original is left alone")

    def test_a_complete_summary_or_no_summary_leaves_the_parts_as_they_are(self):
        parts = {"complete": True, "headline": "Complete"}
        self.assertIs(vs.reconcile_parts(parts, {"state": "complete", "headline": "Complete"}), parts)
        self.assertIs(vs.reconcile_parts(parts, None), parts)
        self.assertIsNone(vs.reconcile_parts(None, {"state": "incomplete", "headline": "x"}))


class ForJobOnDiskTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        from pathlib import Path
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        self.runtime = self.root / ".orchestrator"
        (self.runtime / "jobs").mkdir(parents=True)

    def test_a_job_with_check_results_on_disk_says_how_many_passed(self):
        import json
        job = single(status="completed")
        out = self.runtime / "output" / job["job_id"]
        out.mkdir(parents=True)
        (out / "test_commands.json").write_text(json.dumps([{"name": "a", "status": "passed"}, {"name": "b", "status": "passed"}]))
        found = vs.for_job(self.root, self.runtime, job)
        self.assertEqual((found["state"], found["counts"]), ("complete", "2 checks passed"))

    def test_a_record_that_cannot_be_read_is_reported_not_passed_off_as_a_verdict(self):
        from unittest.mock import patch
        with patch.object(vs, "summarize", side_effect=ValueError("bad record")), self.assertLogs(vs.LOG, "WARNING"):
            found = vs.for_job(self.root, self.runtime, single())
        self.assertEqual((found["state"], found["why"]), ("incomplete", "Verification could not be read."))
        self.assertIn("bad record", found["details"][0])

    def test_the_commit_a_job_is_judged_at_is_its_branchs_else_the_checkouts(self):
        import subprocess
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        subprocess.run(["git", "-C", str(self.root), "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "--allow-empty", "-m", "x"], check=True)
        head = subprocess.run(["git", "-C", str(self.root), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        self.assertEqual(vs.current_head(self.root, None), head)
        self.assertEqual(vs.current_head(self.root, "no-such-branch"), head)
        self.assertIsNone(vs.current_head(self.root.parent / "missing-folder-for-test", "x"))


if __name__ == "__main__":
    unittest.main()
