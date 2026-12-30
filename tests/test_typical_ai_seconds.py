"""The usual time of a model's AI turn, from what this computer recorded: what the progress bar paces a long call by."""
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from orchestrator import step_timings
from orchestrator.web import server
from orchestrator.web.run_progress import RunProgress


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


def session(runtime: Path):
    """A run with just what the lookup needs, whose computer's runtime folder is `runtime`."""
    run = object.__new__(server.PtySession)
    run.cwd = runtime
    return run


class RunLookupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.runtime = Path(self.tmp.name)
        patcher = mock.patch.object(server, "runtime_dir", lambda root: root)
        patcher.start()
        self.addCleanup(patcher.stop)

    def record(self, *seconds, model="m"):
        file = step_timings.path(self.runtime)
        file.parent.mkdir(parents=True, exist_ok=True)
        with file.open("a") as out:
            for s in seconds:
                out.write(json.dumps(row(s, model=model)) + "\n")

    def test_a_run_reads_this_computers_recorded_turns(self):
        self.record(10, 20, 30)
        self.assertEqual(session(self.runtime)._typical_ai_seconds("m"), 20)
        self.assertIsNone(session(self.runtime)._typical_ai_seconds("never-seen"))

    def test_no_history_file_is_no_answer(self):
        self.assertIsNone(session(self.runtime)._typical_ai_seconds("m"))

    def test_an_unreadable_history_is_no_answer_not_an_error(self):
        with mock.patch.object(step_timings, "load", side_effect=OSError("disk")):
            self.assertIsNone(session(self.runtime)._typical_ai_seconds("m"))

    def test_the_file_is_read_once_a_minute_not_on_every_snapshot(self):
        self.record(10, 20, 30)
        run = session(self.runtime)
        with mock.patch.object(step_timings, "load", wraps=step_timings.load) as load:
            for _ in range(5):
                run._typical_ai_seconds("m")
            self.assertEqual(load.call_count, 1)
            run._timing_history = (time.time() - 61, run._timing_history[1])
            run._typical_ai_seconds("m")
            self.assertEqual(load.call_count, 2)

    def test_a_progress_view_paced_by_the_run_moves_with_a_real_call(self):
        self.record(100, 100, 100)
        run = session(self.runtime)
        progress = RunProgress()
        progress.typical = run._typical_ai_seconds
        progress.feed(b"[2/4] Implementing the change\n")
        progress.feed(b"      - Running LLM (m, timeout=600s)...\n")
        waiting = progress.snapshot()["percent"]
        progress.calls[0]["since"] -= 120
        self.assertGreater(progress.snapshot()["percent"], waiting)


class PacingEdgeTests(unittest.TestCase):
    def paced(self, feed, usual=100, age=150):
        progress = RunProgress()
        progress.typical = lambda model: usual
        progress.feed(feed)
        progress.feed(b"      - Running LLM (m, timeout=600s)...\n")
        progress.calls[0]["since"] = time.time() - age
        return progress

    def test_a_call_that_ended_stops_pacing_but_keeps_what_it_earned(self):
        progress = self.paced(b"[2/4] Implementing the change\n")
        earned = progress.snapshot()["percent"]
        progress.calls.clear()
        self.assertEqual(progress.snapshot()["percent"], earned)

    def test_a_finished_run_is_not_paced(self):
        progress = self.paced(b"[2/4] Implementing the change\n")
        snap = progress.snapshot(running=False)
        self.assertIsNone(snap["percent"])

    def test_a_frozen_view_keeps_the_last_figure(self):
        progress = self.paced(b"[2/4] Implementing the change\n")
        shown = progress.snapshot()["percent"]
        progress.calls[0]["since"] -= 1000
        self.assertEqual(progress.snapshot(frozen=True)["percent"], shown)

    def test_no_numbered_step_means_nothing_to_pace(self):
        self.assertIsNone(self.paced(b"hello\n").snapshot()["percent"])

    def test_plan_tasks_are_paced_within_their_task(self):
        progress = self.paced(b'[2/4] Implementing\n[progress] {"event":"start","stage":"implement","tasks_done":1,"tasks_total":4}\n')
        before = progress.snapshot()["percent"]
        self.assertGreaterEqual(before, 25)
        self.assertLess(before, 50)

    def test_the_cap_holds_however_long_it_runs(self):
        progress = self.paced(b"[2/4] Implementing the change\n", age=10**7)
        self.assertLessEqual(progress.snapshot()["step_fraction"], RunProgress.CREEP_CAP)


if __name__ == "__main__":
    unittest.main()
