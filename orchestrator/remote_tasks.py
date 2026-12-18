"""Run a plan task on a helper and bring its changes back (compute placement milestone 4: remote builder tasks).

Only in `act` mode, only for a task the placement decision sends to a helper, and only to a helper the project opted in
for tasks (`"task_helper": true` in machines.json: it runs AI with its own sign-ins). Every step that can go wrong falls
back to running the task here, before anything is applied:

1. The stage's starting code (job branch plus finished tasks and this job's own uncommitted work) is published to a
   temporary hidden ref (verification_candidate.publish), as checks do.
2. The helper is asked for a lease on its capacity (RemoteLease); a refusal means here.
3. The helper's task worker starts the task (scripts/task_worker.py); this computer polls every 10 seconds, which also
   keeps the attempt alive there, and cancels it on timeout.
4. A result is accepted only if it's for this attempt, was built on exactly this starting code, and the job still
   belongs to this computer (its ownership epoch hasn't moved). Anything else is set aside, never applied.
5. The helper's commit is fetched. A task that runs alone has its changes applied to this computer's checkout as a patch (one that
   doesn't apply cleanly means the task runs here instead). A task of a parallel stage is not applied: its changes are read from
   the commit into a result kept apart (`stage_result`), and the stage's integration (wave_integration) puts them in with the
   local tasks' results, one at a time, in the plan's order. The result ref is deleted.

The job's final verification (worker_run.final_verification) then builds and tests the combined code, so a helper's
work is never trusted just because it passed there.
"""
from __future__ import annotations

import contextlib
import json
import os
import subprocess
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Callable

from orchestrator import admission, verification_candidate
from orchestrator.verification_placement import PROTOCOL_VERSION
from orchestrator.verification_transport import RemoteLease, _responses, repository_identity, repository_roots

MODULE = "orchestrator.scripts.task_worker"
POLL_SECONDS = 10
DEFAULT_TIMEOUT = 3600


def helper_for(job: dict[str, Any], task_number: int, machines: list[dict[str, Any]], here: str) -> dict | None:
    """The helper machine this task's decision sends it to (in act mode), or None to run it here."""
    decision = next((d for d in (job.get("placement") or {}).get("decisions") or [] if d.get("task") == task_number), None)
    chosen = str((decision or {}).get("chosen") or "")
    if not chosen or chosen.lower() == here.lower():
        return None
    allowed = job.get("allowed_machines")
    for machine in machines:
        if (isinstance(machine, dict) and str(machine.get("name") or "").lower() == chosen.lower()
                and machine.get("execution_mode") == "ssh" and machine.get("enabled") and machine.get("task_helper") is True
                and (not allowed or machine["name"] in allowed)):
            return machine
    return None


def _call(machine: dict, wire: dict, timeout: int = 60) -> dict:
    for reply in _responses(machine, None, wire, timeout=timeout, module=MODULE, role="task"):
        if isinstance(reply, dict):
            return reply
    return {"status": "unreachable"}


def accepted(reply: dict, attempt: str, base: str, epoch_at_start: int, epoch_now: int) -> str:
    """Why a finished result must be set aside, or "" when it may be applied. Pure."""
    if reply.get("status") != "finished":
        return f"the helper reported {reply.get('status') or 'nothing'}"
    if reply.get("attempt") != attempt:
        return "the result is for another attempt"
    if reply.get("base") != base:
        return "the result was built on different code"
    if epoch_now != epoch_at_start:
        return "the job moved to another computer meanwhile"
    if reply.get("files_touched") and not reply.get("result_commit"):
        return "the helper changed files but sent no commit"
    return ""


def _git(root: Path, *args: str, input_text: str | None = None) -> str:
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=True, timeout=600,
                          input=input_text).stdout


