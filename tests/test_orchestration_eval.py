"""The orchestration evaluation's own arithmetic, and that its saved baseline covers what it runs. The jobs themselves are run by hand
(`python3 -m tests.e2e.orchestration_eval`, docs/orchestration-evaluation.md), never with the ordinary tests or jobs."""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from orchestrator import blockers
from tests.e2e import orchestration_eval as E


def row(**over):
    return {"ends": "ok", "as_expected": True, "verified": True, "stopped_because": None, "first_pass": True, "interventions": 0, "corrections": 0, "unneeded_files": [],
            "model_calls": 4, "avoidable_attempts": 0, "tokens": 1000, "recurring_problems": 0, "seconds": 10.0, **over}


class Comparing(unittest.TestCase):
    def test_each_measure_is_judged_in_its_own_direction(self):
        worse = {"verified": False, "first_pass": False, "interventions": 1, "corrections": 2, "unneeded_files": ["a"], "avoidable_attempts": 1, "model_calls": 5,
                 "tokens": 1100}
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
        self.assertEqual(E.unusable(json.loads(E.BASELINE.read_text())["scenarios"]), [])


class Judging(unittest.TestCase):
    def good(self):
        return {name: row(**({"ends": "needs_person", "verified": False, "stopped_because": asked["stops"]} if "stops" in asked else {}))
                for name, asked in E.SCENARIOS.items()}

    def run_main(self, rows, *args, baseline=None):
        with tempfile.TemporaryDirectory() as tmp, patch.object(E, "BASELINE", Path(tmp) / "baseline.json"), patch.object(E, "run", side_effect=rows.get), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            if baseline is not None:
                E.BASELINE.write_text(baseline if isinstance(baseline, str) else json.dumps({"scenarios": baseline}))
            return E.main(list(args)), E.BASELINE.read_text() if E.BASELINE.exists() else None

    def test_a_wrong_ending_fails_even_when_the_baseline_had_it_too(self):
        crashed = {**self.good(), "failed_verification": row(ends="needs_person", verified=False, stopped_because="something else: name 'x' is not defined")}
        self.assertEqual(self.run_main(crashed, baseline=self.good())[0], 1)
        self.assertEqual(self.run_main(crashed, baseline=crashed)[0], 2)
        self.assertEqual(self.run_main(self.good(), baseline=self.good())[0], 0)

    def test_what_stopped_the_job_is_read_from_the_job(self):
        self.assertEqual(E.stop_reason({"required_resources": [{"name": "Licensed word list folder"}], "last_error": "Still missing: Licensed word list folder."}), E.REFERENCE)
        self.assertEqual(E.stop_reason({"last_error": f"{blockers.NO_CAPABLE_MODEL}: it has to run commands."}), E.NO_MODEL)
        self.assertEqual(E.stop_reason({"final_verification": {"result": "failed"}}), E.TOGETHER)
        crashed = E.stop_reason({"final_verification": {"result": "failed"}, "required_resources": [{"name": "List"}], "last_error": "name 'x' is not defined"})
        self.assertIn("something else", crashed)

    def test_only_a_whole_run_that_ended_as_it_should_replaces_the_baseline(self):
        bad = {**self.good(), "feature": row(ends="needs_person", verified=False, stopped_because="something else: no")}
        self.assertEqual(self.run_main(bad, "--save-baseline", baseline="kept"), (1, "kept"))
        code, saved = self.run_main(self.good(), "--save-baseline", baseline="kept")
        self.assertEqual((code, E.unusable(json.loads(saved)["scenarios"])), (0, []))

    def test_a_baseline_that_says_nothing_is_refused(self):
        good = self.good()
        for broken in ("not json", "{}", {}, {k: v for k, v in good.items() if k != "feature"}, {**good, "old": row()},
                       {**good, "feature": row(tokens=None)}, {**good, "feature": row(tokens=float("nan"))}, {**good, "feature": row(unneeded_files=0)}):
            self.assertEqual(self.run_main(good, baseline=broken)[0], 2, broken if isinstance(broken, str) else "rows")


if __name__ == "__main__":
    unittest.main()
