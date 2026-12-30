"""A plan task's exact steps, written by the strong model that planned it for the lighter one that may build it.

A task's `description` is one or two plain sentences, because a person reads it to approve the plan. That is too little for a free
or small model, which then works out the design by itself. So the planner, which has just read the code, also writes a `work_order`:

    {"steps": [what to do, in order], "follow": [existing code to copy], "avoid": [likely mistakes here], "check": [how to tell it works]}

It costs no extra call: it is part of the plan. The builder's brief carries it (run_builder.make_brief); a person sees it folded
away under the task. The acceptance criteria stay the test of the work: an order that turns out wrong is reported, not obeyed.
"""
from __future__ import annotations

from typing import Any

PARTS = (("steps", "Steps, in order"), ("follow", "Follow this existing code"), ("avoid", "Avoid"), ("check", "Check it works"))
MOST = 8  # of each: a longer one belongs to a task that should have been split
LONGEST = 300
# Changing any of these by hand means the steps may describe something else.
DESCRIBES = ("title", "description", "acceptance_criteria", "likely_files")


def clean(raw: Any) -> dict[str, list[str]]:
    """The order in its one format, {} when it gives no steps: hints without steps aren't an order."""
    if isinstance(raw, list):
        raw = {"steps": raw}
    if not isinstance(raw, dict):
        return {}
    found = {}
    for key, _label in PARTS:
        value = raw.get(key)
        lines = value.splitlines() if isinstance(value, str) else value if isinstance(value, list) else []
        said = [" ".join(line.split())[:LONGEST] for line in lines if isinstance(line, str) and line.strip()]
        if said:
            found[key] = list(dict.fromkeys(said))[:MOST]
    return found if found.get("steps") else {}


def normalize(plan: dict[str, Any]) -> dict[str, Any]:
    """Every task's order in the one format, on a plan a model just wrote. Returns the plan."""
    for task in plan.get("tasks") or []:
        if isinstance(task, dict) and "work_order" in task:
            order = clean(task.pop("work_order"))
            if order:
                task["work_order"] = order
    return plan


def merged(tasks: list[Any]) -> dict[str, list[str]]:
    """One order for tasks built in a single pass, their steps in the tasks' order. {} unless each has one, since half an order would
    read as all of the work."""
    orders = [clean(task.get("work_order")) if isinstance(task, dict) else {} for task in tasks]
    if not orders or not all(orders):
        return {}
    return {key: list(dict.fromkeys(line for order in orders for line in order.get(key, []))) for key, _label in PARTS
            if any(order.get(key) for order in orders)}


def stale(before: dict[str, Any], after: dict[str, Any]) -> bool:
    """Whether a person's edit changed what the steps were written for."""
    return any((before.get(key) or "") != (after.get(key) or "") for key in DESCRIBES)


def block(order: Any) -> str:
    """The order as a section of the builder's brief; "" for none."""
    if not isinstance(order, dict) or not order.get("steps"):
        return ""
    parts = ["Written by the model that planned this task and read the code. Do the steps in order and nothing beyond them. If the code "
             "isn't as a step says, do what the acceptance criteria need instead and say what was different in your summary."]
    for key, label in PARTS:
        lines = order.get(key) or []
        if lines:
            marks = (f"{n}. {line}" for n, line in enumerate(lines, start=1)) if key == "steps" else (f"- {line}" for line in lines)
            parts.append(f"**{label}**\n" + "\n".join(marks))
    return "\n\n".join(parts)
