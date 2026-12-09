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

        # 8-step ping-pong -> stop.
        ping = common.LoopTroubleDetector(start_time=1000.0)
        for i in range(8):
            target = "orchestrator/foo.py" if i % 2 == 0 else "orchestrator/bar.py"
            ping.record_line(f"→ Edit {target}", now=1001.0)
        self.assertIn("ping-pong", ping.should_stop_rabbit_hole() or "")

        # 5 repeated upstream API errors -> stop.
        err = common.LoopTroubleDetector(start_time=1000.0)
        for _ in range(5):
            err.record_line("502 Upstream error from Nvidia: Service temporarily overloaded", now=1001.0)
        self.assertIn("repeated upstream API error", err.should_stop_rabbit_hole() or "")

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


if __name__ == "__main__":
    unittest.main()
