#!/usr/bin/env python3
from __future__ import annotations

import argparse
import os
import shlex
import subprocess
import sys
import time
from copy import deepcopy
from pathlib import Path
from typing import Any

from common import CONFIG_DIR, ROOT, is_disk_full_error, now_iso, read_json, run, write_json, print_phase
from model_registry import get_model
from orchestrator import job_files, local_references
from orchestrator.run_check import MIN_DISK_GB, equivalent_model_names, model_names_overlap  # noqa: F401
from probe_machine import load_machines, probe_machine
from worker_tools import remote_env_prefix, remote_import_check_command


RESOURCE_PROFILES = {
    "reasoning",
    "implementation",
    "build_test",
    "review",
    "heavy_build",
    "light_fix",
}


def load_machines() -> list[dict[str, Any]]:
    from orchestrator.project_setup import update_ready_models

    config = read_json(CONFIG_DIR / "machines.json")
    machines = [machine for machine in config["machines"] if machine.get("enabled", True)]
    update_ready_models(ROOT, machines)
    return machines


def load_job(job_path: Path) -> dict[str, Any]:
    return read_json(job_path)


def synthetic_group_for_job(job: dict[str, Any]) -> dict[str, Any]:
    job_type = job.get("type", "feature-plan")
    if job_type == "feature-plan" and not job.get("approved"):
        kind = "planning"
        resource_profile = "reasoning"
    elif job_type == "bug-investigate":
        kind = "investigation"
        resource_profile = "reasoning"
    elif job_type == "quick-fix":
        kind = "implementation"
        resource_profile = "implementation"
    else:
        kind = "implementation"
        resource_profile = "implementation"

    title = job.get("title", "Untitled Job")
    return {
        "group_id": "MAIN",
        "title": title,
        "kind": kind,
        "resource_profile": resource_profile,
        "preferred_roles": ["worker"],
        "preferred_models": [job.get("builder", "gemini-3.1-pro-preview")],
        "depends_on": [],
        "tasks": [title],
        "status": "pending",
        "assigned_machine": None,
        "assigned_model": None,
        "branch": job.get("branch"),
        "worktree_path": None,
        "artifacts": {},
        "synthetic": True,
    }


def normalize_job(job: dict[str, Any]) -> dict[str, Any]:
    normalized = deepcopy(job)
    if "type" not in normalized:
        if normalized.get("source") == "manual" or "repro_steps" in normalized.get("plan", {}):
            normalized["type"] = "bug-fix"
        elif normalized.get("source") == "quick" or "quick" in normalized.get("job_id", ""):
            normalized["type"] = "quick-fix"
        else:
            normalized["type"] = "feature-plan"

    if not normalized.get("task_groups"):
        normalized["task_groups"] = [synthetic_group_for_job(normalized)]
    normalized.setdefault("dispatch_history", [])

    builder = normalized.get("builder", "gemini-3.1-pro-preview")
    for group in normalized["task_groups"]:
        group.setdefault("depends_on", [])
        group.setdefault("preferred_roles", ["worker"])
        group.setdefault("preferred_models", [builder])
        group.setdefault("status", "pending")
        group.setdefault("assigned_machine", None)
        group.setdefault("assigned_model", None)
        group.setdefault("branch", None)
        group.setdefault("worktree_path", None)
        group.setdefault("tasks", [])
        group.setdefault("artifacts", {})
        profile = group.get("resource_profile", "implementation")
        if profile not in RESOURCE_PROFILES:
            raise ValueError(f"Unsupported resource profile: {profile}")

    return normalized


