"""Extra test commands that run after a job's main tests pass.

`test_command` stays the project's main test run. `test_commands` in `.orchestrator/project.json` adds more, for a
project whose tests live in several places (a game's protocol library, its server, its client):

    "test_commands": [
      {"name": "protocol", "command": "dotnet test tests/Daoc.Protocol.Tests -c Release", "timeout": 600},
      {"name": "server", "command": "python3 tools/test-profile-server.py --skip-baseline", "tier": "manual",
       "requires": ["docker", "container:daoc-two-faction-server", "path:.local/staging"]}
    ]

Each entry: `name` (unique), `command`, optional `cwd` (inside the project, default "."), `timeout` in seconds
(default 30 minutes), `retries` (default 0: a command that passes after failing is reported as flaky), `tier`,
`requires`, `required` (default false) and `results` (a TRX or JUnit file, or a glob inside the project). Only the
"per-job" tier runs with a job. An optional blocked command is advisory; a required command must run and pass, including
when the builder selects no tests. Required reports must be current and cannot contain failed or skipped tests,
except tests the entry lists in `optional_skips` (full test or suite names, as an assigned test is named; the report
must name its skipped tests). A required check that only skipped has verified nothing and fails.
`requires` entries: `docker` (the daemon answers), `container:<name>` (a Docker container that is running),
`command:<name>` (on PATH), `path:<file or folder in the project>`, `env:<NAME>` (set and not empty).

`backend_test_command` is the same thing for one command, named "backend".

Pure helpers with injected effects so they can be tested without Docker or a real shell; the pipeline in
scripts/run_build_and_tests.py supplies the project root and output folder.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from orchestrator import repo_paths, test_results

TIERS = ("per-job", "nightly", "manual")
DEFAULT_TIMEOUT = 30 * 60
MAX_PARALLEL_CHECKS = 8  # checks that may be split between this computer and its helpers
TIMEOUT_EXIT_CODE = 124  # what `timeout(1)` uses
KILL_GRACE_SECONDS = 10
REQUIREMENT_KINDS = ("docker", "container", "command", "path", "env", "device")


@dataclass(frozen=True)
class ExtraTestCommand:
    name: str
    command: str
    cwd: str = "."
    timeout: int = DEFAULT_TIMEOUT
    retries: int = 0
    tier: str = "per-job"
    requires: tuple[str, ...] = ()
    results: str = ""
    parallel_verify: bool = False
    new_violations_only: bool = False
    required: bool = False
    optional_skips: tuple[str, ...] = ()


def _requirement_error(requirement: str) -> str | None:
    kind, _, value = requirement.partition(":")
    if kind not in REQUIREMENT_KINDS:
        return f'unknown requirement "{requirement}" (use docker, container:<name>, command:<name>, path:<path>, env:<NAME> or device:ios)'
    if kind == "docker" and value:
        return 'requirement "docker" takes no value'
    if kind != "docker" and not value:
        return f'requirement "{requirement}" needs a value, like {kind}:<value>'
    if kind == "device" and value not in ("ios",):
        return f'requirement "{requirement}" must be device:ios'
    return None


def parse_requires(raw: Any, label: str = "requires") -> tuple[tuple[str, ...], list[str]]:
    """Validate a `requires` list from `project.json` or a `test_commands` entry."""
    if raw in (None, [], ()):
        return (), []
    if not isinstance(raw, list) or not all(isinstance(r, str) for r in raw):
        return (), [f"{label}: must be a list of strings."]
    errors = [f"{label}: {err}." for r in raw if (err := _requirement_error(r))]
    return (() if errors else tuple(raw)), errors


def parse(raw: Any, root: Path | None = None) -> tuple[list[ExtraTestCommand], list[str]]:
    """The commands in a `test_commands` value, and what is wrong with it. Entries with errors are left out."""
    if raw in (None, [], ()):
        return [], []
    if not isinstance(raw, (list, tuple)):
        return [], ["test_commands must be a list."]
    commands: list[ExtraTestCommand] = []
    errors: list[str] = []
    names: set[str] = set()
    for index, entry in enumerate(raw, 1):
        label = f"test_commands[{index}]"
        if not isinstance(entry, dict):
            errors.append(f"{label} must be an object.")
            continue
        name = str(entry.get("name") or "").strip()
        command = str(entry.get("command") or "").strip()
        label = f'test_commands "{name}"' if name else label
        problems: list[str] = []
        if not name:
            problems.append("needs a name")
        elif not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name):
            problems.append("name may only use letters, digits, '.', '_' and '-'")
        elif name in names:
            problems.append("name is used twice")
        if not command:
            problems.append("needs a command")
        cwd = str(entry.get("cwd") or ".")
        if root is not None and not _inside(root, cwd):
            problems.append(f'cwd "{cwd}" is outside the project')
        timeout, retries = entry.get("timeout", DEFAULT_TIMEOUT), entry.get("retries", 0)
        if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0:
            problems.append("timeout must be a whole number of seconds above 0")
        if isinstance(retries, bool) or not isinstance(retries, int) or not 0 <= retries <= 5:
            problems.append("retries must be a whole number from 0 to 5")
        tier = str(entry.get("tier") or "per-job")
        if tier not in TIERS:
            problems.append(f'tier must be one of {", ".join(TIERS)}')
        parallel_verify = entry.get("parallel_verify", False)
        if not isinstance(parallel_verify, bool):
            problems.append("parallel_verify must be true or false")
        elif parallel_verify and tier != "per-job":
            problems.append("parallel_verify requires the per-job tier")
        new_violations_only = entry.get("new_violations_only", False)
        if not isinstance(new_violations_only, bool):
            problems.append("new_violations_only must be true or false")
        required = entry.get("required", False)
        if not isinstance(required, bool):
            problems.append("required must be true or false")
        elif required and tier != "per-job":
            problems.append("required checks must use the per-job tier")
        if required is True and new_violations_only is True:
            problems.append("required checks cannot ignore existing violations")
        optional_skips = entry.get("optional_skips") or []
        if not isinstance(optional_skips, list) or not all(isinstance(t, str) and t.strip() for t in optional_skips):
            problems.append("optional_skips must be a list of test names")
            optional_skips = []
        elif optional_skips and not (entry.get("results") or ""):
            problems.append("optional_skips needs results (a TRX or JUnit report names the skipped tests)")
        requires = entry.get("requires") or []
        if not isinstance(requires, list) or not all(isinstance(r, str) for r in requires):
            problems.append("requires must be a list of strings")
            requires = []
        problems += [error for r in requires if (error := _requirement_error(r))]
        results = entry.get("results") or ""
        if not isinstance(results, str):
            problems.append("results must be a path or glob of TRX/JUnit files")
            results = ""
        elif results and (Path(results).is_absolute() or ".." in Path(results).parts):
            problems.append(f'results "{results}" must be inside the project')
        if problems:
            errors += [f"{label}: {problem}." for problem in problems]
            continue
        names.add(name)
        commands.append(ExtraTestCommand(name, command, cwd, timeout, retries, tier, tuple(requires), results, parallel_verify, new_violations_only, required,
                                      tuple(t.strip() for t in optional_skips)))
    return commands, errors


def from_config(config: Any) -> tuple[list[ExtraTestCommand], list[str]]:
    """Everything the project configures beyond `test_command`: `test_commands`, then `backend_test_command`."""
    root = getattr(config, "root", None)
    commands, errors = parse(getattr(config, "test_commands", None), root)
    if isinstance(root, Path) and (root / "quality-defaults.json").exists():
        from orchestrator import app_quality
        try:
            entries = app_quality.checks(root, getattr(config, "test_command", None) or "")
            extra, issues = parse(entries, root)
            errors.extend(issues)
            for check in extra:
                if any(c.name == check.name for c in commands):
                    errors.append(f"{check.name} is reserved for automatic app checks")
                elif not any(c.command == check.command and c.cwd == "." and is_mandatory(c) for c in commands):
                    commands.append(check)
        except (ValueError, OSError) as exc:
            errors.append(f"Cannot load quality-defaults.json ({exc})")
    backend = (getattr(config, "backend_test_command", None) or "").strip()
    if backend:
        if any(c.name == "backend" for c in commands):
            errors.append('backend_test_command is also a test_commands entry named "backend"; rename the entry.')
        else:
            commands.append(ExtraTestCommand("backend", backend))
    mode = getattr(config, "verification_mode", "off")
    if mode not in ("off", "observe", "assist"):
        errors.append("verification_mode must be off, observe or assist.")
    elif mode != "off":
        per_job = [c for c in commands if c.tier == "per-job"]
        indices = [i for i, c in enumerate(per_job) if c.parallel_verify]
        if len(indices) < 2 or len(indices) > MAX_PARALLEL_CHECKS or indices != list(range(indices[0], indices[0] + len(indices))):
            errors.append(f"verification_mode {mode} requires two to {MAX_PARALLEL_CHECKS} adjacent per-job commands with parallel_verify enabled.")
        elif any(per_job[i].command == (getattr(config, "test_command", None) or "").strip() for i in indices):
            errors.append("A parallel_verify command duplicates the main test_command.")
    return commands, errors


def setup_fingerprint(config: Any) -> str:
    """What a job's verification had to satisfy, as the project configures it: the build and test commands, the
    verification mode and every per-job check (with its `required` flag). Recorded with a job's passing evidence and
    compared when the job is completed, so evidence gathered under an older setup cannot complete a job whose setup
    has since changed (a check added, made required or edited)."""
    import hashlib
    from dataclasses import asdict
    commands, errors = from_config(config)
    what = {
        "build": (getattr(config, "build_command", None) or "").strip(),
        "test": (getattr(config, "test_command", None) or "").strip(),
        "mode": getattr(config, "verification_mode", "off"),
        "checks": [{**asdict(command), "requires": list(command.requires)} for command in commands if command.tier == "per-job"],
        "errors": errors,
    }
    return hashlib.sha256(json.dumps(what, sort_keys=True).encode()).hexdigest()[:16]


def is_mandatory(check: Any, mode: str = "off") -> bool:
    """The one rule for whether a per-job check must pass before a job can be verified or completed: it is `required`, or
    verification mode is "assist" and it is one of the split (`parallel_verify`) checks. `check` is an ExtraTestCommand or
    its dict form in recorded requirements. Selecting, running, recording, reusing and completing all ask this."""
    get = check.get if isinstance(check, dict) else lambda key, default=None: getattr(check, key, default)
    if get("tier", "per-job") != "per-job":
        return False
    return bool(get("required")) or (mode == "assist" and bool(get("parallel_verify")))


def mandatory_names(checks: Any, mode: str = "off") -> set[str]:
    """Names of the mandatory checks among `checks` (commands or their dict form)."""
    names = ((check.get("name") if isinstance(check, dict) else getattr(check, "name", None), check) for check in checks)
    return {name for name, check in names if isinstance(name, str) and is_mandatory(check, mode)}


def mandatory_for(config: Any) -> tuple[list[str], list[str]]:
    """The mandatory per-job check names under `config` and any problems reading its configuration. A configuration that
    can't be read mandates nothing it can name, so callers must treat the problems as "cannot verify"."""
    commands, errors = from_config(config)
    return sorted(mandatory_names(commands, getattr(config, "verification_mode", "off"))), errors


