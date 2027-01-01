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
              ("Already built in Part 1": an earlier part built all of it, so it's never planned; built_early)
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

import json
from pathlib import Path
import re
import time
from typing import Any, Callable

WAVE_CAP = 3                 # parts planned at once for one job
DEPTH_LIMIT = 8              # nesting followed when working out an outcome; deeper (or a loop) counts as not done
PLANNING_STALE = 45 * 60     # a planning run older than this has died; the part is ready again (by hand)
COMPLETE, SET_ASIDE = "completed", ("discarded", "archived")


def shared_branch_enabled(root: Path | str | None) -> bool:
    """Whether multi-part jobs share one feature branch (default True). Configured in .orchestrator/config/settings.json."""
    if root is None:
        return True
    try:
        path = Path(root) / ".orchestrator" / "config" / "settings.json"
        if not path.is_file():
            return True
        data = json.loads(path.read_text(encoding="utf-8"))
        return data.get("shared_branch_for_parts", True) is not False
    except Exception:
        return True


def shared_branch_name(parent: dict[str, Any] | None, *, enabled: bool = True) -> str:
    """The shared feature branch for `parent` and its parts, or '' when separate branches per part apply."""
    if not enabled or not isinstance(parent, dict):
        return ""
    if parent.get("shared_branch_for_parts") is False:
        return ""
    if str(parent.get("branch_mode") or "").strip().lower() == "manual":
        return ""
    return str(parent.get("branch") or "").strip()


def is_shared_branch_done(part: dict[str, Any] | None, parent: dict[str, Any] | None = None, *, enabled: bool = True) -> bool:
    """Whether `part` finished building and passed review on the parent's shared branch (so the next part can start
    without an intermediate merge to base_branch)."""
    if not isinstance(part, dict) or str(part.get("status") or "") != "review-needed":
        return False
    branch = shared_branch_name(parent or part, enabled=enabled)
    if not branch or str(part.get("branch") or "").strip() != branch:
        return False
    if str(part.get("test_status") or "").lower() == "failed":
        return False
    if isinstance(part.get("quality_gate"), dict) and part["quality_gate"].get("held"):
        return False
    return _review_evidence(part)[0]


def is_part_done(part: dict[str, Any] | None, parent: dict[str, Any] | None = None, *, enabled: bool = True) -> bool:
    """Whether `part`'s own work is done: merged/completed, or verified on the parent's shared branch."""
    if not isinstance(part, dict):
        return False
    return str(part.get("status") or "") == COMPLETE or is_shared_branch_done(part, parent, enabled=enabled)


def part_ids(job: dict[str, Any]) -> list[str]:
    return [str(i) for i in dict.fromkeys(list(job.get("deferred_job_ids") or []) + list(job.get("subtask_job_ids") or [])) if i]


def has_parts(job: dict[str, Any], find: Callable[[str], dict[str, Any] | None] | None = None) -> bool:
    """Whether the job's outcome is made of parts. Given `find`, a job that builds its own work, and whose follow-up jobs
    were all discarded or archived with none of its requirements, is a single job again."""
    ids = part_ids(job)
    return bool(ids) and (find is None or not _follow_ups_dropped(job, ids, find))


def _follow_ups_dropped(job: dict[str, Any], ids: list[str], find: Callable[[str], dict[str, Any] | None]) -> bool:
    if job.get("story") or str(job.get("status") or "") == "decomposed":
        return False  # it is a part itself, or builds nothing but its parts
    for pid in ids:
        part = find(pid)  # one that can't be found is still required, and one that owned requirements still owes them
        if not part or str(part.get("status") or "") not in SET_ASIDE or (part.get("story") or {}).get("covers"):
            return False
    return True


def ready_for_final_check(out: dict[str, Any] | None) -> bool:
    """Whether a final verification of this `outcome` has something to check: every required part is complete and every
    requirement evidenced."""
    return bool(out and out["parts_complete"] and not out["gaps"])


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


def outcome_done(job: dict[str, Any] | None, find: Callable[[str], dict[str, Any] | None], _seen: tuple[str, ...] = (),
                 *, parent: dict[str, Any] | None = None, shared_branch: bool = True) -> bool:
    """Whether the job's outcome is done: built, and when it has parts, its whole outcome complete (every part, its
    requirements and its final verification). A loop of parents, or nesting past DEPTH_LIMIT, is not done (fails closed).
    A job split into parts that builds nothing itself (no own story: `decomposed` by Split into parts) has no build of its
    own to wait for: its outcome is its parts'."""
    if not job:
        return False
    from orchestrator import built_early, job_lineage
    if built_early.is_built(parent or (find(above) if (above := job_lineage.parent_id(job)) else None), job):
        return True
    if not has_parts(job, find):
        return is_part_done(job, parent, enabled=shared_branch)
    if job.get("story") and not is_part_done(job, job, enabled=shared_branch):
        return False
    if str(job.get("status") or "") in SET_ASIDE:
        return False
    key = str(job.get("job_id") or "")
    if key in _seen or len(_seen) >= DEPTH_LIMIT:
        return False
    out = outcome(job, find, _seen=_seen + (key,), shared_branch=shared_branch)
    return bool(out and out["complete"])


def _depends_on_its_job(part: dict[str, Any], dep: dict[str, Any]) -> bool:
    """`dep` is the job this part belongs to (it lists the part among its parts)."""
    return bool(_ids(part) & set(part_ids(dep)))


def _dep_done(part: dict[str, Any], dep: dict[str, Any], find: Callable[[str], dict[str, Any] | None], _seen: tuple[str, ...],
              *, parent: dict[str, Any] | None = None, shared_branch: bool = True) -> bool:
    if _depends_on_its_job(part, dep):
        return is_part_done(dep, dep, enabled=shared_branch)   # its job's own first story: a milestone, not the whole outcome
    return outcome_done(dep, find, _seen, parent=parent, shared_branch=shared_branch)


def _waiting_on(part: dict[str, Any], find: Callable[[str], dict[str, Any] | None], _seen: tuple[str, ...] = (),
                *, parent: dict[str, Any] | None = None, shared_branch: bool = True) -> list[str]:
    return [str(d) for d in part.get("depends_on") or [] if not (dep := find(str(d))) or not _dep_done(part, dep, find, _seen, parent=parent, shared_branch=shared_branch)]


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
          own_label: str = "", now: float | None = None, _seen: tuple[str, ...] = (), own: bool = False,
          *, parent: dict[str, Any] | None = None, shared_branch: bool = True) -> dict[str, str]:
    """{"key", "label"} for one part. `own_label` is the part's own job state label, used while it's being built. `own`:
    the job's own first story (Part 1), complete once built (its parts are the rest of the job, not part of Part 1)."""
    now = time.time() if now is None else now
    status = str(part.get("status") or "")
    from orchestrator import built_early
    if not own and parent and built_early.is_built(parent, part):
        return {"key": "complete", "label": built_early.summary(parent, part, numbered)["label"]}
    split = status == "decomposed" and has_parts(part) and not part.get("story")  # builds nothing itself: its parts are it
    done_here = is_part_done(part, part if own else parent, enabled=shared_branch)
    if done_here or split:
        if own or outcome_done(part, find, _seen, parent=parent, shared_branch=shared_branch):
            return {"key": "complete", "label": "Complete"}
        key = str(part.get("job_id") or "")
        nested = (outcome(part, find, now=now, _seen=_seen + (key,), shared_branch=shared_branch)
                  if has_parts(part) and key not in _seen and len(_seen) < DEPTH_LIMIT else None)
        return {"key": "building", "label": f"Its own parts: {nested['headline'][0].lower() + nested['headline'][1:]}" if nested
                else "Can't be worked out: its parts loop back to it or nest too deep."}
    if status in SET_ASIDE:
        return {"key": "set_aside", "label": "Shelved" if status == "archived" else "Set aside"}
    if status == "backlog":
        if _in_loop(part, find):
            return {"key": "blocked", "label": "Can't start: these parts wait for each other. Change what one of them waits for."}
        missing = [d for d in part.get("depends_on") or [] if not find(str(d))]
        if missing:
            return {"key": "blocked", "label": f"Can't start: it waits for a job that can't be found ({missing[0]})."}
        open_deps = _waiting_on(part, find, _seen, parent=parent, shared_branch=shared_branch)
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
    if review.get("unreadable_review") or review.get("missing_evidence") or review.get("unverified_criteria"):
        return False, "its review lacked verification evidence for all criteria"
    from orchestrator import oversight
    current, why = oversight.review_current(part)
    if not current:
        return False, f"has a stale review: {why}"
    from orchestrator import acceptance
    criteria = acceptance.criteria(part, limit=None)
    met_lines = [str(m) for m in (review.get("met_criteria") or [])]
    spec = part.get("spec") if isinstance(part.get("spec"), dict) else {}
    plan = part.get("plan") if isinstance(part.get("plan"), dict) else {}
    has_explicit_ids = any(
        isinstance(item, dict) and item.get("id")
        for item in (*(spec.get("acceptance_criteria") or []), *(plan.get("acceptance_criteria") or []))
    ) or any(re.search(r"\bAC-\d+\b", line, re.I) for line in met_lines)
    if criteria and has_explicit_ids:
        missing_ids = [
            c["id"] for c in criteria
            if not any(re.search(rf"\b{re.escape(c['id'])}\b", line, re.I) for line in met_lines)
        ]
        if missing_ids:
            return False, f"its review did not verify expected criteria ({', '.join(missing_ids)})"
    else:
        expected = criteria or ((part.get("story") or {}).get("acceptance_criteria") or [])
        met = len(met_lines)
        if expected and met < len(expected):  # every criterion, not any one (the review lists each it judged Met)
            return False, f"its review marked {met} of {len(expected)} criteria Met"
    return True, ""


