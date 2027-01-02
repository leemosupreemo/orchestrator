#!/usr/bin/env python3
from __future__ import annotations

import json
import time
import os
import subprocess
import re
import shlex
from pathlib import Path
from typing import Callable

from common import (
    emit_progress,
    PROJECT_CONFIG,
    DOCS_DIR, 
    OUTPUT_DIR, 
    PROMPTS_DIR,
    ROOT, 
    run_shell, 
    write_text, 
    extract_commands, 
    print_phase, 
    is_disk_full_error, 
    purge_zombie_processes,
    get_best_simulator_destination,
    get_fallback_simulator_destinations,
    command_with_destination,
    extract_destination_from_command,
    timeout_note,
)
from orchestrator.disk_space import low_disk_message
from llm import run_llm
from model_router import ModelRole


class EnvironmentValidationError(RuntimeError):
    """Raised when local machine setup prevents meaningful build/test validation."""


class DiskFullError(RuntimeError):
    """Raised when a build or test still ran out of disk space after cleaning up and retrying. The scheduler reads the
    message (it says "No space left on device") to move the job to another machine."""


def require_build_space() -> None:
    if message := low_disk_message(ROOT, getattr(PROJECT_CONFIG, "runtime_dir", None)):
        raise DiskFullError(message)


def disk_full_message(job: dict, step: str) -> str:
    machine = job.get("assigned_machine") or "local"
    return f"No space left on device: {machine} ran out of disk space while {step}, even after cleaning up."


from orchestrator.env_issues import detect_simulator_environment_issue  # noqa: E402,F401


def nice_timestamp() -> str:
    from datetime import datetime
    return datetime.now().strftime("%Y-%m-%d_%H-%M-%S")

def capture_system_logs(out_path: Path):
    """Captures recent simulator logs if a simulator is booted."""
    try:
        # Try to find a booted simulator
        cmd = ["xcrun", "simctl", "list", "devices", "booted", "--json"]
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode == 0:
            data = json.loads(result.stdout)
            booted = []
            for runtime in data.get("devices", {}).values():
                for device in runtime:
                    booted.append(device["udid"])
            
            if booted:
                # Capture last 2 minutes of logs from the first booted sim
                udid = booted[0]
                print(f"      - Capturing system logs from simulator {udid}...")
                log_cmd = ["xcrun", "simctl", "spawn", udid, "log", "show", "--last", "2m", "--style", "syslog"]
                log_res = subprocess.run(log_cmd, capture_output=True, text=True)
                if log_res.returncode == 0:
                    write_text(out_path, log_res.stdout)
                    return True
    except Exception as e:
        print(f"      - Warning: Failed to capture system logs: {e}")
    return False

DEFAULT_BUILD_TIMEOUT = 90 * 60
DEFAULT_TEST_TIMEOUT = 60 * 60


def command_timeout(kind: str) -> int | None:
    """Seconds the main `build` or `test` command may run: `build_timeout` / `test_timeout` in project.json, else a default
    long enough for a big Unity import or an Xcode build. 0 turns the limit off. Without one, a hung run blocks a job forever."""
    value = getattr(PROJECT_CONFIG, f"{kind}_timeout", None)
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value or None
    return DEFAULT_BUILD_TIMEOUT if kind == "build" else DEFAULT_TEST_TIMEOUT


def timeout_report(kind: str, command: str, seconds: int, output: str) -> str:
    """What to tell the fix step (and you) when a build or test run was stopped. Not sent to an AI to analyze: a hang
    has no error to read, and a second look would only wait again."""
    what = "build" if kind == "build" else "tests"
    return (f"# The {what} didn't finish\n\n{timeout_note(seconds)}\n\nCommand: `{command}`\n\n"
            f"This usually means something is waiting and never answering: a test that connects to a server or Docker that isn't "
            f"running, a Unity or Xcode process stuck on a dialog or a lock (is the project open in an editor?), or a loop. "
            f"If it is just slow, raise `{kind}_timeout` (seconds, 0 for no limit) in .orchestrator/project.json.\n\n"
            f"## Last output\n\n```\n{chr(10).join(output.splitlines()[-60:])}\n```\n")


FAILURE_LINE_RE = re.compile(
    r"(?:\berror\s*:\s|\bfatal error:\s|\bFAIL:\s|\bERROR:\s|\bFAILED\b|AssertionError|Traceback \(most recent call last\)|Test case .* failed|Test suite .* failed)",
    re.I,
)
_PASSING_SUMMARY_RE = re.compile(r"^\s*Passed!\s*-\s*Failed:\s*0\b", re.I)


def extract_deterministic_failure_summary(kind: str, output: str) -> str:
    """Fast deterministic extraction of compiler or test failure lines without burning an extra LLM call."""
    lines = (output or "").splitlines()
    matched: list[str] = []
    for idx, line in enumerate(lines):
        if _PASSING_SUMMARY_RE.search(line):
            continue
        if FAILURE_LINE_RE.search(line):
            snippet = "\n".join(lines[idx : min(len(lines), idx + 4)]).strip()
            if snippet and snippet not in matched:
                matched.append(snippet)
            if len(matched) >= 12:
                break
    tail = "\n".join(lines[-35:]).strip()
    header = f"## Deterministic {kind.capitalize()} Failure Summary"
    body: list[str] = [header, ""]
    if matched:
        body.append("### Key Error / Failure Signals")
        for m in matched:
            body.append(f"- `{m.splitlines()[0][:240]}`")
        body.append("")
    if tail:
        body.extend(["### Tail Output", "```", tail, "```"])
    return "\n".join(body) + "\n"


def analyze_failure(kind: str, output: str, *, use_llm: bool = False) -> str:
    """Summarize build/test failures deterministically by default so the autonomous debug loop doesn't burn
    an extra LLM call before `debug_job.py` inspects the raw logs."""
    if not use_llm:
        return extract_deterministic_failure_summary(kind, output)
    prompt = (PROMPTS_DIR / "build_checker.md").read_text(encoding="utf-8")
    analysis, _, session_id = run_llm("gemini", f"{prompt}\n\nFailure type: {kind}\n\nOutput:\n{output}\n", cwd=ROOT, role=ModelRole.REVIEWER)
    return analysis


def extract_xcresult_summary(output: str) -> str:
    """Extracts xcresult path from xcodebuild output and generates a text summary of failures."""
    match = re.search(r"Test session results, code coverage, and logs:\s+(.*\.xcresult)", output)
    if not match:
        return ""
    
    xcresult_path = match.group(1).strip()
    try:
        # Get the summary of the test run
        cmd = ["xcrun", "xcresulttool", "get", "--path", xcresult_path, "--format", "json"]
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode != 0:
            return f"Failed to run xcresulttool: {res.stderr}"
        
        data = json.loads(res.stdout)
        
        # This is a high-level summary. To get detailed failures, we'd need to traverse the actions.
        # For now, let's just provide the path and the high-level summary if available.
        # A more detailed parsing could be added if needed.
        return f"\n--- XCRESULT DATA ---\nPath: {xcresult_path}\n" + json.dumps(data, indent=2)[:5000] + "\n"
    except Exception as e:
        return f"Error parsing xcresult: {e}"


