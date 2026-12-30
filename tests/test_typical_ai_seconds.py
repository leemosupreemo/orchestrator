"""The usual time of a model's AI turn, from what this computer recorded: what the progress bar paces a long call by."""
import unittest

from orchestrator import step_timings


def row(seconds, model="m", ok=True, attempt="first", step="ai"):
    return {"step": step, "model": model, "seconds": seconds, "ok": ok, "attempt": attempt}


class TypicalAiSecondsTests(unittest.TestCase):
    def test_it_is_the_median_of_that_models_successful_first_turns(self):
        history = [row(10), row(100), row(30), row(500, model="other"), row(900, ok=False), row(900, attempt="repair"), row(5, step="build")]
        self.assertEqual(step_timings.typical_ai_seconds(history, "m"), 30)

    def test_an_even_count_averages_the_middle_two(self):
        self.assertEqual(step_timings.typical_ai_seconds([row(10), row(20), row(30), row(40)], "m"), 25)

    def test_too_few_turns_is_no_answer_instead_of_a_guess(self):
        self.assertIsNone(step_timings.typical_ai_seconds([row(10), row(20)], "m"))
        self.assertIsNone(step_timings.typical_ai_seconds([], "m"))

    def test_only_the_newest_turns_count(self):
        history = [row(1000)] * 5 + [row(10)] * 30
        self.assertEqual(step_timings.typical_ai_seconds(history, "m"), 10)

    def test_junk_rows_are_skipped(self):
        history = [row("x"), row(None), row(-5), row(0), row(10), row(20), row(30)]
        self.assertEqual(step_timings.typical_ai_seconds(history, "m"), 20)


if __name__ == "__main__":
    unittest.main()