def fulfilment(job: dict[str, Any], find: Callable[[str], dict[str, Any] | None], _seen: tuple[str, ...] = (),
               *, shared_branch: bool = True) -> list[dict[str, Any]]:
    """Each requirement the job owns (its spec's functional requirements with ids): which part owns it, and whether it's
    fulfilled (that part is complete and its review judged its criteria Met, with no blocker) — `state` is fulfilled,
    pending (its part isn't complete), unevidenced (complete without that evidence) or unowned (no part owns it)."""
    from orchestrator import built_early, living_spec, requirement_status
    base = living_spec.effective_intent_baseline(job)
    raw_base = job.get("intent_baseline") if isinstance(job.get("intent_baseline"), dict) else {}
    spec = job.get("spec") if isinstance(job.get("spec"), dict) else {}
    requirements = [
        r for r in (raw_base.get("requirements") or spec.get("functional_requirements") or base.get("requirements") or [])
        if isinstance(r, dict) and r.get("id")
    ]
    if not requirements:
        return []
    numbered = numbers(job)
    owners: dict[str, tuple[str, dict[str, Any]]] = {}
    for pid, part in ([(str(job.get("job_id")), job)] if job.get("story") else []) + [(i, find(i)) for i in part_ids(job)]:
        for rid in ((part or {}).get("story") or {}).get("covers") or []:
            owners.setdefault(str(rid), (pid, part))
    rows = []
    waived = job.get("waived") if isinstance(job.get("waived"), dict) else {}
    aside = job.get("parts_set_aside") if isinstance(job.get("parts_set_aside"), dict) else {}
    for req in requirements:
        rid = str(req["id"])
        row = {"id": rid, "text": str(req.get("text") or ""), "owner": None, "state": "unowned", "why": "No part owns it."}
        if rid in owners:
            row["owner"] = numbered.get(owners[rid][0])
        if isinstance(waived.get(rid), dict):  # the person decided this outcome doesn't need it, and said why
            row.update(state="waived", why=f"Waived: {waived[rid].get('reason') or ''}".strip())
        elif rid in owners:
            pid, part = owners[rid]
            done = (is_part_done(part, job, enabled=shared_branch) if part is job
                    else outcome_done(part, find, _seen, parent=job, shared_branch=shared_branch))
            if not done and (str(part.get("status") or "") in SET_ASIDE or pid in aside):
                row.update(state="set_aside", why=f"Part {numbered.get(pid)} was set aside. Waive this requirement (and say why), "
                                                 "or revise the plan so another part owns it.")
            elif not done:
                row.update(state="pending", why=f"Part {numbered.get(pid)} isn't complete.",
                           **({"built": True} if requirement_status.tasks_built(part, rid) else {}))
            else:
                ok, why = (True, "") if built_early.is_built(job, part) else _review_evidence(part)
                row.update(state="fulfilled" if ok else "unevidenced", why="" if ok else f"Part {numbered.get(pid)} {why}.")
        rows.append(row)
    return rows


