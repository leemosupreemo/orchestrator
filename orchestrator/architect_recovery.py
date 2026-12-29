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

- when only reversible implementation or test details remain, hand them to the builder for evidence at code review.

Nothing here edits a plan, calls a model or reads the budget directly: new_job.py passes those in, so the loop is
testable without models. The oversight rules stay in `oversight` (a material concern about what is built that is still
open is never approved automatically).
"""
from __future__ import annotations

import re
import time
from typing import Any, Callable

from orchestrator import oversight, plan_size, scope_level

CORRECTABLE, ADVISORY, EXTERNAL, DECISION = "correctable", "advisory", "external", "decision"
TEST_DETAIL = "test_detail"   # how a planned check is set up or asserted: the builder can settle it while writing the test
_ADVISORY_KINDS = ("nonblocking_concern", "optional_improvement")
_DECISION_TEXT = re.compile(
    r"\b(?:ask the user|confirm with (?:the )?user|human decision|requires user input|clarify with (?:the )?user)\b", re.I)

# why a recovery stopped (Outcome.stopped); "" means the plan is approved or never needed recovery
STOPPED_DECISION, STOPPED_EXTERNAL, STOPPED_BUDGET = "decision", "external", "budget"
STOPPED_EXHAUSTED, STOPPED_FAILED, STOPPED_BLOCKED = "exhausted", "revision_failed", "blocked"
STOPPED_VERIFICATION = "verification_unavailable"
# No eligible AI could apply the revision (every allowed model is out of usage): a resource problem, not a review problem.
# The plan improvements are known and kept; the same attempt is retried when an AI is available again.
STOPPED_RESOURCE = "resource"
STOPPED_TIME = "planning_time"
IMPLEMENTATION_DETAIL = "implementation_detail"


def planning_budget(plan: dict, spec: dict, complexity: str | None, classification: dict | None = None) -> dict:
    """Budget a single slice. Input depth adjusts time, never permission or scope."""
    size = plan_size.measure(plan)
    depth = spec.get("planning_depth") or "partial"
    level = scope_level.level(classification)
    tasks = [t for t in (plan.get("tasks") or []) if isinstance(t, dict)]
    complex_work = complexity == "high" or any(t.get("complexity") in ("high", "complex") for t in tasks)
    grounded = bool(tasks) and all(t.get("likely_files") and t.get("tests") for t in tasks)
    if size["too_large"] or complex_work or level in ("S4", "S5") or scope_level.needs_oversight(classification):
        tier, corrections, minutes = "complex", 3, (15, 18, 20)
    elif (size["label"] == "Small" and (grounded or complexity == "small" or level == "S1")
          and len(spec.get("stories") or []) <= 1):
        tier, corrections, minutes = "small", 1, (3, 4, 5)
    else:
        tier, corrections, minutes = "medium", 2, (5, 8, 10)
    return {"tier": tier, "scope": level, "depth": depth, "corrections": corrections,
            "seconds": 60 * minutes[{"detailed": 0, "sparse": 2}.get(depth, 1)]}


def builder_ready(review: dict) -> bool:
    """Positive attestation plus complete typed findings. Unknown or consequential issues stay open."""
    if review.get("needs_reverification") or review.get("unsupported_findings"):
        return False
    if only_test_details(review) and not review.get("only_builder_details"):
        return True
    if review.get("status") != "concerns" or review.get("only_builder_details") is not True:
        return False
    from orchestrator import risk_engine
    findings = review.get("findings") or []
    if not findings or len(findings) > 8 or review.get("risks_identified") or review.get("suggested_additions"):
        return False
    details = []
    for item in findings:
        if not isinstance(item, dict) or not item.get("summary") or item.get("unsupported_claim"):
            return False
        kind = item.get("kind")
        if kind in _ADVISORY_KINDS:
            continue
        if kind not in (TEST_DETAIL, IMPLEMENTATION_DETAIL):
            return False
        if kind == IMPLEMENTATION_DETAIL:
            risk = risk_engine.classify_decision_risk({"question": item["summary"]})
            if (item.get("reversible") is not True or risk["impact"] == "high" or risk["reversibility"] == "costly"
                    or _DECISION_TEXT.search(item["summary"])):
                return False
        details.append(item)
    return bool(details)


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
    findings = [
        f for f in (verification.get("findings") or [])
        if isinstance(f, dict) and str(f.get("summary") or "").strip()
        and not (f.get("resolved") is True or str(f.get("status") or "").lower() == "resolved")
    ]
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
    deadline: float | None = None,
    log: Callable[[str], None] = lambda _m: None,
) -> Outcome:
    """Correct what can be corrected and verify again, until approved or there is a reason to stop.

    `revise(found, strategy)` replaces the plan and returns "changed", "unchanged", "failed" (no usable revision),
    "resource" (no eligible AI could make it: its usage is used up) or "blocked" (the revision would silently change
    approved requirements: the caller has put the question to the person).
    `strategy` is "full" for the first attempt and "targeted" after one that resolved nothing.
    `verify(round, prior)` is one independent architect review of the current plan.
    """
    cap = 4 if cap is None else cap  # initial review plus at most three corrections
    attempts: list[dict[str, Any]] = []
    stalled, stopped = False, ""
    while verification.get("status") in ("rejected", "concerns") and round_no < cap:
        if deadline is not None and time.monotonic() >= deadline:
            groups = classify_findings(verification)
            stopped = STOPPED_DECISION if groups[DECISION] else STOPPED_EXTERNAL if groups[EXTERNAL] else STOPPED_TIME
            break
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
        if verification.get("only_builder_details") and builder_ready(verification):
            break  # the builder can settle this without another review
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
        if revised in ("failed", "blocked", "resource"):
            stopped = {"failed": STOPPED_FAILED, "blocked": STOPPED_BLOCKED, "resource": STOPPED_RESOURCE}[revised]
            break
        round_no += 1
        verification = verify(round_no, previous)
        measured = progress(budget, previous, verification, plan_changed=(revised == "changed"))
        # An omitted blocker is not evidence of resolution. Keep it visible when a
        # later review tries to delegate everything else to the builder.
        if builder_ready(verification):
            resolved = set(measured.get("resolved_ids") or [])
            outstanding = [f for f in previous.get("findings") or [] if isinstance(f, dict)
                           and f.get("kind") not in (*_ADVISORY_KINDS, TEST_DETAIL, IMPLEMENTATION_DETAIL)
                           and set(material_keys({"findings": [f]})) - resolved]
            if outstanding:
                verification = {**verification, "only_builder_details": False, "only_test_details": False,
                                "findings": outstanding + verification["findings"]}
        stalled = not measured["progressed"]
        attempts.append({
            "round": round_no, "strategy": strategy, "addressed": groups[CORRECTABLE],
            "resolved": len(measured.get("resolved_ids") or []), "progressed": bool(measured["progressed"]),
            "plan_changed": revised == "changed",
        })
        if stalled and strategy == "targeted":  # the single pivot also failed to resolve anything
            break
    if not stopped and verification.get("status") in ("rejected", "concerns"):
        stopped = STOPPED_EXHAUSTED
    if stopped == STOPPED_EXHAUSTED:
        final = classify_findings(verification)
        if final[DECISION]:
            stopped = STOPPED_DECISION
        elif final[EXTERNAL] and not final[CORRECTABLE]:
            stopped = STOPPED_EXTERNAL
    if stopped in (STOPPED_EXHAUSTED, STOPPED_BUDGET, STOPPED_FAILED, STOPPED_TIME) and builder_ready(verification):
        verification, stopped = leave_to_builder(verification), ""
    return Outcome(verification=verification, round=round_no, attempts=attempts, stopped=stopped)


def only_test_details(verification: dict[str, Any] | None) -> bool:
    """Nothing is open but how some tests are set up: the reviewer said so, raised concerns rather than rejecting the plan, and
    every finding that isn't optional is a `test_detail`."""
    review = verification if isinstance(verification, dict) else {}
    kinds = {str(f.get("kind") or "") for f in review.get("findings") or [] if isinstance(f, dict)} - set(_ADVISORY_KINDS)
    return review.get("status") == "concerns" and review.get("only_test_details") is True and kinds == {TEST_DETAIL}


