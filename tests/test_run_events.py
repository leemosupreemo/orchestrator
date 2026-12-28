"""The structured events of a run: who controls the job and how its tasks were handed out and taken in (run_events.py), read back
by the run's timeline into the diagnostics export, kept apart from the model calls so a long run can't push them out."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from orchestrator import job_runs, run_events
from orchestrator.web.run_timeline import MAX_CONTROL_EVENTS, RunTimeline, from_log

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "orchestrator" / "scripts"))
import worker_run as worker  # noqa: E402

TID = "a" * 32


class MarkerTests(unittest.TestCase):
    def test_an_event_round_trips_through_its_line(self):
        text = run_events.line("result_deferred", job_id="j", task_number=2, reason="overlap", files=["a.txt", "b.txt"])
        event = run_events.parse(text)
        self.assertEqual((event["event"], event["job_id"], event["task_number"], event["files"]), ("result_deferred", "j", 2, ["a.txt", "b.txt"]))
        self.assertIsInstance(event["at"], float)
        self.assertNotIn("\n", text)

    def test_only_plain_values_travel_and_long_text_is_cut(self):
        event = run_events.parse(run_events.line("ownership_lost", reason="x" * 1000, nested={"a": 1}, missing=None, objects=[{"a": 1}]))
        self.assertEqual(len(event["reason"]), 300)
        self.assertEqual({"event", "at", "reason"}, set(event))

    def test_a_kind_nobody_defined_is_refused_when_written_and_ignored_when_read(self):
        with self.assertRaises(ValueError):
            run_events.line("made_up")
        self.assertIsNone(run_events.parse(run_events.MARKER + json.dumps({"event": "made_up"})))

    def test_other_and_damaged_lines_are_not_events(self):
        for text in ("Task 1 done", run_events.MARKER + "{not json", run_events.MARKER + "[1, 2]", ""):
            self.assertIsNone(run_events.parse(text))

    def test_a_field_may_be_called_kind(self):
        self.assertEqual(run_events.parse(run_events.line("integration_failed", kind="stale"))["kind"], "stale")


class TimelineTests(unittest.TestCase):
    def log(self, *events):
        return "\n".join(run_events.line(kind, **fields) for kind, fields in events) + "\n"

    def test_the_diagnostics_export_carries_the_events_in_order_with_their_times(self):
        timeline = RunTimeline(clock=lambda: 50.0)
        timeline.feed(self.log(("ownership_acquired", dict(job_id="j", run_id="r1", machine="Pro", owner_epoch=2)),
                               ("task_dispatched", dict(job_id="j", task_id=TID, task_number=1, computer="Air", mode="helper")),
                               ("result_accepted", dict(job_id="j", task_id=TID, task_number=1, files=["a.txt"]))).encode())
        events = timeline.diagnostics()["run_events"]
        self.assertEqual([e["action"] for e in events], ["ownership_acquired", "task_dispatched", "result_accepted"])
        self.assertEqual((events[1]["computer"], events[1]["mode"], events[2]["files"]), ("Air", "helper", ["a.txt"]))
        self.assertTrue(all(isinstance(e["timestamp"], float) for e in events))

    def test_a_task_attempt_line_is_an_event_too_and_still_sets_the_task_state(self):
        timeline = RunTimeline()
        timeline.feed((job_runs.task_attempt_marker("j", {"run_history_id": TID}, "passed", "Tests passed") + "\n").encode())
        event = timeline.diagnostics()["run_events"][0]
        self.assertEqual((event["action"], event["task_id"], event["outcome"], event["summary"]), ("task_attempt", TID, "passed", "Tests passed"))
        self.assertEqual(timeline.task_attempts["j"][TID]["status"], "passed")

    def test_a_saved_log_gives_the_same_events_without_times(self):
        timeline = from_log(self.log(("ownership_lost", dict(job_id="j", reason="Another run took over"))), exit_code=0)
        event = timeline.diagnostics()["run_events"][0]
        self.assertEqual((event["action"], event["timestamp"]), ("ownership_lost", None))

    def test_secrets_in_an_events_text_are_redacted(self):
        timeline = RunTimeline()
        timeline.feed(self.log(("ownership_lost", dict(job_id="j", reason="token ghp_" + "a" * 36 + " leaked"))).encode())
        self.assertNotIn("ghp_" + "a" * 36, json.dumps(timeline.diagnostics()))

    def test_model_calls_cannot_push_the_events_out(self):
        timeline = RunTimeline()
        timeline.feed(self.log(("ownership_acquired", dict(job_id="j", run_id="r"))).encode())
        for n in range(1500):
            timeline._record_event("model_call", model=f"m{n}", role="builder")
        export = timeline.diagnostics()
        self.assertEqual([e["action"] for e in export["run_events"]], ["ownership_acquired"])
        self.assertEqual(len(export["events"]), 500)
        self.assertGreater(MAX_CONTROL_EVENTS, 500)


class SettleTests(unittest.TestCase):
    """A stop settles every task run of a wave that started and had not ended."""

    def setUp(self):
        self.rt = Path(tempfile.mkdtemp())
        worker.OPEN_SUBRUNS.clear()
        self.addCleanup(worker.OPEN_SUBRUNS.clear)
        patcher = mock.patch.object(worker, "PROJECT_CONFIG", mock.Mock(runtime_dir=self.rt))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.job = {"job_id": "j"}
        self.tasks = [{"title": f"T{n}", "run_history_id": f"{n}" * 32} for n in "123"]

    def start(self, idx, queued=False):
        worker._record_parallel_subrun(self.job, f"{idx}-wave-t{idx + 1}", self.tasks[idx], idx, 10.0, running=True, queued=queued)

    def statuses(self):
        return {r["id"]: r["status"] for r in job_runs.for_job(self.rt, "j", [])}

    def test_started_and_queued_runs_end_as_stopped_and_finished_ones_are_left_alone(self):
        self.start(0)
        self.start(1)
        self.start(2, queued=True)
        worker._record_parallel_subrun(self.job, "0-wave-t1", self.tasks[0], 0, 10.0, running=False, exit_code=0, status="passed", detail="done")
        with mock.patch("builtins.print"):
            self.assertEqual(worker.settle_open_subruns(), 2)
        self.assertEqual(self.statuses(), {"0-wave-t1": "succeeded", "1-wave-t2": "stopped", "2-wave-t3": "stopped"})
        self.assertEqual(worker.OPEN_SUBRUNS, {})
        stopped = {r["id"]: r for r in job_runs.recorded(self.rt, "j")}["1-wave-t2"]
        self.assertEqual((stopped["task_attempts"]["j"]["2" * 32]["status"], stopped["run_type"]), ("paused", "task"))

    def test_each_settled_run_says_so_as_an_event_and_a_task_attempt(self):
        self.start(1)
        with mock.patch("builtins.print") as said:
            worker.settle_open_subruns("Stopped by you.")
        lines = [str(c.args[0]) for c in said.call_args_list]
        events = [run_events.parse(t) for t in lines if run_events.parse(t)]
        self.assertEqual([(e["event"], e["task_number"], e["reason"]) for e in events], [("task_stopped", 2, "Stopped by you.")])
        self.assertTrue(any(job_runs.parse_task_attempt(t) == ("j", "2" * 32, {"status": "paused", "detail": "Stopped by you."}) for t in lines))

    def test_one_record_that_cannot_be_written_does_not_stop_the_rest_being_settled(self):
        self.start(0)
        self.start(1)
        real = worker._record_parallel_subrun
        calls = []

        def flaky(job, run_id, *a, **kw):
            calls.append(run_id)
            if run_id == "0-wave-t1" and kw.get("stopped"):
                raise OSError("disk full")
            return real(job, run_id, *a, **kw)
        with mock.patch.object(worker, "_record_parallel_subrun", flaky), mock.patch("builtins.print"):
            self.assertEqual(worker.settle_open_subruns(), 1)
        self.assertEqual(self.statuses()["1-wave-t2"], "stopped")
        self.assertEqual(worker.OPEN_SUBRUNS, {})

    def test_the_stop_handler_is_installed_for_the_run_and_the_old_one_restored(self):
        import signal
        before = signal.getsignal(signal.SIGTERM)
        with worker.settle_on_stop():
            self.assertNotEqual(signal.getsignal(signal.SIGTERM), before)
        self.assertEqual(signal.getsignal(signal.SIGTERM), before)

    def test_the_stop_handler_settles_the_runs_and_then_ends_the_process_by_the_signal(self):
        import subprocess
        code = f"""
