"""One decision per job: for every state a job can be in, the header's button is one that runs, and it never contradicts the evidence."""
import ast
import inspect
import json
import re
import subprocess
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

from orchestrator import acceptance, job_parts, living_spec, next_step, oversight, requirement_status, verification_status
from orchestrator.web import server
from tests.test_verification_status import PART, parent

APP = (Path(server.__file__).parent / "static" / "app.js").read_text(encoding="utf-8")
DONE, OPEN = [0, 1], [0]


def job(status="human-needed", done=DONE, proven=False, **more):
    made = {"job_id": "j", "status": status, "test_status": "passed", "raw_input": "Encrypt tokens.",
            "plan": {"tasks": [{"title": "One"}, {"title": "Two"}]}, "completed_task_indices": list(done),
            "spec": {"functional_requirements": [{"id": "FR-1", "text": "Encrypt tokens", "provenance": "explicit"},
                                                 {"id": "FR-2", "text": "Rotate the keys", "provenance": "explicit"}]}}
    living_spec.ensure_intent_baseline(made)
    if proven:
        made["review_outcome"] = {"verdict": "approve", "criteria": oversight.criteria_fingerprint(made), "reviewed_commit": "c1"}
        made["outcome_verification"] = [{"id": c["id"], "text": c["text"], "status": "met", "evidence": "test_enc.py:10",
                                         "evidence_kind": "observed", "reviewed_commit": "c1"} for c in acceptance.criteria(made, limit=None)]
    return {**made, **more}


def finding(kind, **more):
    return {"verification": {"status": "concerns", "findings": [{"id": "P-1", "kind": kind, "summary": "The original sound files", **more}]}}


REJECTED = {"status": "rejected", "comments": "Gap."}
DIGESTS = {"output_digests": {"a": "1"}}
CASES = {
    "paused": job(done=OPEN, paused_by_user={"at": time.time()}),
    "archived": job("archived"), "completed": job("completed"), "moved": job(moved_to="Mac Mini"),
    "waiting": job("executing", waiting_for={"title": "Other"}),
    "blocker": job(done=OPEN, blocker={"kind": "simulator", "title": "No simulator", "detail": "d", "at": 1}),
    "approach": job(architectural_findings=["Wrong"]),
    "decision": job(**finding("human_decision")), "prerequisite": job(**finding("external_prerequisite")),
    "suggestions": job(verification=REJECTED), "correction": job(verification={**REJECTED, "round": 9}),
    "task grew": job(done=OPEN, task_growth={"task": 0, "text": "Big."}),
    "not committed": job(passed_uncommitted={"files": ["a"]}),
    "task not done": job(done=OPEN, last_error="e", unverified_task={"error": "e", "label": "Task 2", "detail": "No code."}),
    "question": job(human_clarification_question="Which?", clarification_asker="builder"),
    "ai stopped": job(human_clarification_question="Permission denied: cannot write to the project folder.", clarification_asker="builder"),
    "usage": job(done=OPEN, last_error="usage limit reached"),
    "circular plan": job(done=[], plan={"tasks": [{"title": "A", "depends_on": ["T2"]}, {"title": "B", "depends_on": ["T1"]}]}),
    "nothing built": job(done=[], build_no_changes=True),
    "missing evidence": job(review_outcome={"missing_evidence": True}), "unreadable": job(review_outcome={"unreadable_review": True}),
    "tests unchecked": job(**DIGESTS, test_validation={"kind": "environment"}),
    "tests failing": job(**DIGESTS, test_validation={"kind": "tests", "passed": False, "failures": []}),
    "part built": job(done=OPEN), "all built, unproven": job(), "all built, error": job(last_error="boom"), "stopped": job(done=[]),
    "design": job("designing", done=[]), "failed start": job("planned", done=[], last_error="boom"),
    "uncovered": job("planned", done=[], plan={"tasks": [], "uncovered_requirements": ["FR-1"]}),
    "pending": job("planned", done=[], type="feature-plan"), "planned": job("planned", done=[], approved=True),
    "ready, proven": job("review-needed", proven=True), "ready, unproven": job("review-needed"),
    "pr, proven": job("review-needed", proven=True, pr_number=4), "pr, unproven": job("review-needed", pr_number=4),
    "ready, prerequisite": job("review-needed", **finding("external_prerequisite")),
    "ready, blocker": job("review-needed", blocker={"kind": "simulator", "title": "No simulator", "detail": "d"}),
    "fix passed, unproven": job("debugging", debug_attempts_log=[{"result": {"build_ok": True, "tests_ok": True}}]),
    "fix paused": job("debugging", debug_phase="paused"), "build failing": job("debugging", test_status="build-failed"),
    "tests fail": job("debugging", test_status="failed"), "needs a fix": job("debugging", test_status=None),
    "backlog": job("backlog", done=[]), "scheduled": job("scheduled", done=[]), "decomposed": job("decomposed"), "abandoned": job("archived", done=OPEN, restore_status="human-needed"),
    "building": job("executing", done=OPEN), "interrupted": job("executing", done=OPEN, worker_pid=999999), "failed": job("failed", done=OPEN),
}


