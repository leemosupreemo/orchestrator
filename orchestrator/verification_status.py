"""The job's verification in four words a person can read at a glance: Complete, Verifying, Verification incomplete or
Decision needed, with why and what happens next.

This is a view over the states the job already has, not a second state machine: `acceptance.missing_completion_evidence`
is the one authority on whether a job can be completed (nothing here is `complete` unless it returns no gaps),
`job_parts.verification` and `job_parts.outcome` say where a job with parts stands, and the job's own status and blocker say
whether it is still being built or waits on a person. Technical detail (the raw gaps, requirement states, check results)
goes in `details`, which the page folds away.
"""
from __future__ import annotations

import json
import logging
import re
import subprocess
from pathlib import Path
from typing import Any, Callable

LOG = logging.getLogger(__name__)

COMPLETE, VERIFYING, INCOMPLETE, DECISION = "verified", "checking", "incomplete", "decision"
PENDING, PLANNED = "pending", "planned"  # nothing to judge yet: work remains, or hasn't started. Neither is a verdict
FAILED, BLOCKED, OUTDATED = "failed", "blocked", "outdated"
HEADLINES = {COMPLETE: "Verified", VERIFYING: "Checking", INCOMPLETE: "Verification incomplete", DECISION: "Decision needed",
             PENDING: "Not started", PLANNED: "Not started", FAILED: "Tests failed", BLOCKED: "Verification blocked", OUTDATED: "Verification outdated"}
# Jobs in these states have nothing to verify yet, or are finished and gone: say nothing.
QUIET = ("planned", "planning", "designing", "backlog", "decomposed", "scheduled", "discarded", "draft")
BUILDING = ("executing", "running", "in-progress", "debugging")
WHEN_BUILT = "Checks will run when the required work is finished."
AWAITING_CHECKS = "The work is built. Its final checks haven't finished yet."
RETRY = {"action": "retry_verification", "label": "Verify"}  # reruns the checks only: nothing is rebuilt or re-planned


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


_AUDIT_NOTE_RE = re.compile(r"\s*\((?:verified|confirmed|checked|inspected|observed)\s+(?:by|via|from|in)\b[^)]*\)", re.I)
_SPEC_ID_TAIL_RE = re.compile(r"(?:(?<=[.!?])\s+|;\s+)(?:Blocks|Affects|Prevents|Applies to)\b[^.!?]*\b(?:R|FR|NFR|AC|TC|REQ)-\d+[^.!?]*[.!?]?\s*$", re.I)


def _succinct_prerequisite(text: Any) -> str:
    cleaned = _AUDIT_NOTE_RE.sub("", str(text or "")).strip()
    cleaned = _SPEC_ID_TAIL_RE.sub("", cleaned).strip()
    cleaned = re.split(r";\s+", cleaned, maxsplit=1)[0].strip().rstrip(".:; ")
    cleaned = re.sub(r"\s+", " ", cleaned)
    return f"{cleaned}." if cleaned else "A required prerequisite is missing."


def _label(name: Any) -> str:
    text = str(name or "").replace("_", " ").replace("-", " ").strip()
    return text[:1].upper() + text[1:]


def _rows(checks: list[dict[str, Any]] | None) -> tuple[list[str], list[str], list[dict[str, str]]]:
    """What the checks that ran for the job established: names passed, names that failed, and the required ones that could
    not run (name and reason). A check that is blocked and optional is not uncertainty about the job."""
    passed, failed, blocked = [], [], []
    for check in (c for c in checks or [] if isinstance(c, dict)):
        status, name = check.get("status"), _label(check.get("name"))
        if status == "passed":
            passed.append(name)
        elif status in ("failed", "timeout"):
            failed.append(name)
        elif status == "blocked" and check.get("required"):
            blocked.append({"name": name, "reason": str(check.get("reason") or "A required resource is unavailable.")})
    return passed, failed, blocked


