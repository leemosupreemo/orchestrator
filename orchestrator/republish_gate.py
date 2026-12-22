"""The checks before the hosted web app is republished (`scripts/republish.py`).

Republishing is `firebase deploy --only hosting`: it uploads `orchestrator/web/static` exactly as it is on disk. Nothing used to
check that first, so a deploy went out with ten tests already failing and, since the working tree is what ships, could carry a
parallel session's half-finished edits. Two gates:

- the working tree's `orchestrator/web/static` must be committed (what ships is what the branch says);
- the whole suite runs, and a failure that is not in `tests/known_failures.txt` blocks the deploy. The file lists failures that
  already exist (with why), so debt doesn't block every deploy forever but a new failure always does. A listed test that
  passes again is reported so its line can be removed.

The pieces are pure or take their process runner as an argument, so the tests need no Firebase and no real suite.
"""
from __future__ import annotations

import json
import os
import platform
import re
import subprocess
import sys
import tempfile
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

STATIC_DIR = "orchestrator/web/static"
VERSION_FILE = "version.txt"
BASELINE_FILE = "tests/known_failures.txt"
LINUX_BASELINE_FILE = "tests/known_failures_linux.txt"  # what only passes on a Mac; read on Linux as well as the other
DEPLOY_COMMAND = ["firebase", "deploy", "--only", "hosting", "--non-interactive"]
CORE_MODULES = [
    "tests.test_intent_preservation", "tests.test_replan_preservation",
    "tests.test_evidence_completion_convergence", "tests.test_job_ownership",
    "tests.test_private_files", "tests.test_job_sync", "tests.test_stop_lifecycle",
    "tests.test_run_recovery", "tests.test_run_page_recovery", "tests.test_design_consistency", "tests.test_scope_level", "tests.test_milestones", "tests.test_roadmap", "tests.test_decisions", "tests.test_plan_sync", "tests.test_completion", "tests.test_roadmap_view", "tests.test_decision_lifecycle", "tests.test_new_file_declarations",
    "tests.test_remote_tasks", "tests.test_autorespond_and_usage", "tests.test_free_only_project",
    "tests.test_question_blockers", "tests.test_job_scope", "tests.test_context_grounding",
    "tests.test_rabbit_hole", "tests.e2e.test_pipeline_offline", "tests.e2e.test_parallel_wave",
    "tests.test_controller_lease", "tests.test_task_identity", "tests.test_wave_integration",
    "tests.test_run_events", "tests.test_corrective_routing", "tests.test_placement", "tests.test_republish_gate",
    "tests.test_llm_supervision",
    # Who may change a job (a takeover from another computer, every command that changes a job), where a helper's result goes in,
    # and that required verification cannot pass by being skipped or by reading what it did not run.
    "tests.test_controlled_entry_points", "tests.test_takeover_guard", "tests.test_remote_staging",
    "tests.test_verified_evidence", "tests.test_run_build_and_tests", "tests.test_verification_worker",
    "tests.test_test_commands", "tests.test_verification", "tests.test_test_results",
    "tests.test_ownership_scenarios", "tests.e2e.test_hard_crash",
    # Initiative B: which checks are mandatory, evidence recorded under a changed or missing setup, optional skips by name,
    # requirement-to-test mapping and bug reproduction, the four-state summary, test library retrieval, and verification
    # recovery (blocked, outdated, retried without rebuilding) through the real pipeline.
    "tests.test_verification_setup", "tests.test_optional_skips", "tests.test_requirement_mapping",
    "tests.test_verification_status", "tests.test_verification_status_ui", "tests.test_library_retrieval", "tests.test_completion_refusals",
    "tests.e2e.test_verification_workflow",
]
# Runs the suite the way `python3 -m unittest discover -s tests` does (or the named modules) and writes what happened as JSON, so
# nothing has to be parsed out of unittest's text: tests that run unittest themselves print their own "Ran N tests" lines.
RUNNER = """
import json, os, sys, unittest
sys.path.insert(0, os.path.join(os.getcwd(), "orchestrator", "scripts"))
out, names = sys.argv[1], sys.argv[2:]
loader = unittest.TestLoader()
suite = loader.loadTestsFromNames(names) if names else loader.discover("tests")
failing = []
class Result(unittest.TextTestResult):
    passed = 0
    skipped_parents = set()
    def addSuccess(self, test):
        super().addSuccess(test)
        if test.id() not in self.skipped_parents: self.passed += 1
    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        parent = getattr(test, "test_case", None)
        if parent is not None: self.skipped_parents.add(parent.id())
    def _note(self, test):
        if test.id() not in failing:
            failing.append(test.id())
    def addFailure(self, test, err):
        super().addFailure(test, err); self._note(test)
    def addError(self, test, err):
        super().addError(test, err); self._note(test)
    def addUnexpectedSuccess(self, test):
        super().addUnexpectedSuccess(test); self._note(test)
    def addSubTest(self, test, subtest, err):
        super().addSubTest(test, subtest, err)
        if err is not None:
            self._note(test)
result = unittest.TextTestRunner(resultclass=Result, verbosity=0).run(suite)
json.dump({"ran": result.testsRun, "passed": result.passed, "failing": failing,
           "skipped": [[test.id(), reason] for test, reason in result.skipped],
           "expected_failures": [test.id() for test, _ in result.expectedFailures]}, open(out, "w"))
sys.exit(0 if result.wasSuccessful() else 1)
"""