def group_index(job: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {group["group_id"]: group for group in job["task_groups"]}


def ready_groups(job: dict[str, Any]) -> list[dict[str, Any]]:
    indexed = group_index(job)
    ready: list[dict[str, Any]] = []
    for group in job["task_groups"]:
        if group["status"] not in {"pending", "scheduled"}:
            continue
        if all(indexed[dependency]["status"] == "completed" for dependency in group.get("depends_on", [])):
            ready.append(group)
    return ready


def machine_supports_model(machine: dict[str, Any], candidate: str) -> bool:
    return any(model_names_overlap(candidate, machine_model) for machine_model in machine.get("models", []))


def model_allowed(candidate: str, allowed_models: list[str] | None) -> bool:
    if not allowed_models:
        return True
    return any(model_names_overlap(candidate, allowed_model) for allowed_model in allowed_models)


def compatible_model(candidate: str, machine: dict[str, Any], allowed_models: list[str] | None) -> bool:
    return machine_supports_model(machine, candidate) and model_allowed(candidate, allowed_models)


def choose_model(group: dict[str, Any], machine: dict[str, Any], job: dict[str, Any]) -> str:
    allowed = job.get("allowed_models")

    for candidate in group.get("preferred_models", []):
        if compatible_model(candidate, machine, allowed):
            return candidate

    fallback_by_profile = {
        "reasoning": job.get("planner"),
        "review": job.get("reviewer"),
    }
    fallback = fallback_by_profile.get(group["resource_profile"], job.get("builder"))
    if fallback and compatible_model(fallback, machine, allowed):
        return fallback

    builder = job.get("builder")
    if builder and compatible_model(builder, machine, allowed):
        return builder

    if allowed:
        for candidate in allowed:
            if machine_supports_model(machine, candidate):
                return candidate
    else:
        machine_models = machine.get("models", [])
        if machine_models:
            return machine_models[0]

    machine_models_text = ", ".join(machine.get("models", [])) or "none"
    allowed_text = ", ".join(allowed) if allowed else "unrestricted"
    raise RuntimeError(
        f"No compatible models found on machine {machine['name']} "
        f"(machine models: {machine_models_text}; allowed models: {allowed_text})."
    )


class NoComputer(RuntimeError):
    """No computer can take the job. `reason` says so for the person, computer by computer; the message is for the log."""

    def __init__(self, message: str, ineligible: list[tuple[dict[str, Any], str]]) -> None:
        super().__init__(message)
        self.reason = why_no_computer(ineligible)


def why_no_computer(ineligible: list[tuple[dict[str, Any], str]]) -> str:
    def plain(reason: str) -> str:
        if reason.startswith("No compatible models found"):
            return "none of the AI models this job may use is set up on it"
        for start, said in (("Missing required CLIs: ", "it's missing "), ("Requirements not met: doesn't have ", "it doesn't have "),
                            ("Not in allowed set", "this job isn't allowed to use it"), ("Helps with checks only", "it only helps with checks"),
                            ("Ran out of disk space", "it ran out of disk space")):
            if reason.startswith(start):
                return said + (reason[len(start):] if said.endswith(" ") or start.endswith(" ") else "")
        return reason.strip().rstrip(".")
    said = [f"{machine['name']}: {plain(reason)}." for machine, reason in ineligible]
    if not said:
        return "No computer is set up to take jobs."
    return " ".join(["No computer could take this job.", *said[:3], *([f"And {len(said) - 3} more."] if len(said) > 3 else [])])


def format_ineligible_machines(ineligible: list[tuple[dict[str, Any], str]]) -> str:
    if not ineligible:
        return ""
    lines = ["Ineligible machines:"]
    for machine, reason in ineligible:
        lines.append(f"  - {machine['name']}: {reason}")
    return "\n".join(lines)


STICKINESS_BONUS = 150.0  # Strong preference for remaining on previous machine to preserve state
LOW_DISK_THRESHOLD = 30 # Threshold for applying penalties

def score_machine(machine: dict[str, Any], probe: dict[str, Any], group: dict[str, Any], previously_assigned: str | None = None) -> tuple[float, list[str]]:
    if not probe.get("reachable"):
        return -9999, ["Machine unreachable"]
    if not probe.get("repo_exists"):
        return -9999, ["Repo path missing on machine"]

    base_priority = float(machine.get("priority", 0))
    components = [f"{base_priority:+.1f} (base priority)"]
    score = base_priority
    
    # 0. Stickiness Bonus (Resuming)
    if previously_assigned and machine["name"] == previously_assigned:
        score += STICKINESS_BONUS
        components.append(f"{STICKINESS_BONUS:+.1f} (stickiness bonus: previously assigned)")

    profile = group["resource_profile"]
    tags = set(machine.get("tags", []))
    hw = probe.get("hw", {})
    disk_free = probe.get("disk_free_gb", 0)

    # 1. Disk Space Safety Check
    if profile in {"heavy_build", "build_test", "implementation"} and disk_free < MIN_DISK_GB:
        return -9999, [f"Insufficient disk space ({disk_free}GB free, need {MIN_DISK_GB}GB)"]

    # 2. Disk Space Penalty
    if disk_free < LOW_DISK_THRESHOLD:
        penalty = (LOW_DISK_THRESHOLD - disk_free) * 5
        score -= penalty
        components.append(f"-{penalty:.1f} (low disk space: {disk_free}GB)")

    # 3. Compute Power Bonus (Cores)
    logical_cores = hw.get("logical_cores", 4)
    if profile in {"heavy_build", "build_test", "implementation"}:
        # Favor machines with more cores for parallel compilation
        core_bonus = (logical_cores - 4) * 10
        if core_bonus != 0:
            score += core_bonus
            components.append(f"{core_bonus:+.1f} (compute capacity: {logical_cores} cores)")
    
    # 4. Processor Architecture Bonus
    cpu_model = hw.get("cpu_model", "").upper()
    if "M1" in cpu_model or "M2" in cpu_model or "M3" in cpu_model:
        score += 20
        components.append("+20.0 (Apple Silicon bonus)")
        if "PRO" in cpu_model or "MAX" in cpu_model or "ULTRA" in cpu_model:
            score += 30
            components.append("+30.0 (Pro/Max/Ultra tier bonus)")

    # 5. Memory & Current Load
    if profile in {"heavy_build", "build_test", "implementation"} and machine.get("supports_xcode"):
        score += 40
        components.append("+40.0 (xcode build capability)")
    if profile in {"reasoning", "review"} and "interactive" in tags:
        score += 20
        components.append("+20.0 (interactive reasoning bonus)")

    mem_bonus = min(probe.get("mem_free_mb", 0) / 1000, 20)
    score += mem_bonus
    components.append(f"{mem_bonus:+.1f} (free memory bonus)")
    
    if probe.get("active_ai_jobs", 0) > 0:
        penalty = probe["active_ai_jobs"] * 25
        score -= penalty
        components.append(f"-{penalty:.1f} ({probe['active_ai_jobs']} active AI jobs)")
        
    if probe.get("active_xcodebuild_count", 0) > 0:
        penalty = probe["active_xcodebuild_count"] * 30
        score -= penalty
        components.append(f"-{penalty:.1f} ({probe['active_xcodebuild_count']} active builds)")
        
    if probe.get("active_simulator_count", 0) > 0:
        penalty = probe["active_simulator_count"] * 15
        score -= penalty
        components.append(f"-{penalty:.1f} ({probe['active_simulator_count']} active simulators)")
        
    if probe.get("cpu_load_1m", 0.0) > 1.0:
        penalty = probe["cpu_load_1m"] * 5
        score -= penalty
        components.append(f"-{penalty:.1f} (high CPU load)")

    if "tailscale" in tags:
        score -= 5
        components.append("-5.0 (tailscale latency penalty)")

    preferred_roles = set(group.get("preferred_roles", []))
    if preferred_roles and not preferred_roles.intersection(machine.get("roles", [])):
        score -= 50
        components.append("-50.0 (missing preferred roles)")

    max_jobs = machine.get("max_concurrent_jobs")
    if max_jobs is not None and probe.get("active_ai_jobs", 0) >= max_jobs:
        score -= 100
        components.append("-100.0 (at max job capacity)")

    if machine.get("interactive_reserved") and profile not in {"reasoning", "review"}:
        score -= 100
        components.append("-100.0 (reservation penalty for heavy task)")

    return score, components


def computer_name(job: dict[str, Any], machine: dict[str, Any]) -> str:
    """What an SSH machine calls itself, which is how local references name it; its name in machines.json can be anything."""
    label = str(machine["name"])
    known = {c.lower() for ref in local_references.needed(job) for c in local_references.computers(ref)}
    if not known or label.lower() in known:
        return label
    from orchestrator import workspace_readiness
    return str(workspace_readiness.remote(machine).get("computer") or label)


def choose_machine_and_model(job: dict[str, Any], group: dict[str, Any], machines: list[dict[str, Any]], previously_assigned: str | None = None) -> tuple[dict[str, Any], dict[str, Any], str]:
    candidates: list[tuple[float, dict[str, Any], dict[str, Any], str, list[str]]] = []
    ineligible: list[tuple[dict[str, Any], str]] = []
    
    # Restrict to allowed machines if specified in job
    allowed_names = job.get("allowed_machines")
    
    from orchestrator import machine_fit, workspace_readiness
    wanted = machine_fit.requirements(job, ROOT)
    out_of_space = {str(i.get("machine")): i for i in job.get("machine_issues") or [] if isinstance(i, dict)}
    for machine in machines:
        if allowed_names and machine["name"] not in allowed_names:
            ineligible.append((machine, "Not in allowed set for this job"))
            continue
        if machine.get("takes_jobs") is False:  # a helper only: checks and explain mode, never a whole job
            ineligible.append((machine, "Helps with checks only (takes_jobs is false)"))
            continue
        here = machine.get("execution_mode", "local") == "local"
        if lacks := local_references.start_block(job, "" if here else computer_name(job, machine), local_references.helper_names(machines) if here else ()):
            ineligible.append((machine, lacks))
            continue
        if wanted:
            facts = machine_fit.facts_here(ROOT) if here else workspace_readiness.remote(machine).get("facts") or {}
            if lacks := machine_fit.lacking(facts, wanted):  # nothing that speaks for a computer outweighs this
                ineligible.append((machine, f"Requirements not met: doesn't have {', '.join(machine_fit.name_of(n) for n in lacks)}"))
                continue
        if machine["name"] in out_of_space:
            ineligible.append((machine, "Ran out of disk space earlier on this job"))
            continue
            
        probe = probe_machine(machine)
        try:
            model = choose_model(group, machine, job)
        except RuntimeError as exc:
            ineligible.append((machine, str(exc)))
            continue
            
        # Dependency check for the selected model
        from model_registry import get_model
        m_meta = get_model(model)
        if m_meta:
            missing_bins = [b for b in m_meta.required_clis if not probe.get("binaries", {}).get(b, True)]
            if missing_bins:
                ineligible.append((machine, f"Missing required CLIs: {', '.join(missing_bins)}"))
                continue

        score, components = score_machine(machine, probe, group, previously_assigned=previously_assigned)
        if score <= -9999:
            ineligible.append((machine, components[0] if components else "Machine rejected by scheduler"))
            continue
        candidates.append((score, machine, probe, model, components))

    # Print Ineligible machines
    if ineligible:
        print("\n--- Ineligible Machines ---")
        for machine, reason in ineligible:
            print(f"  ❌ {machine['name']:15} | {reason}")
    
    if not candidates:
        details = format_ineligible_machines(ineligible)
        message = "No eligible machines available for scheduling."
        if details:
            message = f"{message}\n{details}"
        raise NoComputer(message, ineligible)

    candidates.sort(key=lambda candidate: candidate[0], reverse=True)

    print("\n--- Scheduling Scoreboard ---")
    for i, (score, machine, probe, model, components) in enumerate(candidates):
        marker = "🏆 WINNER" if i == 0 else f"#{i+1}"
        status_line = f"  {marker:9} | {machine['name']:15}: {score:6.1f} pts"
        if score < -500:
            status_line += f" (Reason: {components[0]})"
        print(status_line)
        for comp in components:
            print(f"      {comp}")
            
    if ineligible:
        print("\n  [Ineligible Machines]")
        for machine, reason in ineligible:
            print(f"  - {machine['name']:15}: {reason}")

    score, machine, probe, model, _ = candidates[0]
    print(f"\nDispatching to {machine['name']} using {model}")
    
    return machine, probe, model


def assign_group(job: dict[str, Any], group_id: str, machine: dict[str, Any], probe: dict[str, Any], model: str) -> dict[str, Any]:
    for group in job["task_groups"]:
        if group["group_id"] != group_id:
            continue
        group["assigned_machine"] = machine["name"]
        group["assigned_model"] = model
        group["status"] = "scheduled"
        assignment = {
            "group_id": group_id,
            "machine": machine["name"],
            "model": model,
            "resource_profile": group["resource_profile"],
            "scheduled_at": now_iso(),
            "probe": probe,
        }
        job["assigned_machine"] = machine["name"]
        job["assigned_model"] = model
        job["updated_at"] = now_iso()
        job["dispatch_history"].append(assignment)
        return assignment

    raise KeyError(f"Unknown group id: {group_id}")


def schedule_ready_group(
    job: dict[str, Any],
    machines: list[dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], str, dict[str, Any]]:
    from orchestrator.job_scope import NONPRODUCTION_TYPES
    if job.get("type") in NONPRODUCTION_TYPES:
        machines = [machine for machine in machines if machine.get("execution_mode") == "local"]
        if not machines:
            raise RuntimeError("Design and Tests jobs require a local worker.")
    groups = ready_groups(job)

    if not groups:
        raise RuntimeError("No ready task groups available for scheduling.")
    if len(job["task_groups"]) > 1:
        raise RuntimeError("Phase 1 scheduler supports single-group jobs only.")

    group = groups[0]
    prev_machine = group.get("assigned_machine") or job.get("assigned_machine")
    machine, probe, model = choose_machine_and_model(job, group, machines, previously_assigned=prev_machine)
    assignment = assign_group(job, group["group_id"], machine, probe, model)
    return group, machine, probe, model, assignment


def get_local_git_state() -> dict[str, Any]:
    try:
        branch = subprocess.check_output(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=str(ROOT), text=True).strip()
        head_hash = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=str(ROOT), text=True).strip()
        status = subprocess.check_output(["git", "status", "--porcelain"], cwd=str(ROOT), text=True).strip()
        return {"branch": branch, "hash": head_hash, "dirty": len(status) > 0}
    except:
        return {"branch": "unknown", "hash": "unknown", "dirty": False}

