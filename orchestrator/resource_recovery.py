"""What a reference added to a stopped job changes: which missing things it supplies, and the one way on from there.

Nothing here runs a job, drops finished work or approves a plan. `note` is called as references are added (references.add and settle)
and leaves a mark on what each one answers; `next_move` turns the marks into the job's button. Two kinds of thing can be answered:

- a review finding that something outside the job is missing (`external_prerequisite`): it gets `supplied_by`, the reference's id,
  and stops holding the job up while that reference is on it (blockers.unresolved_external_prerequisites). That allows it to be checked
  again; it proves nothing. Completion still needs the evidence (acceptance).
- a plan that was made on the understanding that something wasn't available (its assumptions): the reference gets `plan_lacked`, that
  assumption, and the way on is to update the plan. A plan made after that starts clean (`planned`).

A reference is matched by the distinctive words of its name and what the person said it's for. Words that several missing things share
decide nothing. When nothing matches, the person is still asked, as before. Added from what References says is missing, it carries that
entry's id in `supplies`, and nothing is guessed. What is missing is one list (required_resources); `standing` sums it up for the status
card."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable

from orchestrator import required_resources
from orchestrator.required_resources import CREDENTIALS, LACKS, findings, supplier, words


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
    given = {id(ref) for ref in added if any(_supply(job, str(rid), ref) for rid in ref.get("supplies") or [])}
    added = [ref for ref in added if id(ref) not in given]
    common = words(str(job.get("title") or ""))
    open_ids = {p["id"] for p in blockers.unresolved_external_prerequisites(job)}
    wanted = [f for f in findings(job) if (str(f.get("id") or "").strip() or str(f.get("summary") or "").strip()[:40]) in open_ids
              and not CREDENTIALS.search(str(f.get("summary") or "")) and not blockers.detect(str(f.get("summary") or ""))]
    for finding, own in zip(wanted, _distinct([str(f.get("summary") or "") for f in wanted], common)):
        if ref := next((r for r in added if own & _about(r)), None):
            finding["supplied_by"] = references.ref_id(ref)
            finding.pop("taken_up", None)
    live = required_resources.live_findings(job)
    listed = [n for n in required_resources.still_open(job) if n["kind"] in required_resources.ADDABLE and not live & set(n.get("findings") or [])]
    for entry, own in zip(listed, _distinct([f"{n['name']} {n.get('why') or ''}" for n in listed], common)):
        if ref := next((r for r in added if own & _about(r)), None):
            _supply(job, entry["id"], ref)
    plan = job.get("plan") if isinstance(job.get("plan"), dict) else {}
    lacked = [a for a in (str(x.get("text") if isinstance(x, dict) else x) for x in plan.get("assumptions") or [] if x) if LACKS.search(a)]
    for ref in added:
        if said := next((a for a in lacked if (words(a) - common) & _about(ref)), None):
            ref["plan_lacked"] = said


def _supply(job: dict[str, Any], rid: str, ref: dict[str, Any]) -> bool:
    """`ref` is the required resource `rid`. What a task of the plan waits for lets that task go on; what the plan did without makes the
    plan out of date."""
    from orchestrator import references
    found = required_resources.everything(job)
    entry = next((n for n in found if n["id"] == rid), None)
    if entry is None:
        return False
    entry["supplied_by"] = references.ref_id(ref)
    entry.pop("taken_up", None)
    entry.pop("settled", None)
    required_resources.record(job, found, entry)
    asked = [f for f in findings(job) if required_resources.finding_id(f) in (entry.get("findings") or [])]
    for finding in asked:
        finding["supplied_by"] = entry["supplied_by"]
        finding.pop("taken_up", None)
    if not asked and not required_resources.waited_for(job, rid):
        ref["plan_lacked"] = f"{entry['name']} isn't available"
    return True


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


def next_move(job: dict[str, Any], root: Path | None = None) -> dict[str, Any] | None:
    """The way on that something added since the job stopped opens: {label, reason, action, button, params?, remaining}, or None."""
    from orchestrator import blockers, task_states
    if new := [*(r for r in job.get("reference_artifacts") or [] if isinstance(r, dict) and r.get("plan_lacked")),
               *({**n, "plan_lacked": f"{n['name']} isn't available"} for n in required_resources.recorded(job) if n.get("plan_lacked"))]:
        names = _named([f"“{r.get('name')}”" for r in new])
        return {"label": "Plan can use what you added", "action": "revise", "button": "Update plan", "remaining": [],
                "reason": f"This plan was made without {names}. Update plan works out what can be done now. "
                          "Finished work and your requirements are kept, and nothing is built until the new plan is ready.",
                "params": {"corrective": True, "change": "These are available now, and this plan assumed they weren't: "
                           + " ".join(f"{r.get('name')} (the plan assumed: {r['plan_lacked']})" for r in new)
                           + " Plan the work they make possible. Keep the original requirements and the work that is finished. What is "
                             "still missing stays missing: don't claim it."}}
    missing = blockers.unresolved_external_prerequisites(job, root)
    live = required_resources.live_findings(job)
    listed = [n for n in required_resources.still_open(job, root) if not live & set(n.get("findings") or [])]
    remaining = [p["summary"] for p in missing] + [n["name"] for n in listed if n["kind"] != required_resources.EVIDENCE]
    supplied = [(str(f.get("summary") or ""), r) for f in findings(job) if not f.get("taken_up") and (r := supplier(job, f))]
    by_review = bool(supplied)
    if not supplied:
        supplied = [(n["name"], r) for n in required_resources.recorded(job)
                    if not n.get("taken_up") and required_resources.waited_for(job, n["id"]) and (r := supplier(job, n))]
    if not supplied:
        if job.get("stopped_for_reference") and not missing and root is not None and not elsewhere(job, root):
            return {"label": "Ready to continue", "action": "resume", "button": "Resume work", "remaining": [],
                    "reason": "What it needed can be used on this computer now. Resume work carries on from where it stopped."}
        return None
    names = _named(list(dict.fromkeys(f"“{r.get('name')}”" for _, r in supplied)))
    again = f"{names} was added, so " + ("this can be checked again: " if by_review else "this can go on: ") + f"{_named([what for what, _ in supplied])}."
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
                "reason": f"{again} Nothing is built again."}
    return {"label": "Prerequisite needed", "reason": again, "remaining": remaining, "button": "", "action": None}


def standing(job: dict[str, Any], root: Path | None = None) -> dict[str, Any] | None:
    """What the job still lacks, for its status card: {title, text, add (the first one a reference can supply), waits (only adding it
    lets anything go on), independent (something can be built without it)}. None when nothing is missing. Why the last run stopped is
    another matter, and is said apart from this."""
    from orchestrator import blockers, task_states
    missing = [n for n in required_resources.still_open(job, root) if n["kind"] != required_resources.EVIDENCE]
    if not missing:
        return None
    asked = blockers.unresolved_external_prerequisites(job, root)
    split = task_states.partition_ready_and_blocked(job, asked)
    held = [i + 1 for i in split["blocked"]]
    n = len(missing)
    names = ", ".join(m["name"].rstrip(". ") for m in missing[:3]) + (f" and {n - 3} more" if n > 3 else "")
    them = "it" if n == 1 else "them"
    effect = (f"Task {held[0]} can't be built without {them}." if len(held) == 1 else f"Tasks {', '.join(map(str, held[:-1]))} and {held[-1]} can't be built without {them}.") \
        if held else f"What you asked for can't be fully done or verified without {them}."
    tied = all(p.get("requirement_ids") for p in asked)  # one tied to no requirement may be in the way of anything
    return {"title": f"{n} resource{'' if n == 1 else 's'} needed", "text": f"{names}. {effect}",
            "add": next((m["id"] for m in missing if m["kind"] in required_resources.ADDABLE), ""),
            "waits": not split["ready"] and bool(held or asked), "independent": bool(split["ready"]) and tied}
