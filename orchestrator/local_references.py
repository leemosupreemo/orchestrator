"""Files and folders used where they are on a computer, never uploaded (references.py holds the records).

Only folders the owner allowed on this computer (`~/.orchestrator/reference_folders.json`, none to begin with) can be browsed or used.
Every path is resolved first, so a symlink can't lead outside them, and it is checked again each time it is used.

A local reference has `locations` ([{computer, path}]) instead of a path or address: where it is on each computer that has it. Work that
needs one only starts on a computer that has it (`missing`). AI tools can read it but can't change it: the operating system refuses
the write (`named_in`, used by scripts/llm.py). That stops changes; it doesn't stop a tool sending what it reads to its provider."""
from __future__ import annotations

import json
import os
import re
import shlex
import sys
import tempfile
from pathlib import Path
from typing import Any, Iterable

SHOWN = 500
_CODEX_AUTO = ("--approve-for-me", "--full-auto")
_PRIVATE = (".ssh", ".orchestrator", ".aws", ".gnupg", ".config", ".claude", ".codex", "Library")  # and any hidden folder


class LocalReferenceError(ValueError):
    pass


def _file() -> Path:
    from orchestrator.project_config import user_state_dir
    return user_state_dir() / "reference_folders.json"


def this_computer() -> str:
    from orchestrator.step_timings import computer
    return computer()