def resolve_command(cmd: str) -> str:
    """Resolves $(pwd) and injects the best local simulator into a command string."""
    if not cmd: return cmd
    
    # 1. Resolve $(pwd) locally
    cmd = cmd.replace("$(pwd)", str(ROOT))
    
    # 2. Inject/Replace local simulator destination if it's an xcodebuild command
    if "xcodebuild" in cmd:
        try:
            dest = get_best_simulator_destination()
            return command_with_destination(cmd, dest)
        except Exception:
            return cmd
    return cmd


def uses_configured_test_tool(command: str, base_command: str) -> bool:
    """Recognize focused commands using the project's configured executable.

    This is a format check, not a sandbox: commands already run as shell code.
    Reject malformed quoting and prose instead of maintaining a language list.
    """
    try:
        command_parts = shlex.split(command)
        base_parts = shlex.split(base_command)
    except ValueError:
        return False
    return bool(command_parts and base_parts and command_parts[0] == base_parts[0])


OUTPUT_DIR_ENV = "ORCHESTRATOR_OUTPUT_DIR"
NO_TESTS_NEEDED = {"n/a", "none", "no tests", "no specific tests", "skipped", "validated"}


VERIFIED_FILE = "verified.json"
_COMPOUND_SHELL_RE = re.compile(r"(?:&&|\|\||[;|`\n])")


def _vitest_junit_command(command: str | None, root: Path, report_path: Path) -> str | None:
    """When `command` runs Vitest (directly or via package.json's `test` script), return the command augmented with JUnit XML
    output alongside default output so individual passed unit test names are recorded in verified.json."""
    cmd = str(command or "").strip()
    if not cmd or _COMPOUND_SHELL_RE.search(cmd) or "--reporter" in cmd or "--outputFile" in cmd:
        return None
    try:
        tokens = shlex.split(cmd)
    except ValueError:
        return None
    if not tokens:
        return None
    out_flag = f"--reporter=default --reporter=junit --outputFile={shlex.quote(str(report_path))}"
    first = Path(tokens[0]).name
    if first == "vitest" or (first in ("npx", "bunx") and len(tokens) >= 2 and tokens[1] == "vitest") or (
        first == "pnpm" and len(tokens) >= 3 and tokens[1] == "exec" and tokens[2] == "vitest"
    ):
        return f"{cmd} {out_flag}"
    is_npm_test = (
        (first == "npm" and tokens[1:] in (["test"], ["run", "test"]))
        or (first == "pnpm" and tokens[1:] in (["test"], ["run", "test"]))
        or (first == "yarn" and tokens[1:] == ["test"])
        or (first == "bun" and tokens[1:] == ["run", "test"])
    )
    if not is_npm_test:
        return None
    pkg_path = root / "package.json"
    if not pkg_path.is_file():
        return None
    try:
        scripts = (json.loads(pkg_path.read_text(encoding="utf-8")) or {}).get("scripts") or {}
    except (OSError, ValueError, AttributeError):
        return None
    script = str(scripts.get("test") or "").strip() if isinstance(scripts, dict) else ""
    if not script or _COMPOUND_SHELL_RE.search(script) or "--reporter" in script or "--outputFile" in script:
        return None
    try:
        stoks = shlex.split(script)
    except ValueError:
        return None
    if not stoks or not (
        Path(stoks[0]).name == "vitest"
        or (Path(stoks[0]).name in ("npx", "bunx") and len(stoks) >= 2 and stoks[1] == "vitest")
    ):
        return None
    sep = " -- " if first == "npm" else " "
    return f"{cmd}{sep}{out_flag}"


def _expects_main_junit_tests(root: Path, requirements: dict | None) -> bool:
    if not isinstance(requirements, dict):
        return False
    cmd = requirements.get("test_command")
    if not cmd:
        try:
            from orchestrator.stack_detection import detect_project_stack
            cmd = detect_project_stack(root).test_command
        except Exception:
            cmd = None
    return bool(_vitest_junit_command(cmd, root, Path("main.xml")))


def verification_requirements(root: Path, job: dict | None = None) -> dict | None:
    """The checks and planned outcomes that make evidence applicable; invalid configuration cannot be reused."""
    import hashlib
    from dataclasses import asdict
    from orchestrator import test_commands

    commands, errors = test_commands.from_config(PROJECT_CONFIG)
    if errors:
        return None
    config_file = root / ".orchestrator" / "project.json"
    try:
        config_hash = hashlib.sha256(config_file.read_bytes()).hexdigest() if config_file.exists() else None
    except OSError:
        return None
    plan = (job or {}).get("plan") or {}
    if not isinstance(plan, dict):
        return None
    cases = plan.get("test_cases") or []
    tasks = plan.get("tasks") or []
    if (not isinstance(cases, list) or not isinstance(tasks, list)
            or any(not isinstance(case, dict) for case in cases)
            or any(not isinstance(task, dict) for task in tasks)):
        return None
    return {
        "config_hash": config_hash,
        "build_command": getattr(PROJECT_CONFIG, "build_command", None),
        "test_command": getattr(PROJECT_CONFIG, "test_command", None),
        "verification_mode": getattr(PROJECT_CONFIG, "verification_mode", "off"),
        "intent_baseline": (job or {}).get("intent_baseline") or {},
        "checks": [{**asdict(command), "requires": list(command.requires), "optional_skips": list(command.optional_skips)}
                   for command in commands if command.tier == "per-job"],
        "acceptance_criteria": plan.get("acceptance_criteria") or [],
        "task_criteria": [task.get("acceptance_criteria") or [] for task in tasks if isinstance(task, dict)],
        "test_cases": cases,
    }


def verified_code(root: Path) -> dict | None:
    """The exact code in `root` now: its commit and a fingerprint of every uncommitted change. None when git can't say."""
    from orchestrator import builder_check
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True, check=False)
    fingerprint = builder_check.tree_fingerprint(root)
    if head.returncode != 0 or fingerprint is None:
        return None
    return {"head": head.stdout.strip(), "changes": fingerprint}