DONE_REQUIREMENT = ("fulfilled", "waived")   # anything else is a gap


def _decision(reason: str, now: float | None) -> dict[str, Any]:
    reason = " ".join(str(reason or "").split())
    if not reason:
        raise ValueError("Say why, so the decision is on record.")
    return {"reason": reason[:500], "at": time.time() if now is None else now}


def waive(job: dict[str, Any], rid: str, reason: str, undo: bool = False, now: float | None = None) -> None:
    """Record that the job's outcome doesn't need requirement `rid` (with why), or take that back. Edits `job`."""
    waived = dict(job.get("waived") or {})
    if undo:
        waived.pop(str(rid), None)
    else:
        waived[str(rid)] = _decision(reason, now)
    job["waived"] = waived


def set_aside(job: dict[str, Any], pid: str, reason: str, undo: bool = False, now: float | None = None) -> None:
    """Set part `pid` aside on purpose (one that can't be found, most often), with why, or take that back. Its
    requirements still need a waiver or another owner. Taking back a part that isn't set aside but counts as already built
    has it built anyway (built_early.decline). Edits `job`."""
    from orchestrator import built_early
    aside = dict(job.get("parts_set_aside") or {})
    if undo and str(pid) not in aside and built_early.decline(job, str(pid)):
        return
    if undo:
        aside.pop(str(pid), None)
    else:
        aside[str(pid)] = _decision(reason, now)
    job["parts_set_aside"] = aside


