"""Versioned preflight request and SSH transport for verification helpers."""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
from collections.abc import Collection, Iterator, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path

from orchestrator.code_host import origin_url, parse_remote
from orchestrator.verification_attempts import AttemptKey, AttemptStatus
from orchestrator.verification_candidate import Candidate
from orchestrator.verification_placement import PROTOCOL_VERSION, WorkerProbe, helper_policy_blocker

PROBE_TIMEOUT = 600  # a helper's first probe may clone its kept copy's submodules; an unreachable one fails in seconds
MAX_MESSAGE_BYTES = 16_384


def repository_identity(root: Path) -> str:
    origin = origin_url(root)
    if not origin:
        return ""
    parsed = parse_remote(origin)
    if parsed:
        host, path = parsed
        identity = f"{host}/{path.removesuffix('.git')}"
    else:
        identity = origin
    return hashlib.sha256(identity.encode()).hexdigest()


def repository_roots(root: Path) -> str:
    """A fingerprint of the repository's first commits: the same in every copy whatever its remote address, so a
    renamed repository (or one cloned under another URL) is still recognised as the same project. "" when unknown."""
    try:
        roots = subprocess.run(["git", "-C", str(root), "rev-list", "--max-parents=0", "HEAD"], capture_output=True,
                               text=True, timeout=30, check=True).stdout.split()
    except (OSError, subprocess.SubprocessError):
        return ""
    return hashlib.sha256(" ".join(sorted(roots)).encode()).hexdigest() if roots else ""


def project_identity(root: Path, request: Mapping[str, object]) -> str:
    """The identity a helper uses for this request: the asker's when its address identity or its first-commit
    fingerprint matches this copy, else this copy's own (which then won't match, and the request is refused)."""
    mine = repository_identity(root)
    asked = request.get("repository")
    if isinstance(asked, str) and asked and asked == mine:
        return mine
    roots = request.get("roots")
    if isinstance(asked, str) and asked and isinstance(roots, str) and roots and roots == repository_roots(root):
        return asked
    return mine


_ROOTS: dict[str, str] = {}  # repository identity -> first-commit fingerprint, for messages that carry only the identity


def remember_roots(repository: str, roots: str) -> None:
    if repository and roots:
        _ROOTS[repository] = roots


@dataclass(frozen=True)
class ProbeRequest:
    repository: str
    ref: str
    candidate: Candidate
    checks: Mapping[str, str]
    roots: str = ""  # repository_roots on the asking computer

    def to_wire(self) -> dict:
        remember_roots(self.repository, self.roots)
        return {"protocol": PROTOCOL_VERSION, "operation": "probe", **asdict(self)}


def ssh_probe(
    machine: Mapping[str, object], allowed_machines: Collection[str] | None, request: ProbeRequest,
) -> WorkerProbe | None:
    """Ask an explicitly opted-in machine using its configured SSH endpoints."""
    for payload in _responses(machine, allowed_machines, request.to_wire(), timeout=PROBE_TIMEOUT):
        try:
            report = WorkerProbe(**payload)
        except TypeError:
            continue
        if (type(report.protocol) is int and isinstance(report.repository, str)
                and type(report.disk_free_bytes) is int and report.disk_free_bytes >= 0
                and isinstance(report.toolchains, dict)
                and all(isinstance(value, str) for value in report.toolchains.values())
                and type(report.candidate_available) is bool):
            return report
    return None


def ssh_attempt(
    machine: Mapping[str, object], allowed_machines: Collection[str] | None, key: AttemptKey,
    operation: str, *, request: ProbeRequest | None = None,
) -> AttemptStatus | None:
    """Send one lifecycle request. A missing reply leaves the attempt indeterminate."""
    if operation not in ("start", "status", "result", "renew", "cancel") or (operation == "start") != (request is not None):
        raise ValueError("Invalid verification attempt request.")
    if request is not None and (request.repository != key.repository or request.candidate.commit != key.candidate
                                or request.checks != {key.check: key.command_digest}):
        raise ValueError("Verification start does not match the attempt.")
    wire = request.to_wire() if request else {"protocol": PROTOCOL_VERSION, "repository": key.repository}
    wire.update(operation=operation, attempt=asdict(key))
    wire.setdefault("roots", _ROOTS.get(key.repository, ""))
    for payload in _responses(machine, allowed_machines, wire, timeout=15):
        try:
            status = AttemptStatus(**payload)
        except TypeError:
            continue
        if (status.status in ("reserved", "active", "busy", "finished", "expired", "cancelled",
                              "unavailable", "unknown", "conflict")
                and (status.lease_until is None or type(status.lease_until) in (int, float))
                and (status.result is None or isinstance(status.result, dict))):
            return status
    return None


