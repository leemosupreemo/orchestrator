"""Where each task of a job stands: done, running, queued, ready, or waiting (on another task, or on something outside the job).

One place decides it, for the job page and anything else that wants to say it. Nothing here starts, stops or changes a task: it
reads the plan, the runs and the job's unresolved external prerequisites, and a task that waits on a prerequisite is shown that
way; it is not skipped or dropped, and the job stays unfinished until every requirement is met.

A task's requirements are the ones it is assigned (living_spec.task_requirement_ids). A prerequisite blocks the requirements its
review finding names (blockers.unresolved_external_prerequisites), and so the tasks assigned them.
"""
from __future__ import annotations

from typing import Any

from orchestrator import job_runs, living_spec

COMPLETE, RUNNING, QUEUED, READY = "complete", "running", "queued", "ready"
WAITING_TASK, WAITING_PREREQUISITE = "waiting_task", "waiting_prerequisite"


def _title(task: Any, index: int) -> str:
    title = task if isinstance(task, str) else (task.get("title") or task.get("name")) if isinstance(task, dict) else ""
    return str(title or f"Task {index + 1}").strip()


def _attempts(runs: list[dict[str, Any]], job_id: str) -> dict[str, str]:
    """Each task id's live state from the runs: "running" or "queued" (a wave's task waiting for a free slot)."""
    live: dict[str, str] = {}
    for run in runs:
        if run.get("status") not in ("running", "waiting", "queued"):
            continue
        for task_id, attempt in ((run.get("task_attempts") or {}).get(job_id) or {}).items():
            state = (attempt or {}).get("status")
            if state in ("running", "queued"):
                live[task_id] = "queued" if run.get("status") == "queued" or state == "queued" else "running"
    return live


def requirement_ids(job: dict[str, Any]) -> set[str]:
    """Every requirement id the job has (its approved intent, else its spec)."""
    base = living_spec.effective_intent_baseline(job)
    ids = {str(r["id"]) for r in (base.get("requirements") or []) if isinstance(r, dict) and r.get("id")}
    spec = job.get("spec") if isinstance(job.get("spec"), dict) else {}
    ids |= {str(r["id"]) for r in (spec.get("functional_requirements") or []) if isinstance(r, dict) and r.get("id")}
    return ids


def compute(job: dict[str, Any], runs: list[dict[str, Any]], prerequisites: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """`{"tasks": [one entry per task], "summary": {...}, "problems": [...]}` for a job's plan.

    Each task entry: `index`, `id`, `title`, `state`, `waiting_on` (what it waits for, in words), `requirement_ids` and, for a task
    waiting on a prerequisite, `prerequisites`. The summary counts them and names the computers working on the job."""
    plan = job.get("plan") if isinstance(job.get("plan"), dict) else {}
    tasks = [t for t in (plan.get("tasks") or []) if t] if isinstance(plan.get("tasks"), list) else []
    done = {int(i) for i in (job.get("completed_task_indices") or []) if str(i).isdigit()}
    job_done = str(job.get("status") or "") in ("completed", "archived")
    live = _attempts(runs, str(job.get("job_id") or ""))
    # Only while the job is building does an active controlling run mean a task is being worked on: planning, verifying and
    # reviewing are controlling runs too, and none of them is a task.
    controller_active = str(job.get("status") or "") == "executing" and any(
        r.get("status") in ("running", "waiting") and r.get("run_type", "controller") == "controller" and not r.get("side") for r in runs)
    graph = job_runs.dependency_graph(tasks, job_runs.uses_shared_branch(job))
    blocked_by = [(p, {str(x) for x in (p.get("requirement_ids") or [])}) for p in (prerequisites or []) if p.get("requirement_ids")]

    entries: list[dict[str, Any]] = []
    for i, task in enumerate(tasks):
        task_id = task.get("run_history_id") if isinstance(task, dict) else None
        reqs = sorted(living_spec.task_requirement_ids(task))
        entry: dict[str, Any] = {"index": i, "id": task_id if isinstance(task_id, str) else None, "title": _title(task, i),
                                 "state": READY, "waiting_on": [], "requirement_ids": reqs}
        if i in done or job_done:
            entry["state"] = COMPLETE
        elif live.get(task_id or "") in ("running", "queued"):
            entry["state"] = live[task_id]
        else:
            held = [p for p, ids in blocked_by if ids & set(reqs)]
            waits = sorted(d for d in graph[i] if d != i and d not in done)
            if held:
                entry.update(state=WAITING_PREREQUISITE, waiting_on=[str(p.get("summary") or p.get("id")) for p in held],
                             prerequisites=[str(p.get("id")) for p in held])
            elif waits:
                entry.update(state=WAITING_TASK, waiting_on=[f"Task {d + 1}" for d in waits])
        entries.append(entry)

    if controller_active and not any(e["state"] == RUNNING for e in entries):
        # one task at a time (no wave): the controller is working on the first one that isn't waiting
        first = next((e for e in entries if e["state"] == READY), None)
        if first:
            first["state"] = RUNNING

    machines = sorted({str(r["machine"]) for r in runs if r.get("status") == "running" and r.get("machine")})
    counts = {state: sum(1 for e in entries if e["state"] == state)
              for state in (COMPLETE, RUNNING, QUEUED, READY, WAITING_TASK, WAITING_PREREQUISITE)}
    known = requirement_ids(job)
    problems = [f"Task {i + 1} names {rid}, which is not a requirement of this job."
                for i, task in enumerate(tasks) if known
                for rid in sorted(living_spec.task_requirement_ids(task, stated_only=True) - known)]
    return {"tasks": entries,
            "summary": {"total": len(entries), "done": counts[COMPLETE], "running": counts[RUNNING], "queued": counts[QUEUED],
                        "ready": counts[READY], "waiting": counts[WAITING_TASK] + counts[WAITING_PREREQUISITE],
                        "waiting_on_prerequisite": counts[WAITING_PREREQUISITE], "machines": machines},
            "problems": problems}
