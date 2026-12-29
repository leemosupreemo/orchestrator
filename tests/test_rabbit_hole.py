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

    def test_the_first_app_of_a_new_project_is_not_a_runaway(self):
        from orchestrator import rabbit_hole
        from orchestrator.scripts import worker_run
        plan = {"summary": "Snake", "tasks": [{"title": "Game", "likely_files": ["index.html"]}]}
        for start, held in (({"README.md": "New"}, False), ({"README.md": "New", "old.py": "x = 1"}, True)):
            with self.subTest(start), tempfile.TemporaryDirectory() as tmp, patch.object(worker_run, "ROOT", Path(tmp)):
                root = Path(tmp)
                _git(root, "init", "-q")
                for name, text in start.items():
                    (root / name).write_text(text)
                _git(root, "add", "-A")
                _git(root, "commit", "-qm", "start")
                job = {"plan": plan, "quality_base": _git(root, "rev-parse", "HEAD")}
                (root / "index.html").write_text("<p>\n" * 865)
                _git(root, "add", "-A")
                _git(root, "commit", "-qm", "game")
                self.assertEqual(rabbit_hole.check_workspace_scope_runaway(root, job)["detected"], held)
                self.assertEqual(bool(worker_run._diff_scope_expansion(job)), held)

    def test_the_check_before_the_review_reads_the_change_and_asks_a_person_once(self):
        """It passed the shell a list, so Git printed its help and the check saw no changes, whatever the job had done."""
        from orchestrator.scripts import worker_run
        with tempfile.TemporaryDirectory() as tmp, patch.object(worker_run, "ROOT", Path(tmp)):
            root, base = self.repo(tmp)
            self.sprawl(root)
            job = {"plan": self.PLAN, "quality_base": base}
            self.assertEqual((worker_run._diff_scope_expansion(job) or {}).get("reasons"), ["touched 7 files the plan didn't mention"])
            self.assertIsNone(worker_run._diff_scope_expansion({**job, "scope_accepted": [f"extra{i}.py" for i in range(7)]}))
            answered = {"question": f"{worker_run.SCOPE_PAUSE}: too many files", "answer": "Keep them"}
            self.assertIsNone(worker_run._diff_scope_expansion({**job, "clarification_history": [answered]}))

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

    TRIM = ("Revert or remove each item below. Undo that. Also add a leaderboard next time. Rethink the seats from scratch.\n"
            "Reviewer feedback:\nReview blockers:\n- buttons ignore Enter")

    def approved_job(self, root):
        from orchestrator import oversight
        job = {"title": "Add seats", "status": "review-needed", "verification_required": True, "completed_tasks": [0],
               "plan": {"summary": "Add seats", "tasks": [{"title": "Seats", "likely_files": ["a.py"]}], "acceptance_criteria": ["Seats can be added"],
                        "test_cases": [{"title": "Add", "type": "functionality", "expected": "a seat", "covers": ["Seats can be added"], "tests": ["test_a: adds"]}]},
               "spec": {"intent": "Add seats", "acceptance_criteria": [{"id": "AC-1", "text": "Seats can be added", "provenance": "inferred"}]}}
        oversight.approve(job, "person", root)
        return job

    def test_our_own_instructions_change_nothing_that_was_approved(self):
        """The reported stop: the note to trim a change became a requirement, which voided the approval, so the fix could not start."""
        from orchestrator import acceptance, experience_loop, oversight
        worker_run, _ = self.worker_patches()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for kind in ("scope_runaway", "stagnation"):
                job = self.approved_job(root)
                with patch.object(worker_run, "write_json"), patch.object(worker_run, "trigger_followup_iteration") as followup, \
                        patch("orchestrator.experience_loop.record_failure_lesson"), contextlib_redirect():
                    self.assertTrue(worker_run.change_approach(Path("job.json"), job, 7, kind=kind, reason="r", files=["x.py"], instructions=self.TRIM))
                outcome = experience_loop.apply_experience_feedback(job, followup.call_args.args[2], root=root, **followup.call_args.kwargs)
                self.assertEqual((outcome["next_execution"], outcome["created_backlog_jobs"]), ("build_refinement", []))
                self.assertEqual([c["text"] for c in acceptance.criteria(job)], ["Seats can be added"], kind)
                self.assertEqual(oversight.dispatch_block(job, root), "", kind)
                self.assertIsNone(acceptance._unmapped_requirements(job))

    def test_a_job_already_stopped_by_that_can_go_on(self):
        from orchestrator import acceptance, oversight
        with tempfile.TemporaryDirectory() as tmp:
            root, own = Path(tmp), "No unplanned files: remove each of these unless the task needs it: README.md"
            job = self.approved_job(root)
            job["spec"]["acceptance_criteria"].append({"id": "AC-2", "text": own, "provenance": "inferred", "source": "orchestrator"})
            job["plan"]["acceptance_criteria"].append(own)
            self.assertEqual(oversight.dispatch_block(job, root), "")
            self.assertIsNone(acceptance._unmapped_requirements(job))
            self.assertEqual([c["text"] for c in acceptance.criteria(job)], ["Seats can be added"])
            job["plan"]["acceptance_criteria"].append("Seats have colours")
            job["spec"]["acceptance_criteria"].append({"id": "AC-3", "text": "Seats have colours", "provenance": "explicit"})
            self.assertIn("Approve it again", oversight.dispatch_block(job, root), "a real change still needs an approval")

    def test_a_job_damaged_before_that_is_judged_on_its_real_requirements_only(self):
        import copy
        from orchestrator import acceptance, experience_loop, living_spec, rabbit_hole
        job = {"title": "Add seats", "plan": {"summary": "Seats. `make test` stays green."},
               "correction_budget": {"stagnations": [{"kind": "scope_runaway", "reason": "diff added 7878 lines"}]},
               "spec": {"intent": "Add seats", "functional_requirements": [{"id": "R-1", "text": "Seats", "source": "user_prompt"}],
                        "acceptance_criteria": [{"id": "AC-1", "text": "Do not add anything new", "provenance": "explicit", "source": "user_prompt"}]}}
        note = rabbit_hole.pivot_prompt(job, "Do not add anything new. Look for extras.")
        rethink = {"feedback_type": "fundamental_rethink"}
        damaged = experience_loop.apply_feedback_to_spec(job["spec"], note, rethink)           # as it was saved: the person's words
        damaged = experience_loop.apply_feedback_to_spec(damaged, "Make the seats blue.", rethink)  # these are theirs
        job["spec"] = damaged
        job["plan"]["acceptance_criteria"] = [c["text"] for c in damaged["acceptance_criteria"]]
        job["outcome_verification"] = [{"id": c["id"], "text": c["text"], "status": "unmet"} for c in damaged["acceptance_criteria"]]
        self.assertGreater(len(job["plan"]["acceptance_criteria"]), 5)
        before = copy.deepcopy(job)
        self.assertEqual([c["text"] for c in acceptance.criteria(job, limit=None)], ["Do not add anything new", "Make the seats blue"])   # one was asked for too
        self.assertEqual([r["text"] for r in living_spec.effective_intent_baseline(job)["requirements"]],
                         ["Seats", "Do not add anything new", "Make the seats blue"])
        self.assertEqual(job, before, "reading a job never changes it")
        from orchestrator import requirement_status
        self.assertEqual(set(requirement_status._stated(job)[0]), {"seats", "make the seats blue"}, "nor are criteria grouped under one")
        repaired = acceptance.without_retry_notes(job)
        self.assertEqual([len(repaired["plan"]["acceptance_criteria"]), len(repaired["outcome_verification"])], [2, 2])
        self.assertIs(acceptance.without_retry_notes({"spec": {}}).get("plan"), None)
        healthy = {"spec": {"acceptance_criteria": ["x"], "feedback_history": [{"feedback": "Make it blue."}]}}
        self.assertIs(acceptance.without_retry_notes(healthy), healthy)

    def test_a_confirmed_stall_becomes_a_lesson_once_per_attempt_even_when_recovery_is_exhausted(self):
        from orchestrator import experience_loop
        worker_run, patches = self.worker_patches()
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        with tempfile.TemporaryDirectory() as tmp:
            self.enterContext(patch.object(worker_run, "ROOT", Path(tmp)))
            job = {"job_id": "j-9", "title": "Fix auth", "status": "executing", "plan": {"summary": "Fix auth", "likely_files": ["src/auth.py"]}}

            def stall(reason):
                with contextlib_redirect():
                    return worker_run.change_approach(Path("job.json"), job, 7, kind="stagnation", reason=reason, files=["src/auth.py"],
                                                      instructions="It kept repeating steps.")

            self.assertTrue(stall("Repeated edits to src/auth.py changed nothing"))
            (lesson,) = experience_loop.stored_lessons(Path(tmp))
            self.assertEqual((lesson["category"], lesson["files"], lesson["count"], lesson["resolution"]), ("ineffective_attempts", ["src/auth.py"], 1, None))
            job["correction_budget"]["active_attempt"] = None
            self.assertFalse(stall("Repeated edits to src/auth.py changed nothing"))     # the one allowance is spent: stopped
            self.assertFalse(stall("Repeated edits to src/auth.py changed nothing"))     # replayed: the same attempt again
            (lesson,) = experience_loop.stored_lessons(Path(tmp))
            self.assertEqual((lesson["count"], lesson["jobs"]), (2, ["j-9"]))            # two distinct attempts of one job, not three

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


