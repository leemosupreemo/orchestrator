"""Whether working across computers is paying off: the success measures from the compute placement design ("Measuring
success"), for the Analytics page. Computed from what this computer recorded (step_timings) and its jobs' placement
decisions; nothing is estimated or sent anywhere.

- Time to a result: per job, from its first recorded step to the end of its last passing test run (median and the
  slowest tenth). The design's primary measure, approximated from step timings: queueing before the first step isn't seen.
- Work on other computers: tasks that ran on a helper (`remote` steps), and their typical round trip next to a typical
  task here.
- Estimates: placement's typical error (calibration.py) and the margin it sets.
- Models: each model's first-time pass rate on this project (model_stats.py).
"""
from __future__ import annotations

from statistics import median
from typing import Any

from orchestrator import calibration, model_stats

WINDOW_DAYS = 30


def _percentile(values: list[float], share: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(round(share * (len(ordered) - 1))))]


def report(history: list[dict[str, Any]], jobs: list[dict[str, Any]], now: float) -> dict[str, Any]:
    recent = [r for r in history if now - float(r.get("at") or 0) < WINDOW_DAYS * 86400]
    spans: dict[str, list[float]] = {}
    passed_at: dict[str, float] = {}
    for row in recent:
        job = str(row.get("job") or "")
        start, end = float(row.get("at") or 0), float(row.get("at") or 0) + float(row.get("seconds") or 0)
        span = spans.setdefault(job, [start, end])
        span[0], span[1] = min(span[0], start), max(span[1], end)
        if row.get("step") in ("test", "remote") and row.get("ok"):
            passed_at[job] = max(passed_at.get(job, 0.0), end)
    to_result = [passed_at[job] - spans[job][0] for job in passed_at if passed_at[job] > spans[job][0]]
    remote = [float(r.get("seconds") or 0) for r in recent if r.get("step") == "remote"]
    here: dict[tuple, float] = {}
    for row in recent:
        if row.get("task") is not None and row.get("step") in ("ai", "build", "test") and row.get("attempt") != "repair":
            key = (row.get("job"), row.get("task"))
            here[key] = here.get(key, 0.0) + float(row.get("seconds") or 0)
    compared = calibration.compared(jobs, history)
    record = model_stats.track_record(history)
    return {
        "window_days": WINDOW_DAYS,
        "jobs_with_result": len(to_result),
        "median_to_result": round(median(to_result)) if to_result else None,
        "p90_to_result": round(_percentile(to_result, 0.9)) if to_result else None,
        "tasks_here": len(here),
        "tasks_elsewhere": len(remote),
        "by_computer": _by_computer(recent),
        "median_task_here": round(median(here.values())) if here else None,
        "median_task_elsewhere": round(median(remote)) if remote else None,
        "estimates_compared": len(compared),
        "typical_error": round(median(r["error"] for r in compared), 3) if compared else None,
        "margin_share": calibration.margin_share(compared),
        "models": sorted(({"model": model, "level": level, **stats} for model, levels in record.items()
                          for level, stats in levels.items()), key=lambda m: (-m["tasks"], m["model"]))[:8],
    }


def _by_computer(rows: list[dict[str, Any]]) -> dict[str, int]:
    """Tasks per computer that ran them: this computer's own, and each helper's remote ones."""
    tasks: dict[str, set] = {}
    for row in rows:
        if row.get("task") is None:
            continue
        where = row.get("ran_on") if row.get("step") == "remote" else row.get("computer")
        tasks.setdefault(str(where or "this computer"), set()).add((row.get("job"), row.get("task")))
    return {name: len(found) for name, found in sorted(tasks.items(), key=lambda kv: -len(kv[1]))}
