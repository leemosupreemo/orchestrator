"""Normalize analyzer diagnostics for the engineering quality gate."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any


_TEXT = re.compile(r"(?P<path>.+?):(?P<line>\d+)(?::(?P<column>\d+))?:\s*(?P<message>\S.*)")
_JSON_PREFIX = re.compile(r'^(?:\{|\[\s*(?:\{|\]|"|$))')
_SEVERITY = {1: "warning", 2: "error", "warning": "warning", "error": "error"}


@dataclass(frozen=True)
class Diagnostic:
    path: str
    rule: str
    message: str
    line: int | None
    column: int | None
    severity: str

    @property
    def identity(self) -> tuple[str, str, str]:
        return self.path, self.rule, self.message


def _coordinate(value: Any) -> int | None:
    return value if type(value) is int and value > 0 else None


def _diagnostic(path: Any, rule: Any, message: Any, line: Any = None,
                column: Any = None, severity: Any = None) -> Diagnostic:
    if not isinstance(path, str) or not path.strip() or "\0" in path:
        raise ValueError("missing diagnostic path")
    if not isinstance(message, str) or not message.strip():
        raise ValueError("missing diagnostic message")
    severity = severity.lower() if isinstance(severity, str) else severity if type(severity) is int else None
    return Diagnostic(path, rule if isinstance(rule, str) else "", message.strip(),
                      _coordinate(line), _coordinate(column), _SEVERITY.get(severity, ""))


def _json_diagnostics(output: str) -> list[Diagnostic]:
    reports = json.loads(output)
    if isinstance(reports, dict) and isinstance(reports.get("generalDiagnostics"), list):
        items = []
        for row in reports["generalDiagnostics"]:
            if not isinstance(row, dict) or not isinstance(row.get("range"), dict):
                raise ValueError("invalid Pyright diagnostic")
            start = row["range"].get("start")
            if not isinstance(start, dict) or not all(type(start.get(k)) is int for k in ("line", "character")):
                raise ValueError("invalid Pyright location")
            items.append(_diagnostic(row.get("file"), row.get("rule"), row.get("message"),
                                     start["line"] + 1, start["character"] + 1, row.get("severity")))
        return items
    if not isinstance(reports, list):
        raise ValueError("expected a list of diagnostics")
    found = []
    for report in reports:
        if not isinstance(report, dict):
            raise ValueError("invalid diagnostic")
        if "filename" in report:  # Ruff
            location = report.get("location")
            if not isinstance(location, dict):
                location = {}
            found.append(_diagnostic(report["filename"], report.get("code"), report.get("message"),
                                     location.get("row"), location.get("column"), report.get("severity")))
        elif "filePath" in report:  # ESLint groups diagnostics by file.
            messages = report.get("messages")
            if not isinstance(messages, list):
                raise ValueError("invalid ESLint messages")
            for message in messages:
                if not isinstance(message, dict):
                    raise ValueError("invalid ESLint message")
                found.append(_diagnostic(report["filePath"], message.get("ruleId"), message.get("message"),
                                         message.get("line"), message.get("column"), message.get("severity")))
        elif "rule_id" in report:  # SwiftLint
            found.append(_diagnostic(report.get("file"), report["rule_id"], report.get("reason"),
                                     report.get("line"), report.get("character"), report.get("severity")))
        else:
            raise ValueError("unsupported analyzer JSON output")
    return found


def diagnostics(result: dict, root: Path, cwd: str, tracked: set[str]) -> list[Diagnostic] | None:
    """Return findings attached to tracked paths, or None when a trustworthy comparison is unavailable."""
    if result["status"] not in {"passed", "failed"}:
        return None
    output = result["output"].strip()
    try:
        if _JSON_PREFIX.match(output):
            records = _json_diagnostics(output)
        else:
            records = [_diagnostic(match["path"], "", match["message"], int(match["line"]),
                                   int(match["column"]) if match["column"] else None)
                       for line in output.splitlines() if (match := _TEXT.fullmatch(line.strip()))]
    except ValueError:
        return None

    found = []
    for record in records:
        try:
            path = (root / cwd / record.path).resolve().relative_to(root).as_posix()
        except (ValueError, RuntimeError, OSError):
            continue
        if path in tracked:
            found.append(replace(record, path=path))
    return found if found or result["status"] == "passed" else None
