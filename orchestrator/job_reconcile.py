"""Reconcile existing workspace, commit, and verification evidence before replanning or retrying (P0.3).

Prevents redundant implementation or plan regeneration when an earlier run already completed
some or all tasks/verifications and only failed to finalize job state.
"""
from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any, Callable

from orchestrator import acceptance, living_spec, oversight, verification_status


def _in_history(root: Path, sha: str, head: str) -> bool:
    try:
        return subprocess.run(["git", "-C", str(root), "merge-base", "--is-ancestor", sha, head], capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def reconcile(
    job: dict[str, Any],
    *,
    root: Path | None = None,
    head: str | None = None,
    config: Any = None,
    commit_exists: Callable[[str], bool] | None = None,
    mutate: bool = True,
) -> dict[str, Any]:
    """Inspect existing commits and verification evidence; update `completed_task_indices` when safe.

    Reuses valid evidence when code/inputs/setup have not changed and selectively invalidates stale records. A task counts as
    done only with its own recorded commit in the job's code and a review of exactly that code and these criteria: a task added
    later for a requirement that was already met still has to be done.
    """
    plan = job.get("plan") if isinstance(job.get("plan"), dict) else {}
    tasks = [t for t in (plan.get("tasks") or []) if isinstance(t, dict)] if isinstance(plan.get("tasks"), list) else []
    completed = {int(i) for i in (job.get("completed_task_indices") or []) if str(i).isdigit()}
    task_commits = job.get("task_commits") if isinstance(job.get("task_commits"), dict) else {}
    ov = job.get("outcome_verification") if isinstance(job.get("outcome_verification"), list) else []

    if head is None and root is not None:
        head = verification_status.current_head(root, job.get("branch"))

    if commit_exists is None:
        commit_exists = lambda sha: root is not None and bool(head) and _in_history(root, sha, str(head))  # noqa: E731

    reused_evidence: list[str] = []
    invalidated: list[str] = []

    # Build requirement status map from existing outcome_verification, selectively checking staleness.
    req_status: dict[str, str] = {}
    for rec in ov:
        if not isinstance(rec, dict):
            continue
        rid = str(rec.get("id") or "").strip()
        if not rid:
            continue
        st = str(rec.get("status") or "unverified").lower()
        rev_commit = rec.get("reviewed_commit")
        if not head or rev_commit != head:
            invalidated.append(f"{rid}: commit changed ({str(rev_commit or 'none')[:7]} -> {str(head or 'unknown')[:7]})")
            req_status[rid] = "unverified"
        else:
            if st == "met":
                reused_evidence.append(rid)
            req_status[rid] = st

    # Check review currency for the job as a whole.
    ro = job.get("review_outcome") if isinstance(job.get("review_outcome"), dict) else {}
    current = False
    if ro:
        current, why_stale = oversight.review_current(job, head=head, require_binding=True)
        if not current:
            invalidated.append(f"review_outcome: {why_stale}")
        else:
            reused_evidence.append("review_outcome")

    # Reconcile task completion from verified commits and/or satisfied requirement/gate outcomes.
    criteria_list = acceptance.criteria(job, limit=None)
    for idx, task in enumerate(tasks):
        if idx in completed:
            continue
        sha = str(task_commits.get(str(idx)) or "").strip()
        has_valid_commit = bool(sha and current and commit_exists(sha))
        task_reqs = living_spec.task_requirement_ids(task)

        # Its commit is in the code that was reviewed, and what it was for is met there.
        if has_valid_commit and (all(req_status.get(rid) == "met" for rid in task_reqs) if task_reqs else not ro.get("needs_changes")):
            completed.add(idx)
            reused_evidence.append(f"task:{idx}")

    if mutate and completed:
        job["completed_task_indices"] = sorted(completed)

    gaps = acceptance.missing_completion_evidence(job, root=root, head=head, config=config)
    can_finalize = not gaps

    # Categorize requirements across mandatory criteria.
    req_summary: dict[str, list[str]] = {"completed": [], "incomplete": [], "blocked": [], "unverified": []}
    for req in criteria_list:
        rid = str(req.get("id") or "").strip()
        st = req_status.get(rid, "unverified")
        if st == "met":
            req_summary["completed"].append(rid)
        elif st in ("blocked", "missing_assets"):
            req_summary["blocked"].append(rid)
        elif st == "failed":
            req_summary["incomplete"].append(rid)
        else:
            req_summary["unverified"].append(rid)

    remaining_tasks = [i for i in range(len(tasks)) if i not in completed]
    return {
        "reconciled": bool(reused_evidence or can_finalize),
        "can_finalize": can_finalize,
        "gaps": gaps,
        "completed_tasks": sorted(completed),
        "remaining_tasks": remaining_tasks,
        "requirements": req_summary,
        "invalidated": invalidated,
        "reused_evidence": sorted(set(reused_evidence)),
    }
