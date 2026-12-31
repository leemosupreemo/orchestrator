"""Immutable source snapshots for verification on project-authorized workers."""
from __future__ import annotations

import logging
import os
import re
import subprocess
import tempfile
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from uuid import uuid4

LOG = logging.getLogger(__name__)
REF_PREFIX = "refs/orchestrator/verification/"
# A published candidate ref: <created-at unix seconds>-<random id>. Older ones are just the random id. No computer name:
# anyone who can read the repository can see these refs.
REF_NAME = re.compile(r"(?:(?P<created>\d{10})-)?(?P<id>[0-9a-f]{32})")
STALE_AFTER = 24 * 3600  # longer than any check can run (its timeout and retries), so only leftovers are swept


class CandidateError(RuntimeError):
    """The exact candidate could not be prepared or made available."""


@dataclass(frozen=True)
class Candidate:
    commit: str
    tree: str


def _git(root: Path, *args: str, overrides: dict[str, str] | None = None,
         input_text: str | None = None, timeout: int = 120) -> str:
    env = {**os.environ, **(overrides or {}), "GIT_TERMINAL_PROMPT": "0"}
    try:
        result = subprocess.run(
            ["git", "-C", str(root), *args], env=env, capture_output=True, text=True,
            encoding="utf-8", errors="surrogateescape", timeout=timeout, check=True, input=input_text,
        )
    except subprocess.CalledProcessError as exc:
        raise CandidateError(f"git {args[0]} failed: {exc.stderr.strip()}") from exc
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CandidateError(f"git {args[0]} could not finish: {exc}") from exc
    return result.stdout


def _object_id(value: str) -> bool:
    return re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", value) is not None


def create(root: Path, base_commit: str, job_paths: Iterable[str]) -> Candidate:
    """Snapshot explicitly owned worktree paths on top of a pinned job HEAD."""
    if not _object_id(base_commit) or _git(root, "rev-parse", "HEAD").strip() != base_commit:
        raise CandidateError("Candidate base must be the current job HEAD.")
    paths = sorted(set(job_paths))
    for path in paths:
        parsed = PurePosixPath(path)
        if parsed.is_absolute() or not parsed.parts or ".." in parsed.parts or "\0" in path:
            raise CandidateError(f"Invalid candidate path: {path!r}")
        if (root / path).is_dir() and not (root / path).is_symlink():
            raise CandidateError(f"Candidate path must name a file: {path!r}")
    base_tree = _git(root, "rev-parse", f"{base_commit}^{{tree}}").strip()
    if not paths:
        return Candidate(base_commit, base_tree)
    with tempfile.TemporaryDirectory(prefix="orchestrator-verification-index-") as directory:
        env = {"GIT_INDEX_FILE": str(Path(directory) / "index"), "GIT_LITERAL_PATHSPECS": "1"}
        _git(root, "read-tree", base_commit, overrides=env)
        _git(root, "add", "-A", "--pathspec-from-file=-", "--pathspec-file-nul",
             overrides=env, input_text="\0".join(paths) + "\0")
        tree = _git(root, "write-tree", overrides=env).strip()
    if _git(root, "rev-parse", "HEAD").strip() != base_commit:
        raise CandidateError("Job HEAD moved while preparing verification.")
    if tree == base_tree:
        return Candidate(base_commit, base_tree)
    commit = _git(root, "commit-tree", tree, "-p", base_commit, "-m", "Orchestrator verification candidate").strip()
    return Candidate(commit, tree)


def local_tree(root: Path) -> str:
    """Fingerprint uncommitted test inputs without staging, publishing or keeping their contents in Git.

    Orchestrator's own files count as committed: it writes to them as it works, so a commit whose tests just passed would never
    match what was tested. The settings that decide the checks are compared separately (verification_requirements)."""
    objects = _git(root, "rev-parse", "--path-format=absolute", "--git-path", "objects").strip()
    with tempfile.TemporaryDirectory() as folder:
        env = {"GIT_INDEX_FILE": str(Path(folder) / "index"), "GIT_OBJECT_DIRECTORY": folder,
               "GIT_ALTERNATE_OBJECT_DIRECTORIES": objects}
        _git(root, "read-tree", "HEAD", overrides=env)
        _git(root, "add", "-A", "--", ".", ":(exclude).orchestrator", overrides=env)
        return _git(root, "write-tree", overrides=env).strip()


