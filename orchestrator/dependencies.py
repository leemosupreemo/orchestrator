"""Getting what a job needs before its work is tried, and keeping it for the project's next jobs.

required_resources is the one list of what a job needs. This decides what Orchestrator does about it by itself:

- `supply`: look on this computer (missing_files) and in what the project's earlier jobs already found before asking the person. It
  adds that reference to the job.
- `remember`: once something is found to be there, keep the reference for the whole project, with what it has, where in it, and on which
  computer (`has`, on the project's reference).
- `stopped`: what the last attempt stopped on, while it is still missing. Trying again would only find the same thing out again.
- `waiting`: what to do now for a job that stopped for something: look whether what was added really has it, or carry on.

Nothing here installs, downloads or signs in to anything, or changes a requirement. Those take the person."""
from __future__ import annotations

import copy
import time
from pathlib import Path
from typing import Any

from orchestrator import local_references, references, required_resources
from orchestrator.required_resources import ADDABLE, FOUND, words

_SOURCE = ("path", "url", "locations", "type", "name", "description", "note")  # what makes a reference; the rest is one job's own
CONTINUE_EVERY = 3600  # seconds: a job is carried on by itself at most once an hour


def _same_thing(a: str, b: str) -> bool:
    """Whether two names, from different jobs, mean one thing. Stricter than within a job: one shared word isn't enough."""
    mine, theirs = words(a), words(b)
    if not mine or not theirs:
        return a.casefold() == b.casefold()
    return mine == theirs or (min(len(mine), len(theirs)) > 1 and (mine <= theirs or theirs <= mine))


def _has(ref: dict[str, Any]) -> list[dict[str, Any]]:
    return [h for h in ref.get("has") or [] if isinstance(h, dict) and h.get("name")]


def _file(ref: dict[str, Any], root: Path, runtime: Path) -> Path | None:
    from orchestrator import job_files
    return job_files.place(runtime, str(ref["path"]), root) if ref.get("path") else None


def supply(job: dict[str, Any], root: Path, runtime: Path) -> list[str]:
    """Add the project's references that were found to have what this job still lacks. Returns the names of what they have. One whose
    file is gone isn't added. Where it can be seen here it is looked for again, not taken on trust."""
    from orchestrator import missing_files
    here = missing_files.look(job, root)
    lacking = [n for n in required_resources.still_open(job, root) if n["kind"] in ADDABLE and not required_resources.suppliers(job, n)]
    known = references.of_project(runtime) if lacking else []
    got = [*here]
    for entry in lacking:
        for saved in known:
            held = next((h for h in _has(saved) if _same_thing(h["name"], entry["name"])), None)
            file = _file(saved, root, runtime)
            if held is None or (file is not None and not file.is_file()):
                continue
            if local_references.is_local(saved) and not local_references.here(saved) and local_references.this_computer() in local_references.computers(saved):
                continue  # it was here and isn't any more
            references.add(job, [{**copy.deepcopy({k: saved[k] for k in _SOURCE if saved.get(k)}), "supplies": [entry["id"]]}])
            ref = next((r for r in job["reference_artifacts"] if references._same_source(r, saved)), None)
            if ref is not None and (file is not None or local_references.here(ref)):
                state = required_resources.conclude(job, entry["id"], {"found": True, "reference": references.ref_id(ref), "path": held.get("path") or "",
                                                                       "note": held.get("note") or "Found for an earlier job, and still there."}, root)
                if state != FOUND:  # it has moved inside the reference: not looked at yet, rather than looked at and unclear
                    next(n for n in required_resources.recorded(job) if n["id"] == entry["id"]).pop("checked", None)
            got.append(entry["name"])
            break
    return got


def remember(job: dict[str, Any], runtime: Path) -> list[str]:
    """Keep what was found for this job with the project. An app's item stays with its job. Returns what is newly known."""
    found: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for entry in required_resources.recorded(job):
        said = required_resources.verdict(job, entry) or {}
        if entry["kind"] not in ADDABLE or said.get("state") != FOUND:
            continue
        seen = {str(v).split("@", 1)[0] for v in said.get("references") or []}
        for ref in job.get("reference_artifacts") or []:
            if isinstance(ref, dict) and references.ref_id(ref) in seen and not ref.get("provider"):
                found.append((ref, {"name": entry["name"], "kind": entry["kind"], "path": str(said.get("path") or ""), "note": str(said.get("note") or ""),
                                    "computer": local_references.this_computer()}))
    current = lambda h: {k: h.get(k) for k in ("name", "kind", "path", "note", "computer")}
    known = references.of_project(runtime) if found else []
    news = [(ref, has) for ref, has in found
            if not any(current(h) == has for k in known if references._same_source(k, ref) for h in _has(k))]
    if not news:
        return []

    def change(saved: dict[str, Any]) -> None:
        for ref, has in news:
            references.add(saved, [copy.deepcopy({k: ref[k] for k in _SOURCE if ref.get(k)})])
            kept = next(r for r in saved["reference_artifacts"] if references._same_source(r, ref))
            kept["has"] = [h for h in _has(kept) if not (_same_thing(h["name"], has["name"]) and h.get("computer") == has["computer"])] + [{**has, "at": time.time()}]

    references.update_project(runtime, change)
    return list(dict.fromkeys(has["name"] for _, has in news))


