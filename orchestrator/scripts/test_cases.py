#!/usr/bin/env python3
"""Test case library: the project's catalogue of what must be tested, kept in
the repo next to the code (default `docs/test-cases/`, override with
`test_case_library` in .orchestrator/project.json).

Planners must emit `test_cases` for every feature, bug and coverage job, one
or more per acceptance criterion. Each case gets a stable id `TC-<issue>-<nn>`
and is stored as one JSON file, `<library>/<area>/<id>.json`, so parallel jobs
never conflict and cases are reviewed in the job's PR.

A case is *covered* when its id appears in a test file (the builder puts it in
a comment on the test that implements it); that marker, not anything the model
says, is the source of truth. Cases with method `manual` are checks a person runs
on a device and are reported separately.

    orchestrator testcases list [--area A] [--status covered|planned|unassigned|manual] [--json]
    orchestrator testcases show TC-141-01
    orchestrator testcases check <job.json>     # exit 1 if an automated case has no test
    orchestrator testcases manual [--area A]    # printable manual checklist

The web UI also uses this module directly.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

DEFAULT_LIBRARY = "docs/test-cases"
# The eight legacy categories. Older cases without a method keep their historical defaults.
CASE_TYPES = ("functionality", "user-interface", "performance", "integration", "usability", "database", "security",
              "user-acceptance")
CASE_TYPE_LABELS = {"functionality": "Functionality", "user-interface": "User interface", "performance": "Performance",
                    "integration": "Integration", "usability": "Usability", "database": "Database",
                    "security": "Security", "user-acceptance": "User acceptance"}
MANUAL_TYPES = ("usability", "user-acceptance")
CASE_SCOPES = ("unit", "component", "integration", "end-to-end", "system")
CASE_PURPOSES = ("functional", "regression", "contract", "recovery", "concurrency", "security", "accessibility", "performance",
                 "acceptance", "negative", "boundary", "ai-evaluation")
CASE_METHODS = ("automated", "manual")
# Older libraries and planners used unit/integration/ui/manual; these still read correctly.
_TYPE_ALIASES = {
    "unit": "functionality", "functional": "functionality", "feature": "functionality", "regression": "functionality",
    "ui": "user-interface", "gui": "user-interface", "interface": "user-interface", "visual": "user-interface",
    "perf": "performance", "load": "performance", "speed": "performance",
    "e2e": "integration", "end-to-end": "integration", "api": "integration",
    "ux": "usability", "accessibility": "usability",
    "db": "database", "data": "database", "migration": "database",
    "auth": "security", "authorization": "security", "permissions": "security",
    "manual": "user-acceptance", "acceptance": "user-acceptance", "uat": "user-acceptance",
}
PRIORITIES = ("high", "medium", "low")
CASE_ID_RE = re.compile(r"\bTC-\d+-\d{2,}\b")
# Where test code lives, by convention across the stacks the orchestrator supports.
TEST_FILE_RE = re.compile(
    r"(Tests?\.swift|Spec\.swift|^test_.*\.py|_test\.py|_test\.go|\.test\.[jt]sx?|\.spec\.[jt]sx?|Tests?\.kt|Test\.java|_test\.rs|Tests?\.cs)$"
)
TEST_DIR_HINTS = ("test", "tests", "spec", "specs", "__tests__")
SKIP_DIRS = {".git", ".build", ".swiftpm", "DerivedData", "node_modules", "Pods", "build", "dist", "target",
             ".orchestrator", "vendor", "__pycache__"}


class TestCaseError(ValueError):
    pass


# --------------------------------------------------------------------------- normalizing planner output


def _text(value: Any) -> str:
    return str(value or "").strip()


def _list(value: Any) -> list[str]:
    if isinstance(value, str):
        value = [v.strip() for v in value.splitlines() if v.strip()]
    return [_text(v) for v in (value or []) if _text(v)]


def normalize_type(value: Any) -> str:
    """One of the eight categories; older names and near-misses map across, anything else is functionality."""
    key = re.sub(r"[\s_]+", "-", _text(value).lower())
    key = re.sub(r"-?test-?cases?$", "", key).strip("-")
    if key in CASE_TYPES:
        return key
    return _TYPE_ALIASES.get(key, "functionality")


def is_manual(case: dict[str, Any]) -> bool:
    """Checked by a person rather than by an automated test."""
    if "method" in case:
        return _text(case.get("method")).lower() == "manual"
    return normalize_type(case.get("type")) in MANUAL_TYPES


def case_dimensions(case: dict[str, Any]) -> dict[str, str]:
    """Keep explicit dimensions; infer legacy cases from their original type without changing their category."""
    original = re.sub(r"[\s_]+", "-", _text(case.get("type")).lower())
    category = normalize_type(original)
    scope = {"unit": "unit", "integration": "integration", "e2e": "end-to-end",
             "end-to-end": "end-to-end"}.get(original, "integration" if category == "integration" else
                                                "system" if category in MANUAL_TYPES else "unit")
    purpose = {"regression": "regression", "accessibility": "accessibility", "security": "security",
               "performance": "performance", "user-acceptance": "acceptance", "acceptance": "acceptance"}.get(
                   original, {"security": "security", "performance": "performance", "user-acceptance": "acceptance"}.get(category, "functional"))
    defaults = {"scope": scope, "purpose": purpose, "method": "manual" if category in MANUAL_TYPES else "automated"}
    for key, valid in (("scope", CASE_SCOPES), ("purpose", CASE_PURPOSES), ("method", CASE_METHODS)):
        if key in case:
            value = re.sub(r"[\s_]+", "-", _text(case[key]).lower())  # "AI evaluation" and "ai_evaluation" read as ai-evaluation
            if value not in valid:
                raise TestCaseError(f"{key} must be one of {', '.join(valid)}")
            defaults[key] = value
    return defaults


def validate_case_checks(case: dict[str, Any], dimensions: dict[str, str]) -> None:
    checks = case.get("checks", [])
    if not isinstance(checks, list) or not all(isinstance(name, str) and name.strip() for name in checks):
        raise TestCaseError("checks must be a list of configured test command names")
    assigned = case.get("tests")
    if checks and (dimensions["method"] != "automated" or not isinstance(assigned, list)
                   or not assigned or not all(isinstance(test, str) and test.strip() for test in assigned)):
        raise TestCaseError("cases with checks need an automated method and assigned tests")


def allowed_checks_block(config: Any) -> str:
    """For a planner: the only names it may put in a case's `checks`."""
    from orchestrator import test_commands
    names, problems = test_commands.case_check_names(config)
    main = _text(getattr(config, "test_command", None))
    rule = (f"The only names allowed in `checks`: {', '.join(f'`{name}`' for name in names)}." if names and not problems
            else "This project has no check that a case can name: leave `checks` out of every case.")
    return (f"### NAMES ALLOWED IN `checks`\n{rule} The project's own test command{f' (`{main}`)' if main else ''} always runs "
            "and is not a check name; name its tests in `tests`.\n")


