"""Persistent execution, slice 1: an agent's question is routed by kind instead of always stopping the job
(docs/superpowers/specs/2026-12-01-persistent-execution-design.md). Asking permission or for manual testing carries on; a
technical choice is the agent's; a high-impact or costly decision always goes to the person, in YOLO too; bounded, and
never the same question answered twice."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "orchestrator" / "scripts"))
import common  # noqa: E402


class RouteTests(unittest.TestCase):
    CASES = [
        ("Task 1 is done. Should I proceed with task 2?", "permission", "continue"),
        ("Would you like me to implement the remaining screens now?", "permission", "continue"),
        ("Let me know if I should continue.", "permission", "continue"),
        ("Is it okay to proceed with the implementation?", "permission", "continue"),
        ("Could you test the rematch flow manually on a device?", "evidence", "continue"),
        ("Please verify the animation looks right.", "evidence", "continue"),
        ("Should I reuse the existing ScoreView or create a new view?", "technical", "decide"),
        ("Which file should the helper go in?", "technical", "decide"),
        ("Should I proceed with the database migration that drops the old table?", "architecture", "ask"),
        ("Should rematches be part of the paid subscription?", "product", "ask"),
        ("Do players get one free rematch or unlimited?", "question", "ask"),
    ]

    def test_each_kind(self):
        for text, kind, action in self.CASES:
            got = common.route_question(text)
            self.assertEqual((got["kind"], got["action"]), (kind, action), text)
            self.assertEqual(bool(got["answer"]), action != "ask", text)


class AnswerWithoutPersonTests(unittest.TestCase):
    def test_a_routine_question_doesnt_stop_a_job_that_isnt_yolo(self):
        job = {"job_id": "j"}
        answer = common.answer_without_person(job, "Should I continue with task 2?", "builder")
        self.assertIn("carry on", answer)
        entry = job["clarification_history"][-1]
        self.assertEqual((entry["auto"], entry["routed"], entry["asker"]), (True, "permission", "builder"))

    def test_a_product_question_still_goes_to_the_person_unless_yolo(self):
        self.assertIsNone(common.answer_without_person({"job_id": "j"}, "Do players get one free rematch or unlimited?", "builder"))
        yolo = {"job_id": "j", "yolo": True}
        self.assertIsNotNone(common.answer_without_person(yolo, "Do players get one free rematch or unlimited?", "builder"))

    def test_a_material_decision_goes_to_the_person_even_in_yolo(self):
        yolo = {"job_id": "j", "yolo": True}
        self.assertIsNone(common.answer_without_person(yolo, "Should I change the database schema to drop the scores table?", "builder"))
        self.assertNotIn("clarification_history", yolo)

    def test_never_the_same_question_twice_and_bounded(self):
        job = {"job_id": "j"}
        self.assertIsNotNone(common.answer_without_person(job, "Should I proceed?", "builder"))
        self.assertIsNone(common.answer_without_person(job, "Should I proceed?", "builder"))      # asked again: the person
        for n in range(common.MAX_ROUTED_ANSWERS - 1):
            self.assertIsNotNone(common.answer_without_person(job, f"Should I continue with task {n + 3}?", "builder"))
        self.assertIsNone(common.answer_without_person(job, "Should I continue with task 99?", "builder"))

    def test_routed_answers_dont_use_up_yolos_autoresponses(self):
        job = {"job_id": "j", "yolo": True}
        for n in range(4):
            common.answer_without_person(job, f"Should I continue with task {n + 2}?", "builder")
        self.assertTrue(common.can_autorespond(job))

    def test_the_worker_uses_it_wherever_a_builder_asks(self):
        src = (ROOT / "orchestrator" / "scripts" / "worker_run.py").read_text()
        self.assertGreaterEqual(src.count("answer_without_person(job, clarification.question, \"builder\")")
                                + src.count("answer_without_person(fresh, clarification.question, \"builder\")")
                                + src.count("answer_without_person(job, err.question, \"builder\")"), 3)  # and in each continuation
        self.assertNotIn("can_autorespond(job)", src)


if __name__ == "__main__":
    unittest.main()


class PageTests(unittest.TestCase):
    def test_the_conversation_says_a_routed_answer_wasnt_the_persons_or_yolos(self):
        app = (ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        self.assertIn('h.routed ? `↪️ Answered without stopping (${esc(ROUTED_KIND_LABEL[h.routed] || h.routed)})`', app)
        self.assertIn("filter((h) => h.auto && !h.routed);  // routed answers aren't YOLO's", app)