def _responses(
    machine: Mapping[str, object], allowed_machines: Collection[str] | None, wire: dict, *, timeout: int,
    module: str = "orchestrator.scripts.verification_worker", max_bytes: int = MAX_MESSAGE_BYTES, role: str = "check",
) -> Iterator[dict]:
    if task_policy_blocker(machine, allowed_machines) if role == "task" else helper_policy_blocker(machine, allowed_machines):
        return
    targets = machine.get("ssh_target")
    if isinstance(targets, str):
        targets = [targets]
    root = machine.get("repo_path")
    if not isinstance(targets, list) or not isinstance(root, str) or not Path(root).is_absolute():
        return
    from orchestrator.remote_command import python_module
    remote_command = python_module(machine, module, root)
    for target in targets:
        if not isinstance(target, str) or not re.fullmatch(r"[A-Za-z0-9_.@:\[\]-]+", target) or target.startswith("-"):
            continue
        try:
            process = subprocess.run(
                ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "--", target, remote_command],
                input=json.dumps(wire), capture_output=True, text=True, timeout=timeout, check=True,
            )
            if len(process.stdout) > max_bytes:
                continue
            payload = json.loads(process.stdout)
            if isinstance(payload, dict):
                yield payload
        except (OSError, subprocess.SubprocessError, ValueError, TypeError):
            continue


def task_policy_blocker(machine: Mapping[str, object], allowed_machines: Collection[str] | None) -> str | None:
    """Why `machine` may not run plan tasks for this project: it must be an enabled SSH helper opted in with
    `"task_helper": true` (it runs AI with its own sign-ins) and allowed by the job."""
    if machine.get("execution_mode") != "ssh" or machine.get("enabled") is not True or machine.get("task_helper") is not True:
        return "project_policy"
    if allowed_machines and machine.get("name") not in allowed_machines:
        return "job_policy"
    return None


def ssh_lease(
    machine: Mapping[str, object], allowed_machines: Collection[str] | None, operation: str, repository: str,
    role: str = "check", **fields: object,
) -> dict:
    """Ask a helper for, renew or release a lease on its capacity (orchestrator/admission.py, decided by the helper).
    {"ok": bool, "lease_id", "reason"}; an unreachable helper counts as a refusal."""
    wire = {"protocol": PROTOCOL_VERSION, "repository": repository, "operation": operation, **fields}
    wire.setdefault("roots", _ROOTS.get(repository, ""))
    for payload in _responses(machine, allowed_machines, wire, timeout=30, role=role):
        if isinstance(payload.get("ok"), bool):
            return payload
    return {"ok": False, "lease_id": None, "reason": f"{machine.get('name') or 'The helper'} couldn't be reached."}


class RemoteLease:
    """`with RemoteLease(...) as lease:` asks the helper for capacity; `lease.granted` and `lease.reason` say how that
    went. While the block runs the lease is renewed every 10 seconds, and it is released after, however it ends. If
    this computer disappears the helper drops the lease within a minute by itself."""

    def __init__(self, machine: Mapping[str, object], allowed_machines: Collection[str] | None, repository: str,
                 demand: dict, *, kind: str = "check", label: str = "", asker: str = "", roots: str = "") -> None:
        self.machine, self.allowed, self.repository = machine, allowed_machines, repository
        self.request = {"kind": kind, "label": label, "asker": asker, "demand": demand, "roots": roots}
        self.roots = roots
        self.granted, self.reason, self.lease_id = False, "", None
        self._stop = None

    def __enter__(self) -> "RemoteLease":
        import threading
        self.role = "task" if self.request["kind"] == "task" else "check"
        reply = ssh_lease(self.machine, self.allowed, "lease-reserve", self.repository, role=self.role, **self.request)
        self.granted, self.reason, self.lease_id = bool(reply.get("ok")), str(reply.get("reason") or ""), reply.get("lease_id")
        if self.granted:
            self._stop = threading.Event()

            def keep() -> None:
                while not self._stop.wait(10):
                    ssh_lease(self.machine, self.allowed, "lease-renew", self.repository, role=self.role, lease_id=self.lease_id,
                              roots=self.roots)
            threading.Thread(target=keep, name="remote-lease", daemon=True).start()
        return self

    def __exit__(self, *_: object) -> None:
        if self._stop is not None:
            self._stop.set()
            ssh_lease(self.machine, self.allowed, "lease-release", self.repository, role=self.role, lease_id=self.lease_id,
                      roots=self.roots)
