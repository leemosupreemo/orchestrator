"""YOLO recovery after the Senior Architect raises concerns about a plan (docs/ai-workflow.md, "closed loop").

new_job.py asks the architect to verify a plan. In YOLO nobody is waiting, so concerns the plan can be corrected for are
corrected here, without a person, and the revision is verified again. This module decides, per round:

- what kind of concern it is (`classify_findings`): correctable by revising the plan, advisory (never blocks), waiting on
  something outside Orchestrator, or a decision only the person can make;
- whether to try again: bounded by the job's correction budget (`common.can_attempt_correction`, shared with every other
  correction loop) and by the round cap. A revision that resolved something earns another attempt; one that didn't
  changes the approach once (a focused edit of only what is still unresolved, `strategy_pivot` in the budget) instead
  of repeating the same prompt;
- what to tell the person when it does stop (`explain_stop`): why, what was tried, what is unresolved, what to do.

Nothing here edits a plan, calls a model or reads the budget directly: new_job.py passes those in, so the loop is
testable without models. The oversight rules stay in `oversight` (a material concern that is still open is never
approved automatically).
"""
from __future__ import annotations

import re
from typing import Any, Callable

from orchestrator import oversight

CORRECTABLE, ADVISORY, EXTERNAL, DECISION = "correctable", "advisory", "external", "decision"
_ADVISORY_KINDS = ("nonblocking_concern", "optional_improvement")
_DECISION_TEXT = re.compile(
    r"\b(?:ask the user|confirm with (?:the )?user|human decision|requires user input|clarify with (?:the )?user)\b", re.I)

# why a recovery stopped (Outcome.stopped); "" means the plan is approved or never needed recovery
STOPPED_DECISION, STOPPED_EXTERNAL, STOPPED_BUDGET = "decision", "external", "budget"
STOPPED_EXHAUSTED, STOPPED_FAILED, STOPPED_BLOCKED = "exhausted", "revision_failed", "blocked"
STOPPED_VERIFICATION = "verification_unavailable"


def classify_findings(verification: dict[str, Any] | None) -> dict[str, list[str]]:
    """The architect's open concerns, sorted by what can be done about them. Each list holds the concern's own words.

    - correctable: a deficiency or missing evidence the plan itself can fix (including additions and risks the architect
      listed without structure);
    - advisory: non-blocking or optional notes, and claims without evidence: these never stop or change a plan;
    - external: something that has to happen outside Orchestrator first (a key, an account, a device);
    - decision: something only the person can settle.
    """
    groups: dict[str, list[str]] = {CORRECTABLE: [], ADVISORY: [], EXTERNAL: [], DECISION: []}
    if not isinstance(verification, dict):
        return groups
    findings = [f for f in (verification.get("findings") or []) if isinstance(f, dict) and str(f.get("summary") or "").strip()]
    for finding in findings:
        kind, text = str(finding.get("kind") or "technical_deficiency").lower(), str(finding["summary"]).strip()
        if kind in _ADVISORY_KINDS or finding.get("unsupported_claim"):
            groups[ADVISORY].append(text)
        elif kind == "human_decision":
            groups[DECISION].append(text)
        elif kind == "external_prerequisite":
            groups[EXTERNAL].append(text)
        else:
            groups[CORRECTABLE].append(text)
    for extra in list(verification.get("suggested_additions") or []) + list(verification.get("risks_identified") or []):
        text = str(extra or "").strip()
        if text and text not in groups[CORRECTABLE]:
            groups[CORRECTABLE].append(text)
    if not findings:  # an architect that gave prose only: the old wording check for "this needs the person"
        prose = " ".join([str(verification.get("comments") or ""), *(str(x) for x in verification.get("risks_identified") or [])])
        if _DECISION_TEXT.search(prose):
            groups[DECISION].append(str(verification.get("comments") or "").strip())
    for text in verification.get("optional_improvements") or []:
        if str(text).strip() and str(text).strip() not in groups[ADVISORY]:
            groups[ADVISORY].append(str(text).strip())
    return groups


def correctable_view(verification: dict[str, Any]) -> dict[str, Any]:
    """The verification as the planner should see it: only what a revision can fix. Concerns waiting on the person or on
    something outside stay out of the prompt (a revision can't satisfy them, and trying invents scope), but they are not
    dropped: they remain on the job's verification and are reported when recovery stops."""
    keep = [f for f in (verification.get("findings") or []) if isinstance(f, dict)
            and str(f.get("kind") or "technical_deficiency").lower() not in (*_ADVISORY_KINDS, "human_decision", "external_prerequisite")]
    return {**verification, "findings": keep}


class Outcome(dict):
    """What recovery ended with: verification, round, attempts (one entry per revision) and stopped (see STOPPED_*)."""


