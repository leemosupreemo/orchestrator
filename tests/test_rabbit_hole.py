import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))
if str(ROOT_DIR / "orchestrator" / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT_DIR / "orchestrator" / "scripts"))


class RabbitHoleDetectionTests(unittest.TestCase):
    def test_loop_trouble_detector_stops_severe_thrashing_only(self):
        import common

        # Normal varied exploration must NOT trigger a rabbit-hole stop.
        normal = common.LoopTroubleDetector(start_time=1000.0)
        for line in [
            "→ Read orchestrator/a.py",
            "→ Read orchestrator/b.py",
            "→ Edit orchestrator/a.py",
            "→ Read tests/test_a.py",
        ]:
            normal.record_line(line, now=1001.0)
        self.assertIsNone(normal.should_stop_rabbit_hole())

        # 5 consecutive identical tool targets -> stop.
        consec = common.LoopTroubleDetector(start_time=1000.0)
        for _ in range(5):
            consec.record_line("→ Read orchestrator/broken.py", now=1001.0)
        self.assertIn("repeated identical tool target", consec.should_stop_rabbit_hole() or "")

        # Alternating between two reads while nothing changes -> stop.
        ping = common.LoopTroubleDetector(start_time=1000.0)
        for i in range(8):
            target = "orchestrator/foo.py" if i % 2 == 0 else "orchestrator/bar.py"
            ping.record_line(f"→ Read {target}", now=1001.0)
        self.assertIn("ping-pong", ping.should_stop_rabbit_hole() or "")

        # A provider failing repeatedly is a resource failure for model fallback, never a rabbit hole.
        err = common.LoopTroubleDetector(start_time=1000.0)
        for _ in range(5):
            err.record_line("502 Upstream error from Nvidia: Service temporarily overloaded", now=1001.0)
        self.assertIsNone(err.should_stop_rabbit_hole())
        self.assertIn("repeated upstream API error", err.should_stop_resource_failure() or "")

    def test_analyze_debug_loop_convergence_catches_no_op_and_file_churn(self):
        import common

        no_op_job = {
            "debug_history": [
                {"iteration": 1, "diff_hash": "abc123", "result": {"failing_tests": ["t1", "t2"]}},
                {"iteration": 2, "diff_hash": "abc123", "result": {"failing_tests": ["t1"]}},
            ]
        }
        res_no_op = common.analyze_debug_loop_convergence(no_op_job)
        self.assertTrue(res_no_op["is_stuck"])
        self.assertEqual(res_no_op["rabbit_hole_kind"], "no_op_loop")

        churn_job = {
            "debug_history": [
                {"iteration": 1, "diff_hash": "h1", "files_touched": ["src/a.py"], "result": {"failing_tests": ["t1", "t2"]}},
                {"iteration": 2, "diff_hash": "h2", "files_touched": ["src/a.py"], "result": {"failing_tests": ["t1"]}},
                {"iteration": 3, "diff_hash": "h3", "files_touched": ["src/a.py"], "result": {"failing_tests": ["t1", "t3"]}},
            ]
        }
        res_churn = common.analyze_debug_loop_convergence(churn_job)
        self.assertTrue(res_churn["is_stuck"])
        self.assertEqual(res_churn["rabbit_hole_kind"], "file_churn")

        progressing_job = {
            "debug_history": [
                {"iteration": 1, "diff_hash": "h1", "files_touched": ["src/a.py"], "result": {"failing_tests": ["t1", "t2"]}},
                {"iteration": 2, "diff_hash": "h2", "files_touched": ["src/b.py"], "result": {"failing_tests": ["t1"]}},
            ]
        }
        res_ok = common.analyze_debug_loop_convergence(progressing_job)
        self.assertFalse(res_ok["is_stuck"])
        self.assertEqual(res_ok["health"], "converging")

    def test_assess_scope_runaway(self):
        from orchestrator import rabbit_hole

        plan = {"summary": "Fix auth token check", "likely_files": ["src/auth.py"], "tasks": [{"title": "Fix check"}]}
        # Normal in-scope edit
        ok = rabbit_hole.assess_scope_runaway(plan, "10\t2\tsrc/auth.py\n", "M\tsrc/auth.py\n")
        self.assertFalse(ok["detected"])

        # Oversized (>2x 400-line budget) + unplanned manifest & files
        numstat = "900\t10\tsrc/auth.py\n20\t0\tpackage.json\n10\t0\ta.py\n10\t0\tb.py\n10\t0\tc.py\n"
        name_status = "M\tsrc/auth.py\nM\tpackage.json\nA\ta.py\nA\tb.py\nA\tc.py\n"
        runaway = rabbit_hole.assess_scope_runaway(plan, numstat, name_status)
        self.assertTrue(runaway["detected"])
        self.assertEqual(runaway["kind"], "scope_runaway")
        self.assertIn("Trim the change", runaway["trim_prompt"])

    def test_run_llm_stops_rabbit_hole_and_falls_back(self):
        from types import SimpleNamespace
        import llm

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            calls = []
            m1 = SimpleNamespace(id="m1", family="f1", aliases=[], cli="claude", context_chars=50000, required_clis=["claude"])
            m2 = SimpleNamespace(id="m2", family="f2", aliases=[], cli="codex", context_chars=50000, required_clis=["codex"])
            models = {"m1": m1, "m2": m2}

            def fake_run_single(model, prompt, *args, **kwargs):
                calls.append(model)
                if model == "m1":
                    raise llm.LLMRabbitHoleError(
                        model="m1", reason="repeated identical tool target 'a.py' (5x consecutively)",
                        duration=1.0, input_chars=50, output_chars=100, last_milestone="step 5",
                    )
                return '{"ok": true}'

            with (
                patch.object(llm, "free_only_testing", return_value=False),
                patch.object(llm, "get_model", side_effect=lambda mid: models.get(mid)),
                patch.object(llm, "get_all_models", return_value=[m1, m2]),
                patch.object(llm, "model_usable", return_value=True),
                patch.object(llm, "runnable_here", return_value=True),
                patch.object(llm, "get_prioritized_models", return_value=["m1", "m2"]),
                patch.object(llm, "_out_of_usage", return_value=False),
                patch.object(llm, "_run_llm_single", side_effect=fake_run_single),
                patch.object(llm, "_persist_handoff_checkpoint") as mock_persist,
                patch.object(llm, "build_handoff", return_value="handoff"),
            ):
                out, used, sess = llm.run_llm("m1", "Fix bug", cwd=root, job_id="j-rh")
            self.assertEqual(used, "m2")
            self.assertEqual(calls, ["m1", "m2"])
            self.assertIn("ok", out)
            failed_calls = [c for c in mock_persist.call_args_list if c.kwargs.get("failed_attempt")]
            self.assertTrue(failed_calls)
            self.assertIn("rabbit hole", failed_calls[0].kwargs["failed_attempt"][1])


