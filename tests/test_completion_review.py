import json
from pathlib import Path
import tempfile
import unittest

from orchestrator import completion_review as review, living_spec, oversight


class CompletionReview(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / ".orchestrator").mkdir()
        (self.root / ".orchestrator/project.json").write_text(json.dumps({"ui_review": {"url": "http://localhost"}}))
        self.paths = ["src/pages/Settings.tsx"]

    def test_wrong_file_bare_approval_and_duplicate_do_not_prove_intent(self):
        line = "INTENT PASS | wrong.py | saves the setting on submit"
        good = line.replace("wrong.py", self.paths[0])
        for answer in ("Approve", line, good + "\n" + good, "INTENT PASS | src/pages/Settings.tsx | yes"):
            outcome = {"verdict": "approve"}
            review.apply(outcome, [review.assess(answer, self.paths, "INTENT")], "goal")
            self.assertTrue(outcome["missing_evidence"])
            self.assertFalse(outcome.get("needs_changes"))
        self.assertEqual(review.assess(good, self.paths, "INTENT")["status"], "pass")

    def test_one_section_can_block_even_when_the_reviewer_approves(self):
        line = "DESIGN FAIL | src/pages/Settings.tsx | duplicates the save control and loses focus"
        failed = review.assess(line, self.paths, "DESIGN")
        outcome = dict(verdict="approve", blocker_ids=["B1"])
        review.apply(outcome, [dict(status="pass"), failed, failed], "request")
        self.assertEqual(outcome["verdict"], "request_changes")
        self.assertTrue(outcome["needs_changes"])
        self.assertEqual(outcome["blocker_ids"], ["B1", "completion-design"])

    def test_visual_requires_current_capture_and_reference(self):
        record: dict = dict(model="judge", revision="abc", screen_list=[dict(file="form.png", revision="abc")])
        job: dict = dict(ux_review=record, yolo=True)
        for note, status in [("good", "unknown"), ("old-form.png looks fine", "unknown"),
                             ("form.png uses native toggles", "pass")]:
            record["design_evidence"] = [dict(note=note, status="pass")]
            self.assertEqual((review.visual(job, self.root, "abc", self.paths) or {})["status"], status)
        self.assertEqual((review.visual(job, self.root, "def", self.paths) or {})["status"], "unknown")
        record["screen_list"][0]["revision"] = "old"
        self.assertEqual((review.visual(job, self.root, "abc", self.paths) or {})["status"], "unknown")
        self.assertIsNone(review.visual(job, self.root, "abc", ["backend.py"]))
        self.assertIsNone(review.visual(dict(integrated_review=True), self.root, "abc", self.paths))
        (self.root / ".orchestrator/project.json").unlink()
        self.assertEqual((review.visual(job, self.root, "abc", self.paths) or {})["status"], "unknown")
        record["screen_list"][0]["revision"] = "abc"
        self.assertEqual((review.visual(job, self.root, "abc", self.paths) or {})["status"], "pass")
        (self.root / ".orchestrator/project.json").write_text('{"ui_review":{"review_changes":false}}')
        self.assertEqual((review.visual(job, self.root, "abc", self.paths) or {})["status"], "unknown")

    def test_intent_changes_invalidate_approval(self):
        job: dict = dict(raw_input="Save locally")
        outcome = dict(reviewed_commit="abc")
        review.apply(outcome, [dict(status="pass")], living_spec.intent_comparison_block(job=job))
        job["review_outcome"] = outcome
        self.assertTrue(oversight.review_current(job, "abc")[0])
        job["raw_input"] = "Sync across devices"
        self.assertFalse(oversight.review_current(job, "abc")[0])