def _local_paths(*args: str) -> list[str] | None:
    """File names from a `git ... -z` command in the project folder, or None when git can't answer."""
    result = subprocess.run(["git", *args], cwd=str(ROOT), capture_output=True, text=True, check=False)
    return [name for name in result.stdout.split("\0") if name] if result.returncode == 0 else None


def mirror_uncommitted(ssh_target: str, remote_repo: str, remote_hash: str | None) -> None:
    """Puts this folder's files, uncommitted ones included, on the other computer without destroying anything there:
    its own uncommitted work is stashed first, only files git tracks or would add are sent (plus the project's settings),
    and the only files removed are ones its commit tracks that are gone here. Raises RuntimeError if its work can't be
    set aside, before anything there is touched."""
    repo = shlex.quote(remote_repo)
    label = f"orchestrator-kept-before-sync-{int(time.time())}"
    stash = f"git stash push --include-untracked -m {label}"
    # Orchestrator's own folder stays put either way. Git refuses to be told to exclude a folder it already ignores.
    keep = f"cd {repo} && if git check-ignore -q .orchestrator/; then {stash}; else {stash} -- . ':(exclude).orchestrator'; fi"
    kept = subprocess.run(["ssh", ssh_target, keep], capture_output=True, text=True, check=False)
    if kept.returncode != 0:
        raise RuntimeError("Its uncommitted changes couldn't be set aside, so nothing there was changed: "
                           f"{(kept.stderr or kept.stdout).strip()[-300:]}")
    if label in kept.stdout:
        print(f"      - Its own uncommitted changes are kept in a git stash named {label} (`git stash list` there).")

    names = _local_paths("ls-files", "-z", "--cached", "--others", "--exclude-standard")
    if names is None:
        raise OSError("git couldn't list the project's files")
    # Folders are submodules: their contents are left alone, since the stash above doesn't cover them.
    files = [n for n in names if not n.startswith(".orchestrator/") and ((ROOT / n).is_symlink() or (ROOT / n).is_file())]
    if (ROOT / ".orchestrator" / "project.json").is_file():
        files.append(".orchestrator/project.json")
    subprocess.run(["rsync", "-az", "--from0", "--files-from=-", f"{ROOT}/", f"{ssh_target}:{remote_repo}/"],
                   input="\0".join(files), check=True, capture_output=True, text=True)

    gone_since = ["diff", "-z", "--name-only", "--no-renames", "--diff-filter=D"]
    gone = _local_paths(*gone_since, remote_hash) if remote_hash and remote_hash != "unknown" else None
    if gone is None:  # its commit isn't known here: only what was deleted since this folder's own commit
        gone = _local_paths(*gone_since, "HEAD") or []
    if gone:
        names = " ".join(shlex.quote(n) for n in gone)
        subprocess.run(["ssh", ssh_target, f"cd {repo} && for f in {names}; do [ -d \"$f\" ] || rm -f -- \"$f\"; done"],
                       check=True, capture_output=True, text=True)


