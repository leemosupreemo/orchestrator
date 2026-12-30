"""When a build fails: who works out why, and when a stronger model takes over the building.

Lighter models do most of the building, because strong ones cost more and run out first. A failure is where that saving is lost if
the wrong model works on it, so the work steps up one rung at a time:

1. The task's own builder tries (model_router.builder_for_task: a lighter model for smaller tasks).
2. It fails: a strong model finds the cause and writes the fix, and the same builder applies it (`diagnoser`).
3. That fails too: the strongest model the job already uses builds it itself (`builder`), once, by itself (`one_more_try`).

Only the models in the job's own roles step up, so nobody pays for a model they didn't choose, and a free-only job stays free.
`job["build_failures"]` = {"key": the task's index or "job", "count": tries in a row that failed, "builders": who made them}.
"""
from __future__ import annotations

from typing import Any

TAKES_OVER_AFTER = 2
WHOLE_JOB = "job"
ROLES = ("builder", "planner", "architect", "reviewer")


def key(index: int | None) -> str:
    return WHOLE_JOB if index is None else str(index)


def _record(job: dict[str, Any]) -> dict[str, Any]:
    record = job.get("build_failures")
    return record if isinstance(record, dict) else {}


def failures(job: dict[str, Any], index: int | None = None) -> int:
    record = _record(job)
    return int(record.get("count") or 0) if record.get("key") == key(index) else 0


def failed(job: dict[str, Any], index: int | None, model: str) -> None:
    """`model` built this and the build or its tests failed because of the code (a missing tool or a limit is not the model's)."""
    before = _record(job) if _record(job).get("key") == key(index) else {}
    builders = [*(before.get("builders") or []), *([model] if model else [])]
    job["build_failures"] = {"key": key(index), "count": int(before.get("count") or 0) + 1, "builders": list(dict.fromkeys(builders))}


def passed(job: dict[str, Any]) -> None:
    job.pop("build_failures", None)


def _able(job: dict[str, Any], role: str) -> list[Any]:
    """The models in the job's roles that can do `role`'s work here now, the job's builder first."""
    from orchestrator import capability_checks, project_chat, task_profile
    from orchestrator.scripts import model_registry, model_router
    free_only, needed = model_router.job_free_only(job), capability_checks.needs(role, also=task_profile.job_needs(job))
    found = {}
    for name in ROLES:
        model = model_registry.get_model(str(job.get(name) or ""))
        if model and not (free_only and model.cost_factor != 0.0) and not capability_checks.lacks(model, needed, role) \
                and model_registry.runnable_here(model) and not project_chat.out_of_usage(model.id):
            found.setdefault(model.id, model)
    return list(found.values())


def _tier(model: Any) -> int:
    from orchestrator.scripts import model_router
    return int(model_router.quality_tier(model))  # a smaller number is a stronger model


def diagnoser(job: dict[str, Any], index: int | None = None) -> str:
    """The model that finds out why the work failed: the least costly of the job's models that is strong enough to. After a second
    failure, the strongest. The job's reviewer when none of them can be asked now, as run_llm then picks a stand-in."""
    from orchestrator.scripts import model_router
    models = _able(job, model_router.ModelRole.DEBUGGER)
    strong = [m for m in models if _tier(m) <= int(model_router.ROLE_REQUIREMENTS[model_router.ModelRole.DEBUGGER]["min_tier"])]
    tried = set(_record(job).get("builders") or [])
    if failures(job, index) >= TAKES_OVER_AFTER or not strong:
        best = min(models, key=lambda m: (_tier(m), m.id in tried), default=None)
    else:
        best = min(strong, key=lambda m: (m.cost_factor, m.id in tried, _tier(m)))  # fresh eyes where it costs nothing
    return best.id if best else str(job.get("reviewer") or job.get("builder") or "")


def builder(job: dict[str, Any], index: int | None = None) -> str:
    """The model that takes over building this, or "" while the usual one still has a try (or nobody stronger can be asked)."""
    from orchestrator.scripts import model_router
    if failures(job, index) < TAKES_OVER_AFTER:
        return ""
    tried = set(_record(job).get("builders") or [])
    models = _able(job, model_router.ModelRole.BUILDER)
    best = min(models, key=lambda m: _tier(m), default=None)  # the first of equals is the job's builder
    weakest = max((_tier(m) for m in models if m.id in tried), default=None)
    return best.id if best and (best.id in tried or weakest is None or _tier(best) < weakest) else ""


def one_more_try(job: dict[str, Any]) -> str:
    """The stronger model that should build this now without being asked, or "": the fix failed, and it hasn't tried yet."""
    if job.get("status") != "debugging" or job.get("debug_phase") == "paused":
        return ""
    where = str(_record(job).get("key") or "")
    stronger = builder(job, int(where) if where.isdigit() else None) if where else ""
    return stronger if stronger and stronger not in (_record(job).get("builders") or []) else ""