def leave_to_builder(verification: dict[str, Any]) -> dict[str, Any]:
    """The review of a plan that goes ahead with only builder details open: approved, with what the builder has to settle in
    `builder_notes` and the reviewer's own verdict kept in `reviewed_as`."""
    findings = [f for f in verification.get("findings") or [] if isinstance(f, dict)]
    notes = [str(n).strip() for n in [*(verification.get("suggested_additions") or []), *(verification.get("risks_identified") or []),
                                      *(f.get("summary") for f in findings if f.get("kind") in (TEST_DETAIL, IMPLEMENTATION_DETAIL))]]
    left = {k: v for k, v in verification.items() if k not in ("only_test_details", "only_builder_details", "remaining_work", "recovery")}
    return {**left, "status": "approved", "reviewed_as": verification.get("status"), "builder_notes": [n for n in dict.fromkeys(notes) if n],
            "suggested_additions": [], "risks_identified": [], "builder_obligations": [f for f in findings if f.get("kind") in (TEST_DETAIL, IMPLEMENTATION_DETAIL)],
            "findings": [f for f in findings if f.get("kind") not in (TEST_DETAIL, IMPLEMENTATION_DETAIL)]}


def builder_notes(job: dict[str, Any]) -> list[str]:
    """The test details this job's plan was approved with, for its builder and its code review."""
    review = job.get("verification")
    if not isinstance(review, dict):
        return []
    return [str(n) for n in review.get("builder_notes") or []] if review.get("status") == "approved" else []


