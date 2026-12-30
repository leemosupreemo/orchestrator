"""A plan goes on with what the AI at hand can do well, and saves the rest for the strong model that is out of usage.

When a job's builder ran out, every task used to go to whatever model was left: a light one could end up building sign-in. Pausing
the whole job wastes the time instead. So a task waits only when it needs more than the models at hand (`waits`), and the worker
builds the others meanwhile, exactly as it does around any other missing thing (task_states.partition_ready_and_blocked). Once only
waiting tasks are left the job pauses (`pause`) until that model is back, not until any AI is.

A task never waits for more than a day, nor on "Finish fastest", nor when the person resumes the job knowing it waits: then the AI
at hand builds it, as before.
"""
from __future__ import annotations

import time
from typing import Any

LONGEST = 24 * 3600


def _needed_tier(task: dict[str, Any]) -> int | None:
    """The weakest tier that should build this task (a smaller number is stronger); None when any model may."""
    from orchestrator import task_profile
    from orchestrator.scripts.model_registry import ModelTier
    shape = task_profile.profile(task, 0)
    if shape["risk"] == "high" or shape["reasoning"] == "high":
        return int(ModelTier.HIGH)
    return int(ModelTier.MEDIUM) if shape["reasoning"] == "medium" else None


def _strong_enough(job: dict[str, Any], task: dict[str, Any], chosen: Any, needed: int) -> list[Any]:
    """Every model the builder call may use (its list, free ones only where the job is kept to those) that is up to this task."""
    from orchestrator import capability_checks, task_profile
    from orchestrator.scripts import model_registry, model_router
    abilities = capability_checks.needs(model_router.ModelRole.BUILDER, also=task_profile.needs(task, job))
    weakest = max(needed, int(model_router.quality_tier(chosen)))  # nobody has to be stronger than the job's own choice
    listed = [m for i in job.get("allowed_models") or [] if (m := model_registry.get_model(str(i)))] or model_registry.get_all_models()
    return [m for m in listed if int(model_router.quality_tier(m)) <= weakest and not (model_router.job_free_only(job) and m.cost_factor != 0.0)
            and not capability_checks.lacks(m, abilities, model_router.ModelRole.BUILDER)
            and model_registry.model_usable(m) and model_registry.runnable_here(m)]


def waits(job: dict[str, Any], now: float | None = None) -> list[dict[str, Any]]:
    """The unfinished tasks to save for an AI that is out of usage, as prerequisites for task_states: [{id, tasks, summary, tools, models,
    until}]. `models` are all that could build it, so the job goes on with whichever is back first."""
    from orchestrator import comeback, project_chat
    from orchestrator.scripts import model_registry, model_router
    now = time.time() if now is None else now
    tasks = (job.get("plan") or {}).get("tasks") or []
    if job.get("compute_strategy") == "fastest" or len(tasks) < 2:
        return []
    done, found = set(job.get("completed_task_indices") or []), []
    for index, task in enumerate(tasks):
        if index in done or not isinstance(task, dict) or (needed := _needed_tier(task)) is None:
            continue
        chosen = model_registry.get_model(str(model_router.builder_for_task(task, job, index) or ""))
        if not chosen or not project_chat.out_of_usage(chosen.id):
            continue
        holds = {m.id: project_chat.out_of_usage(m.id) for m in [chosen, *_strong_enough(job, task, chosen, needed)]}
        if not all(holds.values()) or (until := min(float(hold["until"]) for hold in holds.values() if hold)) - now > LONGEST:
            continue
        tools = list(dict.fromkeys(comeback.tool_name(str(hold.get("family") or model)) for model, hold in holds.items() if hold))
        found.append({"id": f"stronger-ai-{index + 1}", "tasks": [index], "summary": f"{' or '.join(tools)}, out of usage for now",
                      "tools": tools, "models": list(holds), "until": until})
    return found


def _numbers(indices: list[int]) -> str:
    said = [str(i + 1) for i in indices]
    return f"Task {said[0]}" if len(said) == 1 else f"Tasks {', '.join(said[:-1])} and {said[-1]}"


def pause(job: dict[str, Any], held: list[int], saved: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The blocker for a job with only `held` tasks left, or None when something other than a model holds one of them."""
    from orchestrator import usage_limits
    mine = [s for s in saved if set(s["tasks"]) & set(held)]
    if not mine:
        return None
    total, tools = len((job.get("plan") or {}).get("tasks") or []), list(dict.fromkeys(t for s in mine for t in s["tools"]))
    done, until = len(set(job.get("completed_task_indices") or [])), min(s["until"] for s in mine)
    built = f"{done} of {total} tasks are built. " if done else ""
    needs = f"{_numbers(held)} need{'s' if len(held) == 1 else ''} a stronger AI"
    return {"kind": "usage_limit", "scope": "machine", "key": "stronger-ai", "title": f"Waiting for {' or '.join(tools)}", "limit_kind": "usage",
            "detail": f"{built}{needs} than those available now, so the job carries on when {' or '.join(tools)} is back, "
                      f"around {usage_limits.when(until)}. Resume to build with what is available instead.",
            "needs": needs, "tools": tools, "until": until, "waits_for": list(dict.fromkeys(m for s in mine for m in s["models"]))}


def is_back(blocker: dict[str, Any]) -> bool:
    """Whether a model the job waits for can be asked again. Any other AI being available is why the job got this far."""
    from orchestrator import project_chat
    return any(not project_chat.out_of_usage(str(model)) for model in blocker.get("waits_for") or [])
