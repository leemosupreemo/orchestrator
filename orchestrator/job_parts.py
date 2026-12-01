"""A job's parts and its outcome (progressive decomposition design, "Two statuses" and "Planning in waves").

A job's own `status` is its execution status and is never changed here. Its *outcome* is worked out when read, from its
parts: the job's own first story (Part 1, when it records `story`) and the jobs in `deferred_job_ids` and
`subtask_job_ids`, numbered in that order. Each part has a state that says why it hasn't started, if it hasn't:

    waiting   "Waiting for Part 2"        a job it depends on isn't complete
    ready     "Ready to plan"             nothing it depends on is open
    planning  "Planning"                  a plan is being made for it (`planning_since`, recent)
    later     "Planned for later"         its story's slice is Later
    feedback  "Waiting for your feedback" planned, or asking a question, and waiting on the person
    building  the job's own label         being built or reviewed (or built, with parts of its own still open)
    complete  "Complete"                  built, and when it has parts of its own, its whole outcome complete
    set_aside "Set aside"                 discarded or archived without completing: no longer required
    blocked   "Waits for a job that can't be found" / "… wait for each other"   it can never start as things are
    missing   "This part can't be found"  named by its job but not on this computer: still required, never dropped

A dependency waits for the job's whole outcome (`outcome_done`), with one exception: a part that depends on the job it
belongs to waits only for that job's own first story (Part 1, its `status`), since the job's outcome includes the part.

The outcome is complete when every required part is complete, every requirement the job owns is fulfilled (its part is
complete and its review judged its criteria Met), final verification passed on the integrated code
(`outcome_verification`, scripts/final_check.py), and nothing is blocking. `needs_final_check` says when to run it.

`ready_wave` is which waiting parts to plan now: ready, not Later, made with a story (parts from before parts kept their
story are only planned by hand), within the cap. Pure over job dicts.
"""
from __future__ import annotations

import time
from typing import Any, Callable

WAVE_CAP = 3                 # parts planned at once for one job
DEPTH_LIMIT = 8              # nesting followed when working out an outcome; deeper (or a loop) counts as not done
PLANNING_STALE = 45 * 60     # a planning run older than this has died; the part is ready again (by hand)
COMPLETE, SET_ASIDE = "completed", ("discarded", "archived")


def part_ids(job: dict[str, Any]) -> list[str]:
    return [str(i) for i in dict.fromkeys(list(job.get("deferred_job_ids") or []) + list(job.get("subtask_job_ids") or [])) if i]


def has_parts(job: dict[str, Any]) -> bool:
    return bool(part_ids(job))


def numbers(job: dict[str, Any]) -> dict[str, int]:
    """{job id: part number}: the job itself is Part 1 when it builds its own first story."""
    own = 1 if job.get("story") else 0
    found = {str(job.get("job_id")): 1} if own else {}
    for offset, pid in enumerate(part_ids(job)):
        found[pid] = own + offset + 1
    return found


def _ids(job: dict[str, Any]) -> set[str]:
    """The ids a job answers to: its own, and the waiting part's it replaced."""
    return {str(i) for i in (job.get("job_id"), job.get("replaces")) if i}


def outcome_done(job: dict[str, Any] | None, find: Callable[[str], dict[str, Any] | None], _seen: tuple[str, ...] = ()) -> bool:
    """Whether the job's outcome is done: built, and when it has parts, its whole outcome complete (every part, its
    requirements and its final verification). A loop of parents, or nesting past DEPTH_LIMIT, is not done (fails closed)."""
    if not job or str(job.get("status") or "") != COMPLETE:
        return False
    if not has_parts(job):
        return True
    key = str(job.get("job_id") or "")
    if key in _seen or len(_seen) >= DEPTH_LIMIT:
        return False
    out = outcome(job, find, _seen=_seen + (key,))
    return bool(out and out["complete"])


def _depends_on_its_job(part: dict[str, Any], dep: dict[str, Any]) -> bool:
    """`dep` is the job this part belongs to (it lists the part among its parts)."""
    return bool(_ids(part) & set(part_ids(dep)))


def _dep_done(part: dict[str, Any], dep: dict[str, Any], find: Callable[[str], dict[str, Any] | None], _seen: tuple[str, ...]) -> bool:
    if _depends_on_its_job(part, dep):
        return str(dep.get("status") or "") == COMPLETE   # its job's own first story: a milestone, not the whole outcome
    return outcome_done(dep, find, _seen)