@contextlib.contextmanager
def _fetched(root: Path, base: str, ref: str, commit: str) -> Iterator[None]:
    """The helper's commit fetched into this repository (never into the working folder) and checked to be the one it reported,
    sitting directly on the starting code. The temporary ref is removed afterwards."""
    local = f"refs/orchestrator/fetched/{uuid.uuid4().hex}"
    try:
        _git(root, "fetch", "--no-tags", "--no-write-fetch-head", "origin", f"{ref}:{local}")
        if _git(root, "rev-parse", f"{local}^{{commit}}").strip() != commit:
            raise RuntimeError("The fetched result isn't the commit the helper reported.")
        if _git(root, "rev-parse", f"{commit}^").strip() != base:
            raise RuntimeError("The result doesn't sit directly on the starting code.")
        yield
    finally:
        subprocess.run(["git", "-C", str(root), "update-ref", "-d", local], capture_output=True, check=False)


def apply_result(root: Path, base: str, ref: str, commit: str) -> list[str]:
    """Fetch the helper's commit and apply its changes here as a patch. Returns the files changed; raises on failure,
    leaving this checkout untouched (`git apply --check` first). For a task that runs alone; a parallel stage's results go
    through `stage_result` and the wave's integration instead."""
    with _fetched(root, base, ref, commit):
        patch = _git(root, "diff", "--binary", base, commit)
        files = [f for f in _git(root, "diff", "--name-only", base, commit).splitlines() if f]
        if patch:
            _git(root, "apply", "--check", "--whitespace=nowarn", input_text=patch)
            _git(root, "apply", "--whitespace=nowarn", input_text=patch)
        return files


def _blob(root: Path, commit: str, path: str) -> bytes:
    return subprocess.run(["git", "-C", str(root), "cat-file", "blob", f"{commit}:{path}"], capture_output=True, check=True, timeout=600).stdout


def stage_result(root: Path, base: str, ref: str, commit: str, staging: Path) -> dict[str, Path | None]:
    """The helper's changes as a result kept apart under `staging` (wave_integration's shape: each changed file's new content, a
    link as a link, a deleted file as None), read straight from its commit. Nothing reaches the working folder here: the stage's
    integration puts it in, in order, with every other task's result. Raises on failure, and UnsafeResult for a path or link
    that points outside the project, a submodule change, or a path inside `.git`."""
    from orchestrator import wave_integration
    with _fetched(root, base, ref, commit):
        listing = _git(root, "diff", "--no-renames", "--raw", "-z", "--no-abbrev", base, commit).split("\0")
        changes: dict[str, Path | None] = {}
        index = 0
        while index + 1 < len(listing) and listing[index].startswith(":"):
            meta, path = listing[index].split(), listing[index + 1]
            index += 2
            new_mode, status = meta[1], meta[4][:1]
            rel = wave_integration.safe_path(path)
            if new_mode == "160000":
                raise wave_integration.UnsafeResult(f"{rel} is a submodule, which a helper's result can't change.")
            dst = staging / rel
            if status == "D":
                changes[rel] = None
            elif new_mode == "120000":
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.unlink(missing_ok=True)
                os.symlink(wave_integration.safe_link(rel, _blob(root, commit, path).decode("utf-8", "surrogateescape")), dst)
                changes[rel] = dst
            else:
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(_blob(root, commit, path))
                dst.chmod(0o755 if new_mode == "100755" else 0o644)
                changes[rel] = dst
        return changes


