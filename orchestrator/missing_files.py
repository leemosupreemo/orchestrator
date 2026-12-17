"""Looking on this computer for the files and folders a job is said to lack (required_resources).

"It isn't here" is about the computer it was said on. A plan made on one Mac keeps saying it on another that has the file, and a file
git ignores that was found on the first isn't on the second. So it is looked at again wherever the job is now, with no AI:

- `look`: a path inside the project that the plan itself says is absent, and is here, counts as found. One found only on the computer the
  job came from no longer does.
- `elsewhere_here`: a path outside the project that the project's docs name for it, and is here. Nothing uses it until the person says
  so: that is what allows its folder (local_references)."""
from __future__ import annotations

import re
import subprocess
import time
from collections import Counter
from pathlib import Path
from typing import Any

from orchestrator import local_references, plan_notes, required_resources
from orchestrator.required_resources import ADDABLE, FILE, FOLDER, FOUND, LACKS, words

_OUTSIDE = re.compile(r"(?:--([\w-]+)[ =]+)?[\"'`]?((?:~|/(?:Users|Volumes|home|opt|srv|mnt|data|private|tmp))/[^\s`\"'<>|*]+)")
_INSIDE = re.compile(r"(?<![\w/~-])(\.?[\w-][\w.+-]*(?:/[\w.+-]+)+)")
DOCS_EVERY = 300.0
_docs: dict[str, tuple[float, list[str]]] = {}


def _git(root: Path, *args: str) -> str:
    try:
        done = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, timeout=20, errors="replace")
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return done.stdout if done.returncode == 0 else ""


def _clean(path: str) -> str:
    return path.rstrip(".,;:)]}")


def _fits(entry: dict[str, Any], path: Path) -> bool:
    return path.is_dir() if entry["kind"] == FOLDER else path.is_file() if entry["kind"] == FILE else False


def _said_absent(job: dict[str, Any], entry: dict[str, Any]) -> list[str]:
    """The project paths the plan says this entry isn't at: in a note about it, the clause that names one path and says it is missing."""
    plan = job.get("plan") if isinstance(job.get("plan"), dict) else {}
    own, out = words(entry["name"]), []
    for note in plan_notes.read(plan.get("assumptions"), plan.get("limitations"), labels=plan.get("note_labels")):
        if not own or not own <= words(note["text"]):
            continue
        for clause in re.split(r"[;()]|\.\s|, (?:and|so|but) ", note["text"]):
            named = {_clean(p) for p in _INSIDE.findall(clause)}
            if len(named) == 1 and LACKS.search(clause):
                out += named
    return out


def look(job: dict[str, Any], root: Path) -> list[str]:
    """Bring what the job lacks in line with this computer. Call in the job's locked update. Returns the names of what is here after all.
    A path is taken up once on each computer: an AI or a person who then says it isn't what was meant has the last word."""
    here = local_references.this_computer()
    for entry in required_resources.recorded(job):
        said = entry.get("checked") if isinstance(entry.get("checked"), dict) else {}
        path = str(said.get("path") or "")
        if job.get("imported_from_machine") and entry["kind"] in ADDABLE and said.get("state") == FOUND and path and not said.get("references") \
                and not required_resources._inside(root.resolve(), path) and not (Path(path).is_absolute() or _git(root, "log", "--all", "-1", "--format=%h", "--", path)):
            for stale in ("checked", "plan_lacked", "seen_here"):
                entry.pop(stale, None)
    found = []
    for entry in required_resources.still_open(job, root):
        if entry["kind"] not in ADDABLE:
            continue
        for path in _said_absent(job, entry):
            seen = {"computer": here, "path": path}
            # What git has is the same on every computer, so it can't be what was missing on one
            if entry.get("seen_here") == seen or not _fits(entry, root / path) or _git(root, "ls-files", "--", path).strip():
                continue
            if required_resources.conclude(job, entry["id"], {"found": True, "path": path, "note": f"The plan says {path} is absent, but it's on {here}."}, root) == FOUND:
                next(n for n in required_resources.recorded(job) if n["id"] == entry["id"])["seen_here"] = seen
                found.append(entry["name"])
                break
    return found


def _doc_lines(root: Path) -> list[str]:
    at, lines = _docs.get(str(root), (0.0, []))
    if time.time() - at > DOCS_EVERY:
        lines = _git(root, "grep", "-hIE", r"(~|/(Users|Volumes|home|opt|srv|mnt|data|private|tmp))/", "--", "*.md").splitlines()
        _docs[str(root)] = (time.time(), lines)
    return lines


def elsewhere_here(entry: dict[str, Any], root: Path) -> dict[str, Any] | None:
    """Where the project's docs say this is, outside the project, when it is on this computer: {path, folder, allow}. `allow` is the folder
    the person would let jobs use, "" when it is allowed already. One that could never be allowed isn't offered."""
    own = words(entry["name"])
    if entry["kind"] not in ADDABLE or not own:
        return None
    project, named = root.resolve(), Counter()
    for line in _doc_lines(root):
        for flag, path in _OUTSIDE.findall(line):
            below = re.sub(r"^(?:~|/(?:Users|home)/[^/]+)/", "", _clean(path))
            if own <= words(f"{flag} {below}"):
                named[_clean(path)] += 1
    for path, _ in sorted(named.items(), key=lambda x: (-x[1], len(x[0]))):
        try:
            target = local_references._resolved(path)
            if not _fits(entry, target) or local_references._overlap(target, project):
                continue
            try:
                local_references.usable(str(target))
                allow = ""
            except local_references.LocalReferenceError:
                allow = str(local_references.allowable(str(target if target.is_dir() else target.parent)))
        except (local_references.LocalReferenceError, OSError):
            continue
        return {"path": str(target), "folder": target.is_dir(), "allow": allow}
    return None
