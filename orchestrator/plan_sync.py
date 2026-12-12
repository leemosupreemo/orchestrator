"""Keep a project's product plan (its features, the epic breakdown, milestones and decisions) the same on all the computers working
on it, through the project's own repository (refs/orchestrator/state, see `state_ref.py` and `product_sync.py`), not Orchestrator's
servers (adaptive product planning, slice 4; docs/superpowers/specs/2026-12-12-adaptive-product-planning-audit.md).

Before this the plan lived in `.orchestrator/` on one computer, so a job continued on another had its product text (the PRD
already travelled) but not the epics, milestones or decisions it was planned under. Each round, per project, unless the person
stopped sharing it (the same switch as the product document):

- the four stores are read as one snapshot and compared with the shared one `product/plan.json` and with what the two last agreed on;
- each record (they all have a stable `id`) is merged on its own: one only this computer changed, or only the other did, takes that
  side; one added or removed on one side only stays added or removed; one both changed differently keeps THIS computer's version and
  puts the other's in `product/plan-conflicts.json`, so nothing is lost and the round says how many (`merged, 2 kept`);
- the result is written back here only if nothing changed locally meanwhile (else `busy`, the next round starts again), and pushed;
  a push built on an older state is rejected by git and the round starts again from what is there.

Ids don't collide between computers: decisions are `D-` and six random hex digits, epics `ep-` and eight, and features and
milestones are named by their slug (two computers adding the same name at once are one record, merged as above). A project without a
remote stays on its computer. An older computer ignores the new file and never removes it.
"""
from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any

from orchestrator import decisions, epics, features, milestones, state_ref
from orchestrator.product_sync import computer_name

PATH = "product/plan.json"
VERSION = 1
MAX_CONFLICTS = 100
LISTS = ("features", "milestones", "decisions")


def _empty() -> dict[str, Any]:
    return {"version": VERSION, "features": [], "epics": {"breakdown": None, "epics": []}, "milestones": [], "decisions": []}


