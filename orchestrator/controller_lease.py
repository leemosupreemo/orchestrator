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

A process a run starts for part of its work (a task worker) holds no lease; it ends when that run does (`end_with_parent`).

Nothing here starts or stops a run.
"""
from __future__ import annotations

import contextlib
import os
import socket
import threading
import signal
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


def lost(job_path: Path) -> str | None:
    """Why the run this process works for no longer controls the job (it moved, another run took it, its lease was lost, or it
    can't be read), else None. For a run that is about to change the project on the job's behalf: a controller that was cut off
    while disconnected must not put results in after it comes back."""
    run_id = HELD.get("run_id")
    if not run_id:
        return None
    if getattr(HELD.get("beat"), "lost", False):
        return "its lease on this job was taken by another run"
    import json
    try:
        on_disk = json.loads(Path(job_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "the job's record can't be read, so whether this run still controls it can't be told"
    if not isinstance(on_disk, dict):
        return "the job's record is damaged"
    if on_disk.get("moved_to"):
        return f"the job moved to {on_disk['moved_to']}"
    if other := superseded(on_disk, run_id):
        return f"run {other.get('run_id')} on {other.get('machine')} took over controlling it"
    return None


def _gone(pid: int) -> bool:
    """Whether process `pid` has ended (a zombie, killed and not yet reaped by its parent, has)."""
    if not _pid_alive(pid):
        return True
    import subprocess
    try:
        state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    if not isinstance(state, str):  # not an answer (the call was replaced): never end a process on a guess
        return False
    state = state.strip()
    return not state or state.startswith("Z")


def _started_by(pid: int) -> bool:
    """Whether process `pid` is an ancestor of this one (the run that started it, or a launcher between)."""
    import subprocess
    current = os.getppid()
    for _ in range(12):
        if current == pid:
            return True
        if current <= 1:
            return False
        try:
            out = subprocess.run(["ps", "-o", "ppid=", "-p", str(current)], capture_output=True, text=True, timeout=5).stdout
            current = int(out.strip()) if isinstance(out, str) else 0
        except (OSError, ValueError, subprocess.SubprocessError):
            return False
    return False


END_GRACE_SECONDS = 5.0


def _end_this_process() -> None:
    """End through the ordinary stop, so work that records how it ended when stopped (a wave's task runs) still does; by force when
    that takes too long."""
    os.kill(os.getpid(), signal.SIGTERM)
    time.sleep(END_GRACE_SECONDS)
    os._exit(143)


def _end_when(finished: Callable[[], bool], poll: float, on_orphaned: Callable[[], None] | None, name: str) -> threading.Thread:
    """A thread that ends this process (or calls `on_orphaned`) once `finished()` is true. `thread.stop()` ends the watching, and once
    it has returned the watcher can no longer act, even if it was in the middle of `finished()` at the time: the decision to act and
    `stop()` exclude each other."""
    stopped, deciding = threading.Event(), threading.Lock()

    def watch() -> None:
        while not stopped.wait(poll):
            if finished():
                with deciding:
                    if stopped.is_set():
                        return
                    (on_orphaned or _end_this_process)()
                return

    def stop() -> None:
        with deciding:
            stopped.set()
    thread = threading.Thread(target=watch, daemon=True, name=name)
    thread.stop = stop  # type: ignore[attr-defined]
    thread.start()
    return thread


def end_with_parent(poll: float = 1.0, parent: int | None = None, on_orphaned: Callable[[], None] | None = None) -> threading.Thread:
    """For a process a controlling run started to do part of its work (a task worker): end it as soon as that run is gone. Such a
    process holds no lease of its own; once its parent has died (a crash, a kill) nothing is accepting its result, so carrying on
    only spends the model's time and quota. Exiting closes its pipes, which is what the supervisors around its model processes are
    watching for. `on_orphaned` replaces the exit, for tests."""
    parent = os.getppid() if parent is None else parent
    return _end_when(lambda: os.getppid() != parent or not _pid_alive(parent), poll, on_orphaned, "end-with-parent")


def end_with_owner(owner: int, poll: float = 1.0, on_orphaned: Callable[[], None] | None = None) -> threading.Thread:
    """For a process working under a lease another process holds (a scheduler its run started): end it once that process is gone.
    Nothing renews the lease then, so the work would carry on as an unowned controller until some other run found the lease stale and
    took the job over. The owner is not always the direct parent (a launcher can sit between), so the owner itself is watched."""
    return _end_when(lambda: _gone(owner), poll, on_orphaned, "end-with-lease-owner")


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
    if marker is None:
        return None
    if not isinstance(marker, dict) or not marker.get("run_id"):
        return {"machine": None, "run_id": None, "at": None}  # shared, but unreadable: a run that may still be going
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

    def mutate(job: dict[str, Any]) -> Any:
        if job.get("moved_to"):
            outcome.update(acquired=False, reason="moved", holder=None)
            return private_files.UNCHANGED
        mine = _epoch(job)
        lease = job.get("controller")
        if isinstance(lease, dict) and lease.get("run_id") == run_id:
            if lease.get("machine") == machine and lease.get("pid") != pid and _pid_alive(lease.get("pid")):
                # A process the owner started (it passed its run id down): it works under the owner's lease and neither
                # takes it over nor gives it up.
                outcome.update(acquired=True, lease=lease, inherited=True)
                return private_files.UNCHANGED
            job["controller"] = {**lease, "machine": machine, "pid": pid, "heartbeat_at": now}
            outcome.update(acquired=True, lease=job["controller"])
            return job
        took_over = presumed_abandoned = None
        if lease is not None and not _readable(lease):
            held_epoch = lease.get("owner_epoch") if isinstance(lease, dict) else None
            if not (isinstance(held_epoch, int) and not isinstance(held_epoch, bool) and held_epoch < mine):
                outcome.update(acquired=False, reason="unreadable", holder=lease if isinstance(lease, dict) else None)
                return private_files.UNCHANGED  # whether a run still has this job can't be told: never guessed
        if isinstance(lease, dict) and lease.get("run_id"):
            try:
                held = int(lease.get("owner_epoch"))
            except (TypeError, ValueError):
                held = 0
            if held > mine:
                outcome.update(acquired=False, reason="superseded", holder=lease)
                return private_files.UNCHANGED
            if is_live(lease, machine, now):
                if held >= mine:
                    outcome.update(acquired=False, reason="running", holder=lease)
                    return private_files.UNCHANGED
                took_over = lease  # the job was continued here since: its old controller no longer has authority
            else:
                presumed_abandoned = lease  # silent for a while; that is all that is known, not that it stopped
        job["controller"] = {"run_id": run_id, "machine": machine, "pid": pid, "owner_epoch": mine,
                             "started_at": now, "heartbeat_at": now}
        outcome.update(acquired=True, lease=job["controller"])
        if took_over:
            outcome["took_over"] = took_over
        if presumed_abandoned:
            outcome["presumed_abandoned"] = presumed_abandoned
        return job

    private_files.update_json(Path(job_path), mutate)
    return outcome


def _must_still_exist(job_path: Path) -> None:
    """Raise FileNotFoundError, before anything is written, when the job file is gone (archived or deleted while its run
    held the lease): rewriting the lease must never bring an empty job back."""
    if not Path(job_path).is_file():
        raise FileNotFoundError(str(job_path))


def _readable(lease: Any) -> bool:
    """Whether a lease record says plainly who holds it and how to tell if it still works: a run id, a computer, and a process
    number (on this computer) or a heartbeat time (on another). Anything less is not guessed at."""
    if not isinstance(lease, dict) or not isinstance(lease.get("run_id"), str) or not lease["run_id"]:
        return False
    if not isinstance(lease.get("machine"), str) or not lease["machine"]:
        return False
    if lease["machine"] == machine_name():
        pid = lease.get("pid")
        return isinstance(pid, int) and not isinstance(pid, bool) and pid > 0
    beat_at = lease.get("heartbeat_at")
    return isinstance(beat_at, (int, float)) and not isinstance(beat_at, bool)


def release(job_path: Path, run_id: str) -> None:
    """Give the lease up, if `run_id` still holds it (a controller that was taken over has nothing to give up)."""
    from orchestrator import private_files

    def mutate(job: dict[str, Any]) -> dict[str, Any] | None:
        _must_still_exist(job_path)
        lease = job.get("controller")
        if isinstance(lease, dict) and lease.get("run_id") == run_id:
            job.pop("controller", None)
            return job
        return private_files.UNCHANGED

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
        return private_files.UNCHANGED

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
    "unreadable": ("This job's controlling-run record is damaged, so it can't be told whether another run still has the job. "
                   "Nothing was started. If you are sure nothing is running it, remove its \"controller\" entry from the job file "
                   "and start it again."),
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
        watcher = None
        if first:
            HELD.update(run_id=run_id, beat=_Inherited())
            owner = (got.get("lease") or {}).get("pid")
            if isinstance(owner, int) and not isinstance(owner, bool) and owner > 0 and _started_by(owner):
                watcher = end_with_owner(owner)  # only an owner that started this process: an unrelated one's end says nothing about this work
        try:
            yield True
        finally:
            if watcher:
                watcher.stop()  # the work under the owner's lease is over: nothing more to end with it
            if first:
                HELD.pop("beat", None)
                HELD.pop("run_id", None)
        return
    if took := got.get("took_over"):
        say(f"Took over controlling this job from run {took.get('run_id')} on {took.get('machine')}.")
    if gone := got.get("presumed_abandoned"):
        say(f"Run {gone.get('run_id')} on {gone.get('machine')} has not been heard from since its last heartbeat, so it is treated as "
            "abandoned. That is not confirmation that it stopped: if it is still working it is cut off from this job, and what it "
            "builds from now on is not accepted.")
    if not HELD.get("run_id"):  # the first entry; a run that resumes itself keeps what it has and says nothing new
        run_events.emit("ownership_acquired", job_id=job_id, run_id=run_id, machine=machine_name(),
                        owner_epoch=(got.get("lease") or {}).get("owner_epoch"),
                        took_over_run_id=(took or {}).get("run_id"), took_over_machine=(took or {}).get("machine"),
                        presumed_abandoned_run_id=(got.get("presumed_abandoned") or {}).get("run_id"),
                        presumed_abandoned_machine=(got.get("presumed_abandoned") or {}).get("machine"))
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