# Stops that are about the work or the AI, not about something the person has to decide: the plan can simply be retried.
RETRYABLE_STOPS = (STOPPED_TIME, STOPPED_EXHAUSTED, STOPPED_BUDGET, STOPPED_FAILED, STOPPED_VERIFICATION, STOPPED_RESOURCE)


def retryable_stop(verification: dict[str, Any] | None) -> str:
    """The stop recorded on a job's verification when YOLO ran out of automatic recovery without needing a decision (see
    RETRYABLE_STOPS); "" otherwise. The job page uses this so such a job reads as "plan couldn't pass review" or "AI usage limit
    reached", offers Retry planning, and is never turned into a question for the person."""
    recovery = (verification or {}).get("recovery") if isinstance(verification, dict) else None
    stopped = str((recovery or {}).get("stopped") or "") if isinstance(recovery, dict) else ""
    return stopped if stopped in RETRYABLE_STOPS else ""


def with_findings(change: str, verification: dict[str, Any] | None) -> str:
    """A re-plan request made from this review, with the detailed findings it left out: they say why each fix matters. Any other
    request comes back as it is."""
    review = verification if isinstance(verification, dict) else {}
    comments = str(review.get("comments") or "").strip()
    if review.get("status") not in ("concerns", "rejected") or not comments or comments not in change:
        return change
    found = [str(f.get("summary") or "").strip() for f in correctable_view(review)["findings"] if not f.get("unsupported_claim")]
    found = [f for f in dict.fromkeys(found) if f and f not in change]
    return change + ("\nFindings behind these:\n" + _bullets(found) if found else "")


def renew_allowance(job: dict[str, Any]) -> bool:
    """The person asked for another try at a plan its review sent back: YOLO's automatic corrections start again, so one new
    concern doesn't stop it at once. Only for a person's retry, or nothing would bound the loop. What was spent is kept
    (`earlier_attempts`), and an attempt that only waited for an AI is still open, so it isn't renewed."""
    budget = job.get("correction_budget")
    if retryable_stop(job.get("verification")) in ("", STOPPED_RESOURCE) or not isinstance(budget, dict):
        return False
    budget["earlier_attempts"] = int(budget.get("earlier_attempts") or 0) + int(budget.get("total_attempts") or 0)
    budget.update(total_attempts=0, correction_attempts=0, verification_retries=0, strategy_pivot_used=False, active_attempt=None)
    return True


def question_is_blocker(text: Any) -> bool:
    """A saved "question" that is really a blocker (no write access, an expired sign-in, a missing tool): an answer can't fix it.
    The workers already stop on these; this also catches one saved by an older version or another path."""
    if not text:
        return False
    try:
        from orchestrator.scripts.common import classify_clarification
        return classify_clarification(text)[0] == "blocking"
    except Exception:
        return False


def open_question(job: dict[str, Any]) -> str | None:
    """What the job is waiting for the person to answer, or None: what the Answer dialog asks."""
    if job.get("status") != "human-needed" or question_is_blocker(job.get("human_clarification_question")):
        return None  # a blocker isn't asked as a question
    asked = None if review_feedback_only(job) else job.get("human_clarification_question")  # review feedback isn't a question
    return asked or next((str(f.get("summary") or "").strip() for f in ((job.get("verification") or {}).get("findings") or [])
                          if isinstance(f, dict) and str(f.get("kind") or "").lower() == "human_decision" and str(f.get("summary") or "").strip()), None)


