"""A job's parts and its outcome (progressive decomposition design, "Two statuses" and "Planning in waves").

A job's own `status` is its execution status and is never changed here. Its *outcome* is worked out when read, from its
parts: the job's own first story (Part 1, when it records `story`) and the jobs in `deferred_job_ids` and
`subtask_job_ids`, numbered in that order. Each part has a state that says why it hasn't started, if it hasn't:

    waiting   "Waiting for Part 2"        a job it depends on isn't complete
    ready     "Ready to plan"             nothing it depends on is open
    planning  "Planning"                  a plan is being made for it (`planning_since`, recent)
    later     "Planned for later"         its story's slice is Later
    feedback  "Waiting for your feedback" planned, or asking a question, and waiting on the person
    building  the job's own label         being built or reviewed
    complete  "Complete"
    set_aside "Set aside"                 discarded or archived without completing: no longer required

`ready_wave` is which waiting parts to plan now: ready, not Later, made with a story (parts from before parts kept their
story are only planned by hand), within the cap. Pure over job dicts.
"""
from __future__ import annotations

import time
from typing import Any, Callable

WAVE_CAP = 3                 # parts planned at once for one job
PLANNING_STALE = 45 * 60     # a planning run older than this has died; the part is ready again (by hand)
COMPLETE, SET_ASIDE = "completed", ("discarded", "archived")


def part_ids(job: dict[str, Any]) -> list[str]:
    return [str(i) for i in dict.fromkeys(list(job.get("deferred_job_ids") or []) + list(job.get("subtask_job_ids") or [])) if i]


def has_parts(job: dict[str, Any]) -> bool:
    return bool(part_ids(job))


def numbers(job: dict[str, Any]) -> dict[str, int]:
    """{job id: part number}: the job itself is Part 1 when it builds its own first story."""
    own = 1 if job.get("story") else 0
    found = {str(job.get("job_id")): 1} if own else {}
    for offset, pid in enumerate(part_ids(job)):
        found[pid] = own + offset + 1
    return found


def _waiting_on(part: dict[str, Any], find: Callable[[str], dict[str, Any] | None]) -> list[str]:
    return [d for d in part.get("depends_on") or [] if (find(str(d)) or {}).get("status") != COMPLETE]


def state(part: dict[str, Any], find: Callable[[str], dict[str, Any] | None], numbered: dict[str, int],
          own_label: str = "", now: float | None = None) -> dict[str, str]:
    """{"key", "label"} for one part. `own_label` is the part's own job state label, used while it's being built."""
    now = time.time() if now is None else now
    status = str(part.get("status") or "")
    if status == COMPLETE:
        return {"key": "complete", "label": "Complete"}
    if status in SET_ASIDE:
        return {"key": "set_aside", "label": "Set aside"}
    if status == "backlog":
        open_deps = _waiting_on(part, find)
        if open_deps:
            first = open_deps[0]
            name = f"Part {numbered[first]}" if first in numbered else ((find(first) or {}).get("title") or "another part")
            return {"key": "waiting", "label": f"Waiting for {name}"}
        if part.get("planning_since") and now - float(part["planning_since"]) < PLANNING_STALE:
            return {"key": "planning", "label": "Planning"}
        if str((part.get("story") or {}).get("slice") or "") == "Later":
            return {"key": "later", "label": "Planned for later"}
        return {"key": "ready", "label": "Ready to plan"}
    if status in ("planned", "human-needed", "designing") or part.get("human_clarification_question"):
        return {"key": "feedback", "label": "Waiting for your feedback"}
    return {"key": "building", "label": own_label or status.replace("-", " ").capitalize() or "Building"}


def outcome(job: dict[str, Any], find: Callable[[str], dict[str, Any] | None],
            own_label: Callable[[dict[str, Any]], str] = lambda part: "", now: float | None = None) -> dict[str, Any] | None:
    """The job's outcome status, or None for a job without parts: each part (number, title, state, what it waits for),
    how many are complete of those still required, and the headline. `complete` here means every required part is
    complete; whether the outcome is evidenced (fulfilment, final verification) comes later."""
    ids = part_ids(job)
    if not ids:
        return None
    numbered = numbers(job)
    rows = []
    entries = ([(str(job.get("job_id")), job)] if job.get("story") else []) + [(pid, find(pid)) for pid in ids]
    for pid, part in entries:
        if part is None:
            continue
        st = state(part, find, numbered, own_label(part), now)
        rows.append({"id": pid, "number": numbered.get(pid), "title": (part.get("story") or {}).get("title") if part is job
                     else part.get("title") or pid, "state": st["key"], "label": st["label"],
                     "waits_for": [d for d in _waiting_on(part, find)], "own": part is job})
    required = [r for r in rows if r["state"] != "set_aside"]
    done = sum(1 for r in required if r["state"] == "complete")
    complete = bool(required) and done == len(required)
    return {"parts": rows, "done": done, "required": len(required), "complete": complete,
            "headline": "All parts complete" if complete else f"In progress · {done} of {len(required)} parts complete"}


def ready_wave(job: dict[str, Any], find: Callable[[str], dict[str, Any] | None], now: float | None = None,
               cap: int = WAVE_CAP) -> list[str]:
    """The parts of `job` to plan now: ready (not waiting, not Later, not already planning), made with a story, while
    fewer than `cap` of its parts are being planned or waiting on the person's approval of a plan."""
    if str(job.get("status") or "") in SET_ASIDE:
        return []
    numbered = numbers(job)
    parts = [(pid, find(pid)) for pid in part_ids(job)]
    states = {pid: state(p, find, numbered, now=now)["key"] for pid, p in parts if p}
    busy = sum(1 for key in states.values() if key in ("planning", "feedback"))
    ready = [pid for pid, p in parts if p and states.get(pid) == "ready" and p.get("story") and not p.get("auto_planned")]
    return ready[:max(0, cap - busy)]
