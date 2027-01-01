"""Did the task that just finished stay inside its plan?

The worker asks this after each task is committed, while there are still tasks to go. A task that added far more than
planned, touched files the plan never mentioned, or changed dependencies is where a small job starts to grow; it is
better to stop there and let a person decide than to build three more tasks on top. scope_check judges the whole job
from its diff at review; this judges one task, with a wider margin, because a task is allowed to run a little over.
"""
from __future__ import annotations

import re
from typing import Any

from orchestrator import scope_check

GROWTH_FACTOR = 2   # lines added, as a multiple of what is typical for one task
MAX_UNPLANNED = 3   # files the task's plan never mentioned
PROLONGED_SECONDS = 900
MAX_NO_PROGRESS_ITERATIONS = 3
MAX_QUALITY_INTERVENTIONS = 2   # architect consultations on code health per job; after that the gate and the review decide
SMALL_TASK_COUNT = 1            # a request planned as this many tasks or fewer is small: a new complex function is out of proportion
QUALITY_DECISIONS = ("continue", "simplify", "refactor", "stop")
MIN_ALTERNATIVE_CHARS = 40      # "simplify" with less than this is not a concrete alternative


def _norm(text: str) -> str:
    cleaned = re.sub(r"\b\d+\b", "#", (text or "").lower())
    return re.sub(r"\s+", " ", cleaned).strip()[:240]


def check_stagnation(
    job: dict[str, Any],
    *,
    failure_signature: str = "",
    build_ok: bool | None = None,
    test_ok: bool | None = None,
    continuation_reason: str = "",
    elapsed_seconds: float | None = None,
) -> dict[str, Any] | None:
    """Detect lack of progress or prolonged work at retry/continuation boundaries.

    Triggers when:
    - the same substantive failure occurs twice,
    - a fix attempt produces no improvement in verification results,
    - the builder repeats an unsuccessful approach or continuation reason, or
    - work continues for prolonged duration or repeated iterations without progress.
    """
    reasons: list[str] = []
    sig = _norm(failure_signature)
    prev_sig = str(job.get("_last_failure_signature") or "")
    if sig and prev_sig and sig == prev_sig:
        reasons.append("the same failure occurred twice")

    history = [h for h in (job.get("debug_history") or []) if isinstance(h, dict) and isinstance(h.get("result"), dict)]
    if build_ok is not None and test_ok is not None and len(history) >= 2:
        prev_res = history[-2]["result"]
        curr_res = history[-1]["result"]
        if (
            prev_res.get("build_ok") == curr_res.get("build_ok")
            and prev_res.get("tests_ok") == curr_res.get("tests_ok")
            and not (curr_res.get("build_ok") and curr_res.get("tests_ok"))
        ):
            reasons.append("the latest fix attempt produced no improvement in verification results")

    approach = _norm(str(job.get("builder_hypothesis") or job.get("builder_summary") or ""))
    prev_approach = str(job.get("_last_approach_signature") or "")
    if approach and prev_approach and approach == prev_approach and (sig or continuation_reason):
        reasons.append("the builder repeated the same unsuccessful approach")

    cont = _norm(continuation_reason)
    prev_cont = str(job.get("_last_continuation_reason") or "")
    if cont and prev_cont and cont == prev_cont:
        reasons.append("the builder stopped for the same unfinished reason twice")

    if elapsed_seconds is not None and elapsed_seconds >= PROLONGED_SECONDS:
        reasons.append(f"prolonged work ({int(elapsed_seconds // 60)}m) without completing verification")
    if int(job.get("iteration") or 0) >= MAX_NO_PROGRESS_ITERATIONS and not (build_ok and test_ok):
        reasons.append(f"{int(job.get('iteration') or 0)} fix iterations without passing verification")

    if sig:
        job["_last_failure_signature"] = sig
    if approach:
        job["_last_approach_signature"] = approach
    if cont:
        job["_last_continuation_reason"] = cont

    if not reasons:
        return None
    unique = list(dict.fromkeys(reasons))
    return {"reasons": unique, "signature": sig or cont or approach or "prolonged"}


