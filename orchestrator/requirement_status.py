"""What is left of a job, requirement by requirement, for a single job and a job of parts alike.

Each row is {"id", "text", "status", "why"}. Worked out when read, from what the review, the plan and the parts recorded:

    verified         its acceptance evidence holds for the current code (the same test the completion gate uses)
    failed           a check ran and found it not met
    blocked          something it needs is unavailable, or a decision is needed first
    unverified       built, not proven yet (a check that never ran is this, never failed)
    not_implemented  work on it remains
    waived           set aside on purpose, with the reason

Only the job's own requirements are listed. A verified one carries its `evidence`. `outcomes` groups them for the page. `why` is empty when the status says it all; an unverified one always has it.
"""
from __future__ import annotations

import math
import re
from typing import Any, Callable

VERIFIED, FAILED, BLOCKED, UNVERIFIED, NOT_IMPLEMENTED, WAIVED = (
    "verified", "failed", "blocked", "unverified", "not_implemented", "waived")
ORDER = (FAILED, BLOCKED, NOT_IMPLEMENTED, UNVERIFIED, WAIVED, VERIFIED)  # what needs attention first
PART_STATUS = {"fulfilled": VERIFIED, "pending": NOT_IMPLEMENTED, "unowned": NOT_IMPLEMENTED, "unevidenced": UNVERIFIED,
               "set_aside": BLOCKED, "waived": WAIVED}
CLEAR = 0.8  # a criterion goes under a requirement only when every other scores below this share of its score
BUILT = ("review-needed", "completed", "archived")


def rows(job: dict[str, Any], *, find: Callable[[str], dict[str, Any] | None] | None = None, head: str | None = None,
         prerequisites: list[dict[str, Any]] | None = None, shared_branch: bool = True) -> list[dict[str, str]]:
    from orchestrator import job_parts
    found = (_of_parts(job, find, shared_branch=shared_branch)
             if find is not None and job_parts.has_parts(job, find)
             else _of_single(job, head, prerequisites or []))
    return sorted(found, key=lambda r: ORDER.index(r["status"]))


def counts(found: list[dict[str, str]]) -> dict[str, int]:
    return {status: sum(1 for r in found if r["status"] == status) for status in ORDER}


def outcomes(job: dict[str, Any], found: list[dict[str, str]]) -> list[dict[str, Any]]:
    """`found` as a person reads it: one entry per requirement of the job, with its acceptance criteria inside, as
    {id, label, status, waived, conditions}, with `text`, the whole wording, when the label is only its opening. Only a view: every row is in exactly one entry, and an entry is verified only when
    all its rows are (waived ones aside, which `waived` counts so the page can say so). The completion gate judges the rows and never this grouping."""
    requirements, criteria = _stated(job)
    parents = {rid: text for rid, text, _ in requirements.values()}
    by_id = {rid: summary for rid, _, summary in requirements.values()}
    groups: dict[str, list[dict[str, str]]] = {}
    for row in found:  # the requirements themselves first, so a criterion joins the entry of its own
        if row["id"] in by_id:
            groups.setdefault(row["id"], []).append(row)
    for row in found:
        if row["id"] in by_id:
            continue
        stated = criteria.get(_key(row["text"]), "")
        parent = stated if stated in by_id else _closest(row["text"], parents)
        groups.setdefault(parent or f"criterion:{row['id'] or row['text']}", []).append(row)
    out = []
    for key, rows_ in groups.items():
        counted = [r["status"] for r in rows_ if r["status"] != WAIVED]
        wording = parents.get(key) or rows_[0]["text"]
        part = next((r["part"] for r in rows_ if r.get("part")), None)
        out.append({"id": key if key in by_id else rows_[0]["id"], "label": by_id.get(key) or _short(wording), **({} if by_id.get(key) else {"text": wording}),
                    **({"part": part} if part is not None else {}),
                    "status": min(counted, key=ORDER.index) if counted else WAIVED, "waived": len(rows_) - len(counted), "conditions": rows_})
    return sorted(out, key=lambda o: ORDER.index(o["status"]))


def _key(text: Any) -> str:
    return " ".join(str(text or "").split()).lower()


