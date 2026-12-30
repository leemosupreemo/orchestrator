"""Which of a person's computers can do a job: the one rule the scheduler, the worker, the sync and the job page ask.

A job's hard requirements are the programs its project's build and test commands start, the Unity license a Unity build needs, and the
programs and licenses the job itself was found to need (required_resources). Each computer says what it has for a project in
`computers/<key>.json`, beside the jobs on the project's own branch of shared state (job_sync), and only when that changes. Whether it
is on, and how full and busy it is, comes from the account (fleet). A fact is one of:

- works: a build used it here and passed          - installed: it is here, and not proven yet
- refused: it is here, and a build was turned away - missing: it isn't here          (nothing said: unverified)

A computer missing something is never chosen, whatever else speaks for it. A job stays where it is while it can run there. When it
can't, `hand_over` names the computer to carry on at, once everything done so far is somewhere that computer can get it, and that
computer's server takes the job over by the usual ownership rules (UIServer.place_jobs). One computer does the whole job."""
from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any

WORKS, INSTALLED, REFUSED, MISSING, UNVERIFIED = "works", "installed", "refused", "missing", "unverified"
HERE = (WORKS, INSTALLED)
LICENSE = "license:unity"
FOLDER = "computers/"
MOVABLE = ("license", "tool")     # the blockers another computer may not have
HANDOVER_WAIT = 10 * 60           # seconds the chosen computer gets to take the job before another is looked for
DECLINED_FOR = 3600               # seconds a computer that didn't take it is passed over
MAX_HANDOVERS = 6                 # moves of one job, so a job two computers both fail stops for the person
PROBLEMS_EVERY = 600              # seconds between looks at tool versions, which start programs
NO_BUILD = ("design", "feature-design", "bug-investigate")
_problems: dict[str, tuple[float, list[str]]] = {}
_records: dict[str, tuple[str | None, dict[str, dict[str, Any]]]] = {}  # each project's records, read again when its shared state moves


# ---- what a job needs ----