def settled(record):
    return server._proven_state(server.job_state(record), record, None)


def page_actions():
    body = APP[APP.index("const dialogs = {"):]
    return set(server.ACTIONS) | set(re.findall(r"^  (?:async )?(\w+)\(", body[:body.index("\n};")], re.M))


class EveryStateTests(unittest.TestCase):
    def setUp(self):
        patched = mock.patch.object(server, "worker_alive", side_effect=lambda j: False if j.get("worker_pid") else None)
        patched.start()
        self.addCleanup(patched.stop)

    def test_a_job_waiting_on_the_person_always_has_one_button_that_runs(self):
        known = page_actions()
        for name, record in CASES.items():
            with self.subTest(name):
                state = settled(record)
                self.assertTrue(state["label"])
                if state["group"] == "needs_you":
                    self.assertTrue(state["next"], f"{state['label']}: nothing to press")
                if state["next"]:
                    self.assertIn(state["next"]["action"], known)

    def test_finishing_is_offered_exactly_when_the_completion_gate_allows_it(self):
        seen = set()
        for name, record in CASES.items():
            with self.subTest(name):
                before, after = server.job_state(record)["next"], settled(record)["next"]
                if before and before["action"] in next_step.FINISH:
                    allowed = not acceptance.missing_completion_evidence(record)
                    seen.add(allowed)
                    self.assertEqual(after["action"] in next_step.FINISH, allowed)
        self.assertEqual(seen, {True, False})

    def test_a_check_is_offered_only_once_everything_is_built(self):
        self.assertEqual(settled(CASES["part built"])["next"]["action"], "resume")
        built = settled(CASES["all built, unproven"])
        self.assertEqual(built["next"], verification_status.RETRY)
        self.assertEqual(built["reason"], "Everything is built. 2 requirements could not be verified. Retrying won't rebuild it.")
        for name, record in CASES.items():
            with self.subTest(name):
                if (settled(record)["next"] or {}).get("action") == "retry_verification":
                    self.assertNotIn("not_implemented", {r["status"] for r in requirement_status.rows(record)})

    def test_what_is_missing_names_its_own_way_on(self):
        self.assertEqual(settled(CASES["ready, prerequisite"])["next"],
                         {"action": "confirm_prerequisite", "label": "Confirm prerequisite", "params": {"id": "P-1"}})
        self.assertIn("No simulator", settled(CASES["ready, blocker"])["reason"])

    def test_the_fixtures_reach_the_states_a_job_can_be_in(self):
        """A new state needs a fixture here, so its button is checked like the others."""
        tree = ast.parse(textwrap.dedent(inspect.getsource(server._job_state_core)))
        named = {c.args[2].value for c in ast.walk(tree) if isinstance(c, ast.Call) and getattr(c.func, "id", "") == "state"
                 and len(c.args) > 2 and isinstance(c.args[2], ast.Constant)}
        reached = {server._job_state_core(record)["label"] for record in CASES.values()}
        elsewhere = {  # need a live run, a project on disk or a sibling job; covered by the tests of those
            "Stopping…", "Working", "Blocker cleared", "Low disk space", "Decision needed", "Plan needs correction", "Approve again",
            "Deferred slice · no plan yet", "Tests added, defects found", "Fixing", "Fix stopped", "Needs attention"}
        self.assertEqual(named - reached - elsewhere, set())


