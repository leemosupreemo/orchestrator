"""This computer's say over its own capacity: leases that local work takes before it starts, so jobs at once, parallel
tasks, checks and local models don't overload one Mac (compute placement design, "4. Admission").

Placement proposes; admission decides. Work asks for a lease sized from its task profile; the computer grants it or
refuses with a reason, judged on its state now (inventory) and the leases already held:

- refused when memory is nearly full or the Mac is swapping hard, when disk is below the build floor, or, for heavy
  work, when memory is under pressure or the Mac is slowed down by heat;
- refused when the cores or memory already leased plus this request would overload it;
- refused when the task needs an exclusive resource another lease holds (one Unity editor per project);
- for another computer, also refused by this computer's role (Disabled; a Personal computer on battery; a
  Background-only one that's been used in the last 10 minutes);
- always granted with `force` (a job with nothing else running here is never blocked by its own computer).

Leases live in `~/.orchestrator/admission.json` (the per-user state folder) under a file lock. They expire unless renewed (`holding` renews them
while the work runs), and a lease whose process is gone is dropped, so a crash never leaves capacity taken.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import secrets
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Iterator

LIFETIME = 60          # seconds a lease lasts without renewal
RENEW_EVERY = 10
SNAPSHOT_FRESH = 60    # an inventory snapshot younger than this is used as is
MEMORY_SHARE = 0.7     # leases may take up to this share of the computer's memory
MIN_DISK_GB = 15
FAST_SWAP = 300        # pages swapped out per minute that count as swapping hard
DEMAND = {"high": {"cores": 4, "memory_gb": 6.0}, "medium": {"cores": 2, "memory_gb": 3.0}, "low": {"cores": 1, "memory_gb": 1.0}}


def home() -> Path:
    from orchestrator.project_config import user_state_dir
    return user_state_dir()  # ~/.orchestrator, or ORCHESTRATOR_USER_STATE_DIR


ROLES = ("dedicated", "personal", "background", "disabled")
IDLE_FOR_BACKGROUND = 600  # seconds without keyboard or mouse before a Background-only computer helps


def role(base: Path | None = None) -> str:
    """How much this computer helps the owner's others, as its owner set it on the Computers page (from the heartbeat)."""
    try:
        value = json.loads(((base or home()) / "role.json").read_text(encoding="utf-8")).get("role")
    except (OSError, ValueError, AttributeError):
        return "personal"
    return value if value in ROLES else "personal"


def save_role(value: object, base: Path | None = None) -> None:
    if value not in ROLES or value == role(base):
        return
    folder = base or home()
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "role.json").write_text(json.dumps({"role": value}), encoding="utf-8")


def role_refusal(current: str, snapshot: dict[str, Any]) -> str:
    """Why this computer's role keeps it from helping another computer now, or "". Its own work is never limited."""
    if current == "disabled":
        return "This computer isn't taking work from other computers (its role is Disabled)."
    if current == "personal" and (snapshot.get("power") or {}).get("source") == "battery":
        return "This computer is on battery; as a personal computer it only helps others when plugged in."
    if current == "background":
        idle = snapshot.get("idle_seconds")
        if idle is None or idle < IDLE_FOR_BACKGROUND:
            return "Someone is using this computer; it only helps others after 10 minutes without use."
    return ""


def demand(compute: str, resources: list[str] | None = None, project: str = "") -> dict[str, Any]:
    """What a piece of work asks for, from its profile's compute level and exclusive resources."""
    sized = DEMAND.get(compute, DEMAND["medium"])
    return {**sized, "exclusive": sorted(f"{r}:{project}" for r in resources or [])}


def _alive(pid: Any) -> bool:
    try:
        os.kill(int(pid), 0)
        return True
    except (TypeError, ValueError, ProcessLookupError):
        return False
    except PermissionError:
        return True


@contextlib.contextmanager
def _ledger(base: Path) -> Iterator[dict[str, Any]]:
    base.mkdir(parents=True, exist_ok=True)
    with open(base / "admission.lock", "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            data = json.loads((base / "admission.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        data = data if isinstance(data, dict) else {}
        data["leases"] = data.get("leases") if isinstance(data.get("leases"), dict) else {}
        yield data
        fd, temporary = tempfile.mkstemp(prefix="admission-", dir=base)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, indent=1)
        os.replace(temporary, base / "admission.json")


def _prune(leases: dict[str, Any], now: float) -> None:
    """Drop expired leases, and local ones whose process is gone. A lease held for another computer has no process
    here (pid None): it lives only as long as that computer keeps renewing it."""
    for lease_id in [k for k, v in leases.items()
                     if not isinstance(v, dict) or float(v.get("expires_at") or 0) <= now
                     or (v.get("pid") is not None and not _alive(v.get("pid")))]:
        del leases[lease_id]