UNPLACED_DECISIONS = {"separate_job": "Made a separate job", "drop": "Dropped"}


def decide_unplaced(job: dict[str, Any], index: int, decision: str, reason: str, now: float | None = None) -> None:
    """Work a job left for later but couldn't make parts of (too deep, living_spec.MAX_LEVELS): the person makes it a
    separate job, or drops it with a reason. Edits `job`."""
    items = list(job.get("unplaced_parts") or [])
    if decision not in UNPLACED_DECISIONS or not 0 <= index < len(items):
        raise ValueError("Unknown decision or item.")
    record = _decision(reason, now) if decision == "drop" else {"reason": "", "at": time.time() if now is None else now}
    items[index] = {**items[index], "state": "dropped" if decision == "drop" else decision, **record}
    job["unplaced_parts"] = items


def fingerprint(job: dict[str, Any]) -> str:
    """What a final verification checked: the requirements and criteria, the parts, and the decisions about them. A
    passed check for another fingerprint is stale (the scope changed since)."""
    import hashlib
    import json as _json
    from orchestrator import living_spec
    spec = job.get("spec") if isinstance(job.get("spec"), dict) else {}
    base = living_spec.effective_intent_baseline(job)
    reqs = base.get("requirements") or spec.get("functional_requirements") or []
    what = {
        "requirements": sorted((str(r.get("id")), " ".join(str(r.get("text") or "").split())) for r in reqs
                               if isinstance(r, dict) and r.get("id")),
        "criteria": [" ".join(str(a.get("text") if isinstance(a, dict) else a).split()) for a in spec.get("acceptance_criteria") or []],
        "constraints": sorted(str(c) for c in (base.get("constraints") or []) if str(c).strip()),
        "parts": part_ids(job),
        "waived": sorted((job.get("waived") or {}).keys()),
        "set_aside": sorted((job.get("parts_set_aside") or {}).keys()),
    }
    return hashlib.sha256(_json.dumps(what, sort_keys=True).encode()).hexdigest()[:16]


VERIFY_STALE = 3 * 3600   # a final verification "running" longer than this died with its process
WAIT_RETRY = 10 * 60      # a check waiting for a part to be merged looks again this often
AUTO_RETRIES = 1          # a final verification that didn't finish (the review failed to run) is tried again by itself this often


