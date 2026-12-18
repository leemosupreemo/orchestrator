"""The same request, requirement or criterion is sent to a model once, and nothing is lost by saying it once."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT_DIR))
sys.path.insert(0, str(ROOT_DIR / "orchestrator" / "scripts"))

import llm  # noqa: E402
import review_ready  # noqa: E402
import run_builder  # noqa: E402
from orchestrator import acceptance, living_spec  # noqa: E402

REQUEST = "Export every record as a CSV file from the settings page, keeping the column order the table shows. " * 3
REQUIREMENT = "The export keeps the column order of the table."


def spec() -> dict:
    return {
        "title": "Export", "intent": "Let people take their records elsewhere", "expected_outcome": "A CSV downloads",
        "functional_requirements": [{"id": "FR1", "text": REQUIREMENT, "provenance": "explicit", "source": "request"}],
        "non_goals": [{"text": "No scheduled exports", "provenance": "explicit"}],
        "assumptions": [{"text": "UTF-8 encoding", "reason": "the common default"}],
        "acceptance_criteria": [{"text": "A downloaded file opens with one row per record", "provenance": "inferred"}],
    }


class PlanningContextTests(unittest.TestCase):
    def test_pass_b_refers_to_what_the_intent_block_already_words(self):
        raw = REQUEST + "\n\n## Attachments\nnotes.txt"
        intent = living_spec.intent_comparison_block(raw_input=raw, spec=spec())  # as new_job builds Pass B
        sent = (intent + living_spec.pass_b_context(spec(), {}, stated=intent)
                + "\nRaw input:\n" + living_spec.without_restated(raw, intent))
        for text in (REQUEST.strip(), REQUIREMENT, "Let people take their records elsewhere", "No scheduled exports", "UTF-8 encoding"):
            self.assertEqual(sent.count(text), 1, text)
        self.assertIn("FR1 [explicit] wording above (source: request)", sent)  # provenance survives
        self.assertIn("## Attachments\nnotes.txt", sent)
        self.assertIn("A downloaded file opens with one row per record", sent)

    def test_nothing_is_replaced_that_the_intent_block_does_not_quote(self):
        self.assertEqual(living_spec.without_restated(REQUEST, "something else"), REQUEST)
        self.assertEqual(living_spec.without_restated("Short ask", "Short ask"), "Short ask")
        self.assertIn(REQUIREMENT, living_spec.pass_b_context(spec(), {}))


class ReviewContextTests(unittest.TestCase):
    def test_the_brief_drops_only_criteria_the_review_states_itself(self):
        job = {"spec": {"functional_requirements": [{"id": "R-1", "text": "Play"}],
                        "acceptance_criteria": [{"id": "AC-1", "text": "A match can be rejoined"}, {"id": "R-1", "text": "Play"}]}}
        stated = acceptance.block(job, limit=None)
        brief = "# Final review\n\nJudge it whole.\n\n## Acceptance criteria\n\n- A match can be rejoined\n- R-1: Play\n"
        self.assertNotIn("rejoined", review_ready.without_repeated_criteria(brief, stated))
        extra = brief + "- Something only the brief says\n"
        self.assertEqual(review_ready.without_repeated_criteria(extra, stated), extra)
        self.assertEqual(review_ready.without_repeated_criteria(brief, ""), brief)

    def test_an_identical_intent_block_is_already_sent_once(self):
        block = living_spec.intent_comparison_block(raw_input=REQUEST)
        sent, _ = llm.budget_prompt_context(f"Review.\n{block}Brief:\n# Final review\n\n{block}", role="reviewer")
        self.assertEqual(sent.count("Original request (verbatim)"), 1)


class BuilderBriefTests(unittest.TestCase):
    def test_the_builders_brief_leaves_out_what_only_helps_a_person_read_it(self):
        job = {"type": "feature-plan", "title": "Export", "plan": {"summary": "Add the export", "likely_files": []}}
        person, model = run_builder.make_brief(job), run_builder.make_brief(job, for_model=True)
        for note in ("No issue linked", "None listed yet", "Prefer reusing or extending"):
            self.assertIn(note, person)
            self.assertNotIn(note, model)
        self.assertNotIn("## Likely files", model)
        for kept in ("Add the export", "Export", "done when the summary above is met"):
            self.assertIn(kept, model)
        self.assertLess(len(model), len(person))


if __name__ == "__main__":
    unittest.main()