def review_feedback_only(job: dict[str, Any]) -> bool:
    """True when the job's saved "question" is only the architect's review feedback, which the plan is revised for, and nothing
    the person has to decide. This is the one gate every place that would ask the person goes through (the job page's question
    and its count, Resume, the run summary, the automatic resume): a job that needs more work is not a job that needs a person.

    A person is needed for: a decision the architect could not settle (a `human_decision` finding, or prose that asks for the
    user), a re-plan that would reduce approved requirements (a scope change; one that only lost or reworded a requirement is
    plan work, and one waiting on a prerequisite is that prerequisite's card), what the job it belongs to rules out, conflicting
    requirements, and anything not raised by the architect at all (the scope check, the builder, a debugger). Exhausted retries
    alone are not a decision. Works on a job saved before this gate existed: it reads what the job recorded, not how it was worded.
    """
    if not str(job.get("human_clarification_question") or "").strip():
        return False
    from orchestrator import living_spec
    plan = job.get("plan") if isinstance(job.get("plan"), dict) else {}
    risk = job.get("risk_assessment") if isinstance(job.get("risk_assessment"), dict) else {}
    if plan.get("lineage_violations") or risk.get("conflicts") or risk.get("behavior") == "stop_conflict":
        return False
    verification = job.get("verification") if isinstance(job.get("verification"), dict) else {}
    if verification.get("needs_human_decision") or classify_findings(verification)[DECISION]:
        return False
    stop = living_spec.replan_stop_action(job)
    if stop:   # a re-plan that would change approved requirements: only a scope change is the person's to decide
        return stop != "decision"   # a drift needs the plan corrected (Retry planning); a blocked requirement needs its prerequisite
    if str(job.get("clarification_asker") or "") != "architect":
        return False
    return verification.get("status") in ("rejected", "concerns")


def _bullets(items: list[str]) -> str:
    return "\n".join(f"- {item}" for item in items)


def _decision_text(verification: dict[str, Any], summaries: list[str]) -> str:
    """The decision, its options, what each means and the recommended choice: whatever the architect gave for each
    human_decision finding. A decision is only put to the person when it can be stated (the options below stay out when the
    architect gave none; nothing is invented)."""
    detail = {str(f.get("summary") or "").strip(): f for f in verification.get("findings") or [] if isinstance(f, dict)}
    lines = []
    for text in summaries:
        lines.append(f"- {text}")
        found = detail.get(text) or {}
        options = [str(o).strip() for o in (found.get("options") or []) if str(o).strip()] if isinstance(found.get("options"), list) else []
        if options:
            lines.append("  Options: " + "; ".join(options))
        for key, label in (("consequences", "If you choose differently"), ("recommendation", "Recommended")):
            if str(found.get(key) or "").strip():
                lines.append(f"  {label}: {str(found[key]).strip()}")
    return "\n".join(lines)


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
        return (f"YOLO stopped: the Senior Architect needs a decision only you can make.\n{_decision_text(verification, groups[DECISION])}\n"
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
    if stopped == STOPPED_RESOURCE:
        remaining = groups[CORRECTABLE] or [str(verification.get("comments") or "").strip()]
        return ("AI usage limit reached: plan improvements are identified, but no eligible AI is available to apply them."
                f"{tried}\nStill to apply:\n{_bullets(remaining)}\n"
                "Connect more free AI or wait for the limit to reset, then retry planning. Saved work is reused: the plan keeps these "
                "findings and nothing is started over.")
    reasons = {
        STOPPED_TIME: "the planning time budget ran out",
        STOPPED_BUDGET: "its automatic correction allowance is used up",
        STOPPED_FAILED: "the planner could not produce a usable revision",
        STOPPED_BLOCKED: "a revision would have changed requirements you approved",
        STOPPED_VERIFICATION: "the architect's claims could not be checked",
    }
    why = reasons.get(stopped, "the last revision did not clear the remaining concerns")
    remaining = groups[CORRECTABLE] + groups[EXTERNAL] or [str(verification.get("comments") or "").strip()]
    return (f"Plan couldn't pass review: the Senior Architect still {verdict} and {why}.{tried}\nStill unresolved:\n{_bullets(remaining)}\n"
            + ("Retry planning, or Approve to build this plan as it is." if int(outcome.get("round") or 1) >= oversight.MAX_ROUNDS
               else "Retry planning."))   # before that, Approve is one more revision, not a go-ahead (job_actions.approve)
