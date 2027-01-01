"""Live run status follows worker output without depending on the terminal buffer."""
import re
import subprocess
import contextlib
import io
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from orchestrator.web.run_progress import RunProgress


class RunProgressTests(unittest.TestCase):
    def test_scheduled_retry_becomes_active_when_the_model_starts(self):
        progress = RunProgress()
        progress.feed(b'[progress] {"event":"retry","model":"m","scheduled":true}\n')
        self.assertTrue(progress.snapshot()["retry"]["scheduled"])
        progress.feed(b"Running LLM (m)\n")
        current = progress.snapshot()
        self.assertTrue(current["retrying"])
        self.assertNotIn("scheduled", current["retry"])

    def test_frozen_snapshot_keeps_the_last_measurement(self):
        progress = RunProgress()
        progress.feed(b"[2/3] Creating job\n")
        before = progress.snapshot()["percent"]
        progress.feed(b"[3/3] Scheduling job\n")
        self.assertEqual(progress.snapshot(frozen=True)["percent"], before)
        self.assertGreater(progress.snapshot()["percent"], before)

    def test_the_workers_own_numbered_lines_still_move_the_percentage(self):
        """"[4/4] Implementation successful. Opening… Pull Request" has no step row, but it must not drop the bar back to 0%."""
        progress = RunProgress()
        progress.feed(b"[1/4] Staying on ai/issue-1: it has unfinished changes\n")
        self.assertEqual(progress.snapshot()["percent"], 0)
        progress.feed(b"[4/4] Implementation successful. Opening/updating Pull Request...\n")
        self.assertEqual(progress.snapshot()["percent"], 75)
        progress.feed(b"[2/4] Preparing git branch: x\n")  # an earlier line arriving late doesn't move it back
        self.assertEqual(progress.snapshot()["percent"], 75)

    def test_the_worker_can_report_how_far_through_a_numbered_step_it_is(self):
        progress = RunProgress()
        progress.feed(b"[4/4] Implementation successful. Opening/updating Pull Request...\n")
        self.assertEqual(progress.snapshot()["percent"], 75)
        progress.feed(b'[progress] {"event":"progress","fraction":0.6,"label":"Writing the pull request"}\n')
        snap = progress.snapshot()
        self.assertEqual((snap["percent"], snap["label"]), (90, "Writing the pull request"))
        progress.feed(b'[progress] {"event":"progress","fraction":0.2}\n')  # an older report never moves it back
        self.assertEqual(progress.snapshot()["percent"], 90)
        progress.feed(b'[progress] {"event":"progress","fraction":"soon"}\n')  # nonsense is ignored
        self.assertEqual(progress.snapshot()["percent"], 90)

    def test_inside_a_numbered_step_the_report_moves_the_step_fraction(self):
        progress = RunProgress()
        progress.feed(b"[2/4] Implementing the change\n")
        progress.feed(b'[progress] {"event":"progress","fraction":0.5}\n')
        self.assertEqual(progress.snapshot()["percent"], 38)

    def _running_call(self, usual, age):
        progress = RunProgress()
        progress.typical = lambda model: usual
        progress.feed(b"[2/4] Implementing the change\n")
        progress.calls.append({"model": "m", "since": time.time() - age, "timeout": 0})
        return progress

    def test_a_long_model_call_moves_the_bar_by_how_long_that_model_usually_takes(self):
        early, later = self._running_call(100, 20), self._running_call(100, 150)
        a, b = early.snapshot()["percent"], later.snapshot()["percent"]
        self.assertTrue(25 < a < b, (a, b))      # past the first step's quarter, further along the longer it has run
        self.assertLess(b, 50)                    # but never to the end of its step
        slow = self._running_call(100, 100000).snapshot()["percent"]
        self.assertLessEqual(slow, 25 + 25 * 0.9 + 1)

    def test_without_a_history_the_bar_does_not_guess(self):
        for usual in (None, 0):
            self.assertEqual(self._running_call(usual, 500).snapshot()["percent"], 25)
        progress = RunProgress()  # no way to look up a history at all
        progress.feed(b"[2/4] Implementing the change\n")
        progress.calls.append({"model": "m", "since": time.time() - 500, "timeout": 0})
        self.assertEqual(progress.snapshot()["percent"], 25)

    def test_a_failing_history_lookup_does_not_break_the_snapshot(self):
        progress = self._running_call(100, 50)
        progress.typical = lambda model: 1 / 0
        self.assertEqual(progress.snapshot()["percent"], 25)

    def test_the_percentage_never_goes_backwards_when_a_step_starts_over(self):
        progress = RunProgress()
        progress.feed(b"[2/4] Implementing the change\n")
        progress.feed(b'[progress] {"event":"progress","fraction":0.8}\n')
        before = progress.snapshot()["percent"]
        progress.feed(b"[2/4] Implementing the change\n")      # a retry with another model
        progress.feed(b"[1/4] Preparing git branch\n")
        self.assertGreaterEqual(progress.snapshot()["percent"], before)

    def test_the_percentage_never_drops_to_none_when_a_non_task_phase_clears_steps(self):
        progress = RunProgress()
        progress.feed(b"[4/4] Finishing work\n")
        progress.feed(b'[progress] {"event":"progress","fraction":0.99}\n')
        before = progress.snapshot()["percent"]
        self.assertEqual(before, 99)
        progress.feed(b"=== PULL REQUEST ===\n")
        after = progress.snapshot(running=True)
        self.assertEqual(after["percent"], before)
        self.assertFalse(after["indeterminate"])
        self.assertIsNone(progress.snapshot(running=False)["percent"])

    def test_planning_milestones_advance_before_the_next_numbered_step(self):
        progress = RunProgress()
        progress.feed(b"[1/3] Planning feature\n")
        self.assertEqual(progress.snapshot()["step_fraction"], 0)
        progress.feed(b'[spec] {"stage":"Pass A: Spec synthesis","label":"Synthesizing feature spec"}\n')
        progress.feed(b'[spec] {"stage":"Pass A: Risk assessment","label":"Assessing ambiguity & risk"}\n')
        self.assertEqual(progress.snapshot()["step_fraction"], 0.22)
        progress.feed(b'[gate] {"state":"Intent gate passed","label":"Evaluating intent gate"}\n')
        self.assertEqual(progress.snapshot()["step_fraction"], 0.27)
        progress.feed(b'[spec] {"label":"Planning execution tasks"}\n')
        self.assertEqual(progress.snapshot()["step_fraction"], 0.3)
        progress.feed(b'[gate] {"state":"Plan gate passed"}\n')
        self.assertEqual(progress.snapshot()["step_fraction"], 0.7)
        progress.feed(b'[spec] {"label":"Assessing ambiguity & risk"}\n')
        self.assertEqual(progress.snapshot()["step_fraction"], 0.7)
        progress.feed(b"[2/3] Creating job\n")
        self.assertEqual((progress.snapshot()["step"], progress.snapshot()["step_fraction"]), (2, 0))

    def test_build_and_test_phases_advance_only_within_the_current_task(self):
        progress = RunProgress()
        progress.feed(b"=== SUB-TASK 1/2: Add login ===\n=== AI THINKING ===\n")
        self.assertEqual(progress.snapshot()["step_fraction"], 0)
        progress.feed(b"=== BUILDING ===\n")
        self.assertEqual(progress.snapshot()["step_fraction"], 0.5)
        progress.feed(b"=== TESTING ===\n[2/2] Child test progress\n")
        self.assertEqual((progress.snapshot()["step"], progress.snapshot()["step_fraction"]), (1, 0.75))
        progress.feed(b"=== SUB-TASK 2/2: Add tests ===\n")
        self.assertEqual((progress.snapshot()["step"], progress.snapshot()["step_fraction"]), (2, 0))

    def test_plan_tasks_say_so_and_which_stage_they_are_in(self):
        progress = RunProgress()
        counts = lambda: {k: progress.snapshot()[k] for k in ("step_kind", "step", "total", "step_through", "stage")}
        progress.feed(b"=== SUB-TASK 1/2: Add login ===\n=== IMPLEMENTATION ===\n")
        self.assertEqual(counts(), {"step_kind": "task", "step": 1, "total": 2, "step_through": None, "stage": "implement"})
        progress.feed(b"=== BUILDING ===\n[3/10] Compiling shaders\n")
        self.assertEqual((counts()["step"], counts()["total"], counts()["stage"]), (1, 2, "build"))
        progress.feed(b"=== TESTING ===\n=== AI THINKING ===\n")
        self.assertEqual(counts()["stage"], "test")
        progress.feed(b"=== IMPLEMENTATION ===\n")  # a failed build or test sends the task back
        self.assertEqual(counts()["stage"], "implement")
        progress.feed(b"=== SUB-TASK 1-2/3: Shared files ===\n")
        self.assertEqual((counts()["step"], counts()["step_through"], counts()["total"]), (1, 2, 3))
        progress.feed(b"=== PULL REQUEST ===\n")
        self.assertEqual(counts(), {"step_kind": "", "step": None, "total": None, "step_through": None, "stage": ""})

    def test_the_workers_setup_and_wrap_up_lines_are_not_counted_as_steps(self):
        for line, label in ((b"[1/4] Preparing current branch: codex/x...", "Preparing git branch"),
                            (b"[1/4] Committing finished work on x (no checkout).", "Committing finished work"),
                            (b"[4/4] Implementation successful. Opening/updating Pull Request...", "Creating pull request"),
                            (b"[5/5] Triggering local AI review for PR #3...", "Reviewing changes")):
            progress = RunProgress()
            progress.feed(line + b"\n")
            snapshot = progress.snapshot()
            self.assertEqual((snapshot["step"], snapshot["total"], snapshot["label"]), (None, None, label))

    def test_planning_counts_for_nearly_all_of_a_planning_run(self):
        """Creating and scheduling the job take seconds: as a third each, a plan that was nearly ready read 27%."""
        def read(*lines):
            progress, seen = RunProgress(), []
            for line in lines:
                progress.feed(line.encode() + b"\n")
                seen.append(progress.snapshot()["percent"])
            return seen
        review = "      - Plan generated by gpt-5.5. Verifying with opencode/big-pickle (round {})..."
        created = ("[2/3] Creating job", "[3/3] Scheduling job")
        spec = ('[spec] {"label":"Synthesizing feature spec"}', '[spec] {"label":"Assessing ambiguity & risk"}', '[gate] {"state":"Intent gate passed","label":"Evaluating intent gate"}')
        plan = '[spec] {"label":"Planning execution tasks"}'
        self.assertEqual(read("[1/3] Planning feature", *spec, plan, review.format(1), *created), [0, 4, 20, 24, 27, 63, 90, 95])
        # A retry reuses the approved spec, so it starts at the plan: Running LLM moves slightly off 0% before review.
        self.assertEqual(read("[1/3] Planning feature", plan, "Running LLM (m)", review.format(1), "      - Re-planning with gpt-5.5...", review.format(2), created[0]),
                         [0, 0, 7, 52, 63, 72, 90])
        other = RunProgress()  # the steps of any other run are equal
        other.feed(b"[2/4] Checking the project\n")
        self.assertEqual(other.snapshot()["percent"], 25)

    def test_observed_ai_activity_advances_progress_incrementally_without_crossing_milestone(self):
        progress = RunProgress()
        progress.feed(b"=== SUB-TASK 1/2: Tune habitats ===\n=== AI THINKING ===\nRunning LLM (m)\n")
        snap0 = progress.snapshot()
        self.assertEqual(snap0["step_fraction"], 0.05)
        self.assertEqual(snap0["percent"], 2)
        self.assertFalse(snap0["indeterminate"])
        # Spinner noise does not move progress.
        progress.feed("⠹ Thinking (Active stderr)... (Ctrl-C to cancel, 5m)\n".encode("utf-8"))
        self.assertEqual(progress.snapshot()["step_fraction"], 0.05)
        # Observed tool/activity lines nudge progress upward inside the implement phase, never crossing BUILDING (0.5).
        progress.feed(b"[stderr] mcp: codebase-memory-mcp/search_code started\n")
        progress.feed(b"[stderr] Importing 'GUID: 00000000000000000000000000000001 - Path: Assets/Tree01.png'\n")
        snap1 = progress.snapshot()
        self.assertGreater(snap1["step_fraction"], 0.05)
        self.assertLess(snap1["step_fraction"], 0.45)
        self.assertGreater(snap1["percent"], snap0["percent"])
        self.assertFalse(snap1["indeterminate"])
        self.assertIn("Assets/Tree01.png", snap1["activity"])
        # Entering BUILDING marks implement complete and advances measurably to 0.5.
        progress.feed(b"=== BUILDING ===\n")
        snap2 = progress.snapshot()
        self.assertEqual(snap2["step_fraction"], 0.5)
        self.assertEqual(snap2["percent"], 25)
        self.assertFalse(snap2["indeterminate"])

    def test_a_task_batch_can_show_progress_before_the_build_finishes(self):
        progress = RunProgress()
        progress.feed(b"=== SUB-TASK 1-2/3: Build the related changes ===\n=== BUILDING ===\n")
        status = progress.snapshot()
        self.assertEqual((status["step"], status["total"], status["step_fraction"]), (1, 3, 0.5))
        progress.feed(b"=== SKIPPING TESTS ===\n")
        self.assertEqual(progress.snapshot()["step_fraction"], 0.75)

    def test_long_task_headers_use_the_real_terminal_padding(self):
        from orchestrator.scripts.common import print_phase

        output = io.StringIO()
        with patch('os.get_terminal_size', return_value=os.terminal_size((80, 24))), contextlib.redirect_stdout(output):
            print_phase('sub-task 2/10', subtext='Implement the sign-in flow and session persistence across launches' * 2)
        progress = RunProgress()
        progress.feed(output.getvalue().encode())
        self.assertEqual((progress.snapshot()['step'], progress.snapshot()['total']), (2, 10))

    def test_coverage_plan_reports_suites_and_the_one_being_written(self):
        progress = RunProgress()
        progress.feed(b'[suites] ["tests/test_auth.py", "tests/test_cart.py", "tests/test_sync.py"]\n')
        progress.feed(b'=== PLANNING ===\nplanning mentions test_sync.py\n')
        snapshot = progress.snapshot()
        self.assertEqual((snapshot["suites"], snapshot["suite"]), (["tests/test_auth.py", "tests/test_cart.py", "tests/test_sync.py"], 0))
        progress.feed(b'=== IMPLEMENTATION ===\nWriting tests/test_auth.py\nWriting tests/test_cart.py\n')
        self.assertEqual(progress.snapshot()["suite"], 2)

    def test_scheduled_machines_are_reported(self):
        progress = RunProgress()
        progress.feed(b'Scheduled job-1 group g1 to mac-mini using model-a\nScheduled job-1 group g2 to local using model-a\n')
        self.assertEqual(progress.snapshot()["machines"], ["mac-mini", "local"])

    def test_the_label_says_what_is_being_waited_on_once_a_model_call_starts(self):
        progress = RunProgress()
        progress.feed("=========================== 📡 SCHEDULING ===========================\n".encode())
        self.assertEqual(progress.snapshot()["label"], "Scheduling worker")
        progress.feed(b"Scheduled job-1 group MAIN to local using gpt-5.4\n      - Running LLM (gpt-5.4, timeout=1200s)...\n")
        self.assertEqual(progress.snapshot()["label"], "Waiting for gpt-5.4")
        progress.feed(b"        [output] Received 0 chars in 3.2s\n")
        self.assertEqual(progress.snapshot()["label"], "Reading the model's answer")
        progress.feed(b"      - Running LLM (claude-opus-4-7, timeout=1200s)...\n")
        self.assertEqual(progress.snapshot()["label"], "Waiting for claude-opus-4-7")
        progress.feed(b"=== IMPLEMENTATION ===\n      - Running LLM (claude-opus-4-7, timeout=1200s)...\n")
        self.assertEqual(progress.snapshot()["label"], "Implementing changes")  # a real phase is never overwritten
        progress.feed(b"=== AI THINKING ===\n")
        self.assertEqual(progress.snapshot()["label"], "Working with AI")
        progress.feed(b"      - Running LLM (claude-sonnet-4-6, timeout=1200s)...\n")
        self.assertEqual(progress.snapshot()["label"], "Waiting for claude-sonnet-4-6")

    def test_calls_in_flight_report_how_long_they_have_run_and_their_timeout(self):
        progress = RunProgress()
        progress.feed(b"      - Running LLM (claude-opus-4-7, timeout=1200s)...\n")
        with patch("orchestrator.web.run_progress.time.time", return_value=progress.calls[0]["since"] + 245):
            call = progress.snapshot()["calls"][0]
        self.assertEqual((call["model"], call["age"], call["timeout"]), ("claude-opus-4-7", 245, 1200))
        self.assertEqual(progress.snapshot(running=False)["calls"], [])
        progress.feed(b"        [output] Received 23068 chars in 532.2s\n")
        self.assertEqual(progress.snapshot()["calls"], [])

    def test_models_that_failed_are_listed_with_a_short_reason(self):
        progress = RunProgress()
        progress.feed((
            "      - Running LLM (gpt-5.4, timeout=1200s)...\n        [output] Received 0 chars in 3.2s\n"
            "⚠️  gpt-5.4 failed (ERROR: {\"type\":\"error\",\"status\":400,\"error\":{\"message\":\"The 'gpt-5.4' model is not supported when using Codex with a ChatGPT account.\"}}). Attempting fallback...\n"
            "      - Running LLM (o1, timeout=1200s)...\n        [output] Received 0 chars in 0.0s\n"
            "⚠️  o1 failed (o1 failed (code 127):). Attempting fallback...\n"
            "      - Running LLM (slow-model, timeout=60s)...\n"
            "⚠️  slow-model timed out. Attempting fallback...\n").encode())
        failed = {f["model"]: f["reason"] for f in progress.snapshot()["failed"]}
        self.assertEqual(failed["gpt-5.4"], "The 'gpt-5.4' model is not supported when using Codex with a ChatGPT account")
        self.assertEqual(failed["o1"], "couldn't start (is it installed?)")
        self.assertEqual(failed["slow-model"], "timed out")
        self.assertEqual(progress.snapshot()["calls"], [])

    def test_stall_notices_are_counted_and_cleared_when_the_model_answers(self):
        progress = RunProgress()
        progress.feed("      - Running LLM (claude-opus-4-7, timeout=1200s)...\n💡 [Stall Notice] No output received for 4m (waiting on remote model/process).\n".encode())
        self.assertEqual(progress.snapshot()["stall"], 4)
        progress.feed(b"        [output] Received 100 chars in 300.0s\n")
        self.assertEqual(progress.snapshot()["stall"], 0)

    def test_divider_border_lines_never_become_activity_summary(self):
        from orchestrator.web.run_progress import summarize_activity_line
        for raw in (
            "-" * 78,
            "═" * 40,
            "───",
            "   [stderr] " + "-" * 78,
            "=====",
        ):
            self.assertIsNone(summarize_activity_line(raw), raw)
        progress = RunProgress()
        progress.feed(b"=== EXECUTION PLANNING ===\nReading codebase layout\n" + (b"-" * 78) + b"\n")
        self.assertEqual(progress.snapshot()["activity"], "Reading codebase layout")

    def test_status_bar_cursor_restore_does_not_hide_model_completion(self):
        progress = RunProgress()
        progress.feed(b'      - Running LLM (model-a, timeout=300s)...\n')
        progress.feed(b'\x1b7\x1b[21;1H\x1b[K\x1b8        [output] Received 120 chars in 3.0s\n')
        self.assertEqual(progress.snapshot()['agents'], 0)

    def test_session_summary_exposes_progress_after_the_command_exits(self):
        from orchestrator.web.server import PtySession

        with tempfile.TemporaryDirectory() as root:
            session = PtySession("progress-test", "execute", "Build", [sys.executable, "-c",
                "print('=== PLANNING ==='); print('      - Running LLM (model-a, timeout=300s)...')"], Path(root), {})
            deadline = time.monotonic() + 5
            offset = 0
            while session.running and time.monotonic() < deadline:
                offset, _, _ = session.read(offset, 0.1)
            if session.running:
                session.stop()
                self.fail("Fixture command did not finish")
            summary = session.summary()
            self.assertEqual(summary["progress"]["label"], "Planning implementation")
            self.assertEqual(summary["progress"]["models"], ["model-a"])
            self.assertEqual(summary["progress"]["agents"], 0)

    def test_error_summary_ignores_exited_status_line(self):
        from orchestrator.web.server import PtySession

        with tempfile.TemporaryDirectory() as root:
            session = PtySession("error-test", "coverage", "Measure coverage", [sys.executable, "-c",
                "import sys; print('Coverage measurement failed: no tests found'); sys.exit(1)"], Path(root), {})
            deadline = time.monotonic() + 5
            offset = 0
            while session.running and time.monotonic() < deadline:
                offset, _, _ = session.read(offset, 0.1)
            summary = session.summary()
            self.assertEqual(summary["error_summary"], "Coverage measurement failed: no tests found")
            self.assertNotIn("exited with code", summary["error_summary"])
            self.assertNotIn("exited with code", summary["last_line"])

    def test_error_summary_ignores_package_checkout_progress(self):
        from orchestrator.web.server import PtySession

        with tempfile.TemporaryDirectory() as root:
            session = PtySession("error-test", "visual_check", "Simulator check", [sys.executable, "-c",
                "print('Checking out ‘interop-ios-for-google-sdks’ @ 101.0.0 Checking out ‘onboarder’ @ master (b35003b)'); import sys; sys.exit(1)"], Path(root), {})
            deadline = time.monotonic() + 5
            offset = 0
            while session.running and time.monotonic() < deadline:
                offset, _, _ = session.read(offset, 0.1)
            summary = session.summary()
            self.assertEqual(summary["error_summary"], "Run stopped while resolving Swift package dependencies.")

    def test_fragmented_phase_and_task_headers_survive_noisy_output(self):
        progress = RunProgress()
        output = ("\x1b[1;96m=== ⚙️ SUB-TASK 2/10: ADD LOGIN ===\x1b[0m\r\n"
                  "=== ⚙️ IMPLEMENTATION ===\r\n").encode()
        for byte in output:
            progress.feed(bytes([byte]))
        progress.feed(b"ordinary log output\n" * 10000)
        status = progress.snapshot()
        self.assertEqual((status["step"], status["total"]), (2, 10))
        self.assertEqual(status["label"], "Implementing changes")
        self.assertEqual(status["task"], "Add login")
        progress.feed(b"=== PULL REQUEST ===\n")
        status = progress.snapshot()
        self.assertEqual(status["label"], "Creating pull request")
        self.assertIsNone(status["total"])

    def test_active_agents_follow_completion_timeout_and_fallback(self):
        progress = RunProgress()
        progress.feed(b"=== PLANNING ===\n      - Running LLM (provider/model-a, timeout=300s)...\n")
        self.assertEqual(progress.snapshot()["agents"], 1)
        self.assertEqual(progress.snapshot()["active_models"], ["provider/model-a"])
        progress.feed("⚠️  provider/model-a timed out. Attempting fallback...\n".encode())
        self.assertEqual(progress.snapshot()["agents"], 0)
        progress.feed(b"      - Running LLM (provider/model-b, timeout=300s)...\n")
        progress.feed(b"      - Running LLM (provider/model-b, timeout=300s)...\n")
        self.assertEqual(progress.snapshot()["agents"], 2)
        progress.feed(b"        [output] Received 120 chars in 3.0s\n")
        self.assertEqual(progress.snapshot()["agents"], 1)
        self.assertEqual(progress.snapshot()["models"], ["provider/model-a", "provider/model-b"])
        self.assertEqual(progress.snapshot(running=False)["agents"], 0)

    def test_planning_has_no_invented_total_and_ignores_model_output_headers(self):
        progress = RunProgress()
        progress.feed(b"=== PLANNING ===\n[stderr] === TESTING ===\n")
        status = progress.snapshot()
        self.assertEqual(status["label"], "Planning implementation")
        self.assertIsNone(status["total"])
        self.assertEqual(status["agents"], 0)

    def test_coverage_step_headers_tracked(self):
        progress = RunProgress()
        progress.feed(b"\n=== STEP 1/5: CHECKING COVERAGE ENVIRONMENT ===\n")
        status = progress.snapshot()
        self.assertEqual((status["step"], status["total"]), (1, 5))
        self.assertEqual(status["label"], "Checking coverage environment")
        progress.feed(b"\n=== STEP 3/5: RUNNING TEST SUITE WITH COVERAGE ===\n")
        status = progress.snapshot()
        self.assertEqual((status["step"], status["total"]), (3, 5))
        self.assertEqual(status["label"], "Running test suite with coverage")
        progress.feed(b"\n=== STEP 5/5: COVERAGE MEASUREMENT COMPLETE ===\n")
        status = progress.snapshot()
        self.assertEqual((status["step"], status["total"]), (5, 5))
        self.assertEqual(status["label"], "Coverage measurement complete")

    def test_coverage_step_not_hijacked_by_child_test_output(self):
        progress = RunProgress()
        progress.feed(b"\n=== STEP 1/5: CHECKING COVERAGE ENVIRONMENT ===\n")
        progress.feed(b"\n=== STEP 3/5: RUNNING TEST SUITE WITH COVERAGE ===\n")
        # Subprocess running wizard e2e tests emits bracket lines:
        progress.feed(b"[1/5] Project\n")
        progress.feed(b"[2/5] AI setup\n")
        progress.feed(b"[5/5] Verify and finish\n")
        status = progress.snapshot()
        # Must stay on step 3 of 5, NOT jump to step 5 or step 1
        self.assertEqual((status["step"], status["total"]), (3, 5))
        self.assertEqual(status["label"], "Running test suite with coverage")
        progress.feed(b"\n=== STEP 4/5: GENERATING COVERAGE REPORT ===\n")
        status = progress.snapshot()
        self.assertEqual((status["step"], status["total"]), (4, 5))
        self.assertEqual(status["label"], "Generating coverage report")

    def test_planning_header_prepopulates_model(self):
        progress = RunProgress()
        progress.feed(b"[1/3] Planning feature (Stitch AI Mode: Off) using opencode/nemotron-3-ultra-free...\n")
        self.assertEqual(progress.snapshot()["models"], ["opencode/nemotron-3-ultra-free"])

    def test_adaptive_planning_phases_and_gates_tracked_in_run_progress(self):
        progress = RunProgress()
        progress.feed(b"=== PLANNING ===\n[1/3] Planning feature (Stitch AI Mode: Off) using opencode/nemotron-3-ultra-free...\n")
        progress.feed(b'[spec] {"stage": "Pass A \xc2\xb7 Spec synthesis", "label": "Synthesizing feature spec"}\n')
        snap = progress.snapshot()
        self.assertEqual((snap["step"], snap["total"]), (1, 3))
        self.assertEqual(snap["label"], "Synthesizing feature spec")
        self.assertEqual(snap["spec_stage"], "Pass A · Spec synthesis")

        progress.feed(b'[spec] {"stage": "Pass A \xc2\xb7 Risk & ambiguity assessment", "depth": "sparse", "label": "Assessing ambiguity & risk"}\n')
        snap = progress.snapshot()
        self.assertEqual(snap["label"], "Assessing ambiguity & risk")
        self.assertEqual(snap["spec_stage"], "Pass A · Risk & ambiguity assessment")
        self.assertEqual(snap["planning_depth"], "sparse")

        progress.feed(b'[gate] {"state": "Intent gate \xc2\xb7 passed (assume_default)", "label": "Evaluating intent gate"}\n')
        snap = progress.snapshot()
        self.assertEqual(snap["label"], "Evaluating intent gate")
        self.assertEqual(snap["gate_state"], "Intent gate · passed (assume_default)")

        progress.feed(b'[spec] {"stage": "Pass B \xc2\xb7 Execution planning", "depth": "sparse", "label": "Planning execution tasks"}\n')
        snap = progress.snapshot()
        self.assertEqual(snap["label"], "Planning execution tasks")
        self.assertEqual(snap["spec_stage"], "Pass B · Execution planning")

        progress.feed(b'[gate] {"state": "Plan gate \xc2\xb7 auto-passed"}\n')
        snap = progress.snapshot()
        self.assertEqual(snap["gate_state"], "Plan gate · auto-passed")

        # Also verify direct print_phase headers update label, spec_stage, and gate_state without clearing (step, total)
        progress.feed(b"=== SPEC SYNTHESIS ===\n")
        self.assertEqual((progress.snapshot()["label"], progress.snapshot()["spec_stage"], progress.snapshot()["step"]),
                         ("Synthesizing feature spec", "Pass A · Spec synthesis", 1))
        progress.feed(b"=== RISK ASSESSMENT ===\n")
        self.assertEqual((progress.snapshot()["label"], progress.snapshot()["spec_stage"]),
                         ("Assessing ambiguity & risk", "Pass A · Risk & ambiguity assessment"))
        progress.feed(b"=== INTENT GATE: PASSED ===\n")
        self.assertEqual((progress.snapshot()["label"], progress.snapshot()["gate_state"]),
                         ("Evaluating intent gate", "Passed"))
        progress.feed(b"=== EXECUTION PLANNING ===\n")
        self.assertEqual((progress.snapshot()["label"], progress.snapshot()["spec_stage"]),
                         ("Planning execution tasks", "Pass B · Execution planning"))
        progress.feed(b"=== PLAN GATE: AUTO-PASSED ===\n")
        self.assertEqual((progress.snapshot()["label"], progress.snapshot()["gate_state"]),
                         ("Validating plan gate", "Auto-passed"))
        progress.feed(b"=== REPLANNING ===\n")
        self.assertEqual((progress.snapshot()["label"], progress.snapshot()["spec_stage"]),
                         ("Replanning remaining tasks", "Mid-run replanning"))
        progress.feed(b"=== PREVIEWING ===\n")
        self.assertEqual(progress.snapshot()["label"], "Generating interactive preview")
        progress.feed(b"=== ANALYZING FEEDBACK: BEHAVIOR CHANGE ===\n")
        self.assertEqual((progress.snapshot()["label"], progress.snapshot()["feedback_impact"]),
                         ("Analyzing feedback impact", "Behavior change"))
        progress.feed(b'[experience] {"version": "0.2", "feedback_type": "behavior_change", "impact": "behavior_change \xc2\xb7 update_acceptance_criteria_and_code", "stage": "Experience v0.2 \xc2\xb7 behavior change", "label": "Refining from user feedback"}\n')
        snap = progress.snapshot()
        self.assertEqual(snap["label"], "Refining from user feedback")
        self.assertEqual(snap["experience_version"], "v0.2")
        self.assertEqual(snap["feedback_impact"], "behavior_change · update_acceptance_criteria_and_code")
        self.assertEqual(snap["spec_stage"], "Experience v0.2 · behavior change")
        progress.feed(b"=== REFACTORING ===\n")
        self.assertEqual((progress.snapshot()["label"], progress.snapshot()["spec_stage"]),
                         ("Consolidating & refactoring", "Experience loop · Refactoring"))
        progress.feed(b"=== REVERTING ===\n")
        self.assertEqual((progress.snapshot()["label"], progress.snapshot()["spec_stage"]),
                         ("Reverting last iteration", "Experience loop · Reverting"))