def _config(project: Path) -> dict[str, Any]:
    try:
        found = json.loads((Path(project) / ".orchestrator" / "project.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}


def _project_needs(config: dict[str, Any]) -> list[str]:
    from orchestrator import build_tools
    ids = [tool["id"] for tool in build_tools.project_tools(config)]
    return list(dict.fromkeys([*ids, *([LICENSE] if any(i == "unity" or i.startswith("unity:") for i in ids) else [])]))


def requirements(job: dict[str, Any], project: Path) -> list[str]:
    """The ids of what a computer must have to do this job. Derives applicability from the job's plan, files, and commands while preserving mandatory project checks."""
    from orchestrator import build_tools, dependencies, required_resources
    if job.get("type") in NO_BUILD:
        return []
    cfg = _config(project)
    wanted = dependencies.applicable_project_needs(job, cfg, _project_needs(cfg), root=project)
    for entry in required_resources.recorded(job):
        check = str(entry.get("check") or "")
        if entry.get("required", True) and not entry.get("settled"):
            wanted += [LICENSE] if check == LICENSE else [build_tools.canonical_tool_id(check[8:])] if check.startswith("command:") else []
    if any(isinstance(b, dict) and b.get("kind") == "license" for b in (job.get("blocker"), job.get("last_blocker"))):
        if dependencies.tool_applies_to_job(LICENSE, job, cfg, root=project)[0]:
            wanted.append(LICENSE)
    return list(dict.fromkeys(w for w in wanted if w))


def name_of(need: str) -> str:
    from orchestrator import build_tools
    return "a Unity license" if need == LICENSE else build_tools.describe_tool(need)["name"]


# ---- what this computer has ----

def _learned_file() -> Path:
    from orchestrator.project_config import user_state_dir
    return user_state_dir() / "capabilities.json"


def _learned() -> dict[str, Any]:
    try:
        said = json.loads(_learned_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return said if isinstance(said, dict) else {}


def learn(need: str, works: bool) -> None:
    """A build here used `need` and passed, or was turned away for it: worth more than finding its files."""
    from orchestrator import private_files
    private_files.update_json(_learned_file(), lambda now: {**now, need: {"works": works, "at": time.time()}})


def build_passed(project: Path) -> None:
    for need in _project_needs(_config(project)):
        if need == LICENSE and (_learned().get(need) or {}).get("works") is not True:
            learn(need, True)


def _license_state() -> str:
    from orchestrator import blockers, build_tools
    files, said = build_tools.unity_license_files(), _learned().get(LICENSE) or {}
    if build_tools.unity_license_here() is False:    # also one that worked and has lapsed since
        return MISSING
    if said.get("works") is True:
        return WORKS
    changed = any(blockers._modified(f) > float(said.get("at") or 0) for f in files)
    return REFUSED if said.get("works") is False and not changed else INSTALLED


def facts_here(project: Path) -> dict[str, str]:
    """{id: state} for every build tool Orchestrator knows, each installed Unity, what this project's commands start, and the license."""
    from orchestrator import build_tools
    said = lambda found: INSTALLED if found else MISSING
    facts = {tool: said(build_tools.default_which(binary)) for tool, binary in build_tools.known_tools().items()}
    facts |= {f"unity:{version}": INSTALLED for version in build_tools.unity_editors()}
    facts |= {tool["id"]: said(build_tools.default_which(tool["path"])) for tool in build_tools.project_tools(_config(project))}
    return {**facts, LICENSE: _license_state()}


def _problems_here(project: Path) -> list[str]:
    """What the pre-start checks would fail here: a version that doesn't fit, a missing SDK. They start programs, so they are kept a while."""
    from orchestrator import build_tools
    at, found = _problems.get(str(project), (0.0, []))
    if time.time() - at > PROBLEMS_EVERY:
        run = lambda argv: build_tools._default_run(argv, 20)[:2]
        checks = [*build_tools.check_toolchain_versions(Path(project), run, build_tools.default_which),
                  *build_tools.check_platform_sdks(Path(project), _config(project), build_tools.default_which)]
        found = [str(c["title"]) for c in checks if c.get("status") == "fail"]
        _problems[str(project)] = (time.time(), found)
    return found


def _key(machine_id: str) -> str:
    return hashlib.sha256(machine_id.encode()).hexdigest()[:16]


def this_key() -> str:
    """This computer, the same here and in the account's list, whatever it is called there. Not its account id, which stays private."""
    from orchestrator import account, product_sync
    return _key(str((account.load_machine() or {}).get("machine_id") or product_sync.computer_name()))


def record(project: Path) -> dict[str, Any] | None:
    """What this computer tells the others it has for this project, or None for a project whose commands need nothing."""
    from orchestrator import admission, product_sync
    if not _project_needs(_config(project)):
        return None
    return {"key": this_key(), "name": product_sync.computer_name(), "facts": facts_here(project), "problems": _problems_here(project),
            "takes_jobs": admission.role() != "disabled"}


def to_share(project: Path, head: str | None) -> dict[str, bytes]:
    """This computer's record for the shared state, when it differs from the one there."""
    from orchestrator import state_ref
    mine = record(project)
    if mine is None:
        return {}
    path, data = f"{FOLDER}{mine['key']}.json", json.dumps(mine, sort_keys=True).encode()
    return {} if state_ref.read(project, head, path) == data else {path: data}


# ---- which computers can ----

def _shared_records(project: Path, head: str | None) -> dict[str, dict[str, Any]]:
    from orchestrator import state_ref
    if (kept := _records.get(str(project))) and kept[0] == head:
        return kept[1]
    records = {}
    for path in state_ref.files(project, head, FOLDER):
        try:
            said = json.loads(state_ref.read(project, head, path) or b"")
        except ValueError:
            continue
        if isinstance(said, dict) and isinstance(said.get("facts"), dict):
            records[str(said.get("key") or "")] = said
    _records[str(project)] = (head, records)
    return records


def _others(project: Path) -> list[dict[str, Any]]:
    """The person's other computers: what each said it has for this project, whether it is on, and its load. Only those in the account."""
    from orchestrator import fleet, state_ref
    if not state_ref.sharing(project, "jobs"):
        return []
    records = _shared_records(project, state_ref.fetched(project))
    listed = fleet.load()
    fresh = time.time() - float(listed.get("at") or 0) < 5 * fleet.REFRESH_SECONDS
    return [{"key": _key(str(c.get("id") or "")), "name": str(c.get("name") or "Another computer"), "online": bool(fresh and c.get("online")),
             "inventory": c.get("inventory") or {}, "said": records.get(_key(str(c.get("id") or "")))} for c in listed["computers"]]


def _words(facts: dict[str, str], wanted: list[str]) -> str:
    """What a computer has of what is needed: "Unity 6000.1 installed · Unity license found"."""
    out = []
    for need in wanted:
        state, what = facts.get(need, UNVERIFIED), name_of(need).removeprefix("a ")
        words = {WORKS: "works", INSTALLED: "found" if need == LICENSE else "installed", REFUSED: "was refused", MISSING: "not found", UNVERIFIED: "not checked"}
        out.append(f"{what} {words[state]}")
    return " · ".join(out)


def lacking(facts: dict[str, str], wanted: list[str]) -> list[str]:
    return [need for need in wanted if facts.get(need) in (MISSING, REFUSED)]


def _and(names: list[str]) -> str:
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def may_run_on(job: dict[str, Any], name: str) -> bool:
    """Whether the job's own list of computers lets another one take it. "local" is every computer's name for itself and what a job gets
    when nobody chose, so on its own it only limits a job whose computers were chosen (`computers_limited`, Job settings)."""
    allowed = {str(m).strip().lower() for m in job.get("allowed_machines") or [] if str(m).strip()}
    if not job.get("computers_limited") and (allowed <= {"local"} or "all" in allowed):
        return True
    return name.strip().lower() in allowed


def _helpers(project: Path) -> list[str]:
    """The other computers set up in this project's machine list (worked through ssh)."""
    try:
        listed = json.loads((Path(project) / ".orchestrator" / "config" / "machines.json").read_text(encoding="utf-8")).get("machines") or []
    except (OSError, ValueError, AttributeError):
        return []
    return [str(m["name"]) for m in listed if isinstance(m, dict) and m.get("name") and m.get("enabled", True) and m.get("execution_mode", "local") != "local"]


def choices(job: dict[str, Any], project: Path) -> list[dict[str, Any]]:
    """The computers a person can allow for a job (Job settings): {name, here, allowed}. This one, which has the job, is always allowed. One
    that was allowed and isn't known any more stays listed, so saving the settings doesn't drop it unseen."""
    from orchestrator import product_sync
    here = product_sync.computer_name()
    known = _others(project)
    online = {o["name"].lower(): o.get("online") for o in known}
    names = [*(o["name"] for o in known), *_helpers(project)]
    if job.get("computers_limited"):
        names += [str(m) for m in job.get("allowed_machines") or [] if str(m).lower() != "local"]
    others = {n.lower(): n for n in reversed(names) if n.lower() != here.lower()}
    return [{"name": here, "here": True, "allowed": True}, *({"name": n, "here": False, "online": online.get(n.lower()), "allowed": may_run_on(job, n)} for _, n in sorted(others.items()))]


def limit(job: dict[str, Any], project: Path, names: list[str]) -> None:
    """Let only these computers, and the one that has the job, run it. All of them is no limit: one added later may take it too."""
    offered = choices(job, project)
    known = {c["name"].lower(): c["name"] for c in offered}
    if unknown := [n for n in names if n.lower() not in known]:
        raise ValueError(f"{unknown[0]} isn't one of your computers.")
    chosen = {n.lower() for n in names} | {offered[0]["name"].lower()}
    if set(known) <= chosen:
        job.pop("computers_limited", None)
        job["allowed_machines"] = ["local", *_helpers(project)]
    else:
        job["computers_limited"] = True
        job["allowed_machines"] = ["local", *(known[n] for n in known if n in chosen)]


def _cannot(job: dict[str, Any], computer: dict[str, Any], wanted: list[str]) -> str:
    """Why another computer can't do this job at all, on or off, or ""."""
    from orchestrator import capability_checks, local_references, task_profile
    said, name = computer["said"], computer["name"]
    if not may_run_on(job, name):
        return "Not one of the computers this job may use"
    if said is None:
        return "Hasn't said what it has for this project"
    if lacks := lacking(said["facts"], wanted):
        return f"Doesn't have {_and([name_of(n) for n in lacks])}"
    if said.get("problems"):
        return str(said["problems"][0])
    if said.get("takes_jobs") is False:
        return "Set to take no work from other computers"
    if why := local_references.start_block(job, name):
        return why
    return capability_checks.computer_lacks(job, name, computer["inventory"].get("tools"), task_profile.job_needs(job))


def dependency_assessment(job: dict[str, Any], project: Path, *, computer_name: str = "") -> list[dict[str, Any]]:
    """Return the unified dependency assessment for `job` on `computer_name` (or this computer)."""
    from orchestrator import dependencies, product_sync
    return dependencies.collect_dependencies(
        job,
        project,
        computer_name=computer_name or product_sync.computer_name(),
        include_ready=True,
    )


def computers(job: dict[str, Any], project: Path) -> list[dict[str, Any]]:
    """Every computer of the person's and whether it can do this job: {key, name, here, online, can, ready, why, has}. `can` is about
    what it has; `ready` adds that it is on and has room now. This computer first, then the best of the others."""
    from orchestrator import dependencies, placement, product_sync
    wanted = requirements(job, project)
    if not wanted:
        return []
    facts = facts_here(project)
    lacks = lacking(facts, wanted)
    declined = job.get("handover_declined") if isinstance(job.get("handover_declined"), dict) else {}
    out = []
    for other in _others(project):
        why = _cannot(job, other, wanted)
        theirs = (other["said"] or {}).get("facts") or {}
        now = "" if why else "Offline" if not other["online"] else placement.no_room(other["name"], other["inventory"]) \
            or ("Didn't take the job when asked" if time.time() - float(declined.get(other["key"]) or 0) < DECLINED_FOR else "")
        proven = (-sum(theirs.get(n) in HERE for n in wanted), -sum(theirs.get(n) == WORKS for n in wanted),
                  int((other["inventory"].get("busy") or {}).get("builds") or 0), other["name"])
        out.append(({"key": other["key"], "name": other["name"], "here": False, "online": other["online"], "can": not why, "ready": not why and not now,
                     "why": why or now, "has": _words(theirs, wanted) if other["said"] else "",
                     "facts": dict(theirs), "verified_at": (other.get("said") or {}).get("at")}, (bool(why), bool(now), *proven)))
    local_name = product_sync.computer_name()
    local_deps = dependencies.collect_dependencies(job, project, computer_name=local_name)
    here = {"key": this_key(), "name": local_name, "here": True, "online": True, "can": not lacks, "ready": not lacks,
            "why": f"Doesn't have {_and([name_of(n) for n in lacks])}" if lacks else "", "has": _words(facts, wanted),
            "facts": dict(facts), "verified_at": time.time(), "dependencies": local_deps}
    return [here, *(c for c, _ in sorted(out, key=lambda pair: pair[1]))]


def elsewhere(job: dict[str, Any], project: Path) -> dict[str, Any] | None:
    """The best other computer that can do this job now, when this one can't."""
    found = computers(job, project)
    return None if not found or found[0]["can"] else next((c for c in found[1:] if c["ready"]), None)


def blocker_here(job: dict[str, Any], project: Path) -> dict[str, Any] | None:
    """The license this computer lacks for the job, before any AI is asked. One that was refused is only a reason to stop while another
    computer can take the job: whether it is accepted now, only a build shows. (Missing programs: blockers.missing_tool_blocker.)"""
    from orchestrator import blockers
    if LICENSE not in requirements(job, project):
        return None
    state = facts_here(project)[LICENSE]
    return blockers.unity_license() if state == MISSING or (state == REFUSED and elsewhere(job, project)) else None


# ---- moving a job ----

def movable(blocker: Any) -> bool:
    """Whether what stopped a job is something another computer may have."""
    return isinstance(blocker, dict) and blocker.get("kind") in MOVABLE and blocker.get("scope") == "machine"


def moving(job: dict[str, Any], now: float | None = None) -> dict[str, Any] | None:
    """The hand-over under way: {to, to_key, from, why, at}."""
    move = job.get("handover")
    return move if isinstance(move, dict) and (time.time() if now is None else now) - float(move.get("at") or 0) < HANDOVER_WAIT else None


def for_this_computer(job: dict[str, Any]) -> dict[str, Any] | None:
    move = job.get("handover")
    return move if isinstance(move, dict) and move.get("to_key") == this_key() else None


def hand_over(job: dict[str, Any], project: Path, repo: Path | None = None) -> dict[str, Any] | None:
    """Offer the job to the best computer that can do it, when this one can't. What is done so far is put where that computer can get it
    first; when it can't be, the job stays here and `handover_held` says why. Changes `job`; the caller saves it. `repo` is the folder
    the work is in, which for a job in a worktree of its own isn't the project's."""
    from orchestrator import job_files, product_sync, state_ref, wip_backup
    if isinstance(job.get("handover"), dict):
        if moving(job):
            return job["handover"]
        job["handover_declined"] = {**(job.get("handover_declined") or {}), str(job.pop("handover").get("to_key")): time.time()}
    job.pop("handover_held", None)
    if len(job.get("handovers") or []) >= MAX_HANDOVERS or not state_ref.sharing(project, "jobs") or not state_ref.remote_url(project):
        return None
    target = elsewhere(job, project)
    if target is None:
        return None
    me = product_sync.computer_name()
    if job_files.manifest(Path(project), job) and not job_files.sendable(Path(project)):
        held = "Its uploaded files can't go through this project's repository."
    else:
        saved, held = wip_backup.keep_safe(Path(repo or project), str(job.get("job_id") or ""), job, me)
        if saved:
            job["wip_backup"] = saved
    if held:
        job["handover_held"] = held
        return None
    lacks = lacking(facts_here(project), requirements(job, project))
    job["handover"] = {"to": target["name"], "to_key": target["key"], "from": me, "why": f"{me} doesn't have {_and([name_of(n) for n in lacks])}.",
                       "at": time.time()}
    return job["handover"]


def taken_over(job: dict[str, Any]) -> None:
    """This computer has the job now: the move is history, and what stopped the other computer isn't in the way here."""
    move = job.pop("handover", None) or {}
    job["handovers"] = [*(job.get("handovers") or []), {k: move.get(k) for k in ("to", "from", "why", "at")}]
    for stale in ("handover_declined", "handover_held", "assigned_machine", "assigned_model", "worktree", "last_error"):
        job.pop(stale, None)
    for group in job.get("task_groups") or []:
        if isinstance(group, dict):
            group.pop("assigned_machine", None)
    if isinstance(job.get("blocker"), dict):
        if movable(job["blocker"]):
            job.pop("blocker")
            job.pop("last_blocker", None)
        else:
            job["last_blocker"] = dict(job["blocker"])


def standing(job: dict[str, Any], project: Path) -> dict[str, Any] | None:
    """What a job stopped by something this computer lacks is really waiting for: {label, reason, computer?, working?}. None when no
    computer of the person's has it, so it is theirs to set up."""
    if move := moving(job):
        return {"label": "Switching computers", "working": True, "reason": f"{move['why']} Continuing on {move['to']} instead. Completed work is kept."}
    found = computers(job, project)
    if not found or found[0]["can"]:
        return None
    why = f"{found[0]['name']} {found[0]['why'][0].lower()}{found[0]['why'][1:]}."
    if ready := next((c for c in found[1:] if c["ready"]), None):
        return {"label": "Needs another computer", "computer": ready["name"], "reason": f"{why} {ready['name']} can run this job. {job.get('handover_held') or ''}".strip()}
    if able := next((c for c in found[1:] if c["can"]), None):
        state = "is offline. The job carries on there when it reconnects." if not able["online"] else f"can't take it yet: {able['why'].rstrip('.')}."
        return {"label": "Waiting for computer", "reason": f"{why} {able['name']} has what it needs but {state}"}
    return None
