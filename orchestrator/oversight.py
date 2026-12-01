"""Architectural oversight: what the Senior Architect's verification of a plan covered, whether it still holds, and
whether a job may start (docs/superpowers/specs/2026-12-01-architectural-oversight-design.md).

Not a scheduler or a planner: the planner, the architect (verifier), the risk engine and dispatch stay where they are.
This only answers questions they share:

- `fingerprint`: what a verification or approval covered: the plan's tasks, the job's requirements and acceptance
  criteria, and the approved architecture's version. A material change (a task edited, a requirement amended, the
  architecture re-approved) gives a different fingerprint, so an approval of the old plan no longer counts.
- `verification_state`: not_required, unavailable, approved, concerns, rejected, or stale.
- `dispatch_block`: why a job whose plan needed the architect can't start yet (no current approval), or "".

A plan is approved by the architect (verification `approved`), by the deterministic plan gate (a small, grounded plan
that needed no architect), or by the person (Approve). Each approval records the fingerprint it approved.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

# Rounds of architect review for one plan: the first verification, then one revision and one independent re-verification.
# Still not approved after that: the person decides (even in YOLO; a material blocker is never overridden automatically).
MAX_ROUNDS = 2
STATES = ("not_required", "unavailable", "approved", "concerns", "rejected", "stale")


def _architecture_version(root: Path | None) -> str:
    if root is None:
        return ""
    try:
        from orchestrator import architecture
        record = architecture.load_decision(Path(root)) or {}
    except Exception:
        return ""
    return str(record.get("version") or "") if architecture.is_approved(record) else ""


def fingerprint(plan: dict[str, Any] | None, spec: dict[str, Any] | None, root: Path | None = None) -> str:
    """What an approval covers: the plan's tasks (title, description, files, criteria), the requirements and acceptance
    criteria, and the approved architecture's version. Ordering and wording of anything else don't count."""
    plan = plan if isinstance(plan, dict) else {}
    spec = spec if isinstance(spec, dict) else {}
    tasks = []
    for t in plan.get("tasks") or []:
        if isinstance(t, dict):
            tasks.append([str(t.get(k) or "") for k in ("title", "description")]
                         + [sorted(str(x) for x in t.get("likely_files") or [] if x), [str(x) for x in t.get("acceptance_criteria") or []]])
        else:
            tasks.append(str(t))
    reqs = sorted(f"{r.get('id')}:{r.get('text')}" for r in spec.get("functional_requirements") or [] if isinstance(r, dict))
    criteria = [str(c.get("text") if isinstance(c, dict) else c) for c in spec.get("acceptance_criteria") or plan.get("acceptance_criteria") or []]
    payload = json.dumps([tasks, reqs, criteria, _architecture_version(root)], sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def job_fingerprint(job: dict[str, Any], root: Path | None = None) -> str:
    return fingerprint(job.get("plan"), job.get("spec"), root)


def verification_state(job: dict[str, Any], root: Path | None = None) -> str:
    """Where the architect's verification of the job's plan stands."""
    v = job.get("verification") if isinstance(job.get("verification"), dict) else None
    if not job.get("verification_required") and not v:
        return "not_required"
    if not v:
        return "unavailable"
    status = str(v.get("status") or "")
    if status not in ("approved", "concerns", "rejected", "unavailable"):
        return "unavailable"
    if status == "approved" and v.get("fingerprint") and v["fingerprint"] != job_fingerprint(job, root):
        return "stale"
    return status


def approve(job: dict[str, Any], by: str, root: Path | None = None, now: str = "") -> dict[str, Any]:
    """Record who approved the plan as it is now (`plan_approval`): architect, gate or person."""
    job["plan_approval"] = {"by": by, "fingerprint": job_fingerprint(job, root), **({"at": now} if now else {})}
    return job["plan_approval"]


def dispatch_block(job: dict[str, Any], root: Path | None = None) -> str:
    """Why this job can't start yet, or "". Only for a plan that needed the architect and hasn't started: it needs an
    approval (architect, or the person) of the plan as it is now. Jobs that didn't need the architect, and jobs already
    under way (a resume), are unaffected."""
    if not job.get("verification_required") or job.get("completed_tasks") or str(job.get("status") or "") not in ("planned", "approved"):
        return ""
    approval = job.get("plan_approval") if isinstance(job.get("plan_approval"), dict) else None
    if not approval:
        state = verification_state(job, root)
        if state == "unavailable":
            return "Its plan needed the Senior Architect's review, and no architect model was available. Approve it yourself to start it."
        return f"Its plan needed the Senior Architect's approval and has none ({state}). Approve it to start it."
    if approval.get("fingerprint") != job_fingerprint(job, root):
        return "Its plan, requirements or the approved architecture changed after it was approved. Approve it again to start it."
    return ""
