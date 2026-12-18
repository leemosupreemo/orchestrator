"""Stabilization, slice 1: approval integrity. Written before the fixes, against 7fc1c14.

- An approval must cover everything material the architect or person approved: constraints, non-goals, output scope,
  dependencies and test requirements too, not only tasks, requirements and acceptance criteria.
- A consequential change mid-execution must be approved again before the job carries on (a resume isn't exempt).
"""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from orchestrator import oversight

JOB = {"job_id": "j", "status": "planned", "verification_required": True,
       "plan": {"tasks": [{"title": "A", "description": "do a", "likely_files": ["a.py"], "acceptance_criteria": ["works"], "tests": ["test_a"]}],
                "test_cases": [{"title": "A works", "type": "unit", "expected": "ok", "tests": ["test_a"]}],
                "constraints": ["No network calls"]},
       "spec": {"functional_requirements": [{"id": "R-1", "text": "Join"}], "acceptance_criteria": ["Joins"],
                "non_goals": ["No voice chat"], "constraints": ["Free servers only"]},
       "output_scope": "", "depends_on": ["p1"]}


def changed(path, value):
    job = copy.deepcopy(JOB)
    target = job
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    return job


class FingerprintCoversTests(unittest.TestCase):
    def test_every_material_part_of_the_approved_artifact_moves_the_fingerprint(self):
        base = oversight.job_fingerprint(JOB)
        for path, value in [
            (("spec", "non_goals"), ["No voice chat", "No ranked play"]),
            (("spec", "constraints"), ["Paid servers allowed"]),
            (("plan", "constraints"), []),
            (("output_scope",), "tests-only"),
            (("depends_on",), ["p1", "p2"]),
            (("plan", "test_cases"), []),
        ]:
            self.assertNotEqual(oversight.job_fingerprint(changed(path, value)), base, path)

    def test_wording_outside_the_artifact_still_doesnt(self):
        self.assertEqual(oversight.job_fingerprint({**JOB, "title": "Renamed", "updated_at": "now"}), oversight.job_fingerprint(JOB))


class MidRunTests(unittest.TestCase):
    def test_a_stale_approval_blocks_a_resume_too(self):
        job = copy.deepcopy(JOB)
        oversight.approve(job, "architect")
        job.update(status="human-needed", completed_tasks=[0])                 # under way, paused
        job["plan"]["tasks"].append({"title": "B", "description": "rewrite the store"})   # a consequential revision
        self.assertIn("changed after it was approved", oversight.dispatch_block(job))
        self.assertIn("changed after it was approved", oversight.dispatch_block(job, resuming=True))

    def test_a_job_under_way_whose_plan_didnt_change_resumes(self):
        job = copy.deepcopy(JOB)
        oversight.approve(job, "architect")
        job.update(status="executing", completed_tasks=[0], completed_task_indices=[0])
        self.assertEqual(oversight.dispatch_block(job, resuming=True), "")

    def test_approve_records_a_fresh_approval_for_a_job_under_way(self):
        from orchestrator.scripts import job_actions
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "jobs" / "j.json"
            path.parent.mkdir()
            job = copy.deepcopy(JOB)
            oversight.approve(job, "architect")
            job.update(status="human-needed", completed_tasks=[0])
            job["plan"]["tasks"].append({"title": "B"})
            path.write_text(json.dumps(job))
            with mock.patch.object(job_actions, "run_script", return_value=0):
                self.assertEqual(job_actions.approve(path), 0)
            saved = json.loads(path.read_text())
        self.assertEqual(saved["plan_approval"]["by"], "person")
        self.assertEqual(oversight.dispatch_block(saved, job_actions.ROOT, resuming=True), "")

    def test_the_worker_and_dispatch_check_resumes(self):
        root = Path(__file__).resolve().parents[1] / "orchestrator" / "scripts"
        self.assertIn("oversight.dispatch_block(approval_job, ROOT, resuming=resume)", (root / "worker_run.py").read_text())
        self.assertIn("oversight.dispatch_block(job, ROOT, resuming=args.resume)", (root / "schedule_job.py").read_text())


if __name__ == "__main__":
    unittest.main()
