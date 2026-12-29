"""Detect and stop agent rabbit holes before they burn correction budget or sprawl out of scope.

Reuses `orchestrator.scope_check` for diff-vs-plan evaluation without introducing a separate
state-management or LLM subsystem.
"""
from __future__ import annotations

import re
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
    new_project: bool = False,
) -> dict[str, Any]:
    """Return a structured finding when a working-tree diff has sprawled far beyond the approved plan."""
    plan = plan if isinstance(plan, dict) else {}
    plan_files = boundaries.plan_files(plan)
    if not plan_files:
        return {"detected": False}
    tasks = len(plan.get("tasks") or []) or 1
    changed = scope_check.parse_numstat(numstat, name_status)
    report = scope_check.evaluate(plan_files, tasks, changed, accepted=accepted, new_project=new_project)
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


CHANGING_APPROACH = "Changing approach — the previous attempt wasn't making progress."
MAX_UNTRACKED_COUNTED = 200
_STAGNATION_RE = re.compile(r"stopped in rabbit hole: ([^;()\n]+)")
_REPEATING_RE = re.compile(r"kept repeating: ([^)\n]+)")


def start_revision(job: dict[str, Any]) -> str:
    """The revision this job started from: the base pinned when it began (quality_base) or its recorded outcome base."""
    for key in ("quality_base", "outcome_base"):
        value = str(job.get(key) or "").strip()
        if value:
            return value
    return ""


def is_new_project(root: Path, job: dict[str, Any]) -> bool:
    """Whether the job started from a project without code. False when its start isn't known."""
    base = start_revision(job)
    listed = _git(root, "ls-tree", "-r", "-z", "--name-only", "--end-of-options", base) if base else None
    return listed is not None and listed.returncode == 0 and scope_check.without_code([f for f in listed.stdout.split("\0") if f])


def accepted_paths(job: dict[str, Any]) -> list[str]:
    """Paths whose extra scope a person has approved (the Job page's accept action and any amendment)."""
    out: list[str] = []
    for key in ("scope_accepted", "accepted_scope_paths"):
        if isinstance(job.get(key), list):
            out += [str(p) for p in job[key] if str(p).strip()]
    return list(dict.fromkeys(out))


def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, timeout=10)


def _line_count(path: Path) -> int:
    try:
        if path.stat().st_size > 1_000_000:
            return 0
        return len(path.read_text(encoding="utf-8").splitlines())
    except (OSError, UnicodeDecodeError):
        return 0


def job_changes(root: Path, job: dict[str, Any]) -> tuple[str, str] | None:
    """(numstat, name-status) of everything the job changed since it started: commits and uncommitted edits, tracked or new.

    None when git can't answer. Without a recorded start revision it falls back to the uncommitted changes against HEAD."""
    base = start_revision(job)
    if base and _git(root, "rev-parse", "--verify", "--end-of-options", f"{base}^{{commit}}").returncode != 0:
        base = ""
    target = base or "HEAD"
    numstat = _git(root, "diff", "--numstat", target)
    names = _git(root, "diff", "--name-status", "--no-renames", target)
    if numstat.returncode != 0 or names.returncode != 0:
        return None
    stat_text, name_text = numstat.stdout, names.stdout
    untracked = _git(root, "ls-files", "--others", "--exclude-standard")
    if untracked.returncode == 0:
        for rel in untracked.stdout.splitlines()[:MAX_UNTRACKED_COUNTED]:
            if rel.strip():
                stat_text += f"{_line_count(Path(root) / rel)}\t0\t{rel}\n"
                name_text += f"A\t{rel}\n"
    return stat_text, name_text


def check_workspace_scope_runaway(root: Path, job: dict[str, Any] | None) -> dict[str, Any]:
    """Judge everything the job has changed since it started against its approved plan; cheap enough to run at every
    task boundary, completed attempt and before each corrective iteration."""
    if not isinstance(job, dict):
        return {"detected": False}
    plan = job.get("plan") if isinstance(job.get("plan"), dict) else {}
    if not boundaries.plan_files(plan):
        return {"detected": False}
    try:
        changes = job_changes(root, job)
        if changes is None:
            return {"detected": False}
        return assess_scope_runaway(plan, changes[0], changes[1], accepted=accepted_paths(job) or None, new_project=is_new_project(root, job))
    except (OSError, subprocess.SubprocessError):
        return {"detected": False}


def stagnation_from_error(text: str) -> dict[str, Any] | None:
    """The stagnation behind a run_llm failure when every model stopped in a rabbit hole, else None.

    A provider problem (usage limit, outage, missing tool) never matches: those are recovered through model fallback and
    prerequisite recovery and are not the work's fault."""
    text = str(text or "")
    last = text.rsplit("Last error:", 1)[-1] if "Last error:" in text else text
    match = _STAGNATION_RE.search(last)
    if not match:
        return None
    repeating = _REPEATING_RE.search(text)
    return {
        "reason": match.group(1).strip(),
        "attempted": [x.strip() for x in repeating.group(1).split(",")] if repeating else [],
    }


def pivot_prompt(job: dict[str, Any], what_happened: str) -> str:
    """Instructions for a materially different approach: what stalled, what to keep and the goal that is still open."""
    goal = str((job.get("plan") or {}).get("summary") or job.get("title") or "the job") if isinstance(job, dict) else "the job"
    from orchestrator.scripts.common import stagnation_brief
    return "\n\n".join(part for part in (
        f"{CHANGING_APPROACH} {what_happened}".strip(),
        stagnation_brief(job),
        f"Still unresolved: {goal}. Keep the work already done that is correct, and do not start over.",
    ) if part)


def exhaustion_message(job: dict[str, Any], reason: str) -> str:
    """Why the job stopped, what is unresolved and what to do next, in plain words (no thresholds)."""
    goal = str((job.get("plan") or {}).get("summary") or job.get("title") or "this job") if isinstance(job, dict) else "this job"
    return (f"Stopped before finishing: the work stopped making progress ({reason}) and the allowed changes of approach are "
            f"used up. Not finished: {goal}. Next: look at what was tried, then give more direction or narrow the request "
            "and run it again. Nothing was marked complete.")
