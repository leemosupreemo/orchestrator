"""Detect and stop agent rabbit holes before they burn correction budget or sprawl out of scope.

Reuses `orchestrator.scope_check` for diff-vs-plan evaluation without introducing a separate
state-management or LLM subsystem.
"""
from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from orchestrator import boundaries, scope_check


def assess_scope_runaway(
    plan: dict[str, Any] | None,
    numstat: str,
    name_status: str,
    *,
    accepted: list[str] | None = None,
) -> dict[str, Any]:
    """Return a structured finding when a working-tree diff has sprawled far beyond the approved plan."""
    plan = plan if isinstance(plan, dict) else {}
    plan_files = boundaries.plan_files(plan)
    if not plan_files:
        return {"detected": False}
    tasks = len(plan.get("tasks") or []) or 1
    changed = scope_check.parse_numstat(numstat, name_status)
    report = scope_check.evaluate(plan_files, tasks, changed, accepted=accepted)
    findings = {f["kind"]: f for f in report.get("findings") or []}
    budget = scope_check.LINES_PER_TASK * tasks
    added = int(report.get("added") or 0)
    unplanned = list(dict.fromkeys(
        p for kind in ("manifest", "new_files", "outside_plan")
        for p in (findings.get(kind, {}).get("files") or [])
    ))

    reasons: list[str] = []
    if "oversized" in findings and added > budget * 2:
        reasons.append(f"diff added {added} lines across {tasks} task(s) (>2x typical {budget}-line budget)")
    if "manifest" in findings and len(unplanned) >= 4:
        reasons.append(f"unexpected dependency/build manifest changes alongside {len(unplanned)} unplanned files")
    elif len(unplanned) >= 6:
        reasons.append(f"{len(unplanned)} files changed outside the approved plan")

    if not reasons:
        return {"detected": False}

    relevant = [findings[k] for k in ("manifest", "new_files", "outside_plan", "oversized") if k in findings]
    return {
        "detected": True,
        "kind": "scope_runaway",
        "reason": "; ".join(reasons),
        "added": added,
        "budget": budget,
        "unplanned_files": unplanned,
        "trim_prompt": scope_check.trim_request(relevant, str(plan.get("summary") or "this job")),
    }


def check_workspace_scope_runaway(root: Path, job: dict[str, Any] | None) -> dict[str, Any]:
    """Inspect the current git working tree against `job['plan']` for scope runaway."""
    if not isinstance(job, dict):
        return {"detected": False}
    plan = job.get("plan") if isinstance(job.get("plan"), dict) else {}
    if not boundaries.plan_files(plan):
        return {"detected": False}
    try:
        numstat = subprocess.run(
            ["git", "-C", str(root), "diff", "--numstat", "HEAD"],
            capture_output=True, text=True, timeout=5,
        )
        name_status = subprocess.run(
            ["git", "-C", str(root), "diff", "--name-status", "--no-renames", "HEAD"],
            capture_output=True, text=True, timeout=5,
        )
        if numstat.returncode != 0 or name_status.returncode != 0:
            return {"detected": False}
        return assess_scope_runaway(
            plan, numstat.stdout, name_status.stdout,
            accepted=job.get("accepted_scope_paths") if isinstance(job.get("accepted_scope_paths"), list) else None,
        )
    except Exception:
        return {"detected": False}
