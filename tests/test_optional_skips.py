"""A required check may skip only the tests its configuration declares optional; every other skip fails it, by name."""
import tempfile
import unittest
from pathlib import Path

from orchestrator import test_commands as tc
from orchestrator import test_results

JUNIT = """<testsuite>
  <testcase classname="suite.Core" name="test_saves"/>
  <testcase classname="suite.LiveTests" name="test_needs_gpu"><skipped message="no gpu"/></testcase>
  <testcase classname="suite.LiveTests" name="test_needs_network"><skipped/></testcase>
</testsuite>"""
TRX = ('<TestRun xmlns="x"><Results>'
       '<UnitTestResult testName="Core.Saves" outcome="Passed"/>'
       '<UnitTestResult testName="LiveTests.NeedsGpu" outcome="NotExecuted"/></Results></TestRun>')


def run(report, **fields):
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        command = tc.ExtraTestCommand("critical", "true", results="report.xml", required=True, **fields)

        def write(*_):
            (root / "report.xml").write_text(report)
            return 0, "", False
        return tc.run_one(command, root, run=write, requirements=lambda *_: [])


class ReportsNameTheirSkippedTests(unittest.TestCase):
    def test_junit_and_trx_name_what_was_skipped(self):
        self.assertEqual(test_results.parse_junit(JUNIT)["skipped_tests"], ["suite.LiveTests.test_needs_gpu", "suite.LiveTests.test_needs_network"])
        self.assertEqual(test_results.parse_trx(TRX)["skipped_tests"], ["LiveTests.NeedsGpu"])

    def test_combined_reports_keep_every_skipped_name(self):
        total = test_results.combine([test_results.parse_junit(JUNIT), test_results.parse_trx(TRX)])
        self.assertEqual(len(total["skipped_tests"]), 3)


class RequiredChecksAndSkipsTests(unittest.TestCase):
    def test_an_undeclared_skip_fails_the_check_and_names_the_test(self):
        result = run(JUNIT)
        self.assertEqual(result["status"], "failed")
        self.assertIn("test_needs_gpu", result["reason"])
        self.assertIn("test_needs_network", result["reason"])

    def test_declared_optional_skips_pass_and_are_still_reported(self):
        result = run(JUNIT, optional_skips=("suite.LiveTests",))
        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["tests"]["skipped_count"], 2)
        self.assertEqual(result["skipped_tests"], ["suite.LiveTests.test_needs_gpu", "suite.LiveTests.test_needs_network"])

    def test_a_skip_the_declaration_does_not_cover_still_fails(self):
        result = run(JUNIT, optional_skips=("suite.LiveTests.test_needs_gpu",))
        self.assertEqual(result["status"], "failed")
        self.assertIn("test_needs_network", result["reason"])
        self.assertNotIn("test_needs_gpu", result["reason"])

    def test_a_check_that_only_skipped_has_verified_nothing(self):
        only_skipped = '<testsuite><testcase classname="suite.LiveTests" name="test_a"><skipped/></testcase></testsuite>'
        result = run(only_skipped, optional_skips=("suite.LiveTests",))
        self.assertEqual(result["status"], "failed")
        self.assertIn("only skipped", result["reason"])

    def test_failures_still_fail_even_when_skips_are_optional(self):
        failing = JUNIT.replace('<testcase classname="suite.Core" name="test_saves"/>',
                                '<testcase classname="suite.Core" name="test_saves"><failure/></testcase>')
        self.assertEqual(run(failing, optional_skips=("suite.LiveTests",))["status"], "failed")

    def test_a_declaration_cannot_excuse_skips_a_report_did_not_name(self):
        unnamed = ('<testsuite><testcase classname="s" name="a"/><testcase name=""><skipped/></testcase></testsuite>')
        self.assertEqual(run(unnamed, optional_skips=("s",))["status"], "failed")


class ConfiguringOptionalSkipsTests(unittest.TestCase):
    def parse(self, **entry):
        return tc.parse([{"name": "c", "command": "true", **entry}])

    def test_it_is_read_from_the_configuration(self):
        commands, errors = self.parse(results="r.xml", required=True, optional_skips=["suite.LiveTests", " Other.Test "])
        self.assertEqual((errors, commands[0].optional_skips), ([], ("suite.LiveTests", "Other.Test")))

    def test_it_needs_a_report_that_names_the_tests(self):
        self.assertTrue(self.parse(required=True, optional_skips=["suite.LiveTests"])[1])

    def test_it_must_be_a_list_of_test_names(self):
        for bad in ("suite.LiveTests", [1], [""]):
            with self.subTest(bad=bad):
                self.assertTrue(self.parse(results="r.xml", optional_skips=bad)[1])

    def test_editing_a_check_in_the_form_keeps_it(self):
        items, errors = tc.with_entry([{"name": "c", "command": "true", "results": "r.xml", "optional_skips": ["a.B"]}],
                                      {"name": "c", "command": "true --fast", "results": "r.xml"}, "c", Path("."))
        self.assertEqual((errors, items[0]["optional_skips"]), ([], ["a.B"]))

    def test_changing_it_changes_the_verification_setup(self):
        from types import SimpleNamespace

        def setup(skips):
            entry = {"name": "c", "command": "true", "results": "r.xml", "required": True, "optional_skips": skips}
            return SimpleNamespace(test_commands=[entry], verification_mode="off", test_command="t", build_command="b")
        self.assertNotEqual(tc.setup_fingerprint(setup([])), tc.setup_fingerprint(setup(["suite.LiveTests"])))


class EvidenceKeepsTheDeclarationTests(unittest.TestCase):
    def test_recorded_requirements_survive_a_round_trip_through_the_evidence_file(self):
        """Evidence is reused only when what it was checked against equals what is required now: a tuple that comes back
        from JSON as a list would make every check with optional skips look changed."""
        import json
        import sys
        from types import SimpleNamespace
        from unittest.mock import patch
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "orchestrator" / "scripts"))
        import run_build_and_tests as rbt
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            entry = {"name": "c", "command": "true", "results": "r.xml", "required": True, "optional_skips": ["suite.LiveTests"]}
            config = SimpleNamespace(root=root, test_commands=[entry], backend_test_command=None, verification_mode="off",
                                     build_command="b", test_command="t")
            with patch.object(rbt, "PROJECT_CONFIG", config):
                requirements = rbt.verification_requirements(root, {"plan": {}})
        self.assertEqual(requirements["checks"][0]["optional_skips"], ["suite.LiveTests"])
        self.assertEqual(json.loads(json.dumps(requirements)), requirements)


if __name__ == "__main__":
    unittest.main()
