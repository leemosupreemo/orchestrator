"""Edit a job's plan tasks in place, safely.

A plan's tasks are what the worker executes in order; finished ones are recorded
by index in `completed_task_indices`, and test cases point at tasks by their
1-based number. These helpers change the unfinished part of the plan while
keeping both of those consistent, so editing never marks the wrong task done or
orphans a test case. Finished tasks can't be changed. Adding a task is a revision of the plan (task_request.py), not an edit here.

A re-plan replaces the whole task list, so there a task is told apart by its `run_history_id`, never by its position:
`carry_completed` keeps the finished tasks (and gives a revised task the id of the unfinished one it revises) and
`realign_completed` moves everything that was recorded by position to wherever each task ended up.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from orchestrator import job_runs, work_order
from orchestrator.scripts import test_cases as tc

MAX_TITLE = 200
MAX_TEXT = 2000
MAX_LIST = 20
MAX_ITEM = 300
LOCKED_STATUSES = ("completed", "archived", "discarded")


class PlanEditError(ValueError):
    pass


def _tasks(job: dict[str, Any]) -> list[dict[str, Any]]:
    plan = job.setdefault("plan", {})
    if not isinstance(plan.get("tasks"), list):
        plan["tasks"] = []
    # Older plans store tasks as plain strings; editing needs the object form.
    plan["tasks"] = [t if isinstance(t, dict) else {"title": str(t)} for t in plan["tasks"]]
    return plan["tasks"]


COMPLETED_KEYS = ("completed_task_indices", "completed_tasks")  # the worker writes the first; older jobs and the UI summary also read the second


def _as_index(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    return int(value) if isinstance(value, str) and value.isdigit() else None


def _done(job: dict[str, Any]) -> set[int]:
    return {i for key in COMPLETED_KEYS for i in map(_as_index, job.get(key) or []) if i is not None}


def _lines(value: Any) -> list[str]:
    items = value.splitlines() if isinstance(value, str) else value if isinstance(value, list) else []
    out = [str(i).strip()[:MAX_ITEM] for i in items if str(i).strip()]
    return out[:MAX_LIST]


def _check_open(job: dict[str, Any]) -> None:
    if job.get("status") in LOCKED_STATUSES:
        raise PlanEditError("This job is finished; its plan can't be changed.")


def _check_index(job: dict[str, Any], index: Any) -> int:
    tasks = _tasks(job)
    if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index < len(tasks):
        raise PlanEditError("That task doesn't exist.")
    if index in _done(job):
        raise PlanEditError("That task is already done and can't be changed.")
    return index


def _clean(fields: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if "title" in fields:
        title = str(fields.get("title") or "").strip()
        if not title:
            raise PlanEditError("A task needs a title.")
        if len(title) > MAX_TITLE:
            raise PlanEditError(f"Keep the title under {MAX_TITLE} characters.")
        out["title"] = title
    if "description" in fields:
        text = str(fields["description"] or "").strip()
        if len(text) > MAX_TEXT:
            raise PlanEditError(f"Keep the description under {MAX_TEXT} characters.")
        out["description"] = text
    for key in ("acceptance_criteria", "likely_files", "tests"):
        if key in fields:
            out[key] = _lines(fields[key])
    return out


def edit(job: dict[str, Any], index: Any, fields: dict[str, Any]) -> dict[str, Any]:
    _check_open(job)
    i = _check_index(job, index)
    task = _tasks(job)[i]
    before = dict(task)
    task.update(_clean(fields))
    if work_order.stale(before, task):
        task.pop("work_order", None)  # its steps were written for the task as it was
    return task


def _renumber_cases(job: dict[str, Any], mapping) -> None:
    for case in (job.get("plan") or {}).get("test_cases") or []:
        if isinstance(case, dict) and isinstance(case.get("task"), int):
            case["task"] = mapping(case["task"])


def remove(job: dict[str, Any], index: Any) -> dict[str, Any]:
    _check_open(job)
    i = _check_index(job, index)
    removed = _tasks(job).pop(i)
    for key in COMPLETED_KEYS:  # keep each list in its own form (ints or digit strings) but shifted
        if isinstance(job.get(key), list):
            shifted = [(_as_index(v) - 1 if _as_index(v) > i else _as_index(v)) for v in job[key] if _as_index(v) is not None]
            job[key] = [str(v) for v in shifted] if job[key] and isinstance(job[key][0], str) else shifted
    number = i + 1
    _renumber_cases(job, lambda t: None if t == number else (t - 1 if t > number else t))
    return removed


def move(job: dict[str, Any], index: Any, direction: str) -> None:
    _check_open(job)
    if direction not in ("up", "down"):
        raise PlanEditError("Move a task up or down.")
    i = _check_index(job, index)
    j = i - 1 if direction == "up" else i + 1
    tasks = _tasks(job)
    if not 0 <= j < len(tasks):
        raise PlanEditError("It's already at the end.")
    if j in _done(job):
        raise PlanEditError("A task can't move past finished work.")
    tasks[i], tasks[j] = tasks[j], tasks[i]
    a, b = i + 1, j + 1
    _renumber_cases(job, lambda t: b if t == a else (a if t == b else t))


def _cases(job: dict[str, Any]) -> list[dict[str, Any]]:
    plan = job.setdefault("plan", {})
    if not isinstance(plan.get("test_cases"), list):
        plan["test_cases"] = []
    return plan["test_cases"]


def _check_names(fields: dict[str, Any], allowed: list[str] | None) -> None:
    """Refuse a check name the project can't use for a case. `allowed` is None when that isn't known."""
    wrong = [name for name in _lines(fields.get("checks")) if name not in allowed] if allowed is not None else []
    if wrong:
        raise PlanEditError(f"{', '.join(wrong)} can't be a required check here. "
                            + (f"Use {', '.join(allowed)}, or clear the field." if allowed else "Clear the field: this project has no check a test case can name."))


def add_case(job: dict[str, Any], fields: dict[str, Any], issue_number: Any = 0, *, allowed_checks: list[str] | None = None) -> dict[str, Any]:
    _check_open(job)
    _check_names(fields, allowed_checks)
    cases = _cases(job)
    title = str(fields.get("title") or "").strip()
    expected = str(fields.get("expected") or "").strip()
    if not title or not expected:
        raise PlanEditError("Each test case needs a title and an expected result.")
    case_type = tc.normalize_type(fields.get("type"))
    try:
        dimensions = tc.case_dimensions(fields)
    except tc.TestCaseError as exc:
        raise PlanEditError(str(exc)) from exc
    priority = str(fields.get("priority") or "medium").lower()
    if priority not in ("high", "medium", "low"):
        priority = "medium"
    prefix = f"TC-{issue_number}-"
    taken = [str(c.get("id", "")) for c in cases if str(c.get("id", "")).startswith(prefix)]
    if not taken and cases:
        first_id = str(cases[0].get("id", ""))
        if first_id.startswith("TC-") and first_id.count("-") >= 2:
            prefix = first_id.rsplit("-", 1)[0] + "-"
            taken = [str(c.get("id", "")) for c in cases if str(c.get("id", "")).startswith(prefix)]
    nums = [int(i.rsplit("-", 1)[1]) for i in taken if i.rsplit("-", 1)[1].isdigit()]
    counter = (max(nums, default=0) + 1)
    case_id = f"{prefix}{counter:02d}"

    task = fields.get("task")
    if isinstance(task, str) and task.isdigit():
        task = int(task)
    elif not isinstance(task, int) or task <= 0:
        task = None

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    case = {
        "id": case_id,
        "area": str(fields.get("area") or "General").strip() or "General",
        "title": title,
        "type": case_type,
        "priority": priority,
        "preconditions": _lines(fields.get("preconditions")),
        "steps": _lines(fields.get("steps")),
        "expected": expected,
        "covers": _lines(fields.get("covers")),
        **({"checks": _lines(fields["checks"])} if "checks" in fields else {}),
        "tests": _lines(fields.get("tests")) if dimensions["method"] == "automated" else [],
        "task": task,
        "created": now,
        "updated": now,
    }
    case.update({key: dimensions[key] for key in ("scope", "purpose", "method") if key in fields})
    try:
        tc.validate_case_checks(case, dimensions)
    except tc.TestCaseError as exc:
        raise PlanEditError(str(exc)) from exc
    cases.append(case)
    return case


def edit_case(job: dict[str, Any], case_id: str, fields: dict[str, Any], *, allowed_checks: list[str] | None = None) -> dict[str, Any]:
    _check_open(job)
    _check_names(fields, allowed_checks)
    cases = _cases(job)
    case = next((c for c in cases if c.get("id") == case_id), None)
    if not case:
        raise PlanEditError(f"Test case '{case_id}' doesn't exist.")
    try:
        candidate = {**case, **{k: fields[k] for k in ("type", "scope", "purpose", "method") if k in fields}}
        for key in ("tests", "checks"):
            if key in fields:
                candidate[key] = _lines(fields[key])
        dimensions = tc.case_dimensions(candidate)
        tc.validate_case_checks(candidate, dimensions)
    except tc.TestCaseError as exc:
        raise PlanEditError(str(exc)) from exc
    if "title" in fields:
        title = str(fields["title"] or "").strip()
        if not title:
            raise PlanEditError("A test case needs a title.")
        case["title"] = title
    if "expected" in fields:
        exp = str(fields["expected"] or "").strip()
        if not exp:
            raise PlanEditError("A test case needs an expected result.")
        case["expected"] = exp
    if "area" in fields:
        case["area"] = str(fields["area"] or "General").strip() or "General"
    if "type" in fields:
        case["type"] = tc.normalize_type(fields["type"])
    for key in ("scope", "purpose", "method"):
        if key in fields:
            case[key] = dimensions[key]
    if "priority" in fields:
        p = str(fields["priority"]).lower()
        if p in ("high", "medium", "low"):
            case["priority"] = p
    if "task" in fields:
        task = fields["task"]
        if isinstance(task, str) and task.isdigit():
            case["task"] = int(task)
        elif isinstance(task, int) and task > 0:
            case["task"] = task
        else:
            case["task"] = None
    for key in ("preconditions", "steps", "covers", "tests", "checks"):
        if key in fields:
            case[key] = _lines(fields[key])
    if tc.is_manual(case):
        case["tests"] = []
    case["updated"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return case


def remove_case(job: dict[str, Any], case_id: str) -> dict[str, Any]:
    _check_open(job)
    cases = _cases(job)
    for i, c in enumerate(cases):
        if c.get("id") == case_id:
            return cases.pop(i)
    raise PlanEditError(f"Test case '{case_id}' doesn't exist.")



# --- A re-plan: tasks are told apart by id, not position ---------------------------------------------------------------

def _title(task: Any) -> str:
    return str(task.get("title") or "" if isinstance(task, dict) else task).strip().lower()


def _key(task: Any) -> str:
    """A task's identity across a re-plan: its `run_history_id`; a task of an older plan that has none (plain text) by its title."""
    tid = task.get("run_history_id") if isinstance(task, dict) else None
    return tid if isinstance(tid, str) and tid else "title:" + _title(task)


