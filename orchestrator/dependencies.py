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
import re
import time
from pathlib import Path
from typing import Any

from orchestrator import local_references, references, required_resources
from orchestrator.required_resources import ADDABLE, FOUND, words

_SOURCE = ("path", "url", "locations", "type", "name", "description", "note")  # what makes a reference; the rest is one job's own
CONTINUE_EVERY = 3600  # seconds: a job is carried on by itself at most once an hour

# Canonical dependency states (ordered by precedence when merging evidence)
MISSING = "missing"
UNVERIFIED = "unverified"
RESOLVING = "resolving"
READY = "ready"
STATES = (MISSING, UNVERIFIED, RESOLVING, READY)
_STATE_PRECEDENCE = {MISSING: 0, UNVERIFIED: 1, RESOLVING: 2, READY: 3}

# Canonical dependency scopes
SCOPE_COMPUTER = "computer"
SCOPE_PROJECT = "project"
SCOPE_TASK = "task"
SCOPE_ACCOUNT = "account"
SCOPES = (SCOPE_COMPUTER, SCOPE_PROJECT, SCOPE_TASK, SCOPE_ACCOUNT)

_CANONICAL_KIND = {
    "sign_in": "auth",
    "oauth": "auth",
    "credential": "auth",
    "machine": "computer",
    "external_prerequisite": "external",
}

_COMPUTER_KINDS = frozenset({"tool", "license", "disk_full", "simulator", "hardware", "service"})
_ACCOUNT_KINDS = frozenset({"auth", "usage_limit", "capability"})
_PROJECT_KINDS = frozenset({"file", "folder", "git_lock", "write_access", "job_work", "access", "evidence", "external"})


def canonical_id(kind: str, key: str) -> str:
    """Return canonical `<kind>:<key>` dependency identity."""
    k = _CANONICAL_KIND.get(str(kind or "").strip().lower(), str(kind or "external").strip().lower() or "external")
    v = str(key or "").strip() or "unknown"
    return f"{k}:{v}"


def normalize_scope(scope: str | None, kind: str = "") -> str:
    """Normalize scope names (`machine` -> `computer`, etc.) with sensible kind-based defaults."""
    raw = str(scope or "").strip().lower()
    if raw in ("machine", "computer", "local"):
        return SCOPE_COMPUTER
    if raw in ("project", "repo", "repository", "job"):
        return SCOPE_PROJECT
    if raw == "task":
        return SCOPE_TASK
    if raw in ("account", "user", "provider"):
        return SCOPE_ACCOUNT
    norm_kind = _CANONICAL_KIND.get(str(kind or "").strip().lower(), str(kind or "").strip().lower())
    if norm_kind in _COMPUTER_KINDS:
        return SCOPE_COMPUTER
    if norm_kind in _ACCOUNT_KINDS:
        return SCOPE_ACCOUNT
    if norm_kind in _PROJECT_KINDS:
        return SCOPE_PROJECT
    return SCOPE_PROJECT


