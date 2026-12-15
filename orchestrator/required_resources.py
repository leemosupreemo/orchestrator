"""What a job needs that only the person can provide: one record per thing, wherever it was noticed.

Planning names them (`plan["required_resources"]`), a builder that stopped says what it lacked (`missing_resources`), and a review
finds them (`external_prerequisite` findings). `job["required_resources"]` keeps one entry for each, and it stays through new plans,
failed runs, other models and later rounds until the thing is supplied, settled by the person, or no longer stands between the job and
its proof. The status card, References, the task list and Verification all read it from here.

An entry: `id`, `name`, `why`, `kind` (file, folder, access, evidence), `required`, `requirement_ids` (what can't be proven without it),
`found_by` (plan, build, review), `findings` (the review findings that are about it), `supplied_by` (a reference's id) and `settled`
(the person said it's done, or not needed). `plan_lacked` says the plan in use was made around its absence. A task that can't be done without one names it in its own `resources`.

Supplying one lets the work carry on and be checked. It never proves a requirement: completion still needs the evidence (acceptance),
and a review finding still holds completion up by itself (blockers.unresolved_external_prerequisites)."""
from __future__ import annotations

import hashlib
import re
from typing import Any

FILE, FOLDER, ACCESS, EVIDENCE = KINDS = ("file", "folder", "access", "evidence")
ADDABLE = (FILE, FOLDER)  # what adding a reference can supply
_GENERIC = frozenset("""a an and any are asset assets authorized available be been before can cannot check computer could data device directory
document evidence exist exists file files folder for from had has have image images in input inputs into is it its job link local
missing must need needed needs no none not note notes of on only or original our pasted path private project proof proven provide
provided reference references require required requires resource run screenshot source sources supplied supply text that the their
them then there these they this to until upload use used user using verification verified verify was were what when where which
will with without work you your""".split())
LACKS = re.compile(r"\b(?:missing|unavailable|absent|blocked|lacks?|lacking)\b|"
                    r"\b(?:no|not|isn't|aren't|wasn't|without)\b.*\b(?:available|provided|supplied|present|accessible|exist|exists)\b", re.I | re.S)
CREDENTIALS = re.compile(r"\b(?:sign[- ]?in|credentials?|api keys?|license keys?|passwords?|tokens?|oauth|accounts?|certificates?)\b", re.I)
_FOLDER = re.compile(r"\b(?:folders?|director(?:y|ies)|sources?|assets?|client (?:files|install\w*))\b", re.I)
_FILE = re.compile(r"\b(?:files?|dumps?|textures?|sounds?|images?|data(?:base|set)?|documents?|exports?|archives?|spreadsheets?|csv|pdf|json)\b", re.I)
_EVIDENCE = re.compile(r"\b(?:evidence|screenshots?|recordings?|captures?)\b", re.I)
# "No authorized client source is available to regenerate the textures": what an older plan says it did without
_WITHOUT = re.compile(r"^(no\b.+?)\s+(?:is|are|was|were)\s+(?:currently\s+)?(?:available|provided|supplied|present)\b(?:\s+(to|for)\s+(.+))?", re.I | re.S)


def words(text: str) -> set[str]:
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", str(text or ""))
    found = {w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w for w in re.findall(r"[a-z0-9]{3,}", spaced.lower())}
    return found - _GENERIC


def findings(job: dict[str, Any]) -> list[dict[str, Any]]:
    verification = job.get("verification") if isinstance(job.get("verification"), dict) else {}
    found = verification.get("findings") if isinstance(verification.get("findings"), list) else []
    return [f for f in found if isinstance(f, dict) and str(f.get("kind") or "").lower() == "external_prerequisite"]


def supplier(job: dict[str, Any], finding: dict[str, Any]) -> dict[str, Any] | None:
    """The reference that supplies what a finding says is missing, while it's still on the job."""
    from orchestrator import references
    rid = finding.get("supplied_by")
    return next((r for r in job.get("reference_artifacts") or [] if isinstance(r, dict) and references.ref_id(r) == rid), None) if rid else None


