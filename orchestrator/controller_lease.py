"""One controlling run per job: the lease a job's controller holds while it plans, schedules and verifies the job.

A job can have many runs at once (the task runs of a parallel wave), but only one of them controls it. The controller keeps a
small record in the job file, `controller`:

    {"run_id", "machine", "pid", "owner_epoch", "started_at", "heartbeat_at"}

It is taken under the job file's lock (so two starts on one computer can't both win), refreshed while the run lives, and given
up when it ends. The ownership number that decides which computer owns a job across computers (`account.job_epoch`, raised by
Continue here) decides here too: a lease from an older number never blocks the computer that took the job over, and a copy
whose number is lower than the lease's is refused, so a computer that reconnects after a takeover can't carry on as controller.

This covers one computer exactly. Other computers see it only through the job's sync: the ownership number and `moved_to`,
and a small marker (`public_marker`: who controls the job and a heartbeat rounded to five minutes) that is shared in place of the
lease itself. Nothing asks the account for an answer in the moment, so a takeover from another computer cannot be made atomic.
It is made conservative instead: `takeover_conflict` refuses a takeover while the marker says another computer controlled the job
within `TAKEOVER_GRACE`, and the person waits for it to finish, stops it there, or tries again once that time has passed. Two
computers racing a Continue here are still decided by the number each one raised. When the lease can't be read, a start is
refused rather than guessed.

Every command that changes a job takes the lease first (worker_run, debug_job, new_job's re-plan, schedule_job, final_check,
checkpoint, splinter_job and the job_actions that approve, answer, revise, refine, merge and so on) and is refused, changing
nothing, while another run controls the job. Discarding and deleting are the exception: they are how a stuck job is cleared away.
A run hands its run id to the processes it starts (`LEASE_ENV`); such a process works under the owner's lease and neither
takes it over nor gives it up, so the outermost run is the one that releases it.

Nothing here starts or stops a run.
"""
from __future__ import annotations

import contextlib
import os
import socket
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterator

LEASE_ENV = "ORCHESTRATOR_CONTROLLER_RUN_ID"  # a controlling run hands its run id to the processes it starts
TAKEOVER_GRACE = 900.0  # a computer heard from this recently (as of its last shared marker) may still be running the job
MARKER_BUCKET = 300.0  # the shared marker's time moves in steps this long, so a heartbeat every 30 seconds isn't a change to sync
STALE_AFTER = 120.0  # seconds without a heartbeat before another computer's lease is treated as abandoned
HEARTBEAT_EVERY = 30.0


def machine_name() -> str:
    return socket.gethostname()


def _pid_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _epoch(job: dict[str, Any]) -> int:
    from orchestrator import account
    return account.job_epoch(job)


def is_live(lease: Any, machine: str, now: float, pid_alive: Callable[[Any], bool] | None = None) -> bool:
    """Whether the run holding `lease` is still working: on this computer its process is alive; elsewhere it has beaten recently."""
    if not isinstance(lease, dict) or not lease.get("run_id"):
        return False
    if lease.get("machine") == machine:
        return (pid_alive or _pid_alive)(lease.get("pid"))
    try:
        return now - float(lease.get("heartbeat_at") or 0) < STALE_AFTER
    except (TypeError, ValueError):
        return False


def current_run_id() -> str | None:
    """The run this process works for: the lease it holds, else the one its parent handed down, else the run the app started it as."""
    return HELD.get("run_id") or os.environ.get(LEASE_ENV) or os.environ.get("ORCHESTRATOR_RUN_ID") or None


