"""A review that approved the code but can't be counted yet (review_recovery.py): ask for the missing lines, wait for an AI to check
the screenshots, and don't review the same code twice."""
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from orchestrator import blockers, completion_review, oversight, review_recovery as recovery

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "orchestrator" / "scripts"))
import review_ready  # noqa: E402

PATHS = [".gitignore", "src/game.ts", "src/ui.ts"]
TEST = "tests/game.test.ts > Game > moves the ship left and right clamped to screen bounds"
REVIEW = """## Blockers

None.

## Acceptance criteria

- **AC-1 Met** — `src/game.ts:27-32`; clamped.
- **AC-2 Not met** — nothing fires.

## Verdict

Approve — it's fine."""
GOOD = REVIEW.replace("- **AC-2 Not met** — nothing fires.\n", "")
CRITERIA = [{"id": "AC-1", "text": "Left and right move the ship within the screen."}]
INTENT = "INTENT PASS | src/game.ts | the ship moves and stays on screen as asked"
ERROR = ("No model could answer (tried: opencode/muse-ember-1.1-free (out of usage until Fri 12:44 AM), openrouter/nvidia/nemotron-3.5-super-vl:free "
         "(AI_APICallError: [Nvidia] broke), deepseek (no images)). Last error: x")


class MissingLines(unittest.TestCase):
    def complete(self, review, reply, passed=frozenset({TEST}), checks=("INTENT",)):
        asked = []
        got = recovery.complete(review, PATHS, list(checks), set(passed), review_ready._approves, lambda p: asked.append(p) or reply)
        return got, asked

    def test_the_lines_left_out_are_asked_for_once_and_then_count(self):
        got, asked = self.complete(GOOD, f"{INTENT}\nTEST 1 | {TEST}\n")
        self.assertEqual(len(asked), 1)
        self.assertIn(TEST, asked[0])
        self.assertNotIn("DESIGN PASS", asked[0])
        self.assertEqual(completion_review.assess(got, PATHS, "INTENT")["status"], "pass")
        outcome = review_ready.parse_review_outcome(got, CRITERIA, observed_artifacts=set(PATHS), verified_tests={TEST}, test_passed=True, require_report=True)
        self.assertFalse(outcome["missing_evidence"], outcome["unverified_criteria"])
        before = review_ready.parse_review_outcome(GOOD, CRITERIA, observed_artifacts=set(PATHS), verified_tests={TEST}, test_passed=True, require_report=True)
        self.assertTrue(before["missing_evidence"])

    def test_nothing_is_asked_when_it_is_complete_or_not_approved(self):
        whole = f"{INTENT}\n" + GOOD.replace("clamped.", f"clamped [passed: {TEST}]")
        for review in (whole, REVIEW, GOOD.replace("Approve — it's fine.", "Request changes"), GOOD.replace("None.", "- src/game.ts:3 crashes when the ship is hit")):
            with self.subTest(review=review[-40:]):
                self.assertEqual(self.complete(review, "INTENT PASS | src/game.ts | x y z w"), (review, []))

    def test_a_made_up_answer_counts_for_nothing(self):
        for reply in ("INTENT PASS | other.ts | it moves the ship as asked", "TEST 1 | tests/made-up.ts > passes", "TEST 1 | NONE", "TEST 9 | " + TEST,
                      f"{INTENT}\n{INTENT}", ""):
            with self.subTest(reply=reply):
                self.assertEqual(self.complete(GOOD, reply)[0], GOOD)

    def test_a_failing_check_is_never_asked_again(self):
        review = "INTENT FAIL | wrong.ts | it does something else entirely\n" + GOOD
        self.assertEqual(self.complete(review, INTENT, passed=())[1], [])
        failed, _ = self.complete(GOOD, "INTENT FAIL | src/game.ts | the ship leaves the screen", passed=())
        self.assertEqual(completion_review.assess(failed, PATHS, "INTENT")["status"], "fail")

    def test_a_follow_up_that_breaks_keeps_the_review(self):
        def broken(_):
            raise RuntimeError("No model could answer")
        self.assertEqual(recovery.complete(GOOD, PATHS, ["INTENT"], set(), review_ready._approves, broken), GOOD)

    def test_the_reason_names_the_problem_and_not_the_first_files(self):
        outcome = {"verdict": "approve"}
        completion_review.apply(outcome, [completion_review.assess(GOOD, PATHS, "INTENT")], "goal")
        self.assertEqual(outcome["verification_reason"], "The reviewer didn't show how the change meets the request.")
        self.assertNotIn("before_visual", outcome)