def revision_tasks(before: list, after: list) -> dict[str, list[str]]:
    """Match stable identities first, then titles for tasks regenerated by the planner."""
    def label(task):
        return str(task.get("title") or "Untitled task" if isinstance(task, dict) else task)

    def content(task):
        if not isinstance(task, dict):
            return {"title": task}
        return {k: v for k, v in task.items() if k not in {"run_history_id", "status", "completed_at"}}

    remaining = dict(enumerate(before))
    matches = {}
    for identify in (_key, _title):
        for index, task in enumerate(after):
            if index in matches:
                continue
            key = identify(task)
            old = next((i for i, prior in remaining.items() if key and identify(prior) == key), None)
            if old is not None:
                matches[index] = remaining.pop(old)
    return {
        "added": [label(t) for i, t in enumerate(after) if i not in matches],
        "modified": [label(t) for i, t in enumerate(after) if i in matches and content(matches[i]) != content(t)],
        "removed": [label(t) for t in remaining.values()],
    }


def completed_keys(job: dict[str, Any]) -> list[str]:
    """The identities of a job's finished tasks, in plan order (tasks without an id are given one first, so a later re-plan finds them)."""
    tasks = (job.get("plan") or {}).get("tasks")
    if not isinstance(tasks, list):
        return []
    job_runs.ensure_task_ids([t for t in tasks if isinstance(t, dict)])
    done = _done(job)
    return [_key(t) for i, t in enumerate(tasks) if i in done]


