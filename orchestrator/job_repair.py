"""What Orchestrator puts right by itself before asking the person, one small repair per known cause.

`due` reads a job and names the repair, or None. It changes nothing: the server's background loop claims the repair on the job
file (`record`) and starts the run, which takes the job's lease like any other. Opening a page never repairs anything.

    interrupted     the run was cut off (the computer restarted, the process was killed): pick the job up where it stopped
    unschedulable   tasks that wait on each other or on a task that isn't there: correct the plan, requirements unchanged

Each is tried once for the same standstill, and what was done is kept on the job (`repairs`); after that the person is asked.
A blocker that has cleared is resumed by `UIServer.resume_cleared_jobs`, and a task an earlier run already finished is
recognised when a run starts (`job_reconcile`).
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
import time
from typing import Any, Callable

from orchestrator import controller_lease

RUNNING = ("executing", "running", "in-progress")
SETTLED_AFTER = 120.0  # seconds of silence first: a stop being recorded, or a restart already under way, is left alone
RECENT = 24 * 3600.0  # cut off longer ago than this, the person decides whether the job is still wanted
KEEP = 10
TASK_RECORD = re.compile(r"_task_\d+$")  # a parallel wave's task: its job runs it


def schedule_problems(job: dict[str, Any]) -> list[str]:
    """Why the job's plan can't be run in any order, or [] when it can."""
    from orchestrator import job_runs
    plan = job.get("plan") if isinstance(job.get("plan"), dict) else {}
    tasks = plan.get("tasks") if isinstance(plan.get("tasks"), list) else []
    return job_runs.dependency_problems(tasks, job_runs.uses_shared_branch(job)) if tasks else []


def schedule_correction(problems: list[str]) -> dict[str, Any]:
    """The re-plan that fixes `problems` and nothing else, for the repair and for the person's Fix plan alike."""
    return {"change": "Correct only the task dependencies, keeping every requirement and task: " + " ".join(problems[:6]), "corrective": True}


def due(job: dict[str, Any], *, job_id: str = "", machine: str | None = None, now: float | None = None,
        pid_alive: Callable[[Any], bool] | None = None) -> dict[str, Any] | None:
    """The repair `job` needs now: {"kind", "key", "why"}, plus "action" and "params" when the plan is what is wrong."""
    now = time.time() if now is None else now
    if TASK_RECORD.search(job_id or str(job.get("job_id") or "")) or job.get("moved_to") or job.get("paused_by_user"):
        return None
    if job.get("status") in RUNNING:
        repair = _interrupted(job, machine or controller_lease.machine_name(), now, pid_alive)
    elif job.get("status") == "human-needed":
        repair = _unschedulable(job)
    else:
        repair = None
    return repair if repair and not tried(job, repair) else None


def _interrupted(job: dict[str, Any], machine: str, now: float, pid_alive: Callable[[Any], bool] | None) -> dict[str, Any] | None:
    """A run gives its lease up however it ends, unless it is cut off. So a lease left by a dead process on this computer is the
    evidence; without one, why the job stopped isn't known and nothing is assumed."""
    lease = job.get("controller")
    if not isinstance(lease, dict) or lease.get("machine") != machine or controller_lease.is_live(lease, machine, now, pid_alive):
        return None
    try:
        silent = now - float(lease["heartbeat_at"])
    except (KeyError, TypeError, ValueError):
        return None
    if not SETTLED_AFTER <= silent <= RECENT:
        return None
    return {"kind": "interrupted", "key": _progress(job), "why": "The run was cut off before it finished, so it was started again."}


def _unschedulable(job: dict[str, Any]) -> dict[str, Any] | None:
    from orchestrator.scripts import common
    if job.get("blocker") or job.get("human_clarification_question") or job.get("architectural_findings") or job.get("replan_stop"):
        return None  # something else is in the way, and has its own way on
    problems = schedule_problems(job)
    if not problems or not common.can_attempt_correction(copy.deepcopy(job), kind="replan")[0]:
        return None
    return {"kind": "unschedulable", "key": "plan", "why": "The plan's tasks couldn't be put in an order, so the plan was corrected.",
            "action": "revise", "params": schedule_correction(problems)}


def _progress(job: dict[str, Any]) -> str:
    """Where the job stands: another interruption after more was done is a new standstill."""
    done = sorted(str(i) for i in job.get("completed_task_indices") or [])
    return hashlib.sha256(json.dumps([done, len(job.get("completed_tasks") or [])]).encode()).hexdigest()[:12]


def history(job: dict[str, Any]) -> list[dict[str, Any]]:
    return [r for r in job.get("repairs") or [] if isinstance(r, dict)] if isinstance(job.get("repairs"), list) else []


def tried(job: dict[str, Any], repair: dict[str, Any]) -> bool:
    return any(r.get("kind") == repair["kind"] and r.get("key") == repair["key"] for r in history(job))


def already_restarted(job: dict[str, Any]) -> bool:
    """Whether the job was picked up by itself at this point already, and stopped there again."""
    return tried(job, {"kind": "interrupted", "key": _progress(job)})


def record(job: dict[str, Any], repair: dict[str, Any], now: float | None = None) -> None:
    """Note on `job` that `repair` is being made. Edits `job`."""
    entry = {"kind": repair["kind"], "key": repair["key"], "why": repair["why"], "at": time.time() if now is None else now}
    job["repairs"] = (history(job) + [entry])[-KEEP:]