def can_prove_case(check: Any, mode: str = "off") -> bool:
    """The one rule for whether a planned test case may name `check` in its `checks`: it must run with every job, and it must
    say which tests passed (a JUnit or TRX report). Planning, saving a plan and running the checks all ask this."""
    return is_mandatory(check, mode) and bool(getattr(check, "results", None))


def case_check_names(config: Any) -> tuple[list[str], list[str]]:
    """The names a test case may use in `checks` under `config`, and any problems reading its configuration. With problems,
    the names can't be relied on to tell a wrong name from a right one."""
    commands, errors = from_config(config)
    mode = getattr(config, "verification_mode", "off")
    return sorted(command.name for command in commands if can_prove_case(command, mode)), errors


def repeats(check: ExtraTestCommand, main_command: str, mode: str = "off") -> bool:
    """Whether the main test command already runs exactly this check, so running it again after the main tests pass would only repeat
    them. A mandatory check is never a repeat: it has to produce its own result."""
    from orchestrator import test_stages
    return (check.tier == "per-job" and check.cwd == "." and not is_mandatory(check, mode)
            and " ".join(check.command.split()) in test_stages.plain_commands(main_command))


def missing_required(commands: list[ExtraTestCommand], results: list[dict[str, Any]], mode: str = "off") -> list[str]:
    """The mandatory per-job checks of `commands` that have no result: a check that was filtered out before it ran
    must fail the job, never pass it by absence."""
    reported = {result.get("name") for result in results}
    return [name for name in sorted(mandatory_names(commands, mode)) if name not in reported]