def _slug(text: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", str(text or "").strip().lower()).strip("-")
    return cleaned[:48] or "unknown"


def env_item_identity(item: dict[str, Any]) -> tuple[str, str]:
    """Canonical `(kind, key)` identity for an environment, preflight, or tool item.
    Keeps tool installation (`tool:gh`), authentication (`auth:github`), and repository access (`permission:github`) distinct.
    """
    item_id = str(item.get("id") or "").strip()
    if item.get("kind"):
        kind = _CANONICAL_KIND.get(str(item["kind"]).strip().lower(), str(item["kind"]).strip().lower())
        key = str(item.get("key") or item.get("binary") or item_id or "unknown").strip()
        return (kind, key)
    if item_id.endswith("-license"):
        return ("license", item_id.removesuffix("-license"))
    if item_id in {"gh-auth", "git-auth", "github-auth"}:
        return ("auth", "github")
    if item_id in {"gh-access", "github-access", "repo-access"}:
        return ("permission", "github")
    return ("tool", str(item.get("binary") or item_id or "unknown").strip())


def blocker_identities(blocker: dict[str, Any] | None) -> set[tuple[str, str]]:
    """Return canonical `(kind, key)` identities represented by a `job['blocker']` dict."""
    if not isinstance(blocker, dict) or not blocker.get("kind"):
        return set()
    raw_kind = str(blocker["kind"]).strip().lower()
    kind = _CANONICAL_KIND.get(raw_kind, raw_kind)
    if kind == "tool":
        tools = {("tool", str(t["binary"]).strip())
                 for t in [*(blocker.get("missing_tools") or []), {"binary": blocker.get("key")}]
                 if isinstance(t, dict) and t.get("binary")}
        if tools:
            return tools
    key = str(blocker.get("key") or blocker.get("provider") or blocker.get("name") or "").strip()
    return {(kind, key or "unknown")}


def resource_identity(entry: dict[str, Any]) -> tuple[str, str]:
    """Canonical `(kind, key)` identity for a `required_resources` entry."""
    check = str(entry.get("check") or "").strip()
    if check == required_resources.UNITY_LICENSE:
        return ("license", "unity")
    if check.startswith("command:"):
        return ("tool", check.split(":", 1)[1].strip() or "unknown")
    kind = _CANONICAL_KIND.get(str(entry.get("kind") or "external").strip().lower(),
                               str(entry.get("kind") or "external").strip().lower())
    key = str(entry.get("key") or entry.get("id") or _slug(str(entry.get("name") or ""))).strip()
    return (kind, key or "unknown")


def _default_scope_id(scope: str, *, computer_name: str = "", root: Path | None = None, task_id: str = "", account: str = "") -> str:
    if scope == SCOPE_COMPUTER:
        return str(computer_name or "local").strip() or "local"
    if scope == SCOPE_PROJECT:
        return Path(root).name if root is not None else "project"
    if scope == SCOPE_TASK:
        return str(task_id or "task").strip() or "task"
    if scope == SCOPE_ACCOUNT:
        return str(account or "account").strip() or "account"
    return "default"


_IMPACT_PRECEDENCE = {"job": 0, "tasks": 1, "verification": 2}


def _record(
    *,
    kind: str,
    key: str,
    name: str,
    scope: str,
    scope_id: str = "",
    status: str,
    detected_by: list[str],
    reason: str = "",
    action: str = "",
    action_label: str = "",
    params: dict[str, Any] | None = None,
    automatic_resolution: bool = False,
    recheck: str = "",
    steps: list[str] | None = None,
    blocker_kind: str = "",
    resource_id: str = "",
    finding_id: str = "",
    requirement_ids: list[str] | None = None,
    affected_tasks: list[str] | None = None,
    impact: str = "job",
    impact_label: str = "Blocker",
) -> dict[str, Any]:
    norm_kind = _CANONICAL_KIND.get(str(kind or "external").strip().lower(), str(kind or "external").strip().lower())
    norm_key = str(key or "unknown").strip() or "unknown"
    norm_scope = normalize_scope(scope, norm_kind)
    norm_scope_id = str(scope_id or "").strip() or _default_scope_id(norm_scope)
    norm_status = status if status in _STATE_PRECEDENCE else MISSING
    norm_impact = impact if impact in _IMPACT_PRECEDENCE else "job"
    return {
        "id": canonical_id(norm_kind, norm_key),
        "kind": norm_kind,
        "key": norm_key,
        "name": str(name or norm_key).strip(),
        "scope": norm_scope,
        "scope_id": norm_scope_id,
        "status": norm_status,
        "impact": norm_impact,
        "impact_label": str(impact_label or "Blocks job").strip(),
        "detected_by": list(dict.fromkeys(str(s) for s in detected_by if s)),
        "reason": str(reason or "").strip(),
        "action": str(action or "").strip(),
        "action_label": str(action_label or "").strip(),
        "params": dict(params or {}),
        "automatic_resolution": bool(automatic_resolution),
        "recheck": str(recheck or "").strip(),
        "steps": [str(s) for s in (steps or []) if str(s).strip()],
        "blocker_kind": str(blocker_kind or "").strip(),
        "resource_id": str(resource_id or "").strip(),
        "finding_id": str(finding_id or "").strip(),
        "requirement_ids": list(dict.fromkeys(str(r) for r in (requirement_ids or []) if str(r).strip())),
        "affected_tasks": list(dict.fromkeys(str(t) for t in (affected_tasks or []) if str(t).strip())),
    }


def from_blocker(blocker: dict[str, Any], root: Path | None = None, job: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Normalize a `job['blocker']` dict into one or more canonical dependency records."""
    if not isinstance(blocker, dict) or not blocker.get("kind"):
        return []
    from orchestrator import blockers
    raw_kind = str(blocker["kind"]).strip().lower()
    scope = normalize_scope(blocker.get("scope"), raw_kind)
    cleared = blockers.is_cleared(blocker, root, job=job) if root is not None else None
    if cleared is True:
        status = READY
    elif cleared is False:
        status = MISSING
    elif blocker.get("auto_resumed_at"):
        status = RESOLVING
    elif raw_kind == "license":
        status = UNVERIFIED
    else:
        status = MISSING

    title = str(blocker.get("title") or raw_kind).strip()
    detail = str(blocker.get("detail") or "").strip()
    step_list = blockers.steps(blocker, root) if root is not None else []

    if raw_kind == "tool":
        listed = [t for t in (blocker.get("missing_tools") or []) if isinstance(t, dict) and (t.get("binary") or t.get("id"))]
        if listed:
            records = []
            for t in listed:
                binary = str(t.get("binary") or t.get("id") or "").strip()
                t_name = str(t.get("name") or binary).strip()
                records.append(_record(
                    kind="tool",
                    key=binary,
                    name=t_name,
                    scope=scope,
                    status=status,
                    detected_by=["execution"],
                    reason=detail or f"{t_name} isn't installed on this computer.",
                    action="install_tool" if t.get("installable") else "check_again",
                    action_label=f"Install {t_name}" if t.get("installable") else "Check again",
                    params={"binary": binary},
                    automatic_resolution=bool(t.get("installable")),
                    recheck=f"tool:{binary}",
                    steps=step_list,
                    blocker_kind=raw_kind,
                ))
            return records

    norm_kind = _CANONICAL_KIND.get(raw_kind, raw_kind)
    if norm_kind == "license" and ("needs a valid Unity Editor license" in detail or not detail):
        detail = "An active Unity license is required to build this project."
    key = str(blocker.get("key") or blocker.get("provider") or _slug(title)).strip()
    recheck = f"{norm_kind}:{key}" if norm_kind in ("license", "tool", "auth", "git_lock", "disk_full", "write_access") else ""
    action = "check_license" if norm_kind == "license" else ("clear_lock" if norm_kind == "git_lock" else "check_again")
    action_label = "Check again" if norm_kind == "license" else ("Clear lock" if norm_kind == "git_lock" else "Try again")
    return [_record(
        kind=norm_kind,
        key=key,
        name=title,
        scope=scope,
        status=status,
        detected_by=["execution"],
        reason=detail,
        action=action,
        action_label=action_label,
        automatic_resolution=norm_kind in ("usage_limit",),
        recheck=recheck,
        steps=step_list,
        blocker_kind=raw_kind,
    )]


def from_required_resource(entry: dict[str, Any], job: dict[str, Any], root: Path | None = None) -> dict[str, Any]:
    """Normalize a `required_resources` entry into a canonical dependency record."""
    kind, key = resource_identity(entry)
    verdict = required_resources.verdict(job, entry) or {}
    here = required_resources.here_now(entry)
    if entry.get("settled") or verdict.get("state") == FOUND or here == FOUND:
        status = READY
    elif required_resources.suppliers(job, entry) and not verdict:
        status = RESOLVING
    elif verdict.get("state") == required_resources.UNCLEAR or here == required_resources.UNCLEAR:
        status = UNVERIFIED
    else:
        status = MISSING

    found_by = entry.get("found_by")
    detected_by = [str(x) for x in (found_by if isinstance(found_by, list) else [found_by]) if x] or ["plan"]
    if entry.get("stopped_work") and "execution" not in detected_by:
        detected_by.append("execution")

    can_add = kind in ADDABLE
    action = "locate_files" if can_add else ("check_license" if kind == "license" else "check_again")
    action_label = "Locate folder" if can_add else "Check again"

    # Compute impact from remaining plan tasks referencing this resource.
    rid = str(entry.get("id") or "")
    plan = job.get("plan") if isinstance(job.get("plan"), dict) else {}
    tasks = [t for t in (plan.get("tasks") or []) if isinstance(t, dict)]
    completed = set(job.get("completed_task_indices") or [])
    remaining = [(idx, t) for idx, t in enumerate(tasks) if idx not in completed]
    affected_tasks = [
        str(t.get("title") or t.get("id") or f"Task {idx + 1}")
        for idx, t in remaining
        if rid and rid in (t.get("resources") or [])
    ]
    if entry.get("stopped_work") or (remaining and len(affected_tasks) >= len(remaining)):
        impact, impact_label = "job", "Blocker"
    elif affected_tasks:
        impact = "tasks"
        impact_label = f"Blocks {len(affected_tasks)} task{'s' if len(affected_tasks) != 1 else ''}"
    elif kind == "evidence" or (entry.get("requirement_ids") and not entry.get("required", True)):
        impact, impact_label = "verification", "Blocks verification"
    elif not entry.get("required", True):
        impact, impact_label = "verification", "Blocks verification"
    else:
        impact, impact_label = "job", "Blocker"

    return _record(
        kind=kind,
        key=key,
        name=str(entry.get("name") or key).rstrip(". "),
        scope=normalize_scope(entry.get("scope"), kind),
        status=status,
        detected_by=detected_by,
        reason=str(entry.get("why") or "").strip(),
        action=action,
        action_label=action_label,
        params={"resource_id": rid},
        recheck=str(entry.get("check") or ""),
        resource_id=rid,
        requirement_ids=list(entry.get("requirement_ids") or []),
        affected_tasks=affected_tasks,
        impact=impact,
        impact_label=impact_label,
    )


def from_env_item(item: dict[str, Any]) -> dict[str, Any]:
    """Normalize a preflight / environment item into a canonical dependency record."""
    kind, key = env_item_identity(item)
    raw_status = str(item.get("status") or "fail").strip().lower()
    if raw_status == "ok":
        status = READY
    elif raw_status in ("warn", "unknown", "unverified"):
        status = UNVERIFIED
    elif raw_status == "checking":
        status = RESOLVING
    else:
        status = MISSING
    name = str(item.get("name") or item.get("title") or key).strip()
    return _record(
        kind=kind,
        key=key,
        name=name,
        scope=SCOPE_COMPUTER,
        status=status,
        detected_by=["preflight"],
        reason=str(item.get("detail") or "").strip(),
        action="install_tool" if item.get("installable") else ("check_license" if kind == "license" else "check_again"),
        action_label=f"Install {name}" if item.get("installable") else "Check again",
        params={"id": str(item.get("id") or ""), "binary": str(item.get("binary") or "")},
        automatic_resolution=bool(item.get("installable")),
        recheck=f"{kind}:{key}",
        steps=[str(item["fix"])] if item.get("fix") else [],
    )


def from_external_finding(finding: dict[str, Any], root: Path | None = None, job: dict[str, Any] | None = None) -> dict[str, Any]:
    """Normalize an `unresolved_external_prerequisites` finding, falling back to `external:<key>` when unknown."""
    auto_blocker = finding.get("auto_blocker")
    if isinstance(auto_blocker, dict):
        records = from_blocker(auto_blocker, root=root, job=job)
        if records:
            rec = records[0]
            rec["detected_by"] = list(dict.fromkeys([*rec["detected_by"], "verification"]))
            rec["finding_id"] = str(finding.get("id") or "")
            rec["requirement_ids"] = list(dict.fromkeys([*rec["requirement_ids"], *(finding.get("requirement_ids") or [])]))
            return rec
    fid = str(finding.get("id") or "").strip()
    summary = str(finding.get("summary") or "External prerequisite").strip()
    key = _slug(fid or summary)
    return _record(
        kind="external",
        key=key,
        name=summary,
        scope=SCOPE_PROJECT,
        status=UNVERIFIED if finding.get("needs_confirmation") else MISSING,
        detected_by=["verification"],
        reason=summary,
        action="confirm_prerequisite",
        action_label="Confirm prerequisite" if finding.get("needs_confirmation") else "Check again",
        params={"id": fid or key},
        steps=list(finding.get("steps") or []),
        finding_id=fid or key,
        requirement_ids=list(finding.get("requirement_ids") or []),
    )


def _merge_record(existing: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    """Merge two dependency records sharing `(id, scope, scope_id)`."""
    merged = dict(existing)
    if _STATE_PRECEDENCE.get(incoming["status"], 99) < _STATE_PRECEDENCE.get(existing["status"], 99):
        merged["status"] = incoming["status"]
    if _IMPACT_PRECEDENCE.get(incoming.get("impact", "job"), 99) < _IMPACT_PRECEDENCE.get(existing.get("impact", "job"), 99):
        merged["impact"] = incoming.get("impact", "job")
        merged["impact_label"] = incoming.get("impact_label", "Blocks job")
    merged["detected_by"] = list(dict.fromkeys([*existing["detected_by"], *incoming["detected_by"]]))
    merged["requirement_ids"] = list(dict.fromkeys([*existing["requirement_ids"], *incoming["requirement_ids"]]))
    merged["affected_tasks"] = list(dict.fromkeys([*existing["affected_tasks"], *incoming["affected_tasks"]]))
    merged["steps"] = list(dict.fromkeys([*existing["steps"], *incoming["steps"]]))
    for field in ("reason", "action", "action_label", "recheck", "blocker_kind", "resource_id", "finding_id"):
        if not merged.get(field) and incoming.get(field):
            merged[field] = incoming[field]
    if not merged.get("params") and incoming.get("params"):
        merged["params"] = dict(incoming["params"])
    merged["automatic_resolution"] = bool(existing.get("automatic_resolution") or incoming.get("automatic_resolution"))
    return merged


def collect_dependencies(
    job: dict[str, Any],
    root: Path | None = None,
    *,
    environment: dict[str, Any] | None = None,
    tools: list[dict[str, Any]] | None = None,
    computer_name: str = "",
    include_ready: bool = False,
) -> list[dict[str, Any]]:
    """Aggregate, normalize, and deduplicate dependencies from blockers, required_resources, verification, and preflight."""
    from orchestrator import blockers

    records: list[dict[str, Any]] = []
    if isinstance(job.get("blocker"), dict):
        for rec in from_blocker(job["blocker"], root=root, job=job):
            if computer_name and rec["scope"] == SCOPE_COMPUTER and rec["scope_id"] == "local":
                rec["scope_id"] = computer_name
            records.append(rec)
    for entry in required_resources.recorded(job):
        rec = from_required_resource(entry, job, root=root)
        if computer_name and rec["scope"] == SCOPE_COMPUTER and rec["scope_id"] == "local":
            rec["scope_id"] = computer_name
        elif root is not None and rec["scope"] == SCOPE_PROJECT and rec["scope_id"] == "project":
            rec["scope_id"] = Path(root).name
        records.append(rec)
    for finding in blockers.unresolved_external_prerequisites(job, root):
        rec = from_external_finding(finding, root=root, job=job)
        if root is not None and rec["scope"] == SCOPE_PROJECT and rec["scope_id"] == "project":
            rec["scope_id"] = Path(root).name
        records.append(rec)
    from orchestrator import free_ai
    if lacks := free_ai.missing(job, root):
        records.append(_record(kind="capability", key="free-ai", name="Free AI model", scope=SCOPE_ACCOUNT, status=MISSING,
                               detected_by=["preflight-ai"], reason=lacks["reason"], action="free_ai", action_label="Connect free AI",
                               params={"project": lacks["project"]}, impact="job", impact_label="Blocks job"))
    no_computer = job.get("no_computer")  # the last start found no computer for it (schedule_job.py); the next one that does clears it
    if isinstance(no_computer, dict) and job.get("status") == "planned" and not lacks:
        records.append(_record(kind="capability", key="computer", name="A computer for this job", scope=SCOPE_ACCOUNT, status=MISSING,
                               detected_by=["scheduler"], reason=str(no_computer.get("reason") or "No computer could take this job."),
                               action="choose_computer", action_label="Check computers", impact="job", impact_label="Blocks job"))
    elif isinstance(job.get("start_failed"), dict) and job.get("status") == "planned" and not lacks:
        records.append(_record(kind="capability", key="start", name="A start that works", scope=SCOPE_ACCOUNT, status=MISSING,
                               detected_by=["scheduler"], reason="The last try to start it failed.",
                               action="start_failed", action_label="Try again", impact="job", impact_label="Blocks job"))
    cfg = _load_project_config(root)
    env = environment or {}
    env_items = [t for t in [*(tools or []), *(env.get("auto_steps") or []), *(env.get("manual_items") or [])] if isinstance(t, dict)]
    for item in env_items:
        rec = from_env_item(item)
        if rec["kind"] in ("tool", "license"):
            probe_id = rec["id"] if rec["kind"] == "license" else rec["key"]
            applies, _ = tool_applies_to_job(probe_id, job, cfg, root=root)
            if not applies:
                continue
        item_computer = str(item.get("computer") or item.get("scope_id") or computer_name or "").strip()
        if item_computer and rec["scope"] == SCOPE_COMPUTER:
            rec["scope_id"] = item_computer
        records.append(rec)

    deduped: dict[tuple[str, str, str], dict[str, Any]] = {}
    for rec in records:
        dedup_key = (rec["id"], rec["scope"], rec["scope_id"])
        if dedup_key in deduped:
            deduped[dedup_key] = _merge_record(deduped[dedup_key], rec)
        else:
            deduped[dedup_key] = rec

    result = sorted(
        deduped.values(),
        key=lambda r: (_IMPACT_PRECEDENCE.get(r.get("impact", "job"), 9), _STATE_PRECEDENCE.get(r.get("status", MISSING), 9)),
    )
    if not include_ready:
        result = [r for r in result if r["status"] != READY]
    return result


def to_legacy_prerequisites(
    deps: list[dict[str, Any]],
    *,
    job: dict[str, Any] | None = None,
    state: dict[str, Any] | None = None,
    environment: dict[str, Any] | None = None,
) -> list[dict[str, str]]:
    """Project authoritative dependency records into the legacy `[{id, name}]` prerequisite shape."""
    st = state or {}
    j = job or {}
    listed = list(st.get("prerequisites") or [])
    if (j.get("status") in ("completed", "archived") or j.get("moved_to") or st.get("elsewhere")
            or st.get("blocker_kind") == "disk_full"):
        return listed

    blocker_ids = blocker_identities(j.get("blocker"))
    env_names: list[str] = []
    resource_items: list[dict[str, str]] = []
    superseded_resource_ids: set[str] = set()
    blocker_matched = False

    for dep in deps:
        if dep.get("status") == READY:
            if dep.get("resource_id"):
                superseded_resource_ids.add(dep["resource_id"])
            continue
        dep_tuple = (dep.get("kind"), dep.get("key"))
        detected = set(dep.get("detected_by") or [])
        if dep_tuple in blocker_ids or ("execution" in detected and dep.get("blocker_kind")):
            blocker_matched = True
            continue
        if "preflight" in detected:
            env_names.append(dep["name"])
            if dep.get("resource_id"):
                superseded_resource_ids.add(dep["resource_id"])
            continue
        if dep.get("resource_id"):
            resource_items.append({"id": dep["resource_id"], "name": dep["name"]})
        else:
            resource_items.append({"id": dep["finding_id"] or dep["id"], "name": dep["name"]})

    out: list[dict[str, str]] = []
    env_overlaps_blocker = any(
        (dep.get("kind"), dep.get("key")) in blocker_ids and "preflight" in (dep.get("detected_by") or [])
        for dep in deps
    )
    if env_names:
        env_title = ((environment or {}).get("title") if not blocker_ids or not env_overlaps_blocker else "") or ", ".join(dict.fromkeys(env_names))
        out.append({"id": "environment", "name": env_title or "Dependencies on this computer"})

    if listed:
        for item in listed:
            if item.get("id") not in superseded_resource_ids:
                if item.get("id") == "blocker" and st.get("blocker_kind") == "tool" and env_overlaps_blocker and (environment or {}).get("title"):
                    out.append({**item, "name": str(environment["title"])})
                else:
                    out.append(item)
        listed_ids = {item.get("id") for item in listed}
        for item in resource_items:
            if item["id"] not in listed_ids and item["id"] not in superseded_resource_ids:
                out.append(item)
    else:
        out.extend(resource_items)
        if blocker_matched:
            for dep in deps:
                if (dep.get("kind"), dep.get("key")) in blocker_ids:
                    out.append({"id": "blocker", "name": dep["name"]})
                    break
    return out


def can_auto_resume(job: dict[str, Any], root: Path, *, force: bool = False) -> tuple[bool, str]:
    """Strict automatic-resume eligibility using the unified dependency registry.

    Prevents auto-resume when:
    - Any mandatory dependency is `missing`.
    - The job's blocker is `unverified` (`is_cleared(...) is None`) and has already exhausted its
      single bounded verification attempt (or is a known-absent Unity license).
    - `dependencies.held(job, root, by_person=False)` reports unresolved/unconfirmed requirements.
    """
    from orchestrator import blockers, build_tools
    blocker = job.get("blocker")
    if not isinstance(blocker, dict):
        return False, "No active blocker"
    if reassess_obsolete_blocker(dict(job), root):
        # Obsolete blocker (e.g., Unity license on a web/Node job): eligible to resume if no other deps block.
        if reason := held(job, root, by_person=False):
            return False, reason
        return True, "Obsolete blocker cleared"
    if not force and not blockers.due_for_auto_resume(blocker):
        return False, "Auto-resume cooldown active"
    if not force and blocker.get("kind") == "usage_limit":
        from orchestrator import comeback
        if first := comeback.goes_first(job, root):
            return False, f"“{first}” goes first"

    cleared = blockers.is_cleared(blocker, root, job=job)
    if cleared is False:
        return False, "Blocker is still active"
    if cleared is None:
        if blocker.get("kind") == "license" and build_tools.unity_license_here() is False:
            return False, "Unity license is confirmed absent"
        if int(blocker.get("unverified_resume_attempts") or 0) >= 1:
            return False, "Unverified blocker already used its bounded verification attempt"

    if reason := held(job, root, by_person=False):
        return False, reason

    blocker_ids = blocker_identities(blocker)
    for dep in collect_dependencies(job, root):
        if (dep["kind"], dep["key"]) in blocker_ids:
            continue
        if dep["status"] == MISSING:
            return False, f"Missing dependency: {dep['name']}"
    return True, ""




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


# ---- 4-level dependency applicability & scoping ----

_UNITY_EXTS = frozenset({".unity", ".prefab", ".asset", ".shader", ".mat", ".asmdef", ".meta"})
_CS_EXTS = frozenset({".cs", ".csproj", ".sln", ".fsproj"})
_APPLE_EXTS = frozenset({".swift", ".m", ".mm", ".h", ".xib", ".storyboard", ".pbxproj"})
_WEB_EXTS = frozenset({".html", ".htm", ".css", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx"})


def _load_project_config(root: Path | None) -> dict[str, Any]:
    if root is None:
        return {}
    try:
        import json
        data = json.loads((Path(root) / ".orchestrator" / "project.json").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _job_scope_signals(job: dict[str, Any]) -> tuple[list[str], list[str], list[str]]:
    """Collect (files, commands, explicit_requires) from a job's plan, tasks, affected files, and verification commands."""
    files: list[str] = []
    commands: list[str] = []
    explicit_reqs: list[str] = []

    for field in ("affected_files", "files_to_modify", "target_files", "likely_files", "new_files"):
        val = job.get(field)
        if isinstance(val, list):
            files.extend(str(f) for f in val if isinstance(f, str) and f.strip())

    for field in ("test_command", "build_command"):
        if isinstance(job.get(field), str) and job[field].strip():
            commands.append(job[field].strip())
    override = str(job.get("test_command_override") or "").strip()
    if override and override.lower() not in {"none", "n/a", "na", "no tests", "no tests needed"} and any(
        override.startswith(prefix) or f" {prefix}" in override
        for prefix in ("node ", "npm ", "npx ", "python", "pytest", "dotnet ", "unity", "xcodebuild", "swift ", "sh ", "./")
    ):
        commands.append(override)

    for field in ("verification_commands", "test_commands", "build_commands"):
        val = job.get(field)
        if isinstance(val, list):
            for c in val:
                if isinstance(c, str) and c.strip():
                    commands.append(c.strip())
                elif isinstance(c, dict) and isinstance(c.get("command"), str) and c["command"].strip():
                    commands.append(c["command"].strip())

    if isinstance(job.get("requires"), list):
        explicit_reqs.extend(str(r) for r in job["requires"] if isinstance(r, str) and r.strip())

    plan = job.get("plan") if isinstance(job.get("plan"), dict) else {}
    for field in ("files_to_modify", "target_files", "affected_files", "likely_files", "new_files"):
        if isinstance(plan.get(field), list):
            files.extend(str(f) for f in plan[field] if isinstance(f, str) and f.strip())
    for field in ("verification_commands", "test_commands", "build_commands"):
        if isinstance(plan.get(field), list):
            for c in plan[field]:
                if isinstance(c, str) and c.strip():
                    commands.append(c.strip())
                elif isinstance(c, dict) and isinstance(c.get("command"), str) and c["command"].strip():
                    commands.append(c["command"].strip())

    for task in plan.get("tasks") or []:
        if not isinstance(task, dict):
            continue
        for field in ("files", "files_to_modify", "target_files", "likely_files", "new_files"):
            if isinstance(task.get(field), list):
                files.extend(str(f) for f in task[field] if isinstance(f, str) and f.strip())
        for field in ("test_command", "build_command", "verification_command", "command"):
            if isinstance(task.get(field), str) and task[field].strip():
                commands.append(task[field].strip())
        for field in ("verification_commands", "test_commands", "commands"):
            if isinstance(task.get(field), list):
                commands.extend(str(c) for c in task[field] if isinstance(c, str) and c.strip())
        if isinstance(task.get("requires"), list):
            explicit_reqs.extend(str(r) for r in task["requires"] if isinstance(r, str) and r.strip())

    return list(dict.fromkeys(files)), list(dict.fromkeys(commands)), list(dict.fromkeys(explicit_reqs))


def _mandatory_project_tools(config: dict[str, Any]) -> set[str]:
    """Tools/licenses explicitly marked mandatory in project configuration (cannot be waived by planner)."""
    from orchestrator import build_tools, preflight
    mandatory: set[str] = set()
    for field in ("mandatory_tools", "mandatory_requires"):
        val = config.get(field)
        if isinstance(val, list):
            for item in val:
                s = str(item or "").strip()
                if s.startswith("command:"):
                    mandatory.add(build_tools.canonical_tool_id(s[8:]))
                elif s:
                    mandatory.add(s if s == "license:unity" else build_tools.canonical_tool_id(s))
    for entry in config.get("test_commands") or []:
        if isinstance(entry, dict) and (entry.get("mandatory") or str(entry.get("tier") or "") == "mandatory"):
            cmd = entry.get("command")
            if isinstance(cmd, str):
                for raw in preflight.command_tools(cmd):
                    mandatory.add(build_tools.canonical_tool_id(raw))
            for req in entry.get("requires") or []:
                s = str(req or "").strip()
                if s.startswith("command:"):
                    mandatory.add(build_tools.canonical_tool_id(s[8:]))
                elif s:
                    mandatory.add(s)
    if "unity" in mandatory or any(m.startswith("unity:") for m in mandatory):
        mandatory.add("license:unity")
    return mandatory


def job_required_tools(job: dict[str, Any]) -> list[str]:
    """Tools explicitly needed by the job's own plan, tasks, verification commands, or `requires`."""
    from orchestrator import build_tools, preflight
    _, commands, explicit_reqs = _job_scope_signals(job)
    tools: list[str] = []
    for cmd in commands:
        for raw in preflight.command_tools(cmd):
            resolved = preflight._resolve_tool(raw, {}) or raw
            if resolved and not resolved.startswith(("./", "../")):
                tools.append(build_tools.canonical_tool_id(resolved))
    for req in explicit_reqs:
        if req == "license:unity":
            tools.append(req)
        elif req.startswith("command:"):
            tools.append(build_tools.canonical_tool_id(req[8:]))
    return list(dict.fromkeys(tools))


def _has_unity_project_root(root: Path | None) -> bool:
    if root is None:
        return False
    p = Path(root)
    return (p / "ProjectSettings" / "ProjectVersion.txt").is_file() or (p / "ProjectSettings").is_dir()


def assess_job_applicability(job: dict[str, Any], config: dict[str, Any] | None = None, *, root: Path | None = None) -> dict[str, Any]:
    """Assess which project-level and job-level tools/licenses actually apply to `job`."""
    cfg = config if isinstance(config, dict) else {}
    files, commands, explicit_reqs = _job_scope_signals(job)
    has_scope_evidence = bool(files or commands or explicit_reqs)
    mandatory = _mandatory_project_tools(cfg)
    job_tools = set(job_required_tools(job))

    lower_files = [f.lower() for f in files]
    exts = {Path(f).suffix.lower() for f in lower_files}
    cmds_lower = " ".join(commands).lower()

    unity_root = _has_unity_project_root(root)
    touches_unity_assets = any(f.startswith("projectsettings/") for f in lower_files) or (
        unity_root and any(f.startswith("assets/") for f in lower_files)
    )
    uses_unity = (
        "unity" in job_tools
        or "license:unity" in job_tools
        or any(e in _UNITY_EXTS for e in exts)
        or touches_unity_assets
        or "unity" in cmds_lower
    )
    uses_dotnet = (
        "dotnet" in job_tools
        or any(e in _CS_EXTS for e in exts)
        or "dotnet" in cmds_lower
    )
    uses_apple = (
        bool(job_tools & {"xcodebuild", "simctl", "swift", "xcrun"})
        or any(e in _APPLE_EXTS for e in exts)
        or any(f.endswith((".xcodeproj", ".xcworkspace", "package.swift")) for f in lower_files)
        or any(tok in cmds_lower for tok in ("xcodebuild", "simctl", "swift "))
    )

    return {
        "has_scope_evidence": has_scope_evidence,
        "mandatory_tools": mandatory,
        "job_tools": job_tools,
        "uses_unity": uses_unity,
        "uses_dotnet": uses_dotnet,
        "uses_apple": uses_apple,
        "uses_web": bool(exts & _WEB_EXTS),
        "uses_python": ".py" in exts or "pytest" in cmds_lower or "python" in cmds_lower,
    }


def tool_applies_to_job(tool_id: str, job: dict[str, Any], config: dict[str, Any] | None = None, *, root: Path | None = None) -> tuple[bool, str]:
    """Return `(applies, justification)` for whether a project/job tool or license is needed for `job`."""
    tid = str(tool_id or "").strip()
    if not tid:
        return False, "Empty tool identifier"
    assessment = assess_job_applicability(job, config, root=root)
    if tid in assessment["mandatory_tools"]:
        return True, "Mandatory project requirement"
    if tid in assessment["job_tools"]:
        return True, "Required by job plan or verification commands"
    if not assessment["has_scope_evidence"]:
        return True, "Candidate project build requirement (no scoped plan/files yet)"

    if tid == "license:unity" or tid == "unity" or tid.startswith("unity:"):
        if assessment["uses_unity"]:
            return True, "Job touches Unity assets or scripts"
        return False, "Not applicable: job files and commands do not use Unity"
    if tid == "dotnet":
        if assessment["uses_dotnet"]:
            return True, "Job touches C#/.NET files or commands"
        return False, "Not applicable: job files and commands do not use .NET"
    if tid in ("xcodebuild", "simctl", "swift", "xcrun"):
        if assessment["uses_apple"]:
            return True, "Job touches Apple/Xcode files or commands"
        return False, "Not applicable: job files and commands do not use Xcode/Swift"
    # Other project tools: if the job has explicit scoped files/commands that don't mention this tool,
    # treat it as not applicable unless it's Python/Node matching the job's files.
    if tid in ("node", "npm", "npx") and assessment["uses_web"]:
        return True, "Job touches web/JavaScript files"
    if tid in ("python", "python3", "pytest") and assessment["uses_python"]:
        return True, "Job touches Python files or commands"
    return False, f"Not applicable: job scope does not reference {tid}"


def applicable_project_needs(job: dict[str, Any], config: dict[str, Any] | None, project_needs: list[str], *, root: Path | None = None) -> list[str]:
    """Filter project-level build/test needs by applicability to `job`, and include mandatory + job-derived tool needs."""
    kept = [need for need in project_needs if tool_applies_to_job(need, job, config, root=root)[0]]
    for mt in sorted(_mandatory_project_tools(config or {})):
        if mt not in kept:
            kept.append(mt)
    for jt in job_required_tools(job):
        if jt not in kept:
            kept.append(jt)
    return kept


def _command_applies(command: str | None, job: dict[str, Any], config: dict[str, Any] | None, *, root: Path | None = None) -> tuple[bool, str]:
    from orchestrator import build_tools, preflight
    cmd = str(command or "").strip()
    if not cmd:
        return False, "No command configured"
    tools = preflight.command_tools(cmd)
    if not tools:
        return True, "Shell command has no external tool filter"
    reasons: list[str] = []
    for raw in tools:
        resolved = preflight._resolve_tool(raw, {}) or raw
        if resolved.startswith(("./", "../")):
            return True, f"Project script {resolved}"
        tid = build_tools.canonical_tool_id(resolved)
        applies, why = tool_applies_to_job(tid, job, config, root=root)
        if applies:
            return True, why
        reasons.append(why)
    return False, reasons[0] if reasons else "Not applicable to job scope"


def assess_execution_commands(
    job: dict[str, Any],
    config: dict[str, Any] | None,
    raw_build_cmd: str | None,
    raw_test_cmd: str | None,
    *,
    root: Path | None = None,
) -> dict[str, Any]:
    """Shared execution assessment determining whether project build/test commands apply to `job`."""
    run_build, build_reason = _command_applies(raw_build_cmd, job, config, root=root)
    run_project_test, test_reason = _command_applies(raw_test_cmd, job, config, root=root)
    return {
        "run_build": run_build,
        "build_reason": build_reason,
        "run_project_test": run_project_test,
        "test_reason": test_reason,
    }


def reassess_obsolete_blocker(job: dict[str, Any], root: Path | None, config: dict[str, Any] | None = None) -> bool:
    """Clear a persisted tool/license blocker if dependency scoping establishes it no longer applies to `job`."""
    blocker = job.get("blocker")
    if not isinstance(blocker, dict):
        return False
    kind = str(blocker.get("kind") or "").strip().lower()
    if kind not in ("license", "tool"):
        return False
    cfg = config if isinstance(config, dict) else _load_project_config(root)
    if not assess_job_applicability(job, cfg, root=root)["has_scope_evidence"]:
        return False
    tool_id = "license:unity" if kind == "license" else str(blocker.get("key") or "").strip()
    if not tool_id:
        return False
    applies, why = tool_applies_to_job(tool_id, job, cfg, root=root)
    if applies:
        return False
    job["obsolete_blocker"] = {**job.pop("blocker"), "cleared_reason": why}
    if isinstance(job.get("last_blocker"), dict) and job["last_blocker"].get("kind") == kind:
        job.pop("last_blocker", None)
    return True
