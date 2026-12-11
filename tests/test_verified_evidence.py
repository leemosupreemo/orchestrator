"""Evidence that the build and the project's own full tests passed on an exact version of the code."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "orchestrator/scripts"))
import run_build_and_tests as rbt  # noqa: E402


def git(root, *args):
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "repo"
        self.root.mkdir()
        git(self.root, "init", "-q")
        git(self.root, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "start")
        self.patch = patch.multiple(rbt, OUTPUT_DIR=Path(self.tmp.name) / "output", ROOT=self.root)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def test_evidence_counts_only_for_exactly_the_same_code(self):
        (self.root / "app.py").write_text("one")
        rbt.record_verified("job-1", self.root)
        self.assertTrue(rbt.already_verified("job-1", self.root))
        self.assertFalse(rbt.already_verified("job-2", self.root))      # another job's evidence is its own
        (self.root / "app.py").write_text("two!")                        # an uncommitted change
        self.assertFalse(rbt.already_verified("job-1", self.root))
        rbt.record_verified("job-1", self.root)
        git(self.root, "add", "app.py")
        git(self.root, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-q", "-m", "task")
        self.assertFalse(rbt.already_verified("job-1", self.root))      # committed: a new HEAD, so check again

    def test_no_evidence_or_no_git_means_not_verified(self):
        self.assertFalse(rbt.already_verified("job-1", self.root))
        with tempfile.TemporaryDirectory() as plain:
            self.assertIsNone(rbt.verified_code(Path(plain)))
            self.assertFalse(rbt.already_verified("job-1", Path(plain)))

    def run_checks(self, job, result, execution, test_command="all tests"):
        def fake(job, summary_file, **_):
            if execution is not None:
                job["_test_execution"] = execution
            return result
        with patch.object(rbt, "_build_and_tests", side_effect=fake), \
             patch.object(rbt, "extract_commands", return_value=("build", test_command)):
            return rbt.run_build_and_tests(job, Path("summary.md"))

    def test_only_a_passing_build_and_full_project_tests_are_recorded_for_the_job(self):
        self.run_checks({"job_id": "job-1_task_2", "task_of": "job-1"}, (True, True), {"full_suite": False})
        self.assertFalse(rbt.already_verified("job-1", self.root))      # the AI's narrower tests don't count
        self.run_checks({"job_id": "job-1_task_2", "task_of": "job-1"}, (True, False), {"full_suite": True})
        self.assertFalse(rbt.already_verified("job-1", self.root))      # failing doesn't count
        self.run_checks({"job_id": "job-1_task_2", "task_of": "job-1"}, (True, True), None)
        self.assertFalse(rbt.already_verified("job-1", self.root))      # tests skipped while the project has some
        self.run_checks({"job_id": "job-1_task_2", "task_of": "job-1"}, (True, True), {"full_suite": True})
        self.assertTrue(rbt.already_verified("job-1", self.root))       # a task's full run counts for its job

    def test_a_project_without_tests_counts_its_build(self):
        self.run_checks({"job_id": "job-1"}, (True, True), None, test_command="")
        self.assertTrue(rbt.already_verified("job-1", self.root))

    def test_failed_recheck_invalidates_previous_evidence(self):
        self.run_checks({"job_id": "job-1"}, (True, True), {"full_suite": True})
        self.assertTrue(rbt.already_verified("job-1", self.root))
        self.run_checks({"job_id": "job-1"}, (True, False), {"full_suite": True})
        self.assertFalse(rbt.already_verified("job-1", self.root))

    def test_older_attempt_cannot_replace_a_newer_attempt(self):
        from orchestrator import private_files
        path = rbt.OUTPUT_DIR / "job-1" / rbt.VERIFIED_FILE
        private_files.write_json(path, {"generation": "newer", "state": "running"})
        rbt.record_verified("job-1", self.root, generation="older")
        self.assertFalse(rbt.already_verified("job-1", self.root))
        self.assertEqual(json.loads(path.read_text())["generation"], "newer")

    def test_integrated_verification_reuses_only_matching_requirements(self):
        from orchestrator.scripts import final_check
        job = {"plan": {"acceptance_criteria": ["Save state"]}}
        rbt.record_verified("job-1", self.root, job)
        commit = rbt.verified_code(self.root)["head"]
        with patch.object(final_check, "OUTPUT_DIR", rbt.OUTPUT_DIR), patch.object(final_check, "ROOT", self.root):
            self.assertEqual(final_check.reusable_evidence(["job-1"], commit, job), "job-1")
            changed = {"plan": {"acceptance_criteria": ["Save and restore state"]}}
            self.assertIsNone(final_check.reusable_evidence(["job-1"], commit, changed))

    def test_reuse_requires_the_same_outcomes_and_required_check_definitions(self):
        config = SimpleNamespace(root=self.root, test_commands=[{"name": "safety", "command": "true", "required": True}],
                                 backend_test_command=None, verification_mode="off", build_command="build", test_command="test")
        job = {"plan": {"acceptance_criteria": ["Save state"], "test_cases": [
            {"id": "TC-1-01", "covers": ["Save state"], "tests": ["test_save"], "method": "automated"}]},
               "_extra_test_results": [{"name": "safety", "status": "passed"}]}
        with patch.object(rbt, "PROJECT_CONFIG", config):
            rbt.record_verified("job-1", self.root, job)
            self.assertTrue(rbt.already_verified("job-1", self.root, job))
            changed = {**job, "plan": {**job["plan"], "acceptance_criteria": ["Save and restore state"]}}
            self.assertFalse(rbt.already_verified("job-1", self.root, changed))
            changed_case = {**job, "plan": {**job["plan"], "test_cases": [{**job["plan"]["test_cases"][0], "expected": "Restores after restart"}]}}
            self.assertFalse(rbt.already_verified("job-1", self.root, changed_case))
            config.test_commands[0]["command"] = "false"
            self.assertFalse(rbt.already_verified("job-1", self.root, job))

    def test_missing_required_result_cannot_record_or_reuse_evidence(self):
        config = SimpleNamespace(root=self.root, test_commands=[{"name": "safety", "command": "true", "required": True}],
                                 backend_test_command=None, verification_mode="off")
        with patch.object(rbt, "PROJECT_CONFIG", config):
            rbt.record_verified("job-1", self.root, {"_extra_test_results": [{"name": "other", "status": "passed"}]})
            self.assertFalse(rbt.already_verified("job-1", self.root))

    def test_old_evidence_without_check_definitions_is_not_reused(self):
        code = rbt.verified_code(self.root)
        path = rbt.OUTPUT_DIR / "job-1" / rbt.VERIFIED_FILE
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(code))
        self.assertFalse(rbt.already_verified("job-1", self.root))


if __name__ == "__main__":
    unittest.main()