class WaiverTests(unittest.TestCase):
    def test_waiving_one_requirement_keeps_the_evidence_for_the_others(self):
        record = job("review-needed", proven=True)
        missing = record["outcome_verification"].pop()
        self.assertEqual(settled(record)["next"], verification_status.RETRY)
        record["waived"] = {missing["id"]: {"reason": "Not needed"}}
        self.assertEqual({r["status"] for r in requirement_status.rows(record)}, {"verified", "waived"})
        self.assertEqual(settled(record)["next"]["action"], "complete")
        del record["waived"]  # taken back: that one has to be proven again, and only that one
        self.assertEqual([r["status"] for r in requirement_status.rows(record)], ["unverified", "verified"])
        self.assertEqual(settled(record)["next"], verification_status.RETRY)

    def test_a_waiver_settles_what_the_last_review_said_about_that_requirement_only(self):
        from orchestrator import acceptance
        from orchestrator.scripts.review_ready import parse_review_outcome
        base = job("review-needed", proven=True)
        wanted = acceptance.criteria(base, limit=None)
        kept, waived = wanted

        def reviewed(kept_says="Met, seen in app.py:12", blockers="None", **over):
            text = (f"## Blockers\n{blockers}\n\n## Acceptance criteria\n- {kept['id']}: {kept['text']}: {kept_says}\n"
                    f"- {waived['id']}: {waived['text']}: Can't tell, the files are missing\n\n## Verdict\nApprove")
            outcome = parse_review_outcome(text, expected_criteria=wanted)
            return {**base, "review_outcome": {**base["review_outcome"], **outcome, **over}, "outcome_verification":
                    [{**base["outcome_verification"][0], **r} for r in outcome["outcome_verification"]]}

        def gaps(record):
            return acceptance.missing_completion_evidence({**record, "waived": {waived["id"]: {"reason": "No files"}}})

        self.assertTrue(acceptance.missing_completion_evidence(reviewed()))  # not waived: it holds the job
        self.assertEqual(gaps(reviewed()), [])
        self.assertTrue(gaps(reviewed(kept_says="Can't tell")))
        self.assertTrue(gaps(reviewed(kept_says="Not met, it crashes")))
        self.assertTrue(gaps(reviewed(unreviewed_files=["big.py"])))
        self.assertTrue(gaps(reviewed(unsupported_blockers=["It may be slow"])))
        self.assertTrue(gaps(reviewed(needs_changes=True)))

    def test_a_prerequisite_stops_blocking_once_all_it_held_up_is_waived(self):
        record = job("review-needed", proven=True, **finding("external_prerequisite", requirement_ids=["FR-2"]))
        self.assertEqual(settled(record)["next"]["action"], "confirm_prerequisite")
        record["waived"] = {"FR-2": {"reason": "No files"}}
        self.assertEqual(settled(record)["next"]["action"], "complete")

    def test_the_card_offers_a_waiver_only_for_what_is_blocked(self):
        start = APP.index("const REQUIREMENT_STATUS = {")
        button = APP[APP.index("function outcomeButton("):]
        rows = [{"id": f"FR-{n}", "text": s, "status": s, "why": ""} for n, s in enumerate(requirement_status.ORDER)]
        script = ("const esc = String, plural = (n, w) => `${n} ${w}`;\n" + button[:button.index("\n}\n") + 3] + APP[start:APP.index("pages.job = async", start)]
                  + f"\nconst outcomes = {json.dumps([{"label": r["text"], "status": r["status"], "conditions": [r]} for r in rows])};\nconsole.log(JSON.stringify([outcomesHtml(outcomes, 'j'), outcomesHtml(outcomes)]));")
        here, elsewhere = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)
        self.assertEqual(re.findall(r'data-target="([^"]*)"( data-undo)?', here), [("FR-1", ""), ("FR-4", " data-undo")])
        self.assertNotIn("<button", elsewhere)  # a job on another computer is only shown