class StreamLoopTests(unittest.TestCase):
    """The detector as wired into llm: a real subprocess's output is read line by line and the call is stopped or let finish."""

    def run_script(self, script, cwd=None):
        import os
        import llm
        patches = [
            patch.object(llm, "get_llm_command", return_value=script),
            patch.object(llm, "get_llm_env", return_value=dict(os.environ)),
            patch.object(llm, "_claude_plugin_warnings", return_value=[]),
            patch.object(llm, "append_log"),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        with contextlib_redirect():
            return llm._run_llm_single_unlimited("fake-model", "do it", cwd=cwd, timeout=30, role="builder", raw=True)  # the scripts edit files

    def test_a_provider_that_keeps_failing_raises_an_ordinary_error_not_a_rabbit_hole(self):
        import llm
        from orchestrator import rabbit_hole
        line = "echo '502 Upstream error from Nvidia: Service temporarily overloaded'; "
        with self.assertRaises(RuntimeError) as caught:
            self.run_script(line * 6 + "sleep 5")
        self.assertNotIsInstance(caught.exception, llm.LLMRabbitHoleError)
        self.assertIn("repeated upstream API error", str(caught.exception))
        self.assertIsNone(rabbit_hole.stagnation_from_error(str(caught.exception)))

    def test_repeated_reads_stop_the_call_and_report_what_was_repeated(self):
        import llm
        with self.assertRaises(llm.LLMRabbitHoleError) as caught:
            self.run_script("for i in 1 2 3 4 5 6; do echo '→ Read orchestrator/broken.py'; done; sleep 5")
        self.assertIn("repeated identical tool target", caught.exception.reason)
        self.assertEqual(caught.exception.attempted, ["read broken.py"])
        self.assertIn("kept repeating: read broken.py", caught.exception.failed_approach)

    def test_a_stopped_call_leaves_no_unreaped_process_or_open_pipes(self):
        import llm
        started = []
        real_popen = llm.subprocess.Popen

        def capture(*args, **kwargs):
            started.append(real_popen(*args, **kwargs))
            return started[-1]

        with patch.object(llm.subprocess, "Popen", side_effect=capture), self.assertRaises(llm.LLMRabbitHoleError):
            self.run_script("for i in 1 2 3 4 5 6; do echo '→ Read orchestrator/broken.py'; done; sleep 30")
        process = started[0]
        self.assertIsNotNone(process.returncode)      # waited for: not a zombie
        self.assertTrue(process.stdout.closed and process.stderr.closed)

    def test_productive_edits_let_the_call_finish(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git(root, "init", "-q")
            script = ("for i in 1 2 3 4 5 6 7 8; do echo '→ Read a.py'; sleep 0.15; echo '→ Edit a.py'; sleep 0.15; "
                      "echo \"v=$i\" > a.py; sleep 0.15; done; echo done")
            self.assertTrue(self.run_script(script, cwd=root).endswith("done"))   # nothing interrupted it

    def test_editing_back_and_forth_stops_the_call_through_the_real_workspace_fingerprint(self):
        import llm
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git(root, "init", "-q")
            (root / "a.py").write_text("v=0\n")
            step = "echo '→ Edit a.py'; sleep 0.4; echo 'v={v}' > a.py; sleep 0.4; "
            script = "".join(step.format(v=v) for v in (1, 0, 1, 0)) + "echo '→ Edit a.py'; sleep 5"
            with self.assertRaises(llm.LLMRabbitHoleError) as caught:
                self.run_script(script, cwd=root)
        self.assertIn("edit/revert cycle", caught.exception.reason)
        self.assertTrue(any(a.startswith("edited a.py") for a in caught.exception.attempted))


class StagnationRecordTests(unittest.TestCase):
    def test_findings_persist_deduplicated_bounded_and_reach_the_next_instructions(self):
        import common
        from orchestrator import rabbit_hole
        job = {"title": "Fix auth", "plan": {"summary": "Fix the auth check"}}
        self.assertEqual(common.stagnation_brief(job), "")
        for i in range(9):
            common.record_stagnation(job, kind="stagnation", reason=f"loop {i % 8}", attempted=["ran pytest x"] * 8, files=["a.py"])
        common.record_stagnation(job, kind="stagnation", reason="loop 8", attempted=["ran pytest x"] * 8, files=["a.py"])  # a repeat
        stored = job["correction_budget"]["stagnations"]
        self.assertEqual(len(stored), common.MAX_STAGNATIONS)
        self.assertEqual(len(set(map(str, stored))), len(stored))
        self.assertEqual(len(stored[-1]["attempted"]), 6)
        prompt = rabbit_hole.pivot_prompt(job, "It kept repeating steps.")
        for part in ("Changing approach — the previous attempt wasn't making progress.", "Do not repeat them", "loop 8",
                     "Still unresolved: Fix the auth check", "do not start over"):
            self.assertIn(part, prompt)

    def test_the_stop_message_says_what_is_unresolved_why_and_what_to_do_without_thresholds(self):
        from orchestrator import rabbit_hole
        text = rabbit_hole.exhaustion_message({"plan": {"summary": "Fix the auth check"}}, "the same file kept being read")
        for part in ("Not finished: Fix the auth check", "the same file kept being read", "Next:", "Nothing was marked complete"):
            self.assertIn(part, text)
        self.assertNotRegex(text, r"\d+x|threshold|>=")

    def test_the_failed_approach_in_the_handoff_is_bounded(self):
        import llm
        error = llm.LLMRabbitHoleError("m1", "x" * 400, 1.0, 1, 1, "step", attempted=["a", "b", "c", "d"])
        self.assertLessEqual(len(error.failed_approach), 300)
        short = llm.LLMRabbitHoleError("m1", "loop", 1.0, 1, 1, "step", attempted=["a", "b", "c", "d"])
        self.assertEqual(short.failed_approach, "rabbit hole: loop; kept repeating: b, c, d")

    def test_new_untracked_files_count_toward_the_job_changes(self):
        from orchestrator import rabbit_hole
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git(root, "init", "-q")
            (root / "a.py").write_text("x\n")
            _git(root, "add", "-A")
            _git(root, "commit", "-qm", "base")
            (root / "new.py").write_text("1\n2\n3\n")
            numstat, names = rabbit_hole.job_changes(root, {})
            self.assertIn("3\t0\tnew.py", numstat)
            self.assertIn("A\tnew.py", names)
            self.assertIsNone(rabbit_hole.job_changes(root / "missing", {}))


class RobustnessTests(unittest.TestCase):
    def test_reset_clears_everything_a_stopped_attempt_left_behind(self):
        import common
        state = ["A"]
        d = common.LoopTroubleDetector(start_time=1000.0, fingerprint=lambda: state[0])
        for i, line in enumerate(["→ Edit a.py"] * 3 + ["Running command: pytest", "exited 1 in 5ms:"] + ["→ Read b.py"] * 6):
            state[0] = f"S{i % 2}"
            d.record_line(line, now=1001.0)
        self.assertTrue(d.should_stop_rabbit_hole())
        d.reset(start_time=2000.0)
        for attr in ("rabbit_hole_reason", "resource_failure_reason", "_settled", "_pending_edit", "_pending_run"):
            self.assertIsNone(getattr(d, attr), attr)
        self.assertEqual((d.recent_ops, d._seen_states, d._edits_without_gain, d._files_read, d._reverts, d._failing_evidence),
                         ([], [], {}, set(), 0, False))
        self.assertIsNone(d.stagnation_evidence())

    def test_an_unreadable_workspace_is_treated_as_new_work_not_a_crash(self):
        import common

        def broken():
            raise OSError("git went away")
        d = common.LoopTroubleDetector(start_time=1000.0, fingerprint=broken)
        for _ in range(10):
            d.record_line("→ Edit a.py", now=1001.0)
        self.assertIsNone(d.should_stop_rabbit_hole())

    def test_scope_checks_say_nothing_when_they_cannot_judge(self):
        from orchestrator import rabbit_hole
        plan = {"likely_files": ["src/auth.py"], "tasks": [{}]}
        with tempfile.TemporaryDirectory() as tmp:       # not a repository
            self.assertFalse(rabbit_hole.check_workspace_scope_runaway(Path(tmp), {"plan": plan})["detected"])
        self.assertFalse(rabbit_hole.check_workspace_scope_runaway(Path("."), {"plan": {"summary": "no files named"}})["detected"])
        self.assertFalse(rabbit_hole.check_workspace_scope_runaway(Path("."), None)["detected"])
        self.assertFalse(rabbit_hole.assess_scope_runaway({"summary": "x"}, "1\t0\tz.py\n", "A\tz.py\n")["detected"])

    def test_untracked_files_that_are_binary_or_huge_count_as_empty(self):
        from orchestrator import rabbit_hole
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "blob.bin").write_bytes(b"\xff\xfe\x00\x80")
            (root / "huge.txt").write_text("x\n" * (rabbit_hole.MAX_UNTRACKED_COUNTED * 4000))
            self.assertEqual(rabbit_hole._line_count(root / "blob.bin"), 0)
            self.assertEqual(rabbit_hole._line_count(root / "huge.txt"), 0)
            self.assertEqual(rabbit_hole._line_count(root / "missing.txt"), 0)

    def test_stopping_still_works_when_the_failure_lesson_cannot_be_recorded(self):
        import worker_run
        job = {"title": "Fix", "plan": {"summary": "Fix"}, "correction_budget": {"strategy_pivot_used": True, "total_attempts": 1}}
        with patch.object(worker_run, "write_json"), patch.object(worker_run, "update_issue_status"), \
                patch("orchestrator.experience_loop.record_failure_lesson", side_effect=OSError("disk")), contextlib_redirect():
            self.assertFalse(worker_run.change_approach(Path("j.json"), job, 1, kind="stagnation", reason="loop", instructions="x"))
        self.assertEqual(job["status"], "human-needed")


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