def run(root: Path, machine: dict, task_view: dict, *, job_id: str, task_number: int, compute: str,
        epoch: Callable[[], int], asker: str, timeout: int = DEFAULT_TIMEOUT,
        snapshot: verification_candidate.Candidate | None = None,
        sleep: Callable[[float], None] = time.sleep, say: Callable[[str], None] = print,
        lost: Callable[[str, float], None] = lambda reason, seconds: None, staging: Path | None = None) -> dict | None:
    """Run one task on `machine`. A result like a local task's ({build_ok, test_ok, task_output, files, clarification,
    disk_full}) once its changes are applied here, or None to run the task here instead. When the helper had started and
    its work is thrown away, `lost(reason, seconds)` says why ("timed_out", "set_aside", "not_applied": the result
    wouldn't apply here, "failed") and how long it had taken, for the Analytics page's guardrails.

    With `staging` (a parallel stage's task) the result isn't applied: its changes are kept apart under that folder and come back as
    `staged` ({file: path, or None for a deleted one}), for the stage's integration to put in with the other tasks' results."""
    name = machine.get("name") or "the helper"
    try:  # the stage's starting code: captured once before the stage's tasks start, when the caller has it
        snapshot = snapshot or verification_candidate.worktree_candidate(root, job_owned=True)
        repository, roots = repository_identity(root), repository_roots(root)
    except (OSError, verification_candidate.CandidateError) as exc:
        say(f"      - Task {task_number} stays here: its starting code couldn't be prepared ({exc}).")
        return None
    if not repository:
        return None
    attempt, epoch_at_start, started = uuid.uuid4().hex, epoch(), time.monotonic()
    try:
        with verification_candidate.publish(root, "origin", snapshot) as ref, \
                RemoteLease(machine, None, repository, admission.demand(compute), kind="task",
                            label=f"{job_id} task {task_number}", asker=asker, roots=roots) as lease:
            if not lease.granted:
                say(f"      - Task {task_number} stays here: {name} can't take it now ({lease.reason or 'no reason given'}).")
                return None
            wire = {"protocol": PROTOCOL_VERSION, "repository": repository, "roots": roots, "attempt": attempt}
            reply = _call(machine, {**wire, "operation": "task-start", "ref": ref, "owner_epoch": epoch_at_start,
                                    "candidate": {"commit": snapshot.commit, "tree": snapshot.tree},
                                    "task_view": task_view, "timeout": timeout})
            say(f"      - Task {task_number} is running on {name}.")
            deadline = time.monotonic() + timeout + 120
            while reply.get("status") in ("reserved", "running", "unreachable") and time.monotonic() < deadline:
                sleep(POLL_SECONDS)
                reply = _call(machine, {**wire, "operation": "task-status"})
            if reply.get("status") not in ("finished", "unavailable", "cancelled"):
                _call(machine, {**wire, "operation": "task-cancel"})
                say(f"      - Task {task_number} on {name} didn't finish in time; running it here instead.")
                lost("timed_out", time.monotonic() - started)
                return None
            why = accepted(reply, attempt, snapshot.commit, epoch_at_start, epoch())
            if why:
                say(f"      - Task {task_number}'s result from {name} was set aside ({why}"
                    f"{': ' + reply['reason'] if reply.get('reason') else ''}); running it here instead.")
                lost("set_aside", time.monotonic() - started)
                return None
            files: list[str] = []
            staged: dict[str, Path | None] = {}
            if reply.get("result_ref"):
                try:
                    if staging is not None:
                        staged = stage_result(root, snapshot.commit, reply["result_ref"], reply["result_commit"], staging)
                        files = sorted(staged)
                    else:
                        files = apply_result(root, snapshot.commit, reply["result_ref"], reply["result_commit"])
                except (OSError, subprocess.SubprocessError, RuntimeError, ValueError) as exc:
                    say(f"      - Task {task_number}'s result from {name} couldn't be applied here ({exc}); running it here instead.")
                    lost("not_applied", time.monotonic() - started)
                    return None
                finally:
                    subprocess.run(["git", "-C", str(root), "push", "-q", f"--force-with-lease={reply['result_ref']}:{reply['result_commit']}",
                                    "origin", f":{reply['result_ref']}"], capture_output=True, check=False)
            say(f"      - Task {task_number} came back from {name}: {len(files)} file(s) changed.")
            return {"build_ok": bool(reply.get("build_ok")), "test_ok": bool(reply.get("test_ok")),
                    "task_output": reply.get("task_output") or {}, "files": files, "staged": staged,
                    "clarification": reply.get("clarification"), "disk_full": reply.get("disk_full"), "machine": name,
                    "seconds": round(time.monotonic() - started, 1),
                    "timing": {k: float(v) for k, v in (reply.get("timing") or {}).items()
                               if k in ("setup", "run", "hand_back") and isinstance(v, (int, float))}}
    except (OSError, subprocess.SubprocessError, RuntimeError, verification_candidate.CandidateError, json.JSONDecodeError) as exc:
        say(f"      - Task {task_number} stays here: working with {name} failed ({exc}).")
        lost("failed", time.monotonic() - started)
        return None
