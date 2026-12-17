"""What a job needs that only the person can provide: one record per thing, wherever it was noticed.

Planning names them (`plan["required_resources"]`), a builder that stopped says what it lacked (`missing_resources`), and a review
finds them (`external_prerequisite` findings). `job["required_resources"]` keeps one entry for each, and it stays through new plans,
failed runs, other models and later rounds until the thing is supplied, settled by the person, or no longer stands between the job and
its proof. The status card, References, the task list and Verification all read it from here.

An entry: `id`, `name`, `why`, `kind` (see KINDS), `required`, `requirement_ids` (what can't be proven without it),
`found_by` (plan, build, review), `findings` (the review findings that are about it), `supplied_by` (the references said to have it: one
can need several, and one reference can have several of these), `checked` (what the AI found when it looked, see `verdict`),
`reassessed` (whether there is another way to do without it) and `settled` (done, or a plan found another way). `plan_lacked` says the
plan in use was made around its absence. A task that can't be done without one names it in its own `resources`. `stopped_work` says the
last attempt stopped on it, for a job without tasks. `check` is how Orchestrator sees for itself whether it is here (`here_now`), read
each time, since it is about this computer. `source` is where the person can get it: an address to open, never one to fetch.

Supplying one lets the work carry on and be checked. It never proves a requirement: completion still needs the evidence (acceptance),
and a review finding still holds completion up by itself (blockers.unresolved_external_prerequisites)."""
from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

FILE, FOLDER, ACCESS, TOOL, LICENSE, EVIDENCE = KINDS = ("file", "folder", "access", "tool", "license", "evidence")
ADDABLE = (FILE, FOLDER)  # what adding a reference can supply
FOUND, ABSENT, UNCLEAR = "found", "absent", "unclear"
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


_COMMAND = re.compile(r"command:([\w.+-]{1,40})")
UNITY_LICENSE = "license:unity"


def here_now(entry: dict[str, Any]) -> str | None:
    """FOUND, ABSENT or UNCLEAR for what this computer can be asked about, None for anything else. A license that is there may still be
    refused: only the work shows that."""
    from orchestrator import build_tools
    check = str(entry.get("check") or "")
    if said := _COMMAND.fullmatch(check):
        return FOUND if build_tools.default_which(said[1]) else ABSENT
    if check == UNITY_LICENSE:
        return ABSENT if build_tools.unity_license_here() is False else UNCLEAR
    return None


def _source(raw: Any) -> dict[str, str] | None:
    """Where an AI says the person can get it: a plain https address and what to know first, or None. It is shown, never opened."""
    url = str(raw.get("url") or "").strip() if isinstance(raw, dict) else ""
    if not re.fullmatch(r"https://[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?:/[^\s\\@<>\"']{0,400})?", url):
        return None
    return {"url": url, "note": " ".join(str(raw.get("note") or "").split())[:200]}


def words(text: str) -> set[str]:
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", str(text or ""))
    found = {w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w for w in re.findall(r"[a-z0-9]{3,}", spaced.lower())}
    return found - _GENERIC


def findings(job: dict[str, Any]) -> list[dict[str, Any]]:
    verification = job.get("verification") if isinstance(job.get("verification"), dict) else {}
    found = verification.get("findings") if isinstance(verification.get("findings"), list) else []
    return [f for f in found if isinstance(f, dict) and str(f.get("kind") or "").lower() == "external_prerequisite"]


def supplier_ids(entry: dict[str, Any]) -> list[str]:
    said = entry.get("supplied_by")
    return [str(x) for x in (said if isinstance(said, list) else [said]) if x]  # one id on its own in older records


def suppliers(job: dict[str, Any], entry: dict[str, Any]) -> list[dict[str, Any]]:
    """The references said to supply an entry, or what a finding says is missing, while they are still on the job."""
    from orchestrator import references
    ids = supplier_ids(entry)
    return [r for r in job.get("reference_artifacts") or [] if isinstance(r, dict) and references.ref_id(r) in ids] if ids else []


def supplied(entry: dict[str, Any], ref_id: str) -> None:
    entry["supplied_by"] = list(dict.fromkeys([*supplier_ids(entry), ref_id]))


def _version(ref: dict[str, Any]) -> str:
    from orchestrator import references
    return f"{references.ref_id(ref)}@{ref.get('added_at') or ''}"  # replacing what it points to gives it a new time


def _where(job: dict[str, Any]) -> dict[str, Any]:
    """What a search covers: this computer's project and everything attached. While that is the same, searching again finds the same."""
    from orchestrator import local_references
    return {"computer": local_references.this_computer(),
            "references": sorted(_version(r) for r in job.get("reference_artifacts") or [] if isinstance(r, dict) and r.get("kind") != "log")}


