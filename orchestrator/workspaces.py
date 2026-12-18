"""Copies of a project kept on a helper between checks, so their build caches stay warm (compute placement design,
"Workspaces").

Each project (by repository identity) gets up to MAX_SLOTS copies under `~/.orchestrator/workspaces/<project>/<n>`. A
check leases one copy exclusively for as long as it runs (an flock, so a crash frees it at once), switches it to exactly
the code being checked (verification_candidate.checkout_into) and leaves it in place afterwards: untracked files are
removed between checks, ignored caches (obj, node_modules, Unity's Library) are kept. When every copy is busy the check
uses a throwaway checkout, as before. Copies unused for UNUSED_DAYS, or all of them when disk runs short, are removed
(`prune`), never one that's leased.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Iterator

MAX_SLOTS = 1           # start with one copy per project per helper; add more only when checks wait for it
UNUSED_DAYS = 14
MIN_FREE_GB = 15


def home(base: Path | None = None) -> Path:
    if base is not None:
        return base
    from orchestrator.project_config import user_state_dir
    return user_state_dir() / "workspaces"


KINDS = {"check": "", "task": "-tasks"}  # tasks get their own copies, so a running task and a check never share one


def project_dir(repository: str, base: Path | None = None, kind: str = "check") -> Path:
    if not repository or not repository.isalnum() or kind not in KINDS:
        raise ValueError("A project's repository identity is needed for its copies.")
    return home(base) / (repository[:16] + KINDS[kind])


@contextlib.contextmanager
def lease(repository: str, base: Path | None = None, slots: int = MAX_SLOTS, kind: str = "check") -> Iterator[Path | None]:
    """A copy of the project for this check (or task) alone, or None when every copy is busy (use a throwaway checkout)."""
    folder = project_dir(repository, base, kind)
    folder.mkdir(parents=True, exist_ok=True)
    for slot in range(slots):
        handle = open(folder / f"{slot}.lock", "a+")
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            continue
        try:
            yield folder / str(slot)
            (folder / f"{slot}.json").write_text(json.dumps({"last_used": time.time()}), encoding="utf-8")
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
            handle.close()
        return
    yield None


def _leased(lock: Path) -> bool:
    try:
        with open(lock, "a+") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(handle, fcntl.LOCK_UN)
        return False
    except OSError:
        return True


def prune(root: Path, base: Path | None = None, now: float | None = None, free_gb: float | None = None) -> list[Path]:
    """Remove copies unused for UNUSED_DAYS, or every unleased copy when disk is below MIN_FREE_GB. `root` is the
    helper's own checkout, which the copies are git worktrees of. Returns what was removed."""
    now = time.time() if now is None else now
    base_dir = home(base)
    if free_gb is None:
        free_gb = shutil.disk_usage(base_dir if base_dir.exists() else Path.home()).free / 1024 ** 3
    removed = []
    for meta in sorted(base_dir.glob("*/*.json")):
        copy, lock = meta.with_suffix(""), meta.with_suffix(".lock")
        try:
            used = float(json.loads(meta.read_text(encoding="utf-8")).get("last_used") or 0)
        except (OSError, ValueError):
            used = 0.0
        if (now - used < UNUSED_DAYS * 86400 and free_gb >= MIN_FREE_GB) or _leased(lock):
            continue
        subprocess.run(["git", "worktree", "remove", "--force", "--", str(copy)], cwd=root, capture_output=True, check=False)
        shutil.rmtree(copy, ignore_errors=True)  # a copy with submodules isn't removed by git itself
        subprocess.run(["git", "worktree", "prune"], cwd=root, capture_output=True, check=False)
        meta.unlink(missing_ok=True)
        removed.append(copy)
    return removed


def state(repository: str, base: Path | None = None) -> list[dict[str, Any]]:
    """The copies kept for a project: where, when last used, and whether one is in use now."""
    folder = home(base) / repository[:16] if repository else None
    if folder is None or not folder.is_dir():
        return []
    found = []
    for meta in sorted(folder.glob("*.json")):
        try:
            used = float(json.loads(meta.read_text(encoding="utf-8")).get("last_used") or 0)
        except (OSError, ValueError):
            used = 0.0
        found.append({"path": str(meta.with_suffix("")), "last_used": used, "in_use": _leased(meta.with_suffix(".lock"))})
    return found