def folders() -> list[str]:
    try:
        saved = json.loads(_file().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    return [p for p in saved.get("folders") or [] if isinstance(p, str)]


def _resolved(path: str) -> Path:
    given = Path(str(path or "").strip()).expanduser()
    if not given.is_absolute():
        raise LocalReferenceError("Give the folder's full path, starting with /.")
    try:
        target = given.resolve(strict=True)
    except (OSError, RuntimeError):
        raise LocalReferenceError("There's nothing at that path on this computer.") from None
    if sys.platform != "darwin":
        return target
    # macOS ignores case and has second names for some folders (/System/Volumes/Data/Users): ask it for the one true path.
    import fcntl
    try:
        fd = os.open(target, os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        raise LocalReferenceError("This computer can't read that.") from None
    try:
        return Path(os.fsdecode(fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).split(b"\0", 1)[0]))
    except OSError:
        raise LocalReferenceError("This computer can't read that.") from None
    finally:
        os.close(fd)


def allowable(path: str) -> Path:
    """The real folder at `path`, when it may be allowed: not a whole disk or home folder, or one that holds keys or settings."""
    target, home = _resolved(path), Path.home().resolve()
    if not target.is_dir():
        raise LocalReferenceError("Choose a folder.")
    if target == home or target in home.parents or len(target.parts) < 3:
        raise LocalReferenceError("That covers too much of this computer. Choose a folder inside it.")
    if target.parent == home.parent:  # someone else's home folder
        raise LocalReferenceError("That covers too much of this computer. Choose a folder inside it.")
    private = [home / name for name in _PRIVATE] + [_file().parent]
    if _hidden(target) or any(_overlap(p, target) for q in private for p in (q, q.resolve())):
        raise LocalReferenceError("That folder can hold keys or private settings, so it can't be used.")
    return target


def allow(path: str) -> str:
    """Let references use this folder."""
    from orchestrator import private_files
    target = allowable(path)
    _file().parent.mkdir(parents=True, exist_ok=True)
    private_files.update_json(_file(), lambda now: {**now, "folders": list(dict.fromkeys([*(now.get("folders") or []), str(target)]))})
    return str(target)


def disallow(path: str) -> None:
    from orchestrator import private_files
    if _file().is_file():
        private_files.update_json(_file(), lambda now: {**now, "folders": [p for p in now.get("folders") or [] if p != path]})


def _hidden(path: Path) -> bool:
    """Hidden files and folders hold keys and settings (.env, .ssh, a project's .orchestrator)."""
    return any(part.startswith(".") for part in path.parts)


def usable(path: str) -> Path:
    """The real path behind `path`, when it is in an allowed folder, isn't hidden, and can be read now."""
    target = _resolved(path)
    if not any(target == Path(f) or Path(f) in target.parents for f in folders()):
        raise LocalReferenceError("That isn't in a folder allowed on this computer.")
    if _hidden(target):
        raise LocalReferenceError("Hidden files and folders can hold keys or private settings, so they can't be used.")
    if not os.access(target, os.R_OK | (os.X_OK if target.is_dir() else 0)):
        raise LocalReferenceError("This computer can't read that.")
    return target


def browse(path: str = "") -> dict[str, Any]:
    """The allowed folders, or what is directly in one. Nothing is opened, counted or followed further down."""
    if not path:
        rows = [{"name": Path(f).name, "path": f, "folder": True, "missing": not Path(f).is_dir()} for f in folders()]
        return {"computer": this_computer(), "path": "", "parent": None, "entries": rows, "more": False}
    here = usable(path)
    if not here.is_dir():
        raise LocalReferenceError("Choose a folder.")
    rows = []
    for item in here.iterdir():
        if item.name.startswith("."):
            continue
        try:
            real = usable(str(item))
        except LocalReferenceError:
            continue  # a link that leads outside, or something unreadable
        rows.append({"name": item.name, "path": str(real), "folder": real.is_dir()})
    rows.sort(key=lambda r: (not r["folder"], r["name"].lower()))
    parent = "" if str(here) in folders() else str(here.parent)
    return {"computer": this_computer(), "path": str(here), "parent": parent, "entries": rows[:SHOWN], "more": len(rows) > SHOWN}


def _overlap(a: Path, b: Path) -> bool:
    return a == b or a in b.parents or b in a.parents


def record(given: Any, project: Path) -> dict[str, Any]:
    """A reference to what the dialog chose: {computer, path, folder}. On this computer it is checked now; on another it was checked
    there while choosing, and is checked there again before work uses it."""
    if not isinstance(given, dict) or not isinstance(given.get("path"), str):
        raise LocalReferenceError("Choose a file or folder.")
    computer, path, folder = str(given.get("computer") or this_computer())[:200], given["path"], bool(given.get("folder"))
    if computer == this_computer():
        target = usable(path)
        if _overlap(target, project.resolve()):
            raise LocalReferenceError("That's part of this project, or contains it. The AI already works there; choose something outside it.")
        path, folder = str(target), target.is_dir()
    elif not path.startswith("/") or len(path) > 2000 or any(ord(c) < 32 for c in path):
        raise LocalReferenceError("Choose a file or folder.")
    if "`" in path:
        raise LocalReferenceError("That name has a character (`) that can't be passed on safely. Rename it first.")
    return {"type": "local_folder" if folder else "local_file", "name": Path(path).name, "locations": [{"computer": computer, "path": path}]}


def is_local(ref: dict[str, Any]) -> bool:
    return isinstance(ref.get("locations"), list)


def locations(ref: dict[str, Any]) -> list[dict[str, str]]:
    return [x for x in ref.get("locations") or [] if isinstance(x, dict) and isinstance(x.get("path"), str)]


def here(ref: dict[str, Any]) -> str:
    """Its path on this computer when it can be used now, or ""."""
    mine = next((x["path"] for x in locations(ref) if x.get("computer") == this_computer()), "")
    try:
        return str(usable(mine)) if mine else ""
    except LocalReferenceError:
        return ""


def computers(ref: dict[str, Any]) -> list[str]:
    return [str(x.get("computer") or "") for x in locations(ref)]


def _named_by(task: Any, refs: list[dict[str, Any]]) -> set[str]:
    """The ids of the references a task names: by id, or by name in a plan that used names. A name two of them have means both."""
    from orchestrator.references import ref_id
    said = {str(n) for n in task["references"] or []} if isinstance(task, dict) and isinstance(task.get("references"), list) else set()
    return {ref_id(r) for r in refs if ref_id(r) in said or r.get("name") in said}


def needed(job: dict[str, Any], task_number: int | None = None) -> list[dict[str, Any]]:
    """The job's local references, or those one task needs: the ones the plan names on it. One no task names is needed by all."""
    from orchestrator.references import ref_id
    mine = [r for r in job.get("reference_artifacts") or [] if isinstance(r, dict) and is_local(r)]
    tasks = (job.get("plan") or {}).get("tasks") or []
    if task_number is None or not mine:
        return mine
    said = [_named_by(t, mine) for t in tasks]
    this = said[task_number - 1] if 0 < task_number <= len(said) else set()
    return [r for r in mine if ref_id(r) in this or not any(ref_id(r) in ids for ids in said)]


def keep_ids(job: dict[str, Any]) -> None:
    """Have the plan's tasks name references by id. Done before the list changes, while a name still means what it meant to the plan."""
    from orchestrator.references import ref_id
    refs = [r for r in job.get("reference_artifacts") or [] if isinstance(r, dict)]
    for task in (job.get("plan") or {}).get("tasks") or []:
        if isinstance(task, dict) and isinstance(task.get("references"), list):
            ids = _named_by(task, refs)
            names = {r.get("name") for r in refs if ref_id(r) in ids}
            task["references"] = sorted(ids) + [n for n in task["references"] if str(n) not in ids and n not in names]


def missing(job: dict[str, Any], computer: str = "", task_number: int | None = None) -> str:
    """Why this work can't run on `computer` (default: here) for want of a local reference, or ""."""
    for ref in needed(job, task_number):
        where = computers(ref)
        name = str(ref.get("name") or "a file")
        if computer and computer != this_computer():
            if computer.lower() not in [w.lower() for w in where]:
                return f"{computer} doesn't have {name}."
        elif not here(ref):
            if this_computer() in where:
                return f"{name} can't be read on this computer any more. Check that it's still there and its folder is allowed, or replace the reference."
            return f"This job needs {name}, which is on {' and '.join(where) or 'another computer'}. Continue the job there, or choose where it is on this computer."
    return ""


def helper_names(machines: list[dict[str, Any]]) -> list[str]:
    """The computers set up to take this one's tasks (machines.json)."""
    return [str(m["name"]) for m in machines if isinstance(m, dict) and m.get("name") and m.get("execution_mode") == "ssh"
            and m.get("enabled") and m.get("task_helper") is True]


def away_tasks(job: dict[str, Any], computer: str = "", helpers: Iterable[str] = ()) -> list[int]:
    """The unfinished tasks (0-based) that can't run on `computer` (default: here) or on one of its `helpers`, with those waiting on them."""
    from orchestrator import job_runs
    tasks = [t for t in (job.get("plan") or {}).get("tasks") or [] if t]
    done = set(job.get("completed_task_indices") or [])
    away = {i for i in range(len(tasks)) if i not in done and missing(job, computer, i + 1) and all(missing(job, h, i + 1) for h in helpers)}
    graph = job_runs.dependency_graph(tasks, job_runs.uses_shared_branch(job)) if away else {}
    while more := {i for i in range(len(tasks)) if i not in done and i not in away and set(graph[i]) & away} if away else set():
        away |= more
    return sorted(away)


def start_block(job: dict[str, Any], computer: str = "", helpers: Iterable[str] = ()) -> str:
    """Why this job can't start on `computer` (default: here), or "". A plan can start where any of its tasks can run; it stops,
    keeping what is done, when only tasks for another computer are left. Other jobs need everything in one place."""
    tasks = [t for t in (job.get("plan") or {}).get("tasks") or [] if t]
    if job.get("type") != "feature-plan" or not tasks:
        return missing(job, computer)
    left = [i for i in range(len(tasks)) if i not in set(job.get("completed_task_indices") or [])]
    if not left:
        return missing(job, computer, 0)  # only checks are left: what no task names
    away = away_tasks(job, computer, helpers)
    return "" if set(left) - set(away) else next(why for i in away if (why := missing(job, computer, i + 1)))


def prompt_line(ref: dict[str, Any]) -> str:
    """How a prompt says where it is. It names the computer, since the text can be saved in a job that another one runs."""
    from orchestrator.references import ref_id
    path, kind = here(ref), "Folder" if ref.get("type") == "local_folder" else "File"
    if path:
        return (f"{kind} on {this_computer()}, read-only: `{path}`. Open only what this work needs; don't copy it into the project unless asked. "
                f"Its id: {ref_id(ref)}.")
    return (f"{kind} on {' and '.join(computers(ref)) or 'another computer'}, readable only there. Where it can't be read, don't guess what it "
            f"contains. Its id: {ref_id(ref)}.")


def mentioned(text: str) -> bool:
    return bool(re.search(r"(?:File|Folder) on [^\n]+, read(?:-only: `|able only there)", text))


def named_in(prompt: str, project: Path) -> list[Path]:
    """The folders a prompt's local references open to an AI tool, all kept read-only while it runs. For a file it's the folder
    it is in, since tools are given folders, or the file alone when that folder holds the project."""
    found: list[Path] = []
    for path in re.findall(rf"(?:File|Folder) on {re.escape(this_computer())}, read-only: `([^`]+)`", prompt):
        try:
            target = usable(path)
        except LocalReferenceError:
            continue  # not allowed any more: never opened
        if not target.is_dir() and not _overlap(target.parent, project.resolve()):
            target = target.parent
        if target not in found and not _overlap(target, project.resolve()):
            found.append(target)
    return found


def opened(command: str, paths: list[Path]) -> str:
    """The AI command with those folders open to its file tools, for the tools that only read inside the project otherwise."""
    program = command.rsplit(" | ", 1)[-1].split(" ", 1)[0]
    flag = "--add-dir" if program in ("claude", "agy") else "--include-directories" if program == "gemini" else ""
    return command + "".join(f" {flag} {shlex.quote(str(p))}" for p in paths if p.is_dir()) if flag else command


def confined_codex(command: str, paths: list[Path], *, builds: bool) -> str:
    """Codex held to its own sandbox, for a computer without one (permissions.native): it can read these folders but write only
    in the project, or nowhere when it isn't building. Its usual automatic approval is left out, since that can approve a
    command outside the sandbox."""
    for flag in _CODEX_AUTO:
        command = command.replace(f" {flag}", "")
    mode = "workspace-write -c 'sandbox_workspace_write.writable_roots=[]'" if builds else "read-only"
    temporary = [Path(t).resolve() for t in ("/tmp", tempfile.gettempdir())]
    if builds and any(t == p or t in p.parents for t in temporary for p in paths):  # it may write in temporary folders otherwise
        mode += " -c sandbox_workspace_write.exclude_slash_tmp=true -c sandbox_workspace_write.exclude_tmpdir_env_var=true"
    return command.replace("codex exec", f"codex exec --sandbox {mode} -c approval_policy=never", 1)
