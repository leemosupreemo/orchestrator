"""What happens when the AI that ran out is back: which tool returns when, and which waiting job goes first.

A person on free or small plans runs out often, so waiting is a normal part of a job, not a failure. Home says the plan in one
line (`plan`), and the jobs are resumed in the order it says (`goes_first`): the one closest to done first, because a finished
job is worth more than two half-finished ones when tokens are short.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

TOOL_NAMES = {"opencode": "OpenCode", "opencode-zen": "OpenCode", "openrouter": "OpenRouter"}
TURN = 120  # seconds after a reset in which the first job goes ahead alone; past that nobody waits for it


def tool_name(family: str) -> str:
    from orchestrator import project_chat
    return TOOL_NAMES.get(family) or project_chat.provider_label(family)


def waits(job: Any) -> bool:
    """Whether a usage limit is what this job is stopped on. One the person paused isn't waiting for anything."""
    if not isinstance(job, dict) or job.get("status") != "human-needed" or job.get("moved_to") or job.get("paused_by_user"):
        return False
    blocker = job.get("blocker")
    return isinstance(blocker, dict) and blocker.get("kind") == "usage_limit"


def _progress(job: dict[str, Any]) -> tuple[int, int]:
    plan = job.get("plan")
    tasks = plan.get("tasks") if isinstance(plan, dict) else None
    total = len(tasks) if isinstance(tasks, list) else 0
    return min(len(set(job.get("completed_task_indices") or [])), total), total


def rank(job_id: str, job: dict[str, Any]) -> tuple[float, str, str]:
    """Closest to done first, then the one started first."""
    done, total = _progress(job)
    return (-(done / total) if total else 0.0, str(job.get("created_at") or ""), job_id)


def next_step(job: dict[str, Any]) -> str:
    done, total = _progress(job)
    return "" if not total else "final checks" if done >= total else f"task {done + 1} of {total}"


def _models(job: dict[str, Any]) -> list[str]:
    """The models this job may use, free ones only where it is kept to those; only the ones it waits for when it saved work for them."""
    if saved_for := job["blocker"].get("waits_for"):
        return [str(model) for model in saved_for]
    from orchestrator.scripts import model_registry, model_router
    allowed = None if model_router.may_use_what_is_ready(job) else job.get("allowed_models") or None
    found = [m for i in allowed if (m := model_registry.get_model(str(i)))] if allowed else model_registry.get_all_models()
    free_only = model_router.job_free_only(job)
    return [m.id for m in found if not free_only or m.cost_factor == 0.0]


def plan(jobs: list[tuple[str, dict[str, Any]]], now: float | None = None) -> dict[str, Any] | None:
    """{"until": when work can go on, "estimated": bool, "tools": [{name, until, estimated}], "jobs": [{id, title, next}]}, soonest
    and first in line first. None when no job waits for an AI."""
    from orchestrator import project_chat
    now = time.time() if now is None else now
    waiting = sorted(((job_id, job) for job_id, job in jobs if waits(job)), key=lambda item: rank(*item))
    if not waiting:
        return None
    checks = project_chat.load_checks()
    tools: dict[str, dict[str, Any]] = {}
    for model in dict.fromkeys(model for _id, job in waiting for model in _models(job)):
        if not (hold := project_chat.out_of_usage(model, checks, now)):
            continue
        name = tool_name(str(hold.get("family") or model))
        known = tools.get(name)
        if known is None or float(hold["until"]) < known["until"]:
            tools[name] = {"name": name, "until": float(hold["until"]), "estimated": bool(hold.get("estimated"))}
    listed = sorted(tools.values(), key=lambda tool: tool["until"])
    said = [float(job["blocker"].get("until") or 0) for _id, job in waiting]
    first = listed[0] if listed else {"until": min((at for at in said if at > now), default=0.0), "estimated": True}
    return {"until": first["until"], "estimated": first["estimated"], "tools": listed,
            "jobs": [{"id": job_id, "title": str(job.get("title") or job_id), "next": next_step(job)} for job_id, job in waiting]}


def goes_first(job: dict[str, Any], root: Path, now: float | None = None) -> str:
    """The title of the job that takes the AI that just came back before this one does, or "" when it is this job's turn. Only for a
    moment after a reset: a job that can't start must not hold up the others."""
    from orchestrator import blockers
    now = time.time() if now is None else now
    job_id = str(job.get("job_id") or "")
    until = float(job["blocker"].get("until") or 0) if waits(job) else 0.0
    if not job_id or not 0 <= now - until < TURN:
        return ""
    for path in sorted((Path(root) / ".orchestrator" / "jobs").glob("*.json")):
        try:
            other = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not waits(other) or path.stem == job_id or rank(path.stem, other) >= rank(job_id, job):
            continue
        if float(other["blocker"].get("until") or 0) <= now and blockers.due_for_auto_resume(other["blocker"], now) \
                and blockers.is_cleared(other["blocker"], root, job=other):
            return str(other.get("title") or path.stem)
    return ""
