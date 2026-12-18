"""A run whose process has ended is over for everyone at once, whatever happens to what is done about it afterwards, and its steps and
activity say what the worker reported rather than what can be guessed from it moving on."""
import contextlib
import io
import os
import signal
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from orchestrator.web import server as ui
from orchestrator.web.run_progress import RunProgress
from orchestrator.web.run_timeline import RunTimeline, from_log


def until(said, seconds=8.0):
    end = time.monotonic() + seconds
    while not said() and time.monotonic() < end:
        time.sleep(0.02)
    return said()


class ExitTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        quiet = contextlib.redirect_stderr(io.StringIO())   # what went wrong afterwards is printed for the service's log
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)

    def run_it(self, code="print('hello')", **more):
        return ui.PtySession("r1", "execute", "Build", [sys.executable, "-c", code], self.root, dict(os.environ), **more)

    def test_a_cleanup_or_summary_that_hangs_does_not_keep_the_run_going(self):
        hold = threading.Event()
        self.addCleanup(hold.set)
        for hung in ("cleanup", "summary"):
            with self.subTest(hung), mock.patch.object(ui.run_result, "summarize", side_effect=lambda *a, **k: hold.wait(30) if hung == "summary" else None), \
                    mock.patch.object(ui, "SETTLE_SECONDS", 0.3):
                session = self.run_it(on_exit=(lambda: hold.wait(30)) if hung == "cleanup" else None)
                self.assertTrue(until(lambda: not session.running))
                ended, began = session.ended, time.monotonic()
                shown = session.summary()
                self.assertLess(time.monotonic() - began, 3)            # asking what it found is bounded too
                self.assertEqual((shown["running"], shown["exit_code"], shown["ended"], shown["result"]), (False, 0, ended, None))
                self.assertEqual(session.timeline()["steps"][-1]["status"], "done")
                self.assertTrue(session.read(0, 0)[2])                  # its terminal is finished as well

    def test_a_cleanup_or_summary_that_fails_still_releases_and_records_the_run(self):
        released, finished = [], []
        with mock.patch.object(ui.run_result, "summarize", side_effect=ValueError("odd output")), mock.patch.object(ui.job_runs, "record") as record:
            session = self.run_it("import time; time.sleep(0.3); raise SystemExit(3)", on_exit=lambda: released.append(1) or 1 / 0, on_finish=finished.append)
            session.job_id = "job-1"
            self.assertTrue(until(lambda: finished))
        self.assertEqual((session.exit_code, released, finished, session.result), (3, [1], [session], None))
        self.assertEqual(record.call_args[0][1]["exit_code"], 3)

    def test_output_nobody_can_parse_does_not_end_or_hang_it(self):
        with mock.patch.object(RunTimeline, "feed", side_effect=RuntimeError("bad line")):
            session = self.run_it("import sys,time; print('a', flush=True); time.sleep(0.4); sys.exit(4)")
            time.sleep(0.2)
            self.assertTrue(session.running)
            self.assertTrue(until(lambda: not session.running))
        self.assertEqual(session.exit_code, 4)

    def test_a_process_it_left_behind_that_keeps_printing_does_not_keep_it_going(self):
        left = "import time\nfor _ in range(400): print('still here', flush=True); time.sleep(0.05)"
        with mock.patch.object(ui, "DRAIN_SECONDS", 0.5):
            session = self.run_it(f"import subprocess,sys; p=subprocess.Popen([sys.executable,'-c',{left!r}],start_new_session=True); print('pid', p.pid, flush=True)")
            self.assertTrue(until(lambda: not session.running))
        self.assertLess(session.ended - session.started, 4)
        pid = int(bytes(session._buffer).split(b"pid ")[1].split()[0])
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)

    def test_a_run_whose_reader_is_stuck_is_ended_from_its_process(self):
        hold = threading.Event()
        manager = ui.SessionManager()
        try:
            with mock.patch.object(ui.PtySession, "_read_output", lambda self: hold.wait(30)), mock.patch.object(ui, "READER_GRACE_SECONDS", 0.2), \
                    mock.patch.object(ui, "SETTLE_SECONDS", 0.1):
                session = manager.start("execute", "Build", [sys.executable, "-c", "raise SystemExit(5)"], self.root, dict(os.environ), None)
                session.job_id = "job-1"
                self.assertTrue(until(lambda: not manager.running_job_ids()))
                self.assertEqual((session.exit_code, manager.list()[0]["running"]), (5, False))
        finally:
            hold.set()

    def test_a_run_still_going_is_left_alone(self):
        session = self.run_it("import time; time.sleep(20)")
        try:
            with mock.patch.object(ui, "READER_GRACE_SECONDS", 0):
                session.reconcile()
            self.assertTrue(session.running)
        finally:
            session.stop()
            self.assertTrue(until(lambda: not session.running))
        self.assertTrue(session.stopped and session.result["partial"])