def check_scope_expansion(job: dict[str, Any], changed: list[dict[str, Any]], *, accepted: list[str] | None = None,
                          new_project: bool = False) -> dict[str, Any] | None:
    """Detect unnecessary scope expansion across a run when the plan names expected files."""
    if not isinstance(job, dict) or not changed:
        return None
    plan = job.get("plan") if isinstance(job.get("plan"), dict) else {}
    tasks = [t for t in (plan.get("tasks") or []) if isinstance(t, dict)]
    plan_files = [str(f) for f in (plan.get("likely_files") or []) if str(f).strip()]
    for t in tasks:
        for key in ("likely_files", "files"):
            raw = t.get(key)
            if isinstance(raw, list):
                plan_files.extend(str(f) for f in raw if str(f).strip())
    plan_files = list(dict.fromkeys(plan_files))
    if not plan_files:
        return None
    task_count = max(1, len(tasks))
    result = scope_check.evaluate(plan_files, task_count, changed, accepted=accepted, new_project=new_project)
    unplanned = sorted({p for f in result["findings"] if f["kind"] in ("manifest", "new_files", "outside_plan") for p in f["files"]})
    manifests = sorted({p for f in result["findings"] if f["kind"] == "manifest" for p in f["files"]})
    reasons = []
    if not new_project and result["added"] > GROWTH_FACTOR * scope_check.LINES_PER_TASK * task_count:
        reasons.append(f"added {result['added']} lines (about {scope_check.LINES_PER_TASK * task_count} is typical)")
    if len(unplanned) > MAX_UNPLANNED:
        reasons.append(f"touched {len(unplanned)} files the plan didn't mention")
    if manifests:
        reasons.append(f"changed dependencies or build settings ({', '.join(manifests[:2])})")
    return {"reasons": reasons, "added": result["added"], "files": unplanned} if reasons else None


def record_supervision_event(
    job: dict[str, Any],
    trigger: str,
    reasons: list[str],
    decision: str,
    guidance: str = "",
) -> dict[str, Any]:
    """Persist a bounded supervision audit entry on the job."""
    events = list(job.get("supervision_events") or [])
    entry = {
        "trigger": str(trigger),
        "reasons": [str(r) for r in reasons if str(r).strip()][:5],
        "decision": str(decision),
        **({"guidance": str(guidance).strip()[:400]} if str(guidance or "").strip() else {}),
    }
    events.append(entry)
    job["supervision_events"] = events[-20:]
    return entry


def check(task: dict[str, Any], changed: list[dict[str, Any]], *, new_project: bool = False) -> dict[str, Any] | None:
    """None when the task stayed inside its plan, else {"reasons", "added", "files"} (the files that were not planned).

    `changed` is what the task committed, in scope_check.parse_numstat's shape."""
    plan_files: list[str] = []
    if isinstance(task, dict):
        for key in ("likely_files", "files"):
            raw = task.get(key)
            if isinstance(raw, list):
                plan_files.extend(str(f) for f in raw if str(f).strip())
    plan_files = list(dict.fromkeys(plan_files))
    result = scope_check.evaluate(plan_files, 1, changed, new_project=new_project)
    unplanned = sorted({p for f in result["findings"] if f["kind"] in ("manifest", "new_files", "outside_plan") for p in f["files"]})
    manifests = sorted({p for f in result["findings"] if f["kind"] == "manifest" for p in f["files"]})
    reasons = []
    if not new_project and result["added"] > GROWTH_FACTOR * scope_check.LINES_PER_TASK:
        reasons.append(f"added {result['added']} lines (about {scope_check.LINES_PER_TASK} is typical)")
    if len(unplanned) > MAX_UNPLANNED:
        reasons.append(f"touched {len(unplanned)} files the plan didn't mention")
    if manifests:
        reasons.append(f"changed dependencies or build settings ({', '.join(manifests[:2])})")
    return {"reasons": reasons, "added": result["added"], "files": unplanned} if reasons else None


