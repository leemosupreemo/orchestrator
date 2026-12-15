"""What a reference added to a stopped job changes: which missing things it supplies, and the one way on from there.

Nothing here runs a job, drops finished work or approves a plan. `note` is called as references are added (references.add and settle)
and leaves a mark on what each one answers; `next_move` turns the marks into the job's button. Two kinds of thing can be answered:

- a review finding that something outside the job is missing (`external_prerequisite`): it gets `supplied_by`, the reference's id,
  and stops holding the job up while that reference is on it (blockers.unresolved_external_prerequisites). That allows it to be checked
  again; it proves nothing. Completion still needs the evidence (acceptance).
- a plan that was made on the understanding that something wasn't available (its assumptions): the reference gets `plan_lacked`, that
  assumption, and the way on is to update the plan. A plan made after that starts clean (`planned`).

A reference is matched by the distinctive words of its name and what the person said it's for. Words that several missing things share
decide nothing. When nothing matches, the person is still asked, as before."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Iterable

_GENERIC = frozenset("""a an and any are asset assets authorized available be been before can cannot check computer could data device directory
document evidence exist exists file files folder for from had has have image images in input inputs into is it its job link local
missing must need needed needs no none not note notes of on only or original our pasted path private project proof proven provide
provided reference references require required requires resource run screenshot source sources supplied supply text that the their
them then there these they this to until upload use used user using verification verified verify was were what when where which
will with without work you your""".split())
_LACKS = re.compile(r"\b(?:missing|unavailable|absent|blocked|lacks?|lacking)\b|"
                    r"\b(?:no|not|isn't|aren't|wasn't|without)\b.*\b(?:available|provided|supplied|present|accessible|exist|exists)\b", re.I | re.S)
_CREDENTIALS = re.compile(r"\b(?:sign[- ]?in|credentials?|api keys?|license keys?|passwords?|tokens?|oauth|accounts?|certificates?)\b", re.I)


def _words(text: str) -> set[str]:
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", str(text or ""))
    found = {w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w for w in re.findall(r"[a-z0-9]{3,}", spaced.lower())}
    return found - _GENERIC


def _about(ref: dict[str, Any]) -> set[str]:
    return _words(f"{ref.get('name') or ''} {ref.get('description') or ref.get('note') or ''}")


def _distinct(texts: list[str], common: set[str]) -> list[set[str]]:
    """Each text's own words: those another of them also has, or the job's title, can't tell them apart."""
    each = [_words(t) - common for t in texts]
    return [words - set().union(*(o for j, o in enumerate(each) if j != i)) for i, words in enumerate(each)]


def note(job: dict[str, Any], added: Iterable[dict[str, Any]]) -> None:
    """Mark what the references just added answer. Call in the job's locked update, with the ones that are new."""
    from orchestrator import blockers, references
    added = list(added)
    if not added or not job.get("job_id"):
        return  # nothing new, or the project's own list
    common = _words(str(job.get("title") or ""))
    open_ids = {p["id"] for p in blockers.unresolved_external_prerequisites(job)}
    wanted = [f for f in _findings(job) if (str(f.get("id") or "").strip() or str(f.get("summary") or "").strip()[:40]) in open_ids
              and not _CREDENTIALS.search(str(f.get("summary") or "")) and not blockers.detect(str(f.get("summary") or ""))]
    for finding, words in zip(wanted, _distinct([str(f.get("summary") or "") for f in wanted], common)):
        if ref := next((r for r in added if words & _about(r)), None):
            finding["supplied_by"] = references.ref_id(ref)
            finding.pop("taken_up", None)
    plan = job.get("plan") if isinstance(job.get("plan"), dict) else {}
    lacked = [a for a in (str(x.get("text") if isinstance(x, dict) else x) for x in plan.get("assumptions") or [] if x) if _LACKS.search(a)]
    for ref in added:
        if said := next((a for a in lacked if (_words(a) - common) & _about(ref)), None):
            ref["plan_lacked"] = said


def _findings(job: dict[str, Any]) -> list[dict[str, Any]]:
    verification = job.get("verification") if isinstance(job.get("verification"), dict) else {}
    found = verification.get("findings") if isinstance(verification.get("findings"), list) else []
    return [f for f in found if isinstance(f, dict) and str(f.get("kind") or "").lower() == "external_prerequisite"]


def supplier(job: dict[str, Any], finding: dict[str, Any]) -> dict[str, Any] | None:
    """The reference that supplies what a finding says is missing, while it's still on the job."""
    from orchestrator import references
    rid = finding.get("supplied_by")
    return next((r for r in job.get("reference_artifacts") or [] if isinstance(r, dict) and references.ref_id(r) == rid), None) if rid else None


def planned(job: dict[str, Any]) -> None:
    """The plan was just made with the job's references: nothing on them is news to it."""
    for ref in job.get("reference_artifacts") or []:
        if isinstance(ref, dict):
            ref.pop("plan_lacked", None)


def taken_up(job: dict[str, Any]) -> None:
    """Work carries on with what was added, so what stops it next is said, not that it can carry on."""
    job.pop("stopped_for_reference", None)
    planned(job)
    for finding in _findings(job):
        if finding.get("supplied_by"):
            finding["taken_up"] = True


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
    if new := [r for r in job.get("reference_artifacts") or [] if isinstance(r, dict) and r.get("plan_lacked")]:
        names = _named([f"“{r.get('name')}”" for r in new])
        return {"label": "Plan can use what you added", "action": "revise", "button": "Update plan", "remaining": [],
                "reason": f"This plan was made without {names}. Update plan works out what can be done now. "
                          "Finished work and your requirements are kept, and nothing is built until the new plan is ready.",
                "params": {"corrective": True, "change": "These are available now, and this plan assumed they weren't: "
                           + " ".join(f"{r.get('name')} (the plan assumed: {r['plan_lacked']})" for r in new)
                           + " Plan the work they make possible. Keep the original requirements and the work that is finished. What is "
                             "still missing stays missing: don't claim it."}}
    missing = blockers.unresolved_external_prerequisites(job, root)
    remaining = [p["summary"] for p in missing]
    supplied = [(f, r) for f in _findings(job) if not f.get("taken_up") and (r := supplier(job, f))]
    if not supplied:
        if job.get("stopped_for_reference") and not missing and root is not None and not elsewhere(job, root):
            return {"label": "Ready to continue", "action": "resume", "button": "Resume work", "remaining": [],
                    "reason": "What it needed can be used on this computer now. Resume work carries on from where it stopped."}
        return None
    names = _named(list(dict.fromkeys(f"“{r.get('name')}”" for _, r in supplied)))
    again = f"{names} was added, so this can be checked again: {_named([str(f.get('summary') or '') for f, _ in supplied])}."
    if not missing:
        return {"label": "Ready to continue", "action": "confirm_prerequisite", "button": "Resume work", "remaining": [],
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
