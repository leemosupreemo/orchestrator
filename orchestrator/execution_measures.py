"""How jobs are running toward their outcomes (persistent execution, slice 4: docs/superpowers/specs/2026-12-01-persistent-
execution-design.md). Read from what jobs already record; nothing new is stored and no model is called:

- questions answered without stopping (`clarification_history` entries `routed`): pauses avoided;
- YOLO's automatic answers (`auto`, not `routed`) and the person's answers (neither, asked by an agent rather than at intake);
- continuations: times a builder was told to carry on instead of stopping (`continuations`);
- the Senior Architect's reviews that needed a second round (`verification.round` 2);
- verified outcomes (`outcome_verification.result` passed) and failed final checks, how long each took from the job's
  creation, and the person's interventions per verified outcome (their answers and approvals across the job and its parts);
- whether the project is learning from unsuccessful work: verified outcomes that needed no correction (first pass), corrections
  per verified outcome, jobs that needed rework or hit a regression, how often a problem already in the lessons came back
  (and whether a verified fix held), and, with enough verified outcomes, how first-pass rate and corrections differ between the
  earlier and later half. These are observations over time: nothing here shows the lessons caused a change.
- what choosing models cost: attempts by models that couldn't do the work, attempts that ruling a model out first would have
  saved, and tokens per verified outcome over all its attempts (model_attempts.summary, this computer's calls).
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Iterable

AGENT_ASKERS = (None, "", "planner", "builder", "debugger", "architect", "reviewer", "scope")


def _history(job: dict[str, Any]) -> list[dict[str, Any]]:
    return [e for e in job.get("clarification_history") or [] if isinstance(e, dict) and e.get("answer")]


def person_interventions(job: dict[str, Any]) -> int:
    """The person's answers to an agent's questions (not the ones given at intake) and their own plan approvals."""
    answers = sum(1 for e in _history(job) if not e.get("auto") and e.get("asker") in AGENT_ASKERS)
    approved = 1 if (job.get("plan_approval") or {}).get("by") == "person" else 0
    return answers + approved


def _when(value: Any) -> float | None:
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return datetime.fromisoformat(str(value)).timestamp()
    except ValueError:
        return None


def _median(values: list[float]) -> float | None:
    values = sorted(values)
    if not values:
        return None
    mid = len(values) // 2
    return round(values[mid] if len(values) % 2 else (values[mid - 1] + values[mid]) / 2, 1)


def _family(root: dict[str, Any], by_id: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Return `root` and all nested child parts (`deferred_job_ids` / `subtask_job_ids`) present in `by_id`."""
    out, seen, queue = [], set(), [root]
    while queue:
        cur = queue.pop(0)
        cid = str(cur.get("job_id") or "")
        if cid:
            if cid in seen:
                continue
            seen.add(cid)
        out.append(cur)
        for pid in dict.fromkeys(list(cur.get("deferred_job_ids") or []) + list(cur.get("subtask_job_ids") or [])):
            key = str(pid)
            if key in by_id and key not in seen:
                queue.append(by_id[key])
    return out


MIN_FOR_TREND = 6


def corrections(job: dict[str, Any]) -> int:
    """Corrective attempts the job spent (the shared correction budget counts implementation, debug and strategy changes alike)."""
    budget = job.get("correction_budget") or {}
    return int(budget.get("total_attempts") or 0) + int(budget.get("earlier_attempts") or 0)


def needed_rework(job: dict[str, Any]) -> bool:
    """A refinement that was undone or regressed, or a correction that introduced something new."""
    from orchestrator import experience_loop
    versions = [v for v in job.get("experience_versions") or [] if isinstance(v, dict)]
    return (any(v.get("feedback_type") == "undo" or v.get("regressed") or v.get("refactor_recommended") for v in versions)
            or experience_loop.job_evidence(job)["regression"])


def _rate(rows: list[tuple[float, bool, int]]) -> dict[str, Any]:
    return {"outcomes": len(rows), "first_pass_rate": round(sum(1 for _, first, _ in rows if first) / len(rows), 2),
            "corrections_per_outcome": round(sum(n for _, _, n in rows) / len(rows), 2)}


