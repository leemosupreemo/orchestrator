import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from orchestrator import step_timings

JOB = {"job_id": "20261129-feature_task_2", "task_of": "20261129-feature", "type": "feature-plan",
       "plan": {"tasks": [{"title": "a"}, {"title": "b", "complexity": "small"}], "summary": "secret plan text"}}


class StepTimingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.runtime = Path(self.tmp.name)
        self.patch = patch.object(step_timings, "computer", lambda: "Pro")
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def test_a_step_is_recorded_with_its_task_computer_and_model(self):
        step_timings.record(self.runtime, JOB, "ai", 42.123, ok=True, model="claude-opus", attempt="first", role="builder")
        [row] = step_timings.load(self.runtime)
        self.assertEqual({k: row[k] for k in ("job", "task", "step", "seconds", "ok", "computer", "model", "attempt", "role")},
                         {"job": "20261129-feature", "task": 2, "step": "ai", "seconds": 42.12, "ok": True, "computer": "Pro",
                          "model": "claude-opus", "attempt": "first", "role": "builder"})

    def test_a_tasks_profile_travels_with_its_timings(self):
        job = {**JOB, "task_profiles": [{"task": 2, "reasoning": "high", "compute": "low", "risk": "high"}]}
        step_timings.record(self.runtime, job, "build", 5.0, ok=True)
        row = step_timings.load(self.runtime)[0]
        self.assertEqual((row["reasoning"], row["compute"], row["risk"]), ("high", "low", "high"))

    def test_nothing_about_the_projects_content_is_kept(self):
        step_timings.record(self.runtime, JOB, "build", 3.0, ok=False, output=["lines"], files={"a": 1})
        text = step_timings.path(self.runtime).read_text()
        self.assertNotIn("secret plan text", text)
        self.assertNotIn("lines", text)  # only plain values are kept

    def test_a_whole_job_has_no_task_number(self):
        step_timings.record(self.runtime, {"job_id": "j1", "type": "bug-fix"}, "test", 10, ok=True, full_suite=True)
        row = step_timings.load(self.runtime)[0]
        self.assertEqual((row["job"], row["task"], row["full_suite"]), ("j1", None, True))

    def test_a_tasks_own_time_is_its_first_attempt_where_it_ran(self):
        rows = [{"job": "j", "task": 1, "step": "ai", "attempt": "first", "computer": "Pro", "compute": "high", "seconds": 100},
                {"job": "j", "task": 1, "step": "build", "computer": "Pro", "compute": "high", "seconds": 20},
                {"job": "j", "task": 1, "step": "ai", "attempt": "repair", "computer": "Pro", "seconds": 50},   # a fix attempt
                {"job": "j", "task": 1, "step": "remote", "computer": "Pro", "seconds": 999},                  # not its own steps
                {"job": "j", "task": None, "step": "test", "computer": "Pro", "seconds": 7},                   # the whole job
                {"job": "k", "task": 2, "step": "test", "computer": "Air", "compute": "low", "seconds": 30}]
        self.assertEqual(step_timings.task_seconds(rows), {("j", 1, "Pro"): {"seconds": 120.0, "compute": "high"},
                                                           ("k", 2, "Air"): {"seconds": 30.0, "compute": "low"}})

    def test_the_file_keeps_only_its_newest_lines(self):
        with patch.object(step_timings, "MAX_LINES", 5):
            for i in range(40):
                step_timings.record(self.runtime, {"job_id": f"j{i}"}, "build", i)
        rows = step_timings.load(self.runtime)
        self.assertLessEqual(len(rows), 40)
        self.assertEqual(rows[-1]["job"], "j39")
        self.assertLess(len(rows), 40)

    def test_recording_never_fails_a_job(self):
        blocked = self.runtime / "state"
        blocked.write_text("a file where the folder should be")
        step_timings.record(self.runtime, JOB, "ai", 1.0)  # no exception
        self.assertEqual(step_timings.load(self.runtime), [])


if __name__ == "__main__":
    unittest.main()
