"""What is left of a job, requirement by requirement, for a single job and a job of parts alike.

Each row is {"id", "text", "status", "why"}. Worked out when read, from what the review, the plan and the parts recorded:

    verified         its acceptance evidence holds for the current code (the same test the completion gate uses)
    failed           a check ran and found it not met
    blocked          something it needs is unavailable, or a decision is needed first
    unverified       built, not proven yet (a check that never ran is this, never failed)
    not_implemented  work on it remains
    waived           set aside on purpose, with the reason

Only the job's own requirements are listed. `why` is empty when the status says it all; an unverified one always has it.
"""
from __future__ import annotations

from typing import Any, Callable

VERIFIED, FAILED, BLOCKED, UNVERIFIED, NOT_IMPLEMENTED, WAIVED = (
    "verified", "failed", "blocked", "unverified", "not_implemented", "waived")
ORDER = (FAILED, BLOCKED, NOT_IMPLEMENTED, UNVERIFIED, WAIVED, VERIFIED)  # what needs attention first
PART_STATUS = {"fulfilled": VERIFIED, "pending": NOT_IMPLEMENTED, "unowned": NOT_IMPLEMENTED, "unevidenced": UNVERIFIED,
               "set_aside": BLOCKED, "waived": WAIVED}
BUILT = ("review-needed", "completed", "archived")


def rows(job: dict[str, Any], *, find: Callable[[str], dict[str, Any] | None] | None = None, head: str | None = None,
         prerequisites: list[dict[str, Any]] | None = None) -> list[dict[str, str]]:
    from orchestrator import job_parts
    found = _of_parts(job, find) if find is not None and job_parts.has_parts(job, find) else _of_single(job, head, prerequisites or [])
    return sorted(found, key=lambda r: ORDER.index(r["status"]))


def counts(found: list[dict[str, str]]) -> dict[str, int]:
    return {status: sum(1 for r in found if r["status"] == status) for status in ORDER}


def _row(rid: str, text: str, status: str, why: str = "") -> dict[str, str]:
    return {"id": rid, "text": text, "status": status, "why": " ".join(str(why or "").split())[:300]}


def _of_parts(job: dict[str, Any], find: Callable[[str], dict[str, Any] | None]) -> list[dict[str, str]]:
    from orchestrator import job_parts
    return [_row(r["id"], r["text"], PART_STATUS.get(r["state"], UNVERIFIED), r.get("why") or "") for r in job_parts.fulfilment(job, find)]


def _of_single(job: dict[str, Any], head: str | None, prerequisites: list[dict[str, Any]]) -> list[dict[str, str]]:
    from orchestrator import acceptance
    mandatory = acceptance.criteria(job, limit=None)
    record_for = acceptance.verification_records(job)
    stale = acceptance.evidence_stale(job, mandatory, head)
    tests_failed = str(job.get("test_status") or "").lower() == "failed" or (job.get("test_validation") or {}).get("passed") is False
    waits = {str(rid): str(p.get("summary") or "") for p in prerequisites for rid in p.get("requirement_ids") or []}
    remaining = _work_remaining(job)
    waived = job.get("waived") if isinstance(job.get("waived"), dict) else {}
    found = []
    for req in mandatory:
        rid, text = str(req.get("id") or "").strip(), str(req.get("text") or "")
        rec = record_for(req)
        status = str((rec or {}).get("status") or "").lower()
        if rec and not stale and not tests_failed and not acceptance.record_gap(req, rec, job, mandatory, head):
            found.append(_row(rid, text, VERIFIED))
        elif rid in waits:
            found.append(_row(rid, text, BLOCKED, waits[rid]))
        elif status in ("blocked", "missing_assets"):
            found.append(_row(rid, text, BLOCKED, rec.get("evidence") or ""))
        elif status in ("unmet", "failed") and not stale:
            found.append(_row(rid, text, FAILED, rec.get("evidence") or ""))
        elif remaining(rid):
            found.append(_row(rid, text, NOT_IMPLEMENTED))
        elif rec and (stale or status == "met"):
            found.append(_row(rid, text, UNVERIFIED, "The project's tests are failing." if tests_failed and not stale
                              else "The code or requirement changed after it was checked."))
        else:
            found.append(_row(rid, text, UNVERIFIED, "No check has looked at it yet." if not rec
                              else rec.get("evidence") or "The last review couldn't confirm it and gave no evidence."))
    texts = {str(r.get("id")): str(r.get("text") or "") for source in (job.get("intent_baseline"), job.get("spec")) if isinstance(source, dict)
             for key in ("requirements", "functional_requirements", "acceptance_criteria") for r in source.get(key) or [] if isinstance(r, dict)}
    for rid, decision in waived.items():
        found.append(_row(str(rid), texts.get(str(rid)) or str(rid), WAIVED, decision.get("reason") if isinstance(decision, dict) else ""))
    return found


def _work_remaining(job: dict[str, Any]) -> Callable[[str], bool]:
    """Whether work on a requirement is still to be done: in the tasks that name it, else in any task of the plan."""
    if str(job.get("status") or "") in BUILT:
        return lambda rid: False
    plan = job.get("plan") if isinstance(job.get("plan"), dict) else {}
    tasks = plan.get("tasks") if isinstance(plan.get("tasks"), list) else []
    done = {str(i) for i in (job.get("completed_task_indices") or [])}
    open_tasks = [t for i, t in enumerate(tasks) if str(i) not in done]

    def named(task: Any) -> set[str]:
        return {str(r) for r in (task.get("requirement_ids") or [])} if isinstance(task, dict) else set()

    mapped = set().union(*(named(t) for t in tasks)) if tasks else set()
    return lambda rid: any(rid in named(t) for t in open_tasks) if rid in mapped else bool(open_tasks)
