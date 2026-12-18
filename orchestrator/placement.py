"""Where a task would finish soonest, and why: the placement decision (compute placement design, "3. Placement").

Pure functions over plain data, so they are easy to read and test. In explain mode the decision is only recorded on the
job and shown; in act mode a task it sends to a helper runs there (worker_run.run_on_helper). A candidate computer is:

    {"name", "here": bool, "online": bool, "inventory": summary (inventory.summary), "helper": bool (enabled to help
     with this project), "readiness": "cold" | "prepared" | "warm" | "ready" | None (unknown)}

Estimated time on a candidate = queue (builds already running there) + setup (by how ready its copy is) + execution
(measured medians for this kind of task on that computer when there are at least MIN_SAMPLES, else a prior from the
task's compute level scaled by the computer's cores) + handoff (sending work to another computer and back).

A task stays where it is unless another computer is predicted to finish it sooner by more than max(30 s, 15%), and by
twice that when an estimate isn't confident: fewer than MIN_SAMPLES measurements, or measurements that disagree
(their average distance from the median over MAX_SPREAD of it).
"""
from __future__ import annotations

from statistics import median
from typing import Any

MIN_SAMPLES = 3
HANDOFF_SECONDS = 30
MARGIN_SECONDS, MARGIN_SHARE = 30, 0.15
STALE_SECONDS = 15 * 60
# Priors in seconds for a reference 8-core Mac, before any measurement (AI turn plus build and tests).
PRIOR_EXEC = {"low": 240, "medium": 480, "high": 900}
SETUP = {"ready": 5, "warm": 60}
PREPARED_SETUP = {"low": 120, "medium": 300, "high": 1800}  # a first build: a Unity import is the long one
BUSY_BUILD_SECONDS = 300
REFERENCE_CORES = 8


def no_room(name: str, inv: dict[str, Any]) -> str:
    """Why a computer has no room for more work now, or ""."""
    if inv.get("memory_pressure") == "critical":
        return f"Memory is nearly full on {name}."
    if inv.get("disk_free_gb") is not None and inv["disk_free_gb"] < 15:
        return f"{name} has less than 15 GB of disk free."
    return ""


def exclusion(candidate: dict[str, Any], profile: dict[str, Any], now: float) -> str:
    """Why `candidate` can't take the task, or "" when it can."""
    inv = candidate.get("inventory") or {}
    name = candidate.get("name") or "That computer"
    if candidate.get("lacks"):
        return str(candidate["lacks"])
    if not candidate.get("here"):
        if not candidate.get("online"):
            return f"{name} is offline."
        if not inv.get("at") or now - float(inv["at"]) > STALE_SECONDS:
            return f"{name} hasn't reported what it can do recently."
        if not candidate.get("helper"):
            return f"{name} isn't set up to help with this project."
        if inv.get("power") == "battery":
            return f"{name} is on battery."
        if candidate.get("readiness") == "cold":
            return f"{name}'s copy of the project isn't ready (a tool it needs is missing)."
        if not any(t.get("signed_in") and t.get("kind") != "local" for t in inv.get("tools") or []):
            return f"{name} has no AI coding tool signed in."
    return no_room(name, inv)


def _samples(history: list[dict[str, Any]], computer: str, profile: dict[str, Any]) -> list[float]:
    """Each past task's own time on `computer` at the same compute level (step_timings.task_seconds), oldest first."""
    from orchestrator.step_timings import task_seconds
    return [v["seconds"] for (_, _, where), v in task_seconds(history).items()
            if where == computer and v["compute"] == profile.get("compute")]


MAX_SPREAD = 0.5  # average deviation from the median, as a share of it, above which an estimate isn't trusted
AFFINITY_SECONDS = 6 * 3600  # a computer that worked on this job this recently still has its caches warm


def affinity(history: list[dict[str, Any]], computer: str, job_id: str | None, now: float) -> bool:
    """Whether `computer` worked on this job recently: its copy has the job's build products and caches."""
    return bool(job_id) and any(row.get("job") == job_id and row.get("computer") == computer
                                and now - float(row.get("at") or 0) < AFFINITY_SECONDS for row in history)


def repair_seconds(history: list[dict[str, Any]], computer: str) -> float | None:
    """How long a repair (a fix attempt's AI turn and its builds and tests) usually takes on `computer`, or None."""
    per_attempt: dict[tuple, float] = {}
    repairing: set[tuple] = set()
    for row in sorted(history, key=lambda r: float(r.get("at") or 0)):
        if row.get("computer") != computer:
            continue
        key = (row.get("job"), row.get("task"))
        if row.get("step") == "ai":
            if row.get("attempt") == "repair":
                repairing.add(key)
                per_attempt[key] = per_attempt.get(key, 0.0) + float(row.get("seconds") or 0)
            else:
                repairing.discard(key)
        elif key in repairing and row.get("step") in ("build", "test"):
            per_attempt[key] = per_attempt.get(key, 0.0) + float(row.get("seconds") or 0)
    return median(per_attempt.values()) if len(per_attempt) >= MIN_SAMPLES else None