def _inside(root: Path, cwd: str) -> bool:
    try:
        return (root / cwd).resolve().is_relative_to(root.resolve())
    except (OSError, ValueError):
        return False


def docker_ready() -> bool:
    """Whether a Docker daemon answers (installed but not running is the usual reason it doesn't)."""
    if not shutil.which("docker"):
        return False
    try:
        return subprocess.run(["docker", "info"], capture_output=True, timeout=15, check=False).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def container_running(name: str) -> bool:
    """Whether a Docker container with this name is running."""
    if not shutil.which("docker"):
        return False
    try:
        done = subprocess.run(["docker", "inspect", "--format", "{{.State.Running}}", name],
                              capture_output=True, text=True, timeout=15, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0 and done.stdout.strip() == "true"


def ios_device_connected() -> bool:
    """Whether a physical iOS device (not Simulator, not offline) is connected to this Mac."""
    if not shutil.which("xcrun"):
        return False
    try:
        res = subprocess.run(["xcrun", "xctrace", "list", "devices"], capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    if res.returncode != 0:
        return False
    in_devices = False
    for line in res.stdout.splitlines():
        stripped = line.strip()
        if stripped.startswith("== Devices =="):
            in_devices = True
            continue
        if stripped.startswith("=="):
            in_devices = False
            continue
        if in_devices and stripped and "Mac" not in stripped and "Simulator" not in stripped:
            return True
    return False


def unmet_requirements(requires: tuple[str, ...] | list[str], root: Path, *,
                       which: Callable[[str], str | None] = shutil.which,
                       docker: Callable[[], bool] = docker_ready,
                       container: Callable[[str], bool] = container_running,
                       device: Callable[[], bool] = ios_device_connected,
                       environ: dict[str, str] | None = None) -> list[str]:
    """What is missing, in words a person can act on. Empty when the command can run."""
    environ = os.environ if environ is None else environ
    missing: list[str] = []
    for requirement in requires:
        kind, _, value = requirement.partition(":")
        if kind == "docker" and not docker():
            missing.append("Docker isn't running (start Docker Desktop)")
        elif kind == "container" and not container(value):
            missing.append(f"the {value} container isn't running (start the server it belongs to)")
        elif kind == "command" and not which(value):
            missing.append(f"{value} isn't installed or isn't on PATH")
        elif kind == "path" and not (root / value).exists():
            missing.append(f"{value} doesn't exist (a local file this test needs)")
        elif kind == "env" and not environ.get(value):
            missing.append(f"{value} isn't set")
        elif kind == "device" and value == "ios" and not device():
            missing.append("no physical iOS device is connected and unlocked")
    return missing


def execute(command: str, cwd: Path, timeout: int, *, env: dict[str, str] | None = None) -> tuple[int, str, bool]:
    """Run a shell command, output and errors together. On timeout the whole process group gets SIGTERM, then
    SIGKILL after a grace period, so a test runner's children (Unity, dotnet, docker clients) don't linger."""
    process = subprocess.Popen(command, cwd=str(cwd), shell=True, executable="/bin/bash", stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, text=True, errors="replace", start_new_session=True, env=env)
    try:
        output, _ = process.communicate(timeout=timeout)
        return process.returncode, output or "", False
    except subprocess.TimeoutExpired:
        for sig, wait in ((signal.SIGTERM, KILL_GRACE_SECONDS), (signal.SIGKILL, None)):
            try:
                os.killpg(process.pid, sig)
            except ProcessLookupError:
                break
            try:
                output, _ = process.communicate(timeout=wait)
                break
            except subprocess.TimeoutExpired:
                continue
        else:
            output = ""
        return TIMEOUT_EXIT_CODE, output or "", True


def remote_machine_for_requirements(requires: tuple[str, ...] | list[str], root: Path, *,
                                    machines: list[dict[str, Any]] | None = None,
                                    shell_factory: Callable[[Path, dict[str, Any]], Any] | None = None) -> tuple[str, Any] | None:
    """Find an available SSH machine where container/docker requirements are met when they are missing locally."""
    import shlex
    if not any(r.startswith(("container:", "docker")) for r in requires):
        return None
    from orchestrator import project_config, servers
    if machines is None:
        try:
            raw = json.loads((project_config.runtime_dir(root) / "config" / "machines.json").read_text(encoding="utf-8"))
            machines = raw.get("machines", []) if isinstance(raw, dict) else []
        except (OSError, ValueError):
            return None
    factory = shell_factory or servers.shell_for
    for m in machines:
        if not (isinstance(m, dict) and m.get("execution_mode") == "ssh" and m.get("ssh_target") and m.get("repo_path") and m.get("name")):
            continue
        shell = factory(root, m)
        if not servers.docker_ready(shell):
            continue
        ok = True
        for req in requires:
            kind, _, value = req.partition(":")
            if kind == "container":
                code, out, timed_out = shell.run(f"docker inspect --format '{{{{.State.Running}}}}' {shlex.quote(value)}", ".", 10)
                if timed_out or code != 0 or out.strip() != "true":
                    ok = False
                    break
            elif kind == "command":
                code, _, timed_out = shell.run(f"command -v {shlex.quote(value)} >/dev/null 2>&1", ".", 10)
                if timed_out or code != 0:
                    ok = False
                    break
        if ok:
            return str(m["name"]), shell
    return None


_DIAG_FILE_RE = re.compile(
    r"(?:^|[\s'\"(])([A-Za-z0-9_./-]+\.(?:py|js|jsx|mjs|cjs|ts|tsx|swift|cs|go|rs|java|kt|css|scss|html))(?::\d+|\(\d+,\d+\)|\b)",
    re.MULTILINE,
)


def _changed_files(root: Path) -> set[str]:
    changed: set[str] = set()
    for args in (["git", "diff", "--name-only", "HEAD"], ["git", "ls-files", "--others", "--exclude-standard"]):
        try:
            done = subprocess.run(args, cwd=str(root), capture_output=True, text=True, timeout=10, check=False)
            if done.returncode == 0:
                changed.update(repo_paths.clean(line) for line in done.stdout.splitlines() if line.strip())
        except (OSError, subprocess.SubprocessError):
            pass
    return changed


def has_new_violations(output: str, changed_files: set[str], root: Path | None = None) -> bool:
    """True if output mentions violations in any changed file (or has no file-scoped diagnostics)."""
    if not changed_files:
        return True
    normalized_changed = {repo_paths.clean(p) for p in changed_files}
    found_paths: set[str] = set()
    for match in _DIAG_FILE_RE.finditer(output or ""):
        candidate = repo_paths.clean(match.group(1))
        if root is not None and not (root / candidate).exists() and candidate not in normalized_changed:
            continue
        found_paths.add(candidate)
    if not found_paths:
        return True
    return bool(found_paths & normalized_changed)


def run_one(extra: ExtraTestCommand, root: Path, *, run: Callable[[str, Path, int], tuple[int, str, bool]] = execute,
            requirements: Callable[[tuple[str, ...], Path], list[str]] | None = None,
            clock: Callable[[], float] = time.monotonic,
            remote_finder: Callable[[tuple[str, ...], Path], tuple[str, Any] | None] | None = None,
            changed_files: set[str] | None = None, required: bool = False) -> dict[str, Any]:
    """One command's result: status "passed", "failed", "timeout" or "blocked", with its output (the last attempt's)."""
    mandatory = extra.required or required
    result: dict[str, Any] = {"name": extra.name, "command": extra.command, "tier": extra.tier, "required": mandatory, "attempts": 0,
                              "flaky": False, "seconds": 0.0, "output": ""}
    missing = (requirements or (lambda r, p: unmet_requirements(r, p)))(extra.requires, root)
    remote: tuple[str, Any] | None = None
    if missing and all(r.startswith(("container:", "docker")) for r in extra.requires):
        if remote_finder is not None or (run is execute and requirements is None):
            finder = remote_finder or remote_machine_for_requirements
            remote = finder(extra.requires, root)
            if remote is not None:
                missing = []
                result["machine"] = remote[0]
    if missing:
        return {**result, "status": "blocked", "reason": "; ".join(missing)}
    started = clock()
    status, failed_before = "failed", False
    before_results = None
    for attempt in range(1, extra.retries + 2):
        before_results = test_results.result_snapshot(root, extra.results) if mandatory and extra.results else None
        if remote is not None:
            code, output, timed_out = remote[1].run(extra.command, str(extra.cwd), extra.timeout)
            output = f"[ran on {remote[0]}]\n{output}" if output else f"[ran on {remote[0]}]"
        else:
            code, output, timed_out = run(extra.command, root / extra.cwd, extra.timeout)
        result.update(attempts=attempt, output=output, exit_code=code)
        if timed_out:
            status = "timeout"
        elif code == 0:
            status, result["flaky"] = "passed", failed_before
            break
        else:
            if extra.new_violations_only and not timed_out:
                touched = _changed_files(root) if changed_files is None else changed_files
                if touched and not has_new_violations(output, touched, root):
                    status = "passed"
                    result["output"] = "[no newly introduced violations; existing debt in untouched files ignored]\n" + output
                    break
            status = "failed"
        failed_before = True
    result.update(status=status, seconds=round(clock() - started, 1))
    counts = test_results.read_results(root, extra.results, previous=before_results) if extra.results else None
    if not (mandatory and extra.results):
        counts = counts or test_results.parse_dotnet_output(result["output"]) or test_results.parse_python_output(result["output"])
    if counts:
        result["tests"] = {k: counts[k] for k in ("total_run", "passed_count", "failed_count", "skipped_count")}
        result["failing_tests"] = counts["failing_tests"]
        if mandatory and "passed_tests" in counts:
            result["passed_tests"] = counts["passed_tests"]
        if mandatory and "skipped_tests" in counts:
            result["skipped_tests"] = counts["skipped_tests"]
        if mandatory and (counts["failed_count"] or not counts["total_run"]):
            result.update(status="failed", reason="Required test results include failures, skipped tests or no executed tests.")
        elif mandatory and (mandatory_skips := unexplained_skips(counts, extra.optional_skips)):
            result.update(status="failed", reason="Required test results include skipped tests"
                          + (f": {', '.join(mandatory_skips[:5])}" if isinstance(mandatory_skips, list) else "") + ".")
        elif mandatory and counts["skipped_count"] and not counts["passed_count"]:
            result.update(status="failed", reason="Required test results include no passed tests, only skipped ones.")
    elif mandatory and extra.results and result["status"] == "passed":
        result.update(status="failed", reason="Current required test results were not found or could not be read.")
    if status == "timeout":
        result["reason"] = f"stopped after {extra.timeout}s"
    return result


def run_all(commands: list[ExtraTestCommand], root: Path, out_dir: Path, *, tier: str = "per-job",
            run_command: Callable[..., dict[str, Any]] = run_one,
            finalize: Callable[[list[dict[str, Any]]], None] | None = None) -> list[dict[str, Any]]:
    """Run the commands of one tier in order, write a log per command and `test_commands.json`, and return the
    results. A failure doesn't stop the rest: every command reports."""
    out_dir.mkdir(parents=True, exist_ok=True)
    results = []
    for extra in (c for c in commands if c.tier == tier):
        result = run_command(extra, root)
        result["required"] = bool(extra.required or result.get("required"))
        log = out_dir / f"test_{extra.name}.log"
        log.write_text(result["output"] or result.get("reason", ""), encoding="utf-8")
        result["log"] = log.name
        results.append(result)
    if finalize is not None:
        finalize(results)
    write_results(out_dir, results)
    return results


def write_results(out_dir: Path, results: list[dict[str, Any]]) -> None:
    """`test_commands.json`: what the job's page and the Tests page read. The output stays in each check's own log."""
    from orchestrator import private_files
    private_files.write_json(out_dir / "test_commands.json", [{k: v for k, v in r.items() if k != "output"} for r in results])


def repeated_result(check: ExtraTestCommand) -> dict[str, Any]:
    """The result of a check the main tests just ran and passed."""
    return {"name": check.name, "command": check.command, "tier": check.tier, "required": False, "attempts": 0, "flaky": False, "seconds": 0.0,
            "status": "passed", "reason": "Ran with the main tests.", "output": ""}


def unexplained_skips(counts: dict[str, Any], optional: tuple[str, ...] | list[str]) -> list[str] | bool:
    """What a required check may not skip: the skipped tests no `optional_skips` entry covers (their names), or True when
    the report skipped tests it did not name (so none can be judged optional). Empty when every skip is declared optional."""
    if not counts.get("skipped_count"):
        return []
    names = counts.get("skipped_tests")
    if not isinstance(names, list) or len(names) != counts["skipped_count"]:
        return True
    return [name for name in names if not any(test_was_reported(pattern, [name]) for pattern in optional)]


MAIN_SUITE_LIMIT = ("The project's test output counts its tests but doesn't name them, so a skipped test can't be shown to be "
                    "optional. To allow a skip, run those tests as a required check that writes a JUnit or TRX report and "
                    "list the test in its optional_skips.")


def main_suite_problem(counts: dict[str, Any] | None, automated_cases: bool) -> str | None:
    """Why the project's own full test run (its `test_command`, judged by the counts in its output) doesn't verify the job,
    or None. The same rules as a required check, with what its output can show: failures fail it; a run that only skipped
    tests verified nothing; and when planned automated cases depend on the run, any skip fails it, because it can't be shown
    that the skipped tests aren't theirs. Skips elsewhere are allowed but stay in the record (`skipped_count`)."""
    if not counts:
        return None
    if automated_cases and counts["failed_count"]:
        return "Planned automated cases are not verified: the project test run reported failures or skipped tests."
    if not counts["skipped_count"]:
        return None
    if automated_cases:
        return "Planned automated cases are not verified: the project test run reported failures or skipped tests. " + MAIN_SUITE_LIMIT
    if not counts["passed_count"]:
        return "The project's test run skipped every test, so nothing was verified. " + MAIN_SUITE_LIMIT
    return None


def passed(results: list[dict[str, Any]]) -> bool:
    """Ordinary blocked checks are advisory. Required checks must pass."""
    return all(r["status"] == "passed" or (r["status"] == "blocked" and not r.get("required")) for r in results)


# How `test.log` starts when nothing failed but planned tests are missing from the reports (job_problem says it on the job).
NOT_REPORTED = "Every check passed, but the plan names tests that aren't in the results."
_COMMAND = re.compile(r"\s*(?:(?:npm|pnpm|yarn|bun) (?:run|test|exec)\b|npx \S|(?:\./)?node_modules/\.bin/|python3? -m |pytest\s+\S"
                      r"|(?:go|cargo|swift|dotnet|flutter) test(?:\s+[-./]|\s*$)|xcodebuild |\./gradlew )")
_TEST_FILE = re.compile(r"(?:[\w.@-]+/)+([\w.@-]+\.(?:test|spec)\.[cm]?[jt]sx?\b.*)", re.S)


def is_command(reference: str) -> bool:
    """Whether a case's assigned "test" is a command line (`npm run test:e2e`). No report names one, so it proves nothing."""
    return bool(_COMMAND.match(reference))


def test_was_reported(reference: str, passed_tests: list[str]) -> bool:
    """Match an assigned test or suite against a structured report without substring guesses. A JavaScript test named with its
    file's folders also matches a report that leaves them out (Playwright names files from its own test folder)."""
    def parts(value: str) -> list[str]:
        value = re.sub(r"(?:\([^()]*\)|\[[^\[\]]*\])$", "", value)
        return [part.lower() for part in re.findall(r"[A-Za-z0-9_]+", value)]
    wanted = parts(reference)
    if not wanted:
        return False
    if len(wanted) == 1 and wanted[0].startswith("test") and not wanted[0].endswith(("tests", "suite", "spec")):
        return False  # a bare method name could belong to an unrelated suite
    in_file = _TEST_FILE.fullmatch(reference.strip())
    without_folders = parts(in_file[1]) if in_file else None
    for name in passed_tests:
        actual = parts(name) if isinstance(name, str) else []
        if actual[-len(wanted):] == wanted or (actual and actual == without_folders):
            return True
        if wanted[-1].endswith(("tests", "test", "suite", "spec")) and any(
                actual[index:index + len(wanted)] == wanted for index in range(max(0, len(actual) - len(wanted)))):
            return True
    return False


def summary(results: list[dict[str, Any]]) -> str:
    lines = []
    for r in results:
        detail = {"passed": f'passed in {r["seconds"]}s' + (f' (flaky: {r["attempts"]} attempts)' if r["flaky"] else ""),
                  "failed": f'FAILED (exit {r.get("exit_code")}) in {r["seconds"]}s',
                  "timeout": f'TIMED OUT, {r.get("reason", "")}',
                  "blocked": f'blocked: {r.get("reason", "")}'}[r["status"]]
        tests = r.get("tests")
        if tests:
            detail += f' ({tests["total_run"]} tests, {tests["failed_count"]} failed, {tests["skipped_count"]} skipped)'
        label = f'{r["name"]} (required)' if r.get("required") else r["name"]
        lines.append(f'  {label}: {detail}')
    return "\n".join(lines)


def failure_report(results: list[dict[str, Any]], tail_lines: int = 200) -> str:
    """What went wrong, for `test.log` and the failure analysis: each failed command and the end of its output."""
    parts = []
    for r in results:
        if r["status"] in ("failed", "timeout"):
            tail = "\n".join((r["output"] or "").splitlines()[-tail_lines:])
            parts.append(f'=== {r["name"]} ({r["status"]}): {r["command"]}\n{r.get("reason", "")}\n{tail}')
        elif r["status"] == "blocked" and r.get("required"):
            parts.append(f'=== {r["name"]} (required check unavailable)\n{r.get("reason", "")}')
    return "\n\n".join(parts)


# ---------------------------------------------------------------------------------------------- for the web UI

LAST_RESULT_FIELDS = ("status", "seconds", "reason", "flaky", "attempts", "exit_code", "tests", "failing_tests", "log")
RESULT_FILES_SCANNED = 60


def latest_results(runtime_dir: Path) -> dict[str, dict[str, Any]]:
    """The newest result of each command, from jobs' `test_commands.json` and `run-tests` runs. `at` is when it was
    written and `job` the job it ran for (empty for a run by hand)."""
    output = runtime_dir / "output"
    files = []
    for pattern in ("*/test_commands.json", "manual-tests/*/test_commands.json"):
        files += list(output.glob(pattern)) if output.is_dir() else []
    newest: dict[str, dict[str, Any]] = {}
    try:
        files.sort(key=lambda f: f.stat().st_mtime, reverse=True)
    except OSError:
        return {}
    for path in files[:RESULT_FILES_SCANNED]:
        try:
            rows = json.loads(path.read_text(encoding="utf-8"))
            at = path.stat().st_mtime
        except (OSError, json.JSONDecodeError):
            continue
        folder = path.parent
        job = "" if folder.parent.name == "manual-tests" else folder.name
        for row in rows if isinstance(rows, list) else []:
            name = row.get("name") if isinstance(row, dict) else None
            if isinstance(name, str) and name not in newest:
                newest[name] = {**{k: row[k] for k in LAST_RESULT_FIELDS if k in row}, "at": at, "job": job}
    return newest


def view(config: Any, results: dict[str, dict[str, Any]] | None = None, *,
         requirements: Callable[[tuple[str, ...], Path], list[str]] | None = None) -> list[dict[str, Any]]:
    """What the Tests page shows for each configured command: its settings, what is missing right now, its latest result.
    `editable` is False for `backend_test_command`, which lives in project.json under its own key."""
    root = Path(getattr(config, "root", "."))
    check = requirements or (lambda r, p: unmet_requirements(r, p))
    commands, _ = from_config(config)
    main, mode = getattr(config, "test_command", None) or "", getattr(config, "verification_mode", "off")
    backend = (getattr(config, "backend_test_command", None) or "").strip()
    rows = []
    for c in commands:
        words = re.sub(r"[-_.]+", " ", c.name).strip()
        rows.append({"name": c.name, "title": words[:1].upper() + words[1:], "in_main": repeats(c, main, mode), "command": c.command, "cwd": c.cwd, "timeout": c.timeout, "retries": c.retries,
                     "tier": c.tier, "requires": list(c.requires), "results": c.results, "parallel_verify": c.parallel_verify, "required": c.required,
                     "optional_skips": list(c.optional_skips),
                     "unmet": check(c.requires, root) if c.requires else [],
                     "editable": not (backend and c.name == "backend" and c.command == backend),
                     "last": (results or {}).get(c.name)})
    return rows


def entry_from_form(body: dict[str, Any]) -> dict[str, Any]:
    """A `test_commands` entry from the web form: text fields, with defaults left out so project.json stays tidy."""
    def text(key: str) -> str:
        return str(body.get(key) or "").strip()

    def whole(key: str, default: int) -> Any:
        raw = text(key)
        if not raw:
            return default
        return int(raw) if re.fullmatch(r"\d+", raw) else raw  # a bad value is reported by parse(), in the form's words

    entry: dict[str, Any] = {"name": text("name"), "command": text("command")}
    if text("cwd") not in ("", "."):
        entry["cwd"] = text("cwd")
    if (timeout := whole("timeout", DEFAULT_TIMEOUT)) != DEFAULT_TIMEOUT:
        entry["timeout"] = timeout
    if (retries := whole("retries", 0)) != 0:
        entry["retries"] = retries
    if text("tier") not in ("", "per-job"):
        entry["tier"] = text("tier")
    requires = [line.strip() for line in str(body.get("requires") or "").replace(",", "\n").splitlines() if line.strip()]
    if requires:
        entry["requires"] = requires
    if text("results"):
        entry["results"] = text("results")
    if body.get("parallel_verify") in (True, "on", "true", "1"):  # may run on another computer (split checks)
        entry["parallel_verify"] = True
    return entry


def with_entry(raw: Any, entry: dict[str, Any], original: str | None, root: Path) -> tuple[list[dict[str, Any]], list[str]]:
    """The `test_commands` list with `entry` added, or replacing `original`, and what is wrong with the result."""
    items = [dict(x) for x in raw] if isinstance(raw, list) else []
    index = next((i for i, x in enumerate(items) if original and x.get("name") == original), None)
    def what(x: dict[str, Any]) -> tuple[str, str]:
        return " ".join(str(x.get("command") or "").split()), str(x.get("cwd") or ".")
    twin = next((x for i, x in enumerate(items) if i != index and what(x) == what(entry)), None)
    if index is None:
        items.append(entry)
    else:
        for key in ("parallel_verify", "required", "new_violations_only", "optional_skips"):
            if key in items[index] and key not in entry:
                entry = {**entry, key: items[index][key]}
        items[index] = entry
    return items, parse(items, root)[1] + ([f"The check {twin.get('name')} already runs this command."] if twin else [])


def without_entry(raw: Any, name: str) -> list[dict[str, Any]]:
    return [dict(x) for x in raw if isinstance(x, dict) and x.get("name") != name] if isinstance(raw, list) else []
