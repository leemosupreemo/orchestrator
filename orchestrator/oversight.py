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
that needed no architect), or by the person (Approve). An architect approval can leave details to the builder
(architect_recovery.leave_to_builder): how a test is set up, or a choice that is cheap to change. A concern about what was asked for never becomes one. Each approval records the fingerprint it approved.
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


FINGERPRINT_VERSION = 3   # 1: tasks, requirements, criteria, architecture; 2 adds what else was approved (below); 3 the product decisions that apply


def _decisions_digest(root: Path | None, job: dict[str, Any]) -> str:
    """The accepted product decisions this job's plan was made under ("" when none apply). A decision changed or superseded changes
    this for the jobs it affects and no others, so only their approvals go stale and only they are revised."""
    if root is None:
        return ""
    from orchestrator import decisions
    return decisions.digest(decisions.load(decisions.runtime_for(Path(root))), job)


def _texts(items: Any) -> list[str]:
    return [str(i.get("text") if isinstance(i, dict) else i).strip() for i in items or [] if i]


def fingerprint(plan: dict[str, Any] | None, spec: dict[str, Any] | None, root: Path | None = None,
                job: dict[str, Any] | None = None, version: int = FINGERPRINT_VERSION) -> str:
    """What an approval covers: the plan's tasks (title, description, files, criteria, tests), its test cases (title, type,
    expected), its constraints, the requirements, acceptance criteria, non-goals and constraints of the spec, the job's
    output scope and what it depends on, and the approved architecture's version. Ordering and wording of anything else,
    and progress (which tasks are done, test-case status), don't count. Version 1 (approvals recorded before version 2)
    covered tasks, requirements, criteria and the architecture only, and is checked that way."""
    plan = plan if isinstance(plan, dict) else {}
    spec = spec if isinstance(spec, dict) else {}
    job = job if isinstance(job, dict) else {}
    tasks = []
    for t in plan.get("tasks") or []:
        if isinstance(t, dict):
            entry = [str(t.get(k) or "") for k in ("title", "description")] + [
                sorted(str(x) for x in t.get("likely_files") or [] if x), [str(x) for x in t.get("acceptance_criteria") or []]]
            if version >= 2:
                entry.append(sorted(str(x) for x in t.get("tests") or [] if x))
            tasks.append(entry)
        else:
            tasks.append(str(t))
    reqs = sorted(f"{r.get('id')}:{r.get('text')}" for r in spec.get("functional_requirements") or [] if isinstance(r, dict))
    criteria = [str(c.get("text") if isinstance(c, dict) else c) for c in spec.get("acceptance_criteria") or plan.get("acceptance_criteria") or []]
    parts: list[Any] = [tasks, reqs, criteria, _architecture_version(root)]
    if version >= 2:
        cases = sorted(json.dumps([str(c.get(k) or "") for k in ("title", "type", "expected")]) for c in plan.get("test_cases") or [] if isinstance(c, dict))
        parts += [cases, sorted(_texts(plan.get("constraints"))), sorted(_texts(spec.get("non_goals"))), sorted(_texts(spec.get("constraints"))),
                  str(job.get("output_scope") or ""), sorted(str(d) for d in job.get("depends_on") or [])]
    if version >= 3:
        parts.append(_decisions_digest(root, job))
    payload = json.dumps(parts, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def job_fingerprint(job: dict[str, Any], root: Path | None = None, version: int = FINGERPRINT_VERSION) -> str:
    return fingerprint(job.get("plan"), job.get("spec"), root, job, version)


def _covers_now(record: dict[str, Any], job: dict[str, Any], root: Path | None) -> bool:
    """Whether an approval or verification record still covers the job as it is now, by the version it was made with.
    Notes of our own that once got into the requirements change nothing that was approved."""
    from orchestrator import acceptance
    version = int(record.get("fingerprint_version") or 1)
    return any(record.get("fingerprint") == job_fingerprint(j, root, version) for j in (job, acceptance.without_retry_notes(job)))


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
    if status == "approved" and v.get("fingerprint") and not _covers_now(v, job, root):
        return "stale"
    return status


def approve(job: dict[str, Any], by: str, root: Path | None = None, now: str = "") -> dict[str, Any]:
    """Record who approved the plan as it is now (`plan_approval`): architect, gate or person."""
    job["plan_approval"] = {"by": by, "fingerprint": job_fingerprint(job, root), "fingerprint_version": FINGERPRINT_VERSION,
                            **({"at": now} if now else {})}
    return job["plan_approval"]


def criteria_fingerprint(job: dict[str, Any]) -> str:
    """The acceptance criteria a review judged (acceptance.criteria, ids and wording). Waivers are left out: deciding that one
    requirement isn't needed says nothing about the evidence for the others, and undoing it leaves that one without a record."""
    from orchestrator import acceptance
    items = sorted((c.get("id") or "", " ".join(str(c.get("text") or "").split()))
                   for c in acceptance.criteria({**job, "waived": {}}, limit=None))
    return hashlib.sha256(json.dumps(items).encode()).hexdigest()[:16]


def review_current(job: dict[str, Any], head: str | None = None, *, require_binding: bool = False) -> tuple[bool, str]:
    """Whether the job's review still describes its code and its criteria: (current, why not). A review is bound to the
    commit it read (`reviewed_commit`) and the criteria it judged (`criteria`). It is stale when the criteria changed,
    when `head` (the code about to be approved, when the caller can see it) is another commit, or when the quality gate
    has since checked other code: every build that passes goes through the gate, so its `tree` is the latest built code.
    When `require_binding=True`, unbound records without `reviewed_commit` do not authorize a new completion decision."""
    review = job.get("review_outcome")
    if not isinstance(review, dict):
        review = {}
    if review.get("intent_fingerprint"):
        from orchestrator import completion_review, living_spec
        if review["intent_fingerprint"] != completion_review.fingerprint(living_spec.intent_comparison_block(job=job)):
            return False, "the request changed after review"
    reviewed = str(review.get("reviewed_commit") or "")
    if "criteria" in review and review.get("criteria") != criteria_fingerprint(job):
        return False, "its acceptance criteria changed after it was reviewed"
    if not reviewed:
        if require_binding:
            return False, "its review is not bound to a code revision"
        return True, ""
    if head and head != reviewed:
        return False, f"its code changed after it was reviewed ({reviewed[:7]} reviewed, {head[:7]} now)"
    gate = job.get("quality_gate") if isinstance(job.get("quality_gate"), dict) else {}
    tree, checked = str(review.get("reviewed_tree") or ""), str(gate.get("tree") or "")
    if tree and checked and tree != checked:  # by content: an empty commit (a debug iteration's note) changes no code
        return False, f"its code changed after it was reviewed (the latest build, {str(gate.get('head') or '')[:7]}, is newer)"
    return True, ""


TERMINAL = ("completed", "archived", "discarded", "decomposed")


def dispatch_block(job: dict[str, Any], root: Path | None = None, *, resuming: bool = False) -> str:
    """Why this job can't start or carry on yet, or "". Only for a plan that needed the architect: before it starts it
    needs an approval (architect, or the person) of the plan as it is now; once under way (a resume, `resuming`), a plan
    changed since its approval (a consequential revision mid-run) needs approving again too. Jobs that didn't need the
    architect, and a job under way whose approved plan hasn't changed, are unaffected."""
    status = str(job.get("status") or "")
    if not resuming and status not in TERMINAL and isinstance(job.get("paused_by_user"), dict):
        return "Paused by you; resume when ready."
    if status not in TERMINAL and job.get("replan_stop"):
        return "A re-plan would change approved requirements and is waiting to be corrected or decided; nothing starts until then."
    if status not in TERMINAL and (job.get("plan") or {}).get("uncovered_requirements"):
        return "Plan has uncovered requirements; fix the plan before starting."
    if not job.get("verification_required") or status in TERMINAL:
        return ""
    started = bool(job.get("completed_tasks") or job.get("completed_task_indices")) or status not in ("planned", "approved")
    approval = job.get("plan_approval") if isinstance(job.get("plan_approval"), dict) else None
    if not approval:
        if started:
            return ""  # under way before approvals were recorded: nothing to compare against
        state = verification_state(job, root)
        if state == "unavailable":
            return "Its plan needed the Senior Architect's review, and no architect model was available. Approve it yourself to start it."
        return f"Its plan needed the Senior Architect's approval and has none ({state}). Approve it to start it."
    if not _covers_now(approval, job, root):
        return "Its plan, requirements or the approved architecture changed after it was approved. Approve it again to start it."
    return ""


# ---- Parent-level checkpoints (slice 3) ---------------------------------------------------------------------------------
# Between waves of a consequential job's parts, the Senior Architect looks at what the finished parts actually built against
# the plan and the approved architecture before more parts are planned on top. Its answer is structured (CHECKPOINT_DECISIONS,
# findings with severity and the parts they affect). A blocker holds only the parts it names; the person decides what
# happens (proceed anyway, or revise the remaining plan); a clean "proceed" changes nothing. No new scheduler: the parts
# loop starts it (scripts/checkpoint.py) as it starts final verification.
CHECKPOINT_DECISIONS = ("proceed", "correct_implementation", "revise_remaining_plan", "request_evidence", "escalate")
SEVERITIES = ("blocker", "major", "minor")
CHECKPOINT_MIN_PARTS = 3      # fewer parts: no checkpoint (no extra model call for small jobs)
CHECKPOINT_STALE = 30 * 60    # a checkpoint that started this long ago and never finished may start again


class CheckpointError(ValueError):
    pass


CHECKPOINT_RETRY = 30 * 60    # an unavailable checkpoint (no model, unreadable answer) is tried again after this long
FINDING_STATES = ("open", "fixing", "resolved")


def _when(value: Any) -> float:
    """Seconds since the epoch for an ISO time or a number; 0 when unknown."""
    if isinstance(value, (int, float)):
        return float(value)
    try:
        from datetime import datetime
        return datetime.fromisoformat(str(value)).timestamp()
    except ValueError:
        return 0.0


def _done_parts(parent: dict[str, Any], find: Any, *, shared_branch: bool = True) -> list[str]:
    """The finished work a checkpoint looks at: the job's own Part 1 once it's built (it has its own story and is
    completed or verified on the shared branch), and each part whose outcome is done. One an earlier part already built
    added no work, so it isn't something new to look at."""
    from orchestrator import built_early, job_parts
    done = sorted(
        pid for pid in job_parts.part_ids(parent)
        if (part := find(pid)) and not built_early.is_built(parent, part) and job_parts.outcome_done(part, find, parent=parent, shared_branch=shared_branch)
    )
    if parent.get("story") and job_parts.is_part_done(parent, parent, enabled=shared_branch):
        done = [str(parent.get("job_id") or "")] + done
    return done


def _commits(job: dict[str, Any]) -> list[str]:
    return sorted(str(c) for c in (job.get("task_commits") or {}).values() if c) if isinstance(job.get("task_commits"), dict) else []


def checkpoint_basis(parent: dict[str, Any], find: Any, root: Path | None = None) -> str:
    """What a checkpoint looked at: the finished work and its commits, the job's requirements and decisions
    (job_parts.fingerprint) and the architecture version. A change to any makes the checkpoint stale."""
    from orchestrator import job_parts
    done = _done_parts(parent, find, shared_branch=job_parts.shared_branch_enabled(root))
    commits = {pid: _commits(parent if pid == parent.get("job_id") else (find(pid) or {})) for pid in done}
    payload = json.dumps([done, commits, job_parts.fingerprint(parent), _architecture_version(root)], sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def last_checkpoint(parent: dict[str, Any]) -> dict[str, Any] | None:
    found = [c for c in parent.get("checkpoints") or [] if isinstance(c, dict)]
    return found[-1] if found else None


def checkpoint_running(parent: dict[str, Any], now: float | None = None) -> bool:
    """A checkpoint started for this job and hasn't finished (or gone stale): its parts wait for it before more are planned."""
    import time
    running = parent.get("checkpoint_running")
    return bool(running) and (time.time() if now is None else now) - float(running) < CHECKPOINT_STALE


def checkpoint_due(parent: dict[str, Any], find: Any, now: float | None = None, root: Path | None = None) -> bool:
    """Whether to look at a consequential job's finished work before planning more: it has CHECKPOINT_MIN_PARTS parts or
    more, some finished work, a part ready to plan, and what the last checkpoint looked at has changed (or it was
    unavailable, and CHECKPOINT_RETRY has passed)."""
    import time
    from orchestrator import job_parts
    shared = job_parts.shared_branch_enabled(root)
    if len(job_parts.part_ids(parent)) < CHECKPOINT_MIN_PARTS or not job_parts.ready_wave(parent, find, shared_branch=shared):
        return False
    if checkpoint_running(parent, now):
        return False
    done = _done_parts(parent, find, shared_branch=shared)
    if not done:
        return False
    last = last_checkpoint(parent)
    if not last:
        return True
    if not last.get("basis"):  # recorded before checkpoints kept what they looked at
        return done != last.get("completed") and [d for d in done if d != parent.get("job_id")] != last.get("completed")
    if last["basis"] != checkpoint_basis(parent, find, root):
        return True
    return bool(last.get("unavailable")) and (time.time() if now is None else now) - _when(last.get("at")) >= CHECKPOINT_RETRY


def parse_checkpoint(raw: Any, part_ids: list[str]) -> dict[str, Any]:
    """The architect's structured answer, checked: a known decision, a summary, and findings with a known severity, the
    parts they affect (of this job only), evidence, a recommendation and requirement ids. Raises CheckpointError."""
    if not isinstance(raw, dict):
        raise CheckpointError("The checkpoint answer isn't a JSON object.")
    decision = str(raw.get("decision") or "").strip().lower()
    if decision not in CHECKPOINT_DECISIONS:
        raise CheckpointError(f"Unknown checkpoint decision: {decision or 'none'}.")
    known = set(part_ids)
    findings = []
    for n, f in enumerate(raw.get("findings") or []):
        if not isinstance(f, dict) or not str(f.get("recommendation") or f.get("summary") or "").strip():
            continue
        severity = str(f.get("severity") or "minor").lower()
        findings.append({
            "id": str(f.get("id") or f"ARCH-{n + 1:03d}")[:20],
            "severity": severity if severity in SEVERITIES else "minor",
            "affected_parts": [str(p) for p in f.get("affected_parts") or [] if str(p) in known][:10],
            "evidence": [str(e)[:200] for e in f.get("evidence") or []][:5],
            "recommendation": str(f.get("recommendation") or f.get("summary") or "")[:500],
            "requirement_ids": [str(r)[:20] for r in f.get("requirement_ids") or []][:10],
        })
    if decision == "proceed":
        findings = [f for f in findings if f["severity"] != "blocker"] + [
            {**f, "severity": "major"} for f in findings if f["severity"] == "blocker"]   # "proceed" can't also block
    for f in findings:
        if f["severity"] == "blocker":
            f["state"] = "open"
    resolved = [str(r)[:20] for r in raw.get("resolved") or [] if isinstance(r, (str, int))][:20]
    return {"decision": decision, "summary": " ".join(str(raw.get("summary") or "").split())[:400], "findings": findings,
            **({"resolved": resolved} if resolved else {})}


def _findings(parent: dict[str, Any]) -> list[dict[str, Any]]:
    """Every blocker finding of every checkpoint, with its state (open, fixing, resolved). A checkpoint the person went
    ahead over (before findings had states) counts as resolved."""
    out = []
    for c in parent.get("checkpoints") or []:
        if not isinstance(c, dict):
            continue
        for f in c.get("findings") or []:
            if isinstance(f, dict) and f.get("severity") == "blocker":
                if not f.get("state"):
                    f["state"] = "resolved" if c.get("resolved") and c["resolved"].get("by") == "person" else "open"
                out.append(f)
    return out


def open_findings(parent: dict[str, Any]) -> list[dict[str, Any]]:
    """Blockers not yet resolved, from any checkpoint: a later checkpoint doesn't supersede them. Fixing ones included."""
    return [f for f in _findings(parent) if f.get("state") != "resolved"]


def open_blockers(parent: dict[str, Any]) -> list[dict[str, Any]]:
    """Open blockers that nothing is fixing yet: these hold parts and need the person."""
    return [f for f in open_findings(parent) if f.get("state") != "fixing"]


def held_parts(parent: dict[str, Any]) -> set[str]:
    """Parts an open blocker holds from being planned. A blocker that names no part holds every part not yet planned. One
    being fixed holds nothing itself: the parts it named wait for the fix part instead."""
    from orchestrator import job_parts
    held: set[str] = set()
    for f in open_blockers(parent):
        held |= set(f.get("affected_parts") or []) or set(job_parts.part_ids(parent))
    return held


def needs_person(parent: dict[str, Any]) -> bool:
    """The person must decide: an open blocker nothing is fixing, or the latest checkpoint's decision (other than proceed,
    and not unavailable) hasn't been acted on."""
    last = last_checkpoint(parent)
    pending = bool(last and not last.get("resolved") and not last.get("unavailable") and last.get("decision") != "proceed")
    return bool(open_blockers(parent)) or pending


def add_checkpoint(parent: dict[str, Any], entry: dict[str, Any]) -> dict[str, Any]:
    """Record a checkpoint's answer. Earlier findings it says are now resolved (`resolved`: ids it checked) become
    resolved; an earlier finding being fixed whose fix part is now finished, and not confirmed resolved, is open again.
    Older checkpoints are kept while they hold open findings, else the last 10."""
    confirmed = set(entry.get("resolved") or [])
    done = set(entry.get("completed") or [])
    if not entry.get("unavailable"):
        for f in open_findings(parent):
            if f.get("id") in confirmed:
                f.update(state="resolved", resolved_by="checkpoint")
            elif f.get("state") == "fixing" and (f.get("fix_part") in done or f.get("fix_part") == "re-plan"):
                f["state"] = "open"   # its fix (a part, or a re-plan) is done, and the architect didn't confirm it fixed the finding
    for f in entry.get("findings") or []:
        if f.get("severity") == "blocker":
            f.setdefault("state", "open")
    kept = [c for c in parent.get("checkpoints") or [] if isinstance(c, dict)] + [entry]
    keep = {id(c) for c in kept[-10:]} | {id(c) for c in kept if any(f.get("state") != "resolved" for f in c.get("findings") or []
                                                                    if isinstance(f, dict) and f.get("severity") == "blocker")}
    parent["checkpoints"] = [c for c in kept if id(c) in keep]
    return entry


def mark_fixing(parent: dict[str, Any], fix_part: str, now: str = "") -> list[dict[str, Any]]:
    """A fix part was made for the open blockers: they're being fixed (not resolved: a later checkpoint confirms that), and
    the latest checkpoint's decision has been acted on."""
    fixing = open_blockers(parent)
    for f in fixing:
        f.update(state="fixing", fix_part=fix_part)
    last = last_checkpoint(parent)
    if last and not last.get("resolved"):
        last["resolved"] = {"by": "fix part", "fix_part": fix_part, **({"at": now} if now else {})}
    return fixing


def resolve_checkpoint(parent: dict[str, Any], reason: str, now: str = "") -> dict[str, Any]:
    """The person read the open findings and the latest checkpoint and decided to go on anyway (their reason kept): every
    open blocker is resolved by them. Revising the remaining plan instead is the job's own Revise. Raises ValueError when
    there's nothing to resolve."""
    last = last_checkpoint(parent)
    if not last or not needs_person(parent):
        raise ValueError("The architect's checkpoint isn't waiting for you.")
    if not str(reason or "").strip():
        raise ValueError("Say why you're going ahead.")
    decided = {"by": "person", "reason": str(reason).strip()[:500], **({"at": now} if now else {})}
    for f in open_findings(parent):
        f.update(state="resolved", resolved_by="person")
    last["resolved"] = decided
    return last


MAX_AUTO_REPLANS = 1   # automatic re-plans of a job's remaining parts from checkpoints, per job


def auto_correctable(parent: dict[str, Any], entry: dict[str, Any]) -> list[dict[str, Any]]:
    """The open blockers a checkpoint's correction may handle by itself (stabilization 5), or [] when the person decides:
    every blocker cites only requirements the job already has (within the approved scope), and none of them came back after
    an automatic fix (bounded: one automatic try per finding)."""
    owned = {str(r.get("id")) for r in (parent.get("spec") or {}).get("functional_requirements") or [] if isinstance(r, dict) and r.get("id")}
    blockers = [f for f in open_blockers(parent)]
    if not blockers:
        return []
    tried = {f.get("id") for f in _findings(parent) if f.get("auto_fixed")}
    for f in blockers:
        reqs = set(f.get("requirement_ids") or [])
        if not reqs or not reqs <= owned or f.get("id") in tried or f.get("auto_fixed"):
            return []
    return blockers
