"""Tests that were already failing at the commit a job started from.

Without this, a job was blamed for whatever was broken before it, and spent fix attempts on code it never touched. When the
project's tests fail, the same command runs once more in a throwaway checkout of the starting commit, and a failure found
there too, in the same test for the same reason, is not this job's.

Every doubt counts against the job: a failure is only set aside when both runs can be read completely. So this knows
unittest, pytest, Jest, Vitest and Node's own test runner, run directly or by a package.json script; anything else fails
the job as before. Never set aside: a bug fix, or a job about tests (the failure may be what it is for); a test the plan
relies on or the job changed; and a run that may have stopped early.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from orchestrator import worktrees

KEPT = "already_failing.json"  # in the job's output folder: what the starting commit's run found, so it happens once
LONGEST_RUN = 10 * 60  # seconds: tests slower than this aren't run a second time
DEPENDENCIES = ("node_modules", ".venv", "venv")
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_STOPS_EARLY = re.compile(r"^(?:-x|-f|-b|--exitfirst|--failfast|--maxfail.*|--stepwise.*|--sw.*|--bail.*)$")
# Something besides a named test failed, or tests after the failure never ran.
_NOT_ONLY_TESTS = re.compile(
    r"stopping after \d+ failures?|Interrupted: |Test suite failed to run|Failed Suites|Unhandled (?:Errors?|Rejections?)|"
    r"unittest\.loader\._FailedTest|^ERROR: (?:setUp|tearDown)(?:Class|Module) |INTERNALERROR|"
    r"coverage.{0,60}(?:not reached|not met|does not meet|threshold)|Required test coverage", re.I | re.M)
_ABOUT_TESTS = re.compile(r"\b(?:failing|failed|broken|flaky|red)\b.{0,40}\b(?:tests?|specs?|suite|ci)\b|"
                          r"\b(?:tests?|specs?|suite|ci)\b.{0,40}\b(?:fail(?:s|ing|ed|ures?)?|broken|flaky|pass|green)\b|"
                          r"\b(?:fix|repair)\b.{0,30}\b(?:tests?|specs?)\b", re.I | re.S)


@dataclass(frozen=True)
class Failure:
    name: str
    where: str  # its file, or unittest's module path
    reason: str


def runner(command: str, root: Path) -> str:
    """The one test tool `command` runs, or "" when it isn't one this can read, chains commands or stops at a failure."""
    if re.search(r"[;&|<>`\n]|\$\(", command):
        return ""
    try:
        words = shlex.split(command)
    except ValueError:
        return ""
    while words and re.match(r"^\w+=", words[0]):
        words.pop(0)
    if not words or any(_STOPS_EARLY.match(word) for word in words):
        return ""
    tool = Path(words[0]).name
    if re.fullmatch(r"python[\d.]*", tool):
        return words[2] if words[1:2] == ["-m"] and words[2:3] in (["pytest"], ["unittest"]) else ""
    if tool == "npx":
        tool = words[1] if len(words) > 1 else ""
    if tool in ("jest", "vitest"):
        return "" if _bails(root) else tool
    if tool == "pytest":
        return tool
    if tool == "node":
        return "node" if "--test" in words and not any(word.startswith("--test-reporter") for word in words) else ""
    if tool in ("npm", "yarn", "pnpm"):
        name = words[2] if words[1:2] == ["run"] and len(words) > 2 else words[1] if len(words) > 1 else ""
        try:
            scripts = json.loads((root / "package.json").read_text(encoding="utf-8")).get("scripts") or {}
        except (OSError, ValueError, AttributeError):
            return ""
        script = scripts.get(name) if isinstance(scripts, dict) else None
        if not isinstance(script, str) or f"post{name}" in scripts or re.match(r"\s*(?:npm|yarn|pnpm)\b", script):
            return ""
        return runner(script, root)
    return ""


def _bails(root: Path) -> bool:
    files = [root / "package.json", *root.glob("jest.config.*"), *root.glob("vite*.config.*")]
    return any(re.search(r"\bbail\b", _read(path)) for path in files)


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


# ---- reading a run