def check_counts(checks: list[dict[str, Any]] | None) -> str:
    """'8 checks passed · 1 optional check skipped': the configured checks that ran for the job, in a line."""
    rows = [c for c in checks or [] if isinstance(c, dict)]
    if not rows:
        return ""
    passed = sum(1 for c in rows if c.get("status") == "passed")
    failed = sum(1 for c in rows if c.get("status") in ("failed", "timeout") or (c.get("status") == "blocked" and c.get("required")))
    skipped = sum(1 for c in rows if c.get("status") == "blocked" and not c.get("required"))
    parts = [f"{_plural(passed, 'check')} passed"]
    if failed:
        parts.append(f"{_plural(failed, 'required check')} didn't pass")
    if skipped:
        parts.append(f"{_plural(skipped, 'optional check')} skipped")
    return " · ".join(parts)


def acceptance_outdated(gaps: list[str]) -> bool:
    from orchestrator import acceptance
    return acceptance.outdated_setup(gaps)


def _explain(gaps: list[str], unproven: int = 0) -> tuple[str, str, str]:
    """The kind of thing standing in the way (one of the states), a plain reason, and the next step, from the first gap
    (the raw gaps stay in the details)."""
    first = gaps[0]
    low = first.lower()
    if low.startswith("the engineering quality check"):  # quality_gate.hold_reason already says it for a person
        return (INCOMPLETE, first, "Verify.")
    if "executed zero tests" in low:  # nothing was shown to be wrong, or right
        return (INCOMPLETE, first, "Fix the test command or add the missing tests, then verification runs again.")
    if "test cases do not account" in low or "regression test case" in low:
        return (INCOMPLETE, "Some requirements have no test case that proves them.", "Add the missing test cases (Edit plan), then retry.")
    if acceptance_outdated(gaps) or "configuration can't be read" in low:
        return (OUTDATED, "The project's build or checks changed after this job was verified.",
                "Verify so it is checked under the current setup. Your implementation is saved.")
    if "stale" in low or "changed after" in low or "not bound to current commit" in low:
        return (OUTDATED, "The code or requirements changed after they were last checked.", "Verify.")
    if "tests failed" in low or "test validation did not pass" in low or "did not pass" in low or "failed" in low:
        return (FAILED, "The tests found a problem with the implementation.", "Fix what failed, then verification runs again.")
    if "requested changes" in low:
        return (INCOMPLETE, "The review asked for changes or found requirements not met.", "Verify.")
    if "review" in low:
        return (INCOMPLETE, "The review didn't finish, so its checks prove nothing yet.", "Verify.")
    n = len(gaps)
    return (INCOMPLETE, f"{_plural(unproven or n, 'requirement')} could not be verified." if n > 1 or "requirement" in low else "A required check could not be verified.",
            "Verify.")


def _retry_helps(job: dict[str, Any], state: str, action: dict[str, Any] | None, gaps: list[str]) -> bool | None:
    """Whether checking again can settle the unverified requirements: True when that is what is offered, False when something has
    to change first, None when neither can be said."""
    if state == FAILED or str(job.get("test_status") or "").lower() == "failed" or (gaps and (
            "test cases do not account" in gaps[0].lower() or "executed zero tests" in gaps[0])):
        return False
    return True if action and action["label"] == RETRY["label"] else None