def drop_unknown_checks(cases: Any, config: Any) -> list[str]:
    """Take out of `cases` the check names this project can't use, which would stop the job after its work was done, and say
    what was removed. Nothing is removed when the project's checks can't be read: a wrong name can't be told from a right one."""
    from orchestrator import test_commands
    names, problems = test_commands.case_check_names(config)
    if problems or not isinstance(cases, list):
        return []
    removed: dict[str, list[str]] = {}
    for case in cases:
        checks = case.get("checks") if isinstance(case, dict) else None
        if not isinstance(checks, list) or not all(isinstance(name, str) and name.strip() for name in checks):
            continue  # malformed, which validate_case_checks reports
        kept = [name.strip() for name in checks if name.strip() in names]
        for name in checks:
            if name.strip() not in names:
                removed.setdefault(name.strip(), []).append(_text(case.get("title")) or _text(case.get("id")) or "?")
        if len(kept) < len(checks):
            case.pop("checks")
            if kept:
                case["checks"] = kept
    return [f"Removed \"{name}\" from the required checks of: {'; '.join(dict.fromkeys(titles))}. It isn't one of this project's "
            "required checks with a test report. The tests assigned to them are unchanged." for name, titles in removed.items()]


def slug(area: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", area.lower()).strip("-") or "general"


def normalize_cases(raw: Any, issue_number: Any, source_job: str | None = None,
                    existing: Iterable[dict[str, Any]] = ()) -> list[dict[str, Any]]:
    """Validates planner-emitted cases and gives each a stable id.

    Ids already present (a re-plan that kept a case) are kept; new cases are
    numbered after the highest existing `TC-<issue>-NN`.
    """
    if not isinstance(raw, list):
        raise TestCaseError("test_cases must be a list")
    prefix = f"TC-{issue_number}-"
    taken = [c["id"] for c in existing if str(c.get("id", "")).startswith(prefix)]
    taken += [str(c.get("id")) for c in raw if isinstance(c, dict) and str(c.get("id", "")).startswith(prefix)]
    counter = max([int(i.rsplit("-", 1)[1]) for i in taken if i.rsplit("-", 1)[1].isdigit()] or [0])
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")

    cases = []
    for item in raw:
        if not isinstance(item, dict):
            raise TestCaseError("each test case must be an object")
        title = _text(item.get("title"))
        expected = _text(item.get("expected"))
        if not title or not expected:
            raise TestCaseError("each test case needs a title and an expected result")
        case_type = normalize_type(item.get("type"))
        dimensions = case_dimensions(item)
        validate_case_checks(item, dimensions)
        priority = _text(item.get("priority")).lower()
        case_id = _text(item.get("id"))
        if not case_id.startswith(prefix):
            counter += 1
            case_id = f"{prefix}{counter:02d}"
        task = item.get("task")
        cases.append({
            "id": case_id,
            "area": _text(item.get("area")) or "General",
            "title": title,
            "type": case_type,
            **dimensions,
            "priority": priority if priority in PRIORITIES else "medium",
            "preconditions": _list(item.get("preconditions")),
            "steps": _list(item.get("steps")),
            "expected": expected,
            "covers": _list(item.get("covers")),
            **({"invariant": _text(item.get("invariant"))[:300]} if _text(item.get("invariant")) else {}),
            **({"checks": _list(item["checks"])} if "checks" in item else {}),
            # Unit/integration test(s) or test group (suite, test plan) that cover this case.
            "tests": _list(item.get("tests")) if dimensions["method"] == "automated" else [],
            "task": task if isinstance(task, int) and task > 0 else None,
            "source_job": source_job or item.get("source_job"),
            "created": item.get("created") or now,
            "updated": now,
        })
    return cases


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def acceptance_criteria(plan: dict[str, Any]) -> list[str]:
    criteria = _list(plan.get("acceptance_criteria"))
    for task in plan.get("tasks") or []:
        if isinstance(task, dict):
            criteria += _list(task.get("acceptance_criteria"))
    seen, unique = set(), []
    for c in criteria:
        if _norm(c) not in seen:
            seen.add(_norm(c))
            unique.append(c)
    return unique


def uncovered_criteria(plan: dict[str, Any]) -> list[str]:
    """Acceptance criteria that no test case claims to cover.

    Matching is on normalized text, allowing a case to quote part of a
    criterion or vice versa, since planners paraphrase slightly."""
    covers = [_norm(c) for case in plan.get("test_cases") or [] if isinstance(case, dict) for c in _list(case.get("covers"))]
    missing = []
    for criterion in acceptance_criteria(plan):
        n = _norm(criterion)
        if not any(n == c or (len(c) >= 12 and (c in n or n in c)) for c in covers):
            missing.append(criterion)
    return missing


def carry_over_cases(previous: dict[str, Any] | None, revised: dict[str, Any]) -> list[str]:
    """Put back the test cases a revision lost, when they still cover a criterion the revised plan has and nothing else does.

    A revision that fixes one thing often regenerates the whole plan and leaves out test cases that had already been written
    and accepted, so the coverage check fails again and the planner is asked for the same fix twice. A case is restored only
    for a criterion that is uncovered now, so a case whose criterion was changed or removed on purpose stays gone. Returns the
    titles restored."""
    old = [c for c in ((previous or {}).get("test_cases") or []) if isinstance(c, dict)]
    if not old:
        return []
    cases = revised.get("test_cases")
    cases = cases if isinstance(cases, list) else []
    have = {_norm(str(c.get("title") or "")) for c in cases if isinstance(c, dict)}
    restored: list[str] = []
    for case in old:
        title = str(case.get("title") or "")
        if not title or _norm(title) in have:
            continue
        uncovered = [_norm(c) for c in uncovered_criteria({**revised, "test_cases": cases})]
        covers = [_norm(c) for c in _list(case.get("covers"))]
        if any(u == c or (len(c) >= 12 and (c in u or u in c)) for u in uncovered for c in covers):
            cases.append(dict(case))
            have.add(_norm(title))
            restored.append(title)
    if restored:
        revised["test_cases"] = cases
    return restored


def plan_problems(plan: dict[str, Any]) -> list[str]:
    """Why a plan's test cases aren't acceptable yet; empty when they are."""
    raw = plan.get("test_cases")
    if not isinstance(raw, list) or not raw:
        return ["The plan has no `test_cases`. Every feature, bug fix and coverage job must list them."]
    try:
        normalize_cases(raw, 0)
    except TestCaseError as exc:
        return [f"`test_cases` is malformed: {exc}."]
    problems = []
    uncovered = uncovered_criteria(plan)
    if uncovered:
        problems.append("These acceptance criteria are not covered by any test case (list them in a case's `covers`):\n"
                        + "\n".join(f"- {c}" for c in uncovered))
    unassigned = [c.get("title") for c in raw if isinstance(c, dict)
                  and not is_manual(c) and not _list(c.get("tests"))]
    if unassigned:
        problems.append("These automated test cases have no `tests` assigned (name the suite, test, or test plan "
                        "that will cover each one):\n" + "\n".join(f"- {t}" for t in unassigned))
    from orchestrator.test_commands import is_command
    commands = [c.get("title") for c in raw if isinstance(c, dict) and c.get("checks") and not is_manual(c)
                and _list(c.get("tests")) and all(is_command(t) for t in _list(c.get("tests")))]
    if commands:
        problems.append("These test cases list only commands in `tests`. Name the tests that prove them, as the check's report "
                        "does (commands belong in `checks`, by name):\n" + "\n".join(f"- {t}" for t in commands))
    if all(is_manual(c) for c in raw if isinstance(c, dict)):
        problems.append("Every test case is manual (including legacy usability or user-acceptance cases); at least the core "
                        "behaviour must have an automated case, such as functionality or integration.")
    return problems


def replan_request(problems: list[str]) -> str:
    return ("### TEST CASES REQUIRED ###\nYour plan was rejected by the orchestrator's test-case check:\n"
            + "\n".join(problems)
            + "\n\nReturn the complete plan JSON again with a `test_cases` array that fixes this, "
              "keeping everything else that was right. Schema:\n" + TEST_CASE_SCHEMA + "\n")


# --------------------------------------------------------------------------- library on disk


def library_dir(root: Path) -> Path:
    config_path = root / ".orchestrator" / "project.json"
    try:
        configured = json.loads(config_path.read_text(encoding="utf-8")).get("test_case_library")
    except (OSError, json.JSONDecodeError):
        configured = None
    return root / (configured or DEFAULT_LIBRARY)


def case_path(root: Path, case: dict[str, Any]) -> Path:
    return library_dir(root) / slug(case["area"]) / f"{case['id']}.json"


def load_library(root: Path) -> list[dict[str, Any]]:
    base = library_dir(root)
    if not base.is_dir():
        return []
    cases = []
    for path in sorted(base.rglob("TC-*.json")):
        try:
            case = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(case, dict) and case.get("id"):
            case.update(case_dimensions(case))
            case["type"] = normalize_type(case.get("type"))
            case["_file"] = str(path.relative_to(root))
            cases.append(case)
    return cases


def write_cases(root: Path, cases: list[dict[str, Any]]) -> list[Path]:
    """Writes each case to its own file, removing a stale copy if its area moved."""
    from orchestrator import private_files
    existing = {c["id"]: root / c["_file"] for c in load_library(root)}
    written = []
    for case in cases:
        path = case_path(root, case)
        old = existing.get(case["id"])
        path.parent.mkdir(parents=True, exist_ok=True)
        data = {k: v for k, v in case.items() if not k.startswith("_")}
        text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
        if not path.exists() or path.read_text(encoding="utf-8") != text:
            private_files.write_text(path, text)
        if old and old != path and old.exists():
            old.unlink()
        written.append(path)
    readme = library_dir(root) / "README.md"
    if not readme.exists():
        readme.write_text(LIBRARY_README, encoding="utf-8")
        written.append(readme)
    _format_with_prettier(root, written)
    return written


def _format_with_prettier(root: Path, paths: list[Path]) -> None:
    """Format generated test-case files with the repo's local Prettier when installed so sync never breaks prettier --check."""
    if not paths:
        return
    prettier_bin = root / "node_modules" / ".bin" / "prettier"
    if not prettier_bin.is_file():
        return
    cmd = [str(prettier_bin), "--write"]
    ignore = root / ".prettierignore"
    if ignore.is_file():
        cmd += ["--ignore-path", str(ignore)]
    cmd += [str(p) for p in paths if p.exists()]
    try:
        subprocess.run(cmd, cwd=root, capture_output=True, text=True, timeout=20, check=False)
    except (OSError, subprocess.SubprocessError):
        pass


def create_or_update_library_case(root: Path, case_data: dict[str, Any], is_new: bool = False) -> dict[str, Any]:
    existing = load_library(root)
    title = _text(case_data.get("title"))
    expected = _text(case_data.get("expected"))
    if not title or not expected:
        raise TestCaseError("Each test case needs a title and an expected result.")
    area = _text(case_data.get("area")) or "General"
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")

    case_id = _text(case_data.get("id"))
    if is_new or not case_id:
        taken = [c["id"] for c in existing if c.get("id", "").startswith("TC-")]
        nums = [int(i.rsplit("-", 1)[1]) for i in taken if i.rsplit("-", 1)[1].isdigit()]
        next_num = max(nums, default=0) + 1
        case_id = f"TC-0-{next_num:02d}"

    old_case = next((c for c in existing if c.get("id") == case_id), None)
    case_type = normalize_type(case_data.get("type") if "type" in case_data else (old_case or {}).get("type"))
    dimensions = case_dimensions({**(old_case or {}), **case_data})
    # The form only asks for title, type, preconditions, steps and expected result; keep what it doesn't show.
    priority = _text(case_data.get("priority") or (old_case or {}).get("priority")).lower()
    priority = priority if priority in PRIORITIES else "medium"
    if "area" not in case_data and old_case:
        area = old_case.get("area") or area
    created = (old_case or {}).get("created") or now

    cleaned = {
        **{key: value for key, value in (old_case or {}).items() if not key.startswith("_")},
        "id": case_id,
        "area": area,
        "title": title,
        "type": case_type,
        **dimensions,
        "priority": priority,
        "preconditions": _list(case_data["preconditions"] if "preconditions" in case_data else (old_case or {}).get("preconditions")),
        "steps": _list(case_data["steps"] if "steps" in case_data else (old_case or {}).get("steps")),
        "expected": expected,
        "covers": _list(case_data["covers"] if "covers" in case_data else (old_case or {}).get("covers")),
        **({"invariant": _text(case_data["invariant"] if "invariant" in case_data else (old_case or {}).get("invariant"))[:300]}
           if _text(case_data["invariant"] if "invariant" in case_data else (old_case or {}).get("invariant")) else {}),
        **({"checks": _list(case_data["checks"])} if "checks" in case_data else {}),
        "tests": (_list(case_data["tests"] if "tests" in case_data else (old_case or {}).get("tests"))
                  if dimensions["method"] == "automated" else []),
        "created": created,
        "updated": now,
    }
    validate_case_checks(cleaned, dimensions)
    write_cases(root, [cleaned])
    return cleaned


def delete_library_case(root: Path, case_id: str) -> bool:
    base = library_dir(root)
    if not base.is_dir():
        return False
    for path in base.rglob(f"{case_id}.json"):
        path.unlink()
        try:
            if path.parent != base and not any(path.parent.iterdir()):
                path.parent.rmdir()
        except OSError:
            pass
        return True
    return False


LIBRARY_README = """# Test case library

What this project must be tested for, one JSON file per case under `<area>/<id>.json`.
Cases are written by the orchestrator's planner for every feature, bug fix and
coverage job and reviewed in that job's pull request.

- `type`: one of the eight standard categories: `functionality`, `user-interface`, `performance`, `integration`,
  `usability`, `database`, `security`, `user-acceptance`. Usability and user-acceptance cases are checked by a
  person; every other category needs an automated test.
- `title`, `preconditions`, `steps` and `expected` say what is tested, what must be true first, how to do it
  (numbered actions) and what should happen.
- A case is **covered** when its id (for example `TC-141-01`) appears in a comment in
  the test that implements it. The orchestrator checks this after every build and sends
  the job back to be fixed if an automated case has no test.

Browse it with `orchestrator testcases list`, or on the Tests page of `orchestrator ui`.
"""


# --------------------------------------------------------------------------- coverage
#
# Each automated case names the test(s) or test group that cover it in `tests`:
# a suite ("LobbyRejoinTests"), one test ("LobbyRejoinTests/testKeepsSeat" or
# "test_keeps_seat"), or a test plan / group ("Multiplayer"). Status:
#   covered    - an assigned test exists in the code, or a test carries the case id
#   planned    - tests are assigned but none of them exist yet
#   unassigned - no test assigned and none carries the id  (called out everywhere)
#   manual     - a person checks it on a device

STATUSES = ("covered", "planned", "unassigned", "manual")
_SUITE_RE = re.compile(r"^\s*(?:@Suite[^\n]*\n\s*)?(?:final\s+|public\s+|private\s+|internal\s+)*(?:class|struct)\s+([A-Za-z_]\w*)", re.M)
_METHOD_RES = (
    re.compile(r"\bfunc\s+(test\w*)\s*\("),                    # XCTest
    re.compile(r"@Test\b[^\n]*\n?\s*(?:@\w+[^\n]*\n\s*)*func\s+(\w+)\s*\("),  # Swift Testing
    re.compile(r"^\s*(?:async\s+)?def\s+(test\w*)\s*\(", re.M),  # pytest / unittest
    re.compile(r"\bfunc\s+(Test\w+)\s*\(\s*t\s+\*testing"),    # Go
    re.compile(r"\b(?:it|test)\(\s*['\"]([^'\"]+)['\"]"),       # JS/TS
    re.compile(r"#\[test\]\s*(?:#\[[^\]]*\]\s*)*fn\s+(\w+)"),   # Rust
    re.compile(r"\[(?:Test|UnityTest)\b[^\]]*\]\s*(?:\[[^\]]*\]\s*)*(?:public\s+)?(?:async\s+)?[\w<>\[\].]+\s+(\w+)\s*\("),  # NUnit / Unity
)


def _is_test_file(path: Path, root: Path) -> bool:
    if TEST_FILE_RE.search(path.name):
        return True
    parts = {p.lower() for p in path.relative_to(root).parts[:-1]}
    return bool(parts & set(TEST_DIR_HINTS)) or any(p.endswith("tests") for p in parts)


def scan_tests(root: Path) -> dict[str, Any]:
    """One pass over the test code: case-id markers, suites, test methods and test plans."""
    library = library_dir(root)
    markers: dict[str, list[str]] = {}
    suites: dict[str, str] = {}          # suite name -> file
    methods: dict[str, str] = {}         # "Suite/method" and bare "method" -> file
    plans: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")
                       and not d.endswith((".xcodeproj", ".xcworkspace", ".xcassets"))]
        here = Path(dirpath)
        if here == library or library in here.parents:
            continue
        for name in filenames:
            path = here / name
            if path.suffix == ".xctestplan":
                plans.add(path.stem)
                continue
            if path.suffix not in (".swift", ".py", ".go", ".ts", ".tsx", ".js", ".jsx", ".kt", ".java", ".rs", ".m", ".cs"):
                continue
            if not _is_test_file(path, root):
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            rel = str(path.relative_to(root))
            if "TC-" in text:
                for lineno, line in enumerate(text.splitlines(), 1):
                    for case_id in CASE_ID_RE.findall(line):
                        markers.setdefault(case_id, []).append(f"{rel}:{lineno}")
            file_suites = _SUITE_RE.findall(text) or [path.stem]
            for suite in file_suites:
                suites.setdefault(suite, rel)
            suites.setdefault(path.stem, rel)
            for pattern in _METHOD_RES:
                for method in pattern.findall(text):
                    methods.setdefault(method, rel)
                    for suite in file_suites:
                        methods.setdefault(f"{suite}/{method}", rel)
    return {"markers": markers, "suites": suites, "methods": methods, "plans": plans}


