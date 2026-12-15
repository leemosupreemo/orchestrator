"""Canonical escalation and recovery policy shared by job and run screens (P0.6, P0.7, P0.10).

Ensures both the job page and run page derive completion, remaining blockers, preserved work,
and the primary action from a single authoritative source — never separate UI-specific logic,
and never presenting "Revise plan" when revising the plan cannot resolve the blocker.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from orchestrator import acceptance, blockers, living_spec, task_states, verification_status

PRIMARY_ACTIONS: dict[str, dict[str, str]] = {
    "missing_source": {"action": "locate_sources", "label": "Locate source files"},
    "missing_credentials": {"action": "connect_account", "label": "Connect account"},
    "sign_in": {"action": "connect_account", "label": "Connect account"},
    "computer_unavailable": {"action": "resume_on_computer", "label": "Resume on another computer"},
    "missing_verification": {"action": "retry_verification", "label": "Retry verification"},
    "provide_evidence": {"action": "provide_evidence", "label": "Provide verification inputs"},
    "ambiguous_requirement": {"action": "review_decision", "label": "Review decision"},
    "human_decision": {"action": "review_decision", "label": "Review decision"},
    "scope_change": {"action": "review_scope_change", "label": "Review scope change"},
    "recoverable_error": {"action": "recover", "label": "Recover automatically"},
}


def _preserved_summary(job: dict[str, Any]) -> tuple[bool, list[str]]:
    plan = job.get("plan") if isinstance(job.get("plan"), dict) else {}
    tasks = plan.get("tasks") if isinstance(plan.get("tasks"), list) else []
    done_idx = [int(i) for i in (job.get("completed_task_indices") or []) if str(i).isdigit()]
    completed_titles: list[str] = []
    for i in sorted(set(done_idx)):
        if 0 <= i < len(tasks):
            t = tasks[i]
            title = t.get("title") or t.get("name") if isinstance(t, dict) else str(t)
            if title:
                completed_titles.append(str(title))
        else:
            completed_titles.append(f"Task {i + 1}")
    has_work = bool(completed_titles or job.get("ai_modified_files") or job.get("ai_untracked_files") or job.get("task_commits"))
    return has_work, completed_titles


def _classify_blocker_kind(raw: dict[str, Any], *, eligible_remote: bool = False) -> tuple[str, dict[str, str] | None]:
    kind = str(raw.get("kind") or "").lower()
    summary = str(raw.get("summary") or raw.get("title") or raw.get("detail") or "").lower()
    if kind in ("sign_in", "missing_credentials") or any(k in summary for k in ("sign in", "sign-in", "credential", "api key", "token", "oauth", "auth")):
        return "missing_credentials", PRIMARY_ACTIONS["missing_credentials"]
    if kind in ("missing_verification", "provide_evidence") or any(k in summary for k in ("evidence", "spawn data", "runtime", "verification input")):
        act_key = "provide_evidence" if (kind == "provide_evidence" or any(k in summary for k in ("evidence", "spawn data", "runtime", "verification input"))) else "missing_verification"
        return act_key, PRIMARY_ACTIONS[act_key]
    if kind in ("missing_source", "missing_assets") or any(k in summary for k in ("missing", "not found", "source file", "asset", "texture", "enoent")):
        return "missing_source", PRIMARY_ACTIONS["missing_source"]
    if kind == "computer_unavailable":
        return "computer_unavailable", PRIMARY_ACTIONS["computer_unavailable"] if eligible_remote else None
    if kind == "scope_change":
        return "scope_change", PRIMARY_ACTIONS["scope_change"]
    if kind in ("human_decision", "ambiguous_requirement"):
        return "ambiguous_requirement", PRIMARY_ACTIONS["ambiguous_requirement"]
    if kind in ("usage_limit", "git_lock", "recoverable_error"):
        return "recoverable_error", PRIMARY_ACTIONS["recoverable_error"]
    if kind in ("missing_verification", "provide_evidence"):
        return kind, PRIMARY_ACTIONS[kind]
    return "missing_verification", PRIMARY_ACTIONS["missing_verification"]


def build_recovery_policy(
    job: dict[str, Any],
    *,
    root: Path | None = None,
    head: str | None = None,
    config: Any = None,
    eligible_remote_machines: list[str] | None = None,
) -> dict[str, Any]:
    """Build the canonical recovery & status view for both job and run screens."""
    completion = acceptance.canonical_completion_state(job, root=root, head=head, config=config)
    preserved, completed_titles = _preserved_summary(job)
    preserved_note = (
        "Completed work is preserved. Only unresolved work needs to resume."
        if preserved
        else "No prior changes were lost."
    )
    attempted: list[str] = []
    discovery = job.get("dependency_discovery_cache") if isinstance(job.get("dependency_discovery_cache"), dict) else {}
    if isinstance(discovery.get("result"), dict):
        sources = discovery["result"].get("attempted_sources") or []
        if sources:
            attempted.append("Checked: " + ", ".join(str(s) for s in sources))
    if isinstance(job.get("verification"), dict) and job["verification"].get("round"):
        attempted.append(f"Architect review round {job['verification']['round']}")

    escalations: list[dict[str, Any]] = []
    prereqs = blockers.unresolved_external_prerequisites(job, root)
    remote_ok = bool(eligible_remote_machines)

    # 1. Replan / scope change / decision stops.
    stop_kind = living_spec.replan_stop_action(job)
    if stop_kind == "decision":
        stop = living_spec.replan_stop(job) or {}
        reqs = [rid for item in (stop.get("items") or []) for rid in (item.get("requirement_ids") or [])]
        escalations.append({
            "kind": "scope_change",
            "blocking": "Plan revision proposes removing or reducing approved requirements.",
            "why_required": "Original user requirements cannot be dropped without explicit approval.",
            "affected_requirements": sorted(set(reqs)),
            "attempted": attempted,
            "user_action": "Approve the scope change or keep the original requirements.",
            "preserved": preserved,
            "preserved_note": preserved_note,
            "primary_action": PRIMARY_ACTIONS["scope_change"],
        })

    # 2. Structured job blocker (tool, sign-in, missing source, computer unavailable, etc.).
    blk = job.get("blocker") if isinstance(job.get("blocker"), dict) and job["blocker"].get("kind") else None
    if blk and (root is None or blockers.is_cleared(blk, root, job=job) is not True):
        bkind, action = _classify_blocker_kind(blk, eligible_remote=remote_ok)
        escalations.append({
            "kind": bkind,
            "blocking": str(blk.get("title") or blk.get("detail") or blk.get("kind")),
            "why_required": str(blk.get("detail") or "Required to complete and verify the remaining work."),
            "affected_requirements": list(blk.get("requirement_ids") or []),
            "attempted": attempted or list(blk.get("attempted") or []),
            "user_action": str(blk.get("user_action") or (action["label"] if action else "Resolve the external dependency.")),
            "preserved": preserved,
            "preserved_note": preserved_note,
            "primary_action": action,
        })

    # 3. Unresolved external prerequisites from verification findings.
    for p in prereqs:
        pkind, action = _classify_blocker_kind(p, eligible_remote=remote_ok)
        escalations.append({
            "kind": pkind,
            "blocking": str(p.get("summary") or p.get("id")),
            "why_required": "Required to verify the affected requirements.",
            "affected_requirements": list(p.get("requirement_ids") or []),
            "attempted": attempted,
            "user_action": "; ".join(p.get("steps") or []) or (action["label"] if action else "Provide the missing dependency."),
            "preserved": preserved,
            "preserved_note": preserved_note,
            "primary_action": action,
        })

    # 4. Human decision findings from active architect review.
    ver = job.get("verification") if isinstance(job.get("verification"), dict) else {}
    for f in ver.get("findings") or []:
        if not isinstance(f, dict):
            continue
        if f.get("resolved") is True or str(f.get("status") or "").lower() == "resolved":
            continue
        if str(f.get("kind") or "").lower() == "human_decision":
            escalations.append({
                "kind": "ambiguous_requirement",
                "blocking": str(f.get("summary") or "Product decision needed"),
                "why_required": "Clarification is required before the remaining work can proceed.",
                "affected_requirements": list(f.get("requirement_ids") or []),
                "attempted": attempted,
                "user_action": "Review the options and record a decision.",
                "preserved": preserved,
                "preserved_note": preserved_note,
                "primary_action": PRIMARY_ACTIONS["ambiguous_requirement"],
            })

    # 5. Missing verification evidence when no more specific blocker exists.
    if not completion["complete"] and not escalations:
        summary = verification_status.summarize(job, root=root, head=head, config=config)
        if summary and summary["state"] in (verification_status.INCOMPLETE, verification_status.OUTDATED, verification_status.BLOCKED):
            escalations.append({
                "kind": "missing_verification",
                "blocking": summary.get("why") or "Verification evidence is missing or outdated.",
                "why_required": "All mandatory requirements must have current verification evidence before completion.",
                "affected_requirements": [],
                "attempted": attempted,
                "user_action": summary.get("next") or "Retry verification or provide verification inputs.",
                "preserved": preserved,
                "preserved_note": preserved_note,
                "primary_action": summary.get("action") or PRIMARY_ACTIONS["missing_verification"],
            })

    # Partition tasks to see if independent work can still run.
    partition = task_states.partition_ready_and_blocked(job, prereqs)
    status = "complete" if completion["complete"] else ("blocked" if escalations else "in_progress")
    primary = escalations[0]["primary_action"] if escalations else None

    return {
        "status": status,
        "complete": completion["complete"],
        "completion": completion,
        "completed_work": completed_titles,
        "preserved": preserved,
        "preserved_note": preserved_note,
        "escalations": escalations,
        "primary_action": primary,
        "independent_ready_tasks": partition["ready"],
        "blocked_tasks": partition["blocked"],
    }