def public_marker(job: dict[str, Any], machine: str | None = None, now: float | None = None) -> dict[str, Any] | None:
    """What other computers are told about this job's controlling run, or None when no run controls it here now:
    {"machine", "run_id", "at"}, `at` being the last heartbeat rounded down to a `MARKER_BUCKET`."""
    lease = job.get("controller")
    if not is_live(lease, machine or machine_name(), time.time() if now is None else now):
        return None
    try:
        beat_at = float(lease.get("heartbeat_at") or 0)
    except (TypeError, ValueError):
        return None
    return {"machine": lease.get("machine"), "run_id": lease.get("run_id"), "at": int(beat_at // MARKER_BUCKET * MARKER_BUCKET)}


def takeover_conflict(snapshot: dict[str, Any], machine: str | None = None, now: float | None = None) -> dict[str, Any] | None:
    """The marker of another computer's run when taking this job over from `snapshot` is not safe yet, else None. A snapshot
    that carries no marker has nothing to say (an older computer, or no run); one whose marker is unreadable counts as a run
    that is still going, never as one that has finished."""
    marker = snapshot.get("controlled_by") if isinstance(snapshot, dict) else None
    if marker is None and isinstance(snapshot, dict) and isinstance(snapshot.get("_shared_origin"), dict):
        marker = snapshot["_shared_origin"].get("controlled_by")
    if not isinstance(marker, dict) or not marker.get("run_id"):
        return None
    if marker.get("machine") == (machine or machine_name()):
        return None  # this computer's own run: the lease on this computer is what decides
    now = time.time() if now is None else now
    try:
        age = now - float(marker.get("at"))
    except (TypeError, ValueError):
        return marker
    return marker if age < TAKEOVER_GRACE else None


def blocking_holder(job: dict[str, Any], machine: str | None = None, now: float | None = None,
                    run_id: str | None = None) -> dict[str, Any] | None:
    """The lease of a run that already controls this job and that a new start must not compete with, else None.
    A lease from a lower ownership number than the job's own never blocks: the job was taken over since. Nor does the lease
    of `run_id` itself (a process asking on behalf of the run that holds it)."""
    lease = job.get("controller")
    if run_id and isinstance(lease, dict) and lease.get("run_id") == run_id:
        return None
    machine = machine or machine_name()
    now = time.time() if now is None else now
    if not is_live(lease, machine, now):
        return None
    try:
        held = int(lease.get("owner_epoch"))
    except (TypeError, ValueError):
        held = 0
    return lease if held >= _epoch(job) else None


def acquire(job_path: Path, run_id: str, *, machine: str | None = None, pid: int | None = None,
            now: float | None = None) -> dict[str, Any]:
    """Take the controlling run's lease for `run_id`, atomically. Returns {"acquired": True, "lease": ...} (with
    "took_over" when it replaced a live lease of a lower ownership number), or {"acquired": False, "reason": ..., "holder": ...}
    with reason "running" (another run controls the job), "superseded" (this copy's ownership number is below the lease's) or
    "moved" (the job moved to another computer). Asking again with the same run id succeeds and refreshes the lease, except from
    a child process of the live owner, which gets {"acquired": True, "inherited": True} and changes nothing."""
    from orchestrator import private_files
    machine = machine or machine_name()
    pid = os.getpid() if pid is None else pid
    now = time.time() if now is None else now
    outcome: dict[str, Any] = {}

    def mutate(job: dict[str, Any]) -> dict[str, Any] | None:
        if job.get("moved_to"):
            outcome.update(acquired=False, reason="moved", holder=None)
            return None
        mine = _epoch(job)
        lease = job.get("controller")
        if isinstance(lease, dict) and lease.get("run_id") == run_id:
            if lease.get("machine") == machine and lease.get("pid") != pid and _pid_alive(lease.get("pid")):
                # A process the owner started (it passed its run id down): it works under the owner's lease and neither
                # takes it over nor gives it up.
                outcome.update(acquired=True, lease=lease, inherited=True)
                return None
            job["controller"] = {**lease, "machine": machine, "pid": pid, "heartbeat_at": now}
            outcome.update(acquired=True, lease=job["controller"])
            return job
        took_over = None
        if isinstance(lease, dict) and lease.get("run_id"):
            try:
                held = int(lease.get("owner_epoch"))
            except (TypeError, ValueError):
                held = 0
            if held > mine:
                outcome.update(acquired=False, reason="superseded", holder=lease)
                return None
            if is_live(lease, machine, now):
                if held >= mine:
                    outcome.update(acquired=False, reason="running", holder=lease)
                    return None
                took_over = lease  # the job was continued here since: its old controller no longer has authority
        job["controller"] = {"run_id": run_id, "machine": machine, "pid": pid, "owner_epoch": mine,
                             "started_at": now, "heartbeat_at": now}
        outcome.update(acquired=True, lease=job["controller"])
        if took_over:
            outcome["took_over"] = took_over
        return job

    private_files.update_json(Path(job_path), mutate)
    return outcome


def _must_still_exist(job_path: Path) -> None:
    """Raise FileNotFoundError, before anything is written, when the job file is gone (archived or deleted while its run
    held the lease): rewriting the lease must never bring an empty job back."""
    if not Path(job_path).is_file():
        raise FileNotFoundError(str(job_path))


def release(job_path: Path, run_id: str) -> None:
    """Give the lease up, if `run_id` still holds it (a controller that was taken over has nothing to give up)."""
    from orchestrator import private_files

    def mutate(job: dict[str, Any]) -> dict[str, Any] | None:
        _must_still_exist(job_path)
        lease = job.get("controller")
        if isinstance(lease, dict) and lease.get("run_id") == run_id:
            job.pop("controller", None)
            return job
        return None

    try:
        private_files.update_json(Path(job_path), mutate)
    except (OSError, ValueError):
        pass  # the pid check retires a lease nobody released


def beat(job_path: Path, run_id: str, now: float | None = None) -> bool:
    """Refresh the lease's heartbeat. False when `run_id` no longer holds it: another run took the job over."""
    from orchestrator import private_files
    now = time.time() if now is None else now
    held = {"ok": False}

    def mutate(job: dict[str, Any]) -> dict[str, Any] | None:
        _must_still_exist(job_path)
        lease = job.get("controller")
        if isinstance(lease, dict) and lease.get("run_id") == run_id:
            job["controller"] = {**lease, "heartbeat_at": now}
            held["ok"] = True
            return job
        return None

    private_files.update_json(Path(job_path), mutate)
    return held["ok"]


def superseded(on_disk: dict[str, Any], run_id: str | None) -> dict[str, Any] | None:
    """The lease of another run, when the job file on disk names one and `run_id` is a run that holds (or held) the lease:
    that run's writes to the job must stop."""
    lease = on_disk.get("controller")
    if run_id and isinstance(lease, dict) and lease.get("run_id") not in (None, run_id):
        return lease
    return None


class Heartbeat:
    """Keeps a lease fresh from a background thread until stopped; `lost` says whether the lease was taken from this run."""

    def __init__(self, job_path: Path, run_id: str, every: float = HEARTBEAT_EVERY):
        self.job_path, self.run_id, self.every = Path(job_path), run_id, every
        self.lost = False
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True, name="controller-heartbeat")

    def start(self) -> "Heartbeat":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        while not self._stop.wait(self.every):
            try:
                if not beat(self.job_path, self.run_id):
                    self.lost = True
                    return
            except (OSError, ValueError):
                continue  # a read that failed this time is tried again at the next beat


# The lease this process holds (a process is one run): {"run_id", "beat"}. Empty when it controls no job.
HELD: dict[str, Any] = {}

REFUSALS = {
    "running": "This job is already being run (run {run} on {machine}). Nothing was started.",
    "superseded": "This copy of the job is out of date: it was continued on another computer. Nothing was started.",
    "moved": "This job moved to another computer and is worked on there now. Nothing was run here.",
}


def run_controlled(job_path: Path, run: Callable[[], Any], say: Callable[[str], None] | None = None) -> Any:
    """`run()` while holding the job's controlling-run lease, for an entry point that changes a job: when another run controls it
    nothing is run, the reason is said, and the exit code is 2."""
    with controlling(Path(job_path), say=say or (lambda text: print(f"\n{text}", flush=True))) as held:
        return run() if held else 2


class _Inherited:
    """Stands where a Heartbeat would: the run that started this process keeps the lease fresh."""
    lost = False

    def stop(self) -> None:
        pass


@contextlib.contextmanager
def controlling(job_path: Path, say: Callable[[str], None] = print) -> Iterator[bool]:
    """Hold the job's controlling-run lease for the `with` body; yields False, having said why, when the job can't be started.
    Called again inside a run that already holds the lease (a worker resuming itself) it keeps that lease and gives nothing up.
    A job file that isn't there has nothing to control and is let through."""
    job_path = Path(job_path)
    if not job_path.is_file():
        yield True
        return
    run_id = current_run_id() or f"cli-{os.getpid()}-{int(time.time())}"
    from orchestrator import run_events
    job_id = job_path.stem
    try:
        got = acquire(job_path, run_id)
    except (OSError, ValueError) as exc:  # the lease can't be read: don't guess, two computers could be changing the job
        say(f"Not started: this job's controlling-run record couldn't be read or written ({exc}).")
        run_events.emit("ownership_refused", job_id=job_id, run_id=run_id, reason="unreadable", detail=str(exc))
        yield False
        return
    if not got["acquired"]:
        holder = got.get("holder") or {}
        say(REFUSALS.get(got["reason"], "Not started.").format(run=holder.get("run_id"), machine=holder.get("machine")))
        run_events.emit("ownership_refused", job_id=job_id, run_id=run_id, reason=got["reason"],
                        holder_run_id=holder.get("run_id"), holder_machine=holder.get("machine"))
        yield False
        return
    if got.get("inherited"):  # started by the run that holds the lease: it is that run's work, so it holds nothing of its own
        first = not HELD.get("run_id")
        if first:
            HELD.update(run_id=run_id, beat=_Inherited())
        try:
            yield True
        finally:
            if first:
                HELD.pop("beat", None)
                HELD.pop("run_id", None)
        return
    if took := got.get("took_over"):
        say(f"Took over controlling this job from run {took.get('run_id')} on {took.get('machine')}.")
    if not HELD.get("run_id"):  # the first entry; a run that resumes itself keeps what it has and says nothing new
        run_events.emit("ownership_acquired", job_id=job_id, run_id=run_id, machine=machine_name(),
                        owner_epoch=(got.get("lease") or {}).get("owner_epoch"),
                        took_over_run_id=(took or {}).get("run_id"), took_over_machine=(took or {}).get("machine"))
    first = not HELD.get("run_id")
    handed_down = os.environ.get(LEASE_ENV)
    if first:
        HELD.update(run_id=run_id, beat=Heartbeat(job_path, run_id).start())
        os.environ[LEASE_ENV] = run_id  # processes started from here (a scheduler, a worker) work under this lease
    try:
        yield True
    finally:
        if first:
            HELD.pop("beat").stop()
            HELD.pop("run_id", None)
            if handed_down is None:
                os.environ.pop(LEASE_ENV, None)
            else:
                os.environ[LEASE_ENV] = handed_down
            release(job_path, run_id)
            run_events.emit("ownership_released", job_id=job_id, run_id=run_id)