def sync_code_to_remote(machine: dict[str, Any], local_state: dict[str, Any], remote_probe: dict[str, Any]) -> bool:
    """Ensures remote machine is synced with local code state."""
    ssh_target = remote_probe.get("active_ssh_target") or machine.get("ssh_target")
    if isinstance(ssh_target, list):
        ssh_target = ssh_target[0]
    
    remote_repo = machine["repo_path"]
    
    remote_branch = remote_probe.get("git_branch")
    remote_hash = remote_probe.get("git_head_hash")
    
    if remote_branch == local_state["branch"] and remote_hash == local_state["hash"] and not local_state["dirty"]:
        print(f"      - {machine['name']} is already perfectly in sync.")
        return True

    print(f"      - Synchronizing code to {machine['name']}...")
    
    # 1. If local is dirty, we copy the files across (the only way uncommitted work travels)
    if local_state["dirty"]:
        print(f"      - Local changes detected. Copying them across...")
        try:
            mirror_uncommitted(ssh_target, remote_repo, remote_hash)
            print(f"      - Files copied.")
            return True
        except RuntimeError as e:
            print(f"      - ❌ {e}")
            return False
        except Exception as e:
            print(f"      - Copying failed: {e}. Falling back to git...")

    # 2. Git-based sync (Push/Pull)
    print(f"      - Pushing local branch '{local_state['branch']}' to origin...")
    try:
        subprocess.run(["git", "push", "origin", local_state["branch"]], check=True, capture_output=True)
        print(f"      - Pulling on {machine['name']}...")
        remote_cmd = f"cd '{remote_repo}' && git fetch origin && git checkout '{local_state['branch']}' && git pull origin '{local_state['branch']}'"
        subprocess.run(["ssh", ssh_target, remote_cmd], check=True, capture_output=True)
        print(f"      - Git sync successful.")
        return True
    except Exception as e:
        print(f"      - Git sync failed: {e}")
        return False


