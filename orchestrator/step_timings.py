"""How long each step of each task took, where and with what: the measurements compute placement learns from
(design, "Observations and learning"; milestone 1 records them, later milestones use them).

One JSON line per step in `<runtime>/state/step_timings.jsonl`, on the computer that ran it:

    {"at", "job", "task", "step", "seconds", "ok", "computer", "model", "attempt", ...}

- `step`: "ai" (the agent's turn), "build", "test" (the main test command), or "remote": a task that ran on another
  computer, its whole round trip, with `ran_on` (that computer keeps the detailed steps); or "wait": time a job
  waited before it could start, with `reason` ("folder": another job had the project folder); or "remote_fallback": a
  task a helper started whose work was thrown away (`reason`: timed_out, set_aside, not_applied, failed, disk_full).
- `attempt`: "first" for a task's first AI turn, "repair" for a fix attempt, so repair cost is measured on its own.
- `task`: the plan task number when the step belongs to one (a parallel task's job id ends in `_task_<n>`).
- `reasoning`, `compute`, `risk`: the task's profile (task_profile), so like is compared with like.
- Nothing about the project's content: no prompts, output, file names or commands.

Recording never fails a job: any error is swallowed. The file keeps its newest MAX_LINES lines.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any

MAX_LINES = 5000
_LOCK = threading.Lock()


def path(runtime: Path) -> Path:
    return runtime / "state" / "step_timings.jsonl"


def computer() -> str:
    try:
        from orchestrator import account
        return str((account.load_machine() or {}).get("name") or account.default_name())
    except Exception:
        return ""


def _task(job: dict[str, Any]) -> int | None:
    found = re.search(r"_task_(\d+)$", str(job.get("job_id") or ""))
    return int(found.group(1)) if found else None


def entry(job: dict[str, Any], step: str, seconds: float, *, ok: bool | None = None, model: str | None = None,
          attempt: str | None = None, now: float | None = None, **extra: Any) -> dict[str, Any]:
    number = _task(job)
    profiles = job.get("task_profiles") if isinstance(job.get("task_profiles"), list) else []
    shape = next((p for p in profiles if isinstance(p, dict) and p.get("task") == number), {}) if number else {}
    row = {"at": round(now if now is not None else time.time(), 3), "job": job.get("task_of") or job.get("job_id"),
           "task": number, "step": step, "seconds": round(max(0.0, float(seconds)), 2), "ok": ok,
           "computer": computer(), "model": model, "attempt": attempt,
           "reasoning": shape.get("reasoning"), "compute": shape.get("compute"), "risk": shape.get("risk"),
           "job_type": job.get("type")}
    row.update({k: v for k, v in extra.items() if isinstance(v, (str, int, float, bool)) or v is None})
    return row


def record(runtime: Path, job: dict[str, Any], step: str, seconds: float, **fields: Any) -> None:
    try:
        line = json.dumps(entry(job, step, seconds, **fields), sort_keys=True)
        file = path(runtime)
        with _LOCK:
            file.parent.mkdir(parents=True, exist_ok=True)
            with open(file, "a", encoding="utf-8") as stream:
                stream.write(line + "\n")
            if file.stat().st_size > MAX_LINES * 400:  # roughly MAX_LINES lines: trim to the newest
                lines = file.read_text(encoding="utf-8").splitlines()[-MAX_LINES:]
                temporary = file.with_suffix(".tmp")
                temporary.write_text("\n".join(lines) + "\n", encoding="utf-8")
                os.replace(temporary, file)
    except Exception:
        pass


def task_seconds(history: list[dict[str, Any]]) -> dict[tuple[str, int, str], dict[str, Any]]:
    """Each task's own time where it ran, in the order first seen: {(job, task, computer): {"seconds", "compute"}}, the
    first attempt's AI turn plus its builds and tests (fix attempts left out). What placement estimates from, what its
    estimates are checked against (calibration), and the Analytics page's typical task time."""
    totals: dict[tuple[str, int, str], dict[str, Any]] = {}
    for row in history:
        if row.get("task") is None or row.get("attempt") == "repair" or row.get("step") not in ("ai", "build", "test"):
            continue
        entry = totals.setdefault((str(row.get("job")), int(row["task"]), str(row.get("computer") or "")),
                                  {"seconds": 0.0, "compute": row.get("compute")})
        entry["seconds"] += float(row.get("seconds") or 0)
    return totals


def typical_ai_seconds(history: list[dict[str, Any]], model: str, *, newest: int = 30, at_least: int = 3) -> float | None:
    """How long `model`'s first-attempt AI turns usually take here: the median of its last `newest` successful ones, or None
    until `at_least` have been seen (a guess from one or two would make the progress bar look sure of itself)."""
    seconds = [float(r["seconds"]) for r in history
               if r.get("step") == "ai" and r.get("model") == model and r.get("ok") and r.get("attempt") != "repair"
               and isinstance(r.get("seconds"), (int, float)) and r["seconds"] > 0][-newest:]
    if len(seconds) < at_least:
        return None
    seconds.sort()
    middle = len(seconds) // 2
    return seconds[middle] if len(seconds) % 2 else (seconds[middle - 1] + seconds[middle]) / 2


def load(runtime: Path) -> list[dict[str, Any]]:
    rows = []
    try:
        for line in path(runtime).read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                rows.append(row)
    except OSError:
        pass
    return rows

