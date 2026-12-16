"""The orchestration evaluation's own arithmetic, and that its saved baseline covers what it runs. The jobs themselves are run by hand
(`python3 -m tests.e2e.orchestration_eval`, docs/orchestration-evaluation.md), never with the ordinary tests or jobs."""
import json
import unittest

from tests.e2e import orchestration_eval as E


def row(**over):
    return {"ends": "ok", "as_expected": True, "verified": True, "first_pass": True, "interventions": 0, "corrections": 0, "unneeded_files": [],
            "model_calls": 4, "avoidable_attempts": 0, "tokens": 1000, "recurring_problems": 0, "seconds": 10.0, **over}


class Comparing(unittest.TestCase):
    def test_each_measure_is_judged_in_its_own_direction(self):
        worse = {"verified": False, "first_pass": False, "interventions": 1, "corrections": 2, "unneeded_files": ["a"], "avoidable_attempts": 1, "model_calls": 5,
                 "tokens": 1100, "as_expected": False}
        self.assertEqual(set(worse), set(E.JUDGED))
        for key, value in worse.items():
            self.assertEqual([len(x) for x in E.compare({"a": row(**{key: value})}, {"a": row()})], [1, 0], key)
            self.assertEqual([len(x) for x in E.compare({"a": row()}, {"a": row(**{key: value})})], [0, 1], key)

    def test_time_small_token_changes_and_new_scenarios_are_not_judged(self):
        self.assertEqual(E.compare({"a": row(seconds=99, tokens=1040), "new": row(verified=False)}, {"a": row()}), ([], []))

    def test_the_summary_counts_tokens_only_for_verified_outcomes(self):
        made = E.summarize({"a": row(), "b": row(verified=False, first_pass=False, tokens=9000, interventions=1)})
        self.assertEqual((made["verified"], made["tokens_per_verified"], made["interventions_per_job"]), (1, 1000.0, 0.5))

    def test_the_baseline_has_every_scenario_ending_as_it_should(self):
        saved = json.loads(E.BASELINE.read_text())["scenarios"]
        self.assertEqual(set(saved), set(E.SCENARIOS))
        self.assertEqual([name for name, r in saved.items() if not r["as_expected"]], [])


if __name__ == "__main__":
    unittest.main()
