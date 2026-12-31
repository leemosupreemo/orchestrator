"""A test that was already failing when a job started isn't that job's to fix; anything less certain still fails the job."""
from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT_DIR))
sys.path.insert(0, str(ROOT_DIR / "orchestrator" / "scripts"))

from orchestrator import already_failing  # noqa: E402

runner = importlib.import_module("run_build_and_tests")

UNITTEST = f"{sys.executable} -m unittest discover -s tests"
OLD = "import unittest, app\nclass OldTests(unittest.TestCase):\n    def test_total(self):\n        self.assertEqual(app.total(), 3)\n"
NEW = "import unittest, app\nclass NewTests(unittest.TestCase):\n    def test_name(self):\n        self.assertEqual(app.name(), 'Snake')\n"
APP = "def total():\n    return 2\ndef name():\n    return 'Snake'\n"


class Project(unittest.TestCase):
    """A real git project whose `test_total` fails at the commit the job starts from."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "project"
        self.output = Path(tmp.name).resolve() / "output"
        (self.root / "tests").mkdir(parents=True)
        self.write("app.py", APP)
        self.write("tests/test_old.py", OLD)
        self.write("tests/test_new.py", NEW)
        self.write(".gitignore", "__pycache__/\nnode_modules/\n.venv/\n")
        self.git("init", "-q", "-b", "main")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "Start")
        self.start = self.git("rev-parse", "HEAD")
        state = patch.dict(os.environ, {"ORCHESTRATOR_USER_STATE_DIR": str(Path(tmp.name) / "state"), "PYTHONPATH": "",
                                        "PYTHONDONTWRITEBYTECODE": "1"})
        state.start()
        self.addCleanup(state.stop)
        self.ran: list[Path] = []

    def git(self, *args: str) -> str:
        return subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@example.com", *args], cwd=self.root,
                              check=True, capture_output=True, text=True).stdout.strip()

    def write(self, name: str, text: str) -> None:
        (self.root / name).parent.mkdir(parents=True, exist_ok=True)
        (self.root / name).write_text(text)

    def job(self, **more) -> dict:
        return {"job_id": "j", "title": "Add a pause button", "type": "feature-plan", "quality_base": self.start, **more}

    def check(self, job: dict, command: str = UNITTEST) -> tuple[bool, bool]:
        real = runner.run_shell

        def shell(cmd, cwd=None, **kwargs):
            if cmd == command or "-m" in cmd:
                self.ran.append(Path(cwd or self.root))
            return real(cmd, cwd=cwd, **kwargs)
        with patch.object(runner, "ROOT", self.root), patch.object(runner, "OUTPUT_DIR", self.output), \
                patch.object(runner, "extract_commands", return_value=("true", command)), patch.object(runner, "run_shell", side_effect=shell):
            return runner.run_main_build_and_tests(job, self.output / "summary.md")

    def log(self) -> str:
        return (self.output / "j" / "test.log").read_text()


class AlreadyFailingTests(Project):
    def test_a_test_that_failed_before_the_job_does_not_fail_it(self):
        self.write("button.py", "PAUSE = True\n")
        job = self.job()
        self.assertEqual(self.check(job), (True, True))
        self.assertEqual(job["_test_execution"]["already_failing"], ["test_total (test_old.OldTests.test_total)"])
        self.assertTrue(job["_test_execution"]["full_suite"])
        self.assertTrue(self.log().startswith("1 test was already failing before this job: test_total"))
        self.assertEqual(self.git("worktree", "list").count("\n"), 0, "the throwaway checkout is gone")
        self.assertIn("button.py", self.git("status", "--porcelain"), "the job's own work wasn't touched")

    def test_targeted_baseline_replay_runs_only_failing_test_files_and_skips_new_files(self):
        self.assertEqual(
            already_failing._targeted_command("pytest -q tests", "pytest", ["tests/test_old.py"]),
            "pytest -q tests/test_old.py",
        )
        self.assertEqual(
            already_failing._targeted_command(UNITTEST, "unittest", ["tests/test_old.py"]),
            f"{UNITTEST} -p test_old.py",
        )
        # A brand-new failing test file didn't exist at base: base replay skips running tests entirely.
        self.write("tests/test_brand_new.py", "import unittest\nclass BrandNew(unittest.TestCase):\n    def test_fail(self):\n        self.fail('boom')\n")
        self.write("tests/test_old.py", OLD.replace("3", "2"))  # old test passes now
        self.git("add", "tests/test_old.py")
        commands = []
        real = runner.run_shell

        def capture(cmd, cwd=None, **kwargs):
            commands.append((Path(cwd or self.root) == self.root, cmd))
            return real(cmd, cwd=cwd, **kwargs)
        with patch.object(runner, "ROOT", self.root), patch.object(runner, "OUTPUT_DIR", self.output), \
                patch.object(runner, "extract_commands", return_value=("true", UNITTEST)), patch.object(runner, "run_shell", side_effect=capture):
            self.assertEqual(runner.run_main_build_and_tests(self.job(), self.output / "summary.md"), (True, False))
        # No base worktree command should have run for a brand-new test file.
        self.assertFalse(any(not is_root for is_root, cmd in commands if "-m unittest" in cmd))

    def test_a_test_the_job_broke_still_fails_it_and_the_log_says_which_is_which(self):
        self.write("app.py", APP.replace("Snake", "Worm"))
        job = self.job()
        self.assertEqual(self.check(job), (True, False))
        self.assertNotIn("_test_execution", job)
        head = self.log().splitlines()[0]
        self.assertIn("already failing before this job: test_total", head)
        self.assertIn("This job has to fix: test_name", head)

    def test_the_same_test_failing_for_another_reason_is_this_jobs(self):
        self.write("app.py", APP.replace("return 2", "return 7"))
        self.assertEqual(self.check(self.job()), (True, False))

    def test_the_starting_commit_is_run_once_for_all_of_a_jobs_attempts(self):
        self.write("app.py", APP.replace("Snake", "Worm"))
        self.check(self.job())
        self.write("app.py", APP + "PAUSE = True\n")
        self.assertEqual(self.check(self.job()), (True, True))
        self.assertEqual([path == self.root for path in self.ran], [True, False, True])

    def test_work_already_committed_is_compared_with_where_the_job_started(self):
        self.write("app.py", APP.replace("Snake", "Worm"))
        self.git("commit", "-qam", "Task 1")
        self.assertEqual(self.check(self.job()), (True, False))

    def test_what_the_job_is_for_is_never_set_aside(self):
        self.write("button.py", "PAUSE = True\n")
        for more in ({"type": "bug"}, {"tag": "kind:bug"}, {"type": "coverage"}, {"title": "Fix the failing tests"}, {"raw_input": "CI is broken"},
                     {"plan": {"test_cases": [{"title": "Total", "type": "unit", "tests": ["tests/test_old.py::OldTests::test_total"]}]}}):
            with self.subTest(more):
                self.assertEqual(self.check(self.job(**more)), (True, False))

    def test_a_test_file_the_job_changed_is_its_own(self):
        self.write("tests/test_old.py", OLD + "# touched\n")
        self.assertEqual(self.check(self.job()), (True, False))

    def test_an_unknown_start_or_unreadable_run_fails_the_job_as_before(self):
        self.write("button.py", "PAUSE = True\n")
        for job, command in ((self.job(quality_base=""), UNITTEST), (self.job(quality_base="0" * 40), UNITTEST),
                             (self.job(), UNITTEST + " -f"), (self.job(), UNITTEST + " && true"), (self.job(), "sh -c 'exit 1'")):
            with self.subTest(command=command, base=job["quality_base"]):
                self.ran.clear()
                self.assertEqual(self.check(job, command), (True, False))
                self.assertNotIn(False, [path == self.root for path in self.ran], "nothing was run twice")

    def test_a_module_that_never_loaded_is_not_set_aside(self):
        self.write("tests/test_gone.py", "import nothing_here\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "Broken import")
        self.start = self.git("rev-parse", "HEAD")
        self.write("button.py", "PAUSE = True\n")
        self.assertEqual(self.check(self.job()), (True, False))

    def test_a_planned_case_still_fails_on_skipped_tests(self):
        self.write("tests/test_skip.py", "import unittest\nclass S(unittest.TestCase):\n    @unittest.skip('no')\n    def test_s(self): pass\n")
        plan = {"test_cases": [{"title": "Pause", "type": "unit", "tests": ["test_pause"]}]}
        self.assertEqual(self.check(self.job(plan=plan)), (True, False))
        self.assertIn("skipped tests", self.log())

    def test_dependencies_that_lead_back_to_the_job_are_not_trusted(self):
        self.write("button.py", "PAUSE = True\n")
        self.write("packages/score/index.js", "")
        (self.root / "node_modules").mkdir()
        (self.root / "node_modules/score").symlink_to(self.root / "packages/score", target_is_directory=True)
        self.assertEqual(self.check(self.job()), (True, False))
        (self.root / "node_modules/score").unlink()
        self.write(".venv/lib/python3.13/site-packages/app.pth", str(self.root))
        self.assertEqual(self.check(self.job()), (True, False))

    def test_the_pinned_start_wins_over_the_jobs_own_record(self):
        self.write("app.py", APP.replace("Snake", "Worm"))
        self.git("commit", "-qam", "Task 1")
        with patch("orchestrator.quality_gate.pinned_base", return_value=self.start):
            self.assertEqual(self.check(self.job(quality_base=self.git("rev-parse", "HEAD"))), (True, False))

    def test_what_was_set_aside_is_kept_until_a_run_sets_nothing_aside(self):
        folder = self.output / "j"
        folder.mkdir(parents=True)
        already_failing.record(folder, [])
        self.assertEqual(list(folder.iterdir()), [])
        already_failing.record(folder, ["a"])
        self.assertEqual(already_failing.recorded(folder), ["a"])
        already_failing.record(folder, [])
        self.assertEqual(already_failing.recorded(folder), [])


class RunnerTests(Project):
    def test_only_a_single_known_test_tool_is_compared(self):
        self.write("package.json", json.dumps({"scripts": {"test": "vitest run", "unit": "CI=1 jest", "all": "vitest run && playwright test",
                                                           "loop": "npm test", "e2e": "node --test", "poste2e": "rm x"}}))
        for command, tool in {"pytest -q": "pytest", "python3 -m pytest tests": "pytest", "/a/.venv/bin/python3.12 -m unittest": "unittest",
                              "npm test": "vitest", "npm run unit": "jest", "npx jest": "jest", "node --test": "node",
                              "npm run all": "", "npm run loop": "", "npm run e2e": "", "npm run missing": "", "pytest -x": "", "jest --bail": "",
                              "pytest --maxfail=2": "", "pytest | tee log": "", "make test": "", "xcodebuild test": "", "python3 run.py": "",
                              "": "", 'pytest "open': ""}.items():
            with self.subTest(command):
                self.assertEqual(already_failing.runner(command, self.root), tool)
        self.write("jest.config.js", "module.exports = { bail: 1 }")
        self.assertEqual(already_failing.runner("npx jest", self.root), "")


JEST = """PASS b.test.js
FAIL j/a.test.js
  ● score › adds up

    expect(received).toBe(expected) // Object.is equality

    Expected: 3
    Received: 2

    > 1 | test('adds up')
        |            ^
      at Object.toBe (j/a.test.js:1:55)

  ● score › throws

    boom

      at Object.<anonymous> (j/a.test.js:1:108)

