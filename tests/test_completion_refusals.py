"""Completion is refused, through the real runner and gate, in each way a job could appear verified without being so.

Each scenario names where the rule is also tested on its own:
  builder says no tests are needed        tests/test_verification_setup.py (required checks still run)
  mandatory check disappears              tests/test_verification_setup.py (RequiredChecksCannotDisappearTests)
  legacy active job lacks evidence        tests/test_verification_setup.py (legacy evidence)
  new attempt invalidates old evidence    tests/test_verification_setup.py and tests/e2e/test_verification_workflow.py
  individual tasks pass, integrated fails tests/test_worker_run.py and tests/test_job_parts.py (final verification)
The rest are here."""
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from orchestrator import test_commands

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "orchestrator" / "scripts"))
import run_build_and_tests as runner

PASSING = '<testsuite><testcase classname="suite.CoreTests" name="test_saves"/></testsuite>'
SKIPPED_ASSIGNED = ('<testsuite><testcase classname="suite.CoreTests" name="test_saves"/>'
                    '<testcase classname="suite.RecoveryTests" name="test_reconnects"><skipped/></testcase></testsuite>')


def job_with(cases):
    return {"job_id": "job", "plan": {"test_cases": cases}}


def case(tests, checks=("critical",)):
    return {"id": "TC-1-01", "title": "Saves", "expected": "ok", "method": "automated", "checks": list(checks), "tests": tests, "covers": []}


class RefusalsThroughTheRunner(unittest.TestCase):
    def run_check(self, job, *, report=None, optional=(), precreate=None):
        """Run a required check whose command copies `report` into place (or does nothing) and return (verdict, job, log)."""
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            if report is not None:
                (root / "fixture.xml").write_text(report)
            if precreate:
                (root / "report.xml").write_text(precreate)
            config = SimpleNamespace(build_command="true", test_command="true", verification_mode="off", runtime_dir=root, test_commands=[
                {"name": "critical", "command": "cp fixture.xml report.xml" if report is not None else "true", "results": "report.xml",
                 "required": True, **({"optional_skips": list(optional)} if optional else {})}])
            with patch.multiple(runner, ROOT=root, OUTPUT_DIR=root, PROJECT_CONFIG=config), patch("builtins.print"):
                ok = runner.run_extra_test_commands(job)
            log = root / "job" / "test.log"
            return ok, job, log.read_text() if log.exists() else ""

    def test_a_marker_for_a_test_that_did_not_execute_does_not_verify_the_case(self):
        ok, _, log = self.run_check(job_with([case(["suite.CoreTests.test_saves", "suite.CoreTests.test_never_ran"])]), report=PASSING)
        self.assertFalse(ok)
        self.assertIn("test_never_ran", log)
        self.assertIn("was not reported as passed", log)

    def test_the_assigned_tests_that_did_run_and_pass_verify_it(self):
        ok, job, _ = self.run_check(job_with([case(["suite.CoreTests.test_saves"])]), report=PASSING)
        self.assertTrue(ok)
        self.assertEqual(job["_verified_case_ids"], ["TC-1-01"])

    def test_a_command_beside_the_test_that_passed_is_not_a_missing_test(self):
        ok, job, _ = self.run_check(job_with([case(["suite.CoreTests.test_saves", "npm run test:e2e"])]), report=PASSING)
        self.assertTrue(ok)
        self.assertEqual(job["_verified_case_ids"], ["TC-1-01"])

    def test_a_case_that_names_only_commands_is_not_verified_and_waits_for_a_person(self):
        ok, job, log = self.run_check(job_with([case(["npm run test:e2e"])]), report=PASSING)
        self.assertFalse(ok)
        self.assertIn("names only commands", log)
        self.assertEqual([(b["name"], b["kind"]) for b in job["_verification_blocked"]], [("TC-1-01", "setup")])
        # a test that is really missing can be written, so that one still goes to a fix
        ok, job, log = self.run_check(job_with([case(["npm run test:e2e"]), case(["suite.CoreTests.test_never_ran"])]), report=PASSING)
        self.assertFalse(ok)
        self.assertEqual(job["_verification_blocked"], [])
        self.assertTrue(log.startswith("Every check passed, but the plan names tests"))

    def test_a_test_declared_optional_cannot_cover_a_mandatory_outcome(self):
        """Declaring the skip optional lets the check pass, but the planned case that names that test is not verified."""
        ok, _, log = self.run_check(job_with([case(["suite.CoreTests.test_saves", "suite.RecoveryTests.test_reconnects"])]),
                                    report=SKIPPED_ASSIGNED, optional=("suite.RecoveryTests",))
        self.assertFalse(ok)
        self.assertIn("test_reconnects", log)
        self.assertIn("was not reported as passed", log)

    def test_the_same_skip_declared_optional_is_fine_when_no_case_depends_on_it(self):
        ok, _, _ = self.run_check(job_with([case(["suite.CoreTests.test_saves"])]), report=SKIPPED_ASSIGNED, optional=("suite.RecoveryTests",))
        self.assertTrue(ok)

    def test_a_command_that_succeeds_over_a_stale_report_is_refused(self):
        """Exit 0 and a passing report that existed before the run and was not rewritten by it."""
        ok, _, log = self.run_check(job_with([]), report=None, precreate=PASSING)
        self.assertFalse(ok)
        self.assertIn("not found or could not be read", log)

    def test_a_command_that_succeeds_while_running_no_tests_is_refused(self):
        ok, _, _ = self.run_check(job_with([]), report="<testsuite></testsuite>")
        self.assertFalse(ok)


class RefusalsThroughTheMainSuite(unittest.TestCase):
    def test_a_run_that_skipped_every_test_or_skipped_any_a_planned_case_needs_is_refused(self):
        counts = lambda p, f, s: {"passed_count": p, "failed_count": f, "skipped_count": s, "total_run": p + f + s}
        self.assertIsNotNone(test_commands.main_suite_problem(counts(0, 0, 5), automated_cases=False))
        self.assertIsNotNone(test_commands.main_suite_problem(counts(9, 0, 1), automated_cases=True))
        self.assertIsNone(test_commands.main_suite_problem(counts(9, 0, 1), automated_cases=False))


if __name__ == "__main__":
    unittest.main()
