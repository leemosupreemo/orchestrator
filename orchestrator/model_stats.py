"""Each model's track record on this project, from what actually ran (compute placement milestone 6: learning from
history).

A task "passed first time" when the first test run after its builder's first turn passed (or, with no test run, the
first build). Fix attempts come later and don't count as first time. Records come from step_timings: the builder's AI
turn names the model, and the task's profile its reasoning level, so a model is judged only against tasks like the one
in hand. Environment trouble (a missing tool, a full disk) pauses a job as a blocker without a test run, so it doesn't
count against the model.

Used by model_router.builder_for_task: a cheaper model whose first-time rate at a reasoning level is under MIN_RATE,
measured on at least MIN_SAMPLES tasks, isn't given that kind of task. With fewer samples nothing is ruled out, so a new
model is never written off before it has a record. The failures must also come from at least MIN_FAILED_JOBS different
jobs (one job's tasks fail together for shared reasons: a broken environment, one bad requirement, a provider outage that
interrupted it), and only the newest RECENT tasks count, so a model that has improved is not held to its past. A model that
has met the bar (`proven_for`) is preferred among otherwise equal choices.
"""
from __future__ import annotations

from typing import Any

MIN_SAMPLES = 5
MIN_RATE = 0.7
MIN_FAILED_JOBS = 2
RECENT = 20


def track_record(history: list[dict[str, Any]]) -> dict[str, dict[str, dict[str, float]]]:
    """{model: {reasoning level: {"tasks": n, "first_time": rate, "ai_seconds": median}}} from step timing rows."""
    from statistics import median
    tasks: dict[tuple, dict[str, Any]] = {}
    for row in sorted(history, key=lambda r: float(r.get("at") or 0)):
        if row.get("task") is None or not row.get("job"):
            continue
        key = (row["job"], row["task"])
        entry = tasks.setdefault(key, {})
        if row.get("step") == "ai" and row.get("attempt") == "first" and "model" not in entry:
            entry.update(model=row.get("model"), reasoning=row.get("reasoning") or "unknown", ai=float(row.get("seconds") or 0))
        elif row.get("step") in ("test", "build") and "model" in entry and "verdict" not in entry:
            if row["step"] == "test":
                entry["verdict"] = bool(row.get("ok"))
            else:
                entry.setdefault("build", bool(row.get("ok")))
                if row.get("ok") is False:
                    entry["verdict"] = False  # a failed build: the tests never ran
    grouped: dict[tuple, list[dict[str, Any]]] = {}
    for (job, _task), entry in tasks.items():
        verdict = entry.get("verdict", entry.get("build"))
        if entry.get("model") and verdict is not None:
            grouped.setdefault((entry["model"], entry["reasoning"]), []).append({**entry, "passed": verdict, "job": job})
    record: dict[str, dict[str, dict[str, float]]] = {}
    for (model, level), rows in grouped.items():
        rows = rows[-RECENT:]
        record.setdefault(model, {})[level] = {
            "tasks": len(rows), "first_time": round(sum(r["passed"] for r in rows) / len(rows), 3),
            "ai_seconds": round(median(r["ai"] for r in rows), 1),
            "failed_jobs": len({r["job"] for r in rows if not r["passed"]})}
    return record


def unproven_for(record: dict[str, Any], model: str, level: str) -> bool:
    """Whether `model` has shown it doesn't do this level of task well here: enough recent samples, a low first-time rate, and
    failures in more than one job (so one job's shared trouble is never taken for the model's limit)."""
    stats = (record.get(model) or {}).get(level) or {}
    return (stats.get("tasks", 0) >= MIN_SAMPLES and stats.get("first_time", 1.0) < MIN_RATE
            and stats.get("failed_jobs", 0) >= MIN_FAILED_JOBS)


def proven_for(record: dict[str, Any], model: str, level: str) -> bool:
    """Whether `model` has passed enough tasks like this first time, here, to be preferred."""
    stats = (record.get(model) or {}).get(level) or {}
    return stats.get("tasks", 0) >= MIN_SAMPLES and stats.get("first_time", 0.0) >= MIN_RATE