def feed(detector, lines):
    for line in lines:
        detector.record_line(line, now=1001.0)
    return detector.should_stop_rabbit_hole()


class ProgressAwareDetectionTests(unittest.TestCase):
    def detector(self):
        import common
        return common.LoopTroubleDetector(start_time=1000.0)

    def test_repeated_productive_work_on_the_same_file_is_not_interrupted(self):
        cycle = ["→ Read orchestrator/a.py", "→ Edit orchestrator/a.py", "→ Run pytest tests/test_a.py", "→ Edit orchestrator/a.py"]
        self.assertIsNone(feed(self.detector(), cycle * 12))
        # Reading the same file again after each edit is new work too.
        self.assertIsNone(feed(self.detector(), ["→ Read orchestrator/a.py", "→ Edit orchestrator/a.py"] * 15))

    def test_repeated_unsuccessful_actions_without_new_evidence_trigger_recovery(self):
        reason = feed(self.detector(), ["→ Run pytest tests/test_a.py"] * 5)
        self.assertIn("nothing changed", reason or "")
        reason = feed(self.detector(), ["→ Read a.py", "→ Read b.py"] * 4)
        self.assertIn("ping-pong", reason or "")

    def test_confirmed_results_not_command_starts_are_counted(self):
        d = self.detector()
        feed(d, ["Running command: pytest tests/test_a.py", "succeeded in 200ms:"])
        # Starts that never reported how they ended are not evidence of repeated work.
        self.assertIsNone(feed(d, ["Running command: pytest tests/test_a.py"] * 8))
        confirmed = self.detector()
        lines = ["Running command: pytest tests/test_a.py", "exited 1 in 300ms:"] * 5
        self.assertIn("nothing changed", feed(confirmed, lines) or "")

    def test_edit_or_resolved_failure_or_fewer_failing_tests_resets_the_signals(self):
        d = self.detector()
        feed(d, ["→ Read a.py"] * 4)
        feed(d, ["→ Edit a.py"])
        self.assertIsNone(feed(d, ["→ Read a.py"] * 4))
        d = self.detector()
        feed(d, ["→ Read a.py"] * 4 + ["Finished 5 tests (3 failures)", "Finished 5 tests (2 failures)"])
        self.assertIsNone(feed(d, ["→ Read a.py"] * 4))
        d = self.detector()
        feed(d, ["Running command: pytest -q", "exited 1 in 5ms:", "→ Read a.py", "→ Read a.py", "→ Read a.py", "→ Read a.py",
                 "Running command: pytest -q", "succeeded in 5ms:"])
        self.assertIsNone(feed(d, ["→ Read a.py"] * 4))

    def test_the_stopped_attempt_reports_what_it_kept_repeating(self):
        d = self.detector()
        feed(d, ["→ Run pytest tests/test_a.py"] * 5)
        evidence = d.stagnation_evidence()
        self.assertIn("ran pytest tests/test_a.py", evidence["attempted"])
        self.assertIsNone(self.detector().stagnation_evidence())