def summarize(job: dict[str, Any], *, find: Callable[[str], dict[str, Any] | None] | None = None, root: Any = None,
              head: str | None = None, config: Any = None, checks: list[dict[str, Any]] | None = None,
              now: float | None = None, failing_tests: list[str] | None = None) -> dict[str, Any] | None:
    """The summary for `job`, or None when there is nothing to say yet (still being planned or built). `state` is one of
    verified, checking, failed, incomplete, blocked, outdated, pending (it stopped with work left) or decision."""
    from orchestrator import acceptance, already_failing, blockers, job_parts, required_resources, requirement_status
    status = str(job.get("status") or "")
    if status in QUIET:
        return None
    counts = check_counts(checks)
    passed, failed, blocked = _rows(checks)
    if not blocked and isinstance(job.get("verification_blocked"), list):  # recorded on the job when the run paused for it
        blocked = [{"name": _label(b.get("name")), "reason": str(b.get("reason") or "A required resource is unavailable.")}
                   for b in job["verification_blocked"] if isinstance(b, dict)]
    out = job_parts.outcome(job, find, now=now) if find is not None else None  # None: a single job
    check = out["verification"] if out else None
    from orchestrator import job_problem  # a fix that passed leaves the job "debugging": its work is built, like any other's
    if status in BUILDING and not job_problem.last_fix_passed(job) and not (out and out["parts_complete"]):
        return None  # being built: verification starts when the work does
    gaps = acceptance.missing_completion_evidence(job, root=root, head=head, find=find, config=config)
    bug = acceptance.reproduction(job)
    details = list(gaps) + ([out["headline"]] if out else []) + ([f"Bug reproduction: {bug['label']}" + (f" ({bug['reason']})" if bug["reason"] else "")] if bug else [])
    skipped = (job.get("_test_execution") or {}).get("skipped_count") if isinstance(job.get("_test_execution"), dict) else None
    if skipped:
        details.append(f"The project's own tests skipped {_plural(int(skipped), 'test')}; none is tied to a planned case.")
    unshown = [_label(c.get("name")) for c in checks or [] if isinstance(c, dict) and c.get("required") and c.get("status") == "passed" and not c.get("tests")]
    details += [f"{name}: passed on its exit status only; it reported no tests" if name in unshown else f"{name}: passed" for name in passed] + [f"{name}: failed" for name in failed] + [f"{b['name']}: {b['reason']}" for b in blocked]

    def result(state: str, why: str, next_step: str = "", *, action: dict[str, Any] | None = None, automatic: bool = False) -> dict[str, Any]:
        return {"state": state, "headline": HEADLINES[state], "why": why, "next": next_step, "action": action, "requirements": requirements,
                "outcomes": outcomes, "limitations": _limitations(job) if state == COMPLETE else [],
                "retry_helps": _retry_helps(job, state, action, gaps),
                "lacking": [{"name": n["name"], "why": n.get("why") or ""} for n in lacking],
                "automatic": automatic, "counts": counts, "details": details,
                "tally": {"passed": len(passed), "failed": len(failed), "blocked": len(blocked)} if checks else None,
                "verified": passed, "uncertain": [{"name": n, "reason": "Did not pass."} for n in failed] + blocked}

    prerequisites = blockers.unresolved_external_prerequisites(job, root)
    lacking = required_resources.still_open(job, root)  # passing says nothing about what was asked for and couldn't be done
    requirements = requirement_status.rows(job, find=find, head=head, prerequisites=prerequisites)
    outcomes = requirement_status.outcomes(job, requirements)
    waived = sum(o["waived"] for o in outcomes)  # accepted without proof, so never left out of "passed"
    combined = job.get("outcome_verification")
    before = already_failing.note(already_failing.on(job) or already_failing.on(
        {"already_failing_tests": combined.get("already_failing")} if isinstance(combined, dict) else {}))
    if before and str(job.get("test_status") or "").lower() != "failed":
        details.append(before)
    passed_why = "All required checks passed." + (f" {before}" if before else "") + (f" {_plural(waived, 'condition')} {'was' if waived == 1 else 'were'} waived, not verified." if waived else "")
    final_retry = {"action": "final_check", "label": RETRY["label"]}
    if status in ("completed", "archived"):
        return result(COMPLETE, passed_why) if not gaps else None  # never claim it for a finished job we can't vouch for
    undecided = [r for r in (out or {}).get("requirements", []) if r.get("state") == "set_aside"]
    blocker = job.get("blocker") if isinstance(job.get("blocker"), dict) and job["blocker"].get("kind") else None
    if undecided:
        names = "; ".join(str(r.get("text") or r.get("id")) for r in undecided[:3])
        return result(DECISION, f"{_plural(len(undecided), 'requirement')} can't be verified without your decision: {names}.",
                      "Waive it (it is accepted without verification) or give it a part to build (more work).")
    if out and out["parts"] and not out["required"] and gaps:  # nothing is left to build or check, so neither can be offered
        return result(DECISION, "Every part was set aside, so there is nothing left to build or verify.",
                      "Bring a part back (Undo, in the plan), or archive this job.")
    if blocker and gaps and gaps[0].startswith("Unresolved blocker"):
        title = str(blocker.get("title") or "").strip().rstrip(".")
        detail = str(blocker.get("detail") or "").strip()
        reason = detail if title and detail.startswith(title) else " ".join(filter(None, [f"{title}." if title else "", detail]))
        reason = reason or "A required dependency is unavailable."
        return result(BLOCKED, reason, "", action=RETRY if check is None else None)
    if prerequisites and gaps and gaps[0].startswith("Unresolved external prerequisite"):
        lacking = []  # already reported as the blocking prerequisite; don't repeat under "Can't be proven without"
        return result(BLOCKED, _succinct_prerequisite(prerequisites[0]["summary"]), "Provide it, then confirm it.",
                      action=blockers.prerequisite_action(prerequisites[0]))
    if check is not None and check["state"] in ("running", "waiting"):
        return result(VERIFYING, "Checking that the combined result meets your requirements.", automatic=True)
    if check is not None and job_parts.retry_pending(job, check):
        return result(VERIFYING, "A check didn't finish, so Orchestrator is trying it again.", "You don't need to do anything yet.", automatic=True)
    if check is not None and check["state"] in ("none", "stale") and job_parts.ready_for_final_check(out):
        return result(VERIFYING, "Every part is built; the final check is about to run.", "Orchestrator starts it by itself.", automatic=True)
    if not gaps:
        return result(COMPLETE, passed_why)
    if blocked:  # a required check could not run: the implementation is not at fault, the environment is
        first = blocked[0]
        return result(BLOCKED, f"{first['name']} could not be verified: {first['reason']}",
                      "Resolve that, then retry. Your implementation is saved.",
                      action=RETRY if not check else final_retry if job_parts.ready_for_final_check(out) else None)
    unbuilt = any(r["status"] == requirement_status.NOT_IMPLEMENTED for r in requirements) or bool(out and not out["parts_complete"])
    untouched = not checks and not job.get("review_outcome") and not _tested(job) if check is None else check["state"] == "none"
    if unbuilt and untouched:  # it stopped, or waits for its parts, before anything could be verified
        if out is not None and check is not None:
            done = int(out.get("done") or 0)
            total = max(1, int(out.get("required") or 0))
            if failed:
                why = f"Part 1 has a failing check. Final verification across all {total} parts runs once every part is complete."
            elif passed or job.get("review_outcome") or _tested(job):
                why = f"Part 1 is verified. Final verification across all {total} parts runs once the remaining parts are complete."
            else:
                why = f"Final verification across all {total} parts runs once every part is complete."
            return {**result(PENDING, why), "headline": f"{done} of {total} completed", "details": []}
        return {**result(PENDING, WHEN_BUILT), "details": []}  # the gaps say what isn't proven, which is everything: not news
    unproven = [r for r in requirements if r["status"] not in (requirement_status.VERIFIED, requirement_status.WAIVED)]
    if lacking and unproven and all(r["status"] == requirement_status.BLOCKED for r in unproven):  # checking again would find the same
        add = next((n["id"] for n in lacking if n["kind"] in required_resources.ADDABLE), "")
        reason = lacking[0].get("why") or f"Waiting for {lacking[0]['name'].rstrip('. ')}."
        return result(BLOCKED, reason, "",
                      action={"action": "add_reference", "label": "Add required reference", "params": {"resource": add}} if add else None)
    state, why, next_step = _explain(gaps, sum(1 for o in outcomes if o["status"] not in (requirement_status.VERIFIED, requirement_status.WAIVED)))
    if state == FAILED and (names := [str(n) for n in failing_tests or [] if n]):
        why = f"{_plural(len(names), 'test')} failed: {', '.join(names[:3])}{f' and {len(names) - 3} more' if len(names) > 3 else ''}."
    elif state == INCOMPLETE and (unmet := [o["label"] for o in outcomes if o["status"] == requirement_status.FAILED]):  # a check looked and said no
        why = f"{_plural(len(unmet), 'requirement')} not met: {'; '.join(unmet[:2])}{f'; and {len(unmet) - 2} more' if len(unmet) > 2 else ''}".rstrip(".") + "."
        why = why.replace("….", "…")
    elif state == INCOMPLETE and "hasn't run" in why and not _tested(job) and not checks:
        why = "The required tests and checks haven't run on this work yet."
    action = None
    if check is not None and check["state"] == "failed":
        state, action = FAILED, {"action": "fix_part", "label": "Fix issues"}
        next_step = "Orchestrator can make a part that fixes what failed."
    elif check is not None and check["state"] == "unverified":
        action = final_retry
        if check.get("recoverable"):
            next_step = "Orchestrator already tried again by itself. Verify."
    elif state == FAILED or (check is None and "executed zero tests" in gaps[0]):  # checking again would run nothing again
        action = {"action": "debug", "label": "Fix issues"}
    elif state in (INCOMPLETE, OUTDATED) and check is None:
        action = RETRY  # a single job: check it again without building anything
    elif state in (INCOMPLETE, OUTDATED) and check is not None and "Verify" in next_step:
        action = final_retry
    if action and action["action"] == "final_check" and not job_parts.ready_for_final_check(out):
        action, next_step = None, f"Finish what's left first: {out['headline']}."  # a check now would have nothing to look at
    return result(state, why, next_step, action=action)


