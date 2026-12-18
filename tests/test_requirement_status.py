"""What is left of a job, per requirement (requirement_status.py), and that it never disagrees with the completion gate."""
import json
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from orchestrator import acceptance, oversight, requirement_status, verification_status
from tests import test_web_ui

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
        self.assertEqual((unfinished["action"], unfinished["why"]), (None, "Checks will run when the required work is finished."))
        self.assertEqual((unfinished["state"], unfinished["details"]), ("pending", []))  # not a verdict, and no raw gaps posing as one
        self.assertEqual(verification_status.summarize(job())["action"], verification_status.RETRY)

    def test_the_job_page_lists_what_remains_first_and_folds_what_is_settled(self):
        summary = verification_status.summarize(job(records={"AC-1": {"status": "met"}, "AC-2": {"status": "unmet", "evidence": "It says <PASS>"}}))
        source = APP.read_text(encoding="utf-8")
        start, end = source.index("const REQUIREMENT_STATUS = {"), source.index("function recoveryPolicyHtml(")
        script = ("const esc = (s) => String(s).replace(/</g, '&lt;'), act = (a) => a, plural = (n, w) => `${n} ${w}${n === 1 ? '' : 's'}`;\n"
                  + source[start:end] + f"\nconsole.log(verificationStatusHtml({json.dumps(summary)}, 'j'));")
        html = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout
        self.assertIn("1 of 2 passed", html)
        self.assertLess(html.index('data-requirement-status="failed"'), html.index('data-requirement-status="verified"'))
        self.assertIn("It says &lt;PASS>", html)


def outcome(rid, text, *criteria, summary="", linked=True):
    return ({"id": rid, "text": text, **({"summary": summary} if summary else {})},
            [{"id": i, "text": t, **({"requirement_id": rid} if linked else {})} for i, t in criteria])


def grouped(*parts, **over):
    from orchestrator import living_spec
    spec = {"functional_requirements": [r for r, _ in parts], "acceptance_criteria": [c for _, cs in parts for c in cs]}
    found = {"job_id": "g", "status": "human-needed", "spec": spec, "plan": {"tasks": [{"title": "Do it"}]}, **over}
    living_spec.ensure_intent_baseline(found, raw_input="Do it")
    return found


GATE = ("R-1", "A referenced texture that is a symlink fails the texture check (temp fixtures only)", ("AC-1", "A temp fixture has a symlinked texture PNG and the texture check returns FAIL"))
RECORD = ("R-2", "Rewrite the acceptance record so every claim matches a fresh run", ("AC-2", "The acceptance record cites the exact error of the fresh run"),
          ("AC-3", "No row of the acceptance record claims spawn data passed"))


class OutcomeTests(unittest.TestCase):
    def show(self, of, **kw):
        rows = requirement_status.rows(of, **kw)
        found = requirement_status.outcomes(of, rows)
        self.assertEqual(sorted(c["id"] for o in found for c in o["conditions"]), sorted(r["id"] for r in rows))  # none lost, none twice
        return {o["id"]: o for o in found}

    def test_criteria_sit_under_the_requirement_they_name(self):
        found = self.show(grouped(outcome(*GATE, summary="Symlinked textures are refused"), outcome(*RECORD)))
        self.assertEqual({k: [c["id"] for c in o["conditions"]] for k, o in found.items()}, {"R-1": ["R-1", "AC-1"], "R-2": ["R-2", "AC-2", "AC-3"]})
        self.assertEqual(found["R-1"]["label"], "Symlinked textures are refused")
        self.assertNotIn("text", found["R-1"])  # a name of its own, not the opening of the wording
        self.assertEqual(found["R-2"]["text"], RECORD[1])

    def test_a_job_planned_before_criteria_named_one_is_grouped_by_what_they_are_about(self):
        found = self.show(grouped(outcome(*GATE, linked=False), outcome(*RECORD, linked=False)))
        self.assertEqual({k: [c["id"] for c in o["conditions"]] for k, o in found.items()}, {"R-1": ["R-1", "AC-1"], "R-2": ["R-2", "AC-2", "AC-3"]})
        self.assertEqual(found["R-1"]["label"], "A referenced texture that is a symlink fails the texture check")

    def test_a_criterion_about_nothing_listed_stands_on_its_own(self):
        found = self.show(grouped(outcome(*GATE), outcome(*RECORD), ({"id": "R-3", "text": "Third"}, [{"id": "AC-9", "text": "Startup takes under two seconds"}])))
        self.assertEqual([c["id"] for c in found["AC-9"]["conditions"]], ["AC-9"])

    def test_an_outcome_passes_only_when_every_condition_in_it_does(self):
        of = grouped(outcome(*GATE), outcome(*RECORD), status="review-needed")
        texts = {c["id"]: c["text"] for c in acceptance.criteria(of, limit=None)}
        of["outcome_verification"] = [{"id": i, "text": t, "status": "met", "evidence": "seen"} for i, t in texts.items() if i != "AC-3"]
        of["review_outcome"] = {"verdict": "approve", "criteria": oversight.criteria_fingerprint(of)}
        found = self.show(of)
        self.assertEqual((found["R-1"]["status"], found["R-2"]["status"]), ("verified", "unverified"))
        self.assertTrue(acceptance.missing_completion_evidence(of))  # the gate still asks for that one condition
        of["outcome_verification"].append({"id": "AC-3", "text": texts["AC-3"], "status": "unmet", "evidence": "A row says PASS"})
        summary = verification_status.summarize(of)
        self.assertEqual(summary["why"], "1 requirement not met: Rewrite the acceptance record so every claim matches a fresh run.")
        of["waived"] = {"AC-3": {"reason": "Later"}}
        found = self.show(of)
        self.assertEqual([(found[r]["status"], found[r]["waived"]) for r in ("R-1", "R-2")], [("verified", 0), ("verified", 1)])
        done = verification_status.summarize(of)
        self.assertEqual((done["state"], done["why"]), ("verified", "All required checks passed. 1 condition was waived, not verified."))

    def test_a_criterion_that_fits_two_requirements_is_not_guessed_into_one(self):
        found = self.show(grouped(outcome("R-1", "The gate refuses a linked texture", linked=False),
                                  outcome("R-2", "The record cites a missing file", ("AC-9", "The gate refuses what the record cites"), linked=False)))
        self.assertEqual([c["id"] for c in found["AC-9"]["conditions"]], ["AC-9"])

    def test_the_planners_link_survives_renumbering_and_one_to_nothing_is_dropped(self):
        from orchestrator import living_spec
        before = {"functional_requirements": [{"id": "R-1", "text": "Old"}]}
        spec = living_spec.normalize({"functional_requirements": [{"id": "R-1", "text": "Export works"}],
                                      "acceptance_criteria": [{"text": "A file is written", "requirement_id": "R-1"}, {"text": "It opens", "requirement_id": "R-77"}]},
                                     raw_input="Export works", previous_spec=before)
        rid = spec["functional_requirements"][0]["id"]
        self.assertNotEqual(rid, "R-1")  # that number was another requirement's
        self.assertEqual([c.get("requirement_id") for c in spec["acceptance_criteria"]], [rid, None])