def resolve_test_ref(ref: str, index: dict[str, Any]) -> str | None:
    """Where an assigned test reference exists, or None. Accepts `Target/Suite/method`,
    `Suite/method`, `Suite`, `method`, a test plan name, or a file path."""
    ref = ref.strip().strip("`")
    if not ref:
        return None
    if ref in index["plans"]:
        return f"test plan {ref}"
    parts = [p for p in re.split(r"[/.:]{1,2}", ref) if p and p not in ("swift", "py", "ts", "js")]
    candidates = [ref, "/".join(parts[-2:]), parts[-1] if parts else ref]
    for c in candidates:
        if c in index["methods"]:
            return index["methods"][c]
        if c in index["suites"]:
            return index["suites"][c]
    return None


def case_status(case: dict[str, Any], index: dict[str, Any]) -> dict[str, Any]:
    if is_manual(case):
        return {"status": "manual", "tests": [], "assigned": case.get("tests") or []}
    assigned = [t for t in case.get("tests") or [] if str(t).strip()]
    found = [f"{ref} → {where}" for ref in assigned if (where := resolve_test_ref(str(ref), index))]
    marked = index["markers"].get(case["id"], [])
    if found or marked:
        return {"status": "covered", "tests": found + marked, "assigned": assigned}
    return {"status": "planned" if assigned else "unassigned", "tests": [], "assigned": assigned}