def stopped(job: dict[str, Any], root: Path | None = None) -> str:
    """Why trying this job again can't help: the last attempt stopped for something that is still missing. "" when it can be tried. A plan
    with tasks isn't held as a whole: each task waits for what it names (task_states)."""
    plan = job.get("plan") if isinstance(job.get("plan"), dict) else {}
    if set(range(len([t for t in plan.get("tasks") or [] if t]))) - set(job.get("completed_task_indices") or []):
        return ""
    held = [n for n in required_resources.still_open(job, root) if n.get("stopped_work")]
    if not held:
        return ""
    names = "; ".join(n["name"].rstrip(". ") for n in held)
    return f"Still missing: {names}. The last attempt stopped for it, so it isn't tried again until it's there. What's finished is kept."


def held(job: dict[str, Any], root: Path | None = None, *, by_person: bool = False) -> str:
    """Why a job stopped by a blocker doesn't carry on once that is cleared: something else the whole job needs is missing, or was added
    and nobody could say it is right. "" when it can. `by_person`: they chose to go on, so what they added is taken at their word."""
    from orchestrator import resource_recovery
    missing = resource_recovery.holding(job, root)
    if missing:
        return f"Still missing: {'; '.join(n['name'].rstrip('. ') for n in missing)}. The job carries on once it's there. What's finished is kept."
    if by_person:
        return ""
    unsure = unlooked(job) or next((n for n in required_resources.recorded(job) if _unclear(job, n)), None)
    return f"{unsure['name']} was added, and nobody has confirmed it's the right thing." if unsure else ""


def _unclear(job: dict[str, Any], entry: dict[str, Any]) -> bool:
    return entry["kind"] in ADDABLE and (required_resources.verdict(job, entry) or {}).get("state") == required_resources.UNCLEAR


def unlooked(job: dict[str, Any]) -> dict[str, Any] | None:
    """The first required thing that was supplied and that nobody has looked for in it."""
    return next((n for n in required_resources.everything(job) if n.get("required", True) and not n.get("settled")
                 and required_resources.suppliers(job, n) and not required_resources.verdict(job, n)), None)


def waiting(job: dict[str, Any], root: Path, now: float | None = None) -> dict[str, Any] | None:
    """What to do by itself for a job that stopped for something missing: `{"action": "check_resource", "id", "seen"}` when what was added
    hasn't been looked at or nobody has searched here for what is missing (`"ask": "need"`: also for a way to do without it), `{"action": "resume"}` when what it waited for is there and work can go on, else None. Only what was found
    carries a job on; where nobody could tell, the person decides."""
    from orchestrator import resource_recovery
    blocked = isinstance(job.get("blocker"), dict)
    if job.get("status") != "human-needed" or not (blocked or job.get("stopped_for_resource") or job.get("stopped_for_reference")):
        return None
    if resource_recovery.elsewhere(job, root):
        return None  # only there can it be looked at or used
    if entry := unlooked(job):
        seen = sorted(required_resources._version(r) for r in required_resources.suppliers(job, entry))
        return {"action": "check_resource", "id": entry["id"], "ask": "availability", "seen": seen} if entry.get("looked_by_itself") != seen else None  # once for each thing added
    if entry := required_resources.unsearched(job, root):
        seen = required_resources._where(job)
        if entry.get("looked_by_itself") != seen:  # once here, also when no AI could answer
            return {"action": "check_resource", "id": entry["id"], "ask": "need", "seen": seen}
    if blocked:
        return None  # what was added is looked at meanwhile; the job resumes once its blocker is cleared (UIServer.resume_cleared_jobs)
    if any(_unclear(job, n) for n in required_resources.recorded(job)):
        return None
    move = resource_recovery.next_move(job, root)
    if not move or move["action"] != "resume" or (time.time() if now is None else now) - float(job.get("carried_on_at") or 0) < CONTINUE_EVERY:
        return None
    return {"action": "resume"}
