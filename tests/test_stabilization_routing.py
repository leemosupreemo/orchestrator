"""Stabilization, slice 4: uncertainty is resolved step by step before the person is asked. Written before the fixes.

- A technical question the code can settle is answered with what the repository already has (risk_engine's repository
  investigation), not only "decide from the code".
- Architectural uncertainty (costly to reverse, not a product or authorization matter) goes to the Senior Architect first;
  only if it says a person must decide does the job wait.
- Product direction, authorization, privacy and pricing go to the person, always (YOLO too), without asking the architect.
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "orchestrator" / "scripts"))
import common  # noqa: E402


class RepositoryTests(unittest.TestCase):
    def test_a_technical_question_is_answered_with_what_the_code_already_has(self):
        found = {"finding": "Found matching repository definitions: `LobbyStore` (Game/LobbyStore.swift:12)", "evidence": ["Game/LobbyStore.swift"]}
        with mock.patch("orchestrator.risk_engine.investigate_decision_in_repo", return_value=found):
            got = common.route_question("Should I reuse the existing lobby store or write a new one?", root=Path("."))
        self.assertEqual(got["kind"], "technical")
        self.assertIn("LobbyStore` (Game/LobbyStore.swift:12)", got["answer"])


class ArchitectTests(unittest.TestCase):
    QUESTION = "Should the match history go in a new database table or the existing save file?"

    def test_architectural_uncertainty_goes_to_the_architect_before_the_person(self):
        asked = []
        architect = lambda question: asked.append(question) or {"decide": True, "answer": "Use the existing save file; it's already versioned."}
        job = {"job_id": "j"}
        answer = common.answer_without_person(job, self.QUESTION, "builder", architect=architect)
        self.assertEqual(asked, [self.QUESTION])
        self.assertIn("existing save file", answer)
        entry = job["clarification_history"][-1]
        self.assertEqual((entry["routed"], entry["asker"]), ("architect", "builder"))

    def test_when_the_architect_says_a_person_must_decide_the_job_waits(self):
        architect = lambda question: {"decide": False, "why": "It changes what players keep."}
        self.assertIsNone(common.answer_without_person({"job_id": "j", "yolo": True}, self.QUESTION, "builder", architect=architect))

    def test_no_architect_available_means_the_person_as_before(self):
        self.assertIsNone(common.answer_without_person({"job_id": "j"}, self.QUESTION, "builder", architect=lambda q: None))

    def test_product_and_authorization_never_go_to_the_architect(self):
        architect = mock.Mock(return_value={"decide": True, "answer": "x"})
        for question in ("Should rematches be part of the paid subscription?", "Should guests be allowed to delete other players' saves (permission)?"):
            self.assertIsNone(common.answer_without_person({"job_id": "j", "yolo": True}, question, "builder", architect=architect))
        architect.assert_not_called()

    def test_the_worker_hands_the_architect_in(self):
        src = (ROOT / "orchestrator" / "scripts" / "worker_run.py").read_text()
        self.assertIn("architect=architect_for(job)", src)
        self.assertIn('architect: "the Senior Architect decided it"', (ROOT / "orchestrator" / "web" / "static" / "app.js").read_text())


if __name__ == "__main__":
    unittest.main()