def send_uploads(job: dict[str, Any], ssh_target: str, remote_repo: str) -> None:
    """Send the job's uploads with it: they aren't part of the code. One that is there already is left as it is."""
    paths = [p for p in job_files.uploads(job) if (ROOT / p).is_file()]
    if paths:
        subprocess.run(["rsync", "-az", "--ignore-existing", "--from0", "--files-from=-", f"{ROOT}/", f"{ssh_target}:{remote_repo}/"],
                       input="\0".join(paths), text=True, check=True)


def verify_remote_worker_package(machine: dict[str, Any], ssh_target: str) -> bool:
    print(f"      - Checking orchestrator package on {machine['name']}...")
    result = run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", ssh_target, remote_import_check_command(machine)],
        cwd=ROOT,
        check=False,
    )
    if result.returncode == 0:
        return True

    print(f"\n❌ CRITICAL: Orchestrator package is not available on {machine['name']}.")
    print(f"   Run: orchestrator worker-install --machine {machine['name']}")
    return False


def remote_runtime_dir(machine: dict[str, Any]) -> str:
    return machine.get("orchestrator_runtime_dir") or ".orchestrator"

def dispatch_job(job_path: Path, machine: dict[str, Any], remote_probe: dict[str, Any], dry_run: bool, resume: bool = False) -> None:
    if dry_run:
        return

    if machine["execution_mode"] == "local":
        # Through the same door as the worker: its own worktree when it builds alongside another job, else the project
        # folder once it's free. Calling execute_job here skipped that, so two jobs could build in one folder at once.
        from worker_run import run_local
        if code := run_local(job_path, resume=resume):
            raise RuntimeError(f"The job's worker ended with exit code {code}.")
        return

    from orchestrator.job_scope import NONPRODUCTION_TYPES
    if read_json(job_path).get("type") in NONPRODUCTION_TYPES:
        raise RuntimeError("Design and Tests jobs require a local worker.")
    remote_repo = machine["repo_path"]
    job_basename = job_path.name
    ssh_target = remote_probe.get("active_ssh_target") or machine.get("ssh_target")
    if isinstance(ssh_target, list):
        ssh_target = ssh_target[0]

    if not verify_remote_worker_package(machine, ssh_target):
        sys.exit(1)

    # Sync code after validating the worker can run the package.
    print_phase("scheduling", subtext=f"syncing code to {machine['name']}")
    local_state = get_local_git_state()
    success = sync_code_to_remote(machine, local_state, remote_probe)
    
    if not success:
        print(f"\n❌ CRITICAL: Could not synchronize code to {machine['name']}.")
        print("   Aborting dispatch to prevent execution on inconsistent state.")
        sys.exit(1)

    runtime_dir = remote_runtime_dir(machine)
    remote_inbox = f"{runtime_dir}/jobs/inbox"

    print(f"      - Creating remote inbox directory on {machine['name']}...")
    run(["ssh", ssh_target, f"mkdir -p '{remote_repo}/{remote_inbox}'"], cwd=ROOT)
    
    print(f"      - Uploading job file {job_basename} to {machine['name']}...")
    run(["scp", str(job_path), f"{ssh_target}:{remote_repo}/{remote_inbox}/"], cwd=ROOT)
    send_uploads(read_json(job_path), ssh_target, remote_repo)
    
    print(f"      - Triggering remote worker run on {machine['name']}...")
    # Use -t for pseudo-tty to see colored output/real-time logs as they happen
    remote_job_path = f"{remote_repo}/{remote_inbox}/{job_basename}"
    resume_flag = " --resume" if resume else ""
    try:
        run(
            [
                "ssh",
                "-t", # Force TTY for real-time streaming and color
                ssh_target,
                f"cd '{remote_repo}' && {remote_env_prefix(machine)} python3 -m orchestrator.scripts.worker_run '{remote_inbox}/{job_basename}'{resume_flag}",
            ],
            cwd=ROOT,
            capture=False # Don't buffer output; stream it directly to dev console
        )
    finally:
        print(f"      - Downloading updated job state from {machine['name']}...")
        sync_result = run(["scp", f"{ssh_target}:{remote_job_path}", str(job_path)], cwd=ROOT, check=False)
        if sync_result.returncode != 0:
            print(f"      - Warning: Could not download updated job state from {machine['name']}.")