def _tested(job: dict[str, Any]) -> bool:
    return str(job.get("test_status") or "").lower() in ("passed", "failed")


def _limitations(job: dict[str, Any]) -> list[str]:
    """What the finished job says it doesn't prove, so that passing isn't read as more than it is."""
    from orchestrator import plan_notes
    plan = job.get("plan") if isinstance(job.get("plan"), dict) else {}
    return [n.get("summary") or n["text"] for n in plan_notes.read(plan.get("limitations"), labels=plan.get("note_labels"))]


def upcoming(job: dict[str, Any], *, checking: bool = False) -> dict[str, Any] | None:
    """What the job page shows while `summarize` has nothing to judge: what will be checked, and how far the work on it is.
    None when nothing is planned, or the job isn't going to be checked. `checking`: a run is building, testing or reviewing it now
    (`run_progress.checking`); a run doing anything else is no sign of it."""
    from orchestrator import requirement_status
    status = str(job.get("status") or "")
    planned = status in ("planned", "scheduled")
    if not planned and status not in BUILDING:
        return None
    rows = requirement_status.rows(job)
    if not rows:
        return None
    built = not planned and all(r["status"] != requirement_status.NOT_IMPLEMENTED for r in rows)
    checking = built and checking
    state = PLANNED if planned else VERIFYING if checking else PENDING
    return {"state": state, "headline": HEADLINES[state], "why": "The work is built and is being checked." if checking else AWAITING_CHECKS if built else WHEN_BUILT,
            "next": "", "action": None, "automatic": checking, "requirements": rows, "outcomes": requirement_status.outcomes(job, rows),
            "limitations": [], "retry_helps": None, "counts": "", "tally": None, "verified": [], "uncertain": [], "details": []}


