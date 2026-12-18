"""Turning what verified jobs taught into lasting guidance, when a person says so.

The lessons are experience_loop's (`.orchestrator/lessons.json`); this keeps no store of its own. It picks out the ones that have
earned a place in the project's instructions or a workflow, and carries out what the person decides:

    proven      a problem met in at least PROVEN_JOBS jobs whose latest fix was verified, or the same kind of work finished in as many, and the code it was learned on
                is still there. A remedy becomes a line of the project's instructions; repeated work becomes a workflow.
    outdated    a line added this way whose files are gone, or whose problem came back. It is offered for removal.

Nothing is written to a project's guidance without that decision, no AI is asked, and the same lesson isn't suggested twice.
"""
from __future__ import annotations

import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from orchestrator import experience_loop, folder_lock, private_files, project_instructions

PROVEN_JOBS = 2
HEADING = "## Learned from verified jobs"
MAX_TEXT = 500


class LearningError(ValueError):
    pass


def _instruction_file(root: Path) -> str:
    """The project's shared instructions: the file it already has, else AGENTS.md, which every AI tool is given."""
    return next((n for n in project_instructions.NAMES if (root / n).is_file()), project_instructions.NAMES[0])


def _read(root: Path, name: str) -> str:
    try:
        return (root / name).read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""
    except (OSError, UnicodeDecodeError) as exc:
        raise LearningError(f"{name} can't be read, so nothing was changed: {exc}") from exc


def in_force(root: Path, entry: dict[str, Any]) -> bool:
    """The project's instructions say this already, so it needn't be said again as a lesson. Not once it has failed there."""
    made = entry.get("decision") or {}
    if made.get("status") != "promoted" or not made.get("text") or (entry.get("resolution") or {}).get("status") == "recurred":
        return False
    try:
        return made.get("to") in project_instructions.NAMES and f"- {made['text']}" in _read(root, made["to"]).splitlines()
    except LearningError:
        return False


def _draft(entry: dict[str, Any]) -> str:
    where = f"In {', '.join(entry['files'][:2])}: " if entry["files"] else ""
    return f"{where}{entry['what'].rstrip('.')}. {((entry['resolution'] or {}).get('remedy') or {}).get('guidance', '')}".strip()[:MAX_TEXT]


def suggestions(root: Path) -> list[dict[str, Any]]:
    """What a person could decide about now, each with why and exactly what would be written."""
    root, found = Path(root), []
    for entry in experience_loop.stored_lessons(root):
        status, currency = (entry.get("resolution") or {}).get("status"), experience_loop._currency(root, entry)
        base = {"id": entry["id"], "what": entry["what"], "jobs": entry["jobs"], "files": entry["files"]}
        if made := entry.get("decision"):
            text = str(made.get("text") or "")
            listed = made.get("status") == "promoted" and made.get("to") in project_instructions.NAMES and f"- {text}" in _read(root, made["to"]).splitlines()
            if listed and (currency == "retired" or status == "recurred"):
                why = "The files it is about are gone." if currency == "retired" else "The problem it was meant to prevent came back."
                found.append({**base, "kind": "remove", "to": made["to"], "text": text, "why": why})
            continue
        if status != "remedied" or len(entry["jobs"]) < PROVEN_JOBS or currency == "retired":
            continue
        if entry["kind"] == experience_loop.SOLUTION:
            found.append({**base, "kind": "workflow", "why": f"Work like this finished verified in {len(entry['jobs'])} jobs.", "from_job": entry["resolution"].get("job")})
        elif currency == "current":
            found.append({**base, "kind": "instruction", "to": _instruction_file(root), "text": _draft(entry),
                          "why": f"It came up in {len(entry['jobs'])} jobs, and the latest fix was verified."})
    return found


def _suggested(root: Path, lesson_id: str, *kinds: str) -> dict[str, Any]:
    match = next((s for s in suggestions(root) if s["id"] == lesson_id and s["kind"] in kinds), None)
    if match is None:
        raise LearningError("That suggestion no longer applies.")
    return match


def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, timeout=60)