def worktree_candidate(root: Path, *, job_owned: bool = False) -> Candidate:
    """Snapshot a clean checkout or a checkout known to contain only job edits."""
    head = _git(root, "rev-parse", "HEAD").strip()
    status = _git(root, "status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all")
    if status and not job_owned:
        raise CandidateError("Uncommitted changes in a shared checkout cannot be attributed to this job.")
    entries = status.split("\0")[:-1]
    if any("U" in entry[:2] or entry[:2] in ("AA", "DD") for entry in entries):
        raise CandidateError("The verification checkout contains unresolved merges.")
    return create(root, head, [entry[3:] for entry in entries])


def _cleanup(root: Path, *args: str) -> None:
    try:
        _git(root, *args)
    except CandidateError as exc:
        LOG.warning("Could not clean up verification candidate state: %s", exc)


RESULT_PREFIX = "refs/orchestrator/result/"  # a helper's finished task (scripts/task_worker.py): <created>-<attempt>


def sweep(root: Path, remote: str, now: float | None = None, prefix: str = REF_PREFIX) -> list[str]:
    """Delete candidate refs left on the remote by a run that never got to delete its own: a computer stopped, killed,
    asleep or gone mid-check. Only dated refs older than STALE_AFTER go, each deleted only if it still points where it
    did when listed. Refs in the old undated format are left alone. Returns the refs deleted; never raises."""
    import time
    now = time.time() if now is None else now
    try:
        listing = _git(root, "ls-remote", "--refs", "--", remote, prefix + "*", timeout=60)
    except CandidateError as exc:
        LOG.warning("Could not list verification candidate refs: %s", exc)
        return []
    gone = []
    for line in listing.splitlines():
        sha, _, ref = line.partition("\t")
        found = REF_NAME.fullmatch(ref[len(prefix):]) if ref.startswith(prefix) else None
        if not found or not found.group("created") or not _object_id(sha) or now - int(found.group("created")) < STALE_AFTER:
            continue
        try:
            _git(root, "push", f"--force-with-lease={ref}:{sha}", "--", remote, f":{ref}", timeout=60)
            gone.append(ref)
        except CandidateError as exc:
            LOG.warning("Could not delete stale verification candidate ref %s: %s", ref, exc)
    return gone


@contextmanager
def _deleted_on_stop() -> Iterator[None]:
    """Turn a stop request (SIGTERM: Stop on a job, a service restart) into a normal exit while a ref is published, so
    the `finally` below deletes it. Ctrl-C already does. A hard kill or power loss can't be caught: `sweep` covers it."""
    import signal
    import threading
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def stop(signum, frame):
        raise SystemExit(128 + signum)
    previous = signal.signal(signal.SIGTERM, stop)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


@contextmanager
def publish(root: Path, remote: str, candidate: Candidate) -> Iterator[str]:
    """Publish a unique, temporary project Git ref and delete only our value. Leftovers from earlier runs that couldn't
    delete theirs are swept first."""
    import time
    if not _object_id(candidate.commit) or not _object_id(candidate.tree):
        raise CandidateError("Invalid verification candidate object ID.")
    sweep(root, remote)
    sweep(root, remote, prefix=RESULT_PREFIX)
    ref = REF_PREFIX + f"{int(time.time())}-{uuid4().hex}"
    with _deleted_on_stop():
        try:
            _git(root, "push", f"--force-with-lease={ref}:", "--", remote, f"{candidate.commit}:{ref}")
            yield ref
        finally:
            _cleanup(root, "push", f"--force-with-lease={ref}:{candidate.commit}", "--", remote, f":{ref}")


def _fetch_verified(root: Path, remote: str, ref: str, candidate: Candidate, fetch_ref: str) -> str:
    """Fetch `ref` into `fetch_ref` and check it is exactly the advertised candidate. Returns the commit."""
    if not ref.startswith(REF_PREFIX) or not REF_NAME.fullmatch(ref[len(REF_PREFIX):]):
        raise CandidateError("Invalid verification candidate ref.")
    _git(root, "fetch", "--no-tags", "--no-write-fetch-head", "--", remote, f"{ref}:{fetch_ref}")
    commit = _git(root, "rev-parse", f"{fetch_ref}^{{commit}}").strip()
    tree = _git(root, "rev-parse", f"{commit}^{{tree}}").strip()
    if Candidate(commit, tree) != candidate:
        raise CandidateError("Fetched verification revision does not match the candidate.")
    return commit


