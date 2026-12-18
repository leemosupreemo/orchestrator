"""An acceptance check chained after the tests is run and reported as a step of its own, so a failed check never reads as failed tests."""
import contextlib
import io
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for folder in (ROOT, ROOT / "orchestrator" / "scripts"):
    if str(folder) not in sys.path:
        sys.path.insert(0, str(folder))

import common  # noqa: E402
import run_build_and_tests as runner  # noqa: E402
from orchestrator import job_problem, test_stages  # noqa: E402
from orchestrator.web.run_progress import RunProgress  # noqa: E402
from orchestrator.web.run_timeline import from_log  # noqa: E402

UNIT = "python3 -m unittest discover -s tests/unit -p 'test_*.py' -v"
LEVEL = "python3 tools/verify_level.py --level Harbor --json .local/verification/Harbor/acceptance.json"


def unit(*names, skipped=0):
    return "".join(f"{n} (test_level.LevelTests.{n}) ... ok\n" for n in names) + \
        f"\n-----\nRan {len(names)} tests in 0.1s\n\nOK{f' (skipped={skipped})' if skipped else ''}\n"


class SplitTests(unittest.TestCase):
    def test_checks_after_the_tests_are_told_apart(self):
        for command, tests, checks in (
                (f"{UNIT} && {LEVEL}", [UNIT], [LEVEL]),
                (f"pytest a && dotnet test b.csproj && {LEVEL} && bash tools/audit.sh", ["pytest a", "dotnet test b.csproj"], [LEVEL, "bash tools/audit.sh"]),
                ("npm ci && npm test && npm run lint", ["npm ci", "npm test"], ["npm run lint"]),
                ("cd app && export A=1 && pytest && ./verify.sh", ["cd app && export A=1 && pytest"], ["cd app && export A=1 && ./verify.sh"]),
                ("pytest -k 'a && b' && ./verify.sh 2>&1", ["pytest -k 'a && b'"], ["./verify.sh 2>&1"])):
            with self.subTest(command):
                self.assertEqual(test_stages.split(command), (tests, checks))

    def test_a_command_with_no_such_check_or_that_must_run_whole_is_left_alone(self):
        for command in ("", "pytest", f"{UNIT} && pytest b", LEVEL, f"{LEVEL} && {UNIT}", "bash tests/run.sh && bash tools/test.sh",
                        "pytest || ./verify.sh && ./b.sh", "pytest; ./verify.sh && ./b.sh", "(pytest && ./verify.sh)", "pytest & ./a.sh && ./b.sh",
                        'D="$(mktemp -d)" && pytest && ./verify.sh "$D"', "pytest && cd tools && ./verify.sh", "pytest && A=1 && ./verify.sh",
                        "pytest && 'unclosed ./verify.sh", "pytest && && ./verify.sh", "pushd a && pytest && ./verify.sh", "pytest\n./a.sh && ./b.sh"):
            with self.subTest(command):
                self.assertIsNone(test_stages.split(command))

    def test_a_test_two_commands_ran_counts_once_where_the_output_names_it(self):
        self.assertEqual(test_stages.passed_note([unit("test_a", "test_b"), unit("test_b", "test_c")]), "3 tests passed")
        quiet = "Ran 2 tests in 0.1s\n\nOK\n"
        self.assertEqual(test_stages.passed_note([quiet, quiet]), "4 tests passed")
        self.assertEqual(test_stages.passed_note(["all good"]), "")

    def test_the_reason_names_the_check_and_what_it_said_failed(self):
        self.assertEqual(test_stages.failure_reason(LEVEL, "Harbor: NOT READY\n  PASS  terrain: ok\n  FAIL  textures: 3 missing\n"), "verify_level.py: textures")
        self.assertEqual(test_stages.failure_reason("cd a && ./audit --all", "no"), "audit")


class RunTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.out = self.root / ".orchestrator" / "output"

    def run_it(self, answers, command=f"{UNIT} && {LEVEL}", **job):
        """The run's printed log, with each command answered by the first key it contains: (exit code, output)."""
        self.ran = []

        def shell(cmd, **_kw):
            self.ran.append(cmd)
            code, text = next((a for key, a in answers.items() if key in cmd), (0, "ok"))
            done = subprocess.CompletedProcess(cmd, code, text, "")
            done.timed_out = code == 124
            return done

        printed = io.StringIO()
        with mock.patch.object(runner, "ROOT", self.root), mock.patch.object(runner, "OUTPUT_DIR", self.out), \
                mock.patch.object(runner, "extract_commands", return_value=("echo build", command)), \
                mock.patch.object(runner, "run_shell", side_effect=shell), mock.patch.object(runner, "analyze_failure", return_value="## Top blocker\n- x"), \
                contextlib.redirect_stdout(printed):
            self.result = runner.run_main_build_and_tests({"job_id": "j", **job}, self.out / "s.md")
        return printed.getvalue()

    def steps(self, log):
        return [(s["title"], s["status"], s["reason"]) for s in from_log(log, 0).view(False)["steps"] if s["kind"] == "test"]

    def test_a_failed_check_leaves_the_tests_passed_and_says_so_everywhere(self):
        log = self.run_it({"unittest": (0, unit("test_a", "test_b")), "verify_level": (1, "  FAIL  textures: 3 missing\n")})
        self.assertEqual(self.result, (True, False))                       # the job is still not verified
        self.assertEqual(self.steps(log), [("Running tests", "done", "2 tests passed"), ("Acceptance checks", "failed", "verify_level.py: textures")])
        self.assertNotIn("TESTS FAILED", log)
        self.assertEqual(job_problem.describe({"status": "failed", "test_status": "tests-failed"}, self.out / "j")["summary"],
                         "An acceptance check failed (verify_level.py: textures). The tests before it passed.")
        saved = (self.out / "j" / "test.log").read_text()
        self.assertIn(f"Command: {LEVEL}", saved)
        self.assertIn("test_a", saved)                                     # the fix is given all of it
        progress = RunProgress()
        progress.feed(log.encode())
        self.assertEqual([(s["id"], s["status"]) for s in progress.stages.values()][-2:], [("test", "completed"), ("acceptance", "failed")])

    def test_both_passing_verifies_the_whole_command(self):
        log = self.run_it({"unittest": (0, unit("test_a"))})
        self.assertEqual(self.result, (True, True))
        self.assertEqual(self.steps(log), [("Running tests", "done", "1 test passed"), ("Acceptance checks", "done", "")])
        self.assertEqual(self.ran[-2:], [UNIT, LEVEL])

    def test_checks_are_not_run_when_the_tests_failed_found_nothing_or_verified_nothing(self):
        planned = {"plan": {"test_cases": [{"title": "Save", "type": "unit", "tests": ["test_a"]}]}}
        for answer, job in (((1, "Ran 1 test in 0.1s\n\nFAILED (failures=1)\n"), {}), ((0, "Ran 0 tests in 0.0s\n\nOK\n"), {}),
                            ((0, unit("test_a", "test_b", skipped=1)), planned)):
            with self.subTest(answer):
                log = self.run_it({"unittest": answer}, **job)
                self.assertEqual(self.result, (True, False))
                self.assertNotIn(LEVEL, self.ran)
                self.assertEqual([s[1] for s in self.steps(log)], ["failed"])
                self.assertEqual(test_stages.failed_check((self.out / "j" / "test.log").read_text()), "")

    def test_a_check_that_runs_out_of_time_is_the_check_not_the_tests(self):
        log = self.run_it({"unittest": (0, unit("test_a")), "verify_level": (124, "")})
        self.assertEqual(self.result, (True, False))
        self.assertEqual([s[1:] for s in self.steps(log)], [("done", "1 test passed"), ("failed", "ran out of time")])
        self.assertTrue(test_stages.failed_check((self.out / "j" / "test.log").read_text()))

    def test_a_commands_output_is_printed_once(self):
        printed = io.StringIO()
        with contextlib.redirect_stdout(printed):
            common.run_shell("echo only-once", cwd=self.root, check=False)
        self.assertEqual(printed.getvalue().count("only-once"), 1)


if __name__ == "__main__":
    unittest.main()