def _waiting_on(part: dict[str, Any], find: Callable[[str], dict[str, Any] | None], _seen: tuple[str, ...] = ()) -> list[str]:
    return [str(d) for d in part.get("depends_on") or [] if not (dep := find(str(d))) or not _dep_done(part, dep, find, _seen)]


def _in_loop(part: dict[str, Any], find: Callable[[str], dict[str, Any] | None]) -> bool:
    """Whether following `depends_on` from this part comes back to it: those parts wait for each other forever."""
    mine, stack, seen = _ids(part), [str(d) for d in part.get("depends_on") or []], set()
    while stack and len(seen) < 200:
        d = stack.pop()
        if d in mine:
            return True
        if d in seen:
            continue
        seen.add(d)
        dep = find(d)
        if dep:
            if _ids(dep) & mine:
                return True
            stack += [str(x) for x in dep.get("depends_on") or []]
    return False


def state(part: dict[str, Any], find: Callable[[str], dict[str, Any] | None], numbered: dict[str, int],
          own_label: str = "", now: float | None = None, _seen: tuple[str, ...] = (), own: bool = False) -> dict[str, str]:
    """{"key", "label"} for one part. `own_label` is the part's own job state label, used while it's being built. `own`:
    the job's own first story (Part 1), complete once built (its parts are the rest of the job, not part of Part 1)."""
    now = time.time() if now is None else now
    status = str(part.get("status") or "")
    if status == COMPLETE:
        if own or outcome_done(part, find, _seen):
            return {"key": "complete", "label": "Complete"}
        key = str(part.get("job_id") or "")
        nested = (outcome(part, find, now=now, _seen=_seen + (key,))
                  if has_parts(part) and key not in _seen and len(_seen) < DEPTH_LIMIT else None)
        return {"key": "building", "label": f"Its own parts: {nested['headline'][0].lower() + nested['headline'][1:]}" if nested
                else "Can't be worked out: its parts loop back to it or nest too deep."}
    if status in SET_ASIDE:
        return {"key": "set_aside", "label": "Set aside"}
    if status == "backlog":
        if _in_loop(part, find):
            return {"key": "blocked", "label": "Can't start: these parts wait for each other. Change what one of them waits for."}
        missing = [d for d in part.get("depends_on") or [] if not find(str(d))]
        if missing:
            return {"key": "blocked", "label": f"Can't start: it waits for a job that can't be found ({missing[0]})."}
        open_deps = _waiting_on(part, find, _seen)
        if open_deps:
            first = open_deps[0]
            name = f"Part {numbered[first]}" if first in numbered else ((find(first) or {}).get("title") or "another part")
            return {"key": "waiting", "label": f"Waiting for {name}"}
        if part.get("planning_since") and now - float(part["planning_since"]) < PLANNING_STALE:
            return {"key": "planning", "label": "Planning"}
        if str((part.get("story") or {}).get("slice") or "") == "Later":
            return {"key": "later", "label": "Planned for later"}
        return {"key": "ready", "label": "Ready to plan"}
    if status in ("planned", "human-needed", "designing") or part.get("human_clarification_question"):
        return {"key": "feedback", "label": "Waiting for your feedback"}
    return {"key": "building", "label": own_label or status.replace("-", " ").capitalize() or "Building"}


def _review_evidence(part: dict[str, Any]) -> tuple[bool, str]:
    """Whether a complete part's review says its criteria were met: reviewed, nothing unmet, no blocker."""
    review = part.get("review_outcome") if isinstance(part.get("review_outcome"), dict) else None
    if review is None:
        return False, "finished without a review"
    if review.get("needs_changes") or review.get("unmet_criteria") or review.get("has_blockers"):
        return False, "its review found criteria not met or a blocker"
    criteria = (part.get("story") or {}).get("acceptance_criteria") or []
    if criteria and not review.get("met_criteria"):
        return False, "its review didn't mark its criteria Met"
    return True, ""