def recover(
    verification: dict[str, Any],
    round_no: int,
    *,
    budget: dict[str, Any],
    verify: Callable[[int, dict[str, Any]], dict[str, Any]],
    revise: Callable[[dict[str, Any], str], str],
    material_keys: Callable[[dict[str, Any]], list[str]],
    progress: Callable[..., dict[str, Any]],
    can_attempt: Callable[..., tuple[bool, str]],
    start_attempt: Callable[..., Any],
    cap: int | None = None,
    log: Callable[[str], None] = lambda _m: None,
) -> Outcome:
    """Correct what can be corrected and verify again, until approved or there is a reason to stop.

    `revise(found, strategy)` replaces the plan and returns "changed", "unchanged", "failed" (no usable revision) or
    "blocked" (the revision would silently change approved requirements: the caller has put the question to the person).
    `strategy` is "full" for the first attempt and "targeted" after one that resolved nothing.
    `verify(round, prior)` is one independent architect review of the current plan.
    """
    cap = oversight.MAX_ROUNDS + 1 if cap is None else cap
    attempts: list[dict[str, Any]] = []
    stalled, stopped = False, ""
    while verification.get("status") in ("rejected", "concerns") and round_no < cap:
        if verification.get("needs_reverification"):  # claims without evidence: ask again, once, before changing anything
            allowed, _why = can_attempt(budget, kind="verification")
            if not allowed:
                stopped = STOPPED_VERIFICATION
                break
            start_attempt(budget, kind="verification")
            round_no += 1
            verification = verify(round_no, verification)
            continue
        groups = classify_findings(verification)
        if groups[DECISION]:
            stopped = STOPPED_DECISION
            break
        if not groups[CORRECTABLE]:
            stopped = STOPPED_EXTERNAL if groups[EXTERNAL] else STOPPED_EXHAUSTED
            break
        strategy = "targeted" if stalled else "full"
        allowed, why = can_attempt(budget, kind="strategy_pivot" if stalled else "replan")
        if not allowed:
            stopped = STOPPED_BUDGET
            log(f"No further automatic revision: {why}")
            break
        previous = verification
        start_attempt(budget, kind="strategy_pivot" if stalled else "replan", blocking_ids=material_keys(previous))
        log(f"YOLO: revising the plan for {len(groups[CORRECTABLE])} concern(s) ({strategy} approach)...")
        revised = revise(correctable_view(previous), strategy)
        if revised in ("failed", "blocked"):
            stopped = STOPPED_FAILED if revised == "failed" else STOPPED_BLOCKED
            break
        round_no += 1
        verification = verify(round_no, previous)
        measured = progress(budget, previous, verification, plan_changed=(revised == "changed"))
        stalled = not measured["progressed"]
        attempts.append({
            "round": round_no, "strategy": strategy, "addressed": groups[CORRECTABLE],
            "resolved": len(measured.get("resolved_ids") or []), "progressed": bool(measured["progressed"]),
            "plan_changed": revised == "changed",
        })
    if not stopped and verification.get("status") in ("rejected", "concerns"):
        stopped = STOPPED_EXHAUSTED
    return Outcome(verification=verification, round=round_no, attempts=attempts, stopped=stopped)


def _bullets(items: list[str]) -> str:
    return "\n".join(f"- {item}" for item in items)


def explain_stop(outcome: dict[str, Any]) -> str:
    """Why automatic recovery stopped, what it tried, what is unresolved and what the person can do: one message for the job's
    question. Empty when recovery didn't stop (the plan is approved)."""
    verification = outcome.get("verification") or {}
    if verification.get("status") not in ("rejected", "concerns"):
        return ""
    stopped = outcome.get("stopped") or STOPPED_EXHAUSTED
    attempts = outcome.get("attempts") or []
    groups = classify_findings(verification)
    verdict = "rejected the plan" if verification.get("status") == "rejected" else "raised concerns"
    if stopped == STOPPED_DECISION:
        return (f"YOLO stopped: the Senior Architect needs a decision only you can make.\n{_bullets(groups[DECISION])}\n"
                "Answer it and the plan carries on from there.")
    tried = ""
    if attempts:
        steps = []
        for a in attempts:
            how = "a focused edit of only what was still unresolved" if a["strategy"] == "targeted" else "a revision from the architect's feedback"
            result = (f"resolved {a['resolved']}" if a["resolved"] else "resolved none") + ("" if a["plan_changed"] else ", changed nothing")
            steps.append(f"round {a['round']}: {how} ({result})")
        tried = f" YOLO already revised the plan {len(attempts)} time{'s' if len(attempts) != 1 else ''}: {'; '.join(steps)}."
    if stopped == STOPPED_EXTERNAL or (groups[EXTERNAL] and not groups[CORRECTABLE]):
        return (f"YOLO stopped: the plan needs something outside Orchestrator first.{tried}\nWaiting on:\n{_bullets(groups[EXTERNAL])}\n"
                "Do that, then confirm it on the job and the plan carries on.")
    reasons = {
        STOPPED_BUDGET: "its automatic correction allowance is used up",
        STOPPED_FAILED: "the planner could not produce a usable revision",
        STOPPED_BLOCKED: "a revision would have changed requirements you approved",
        STOPPED_VERIFICATION: "the architect's claims could not be checked",
    }
    why = reasons.get(stopped, "the last revision did not clear the remaining concerns")
    remaining = groups[CORRECTABLE] + groups[EXTERNAL] or [str(verification.get("comments") or "").strip()]
    return (f"YOLO stopped: the Senior Architect still {verdict} and {why}.{tried}\nStill unresolved:\n{_bullets(remaining)}\n"
            "Approve to build this plan as it is, or Revise it to say how these should be handled.")