class JobOfPartsTests(unittest.TestCase):
    def state(self, record, result, part=PART, **more):
        fp = job_parts.fingerprint(record)
        record = {**record, "outcome_verification": {"result": result, "requirements": fp, "fingerprint": fp, "at": time.time(), **more}}
        with tempfile.TemporaryDirectory() as tmp:
            find = {"mp": record, "p1": part}.get
            summary = {"id": "mp", "state": server.job_state(record, find=find)}
            return server.with_parts(summary, record, Path(tmp), find)["state"]

    def test_a_job_is_not_finished_before_its_parts_are(self):
        self.assertIsNone(self.state(parent(), None, part={**PART, "status": "executing"})["next"])
        self.assertEqual(self.state(parent(), "passed")["next"]["action"], "complete")

    def test_the_header_has_the_button_for_the_final_check(self):
        for status in ("review-needed", "decomposed"):
            with self.subTest(status):
                self.check_the_final_check_button(parent(status=status))

    def check_the_final_check_button(self, whole):
        self.assertEqual(self.state(whole, None)["next"], {"action": "final_check", "label": "Run now"})
        self.assertIsNone(self.state(whole, "running")["next"])
        self.assertEqual(self.state(whole, "failed")["next"]["action"], "fix_part")
        stuck = self.state(whole, "unverified", reason="The review didn't run.")
        self.assertEqual((stuck["group"], stuck["next"]), ("needs_you", {"action": "final_check", "label": "Retry verification"}))
        self.assertIn("The review didn't run.", stuck["reason"])


class UnverifiedTests(unittest.TestCase):
    """Which requirements are unverified, why, and whether checking again can settle them."""

    def test_each_unverified_requirement_says_why_and_whether_retrying_helps(self):
        found = verification_status.summarize(job(), head="c1")
        self.assertEqual([(r["text"], r["why"]) for r in found["requirements"] if r["status"] == "unverified"],
                         [("Encrypt tokens", "No check has looked at it yet."), ("Rotate the keys", "No check has looked at it yet.")])
        self.assertIs(found["retry_helps"], True)
        self.assertIs(verification_status.summarize(job(test_status="failed"), head="c1")["retry_helps"], False)

    def test_a_job_whose_parts_are_all_set_aside_is_never_sent_to_check_or_finish_them(self):
        whole = {**json.loads(json.dumps(parent())), "status": "review-needed"}
        ids = job_parts.part_ids(whole)
        whole["parts_set_aside"] = {i: {"reason": "Not needed", "at": 1} for i in ids}
        find = {whole["job_id"]: whole, **{i: {**PART, "job_id": i, "status": "planned"} for i in ids}}.get
        self.assertIn("without your decision", verification_status.summarize(whole, find=find, head="c1")["why"])
        whole["waived"] = {r["id"]: {"reason": "Not needed", "at": 1} for r in whole["spec"]["functional_requirements"]}
        found = verification_status.summarize(whole, find=find, head="c1")
        self.assertEqual((found["state"], found["action"]), ("decision", None))
        self.assertIn("nothing left to build or verify", found["why"])
        self.assertNotIn("Finish what's left", found["next"])


if __name__ == "__main__":
    unittest.main()