def record_verified(owner: str, root: Path, job: dict | None = None, *, generation: str | None = None) -> None:
    """The build and the project's own full tests (and its extra checks) just passed on this exact code: keep that as
    evidence, so a final check of the same code doesn't run them again (compute placement design, "Final verification")."""
    from orchestrator import test_commands
    code = verified_code(root)
    requirements = verification_requirements(root, job)
    raw_results = (job or {}).get("_extra_test_results")
    results = raw_results if isinstance(raw_results, list) else []
    passed_checks = sorted({result["name"] for result in results
                            if isinstance(result, dict) and result.get("status") == "passed" and isinstance(result.get("name"), str)})
    required = (test_commands.mandatory_names(requirements["checks"], requirements["verification_mode"])
                if requirements is not None else set())
    if code and requirements is not None and required <= set(passed_checks):
        from orchestrator import private_files
        evidence = {**code, "requirements": requirements, "passed_checks": passed_checks, "at": time.time()}
        extra_passed = {name for result in results if isinstance(result, dict)
                        and result.get("name") in required and result.get("status") == "passed"
                        for name in result.get("passed_tests") or [] if isinstance(name, str) and name.strip()}
        exec_info = (job or {}).get("_test_execution") or {}
        main_passed = ({name for name in exec_info.get("passed_tests") or [] if isinstance(name, str) and name.strip()}
                       if isinstance(exec_info, dict) and exec_info.get("full_suite") else set())
        evidence["passed_tests"] = sorted(extra_passed | main_passed)
        if _expects_main_junit_tests(root, requirements):
            evidence["main_tests_recorded"] = bool(main_passed)
        if evidence["passed_tests"] and job and "_tested_tree" in job:
            evidence["tested_tree"] = job["_tested_tree"]
        path = OUTPUT_DIR / owner / VERIFIED_FILE
        if generation is None:
            private_files.write_json(path, evidence)
        else:
            private_files.update_json(path, lambda current: evidence if current.get("generation") == generation else None)


def rebind_verified_commit(owner: str, root: Path, *, expected_prior_head: str = "") -> bool:
    """Re-bind just-recorded verified.json to the commit (and committed tree) created immediately after tests passed,
    so PR review still receives the passed-test list after committing verified work or test-case docs."""
    if not owner:
        return False
    path = OUTPUT_DIR / owner / VERIFIED_FILE
    try:
        evidence = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(evidence, dict) or not isinstance(evidence.get("passed_checks"), list):
        return False
    if expected_prior_head and evidence.get("head") != expected_prior_head:
        return False
    code = verified_code(root)
    tree_res = subprocess.run(["git", "rev-parse", "HEAD^{tree}"], cwd=root, capture_output=True, text=True, check=False)
    if not code or tree_res.returncode != 0 or not tree_res.stdout.strip():
        return False
    updated = {**evidence, **code}
    if updated.get("passed_tests"):
        updated["tested_tree"] = tree_res.stdout.strip()
    from orchestrator import private_files
    private_files.write_json(path, updated)
    return True


