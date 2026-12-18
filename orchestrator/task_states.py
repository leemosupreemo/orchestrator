"""Where each task of a job stands: done, running, queued, ready, or waiting (on another task, or on something outside the job).

One place decides it, for the job page and anything else that wants to say it. Nothing here starts, stops or changes a task: it
reads the plan, the runs and the job's unresolved external prerequisites, and a task that waits on a prerequisite is shown that
way; it is not skipped or dropped, and the job stays unfinished until every requirement is met.

A task's requirements are the ones it is assigned (living_spec.task_requirement_ids). A prerequisite blocks the requirements its
review finding names (blockers.unresolved_external_prerequisites), and so the tasks assigned them. A task also waits for the missing
things it names itself (`resources`, required_resources).
"""
from __future__ import annotations

from typing import Any

from orchestrator import job_runs, living_spec, required_resources

COMPLETE, RUNNING, QUEUED, READY = "complete", "running", "queued", "ready"
WAITING_TASK, WAITING_PREREQUISITE = "waiting_task", "waiting_prerequisite"
WAITING_INPUT = "waiting"


def _title(task: Any, index: int) -> str:
    title = task if isinstance(task, str) else (task.get("title") or task.get("name")) if isinstance(task, dict) else ""
    return str(title or f"Task {index + 1}").strip()


def _attempts(runs: list[dict[str, Any]], job_id: str) -> dict[str, str]:
    """Read each live attempt, including queued and input-blocked members of a wave."""
    live: dict[str, str] = {}
    for run in sorted(runs, key=lambda row: row.get("run_type") != "task"):
        if run.get("status") not in ("running", "waiting", "queued"):
            continue
        for task_id, attempt in ((run.get("task_attempts") or {}).get(job_id) or {}).items():
            state = (attempt or {}).get("status")
            if state in (RUNNING, QUEUED):
                live.setdefault(task_id, QUEUED if QUEUED in (run["status"], state) else (
                    WAITING_INPUT if run["status"] == "waiting" else RUNNING
                ))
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
    # Older single-task controllers may only identify their task in the progress record.
    controller_tasks = {
        p["step"] - 1: r["status"] for r in reversed(runs)
        if r.get("status") in (RUNNING, WAITING_INPUT) and r.get("run_type", "controller") == "controller" and not r.get("side")
        and isinstance((p := r.get("progress")), dict) and p.get("step_kind") == "task"
        and type(p.get("step")) is int and p.get("step_through") in (None, p["step"])
    } if job.get("status") == "executing" else {}
    graph = job_runs.dependency_graph(tasks, job_runs.uses_shared_branch(job))
    blocked_by = [(p, {str(x) for x in (p.get("requirement_ids") or [])}) for p in (prerequisites or []) if p.get("requirement_ids")]
    blocked_tasks = [p for p in prerequisites or [] if p.get("tasks")]  # what no model this job may use can do (capability_checks.task_blocks)
    lacking = required_resources.task_waits(job)

    entries: list[dict[str, Any]] = []
    for i, task in enumerate(tasks):
        task_id = task.get("run_history_id") if isinstance(task, dict) else None
        reqs = sorted(living_spec.task_requirement_ids(task))
        entry: dict[str, Any] = {"index": i, "id": task_id if isinstance(task_id, str) else None, "title": _title(task, i),
                                 "state": READY, "waiting_on": [], "requirement_ids": reqs}
        if i in done or job_done:
            entry["state"] = COMPLETE
        elif task_id in live:
            entry["state"] = live[task_id]
        else:
            held = [p for p, ids in blocked_by if ids & set(reqs)] + [p for p in blocked_tasks if i in p["tasks"]]
            named = [lacking[str(r)] for r in (task.get("resources") or [] if isinstance(task, dict) else []) if str(r) in lacking]
            held += [{"id": n["id"], "summary": n["name"]} for n in named if not set(n.get("findings") or []) & {p.get("id") for p in held}]
            waits = sorted(d for d in graph[i] if d != i and d not in done)
            if held:
                entry.update(state=WAITING_PREREQUISITE, waiting_on=[str(p.get("summary") or p.get("id")) for p in held],
                             prerequisites=[str(p.get("id")) for p in held])
            elif waits:
                entry.update(state=WAITING_TASK, waiting_on=[f"Task {d + 1}" for d in waits])
        entries.append(entry)

    if not live and not any(r.get("run_type") == "task" and r.get("status") in (RUNNING, QUEUED, WAITING_INPUT) for r in runs):
        for i, status in controller_tasks.items():
            if 0 <= i < len(entries) and entries[i]["state"] == READY:
                entries[i]["state"] = status

    machines = sorted({str(r["machine"]) for r in runs if r.get("status") == "running" and r.get("machine")})
    counts = {state: sum(1 for e in entries if e["state"] == state)
              for state in (COMPLETE, RUNNING, QUEUED, READY, WAITING_TASK, WAITING_PREREQUISITE, WAITING_INPUT)}
    known = requirement_ids(job)
    problems = [f"Task {i + 1} names {rid}, which is not a requirement of this job."
                for i, task in enumerate(tasks) if known
                for rid in sorted(living_spec.task_requirement_ids(task, stated_only=True) - known)]
    return {"tasks": entries,
            "summary": {"total": len(entries), "done": counts[COMPLETE], "running": counts[RUNNING], "queued": counts[QUEUED],
                        "ready": counts[READY], "waiting": counts[WAITING_TASK] + counts[WAITING_PREREQUISITE] + counts[WAITING_INPUT],
                        "waiting_on_prerequisite": counts[WAITING_PREREQUISITE], "machines": machines},
            "problems": problems}


def partition_ready_and_blocked(
    job: dict[str, Any],
    prerequisites: list[dict[str, Any]] | None = None,
) -> dict[str, list[int]]:
    """Partition remaining tasks into independent ready tasks vs prerequisite-blocked tasks (P0.5).

    Uses `compute()` and `job_runs.dependency_graph()` so a task depending on a
    `WAITING_PREREQUISITE` task is also treated as blocked, while independent tasks remain ready.
    """
    computed = compute(job, [], prerequisites)
    entries = computed["tasks"]
    plan = job.get("plan") if isinstance(job.get("plan"), dict) else {}
    tasks = [t for t in (plan.get("tasks") or []) if t] if isinstance(plan.get("tasks"), list) else []
    graph = job_runs.dependency_graph(tasks, job_runs.uses_shared_branch(job))

    blocked: set[int] = {e["index"] for e in entries if e["state"] == WAITING_PREREQUISITE}
    changed = True
    while changed:
        changed = False
        for i in range(len(entries)):
            if i not in blocked and entries[i]["state"] != COMPLETE and (set(graph[i]) & blocked):
                blocked.add(i)
                changed = True

    ready = [e["index"] for e in entries if e["state"] != COMPLETE and e["index"] not in blocked]
    return {
        "ready": ready,
        "blocked": sorted(blocked),
        "done": [e["index"] for e in entries if e["state"] == COMPLETE],
    }