def searched(job: dict[str, Any], entry: dict[str, Any]) -> None:
    """An AI looked for `entry` in all there is now."""
    entry["searched"] = _where(job)


def unsearched(job: dict[str, Any], root: Any = None) -> dict[str, Any] | None:
    """The first missing file or folder nobody has looked for in what there is now: on this computer, in what is attached."""
    here = _where(job)
    return next((n for n in still_open(job, root) if n["kind"] in ADDABLE and n.get("searched") != here), None)


def look_again(entry: dict[str, Any], ref: dict[str, Any]) -> None:
    """The person says `ref` has it, so not finding it there earlier no longer stands. What was seen in the others does."""
    said = entry.get("checked")
    if isinstance(said, dict) and said.get("state") != FOUND:
        said["references"] = [v for v in said.get("references") or [] if v != _version(ref)]


def verdict(job: dict[str, Any], entry: dict[str, Any]) -> dict[str, Any] | None:
    """What the AI last found, while it still holds: {state, note, references}. Finding it holds while the reference it was in is on the
    job; not finding it says nothing about a reference added or replaced since."""
    said = entry.get("checked")
    if not isinstance(said, dict) or said.get("state") not in (FOUND, ABSENT, UNCLEAR):
        return None
    seen = set(said.get("references") or [])
    if said["state"] == FOUND:
        return said if seen <= {_version(r) for r in job.get("reference_artifacts") or [] if isinstance(r, dict)} else None
    return said if {_version(r) for r in suppliers(job, entry)} <= seen else None


def kind_of(text: str) -> str:
    """What sort of thing `text` says is missing. Anything that isn't plainly a file or folder is something to do, not to attach."""
    from orchestrator import blockers
    if found := blockers.detect(text):
        return found["kind"] if found["kind"] in (TOOL, LICENSE) else ACCESS
    if CREDENTIALS.search(text):
        return ACCESS
    return next((kind for kind, said in ((FOLDER, _FOLDER), (FILE, _FILE), (EVIDENCE, _EVIDENCE)) if said.search(text)), ACCESS)


_CLAIM = ("found", "reference", "path", "note")  # what an AI says about whether it is there (`conclude`)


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
        check = str(item.get("check") or "").strip()
        found.append({"id": str(item.get("id") or "").strip(), "name": name, "why": why,
                      "kind": item["kind"] if item.get("kind") in KINDS else kind_of(name), "required": item.get("required") is not False,
                      "requirement_ids": [str(x).strip() for x in ids if re.fullmatch(r"[A-Z]{1,4}-\d+", str(x).strip())],
                      **({"check": check} if _COMMAND.fullmatch(check) or check == UNITY_LICENSE else {}),
                      **({"source": source} if (source := _source(item.get("source"))) else {}),
                      **({"claim": {k: item.get(k) for k in _CLAIM}} if "found" in item
                         else {"claim": item["claim"]} if isinstance(item.get("claim"), dict) else {})})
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
        known = {**{k: v for k, v in entry.items() if k != "claim"}, "id": _new_id(entry["name"]), "found_by": found_by}
        into.append(known)
    elif found_by == "plan":  # the plan in use says what it is for now
        known.update({k: entry[k] for k in ("name", "kind", "required", "requirement_ids")}, why=entry["why"] or known.get("why") or "")
    known.update({k: entry[k] for k in ("check", "source") if entry.get(k)})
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
        for rid in supplier_ids(finding):
            supplied(known, rid)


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