def retry_pending(job: dict[str, Any], check: dict[str, Any]) -> bool:
    """A final verification that stopped for a reason a repeat may fix (the review didn't run or couldn't be read) and
    hasn't used its automatic retries: Orchestrator tries again before a person is asked."""
    return (check.get("state") == "unverified" and bool(check.get("recoverable"))
            and int(job.get("verification_retries") or 0) < AUTO_RETRIES)


def verification(job: dict[str, Any], now: float | None = None, *, latest_part_at: float = 0.0) -> dict[str, Any]:
    """The job's final verification as recorded (`outcome_verification`), with `state`: none, running, waiting (for a
    part to be merged), passed, failed, unverified, or stale."""
    now = time.time() if now is None else now
    record = job.get("outcome_verification") if isinstance(job.get("outcome_verification"), dict) else {}
    result = record.get("result")
    if result == "running" and now - float(record.get("at") or 0) > VERIFY_STALE:
        result = None
    if result in ("passed", "failed", "unverified"):
        fp = record.get("requirements") or record.get("fingerprint")
        if fp and fp != fingerprint(job):
            return {**record, "state": "stale"}   # the scope changed since: it checked something else
        if latest_part_at > 0 and float(record.get("at") or 0) < latest_part_at:
            return {**record, "state": "stale"}   # a part completed after this check ran
        if result == "passed" and not fp:
            return {**record, "state": "passed", "legacy": True}   # from before checks recorded what they checked
    return {**record, "state": result if result in ("running", "waiting", "passed", "failed", "unverified") else "none"}


def last_completed_at(job: dict[str, Any], find: Callable[[str], dict[str, Any] | None], *, shared_branch: bool = True) -> float:
    """When the most recent of the job's parts (or its own part) completed, as a timestamp (0 when unknown)."""
    from datetime import datetime
    stamps = []
    for part in [job] + [find(i) for i in part_ids(job)]:
        if not part:
            continue
        value = part.get("completed_at") or (part.get("updated_at") if is_shared_branch_done(part, job, enabled=shared_branch) else None)
        try:
            stamps.append(float(value) if isinstance(value, (int, float)) else datetime.fromisoformat(str(value)).timestamp())
        except (TypeError, ValueError):
            continue
    return max(stamps or [0.0])


def needs_final_check(job: dict[str, Any], find: Callable[[str], dict[str, Any] | None], now: float | None = None,
                      *, shared_branch: bool = True) -> bool:
    """Every required part complete and every requirement fulfilled, and no final verification yet for the latest of
    them (none, or one from before a part completed since, such as a part that fixed a failure)."""
    out = outcome(job, find, now=now, shared_branch=shared_branch)
    if not ready_for_final_check(out):
        return False
    check = out["verification"]
    if check["state"] == "running":
        return False
    if check["state"] == "waiting":
        return (time.time() if now is None else now) - float(check.get("at") or 0) >= WAIT_RETRY
    if check["state"] == "unverified":
        if check.get("missing_outcome_base") and bool(job.get("outcome_base")):
            return True  # prerequisite (starting commit) is now available
        if retry_pending(job, check):
            return (time.time() if now is None else now) - float(check.get("finished_at") or check.get("at") or 0) >= WAIT_RETRY
        return float(check.get("at") or 0) < last_completed_at(job, find, shared_branch=shared_branch)
    return check["state"] in ("none", "stale") or float(check.get("at") or 0) < last_completed_at(job, find, shared_branch=shared_branch)


