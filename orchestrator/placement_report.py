"""Whether working across computers is paying off: the success measures from the compute placement design ("Measuring
success"), for the Analytics page. Computed from what this computer recorded (step_timings) and its jobs' placement
decisions; nothing is estimated or sent anywhere.

- Time to a result: per job, from its first recorded step to the end of its last passing test run (median and the
  slowest tenth), a wait for the project folder included. The design's primary measure, from step timings.
- Work on other computers: tasks that ran on a helper (`remote` steps), and their typical round trip next to a typical
  task here.
- Remote overhead: of a remote task's round trip, the part that wasn't the task running on the helper (its setup,
  hand-back, and the owner's publishing, lease, polling and applying), from the helper's own timing.
- Waiting: how long jobs waited before they could start (`wait` steps) and how many had to.
- Estimates: placement's typical error (calibration.py) and the margin it sets.
- Models: each model's first-time pass rate on this project (model_stats.py).
- Guardrails: work on other computers thrown away (results that wouldn't apply here, timeouts, set-aside results,
  full disks) and the helper time lost; tasks needing a fix-up attempt here; remote tasks that came back failing;
  regressions (a plan's tasks passed one by one but not together: its final check failed) and review findings left
  unresolved after the automatic fix, each for jobs that moved work and jobs that didn't; and the times a person said a
  computer felt slow (Settings -> Machines), with how many came while it was working on a job.
- If Act had been on: the recorded decisions replayed (`simulate`), and in Trial mode the measured time to a result of
  the jobs that acted next to those that didn't (`trial`).
"""
from __future__ import annotations

import json
from pathlib import Path
from statistics import median
from typing import Any

from orchestrator import calibration, model_stats

WINDOW_DAYS = 30


def _percentile(values: list[float], share: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(round(share * (len(ordered) - 1))))]