def _state(snapshot: dict[str, Any] | None) -> dict[str, Any]:
    if snapshot is not None:
        return snapshot
    from orchestrator import inventory
    current = inventory.load()
    if time.time() - float(current.get("at") or 0) <= SNAPSHOT_FRESH:
        return current
    return inventory.snapshot(previous=current)


def refusal(request: dict[str, Any], held: list[dict[str, Any]], snapshot: dict[str, Any]) -> str:
    """Why this computer can't take `request` now, or "" when it can. Pure over the request, leases and snapshot."""
    memory, hardware = snapshot.get("memory") or {}, snapshot.get("hardware") or {}
    heavy = request.get("cores", 0) >= DEMAND["high"]["cores"]
    if memory.get("pressure") == "critical":
        return "Memory is nearly full on this computer."
    if (memory.get("swapouts_per_minute") or 0) > FAST_SWAP:
        return "This computer is swapping memory to disk."
    disks = [d.get("free_bytes") for d in snapshot.get("disk") or [] if isinstance(d.get("free_bytes"), int)]
    if disks and min(disks) < MIN_DISK_GB * 1024 ** 3:
        return f"Less than {MIN_DISK_GB} GB of disk is free on this computer."
    if heavy and memory.get("pressure") == "warning":
        return "Memory is under pressure on this computer, so heavy work waits."
    if heavy and snapshot.get("thermal") == "throttled":
        return "This computer is slowed down by heat, so heavy work waits."
    taken = {r for lease in held for r in lease.get("exclusive") or []}
    if clash := sorted(set(request.get("exclusive") or []) & taken):
        holder = next(lease for lease in held if clash[0] in (lease.get("exclusive") or []))
        return f"{clash[0].split(':')[0].replace('_', ' ').capitalize()} is in use by {holder.get('label') or 'other work'}."
    cores = hardware.get("cores")
    if cores and sum(lease.get("cores", 0) for lease in held) + request.get("cores", 0) > cores:
        return f"All {cores} cores are taken by work already running."
    total = hardware.get("memory_bytes")
    if total and (sum(lease.get("memory_gb", 0) for lease in held) + request.get("memory_gb", 0)) * 1024 ** 3 > total * MEMORY_SHARE:
        return "The memory this work needs is taken by work already running."
    return ""


def reserve(kind: str, request: dict[str, Any], *, label: str = "", force: bool = False, pid: int | None = None,
            snapshot: dict[str, Any] | None = None, base: Path | None = None, now: float | None = None,
            remote: str = "") -> tuple[dict[str, Any] | None, str]:
    """(lease, "") when granted, (None, reason) when refused. `remote` names the computer asking over SSH: its lease
    has no local process and lasts only while that computer renews it."""
    now = time.time() if now is None else now
    state = None if force else _state(snapshot)
    with _ledger(base or home()) as data:
        _prune(data["leases"], now)
        reason = "" if force else (role_refusal(role(base), state) if remote else "") \
            or refusal(request, list(data["leases"].values()), state)
        if reason:
            return None, reason
        lease = {"id": secrets.token_hex(8), "kind": kind, "label": label, "pid": None if remote else (pid or os.getpid()),
                 "remote": remote,
                 "cores": request.get("cores", 0), "memory_gb": request.get("memory_gb", 0.0),
                 "exclusive": list(request.get("exclusive") or []), "created": now, "expires_at": now + LIFETIME}
        data["leases"][lease["id"]] = lease
        return lease, ""


def renew(lease_id: str, *, base: Path | None = None, now: float | None = None) -> bool:
    now = time.time() if now is None else now
    with _ledger(base or home()) as data:
        lease = data["leases"].get(lease_id)
        if not isinstance(lease, dict):
            return False
        lease["expires_at"] = now + LIFETIME
        return True


def release(lease_id: str, *, base: Path | None = None) -> None:
    with _ledger(base or home()) as data:
        data["leases"].pop(lease_id, None)


def active(*, base: Path | None = None, now: float | None = None) -> list[dict[str, Any]]:
    with _ledger(base or home()) as data:
        _prune(data["leases"], time.time() if now is None else now)
        return list(data["leases"].values())


@contextlib.contextmanager
def holding(lease: dict[str, Any] | None, *, base: Path | None = None) -> Iterator[dict[str, Any] | None]:
    """Keep `lease` renewed while the block runs, and release it after, however the block ends."""
    if lease is None:
        yield None
        return
    stop = threading.Event()

    def keep() -> None:
        while not stop.wait(RENEW_EVERY):
            try:
                renew(lease["id"], base=base)
            except OSError:
                pass
    thread = threading.Thread(target=keep, name="admission-renew", daemon=True)
    thread.start()
    try:
        yield lease
    finally:
        stop.set()
        try:
            release(lease["id"], base=base)
        except OSError:
            pass