def _quality_reasons(gate: dict[str, Any], small: bool) -> tuple[list[str], set[str]]:
    """The gate's findings that warrant an architect's look, as (reasons, finding ids). Made by this change only."""
    found = [f for f in gate.get("findings") or [] if isinstance(f, dict) and f.get("status") != "preexisting"]
    blocking = set(gate.get("blocking") or [])
    groups = (
        ("significant complexity growth", lambda f: f.get("kind") == "complex_function" and f.get("id") in blocking),
        ("a new import cycle", lambda f: f.get("kind") == "import_cycle"),
        ("an already large module grew", lambda f: f.get("kind") == "oversized_file_grew"),
        ("duplicated logic", lambda f: f.get("dimension") == "duplication"),
        ("a dependency the architecture forbids", lambda f: f.get("kind") == "boundary_violation"),
        ("checks suppressed in code (a workaround)", lambda f: f.get("kind") == "suppression_added"),
        ("a new long or complex function in a small request",
         lambda f: small and f.get("dimension") == "complexity" and f.get("status") == "new"),
    )
    reasons, ids = [], set()
    for label, hit in groups:
        hits = [f for f in found if hit(f)]
        if hits:
            reasons.append(f"{label} ({', '.join(sorted({h['files'][0] for h in hits})[:3])})")
            ids |= {h["id"] for h in hits}
    return reasons, ids


def check_quality(job: dict[str, Any], gate: dict[str, Any] | None) -> dict[str, Any] | None:
    """Should an architect look at the work so far? Read from the quality gate's verdict on the job's committed change
    (deterministic, no model call): None for routine work, for findings already put to an architect, and once the job
    has had MAX_QUALITY_INTERVENTIONS. Else {"reasons", "ids"}: the findings that are new since the last consultation."""
    if not isinstance(gate, dict) or gate.get("result") in (None, "error"):
        return None
    if sum(1 for e in job.get("supervision_events") or [] if e.get("trigger") == "code_health") >= MAX_QUALITY_INTERVENTIONS:
        return None
    plan = job.get("plan") if isinstance(job.get("plan"), dict) else {}
    small = job.get("type") == "quick-fix" or len([t for t in plan.get("tasks") or [] if isinstance(t, dict)]) <= SMALL_TASK_COUNT
    reasons, ids = _quality_reasons(gate, small)
    if not ids or ids <= set(job.get("quality_supervised_ids") or []):
        return None
    return {"reasons": reasons, "ids": sorted(ids)}


def parse_quality_decision(raw: Any) -> dict[str, Any] | None:
    """An architect's answer on code health: {"decision", "why", "alternative"}, or None when it can't be used. A
    simplification or refactoring without a concrete alternative is not usable (it would only tell the builder to try
    harder)."""
    if not isinstance(raw, dict):
        return None
    decision = str(raw.get("decision") or "").strip().lower()
    if decision not in QUALITY_DECISIONS:
        return None
    alternative = " ".join(str(raw.get("alternative") or "").split())[:1200]
    if decision in ("simplify", "refactor") and len(alternative) < MIN_ALTERNATIVE_CHARS:
        return None
    return {"decision": decision, "why": " ".join(str(raw.get("why") or "").split())[:600], "alternative": alternative}


def sentence(index: int, reasons: list[str]) -> str:
    """'Task 2 added 950 lines (about 400 is typical) and touched 5 files the plan didn't mention.'"""
    joined = reasons[0] if len(reasons) == 1 else ", ".join(reasons[:-1]) + " and " + reasons[-1]
    return f"Task {index + 1} {joined}."