class DebugConvergenceProgressTests(unittest.TestCase):
    def test_repeated_hypothesis_with_improving_tests_stays_productive(self):
        import common
        job = {"debug_history": [
            {"iteration": 1, "hypothesis": "the cache key ignores the locale", "diff_hash": "h1", "result": {"failing_tests": ["t1", "t2", "t3"]}},
            {"iteration": 2, "hypothesis": "the cache key ignores the locale", "diff_hash": "h2", "result": {"failing_tests": ["t1"]}},
        ]}
        result = common.analyze_debug_loop_convergence(job)
        self.assertFalse(result["is_stuck"])
        self.assertEqual(result["health"], "converging")
        # The same repeat with no improvement is still a loop.
        job["debug_history"][1]["result"] = {"failing_tests": ["t1", "t2", "t3"]}
        stuck = common.analyze_debug_loop_convergence(job)
        self.assertTrue(stuck["is_stuck"])

    def test_reverting_to_an_earlier_code_state_is_detected(self):
        import common
        job = {"debug_history": [
            {"iteration": 1, "diff_hash": "h1", "hypothesis": "one", "result": {"failing_tests": ["t1", "t2"]}},
            {"iteration": 2, "diff_hash": "h2", "hypothesis": "two", "result": {"failing_tests": ["t1", "t3"]}},
            {"iteration": 3, "diff_hash": "h1", "hypothesis": "three", "result": {"failing_tests": ["t1", "t2"]}},
        ]}
        result = common.analyze_debug_loop_convergence(job)
        self.assertEqual(result["rabbit_hole_kind"], "identical_code_state")

    def test_provider_failures_in_the_debug_loop_are_not_counted_as_attempts(self):
        import common
        job = {"debug_history": [
            {"iteration": 1, "hypothesis": "same idea here", "result": {"failing_tests": ["t1"]}},
            {"iteration": 2, "hypothesis": "same idea here", "result": {"aborted": True}},
        ]}
        self.assertFalse(common.analyze_debug_loop_convergence(job)["is_stuck"])


def _git(root, *args):
    import subprocess
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@example.invalid", "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin", "HOME": str(root)}
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=True, env=env).stdout.strip()