def _order(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The same order on every computer (creation, then id), so equal plans are equal files."""
    return sorted(items, key=lambda r: (float(r.get("created") or 0), str(r["id"])))


def snapshot(root: Path) -> dict[str, Any]:
    rt = Path(root) / ".orchestrator"
    book = epics.load(rt)
    return {"version": VERSION, "features": _order(features.load(rt)),
            "epics": {"breakdown": book["breakdown"], "epics": _order(book["epics"])},
            "milestones": _order(milestones.load(rt)), "decisions": _order(decisions.load(decisions.runtime_for(root)))}


def has_content(snap: dict[str, Any]) -> bool:
    return bool(any(snap.get(k) for k in LISTS) or snap["epics"]["epics"] or snap["epics"]["breakdown"])


def _merge_records(base: list[dict[str, Any]], local: list[dict[str, Any]], remote: list[dict[str, Any]],
                   store: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    b, l, r = ({x["id"]: x for x in side} for side in (base, local, remote))
    merged, conflicts = [], []
    for rid in dict.fromkeys([*l, *r, *b]):
        was, mine, theirs = b.get(rid), l.get(rid), r.get(rid)
        if mine == theirs:
            keep = mine
        elif mine == was:
            keep = theirs                       # only the other computer changed it (or added or removed it)
        elif theirs == was:
            keep = mine
        else:                                   # both changed it differently: this computer's stays, the other's is kept aside
            keep = mine if mine is not None else theirs
            conflicts.append({"store": store, "id": rid, "other": theirs if keep is mine else mine})
        if keep is not None:
            merged.append(keep)
    return _order(merged), conflicts


def merge(base: dict[str, Any] | None, local: dict[str, Any], remote: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Three-way merge of two snapshots against the one they last agreed on (None: they never did). Returns (merged, conflicts)."""
    base = base or _empty()
    out, conflicts = _empty(), []
    for store in LISTS:
        out[store], c = _merge_records(base.get(store) or [], local.get(store) or [], remote.get(store) or [], store)
        conflicts += c
    out["epics"]["epics"], c = _merge_records(base["epics"]["epics"], local["epics"]["epics"], remote["epics"]["epics"], "epics")
    conflicts += c
    was, mine, theirs = base["epics"]["breakdown"], local["epics"]["breakdown"], remote["epics"]["breakdown"]
    if mine == theirs or theirs == was:
        out["epics"]["breakdown"] = mine
    elif mine == was:
        out["epics"]["breakdown"] = theirs
    else:
        out["epics"]["breakdown"] = mine if mine is not None else theirs
        conflicts.append({"store": "breakdown", "id": "breakdown", "other": theirs})
    return out, conflicts


# ---- what was last agreed, and what was set aside

def _folder(root: Path) -> Path:
    return Path(root) / ".orchestrator" / "product"


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".plan-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=1, sort_keys=True)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def read_state(root: Path) -> dict[str, Any]:
    try:
        data = json.loads((_folder(root) / "plan-sync.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) and {"commit", "base"} <= set(data) else {}


def conflicts(root: Path) -> list[dict[str, Any]]:
    """The versions a merge set aside (each: store, id, the other computer's record, who sent it and when)."""
    try:
        data = json.loads((_folder(root) / "plan-conflicts.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return data.get("conflicts", []) if isinstance(data, dict) else []


def _set_aside(root: Path, found: list[dict[str, Any]], sender: str) -> None:
    held = conflicts(root)
    new = [{**c, "from": sender, "at": time.time()} for c in found if not any((h["store"], h["id"], h["other"]) == (c["store"], c["id"], c["other"]) for h in held)]
    if new:   # a round that has to start again meets the same conflict twice: it is kept once
        _write_json(_folder(root) / "plan-conflicts.json", {"conflicts": (held + new)[-MAX_CONFLICTS:]})


def _apply(root: Path, merged: dict[str, Any]) -> None:
    rt = Path(root) / ".orchestrator"
    features.save(rt, merged["features"])
    epics.save(rt, merged["epics"])
    milestones.replace_all(rt, merged["milestones"])
    decisions.replace_all(decisions.runtime_for(root), merged["decisions"])


# ---- one round

def sync_project(root: Path, *, name: str | None = None) -> str:
    """One round for one project. Returns off (not shared), no remote, idle, pushed, pulled, merged (with how many versions were set
    aside, if any) or busy. Raises StateRefError when git can't reach or write the remote."""
    root = Path(root)
    if not state_ref.sharing(root):
        return "off"
    if not state_ref.remote_url(root):
        return "no remote"
    name = name or computer_name()
    for _ in range(3):  # a computer that pushed in between sends us round again from the newer state
        local = snapshot(root)
        state = read_state(root)
        head = state_ref.fetch(root)
        raw = state_ref.read(root, head, PATH)
        remote = None
        if raw is not None:
            try:
                remote = json.loads(raw.decode("utf-8"))
            except ValueError:
                remote = None
            if not isinstance(remote, dict) or remote.get("version") != VERSION:   # unreadable or newer: never merged into or overwritten
                raise state_ref.StateRefError(f"{PATH} isn't in a format this computer reads; update Orchestrator here")
        sender = state_ref.computer(root, head) or "another computer"
        if remote is None:
            if not has_content(local):
                return "idle"
            merged, found, outcome = local, [], "pushed"
        else:
            remote = {**_empty(), **remote, "epics": {**_empty()["epics"], **(remote.get("epics") or {})}}
            merged, found = merge(state.get("base"), local, remote)
            outcome = ("idle" if merged == local == remote else "pulled" if merged == remote else "pushed" if merged == local else "merged")
        if merged != local:
            if snapshot(root) != local:
                return "busy"            # edited here while we looked: start again next round
            _apply(root, merged)
        _set_aside(root, found, sender)        # also when this computer's version won: the other's must not be lost
        if remote is not None and merged == remote:
            _write_json(_folder(root) / "plan-sync.json", {"commit": head, "base": merged, "at": time.time()})
            return outcome if not found else f"{outcome}, {len(found)} kept"
        sha = state_ref.commit(root, head, {PATH: json.dumps(merged, indent=1, sort_keys=True).encode("utf-8")}, "Product plan", name)
        if state_ref.push(root, sha):
            _write_json(_folder(root) / "plan-sync.json", {"commit": sha, "base": merged, "at": time.time()})
            return outcome if not found else f"{outcome}, {len(found)} kept"
    return "busy"