def already_verified(owner: str, root: Path, job: dict | None = None) -> bool:
    """Whether the evidence on file is for exactly the code in `root` now."""
    try:
        evidence = json.loads((OUTPUT_DIR / owner / VERIFIED_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    from orchestrator import test_commands
    code = verified_code(root)
    requirements = verification_requirements(root, job)
    required = (test_commands.mandatory_names(requirements["checks"], requirements["verification_mode"])
                if requirements is not None else set())
    if _expects_main_junit_tests(root, requirements) and not evidence.get("main_tests_recorded"):
        return False
    return (bool(code) and requirements is not None and isinstance(evidence, dict)
            and evidence.get("requirements") == requirements and isinstance(evidence.get("passed_checks"), list)
            and all(isinstance(name, str) for name in evidence["passed_checks"])
            and required <= set(evidence["passed_checks"]) and all(evidence.get(k) == v for k, v in code.items()))


PASSED_TESTS_FILE = "passed_tests.json"
PASSED_BUILDS_FILE = "passed_builds.json"
_BENIGN_TEST_FLAGS = frozenset({
    "--disable-sandbox", "--nologo", "-v", "--verbose", "-q", "--quiet", "--no-color", "--color",
})


def _normalize_test_command(command: str) -> str:
    """Normalize whitespace and benign runner flags that don't alter which tests run."""
    raw = str(command or "").strip()
    if not raw:
        return ""
    try:
        tokens = shlex.split(raw)
    except ValueError:
        tokens = raw.split()
    kept = [tok for tok in tokens if tok not in _BENIGN_TEST_FLAGS]
    return " ".join(kept)


def _passed_builds(owner: str, job: dict) -> dict[str, dict]:
    """Build commands that already passed on exactly the code and settings there are now."""
    try:
        kept = json.loads((OUTPUT_DIR / owner / PASSED_BUILDS_FILE).read_text(encoding="utf-8"))
        on, commands = kept["on"], kept["commands"]
    except (OSError, ValueError, KeyError, TypeError):
        return {}
    code, requirements = verified_code(ROOT), verification_requirements(ROOT, job)
    return commands if code and requirements is not None and isinstance(commands, dict) and on == {**code, "requirements": requirements} else {}


def _record_passed_build(owner: str, job: dict, command: str) -> None:
    from orchestrator import private_files
    code, requirements = verified_code(ROOT), verification_requirements(ROOT, job)
    if code and requirements is not None:
        kept = {**_passed_builds(owner, job), command: {"at": time.time()}}
        private_files.write_json(OUTPUT_DIR / owner / PASSED_BUILDS_FILE, {"on": {**code, "requirements": requirements}, "commands": kept})


def _lookup_passed_test(passed: dict[str, dict], command: str) -> dict | None:
    if hit := passed.get(command):
        return hit
    norm = _normalize_test_command(command)
    if not norm:
        return None
    for key, value in passed.items():
        if _normalize_test_command(key) == norm:
            return value
    return None


def _passed_tests(owner: str, job: dict) -> dict[str, dict]:
    """The test commands that already passed on exactly the code, settings and planned cases there are now, with what each printed."""
    try:
        kept = json.loads((OUTPUT_DIR / owner / PASSED_TESTS_FILE).read_text(encoding="utf-8"))
        on, commands = kept["on"], kept["commands"]
    except (OSError, ValueError, KeyError, TypeError):
        return {}
    code, requirements = verified_code(ROOT), verification_requirements(ROOT, job)
    return commands if code and requirements is not None and isinstance(commands, dict) and on == {**code, "requirements": requirements} else {}


def _record_passed_tests(owner: str, job: dict, command: str, output: str, execution: dict) -> None:
    from orchestrator import private_files
    code, requirements = verified_code(ROOT), verification_requirements(ROOT, job)
    if code and requirements is not None:
        kept = {**_passed_tests(owner, job), command: {"output": output, "execution": execution, "at": time.time()}}
        private_files.write_json(OUTPUT_DIR / owner / PASSED_TESTS_FILE, {"on": {**code, "requirements": requirements}, "commands": kept})


def evidence_owner(job: dict) -> str:
    """The job a task's evidence belongs to, or the job itself."""
    return str(job.get("task_of") or re.sub(r"_task_\d+$", "", str(job.get("job_id") or "")))


def passed_note(job: dict) -> str:
    """For an AI about to work on code whose tests just passed: which, so it doesn't run them again before changing anything."""
    passed = _passed_tests(evidence_owner(job), job)
    if not passed:
        return ""
    return ("\n### Already passed on exactly this code\n" + "".join(f"- `{command}`\n" for command in passed)
            + "Don't run these again unless you change files. Run what covers your change after you make it.\n")


def run_build_and_tests(
    job: dict, summary_file: Path, *, job_owned: bool = False, is_current: Callable[[], bool] | None = None,
) -> tuple[bool, bool]:
    """Build and run the project's tests: the main `test_command`, then the extra `test_commands` once it passes."""
    from uuid import uuid4
    from orchestrator import private_files
    owner = evidence_owner(job)
    generation = uuid4().hex if owner else None
    if generation:
        private_files.update_json(OUTPUT_DIR / owner / VERIFIED_FILE,
                                  lambda _current: {"generation": generation, "state": "running"})
    build_ok, test_ok = _build_and_tests(job, summary_file, job_owned=job_owned, is_current=is_current)
    execution = job.get("_test_execution") or {}
    # Only the project's own full tests count, or the build alone in a project with no test command.
    complete = (
        (execution.get("full_suite") or (not execution and not extract_commands()[1]))
        and not execution.get("empty_tests")
    )
    if build_ok and test_ok and complete and owner:
        record_verified(owner, ROOT, job, generation=generation)
    if build_ok and test_ok:
        from orchestrator import already_failing, machine_fit
        if owner:
            already_failing.record(OUTPUT_DIR / owner, execution.get("already_failing") or [])
        machine_fit.build_passed(OUTPUT_DIR.parent.parent)
    return build_ok, test_ok


def _build_and_tests(
    job: dict, summary_file: Path, *, job_owned: bool = False, is_current: Callable[[], bool] | None = None,
) -> tuple[bool, bool]:
    job.pop("_test_execution", None)
    job.pop("_verification_blocked", None)  # an earlier run's: a build that fails now never reaches the checks that set it
    # Where a project's own checks can leave pictures and reports for this job; the job page shows them.
    if owner := evidence_owner(job):  # a task's checks report to its job
        os.environ[OUTPUT_DIR_ENV] = str((OUTPUT_DIR / owner).resolve())
    build_ok, test_ok = run_main_build_and_tests(job, summary_file)
    if not (build_ok and test_ok):
        return build_ok, test_ok
    from test_cases import is_manual
    plan = job.get("plan") if isinstance(job.get("plan"), dict) else {}
    cases = plan.get("test_cases") if isinstance(plan.get("test_cases"), list) else []
    if not extract_commands()[1] and any(isinstance(case, dict) and not is_manual(case) and not case.get("checks") for case in cases):
        message = "Planned automated cases need a project test command or named required checks; no verification was run."
        print(f"      - {message}")
        write_text(OUTPUT_DIR / job["job_id"] / "test.log", message + "\n")
        return build_ok, False
    no_tests = (job.get("test_command_override") or "").strip().lower() in NO_TESTS_NEEDED
    return build_ok, run_extra_test_commands(job, job_owned=job_owned, is_current=is_current,
                                             required_only=no_tests and getattr(PROJECT_CONFIG, "verification_mode", "off") != "assist")


def _required_checks_missing(names: list[str], out_dir: Path) -> bool:
    """A required check with no result is a failure, never a pass: say which, where the failure views read."""
    message = "Required checks did not run: " + ", ".join(names) + ". A required check cannot be skipped or filtered out."
    print(f"      - {message}")
    write_text(out_dir / "test.log", message + "\n")
    return False


def run_extra_test_commands(
    job: dict, *, job_owned: bool = False, is_current: Callable[[], bool] | None = None, required_only: bool = False,
) -> bool:
    """Run the per-job `test_commands` (and `backend_test_command`). Blocked ones are reported and don't fail the job."""
    from orchestrator import test_commands
    from test_cases import is_manual
    commands, errors = test_commands.from_config(PROJECT_CONFIG)
    job["_extra_test_results"] = []
    job.pop("_tested_tree", None)
    job["_verification_blocked"] = []
    job["_verified_case_ids"] = []
    plan = job.get("plan") or {}
    if not isinstance(plan, dict):
        errors.append("The job's plan is malformed.")
        plan = {}
    cases = plan.get("test_cases") or []
    if not isinstance(cases, list):
        errors.append("The job's test cases are malformed.")
        cases = []
    configured = {command.name: command for command in commands}
    every_check = list(commands)  # before any filtering below: each required one must still run
    wrong_names: dict[str, list[str]] = {}  # check name -> the cases that name it, though this project can't run it for them
    name_errors = 0
    for case in cases:
        if not isinstance(case, dict):
            errors.append("The job has a malformed test case.")
            continue
        checks = case.get("checks", [])
        if not isinstance(checks, list) or not all(isinstance(name, str) and name.strip() for name in checks):
            errors.append(f"Test case {case.get('id') or case.get('title') or '?'} has malformed required checks.")
            continue
        for name in checks:
            command, mode = configured.get(name), getattr(PROJECT_CONFIG, "verification_mode", "off")
            if command and test_commands.can_prove_case(command, mode):
                continue
            which = str(case.get("id") or case.get("title") or "?")
            wrong_names.setdefault(name, []).append(which)
            name_errors += 1
            errors.append(f"Test case {which} requires '{name}' to produce a JUnit or TRX report." if command and test_commands.is_mandatory(command, mode)
                          else f"Test case {which} requires '{name}', which is not a required per-job check.")
        if checks and (is_manual(case) or not isinstance(case.get("tests"), list) or not case["tests"]
                       or not all(isinstance(test, str) and test.strip() for test in case["tests"])):
            errors.append(f"Test case {case.get('id') or case.get('title') or '?'} needs assigned automated tests for its required checks.")
    if job.get("quality_analyzers_managed"):
        commands = [command for command in commands if not command.new_violations_only]
    for error in errors:
        print(f"      - Warning: {error}")
    mode = getattr(PROJECT_CONFIG, "verification_mode", "off")
    out_dir = OUTPUT_DIR / job["job_id"]
    if errors:
        write_text(out_dir / "test.log", "\n".join(errors) + "\n")
        if name_errors == len(errors):  # the plan is wrong, not the code: an AI fix has nothing to fix
            job["_verification_blocked"] = [
                {"name": name, "kind": "setup",
                 "reason": f"{', '.join(dict.fromkeys(which))} {'requires' if len(set(which)) == 1 else 'require'} it, but it isn't one of this "
                           "project's required checks with a test report. Edit the test case to remove or replace it."}
                for name, which in wrong_names.items()]
        return False
    if required_only:
        commands = [command for command in commands if test_commands.is_mandatory(command, mode)]
    if dropped := test_commands.missing_required(every_check, [{"name": command.name} for command in commands], mode):
        return _required_checks_missing(dropped, out_dir)
    if not any(c.tier == "per-job" for c in commands):
        return True
    ran = job.get("_test_execution") or {}
    repeated = [] if ran.get("empty_tests") else [c for c in commands if test_commands.repeats(c, str(ran.get("command") or ""), mode)]
    commands = [c for c in commands if c not in repeated]
    print_phase("testing", subtext="automated checks")
    for check in repeated:
        print(f"      - {check.name}: already ran with the main tests, so it isn't run again.")
    from orchestrator import verification_candidate
    if any(c.results and test_commands.is_mandatory(c, mode) for c in commands):
        try:
            job["_tested_tree"] = verification_candidate.local_tree(ROOT)
        except verification_candidate.CandidateError:
            job["_tested_tree"] = ""
    if mode == "assist":
        from orchestrator import verification_assist

        results = verification_assist.run(
            commands, ROOT, out_dir, PROJECT_CONFIG.runtime_dir, job,
            job_owned=job_owned, is_current=is_current or (lambda: True),
        )
    elif not errors and mode == "observe":
        from orchestrator import verification

        results = verification.observe(commands, ROOT, out_dir, job["job_id"])
        verification.calibrate(OUTPUT_DIR.parent, job.get("assigned_machine") or "local", commands, results)
    else:
        results = test_commands.run_all(commands, ROOT, out_dir)
    if repeated:
        results = [test_commands.repeated_result(check) for check in repeated] + results
        test_commands.write_results(out_dir, results)
    job["_extra_test_results"] = [{"name": result.get("name"), "status": result.get("status"),
                                   **({"passed_tests": result["passed_tests"]} if result.get("passed_tests") else {})}
                                   for result in results]
    # Required checks that could not run (and nothing else failed): the environment is at fault, not the code, so the job
    # keeps its work and waits for the prerequisite rather than going to an AI fix.
    cannot_run = [{"name": result.get("name"), "reason": str(result.get("reason") or "A required resource is unavailable.")}
                  for result in results if result.get("status") == "blocked" and result.get("required")]
    job["_verification_blocked"] = cannot_run if cannot_run and not any(
        result.get("status") in ("failed", "timeout") for result in results) else []
    print("      - Automated checks:\n" + test_commands.summary(results))
    if dropped := test_commands.missing_required(every_check, results, mode):
        return _required_checks_missing(dropped, out_dir)
    missing_cases, only_commands = [], []
    by_name = {result.get("name"): result for result in results}
    for case in cases:
        if not isinstance(case, dict) or not case.get("checks"):
            continue
        passed_tests = []
        for name in case["checks"]:
            reported = (by_name.get(name) or {}).get("passed_tests")
            if isinstance(reported, list):
                passed_tests.extend(test for test in reported if isinstance(test, str))
        named = [test for test in case.get("tests") or [] if not test_commands.is_command(test)]
        if not named:  # no report can name a command, so nothing the code does would pass this
            only_commands.append(str(case.get("id") or case.get("title") or "?"))
            missing_cases.append(f"Test case {only_commands[-1]} names only commands, not the tests that prove it.")
        for test in named:
            if not test_commands.test_was_reported(test, passed_tests):
                missing_cases.append(f"Test case {case.get('id') or case.get('title') or '?'}: '{test}' was not reported as passed by its required checks.")
    if test_commands.passed(results) and not missing_cases:
        job["_verified_case_ids"] = [case["id"] for case in cases if isinstance(case, dict)
                                     and isinstance(case.get("id"), str) and case.get("checks")]
        return True
    checks_passed = test_commands.passed(results)
    if checks_passed and len(only_commands) == len(missing_cases):  # the plan is wrong, not the code: an AI fix has nothing to fix
        job["_verification_blocked"] = [
            {"name": which, "kind": "setup", "reason": "Every check passed, but this test case lists only commands. "
             "Edit it to name the tests that prove it."} for which in only_commands]
    report = test_commands.failure_report(results)
    if missing_cases:
        said = test_commands.NOT_REPORTED + "\n" if checks_passed else ""
        report = "\n\n".join(filter(None, (report, said + "\n".join(missing_cases))))
    write_text(out_dir / "test.log", report)  # what the fix step and the failure views read
    write_text(out_dir / f"test_analysis_{nice_timestamp()}.md", analyze_failure("test", report))
    return False


def _run_test_command(command: str, limit: int, automated_cases: bool) -> subprocess.CompletedProcess:
    """Run a test command, its acceptance checks as a step of their own (`test_stages`). The result is that of the whole command, with
    `stage` (the step it ended in), `counts` and `tests_note` (what the tests reported) and `failed_check` (the check that failed)."""
    from orchestrator import builder_check, test_commands, test_stages
    split = test_stages.split(command)
    if not split:
        result = run_shell(command, cwd=ROOT, check=False, capture=True, timeout=limit)
        output = f"{result.stdout}\n{result.stderr}"
        result.stage, result.failed_check, result.counts = "test", "", test_stages.counts([output])
        result.tests_note = "" if "&&" in command else test_stages.passed_note([output])  # only the last of several is counted
        return result
    ends, done = time.monotonic() + limit, []

    def run_parts(parts: list[str]) -> subprocess.CompletedProcess:
        for part in parts:
            done.append(run_shell(part, cwd=ROOT, check=False, capture=True, timeout=max(1, int(ends - time.monotonic()))))
            if done[-1].returncode != 0:
                break
        return done[-1]

    last = run_parts(split.tests)
    outputs = [f"{r.stdout}\n{r.stderr}" for r in done]
    counts, note, stage, failed = test_stages.counts(outputs), test_stages.passed_note(outputs), "test", ""
    if last.returncode == 0 and not builder_check.no_tests_ran("\n".join(outputs)) and not test_commands.main_suite_problem(counts, automated_cases):
        emit_progress("complete", stage="test", reason=note or None)
        print_phase("acceptance_checks")
        emit_progress("start", stage="acceptance")
        stage, before = "acceptance", len(done)
        last = run_parts(split.checks)
        failed = split.checks[len(done) - before - 1] if last.returncode != 0 else ""
    elif last.returncode != 0:
        print(f"      - Not run, because the tests before {'it' if len(split.checks) == 1 else 'them'} failed: {' && '.join(split.checks)}")
    result = subprocess.CompletedProcess(command, last.returncode, "\n".join(r.stdout or "" for r in done), "\n".join(r.stderr or "" for r in done))
    result.timed_out = getattr(last, "timed_out", False)
    result.stage, result.failed_check, result.counts, result.tests_note = stage, failed, counts, note
    if failed:
        result.check_output = f"{last.stdout}\n{last.stderr}"
    return result


def run_main_build_and_tests(job: dict, summary_file: Path) -> tuple[bool, bool]:
    from orchestrator import step_timings
    out_dir = OUTPUT_DIR / job["job_id"]
    out_dir.mkdir(parents=True, exist_ok=True)
    
    ts = nice_timestamp()

    likely_files = job.get("plan", {}).get("likely_files", [])
    is_infra = any("orchestrator/" in f or "scripts/" in f for f in likely_files)
    
    raw_build_cmd, raw_test_cmd = extract_commands()

    # Determine test command first to see if we should skip build
    test_cmd = raw_test_cmd
    override = job.get("test_command_override")
    if override and raw_test_cmd and (ROOT / "quality-defaults.json").is_file():
        override = None
    fell_back = False
    
    is_standalone_test = False
    if override:
        o = override.strip().lower()
        # Robust N/A check
        is_na = o in NO_TESTS_NEEDED
        
        from orchestrator import builder_check
        missing_targets = [] if is_na else builder_check.missing_test_targets(override, ROOT)
        source_only_targets = [] if (is_na or missing_targets) else builder_check.source_only_test_files(override, ROOT)
        if is_na:
            from test_cases import is_manual
            plan = job.get("plan") if isinstance(job.get("plan"), dict) else {}
            cases = plan.get("test_cases") or []
            test_cmd = raw_test_cmd if any(isinstance(case, dict) and not is_manual(case) for case in cases) else None
            if test_cmd:
                print("      - Planned automated cases require the project's tests; ignoring the no-tests override.")
        elif missing_targets:
            # The builder named a test it never wrote (or wrote elsewhere). Running it finds nothing, so run the project's own tests instead.
            print(f"      - Warning: ignoring the builder's test command, {', '.join(missing_targets)} doesn't exist. Running the project's tests instead.")
            test_cmd = raw_test_cmd
            fell_back = True
        elif source_only_targets and raw_test_cmd and override.strip() != raw_test_cmd.strip():
            # Don't let source-text substring assertions silently replace the repository's configured test suite.
            print(f"      - Warning: ignoring source-text-only test override ({', '.join(source_only_targets)}). Running the project's tests instead.")
            test_cmd = raw_test_cmd
            fell_back = True
        elif any(tok in override for tok in ("python3", "pytest", "node ", "npm ", "npx ", "sh ", "./")):
            test_cmd = override
            is_standalone_test = True
        elif "xcodebuild test" in override:
            test_cmd = override
        elif uses_configured_test_tool(override, raw_test_cmd):
            test_cmd = override
        elif "xcodebuild" in raw_test_cmd and override.startswith(("-only-testing", "-skip-testing")):
            # Traditional -only-testing override
            test_cmd = f"{raw_test_cmd} {override}"
        else:
            # If it's just some random text from the LLM, don't execute it
            print(f"      - Warning: Ignoring malformed test command override: {override}")
            test_cmd = raw_test_cmd
            fell_back = override.strip() != raw_test_cmd.strip()

    # Resolve commands locally on the worker machine
    from orchestrator import dependencies, machine_fit
    exec_cfg = machine_fit._config(ROOT)
    exec_plan = dependencies.assess_execution_commands(job, exec_cfg, raw_build_cmd, raw_test_cmd, root=ROOT)
    if not exec_plan["run_project_test"] and not is_standalone_test and not fell_back and test_cmd == raw_test_cmd:
        test_cmd = None
    build_cmd = resolve_command(raw_build_cmd)
    final_test_cmd = resolve_command(test_cmd)

    owner = evidence_owner(job)
    # Skip project build when dependency scoping determines it is not applicable (or infra standalone test on xcodebuild)
    if (not exec_plan["run_build"]) or (is_infra and is_standalone_test and "xcodebuild" in build_cmd):
        skip_reason = exec_plan["build_reason"] if not exec_plan["run_build"] else "infra task with standalone tests"
        print_phase("skipping_build", subtext=skip_reason)
        emit_progress("skip", stage="build", reason=skip_reason)
        build_ok = True
    elif _passed_builds(owner, job).get(build_cmd):
        print_phase("building")
        emit_progress("start", stage="build", build_targets_done=0, build_targets_total=1)
        print(f"      - Build already passed on exactly this code, so it isn't run again: {build_cmd}")
        build_ok = True
        emit_progress("complete", stage="build", build_targets_done=1, build_targets_total=1)
        write_text(out_dir / "build.log", "** BUILD SUCCEEDED **")
    else:
        print_phase("building")
        emit_progress("start", stage="build", build_targets_done=0, build_targets_total=1)
        # Retry loop for disk full
        max_retries = 1
        build_ok = False
        for attempt in range(max_retries + 1):
            print(f"      - Running build: {build_cmd} (Attempt {attempt + 1})")
            build_limit = command_timeout("build")
            build_started = time.monotonic()
            build_result = run_shell(build_cmd, cwd=ROOT, check=False, capture=True, timeout=build_limit)
            step_timings.record(OUTPUT_DIR.parent, job, "build", time.monotonic() - build_started,
                                ok=build_result.returncode == 0 and not getattr(build_result, "timed_out", False))

            if getattr(build_result, "timed_out", False):  # don't run a hung build a second time to capture its output
                report = timeout_report("build", build_cmd, build_limit, getattr(build_result, "stdout", "") or "")
                write_text(out_dir / "build.log", report)
                write_text(out_dir / f"build_analysis_{ts}.md", report)
                print(f"      - Build STOPPED: {timeout_note(build_limit)}")
                emit_progress("fail", stage="build", reason="ran out of time")
                return False, False

            if build_result.returncode != 0:
                stdout_str = getattr(build_result, "stdout", None) or ""
                stderr_str = getattr(build_result, "stderr", None) or ""
                if not stdout_str and not stderr_str:
                    cap_result = run_shell(build_cmd, cwd=ROOT, check=False, capture=True, timeout=build_limit)
                    stdout_str = getattr(cap_result, "stdout", "") or ""
                    stderr_str = getattr(cap_result, "stderr", "") or ""
                full_output = stdout_str + "\n" + stderr_str

                # If destination mismatch, attempt automated fallback retry
                if "xcodebuild" in build_cmd and "Unable to find a device matching the provided destination specifier" in full_output:
                    curr_dest = extract_destination_from_command(build_cmd)
                    for candidate in get_fallback_simulator_destinations(curr_dest):
                        if candidate == curr_dest: continue
                        print(f"\n\033[1;93m⚠️  Simulator destination rejected during build ({curr_dest}). Retrying with: {candidate}...\033[0m")
                        retry_cmd = command_with_destination(build_cmd, candidate)
                        retry_res = run_shell(retry_cmd, cwd=ROOT, check=False, capture=False, timeout=build_limit)
                        if retry_res.returncode == 0:
                            build_cmd = retry_cmd
                            build_ok = True
                            break
                    if build_ok:
                        write_text(out_dir / "build.log", "** BUILD SUCCEEDED ON FALLBACK DESTINATION **")
                        break

                environment_issue = detect_simulator_environment_issue(full_output) if "xcodebuild" in build_cmd else None
                if environment_issue:
                    write_text(out_dir / "environment_failure.md", environment_issue + "\n\n--- Raw output ---\n" + full_output)
                    write_text(out_dir / "build.log", full_output)
                    raise EnvironmentValidationError(environment_issue)

                if is_disk_full_error(full_output) and attempt < max_retries:
                    print("\n\033[1;93m⚠️  DISK FULL DETECTED. Attempting automated recovery...\033[0m")
                    purge_zombie_processes([job.get("assigned_machine", "local")], silent=False)
                    print("\033[1;92m✅ Cleanup complete. Retrying build...\033[0m\n")
                    continue
                if is_disk_full_error(full_output):
                    write_text(out_dir / "build.log", full_output)
                    raise DiskFullError(disk_full_message(job, "building"))
                from orchestrator import blockers
                blocker = blockers.detect(full_output)
                if blocker and blocker["kind"] in blockers.ONLY_A_PERSON:  # the computer, not the code: there is nothing to analyze
                    print(f"      - {blocker['title']}. {blocker['detail']}")
                    emit_progress("fail", stage="build", reason=blocker["title"], blocked=True)
                    write_text(out_dir / "build.log", full_output)
                    if not is_standalone_test:
                        return False, False
                    break  # these tests don't need the build, so what they show is known when the job stops
                print("      - Build FAILED. Analyzing errors...")
                emit_progress("fail", stage="build", reason="build failed")
                analysis = analyze_failure("build", full_output)
                write_text(out_dir / f"build_analysis_{ts}.md", analysis)
                write_text(out_dir / "build.log", full_output)
                return False, False
            build_ok = True
            _record_passed_build(owner, job, build_cmd)
            emit_progress("complete", stage="build", build_targets_done=1, build_targets_total=1)
            write_text(out_dir / "build.log", "** BUILD SUCCEEDED **")
            break

    if not final_test_cmd:
        print_phase("skipping_tests", subtext="no test command provided or N/A")
        emit_progress("skip", stage="test", reason="no test command provided")
        return build_ok, True

    print_phase("testing")
    emit_progress("start", stage="test")
    
    # Retry loop for disk full during test execution
    max_retries = 1
    test_ok = False
    from orchestrator import builder_check
    own_test_cmd = resolve_command(raw_test_cmd)
    full_suite = bool(own_test_cmd) and _normalize_test_command(final_test_cmd) == _normalize_test_command(own_test_cmd)
    from orchestrator import already_failing, test_commands, test_stages
    from test_cases import is_manual
    plan = job.get("plan") if isinstance(job.get("plan"), dict) else {}
    cases = plan.get("test_cases") if isinstance(plan.get("test_cases"), list) else []
    automated_cases = any(isinstance(case, dict) and not is_manual(case) for case in cases)
    junit_report = out_dir / "main_tests_junit.xml"
    junit_cmd = _vitest_junit_command(final_test_cmd, ROOT, junit_report) if full_suite else None
    if before := _lookup_passed_test(_passed_tests(owner, job), final_test_cmd):
        if not junit_cmd or (before.get("execution") or {}).get("passed_tests"):
            print(f"      - These tests already passed on exactly this code, so they aren't run again: {final_test_cmd}")
            write_text(out_dir / "test.log", before["output"])
            job["_test_execution"] = {**before["execution"], "full_suite": bool(before["execution"].get("full_suite") or full_suite)}
            emit_progress("complete", stage="test")
            return build_ok, True
    for attempt in range(max_retries + 2):  # one extra pass, for the fall back to the project's own tests below
        junit_cmd = _vitest_junit_command(final_test_cmd, ROOT, junit_report) if full_suite else None
        run_cmd = junit_cmd or final_test_cmd
        if junit_cmd:
            junit_report.unlink(missing_ok=True)
        print(f"      - Running tests: {final_test_cmd} (Attempt {attempt + 1})")
        test_limit = command_timeout("test")
        test_started = time.monotonic()
        test_result = _run_test_command(run_cmd, test_limit, automated_cases)
        stage, failed_check, counts, tests_note = test_result.stage, test_result.failed_check, test_result.counts, test_result.tests_note
        step_timings.record(OUTPUT_DIR.parent, job, "test", time.monotonic() - test_started,
                            ok=test_result.returncode == 0 and not getattr(test_result, "timed_out", False), full_suite=full_suite)
        full_test_output = test_result.stdout + "\n\nSTDERR:\n" + test_result.stderr
        header = test_stages.failure_header(failed_check, test_result.check_output, tests_note) + "\n\n" if failed_check else ""
        full_test_output = header + full_test_output
        if getattr(test_result, "timed_out", False):
            report = timeout_report("test", failed_check or final_test_cmd, test_limit, test_result.stdout)
            write_text(out_dir / f"test_{ts}.log", full_test_output)
            write_text(out_dir / "test.log", header + report + "\n\n" + full_test_output)
            write_text(out_dir / f"test_analysis_{ts}.md", report)
            print(f"      - {'Acceptance checks' if failed_check else 'Tests'} STOPPED: {timeout_note(test_limit)}")
            emit_progress("fail", stage=stage, reason="ran out of time")
            return build_ok, False
        
        # If destination mismatch, attempt automated fallback retry
        if test_result.returncode != 0 and "xcodebuild" in final_test_cmd and "Unable to find a device matching the provided destination specifier" in full_test_output:
            curr_dest = extract_destination_from_command(final_test_cmd)
            for candidate in get_fallback_simulator_destinations(curr_dest):
                if candidate == curr_dest: continue
                print(f"\n\033[1;93m⚠️  Simulator destination rejected during testing ({curr_dest}). Retrying with: {candidate}...\033[0m")
                retry_cmd = command_with_destination(final_test_cmd, candidate)
                retry_res = run_shell(retry_cmd, cwd=ROOT, check=False, capture=True, timeout=test_limit)
                full_test_output = retry_res.stdout + "\n\nSTDERR:\n" + retry_res.stderr
                if retry_res.returncode == 0:
                    test_result, counts = retry_res, test_stages.counts([full_test_output])
                    final_test_cmd = retry_cmd
                    break

        if test_result.returncode != 0 and is_disk_full_error(full_test_output) and attempt < max_retries:
            print("\n\033[1;93m⚠️  DISK FULL DETECTED during tests. Attempting automated recovery...\033[0m")
            purge_zombie_processes([job.get("assigned_machine", "local")], silent=False)
            print("\033[1;92m✅ Cleanup complete. Retrying tests...\033[0m\n")
            continue
        if test_result.returncode != 0 and is_disk_full_error(full_test_output):
            write_text(out_dir / "test.log", full_test_output)
            raise DiskFullError(disk_full_message(job, "running tests"))
        
        write_text(out_dir / f"test_{ts}.log", full_test_output)
        write_text(out_dir / "test.log", full_test_output)

        if builder_check.no_tests_ran(full_test_output) and own_test_cmd and final_test_cmd != own_test_cmd:
            print("      - The builder's test command found no tests. Running the project's own tests instead.")
            final_test_cmd = own_test_cmd
            fell_back = True
            full_suite = True
            continue

        if test_result.returncode == 0:
            if message := test_commands.main_suite_problem(counts, automated_cases):
                write_text(out_dir / "test.log", message + "\n\n" + full_test_output)
                print(f"      - {message}")
                emit_progress("fail", stage="test", reason="project tests reported failures or skips")
                return build_ok, False
            if builder_check.no_tests_ran(full_test_output):
                job["_test_execution"] = {
                    "command": final_test_cmd, "full_suite": full_suite,
                    "fell_back": fell_back, "empty_tests": True,
                }
                print("\n⚠️  No tests ran (empty test run). Cannot count zero executed tests as verified.", flush=True)
                emit_progress("fail", stage="test", reason="empty test run")
                return True, False
            main_passed: list[str] = []
            if junit_cmd and junit_report.is_file():
                from orchestrator import test_results
                parsed_main = test_results.parse_file(junit_report)
                if parsed_main and isinstance(parsed_main.get("passed_tests"), list):
                    main_passed = [n for n in parsed_main["passed_tests"] if isinstance(n, str) and n.strip()]
            job["_test_execution"] = {"command": final_test_cmd, "full_suite": full_suite,
                                      "fell_back": fell_back,
                                      **({"skipped_count": counts["skipped_count"]} if counts and counts["skipped_count"] else {}),
                                      **({"passed_tests": main_passed} if main_passed else {})}
            print("      - Tests passed." + (f" ({counts['skipped_count']} skipped, not tied to any planned case.)" if counts and counts["skipped_count"] else ""))
            _record_passed_tests(owner, job, final_test_cmd, full_test_output, job["_test_execution"])
            emit_progress("complete", stage=stage, reason=tests_note or None if stage == "test" else None)
            return build_ok, True

        if test_result.returncode != 0:
            environment_issue = detect_simulator_environment_issue(full_test_output) if "xcodebuild" in final_test_cmd else None
            if environment_issue:
                write_text(out_dir / "environment_failure.md", environment_issue + "\n\n--- Raw output ---\n" + full_test_output)
                raise EnvironmentValidationError(environment_issue)

            seconds, before, ours = time.monotonic() - test_started, [], []
            if stage == "test" and not failed_check:
                before, ours = already_failing.compare(ROOT, job, owner, OUTPUT_DIR / owner, final_test_cmd, full_test_output,
                                                       seconds=seconds, limit=test_limit, run=run_shell)
            said = already_failing.note(before)
            if before:
                print(f"      - {said}" + (" This job didn't cause that, so it isn't fixed here." if not ours else ""))
                if ours:
                    said += " Leave those alone. This job has to fix: " + ", ".join(ours[:20]) + "."
                write_text(out_dir / "test.log", said + "\n\n" + full_test_output)
            if before and not ours:
                problem = test_commands.main_suite_problem({**counts, "failed_count": 0} if counts else None, automated_cases)
                if not problem:
                    job["_test_execution"] = {"command": final_test_cmd, "full_suite": full_suite, "fell_back": fell_back,
                                              "already_failing": before}
                    emit_progress("complete", stage="test", reason=said)
                    return build_ok, True
                write_text(out_dir / "test.log", f"{problem}\n\n{said}\n\n{full_test_output}")

            print("\n\033[1;91m" + "!"*60)
            print(f"  ❌  {'ACCEPTANCE CHECK' if failed_check else 'TESTS'} FAILED. Analyzing failures...  ❌")
            print("!"*60 + "\033[0m\n")
            emit_progress("fail", stage=stage, reason=test_stages.failure_reason(failed_check, test_result.check_output) if failed_check else "tests failed")
            
            # ... (rest of the failure analysis)
        
        # Extract specific failures for immediate console visibility
        failures = []
        for line in test_result.stdout.splitlines():
            if "Test case" in line and "failed" in line:
                failures.append(line.strip())
            elif "Test suite" in line and "failed" in line:
                failures.append(line.strip())
        
        if failures:
            print("\n--- Failure Summary ---")
            for f in failures[:10]: # Don't flood the console if many failed
                print(f"  {f}")
            if len(failures) > 10:
                print(f"  ... and {len(failures) - 10} more")
            print("-----------------------\n")

        if builder_check.no_tests_ran(full_test_output):
            # A test-setup problem, not a code failure: say so directly instead of asking a model to guess from an empty run.
            analysis = (f"## No tests ran\n\nThe test command `{final_test_cmd}` found no tests to run, so nothing was checked. "
                        "This is a problem with which tests were selected, not with the code: the named test files don't exist, "
                        "or the discovery path or pattern matches nothing. Fix the test command (Settings, or the job's test selection), or create the tests.")
        else:
            analysis = analyze_failure("test", full_test_output)
        
        print(f"--- AI Analysis Summary ---")
        # Print first few lines of analysis to provide immediate context
        print("\n".join(analysis.splitlines()[:15]))
        print("... (Full analysis in test_analysis.md)")
        print("---------------------------\n")

        # Extract xcresult summary
        xc_summary = extract_xcresult_summary(test_result.stdout) if "xcodebuild" in final_test_cmd else None
        if xc_summary:
            write_text(out_dir / f"test_results_{ts}.txt", xc_summary)

        write_text(out_dir / f"test_analysis_{ts}.md", analysis)
        
        # Capture system logs on failure
        if "xcodebuild" in final_test_cmd:
            capture_system_logs(out_dir / f"system_{ts}.log")
        
        return True, False

    print("      - Tests passed.")
    return True, True
