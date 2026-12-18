from __future__ import annotations

import unittest

from tests.e2e import quality_benchmark as benchmark


class BenchmarkTests(unittest.TestCase):
    def test_counts_regressions_and_false_holds(self):
        rows = [
            {"expected": "regression", "control": {"reached_review": True}, "enforced": {"reached_review": False}},
            {"expected": "regression", "control": {"reached_review": True}, "enforced": {"reached_review": True}},
            {"expected": "acceptable", "control": {"reached_review": True}, "enforced": {"reached_review": False}},
            {"expected": "acceptable", "control": {"reached_review": True}, "enforced": {"reached_review": True}},
        ]
        claims = benchmark.summarize(rows)
        self.assertEqual(claims["control"]["regressions_reaching_review"], 2)
        self.assertEqual(claims["enforced"]["regressions_reaching_review"], 1)
        self.assertEqual(claims["enforced"]["acceptable_changes_held"], 1)

    def test_a_divergent_candidate_invalidates_the_pair(self):
        run = {"baseline_tree": "a", "candidate_tree": "b", "audit": ["complex_function"]}
        with self.assertRaisesRegex(RuntimeError, "candidate trees differ"):
            benchmark.compare("case", "regression", run, {**run, "candidate_tree": "c"})

    def test_a_missed_regression_is_kept_in_the_report(self):
        run = {"baseline_tree": "a", "candidate_tree": "b", "audit": [], "reached_review": True}
        row = benchmark.compare("case", "regression", run, run, "complex_function")
        self.assertEqual(row["expected_finding"], "complex_function")
        self.assertEqual(benchmark.summarize([row])["enforced"]["regressions_reaching_review"], 1)
