"""Canonical escalation and recovery policy shared by job and run screens (P0.6, P0.7, P0.10).

Ensures both the job page and run page derive completion, remaining blockers, preserved work,
and the primary action from a single authoritative source — never separate UI-specific logic,
and never presenting "Revise plan" when revising the plan cannot resolve the blocker.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from orchestrator import acceptance, architect_recovery, blockers, living_spec, task_states, verification_status

# Every action here must be one the page or the server runs (tests/test_recovery_actions.py). What has no flow behind it gets
# no button: `user_action` says what is needed instead.
RETRY_VERIFICATION = {"action": "retry_verification", "label": "Retry verification"}


def _answer_action(job: dict[str, Any], label: str) -> dict[str, Any] | None:
    """Answer, only while the job has a question for the Answer dialog to ask."""
    return {"action": "answer", "label": label} if architect_recovery.open_question(job) else None


def _blocker_action(blk: dict[str, Any]) -> dict[str, Any] | None:
    """Sign in, when it is known to what. The other blockers are fixed outside the job, which then resumes by itself."""
    provider = str(blk.get("provider") or "")
    if blk.get("kind") != "sign_in" or provider in ("", "ai"):
        return None
    name = str(blk.get("name") or provider)
    return {"action": "ai_connect", "label": f"Sign in to {name}", "params": {"provider": provider, "name": name}}


def _prerequisite_action(p: dict[str, Any]) -> dict[str, Any]:
    """Say it is there now; one Orchestrator can check itself is checked again."""
    return {"action": "confirm_prerequisite", "label": "Confirm prerequisite" if p.get("needs_confirmation") else "Check again",
            "params": {"id": str(p.get("id") or "")}}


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


def _classify_blocker_kind(raw: dict[str, Any]) -> str:
    kind = str(raw.get("kind") or "").lower()
    summary = str(raw.get("summary") or raw.get("title") or raw.get("detail") or "").lower()
    if kind in ("sign_in", "missing_credentials") or any(k in summary for k in ("sign in", "sign-in", "credential", "api key", "token", "oauth", "auth")):
        return "missing_credentials"
    if kind == "provide_evidence" or any(k in summary for k in ("evidence", "spawn data", "runtime", "verification input")):
        return "provide_evidence"
    if kind in ("missing_source", "missing_assets") or any(k in summary for k in ("missing", "not found", "source file", "asset", "texture", "enoent")):
        return "missing_source"
    if kind in ("computer_unavailable", "scope_change"):
        return kind
    if kind in ("human_decision", "ambiguous_requirement"):
        return "ambiguous_requirement"
    if kind in ("usage_limit", "git_lock", "recoverable_error"):
        return "recoverable_error"
    return "missing_verification"


def build_recovery_policy(
    job: dict[str, Any],
    *,
    root: Path | None = None,
    head: str | None = None,
    config: Any = None,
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
            "primary_action": _answer_action(job, "Review proposed change"),
        })

    # 2. Structured job blocker (tool, sign-in, missing source, computer unavailable, etc.).
    blk = job.get("blocker") if isinstance(job.get("blocker"), dict) and job["blocker"].get("kind") else None
    if blk and (root is None or blockers.is_cleared(blk, root, job=job) is not True):
        escalations.append({
            "kind": _classify_blocker_kind(blk),
            "blocking": str(blk.get("title") or blk.get("detail") or blk.get("kind")),
            "why_required": str(blk.get("detail") or "Required to complete and verify the remaining work."),
            "affected_requirements": list(blk.get("requirement_ids") or []),
            "attempted": attempted or list(blk.get("attempted") or []),
            "user_action": str(blk.get("user_action") or " ".join(blockers.steps(blk, root) if root is not None else [])
                               or blk.get("detail") or "Resolve the external dependency."),
            "preserved": preserved,
            "preserved_note": preserved_note,
            "primary_action": _blocker_action(blk),
        })

    # 3. Unresolved external prerequisites from verification findings.
    for p in prereqs:
        escalations.append({
            "kind": _classify_blocker_kind(p),
            "blocking": str(p.get("summary") or p.get("id")),
            "why_required": "Required to verify the affected requirements.",
            "affected_requirements": list(p.get("requirement_ids") or []),
            "attempted": attempted,
            "user_action": " ".join(p.get("steps") or []) or "Provide the missing dependency.",
            "preserved": preserved,
            "preserved_note": preserved_note,
            "primary_action": _prerequisite_action(p),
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
                "primary_action": _answer_action(job, "Answer"),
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
                "primary_action": summary.get("action") or RETRY_VERIFICATION,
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