def kind_of(text: str) -> str:
    """What sort of thing `text` says is missing. Anything that isn't plainly a file or folder is something to do, not to attach."""
    from orchestrator import blockers
    if CREDENTIALS.search(text) or blockers.detect(text):
        return ACCESS
    return next((kind for kind, said in ((FOLDER, _FOLDER), (FILE, _FILE), (EVIDENCE, _EVIDENCE)) if said.search(text)), ACCESS)


def _new_id(name: str) -> str:
    return "N-" + hashlib.sha256(" ".join(sorted(words(name) or name.casefold().split())).encode()).hexdigest()[:8]


def read(raw: Any) -> list[dict[str, Any]]:
    """The entries an AI's answer gives, checked: one without a name is dropped, and an unknown kind is worked out from its words."""
    found = []
    for item in raw if isinstance(raw, list) else []:
        item = {"name": item} if isinstance(item, str) else item
        if not isinstance(item, dict) or not isinstance(item.get("name"), str) or not item["name"].strip():
            continue
        name, why = " ".join(item["name"].split()), " ".join(str(item.get("why") or "").split())
        ids = item.get("requirement_ids") if isinstance(item.get("requirement_ids"), list) else []
        found.append({"id": str(item.get("id") or "").strip(), "name": name, "why": why,
                      "kind": item["kind"] if item.get("kind") in KINDS else kind_of(name), "required": item.get("required") is not False,
                      "requirement_ids": [str(x).strip() for x in ids if re.fullmatch(r"[A-Z]{1,4}-\d+", str(x).strip())]})
    return found


