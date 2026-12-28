"""Run one plan task for another computer (compute placement milestone 4: remote builder tasks).

Started over SSH by the computer that owns the job (orchestrator/remote_tasks.py), like the verification worker:

    python3 -m orchestrator.scripts.task_worker <this project's folder>   (one JSON request on stdin, one reply on stdout)

Operations:
- `task-start`: check the request is for this project, then start a detached supervisor and answer `reserved`. Starting
  the same attempt again returns what's known about it (idempotent).
- `task-status`: what the attempt is doing or how it ended; also keeps it alive (each status renews its lease).
- `task-cancel`: stop it.

The supervisor switches a kept copy of the project (workspaces.py, kind "task") to exactly the stage's starting code the
owner published (verification_candidate.checkout_into), writes the task view into this computer's project records, runs
`worker_run.py --run-task-view` there with this computer's own AI sign-ins, and, when the task changed files, commits them
on top of the starting code and pushes that commit to a dated hidden ref (`refs/orchestrator/result/<created>-<attempt>`).
The owner fetches it, checks it, applies it and deletes the ref. If the owner stops renewing (gone, asleep, moved the job)
the task is stopped within a minute. Every reply stays small: only a trimmed task summary travels back, and how long
the task's setup, run and hand-back took (`timing`).
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

from orchestrator import verification_candidate
from orchestrator.verification_placement import PROTOCOL_VERSION
from orchestrator.verification_transport import MAX_MESSAGE_BYTES, project_identity

RESULT_PREFIX = verification_candidate.RESULT_PREFIX
LEASE_SECONDS = 60
MAX_TIMEOUT = 4 * 3600
ATTEMPT = re.compile(r"[0-9a-f]{32}")
OUTPUT_KEYS = ("summary", "hypothesis", "test_command", "action")
TERMINAL = ("finished", "unavailable", "cancelled")


def journal_dir() -> Path:
    from orchestrator.project_config import user_state_dir
    return user_state_dir() / "task-worker"


def _path(attempt: str) -> Path:
    return journal_dir() / f"{attempt}.json"


def read(attempt: str) -> dict[str, Any] | None:
    try:
        data = json.loads(_path(attempt).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def write(attempt: str, record: dict[str, Any]) -> None:
    from orchestrator import private_files
    private_files.write_json(_path(attempt), record)


def update(attempt: str, **fields: Any) -> dict[str, Any]:
    """Change the attempt's record. The first ending stands: a status request that read "running" just before the task finished
    must not write that back, or the owner would never get the result."""
    journal_dir().mkdir(parents=True, exist_ok=True)
    with open(journal_dir() / "journal.lock", "a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        record = read(attempt) or {}
        if record.get("status") not in TERMINAL:
            record.update(fields)
            write(attempt, record)
    return record


KEEP_FINISHED_DAYS = 7


def prune(now: float | None = None) -> int:
    """Forget finished attempts older than KEEP_FINISHED_DAYS. Returns how many were removed."""
    now = time.time() if now is None else now
    removed = 0
    for path in journal_dir().glob("*.json"):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if record.get("status") in TERMINAL and now - path.stat().st_mtime > KEEP_FINISHED_DAYS * 86400:
            path.unlink(missing_ok=True)
            removed += 1
    return removed


def valid_request(root: Path, request: dict) -> str:
    """Why this request can't be served here, or ""."""
    if type(request.get("protocol")) is not int or request["protocol"] != PROTOCOL_VERSION:
        return "Another Orchestrator version: update both computers."
    if request.get("repository") != project_identity(root, request):
        return "Not the same project here."
    if not isinstance(request.get("attempt"), str) or not ATTEMPT.fullmatch(request["attempt"]):
        return "Malformed task attempt."
    return ""


def _trim(output: Any) -> dict[str, Any]:
    if not isinstance(output, dict):
        return {}
    return {k: str(output[k])[:2000] for k in OUTPUT_KEYS if output.get(k) is not None}


def public(record: dict[str, Any]) -> dict[str, Any]:
    """What a reply carries: never the task view itself."""
    keys = ("attempt", "status", "reason", "owner_epoch", "base", "result_ref", "result_commit", "build_ok", "test_ok",
            "files_touched", "task_output", "clarification", "disk_full", "timing")
    return {k: record[k] for k in keys if k in record}