Test Suites: 1 failed, 1 passed, 2 total
Tests:       2 failed, 1 passed, 3 total
"""
VITEST = """ ❯ v/a.test.js (3 tests | 2 failed) 8ms
     × adds up 6ms

⎯⎯⎯⎯⎯⎯⎯ Failed Tests 2 ⎯⎯⎯⎯⎯⎯⎯

 FAIL  v/a.test.js > score > adds up
AssertionError: expected 2 to be 3 // Object.is equality

- 3
+ 2

 ❯ v/a.test.js:1:128
⎯⎯⎯⎯[1/2]⎯

 FAIL  v/a.test.js > score > throws
Error: boom
 ❯ v/a.test.js:1:181
⎯⎯⎯⎯[2/2]⎯

 Test Files  1 failed (1)
      Tests  2 failed | 1 passed (3)
"""
NODE = """TAP version 13
# Subtest: score
    # Subtest: adds up
    not ok 1 - adds up
      ---
      duration_ms: 1.4
      type: 'test'
      location: '/work/n/a.test.js:7:3'
      failureType: 'testCodeFailure'
      error: '2 == 3'
      expected: 3
      actual: 2
      ...
    1..1
not ok 1 - score
  ---
  duration_ms: 2.5
  type: 'suite'
  location: '/work/n/a.test.js:6:1'
  failureType: 'subtestsFailed'
  error: '1 subtest failed'
  ...