class ScopeRunawayFromStartRevisionTests(unittest.TestCase):
    PLAN = {"summary": "Fix auth", "likely_files": ["src/auth.py"], "tasks": [{"title": "Fix"}]}

    def repo(self, tmp):
        root = Path(tmp)
        _git(root, "init", "-q")
        (root / "src").mkdir()
        (root / "src" / "auth.py").write_text("x = 1\n")
        _git(root, "add", "-A")
        _git(root, "commit", "-qm", "base")
        return root, _git(root, "rev-parse", "HEAD")

    def sprawl(self, root, count=7, commit=True):
        for i in range(count):
            (root / f"extra{i}.py").write_text("y = 1\n")
        if commit:
            _git(root, "add", "-A")
            _git(root, "commit", "-qm", "sprawl")

    def test_committed_job_changes_are_included(self):
        from orchestrator import rabbit_hole
        with tempfile.TemporaryDirectory() as tmp:
            root, base = self.repo(tmp)
            self.sprawl(root)
            job = {"plan": self.PLAN, "quality_base": base}
            self.assertTrue(rabbit_hole.check_workspace_scope_runaway(root, job)["detected"])
            # Against HEAD alone (the old behavior) the committed sprawl is invisible.
            self.assertFalse(rabbit_hole.check_workspace_scope_runaway(root, {"plan": self.PLAN})["detected"])

    def test_uncommitted_and_new_files_are_included(self):
        from orchestrator import rabbit_hole
        with tempfile.TemporaryDirectory() as tmp:
            root, base = self.repo(tmp)
            self.sprawl(root, commit=False)
            self.assertTrue(rabbit_hole.check_workspace_scope_runaway(root, {"plan": self.PLAN, "quality_base": base})["detected"])

    def test_approved_scope_and_planned_work_are_allowed(self):
        from orchestrator import rabbit_hole
        with tempfile.TemporaryDirectory() as tmp:
            root, base = self.repo(tmp)
            self.sprawl(root)
            accepted = [f"extra{i}.py" for i in range(7)]
            for key in ("scope_accepted", "accepted_scope_paths"):
                job = {"plan": self.PLAN, "quality_base": base, key: accepted}
                self.assertFalse(rabbit_hole.check_workspace_scope_runaway(root, job)["detected"], key)
        with tempfile.TemporaryDirectory() as tmp:
            root, base = self.repo(tmp)
            plan = {**self.PLAN, "likely_files": ["src/auth.py"] + [f"extra{i}.py" for i in range(7)]}
            self.sprawl(root)
            self.assertFalse(rabbit_hole.check_workspace_scope_runaway(root, {"plan": plan, "quality_base": base})["detected"])

    def test_unknown_start_revision_falls_back_instead_of_failing(self):
        from orchestrator import rabbit_hole
        with tempfile.TemporaryDirectory() as tmp:
            root, _base = self.repo(tmp)
            self.assertFalse(rabbit_hole.check_workspace_scope_runaway(root, {"plan": self.PLAN, "quality_base": "deadbeef" * 5})["detected"])