# The end of the CamelotHills run of 2026-12-16: Unity refused the build, then the acceptance check failed after 102 tests had passed.
CAMELOT = """============================= IMPLEMENTATION =============================
[progress] {"event":"start","stage":"implement","tasks_done":0,"tasks_total":1}
      - Running LLM (opencode/iceman-free, timeout=1200s)...
        [output] Received 3056 chars in 286.9s
================================ BUILDING =================================
[progress] {"event":"start","stage":"build","build_targets_done":0,"build_targets_total":1}
No valid Unity Editor license found. Please activate your license.
[progress] {"event":"fail","stage":"build","reason":"Unity license required","blocked":true}
================================= TESTING =================================
[progress] {"event":"start","stage":"test"}
Ran 55 tests in 0.419s
OK
  ❌  TESTS FAILED. Analyzing failures...  ❌
[progress] {"event":"fail","stage":"test","reason":"tests failed"}
⚠️ Unity license required. This isn't a code problem, so no fix attempt is started.
[exited]
"""


class OutcomeTests(unittest.TestCase):
    def steps(self, text, code=None):
        return [(s["title"], s["status"], s["reason"]) for s in from_log(text, code).view(False)["steps"]]

    def test_the_camelot_hills_run_says_what_became_of_each_step(self):
        self.assertEqual(self.steps(CAMELOT), [("Implementing changes", "done", ""), ("Building project", "blocked", "Unity license required"),
                                               ("Running tests", "failed", "")])

    def test_an_outcome_lasts_past_the_next_step_and_only_the_last_try_counts(self):
        say = lambda event, stage, **more: "[progress] " + __import__("json").dumps({"event": event, "stage": stage, **more}) + "\n"
        tail = "=== CLEANUP ===\nx\n"
        build = "=== BUILDING ===\n" + say("start", "build")
        self.assertEqual(self.steps(build + say("fail", "build") + say("start", "build") + say("complete", "build") + tail, 0)[0][1], "done")
        self.assertEqual(self.steps(build + say("fail", "build", reason="build failed") + tail, 0)[0], ("Building project", "failed", ""))
        self.assertEqual(self.steps("=== SKIPPING TESTS: no command ===\n" + say("skip", "test", reason="no test command provided") + tail, 0)[0][1:],
                         ("skipped", "no test command provided"))
        again = "=== TESTING ===\n" + say("start", "test") + say("fail", "test") + "=== SKIPPING TESTS ===\n" + say("skip", "test")
        self.assertEqual([s[1] for s in self.steps(again, 0)], ["failed", "skipped"])  # a later round leaves the earlier one's alone
        final = "=== FINAL VERIFICATION ===\n" + say("start", "verify") + build + say("complete", "build") + say("fail", "verify")
        self.assertEqual([s[1] for s in self.steps(final, 0)], ["failed", "done"])    # said once the steps inside it were over
        self.assertEqual(self.steps(build + say("complete", "build"), 1)[-1][1], "failed")  # it went on to fail after that
        self.assertEqual(self.steps(build + "[progress] {broken\n[progress] {\"event\":\"fail\",\"stage\":\"deploy\"}\n" + tail, 0)[0][1], "done")

    def test_a_retry_is_over_once_it_is_answered_or_the_run_goes_on(self):
        failed = "Running LLM (opencode/flint-free, timeout=9s)\n⚠️  opencode/flint-free timed out. Attempting fallback...\n".encode()
        for then in (b"Running LLM (opencode/iceman-free, timeout=9s)\n[output] Received 9 chars in 2.0s\n", b"=== CLEANUP ===\n",
                     b'[progress] {"event":"fail","stage":"implement"}\n'):
            p = RunProgress()
            p.feed(failed)
            self.assertTrue(p.snapshot()["retrying"])
            p.feed(then)
            self.assertFalse(p.snapshot()["retrying"], then)
            self.assertNotIn("retry", p.snapshot())
        p = RunProgress()
        p.feed(failed + b"Running LLM (opencode/iceman-free, timeout=9s)\n")
        self.assertTrue(p.snapshot()["retrying"])                 # the other model is being asked now
        self.assertFalse(p.snapshot(running=False)["retrying"])


if __name__ == "__main__":
    unittest.main()
