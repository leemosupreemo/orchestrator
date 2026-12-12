"""Milestones: an optional measurable product outcome above epics (adaptive product planning, slice 2;
docs/superpowers/specs/2026-12-12-adaptive-product-planning-audit.md).

A milestone is the one new record of the product hierarchy. Epics are the existing features (`features.py`, which already has
dependencies, build order and a plan run), jobs hang off features as before, and a job with no feature is a standalone job that
milestones never touch. A product with no milestones behaves exactly as it did.

A milestone has a stable id, an outcome, acceptance criteria, the epics it needs (`epics`: feature ids) and the milestones it
needs first (`depends_on`). Its status is never set by hand, it is derived (`rollup`) from the epics and from evidence:

    waiting               a milestone it depends on is not complete (its epics are not started: `gates`)
    planned               nothing of it has started, or it has no epics yet
    in-progress           an epic is under way or done
    ready-to-demonstrate  every epic is complete; the outcome has not been shown yet
    complete              every epic is complete AND the outcome was demonstrated with evidence (`record_demonstration`)

Every epic complete is never enough: a milestone is complete only on a recorded demonstration, with evidence for EACH acceptance
criterion, of every epic its roadmap required (an epic never approved, declined or deleted since keeps it from being ready:
`required_epics`). The demonstration remembers when each epic was completed, so an epic that was reopened and completed again, or
a changed epic set, takes the demonstration back: what was shown is no longer what exists. Stored in `<runtime>/milestones.json`, written whole and under a lock (`private_files`).
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from orchestrator import features as feature_store
from orchestrator import private_files

STATUSES = ("waiting", "planned", "in-progress", "ready-to-demonstrate", "complete")
MAX_CRITERIA = 10
MAX_IMPROVEMENTS = 20


class MilestoneError(ValueError):
    pass


def store_path(runtime: Path) -> Path:
    return runtime / "milestones.json"


def load(runtime: Path) -> list[dict[str, Any]]:
    try:
        data = json.loads(store_path(runtime).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    return [m for m in data.get("milestones", []) if isinstance(m, dict) and m.get("id")] if isinstance(data, dict) else []


def _change(runtime: Path, mutate) -> Any:
    """Apply `mutate(milestones)` to the stored list under the file lock and save what it leaves; returns its answer."""
    answer: list[Any] = []

    def apply(data: dict[str, Any]) -> dict[str, Any]:
        items = [m for m in data.get("milestones", []) if isinstance(m, dict) and m.get("id")]
        answer.append(mutate(items))
        return {"milestones": items}

    private_files.update_json(store_path(runtime), apply)
    return answer[0]


def replace_all(runtime: Path, items: list[dict[str, Any]]) -> None:
    """Write the whole list (a sync's merged result), under the same lock as every other change."""
    _change(runtime, lambda current: current.__setitem__(slice(None), items))


def get(milestones: list[dict[str, Any]], milestone_id: str) -> dict[str, Any]:
    for m in milestones:
        if m["id"] == milestone_id:
            return m
    raise MilestoneError(f"No milestone named {milestone_id}")


def _text(raw: Any, limit: int) -> str:
    return " ".join(str(raw or "").split())[:limit]


def _criteria(raw: Any) -> list[str]:
    items = raw.splitlines() if isinstance(raw, str) else raw if isinstance(raw, list) else []
    return list(dict.fromkeys(c for c in (_text(i, 300) for i in items) if c))[:MAX_CRITERIA]


def _ids(raw: Any) -> list[str]:
    items = raw.splitlines() if isinstance(raw, str) else raw if isinstance(raw, list) else []
    return list(dict.fromkeys(i for i in (str(x).strip() for x in items) if i))


def _epics(raw: Any, features: list[dict[str, Any]]) -> list[str]:
    known = {f["id"] for f in features}
    out = _ids(raw)
    unknown = [e for e in out if e not in known]
    if unknown:
        raise MilestoneError(f"Unknown epic: {unknown[0]}")
    return out


def _names(epic_ids: list[str], features: list[dict[str, Any]]) -> list[str]:
    by_id = {f["id"]: f["name"] for f in features}
    return [by_id[e] for e in epic_ids if e in by_id]


def _deps(raw: Any, milestones: list[dict[str, Any]], self_id: str | None) -> list[str]:
    known = {m["id"] for m in milestones}
    out = _ids(raw)
    for d in out:
        if d == self_id:
            raise MilestoneError("A milestone can't depend on itself")
        if d not in known:
            raise MilestoneError(f"Unknown milestone: {d}")
    return out


def create(runtime: Path, name: str, outcome: str, acceptance_criteria: Any, epics: Any = None, depends_on: Any = None) -> dict[str, Any]:
    """A new milestone. It needs a name, the outcome it demonstrates and at least one acceptance criterion."""
    name, outcome, criteria = _text(name, 80), _text(outcome, 400), _criteria(acceptance_criteria)
    if not name:
        raise MilestoneError("A milestone needs a name")
    if not outcome:
        raise MilestoneError("A milestone needs the outcome it demonstrates")
    if not criteria:
        raise MilestoneError("A milestone needs at least one acceptance criterion")
    chosen = _epics(epics, feature_store.load(runtime))

    def add(items: list[dict[str, Any]]) -> dict[str, Any]:
        taken = {m["id"] for m in items}
        base = feature_store._slug(name) or "milestone"
        mid, n = base, 2
        while mid in taken:
            mid, n = f"{base}-{n}", n + 1
        milestone = {"id": mid, "name": name, "outcome": outcome, "acceptance_criteria": criteria, "epics": chosen,
                     "required_epics": _names(chosen, feature_store.load(runtime)),
                     "depends_on": _deps(depends_on, items, None), "created": time.time(), "demonstrated": None}
        items.append(milestone)
        return milestone

    return _change(runtime, add)


def update(runtime: Path, milestone_id: str, **fields: Any) -> dict[str, Any]:
    """Change a milestone's definition. Its status is derived, so there is nothing to set it to; a changed outcome, criteria or epic
    set takes back a demonstration (what was shown is no longer what was agreed)."""
    features = feature_store.load(runtime)

    def edit(items: list[dict[str, Any]]) -> dict[str, Any]:
        m = get(items, milestone_id)
        before = (m["outcome"], m["acceptance_criteria"], m["epics"])
        if "name" in fields:
            if not _text(fields["name"], 80):
                raise MilestoneError("A milestone needs a name")
            m["name"] = _text(fields["name"], 80)
        if "outcome" in fields:
            if not _text(fields["outcome"], 400):
                raise MilestoneError("A milestone needs the outcome it demonstrates")
            m["outcome"] = _text(fields["outcome"], 400)
        if "acceptance_criteria" in fields:
            if not _criteria(fields["acceptance_criteria"]):
                raise MilestoneError("A milestone needs at least one acceptance criterion")
            m["acceptance_criteria"] = _criteria(fields["acceptance_criteria"])
        if "epics" in fields:
            m["epics"] = _epics(fields["epics"], features)
            m["required_epics"] = _names(m["epics"], features)   # the person decided what the milestone needs: that is the new requirement
        if "depends_on" in fields:
            deps = _deps(fields["depends_on"], items, milestone_id)
            if feature_store.would_cycle(items, milestone_id, deps):
                raise MilestoneError("That would make milestones depend on each other in a circle")
            m["depends_on"] = deps
        if (m["outcome"], m["acceptance_criteria"], m["epics"]) != before:
            m["demonstrated"] = None
        return m

    return _change(runtime, edit)


def delete(runtime: Path, milestone_id: str) -> None:
    """Remove a milestone; the ones that waited on it no longer do. The epics and their jobs are untouched."""
    def drop(items: list[dict[str, Any]]) -> None:
        get(items, milestone_id)
        items[:] = [m for m in items if m["id"] != milestone_id]
        for m in items:
            m["depends_on"] = [d for d in m.get("depends_on") or [] if d != milestone_id]

    _change(runtime, drop)


def _improvements(raw: Any) -> list[str]:
    items = raw if isinstance(raw, list) else [raw] if raw else []
    return list(dict.fromkeys(i for i in (_text(x, 300) for x in items) if i))


def add_improvements(runtime: Path, milestone_id: str, raw: Any) -> dict[str, Any]:
    """Note things that would make the milestone better but that its acceptance criteria don't ask for. They are kept apart from
    what the milestone needs: they never change its status, reopen it or hold anything back (the stop rule: once the criteria are
    met, more work on it is a choice)."""
    new = _improvements(raw)
    if not new:
        raise MilestoneError("Say what the improvement is")

    def add(items: list[dict[str, Any]]) -> dict[str, Any]:
        m = get(items, milestone_id)
        m["improvements"] = list(dict.fromkeys([*(m.get("improvements") or []), *new]))[-MAX_IMPROVEMENTS:]
        return m

    return _change(runtime, add)


def _evidence_for(criteria: list[str], raw: Any) -> list[dict[str, str]]:
    """One piece of evidence for each acceptance criterion, in order. A list of texts, or of {evidence} dicts."""
    given = [(x.get("evidence") if isinstance(x, dict) else x) for x in raw] if isinstance(raw, list) else []
    given = [_text(g, 1000) for g in given]
    missing = [c for i, c in enumerate(criteria) if i >= len(given) or not given[i]]
    if missing:
        raise MilestoneError(f"Say how this was met: {missing[0]}" + (f" (and {len(missing) - 1} more)" if len(missing) > 1 else ""))
    return [{"criterion": c, "evidence": given[i]} for i, c in enumerate(criteria)]


def record_demonstration(runtime: Path, milestone_id: str, evidence: str = "", by: str = "you", improvements: Any = None,
                         criteria: Any = None) -> dict[str, Any]:
    """Record that the milestone's outcome was shown. `criteria` is the evidence for each acceptance criterion, in order (a
    text each): every one is needed, so one unmet or unexamined criterion can't be covered by a general remark. Refused too while
    an epic is not complete or one the roadmap required is missing. This is the only way a milestone becomes complete. `evidence`
    is an optional overall note. Improvements noticed while showing it are kept apart (`add_improvements`)."""
    features = {f["id"]: f for f in feature_store.load(runtime)}

    def show(items: list[dict[str, Any]]) -> dict[str, Any]:
        m = get(items, milestone_id)
        per_criterion = _evidence_for(m["acceptance_criteria"], criteria)
        present = [e for e in m["epics"] if e in features]
        if not present:
            raise MilestoneError("This milestone has no epics to demonstrate yet")
        gone = _missing(m, features)
        if gone:
            raise MilestoneError(f"Still needed by this milestone and not here: {gone[0]}")
        open_epics = [e for e in present if features[e].get("status") != "complete"]
        if open_epics:
            raise MilestoneError(f"Not every epic is complete yet: {features[open_epics[0]]['name']}")
        m["demonstrated"] = {"at": time.time(), "by": _text(by, 80), "evidence": _text(evidence, 2000), "criteria": per_criterion,
                             "epics": list(m["epics"]), "completed": {e: features[e].get("completed_at") for e in present}}
        if _improvements(improvements):
            m["improvements"] = list(dict.fromkeys([*(m.get("improvements") or []), *_improvements(improvements)]))[-MAX_IMPROVEMENTS:]
        return m

    return _change(runtime, show)


def _missing(m: dict[str, Any], features: dict[str, dict[str, Any]]) -> list[str]:
    """Epics the roadmap required that this milestone doesn't hold now: never approved, declined, or deleted since. A milestone with no
    record of what was required (made by hand, or before this was kept) misses nothing."""
    have = {str(features[e]["name"]).strip().lower() for e in m.get("epics") or [] if e in features}
    return [n for n in m.get("required_epics") or [] if str(n).strip().lower() not in have]


def _shown_still_holds(demo: dict[str, Any], epics: list[str], counts: dict[str, dict[str, Any]]) -> bool:
    """Whether what was demonstrated is still what exists: the same epics, none completed again since (an epic reopened and
    finished anew is different work). A demonstration from before completion times were kept is compared by time."""
    if sorted(demo.get("epics") or []) != sorted(epics):
        return False
    seen = demo.get("completed")
    for e in epics:
        done_at = (counts.get(e) or {}).get("completed_at")
        if isinstance(seen, dict):
            if seen.get(e) != done_at:
                return False
        elif (done_at or 0) > float(demo.get("at") or 0):
            return False
    return True


def _epic_state(row: dict[str, Any]) -> str:
    """An epic is complete as `features` says, under way when it or any of its jobs has started, else planned."""
    if row.get("status") == "complete":
        return "complete"
    return "in-progress" if row.get("status") == "in-progress" or row.get("jobs_total") else "planned"


def rollup(milestones: list[dict[str, Any]], features: list[dict[str, Any]], jobs: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Each milestone with its derived status and progress. `jobs` are web job summaries (`feature`, `state`), as `features.rollup`
    takes them; without them an epic counts as under way when its status says so. An epic deleted since is ignored."""
    counts = {f["id"]: f for f in feature_store.rollup(features, jobs or [])}
    layer = feature_store.layers([{"id": m["id"], "depends_on": m.get("depends_on") or []} for m in milestones])
    by_id = {m["id"]: m for m in milestones}
    out: dict[str, dict[str, Any]] = {}
    visiting: set[str] = set()

    def settle(m: dict[str, Any]) -> dict[str, Any]:
        if m["id"] in out:
            return out[m["id"]]
        visiting.add(m["id"])  # a hand-edited circle: a milestone doesn't wait on one that is waiting on it
        epics = [{"id": e, "name": counts[e]["name"], "state": _epic_state(counts[e])} for e in m.get("epics") or [] if e in counts]
        total, done = len(epics), sum(1 for e in epics if e["state"] == "complete")
        waiting = [d for d in m.get("depends_on") or []
                   if d in by_id and d not in visiting and settle(by_id[d])["status"] != "complete"]
        visiting.discard(m["id"])
        demonstrated = m.get("demonstrated") if isinstance(m.get("demonstrated"), dict) else None
        gone = _missing(m, counts)
        all_done = bool(total) and done == total and not gone
        holds = bool(demonstrated and all_done and _shown_still_holds(demonstrated, m.get("epics") or [], counts))
        if waiting:
            status = "waiting"
        elif all_done and holds:
            status = "complete"
        elif all_done:
            status = "ready-to-demonstrate"
        elif any(e["state"] != "planned" for e in epics):
            status = "in-progress"
        else:
            status = "planned"
        out[m["id"]] = {**m, "status": status, "epics_detail": epics, "epics_total": total, "epics_done": done,
                        "waiting_on": waiting, "waiting_on_names": [by_id[d]["name"] for d in waiting], "layer": layer.get(m["id"], 0),
                        # An epic reopened since the outcome was shown: it has to be shown again.
                        "demonstration_stale": bool(demonstrated and not holds), "missing_epics": gone, "improvements": list(m.get("improvements") or []),
                        # Complete means stop: what is noted in `improvements` is optional.
                        "stop": status == "complete"}
        return out[m["id"]]

    rows = [settle(m) for m in milestones]
    now = {r["id"] for r in rows if r["status"] not in ("waiting", "complete")}
    for r in rows:   # where the person's attention goes: what is under way, what comes straight after, what is further off
        r["focus"] = ("complete" if r["status"] == "complete" else "current" if r["status"] != "waiting"
                      else "upcoming" if r["waiting_on"] and all(d in now for d in r["waiting_on"]) else "future")
    return rows


def annotate(rows: list[dict[str, Any]], holds: dict[str, list[str]] | None = None,
             blockers: dict[str, str] | None = None) -> list[dict[str, Any]]:
    """What each milestone row needs from the person, for the roadmap screen (slice 6): the decisions its epics wait for (`holds`:
    feature id -> decisions, `decisions.holds`), the epics a failed combined check keeps open (`blockers`: feature id -> why,
    `features.integration_blocker`), and `next_action`, the one thing to do next. All of it is worked out here, so the page only shows it."""
    holds, blockers = holds or {}, blockers or {}
    out = []
    for r in rows:
        ids = [e["id"] for e in r["epics_detail"]]
        questions = list(dict.fromkeys(q for e in ids for q in holds.get(e, [])))
        stuck = [{"feature": e["id"], "name": e["name"], "why": blockers[e["id"]]} for e in r["epics_detail"] if blockers.get(e["id"])]
        open_epics = [e["name"] for e in r["epics_detail"] if e["state"] != "complete"]
        if r["status"] == "complete":
            action = ""
        elif stuck:
            action = f"Fix {stuck[0]['name']}: its jobs don't work together."
        elif questions:
            action = f"Answer: {questions[0]}"
        elif r.get("missing_epics"):
            action = f"Approve {r['missing_epics'][0]}: this milestone needs it."
        elif r["status"] == "ready-to-demonstrate":
            action = "Show the outcome and record the evidence."
        elif r["status"] == "waiting":
            action = "Waiting for " + ", ".join(f'"{n}"' for n in r["waiting_on_names"]) + "."
        elif not ids:
            action = "Add the epics this milestone needs."
        elif r["status"] == "planned":
            action = f"Start {open_epics[0]}."
        else:
            action = "Finish " + ", ".join(open_epics[:3]) + ("…" if len(open_epics) > 3 else "") + "."
        out.append({**r, "decisions": questions, "blockers": stuck, "next_action": action})
    return out


def sync_roadmap(runtime: Path, roadmap: dict[str, Any] | None, epics: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Make the milestones of an approved breakdown real. `roadmap` is what the breakdown proposed (`feature_map.roadmap`) and `epics`
    its epic suggestions: each milestone is created once (found again by `roadmap_key`, so its id is stable), holds the epics of
    it that are approved (as their features), and waits for the milestones the roadmap says. Nothing else about a milestone is
    touched here, so what the person edited stays. Safe to run after every approval."""
    if not roadmap or not roadmap.get("milestones"):
        return []
    approved = {str(e["name"]).strip().lower(): e["feature"] for e in epics if e.get("status") == "approved" and e.get("feature")}

    def apply(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        by_key = {m["roadmap_key"]: m for m in items if m.get("roadmap_key")}
        ids: dict[str, str] = {}
        for rm in roadmap["milestones"]:
            key = feature_store._slug(rm["name"]) or "milestone"
            if key not in by_key:
                taken, mid, n = {m["id"] for m in items}, key, 2
                while mid in taken:
                    mid, n = f"{key}-{n}", n + 1
                made = {"id": mid, "roadmap_key": key, "name": _text(rm["name"], 80), "outcome": _text(rm["outcome"], 400),
                        "acceptance_criteria": _criteria(rm["acceptance_criteria"]), "epics": [], "depends_on": [],
                        "created": time.time(), "demonstrated": None}
                items.append(made)
                by_key[key] = made
            ids[rm["name"]] = by_key[key]["id"]
        for rm in roadmap["milestones"]:
            m = by_key[feature_store._slug(rm["name"]) or "milestone"]
            epic_ids = [approved[e.lower()] for e in rm["epics"] if e.lower() in approved]
            if sorted(epic_ids) != sorted(m["epics"]) or sorted(rm["epics"]) != sorted(m.get("required_epics") or rm["epics"]):
                m["demonstrated"] = None       # what was agreed changed
            m["epics"] = epic_ids
            m["required_epics"] = list(rm["epics"])        # what the roadmap says it needs, approved or not yet
            m["depends_on"] = [ids[d] for d in rm.get("depends_on") or [] if d in ids and ids[d] != m["id"]]
        return [by_key[feature_store._slug(rm["name"]) or "milestone"] for rm in roadmap["milestones"]]

    return _change(runtime, apply)


def gates(milestones: list[dict[str, Any]], features: list[dict[str, Any]], jobs: list[dict[str, Any]] | None = None) -> dict[str, list[str]]:
    """Feature id -> names of the milestones that stop it from being started yet: those whose own milestone waits on an incomplete
    one. A feature in no milestone is never gated, and one in several is gated while any of them waits."""
    names = {m["id"]: m["name"] for m in milestones}
    blocked: dict[str, list[str]] = {}
    for m in rollup(milestones, features, jobs):
        if m["status"] != "waiting":
            continue
        for epic in m.get("epics") or []:
            blocked.setdefault(epic, [])
            blocked[epic] += [names[d] for d in m["waiting_on"] if names[d] not in blocked[epic]]
    return blocked