def failures(tool: str, output: str, root: Path) -> list[Failure] | None:
    """Every failed test in `output`, each with why. None unless all of them can be named and explained."""
    text = _ANSI.sub("", output).replace("\r\n", "\n")
    for path in {str(root), str(root.resolve())}:
        text = text.replace(path + "/", "")
    if _NOT_ONLY_TESTS.search(text):
        return None
    found, count = {"unittest": _unittest, "pytest": _pytest, "jest": _jest, "vitest": _vitest, "node": _node}[tool](text)
    clean = [Failure(f.name.strip(), f.where.strip(), re.sub(r"0x[0-9a-fA-F]+", "0x", " ".join(f.reason.split()))) for f in found]
    return clean if count == len(clean) and all(f.name and f.reason for f in clean) else None


def _number(pattern: str, text: str) -> int | None:
    seen = re.findall(pattern, text, re.M)
    return int(seen[0]) if len(seen) == 1 else None


def _unittest(text: str) -> tuple[list[Failure], int | None]:
    found = []
    for name, body in re.findall(r"^={20,}\n(?:FAIL|ERROR): ([^\n]+)\n(?:[^\n]*\n)??-{20,}\n(.*?)(?=^={20,}$|^-{20,}$)", text, re.M | re.S):
        where = m.group(1) if (m := re.search(r"\(([\w.]+)\)", name)) else ""
        reason = "\n".join(line for line in body.splitlines() if line[:1].strip() and not line.startswith("Traceback "))
        found.append(Failure(name, ".".join(where.split(".")[:-2]), reason))
    ended = re.findall(r"^FAILED \(([^)]*)\)$", text, re.M)
    if len(ended) != 1 or "unexpected successes" in ended[0]:
        return found, None
    return found, sum(int(n) for n in re.findall(r"(?<!expected )(?:failures|errors)=(\d+)", ended[0]))


def _pytest(text: str) -> tuple[list[Failure], int | None]:
    reasons: dict[str, str] = {}
    for name, body in re.findall(r"^_{3,} (?:ERROR at \w+ of )?([^\n]+?) _{3,}\n(.*?)(?=^_{3,} [^\n]+ _{3,}$|^={3,} )", text, re.M | re.S):
        reasons[name] = reasons.get(name, "") + "\n".join(line[1:] for line in body.splitlines() if line.startswith("E "))
    found = []
    for test in re.findall(r"^(?:FAILED|ERROR) (\S+::.+?)(?: - .*)?$", text, re.M):
        where, _, inside = test.partition("::")
        found.append(Failure(test, where, reasons.get(inside.replace("::", "."), "")))
    ended = re.findall(r"^=+ (.*\b(?:failed|errors?)\b.*) in [\d.]+s.*=+$|^(\d+ (?:failed|errors?)\b.*) in [\d.]+s", text, re.M)
    if len(ended) != 1:
        return found, None
    return found, sum(int(n) for n in re.findall(r"(\d+) (?:failed|errors?)\b", "".join(ended[0])))


def _jest(text: str) -> tuple[list[Failure], int | None]:
    text = text.split("\nSummary of all failing tests\n")[0]  # a long run lists them all again
    found, where, name, reason, open_reason = [], "", "", [], False
    for line in [*text.splitlines(), "FAIL end"]:
        file, test = re.match(r"^(?:FAIL|PASS) (\S+)", line), re.match(r"^  ● (.+)$", line)
        if file or test or re.match(r"^(?:Test Suites|Snapshots?):", line):
            if name:
                found.append(Failure(f"{where} › {name}", where, "\n".join(reason)))
            name, reason, open_reason = test.group(1) if test else "", [], True
            where = file.group(1).removeprefix("./") if file else where
        elif name and open_reason:
            if re.match(r"^\s+(?:>?\s*\d+ \||at )", line):  # the code around it and the stack, whose line numbers move
                open_reason = False
            else:
                reason.append(line)
    return found, _number(r"^Tests:\s+(\d+) failed", text)


def _vitest(text: str) -> tuple[list[Failure], int | None]:
    found = [Failure(name, name.split(" > ")[0].split()[-1], reason) for name, reason in
             re.findall(r"^ FAIL  ([^\n]+ > [^\n]+)\n(.*?)(?=^ ❯ |^ FAIL  |^⎯)", text, re.M | re.S)]
    return found, _number(r"^\s+Tests\s+(\d+) failed", text)


