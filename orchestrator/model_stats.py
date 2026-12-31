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


def identity(route: str) -> str:
    """Treat the same weights on two gateways as one model for review independence."""
    from orchestrator.free_gateways import approved
    if approved(route) or route.startswith(("openrouter/", "opencode/")):
        name = route.rsplit("/", 1)[-1].removesuffix(":free").removesuffix("-free")
        return {"deepseek-v4.1-flash-1214": "deepseek-v4.1-flash",
                "nemotron-3-ultra-550b-a55b": "nemotron-3-ultra"}.get(name, name)
    return route


def benchmark_results(trials: list[dict], met: str, missed: str) -> dict:
    """Only attribute real browser decisions to a known builder and a distinct judge."""
    from statistics import median
    grouped: dict[str, list] = {}
    for row in trials:
        builder, judge = row["builder"], row["judge"]
        if (builder and judge and identity(builder) != identity(judge) and row["used"]
                and row["verdict"] in (met, missed)):
            grouped.setdefault(builder, []).append(row)
    return {builder: {"samples": len(rows), "cases": len({t["case"] for t in rows}),
                      "intent_met": sum(t["verdict"] == met for t in rows),
                      "verified": sum(bool(t["verified"]) for t in rows),
                      "false_completions": sum(t["verified"] and t["verdict"] == missed for t in rows),
                      "median_minutes": median(t["minutes"] for t in rows),
                      "successful_minutes": median([t["minutes"] for t in rows if t["verdict"] == met] or [0])}
            for builder, rows in grouped.items()}


def _builder_score(row: dict[str, Any]) -> float:
    """Reliability dominates. Only successful builds contribute to the bounded time bonus."""
    import math
    matches = row["intent_met"]
    minutes = row.get("successful_minutes", 0)
    bonus = 0.0
    if matches and isinstance(minutes, (int, float)) and math.isfinite(minutes) and minutes > 0:
        bonus = .05 * (matches / row["samples"]) / (1 + minutes / 10)
    return (2 * matches - row["samples"] - row["false_completions"]) / row["samples"] + bonus


def builder_preferences() -> dict[str, float]:
    """A small tie-breaker from the latest complete independent benchmark on this computer."""
    import json
    from orchestrator.project_config import user_state_dir
    try:
        results = json.loads((user_state_dir() / "builder-benchmark.json").read_text(encoding="utf-8"))
        return {mid: _builder_score(r)
                for mid, r in results.items() if r["samples"] >= MIN_SAMPLES and r["cases"] >= 2
                and 0 <= r["intent_met"] <= r["samples"] and 0 <= r["false_completions"] <= r["samples"]}
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
        return {}
