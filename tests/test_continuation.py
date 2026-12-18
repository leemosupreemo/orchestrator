"""Persistent execution, slice 2: a builder that ends without writing its task is told why it isn't done and carries on, at
most MAX_CONTINUATIONS times, before the person is asked, with the reason it gave (`stopped_because`)
(docs/superpowers/specs/2026-12-01-persistent-execution-design.md). Runs the real worker with the shared harness's fakes."""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "orchestrator" / "scripts"))

from tests import test_worker_run as harness  # noqa: E402

worker = harness.worker
NOTHING = {"modified": [], "untracked": []}
EDITED = {"modified": ["app.py"], "untracked": []}
STOPPED = (True, True, Path("summary"), {"summary": "Looked at the code", "stopped_because": "I wasn't sure the plan wanted a new screen"})
BUILT = (True, True, Path("summary"), {"action": "patch", "summary": "Added the screen"})


class ReasonTests(unittest.TestCase):
    def test_the_reason_it_gave_else_what_it_said(self):
        self.assertEqual(worker.continuation_reason({"stopped_because": "  Needs the API key  "}), "Needs the API key")
        self.assertEqual(worker.continuation_reason({"summary": "Read files"}), "it gave no reason; it said: Read files")
        self.assertEqual(worker.continuation_reason(None), "it gave no reason")


class SingleRunTests(unittest.TestCase):
    """A job without a task list (a quick change or a bug fix)."""
    def setUp(self):
        harness.WorkerRunTests.setUp(self)
        patcher = patch.object(worker, "require_build_space", return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)

    pipeline = harness.WorkerRunTests.pipeline

    def test_a_builder_that_stopped_early_carries_on_and_is_told_why(self):
        seen = []
        results = iter([STOPPED, BUILT])
        with self.pipeline({"type": "quick-fix"}, states=[NOTHING, NOTHING, EDITED] + [EDITED] * 6) as (path, calls):
            def builder(job_path, resume=False):
                seen.append(worker.read_json(job_path).get("continuation"))
                return next(results)
            calls["run_builder"].side_effect = builder
            worker.execute_job(path)
            job = worker.read_json(path)
        self.assertEqual(seen, [None, {"reason": "I wasn't sure the plan wanted a new screen", "attempt": 1}])
        self.assertEqual((job["status"], job["continuations"]), ("review-needed", 1))
        self.assertNotIn("continuation", job)                              # only for the run that asked it to carry on

    def test_it_carries_on_at_most_twice_then_the_person_is_told_its_reason(self):
        with self.pipeline({"type": "quick-fix", "builder_stopped_because": "Needs the API key"}, states=[NOTHING] * 10,
                           results=[STOPPED] * 3) as (path, calls), patch.object(worker, "architect_for", return_value=lambda _: {}):
            worker.execute_job(path)
            job = worker.read_json(path)
        self.assertEqual(calls["run_builder"].call_count, 1 + worker.MAX_CONTINUATIONS)
        self.assertEqual((job["status"], job["continuations"]), ("human-needed", 2))
        self.assertIn("It was asked to carry on 2 times; its reason for stopping: Needs the API key.", job["last_error"])

    def test_blocked_edits_and_fix_attempts_arent_retried(self):
        blocked = (True, False, Path("summary"), {"summary": "All writes were blocked by the permission mode"})
        with self.pipeline({"type": "quick-fix"}, states=[NOTHING] * 4, results=[blocked]) as (path, calls):
            worker.execute_job(path)
        self.assertEqual(calls["run_builder"].call_count, 1)


class TaskLoopTests(unittest.TestCase):
    def setUp(self):
        harness.WorkerRunTests.setUp(self)

    pipeline = harness.WorkerRunTests.pipeline
    feature_job = harness.WorkerRunTests.feature_job

    def test_a_task_that_wasnt_written_carries_on_then_counts(self):
        seen = []
        results = iter([STOPPED, BUILT])
        states = [NOTHING, NOTHING, EDITED] + [EDITED] * 8
        with self.pipeline(self.feature_job(), states=states) as (path, calls), patch.object(worker, "checkpoint_task"):
            def builder(task_path, resume=False):
                seen.append(worker.read_json(task_path).get("continuation"))
                return next(results)
            calls["run_builder"].side_effect = builder
            worker.execute_job(path)
            job = worker.read_json(path)
        self.assertEqual(seen[1]["attempt"], 1)
        self.assertIn("wasn't sure the plan wanted a new screen", seen[1]["reason"])
        self.assertEqual((job["completed_task_indices"], job["continuations"]), ([0], 1))

    def test_a_task_that_never_gets_written_goes_to_the_person_with_the_reason(self):
        with self.pipeline(self.feature_job(), states=[NOTHING] * 12, results=[STOPPED] * 3) as (path, calls):
            worker.execute_job(path)
            job = worker.read_json(path)
        self.assertEqual(calls["run_builder"].call_count, 1 + worker.MAX_CONTINUATIONS)
        self.assertEqual(job["status"], "human-needed")
        self.assertIn("It was asked to carry on 2 times. Its reason: I wasn't sure the plan wanted a new screen", job["last_error"])


class PromptTests(unittest.TestCase):
    def test_the_builder_is_asked_for_its_reason_and_told_to_finish(self):
        for name in ("builder_feature_task.md", "builder_bug.md", "builder_infra.md"):
            self.assertIn('"stopped_because"', (ROOT / "orchestrator" / "prompts" / name).read_text(), name)
        src = (ROOT / "orchestrator" / "scripts" / "run_builder.py").read_text()
        self.assertIn("### CONTINUE THIS TASK (attempt", src)
        self.assertIn("{debug_context}{continuation_context}", src)
        self.assertIn('job["builder_stopped_because"]', src)

    def test_the_counts_travel(self):
        from orchestrator import job_sync
        for field in ("continuations", "builder_stopped_because"):
            self.assertIn(field, job_sync.EXTRA_JOB_FIELDS)


if __name__ == "__main__":
    unittest.main()