def _same(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """Whether two entries are about the same thing: all of one's own words are in the other, or they share one and hold up the same
    requirement."""
    mine, theirs = words(a["name"]), words(b["name"])
    if not mine or not theirs:
        return a["name"].casefold() == b["name"].casefold()
    return mine <= theirs or theirs <= mine or bool(mine & theirs and set(a.get("requirement_ids") or []) & set(b.get("requirement_ids") or []))


def _merge(into: list[dict[str, Any]], entry: dict[str, Any], found_by: str) -> dict[str, Any]:
    """`entry` as part of the list: the one it restates, brought up to date, or a new one."""
    known = next((n for n in into if entry["id"] and n["id"] == entry["id"]), None) or next((n for n in into if _same(n, entry)), None)
    if known is None:
        known = {**entry, "id": _new_id(entry["name"]), "found_by": found_by}
        into.append(known)
    elif found_by == "plan":  # the plan in use says what it is for now
        known.update({k: entry[k] for k in ("name", "kind", "required", "requirement_ids")}, why=entry["why"] or known.get("why") or "")
    return known


def recorded(job: dict[str, Any]) -> list[dict[str, Any]]:
    found = job.get("required_resources")
    return [n for n in found if isinstance(n, dict) and n.get("id") and n.get("name")] if isinstance(found, list) else []


def finding_id(finding: dict[str, Any]) -> str:
    return str(finding.get("id") or "").strip() or str(finding.get("summary") or "").strip()[:40]


def _with_findings(job: dict[str, Any], into: list[dict[str, Any]]) -> None:
    for finding in findings(job):
        summary, fid = " ".join(str(finding.get("summary") or "").split()), finding_id(finding)
        if not summary:
            continue
        known = next((n for n in into if fid in (n.get("findings") or [])), None)
        if known is None:
            entry = {"id": str(finding.get("resource") or ""), "name": summary, "why": "", "kind": kind_of(summary), "required": True,
                     "requirement_ids": list(finding.get("requirement_ids") or [])}
            known = _merge(into, entry, "review")
            known["findings"] = [*(known.get("findings") or []), fid]
        if finding.get("supplied_by"):
            known["supplied_by"] = finding["supplied_by"]


def _assumed(plan: dict[str, Any]) -> list[dict[str, Any]]:
    """What a plan made before plans listed this says it did without. Only a plain "No … is available" naming a file, a folder or
    evidence counts; anything else stays a plan note. It is read each time and only recorded once the person acts on it, so a plan that
    does list what it needs replaces these."""
    from orchestrator import plan_notes
    found: list[dict[str, Any]] = []
    for note in plan_notes.read(plan.get("assumptions"), plan.get("limitations"), labels=plan.get("note_labels")):
        said = _WITHOUT.match(re.split(r"[;(]|\.\s|, (?:and|so|but) ", note["text"], maxsplit=1)[0])
        if not said:
            continue
        purpose = re.sub(r"\s+in this \S+\.?$", "", said.group(3) or "").rstrip(". ")
        for part in re.split(r"\s+and\s+no\s+|,\s+no\s+", re.sub(r"^no\s+", "", said.group(1), flags=re.I), flags=re.I):
            name = re.sub(r"\b(?:authorized|private|local|existing)\s+", "", part).strip()
            entry = {"id": "", "name": name[:1].upper() + name[1:], "why": f"Needed {said.group(2).lower()} {purpose}." if purpose else "",
                     "kind": kind_of(name), "required": True, "requirement_ids": [], "assumed": True}
            if entry["kind"] != ACCESS and words(name):
                _merge(found, entry, "plan")
    return found


def everything(job: dict[str, Any]) -> list[dict[str, Any]]:
    """Every entry, brought up to date with the review, without changing the job."""
    found = [dict(n) for n in recorded(job)]
    _with_findings(job, found)
    plan = job.get("plan") if isinstance(job.get("plan"), dict) else {}
    if job.get("status") == "human-needed" and "required_resources" not in plan:
        for entry in _assumed(plan):
            if not any(_same(entry, n) for n in found):
                found.append(entry)
    return found


def record(job: dict[str, Any], found: list[dict[str, Any]] | None = None, touched: dict[str, Any] | None = None) -> None:
    """Put what is known now on the job. Call before a review that names something is replaced, or with the list from `everything` and the
    entry that was just changed in it."""
    if touched is not None:
        touched.pop("assumed", None)
    if kept := [n for n in (everything(job) if found is None else found) if not n.get("assumed")]:
        job["required_resources"] = kept


def planned(job: dict[str, Any]) -> None:
    """Take in a new plan: what it lists joins the record under lasting ids, and its tasks name those. One the new plan doesn't mention
    is still missing, so it stays."""
    plan = job.get("plan") if isinstance(job.get("plan"), dict) else {}
    found = [dict(n) for n in recorded(job)]
    if "required_resources" in plan:
        ids: dict[str, str] = {}
        listed = []
        for entry in read(plan["required_resources"]):
            known = _merge(found, entry, "plan")
            ids.update({entry["id"]: known["id"], known["id"]: known["id"]})
            listed.append({k: known[k] for k in ("id", "name", "why", "kind", "required", "requirement_ids")})
        plan["required_resources"] = listed
        for task in plan.get("tasks") or []:
            if isinstance(task, dict) and "resources" in task:
                named = task["resources"] if isinstance(task["resources"], list) else []
                task["resources"] = list(dict.fromkeys(ids[str(x).strip()] for x in named if str(x).strip() in ids))
    _with_findings(job, found)
    said = (job.get("verification") or {}).get("resolved_findings") if isinstance(job.get("verification"), dict) else None
    resolved = {str(x).split(":", 1)[0].strip() for x in said} if isinstance(said, list) else set()
    live = live_findings(job)
    for entry in found:
        if entry.get("findings") and set(entry["findings"]) <= resolved - live:
            entry["settled"] = "done"
    if found or "required_resources" in job:
        job["required_resources"] = found


def lacked(job: dict[str, Any], raw: Any, task: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """A builder stopped without these. `task`, the one it was on, then waits for them."""
    entries = read(raw)
    if not entries:
        return []
    found = everything(job)
    named = [_merge(found, entry, "build") for entry in entries]
    for entry in named:
        entry.pop("assumed", None)
        entry.pop("settled", None)  # what it stopped on isn't settled, whatever was said before
    if task is not None:
        task["resources"] = list(dict.fromkeys([*(task.get("resources") or []), *(n["id"] for n in named if n["required"])]))
    record(job, found)
    return named


def waited_for(job: dict[str, Any], rid: str) -> bool:
    """Whether a task of the plan can't be built without it. If none does, the plan was made around its absence."""
    plan = job.get("plan") if isinstance(job.get("plan"), dict) else {}
    return any(isinstance(t, dict) and rid in (t.get("resources") or []) for t in plan.get("tasks") or [])


def live_findings(job: dict[str, Any]) -> set[str]:
    return {finding_id(f) for f in findings(job)}


def settle(job: dict[str, Any], rid: str, how: str) -> bool:
    """The person says it's done ("done") or that it isn't needed ("not_needed"). One a review asked for is confirmed instead, since that
    is what holds completion up."""
    found = everything(job)
    entry = next((n for n in found if n["id"] == rid), None)
    if entry is None or how not in ("done", "not_needed") or set(entry.get("findings") or []) & live_findings(job):
        return False
    entry["settled"] = how
    if how == "done" and not waited_for(job, rid):
        entry["plan_lacked"] = True  # the plan did without it (resource_recovery.next_move)
    record(job, found, entry)
    return True


def still_open(job: dict[str, Any], root: Any = None) -> list[dict[str, Any]]:
    """The required ones the job still lacks: not supplied, settled, waived with everything they were for, or overtaken by the proof."""
    from orchestrator import blockers
    found = [n for n in everything(job) if n.get("required", True)]
    if not found:
        return []
    live = live_findings(job)
    held = {p["id"] for p in blockers.unresolved_external_prerequisites(job, root)}
    confirmed = {str(x) for x in job.get("confirmed_prerequisites") or []}
    met = {str(r.get("id")) for r in job.get("outcome_verification") or [] if isinstance(r, dict) and r.get("status") == "met"}
    over = met | {str(x) for x in job.get("waived") or {}}

    def waits(entry: dict[str, Any]) -> bool:
        asked = set(entry.get("findings") or [])
        if asked & live:  # the review in force decides
            return bool(asked & held)
        if entry.get("settled") or supplier(job, entry):
            return False
        ids = set(entry.get("requirement_ids") or [])
        return not asked & confirmed and not (ids and ids <= over)

    return [n for n in found if waits(n)]


def task_waits(job: dict[str, Any], root: Any = None) -> dict[str, dict[str, Any]]:
    """The open ones by id, for the tasks that name them."""
    tasks = (job.get("plan") or {}).get("tasks") if isinstance(job.get("plan"), dict) else None
    if not any(isinstance(t, dict) and t.get("resources") for t in tasks or []):
        return {}
    return {n["id"]: n for n in still_open(job, root)}


def planning_block(job: dict[str, Any] | None) -> str:
    """What the planner is told is already known to be missing, so a new plan keeps the ids instead of finding it again."""
    missing = still_open(job) if job else []
    if not missing:
        return ""
    return ("\n### STILL MISSING ###\nOnly the person can provide these, and they haven't. Return each one that still applies in `required_resources` "
            "with its id, and don't plan work that assumes it is there.\n"
            + "\n".join(f"- {n['id']}: {n['name']} ({n['kind']}){'. ' + n['why'] if n.get('why') else ''}" for n in missing) + "\n")


def for_page(job: dict[str, Any], rows: list[dict[str, Any]], root: Any = None) -> list[dict[str, Any]]:
    """The required ones as References shows them. `rows` is what is attached (references.records), so one that was supplied says whether it
    can be used: missing, added (nobody can tell yet), available or unavailable. Evidence is Verification's to ask for."""
    missing = {n["id"] for n in still_open(job, root)}
    live = {finding_id(f): f for f in findings(job)}
    tasks = [t for t in (job.get("plan") or {}).get("tasks") or []] if isinstance(job.get("plan"), dict) else []
    done = {int(i) for i in job.get("completed_task_indices") or [] if str(i).isdigit()}
    attached = {r["id"]: r for r in rows}
    out = []
    for entry in everything(job):
        row = attached.get(str(entry.get("supplied_by") or ""))
        if not entry.get("required", True) or (entry["id"] not in missing and row is None) or (entry["kind"] == EVIDENCE and row is None):
            continue
        asked = next((f for f in entry.get("findings") or [] if f in live), "")
        out.append({"id": entry["id"], "name": entry["name"], "why": entry.get("why") or "", "kind": entry["kind"],
                    "state": "missing" if entry["id"] in missing else {True: "available", False: "unavailable"}.get((row or {}).get("available"), "added"),
                    "reference": row["id"] if row else "", "finding": asked, "addable": entry["kind"] in ADDABLE,
                    "tasks": [i + 1 for i, t in enumerate(tasks) if i not in done and isinstance(t, dict) and entry["id"] in (t.get("resources") or [])]})
    return out