def normalize_id(test_id: str) -> str:
    """The same test, however the suite was started: `tests.test_x.Case.test` and `test_x.Case.test` are one."""
    return test_id.strip().removeprefix("tests.")


def optional_core_skip(test_id: str, reason: str) -> bool:
    """The macOS-only sandbox check is optional on other platforms, not when its tool is missing on macOS."""
    return (platform.system() != "Darwin" and test_id == "test_job_scope.JobScopeTests.test_real_process_cannot_change_production_code"
            and reason == "macOS sandbox integration")


def is_core_test(test_id: str) -> bool:
    """Also recognize unittest's class/module setup and teardown error holders."""
    if test_id.startswith(("setUpClass (", "setUpModule (", "tearDownClass (", "tearDownModule (")):
        name = test_id.split("(", 1)[-1].rstrip(")")
    else:
        name = test_id.split(" (", 1)[0]  # skipped subtest parameters follow the test id
    name = normalize_id(name)
    return any(name == normalize_id(module) or name.startswith(normalize_id(module) + ".") for module in CORE_MODULES)


def read_baseline(path: Path) -> dict[str, str]:
    """{test id: why it is allowed to fail} from the known-failures file: one `id  # reason` per line, `#` lines are notes."""
    known: dict[str, str] = {}
    if not path.is_file():
        return known
    for line in path.read_text(encoding="utf-8").splitlines():
        body, _, reason = line.partition("#")
        if body.strip() and not line.lstrip().startswith("#"):
            known[normalize_id(body.split()[0])] = reason.strip()
    return known


def baseline_for(root: Path, system: str | None = None) -> dict[str, str]:
    """The failures allowed on this kind of computer. A Mac never reads the Linux list, so nothing in it can hide a failure there."""
    known = read_baseline(root / BASELINE_FILE)
    if (system or platform.system()) == "Linux":
        known |= read_baseline(root / LINUX_BASELINE_FILE)
    return known


@dataclass
class Verdict:
    new: list[str] = field(default_factory=list)       # failing and not in the baseline: blocks the deploy
    known: list[str] = field(default_factory=list)     # failing and in the baseline: allowed
    fixed: list[str] = field(default_factory=list)     # in the baseline but passing now: its line can go
    problem: str = ""                                  # the suite didn't run properly: blocks the deploy

    @property
    def ok(self) -> bool:
        return not self.new and not self.problem


def judge(failing: list[str], baseline: dict[str, str], *, returncode: int, ran: int) -> Verdict:
    verdict = Verdict(new=[t for t in failing if t not in baseline], known=[t for t in failing if t in baseline])
    verdict.fixed = [t for t in baseline if t not in failing] if ran else []
    if not ran:
        verdict.problem = "No tests ran, so there is nothing to say the web app works."
    elif returncode != 0 and not failing:
        verdict.problem = "The test run failed without naming a failing test (it may have crashed), so it can't be trusted."
    return verdict