def _submodules(workspace: Path) -> None:
    """Check out the candidate's submodules at exactly the commits its (already verified) tree records, and refuse the
    checkout if any doesn't end up there. A kept copy keeps them, so only its first check clones them."""
    if not any(row.startswith("160000 ") for row in _git(workspace, "ls-tree", "-r", "HEAD").splitlines()):
        return
    _git(workspace, "submodule", "sync", "--recursive")
    _git(workspace, "submodule", "update", "--init", "--recursive", "--force",
         overrides={"GIT_TERMINAL_PROMPT": "0", "GIT_LFS_SKIP_SMUDGE": "1"}, timeout=1800)  # a first clone can be large
    status = _git(workspace, "submodule", "status", "--recursive").splitlines()
    if any(line[:1] in ("-", "+", "U") for line in status if line.strip()):
        raise CandidateError("A submodule isn't at the commit the candidate records.")


def _remove_worktree(root: Path, destination: Path) -> None:
    """Git won't remove a worktree with submodules in it, so delete it and let git forget it."""
    import shutil
    _cleanup(root, "worktree", "remove", "--force", "--", str(destination))
    if destination.exists():
        shutil.rmtree(destination, ignore_errors=True)
        _cleanup(root, "worktree", "prune")


def _refuse_lfs(destination: Path) -> None:
    paths = _git(destination, "ls-files", "-z")
    attributes = _git(destination, "check-attr", "-z", "--stdin", "filter", input_text=paths).split("\0")
    for path, _, value in zip(attributes[::3], attributes[1::3], attributes[2::3]):
        entry = destination / path
        if value == "lfs" and entry.is_file() and not entry.is_symlink():
            with entry.open("rb") as source:
                if source.readline(128).rstrip() == b"version https://git-lfs.github.com/spec/v1":
                    raise CandidateError("Verification checkout requires Git LFS materialization.")


@contextmanager
def checkout(root: Path, remote: str, ref: str, candidate: Candidate, destination: Path) -> Iterator[Path]:
    """Verify the advertised commit and tree before exposing a detached checkout."""
    if destination.exists() or destination.is_symlink():
        raise CandidateError("Verification checkout destination already exists.")
    fetch_ref = REF_PREFIX + uuid4().hex
    try:
        commit = _fetch_verified(root, remote, ref, candidate, fetch_ref)
        _git(root, "worktree", "add", "--detach", "--", str(destination), commit,
             overrides={"GIT_LFS_SKIP_SMUDGE": "1"})
        try:
            _refuse_lfs(destination)
            _submodules(destination)
            yield destination
        finally:
            _remove_worktree(root, destination)
    finally:
        _cleanup(root, "update-ref", "-d", fetch_ref)


@contextmanager
def checkout_into(root: Path, remote: str, ref: str, candidate: Candidate, workspace: Path) -> Iterator[Path]:
    """Like `checkout`, but in a copy kept between checks (workspaces.py): the copy is switched to exactly the candidate,
    files the candidate doesn't have are removed, and ignored build caches (obj, node_modules, Unity's Library) stay, so
    the next check builds incrementally. The copy is left in place afterwards."""
    fetch_ref = REF_PREFIX + uuid4().hex
    try:
        commit = _fetch_verified(root, remote, ref, candidate, fetch_ref)
        if not (workspace / ".git").exists():
            workspace.parent.mkdir(parents=True, exist_ok=True)
            _git(root, "worktree", "add", "--detach", "--force", "--", str(workspace), commit,
                 overrides={"GIT_LFS_SKIP_SMUDGE": "1"})
        else:
            _git(workspace, "checkout", "--force", "--detach", commit, overrides={"GIT_LFS_SKIP_SMUDGE": "1"})
            _git(workspace, "reset", "--hard", commit, overrides={"GIT_LFS_SKIP_SMUDGE": "1"})
        _git(workspace, "clean", "-fd")  # untracked files go; ignored caches stay
        if _git(workspace, "rev-parse", "HEAD^{tree}").strip() != candidate.tree:
            raise CandidateError("The kept copy doesn't match the candidate after switching.")
        _refuse_lfs(workspace)
        _submodules(workspace)
        yield workspace
    finally:
        _cleanup(root, "update-ref", "-d", fetch_ref)
