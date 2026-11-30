"""How far off placement's estimates have been, and the margin that follows (compute placement milestone 6: thresholds
calibrated from outcomes).

Every placement decision keeps its estimate for the computer it chose (`job["placement"]["decisions"]`); step timings
record how long the task actually took there (its AI turn, builds and tests). Comparing the two over recent tasks gives
each computer's typical error. Placement then asks a helper to beat this computer by at least that share of the time
(never less than the design's 15%), so a saving smaller than the usual error isn't mistaken for a real one.
"""
from __future__ import annotations

from statistics import median
from typing import Any

MIN_COMPARED = 10      # tasks needed before the error changes the margin
BASE_SHARE = 0.15
MAX_SHARE = 0.5        # never ask for more than half the time saved, however noisy the estimates


def actual_seconds(history: list[dict[str, Any]]) -> dict[tuple[str, int, str], float]:
    """{(job, task, computer): seconds} for first attempts: the AI turn plus its builds and tests."""
    totals: dict[tuple[str, int, str], float] = {}
    for row in history:
        if row.get("task") is None or row.get("attempt") == "repair" or row.get("step") not in ("ai", "build", "test"):
            continue
        key = (str(row.get("job")), int(row["task"]), str(row.get("computer") or ""))
        totals[key] = totals.get(key, 0.0) + float(row.get("seconds") or 0)
    return totals


def compared(jobs: list[dict[str, Any]], history: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """[{computer, predicted, actual, error}] for each decided task that has run, `error` as a share of the actual."""
    actual = actual_seconds(history)
    found = []
    for job in jobs:
        for decision in (job.get("placement") or {}).get("decisions") or []:
            ran_on = decision.get("ran_on") or decision.get("chosen")
            estimate = next((e for e in decision.get("estimates") or [] if e.get("name") == ran_on), None)
            seconds = actual.get((str(job.get("job_id")), int(decision.get("task") or 0), str(ran_on or "")))
            if estimate and seconds and seconds > 0 and estimate.get("parts"):
                predicted = float(estimate["parts"].get("execution") or 0)  # setup and handoff aren't in step timings
                found.append({"computer": ran_on, "predicted": predicted, "actual": seconds,
                              "error": abs(predicted - seconds) / seconds})
    return found


def summary(rows: list[dict[str, Any]]) -> dict[str, dict[str, float]]:
    """{computer: {"tasks": n, "typical_error": median share}}."""
    by_computer: dict[str, list[float]] = {}
    for row in rows:
        by_computer.setdefault(row["computer"], []).append(row["error"])
    return {c: {"tasks": len(errors), "typical_error": round(median(errors), 3)} for c, errors in by_computer.items()}


def margin_share(rows: list[dict[str, Any]]) -> float:
    """The share of time a move must save: the typical error once there are enough comparisons, within bounds."""
    if len(rows) < MIN_COMPARED:
        return BASE_SHARE
    return round(min(MAX_SHARE, max(BASE_SHARE, median(r["error"] for r in rows))), 3)