def measures(jobs: Iterable[dict[str, Any]], lessons: Iterable[dict[str, Any]] | None = None,
             attempts: dict[str, Any] | None = None) -> dict[str, Any]:
    """The summary the Activity page shows, over every job here, active and archived. `attempts` is this computer's record of its
    model calls (model_attempts.summary): calls another computer made for a job aren't in it."""
    jobs = [j for j in jobs if isinstance(j, dict)]
    by_id = {str(j.get("job_id") or ""): j for j in jobs}
    routed = sum(1 for j in jobs for e in _history(j) if e.get("routed"))
    yolo = sum(1 for j in jobs for e in _history(j) if e.get("auto") and not e.get("routed"))
    verified, failed, hours, per_outcome = 0, 0, [], []
    attempts = attempts or {}
    tokens = attempts.get("tokens_by_job") or {}
    spent_tokens: list[float] = []
    outcomes: list[tuple[float, bool, int]] = []   # (when verified, needed no correction, corrections spent)
    for job in jobs:
        record = job.get("outcome_verification") if isinstance(job.get("outcome_verification"), dict) else {}
        if record.get("result") == "failed":
            failed += 1
        if record.get("result") != "passed":
            continue
        verified += 1
        start, end = _when(job.get("created_at")), _when(record.get("finished_at") or record.get("at"))
        if start is not None and end is not None and end >= start:
            hours.append((end - start) / 3600)
        family = _family(job, by_id)
        per_outcome.append(sum(person_interventions(j) for j in family))
        spent = sum(corrections(j) for j in family)
        if used := sum(int(tokens.get(str(j.get("job_id"))) or 0) for j in family):
            spent_tokens.append(float(used))
        outcomes.append((end if end is not None else 0.0, spent == 0, spent))
    lessons = [e for e in lessons or [] if isinstance(e, dict)]
    solutions = sum(1 for e in lessons if e.get("kind") == "solution")   # what worked; everything below counts what went wrong
    lessons = [e for e in lessons if e.get("kind") != "solution"]
    outcomes.sort(key=lambda row: row[0])
    half = len(outcomes) // 2
    trend = ({"earlier": _rate(outcomes[:half]), "later": _rate(outcomes[half:]),
              "note": "Observed over time; not shown to be caused by the lessons."} if len(outcomes) >= MIN_FOR_TREND else None)
    resolutions = [(e.get("resolution") or {}).get("status") for e in lessons]
    return {
        "jobs": len(jobs),
        "pauses_avoided": routed,
        "yolo_answers": yolo,
        "person_interventions": sum(person_interventions(j) for j in jobs),
        "continuations": sum(int(j.get("continuations") or 0) for j in jobs),
        "architect_second_rounds": sum(1 for j in jobs if int((j.get("verification") or {}).get("round") or 1) >= 2),
        "outcomes_verified": verified,
        "final_checks_failed": failed,
        "median_hours_to_verified": _median(hours),
        "median_interventions_per_verified": _median([float(n) for n in per_outcome]),
        "verified_first_pass": sum(1 for _, first, _ in outcomes if first),
        "corrections_per_verified": round(sum(n for _, _, n in outcomes) / len(outcomes), 2) if outcomes else None,
        "capability_failures": attempts.get("incapable"),
        "avoidable_attempts": attempts.get("avoidable"),
        "model_attempts": attempts.get("attempts"),
        "median_tokens_per_verified": _median(spent_tokens),
        "jobs_needing_rework": sum(1 for j in jobs if needed_rework(j)),
        "lessons": len(lessons),
        "solutions_kept": solutions,
        "lessons_recovered": resolutions.count("recovered"),
        "lessons_with_remedy": resolutions.count("remedied"),
        "problems_that_came_back": sum(max(0, len(e.get("jobs") or []) - 1) for e in lessons),
        "fixes_that_did_not_hold": resolutions.count("recurred"),
        "trend": trend,
    }