def outcome(job: dict[str, Any], find: Callable[[str], dict[str, Any] | None],
            own_label: Callable[[dict[str, Any]], str] = lambda part: "", now: float | None = None,
            _seen: tuple[str, ...] = (), *, shared_branch: bool = True) -> dict[str, Any] | None:
    """The job's outcome status, or None for a job without parts: each part (number, title, state, what it waits for),
    each requirement and its evidence (`fulfilment`), the final verification, and the headline. `complete` only when
    all four hold: every required part complete, every requirement fulfilled, final verification passed on the
    integrated code, and nothing blocking (a failed check or review is blocking)."""
    ids = part_ids(job)
    if not has_parts(job, find):
        return None
    numbered = numbers(job)
    owned_ids = [r.get("id") for r in ((job.get("spec") or {}).get("functional_requirements") or []) if isinstance(r, dict) and r.get("id")]
    from orchestrator import built_early, oversight
    held = oversight.held_parts(job)
    rows = []
    entries = ([(str(job.get("job_id")), job)] if job.get("story") else []) + [(pid, find(pid)) for pid in ids]
    for pid, part in entries:
        decided = (job.get("parts_set_aside") or {}).get(pid) if isinstance(job.get("parts_set_aside"), dict) else None
        if isinstance(decided, dict):  # set aside on purpose by the person, with why
            rows.append({"id": pid, "number": numbered.get(pid), "title": (part or {}).get("title") or pid, "state": "set_aside",
                         "label": f"Set aside on purpose: {decided.get('reason') or ''}".strip(), "waits_for": [], "own": False,
                         "serves": True, "decided": True})
            continue
        if part is None:  # named but not found (deleted, or not synced here yet): still required, never dropped
            from orchestrator import living_spec
            rows.append({"id": pid, "number": numbered.get(pid), "title": living_spec.missing_part_title(job, pid), "state": "missing",
                         "label": "Part can't be found — restore or set aside.",
                         "waits_for": [], "own": False, "serves": True})
            continue
        st = state(part, find, numbered, own_label(part), now, _seen=_seen, own=part is job, parent=job, shared_branch=shared_branch)
        if pid in held and st["key"] in ("ready", "waiting", "later"):  # not started, and a checkpoint blocker names it
            st = {"key": "held", "label": "Held: the architect's checkpoint found a blocker. Decide on the job's page."}
        from orchestrator import living_spec
        story = part.get("story") if isinstance(part.get("story"), dict) else {}
        raw_title = story.get("title") if part is job else part.get("title") or pid
        title = living_spec.repair_part_title(raw_title, part.get("summary") or (part.get("plan") or {}).get("summary") or part.get("raw_input") or "")
        rows.append({"id": pid, "number": numbered.get(pid), "title": title or pid, "state": st["key"], "label": st["label"],
                     "waits_for": [d for d in _waiting_on(part, find, _seen, parent=job, shared_branch=shared_branch)], "own": part is job,
                     # a part that owns none of the job's requirements may not serve it (a fix part needn't own one)
                     "serves": not (owned_ids and story and not story.get("covers") and not str(story.get("id") or "").startswith("fix-")),
                     "contract": [] if part is job else contract_gaps(part, find),
                     **({"already_built": early} if part is not job and (early := built_early.summary(job, part, numbered)) else {})})
    required = [r for r in rows if r["state"] != "set_aside"]
    done = sum(1 for r in required if r["state"] == "complete")
    parts_complete = bool(required) and done == len(required)
    reqs = fulfilment(job, find, _seen, shared_branch=shared_branch)
    gaps = [r for r in reqs if r["state"] not in DONE_REQUIREMENT]
    check = verification(job, now, latest_part_at=last_completed_at(job, find, shared_branch=shared_branch))
    complete = parts_complete and not gaps and check["state"] == "passed"
    if not required:
        headline = "All parts set aside"
    elif not parts_complete:
        headline = f"In progress · {done} of {len(required)} parts complete"
    elif decide := [g for g in gaps if g["state"] == "set_aside"]:   # nothing to build: the person waives or reassigns
        headline = f"All parts complete · {len(decide)} requirement{'s' if len(decide) != 1 else ''} need{'' if len(decide) != 1 else 's'} a decision"
    elif gaps:
        headline = f"All parts complete · {len(gaps)} requirement{'s' if len(gaps) != 1 else ''} not yet evidenced"
    elif check["state"] == "stale":
        headline = "All parts complete · requirements changed since final verification: it runs again"
    elif check["state"] == "failed":
        headline = "Final verification failed"
    elif check["state"] == "unverified":
        headline = f"Final verification incomplete · {check.get('reason') or 'missing required evidence'}"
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
               cap: int = WAVE_CAP, *, shared_branch: bool = True) -> list[str]:
    """The parts of `job` to plan now: ready (not waiting, not Later, not already planning), made with a story, while
    fewer than `cap` of its parts are being planned or waiting on the person's approval of a plan. When all parts share
    one feature branch, only one child part plans/builds at a time so commits stay sequential."""
    if str(job.get("status") or "") in SET_ASIDE:
        return []
    numbered = numbers(job)
    parts = [(pid, find(pid)) for pid in part_ids(job)]
    states = {pid: state(p, find, numbered, now=now, parent=job, shared_branch=shared_branch)["key"] for pid, p in parts if p}
    if shared_branch_name(job, enabled=shared_branch):
        if any(key in ("planning", "feedback", "building") for key in states.values()):
            return []
        cap = min(cap, 1)
    busy = sum(1 for key in states.values() if key in ("planning", "feedback"))
    from orchestrator import oversight
    held = oversight.held_parts(job)   # a checkpoint blocker holds these until the person decides (oversight slice 3)
    ready = [pid for pid, p in parts if p and states.get(pid) == "ready" and p.get("story") and not p.get("auto_planned") and pid not in held]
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


