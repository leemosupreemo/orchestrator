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
import subprocess
from pathlib import Path
from typing import Any, Callable

LOG = logging.getLogger(__name__)

COMPLETE, VERIFYING, INCOMPLETE, DECISION = "complete", "verifying", "incomplete", "decision"
HEADLINES = {COMPLETE: "Complete", VERIFYING: "Verifying", INCOMPLETE: "Verification incomplete", DECISION: "Decision needed"}
# Jobs in these states have nothing to verify yet, or are finished and gone: say nothing.
QUIET = ("planned", "planning", "designing", "backlog", "decomposed", "scheduled", "discarded", "draft")
BUILDING = ("executing", "running", "in-progress", "debugging")


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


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


def _explain(gaps: list[str]) -> tuple[str, str]:
    """A plain reason and the next step for the first thing standing in the way (the raw gaps stay in the details)."""
    first = gaps[0]
    low = first.lower()
    if "test cases do not account" in low or "regression test case" in low:
        return ("Some requirements have no test case that proves them.", "Add the missing test cases (Edit plan), then retry.")
    if "setup changed" in low:
        return ("The project's build or checks changed after this job was verified.", "Retry verification so it is checked under the current setup.")
    if "stale" in low or "changed after" in low or "not bound to current commit" in low:
        return ("The code or requirements changed after they were last checked.", "Retry verification.")
    if "tests failed" in low or "test validation did not pass" in low or "did not pass" in low or "failed" in low:
        return ("The tests did not pass.", "Fix what failed, then retry.")
    if "review" in low:
        return ("The review did not finish or found requirements not met.", "Retry verification.")
    n = len(gaps)
    return (f"{_plural(n, 'requirement')} could not be verified." if n > 1 or "requirement" in low else "A required check could not be verified.",
            "Retry verification.")


def summarize(job: dict[str, Any], *, find: Callable[[str], dict[str, Any] | None] | None = None, root: Any = None,
              head: str | None = None, config: Any = None, checks: list[dict[str, Any]] | None = None,
              now: float | None = None) -> dict[str, Any] | None:
    """The four-state summary for `job`, or None when there is nothing to say yet (still being planned or built)."""
    from orchestrator import acceptance, job_parts
    status = str(job.get("status") or "")
    if status in QUIET:
        return None
    counts = check_counts(checks)
    out = job_parts.outcome(job, find, now=now) if find is not None and job_parts.has_parts(job) else None
    check = out["verification"] if out else None
    if status in BUILDING and not (out and out["parts_complete"]):
        return None  # being built: verification starts when the work does
    gaps = acceptance.missing_completion_evidence(job, root=root, head=head, find=find, config=config)

    def result(state: str, why: str, next_step: str = "", *, action: dict[str, str] | None = None, automatic: bool = False) -> dict[str, Any]:
        return {"state": state, "headline": HEADLINES[state], "why": why, "next": next_step, "action": action,
                "automatic": automatic, "counts": counts, "details": list(gaps) + ([out["headline"]] if out else [])}

    if status in ("completed", "archived"):
        return result(COMPLETE, "All required checks passed.") if not gaps else None  # never claim it for a finished job we can't vouch for
    undecided = [r for r in (out or {}).get("requirements", []) if r.get("state") == "set_aside"]
    blocker = job.get("blocker") if isinstance(job.get("blocker"), dict) and job["blocker"].get("kind") else None
    if undecided:
        names = "; ".join(str(r.get("text") or r.get("id")) for r in undecided[:3])
        return result(DECISION, f"{_plural(len(undecided), 'requirement')} can't be verified without your decision: {names}.",
                      "Waive it (it is accepted without verification) or give it a part to build (more work).")
    if blocker and gaps and gaps[0].startswith("Unresolved blocker"):
        return result(DECISION, f"{blocker.get('title') or 'Something'} needs your decision before this can finish.",
                      "Open the decision and choose how to go on.")
    if check is not None and check["state"] in ("running", "waiting"):
        return result(VERIFYING, "Checking that the combined result meets your requirements.", automatic=True)
    if check is not None and job_parts.retry_pending(job, check):
        return result(VERIFYING, "A check didn't finish, so Orchestrator is trying it again.", "You don't need to do anything yet.", automatic=True)
    if check is not None and check["state"] in ("none", "stale") and out["parts_complete"] and not out["gaps"]:
        return result(VERIFYING, "Every part is built; the final check is about to run.", "Orchestrator starts it by itself.", automatic=True)
    if not gaps:
        return result(COMPLETE, "All required checks passed.")
    why, next_step = _explain(gaps)
    action = None
    if check is not None and check["state"] == "failed":
        action = {"action": "fix_part", "label": "Make a part to fix it"}
        next_step = "Orchestrator can make a part that fixes what failed."
    elif check is not None and check["state"] == "unverified":
        action = {"action": "final_check", "label": "Retry verification"}
        if check.get("recoverable"):
            next_step = "Orchestrator already tried again by itself. Retry verification."
    return result(INCOMPLETE, why, next_step, action=action)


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


def for_job(root: Path, runtime_dir: Path, job: dict[str, Any]) -> dict[str, Any] | None:
    """`summarize` for a job on disk: its lineage, the commit it is judged at, the project's current checks and the checks
    that ran for it. A failure to read any of that is reported in the summary, never passed off as a verdict."""
    from orchestrator import job_lineage
    from orchestrator.project_config import load_project_config
    try:
        results = json.loads((runtime_dir / "output" / str(job.get("job_id")) / "test_commands.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        results = []
    try:
        return summarize(job, find=job_lineage.finder(runtime_dir), root=root, head=current_head(root, job.get("branch")),
                         config=load_project_config(root), checks=results if isinstance(results, list) else [])
    except Exception as exc:  # a broken record must not hide the page; say that verification couldn't be read
        LOG.warning("Could not summarize verification for %s: %s", job.get("job_id"), exc)
        return {"state": INCOMPLETE, "headline": HEADLINES[INCOMPLETE], "why": "Verification could not be read.",
                "next": "Open the details, or retry the job.", "action": None, "automatic": False, "counts": "",
                "details": [f"{type(exc).__name__}: {exc}"]}


def reconcile_parts(parts: dict[str, Any] | None, summary: dict[str, Any] | None) -> dict[str, Any] | None:
    """The Parts card must not say Complete while the verification summary says otherwise: the summary is built on the
    completion gate, the parts view only on part and requirement states."""
    if not parts or not summary or summary["state"] == COMPLETE or not parts.get("complete"):
        return parts
    return {**parts, "complete": False, "headline": f"All parts built · {summary['headline'].lower()}"}