def coverage(root: Path, cases: list[dict[str, Any]], index: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    index = scan_tests(root) if index is None else index
    return {case["id"]: case_status(case, index) for case in cases}


def summarize(cases: list[dict[str, Any]], cov: dict[str, dict[str, Any]]) -> dict[str, Any]:
    counts = {s: sum(1 for c in cases if cov[c["id"]]["status"] == s) for s in STATUSES}
    automated = len(cases) - counts["manual"]
    return {**counts, "total": len(cases), "automated": automated,
            "covered_pct": round(100.0 * counts["covered"] / automated, 1) if automated else None}


def cases_by_test(cases: list[dict[str, Any]], cov: dict[str, dict[str, Any]]) -> dict[str, list[str]]:
    """Suite / test plan name -> ids of the cases it covers (for the Tests page)."""
    mapping: dict[str, list[str]] = {}
    for case in cases:
        for ref in cov[case["id"]]["assigned"]:
            parts = [p for p in re.split(r"[/.:]{1,2}", str(ref)) if p]
            group = parts[-2] if len(parts) >= 2 else (parts[0] if parts else str(ref))
            mapping.setdefault(group, []).append(case["id"])
    return mapping


def job_cases(job: dict[str, Any]) -> list[dict[str, Any]]:
    source_job = job.get("job_id")
    out: list[dict[str, Any]] = []
    for c in (job.get("plan") or {}).get("test_cases") or []:
        if isinstance(c, dict) and c.get("id") and _text(c.get("title")) and _text(c.get("expected")):
            entry = dict(c, **case_dimensions(c), type=normalize_type(c.get("type")), area=_text(c.get("area")) or "General")
            if source_job and not entry.get("source_job"):
                entry["source_job"] = source_job
            out.append(entry)
    return out


def sync_job_cases(root: Path, job: dict[str, Any]) -> list[Path]:
    """Write a job's valid normalized test cases into the repository's test case library (`docs/test-cases/`)."""
    cases = job_cases(job)
    if not cases:
        return []
    return write_cases(root, cases)


def due_cases(job: dict[str, Any]) -> list[dict[str, Any]]:
    """Cases that should have tests by now: all of them, except in a multi-task
    feature where only finished tasks' cases (and untasked ones at the end) count."""
    cases = job_cases(job)
    tasks = (job.get("plan") or {}).get("tasks") or []
    if job.get("type") != "feature-plan" or not tasks:
        return cases
    done = {i + 1 for i in job.get("completed_task_indices") or []}
    all_done = len(done) >= len(tasks)
    return [c for c in cases if (c.get("task") in done) or (c.get("task") is None and all_done)]


MEASUREMENT_RE = re.compile(r"\b(?:coverage|baseline)\b.*\bmeasure(?:ment|d)?\b|\bmeasure\b.*\bcoverage\b", re.I)


def is_measurement(case: dict[str, Any]) -> bool:
    """A case that asks for the coverage figure to be measured: the Tests job does that itself, there is no test to write."""
    return bool(MEASUREMENT_RE.search(str(case.get("title") or "")))


def satisfied_cases(job: dict[str, Any]) -> dict[str, str]:
    """Case id -> how the job already did it, for measurement cases once coverage has been measured."""
    after = (job.get("coverage") or {}).get("after") if isinstance(job.get("coverage"), dict) else None
    if not isinstance(after, (int, float)):
        return {}
    return {c["id"]: f"Measured by the job: coverage is now {after:.1f}%" for c in job_cases(job) if is_measurement(c)}


def skipped_cases(job: dict[str, Any]) -> dict[str, str]:
    """Case id -> why the builder did not write a test for it."""
    return {c["case"]: str(c.get("reason") or "") for c in job.get("skipped_cases") or [] if isinstance(c, dict) and c.get("case")}


def missing_tests(root: Path, job: dict[str, Any]) -> list[dict[str, Any]]:
    """Due automated cases that aren't covered, each with its status attached."""
    due = [c for c in due_cases(job) if not is_manual(c)]
    if not due:
        return []
    cov = coverage(root, due)
    return [dict(c, _status=cov[c["id"]]["status"]) for c in due if cov[c["id"]]["status"] != "covered"]


def missing_tests_feedback(missing: list[dict[str, Any]]) -> str:
    lines = ["These planned test cases have no test in the code yet. Write the assigned test for each (or, if none "
             "is assigned, add one to the suite where it fits), check the expected result, and put the case id in "
             "a comment on the test (for example `// TC-141-01`):"]
    for c in missing:
        where = f" — write: {', '.join(c.get('tests') or [])}" if c.get("tests") else " — no test assigned; choose a suite"
        lines.append(f"- {c['id']} ({c['type']}): {c['title']} — expected: {c['expected']}{where}")
    return "\n".join(lines)


# --------------------------------------------------------------------------- prompt text

TEST_CASE_SCHEMA = """  "test_cases": [
    {
      "id": "string (OPTIONAL: keep the id when revising an existing case; omit for new cases)",
      "area": "string (feature area, e.g. Lobby, Checkout; reuse an existing area name when one fits)",
      "title": "string (what are you testing? short and action-oriented, e.g. \"Log in with valid password\")",
      "type": "functionality|user-interface|performance|integration|usability|database|security|user-acceptance",
      "scope": "unit|component|integration|end-to-end|system",
      "purpose": "functional|regression|contract|recovery|concurrency|security|accessibility|performance|acceptance|negative|boundary|ai-evaluation",
      "method": "automated|manual",
      "priority": "high|medium|low",
      "preconditions": ["string (what is needed before starting, e.g. \"User has an active account\")"],
      "steps": ["string (the exact actions, one per item, in order, e.g. \"Enter email\", \"Enter password\", \"Click submit\")"],
      "expected": "string (what should happen at the end, e.g. \"The dashboard loads\")",
      "covers": ["string (the acceptance criterion text this case verifies, copied verbatim)"],
      "invariant": "OPTIONAL string: a rule that must always hold (e.g. an item is never in two inventories) when this case guards one",
      "checks": ["OPTIONAL: names of existing required per-job test commands that must pass for this case"],
      "tests": ["string (REQUIRED for automated cases: existing or planned test, suite, or test plan in this project; never a command such as npm run test)"],
      "task": "integer (OPTIONAL, feature plans only: 1-based number of the task that implements it)"
    }
  ]"""

PLANNER_INSTRUCTIONS = f"""
### TEST CASES (MANDATORY — enforced by the orchestrator)
Your plan JSON MUST include a `test_cases` array, added alongside the other fields:
{TEST_CASE_SCHEMA}

Rules:
- Every acceptance criterion must be covered by at least one case; put the criterion's exact text in `covers`.
- Cover the happy path, edge cases (empty, limits, timing, concurrency) and failure/error paths. For a bug, include a
  regression case that fails before the fix and passes after.
- Select cases proportionally to the affected behavior, shared callers, dependencies, existing tests and risk. For persistent
  multiplayer state, consider duplicate and concurrent actions, disconnect and recovery, consistency across clients, and
  existing gameplay regressions. Include only applicable cases and reuse the project's test framework and existing coverage.
- Preserve enduring product invariants already stated in the product requirements or test library; cover affected invariants
  with existing or new cases. Treat real incident diagnostics as evidence for a sanitized regression reproducer when available.
- Every case has exactly one `type`, one of these eight standard categories:
  `functionality` (the feature does what it should), `user-interface` (screens, layout, controls),
  `performance` (speed, load, resource use), `integration` (parts or services working together),
  `usability` (ease of use), `database` (stored data, queries, migrations),
  `security` (access control, input handling, secrets) and `user-acceptance` (the user's acceptance).
  Choose the category that best fits; cover the categories that matter for this change.
- Each case is written as four plain things: a short, action-oriented `title`; `preconditions` (what is needed
  before starting); numbered-in-order `steps` (the exact actions); and the `expected` result. Nothing else is needed
  to read it.
- Separately record `scope` (unit, component, integration, end-to-end, system), `purpose` (the one main risk the case
  addresses: functional, regression, contract, recovery, concurrency, security, accessibility, performance, acceptance,
  negative, boundary or ai-evaluation; these help choose tests, no category is required), and
  `method` (automated or manual). The legacy `type` is a category, not the execution method. Automate usability and
  accessibility checks when practical; reserve manual checks for observations that need a person. Give manual cases clear
  steps. Every automated case must be tied to real tests via `tests`: reuse an existing suite or test when it already covers the
  behaviour, otherwise name the new test the builder should write (in the suite it belongs to).
- If an existing required per-job command produces a JUnit or TRX report for a case, name it in `checks` and assign
  the qualified test (suite and method) or suite reported there in `tests`. Do not invent command names or require new
  configuration to create a job.
- Keep cases concrete and independently checkable; the builder implements or extends the assigned tests.
- When the change introduces or alters a rule that must always hold (an action is never applied twice, a charge is never
  made twice, one user never reads another's records), put that rule in the `invariant` of the case that guards it. When
  the library below already lists a case that guards the rule, reuse its test in `tests` instead of writing another.
- For a bug, the plan's regression case (purpose `regression`, with the `steps` that make the bug happen and the `expected`
  result) is its reproduction: write the test so it fails on the unfixed code, then fix. Keep it small; a minor bug needs
  no investigation. When it can't be reproduced or reproducing it doesn't apply (a typo, a layout fix), add
  `"reproduction": {{"status": "unable_to_reproduce" or "not_applicable", "reason": "why"}}` to the plan instead.
- Plans without adequate test cases are sent back to you.
"""

VERIFIER_INSTRUCTIONS = """
### TEST CASE REVIEW
The plan's `test_cases` define what will be tested. Check that they cover every acceptance criterion, consider affected
behavior, dependencies, existing coverage and material risks (including state consistency, concurrency and recovery when
applicable), include edge and failure cases, and use appropriate scope, purpose and execution method. Prefer existing
frameworks and automate usability or accessibility when practical. They must use the standard categories
(functionality, user-interface, performance, integration, usability, database, security, user-acceptance). Raise
`concerns` (with the missing cases in `suggested_additions`) when coverage is inadequate.
"""



def prompt_block(cases: list[dict[str, Any]]) -> str:
    if not cases:
        return ""
    lines = ["Test cases to implement (from the test case library):",
             "Write an automated test for every automated case, and put its id in a comment on that test "
             "(e.g. `// TC-141-01` or `# TC-141-01`). The orchestrator checks for these ids after the build.",
             "Exercise observable behavior through existing production paths; simulate external dependencies at their boundaries. "
             "For a reported production failure, retain a sanitized, representative reproducer when the available evidence permits. "
             "Preserve approved requirements and existing regression tests.", ""]
    for c in cases:
        dimensions = case_dimensions(c)
        lines.append(f"- {c['id']} [{c['type']}, {c['priority']}; {dimensions['scope']}, {dimensions['purpose']}, {dimensions['method']}] {c['title']}")
        if c.get("preconditions"):
            lines.append(f"  Given: {'; '.join(c['preconditions'])}")
        if c.get("steps"):
            lines.append(f"  Steps: {'; '.join(c['steps'])}")
        lines.append(f"  Expected: {c['expected']}")
        if c.get("tests"):
            lines.append(f"  Covered by: {', '.join(c['tests'])}")
    return "\n".join(lines) + "\n"


def issue_section(cases: list[dict[str, Any]]) -> list[str]:
    if not cases:
        return []
    lines = ["", "## Test Cases"]
    for c in cases:
        tests = f" — _tests:_ {', '.join(c['tests'])}" if c.get("tests") else (" — ⚠️ _no test assigned_" if not is_manual(c) else "")
        lines.append(f"- **{c['id']}** ({c['type']}, {c['priority']}) {c['title']} — _expected:_ {c['expected']}{tests}")
    return lines


def _case_tokens(case: dict[str, Any], tokens: Any) -> tuple[set[str], set[str], set[str]]:
    """The words of what a library case says it covers, of the rule it protects, and of where it lives and what runs it."""
    return (tokens(" ".join(_list(case.get("covers")))), tokens(_text(case.get("invariant"))),
            tokens(f"{case.get('area', '')} {case.get('title', '')} {' '.join(_list(case.get('tests')))}"))


def library_tier(case: dict[str, Any], want: set[str], files: set[str], rules: set[str], tokens: Any) -> int:
    """How directly a library case bears on a request, 1 (most) to 6 (not at all):
    1 it covers a requirement the request names; 2 it protects an enduring rule the request touches; 3 it is a regression
    test of behaviour the request touches; 4 it is tested in a component the plan changes; 5 another functional match."""
    covers, invariant, where = _case_tokens(case, tokens)
    if want & covers:
        return 1
    if (invariant & (want | files)) or len(rules & (covers | invariant | where)) >= 2:
        return 2
    near = (want | files) & (covers | where)
    if case.get("purpose") == "regression" and near:
        return 3
    if files & where:
        return 4
    if want & where:
        return 5
    return 6


def library_index(root: Path, limit: int = 40, query: str = "", *, likely_files: Iterable[str] = (),
                  invariants: Iterable[str] = ()) -> str:
    """Compact list of existing cases for the planner, so it extends rather than duplicates. With more than `limit`, the
    ones that bear most on the request come first (`library_tier`), then the newest of the rest, and a closer match is never
    displaced by a newer case that has nothing to do with it."""
    from orchestrator import reuse_brief
    cases = load_library(root)
    if not cases:
        return ""
    selected = cases
    if len(cases) > limit:
        want, files = reuse_brief.tokens(query or ""), reuse_brief.tokens(" ".join(likely_files))
        touched = [reuse_brief.tokens(text) for text in invariants]
        rules = set().union(*(words for words in touched if words & (want | files)))  # only the rules this request touches
        ranked = sorted(enumerate(cases), key=lambda item: (library_tier(item[1], want, files, rules, reuse_brief.tokens), -item[0]))
        selected = [case for _, case in ranked[:limit]]
    lines = ["Existing test case library (reuse or extend; don't duplicate):"]
    for c in selected:
        tests = _list(c.get("tests"))
        rule = _text(c.get("invariant"))
        lines.append(f"- {c['id']} [{c.get('area')}/{c.get('type')}] {c.get('title')}"
                     + (f" (always holds: {rule[:120]})" if rule else "") + (f" (test: {tests[0]})" if tests else ""))
    if len(cases) > len(selected):
        lines.append(f"- ... ({len(cases) - len(selected)} more library cases omitted for brevity)")
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- CLI


def _root() -> Path:
    from orchestrator.project_config import find_project_root

    return find_project_root()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="orchestrator testcases", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="action", required=True)
    list_p = sub.add_parser("list", help="List the library with coverage")
    list_p.add_argument("--area")
    list_p.add_argument("--status", choices=list(STATUSES))
    list_p.add_argument("--json", action="store_true")
    sub.add_parser("show", help="Show one case").add_argument("id")
    sub.add_parser("check", help="Exit 1 if a job's automated cases lack tests").add_argument("job_file")
    manual_p = sub.add_parser("manual", help="Print the manual checklist")
    manual_p.add_argument("--area")
    args = parser.parse_args(argv)

    root = _root()
    if args.action == "check":
        job = json.loads(Path(args.job_file).read_text(encoding="utf-8"))
        missing = missing_tests(root, job)
        if missing:
            print(missing_tests_feedback(missing))
            return 1
        print(f"All {len(job_cases(job))} test cases for this job are covered or manual.")
        return 0

    cases = load_library(root)
    if getattr(args, "area", None):
        cases = [c for c in cases if slug(c.get("area", "")) == slug(args.area)]
    if args.action == "show":
        case = next((c for c in cases if c["id"] == args.id), None)
        if not case:
            print(f"No test case {args.id}.")
            return 1
        case["coverage"] = coverage(root, [case])[case["id"]]
        print(json.dumps(case, indent=2))
        return 0
    if args.action == "manual":
        for c in (c for c in cases if is_manual(c)):
            print(f"[ ] {c['id']}  {c['title']}")
            for step in c.get("steps", []):
                print(f"      - {step}")
            print(f"      Expect: {c['expected']}\n")
        return 0

    cov = coverage(root, cases)
    rows = [dict(c, coverage=cov[c["id"]]) for c in cases if not args.status or cov[c["id"]]["status"] == args.status]
    if args.json:
        print(json.dumps(rows))
        return 0
    for c in rows:
        tests = ", ".join(c["coverage"]["assigned"]) or ("—" if is_manual(c) else "NO TEST ASSIGNED")
        print(f"{c['id']:12} {c['coverage']['status']:10} {c.get('area', ''):16} {c['title']}  [{tests}]")
    totals = summarize(cases, cov)
    print(f"\n{totals['total']} cases: {totals['covered']} covered, {totals['planned']} with a test still to write, "
          f"{totals['unassigned']} with no test assigned, {totals['manual']} manual")
    if totals["unassigned"]:
        print(f"\033[93m⚠ {totals['unassigned']} automated case(s) have no unit/integration test assigned:\033[0m")
        for c in cases:
            if cov[c["id"]]["status"] == "unassigned":
                print(f"  - {c['id']} {c['title']}")
    return 1 if totals["unassigned"] and args.status is None else 0


if __name__ == "__main__":
    raise SystemExit(main())