def planned(job: dict[str, Any], root: Path | None = None) -> None:
    """Take in a new plan: what it lists joins the record under lasting ids, and its tasks name those. One the new plan doesn't mention
    is still missing, so it stays, unless the plan took the other way that was found to do without it."""
    plan = job.get("plan") if isinstance(job.get("plan"), dict) else {}
    found = [dict(n) for n in recorded(job)]
    if "required_resources" in plan:
        ids: dict[str, str] = {}
        listed = []
        claims = []
        for entry in read(plan["required_resources"]):
            known = _merge(found, entry, "plan")
            searched(job, known)  # planning reads the project and the references before it says what is missing
            ids.update({entry["id"]: known["id"], known["id"]: known["id"]})
            listed.append({k: known[k] for k in ("id", "name", "why", "kind", "required", "requirement_ids", "check", "source") if k in known})
            if "claim" in entry:
                claims.append((known["id"], entry["claim"]))
            if known.get("settled") == "other_way" and (entry.get("claim") or {}).get("found") is not True:
                known.pop("settled")  # this plan can't do without it after all
        plan["required_resources"] = listed
        for task in plan.get("tasks") or []:
            if isinstance(task, dict) and "resources" in task:
                named = task["resources"] if isinstance(task["resources"], list) else []
                task["resources"] = list(dict.fromkeys(ids[str(x).strip()] for x in named if str(x).strip() in ids))
        covered = {str(x) for t in plan.get("tasks") or [] if isinstance(t, dict) for x in t.get("requirement_ids") or []}
        for entry in found:
            entry.pop("stopped_work", None)  # a new plan is another approach, worth one attempt
            other = entry.pop("reassessed", None)  # this plan was told of it
            if isinstance(other, dict) and other.get("possible") and entry["id"] not in ids.values() and set(entry.get("requirement_ids") or []) <= covered:
                entry["settled"] = "other_way"  # the work does without it, and what it was for is still planned and still has to be proven
    _with_findings(job, found)
    said = (job.get("verification") or {}).get("resolved_findings") if isinstance(job.get("verification"), dict) else None
    resolved = {str(x).split(":", 1)[0].strip() for x in said} if isinstance(said, list) else set()
    live = live_findings(job)
    for entry in found:
        if entry.get("findings") and set(entry["findings"]) <= resolved - live:
            entry["settled"] = "done"
    if found or "required_resources" in job:
        job["required_resources"] = found
    if "required_resources" in plan:
        for rid, claim in claims:
            conclude(job, rid, claim, root)
        for entry in recorded(job):
            entry.pop("plan_lacked", None)  # this plan knows


def _shown(job: dict[str, Any], entry: dict[str, Any], claim: dict[str, Any], root: Path | None) -> tuple[str, str, dict[str, Any] | None]:
    """What an AI's answer about an entry amounts to: (state, note, the reference it is in). Finding something takes showing where: a path
    that is there, in a reference on this job or in the project. An answer that can't be held to that is unclear, not found."""
    from orchestrator import local_references, references
    note = " ".join(str(claim.get("note") or "").split())[:300]
    given, path = str(claim.get("reference") or "").strip(), str(claim.get("path") or "").strip()
    if claim.get("found") is False:
        away = next((r for r in suppliers(job, entry) if local_references.is_local(r) and not local_references.here(r)), None)
        return (UNCLEAR, f"{away.get('name')} can't be read on this computer.", None) if away else (ABSENT, note, None)
    if claim.get("found") is not True:
        return UNCLEAR, note, None
    ref = next((r for r in job.get("reference_artifacts") or [] if isinstance(r, dict) and references.ref_id(r) == given), None)
    if given and ref is None:
        shown = False
    elif ref is not None and local_references.is_local(ref):
        base = local_references.here(ref)
        shown = bool(base) and _inside(Path(base), path)
    elif ref is not None:
        shown = bool(note)
    elif entry["kind"] in ADDABLE:
        shown = root is not None and _inside(root.resolve(), path)
    else:
        shown = bool(note)
    return (FOUND, note, ref) if shown else (UNCLEAR, "The AI said it's there but couldn't show where.", None)


def _inside(base: Path, path: str) -> bool:
    if not path:
        return False
    try:
        target = (base / path).resolve(strict=True)  # an absolute path stays itself
    except (OSError, RuntimeError, ValueError):
        return False
    return target == base or base in target.parents


def conclude(job: dict[str, Any], rid: str, claim: dict[str, Any], root: Path | None = None, *, asked_for: bool = True) -> str:
    """Record what an AI found when it looked for one entry, and return the state, "" when there is nothing to record. It proves no
    requirement. `asked_for` is False for one it was only told to keep an eye out for: not seeing that isn't news."""
    found = everything(job)
    entry = next((n for n in found if n["id"] == rid), None)
    if entry is None:
        return ""
    searched(job, entry)
    state, note, ref = _shown(job, entry, claim, root)
    if state != FOUND and not asked_for:
        record(job, found, entry)
        return ""
    from orchestrator import references
    asked = [f for f in findings(job) if finding_id(f) in (entry.get("findings") or [])]
    looked_in = [ref] if ref is not None else [] if state == FOUND else [r for r in job.get("reference_artifacts") or [] if isinstance(r, dict)]
    entry["checked"] = {"state": state, "note": note, "references": [_version(r) for r in looked_in],
                        **({"path": str(claim.get("path") or "").strip()} if state == FOUND and claim.get("path") else {})}
    if state == FOUND:
        entry.pop("reassessed", None)
        entry.pop("taken_up", None)
        if ref is not None:
            for holder in (entry, *asked):
                supplied(holder, references.ref_id(ref))
                holder.pop("taken_up", None)
        elif entry["kind"] in ADDABLE:  # in the project itself: there to be checked again. Access is the person's to confirm
            job["confirmed_prerequisites"] = list(dict.fromkeys([*(job.get("confirmed_prerequisites") or []), *(finding_id(f) for f in asked)]))
        if not asked and not waited_for(job, rid):
            entry["plan_lacked"] = True
    elif state == ABSENT:
        entry.pop("plan_lacked", None)
        for finding in asked:
            finding.pop("supplied_by", None)  # it holds the job up again
    record(job, found, entry)
    return state


