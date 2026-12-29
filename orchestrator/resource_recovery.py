"""What a reference added to a stopped job changes: which missing things it supplies, and the one way on from there.

Nothing here runs a job, drops finished work or approves a plan. `note` is called as references are added (references.add and settle)
and leaves a mark on what each one answers; `next_move` turns the marks into the job's button. Two kinds of thing can be answered:

- a review finding that something outside the job is missing (`external_prerequisite`): it gets `supplied_by`, the reference's id,
  and stops holding the job up while that reference is on it (blockers.unresolved_external_prerequisites). That allows it to be checked
  again; it proves nothing. Completion still needs the evidence (acceptance).
- a plan that was made on the understanding that something wasn't available (its assumptions): the reference gets `plan_lacked`, that
  assumption, and the way on is to update the plan. A plan made after that starts clean (`planned`).

A reference is matched by the distinctive words of its name and what the person said it's for. Words that several missing things share
decide nothing. When nothing matches, the person is still asked, as before. When the person says what it contains, it carries those
entries' ids in `supplies`, every one of them counts, and nothing is guessed. Whether it really has them is found out one by one
(required_resources.conclude). What is missing is one list (required_resources); `standing` sums it up for the status
card."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable

from orchestrator import required_resources
from orchestrator.required_resources import CREDENTIALS, LACKS, findings, supplied, suppliers, words


def _about(ref: dict[str, Any]) -> set[str]:
    return words(f"{ref.get('name') or ''} {ref.get('description') or ref.get('note') or ''}")


def _distinct(texts: list[str], common: set[str]) -> list[set[str]]:
    """Each text's own words: those another of them also has, or the job's title, can't tell them apart."""
    each = [words(t) - common for t in texts]
    return [words - set().union(*(o for j, o in enumerate(each) if j != i)) for i, words in enumerate(each)]


def note(job: dict[str, Any], added: Iterable[dict[str, Any]]) -> None:
    """Mark what the references just added answer. Call in the job's locked update, with the ones that are new."""
    from orchestrator import blockers, references
    added = list(added)
    if not added or not job.get("job_id"):
        return  # nothing new, or the project's own list
    said = [ref for ref in added if [rid for rid in ref.get("supplies") or [] if _supply(job, str(rid), ref)]]  # every one it was said to have
    added = [ref for ref in added if not any(ref is r for r in said)]
    common = words(str(job.get("title") or ""))
    open_ids = {p["id"] for p in blockers.unresolved_external_prerequisites(job)}
    wanted = [f for f in findings(job) if (str(f.get("id") or "").strip() or str(f.get("summary") or "").strip()[:40]) in open_ids
              and not CREDENTIALS.search(str(f.get("summary") or "")) and not blockers.detect(str(f.get("summary") or ""))]
    for finding, own in zip(wanted, _distinct([str(f.get("summary") or "") for f in wanted], common)):
        for ref in (r for r in added if own & _about(r)):
            supplied(finding, references.ref_id(ref))
            finding.pop("taken_up", None)
    live = required_resources.live_findings(job)
    listed = [n for n in required_resources.still_open(job) if n["kind"] in required_resources.ADDABLE and not live & set(n.get("findings") or [])]
    for entry, own in zip(listed, _distinct([f"{n['name']} {n.get('why') or ''}" for n in listed], common)):
        for ref in (r for r in added if own & _about(r)):
            _supply(job, entry["id"], ref)
    plan = job.get("plan") if isinstance(job.get("plan"), dict) else {}
    lacked = [a for a in (str(x.get("text") if isinstance(x, dict) else x) for x in plan.get("assumptions") or [] if x) if LACKS.search(a)]
    for ref in added:
        if said := next((a for a in lacked if (words(a) - common) & _about(ref)), None):
            ref["plan_lacked"] = said