def start(root: Path, request: dict, raw: bytes) -> dict[str, Any]:
    attempt = request["attempt"]
    known = read(attempt)
    if known is not None:
        return public(known)
    prune()
    candidate = request.get("candidate") if isinstance(request.get("candidate"), dict) else {}
    if not isinstance(request.get("task_view"), dict) or set(candidate) != {"commit", "tree"} \
            or not isinstance(request.get("ref"), str) or type(request.get("owner_epoch")) is not int:
        return {"attempt": attempt, "status": "unavailable", "reason": "Malformed task request."}
    write(attempt, {"attempt": attempt, "status": "reserved", "owner_epoch": request["owner_epoch"],
                    "base": candidate["commit"], "lease_until": time.time() + LEASE_SECONDS})
    try:
        with tempfile.TemporaryFile() as message, open(journal_dir() / "supervisor.log", "a", encoding="utf-8") as log:
            message.write(raw)
            message.seek(0)
            subprocess.Popen([sys.executable, "-m", "orchestrator.scripts.task_worker", str(root), "--supervise"],
                             stdin=message, stdout=subprocess.DEVNULL, stderr=log, start_new_session=True)
    except OSError:
        return public(update(attempt, status="unavailable", reason="Couldn't start the task here."))
    return public(read(attempt) or {})


def status(request: dict) -> dict[str, Any]:
    record = read(request["attempt"])
    if record is None:
        return {"attempt": request["attempt"], "status": "unknown"}
    if record.get("status") not in TERMINAL:
        record = update(request["attempt"], lease_until=time.time() + LEASE_SECONDS)  # asking keeps it alive
    return public(record)


def cancel(request: dict) -> dict[str, Any]:
    record = read(request["attempt"])
    if record is None:
        return {"attempt": request["attempt"], "status": "unknown"}
    if record.get("status") not in TERMINAL:
        record = update(request["attempt"], status="cancelled", reason="Stopped by the computer that owns the job.")
    return public(record)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True, timeout=600,
                          env={**os.environ, "GIT_TERMINAL_PROMPT": "0"}).stdout


def task_command(view: Path) -> list[str]:
    """How the task runs. ORCHESTRATOR_REMOTE_TASK_COMMAND (a JSON list, {view} replaced) lets tests stand in for an AI."""
    override = os.environ.get("ORCHESTRATOR_REMOTE_TASK_COMMAND")
    if override:
        return [part.replace("{view}", str(view)) for part in json.loads(override)]
    return [sys.executable, "-P", "-m", "orchestrator", "script", "worker_run.py", str(view), "--run-task-view", str(view)]


def _watch(attempt: str, process: subprocess.Popen, deadline: float, stop: threading.Event) -> None:
    """Stop the task's process group when the owner cancels, stops renewing, or the time runs out."""
    while not stop.wait(2):
        record = read(attempt) or {}
        why = ("cancelled" if record.get("status") == "cancelled" else
               "lease" if float(record.get("lease_until") or 0) < time.time() else
               "timeout" if time.time() > deadline else "")
        if why:
            if why != "cancelled":  # record why first: the task's own thread reads it as soon as the process ends
                update(attempt, status="unavailable",
                       reason="The computer that owns the job stopped asking for it." if why == "lease" else "The task ran out of time.")
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
            return


@contextmanager
def _removed_after(view: Path):
    """The task's view and result file are only for the run: remove them when it ends, however it ends."""
    try:
        yield
    finally:
        view.unlink(missing_ok=True)
        view.with_suffix(".result.json").unlink(missing_ok=True)