def ran_out_of_disk(job: dict[str, Any]) -> bool:
    """The job stopped because the machine it was on ran out of disk space."""
    return job.get("status") == "human-needed" and is_disk_full_error(str(job.get("last_error") or ""))


def skip_full_machine(job_path: Path, job: dict[str, Any], machine_name: str) -> dict[str, Any]:
    """Remember that `machine_name` ran out of disk space for this job, so the next scheduling passes over it."""
    issues = [i for i in job.get("machine_issues") or [] if isinstance(i, dict) and i.get("machine") != machine_name]
    issues.append({"machine": machine_name, "reason": "ran out of disk space", "at": now_iso()})
    job["machine_issues"] = issues
    job["updated_at"] = now_iso()
    write_json(job_path, job)
    return job


def pause_for_machine(job_path: Path, job: dict[str, Any]) -> bool:
    """No computer set up here has what the job needs: offer it to the person's others, or say what is missing. False when that isn't why."""
    from orchestrator import blockers, build_tools, machine_fit
    blocker = machine_fit.blocker_here(job, ROOT) or blockers.missing_tool_blocker(build_tools.missing_project_tools(machine_fit._config(ROOT)))
    if not blocker:
        return False
    from worker_run import pause_on_blocker
    pause_on_blocker(job_path, job, blocker, job.get("issue_number"))
    return True