def report(history: list[dict[str, Any]], jobs: list[dict[str, Any]], now: float,
           slow: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    recent = [r for r in history if now - float(r.get("at") or 0) < WINDOW_DAYS * 86400]
    spans: dict[str, list[float]] = {}
    passed_at: dict[str, float] = {}
    for row in recent:
        job = str(row.get("job") or "")
        start, end = float(row.get("at") or 0), float(row.get("at") or 0) + float(row.get("seconds") or 0)
        if row.get("step") == "wait":  # recorded when the wait ended
            start, end = start - float(row.get("seconds") or 0), start
        span = spans.setdefault(job, [start, end])
        span[0], span[1] = min(span[0], start), max(span[1], end)
        if row.get("step") in ("test", "remote") and row.get("ok"):
            passed_at[job] = max(passed_at.get(job, 0.0), end)
    by_job = {job: passed_at[job] - spans[job][0] for job in passed_at if passed_at[job] > spans[job][0]}
    to_result = list(by_job.values())
    remote = [float(r.get("seconds") or 0) for r in recent if r.get("step") == "remote"]
    # Where a remote task's time went: the helper's own setup, run and hand-back, and the rest of the round trip
    # (publishing the starting code, asking for a lease, polling, fetching and applying) as overhead.
    parts = [r for r in recent if r.get("step") == "remote" and isinstance(r.get("remote_run"), (int, float))]
    overhead = [max(0.0, float(r.get("seconds") or 0) - float(r["remote_run"])) for r in parts]
    here: dict[tuple, float] = {}
    for row in recent:
        if row.get("task") is not None and row.get("step") in ("ai", "build", "test") and row.get("attempt") != "repair":
            key = (row.get("job"), row.get("task"))
            here[key] = here.get(key, 0.0) + float(row.get("seconds") or 0)
    waits = [float(r.get("seconds") or 0) for r in recent if r.get("step") == "wait"]
    waited_jobs = {r.get("job") for r in recent if r.get("step") == "wait"}
    started_jobs = {r.get("job") for r in recent if r.get("step") in ("ai", "remote", "wait")}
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
        "remote_overhead": {"median": round(median(overhead)) if overhead else None,
                            "median_setup": round(median(float(r.get("remote_setup") or 0) for r in parts)) if parts else None,
                            "share": round(sum(overhead) / sum(float(r.get("seconds") or 0) for r in parts), 3)
                                     if parts and sum(float(r.get("seconds") or 0) for r in parts) else None},
        "median_wait": round(median(waits)) if waits else None,
        "jobs_waited": len(waited_jobs), "jobs_started": len(started_jobs),
        "estimates_compared": len(compared),
        "typical_error": round(median(r["error"] for r in compared), 3) if compared else None,
        "margin_share": calibration.margin_share(compared),
        "guardrails": {**guardrails(recent), **outcome_guardrails(jobs),
                       "slow": slow_guardrail(slow or [], recent, now)},
        "if_act": simulate(jobs),
        "trial": trial(jobs, by_job),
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



def simulate(jobs: list[dict[str, Any]]) -> dict[str, Any]:
    """What Act would have changed, replayed from the recorded decisions: each decision's choice is what Act does, so the
    estimated time saved is the estimate here minus the estimate where it would have gone. Estimates, not measurements."""
    decided = moved = 0
    here_total = saved = 0.0
    for job in jobs:
        for decision in (job.get("placement") or {}).get("decisions") or []:
            estimates = decision.get("estimates") or []
            here = next((e for e in estimates if e.get("here")), None)
            chosen = next((e for e in estimates if e.get("name") == decision.get("chosen")), None)
            if not here or not chosen:
                continue
            decided += 1
            here_total += float(here.get("seconds") or 0)
            if not chosen.get("here"):
                moved += 1
                saved += float(here.get("seconds") or 0) - float(chosen.get("seconds") or 0)
    return {"tasks": decided, "would_move": moved, "saving_seconds": round(saved),
            "share": round(saved / here_total, 3) if here_total else None}


def trial(jobs: list[dict[str, Any]], to_result: dict[str, float]) -> dict[str, dict[str, Any]]:
    """In Trial mode, time to a passing result for the jobs that acted next to the jobs that only explained."""
    halves: dict[str, list[float]] = {}
    for job in jobs:
        arm = job.get("placement_arm")
        seconds = to_result.get(str(job.get("job_id")))
        if arm in ("act", "explain") and seconds:
            halves.setdefault(arm, []).append(seconds)
    return {arm: {"jobs": len(values), "median_to_result": round(median(values))} for arm, values in halves.items()}


def guardrails(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Signs, from step timings, that moving work costs more than it saves."""
    lost = [r for r in rows if r.get("step") == "remote_fallback"]
    reasons: dict[str, int] = {}
    for r in lost:
        reasons[str(r.get("reason") or "failed")] = reasons.get(str(r.get("reason") or "failed"), 0) + 1
    remote = [r for r in rows if r.get("step") == "remote"]
    here_tasks = {(r.get("job"), r.get("task")) for r in rows
                  if r.get("task") is not None and r.get("step") in ("ai", "build", "test")}
    repaired = {(r.get("job"), r.get("task")) for r in rows
                if r.get("task") is not None and r.get("attempt") == "repair"}
    return {
        "remote_attempts": len(remote) + len(lost),
        "thrown_away": len(lost),
        "not_applied": reasons.get("not_applied", 0),   # integration failures
        "disk_full": reasons.get("disk_full", 0),
        "reasons": reasons,
        "lost_seconds": round(sum(float(r.get("seconds") or 0) for r in lost)),
        "repaired_here": len(repaired & here_tasks), "tasks_here": len(here_tasks),
        "remote_failing": sum(1 for r in remote if not r.get("ok")),
    }


SLOW_FILE = "slow_reports.jsonl"
SLOW_NEAR = 600   # a report counts against work that ran within ten minutes of it


def moved_work(job: dict[str, Any]) -> bool:
    """Whether any of the job's tasks ran on another computer (`ran_on` is set only then)."""
    return any(d.get("ran_on") for d in (job.get("placement") or {}).get("decisions") or [])


def outcome_guardrails(jobs: list[dict[str, Any]]) -> dict[str, Any]:
    """Regressions and unresolved review findings, for jobs that moved work and jobs that didn't, so a rise that comes
    with moving work shows. `{moved|stayed: {"checked": n, "failed": n}}`."""
    regressions = {"moved": {"checked": 0, "failed": 0}, "stayed": {"checked": 0, "failed": 0}}
    reviews = {"moved": {"checked": 0, "failed": 0}, "stayed": {"checked": 0, "failed": 0}}
    for job in jobs:
        half = "moved" if moved_work(job) else "stayed"
        final = (job.get("final_verification") or {}).get("result")
        if final in ("passed", "failed", "reused"):
            regressions[half]["checked"] += 1
            regressions[half]["failed"] += final == "failed"
        outcome = job.get("review_outcome")
        if isinstance(outcome, dict):
            reviews[half]["checked"] += 1
            # still needing changes after the one automatic fix: left for a person
            reviews[half]["failed"] += bool(outcome.get("needs_changes")) and int(job.get("review_fix_attempts") or 0) >= 1
    return {"regressions": regressions, "review_unresolved": reviews}


def report_slow(runtime: Path, computer: str, now: float) -> None:
    """Note that a person found `computer` slow just now (kept on this computer only)."""
    file = runtime / SLOW_FILE
    file.parent.mkdir(parents=True, exist_ok=True)
    with open(file, "a", encoding="utf-8") as stream:
        stream.write(json.dumps({"at": round(now, 1), "computer": computer}) + "\n")


def slow_reports(runtime: Path) -> list[dict[str, Any]]:
    try:
        lines = (runtime / SLOW_FILE).read_text(encoding="utf-8").splitlines()[-500:]
    except OSError:
        return []
    found = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("computer"):
            found.append(row)
    return found


def slow_guardrail(reports: list[dict[str, Any]], rows: list[dict[str, Any]], now: float) -> dict[str, dict[str, int]]:
    """{computer: {"reports": n, "while_working": n}}: how often a person found it slow, and how many of those came
    while it was working on a job (a step ran there within SLOW_NEAR seconds)."""
    busy: dict[str, list[tuple[float, float]]] = {}
    for row in rows:
        where = row.get("ran_on") if row.get("step") in ("remote", "remote_fallback") else row.get("computer")
        if where and row.get("step") != "wait":
            at, seconds = float(row.get("at") or 0), float(row.get("seconds") or 0)
            busy.setdefault(str(where), []).append((at - seconds, at + seconds))  # `at` may be a step's start or end
    found: dict[str, dict[str, int]] = {}
    for report in reports:
        at = float(report.get("at") or 0)
        if now - at >= WINDOW_DAYS * 86400:
            continue
        entry = found.setdefault(str(report["computer"]), {"reports": 0, "while_working": 0})
        entry["reports"] += 1
        entry["while_working"] += any(start - SLOW_NEAR <= at <= end + SLOW_NEAR
                                      for start, end in busy.get(str(report["computer"]), []))
    return found