def reassess(job: dict[str, Any], rid: str, answer: dict[str, Any]) -> bool:
    """Record whether the work could do without one entry. A way counts only when it says how and meets every requirement the entry is
    for. Nothing is settled here: the entry stays missing until a plan takes that way (`planned`)."""
    found = everything(job)
    entry = next((n for n in found if n["id"] == rid), None)
    if entry is None:
        return False
    how, meets = " ".join(str(answer.get("how") or "").split())[:600], answer.get("meets")
    possible = answer.get("possible") is True and bool(how) and set(entry.get("requirement_ids") or []) <= {str(x) for x in (meets if isinstance(meets, list) else [])}
    entry["reassessed"] = {"possible": possible, "how": how}
    record(job, found, entry)
    return possible


def lacked(job: dict[str, Any], raw: Any, task: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """A builder stopped without these. `task`, the one it was on, then waits for them; a job without tasks does as a whole."""
    entries = read(raw)
    if not entries:
        return []
    found = everything(job)
    named = [_merge(found, entry, "build") for entry in entries]
    for entry in named:
        searched(job, entry)
    for entry in named:
        entry.pop("assumed", None)
        entry.pop("settled", None)  # what it stopped on isn't settled, whatever was said before
        entry.pop("checked", None)
        if has := suppliers(job, entry):
            entry["checked"] = {"state": ABSENT, "note": "The last build couldn't find it there.", "references": [_version(r) for r in has]}
        if task is None and entry["required"]:
            entry["stopped_work"] = True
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


def still_open(job: dict[str, Any], root: Any = None) -> list[dict[str, Any]]:
    """The required ones the job still lacks: not supplied, settled, waived with everything they were for, or overtaken by the proof. One
    the AI looked for in what was supplied and didn't find is lacking."""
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
        state = (verdict(job, entry) or {}).get("state")
        ids = set(entry.get("requirement_ids") or [])
        if state == FOUND or entry.get("settled") in ("done", "other_way") or asked & confirmed or (ids and ids <= over):
            return False
        if now := here_now(entry):
            return now == ABSENT
        if suppliers(job, entry):
            return state == ABSENT
        return not (state == UNCLEAR and entry["kind"] in (ACCESS, TOOL, LICENSE))  # the person says it's there and nobody can tell: the work will show

    return [n for n in found if waits(n)]


def task_waits(job: dict[str, Any], root: Any = None) -> dict[str, dict[str, Any]]:
    """The open ones by id, for the tasks that name them."""
    tasks = (job.get("plan") or {}).get("tasks") if isinstance(job.get("plan"), dict) else None
    if not any(isinstance(t, dict) and t.get("resources") for t in tasks or []):
        return {}
    return {n["id"]: n for n in still_open(job, root)}


def planning_block(job: dict[str, Any] | None) -> str:
    """What the planner is told about what only the person can provide, under the ids a new plan keeps: what is missing, what was supplied
    and nobody has looked in yet, and what there may be another way to do without."""
    from orchestrator import references
    if not job:
        return ""
    line = lambda n: f"- {n['id']}: {n['name']} ({n['kind']}){'. ' + n['why'] if n.get('why') else ''}"
    missing = still_open(job)
    other = [n for n in missing if (n.get("reassessed") or {}).get("possible")]
    gone = [n for n in missing if n not in other]
    unseen = [(n, has) for n in everything(job) if n not in missing and (has := suppliers(job, n)) and (verdict(job, n) or {}).get("state") != FOUND]
    said = ""
    if gone:
        said += ("\n### STILL MISSING ###\nOnly the person can provide these, and they haven't. Return each one that still applies in `required_resources` "
                 "with its id, and don't plan work that assumes it is there. Look in the references you were given first: when one has it, return it with `found` as below.\n"
                 + "\n".join(line(n) for n in gone) + "\n")
    if unseen:
        said += ("\n### SUPPLIED, NOT CHECKED ###\nThe person says these references have them. Look, one at a time: having one says nothing about another. Return "
                 "every one in `required_resources` with its id, `\"found\"` (true or false), `\"reference\"` (the reference's id), `\"path\"` (where in it, so it can be "
                 "opened) and `\"note\"` (what is there, or what isn't, under 25 words). Leave `found` out when you can't open the reference. What isn't there is still missing.\n"
                 + "\n".join(f"{line(n)} In: {', '.join(str(r.get('name') or '') + ' [' + references.ref_id(r) + ']' for r in has)}" for n, has in unseen) + "\n")
    if other:
        said += ("\n### ANOTHER WAY ###\nThese are missing, but there may be a way to meet the same requirements without them. Plan it that way if it holds up, with tasks "
                 "that name those requirements, and leave the entry out of `required_resources`. If it doesn't, return the entry. Never drop, narrow or reword a requirement or an "
                 "acceptance criterion to do without one.\n" + "\n".join(f"{line(n)} The way: {n['reassessed']['how']}" for n in other) + "\n")
    return said


def _installable(entry: dict[str, Any]) -> dict[str, Any] | None:
    from orchestrator import build_tools
    said = _COMMAND.fullmatch(str(entry.get("check") or ""))
    tool = build_tools.describe_tool(said[1]) if said else {}
    return tool if tool.get("installable") and build_tools.is_valid_install_id(tool.get("id")) else None


def for_page(job: dict[str, Any], rows: list[dict[str, Any]], root: Any = None) -> list[dict[str, Any]]:
    """The required ones as References shows them, each with every reference said to have it. `rows` is what is attached
    (references.records). `state`: missing, not_found (the AI looked in what was supplied), added (nobody has looked), unclear (it
    couldn't tell), unavailable (what was supplied can't be read here), available (it was found) or ready (this computer has it). `install`
    is what Orchestrator can install by itself once the person says so; the rest needs the person. Evidence is Verification's to ask for."""
    missing = {n["id"] for n in still_open(job, root)}
    live = live_findings(job)
    tasks = [t for t in (job.get("plan") or {}).get("tasks") or []] if isinstance(job.get("plan"), dict) else []
    done = {int(i) for i in job.get("completed_task_indices") or [] if str(i).isdigit()}
    attached = {r["id"]: r for r in rows}
    out = []
    for entry in everything(job):
        has = [attached[x] for x in supplier_ids(entry) if x in attached]
        said = verdict(job, entry) or {}
        state = said.get("state")
        if entry["id"] not in missing and not has and entry.get("required", True) and (now := here_now(entry)):
            out.append({"id": entry["id"], "name": entry["name"], "why": entry.get("why") or "", "kind": entry["kind"], "state": "ready", "confirmed": now == FOUND,
                        "note": "", "addable": False, "finding": "", "references": [], "reassessed": None, "tasks": []})
            continue
        unsure = entry["kind"] in (ACCESS, TOOL, LICENSE) and state == UNCLEAR and not entry.get("settled")
        if not entry.get("required", True) or (entry["id"] not in missing and not has and not unsure) or (entry["kind"] == EVIDENCE and not has):
            continue
        readable = not has or any(r.get("available") is not False for r in has)
        shown = ("not_found" if has and state == ABSENT else "missing") if entry["id"] in missing \
            else "unavailable" if not readable else "available" if state == FOUND else "unclear" if state == UNCLEAR else "added"
        holder = {v.split("@", 1)[0] for v in said.get("references") or []} if state == FOUND else set()
        old = entry.get("checked") if isinstance(entry.get("checked"), dict) else {}
        empty = {v.split("@", 1)[0] for r in suppliers(job, entry) if (v := _version(r)) in (old.get("references") or [])} if old.get("state") == ABSENT else set()
        of = lambda r: "unavailable" if r.get("available") is False else "elsewhere" if holder and r["id"] not in holder else "not_found" if r["id"] in empty else shown
        other = entry.get("reassessed") if entry["id"] in missing and isinstance(entry.get("reassessed"), dict) else None
        out.append({"id": entry["id"], "name": entry["name"], "why": entry.get("why") or "", "kind": entry["kind"], "state": shown,
                    "note": said.get("note") or "", "addable": entry["kind"] in ADDABLE, "finding": next((f for f in entry.get("findings") or [] if f in live), ""),
                    "references": [{"id": r["id"], "state": of(r)} for r in has],
                    "reassessed": {"possible": bool(other.get("possible")), "how": str(other.get("how") or "")} if other else None,
                    "install": _installable(entry) if entry["id"] in missing else None, "source": entry.get("source"),
                    "tasks": [i + 1 for i, t in enumerate(tasks) if i not in done and isinstance(t, dict) and entry["id"] in (t.get("resources") or [])]})
    return out