class Screenshots(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        (self.root / ".orchestrator").mkdir()
        (self.root / ".orchestrator/project.json").write_text(json.dumps({"ui_review": {"url": "http://localhost"}}))
        self.until = time.time() + 600
        self.limit = recovery.waiting_for_ai(ERROR, lambda m: {"until": self.until} if m.startswith("opencode/") else None)

    def job(self, **seen):
        job = {"title": "Arcade", "ux_review": {"revision": "abc", "capture_status": "captured", "files": ["src/pages/Game.tsx"],
                                                 "screen_list": [{"file": "game.png", "revision": "abc"}], "waiting_for_ai": self.limit, **seen}}
        outcome = {"verdict": "approve", "completion_status": "complete_verified", "feedback": "", "reviewed_commit": "abc",
                   "criteria": oversight.criteria_fingerprint(job)}
        from orchestrator import living_spec
        completion_review.apply(outcome, [dict(check="INTENT", status="pass", reason="ok"),
                                          completion_review.visual(job, self.root, "abc", ["src/pages/Game.tsx"])],
                                living_spec.intent_comparison_block(job=job))
        return {**job, "review_outcome": outcome}

    def test_it_waits_for_the_models_that_are_out_and_says_so(self):
        self.assertEqual((self.limit["kind"], self.limit["waits_for"], self.limit["until"]),
                         ("usage_limit", ["opencode/muse-ember-1.1-free"], self.until))
        job = self.job()
        self.assertEqual(recovery.screenshots_wait(job), self.limit)
        self.assertIn("out of usage", job["review_outcome"]["verification_reason"])
        with mock.patch("orchestrator.project_chat.out_of_usage", return_value={"until": self.until}), \
                mock.patch("orchestrator.scripts.model_router.local_machine_permitted", return_value=True):
            self.assertFalse(blockers.is_cleared(self.limit, self.root, job))
        with mock.patch("orchestrator.project_chat.out_of_usage", return_value=None), \
                mock.patch("orchestrator.scripts.model_router.local_machine_permitted", return_value=True):
            self.assertTrue(blockers.is_cleared(self.limit, self.root, job))

    def test_other_problems_still_stop_for_the_person(self):
        self.assertIsNone(recovery.waiting_for_ai("Browser crashed", lambda m: {"until": 1}))
        self.assertIsNone(recovery.waiting_for_ai(ERROR, lambda m: None))
        for seen in ({"capture_status": "missing"}, {"revision": "old"}, {"waiting_for_ai": None}):
            with self.subTest(seen=seen):
                self.assertIsNone(recovery.screenshots_wait(self.job(**seen)))

    def checked(self, job, **more):
        job["ux_review"] = {**{k: v for k, v in job["ux_review"].items() if k != "waiting_for_ai"}, "model": "judge",
                            "design_evidence": [{"note": "game.png uses the design system's buttons", "status": "pass"}], **more}
        return job

    def test_the_same_code_isnt_reviewed_twice(self):
        job = self.checked(self.job())
        self.assertTrue(recovery.finish_visual(job, self.root, "abc"))
        review = job["review_outcome"]
        self.assertEqual((review["missing_evidence"], review["completion_status"], review["feedback"]), (False, "complete_verified", ""))
        self.assertEqual([c["status"] for c in review["completion_checks"]], ["pass", "pass"])

    def test_anything_changed_or_failing_is_reviewed_again(self):
        self.assertFalse(recovery.finish_visual(self.checked(self.job()), self.root, "def"))
        self.assertFalse(recovery.finish_visual(self.job(), self.root, "abc"))
        self.assertFalse(recovery.finish_visual({**self.checked(self.job()), "raw_input": "Something else"}, self.root, "abc"))
        bad = self.checked(self.job(), design_evidence=[{"note": "game.png ignores the design system", "status": "fail"}])
        self.assertFalse(recovery.finish_visual(bad, self.root, "abc"))


if __name__ == "__main__":
    unittest.main()
