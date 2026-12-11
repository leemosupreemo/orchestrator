"""Bringing a parallel wave's results into the project, one at a time.

Each task of a wave builds in a checkout of its own. What it changed is kept apart as a *result* (`collect`: each changed file's
new content, and which files it deleted) and nothing reaches the project folder until the controlling run takes it: `Integrator.offer`
checks one result and applies it, in the plan's order, on one thread. A result is refused when

- it changes a file another result of the wave already changed to something else (**overlap**: the task is left to run again on top
  of the other's work, instead of one silently overwriting the other),
- a file it changes was changed in the project folder by something other than this wave since the wave began (**workspace**), or
- the branch moved by something other than the wave's own commits since the wave began (**stale**: its changes were built on code
  that is no longer there).

Deleted files travel with the result like any other change (a task that removes or renames a file removes it here too).

Nothing here starts a run or commits: the caller commits what was accepted and then calls `committed()`.
"""
from __future__ import annotations

import hashlib
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

OVERLAP, WORKSPACE, STALE = "overlap", "workspace", "stale"
DELETED = "deleted"  # what `dirty_file_hashes` calls a file that is gone


def collect(checkout: Path, files: list[str], staging: Path) -> dict[str, Path | None]:
    """A task's changes as a result: each of `files` that exists in its `checkout` is copied under `staging` (safe to run from the
    task's own thread: the folder is the task's alone); each that no longer exists is recorded as deleted (None)."""
    changes: dict[str, Path | None] = {}
    for rel in files:
        src = checkout / rel
        if src.is_file():
            dst = staging / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            changes[rel] = dst
        elif not src.exists() and not src.is_symlink():
            changes[rel] = None
    return changes


def _digest(path: Path | None) -> str:
    return DELETED if path is None else hashlib.sha256(path.read_bytes()).hexdigest()


@dataclass
class Offer:
    accepted: bool
    kind: str = ""  # OVERLAP, WORKSPACE or STALE when refused
    reason: str = ""
    paths: list[str] = field(default_factory=list)  # the files a refusal is about


class Integrator:
    """Takes a wave's results one at a time. `head` says the branch's current commit and `dirty` the project folder's changed files
    with a hash of each (`dirty_file_hashes`); `before` is `dirty` as the wave began, and `applied_elsewhere` the files a result
    already put in the project folder by another route (a task that ran on a helper computer)."""

    def __init__(self, root: Path, head: Callable[[], str], dirty: Callable[[], dict[str, str]], before: dict[str, str],
                 applied_elsewhere: set[str] | None = None):
        self.root, self.head, self.dirty, self.before = Path(root), head, dirty, dict(before)
        self.expected_head = head()
        self.elsewhere = set(applied_elsewhere or ())
        self.claimed: dict[str, str] = {}  # file -> what this wave put there (a hash, or "deleted")
        self.owner: dict[str, int] = {}  # file -> the task that put it there

    def committed(self) -> None:
        """The wave's own commit moved the branch: that is the new head to expect."""
        self.expected_head = self.head()

    def offer(self, number: int, changes: dict[str, Path | None]) -> Offer:
        """Check task `number`'s result and, when it is clean, put its changes in the project folder. Nothing is applied when it is refused."""
        if self.head() != self.expected_head:
            return Offer(False, STALE, f"The branch moved while task {number} was building, so its changes were made on code that is no longer there.")
        clash = sorted(rel for rel, src in changes.items() if rel in self.claimed and self.claimed[rel] != _digest(src))
        if clash:
            return Offer(False, OVERLAP, f"Task {number} changed {clash[0]}, which task {self.owner[clash[0]]} also changed.", clash)
        now = self.dirty()
        moved = sorted(rel for rel in changes if rel not in self.claimed and rel not in self.elsewhere and now.get(rel) != self.before.get(rel))
        if moved:
            return Offer(False, WORKSPACE, f"{moved[0]} was changed in the project while task {number} was building.", moved)
        for rel, src in changes.items():
            if rel in self.claimed:
                continue  # the same change another task already made
            dst = self.root / rel
            if src is None:
                dst.unlink(missing_ok=True)
            else:
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
            self.claimed[rel] = _digest(src)
            self.owner[rel] = number
        return Offer(True)