def current_head(root: Path, branch: str | None = None) -> str | None:
    """The commit a job's evidence must be bound to: its branch's, else the checkout's own. The one place that says so;
    the completion actions use it too."""
    for ref in ([str(branch)] if branch else []) + ["HEAD"]:
        try:
            found = subprocess.run(["git", "-C", str(root), "rev-parse", ref], capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            continue
        if found.returncode == 0 and found.stdout.strip():
            return found.stdout.strip()
    return None


def for_job(root: Path, runtime_dir: Path, job: dict[str, Any], *, failing_tests: list[str] | None = None) -> dict[str, Any] | None:
    """`summarize` for a job on disk: its lineage, the commit it is judged at, the project's current checks and the checks
    that ran for it. A failure to read any of that is reported in the summary, never passed off as a verdict."""
    from orchestrator import job_lineage
    from orchestrator.project_config import load_project_config
    try:
        results = json.loads((runtime_dir / "output" / str(job.get("job_id")) / "test_commands.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        results = []
    try:
        head = current_head(root, job.get("branch"))
        result = summarize(job, find=job_lineage.finder(runtime_dir), root=root, head=head,
                         config=load_project_config(root), checks=results if isinstance(results, list) else [], failing_tests=failing_tests)
        gate = job.get("quality_gate")
        if result and isinstance(gate, dict) and gate.get("result"):
            from orchestrator import quality_gate
            lines = [quality_gate.summary(gate)] if head and gate.get("head") == head else ["Code quality: no current result for this revision."]
            if head and gate.get("head") == head:
                lines.extend(f"{f['title']} — {f.get('remediation', '')}" for f in gate.get("findings", [])
                             if f.get("title") and f.get("status") != "preexisting")
            result["details"] = [*(result.get("details") or []), *lines]
        return result
    except Exception as exc:  # a broken record must not hide the page; say that verification couldn't be read
        LOG.warning("Could not summarize verification for %s: %s", job.get("job_id"), exc)
        return {"state": INCOMPLETE, "headline": HEADLINES[INCOMPLETE], "why": "Verification could not be read.",
                "next": "Open the details, or retry the job.", "action": None, "automatic": False, "counts": "",
                "tally": None, "verified": [], "uncertain": [], "details": [f"{type(exc).__name__}: {exc}"]}


def reconcile_parts(parts: dict[str, Any] | None, summary: dict[str, Any] | None) -> dict[str, Any] | None:
    """The Parts card must not say Complete while the verification summary says otherwise: the summary is built on the
    completion gate, the parts view only on part and requirement states."""
    if not parts or not summary or summary["state"] == COMPLETE or not parts.get("complete"):
        return parts
    return {**parts, "complete": False, "headline": f"All parts built · {summary['headline'].lower()}"}


def evaluate_verification_outcomes(
    record: dict[str, Any],
    *,
    criteria: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Separate implementation, verification execution, and subject verification results (P0.2).

    An expected negative result (e.g. a fail-closed verification gate detecting missing assets)
    satisfies `implementation_result == "complete"` ONLY when explicitly grounded in a requirement
    or test contract; ungrounded failures are never automatically excused.
    """
    status = str(record.get("status") or "").lower()
    exit_code = record.get("exit_code")
    expected_neg = bool(record.get("expected_negative")) or str(record.get("expected_outcome") or "").lower() in (
        "fail", "failed", "negative", "missing_assets"
    )
    has_contract = bool(
        record.get("test_contract")
        or record.get("acceptance_criterion_id")
        or record.get("requirement_id")
    )
    grounded = bool(expected_neg and has_contract)

    if status == "blocked":
        return {
            "implementation_result": "incomplete",
            "execution_result": "blocked",
            "subject_result": "blocked",
            "expected_negative": expected_neg,
            "grounded": grounded,
            "reason": str(record.get("reason") or "Verification could not execute because a dependency is unavailable."),
        }
    if status == "timeout" or exit_code == 124:
        return {
            "implementation_result": "failed",
            "execution_result": "timeout",
            "subject_result": "failed",
            "expected_negative": expected_neg,
            "grounded": grounded,
            "reason": "Verification command timed out.",
        }

    neg_detected = status == "failed" or (isinstance(exit_code, int) and exit_code != 0)
    if grounded and neg_detected:
        subject = "missing_assets" if record.get("missing_assets") or str(record.get("expected_outcome") or "").lower() == "missing_assets" else "failed"
        return {
            "implementation_result": "complete",
            "execution_result": "passed",
            "subject_result": subject,
            "expected_negative": True,
            "grounded": True,
            "reason": str(record.get("reason") or "Verification command executed and detected the expected failure."),
        }
    if neg_detected:
        return {
            "implementation_result": "failed",
            "execution_result": "failed",
            "subject_result": "failed",
            "expected_negative": expected_neg,
            "grounded": grounded,
            "reason": str(record.get("reason") or "Verification failed."),
        }
    if grounded and not neg_detected:
        # Expected a fail-closed failure, but the command exited 0 without detecting it.
        return {
            "implementation_result": "failed",
            "execution_result": "passed",
            "subject_result": "passed",
            "expected_negative": True,
            "grounded": True,
            "reason": "Expected negative verification result was not produced (gate did not fail closed).",
        }
    return {
        "implementation_result": "complete",
        "execution_result": "passed",
        "subject_result": "passed",
        "expected_negative": False,
        "grounded": False,
        "reason": "Verification passed.",
    }