def supervise(root: Path, request: dict) -> None:
    from orchestrator import parallel_jobs, workspaces
    attempt = request["attempt"]
    candidate = verification_candidate.Candidate(**request["candidate"])
    timeout = min(int(request.get("timeout") or 3600), MAX_TIMEOUT)
    runtime = root / ".orchestrator"
    began = time.monotonic()
    try:
        with workspaces.lease(request["repository"], kind="task") as kept, \
                tempfile.TemporaryDirectory(prefix="orchestrator-remote-task-") as directory:
            opened = (verification_candidate.checkout_into(root, "origin", request["ref"], candidate, kept) if kept is not None
                      else verification_candidate.checkout(root, "origin", request["ref"], candidate, Path(directory) / "copy"))
            with opened as copy, _removed_after(runtime / "jobs" / "remote" / f"{attempt}.json"):
                views = runtime / "jobs" / "remote"
                views.mkdir(parents=True, exist_ok=True)
                view = views / f"{attempt}.json"
                view.write_text(json.dumps(request["task_view"]), encoding="utf-8")
                result_file = view.with_suffix(".result.json")
                result_file.unlink(missing_ok=True)
                if (read(attempt) or {}).get("status") == "cancelled":
                    return
                from orchestrator import job_files, state_ref
                if job_files.missing(root, request["task_view"]):
                    with suppress(state_ref.StateRefError):
                        state_ref.fetch(root)
                    job_files.bring(root, request["task_view"], state_ref.fetched(root))
                    if why := job_files.missing(root, request["task_view"]):
                        update(attempt, status="unavailable", reason=why)
                        return
                update(attempt, status="running")
                ran_from = time.monotonic()
                setup_seconds = ran_from - began  # waiting for a copy, switching it to the code, submodules
                process = subprocess.Popen(task_command(view), cwd=copy, start_new_session=True,
                                           env=parallel_jobs.worker_env(root, copy, runtime),
                                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                stop = threading.Event()
                watcher = threading.Thread(target=_watch, args=(attempt, process, time.time() + timeout, stop), daemon=True)
                watcher.start()
                process.wait()
                stop.set()
                run_seconds = time.monotonic() - ran_from  # the AI turn, builds and tests
                handed_from = time.monotonic()
                if (read(attempt) or {}).get("status") in ("cancelled", "unavailable"):
                    return
                try:
                    result = json.loads(result_file.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    update(attempt, status="unavailable", reason="The task ended without a result.")
                    return
                fields = {"build_ok": bool(result.get("build_ok")), "test_ok": bool(result.get("test_ok")),
                          "task_output": _trim(result.get("task_output")),
                          "files_touched": [str(f) for f in result.get("files_touched") or []][:500]}
                for key in ("clarification", "disk_full", "error"):
                    if result.get(key):
                        fields["reason" if key == "error" else key] = str(result[key])[:2000]
                if fields["files_touched"]:
                    _git(copy, "add", "-A", "--", *fields["files_touched"])
                    _git(copy, "-c", "user.name=Orchestrator", "-c", "user.email=orchestrator@localhost",
                         "commit", "-q", "--no-verify", "-m", f"Remote task {attempt}")
                    commit = _git(copy, "rev-parse", "HEAD").strip()
                    ref = f"{RESULT_PREFIX}{int(time.time())}-{attempt}"
                    _git(copy, "push", "-q", "origin", f"{commit}:{ref}")
                    fields.update(result_ref=ref, result_commit=commit)
                fields["timing"] = {"setup": round(setup_seconds, 1), "run": round(run_seconds, 1),
                                    "hand_back": round(time.monotonic() - handed_from, 1)}
                update(attempt, status="finished", **fields)
    except (OSError, subprocess.SubprocessError, verification_candidate.CandidateError) as exc:
        print(f"remote task {attempt}: {exc}", file=sys.stderr)
        update(attempt, status="unavailable", reason="This computer couldn't prepare or run the task.")
    except Exception:
        import traceback
        traceback.print_exc()
        update(attempt, status="unavailable", reason="This computer hit an unexpected error running the task.")


def main() -> int:
    from orchestrator.ai_providers import tool_path
    os.environ["PATH"] = tool_path()
    supervising = len(sys.argv) == 3 and sys.argv[2] == "--supervise"
    if len(sys.argv) != 2 and not supervising:
        return 2
    try:
        raw = sys.stdin.buffer.read(4 * 1024 * 1024 + 1)
        request = json.loads(raw)
        root = Path(sys.argv[1]).resolve(strict=True)
    except (OSError, ValueError):
        return 2
    if not isinstance(request, dict):
        return 2
    if supervising:
        if not valid_request(root, request):
            supervise(root, request)
        return 0
    why = valid_request(root, request)
    operation = request.get("operation")
    if why:
        reply = {"attempt": request.get("attempt"), "status": "unavailable", "reason": why}
    elif operation == "task-start":
        reply = start(root, request, raw)
    elif operation == "task-status":
        reply = status(request)
    elif operation == "task-cancel":
        reply = cancel(request)
    else:
        return 2
    text = json.dumps(reply)
    print(text if len(text) <= MAX_MESSAGE_BYTES else json.dumps({**public({k: reply.get(k) for k in ("attempt", "status")}),
                                                                   "reason": "Reply too large."}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