import sys, time
sys.path.insert(0, {str(Path(worker.__file__).parent)!r})
from pathlib import Path
from unittest import mock
import worker_run as w
w.PROJECT_CONFIG = mock.Mock(runtime_dir=Path({str(self.rt)!r}))
job = {{"job_id": "j"}}
w._record_parallel_subrun(job, "0-wave-t1", {{"title": "T", "run_history_id": "1" * 32}}, 0, time.time(), running=True)
with w.settle_on_stop():
    print("ready", flush=True)
    time.sleep(30)
"""
        proc = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                                env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])})
        self.assertEqual(proc.stdout.readline().strip(), "ready")
        proc.terminate()
        proc.wait(timeout=20)
        self.assertEqual(proc.returncode, -15)  # still ended by the signal, as before
        self.assertEqual(self.statuses(), {"0-wave-t1": "stopped"})


    def test_a_worker_whose_starting_run_dies_still_records_its_tasks_as_stopped(self):
        """Stop ends the run that started the worker first; the watcher that then ends the worker must not cut the settling short."""
        import subprocess
        code = f"""
import os, subprocess, sys, time
sys.path.insert(0, {str(Path(worker.__file__).parent)!r})
from pathlib import Path
from unittest import mock
import worker_run as w
from orchestrator import controller_lease
w.PROJECT_CONFIG = mock.Mock(runtime_dir=Path({str(self.rt)!r}))
for n in range(3):
    w._record_parallel_subrun({{"job_id": "j"}}, f"{{n}}-wave-t{{n + 1}}", {{"title": "T", "run_history_id": str(n) * 32}}, n, time.time(), running=True)
real = w.report_task_attempt
w.report_task_attempt = lambda *a: (time.sleep(0.3), real(*a))  # slow enough for the watcher to act in the middle
owner = subprocess.Popen(["sleep", "60"])
controller_lease.end_with_owner(owner.pid, poll=0.1)
with w.settle_on_stop():
    owner.kill()
    if sys.argv[1] == "stopped":
        os.kill(os.getpid(), 15)
    time.sleep(30)
"""
        for how in ("stopped", "only the owner died"):
            with self.subTest(how):
                proc = subprocess.run([sys.executable, "-c", code, how], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20,
                                      env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])})
                self.assertEqual(proc.returncode, -15)
                self.assertEqual(set(self.statuses().values()), {"stopped"})


class OneWriteTests(unittest.TestCase):
    def test_a_line_is_written_in_one_go_so_tasks_running_at_once_do_not_join_theirs(self):
        with mock.patch("sys.stdout") as out:
            run_events.emit("task_dispatched", task_number=1)
        written = [call.args[0] for call in out.write.call_args_list if call.args[0]]
        self.assertEqual(len(written), 1, written)
        self.assertTrue(written[0].endswith("}\n"))


if __name__ == "__main__":
    unittest.main()
