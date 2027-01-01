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

    def test_tests_that_passed_on_this_code_are_not_run_again_until_something_changes(self):
        command = "python3 -m unittest discover -s tests"
        ran = []

        def shell(cmd, **_):
            ran.append(cmd)
            ok = cmd == command
            return SimpleNamespace(returncode=0 if ok else 1, stderr="Ran 3 tests in 0.1s\n\nOK\n" if ok else "", timed_out=False,
                                   stdout="" if ok else "No valid Unity Editor license found. Please activate your license.")
        job = {"job_id": "job-1_task_1", "task_of": "job-1", "plan": {}, "test_command_override": command}
        with patch.object(rbt, "ROOT", self.root), patch.object(rbt, "run_shell", side_effect=shell), \
                patch.object(rbt, "extract_commands", return_value=("unity-build", "dotnet test")), \
                patch.object(rbt, "analyze_failure", side_effect=AssertionError("a license isn't for an AI to analyze")):
            summary = rbt.OUTPUT_DIR / "job-1_task_1/summary.md"
            self.assertEqual(rbt.run_main_build_and_tests(job, summary), (True, True))
            self.assertIn(command, rbt.passed_note({"job_id": "job-1", "plan": {}}))
            self.assertEqual(rbt.run_main_build_and_tests(job, summary), (True, True))
            self.assertEqual(ran.count(command), 1)
            self.assertIn("Ran 3 tests", (rbt.OUTPUT_DIR / "job-1_task_1/test.log").read_text())
            self.assertEqual(rbt.passed_note({"job_id": "job-2", "plan": {}}), "")
            self.assertEqual(rbt.passed_note({"job_id": "job-1", "plan": {"acceptance_criteria": ["More"]}}), "")
            (self.root / "new.py").write_text("x = 1\n")
            self.assertEqual(rbt.passed_note({"job_id": "job-1", "plan": {}}), "")
            rbt.run_main_build_and_tests(job, summary)
            self.assertEqual(ran.count(command), 2)

    def test_build_and_flag_normalized_full_suite_are_reused_on_unchanged_code(self):
        ran = []

        def shell(cmd, **_):
            ran.append(cmd)
            return SimpleNamespace(returncode=0, stdout="Executed 4 tests, with 0 failures\n", stderr="", timed_out=False)

        task_job = {"job_id": "job-1_task_2", "task_of": "job-1", "plan": {}, "test_command_override": "swift test --disable-sandbox"}
        final_job = {"job_id": "job-1", "plan": {}}
        with patch.object(rbt, "ROOT", self.root), patch.object(rbt, "run_shell", side_effect=shell), \
                patch.object(rbt, "extract_commands", return_value=("swift build", "swift test")):
            self.assertEqual(rbt.run_main_build_and_tests(task_job, rbt.OUTPUT_DIR / "job-1_task_2/summary.md"), (True, True))
            self.assertTrue(task_job["_test_execution"]["full_suite"])
            # Final verification runs "swift build" + "swift test" on the exact same tree: both hit cache.
            self.assertEqual(rbt.run_main_build_and_tests(final_job, rbt.OUTPUT_DIR / "job-1/summary.md"), (True, True))
            self.assertEqual(ran, ["swift build", "swift test --disable-sandbox"])
            # Modifying a file invalidates both caches and runs build + tests again.
            (self.root / "app.py").write_text("changed")
            self.assertEqual(rbt.run_main_build_and_tests(final_job, rbt.OUTPUT_DIR / "job-1/summary.md"), (True, True))
            self.assertEqual(ran, ["swift build", "swift test --disable-sandbox", "swift build", "swift test"])

    def test_old_evidence_without_check_definitions_is_not_reused(self):
        code = rbt.verified_code(self.root)
        path = rbt.OUTPUT_DIR / "job-1" / rbt.VERIFIED_FILE
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(code))
        self.assertFalse(rbt.already_verified("job-1", self.root))

    def test_vitest_main_tests_write_junit_and_merge_into_verified_passed_tests(self):
        (self.root / "package.json").write_text(json.dumps({"scripts": {"build": "vite build", "test": "vitest run"}}))
        report = rbt.OUTPUT_DIR / "job-1" / "main_tests_junit.xml"
        cmd = rbt._vitest_junit_command("npm test", self.root, report)
        self.assertEqual(cmd, f"npm test -- --reporter=default --reporter=junit --outputFile={report}")
        self.assertIsNone(rbt._vitest_junit_command("npm test && npm run lint", self.root, report))
        self.assertEqual(
            rbt._vitest_junit_command("npx vitest run", self.root, report),
            f"npx vitest run --reporter=default --reporter=junit --outputFile={report}",
        )

        junit_xml = (
            '<?xml version="1.0" encoding="UTF-8" ?>'
            '<testsuites><testsuite name="tests/game.test.ts" tests="2">'
            '<testcase classname="tests/game.test.ts" name="moves ship" time="0.001"/>'
            '<testcase classname="tests/game.test.ts" name="destroys enemy" time="0.001"/>'
            "</testsuite></testsuites>"
        )
        ran = []

        def shell(c, **_):
            ran.append(c)
            if "--reporter=junit" in c:
                report.parent.mkdir(parents=True, exist_ok=True)
                report.write_text(junit_xml, encoding="utf-8")
                return SimpleNamespace(returncode=0, stdout="Tests  2 passed (2)\n", stderr="", timed_out=False)
            return SimpleNamespace(returncode=0, stdout="built\n", stderr="", timed_out=False)

        config = SimpleNamespace(
            root=self.root, test_commands=[{"name": "app-playwright", "command": "playwright test", "required": True, "results": "pw.xml"}],
            backend_test_command=None, verification_mode="off", build_command=None, test_command=None,
        )
        job = {
            "job_id": "job-1",
            "plan": {},
            "_extra_test_results": [{"name": "app-playwright", "status": "passed", "passed_tests": ["smoke.spec.ts.boots"]}],
        }
        with patch.object(rbt, "ROOT", self.root), patch.object(rbt, "PROJECT_CONFIG", config), \
                patch.object(rbt, "run_shell", side_effect=shell), \
                patch.object(rbt, "extract_commands", return_value=("npm run build", "npm test")):
            # Pre-fix verified.json without main_tests_recorded must not short-circuit verification.
            rbt.record_verified("job-1", self.root, {**job, "_test_execution": {"full_suite": True}})
            self.assertFalse(rbt.already_verified("job-1", self.root, job))

            # Running main tests collects Vitest JUnit names and merges them with app-playwright in verified.json.
            self.assertEqual(rbt.run_main_build_and_tests(job, rbt.OUTPUT_DIR / "job-1/summary.md"), (True, True))
            self.assertEqual(job["_test_execution"]["passed_tests"], ["tests/game.test.ts.moves ship", "tests/game.test.ts.destroys enemy"])
            rbt.record_verified("job-1", self.root, job)
            self.assertTrue(rbt.already_verified("job-1", self.root, job))
            evidence = json.loads((rbt.OUTPUT_DIR / "job-1" / rbt.VERIFIED_FILE).read_text(encoding="utf-8"))
            self.assertEqual(
                evidence["passed_tests"],
                ["smoke.spec.ts.boots", "tests/game.test.ts.destroys enemy", "tests/game.test.ts.moves ship"],
            )
            self.assertTrue(evidence["main_tests_recorded"])

    def test_rebind_verified_commit_updates_head_and_tested_tree_after_commit(self):
        prior_head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.root, check=True, capture_output=True, text=True).stdout.strip()
        (self.root / "file.txt").write_text("v2\n")
        config = SimpleNamespace(
            root=self.root, test_commands=[], backend_test_command=None,
            verification_mode="off", build_command=None, test_command=None,
        )
        job = {"job_id": "job-1", "plan": {}, "_test_execution": {"full_suite": True, "passed_tests": ["tests/a.test.ts.works"]}}
        with patch.object(rbt, "ROOT", self.root), patch.object(rbt, "PROJECT_CONFIG", config):
            rbt.record_verified("job-1", self.root, job)
            subprocess.run(["git", "add", "file.txt"], cwd=self.root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "v2"], cwd=self.root, check=True, capture_output=True)
            new_head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.root, check=True, capture_output=True, text=True).stdout.strip()
            new_tree = subprocess.run(["git", "rev-parse", "HEAD^{tree}"], cwd=self.root, check=True, capture_output=True, text=True).stdout.strip()

            self.assertFalse(rbt.rebind_verified_commit("job-1", self.root, expected_prior_head="0" * 40))
            self.assertTrue(rbt.rebind_verified_commit("job-1", self.root, expected_prior_head=prior_head))
            evidence = json.loads((rbt.OUTPUT_DIR / "job-1" / rbt.VERIFIED_FILE).read_text(encoding="utf-8"))
            self.assertEqual(evidence["head"], new_head)
            self.assertEqual(evidence["tested_tree"], new_tree)
            self.assertEqual(evidence["passed_tests"], ["tests/a.test.ts.works"])


if __name__ == "__main__":
    unittest.main()