def _node(text: str) -> tuple[list[Failure], int | None]:
    found = []
    for indent, name, details in re.findall(r"^( *)not ok \d+ - ([^\n]+)\n\1  ---\n(.*?)^\1  \.\.\.$", text, re.M | re.S):
        said = dict(re.findall(r"^\s*(location|failureType|error|expected|actual): (.+)$", details, re.M))
        if said.get("failureType") == "'subtestsFailed'":
            continue
        where = re.sub(r"(?::\d+)+$", "", said.get("location", "").strip("'"))
        error = said.get("error", "")
        if not where or error in ("", "'test failed'", "|-"):  # a file that crashed, or a message over several lines
            return found, None
        found.append(Failure(f"{where} {name}", where, f"{error} {said.get('expected', '')} {said.get('actual', '')}"))
    return found, _number(r"^# fail (\d+)$", text) if re.search(r"^# cancelled 0$", text, re.M) else None


# ---- whose failure it is

def about_tests(job: dict[str, Any]) -> bool:
    """Whether a test that already fails may be the very thing this job is for."""
    kinds = " ".join(str(job.get(key) or "") for key in ("type", "tag"))
    said = " ".join(str(job.get(key) or "") for key in ("title", "raw_input", "description", "prompt", "summary"))
    return bool(re.search(r"\b(?:bug|coverage|tests?)\b", kinds.replace("-", " ").replace("_", " ")) or _ABOUT_TESTS.search(said))


def _relied_on(job: dict[str, Any]) -> set[str]:
    """The names of the tests the plan's cases are proven by."""
    plan = job.get("plan")
    cases = plan.get("test_cases") if isinstance(plan, dict) else None
    named = [str(test) for case in (cases if isinstance(cases, list) else []) if isinstance(case, dict) and isinstance(case.get("tests"), list) for test in case["tests"]]
    return {re.split(r"::|[./›>]", test.removesuffix("()"))[-1].strip().lower() for test in named if test.strip()} - {""}


def _git(root: Path, *args: str) -> str | None:
    try:
        done = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, timeout=60, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def started_from(root: Path, job: dict[str, Any], owner: str) -> str:
    """The commit the job started from, or "" when that isn't known or isn't behind the work here."""
    from orchestrator import quality_gate, rabbit_hole
    try:
        base = quality_gate.pinned_base(root, owner) or rabbit_hole.start_revision(job)
    except (OSError, ValueError):
        return ""
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", base) or _git(root, "merge-base", "--is-ancestor", base, "HEAD") is None:
        return ""
    return base


def _changed(root: Path, base: str) -> list[str] | None:
    tracked, new = _git(root, "diff", "--name-only", "-z", base), _git(root, "ls-files", "-z", "--others", "--exclude-standard")
    return None if tracked is None or new is None else [name for name in (tracked + new).split("\0") if name]


def _in_a_changed_file(failure: Failure, changed: list[str]) -> bool:
    where = failure.where
    for name in changed:
        dotted = name.removesuffix(".py").replace("/", ".")
        if where and (name == where or name.endswith("/" + where) or where.endswith("/" + name) or dotted == where or dotted.endswith("." + where)):
            return True
    return not where


# ---- the starting commit's own run

def _tests_this_folder(root: Path) -> bool:
    """Whether installed dependencies lead back to `root`: tests run elsewhere would then still load this job's code."""
    here = str(root.resolve())
    modules = root / "node_modules"
    if modules.is_dir():
        for entry in [*modules.iterdir(), *modules.glob("@*/*")]:
            if entry.is_symlink() and (target := str(entry.resolve())).startswith(here + os.sep) and not target.startswith(str(modules.resolve()) + os.sep):
                return True
    installed = [Path(p) for p in sys.path if p.endswith(("site-packages", "dist-packages"))]
    for environment in (root / ".venv", root / "venv"):
        installed += environment.glob("lib/python*/site-packages")
    if python := shutil.which("python3"):
        installed += (Path(python).resolve().parent.parent / "lib").glob("python*/site-packages")
    return here in os.environ.get("PYTHONPATH", "") or any(
        here in _read(path) for folder in installed if folder.is_dir()
        for path in [*folder.glob("*.pth"), *folder.glob("*.egg-link"), *folder.glob("__editable__*"), *folder.glob("*.dist-info/direct_url.json")])