def carry_completed(job: dict[str, Any], plan: dict[str, Any]) -> list[Any]:
    """Make `plan["tasks"]` a re-plan that keeps the job's finished tasks (as they were, first, with their ids) followed by the
    revised plan's other tasks. A revised task that is one of the finished ones, by id or by title, isn't added again; one that
    revises an unfinished task by title keeps that task's id (and so its run history); new work gets a new id. Dependencies the
    revised plan named by number or title become ids, and its test cases keep pointing at the same tasks. Returns the finished
    tasks; asking again of a plan that already has them first changes nothing."""
    prev = (job.get("plan") or {}).get("tasks")
    new = plan.get("tasks")
    if not isinstance(prev, list) or not isinstance(new, list):
        return []
    job_runs.ensure_task_ids([t for t in prev if isinstance(t, dict)])
    done = _done(job)
    kept = [prev[i] for i in sorted(done) if 0 <= i < len(prev)]
    kept_keys = [_key(t) for t in kept]
    if kept and [_key(t) for t in new[:len(kept)]] == kept_keys:
        return kept  # already carried
    by_title = {_title(t): _key(t) for t in kept}
    open_titles: dict[str, list[dict[str, Any]]] = {}
    for i, t in enumerate(prev):
        if i not in done and isinstance(t, dict) and isinstance(t.get("run_history_id"), str):
            open_titles.setdefault(_title(t), []).append(t)
    revised = [t if isinstance(t, dict) else {"title": str(t)} for t in new]
    for t in revised:
        if not (isinstance(t.get("run_history_id"), str) and job_runs.TASK_ID.fullmatch(t["run_history_id"])):
            match = open_titles.get(_title(t))
            if match and len(match) == 1:
                t["run_history_id"] = match[0]["run_history_id"]
    job_runs.ensure_task_ids(revised)
    if not kept:
        plan["tasks"] = revised
        return []
    position_key: dict[int, str] = {}
    added: list[dict[str, Any]] = []
    for pos, t in enumerate(revised):
        key = _key(t)
        if key in kept_keys:
            position_key[pos] = key
        elif _title(t) in by_title:
            position_key[pos] = by_title[_title(t)]
        else:
            position_key[pos] = key
            added.append(t)
    for pos, t in enumerate(revised):
        refs = t.get("depends_on")
        if any(t is a for a in added) and isinstance(refs, list) and refs:
            resolved, unresolved = job_runs.explicit_deps(t, pos, revised)
            ids = [position_key[r] for r in resolved if job_runs.TASK_ID.fullmatch(position_key[r])]
            t["depends_on"] = ids + unresolved  # what names no task stays as written, so the plan's check can say so
    final = kept + added
    final_number = {_key(t): n + 1 for n, t in enumerate(final)}
    for case in plan.get("test_cases") or []:
        if isinstance(case, dict) and isinstance(case.get("task"), int) and not isinstance(case["task"], bool):
            case["task"] = final_number.get(position_key.get(case["task"] - 1, ""))
    plan["tasks"] = final
    return kept