class BeforeThereIsAnythingToJudgeTests(unittest.TestCase):
    def test_a_job_with_parts_still_to_build_is_not_called_incomplete(self):
        whole = {"job_id": "p", "status": "human-needed", "deferred_job_ids": ["a"], "spec": {"functional_requirements": [{"id": "R-1", "text": "Invite"}]}}
        part = {"a": {"job_id": "a", "status": "planned", "story": {"covers": ["R-1"]}}}
        self.assertEqual(verification_status.summarize(whole, find=part.get)["state"], "pending")

    def test_a_job_being_planned_or_built_says_what_will_be_checked(self):
        self.assertEqual(verification_status.upcoming(job("planned", done=()))["state"], "planned")
        self.assertEqual(verification_status.upcoming(job("executing", done=(0,)), checking=True)["state"], "pending")
        self.assertEqual(verification_status.upcoming(job("executing"), checking=True)["state"], "checking")
        built = verification_status.upcoming(job("executing"))  # no run, or one doing something else
        self.assertEqual((built["state"], built["why"]), ("pending", "The work is built. Its final checks haven't finished yet."))
        for status in ("draft", "discarded", "archived", "completed"):
            self.assertIsNone(verification_status.upcoming(job(status)), status)

    def test_only_a_run_that_is_checking_counts_as_checking(self):
        from orchestrator.web.run_progress import RunProgress, checking

        def after(*lines):
            progress = RunProgress()
            progress.feed("".join(f"{line}\n" for line in lines).encode())
            return checking(progress.snapshot())

        task = "=== SUB-TASK 2/2: Record ==="
        for lines in ((task, "=== BUILDING ==="), (task, "=== TESTING ==="), ("=== REVIEW ===",), ("[5/5] Triggering local AI review for PR #3...",)):
            self.assertTrue(after(*lines), lines)
        for lines in ((), (task,), (task, "=== IMPLEMENTATION ==="), ("=== TESTING ===", "=== PULL REQUEST ==="), ("=== REVIEW ===", "=== DEBUG LOOP ==="),
                      ("=== TESTING ===", "=== DELIVERY ==="), ("=== AI THINKING ===", "Running: pytest -q")):
            self.assertFalse(after(*lines), lines)
        self.assertFalse(checking(None))

    def test_the_job_page_goes_by_the_step_its_run_is_on(self):
        from orchestrator.web import server
        case = test_web_ui.ServerTestCase()
        case.setUp()
        self.addCleanup(case.tearDown)
        server.jobs_dir(case.root).mkdir(parents=True, exist_ok=True)
        (server.jobs_dir(case.root) / "j.json").write_text(json.dumps(job("executing")), encoding="utf-8")
        run = {"id": "r1", "job": "j", "action": "execute", "running": True, "waiting": False, "started": 1}
        for label, expected in (("Creating pull request", "pending"), ("Running tests", "checking")):
            with patch.object(server.UIHandler, "_sessions_view", lambda handler, job_id=None: [{**run, "progress": {"label": label}}]):
                _, data = case.request("GET", "/api/jobs/j")
            self.assertEqual(data["verification_status"]["state"], expected, label)

    def test_a_test_command_that_ran_nothing_is_not_called_a_failure(self):
        found = verification_status.summarize(job(test_status="failed", _test_execution={"empty_tests": True}))
        self.assertEqual((found["state"], found["why"]), ("incomplete", "The test command ran, but it executed zero tests."))
        failed = verification_status.summarize(job(test_status="failed"), failing_tests=["Gate.test_symlink"])
        self.assertEqual((failed["state"], failed["why"]), ("failed", "1 test failed: Gate.test_symlink."))


if __name__ == "__main__":
    unittest.main()