def estimate(candidate: dict[str, Any], profile: dict[str, Any], history: list[dict[str, Any]],
             job_id: str | None = None, now: float | None = None, first_time: float | None = None) -> dict[str, Any]:
    import time
    now = time.time() if now is None else now
    inv = candidate.get("inventory") or {}
    level = profile.get("compute", "medium")
    samples = _samples(history, candidate.get("name") or "", profile)
    confident = False
    if len(samples) >= MIN_SAMPLES:
        recent = samples[-20:]
        execution, measured = median(recent), True
        # Confident only when past runs roughly agree: their average distance from the median is under half of it
        # (an average, not a median, so a few wild runs do count).
        spread = sum(abs(x - execution) for x in recent) / len(recent)
        confident = execution > 0 and spread <= MAX_SPREAD * execution
    else:  # about half a task is the AI's turn (not this computer's speed), half the build and tests (scales with cores)
        cores = max(int(inv.get("cores") or REFERENCE_CORES), 1)
        execution, measured = PRIOR_EXEC.get(level, PRIOR_EXEC["medium"]) * (0.5 + 0.5 * REFERENCE_CORES / cores), False
    readiness = candidate.get("readiness") or ("ready" if candidate.get("here") else "prepared")
    warm_from_this_job = affinity(history, candidate.get("name") or "", job_id, now)
    if warm_from_this_job and readiness not in ("ready", "warm"):
        readiness = "warm"  # it built this job's earlier tasks: an incremental build, not a first one
    setup = SETUP.get(readiness, PREPARED_SETUP.get(level, PREPARED_SETUP["medium"]))
    queue = BUSY_BUILD_SECONDS * int((inv.get("busy") or {}).get("builds") or 0)
    handoff = 0 if candidate.get("here") else HANDOFF_SECONDS
    # Expected repair: the chance the builder fails this kind of task first time (its record here) times how long a
    # repair usually takes on this computer. Nothing is added until both are measured.
    repair = repair_seconds(history, candidate.get("name") or "")
    rework = round((1 - first_time) * repair) if first_time is not None and repair is not None else 0
    return {"name": candidate.get("name"), "here": bool(candidate.get("here")),
            "seconds": round(queue + setup + execution + handoff + rework),
            "parts": {"queue": queue, "setup": setup, "execution": round(execution), "handoff": handoff, "rework": rework},
            "measured": measured,
            "confident": confident, "affinity": warm_from_this_job}


def decide(profile: dict[str, Any], candidates: list[dict[str, Any]], history: list[dict[str, Any]], now: float,
           job_id: str | None = None, margin_share: float = MARGIN_SHARE, first_time: float | None = None) -> dict[str, Any]:
    """The decision for one task: where it would run, the estimates, and why the others were left out."""
    excluded, options = [], []
    for candidate in candidates:
        why = exclusion(candidate, profile, now)
        if why and (candidate.get("lacks") or not candidate.get("here")):
            excluded.append({"name": candidate.get("name"), "why": why})
        else:
            options.append(estimate(candidate, profile, history, job_id, now, first_time))
    home = next((o for o in options if o["here"]), None)
    others = sorted((o for o in options if not o["here"]), key=lambda o: o["seconds"])
    chosen, reason = home, "Here: no other computer can take it." if home else "No computer that can take it now has what it needs."
    if home and others:
        best = others[0]
        margin = max(MARGIN_SECONDS, margin_share * home["seconds"]) * (1 if home["confident"] and best["confident"] else 2)
        if home["seconds"] - best["seconds"] > margin:
            chosen, reason = best, f"{best['name']} would finish about {_minutes(home['seconds'] - best['seconds'])} sooner."
        else:
            reason = f"Here: {best['name']} wouldn't be enough faster to be worth sending it there."
    elif not home and others:
        chosen, reason = others[0], f"{others[0]['name']} is the only computer that can take it."
    return {"task": profile.get("task"), "chosen": chosen["name"] if chosen else None, "reason": reason,
            "estimates": ([home] if home else []) + others, "excluded": excluded}


def _minutes(seconds: float) -> str:
    minutes = round(seconds / 60)
    return "a minute" if minutes <= 1 else f"{minutes} minutes"


def candidates(here_name: str, here_summary: dict[str, Any], fleet: list[dict[str, Any]],
               helpers: dict[str, str | None]) -> list[dict[str, Any]]:
    """This computer plus the owner's others (fleet.load). `helpers` maps the lower-case names of computers enabled to
    help with this project (SSH helpers in machines.json) to how ready their copy is (workspace_readiness), or None."""
    found = [{"name": here_name, "here": True, "online": True, "helper": True, "readiness": "ready", "inventory": here_summary}]
    for other in fleet:
        name = str(other.get("name") or "")
        if not name or name.lower() == here_name.lower():
            continue
        found.append({"name": name, "here": False, "online": bool(other.get("online")), "helper": name.lower() in helpers,
                      "readiness": helpers.get(name.lower()), "inventory": other.get("inventory") or {}})
    return found


def critical_order(tasks: list[Any], indices: list[int], profiles: list[dict[str, Any]] | None = None) -> list[int]:
    """The order to start a stage's tasks when not all can run at once: the longest chain of work still waiting on each
    task first (its own expected time plus that of the tasks that depend on it, directly or not), then the longest
    task, then plan order. Pure; cycles in `depends_on` are ignored rather than followed forever."""
    from orchestrator.job_runs import _resolve_explicit_deps
    shapes = {p.get("task"): p for p in profiles or [] if isinstance(p, dict)}
    own = {i: PRIOR_EXEC.get((shapes.get(i + 1) or {}).get("compute", "medium"), PRIOR_EXEC["medium"]) for i in range(len(tasks))}
    dependents: dict[int, list[int]] = {i: [] for i in range(len(tasks))}
    for i, task in enumerate(tasks):
        for dep in _resolve_explicit_deps(task, i, tasks):
            dependents[dep].append(i)
    memo: dict[int, float] = {}

    def chain(i: int, seen: frozenset[int]) -> float:
        if i in memo:
            return memo[i]
        longest = max((chain(d, seen | {i}) for d in dependents[i] if d not in seen), default=0.0)
        memo[i] = own[i] + longest
        return memo[i]
    return sorted(indices, key=lambda i: (-chain(i, frozenset()), -own[i], i))