def blocked_by_machine(job: dict[str, Any]) -> bool:
    """The job stopped for something the computer it was on lacks, and isn't on its way to another of the person's computers."""
    from orchestrator import machine_fit
    return job.get("status") == "human-needed" and machine_fit.movable(job.get("blocker")) and not job.get("handover")


def main() -> None:
    """Assign the job to a computer and start it. It changes the job, so it takes the job's controlling-run lease first
    (the worker it starts works under the same one) and starts nothing while another run controls the job."""
    parser = argparse.ArgumentParser()
    parser.add_argument("job_file")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--resume", action="store_true", help="Resume on the previously assigned machine")
    args = parser.parse_args()
    if args.dry_run or not Path(args.job_file).is_file():
        return _schedule(args)
    from orchestrator import controller_lease
    try:
        code = controller_lease.run_controlled(Path(args.job_file).resolve(), lambda: _schedule(args))
    except Exception as exc:
        if not isinstance(exc, NoComputer):
            note_failed_start(Path(args.job_file))
        raise
    if code == 2:
        sys.exit(2)


def note_failed_start(job_path: Path) -> None:
    """Keep on a job that never got going that its start failed, or it would still say it is ready to build (dependencies.py)."""
    try:
        job = load_job(job_path)
        if job.get("status") == "planned":
            job["start_failed"] = {"at": time.time()}
            write_json(job_path, job)
    except (OSError, ValueError):
        pass  # the error that stopped it is the one to report


