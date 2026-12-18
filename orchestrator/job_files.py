"""The files uploaded to a job, on whichever computer works on it.

A job's record travels between computers (job_sync.py) but names its uploads by path, so on another computer they were missing. Each
unfinished job's uploads now go with it through the same shared state and the same consent: the record says what they are
(`attached_files`: {path: {sha256, size}}) and the contents are stored once by that hash, `job-files/<sha256>`, however many jobs
use them. A computer brings in what its own jobs lack (`bring`), checks each file against its hash and never overwrites one.

They are never sent through a public repository, or a GitHub one that can't be confirmed private (`sendable`): whoever agreed to share
jobs there didn't agree to publish files. Only uploads are sent: not the project's own documents, and never a file or folder used where it is (local_references.py)."""
from __future__ import annotations

import hashlib
import re
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import Any

from orchestrator import new_job_form

FILES_DIR = "job-files/"
RUNTIME = ".orchestrator"


def place(runtime: Path, path: str, root: Path) -> Path:
    """Where a reference's file is. What Orchestrator keeps is in the project's runtime folder, also for work done in another copy
    of the project (a job's own worktree, a helper's copy), which doesn't have it."""
    given = Path(path)
    if given.is_absolute():
        return given
    return runtime.joinpath(*given.parts[1:]) if given.parts[:1] == (RUNTIME,) else root / given


def _upload(path: str) -> bool:
    """Whether a path is where a job's uploads are saved, written the way they are. Anything else is never read or written here."""
    parts = PurePosixPath(path).parts
    if not parts or "\\" in path or any(p == ".." or p.startswith(".") for p in parts[1:]) or str(PurePosixPath(path)) != path:
        return False
    try:
        new_job_form.upload_kind(parts[-1])
    except new_job_form.FormError:
        return False
    return (parts[:3] == (RUNTIME, "ui", "uploads") and len(parts) == 4) or (parts[:2] == (RUNTIME, "output") and parts[3:4] == ("references",) and len(parts) == 5)


def uploads(job: dict[str, Any]) -> list[str]:
    paths = [str(r.get("path") or "") for r in job.get("reference_artifacts") or [] if isinstance(r, dict)]
    return list(dict.fromkeys(p for p in paths if _upload(p)))


@lru_cache(maxsize=512)
def _digest(path: str, size: int, changed: int) -> str:
    with open(path, "rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def manifest(root: Path, job: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """What the job's uploads are: worked out from the files here, and as another computer said for those that aren't."""
    said = job.get("attached_files") if isinstance(job.get("attached_files"), dict) else {}
    found: dict[str, dict[str, Any]] = {}
    for path in uploads(job):
        file = root / path
        if file.is_file() and not file.is_symlink():
            stat = file.stat()
            found[path] = {"sha256": _digest(str(file), stat.st_size, stat.st_mtime_ns), "size": stat.st_size}
        elif isinstance(said.get(path), dict):
            found[path] = said[path]
    return found


def sendable(root: Path) -> bool:
    """Whether uploads may go through the project's repository. Asked as well as the jobs' own consent (state_ref.sharing)."""
    from orchestrator import state_ref
    from orchestrator.code_host import parse_remote
    url = state_ref.remote_url(root)
    remote = parse_remote(url) if url else None
    return bool(url) and (not remote or remote[0] != "github.com" or state_ref.is_public(root, url) is False)


def to_share(root: Path, shared: set[str], manifests: list[dict[str, dict[str, Any]]]) -> dict[str, bytes]:
    """The contents the shared state doesn't have yet, by the name they are stored under."""
    out: dict[str, bytes] = {}
    if not any((root / p).is_file() and f"{FILES_DIR}{a.get('sha256')}" not in shared for files in manifests for p, a in files.items()) or not sendable(root):
        return out
    for files in manifests:
        for path, about in files.items():
            name, file = f"{FILES_DIR}{about.get('sha256')}", root / path
            if name in shared or name in out or not file.is_file() or file.is_symlink() or file.stat().st_size > new_job_form.UPLOAD_LIMIT:
                continue
            content = file.read_bytes()
            if hashlib.sha256(content).hexdigest() == about.get("sha256"):  # changed while it was read: next round
                out[name] = content
    return out


def bring(root: Path, job: dict[str, Any], head: str | None) -> list[str]:
    """Bring in the job's uploads this computer doesn't have, from the shared state as fetched. Returns the paths brought."""
    from orchestrator import private_files, state_ref
    said = job.get("attached_files") if isinstance(job.get("attached_files"), dict) else {}
    brought = []
    for path in uploads(job):
        about, file = said.get(path), root / path
        digest = str(about.get("sha256") or "") if isinstance(about, dict) else ""
        if file.exists() or file.is_symlink() or not re.fullmatch(r"[0-9a-f]{64}", digest):
            continue
        if (root / RUNTIME).resolve() not in file.parent.resolve().parents:
            continue  # a link inside the runtime folder that leads outside it
        content = state_ref.read(root, head, FILES_DIR + digest)
        if content is None or len(content) > new_job_form.UPLOAD_LIMIT or hashlib.sha256(content).hexdigest() != digest:
            continue
        file.parent.mkdir(parents=True, exist_ok=True)
        private_files.write_bytes(file, content)
        brought.append(path)
    return brought


def missing(root: Path, job: dict[str, Any]) -> str:
    """Why the job can't start here for want of an upload, or ""."""
    lost = [p for p in uploads(job) if not (root / p).is_file()]
    if not lost:
        return ""
    ref = next(r for r in job["reference_artifacts"] if isinstance(r, dict) and r.get("path") == lost[0])
    name = str(ref.get("name") or re.sub(r"^\d{8}-\d{6}-[0-9a-f]{6}-", "", PurePosixPath(lost[0]).name))
    more = f" and {len(lost) - 1} more" if len(lost) > 1 else ""
    said = job.get("attached_files") if isinstance(job.get("attached_files"), dict) else {}
    origin = str(job.get("imported_from_machine") or "")
    way = "Replace it, or remove it, under References."
    if lost[0] in said and sendable(root):
        return f"{name}{more}, attached on {origin or 'another computer'}, hasn't arrived here yet. Keep Orchestrator open there until it has. Or: {way[0].lower()}{way[1:]}"
    return f"{name}{more} isn't on this computer{f'. It was attached on {origin}' if origin else ''}. {way}"