def _supply(job: dict[str, Any], rid: str, ref: dict[str, Any]) -> bool:
    """`ref` is said to have the required resource `rid`, beside any others that do. What a task of the plan waits for lets that task go
    on; what the plan did without makes the plan out of date."""
    from orchestrator import references
    found = required_resources.everything(job)
    entry = next((n for n in found if n["id"] == rid), None)
    if entry is None:
        return False
    asked = [f for f in findings(job) if required_resources.finding_id(f) in (entry.get("findings") or [])]
    for holder in (entry, *asked):
        supplied(holder, references.ref_id(ref))
        holder.pop("taken_up", None)
    for old in ("settled", "reassessed"):
        entry.pop(old, None)
    required_resources.look_again(entry, ref)
    if not asked and not required_resources.waited_for(job, rid):
        entry["plan_lacked"] = True
    required_resources.record(job, found, entry)
    return True


def contains(job: dict[str, Any], ref: dict[str, Any], ids: list[str]) -> None:
    """The person says exactly what `ref` has: the ones it isn't said to have any more lose it, the rest gain it."""
    from orchestrator import references
    rid = references.ref_id(ref)
    found = required_resources.everything(job)
    for entry in found:
        if entry["id"] in ids or rid not in required_resources.supplier_ids(entry):
            continue
        asked = [f for f in findings(job) if required_resources.finding_id(f) in (entry.get("findings") or [])]
        for holder in (entry, *asked):
            holder["supplied_by"] = [x for x in required_resources.supplier_ids(holder) if x != rid]
        entry.pop("checked", None)
        required_resources.record(job, found, entry)
    now = {n["id"] for n in required_resources.everything(job) if rid in required_resources.supplier_ids(n)}
    ref["supplies"] = list(ids)
    for new in ids:
        if new not in now:
            _supply(job, new, ref)


def planned(job: dict[str, Any]) -> None:
    """The plan was just made with the job's references: nothing on them is news to it."""
    for known in [*(job.get("reference_artifacts") or []), *required_resources.recorded(job)]:
        if isinstance(known, dict):
            known.pop("plan_lacked", None)


def taken_up(job: dict[str, Any]) -> None:
    """Work carries on with what was added, so what stops it next is said, not that it can carry on."""
    job.pop("stopped_for_reference", None)
    job.pop("stopped_for_resource", None)
    planned(job)
    for entry in [*findings(job), *required_resources.recorded(job)]:
        if entry.get("supplied_by"):
            entry["taken_up"] = True


def helpers(root: Path) -> list[str]:
    from orchestrator import local_references
    try:
        machines = json.loads((root / ".orchestrator" / "config" / "machines.json").read_text(encoding="utf-8")).get("machines")
    except (OSError, ValueError, AttributeError):
        return []
    return local_references.helper_names(machines if isinstance(machines, list) else [])


def elsewhere(job: dict[str, Any], root: Path) -> dict[str, Any] | None:
    """When the job's next work needs a file or folder this computer doesn't have: why, and the computer to continue on ("" when it
    should be here but can't be read)."""
    from orchestrator import local_references
    if not any(isinstance(r, dict) and local_references.is_local(r) for r in job.get("reference_artifacts") or []):
        return None
    near = helpers(root)
    why = local_references.start_block(job, helpers=near)
    if not why:
        return None
    mine = local_references.this_computer()
    left = [r for r in local_references.needed(job) if not local_references.here(r)]
    places = [c for r in left for c in local_references.computers(r) if c and c != mine]
    able = [c for c in dict.fromkeys(places) if not local_references.start_block(job, c)]
    return {"why": why, "computer": (able or [""])[0]}


def _named(items: list[str]) -> str:
    return "; ".join(i.rstrip(". ") for i in items)


def holding(job: dict[str, Any], root: Path | None = None) -> list[dict[str, Any]]:
    """What the job lacks that everything left to do waits for. One that a task, or a requirement a task is for, names holds only those
    tasks while others are ready; one nothing names is needed by the job as a whole. What stopped the job may be another of its
    requirements (its blocker): that one is left out here."""
    from orchestrator import blockers, living_spec, task_states
    missing = [n for n in required_resources.still_open(job, root) if n["kind"] != required_resources.EVIDENCE and not blockers.is_same(job.get("blocker"), n)]
    if not missing:
        return []
    asked = blockers.unresolved_external_prerequisites(job, root)
    if not task_states.partition_ready_and_blocked(job, asked)["ready"]:
        return missing
    plan = job.get("plan") if isinstance(job.get("plan"), dict) else {}
    done = {int(i) for i in job.get("completed_task_indices") or [] if str(i).isdigit()}
    left = [t for i, t in enumerate([t for t in plan.get("tasks") or [] if t]) if i not in done]
    named = {str(r) for t in left if isinstance(t, dict) for r in t.get("resources") or []}
    wanted = {r for t in left for r in living_spec.task_requirement_ids(t)}
    by_finding = {p["id"]: set(p.get("requirement_ids") or []) for p in asked}

    def some_tasks_only(n: dict[str, Any]) -> bool:
        ids = set(n.get("requirement_ids") or []).union(*(by_finding.get(f, set()) for f in n.get("findings") or []))
        return n["id"] in named or bool(ids & wanted)

    return [n for n in missing if not some_tasks_only(n)]


