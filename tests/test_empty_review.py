"""A reviewer that answers with nothing hasn't reviewed anything: the next model is tried, and an empty review is never posted."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "orchestrator" / "scripts"))

import llm  # noqa: E402
from model_router import ModelRole  # noqa: E402

FIRST, SECOND = "opencode/nemotron-3-ultra-free", "opencode/deepseek-v4.1-flash-free"
REVIEW = "Looks fine. No blocking problems."


def run(replies, role=ModelRole.REVIEWER):
    used = []

    def fake(model, prompt, cwd, timeout, role=None, session_id=None, images=None, **_options):
        used.append(model)
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    with patch.object(llm, "get_prioritized_models", return_value=[FIRST, SECOND]), \
         patch.object(llm, "model_usable", return_value=True), patch.object(llm, "runnable_here", return_value=True), \
         patch.object(llm, "_auth_fallback_models", return_value=[]), \
         patch.object(llm, "_run_llm_single", side_effect=fake):
        return llm.run_llm(FIRST, "REVIEW IT", allowed_models=[FIRST, SECOND], role=role), used


class EmptyReplyTests(unittest.TestCase):
    def test_an_empty_review_moves_on_to_the_next_model(self):
        (text, model, _), used = run(["", REVIEW])
        self.assertEqual((text, model, used), (REVIEW, SECOND, [FIRST, SECOND]))

    def test_whitespace_is_empty_too(self):
        (text, model, _), used = run(["  \n\t ", REVIEW])
        self.assertEqual((text, used), (REVIEW, [FIRST, SECOND]))

    def test_a_real_review_is_taken_at_once(self):
        (text, model, _), used = run([REVIEW])
        self.assertEqual((text, model, used), (REVIEW, FIRST, [FIRST]))

    def test_when_every_model_is_silent_it_fails_instead_of_returning_nothing(self):
        with self.assertRaises(RuntimeError):
            run(["", ""])

    def test_other_roles_that_may_answer_by_acting_are_not_held_to_it(self):
        (text, _, _), used = run([""], role=ModelRole.ARCHITECT)
        self.assertEqual((text, used), ("", [FIRST]))


class PostingTests(unittest.TestCase):
    SRC = (ROOT / "orchestrator/scripts/review_ready.py").read_text(encoding="utf-8")

    def test_an_empty_review_is_refused_before_it_is_saved_or_posted(self):
        guard = self.SRC.index("never write or post an empty review")
        self.assertLess(guard, self.SRC.index('gh_text("pr", "comment"'))
        self.assertLess(guard, self.SRC.index("out_path"))
        self.assertIn("raise RuntimeError", self.SRC[guard:guard + 200])  # main() records it as review_error and exits
        self.assertIn("review_error", self.SRC)


if __name__ == "__main__":
    unittest.main()