class RunStatusRenderingTests(unittest.TestCase):
    def test_a_first_task_being_written_moves_and_says_so_once(self):
        source = Path(__file__).resolve().parents[1] / "orchestrator/web/static/run-progress.js"
        script = r"""
require(process.argv[1]);
const assert = require('node:assert/strict'), p = RunProgressView;
const live = (extra) => ({running:true, progress:{step_kind:'task', stage:'implement', step:1, total:1, percent:0, calls:[{model:'m'}],
  stages:[{id:'implement', label:'Implement', status:'running'}], metrics:{tasks_done:0, tasks_total:1}, ...extra}});
assert.equal(p.labelFor(p.runActivity(live())), 'Implementing');
assert.equal(p.labelFor(p.runActivity({running:true, action:'plan', progress:{stage:'implement', calls:[{model:'m'}]}})), 'Planning');
const html = p.renderDetails(live(), String);
assert(html.includes('value="0"') && html.includes('>0%</span>'));
assert(!html.includes('is-indeterminate'));
for (const gone of ['Implement<', '0/1']) assert(!html.includes(gone), gone);
assert.equal(p.countLabel(live().progress), '');
const later = {step:2, total:3, percent:40, stages:[{id:'implement', label:'Implement', status:'completed'}, {id:'build', label:'Build', status:'running'}],
  metrics:{tasks_done:1, tasks_total:3}};
const more = p.renderDetails(live(later), String);
assert(more.includes('value="40"'));
assert(more.includes('>40%</span>'));
for (const gone of ['Implement', '1/3']) assert(!more.includes(gone), gone);
assert.equal(p.countLabel(live(later).progress), 'Task 2 of 3');
assert.equal(p.computeProgress({...live(), stopping:true}).percent, 0);  // stopped: what was measured, without motion
assert(!p.renderDetails({...live(), stopping:true}, String).includes('is-indeterminate'));
"""
        done = subprocess.run(["node", "-e", script, str(source)], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_shared_activity_states_only_animate_live_work(self):
        source = Path(__file__).resolve().parents[1] / "orchestrator/web/static/run-progress.js"
        script = r"""
require(process.argv[1]);
const assert = require('node:assert/strict'), p = RunProgressView;
const active = {running:true, uses_ai:true, progress:{stage:'build', percent:45}};
const scenarios = [
  [{starting:true}, {}, 'starting', true],
  [{...active, progress:{calls:[{model:'m'}]}}, {}, 'thinking', true],
  [active, {}, 'building', true],
  [{...active, progress:{label:'Copying', activity:'x'}}, {}, 'executing', true],
  [{...active, progress:{stage:'verify'}}, {}, 'verifying', true],
  [{...active, progress:{retrying:true}}, {}, 'retrying', true],
  [{...active, progress:{retrying:true,retry:{scheduled:true}}}, {}, 'retry-scheduled', false],
  [active, {waitingForResources:true}, 'waiting-resources', false],
  [{...active, queued:true}, {}, 'queued', false],
  [{...active, waiting:true}, {}, 'input', false],
  [{...active, waiting:true, stopping:true}, {}, 'stopping', false],
  [{stopped:true}, {}, 'paused', false],
  [{exit_code:0}, {}, 'complete', false],
  [{exit_code:1}, {}, 'failed', false],
  [active, {connected:false}, 'offline', false],
];
for (const [run, options, key, motion] of scenarios) {
  assert.equal(p.runActivity(run, options), key);
  assert.equal(p.renderStatus(key, String).includes('run-spin'), motion);
  if (motion) assert.equal(p.renderHero(key), ''); // work in progress has no mark before its title
  if (!motion) assert(!p.renderCompact(run, String, options).includes('is-indeterminate'));
}
assert(p.renderHero('failed').includes('activity-hero-slot'));
assert.equal(p.jobActivity({state:{label:'Building'},active_run:true}), '');
assert.equal(p.jobActivity({state:{label:'Building'},active_run:true},null,{connected:false}), 'offline');
assert.equal(p.jobActivity({state:{blocker_kind:'disk_full'}}),'blocked');
assert.equal(p.runActivity({...active,progress:{label:'Paused by you'}}), 'starting');
assert.equal(p.computeProgress({...active,waiting:true}).percent,45);
assert.equal(p.computeProgress({...active,progress:{percent:null,step:2,total:4},stopping:true}).percent,null);
assert.equal(p.taskActivity({state:'running'},'input'),'executing');  // a sibling waiting does not stop a live worker
assert.equal(p.taskActivity({state:'queued'},'executing'),'queued');
assert.equal(p.taskActivity({state:'waiting'},'executing'),'input');
"""
        result = subprocess.run(["node", "-e", script, str(source)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_home_job_row_has_no_status_container_and_running_now_shows_step_and_elapsed(self):
        source = Path(__file__).resolve().parents[1] / "orchestrator/web/static/app.js"
        script = r"""
const fs = require('fs'), assert = require('node:assert/strict');
const source = fs.readFileSync(process.argv[1], 'utf8');
for (const name of ['testsClass', 'awayNote', 'runningRunForJob', 'isActivelyExecutingRun', 'runKindLabel', 'jobTableRow', 'liveRunCard', 'runItem', 'elapsed', 'runPill']) {
  const start = source.indexOf(`function ${name}(`);
  assert(start >= 0, `Missing function ${name}`);
  const end = source.indexOf('\n}', start) + 2;
  eval(source.slice(start, end).replace(`function ${name}`, `globalThis.${name} = function`));
}
require(require('path').join(require('path').dirname(process.argv[1]), 'html.js'));
require(require('path').join(require('path').dirname(process.argv[1]), 'run-progress.js'));
globalThis.activityView = globalThis.RunProgressView;
globalThis.runConnected = () => true;
globalThis.presentingRun = (r) => r;
globalThis.esc = Html.escape;
{ const at = source.indexOf('const partOfText ='); eval(source.slice(at, source.indexOf('\n', at)).replace('const partOfText', 'globalThis.partOfText')); }
globalThis.pill = (tone, label) => `<span class="pill ${tone}">${label}</span>`;
globalThis.stoppingRuns = new Set();
globalThis.runningMark = '<span class="run-spin" aria-hidden="true"></span>';
globalThis.ago = () => 'just now';
globalThis.jobPill = () => '<span class="pill working">Running</span>';
globalThis.jobKind = (j) => j.kind;
globalThis.jiraChip = () => '';
globalThis.featureChip = () => '';
Date.now = () => 1000000;
const run = {id: 'r1', job: 'job-1', running: true, started: 875, title: 'Build', idle: 0,
  progress: {label: 'Implementing changes', task: 'Add <login>', step: 2, total: 10}};
globalThis.state = {runs: [run]};
const job = {id: 'job-1', title: 'Sign-in', updated: 999, kind: 'Feature', active_run: true};
const row = jobTableRow({...job, branch: 'feature/x', tasks_total: 4, tasks_done: 1, feature: 'f', feature_name: 'Accounts', part_of: {id: 'p', title: 'Parent'}});
assert.doesNotMatch(row, /job-tests/);
assert.doesNotMatch(row, /job-row-num|feature\/x|1\/4|Accounts|Parent/); // title, status and when: the rest is on the job page
assert.match(row, /data-running="1"/);
assert.match(row, /Add &lt;login&gt; · 2m/);
assert.match(row, /job-row-progress[^]*value="10"/, 'step 2 of 10 has one step behind it');
globalThis.state = {runs: [{...run, progress: {label: 'Planning execution tasks', step: 1, total: 3, percent: null}}]};
assert.match(jobTableRow(job), /job-row-progress[^]*value="0"/, 'step 1 of 3 just begun is not a third done: it is 0%, not a bar that loops');
assert.doesNotMatch(jobTableRow(job), /is-indeterminate/);
// Idle or waiting jobs do not get the running sheen or fabricated progress
globalThis.state = {runs: []};
const idleRow = jobTableRow({id: 'job-idle', title: 'Sign-in', updated: 999, kind: 'Feature'});
assert.doesNotMatch(idleRow, /is-running-card|job-row-progress/);
assert.doesNotMatch(idleRow, /<div class="job-meta">/);
assert.match(jobTableRow({...job, kind: 'Tests'}), /class="job-table-row job-summary-row job-tests"/);
assert.match(jobTableRow({...job, title: 'Fix it (Task 2: wind)'}), /Fix it \(Task 2: wind\)/); // the actual title
// its computer is named only when it can't be reached and the job isn't finished
const on = (m, group = 'needs_you') => jobTableRow({...job, state: {group}, synced_at: 5, remote_machine: {id: 'm', name: 'Mac mini', ...m}});
assert.doesNotMatch(on({online: true}), /Mac mini/);
assert.match(on({online: false}), /Mac mini is offline · synced just now/);
assert.match(on({online: false, known_presence: false}), /On Mac mini · synced/);
assert.doesNotMatch(on({online: false}, 'done'), /Mac mini/);
assert.doesNotMatch(row, /run-status|Step 2 of 10|Click for details/);
assert.match(row, /href="#\/jobs\/job-1"/);
const card = liveRunCard(run);
for (const part of ['Step 2 of 10', '2m elapsed', 'Add &lt;login&gt;', 'live-run-progress']) assert(card.includes(part), part);
assert(!liveRunCard(run, {showDoing: false}).includes('Add &lt;login&gt;')); // Home's Running now leaves the activity line out
assert(!liveRunCard({...run, progress: {}}).includes('Step '));
assert.match(liveRunCard({...run, waiting: true}), /Waiting for you/);
assert.match(liveRunCard({...run, waiting: true}), /Respond/);
assert.doesNotMatch(liveRunCard({...run, waiting: true}), /Needs a response to continue/);
assert.doesNotMatch(liveRunCard({...run, waiting: true}), /is-running-card/);
const waitingCard = liveRunCard({...run, waiting: true});
assert(waitingCard.indexOf('>Stop<') < waitingCard.indexOf('>Respond<'), 'primary action on the right');
assert.equal((card.match(/class="btn/g) || []).length, 2, 'Stop and View progress; the job opens from the title');
assert.match(card, /<a class="live-run-title" href="#\/jobs\/job-1">Build<\/a>/);
assert(card.indexOf('Step 2 of 10') < card.indexOf('>Stop<'), 'how far it is reads with the status, not under the buttons');
assert.doesNotMatch(liveRunCard(run, {onJobPage: true}), /live-run-title/);
assert.match(liveRunCard(run), /is-running-card/);
assert.match(liveRunCard(run), /View progress/);
assert.match(liveRunCard({id: 'r2', running: true, started: 875, action: 'coverage', title: 'Coverage expanding', progress: {}}), /Tests/);
assert.match(runItem({id: 'r3', running: false, started: 875, action: 'coverage', title: 'Coverage expanding'}), /<span class="job-type-tag">Tests<\/span>/);
assert.match(runItem({id: 'r4', running: false, started: 875, action: 'debug', title: 'Fix crash'}), /<span class="job-type-tag">Bug fix<\/span>/);
globalThis.state = {jobs: [{id: 'job-f', kind: 'Feature'}]};
assert.match(runItem({id: 'r5', running: false, started: 875, job: 'job-f', action: 'execute', title: 'Add dark mode'}), /<span class="job-type-tag">Feature<\/span>/);
const customCompact = Html.statusCard({
  variant: 'compact',
  tone: 'attention',
  title: 'Camelot Hills',
  statusLabel: 'Needs you',
  description: 'Add client files.',
  primaryAction: '<button class="btn small primary">Resolve</button>',
  overflowMenu: '<button class="btn small ghost">•••</button>',
});
assert.match(customCompact, /variant-compact/);
assert.match(customCompact, /status-card-status/);
assert.match(customCompact, /status-card-description/);
assert.match(customCompact, /Resolve/);
// Default jobStatusPriority order: Running < Needs you < Queued < Paused < Planned < Completed
const { GROUP_ORDER, jobStatusPriority } = (() => {
  const block = source.slice(source.indexOf('const GROUP_ORDER ='), source.indexOf('function sortJobs('));
  const fn = new Function('state', 'stoppingRuns', 'runConnected', 'isBackgroundRun', `${block}; return { GROUP_ORDER, jobStatusPriority };`);
  return fn({ runs: [{ id: 'r1', job: 'j-run', running: true }] }, new Set(), () => true, () => false);
})();
const order = [
  jobStatusPriority({ id: 'j-run', state: { group: 'working', label: 'Running' } }),
  jobStatusPriority({ id: 'j-needs', state: { group: 'needs_you', label: 'Needs you' } }),
  jobStatusPriority({ id: 'j-queued', state: { group: 'working', label: 'Queued' } }),
  jobStatusPriority({ id: 'j-paused', state: { group: 'working', label: 'Paused' } }),
  jobStatusPriority({ id: 'j-planned', state: { group: 'backlog', label: 'Planned' } }),
  jobStatusPriority({ id: 'j-done', state: { group: 'done', label: 'Completed' } }),
];
assert.deepEqual(order, [0, 1, 2, 3, 4, 5]);
"""
        result = subprocess.run(["node", "-e", script, str(source)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_disconnected_stream_completion_keeps_visual_check_results(self):
        source = Path(__file__).resolve().parents[1] / "orchestrator/web/static/app.js"
        script = r"""
const fs = require('fs'), assert = require('node:assert/strict');
const source = fs.readFileSync(process.argv[1], 'utf8');
for (const name of ['drawLiveRun', 'finishRunStatus', 'runFailureGuidance', 'nextStep']) {
  const start = source.indexOf(`function ${name}(`);
  assert(start >= 0, `Missing function ${name}`);
  const end = source.indexOf('\n}', start) + 2;
  const prefix = name === 'finishRunStatus' ? 'async ' : '';
  eval(source.slice(start, end).replace(`function ${name}`, `globalThis.${name} = ${prefix}function`));
}
require(require('path').join(require('path').dirname(process.argv[1]), 'html.js'));
require(require('path').join(require('path').dirname(process.argv[1]), 'run-progress.js'));
globalThis.activityView = globalThis.RunProgressView;
globalThis.runConnected = () => true;
globalThis.presentingRun = (r) => r;
globalThis.esc = Html.escape;
globalThis.act = (action) => `data-action="${action}"`;
globalThis.plural = (n, noun) => `${n} ${noun}${n === 1 ? '' : 's'}`;
const panel = {}, keys = {}, input = {};
globalThis.$ = selector => ({'#next-step': panel, '#keybar': keys, '#term-input': input})[selector];
globalThis.current = {page: 'run', args: ['visual']};
globalThis.getVisualCheckForRun = async () => ({id: 'vc1', screenshots: ['screen.png']});
globalThis.runHeader = () => ({});
globalThis.setHeader = globalThis.hydrateAuthImages = globalThis.wireImagePreviews = globalThis.wireRunGuidance = () => {};
(async () => {
  await finishRunStatus({id: 'visual', running: false, action: 'visual_check', title: 'Visual check', exit_code: 0});
  assert.match(panel.innerHTML, /screen\.png/);
  assert.match(panel.innerHTML, /report\.md/);
  assert.equal(keys.hidden, true);
  assert.equal(input.hidden, true);
})().catch(e => { console.error(e); process.exit(1); });
"""
        result = subprocess.run(["node", "-e", script, str(source)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_section_opened_on_the_run_card_stays_open_when_the_card_refreshes(self):
        source = Path(__file__).resolve().parents[1] / "orchestrator/web/static/app.js"
        script = r"""
const fs = require('fs'), assert = require('node:assert/strict');
const src = fs.readFileSync(process.argv[1], 'utf8');
const start = src.indexOf('function setRunStatusHtml(');
globalThis.keepLoopsSmooth = () => {};  // (animations are tested on their own)
eval(src.slice(start, src.indexOf('\n}', start) + 2).replace('function setRunStatusHtml', 'globalThis.setRunStatusHtml = function'));
// a stand-in card: innerHTML makes fresh, closed <details>, as the browser does
const container = {details: [{open: false}, {open: true}], querySelectorAll(sel) { assert.equal(sel, 'details'); return this.details; },
  set innerHTML(v) { this.details = this.details.map(() => ({open: false})); }};
setRunStatusHtml(container, '<p>new</p>');
assert.deepEqual(container.details.map((d) => d.open), [false, true]);
"""
        result = subprocess.run(["node", "-e", script, str(source)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_running_card_has_one_progress_bar_and_launch_snapshot(self):
        static = Path(__file__).resolve().parents[1] / "orchestrator/web/static"
        script = r"""
const fs = require('fs'), path = require('path'), assert = require('node:assert/strict');
const dir = process.argv[1];
const source = fs.readFileSync(path.join(dir, 'app.js'), 'utf8');
for (const name of ['runFailureGuidance', 'plainRunError', 'runDuration', 'runLaunchSettings', 'runRecovery', 'runRecoveryHtml', 'runRecoveryGuidance', 'runOutcome', 'runSays', 'whatFailed', 'startNeeds', 'startNeedsTitle', 'startNeedsActionsHtml', 'failedToStart', 'sameState', 'jobNow', 'runMeta', 'skippedModelReason', 'skippedModelsHtml', 'modelList', 'runCallsText', 'runFacts', 'technicalHtml', 'runNoticeHtml', 'runCardHtml', 'renderStructuredIssues', 'diskAtLimit', 'runDiskSpaceHtml', 'runStatus']) {
  const start = source.indexOf(`function ${name}(`);
  const end = source.indexOf('\n}', start) + 2;
  eval(source.slice(start, end).replace(`function ${name}`, `globalThis.${name} = function`));
}
require(path.join(dir, 'html.js'));
globalThis.window = globalThis;
require(path.join(dir, 'run-progress.js'));
globalThis.esc = Html.escape;
globalThis.plural = (n, word) => `${n} ${word}${n === 1 ? '' : 's'}`;
globalThis.act = (action) => `data-action="${action}"`;
globalThis.stoppingRuns = new Set();
globalThis.runPill = () => '';
globalThis.jobKind = (j) => j?.kind || 'Job';
globalThis.state = {jobs: [{id: 'job-1', status: 'executing', yolo: true, free_only: false}]};
Date.now = () => 1000000;
const run = {id: 'r1', job: 'job-1', running: true, started: 875, action: 'execute', title: 'Plan', launch_settings: {yolo:false, free_only:true},
  progress: {step: 1, total: 3, step_fraction: 0.4, pct: 20, label: 'Evaluating intent gate'}};
const info = (r) => runStatus(r, null, null, {info: true});  // what the info button opens while a run goes on
assert.equal(runStatus(run), '', 'no card while it simply works');
let html = info(run);
assert.equal((html.match(/<progress/g) || []).length, 1, 'one progress bar');
assert.doesNotMatch(html, /run-status-progress-wrap|run-status-pct/);
assert.equal((html.match(/20%/g) || []).length >= 1, true);
assert.doesNotMatch(html, /data-job-yolo|data-job-free/);
assert.match(html, /At launch · YOLO off · Free AI only on/);
assert.doesNotMatch(html, /\/settings|Edit job settings/, "a job has no settings page to link to");
assert.ok(html.indexOf('status-meta') < html.indexOf('<progress') && html.indexOf('<progress') < html.indexOf('At launch'));
const job = (over = {}) => ({job: {status: 'human-needed'}, summary: {id: 'job-1', yolo: true, state: {label: 'Needs a fix', next: {action: 'debug', label: 'Fix issues', params: {}}}}, job_runs: [{id: 'r1', side: false}], ...over});
const done1 = {...run, running: false, exit_code: 1};  // no diagnosis: the full card (a diagnosed failure uses the compact notice)
const panel = (r, data) => runStatus(r, null, data, {info: true});
html = panel(done1, job());
assert.match(html, /^<div class="run-info">/);
assert.match(html, /At launch · YOLO off · Free AI only on/);
assert.match(html, /run-status-details/, 'run details stay behind the info button after finishing');
html = runStatus(done1, null, job());
assert.doesNotMatch(html, /data-job-yolo|data-job-free/, 'run history has no editable settings');
assert.doesNotMatch(html, /run-status-details|Run details/, 'run details stay behind the info button, not on the status card');
assert.match(html, /status-actions">[^]*Fix issues/);
state.free_only = true;
assert.match(panel(done1,job()), /At launch · YOLO off · Free AI only on/);
state.free_only = false;
// a run the job has moved past is a record: no settings, no launch note, and no recovery action (only run details under info)
const older = runStatus({...done1,launch_settings:{yolo:false,free_only:true}}, null, job({job_runs: [{id: 'r9', side: false}, {id: 'r1', side: false}]}));
assert.doesNotMatch(older, /Fix issues|At launch/);
assert.doesNotMatch(panel(done1, job({job_runs: [{id: 'r9', side: false}, {id: 'r1', side: false}]})), /data-job-yolo|data-job-free/);
// no job data yet: nothing that changes the job (run details still available behind the info button)
assert.doesNotMatch(panel(done1), /data-job-yolo|data-job-free/);
assert.match(panel(done1), /run-status-details/);
assert.doesNotMatch(panel({...run, running: false, exit_code: 0}, job({job: {status: 'completed'}, summary: {id: 'job-1', status: 'completed'}})), /data-job-yolo|data-job-free/);
"""
        result = subprocess.run(["node", "-e", script, str(static)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_banner_and_running_card_count_tasks_and_mark_the_stage(self):
        source = Path(__file__).resolve().parents[1] / "orchestrator/web/static/app.js"
        script = r"""
const fs = require('fs'), assert = require('node:assert/strict');
const source = fs.readFileSync(process.argv[1], 'utf8');
for (const name of ['runFailureGuidance', 'plainRunError', 'runDuration', 'runLaunchSettings', 'runRecovery', 'runRecoveryHtml', 'runRecoveryGuidance', 'runOutcome', 'runSays', 'whatFailed', 'startNeeds', 'startNeedsTitle', 'startNeedsActionsHtml', 'failedToStart', 'sameState', 'jobNow', 'runMeta', 'skippedModelReason', 'skippedModelsHtml', 'modelList', 'runCallsText', 'runFacts', 'technicalHtml', 'runNoticeHtml', 'runCardHtml', 'renderStructuredIssues', 'diskAtLimit', 'runDiskSpaceHtml', 'runStatus', 'runKindLabel', 'elapsed', 'liveRunCard']) {
  const start = source.indexOf(`function ${name}(`);
  assert(start >= 0, `Missing function ${name}`);
  const end = source.indexOf('\n}', start) + 2;
  eval(source.slice(start, end).replace(`function ${name}`, `globalThis.${name} = function`));
}
require(require('path').join(require('path').dirname(process.argv[1]), 'html.js'));
require(require('path').join(require('path').dirname(process.argv[1]), 'run-progress.js'));
globalThis.activityView = globalThis.RunProgressView;
globalThis.runConnected = () => true;
globalThis.presentingRun = (r) => r;
globalThis.esc = Html.escape;
globalThis.plural = (n, word) => `${n} ${word}${n === 1 ? '' : 's'}`;
globalThis.act = (action) => `data-action="${action}"`;
globalThis.stoppingRuns = new Set();
globalThis.runPill = () => '';
globalThis.jobKind = (j) => j?.kind || 'Job';
globalThis.state = {};
Date.now = () => 1000000;
const progress = {step_kind: 'task', step: 1, total: 2, stage: 'build', task: 'Add <login>', label: 'Building project'};
const run = {id: 'r1', job: 'job-1', running: true, started: 875, action: 'debug', title: 'Run fix', progress};
const info = (r) => runStatus(r, null, null, {info: true});  // what the info button opens while a run goes on
assert.equal(runStatus(run), '');
const banner = info(run);
assert.match(banner, /<span>Task 1 of 2<\/span>/);
assert.match(banner, /<dt>Now<\/dt><dd>Building · Add &lt;login&gt;</);
assert.match(banner, />0%<\/span>/);
assert.doesNotMatch(banner, /tasks done|Implement</);  // the bar and the status say it
assert.match(info({...run, progress: {...progress, step_through: 2, total: 3}}), /Tasks 1–2 of 3/);
globalThis.runHeader = Object.assign(() => ({}), {families: new Map([['r1', {job_runs: [{id: 'r1', label: 'Fix attempt 6'}]}]])});
assert.match(info(run), /Fix attempt 6 · Task 1 of 2/);
assert.match(info({...run, progress: {}}), /<span>Fix attempt 6<\/span>/);
assert.match(info({...run, progress: {step: 2, total: 5}}), /Fix attempt 6 · Step 2 of 5/);
const card = liveRunCard(run);
for (const part of ['Task 1 of 2', 'Building', '0%']) assert(card.includes(part), part);
assert.match(liveRunCard({...run, progress: {step: 2, total: 5}}), /Step 2 of 5/);
"""
        result = subprocess.run(["node", "-e", script, str(source)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_live_panel_details_elapsed_waiting_and_terminal_states(self):
        source = Path(__file__).resolve().parents[1] / "orchestrator/web/static/app.js"
        script = r"""
const fs = require('fs'), assert = require('node:assert/strict');
const source = fs.readFileSync(process.argv[1], 'utf8');
for (const name of ['drawLiveRun', 'runFailureGuidance', 'plainRunError', 'runDuration', 'runLaunchSettings', 'runRecovery', 'runRecoveryHtml', 'runRecoveryGuidance', 'runOutcome', 'runSays', 'whatFailed', 'startNeeds', 'startNeedsTitle', 'startNeedsActionsHtml', 'failedToStart', 'sameState', 'jobNow', 'runMeta', 'skippedModelReason', 'skippedModelsHtml', 'modelList', 'runCallsText', 'runFacts', 'technicalHtml', 'runNoticeHtml', 'runCardHtml', 'renderStructuredIssues', 'diskAtLimit', 'runDiskSpaceHtml', 'drawLiveRun', 'runStatus', 'updateRunStatus', 'setRunStatusHtml', 'runJobSignature', 'nextStep', 'suiteGroupsHtml', 'splitJobTitle', 'planMade', 'runHeader']) {
  const start = source.indexOf(`function ${name}(`);
  assert(start >= 0, `Missing function ${name}`);
  const end = source.indexOf('\n}', start) + 2;
  eval(source.slice(start, end).replace(`function ${name}`, `globalThis.${name} = function`));
}
require(require('path').join(require('path').dirname(process.argv[1]), 'html.js'));
require(require('path').join(require('path').dirname(process.argv[1]), 'run-progress.js'));
globalThis.activityView = globalThis.RunProgressView;
globalThis.runConnected = () => true;
globalThis.presentingRun = (r) => r;
globalThis.esc = Html.escape;
globalThis.plural = (n, word, many = `${word}s`) => `${n} ${Number(n) === 1 ? word : many}`;
globalThis.act = (action) => `data-action="${action}"`;
globalThis.stoppingRuns = new Set();
globalThis.wireRunGuidance = () => {};
globalThis.current = {page: 'run', args: ['r1']};
globalThis.state = {};
globalThis.refreshRunPlanReview = () => {};
globalThis.setHeader = () => {};
Date.now = () => 1000000;
const run = {id: 'r1', running: true, started: 875, action: 'execute', title: 'Build', command: 'orchestrator build',
  progress: {label: 'Implementing changes', task: 'Add <login>', step: 2, total: 10,
    active_models: ['provider/model-a'], models: ['provider/model-a'], agents: 1}};
const header = runHeader({...run, command: 'orchestrator script ux_review_run.py pass'});
assert.doesNotMatch(header.sub, /pill|Running/);
assert.equal(header.sub, '');  // the raw command is not shown; the status container carries what matters
const namedRun = {...run, job: 'job-18', job_title: 'Camelot Hills ground cover'};
assert.equal(runHeader(namedRun).title, 'Camelot Hills ground cover');
assert.equal(runHeader({...run, result_job: 'job-19'}, {job: {id: 'job-19', title: 'New feature'}}).title, 'New feature');
const info = (r) => runStatus(r, null, null, {info: true});  // what the info button opens while a run goes on
assert.doesNotMatch(info(namedRun), /<dt>Job<\/dt>/);
const many = info({...run, progress: {...run.progress,
  assigned_models: ['model-a', 'model-b', 'model-c', 'model-d', 'model-e'], active_models: [], models: []}});
assert.match(many, /model-a, model-b, model-c, and 2 more/);
assert.doesNotMatch(many, /model-d|model-e/);
const manyCalls = info({...run, progress: {...run.progress,
  calls: ['model-a', 'model-b', 'model-c', 'model-d'].map(model => ({model, age: 30}))}});
assert.match(manyCalls, /model-c \(working for 30s\), and 1 more/);
assert.doesNotMatch(manyCalls, /model-d/);
let html = info({...run, summary: 'Improve test coverage toward 80%', progress: {...run.progress, machines: ['mac-mini'], suites: ['tests/a.py', 'tests/b.py'], suite: 2}});
for (const part of ['Improve test coverage toward 80%', 'mac-mini', '2 planned · working on 2 of 2: b.py']) assert(html.includes(part), part);
assert.match(info(run), /Assigning a machine/);
html = info(run);
for (const part of ['Step 2 of 10', 'Implementing changes', 'provider/model-a', '(working)', '2m 5s', 'value="10"']) assert(html.includes(part), part);
assert.match(html, /<span>Step 2 of 10<\/span>/);
assert.doesNotMatch(html, /Add &lt;login&gt;|run-status-task/);
const first = info({...run, progress: {step: 1, total: 3, step_fraction: 0.4}});
assert.match(first, /Step 1 of 3/);
assert.match(first, /value="13" max="100"/);
const last = info({...run, progress: {step: 100, total: 100, step_fraction: 0.9}});
assert.match(last, /value="99" max="100"/);
const slow = info({...run, progress: {label: 'Waiting for claude-opus-4-7', agents: 1, models: ['gpt-5.4', 'claude-opus-4-7'], active_models: ['claude-opus-4-7'],
  calls: [{model: 'claude-opus-4-7', age: 485, timeout: 1200}],
  failed: [{model: 'gpt-5.4', reason: "Not supported <here>"}, {model: 'o1', reason: "couldn't start (is it installed?)"}]}});
for (const part of ['Waiting for claude-opus-4-7', 'claude-opus-4-7 (working for 8m)', 'Skipped models', 'Not supported &lt;here&gt;']) assert(slow.includes(part) || slow.includes(part.replace('&#39;', "'")), part);
const retrying = info({...run, progress: {...run.progress, retrying: true, retry: {model: 'x/free', attempt: 1, reason: '502_upstream_error'}, failed: [{model: 'x/free', reason: '502_upstream_error'}]}});
assert.match(retrying, /<dt>Now<\/dt><dd>Retrying · /);
assert.equal(retrying.split('502_upstream_error').length, 2, 'why a model failed is said once');
assert.doesNotMatch(slow, /data-run-slow-hint|Reasoning models often take/);
const skippedList = skippedModelsHtml([
  {model: 'openrouter/nvidia/nemotron-3.5-super-vl:free', reason: 'Error: [Nvidia] content safety screening is temporarily unavailable). Attempting fallback...'},
  {model: 'openrouter/google/gemma-4-31b-it:free', reason: 'Error: [Google AI Studio] google/gemma-4-31b-it:free is temporarily rate-limited upstream.'},
  {model: 'openrouter/google/gemma-4-26b-a4b-it:free', reason: 'Unexpected <provider> error'},
]);
assert.match(skippedList, /Skipped models \(3\)/);
assert.match(skippedList, /<strong>nemotron-3.5-super-vl<\/strong>/);
assert.match(skippedList, /OpenRouter · NVIDIA · Free/);
assert.match(skippedList, /Safety screening temporarily unavailable/);
assert.match(skippedList, /Temporarily rate-limited/);
assert.match(skippedList, /Model could not answer/);
assert.match(skippedList, /Unexpected &lt;provider&gt; error/);
assert.match(skippedList, /openrouter\/google\/gemma-4-31b-it:free/);
assert.equal((skippedList.match(/<details class="fold"/g) || []).length, 3);
assert.doesNotMatch(skippedList, /<details[^>]* open/);
assert.equal(skippedModelsHtml([]), '');

const fresh = info({...run, progress: {label: 'Waiting for m', agents: 1, models: ['m'], active_models: ['m'], calls: [{model: 'm', age: 30, timeout: 600}], failed: []}});
assert(fresh.includes('m (working for 30s)'));
assert.doesNotMatch(fresh, /run-slow-hint|Skipped models/);  // nothing to say until it has been quiet a while, or something was skipped
assert.doesNotMatch(runStatus({...run, running: false, exit_code: 0, progress: {...run.progress, calls: [{model: 'm', age: 500, timeout: 600}]}}), /run-slow-hint/);
const flaggedRun = {...run, running: false, exit_code: 0, progress: {label: 'Reading the model\'s answer', models: ['gpt-5.4', 'claude-opus-4-7'], failed: [{model: 'gpt-5.4', reason: 'Not supported'}]},
  result: {headline: '4 test files added with 49 tests, not checked yet', details: ['Location: Tests/'], tone: 'warn', partial: true}};
const flagged = runStatus(flaggedRun);
const flaggedInfo = info(flaggedRun);
for (const part of ['Run interrupted', '4 test files added with 49 tests', 'Location: Tests/']) assert(flagged.includes(part), part);
assert(flaggedInfo.includes('claude-opus-4-7'), 'claude-opus-4-7');
assert.doesNotMatch(flagged, /Reading the model|<dd>gpt-5.4|run-status-details/);  // not where it was, and details stay under info
assert.doesNotMatch(flaggedInfo, /Reading the model|<dd>gpt-5.4/);  // not the model that couldn't run
assert.match(runStatus({...run, running: false, exit_code: 0, progress: {label: 'Scheduling worker'}}), /Job execution complete|Run complete/);  // a finished run is never headlined with where it started
const waitingCard = runStatus({...run, waiting: true});
assert.match(waitingCard, /Waiting for you/);
assert.match(waitingCard, /data-run-prompt-form=/);
assert.match(waitingCard, /The run is waiting for your answer\./);
assert.doesNotMatch(waitingCard, /Terminal tab/);
assert.doesNotMatch(waitingCard, /data-run-prompt-send=/);
const yesNoCard = runStatus({...run, waiting: true, prompt: 'Continue with migration? [y/N]'});
assert.match(yesNoCard, /Continue with migration\? \[y\/N\]/);
assert.match(yesNoCard, /data-run-prompt-send="y"/);
assert.match(yesNoCard, /data-run-prompt-send="n"/);
for (const [progress, title] of [[{retry: {scheduled: true}}, 'Waiting to retry'], [{waiting_for_resources: true}, 'Waiting for resources']])
  assert(runStatus({...run, progress: {...run.progress, ...progress}}).includes(`${title}</h2>`), title);
assert.match(runStatus({...run, queued: true}), /Queued<\/h2>/);
for (const [more, now] of [[{progress: {retrying: true, label: 'Asking again'}}, 'Retrying · Asking again'], [{progress: {stage: 'verify', label: 'Running tests'}}, 'Verifying · Running tests'],
  [{action: 'new_job', progress: {label: 'Planning tasks'}}, 'Planning tasks']]) {
  assert.equal(runStatus({...run, ...more}), '', `${now}: working, so no card`);
  assert(info({...run, ...more}).includes(`<dt>Now</dt><dd>${now}</dd>`), now);
}
assert.match(runStatus({...run, stopping: true}), /Stopping…<\/h2>[^]*saving available progress/);
runConnected = () => false;
assert.match(runStatus(run), /Connection unavailable<\/h2>[^]*last reported progress/);
runConnected = () => true;
assert.equal(runStatus(run), '', 'nothing needs the person');
state.disk_required_bytes = 5e9; state.disk_free_bytes = 1e9;
const full = runStatus(run);
assert.match(full, /Disk space is low[^]*0\.9 GB[^]*status-actions[^]*data-disk-space[^>]*>Free space</);
assert.doesNotMatch(info(run), /Space available|Free space/, 'said once');
state.disk_free_bytes = 9e9;
assert.match(info(run), /Space available<\/dt><dd data-run-disk class="">8\.4 GB/);
const planning = info({...run, progress: {label: 'Planning implementation', agents: 0, models: [], active_models: []}});
assert.match(planning, /Planning implementation/);
assert.doesNotMatch(planning, /Step .* of|undefined|NaN/);
assert.match(runStatus({...run, running: false, exit_code: 1}), /tone-failed/);
assert.match(runStatus({...run, running: false, exit_code: 0}), /tone-done/);
const stoppedJobRun = runStatus({...run, job: 'job-1', action: 'execute', running: false, stopped: true});
assert.match(stoppedJobRun, /Run interrupted/);  // a stop nobody recorded as the person's is an interruption (runOutcome)
assert.match(stoppedJobRun, /Checking where the job stands/);  // the run says what happened; what to do next is the job's, shown once it loads (runRecovery)
assert.doesNotMatch(stoppedJobRun, /Open job/);
const completedCovRun = {...run, action: 'coverage', running: false, exit_code: 0, progress: {step: 5, total: 5, label: 'Coverage measurement complete'}};
const completedCov = runStatus(completedCovRun);
const completedCovInfo = info(completedCovRun);
assert.doesNotMatch(completedCov, /class="pill|Step 5 of 5|<progress|run-status-details/);  // it is over: its title says how it ended; details stay under info
assert.match(completedCov, /View coverage/);
assert.match(completedCovInfo, /Completed \(exit 0\)/);
assert.match(completedCovInfo, /None \(local run\)/);
assert.match(html, /<dt>Models<\/dt>/);
assert.match(info({...run, action: 'coverage', progress: {step: 1, total: 5}}), /None \(local run\)/);
assert.match(info({...run, progress: {label: 'Building', models: ['provider/model-a'], active_models: []}}), /provider\/model-a \(idle\)/);
assert.match(info({...run, progress: {label: 'Building', assigned_models: ['provider/model-b'], models: [], active_models: []}}), /provider\/model-b \(assigned\)/);

// Failure guidance and action buttons
const failedCov = runStatus({...run, action: 'coverage', running: false, exit_code: 1, error_summary: "No Swift source files or Package.swift manifest found yet"});
assert.match(failedCov, /tone-attention/);
assert.match(failedCov, /No tests yet/);
assert.doesNotMatch(failedCov, /Next steps to fix/);
assert.doesNotMatch(failedCov, /Elapsed/);
assert.doesNotMatch(failedCov, /Measuring code coverage failed/);
assert.match(failedCov, /Add tests/);
assert.match(failedCov, /href="#\/new\?type=coverage"/);
assert.match(failedCov, /href="#\/tests"/);

globalThis.current = {page: 'tests'};
const failedCovTestsPage = runStatus({...run, action: 'coverage', running: false, exit_code: 1, error_summary: "No Swift source files or Package.swift manifest found yet"});
assert.doesNotMatch(failedCovTestsPage, /Back to Tests/);
assert.doesNotMatch(failedCovTestsPage, /href="#\/tests"/);
globalThis.current = undefined;

const failedNoTests = runStatus({...run, action: 'coverage', running: false, exit_code: 1, error_summary: "No source files or tests found yet in this project. Create initial code and tests before measuring coverage."});
assert.match(failedNoTests, /No tests yet/);
assert.match(failedNoTests, /Add tests/);

const failedExited = runStatus({...run, action: 'coverage', running: false, exit_code: 1, error_summary: "[exited with code 1]"});
assert.match(failedExited, /No tests yet/);
assert.match(failedExited, /Add tests/);

const failedPyCov = runStatus({...run, action: 'coverage', running: false, exit_code: 1, error_summary: "pip install coverage required"});
assert.match(failedPyCov, /coverage\.py required/);
const retryCount = (failedPyCov.match(/Retry<\/button>/g) || []).length;
assert.equal(retryCount, 1, "There must be exactly one Retry button, no duplicates");

const failedCovTests = runStatus({...run, action: 'coverage', running: false, exit_code: 1, error_summary: "Coverage measurement failed because test suite had failing tests"});
assert.match(failedCovTests, /Tests failed during coverage/);
assert.match(failedCovTests, /Fix tests/);
assert.match(failedCovTests, /data-action="new_job"/);
assert.doesNotMatch(failedCovTests, /href="#\/new\?type=bug/);
assert.doesNotMatch(failedCovTests, /Run failed/);
assert.doesNotMatch(failedCovTests, /failed<\/strong>/);
const standaloneFailedCov = runStatus({...run, action: 'coverage', progress: null, running: false, exit_code: 1, error_summary: "Coverage measurement failed because test suite had failing tests"});
assert.match(standaloneFailedCov, /Coverage measurement/);
assert.doesNotMatch(standaloneFailedCov, /Run failed/);
assert.equal(runDuration(1000, 1025), "25s");
assert.equal(runDuration(1000, 1120), "2m 0s");

const failedBuild = runStatus({...run, action: 'build', running: false, exit_code: 1, error_summary: "compilation error: unresolved identifier"});
assert.match(failedBuild, /Build compilation failed/);
assert.match(failedBuild, /Fix build/);
assert.match(failedBuild, /data-action="build"/);

const failedCheck = runStatus({...run, action: 'check_config', running: false, exit_code: 1, error_summary: "Invalid config"});
assert.match(failedCheck, /Configuration check reported issues/);
assert.match(failedCheck, /Open Settings/);

const failedThinking = runStatus({...run, action: 'ux_pass', running: false, exit_code: 1, error_summary: "Thinking: Deep Reasoning model active... (3m 22s)"});
assert.match(failedThinking, /Run interrupted while model was thinking/);
assert.match(failedThinking, /data-auto-recover/);
assert.match(failedThinking, /data-cancel-autorecover/);

const nextFailed = nextStep({...run, action: 'coverage', running: false, exit_code: 1, error_summary: "No Swift source files or Package.swift manifest found yet"});
assert.match(nextFailed, /tone-failed/);
assert.match(nextFailed, /No tests yet/);
assert.match(nextFailed, /Add tests/);

const emptySuites = suiteGroupsHtml([]);
assert.match(emptySuites, /No test suites found in this project/);
assert.match(emptySuites, /Add tests/);
assert.match(emptySuites, /data-action="add_tests"/); // one click on the Tests page: the job starts without the form

let replacements = 0;
const clock = {textContent: ''};
globalThis.keepLoopsSmooth = () => {};  // (animations are tested on their own)
globalThis.selectionInside = () => false;
globalThis.refreshRunJob = () => {};  // reading where the job stands is the job page's data, tested with runRecovery
const panel = {set innerHTML(value) { replacements++; this.html = value; },
  querySelectorAll: () => [],
  querySelector: selector => selector === '[data-run-elapsed]' ? clock : {}};
const live = {set innerHTML(value) { replacements++; this.html = value; }, querySelectorAll: () => [], querySelector: () => clock}, toggle = {};
panel.querySelector = () => null;
globalThis.$ = selector => ({'#next-step': panel, '#run-live': live, '#run-info-toggle': toggle})[selector] || {};
updateRunStatus(run);
assert.equal(panel.html, '', 'the steps say it: no card');
assert.match(live.html, /Step 2 of 10/);
assert.deepEqual([live.hidden, toggle.hidden], [false, false]);
Date.now = () => 1001000;
updateRunStatus(run);
assert.equal(replacements, 2, 'Elapsed updates must preserve the status announcement');
assert.equal(clock.textContent, '2m 6s');
updateRunStatus({...run, waiting: true});
assert.equal(replacements, 4);
assert.match(panel.html, /Waiting for you/);
updateRunStatus({...run, running: false, exit_code: 1});
assert.match(panel.html, /tone-failed/);
assert.match(live.html, /^<div class="run-info">.*run-status-details/s, 'run details stay behind the info button after finishing');
assert.deepEqual([live.hidden, toggle.hidden], [false, false]);
// the console has its own card and terminal header: never the line or the info button
live.hidden = toggle.hidden = true;
assert.equal(drawLiveRun({...run, action: 'console'}), true);
assert.deepEqual([live.html, live.hidden, toggle.hidden], ['', true, true]);
// text being selected in the panel isn't pulled away: the redraw waits for a later poll
selectionInside = (el) => el === live;
updateRunStatus({...run, title: 'Renamed'});
const held = replacements;
selectionInside = () => false;
updateRunStatus({...run, title: 'Renamed'});
assert.equal(replacements, held + 2, 'drawn once the selection is gone');
// a model call getting older updates its own text, not the card: a redraw would lose a click on a fold
const callsText = {innerHTML: ''}, calling = (age, model = 'm') => ({...run, progress: {...run.progress, calls: [{model, age, timeout: 600}]}});
live.querySelector = selector => selector === '[data-run-calls]' ? callsText : clock;
updateRunStatus(calling(12));
const drawn = replacements;
assert.match(live.html, /data-run-calls>m \(working for 12s\)/);
updateRunStatus(calling(14));
assert.equal(replacements, drawn, 'an older call must not redraw the card');
assert.equal(callsText.innerHTML, 'm (working for 14s)');
updateRunStatus(calling(1, 'other'));
assert.equal(replacements, drawn + 2, 'another call does');

// Adaptive specification & planning statuses in status container
for (const phaseLabel of [
  'Synthesizing feature spec',
  'Assessing ambiguity & risk',
  'Evaluating intent gate',
  'Planning execution tasks',
  'Validating plan gate',
  'Replanning remaining tasks',
  'Generating interactive preview',
  'Analyzing feedback impact',
  'Refining from user feedback',
  'Consolidating & refactoring',
  'Reverting last iteration',
]) {
  const adaptiveRunning = info({
    ...run,
    action: 'new_job',
    result_job: '20261118-feature-1',
    job: null,
    running: true,
    progress: {
      step: 1,
      total: 3,
      label: phaseLabel,
      spec_stage: 'Pass A · Spec synthesis',
      planning_depth: 'sparse',
      gate_state: 'Intent gate · passed (assume_default)',
      experience_version: 'v0.2',
      feedback_impact: 'behavior_change · update_acceptance_criteria_and_code',
      models: ['provider/model-a'],
      active_models: ['provider/model-a'],
      agents: 1,
    },
  });
  assert(adaptiveRunning.includes(esc(phaseLabel)), `Status container should display live phase: ${phaseLabel}`);
  assert(adaptiveRunning.includes('Pass A · Spec synthesis (sparse input)'), 'Status container should display Pipeline stage');
  assert(adaptiveRunning.includes('Intent gate · passed (assume_default)'), 'Status container should display Gate status');
  assert(adaptiveRunning.includes('v0.2'), 'Status container should display Experience version');
  assert(adaptiveRunning.includes('behavior_change · update_acceptance_criteria_and_code'), 'Status container should display Feedback impact');
  assert.match(adaptiveRunning, /data-run-spec-stage/);
  assert.match(adaptiveRunning, /data-run-gate-state/);
  assert.match(adaptiveRunning, /data-run-experience-version/);
  assert.match(adaptiveRunning, /data-run-feedback-impact/);

  const adaptiveFinishedRun = {
    ...run,
    action: 'new_job',
    result_job: '20261118-feature-1',
    job: null,
    running: false,
    exit_code: 0,
    progress: {
      step: 3,
      total: 3,
      label: phaseLabel,
      spec_stage: 'Pass B · Execution planning',
      planning_depth: 'sparse',
      gate_state: 'Plan gate · auto-passed',
      models: ['provider/model-a'],
      active_models: [],
      agents: 0,
    },
  };
  const adaptiveFinished = runStatus(adaptiveFinishedRun);
  const adaptiveFinishedInfo = info(adaptiveFinishedRun);
  assert.match(adaptiveFinished, /Job created/, `Transient phase ${phaseLabel} must yield to completion label once done`);
  assert(adaptiveFinishedInfo.includes('Plan gate · auto-passed'));
}
"""
        result = subprocess.run(["node", "-e", script, str(source)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_inline_prompt_form_sends_answers_handles_errors_and_preserves_focus(self):
        source = Path(__file__).resolve().parents[1] / "orchestrator/web/static/app.js"
        script = r"""
const fs = require('fs'), assert = require('node:assert/strict');
const source = fs.readFileSync(process.argv[1], 'utf8');
const start = source.indexOf('function wireRunPromptForm(');
const end = source.indexOf('\n}\n', start) + 2;
eval(source.slice(start, end));

const calls = [], toasts = [];
let failNext = false;
globalThis.api = async (path, opts) => {
  calls.push([path, opts]);
  if (failNext) throw new Error('Network down');
  return { ok: true };
};
globalThis.toast = (msg, err) => toasts.push([msg, err]);

function makeForm(runId, value) {
  const listeners = { submit: [], yesClick: [], noClick: [] };
  const input = { name: 'answer', value, disabled: false };
  const btnYes = { disabled: false, dataset: { runPromptSend: 'y' }, addEventListener: (_, fn) => listeners.yesClick.push(fn) };
  const btnNo = { disabled: false, dataset: { runPromptSend: 'n' }, addEventListener: (_, fn) => listeners.noClick.push(fn) };
  const submitBtn = { disabled: false };
  const next = { runStatusSignature: 'sig-1' };
  const form = {
    dataset: { runPromptForm: runId },
    querySelector: (s) => s === 'input[name="answer"]' ? input : null,
    querySelectorAll: (s) => s === 'input, button' ? [input, btnYes, btnNo, submitBtn] : [btnYes, btnNo],
    addEventListener: (ev, fn) => { if (ev === 'submit') listeners.submit.push(fn); },
    closest: () => ({ querySelector: () => next }),
  };
  const container = { querySelectorAll: () => [form], closest: () => ({ querySelector: () => next }) };
  return { container, form, input, btnYes, btnNo, submitBtn, next, listeners };
}

(async () => {
  // Submitting text sends value + CR, clears input, and invalidates runStatusSignature.
  const f1 = makeForm('run-1', 'yes please');
  wireRunPromptForm(f1.container);
  wireRunPromptForm(f1.container); // idempotent double-wire
  assert.equal(f1.listeners.submit.length, 1);
  f1.listeners.submit[0]({ preventDefault() {} });
  await new Promise((r) => setTimeout(r, 10));
  assert.deepEqual(calls[0], ['runs/run-1/input', { method: 'POST', body: { data: 'yes please\r' } }]);
  assert.equal(f1.input.value, '');
  assert.equal(f1.next.runStatusSignature, '');

  // Quick Yes/No buttons send 'y\r' / 'n\r'.
  const f2 = makeForm('run-2', '');
  wireRunPromptForm(f2.container);
  f2.listeners.yesClick[0]();
  await new Promise((r) => setTimeout(r, 10));
  assert.deepEqual(calls[1], ['runs/run-2/input', { method: 'POST', body: { data: 'y\r' } }]);

  const f3 = makeForm('run-3', '');
  wireRunPromptForm(f3.container);
  f3.listeners.noClick[0]();
  await new Promise((r) => setTimeout(r, 10));
  assert.deepEqual(calls[2], ['runs/run-3/input', { method: 'POST', body: { data: 'n\r' } }]);

  // API failure toasts the error and re-enables controls so the user can retry.
  failNext = true;
  const f4 = makeForm('run-4', 'retry me');
  wireRunPromptForm(f4.container);
  f4.listeners.submit[0]({ preventDefault() {} });
  await new Promise((r) => setTimeout(r, 10));
  assert.deepEqual(toasts[0], ['Network down', true]);
  assert.equal(f4.input.disabled, false);
  assert.equal(f4.submitBtn.disabled, false);
  assert.equal(f4.input.value, 'retry me');
})();
"""
        result = subprocess.run(["node", "-e", script, str(source)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_server_run_status_renders_clean_title_subpoints_and_omits_models(self):
        source = Path(__file__).resolve().parents[1] / "orchestrator/web/static/app.js"
        script = r"""
const fs = require('fs'), assert = require('node:assert/strict');
const source = fs.readFileSync(process.argv[1], 'utf8');
for (const name of ['runFailureGuidance', 'plainRunError', 'runDuration', 'runLaunchSettings', 'runRecovery', 'runRecoveryHtml', 'runRecoveryGuidance', 'runOutcome', 'runSays', 'whatFailed', 'startNeeds', 'startNeedsTitle', 'startNeedsActionsHtml', 'failedToStart', 'sameState', 'jobNow', 'runMeta', 'skippedModelReason', 'skippedModelsHtml', 'modelList', 'runCallsText', 'runFacts', 'technicalHtml', 'runNoticeHtml', 'runCardHtml', 'renderStructuredIssues', 'diskAtLimit', 'runDiskSpaceHtml', 'runStatus']) {
  const start = source.indexOf(`function ${name}(`);
  assert(start >= 0, `Missing function ${name}`);
  const end = source.indexOf('\n}', start) + 2;
  eval(source.slice(start, end).replace(`function ${name}`, `globalThis.${name} = function`));
}
require(require('path').join(require('path').dirname(process.argv[1]), 'html.js'));
require(require('path').join(require('path').dirname(process.argv[1]), 'run-progress.js'));
globalThis.activityView = globalThis.RunProgressView;
globalThis.runConnected = () => true;
globalThis.presentingRun = (r) => r;
globalThis.esc = Html.escape;
globalThis.plural = (n, word, many = `${word}s`) => `${n} ${Number(n) === 1 ? word : many}`;
globalThis.act = (action) => `data-action="${action}"`;
globalThis.stoppingRuns = new Set();
globalThis.state = { disk_free_bytes: 14.0 * (1024 ** 3), disk_low: true };

const serverDoneRun = {
  id: 'run-srv-1',
  action: 'server_start',
  title: 'Start server',
  running: false,
  exit_code: 0,
  started: 100,
  ended: 104,
  progress: { machines: ['Leemos-MBP'] },
  result: {
    headline: 'Done: OpenDAoC-Core is running.',
    details: [
      'Container opendaoc-server Started',
      'Container opendaoc-db Started',
      'Waiting for every service to be up and healthy …',
    ],
    tone: 'ok',
  },
};
const serverDone = runStatus(serverDoneRun);
const serverDoneInfo = runStatus(serverDoneRun, null, null, { info: true });
assert(serverDone.includes('<h2 class="status-title">OpenDAoC-Core is running</h2>'), 'Server title should strip redundant Done: prefix');
assert(!serverDone.includes('class="pill'), 'The title says how it ended');
assert(serverDone.includes('<li>opendaoc-server — started</li>'), 'Container subpoints should be cleanly formatted');
assert(serverDone.includes('<li>opendaoc-db — started</li>'));
assert(!serverDone.includes('Waiting for every service'), 'Stale waiting line should not appear in completed server summary');
assert(!serverDone.includes('run-status-details'), 'Run details stay behind the info button, not on the status card');
assert(!serverDoneInfo.includes('<dt>Models</dt>'), 'Non-AI server runs should omit Models row');
assert(serverDoneInfo.includes('<span data-run-machines>Leemos-MBP</span>'));
assert(serverDoneInfo.includes('<span data-run-elapsed>4s</span>'));
assert.match(serverDoneInfo, /<dt>Space available<\/dt>[^]*data-run-disk[^]*>14.0 GB<\/dd>/);

// When disk space is healthy and the run isn't about disk space, omit the Disk space item.
globalThis.state = { disk_free_bytes: 19.0 * (1024 ** 3), disk_low: false };
const serverHealthyDisk = runStatus({
  id: 'run-srv-2',
  action: 'server_start',
  title: 'Start server',
  running: false,
  exit_code: 0,
  started: 100,
  ended: 104,
  progress: { machines: ['Leemos-MBP'] },
  result: { headline: 'Done: OpenDAoC-Core is running.', details: ['Container opendaoc-server Started'], tone: 'ok' },
}, null, null, { info: true });
assert(!serverHealthyDisk.includes('<dt>Disk space</dt>'), 'Healthy disk space should be omitted when not relevant to the run');
"""
        result = subprocess.run(["node", "-e", script, str(source)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)


class StoppingRunsTests(unittest.TestCase):
    """A run that started a model call in a process group of its own (as llm.py does) still stops, and stops it."""

    # The run starts a long "model call" in its own session that inherits the terminal, writes its pid, then waits.
    SCRIPT = ("import subprocess, sys, time, pathlib\n"
              "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True)\n"
              "pathlib.Path(sys.argv[1]).write_text(str(p.pid))\n"
              "print('calling the model', flush=True)\n"
              "time.sleep(60)\n")

    def wait_until(self, check, seconds):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if check():
                return True
            time.sleep(0.1)
        return False

    def test_stop_ends_the_run_and_its_model_call(self):
        import os
        from orchestrator.web.server import PtySession

        with tempfile.TemporaryDirectory() as root:
            pid_file = Path(root) / "child.pid"
            session = PtySession("stop-test", "execute", "Build", [sys.executable, "-c", self.SCRIPT, str(pid_file)], Path(root), {})
            self.assertTrue(self.wait_until(pid_file.exists, 10))
            child = int(pid_file.read_text())
            session.stop()
            self.assertTrue(self.wait_until(lambda: not session.running, 10), "the run kept showing as stopping")

            def gone():
                try:
                    os.kill(child, 0)
                except ProcessLookupError:
                    return True
                return False
            self.assertTrue(self.wait_until(gone, 5), "the model call was left running")

    def test_a_run_that_ends_by_itself_finishes_even_if_something_it_started_holds_the_terminal(self):
        from orchestrator.web.server import PtySession

        with tempfile.TemporaryDirectory() as root:
            script = ("import subprocess, sys\n"
                      "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(8)'], start_new_session=True)\n"
                      "print('done', flush=True)\n")
            session = PtySession("exit-test", "execute", "Build", [sys.executable, "-c", script], Path(root), {})
            self.assertTrue(self.wait_until(lambda: not session.running, 5), "the run looked busy after it ended")

    def test_working_with_ai_slices_into_subphases(self):
        p = RunProgress()
        p.feed(b"=== AI THINKING ===\n")
        self.assertEqual(p.snapshot()["label"], "Working with AI")

        p.feed(b"/bin/zsh -c \"rg -n foo bar\"\n")
        self.assertEqual(p.snapshot()["label"], "Reading codebase")

        p.feed(b"Updated src/app.py\n")
        self.assertEqual(p.snapshot()["label"], "Editing files")

        p.feed(b"mcp: github/get_issue started\n")
        self.assertEqual(p.snapshot()["label"], "Running tools")

        p.feed(b"/bin/zsh -c \"pytest tests/test_app.py\"\n")
        self.assertEqual(p.snapshot()["label"], "Running tests & build")

    def test_build_completion_without_tasks_does_not_jump_to_99_percent(self):
        progress = RunProgress()
        progress.feed(b'[progress] {"event":"start","stage":"build","build_targets_done":0,"build_targets_total":1}\n')
        progress.feed(b'[progress] {"event":"complete","stage":"build","build_targets_done":1,"build_targets_total":1}\n')
        self.assertEqual(progress.snapshot()["percent"], 40)
        progress.feed(b'[progress] {"event":"start","stage":"test"}\n')
        self.assertEqual(progress.snapshot()["percent"], 50)
        progress.feed(b'[progress] {"event":"complete","stage":"test"}\n')
        progress.feed("================================= 👀 REVIEW ==================================\n".encode("utf-8"))
        self.assertEqual(progress.snapshot()["percent"], 67)

    def test_granular_stages_skipped_retries_parallel_and_shared_frontend_renderer(self):
        progress = RunProgress()
        progress.feed(b"=== SUB-TASK 1/3: Fix auth ===\n")
        progress.feed(b'[progress] {"event":"start","stage":"implement","tasks_done":0,"tasks_total":3,"parallel_active":2}\n')
        progress.feed(b'[progress] {"event":"complete","stage":"implement","build_targets_done":0,"build_targets_total":2}\n')
        progress.feed(b'[progress] {"event":"start","stage":"build","build_targets_done":1,"build_targets_total":2}\n')
        progress.feed(b'[progress] {"event":"complete","stage":"build","build_targets_done":2,"build_targets_total":2}\n')
        progress.feed(b'[progress] {"event":"skip","stage":"test","reason":"no test command"}\n')
        progress.feed(b'[progress] {"event":"start","stage":"verify","requirements_verified":1,"requirements_total":3}\n')
        progress.feed(b'[progress] {"event":"retry","stage":"verify","model":"opencode/flint-40b-free","reason":"rate limit"}\n')

        snap = progress.snapshot()
        self.assertTrue(snap["retrying"])
        self.assertEqual(snap["retry"]["model"], "opencode/flint-40b-free")
        self.assertEqual(snap["metrics"]["parallel_active"], 2)
        self.assertEqual(snap["metrics"]["requirements_verified"], 1)
        self.assertEqual(snap["metrics"]["requirements_total"], 3)
        by_id = {s["id"]: s["status"] for s in snap["stages"]}
        # Completed and skipped stages are preserved during retry.
        self.assertEqual(by_id["implement"], "completed")
        self.assertEqual(by_id["build"], "completed")
        self.assertEqual(by_id["test"], "skipped")
        self.assertEqual(by_id["verify"], "retrying")
        self.assertGreater(snap["percent"], 0)

        # Shared frontend renderer consumes the exact same snapshot for Home (compact) and Job/Run details.
        js_path = Path(__file__).resolve().parents[1] / "orchestrator/web/static/run-progress.js"
        html_js = Path(__file__).resolve().parents[1] / "orchestrator/web/static/html.js"
        script = f"""
const assert = require("node:assert/strict");
require({repr(str(html_js))});
require({repr(str(js_path))});
const snap = {snap!r};
const run = {{ id: "r1", running: true, progress: snap }};
const compact = globalThis.RunProgressView.renderCompact(run, Html.escape);
const details = globalThis.RunProgressView.renderDetails(run, Html.escape);
assert(compact.includes(String(snap.percent) + "%"));
assert.equal(globalThis.RunProgressView.labelFor(globalThis.RunProgressView.runActivity(run)), "Retrying");  // the status says it
assert(!/Retrying|after /.test(details), "and it isn't said again under the bar");
assert(details.includes("2 parallel"));
assert(details.includes("1/3 requirements"));
assert(!details.includes("Test (skipped)") && !details.includes("tasks"));
const unmeasured = globalThis.RunProgressView.renderCompact({{ id: "r2", running: true, progress: {{ label: "Starting execution", percent: null }} }}, Html.escape);
assert(unmeasured.includes('value="0"') && unmeasured.includes(">0%<"), "a run with no measurement yet says 0%");
assert(!unmeasured.includes("is-indeterminate"), "and never loops");
assert.equal(globalThis.RunProgressView.runActivity({{ running: true, progress: {{ calls: [{{ model: "m1" }}] }} }}), "thinking");
assert.equal(globalThis.RunProgressView.runActivity({{ running: true, progress: {{ stage: "build", label: "Building project" }} }}), "building");
assert.equal(globalThis.RunProgressView.runActivity({{ running: true, progress: {{ stage: "verify", label: "Verifying changes" }} }}), "verifying");
assert.equal(globalThis.RunProgressView.runActivity({{ running: true, progress: {{ retrying: true }} }}), "retrying");
assert.equal(globalThis.RunProgressView.runActivity({{ running: false, stopped: true, progress: {{}} }}), "paused");
assert.equal(globalThis.RunProgressView.runActivity({{ running: false, exit_code: 0, progress: {{}} }}), "complete");
const completeOrb = globalThis.RunProgressView.renderHero("complete");
assert(completeOrb.includes('data-activity-state="complete"') && completeOrb.includes("#i-check"));
"""
        import json as _json
        script = script.replace(f"const snap = {snap!r};", f"const snap = {_json.dumps(snap)};")
        res = subprocess.run(["node", "-e", script], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_filter_persistent_log_chunk_removes_spinners_and_repeated_borders(self):
        from orchestrator.web.run_progress import filter_persistent_log_chunk
        state = {}
        raw = (
            b"\x1b[36m\xe2\xa0\x8b Thinking (Active stderr)... (Ctrl-C to cancel, 6m 24s)\x1b[0m\n"
            b"Ctrl-C to abort | dir: DAoC-Mobile | branch: main\n"
            b"------------------------------------------------------------------------------\n"
            b"------------------------------------------------------------------------------\n"
            b"\n\n\n"
            b"Running LLM (opencode/iceman-free, timeout=600s)\n"
            b"        [stderr] FAIL: test_repository_manifest_resolves\n"
        )
        filtered = filter_persistent_log_chunk(raw, state).decode("utf-8")
        self.assertNotIn("Thinking (Active stderr)", filtered)
        self.assertNotIn("Ctrl-C to abort", filtered)
        sep_lines = [ln for ln in filtered.splitlines() if ln and set(ln) == {"-"}]
        self.assertEqual(len(sep_lines), 1)
        self.assertIn("Running LLM (opencode/iceman-free", filtered)
        self.assertIn("[stderr] FAIL: test_repository_manifest_resolves", filtered)

        # Lines larger than 16 KB are preserved completely without truncation.
        long_line = ("x" * 20000).encode("utf-8")
        part1 = filter_persistent_log_chunk(long_line[:18000], state)
        part2 = filter_persistent_log_chunk(long_line[18000:] + b"\n", state)
        self.assertEqual(part1, b"")
        self.assertEqual(len(part2.decode("utf-8").strip()), 20000)

    def test_run_page_does_not_render_the_job_lifecycle_stepper(self):
        # The Plan / Build / Verify / Decide loop belongs to the job page; the run page is the run's own status and logs.
        source = (Path(__file__).resolve().parents[1] / "orchestrator/web/static/app.js").read_text(encoding="utf-8")
        run_page = source[source.index("pages.run = async"):source.index("async function loadSavedRun(")]
        self.assertNotIn("job-stepper", run_page)
        self.assertNotIn("job-oval", run_page)
        self.assertNotIn("renderJobStepperHtml", source)  # it only existed for the run page
        self.assertNotIn('<nav class="job-stepper"', source[source.index("pages.job = "):])  # history no longer shows the loop

    def test_a_live_refresh_keeps_the_readers_scroll_position(self):
        source = Path(__file__).resolve().parents[1] / "orchestrator/web/static/app.js"
        script = r"""
const fs = require("fs"), assert = require("node:assert/strict");
const src = fs.readFileSync(process.argv[1], "utf8");
const start = src.indexOf("function withScrollKept(");
assert(start >= 0);
const end = src.indexOf("\n}\n", start) + 3;
const page = { scrollTop: 640 }, view = { scrollTop: 90 };
globalThis.document = { scrollingElement: page };
globalThis.$ = () => view;
// the redraw drops both to the top, as replacing the page's content can
globalThis.apply = () => { page.scrollTop = 0; view.scrollTop = 0; };
eval(src.slice(start, end) + "\nglobalThis.withScrollKept = withScrollKept;");
withScrollKept(globalThis.apply);
assert(src.includes("apply(result, { keepScroll: true })"), "the live refresh uses it");
assert.equal(page.scrollTop, 640);
assert.equal(view.scrollTop, 90);
"""
        res = subprocess.run(["node", "-e", script, str(source)], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_run_page_logs_can_be_scrolled_to_on_a_phone(self):
        css = (Path(__file__).resolve().parents[1] / "orchestrator/web/static/style.css").read_text(encoding="utf-8")
        phone = css[css.index('@media (max-width: 760px) { .run-timeline'):]
        phone = phone[:phone.index("\n")]
        # the timeline is the scrolling area inside the fixed-height run card, not clipped by it
        for rule in ("overflow-y: auto", "flex: 1 1 0", "min-height: 0"):
            self.assertIn(rule, phone)
        self.assertRegex(css, r'body\[data-page="run"\] \.run-stream \{[^}]*min-height: 200px')

    def test_timeline_strips_noise_redacts_secrets_and_emits_diagnostics(self):
        from orchestrator.web.run_timeline import RunTimeline

        tl = RunTimeline()
        tl.feed(
            b"===== IMPLEMENTATION =====\n"
            b"Thinking (Active stderr)... (Ctrl-C to abort | dir: app)\n"
            b"Ctrl-C to abort | dir: app | branch: main\n"
            b"----------------------------------------\n"
            b"Running LLM (opencode/qwen-3.7-max, timeout=600s, role=builder)\n"
            b"Updated src/auth.py\n"
            b"Error: failed with token ghp_1234567890abcdef1234567890abcdef1234\n"
            b"[output] Received 120 chars in 2.5s\n"
        )
        tl.finish(0)
        diag = tl.diagnostics(running=False)
        step_lines = tl.lines(tl.steps[-1]["id"])
        joined = "\n".join(step_lines)
        self.assertNotIn("Thinking (Active stderr)", joined)
        self.assertNotIn("Ctrl-C to abort", joined)
        self.assertNotIn("ghp_1234567890", joined)
        actions = [e["action"] for e in diag["events"]]
        self.assertIn("llm_start", actions)
        self.assertIn("file_change", actions)
        self.assertIn("error", actions)
        self.assertIn("llm_end", actions)
        llm_start = next(e for e in diag["events"] if e["action"] == "llm_start")
        self.assertEqual(llm_start["provider"], "opencode")
        self.assertEqual(llm_start["role"], "builder")

    def test_share_button_shows_spinner_while_copying_log(self):
        app_js = (Path(__file__).resolve().parents[1] / "orchestrator" / "web" / "static" / "app.js").read_text(encoding="utf-8")
        start = app_js.index("  const logAction = e.target.closest(\"[data-run-log]\");")
        end = app_js.index("  const clearLock = e.target.closest(\"[data-clear-git-lock]\");", start)
        snippet = app_js[start:end]
        script = r"""
const assert = require('assert');
let resolveFetch;
let activeLogTransfers = 0;
const api = () => new Promise((res) => { resolveFetch = res; });
const plainLog = (t) => t;
const toast = () => {};
const navigator = { clipboard: { writeText: async () => {} } };
const window = {};
const closeMenu = (d) => d?.removeAttribute('open');
const summary = {
  innerHTML: '<svg class="icon" aria-hidden="true"><use href="#i-share"/></svg>',
  dataset: {},
  attrs: {},
  setAttribute(k, v) { this.attrs[k] = v; },
  removeAttribute(k) { delete this.attrs[k]; },
};
const details = {
  removedOpen: false,
  removeAttribute(k) { if (k === 'open') this.removedOpen = true; },
  querySelector(sel) { return sel === 'summary' ? summary : null; },
};
const btn = {
  disabled: false,
  dataset: { runLog: 'copy', path: 'logs/run.log' },
  closest(sel) { return sel === '[data-run-log]' ? btn : sel === 'details' ? details : null; },
};
const e = { target: btn };
(function() {
""" + snippet + r"""
})();
assert(summary.innerHTML.includes('inline-spinner'), 'expected spinner during copy');
assert.strictEqual(summary.attrs['aria-busy'], 'true');
assert.strictEqual(btn.disabled, true);
(async () => {
  resolveFetch({ text: 'hello log' });
  await new Promise((r) => setTimeout(r, 20));
  assert(summary.innerHTML.includes('#i-share'), 'expected share icon restored after copy');
  assert.strictEqual(summary.attrs['aria-busy'], undefined);
  assert.strictEqual(btn.disabled, false);
})();
"""
        res = subprocess.run(["node", "-e", script], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)


class StaleTaskCountDoesNotPinTheBarTests(unittest.TestCase):
    def test_a_run_that_only_reviews_still_fills_after_the_early_steps(self):
        p = RunProgress()
        p.feed(b'[progress] {"event":"start","stage":"implement","tasks_done":0,"tasks_total":3}\n')
        seen = []
        for line in ("[4/4] Implementation successful. Opening/updating Pull Request", "[5/5] Triggering local AI review for PR #3..."):
            p.feed((line + "\n").encode())
            seen.append(p.snapshot(True)["percent"])
        self.assertEqual(seen, [75, 80])

    def test_task_counts_still_drive_the_bar_when_no_bookkeeping_line_was_seen(self):
        p = RunProgress()
        p.feed(b'[progress] {"event":"start","stage":"implement","tasks_done":1,"tasks_total":4}\n')
        self.assertEqual(p.snapshot(True)["percent"], 25)

class ReviewLeavesRoomOnTheBarTests(unittest.TestCase):
    """Both reviews come after the pull request, so it must not leave the bar at 98% while they run."""

    def at_review(self):
        progress = RunProgress()
        progress.feed(b"[4/5] Implementation successful. Opening/updating Pull Request...\n")
        progress.feed(b'[progress] {"event":"progress","fraction":0.9,"label":"Updating linked apps"}\n')
        self.assertEqual(progress.snapshot()["percent"], 78)
        progress.feed(b"=== REVIEW ===\n")
        self.assertEqual(progress.snapshot()["percent"], 80)
        return progress

    def answer(self, progress, files):
        progress.feed(b"      - Running LLM (m, timeout=600s)...\n")
        for name in files:
            progress.feed(f"\u2192 Read src/{name}.ts\n".encode())
        during = progress.snapshot()["percent"]
        progress.feed(b"      - [output] Received 900 chars in 30.0s\n")
        return during, progress.snapshot()["percent"]

    def test_the_bar_keeps_moving_through_both_reviews(self):
        progress = self.at_review()
        ux_during, ux_done = self.answer(progress, ("a", "b", "c"))
        progress.feed(b"[5/5] Triggering local AI review for PR #3...\n")
        code_start = progress.snapshot()["percent"]
        code_during, code_done = self.answer(progress, ("d", "e", "f"))
        seen = [80, ux_during, ux_done, code_start, code_during, code_done]
        self.assertEqual(seen, sorted(seen))
        self.assertLess(80, ux_during)
        self.assertLess(code_start, code_during)
        self.assertLess(code_done, 99)

    def test_a_run_with_no_interface_review_starts_the_code_review_at_80(self):
        progress = self.at_review()
        progress.feed(b"[5/5] Triggering local AI review for branch x...\n")
        self.assertEqual(progress.snapshot()["percent"], 80)

    def test_a_long_review_call_is_paced_by_how_long_it_usually_takes(self):
        progress = self.at_review()
        progress.typical = lambda model: 100
        progress.feed(b"[5/5] Triggering local AI review for PR #3...\n")
        progress.feed(b"      - Running LLM (m, timeout=600s)...\n")
        waiting = progress.snapshot()["percent"]
        progress.calls[0]["since"] -= 120
        later = progress.snapshot()["percent"]
        self.assertGreater(later, waiting)
        self.assertLess(later, 99)

    def test_a_job_with_several_tasks_leaves_room_for_the_pull_request_and_reviews(self):
        progress = RunProgress()
        seen = []

        def feed(line):
            progress.feed((line + "\n").encode())
            seen.append(progress.snapshot()["percent"])

        feed("[1/5] Preparing git branch: x")
        for n in (1, 2, 3):
            feed(f'[progress] {{"event":"start","stage":"implement","tasks_done":{n - 1},"tasks_total":3}}')
            for header in (f"SUB-TASK {n}/3: ADD THE THING", "BUILDING", "TESTING"):
                feed(f"=== {header} ===")
        self.assertLess(seen[-1], 60)
        feed("=== PULL REQUEST ===")
        feed("[4/5] Implementation successful. Opening/updating Pull Request...")
        self.assertEqual(seen[-1], 60)
        feed("=== REVIEW ===")
        self.assertEqual(seen[-1], 80)
        self.assertEqual(seen, sorted(seen))

    def test_every_step_the_worker_prints_counts_out_of_the_same_total(self):
        source = (Path(__file__).resolve().parents[1] / "orchestrator/scripts/worker_run.py").read_text(encoding="utf-8")
        self.assertEqual(set(re.findall(r'"(?:\\n)?\[\d/(\d)\]', source)), {"5"})
