"""Structured events a run reports about who controls a job and how its tasks are handed out and taken in.

The worker prints one `[run-event] {json}` line for each (the way it already prints `[task-attempt]` lines); the run's timeline
reads them back, live or from a saved log, into the events of its diagnostics export. One place defines the kinds and the
shape, so the worker that writes them and the timeline that reads them can't drift apart.

    ownership_acquired / ownership_refused / ownership_released / ownership_lost   who controls the job
    task_dispatched         a task was handed to a computer (here, or a helper)
    result_accepted         a parallel task's result was put into the project
    result_deferred         it overlapped another task's result: set aside, and the task runs again on top of that work
    integration_failed      its result could not be put in (the project moved, or has changes of its own)
    task_stopped            a task's run was ended by a stop before it finished
    instructions            which instruction files an AI call was given, and what of them was left out (project_instructions)
    job_created             a new job's file exists, and its id (`orchestrator job create` reads it)
"""
from __future__ import annotations

import json
import time
from typing import Any

MARKER = "[run-event] "
KINDS = frozenset({"ownership_acquired", "ownership_refused", "ownership_released", "ownership_lost", "task_dispatched",
                   "result_accepted", "result_deferred", "integration_failed", "task_stopped", "instructions", "job_created"})
_SCALARS = (str, int, float, bool)


def line(kind: str, /, **fields: Any) -> str:
    """The marker line for an event. Only plain values travel (text is cut short), so a line is always one short line of JSON."""
    if kind not in KINDS:
        raise ValueError(f"unknown run event {kind!r}")
    clean = {k: (v[:300] if isinstance(v, str) else v) for k, v in fields.items() if v is not None and isinstance(v, _SCALARS)}
    for key, value in fields.items():  # a short list of plain values (files, task ids) is allowed too
        if isinstance(value, (list, tuple)) and all(isinstance(x, _SCALARS) for x in value):
            clean[key] = [x[:200] if isinstance(x, str) else x for x in value[:20]]
    return MARKER + json.dumps({"event": kind, "at": round(time.time(), 3), **clean}, ensure_ascii=False)


def emit(kind: str, /, **fields: Any) -> None:
    print_line(line(kind, **fields))


def print_line(text: str) -> None:
    """Print a marker line in one write. `print` writes the line break apart, and tasks running at once would join two lines into one."""
    print(text + "\n", end="", flush=True)


def parse(text: str) -> dict[str, Any] | None:
    """The event on a log line, or None for any other line (or a damaged one)."""
    if not text.startswith(MARKER):
        return None
    try:
        payload = json.loads(text[len(MARKER):])
    except ValueError:
        return None
    if not isinstance(payload, dict) or payload.get("event") not in KINDS:
        return None
    return payload