def finished_in(plan: dict[str, Any], previous_tasks: Any, previous_done: set[int]) -> set[int]:
    """The places in `plan` of the tasks finished in `previous_tasks` (at `previous_done`), by id, or by title while the
    planner's answer has no ids yet."""
    if not isinstance(previous_tasks, list) or not isinstance(plan.get("tasks"), list):
        return set()
    finished = [previous_tasks[i] for i in previous_done if 0 <= i < len(previous_tasks)]
    keys, titles = {_key(t) for t in finished}, {_title(t) for t in finished}
    return {i for i, t in enumerate(plan["tasks"]) if _key(t) in keys
            or (_key(t).startswith("title:") and _title(t) in titles)}


def realign_completed(job: dict[str, Any], previous_tasks: list[Any], previous_done: set[int]) -> None:
    """After the job's plan was replaced: record the tasks that were finished in `previous_tasks` (at `previous_done`) by their
    place in the new plan: the completed lists, and the commit saved for each task. A finished task the new plan doesn't have
    isn't counted. Nothing changes when the plan kept them where they were."""
    tasks = (job.get("plan") or {}).get("tasks")
    if not isinstance(tasks, list) or not isinstance(previous_tasks, list) or not previous_done:
        return
    new_index = {_key(t): i for i, t in enumerate(tasks)}
    moved = {old: new_index[_key(previous_tasks[old])] for old in previous_done
             if 0 <= old < len(previous_tasks) and _key(previous_tasks[old]) in new_index}
    done = sorted(moved.values())
    for key in COMPLETED_KEYS:
        if isinstance(job.get(key), list):
            job[key] = [str(i) for i in done] if job[key] and isinstance(job[key][0], str) else done
    if isinstance(job.get("task_commits"), dict):
        job["task_commits"] = {str(moved[int(k)]): v for k, v in job["task_commits"].items() if str(k).isdigit() and int(k) in moved}