class RecoveryTests(unittest.TestCase):
    def test_provider_interruptions_do_not_consume_the_implementation_budget(self):
        import common
        from orchestrator import rabbit_hole
        job = {}
        common.start_correction_attempt(job, kind="implementation")
        before = dict(job["correction_budget"])
        common.record_correction_iteration(job, kind="implementation", resource_interrupted=True)
        cb = job["correction_budget"]
        self.assertEqual((cb["total_attempts"], cb["correction_attempts"]), (before["total_attempts"], before["correction_attempts"]))
        # Provider and prerequisite failures never read as stagnation.
        for text in ("No model could answer (tried: m1 (out of usage)). Last error: usage limit reached",
                     "502 Upstream error: overloaded", "xcodebuild not found"):
            self.assertIsNone(rabbit_hole.stagnation_from_error(text))
        found = rabbit_hole.stagnation_from_error(
            "No model could answer (tried: m1 (rabbit hole: loop; kept repeating: ran pytest x)). "
            "Last error: m1 stopped in rabbit hole: repeated identical tool target 'a.py'")
        self.assertIn("repeated identical tool target", found["reason"])

    def test_fallback_model_is_told_the_failed_approach_and_to_change_it(self):
        import llm
        failed = llm.LLMRabbitHoleError("m1", "repeated identical tool target 'a.py'", 1.0, 10, 10, "step 5",
                                        attempted=["ran pytest tests/test_a.py", "read a.py"])
        with tempfile.TemporaryDirectory() as tmp:
            handoff = llm.build_handoff([("m1", failed.failed_approach)], cwd=Path(tmp), job_id=None)
        self.assertIn("ran pytest tests/test_a.py", handoff)
        self.assertIn("materially different approach", handoff)

    def worker_patches(self):
        import worker_run
        return worker_run, [
            patch.object(worker_run, "write_json"), patch.object(worker_run, "update_issue_status"),
            patch.object(worker_run, "trigger_followup_iteration"),
        ]

    def run_change(self, job):
        worker_run, patches = self.worker_patches()
        mocks = [p.start() for p in patches]
        self.addCleanup(lambda: [p.stop() for p in patches])
        with patch("orchestrator.experience_loop.record_failure_lesson"), contextlib_redirect():
            started = worker_run.change_approach(Path("job.json"), job, 7, kind="stagnation", reason="looping",
                                                 attempted=["ran pytest x"], instructions="It kept repeating steps.")
        return started, mocks[2]

    def test_successful_strategy_change_continues_and_remembers_the_failure(self):
        job = {"title": "Fix auth", "plan": {"summary": "Fix auth"}}
        started, followup = self.run_change(job)
        self.assertTrue(started)
        followup.assert_called_once()
        prompt = followup.call_args.args[2]
        self.assertIn("Changing approach — the previous attempt wasn't making progress.", prompt)
        self.assertIn("ran pytest x", prompt)
        self.assertEqual(job["correction_budget"]["stagnations"][0]["attempted"], ["ran pytest x"])
        self.assertTrue(job["correction_budget"]["strategy_pivot_used"])

    def test_exhausted_recovery_stops_incomplete_without_another_retry(self):
        job = {"title": "Fix auth", "plan": {"summary": "Fix auth"}, "status": "executing"}
        started, followup = self.run_change(job)
        self.assertTrue(started)
        followup.reset_mock()
        # The same loop again with the one allowance spent: no further automatic retry.
        job["correction_budget"]["active_attempt"] = None
        job["status"] = "executing"
        worker_run, patches = self.worker_patches()
        mocks = [p.start() for p in patches]
        self.addCleanup(lambda: [p.stop() for p in patches])
        with patch("orchestrator.experience_loop.record_failure_lesson"), contextlib_redirect():
            again = worker_run.change_approach(Path("job.json"), job, 7, kind="stagnation", reason="looping again", instructions="x")
        self.assertFalse(again)
        mocks[2].assert_not_called()
        self.assertEqual(job["status"], "human-needed")
        self.assertEqual(job["verification_state"], "unverified")
        self.assertIn("Nothing was marked complete", job["last_error"])
        self.assertNotIn("complete", job.get("completion_summary", "").replace("Incomplete", "").lower())
        self.assertEqual(len(job["correction_budget"]["stagnations"]), 2)   # history is kept, not reset


