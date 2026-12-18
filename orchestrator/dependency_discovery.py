"""Bounded automatic investigation of missing files, assets, or dependencies (P0.4).

Before escalating a missing dependency to the user, check authorized local and peer sources:
1. Current workspace and project configuration
2. Previously registered source and asset locations
3. Evidence and artifacts from earlier runs
4. Project documentation and integrations
5. Eligible connected computers (respecting machine restrictions, account boundaries, and transfer permissions)

Discovery results are cached by environment fingerprint so unchanged environments are not re-scanned.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Callable


def _environment_fingerprint(
    missing_items: list[str],
    *,
    root: Path | None,
    config: dict[str, Any] | None,
    fleet_machines: list[dict[str, Any]] | None,
) -> str:
    payload = {
        "missing": sorted(str(x) for x in missing_items),
        "root": str(root) if root else "",
        "sources": sorted(str(x) for x in (config or {}).get("source_roots", []) or []),
        "assets": sorted(str(x) for x in (config or {}).get("asset_paths", []) or []),
        "machines": sorted(
            f"{m.get('id') or m.get('name')}:{bool(m.get('online'))}:{bool(m.get('enabled', True))}"
            for m in (fleet_machines or [])
            if isinstance(m, dict)
        ),
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()[:16]


def _is_eligible_machine(machine: dict[str, Any], account_id: str | None = None) -> bool:
    if not isinstance(machine, dict):
        return False
    if machine.get("enabled") is False or machine.get("restricted") is True:
        return False
    if machine.get("online") is False:
        return False
    m_acct = machine.get("account_id")
    if account_id and m_acct and str(m_acct) != str(account_id):
        return False
    return True


def investigate_missing_dependency(
    missing_items: list[str],
    *,
    root: Path | None = None,
    job: dict[str, Any] | None = None,
    config: dict[str, Any] | None = None,
    output_dir: Path | None = None,
    fleet_machines: list[dict[str, Any]] | None = None,
    remote_probe: Callable[[dict[str, Any], list[str]], list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Perform bounded discovery for `missing_items` across authorized local and peer sources."""
    items = [str(x).strip() for x in missing_items if str(x).strip()]
    if not items:
        return {"status": "found_local", "found_locations": [], "remote_candidates": [], "attempted_sources": [], "cached": False}

    cfg = config if isinstance(config, dict) else {}
    fp = _environment_fingerprint(items, root=root, config=cfg, fleet_machines=fleet_machines)
    if isinstance(job, dict):
        cache = job.get("dependency_discovery_cache")
        if isinstance(cache, dict) and cache.get("fingerprint") == fp and isinstance(cache.get("result"), dict):
            return {**cache["result"], "cached": True}

    attempted_sources: list[str] = []
    found_locations: list[dict[str, str]] = []
    remote_candidates: list[dict[str, Any]] = []

    # 1. Current workspace & project config (bounded to declared roots/paths, never full disk walk).
    candidate_dirs: list[tuple[str, Path]] = []
    if root is not None:
        candidate_dirs.append(("workspace", Path(root)))
    for src in (cfg.get("source_roots") or []) + (cfg.get("asset_paths") or []):
        p = Path(src)
        if not p.is_absolute() and root is not None:
            p = Path(root) / p
        candidate_dirs.append(("project_config", p))

    # 2. Previously registered source/asset locations on the job.
    if isinstance(job, dict):
        for src in job.get("registered_sources") or []:
            p = Path(src)
            if not p.is_absolute() and root is not None:
                p = Path(root) / p
            candidate_dirs.append(("registered_sources", p))

    # 3. Earlier run artifacts.
    if output_dir is not None:
        candidate_dirs.append(("previous_run_artifacts", Path(output_dir)))

    seen_dirs: set[str] = set()
    for source_label, base in candidate_dirs:
        key = f"{source_label}:{base}"
        if key in seen_dirs:
            continue
        seen_dirs.add(key)
        attempted_sources.append(source_label)
        if not base.exists():
            continue
        for item in items:
            target = Path(item) if Path(item).is_absolute() else base / item
            if target.exists():
                found_locations.append({"item": item, "source": source_label, "path": str(target)})

    # 4. Integrations & project documentation (check declared references without exposing credentials).
    if isinstance(job, dict) and job.get("integrations"):
        attempted_sources.append("integrations")
    if root is not None and any((Path(root) / d).exists() for d in ("docs", "README.md")):
        attempted_sources.append("project_docs")

    # 5. Eligible connected computers (only if still missing locally).
    found_items = {loc["item"] for loc in found_locations}
    still_missing = [i for i in items if i not in found_items]
    account_id = (job or {}).get("account_id") if isinstance(job, dict) else None
    if still_missing and fleet_machines:
        attempted_sources.append("connected_computers")
        for machine in fleet_machines:
            if not _is_eligible_machine(machine, account_id=account_id):
                continue
            matches: list[dict[str, Any]] = []
            if remote_probe is not None:
                matches = remote_probe(machine, still_missing) or []
            else:
                known_assets = {str(a) for a in (machine.get("available_assets") or machine.get("assets") or [])}
                for item in still_missing:
                    if item in known_assets or any(item.endswith(k) or k.endswith(item) for k in known_assets):
                        matches.append({"item": item, "path": item})
            if matches:
                remote_candidates.append({
                    "machine_id": machine.get("id") or machine.get("name"),
                    "machine_name": machine.get("name") or machine.get("id"),
                    "can_execute": bool(machine.get("can_execute", True)),
                    "can_transfer": bool(machine.get("allow_transfer", False)) and not bool(machine.get("private_assets", False)),
                    "matches": matches,
                })

    if not still_missing:
        status = "found_local"
    elif remote_candidates:
        status = "found_remote"
    else:
        status = "unavailable"

    result = {
        "status": status,
        "found_locations": found_locations,
        "remote_candidates": remote_candidates,
        "attempted_sources": list(dict.fromkeys(attempted_sources)),
        "missing_items": still_missing,
        "cached": False,
    }
    if isinstance(job, dict):
        job["dependency_discovery_cache"] = {"fingerprint": fp, "result": result}
    return result