def _schedule(args: argparse.Namespace) -> None:

    print_phase("scheduling")
    job_path = Path(args.job_file)
    job = normalize_job(load_job(job_path))
    from orchestrator import oversight
    if why := oversight.dispatch_block(job, ROOT, resuming=args.resume):  # this computer or another: never without a current approval
        print(f"\n⛔ Not scheduled: {why}", flush=True)
        sys.exit(2)
    from orchestrator import free_ai
    machines = free_ai.with_installed(job, ROOT, load_machines())
    tried: set[str] = set()

    while True:
        try:
            group, machine, _probe, _model, assignment = schedule_ready_group(job, machines)
        except RuntimeError as exc:
            if not args.dry_run and pause_for_machine(job_path, job):
                return
            if job.get("machine_issues"):  # every machine is full or unavailable: say so on the job, not just in the log
                job["last_error"] = f"{exc}\nMachines that ran out of disk space: {', '.join(i['machine'] for i in job['machine_issues'])}."
                write_json(job_path, job)
            if isinstance(exc, NoComputer) and not args.dry_run:  # the job says why it didn't start, wherever it is shown (dependencies.py)
                job["no_computer"] = {"reason": exc.reason, "at": time.time()}
                job.pop("start_failed", None)
                write_json(job_path, job)
            raise

        if not args.dry_run:
            job.pop("no_computer", None)
            job.pop("start_failed", None)
            write_json(job_path, job)

        action = "Would schedule" if args.dry_run else "Scheduled"
        print(
            f"{action} {job['job_id']} group {group['group_id']} "
            f"to {assignment['machine']} using {assignment['model']}"
        )

        try:
            dispatch_job(job_path, machine, _probe, dry_run=args.dry_run, resume=args.resume)
        except Exception:
            # A remote run that ran out of space exits with an error; anything else is still an error.
            if args.dry_run or not ran_out_of_disk(load_job(job_path)):
                raise
        if args.dry_run:
            return
        job = normalize_job(load_job(job_path))
        if blocked_by_machine(job) and len(machines) > 1 and machine["name"] not in tried:
            tried.add(machine["name"])  # it has learned what it lacks, so it isn't chosen again
            print(f"\n\033[1;93m⚠️  {machine['name']} can't run this job: {job['blocker'].get('title')}. Trying another machine...\033[0m")
            continue
        if not ran_out_of_disk(job):
            return
        print(f"\n\033[1;93m⚠️  {machine['name']} ran out of disk space. Trying another machine...\033[0m")
        job = skip_full_machine(job_path, job, machine["name"])


if __name__ == "__main__":
    main()