def fulfilment(job: dict[str, Any], find: Callable[[str], dict[str, Any] | None], _seen: tuple[str, ...] = ()) -> list[dict[str, Any]]:
    """Each requirement the job owns (its spec's functional requirements with ids): which part owns it, and whether it's
    fulfilled (that part is complete and its review judged its criteria Met, with no blocker) — `state` is fulfilled,
    pending (its part isn't complete), unevidenced (complete without that evidence) or unowned (no part owns it)."""
    spec = job.get("spec") if isinstance(job.get("spec"), dict) else {}
    requirements = [r for r in spec.get("functional_requirements") or [] if isinstance(r, dict) and r.get("id")]
    if not requirements:
        return []
    numbered = numbers(job)
    owners: dict[str, tuple[str, dict[str, Any]]] = {}
    for pid, part in ([(str(job.get("job_id")), job)] if job.get("story") else []) + [(i, find(i)) for i in part_ids(job)]:
        for rid in ((part or {}).get("story") or {}).get("covers") or []:
            owners.setdefault(str(rid), (pid, part))
    rows = []
    for req in requirements:
        rid = str(req["id"])
        row = {"id": rid, "text": str(req.get("text") or ""), "owner": None, "state": "unowned", "why": "No part owns it."}
        if rid in owners:
            pid, part = owners[rid]
            row["owner"] = numbered.get(pid)
            done = str(part.get("status") or "") == COMPLETE if part is job else outcome_done(part, find, _seen)
            if not done:
                row.update(state="pending", why=f"Part {numbered.get(pid)} isn't complete.")
            else:
                ok, why = _review_evidence(part)
                row.update(state="fulfilled" if ok else "unevidenced", why="" if ok else f"Part {numbered.get(pid)} {why}.")
        rows.append(row)
    return rows


VERIFY_STALE = 3 * 3600   # a final verification "running" longer than this died with its process
WAIT_RETRY = 10 * 60      # a check waiting for a part to be merged looks again this often


def verification(job: dict[str, Any], now: float | None = None) -> dict[str, Any]:
    """The job's final verification as recorded (`outcome_verification`), with `state`: none, running, waiting (for a
    part to be merged), passed or failed."""
    now = time.time() if now is None else now
    record = job.get("outcome_verification") if isinstance(job.get("outcome_verification"), dict) else {}
    result = record.get("result")
    if result == "running" and now - float(record.get("at") or 0) > VERIFY_STALE:
        result = None
    return {**record, "state": result if result in ("running", "waiting", "passed", "failed") else "none"}


def last_completed_at(job: dict[str, Any], find: Callable[[str], dict[str, Any] | None]) -> float:
    """When the most recent of the job's parts (or its own part) completed, as a timestamp (0 when unknown)."""
    from datetime import datetime
    stamps = []
    for part in [job] + [find(i) for i in part_ids(job)]:
        value = (part or {}).get("completed_at")
        try:
            stamps.append(float(value) if isinstance(value, (int, float)) else datetime.fromisoformat(str(value)).timestamp())
        except (TypeError, ValueError):
            continue
    return max(stamps or [0.0])


def needs_final_check(job: dict[str, Any], find: Callable[[str], dict[str, Any] | None], now: float | None = None) -> bool:
    """Every required part complete and every requirement fulfilled, and no final verification yet for the latest of
    them (none, or one from before a part completed since, such as a part that fixed a failure)."""
    out = outcome(job, find, now=now)
    if not out or not out["parts_complete"] or out["gaps"]:
        return False
    check = out["verification"]
    if check["state"] == "running":
        return False
    if check["state"] == "waiting":
        return (time.time() if now is None else now) - float(check.get("at") or 0) >= WAIT_RETRY
    return check["state"] == "none" or float(check.get("at") or 0) < last_completed_at(job, find)