def _write(root: Path, name: str, change: Any, message: str) -> bool:
    """Change one instruction file and commit just that, so every job's copy of the project has it. Returns whether it was committed
    (False only for a folder without git). When git refuses, the file is put back and `LearningError` says why: jobs start from what is
    committed, so an uncommitted line would reach none of them."""
    tracked = (root / ".git").exists()
    try:
        with folder_lock.hold(root, title="Project instructions", timeout=0, poll=0.05):
            if tracked and _git(root, "status", "--porcelain", "--", name).stdout.strip():
                raise LearningError(f"{name} has changes that aren't committed yet. Commit or undo them first.")
            before, path = _read(root, name), root / name
            if (after := change(before)) == before:
                return tracked  # it was written and committed already, and only the decision is still to be kept
            existed, mode = path.exists(), path.stat().st_mode & 0o777 if path.exists() else 0o644
            target = path.resolve() if path.is_symlink() and path.resolve().is_relative_to(root.resolve()) else path
            private_files.write_text(target, after)
            path.chmod(mode)
            if not tracked:
                return False
            names = list(dict.fromkeys([name, target.resolve().relative_to(root.resolve()).as_posix()]))  # a link's own text doesn't change
            why = ""
            for step in (["add", "--", *names], ["commit", "-q", "-m", message, "--", *names]):
                try:
                    done = _git(root, *step)
                    failed, why = done.returncode != 0, (done.stderr or done.stdout).strip()
                except (OSError, subprocess.SubprocessError) as exc:
                    failed, why = True, str(exc)
                if failed:
                    _git(root, "reset", "-q", "--", *names)
                    if existed:
                        private_files.write_text(target, before)
                        path.chmod(mode)
                    else:
                        path.unlink(missing_ok=True)
                    raise LearningError(f"Git couldn't commit the change to {name}, so it was undone and the suggestion is still here. "
                                        f"Fix this, then try again: {(why or 'git gave no reason').splitlines()[-1][:300]}")
            return True
    except TimeoutError as exc:
        raise LearningError("A job is working in the project folder. Try again when it finishes.") from exc


def promote(root: Path, lesson_id: str, text: str) -> dict[str, Any]:
    """Add one line, as the person approved it, to the project's instructions."""
    from orchestrator.project_scan import redact
    root = Path(root)
    entry = _suggested(root, lesson_id, "instruction")
    line = " ".join(redact(str(text or "")).split())
    if not line:
        raise LearningError("Say what the instruction should be.")
    if len(line) > MAX_TEXT:
        raise LearningError(f"Keep it under {MAX_TEXT} characters: every job reads it.")
    if "<!--" in line or "-->" in line:
        raise LearningError("Leave out HTML comments.")

    def add(before: str) -> str:
        if f"- {line}" in before.splitlines():
            return before
        if HEADING not in before.splitlines():
            return f"{before.rstrip()}\n\n{HEADING}\n\n- {line}\n".lstrip()
        head, rest = before.split(f"{HEADING}\n", 1)
        section, mark, after = rest.partition("\n#")
        return f"{head}{HEADING}\n{section.rstrip()}\n- {line}\n{mark}{after}"

    committed = _write(root, entry["to"], add, f"Add a lesson from verified jobs to {entry['to']}")
    _decide(root, lesson_id, "promoted", to=entry["to"], text=line)
    return {"to": entry["to"], "text": line, "committed": committed}


def remove(root: Path, lesson_id: str) -> dict[str, Any]:
    """Take an outdated line out again."""
    root = Path(root)
    entry = _suggested(root, lesson_id, "remove")

    def drop(before: str) -> str:
        kept = [x for x in before.splitlines() if x != f"- {entry['text']}"]
        at = kept.index(HEADING) if HEADING in kept else -1
        if at >= 0 and not any(x.strip() for x in kept[at + 1:at + 3] if not x.startswith("#")):   # it was the only one
            del kept[at]
        return "\n".join(kept).rstrip() + "\n"

    committed = _write(root, entry["to"], drop, f"Remove an outdated lesson from {entry['to']}")
    _decide(root, lesson_id, "dismissed")
    return {"to": entry["to"], "text": entry["text"], "committed": committed}


def settle(root: Path, lesson_id: str, status: str, to: str = "") -> None:
    """The person said no, or saved the suggested workflow: don't suggest it again."""
    from orchestrator import workflows
    _suggested(Path(root), lesson_id, "instruction", "workflow", "remove")
    if status == "promoted":
        try:
            workflows.find(Path(root), to)
        except workflows.WorkflowError as exc:
            raise LearningError(f"{exc} The suggestion is still here: save the workflow, then try again.") from exc
    _decide(Path(root), lesson_id, status, **({"to": to} if to else {}))


def _decide(root: Path, lesson_id: str, status: str, **more: Any) -> None:
    experience_loop.decide(root, lesson_id, {"status": status, "at": datetime.now(timezone.utc).isoformat(), **more})