def _failure_files(tool: str, items: list[Failure], work: Path) -> list[str] | None:
    """Resolve failing test files that exist in `work` for targeted replay, or None if not safely resolvable."""
    if not items or len(items) > 10:
        return None
    resolved: list[str] = []
    for item in items:
        where = item.where.strip()
        if not where:
            return None
        if tool == "unittest":
            mod = where.split(".")[0]
            candidates = [p for p in (work / f"{mod}.py", work / "tests" / f"{mod}.py") if p.is_file()]
            if not candidates:
                matches = list(work.glob(f"**/{mod}.py"))
                candidates = [p for p in matches if p.is_file() and "node_modules" not in p.parts and ".venv" not in p.parts]
            if len(candidates) == 1:
                rel = candidates[0].relative_to(work).as_posix()
                if rel not in resolved:
                    resolved.append(rel)
            elif not candidates:
                continue  # newly added test module didn't exist at base
            else:
                return None
        else:
            p = work / where
            if p.is_file():
                rel = p.relative_to(work).as_posix()
                if rel not in resolved:
                    resolved.append(rel)
            elif where.endswith((".py", ".js", ".ts", ".jsx", ".tsx", ".mjs", ".cjs")):
                continue  # newly added test file didn't exist at base
            else:
                return None
    return resolved


def _targeted_command(command: str, tool: str, files: list[str]) -> str | None:
    """Narrow `command` to only `files` when the runner preserves identical failure identifiers, else None."""
    if not files:
        return None
    try:
        words = shlex.split(command)
    except ValueError:
        return None
    if not words:
        return None
    head = Path(words[0]).name
    if tool == "pytest":
        if head == "pytest":
            prefix, rest = words[:1], words[1:]
        elif re.fullmatch(r"python[\d.]*", head) and words[1:3] == ["-m", "pytest"]:
            prefix, rest = words[:3], words[3:]
        else:
            return None
        flags: list[str] = []
        skip_next = False
        for tok in rest:
            if skip_next:
                flags.append(tok)
                skip_next = False
            elif tok.startswith("-"):
                flags.append(tok)
                if tok in ("-o", "-c", "-k", "-m", "-p", "--rootdir", "--confcutdir", "-W"):
                    skip_next = True
        return shlex.join([*prefix, *flags, *files])
    if tool == "unittest" and len(files) == 1:
        if re.fullmatch(r"python[\d.]*", head) and words[1:4] == ["-m", "unittest", "discover"] and "-p" not in words and "--pattern" not in words:
            return shlex.join([*words, "-p", Path(files[0]).name])
    if tool in ("jest", "vitest"):
        if head in ("jest", "vitest"):
            return shlex.join([*words, *files])
        if head == "npx" and len(words) >= 2 and words[1] in ("jest", "vitest"):
            return shlex.join([*words, *files])
    return None


def _at_start(root: Path, base: str, command: str, tool: str, limit: int, run: Callable[..., Any],
              failing: list[Failure] | None = None) -> tuple[list[Failure] | None, list[str] | None]:
    """Run the base commit's tests (narrowed to failing files when safe). Returns (failures, checked_files_or_None_for_full)."""
    with worktrees.scratch(root, base, prefix="orchestrator-before-", disable_hooks=True) as work, \
            tempfile.TemporaryDirectory(prefix="orchestrator-before-output-") as output:
        for name in DEPENDENCIES:
            if (root / name).is_dir() and not (work / name).exists():
                (work / name).symlink_to((root / name).resolve(), target_is_directory=True)
        run_cmd = command.replace(str(root), str(work))
        checked_files: list[str] | None = None
        if failing:
            files = _failure_files(tool, failing, work)
            if files == []:
                return [], []  # none of the failing test files existed at the starting commit
            if files and (narrowed := _targeted_command(run_cmd, tool, files)):
                run_cmd = narrowed
                checked_files = files
        env = {"ORCHESTRATOR_OUTPUT_DIR": output, "ORCHESTRATOR_PROJECT_ROOT": str(work), "PYTHONDONTWRITEBYTECODE": "1"}
        result = run(run_cmd, cwd=work, check=False, capture=True, timeout=limit, env=env)
        if getattr(result, "timed_out", False):
            return None, checked_files
        if result.returncode == 0:
            return [], checked_files
        return failures(tool, f"{result.stdout}\n{result.stderr}", work), checked_files


