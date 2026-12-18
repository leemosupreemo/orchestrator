"""Tells the tests in a test command from the acceptance checks chained after them.

A builder often ends a test command with a check of the finished product: `pytest tests && python3 tools/verify_level.py`. Run as one
command, a failed check reads as failed tests. `split` gives the two apart, so each can run and be reported as what it is; they still run
in order and stop at the first failure, as the shell would. A command that can't safely be taken apart is left whole.
"""
from __future__ import annotations

import re
import shlex
from pathlib import PurePath
from typing import Any, NamedTuple

from orchestrator import test_results

_RUNNER = re.compile(r"(?:^|[^a-z])(?:tests?|pytest|unittest|jest|vitest|mocha|rspec|phpunit|ctest|xctest|playwright|tox|nox)(?:[^a-z]|$)", re.I)
# What changes the shell for what follows. Leading ones are repeated for each part; anywhere else the command stays whole.
_SETUP = frozenset({"cd", "export", "source", ".", "set", "unset", "umask", "ulimit"})
_SHELL_ONLY = frozenset({"pushd", "popd", "eval", "alias", "trap", "shopt", "declare", "local", "readonly", "exec", "exit", "if", "for", "while",
                         "until", "case", "function", "!", "[[", "{"})
_ASSIGNMENT = re.compile(r"[A-Za-z_]\w*=")
_NAMED_FAILURE = re.compile(r"(?m)^\s*(?:FAIL(?:ED)?|ERROR|❌|✗|✘)[ \t:]+([A-Za-z][\w./-]{0,59})")
_UNITTEST_NAME = re.compile(r"(?m)^(\w+ \([\w.]+\))")
CHECK_FAILED = "Acceptance check failed:"


class Split(NamedTuple):
    tests: list[str]
    checks: list[str]


def _chain(command: str) -> list[str] | None:
    """The commands joined by `&&`, or None when anything else in it could make running them apart mean something different."""
    if "$(" in command or "`" in command or "<<" in command or "\n" in command.strip():
        return None
    parts, start, quote, i = [], 0, "", 0
    while i < len(command):
        char = command[i]
        if char == "\\" and quote != "'":
            i += 2
            continue
        if quote:
            quote = "" if char == quote else quote
        elif char in "'\"":
            quote = char
        elif char in ";()#" or command.startswith("||", i):
            return None
        elif command.startswith("&&", i):
            parts.append(command[start:i].strip())
            i = start = i + 2
            continue
        elif char == "&" and command[i - 1:i] not in (">", "<") and command[i + 1:i + 2] != ">":
            return None
        i += 1
    parts.append(command[start:].strip())
    return parts if not quote and all(parts) else None


def _words(part: str) -> list[str]:
    try:
        return shlex.split(part)
    except ValueError:
        return []


def plain_commands(command: str) -> list[str]:
    """Each command of a chain that stands on its own: [] when any of them changes the folder, variables or shell for the others."""
    parts = _chain(command or "") or []
    words = [_words(part) for part in parts]
    return [] if not all(words) or any(_is_setup(w) or w[0] in _SHELL_ONLY for w in words) else [" ".join(part.split()) for part in parts]


def _is_setup(words: list[str]) -> bool:
    return words[0] in _SETUP or all(_ASSIGNMENT.match(word) for word in words)


def _program(words: list[str]) -> list[str]:
    """The words that say what is run: the names of programs and scripts, not the folders they are in or the options they are given."""
    return [PurePath(word).name for word in words if not word.startswith("-") and not _ASSIGNMENT.match(word)]


def split(command: str) -> Split | None:
    """The tests and the checks after them, or None when the command has no such checks or has to run whole."""
    parts = _chain(command or "")
    words = [_words(part) for part in parts or []]
    if not words or not all(words) or any(w[0] in _SHELL_ONLY for w in words):
        return None
    lead = next((i for i, w in enumerate(words) if not _is_setup(w)), len(words))
    if any(_is_setup(w) for w in words[lead:]):
        return None
    tests = [i for i in range(lead, len(words)) if any(_RUNNER.search(name) for name in _program(words[i]))]
    if not tests or tests[-1] == len(words) - 1:
        return None
    before = "".join(f"{part} && " for part in parts[:lead])
    return Split([before + part for part in parts[lead:tests[-1] + 1]], [before + part for part in parts[tests[-1] + 1:]])


def counts(outputs: list[str]) -> dict[str, Any] | None:
    """What several test commands reported, added up. None when none of them gave counts."""
    read = [c for c in (test_results.parse_dotnet_output(o) or test_results.parse_python_output(o) for o in outputs) if c]
    return test_results.combine(read) if read else None


def passed_note(outputs: list[str]) -> str:
    """"65 tests passed". A test that several of the commands ran counts once, where their output names the tests."""
    total = counts(outputs)
    if not total or not total["passed_count"]:
        return ""
    number, named = total["passed_count"], [_UNITTEST_NAME.findall(output) for output in outputs]
    if sum(map(len, named)) == total["total_run"] == number:
        number = len({name for names in named for name in names})
    return f"{number} test{'' if number == 1 else 's'} passed"


def check_name(command: str) -> str:
    """The script or program a check runs: `verify_level.py` for `cd app && python3 tools/verify_level.py --all`."""
    words = _words((_chain(command) or [command])[-1])
    names = _program(words)
    return next((name for name in names if re.search(r"\.\w{1,4}$", name)), names[0] if names else "check")[:60]


def failure_reason(command: str, output: str) -> str:
    """"verify_level.py: textures", with what the check itself said failed, where it names it."""
    named = list(dict.fromkeys(_NAMED_FAILURE.findall(re.sub(r"\x1b\[[0-9;]*m", "", output or ""))))
    return check_name(command) + (f": {', '.join(named[:3])}" + (f" and {len(named) - 3} more" if len(named) > 3 else "") if named else "")


def failure_header(command: str, output: str, tests_note: str) -> str:
    """The first lines of the test log when a check failed, for whoever fixes it and for the job's page (`failed_check`)."""
    return f"{CHECK_FAILED} {failure_reason(command, output)}\nCommand: {command}\nThe tests before it passed{f' ({tests_note})' if tests_note else ''}."


def failed_check(log: str) -> str:
    """The check a test log says failed, or ""."""
    first = (log or "").split("\n", 1)[0]
    return first[len(CHECK_FAILED):].strip() if first.startswith(CHECK_FAILED) else ""