def _can_go_on(job: dict[str, Any], root: Path | None, missing: list[dict[str, Any]]) -> bool:
    """Whether a job that stopped for something has work it can do now. It stopped with none left that it could."""
    from orchestrator import dependencies, task_states
    if holding(job, root):
        return False
    split = task_states.partition_ready_and_blocked(job, missing)
    if split["ready"] or split["blocked"]:
        return bool(split["ready"])
    return not missing and not dependencies.stopped(job, root)


def _at(known: dict[str, Any]) -> str:
    """Where in the project it was found, for the planner."""
    said = known.get("checked") if isinstance(known.get("checked"), dict) else {}
    return f" at `{said['path']}`" if said.get("path") and not said.get("references") else ""


def other_way(opened: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Update the plan to do without what is missing (`opened`), where the AI saw how. Nothing the job has to meet goes with it."""
    other = [n for n in opened if (n.get("reassessed") or {}).get("possible")]
    if not other:
        return None
    return {"label": "There may be another way", "action": "revise", "button": "Update plan", "remaining": [],
            "reason": f"The AI sees a way to do this without {_named([n['name'] for n in other])}: {_named([n['reassessed']['how'] for n in other])}. "
                      "Update plan works it out. Every requirement stays, and still has to be proven.",
            "params": {"corrective": True, "change": "There may be another way to do without these: "
                       + " ".join(f"{n['name']}: {n['reassessed']['how'].rstrip('. ')}." for n in other)
                       + " Plan it that way if it holds up. Keep every requirement and acceptance criterion as it is, and the work that is "
                         "finished. If a requirement can't be fully met that way, say what is still missing instead."}}


def next_move(job: dict[str, Any], root: Path | None = None) -> dict[str, Any] | None:
    """The way on that something added since the job stopped opens: {label, reason, action, button, params?, remaining}, or None."""
    from orchestrator import blockers, task_states
    opened = required_resources.still_open(job, root)
    still = {n["id"] for n in opened}
    if new := [*(r for r in job.get("reference_artifacts") or [] if isinstance(r, dict) and r.get("plan_lacked")),
               *({**n, "plan_lacked": f"{n['name']} isn't available"} for n in required_resources.recorded(job)
                 if n.get("plan_lacked") and n["id"] not in still and (suppliers(job, n) or (required_resources.verdict(job, n) or {}).get("state") == required_resources.FOUND))]:
        names = _named([f"“{r.get('name')}”" for r in new])
        return {"label": "Plan can use what you added" if any(suppliers(job, n) or "url" in n or "path" in n or "locations" in n for n in new) else "Plan can use what was found", "action": "revise", "button": "Update plan", "remaining": [],
                "reason": f"This plan was made without {names}. Update plan works out what can be done now. "
                          "Finished work and your requirements are kept, and nothing is built until the new plan is ready.",
                "params": {"corrective": True, "change": "These are available now, and this plan assumed they weren't: "
                           + " ".join(f"{r.get('name')}{_at(r)} (the plan assumed: {r['plan_lacked']})" for r in new)
                           + " Plan the work they make possible. Keep the original requirements and the work that is finished. What is "
                             "still missing stays missing: don't claim it."}}
    if move := other_way(opened):
        return move
    missing = blockers.unresolved_external_prerequisites(job, root)
    live = required_resources.live_findings(job)
    listed = [n for n in opened if not live & set(n.get("findings") or [])]
    remaining = [p["summary"] for p in missing] + [n["name"] for n in listed if n["kind"] != required_resources.EVIDENCE]
    added = [(str(f.get("summary") or ""), has) for f in findings(job) if not f.get("taken_up") and (has := suppliers(job, f))]
    by_review = bool(added)
    if not added:
        added = [(n["name"], has) for n in required_resources.recorded(job) if not n.get("taken_up") and n["id"] not in still
                 and required_resources.waited_for(job, n["id"]) and (has := suppliers(job, n))]
    if not added:
        if job.get("stopped_for_reference") and not missing and root is not None and not elsewhere(job, root):
            return {"label": "Ready to continue", "action": "resume", "button": "Resume work", "remaining": [],
                    "reason": "What it needed can be used on this computer now. Resume work carries on from where it stopped."}
        if job.get("stopped_for_resource") and _can_go_on(job, root, missing):  # nothing was attached: it's on this computer now
            return {"label": "Ready to continue", "action": "resume", "button": "Resume work", "remaining": remaining,
                    "reason": "What it stopped for is here now. Resume work carries on from where it stopped."}
        return None
    names = ", ".join(dict.fromkeys(f"“{r.get('name')}”" for _, has in added for r in has))
    count = len({id(r) for _, has in added for r in has})
    again = f"{names} {'was' if count == 1 else 'were'} added, so " + ("this can be checked again: " if by_review else "this can go on: ") + f"{_named([what for what, _ in added])}."
    if not remaining:
        return {"label": "Ready to continue", "action": "confirm_prerequisite" if by_review else "resume", "button": "Resume work", "remaining": [],
                "reason": f"{again} Finished work is kept."}
    again += f" Still missing: {_named(remaining)}."
    split = task_states.partition_ready_and_blocked(job, missing)
    if split["ready"]:
        return {"label": "Can continue in part", "action": "resume", "button": "Resume work", "remaining": remaining,
                "reason": f"{again} Resume work does what doesn't need it."}
    if split["done"] and not split["blocked"]:  # everything is built: only the checks are left
        return {"label": "Can continue in part", "action": "retry_verification", "button": "Check again", "remaining": remaining,
                "reason": f"{again} Retrying won't rebuild it."}
    return {"label": "Prerequisite needed", "reason": again, "remaining": remaining, "button": "", "action": None}


def standing(job: dict[str, Any], root: Path | None = None) -> dict[str, Any] | None:
    """What the job still lacks, for its status card: {title, text, add (the first one a reference can supply), waits (only adding it
    lets anything go on), independent (something can be built without it)}. None when nothing is missing. Why the last run stopped is
    another matter, and is said apart from this."""
    from orchestrator import blockers, dependencies, task_states
    missing = [n for n in required_resources.still_open(job, root) if n["kind"] != required_resources.EVIDENCE]
    if not missing:
        return None
    asked = blockers.unresolved_external_prerequisites(job, root)
    split = task_states.partition_ready_and_blocked(job, asked)
    held = [i + 1 for i in split["blocked"]]
    n = len(missing)
    looked = lambda m: " (not found in what was added)" if suppliers(job, m) and (required_resources.verdict(job, m) or {}).get("state") == required_resources.ABSENT else ""
    names = ", ".join(m["name"].rstrip(". ") + looked(m) for m in missing[:3]) + (f" and {n - 3} more" if n > 3 else "")
    them = "it" if n == 1 else "them"
    effect = (f"Task {held[0]} can't be built without {them}." if len(held) == 1 else f"Tasks {', '.join(map(str, held[:-1]))} and {held[-1]} can't be built without {them}.") \
        if held else f"What you asked for can't be fully done or verified without {them}."
    tied = all(p.get("requirement_ids") for p in asked)  # one tied to no requirement may be in the way of anything
    return {"title": f"{n} resource{'' if n == 1 else 's'} needed", "text": f"{names}. {effect}",
            "add": next((m["id"] for m in missing if m["kind"] in required_resources.ADDABLE), ""),
            "here": all(required_resources.here_now(m) == required_resources.ABSENT for m in missing),  # this computer says when it's there
            "waits": not split["ready"] and bool(held or asked or dependencies.stopped(job, root)) or bool(job.get("stopped_for_resource") and holding(job, root)), "independent": bool(split["ready"]) and tied}