def compare(root: Path, job: dict[str, Any], owner: str, folder: Path, command: str, output: str, *, seconds: float,
            limit: int | None, run: Callable[..., Any]) -> tuple[list[str], list[str]]:
    """The failed tests of `output` as (already failing before the job, this job's). ([], []) when that can't be told."""
    from orchestrator import private_files
    unknown: tuple[list[str], list[str]] = ([], [])
    tool = runner(command, root)
    if not tool or seconds > LONGEST_RUN or about_tests(job):
        return unknown
    now = failures(tool, output, root)
    base = started_from(root, job, owner) if now else ""
    changed = _changed(root, base) if base else None
    if not now or changed is None or not changed or _tests_this_folder(root):
        return unknown
    kept = _kept(folder, base, command)
    need_run = kept is None
    if kept is not None and isinstance(kept.get("checked_files"), list):
        # Partial baseline cache: re-run only if `now` includes a failing test not yet covered by `checked_files`.
        covered = set(kept["checked_files"])
        now_files = _failure_files(tool, now, root)
        if now_files is None or any(f not in covered for f in now_files):
            need_run = True
    if need_run:
        print("      - Checking whether these tests were already failing before this job...", flush=True)
        try:
            before_list, checked_files = _at_start(
                root, base, command, tool, min(limit or LONGEST_RUN, max(120, int(seconds * 3))), run, failing=now,
            )
        except (OSError, subprocess.SubprocessError, worktrees.WorktreeError) as exc:
            print(f"      - Couldn't check: {exc}", flush=True)
            return unknown
        if kept is not None and isinstance(kept.get("checked_files"), list) and checked_files is not None and before_list is not None:
            merged_failures = list(kept.get("failures") or [])
            seen_keys = {(f["name"], f["reason"]) for f in merged_failures}
            for item in before_list:
                d = asdict(item)
                if (d["name"], d["reason"]) not in seen_keys:
                    merged_failures.append(d)
                    seen_keys.add((d["name"], d["reason"]))
            kept = {
                "base": base, "command": command,
                "checked_files": sorted(set(kept["checked_files"]) | set(checked_files)),
                "failures": merged_failures,
            }
        else:
            kept = {
                "base": base, "command": command,
                **({"checked_files": checked_files} if checked_files is not None else {}),
                "failures": None if before_list is None else [asdict(f) for f in before_list],
            }
        private_files.write_json(folder / KEPT, kept)
    before = {(f["name"], f["reason"]) for f in kept["failures"] or []}
    relied_on = _relied_on(job)

    def was_there(failure: Failure) -> bool:
        words = failure.name.lower()
        return (failure.name, failure.reason) in before and not _in_a_changed_file(failure, changed) and \
            not any(re.search(rf"(?<!\w){re.escape(name)}(?!\w)", words) for name in relied_on)
    return [f.name for f in now if was_there(f)], [f.name for f in now if not was_there(f)]


def _kept(folder: Path, base: str, command: str) -> dict[str, Any] | None:
    try:
        kept = json.loads((folder / KEPT).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return kept if isinstance(kept, dict) and kept.get("base") == base and kept.get("command") == command else None


# ---- saying so

def note(names: list[str]) -> str:
    """"1 test was already failing before this job: test_total (…)."; "" for none."""
    if not names:
        return ""
    more = f" and {len(names) - 3} more" if len(names) > 3 else ""
    return f"{len(names)} test{' was' if len(names) == 1 else 's were'} already failing before this job: {', '.join(names[:3])}{more}."


def on(job: dict[str, Any]) -> list[str]:
    """What the job's last passing run set aside."""
    names = job.get("already_failing_tests")
    return [str(name) for name in names] if isinstance(names, list) else []


def record(folder: Path, names: list[str]) -> None:
    """Keeps what a passing run set aside (or that it set nothing aside), for whichever step finishes the job."""
    from orchestrator import private_files
    path = folder / KEPT
    if names or path.exists():
        private_files.update_json(path, lambda kept: {**kept, "set_aside": names})


def recorded(folder: Path) -> list[str]:
    try:
        return on({"already_failing_tests": json.loads((folder / KEPT).read_text(encoding="utf-8")).get("set_aside")})
    except (OSError, ValueError, AttributeError):
        return []
