"""Bringing a parallel wave's results into the project, one at a time.

Each task of a wave builds in a checkout of its own. What it changed is kept apart as a *result* (`collect`: each changed file's
new content, and which files it deleted) and nothing reaches the project folder until the controlling run takes it: `Integrator.offer`
checks one result and applies it, in the plan's order, on one thread. A result is refused when

- it changes a file another result of the wave already changed to something else (**overlap**: the task is left to run again on top
  of the other's work, instead of one silently overwriting the other),
- a file it changes was changed in the project folder by something other than this wave since the wave began (**workspace**), or
- the branch moved by something other than the wave's own commits since the wave began (**stale**: its changes were built on code
  that is no longer there).

Deleted files travel with the result like any other change (a task that removes or renames a file removes it here too). Results
from a task on this computer (`collect`) and from a helper computer (remote_tasks.stage_result) have the same shape and come through
this one gate. A path that points outside the project, into `.git`, or a link that points outside it is refused, never followed.

Nothing here starts a run or commits: the caller commits what was accepted and then calls `committed()`.
"""
from __future__ import annotations

import hashlib
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Callable

OVERLAP, WORKSPACE, STALE, UNSAFE = "overlap", "workspace", "stale", "unsafe"
DELETED = "deleted"  # what `dirty_file_hashes` calls a file that is gone


class UnsafeResult(ValueError):
    """A result that names a path or link that must not be followed: the task's result is refused whole."""


def safe_path(rel: str) -> str:
    """`rel` as a clean path below the project, or UnsafeResult: absolute, `..`, empty, or inside `.git`."""
    parts = PurePosixPath(str(rel).replace("\\", "/")).parts
    if not parts or PurePosixPath(rel).is_absolute() or ".." in parts or any(part.lower() == ".git" for part in parts) or "\0" in rel:
        raise UnsafeResult(f"The result names a path that is not inside the project: {rel!r}.")
    return "/".join(parts)


def safe_link(rel: str, target: str) -> str:
    """A symbolic link's `target` when it stays inside the project, else UnsafeResult."""
    if not target or os.path.isabs(target) or "\0" in target:
        raise UnsafeResult(f"{rel} is a link to {target!r}, which is outside the project.")
    resolved = os.path.normpath(os.path.join(os.path.dirname(rel), target))
    if resolved == ".." or resolved.startswith("../"):
        raise UnsafeResult(f"{rel} is a link to {target!r}, which is outside the project.")
    return target


def collect(checkout: Path, files: list[str], staging: Path) -> dict[str, Path | None]:
    """A task's changes as a result: each of `files` that exists in its `checkout` is copied under `staging` (safe to run from the
    task's own thread: the folder is the task's alone); each that no longer exists is recorded as deleted (None). A link is kept as
    a link (not as a copy of what it points at), a file keeps its permissions, and an unsafe path or link raises UnsafeResult."""
    changes: dict[str, Path | None] = {}
    for name in files:
        rel = safe_path(name)
        src = checkout / rel
        dst = staging / rel
        if src.is_symlink():
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.unlink(missing_ok=True)
            os.symlink(safe_link(rel, os.readlink(src)), dst)
            changes[rel] = dst
        elif src.is_file():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            changes[rel] = dst
        elif not src.exists():
            changes[rel] = None
    return changes


def _digest(path: Path | None) -> str:
    if path is None:
        return DELETED
    if path.is_symlink():
        return "link:" + os.readlink(path)
    return hashlib.sha256(path.read_bytes()).hexdigest() + ("x" if os.access(path, os.X_OK) else "")  # a change of mode is a change


@dataclass
class Offer:
    accepted: bool
    kind: str = ""  # OVERLAP, WORKSPACE, STALE or UNSAFE when refused
    reason: str = ""
    paths: list[str] = field(default_factory=list)  # the files a refusal is about


class Integrator:
    """Takes a wave's results one at a time. `head` says the branch's current commit and `dirty` the project folder's changed files
    with a hash of each (`dirty_file_hashes`); `before` is `dirty` as the wave began."""

    def __init__(self, root: Path, head: Callable[[], str], dirty: Callable[[], dict[str, str]], before: dict[str, str]):
        self.root, self.head, self.dirty, self.before = Path(root), head, dirty, dict(before)
        self.expected_head = head()
        self.claimed: dict[str, str] = {}  # file -> what this wave put there (a hash, or "deleted")
        self.owner: dict[str, int] = {}  # file -> the task that put it there

    def committed(self) -> None:
        """The wave's own commit moved the branch: that is the new head to expect."""
        self.expected_head = self.head()

    def offer(self, number: int, changes: dict[str, Path | None]) -> Offer:
        """Check task `number`'s result and, when it is clean, put its changes in the project folder. Nothing is applied when it is refused."""
        try:
            root = self.root.resolve()
            for rel, src in changes.items():
                safe_path(rel)
                if src is not None and src.is_symlink():
                    safe_link(rel, os.readlink(src))
                landing = (self.root / rel).parent.resolve()  # a folder of the project that is a link must not lead outside it
                if landing != root and root not in landing.parents:
                    raise UnsafeResult(f"{rel} would be written outside the project, through a linked folder.")
        except UnsafeResult as exc:
            return Offer(False, UNSAFE, f"Task {number}'s result was refused: {exc}", sorted(changes))
        if self.head() != self.expected_head:
            return Offer(False, STALE, f"The branch moved while task {number} was building, so its changes were made on code that is no longer there.")
        clash = sorted(rel for rel, src in changes.items() if rel in self.claimed and self.claimed[rel] != _digest(src))
        if clash:
            return Offer(False, OVERLAP, f"Task {number} changed {clash[0]}, which task {self.owner[clash[0]]} also changed.", clash)
        now = self.dirty()
        moved = sorted(rel for rel in changes if rel not in self.claimed and now.get(rel) != self.before.get(rel))
        if moved:
            return Offer(False, WORKSPACE, f"{moved[0]} was changed in the project while task {number} was building.", moved)
        for rel, src in changes.items():
            if rel in self.claimed:
                continue  # the same change another task already made
            dst = self.root / rel
            if src is None:
                dst.unlink(missing_ok=True)
            elif src.is_symlink():
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.unlink(missing_ok=True)
                os.symlink(os.readlink(src), dst)
            else:
                dst.parent.mkdir(parents=True, exist_ok=True)
                if dst.is_symlink():
                    dst.unlink()  # replace the link, never write through it
                shutil.copy2(src, dst)
            self.claimed[rel] = _digest(src)
            self.owner[rel] = number
        return Offer(True)