def _stated(job: dict[str, Any]) -> tuple[dict[str, tuple[str, str, str]], dict[str, str]]:
    """The job's requirements, {wording in lower case: (id, wording, plain summary)}, and the requirement each criterion says it belongs to."""
    from orchestrator import acceptance
    job = acceptance.without_retry_notes(job)
    requirements: dict[str, tuple[str, str, str]] = {}
    criteria: dict[str, str] = {}
    for source in (job.get("spec"), job.get("intent_baseline")):
        if not isinstance(source, dict):
            continue
        for item in [*(source.get("functional_requirements") or []), *(source.get("requirements") or [])]:
            if isinstance(item, dict) and item.get("id") and item.get("text"):
                requirements.setdefault(_key(item["text"]), (str(item["id"]), str(item["text"]), " ".join(str(item.get("summary") or "").split())))
        for item in source.get("acceptance_criteria") or []:
            if isinstance(item, dict) and item.get("requirement_id"):
                criteria.setdefault(_key(item.get("text")), str(item["requirement_id"]))
    return requirements, criteria


def _closest(text: str, requirements: dict[str, str]) -> str:
    """The requirement a criterion that names none is about, by the distinctive words they share, two at least. "" when
    none is, or when another fits nearly as well: it then stands on its own rather than under a guess."""
    from orchestrator.job_overlap import words
    if len(requirements) < 2:
        return next(iter(requirements), "")
    said = {rid: words(wording) for rid, wording in requirements.items()}
    weight = {w: math.log(len(said) / sum(w in other for other in said.values())) + 0.1 for wording in said.values() for w in wording}
    mine = words(text)
    scores = {rid: sum(weight[w] for w in wording & mine) / math.sqrt(sum(weight[w] for w in wording) or 1) for rid, wording in said.items()}
    telling = {rid: score for rid, score in scores.items() if sum(weight[w] > 0.1 for w in said[rid] & mine) >= 2}
    near = [rid for rid, score in telling.items() if score >= CLEAR * max(telling.values())]
    return near[0] if len(near) == 1 else ""


def _short(text: str, limit: int = 90) -> str:
    """A requirement's wording as a heading, for one planned without a plain summary: its opening statement. The whole of it
    is always among the conditions."""
    plain = " ".join(re.sub(r"\s*\([^()]*\)", "", text).split()) or text
    plain = re.split(r"(?:[:;]|(?<=\w)[.!?])\s", plain, maxsplit=1)[0].rstrip(".:; ")
    return plain if len(plain) <= limit else plain[:limit].rsplit(" ", 1)[0].rstrip(",;: ") + "…"


def _row(rid: str, text: str, status: str, why: str = "") -> dict[str, str]:
    return {"id": rid, "text": text, "status": status, "why": " ".join(str(why or "").split())[:300]}


def _of_parts(job: dict[str, Any], find: Callable[[str], dict[str, Any] | None], *, shared_branch: bool = True) -> list[dict[str, Any]]:
    from orchestrator import job_parts
    return [
        {**_row(r["id"], r["text"], PART_STATUS.get(r["state"], UNVERIFIED), r.get("why") or ""),
         **({"part": r["owner"]} if r.get("owner") is not None else {})}
        for r in job_parts.fulfilment(job, find, shared_branch=shared_branch)
    ]


def _of_single(job: dict[str, Any], head: str | None, prerequisites: list[dict[str, Any]]) -> list[dict[str, str]]:
    from orchestrator import acceptance, required_resources
    mandatory = acceptance.criteria(job, limit=None)
    record_for = acceptance.verification_records(job)
    stale = acceptance.evidence_stale(job, mandatory, head)
    tests_failed = str(job.get("test_status") or "").lower() == "failed" or (job.get("test_validation") or {}).get("passed") is False
    waits = {str(rid): str(p.get("summary") or "") for p in prerequisites for rid in p.get("requirement_ids") or []}
    for lacking in required_resources.still_open(job):
        for rid in lacking.get("requirement_ids") or []:
            waits.setdefault(rid, f"Waits for: {lacking['name']}")
    remaining = _work_remaining(job)
    waived = job.get("waived") if isinstance(job.get("waived"), dict) else {}
    found = []
    for req in mandatory:
        rid, text = str(req.get("id") or "").strip(), str(req.get("text") or "")
        rec = record_for(req)
        status = str((rec or {}).get("status") or "").lower()
        if rec and not stale and not tests_failed and not acceptance.record_gap(req, rec, job, mandatory, head):
            found.append({**_row(rid, text, VERIFIED), "evidence": " ".join(str(rec.get("evidence") or "").split())})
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


def tasks_built(job: dict[str, Any] | None, rid: str) -> bool:
    """Whether every task for a requirement is done, in a job that has tasks: it is built, though maybe not verified."""
    plan = (job or {}).get("plan")
    return bool(isinstance(plan, dict) and plan.get("tasks")) and not _work_remaining(job or {})(rid)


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