def outcome(job: dict[str, Any], find: Callable[[str], dict[str, Any] | None],
            own_label: Callable[[dict[str, Any]], str] = lambda part: "", now: float | None = None,
            _seen: tuple[str, ...] = ()) -> dict[str, Any] | None:
    """The job's outcome status, or None for a job without parts: each part (number, title, state, what it waits for),
    each requirement and its evidence (`fulfilment`), the final verification, and the headline. `complete` only when
    all four hold: every required part complete, every requirement fulfilled, final verification passed on the
    integrated code, and nothing blocking (a failed check or review is blocking)."""
    ids = part_ids(job)
    if not ids:
        return None
    numbered = numbers(job)
    owned_ids = [r.get("id") for r in ((job.get("spec") or {}).get("functional_requirements") or []) if isinstance(r, dict) and r.get("id")]
    rows = []
    entries = ([(str(job.get("job_id")), job)] if job.get("story") else []) + [(pid, find(pid)) for pid in ids]
    for pid, part in entries:
        if part is None:  # named but not found (deleted, or not synced here yet): still required, never dropped
            rows.append({"id": pid, "number": numbered.get(pid), "title": pid, "state": "missing",
                         "label": "This part can't be found. Restore it, or set its work aside on purpose.",
                         "waits_for": [], "own": False, "serves": True})
            continue
        st = state(part, find, numbered, own_label(part), now, _seen=_seen, own=part is job)
        story = part.get("story") if isinstance(part.get("story"), dict) else {}
        rows.append({"id": pid, "number": numbered.get(pid), "title": story.get("title") if part is job
                     else part.get("title") or pid, "state": st["key"], "label": st["label"],
                     "waits_for": [d for d in _waiting_on(part, find, _seen)], "own": part is job,
                     # a part that owns none of the job's requirements may not serve it (a fix part needn't own one)
                     "serves": not (owned_ids and story and not story.get("covers") and not str(story.get("id") or "").startswith("fix-"))})
    required = [r for r in rows if r["state"] != "set_aside"]
    done = sum(1 for r in required if r["state"] == "complete")
    parts_complete = bool(required) and done == len(required)
    reqs = fulfilment(job, find, _seen)
    gaps = [r for r in reqs if r["state"] != "fulfilled"]
    check = verification(job, now)
    complete = parts_complete and not gaps and check["state"] == "passed"
    if not parts_complete:
        headline = f"In progress · {done} of {len(required)} parts complete"
    elif gaps:
        headline = f"All parts complete · {len(gaps)} requirement{'s' if len(gaps) != 1 else ''} not yet evidenced"
    elif check["state"] == "failed":
        headline = "Final verification failed"
    elif check["state"] == "passed":
        headline = "Complete"
    elif check["state"] == "running":
        headline = "All parts complete · final verification running"
    elif check["state"] == "waiting":
        headline = f"All parts complete · {check.get('reason') or 'final verification waiting'}"
    else:
        headline = "All parts complete · final verification next"
    return {"parts": rows, "done": done, "required": len(required), "parts_complete": parts_complete,
            "requirements": reqs, "gaps": len(gaps), "verification": check, "complete": complete,
            "blocked": parts_complete and check["state"] == "failed",  # a fix part being built isn't blocked any more
            "headline": headline}


def ready_wave(job: dict[str, Any], find: Callable[[str], dict[str, Any] | None], now: float | None = None,
               cap: int = WAVE_CAP) -> list[str]:
    """The parts of `job` to plan now: ready (not waiting, not Later, not already planning), made with a story, while
    fewer than `cap` of its parts are being planned or waiting on the person's approval of a plan."""
    if str(job.get("status") or "") in SET_ASIDE:
        return []
    numbered = numbers(job)
    parts = [(pid, find(pid)) for pid in part_ids(job)]
    states = {pid: state(p, find, numbered, now=now)["key"] for pid, p in parts if p}
    busy = sum(1 for key in states.values() if key in ("planning", "feedback"))
    ready = [pid for pid, p in parts if p and states.get(pid) == "ready" and p.get("story") and not p.get("auto_planned")]
    return ready[:max(0, cap - busy)]


PREVIEW_LABELS = {"now": "Planned now", "alongside": "Starts once you approve", "later": "Planned for later"}


def preview(job: dict[str, Any]) -> dict[str, Any] | None:
    """Before the plan is approved, the parts it will make (from its spec's stories, living_spec.parts_in_order), so
    the person decides on the plan with the whole sequence in view. Part 1 is this plan; the rest say when they'll
    start. Each requirement shows the part that owns it. None for a single outcome or once the parts exist."""
    from orchestrator import living_spec
    if has_parts(job) or str(job.get("status") or "") in ("decomposed",) + SET_ASIDE + (COMPLETE,):
        return None
    spec = job.get("spec") if isinstance(job.get("spec"), dict) else {}
    parts = living_spec.parts_in_order(spec)
    if not parts:
        return None
    rows = [{"id": str(job.get("job_id")) if p["number"] == 1 else f"preview-{p['number']}", "number": p["number"],
             "title": p["story"].get("title"), "state": "planning" if p["number"] == 1 else "later" if p["when"] == "later" else "waiting",
             "label": (f"Will wait for " + " and ".join(f"Part {d}" for d in p["needs"])) if p["when"] == "after"
             else PREVIEW_LABELS[p["when"]], "waits_for": [], "own": p["number"] == 1, "serves": bool(p["story"].get("covers"))}
            for p in parts]
    owner = {str(c): p["number"] for p in parts for c in p["story"].get("covers") or []}
    requirements = [{"id": str(r["id"]), "text": str(r.get("text") or ""), "owner": owner.get(str(r["id"])),
                     "state": "pending" if str(r["id"]) in owner else "unowned", "why": ""}
                    for r in spec.get("functional_requirements") or [] if isinstance(r, dict) and r.get("id")]
    return {"preview": True, "parts": rows, "done": 0, "required": len(rows), "parts_complete": False, "requirements": requirements,
            "gaps": len(requirements), "verification": {"state": "none"}, "complete": False, "blocked": False,
            "headline": f"{len(rows)} parts: this plan is Part 1; the others are made when you approve it"}