def dirty_static(root: Path, run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> list[str]:
    """Uncommitted changes under the shipped folder: a deploy would upload them though no branch has them."""
    res = run(["git", "status", "--porcelain", "--", STATIC_DIR], cwd=str(root), capture_output=True, text=True, check=False)
    return [line[3:] for line in res.stdout.splitlines() if line.strip()]


def discover_modules(root: Path) -> list[str]:
    """Return dotted test module names under `tests/` (matching `unittest discover -s tests`)."""
    tests_dir = root / "tests"
    if not tests_dir.is_dir():
        return []
    modules: list[str] = []
    for path in sorted(tests_dir.rglob("test_*.py")):
        rel = path.relative_to(tests_dir)
        if any(not (tests_dir.joinpath(*rel.parts[:i]) / "__init__.py").is_file() for i in range(1, len(rel.parts))):
            continue
        modules.append("tests." + ".".join(rel.with_suffix("").parts))
    return modules


def run_suite(root: Path, *, only: list[str] | None = None, log: Path | None = None,
              run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
              jobs: int | None = None) -> tuple[int, dict]:
    """Run the suite (all of it, or just the named modules) and say what happened: (exit code, {"ran": n, "failing": [ids]}).
    Runs modules in parallel across CPU cores when `run` is `subprocess.run` and multiple modules are selected."""
    workers = min(8, os.cpu_count() or 1) if jobs is None else max(1, int(jobs))
    modules = list(only) if only else (discover_modules(root) if (run is subprocess.run and workers > 1) else [])
    if run is not subprocess.run or workers <= 1 or len(modules) <= 1:
        with tempfile.TemporaryDirectory() as scratch:
            result_file = Path(scratch) / "result.json"
            res = run(
                [sys.executable, "-c", RUNNER, str(result_file), *(only or [])],
                cwd=str(root),
                stdin=subprocess.DEVNULL,
                start_new_session=True,
                capture_output=True,
                text=True,
                check=False,
            )
            if log:
                log.write_text(f"{res.stdout or ''}{res.stderr or ''}", encoding="utf-8")
            try:
                data = json.loads(result_file.read_text())
            except (OSError, ValueError):
                return res.returncode, {"ran": 0, "passed": 0, "failing": [], "skipped": [], "expected_failures": []}
        return res.returncode, {"ran": int(data.get("ran") or 0), "passed": int(data.get("passed") or 0),
                                "failing": [normalize_id(t) for t in data.get("failing") or []],
                                "skipped": [(normalize_id(t), reason) for t, reason in data.get("skipped") or []],
                                "expected_failures": [normalize_id(t) for t in data.get("expected_failures") or []]}

    with tempfile.TemporaryDirectory() as scratch:
        scratch_dir = Path(scratch)

        def _run_one(idx: int, mod: str) -> tuple[int, str, dict]:
            result_file = scratch_dir / f"result_{idx}.json"
            res = run(
                [sys.executable, "-c", RUNNER, str(result_file), mod],
                cwd=str(root),
                stdin=subprocess.DEVNULL,
                start_new_session=True,
                capture_output=True,
                text=True,
                check=False,
            )
            output = f"=== {mod} ===\n{res.stdout or ''}{res.stderr or ''}"
            try:
                data = json.loads(result_file.read_text())
            except (OSError, ValueError):
                data = {"ran": 0, "passed": 0, "failing": [mod] if res.returncode != 0 else [], "skipped": [], "expected_failures": []}
            return res.returncode, output, data

        outputs: list[str] = [""] * len(modules)
        exit_code = 0
        ran = 0
        passed = 0
        failing: list[str] = []
        skipped: list[tuple[str, str]] = []
        expected_failures: list[str] = []
        with ThreadPoolExecutor(max_workers=min(workers, len(modules))) as pool:
            futures = {pool.submit(_run_one, i, mod): i for i, mod in enumerate(modules)}
            for fut in as_completed(futures):
                i = futures[fut]
                rc, output, data = fut.result()
                outputs[i] = output
                if rc != 0:
                    exit_code = rc
                ran += int(data.get("ran") or 0)
                passed += int(data.get("passed") or 0)
                for t in data.get("failing") or []:
                    nid = normalize_id(t)
                    if nid not in failing:
                        failing.append(nid)
                for t, reason in data.get("skipped") or []:
                    skipped.append((normalize_id(t), reason))
                for t in data.get("expected_failures") or []:
                    expected_failures.append(normalize_id(t))
        if log:
            log.write_text("\n".join(outputs), encoding="utf-8")
        return exit_code, {
            "ran": ran,
            "passed": passed,
            "failing": failing,
            "skipped": skipped,
            "expected_failures": expected_failures,
        }


def hosting_project(root: Path) -> str:
    """The Hosting target declared by this checkout, independent of Firebase's active project."""
    try:
        project = json.loads((root / ".firebaserc").read_text(encoding="utf-8"))["projects"]["default"]
    except (OSError, ValueError, KeyError, TypeError):
        return ""
    return project if isinstance(project, str) and re.fullmatch(r"[a-z][a-z0-9-]*", project) else ""


def hosting_site(root: Path) -> str:
    """The Hosting site pinned in firebase.json, so bare `firebase deploy` cannot hit another project's site."""
    try:
        hosting = json.loads((root / "firebase.json").read_text(encoding="utf-8"))["hosting"]
        site = hosting["site"] if isinstance(hosting, dict) else ""
    except (OSError, ValueError, KeyError, TypeError):
        return ""
    return site if isinstance(site, str) and re.fullmatch(r"[a-z][a-z0-9-]*", site) else ""


def served_count(url: str, symbol: str, fetch: Callable[[str], str] | None = None) -> int:
    """How many times `symbol` appears in the hosted app.js: the check that the new version is what visitors get."""
    def get(address: str) -> str:
        with urllib.request.urlopen(address, timeout=20) as response:  # noqa: S310 - the project's own hosting URL
            return response.read().decode("utf-8", "replace")
    return (fetch or get)(f"{url.rstrip('/')}/app.js").count(symbol)