# tests 1
# fail 1
# cancelled 0
"""
PYTEST = """=================================== FAILURES ===================================
___________________________________ T.test_a ___________________________________

>       self.assertEqual(1,2)
E       AssertionError: 1 != 2

p/test_x.py:4: AssertionError
____________________________________ test_b[1] ____________________________________

E       assert 1 == 2

=========================== short test summary info ============================
FAILED p/test_x.py::T::test_a - AssertionError: 1 != 2
FAILED p/test_x.py::test_b[1] - assert 1 == 2
========================= 2 failed, 3 passed in 0.03s ==========================
"""


class ReadingTests(unittest.TestCase):
    def read(self, tool: str, text: str):
        found = already_failing.failures(tool, text, Path("/work"))
        return None if found is None else [(f.name, f.where, f.reason) for f in found]

    def test_each_tools_failures_are_named_and_explained_without_line_numbers(self):
        self.assertEqual(self.read("jest", JEST), [
            ("j/a.test.js › score › adds up", "j/a.test.js", "expect(received).toBe(expected) // Object.is equality Expected: 3 Received: 2"),
            ("j/a.test.js › score › throws", "j/a.test.js", "boom")])
        self.assertEqual(self.read("vitest", VITEST), [
            ("v/a.test.js > score > adds up", "v/a.test.js", "AssertionError: expected 2 to be 3 // Object.is equality - 3 + 2"),
            ("v/a.test.js > score > throws", "v/a.test.js", "Error: boom")])
        self.assertEqual(self.read("node", NODE), [("n/a.test.js adds up", "n/a.test.js", "'2 == 3' 3 2")])
        self.assertEqual(self.read("pytest", PYTEST), [("p/test_x.py::T::test_a", "p/test_x.py", "AssertionError: 1 != 2"),
                                                       ("p/test_x.py::test_b[1]", "p/test_x.py", "assert 1 == 2")])

    def test_a_run_that_isnt_fully_understood_is_not_read_at_all(self):
        for tool, text in (("jest", JEST.replace("2 failed", "3 failed")), ("vitest", VITEST.replace("2 failed |", "4 failed |")),
                           ("node", NODE.replace("# fail 1", "# fail 2")), ("node", NODE.replace("# cancelled 0", "# cancelled 1")),
                           ("pytest", PYTEST.replace("2 failed,", "2 failed, 1 error,")), ("pytest", PYTEST.replace("E       assert 1 == 2", "")),
                           ("jest", JEST + "Jest: \"global\" coverage threshold for lines (80%) not met: 70%"), ("vitest", VITEST + "Unhandled Errors"),
                           ("pytest", PYTEST + "!!! stopping after 2 failures !!!"), ("unittest", ""), ("jest", "Killed")):
            with self.subTest(tool, text=text[-60:]):
                self.assertIsNone(self.read(tool, text))


class SayingSoTests(unittest.TestCase):
    def test_the_note_is_short(self):
        self.assertEqual(already_failing.note([]), "")
        self.assertEqual(already_failing.note(list("abcde")), "5 tests were already failing before this job: a, b, c and 2 more.")

    def test_a_verified_job_says_which_tests_it_left_alone(self):
        from orchestrator import verification_status
        job = {"job_id": "j", "status": "completed", "test_status": "passed", "already_failing_tests": ["test_total"]}
        with patch("orchestrator.acceptance.missing_completion_evidence", return_value=[]):
            said = verification_status.summarize(job) or {}
        self.assertEqual(said["why"], "All required checks passed. 1 test was already failing before this job: test_total.")
        self.assertIn("1 test was already failing before this job: test_total.", said["details"])
        combined = {**job, "already_failing_tests": [], "outcome_verification": {"result": "passed", "already_failing": ["test_total"]}}
        with patch("orchestrator.acceptance.missing_completion_evidence", return_value=[]):
            self.assertIn("already failing before this job: test_total", (verification_status.summarize(combined) or {})["why"])

    def test_the_tasks_evidence_and_the_test_summary_agree(self):
        common, worker_run = importlib.import_module("common"), importlib.import_module("worker_run")
        self.assertEqual(worker_run.task_validation(["a.py"], {"_test_execution": {"command": "t", "full_suite": True, "already_failing": ["x"]}}, True, True),
                         ("passed", "Project tests passed (1 already failing before this job) · Changed a.py"))
        with tempfile.TemporaryDirectory() as tmp, patch.object(common, "OUTPUT_DIR", Path(tmp)):
            (Path(tmp) / "j").mkdir()
            (Path(tmp) / "j" / "test.log").write_text("FAIL: test_total (test_old.OldTests.test_total)\nRan 2 tests in 0.1s\n\nFAILED (failures=1)\n")
            job = {"job_id": "j", "created_test_count": 0, "test_status": "passed", "already_failing_tests": ["test_total"]}
            self.assertEqual(common.get_job_test_summary(job)["status"], "passing")
            self.assertEqual(common.get_job_test_summary({**job, "test_status": "failed"})["status"], "failing")


if __name__ == "__main__":
    unittest.main()
