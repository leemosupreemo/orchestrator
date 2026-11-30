"""Capability checks and finish-time estimates for checks split between the owner and its helpers."""
from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from itertools import product
from statistics import median

PROTOCOL_VERSION = 1
MINIMUM_SAMPLES = 3


@dataclass(frozen=True)
class WorkerProbe:
    protocol: int
    repository: str
    disk_free_bytes: int
    toolchains: Mapping[str, str]
    candidate_available: bool


def helper_policy_blocker(machine: Mapping[str, object], allowed_machines: Collection[str] | None) -> str | None:
    if machine.get("execution_mode") != "ssh" or machine.get("enabled") is not True \
            or machine.get("verification_helper") is not True:
        return "project_policy"
    if allowed_machines and machine.get("name") not in allowed_machines:
        return "job_policy"
    return None


def helper_blockers(
    machine: Mapping[str, object], allowed_machines: Collection[str] | None, probe: WorkerProbe | None,
    *, repository: str, minimum_disk_bytes: int, expected_toolchains: Mapping[str, str],
) -> tuple[str, ...]:
    """Check project and job policy before interpreting a helper's capability report."""
    if policy := helper_policy_blocker(machine, allowed_machines):
        return (policy,)
    if probe is None:
        return ("unreachable",)
    blockers = []
    if probe.protocol != PROTOCOL_VERSION:
        blockers.append("protocol")
    if probe.repository != repository:
        blockers.append("repository")
    if probe.disk_free_bytes < minimum_disk_bytes:
        blockers.append("disk")
    if not probe.candidate_available:
        blockers.append("candidate")
    blockers.extend(f"toolchain:{check}" for check, version in expected_toolchains.items()
                    if probe.toolchains.get(check) != version)
    return tuple(blockers)


@dataclass(frozen=True)
class CheckTiming:
    seconds: tuple[float, ...] = ()

    def estimate(self) -> float | None:
        return median(self.seconds) if len(self.seconds) >= MINIMUM_SAMPLES else None


@dataclass(frozen=True)
class MachineOffer:
    name: str
    # Membership means eligible. An empty sample list means eligible but uncalibrated.
    checks: Mapping[str, CheckTiming]
    setup: CheckTiming
    queue_seconds: float = 0


@dataclass(frozen=True)
class Placement:
    assignments: tuple[str, ...] | None
    seconds: float | None
    local_seconds: float | None
    reason: str


MAX_ARRANGEMENTS = 5000  # beyond this many machine-per-check arrangements, assign greedily instead of comparing all


def _finish_time(
    checks: tuple[str, ...], assignment: tuple[str, ...], machines: Mapping[str, MachineOffer],
) -> float | None:
    """When the last machine finishes: each machine's queue and setup once, then its checks one after another."""
    finish: dict[str, float] = {}
    for check, name in zip(checks, assignment, strict=True):
        machine = machines[name]
        estimate = machine.checks[check].estimate()
        if estimate is None:
            return None
        if name not in finish:
            setup = machine.setup.estimate()
            if setup is None:
                return None
            finish[name] = machine.queue_seconds + setup
        finish[name] += estimate
    return max(finish.values())


def _greedy(checks: tuple[str, ...], choices: list[list[str]], machines: Mapping[str, MachineOffer]) -> tuple[str, ...] | None:
    """Longest check first, each to the machine that would finish it soonest. None when an estimate is missing."""
    order = sorted(range(len(checks)), key=lambda i: -max((machines[n].checks[checks[i]].estimate() or 0) for n in choices[i]))
    finish: dict[str, float] = {}
    assignment: list[str | None] = [None] * len(checks)
    for i in order:
        best = None
        for name in choices[i]:
            estimate, setup = machines[name].checks[checks[i]].estimate(), machines[name].setup.estimate()
            if estimate is None or setup is None:
                return None
            done = finish.get(name, machines[name].queue_seconds + setup) + estimate
            if best is None or done < best[0]:
                best = (done, name)
        finish[best[1]] = best[0]
        assignment[i] = best[1]
    return tuple(assignment)  # type: ignore[arg-type]


def choose_placement(
    checks: tuple[str, ...], owner: MachineOffer, helper: MachineOffer | None = None,
    helpers: tuple[MachineOffer, ...] = (),
) -> Placement:
    """Place each check on the owner or a helper, against the owner-only baseline. A helper is used for speed only
    when it saves more than 10 seconds and 10%, or when only a helper can run a check."""
    machines = {owner.name: owner}
    for offer in ((helper,) if helper is not None else ()) + tuple(helpers):
        if offer.name in machines:
            raise ValueError("Each verification machine needs its own name.")
        machines[offer.name] = offer
    choices = [[name for name, machine in machines.items() if check in machine.checks] for check in checks]
    if any(not options for options in choices):
        return Placement(None, None, None, "no_eligible_placement")
    local = tuple(owner.name for _ in checks)
    arrangements = 1
    for options in choices:
        arrangements *= len(options)
    if arrangements <= MAX_ARRANGEMENTS:
        predictions = {assignment: _finish_time(checks, assignment, machines) for assignment in product(*choices)}
    else:
        greedy = _greedy(checks, choices, machines)
        predictions = {assignment: _finish_time(checks, assignment, machines) for assignment in {local, greedy} - {None}
                       if all(n in choices[i] for i, n in enumerate(assignment))}
        if not predictions:
            return Placement(None, None, None, "no_eligible_placement")

    local_seconds = predictions.get(local)
    measured = [(seconds, assignment) for assignment, seconds in predictions.items() if seconds is not None]
    if local not in predictions:
        if measured:
            seconds, assignment = min(measured, key=lambda option: option[0])
        else:
            assignment, seconds = next(iter(predictions)), None
        return Placement(assignment, seconds, None, "helper_required")

    if local_seconds is None:
        return Placement(local, None, None, "insufficient_timing")
    fastest_seconds, fastest = min(measured, key=lambda option: option[0])
    if local_seconds - fastest_seconds > max(10, local_seconds * 0.1):
        return Placement(fastest, fastest_seconds, local_seconds, "faster_finish")
    if len(measured) < len(predictions):
        return Placement(local, local_seconds, local_seconds, "insufficient_timing")
    return Placement(local, local_seconds, local_seconds, "owner_preferred")