def milestone(job: dict[str, Any], find: Callable[[str], dict[str, Any] | None]) -> dict[str, str]:
    """What a job reaching review means for its outcome, said without overstating it (persistent execution slice 3): a part
    built is not its job done, and a job's own Part 1 built is not the job done. {"kind", "title", "body"}; kind is
    part_built, own_part_built or ready_for_review."""
    from orchestrator import job_lineage
    title = str(job.get("title") or job.get("job_id") or "This job")
    above = job_lineage.parent_id(job)
    parent = find(above) if above else None
    if parent:
        number = numbers(parent).get(str(job.get("job_id") or "")) or numbers(parent).get(str(job.get("replaces") or ""))
        out = outcome(parent, find)
        progress = f" {parent.get('title') or above}: {out['headline'][0].lower() + out['headline'][1:]}." if out else ""
        return {"kind": "part_built", "title": f"Part {number} built" if number else "Part built",
                "body": f"{title} is ready for review.{progress} The job isn't done until all its parts are and its final check passes."}
    if has_parts(job) and (out := outcome(job, find)):
        return {"kind": "own_part_built", "title": "Part 1 built",
                "body": f"{title}: its own part is ready for review; {out['headline'][0].lower() + out['headline'][1:]}."}
    return {"kind": "ready_for_review", "title": "Ready for review", "body": f"{title} is built and its tests pass: review it."}


def verified_notice(job: dict[str, Any], record: dict[str, Any]) -> dict[str, str] | None:
    """The notification for a final verification that finished (final_check): the outcome verified, or what failed."""
    title = str(job.get("title") or job.get("job_id") or "This job")
    if record.get("result") == "passed":
        return {"kind": "outcome_verified", "title": "Outcome verified",
                "body": f"{title}: every part is complete and the combined result passed its final check."}
    if record.get("result") == "failed":
        reasons = list((record.get("review") or {}).get("failures") or [])
        held = (record.get("quality") or {}).get("held") or []
        if held:
            reasons.append(f"the quality gate holds {len(held)} finding(s) in the combined change ({held[0]})")
        why = "; ".join(reasons) or ("the build or tests failed" if not (record.get("build_ok") and record.get("test_ok")) else "see the job")
        return {"kind": "outcome_failed", "title": "Final check failed", "body": f"{title}: {why}. Needs you: make a part to fix it."}
    return None


def contract_gaps(part: dict[str, Any], find: Callable[[str], dict[str, Any] | None]) -> list[str]:
    """What a delegated part's contract is missing (architectural oversight slice 2): how it will be judged done (its story's
    "done when"), and the jobs it waits for (each must exist). Ownership is marked apart (`serves`). Plain words, for the
    Parts section."""
    gaps = []
    story = part.get("story") if isinstance(part.get("story"), dict) else {}
    if (not part.get("deferred_from")
            and not [c for c in story.get("acceptance_criteria") or [] if str(c).strip()]
            and str(part.get("status") or "") in ("backlog", "planning", "")):
        gaps.append("no done-when yet")
    missing = [str(d) for d in part.get("depends_on") or [] if not find(str(d))]
    if missing:
        gaps.append(f"waits for a job that can't be found ({missing[0]})")
    return gaps