class EditEvidenceTests(unittest.TestCase):
    """An edit is progress only if it changed the code to a state not seen before, or an outcome improved."""

    def detector(self):
        import common
        self.state = ["S0"]
        return common.LoopTroubleDetector(start_time=1000.0, fingerprint=lambda: self.state[0])

    def step(self, d, line, state=None):
        if state is not None:
            self.state[0] = state     # what the previous edit left behind, as seen when the next step starts
        d.record_line(line, now=1001.0)
        return d.should_stop_rabbit_hole()

    def test_edit_revert_cycles_are_detected(self):
        d = self.detector()
        self.assertIsNone(self.step(d, "→ Edit a.py"))
        self.assertIsNone(self.step(d, "→ Edit a.py", "S1"))            # new state: progress
        self.assertIsNone(self.step(d, "→ Edit a.py", "S0"))            # back to the start: revert 1
        reason = self.step(d, "→ Edit a.py", "S1")                      # revert 2: the third edit's state was seen before
        self.assertIn("edit/revert cycle", reason or "")
        self.assertIn("edited", " ".join(d.stagnation_evidence()["attempted"]))

    def test_an_edit_that_changes_nothing_is_not_progress(self):
        d = self.detector()
        reason = None
        for _ in range(7):
            reason = self.step(d, "→ Edit a.py") or reason   # the code never moves
        self.assertIn("nothing changed", reason or "")

    def test_repeated_edits_to_new_states_are_productive_without_failing_checks(self):
        d = self.detector()
        for i in range(12):
            self.assertIsNone(self.step(d, "→ Edit a.py", f"S{i + 1}"))

    def test_ineffective_churn_after_failing_checks_is_detected(self):
        d = self.detector()
        reason = None
        for i in range(6):
            reason = reason or self.step(d, "→ Edit a.py", f"S{i + 1}")
            reason = reason or self.step(d, "Running command: pytest tests/test_a.py")
            reason = reason or self.step(d, "exited 1 in 90ms:")
        self.assertIn("without the failing check improving", reason or "")

    def test_repeated_edits_with_improving_outcomes_are_allowed(self):
        d = self.detector()
        counts = [9, 8, 7, 6, 5, 4, 3, 2]
        for i, failing in enumerate(counts):
            self.assertIsNone(self.step(d, "→ Edit a.py", f"S{i + 1}"))
            self.assertIsNone(self.step(d, "Running command: pytest tests/test_a.py"))
            self.assertIsNone(self.step(d, "exited 1 in 90ms:"))
            self.assertIsNone(self.step(d, f"Finished 20 tests ({failing} failures)"))

    def test_new_evidence_forgives_earlier_edits(self):
        d = self.detector()
        for i in range(3):
            self.step(d, "→ Edit a.py", f"S{i + 1}")
            self.step(d, "Running command: pytest -q")
            self.step(d, "exited 1 in 90ms:")
        self.step(d, "→ Read b.py")                                   # a file not looked at before
        for i in range(3):
            self.assertIsNone(self.step(d, "→ Edit a.py", f"T{i}"))
            self.step(d, "Running command: pytest -q")
            self.assertIsNone(self.step(d, "exited 1 in 90ms:"))

    def test_content_fingerprint_matches_when_the_same_code_is_written_back(self):
        from orchestrator import builder_check
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git(root, "init", "-q")
            target = root / "a.py"
            target.write_text("x = 1\n")
            first = builder_check.tree_fingerprint(root, content=True)
            target.write_text("x = 2\n")
            self.assertNotEqual(first, builder_check.tree_fingerprint(root, content=True))
            target.write_text("x = 1\n")
            self.assertEqual(first, builder_check.tree_fingerprint(root, content=True))

    def test_file_churn_across_attempts_ignores_a_summary_without_failing_tests(self):
        import common
        churn = {"debug_history": [
            {"iteration": 1, "diff_hash": "h1", "files_touched": ["src/a.py"], "result": {"failing_tests": ["t1", "t2"]}},
            {"iteration": 2, "diff_hash": "h2", "files_touched": ["src/a.py"], "result": {"failing_tests": ["t1", "t2"]}},
            {"iteration": 3, "diff_hash": "h3", "files_touched": ["src/a.py"], "result": {"failing_tests": ["t1", "t2"]}},
        ]}
        self.assertEqual(common.analyze_debug_loop_convergence(churn, {"failing_tests": []})["rabbit_hole_kind"], "file_churn")


class PivotAllowanceTests(unittest.TestCase):
    def test_a_second_pivot_is_refused_even_while_an_attempt_is_still_active(self):
        import common
        import worker_run
        job = {"title": "Fix auth", "plan": {"summary": "Fix auth"}, "status": "executing"}
        common.start_correction_attempt(job, kind="implementation")          # a correction is in flight
        self.assertIsNotNone(job["correction_budget"]["active_attempt"])
        patches = [patch.object(worker_run, "write_json"), patch.object(worker_run, "update_issue_status"),
                   patch.object(worker_run, "trigger_followup_iteration")]
        mocks = [p.start() for p in patches]
        self.addCleanup(lambda: [p.stop() for p in patches])
        with patch("orchestrator.experience_loop.record_failure_lesson"), contextlib_redirect():
            first = worker_run.change_approach(Path("job.json"), job, 7, kind="stagnation", reason="loop one", instructions="a")
            self.assertIsNotNone(job["correction_budget"]["active_attempt"])  # not cleared by hand
            second = worker_run.change_approach(Path("job.json"), job, 7, kind="stagnation", reason="loop two", instructions="b")
        self.assertTrue(first)
        self.assertFalse(second)
        mocks[2].assert_called_once()
        self.assertEqual(job["status"], "human-needed")
        self.assertEqual(job["correction_budget"]["total_attempts"], 1)       # the pivot joined the active attempt
        # Carrying on with the authorized recovery is still allowed; starting another is not.
        self.assertEqual(common.can_attempt_correction(job, kind="strategy_pivot"), (True, "active_attempt"))
        self.assertFalse(common.can_initiate_recovery(job)[0])


def contextlib_redirect():
    import contextlib
    return contextlib.redirect_stdout(io.StringIO())


if __name__ == "__main__":
    unittest.main()
