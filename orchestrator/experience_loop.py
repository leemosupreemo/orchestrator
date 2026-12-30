"""Prototype-First Progressive Specification: the Human Experience Loop (`Build -> Experience -> Refine`).

Separates the two iteration loops in the orchestrator:
1. Autonomous Engineering Loop (`debug_job.py`):
   - Triggered by compiler errors, failing tests, or code review issues.
   - Owned by AI agents; does not modify product requirements; user is not interrupted.
2. Human Experience Loop (`experience_loop.py`):
   - Triggered when the user experiences a working version (`v0.1`, `v0.2`, ...) and reacts to it.
   - Classifies every reaction via a Change-Impact Classifier:
     * `visual_or_copy`      -> targeted implementation patch; spec invariants unchanged
     * `behavior_change`     -> updates LivingFeatureSpec acceptance criteria, supersedes prior assumption, locks regression tests
     * `new_capability`      -> creates a new rolling-wave story slice in the backlog
     * `fundamental_rethink` -> triggers Pass A + Pass B architectural & story replan
     * `undo`                -> safely reverts the last iteration commit/checkpoint and restores prior spec snapshot
   - Enforces an Architectural Decay / Cruft Guardrail: tracks file churn across iterations and injects a
     consolidation/refactor directive when the same files are repeatedly patched (>= 3 times).
   - Tracks Intent-Convergence telemetry: Time to First Experience (TTFE), Time per Feedback Iteration,
     Iterations to Acceptance, Rework/Regression Rate, and User Interaction Burden.
"""
from __future__ import annotations

import copy
from datetime import datetime, timezone
import json
import os
import re
import subprocess
import sys
from pathlib import Path, PurePosixPath
from typing import Any

from orchestrator import living_spec

FEEDBACK_TYPES = (
    "visual_or_copy",
    "behavior_change",
    "new_capability",
    "fundamental_rethink",
    "undo",
)

DEFAULT_ACTIONS = {
    "visual_or_copy": "targeted_implementation_change",
    "behavior_change": "update_acceptance_criteria_and_code",
    "new_capability": "create_new_story_slice",
    "fundamental_rethink": "revisit_architecture_and_stories",
    "undo": "revert_last_change",
}

CHURN_REFACTOR_THRESHOLD = 3

_UNDO_PATTERNS = re.compile(
    r"^\s*(?:undo|revert|roll\s*back|go\s+back|restore\s+previous|undo\s+that|revert\s+that|take\s+that\s+back)\b|"
    r"\b(?:undo\s+the\s+last|revert\s+the\s+last|back\s+to\s+v0\.\d+)\b",
    re.IGNORECASE,
)

_FUNDAMENTAL_PATTERNS = re.compile(
    r"\b(?:fundamental\s+rethink|start\s+over|scrap\s+this|rearchitect|re-architect|completely\s+different\s+approach|"
    r"wrong\s+architecture|replace\s+the\s+whole|redesign\s+from\s+scratch|switch\s+architecture)\b",
    re.IGNORECASE,
)

_NEW_CAPABILITY_PATTERNS = re.compile(
    r"\b(?:also\s+work\s+for|also\s+support|also\s+add\s+a\s+new|add\s+another\s+mode|add\s+a\s+new\s+screen|"
    r"expand\s+this\s+to|in\s+addition\s+add|new\s+capability|support\s+exporting|add\s+multiplayer|for\s+abstract\s+mode\s+too)\b",
    re.IGNORECASE,
)

_VISUAL_OR_COPY_PATTERNS = re.compile(
    r"\b(?:font|color|colour|padding|margin|spacing|alignment|icon|label|wording|copy|typo|text\s+size|"
    r"darker|lighter|bigger|smaller|button\s+style|border|rounded|shadow|opacity|animation\s+speed|tooltip|placeholder)\b",
    re.IGNORECASE,
)

_BEHAVIOR_PATTERNS = re.compile(
    r"\b(?:shouldn't\s+count|should\s+not\s+count|don't\s+count|do\s+not\s+count|normalize|normalise|"
    r"penalize|penalise|tie-breaker|ties|ranking|score|calculation|sort\s+by|filter\s+out|when\s+user|"
    r"behave\s+like|instead\s+of|allow|restrict|limit|validation|rule|logic|faster|slower|retry|retries)\b",
    re.IGNORECASE,
)


def _parse_iso(ts: Any) -> float | None:
    if isinstance(ts, (int, float)) and not isinstance(ts, bool):
        return float(ts)
    if not isinstance(ts, str) or not ts.strip():
        return None
    text = ts.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def current_version_label(job: dict[str, Any]) -> str:
    """Return the human-facing version label (`0.1`, `0.2`, ...) for a job."""
    versions = job.get("experience_versions") if isinstance(job.get("experience_versions"), list) else []
    if versions and isinstance(versions[-1], dict) and versions[-1].get("version"):
        return str(versions[-1]["version"])
    iteration = int(job.get("experience_iteration") or (1 if job.get("status") in ("review-needed", "completed") else 0))
    return f"0.{max(1, iteration)}" if iteration > 0 else "0.1"


def classify_feedback(feedback: str, job: dict[str, Any] | None = None) -> dict[str, Any]:
    """Run Change-Impact Analysis on user feedback to decide the safest convergence action."""
    text = " ".join(str(feedback or "").split()).strip()
    if not text:
        return {
            "feedback_type": "behavior_change",
            "default_action": DEFAULT_ACTIONS["behavior_change"],
            "updates_spec": True,
            "creates_story": False,
            "rebuilds_plan": False,
            "is_undo": False,
            "summary": "Empty feedback defaulted to behavior refinement.",
        }

    if _UNDO_PATTERNS.search(text):
        return {
            "feedback_type": "undo",
            "default_action": DEFAULT_ACTIONS["undo"],
            "updates_spec": True,
            "creates_story": False,
            "rebuilds_plan": False,
            "is_undo": True,
            "summary": "Revert the last experience iteration and restore the previous specification state.",
        }

    if _FUNDAMENTAL_PATTERNS.search(text):
        return {
            "feedback_type": "fundamental_rethink",
            "default_action": DEFAULT_ACTIONS["fundamental_rethink"],
            "updates_spec": True,
            "creates_story": True,
            "rebuilds_plan": True,
            "is_undo": False,
            "summary": "Revisit architecture and re-run two-pass specification and story decomposition.",
        }

    if _NEW_CAPABILITY_PATTERNS.search(text) and not _BEHAVIOR_PATTERNS.search(text.split(".")[0]):
        return {
            "feedback_type": "new_capability",
            "default_action": DEFAULT_ACTIONS["new_capability"],
            "updates_spec": True,
            "creates_story": True,
            "rebuilds_plan": False,
            "is_undo": False,
            "summary": "Queue a new rolling-wave story slice and evaluate dependencies without bloating the current slice.",
        }

    has_visual = bool(_VISUAL_OR_COPY_PATTERNS.search(text))
    has_behavior = bool(_BEHAVIOR_PATTERNS.search(text))
    if has_visual and not has_behavior:
        return {
            "feedback_type": "visual_or_copy",
            "default_action": DEFAULT_ACTIONS["visual_or_copy"],
            "updates_spec": False,
            "creates_story": False,
            "rebuilds_plan": False,
            "is_undo": False,
            "summary": "Targeted visual or copy adjustment; existing acceptance criteria remain locked.",
        }

    return {
        "feedback_type": "behavior_change",
        "default_action": DEFAULT_ACTIONS["behavior_change"],
        "updates_spec": True,
        "creates_story": False,
        "rebuilds_plan": False,
        "is_undo": False,
        "summary": "Update Living Feature Spec acceptance criteria, supersede conflicting assumptions, and update code/tests.",
    }


def record_version_commit(job: dict[str, Any], root: Path, sha: str) -> None:
    """Give the latest version its commit and the files that attempt really changed: what differs from the version before it,
    of the files this job's AI changed. Unknown (git can't say) is left unmeasured, never guessed from the plan."""
    versions = [v for v in job.get("experience_versions") or [] if isinstance(v, dict)]
    if not sha or not versions or versions[-1].get("commit"):
        return
    versions[-1]["commit"] = sha
    standing: list[dict[str, Any]] = []
    for v in versions[:-1]:  # an undo takes the attempt before it back out
        if v.get("feedback_type") == "undo":
            standing = standing[:-1]
        else:
            standing.append(v)
    before = str(standing[-1].get("commit") or "") if standing else ""
    if not before:
        return
    try:
        res = subprocess.run(["git", "-c", "core.quotepath=off", "diff", "--name-only", before, sha], cwd=str(root),
                             capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        return
    if res.returncode == 0:
        ours = {*(job.get("ai_modified_files") or []), *(job.get("ai_untracked_files") or [])}
        versions[-1].update(files_changed=[f for f in res.stdout.splitlines() if f in ours], files_measured=True)


def assess_iteration_churn(job: dict[str, Any]) -> dict[str, Any]:
    """Detect when repeated incremental patches indicate refactoring is safer than another narrow patch.

    Counts attempts that really changed a file. Not counted: files only planned (versions saved before `files_measured`
    listed those), undone attempts, and attempts that only trimmed unplanned files."""
    from orchestrator import scope_check
    counts: dict[str, int] = {}
    for v in job.get("experience_versions") or []:
        if not isinstance(v, dict) or v.get("feedback_type") == "undo" or scope_check.is_trim_request(v.get("feedback")):
            continue
        if not (v.get("files_measured") or v.get("feedback_type") == "initial_prototype"):
            continue
        for path in {str(f).strip() for f in v.get("files_changed") or []} - {""}:
            counts[path] = counts.get(path, 0) + 1

    hot_files = sorted(f for f, c in counts.items() if c >= CHURN_REFACTOR_THRESHOLD)
    directive = ""
    if hot_files:
        directive = (
            f"Architectural guardrail: {', '.join(f'`{f}`' for f in hot_files[:4])} changed in at least "
            f"{min(counts[f] for f in hot_files[:4])} attempts. Consolidate and refactor the underlying logic cleanly rather than "
            "layering another narrow conditional patch, while keeping all locked regression behaviors passing."
        )
    return {
        "refactor_recommended": bool(hot_files),
        "hot_files": hot_files,
        "file_touch_counts": counts,
        "directive": directive,
    }


def record_first_experience(job: dict[str, Any], *, commit_sha: str = "", now_iso: str | None = None) -> dict[str, Any]:
    """Mark a job as having reached its first playable experience (`v0.1`) and compute TTFE."""
    ts = now_iso or _now_iso()
    if not job.get("first_experience_at"):
        job["first_experience_at"] = ts
        created_ts = _parse_iso(job.get("created_at"))
        first_ts = _parse_iso(ts)
        if created_ts is not None and first_ts is not None and first_ts >= created_ts:
            job["ttfe_seconds"] = round(first_ts - created_ts, 2)

    versions = job.setdefault("experience_versions", [])
    if not versions:
        spec = job.get("spec") if isinstance(job.get("spec"), dict) else {}
        files = sorted(set((job.get("ai_modified_files") or []) + (job.get("ai_untracked_files") or [])))
        versions.append({
            "version": "0.1",
            "iteration": 1,
            "loop": "experience",
            "feedback": "",
            "feedback_type": "initial_prototype",
            "action_taken": "initial_slice_built",
            "summary": str((job.get("plan") or {}).get("summary") or job.get("title") or "Initial playable slice"),
            "commit": commit_sha,
            "files_changed": files,
            "assumed_hypotheses": list(spec.get("product_hypotheses") or []),
            "spec_snapshot": copy.deepcopy(spec),
            "refactor_recommended": False,
            "timestamp": ts,
        })
        job["experience_iteration"] = 1
        job["iteration_version"] = "0.1"
    return job


def apply_feedback_to_spec(
    spec: dict[str, Any],
    feedback: str,
    classification: dict[str, Any],
    *,
    from_orchestrator: bool = False,
) -> dict[str, Any]:
    """Progressively evolve the LivingFeatureSpec from user reaction while locking previously accepted behavior.

    `from_orchestrator` says `feedback` is Orchestrator's own instructions to the AI, or a review's: it is kept in the history,
    and what was asked for and approved stays exactly as it was."""
    updated = copy.deepcopy(spec) if isinstance(spec, dict) else {}
    text = " ".join(str(feedback or "").split()).strip()
    if not text:
        return updated

    fb_type = classification.get("feedback_type", "behavior_change")
    replaces = fb_type in ("behavior_change", "fundamental_rethink") and not from_orchestrator
    fb_tokens = living_spec._criterion_tokens(text)

    # 1. Lock existing acceptance criteria that are NOT superseded by this feedback
    existing_ac = list(updated.get("acceptance_criteria") or [])
    locked: list[dict[str, str]] = list(updated.get("locked_behaviors") or [])
    locked_texts = {item.get("text", "").lower() for item in locked if isinstance(item, dict)}

    kept_ac: list[dict[str, str]] = []
    for item in existing_ac:
        if not isinstance(item, dict) or not item.get("text"):
            continue
        item_tokens = living_spec._criterion_tokens(item["text"])
        overlap = len(item_tokens & fb_tokens)
        is_superseded = bool(
            replaces
            and item.get("provenance") == "inferred"
            and item_tokens
            and overlap >= max(1, len(item_tokens) // 2)
        )
        if is_superseded:
            continue
        kept_ac.append(item)
        if item["text"].lower() not in locked_texts:
            locked.append({
                "text": item["text"],
                "provenance": item.get("provenance", "explicit"),
                "source": item.get("source", "accepted_iteration"),
            })
            locked_texts.add(item["text"].lower())

    # 2. Supersede matching inferred assumptions or product hypotheses when user corrects behavior
    if replaces:
        new_assumptions = []
        for a in updated.get("assumptions") or []:
            a_text = a.get("text", "") if isinstance(a, dict) else str(a)
            a_tokens = living_spec._criterion_tokens(a_text)
            if a_tokens and len(a_tokens & fb_tokens) >= max(1, len(a_tokens) // 2):
                continue
            new_assumptions.append(a)
        updated["assumptions"] = new_assumptions

        for h in updated.get("product_hypotheses") or []:
            if isinstance(h, dict):
                h_tokens = living_spec._criterion_tokens(f"{h.get('question', '')} {h.get('chosen_default', '')}")
                if h_tokens and len(h_tokens & fb_tokens) >= 1:
                    h["status"] = "refined_by_user"
                    h["user_correction"] = text

    # 3. Record the user's reaction as explicit requirements / acceptance criteria or a new deferred story slice
    if from_orchestrator:
        pass
    elif fb_type == "new_capability":
        deferred = list(updated.get("deferred") or [])
        if text not in deferred:
            deferred.append(text)
        updated["deferred"] = deferred
        stories = list(updated.get("stories") or [])
        stories.append({
            "id": f"story-{len(stories) + 1}",
            "title": text[:120],
            "summary": text,
            "slice": "Next",
            "acceptance_criteria": [text],
            "depends_on": [stories[0]["id"]] if stories and isinstance(stories[0], dict) and stories[0].get("id") else [],
        })
        updated["stories"] = stories
    elif fb_type in ("behavior_change", "fundamental_rethink", "visual_or_copy"):
        sentences = [s.strip(" .") for s in re.split(r"(?<=[.!?])\s+|\n+", text) if s.strip(" .")]
        for sentence in sentences or [text]:
            entry = {
                "text": sentence,
                "provenance": "explicit",
                "source": "user_experience_feedback",
            }
            if fb_type != "visual_or_copy":
                if sentence.lower() not in {x.get("text", "").lower() for x in kept_ac}:
                    kept_ac.append(entry)
                func_reqs = list(updated.get("functional_requirements") or [])
                if sentence.lower() not in {x.get("text", "").lower() for x in func_reqs if isinstance(x, dict)}:
                    func_reqs.append(entry)
                updated["functional_requirements"] = func_reqs

    from orchestrator import acceptance
    acceptance.assign_ids(kept_ac, spec.get("acceptance_criteria") if isinstance(spec, dict) else None)
    updated["acceptance_criteria"] = kept_ac
    updated["locked_behaviors"] = locked
    history = list(updated.get("feedback_history") or [])
    history.append({
        "feedback": text,
        "feedback_type": fb_type,
        "action": classification.get("default_action", ""),
        "timestamp": _now_iso(),
    })
    updated["feedback_history"] = history
    return updated


def apply_experience_feedback(
    job: dict[str, Any],
    feedback: str,
    *,
    root: Path | None = None,
    runtime_dir: Path | None = None,
    now_iso: str | None = None,
    from_orchestrator: bool = False,
) -> dict[str, Any]:
    """Process a user's reaction to the working preview (`Build -> Experience -> Refine`).

    `from_orchestrator`: Orchestrator or a review wrote the feedback (see `apply_feedback_to_spec`). It only ever refines the
    work: its wording ("revert or remove…") can't undo a commit, start a new job or change the plan that was approved.

    Updates `job["spec"]`, `job["plan"]`, and `job["experience_versions"]`, runs the
    Change-Impact Classifier and Cruft/Refactor Guardrail, and returns a summary dict
    describing the next execution action (`"build_refinement"`, `"replan"`, `"backlog_slice_created"`, or `"reverted"`).
    """
    ts = now_iso or _now_iso()
    record_first_experience(job, now_iso=ts)
    classification = classify_feedback(feedback, job) if not from_orchestrator else {
        **classify_feedback("", job), "summary": "Fix what the review or Orchestrator's own checks found, within the approved plan."}
    fb_type = classification["feedback_type"]
    versions: list[dict[str, Any]] = job.setdefault("experience_versions", [])

    # Handle "Undo that": revert last iteration commit (if git repo available) and restore previous spec snapshot
    if fb_type == "undo":
        reverted_commit = ""
        if len(versions) >= 2:
            last_ver = versions[-1]
            prev_ver = versions[-2]
            if isinstance(prev_ver.get("spec_snapshot"), dict) and prev_ver["spec_snapshot"]:
                job["spec"] = copy.deepcopy(prev_ver["spec_snapshot"])
                job["plan"] = living_spec.merge_spec_into_plan(
                    job.get("plan") or {},
                    job["spec"],
                    job.get("risk_assessment") or {},
                )
            commit_to_revert = str(last_ver.get("commit") or "").strip()
            if commit_to_revert and root and (Path(root) / ".git").exists():
                try:
                    res = subprocess.run(
                        ["git", "revert", "--no-edit", commit_to_revert],
                        cwd=str(root),
                        capture_output=True,
                        text=True,
                        timeout=30,
                        check=False,
                    )
                    if res.returncode == 0:
                        reverted_commit = commit_to_revert
                except Exception:
                    pass
        next_num = len(versions) + 1
        ver_label = f"0.{next_num}"
        entry = {
            "version": ver_label,
            "iteration": next_num,
            "loop": "experience",
            "feedback": feedback,
            "feedback_type": "undo",
            "action_taken": "reverted_last_iteration",
            "summary": f"Reverted iteration to previous state{f' (commit {reverted_commit[:7]})' if reverted_commit else ''}.",
            "commit": reverted_commit,
            "files_changed": [],
            "spec_snapshot": copy.deepcopy(job.get("spec") or {}),
            "refactor_recommended": False,
            "timestamp": ts,
        }
        versions.append(entry)
        job["experience_iteration"] = next_num
        job["iteration_version"] = ver_label
        return {
            "version": ver_label,
            "iteration": next_num,
            "classification": classification,
            "next_execution": "reverted",
            "refactor_recommended": False,
            "reverted_commit": reverted_commit,
            "entry": entry,
        }

    # Evolve the LivingFeatureSpec with the user's feedback
    current_spec = job.get("spec") if isinstance(job.get("spec"), dict) else living_spec.normalize(
        job.get("plan") or {},
        raw_input=str(job.get("raw_input") or job.get("title") or ""),
        root=root,
        runtime_dir=runtime_dir,
        consume_kpi_recommendation=False,
    )
    updated_spec = apply_feedback_to_spec(current_spec, feedback, classification, from_orchestrator=from_orchestrator)
    job["spec"] = updated_spec

    plan = job.get("plan") if isinstance(job.get("plan"), dict) else {}
    if fb_type in ("behavior_change", "fundamental_rethink") and not from_orchestrator:
        plan["acceptance_criteria"] = [a["text"] for a in updated_spec.get("acceptance_criteria") or [] if isinstance(a, dict)]
    if not from_orchestrator:
        plan = living_spec.merge_spec_into_plan(plan, updated_spec, job.get("risk_assessment") or {})
    job["plan"] = plan

    # Check architectural churn / refactor guardrail
    churn = assess_iteration_churn(job)
    job["churn_guardrail"] = churn

    # If new capability, create rolling-wave deferred backlog job immediately
    created_backlog: list[str] = []
    resolved_runtime = Path(runtime_dir) if runtime_dir is not None else (Path(root) / ".orchestrator" if root is not None else None)
    if fb_type == "new_capability" and resolved_runtime is not None:
        try:
            created_backlog = living_spec.create_deferred_backlog_jobs(resolved_runtime, job)
        except Exception:
            created_backlog = []

    next_num = len(versions) + 1
    ver_label = f"0.{next_num}"
    if fb_type == "new_capability":
        next_exec = "backlog_slice_created"
    elif fb_type == "fundamental_rethink":
        next_exec = "replan"
    else:
        next_exec = "build_refinement"

    entry = {
        "version": ver_label,
        "iteration": next_num,
        "loop": "experience",
        "feedback": feedback,
        "feedback_type": fb_type,
        "action_taken": classification["default_action"],
        "summary": classification["summary"],
        "commit": "",
        "files_changed": [],  # known once it is built (record_version_commit)
        "spec_snapshot": copy.deepcopy(updated_spec),
        "refactor_recommended": churn["refactor_recommended"],
        "refactor_directive": churn["directive"],
        "created_backlog_jobs": created_backlog,
        "timestamp": ts,
    }
    versions.append(entry)
    job["experience_iteration"] = next_num
    job["iteration_version"] = ver_label
    return {
        "version": ver_label,
        "iteration": next_num,
        "classification": classification,
        "next_execution": next_exec,
        "refactor_recommended": churn["refactor_recommended"],
        "refactor_directive": churn["directive"],
        "created_backlog_jobs": created_backlog,
        "entry": entry,
    }


def format_refinement_prompt(job: dict[str, Any], feedback: str, outcome: dict[str, Any]) -> str:
    """Build the targeted refinement instruction for the builder, including locked regression invariants and refactor guardrails."""
    cls = outcome.get("classification") or {}
    spec = job.get("spec") if isinstance(job.get("spec"), dict) else {}
    lines = [
        f"### EXPERIENCE REFINEMENT (Version v{outcome.get('version', '0.2')} · {cls.get('feedback_type', 'behavior_change')}) ###",
        f"User Reaction: {feedback}",
        f"Change-Impact Action: {cls.get('default_action', '')} — {cls.get('summary', '')}",
    ]
    if outcome.get("refactor_recommended") and outcome.get("refactor_directive"):
        lines.extend(["", f"### 🧹 ARCHITECTURAL REFACTOR GUARDRAIL ###", outcome["refactor_directive"]])
    locked = spec.get("locked_behaviors") or []
    if locked:
        lines.append("\n### LOCKED BEHAVIORS FROM PREVIOUS ITERATIONS (MUST NOT REGRESS) ###")
        for item in locked[:12]:
            text = item.get("text") if isinstance(item, dict) else str(item)
            if text:
                lines.append(f"- {text}")
    ac = spec.get("acceptance_criteria") or []
    if ac:
        lines.append("\n### UPDATED ACCEPTANCE CRITERIA ###")
        for item in ac[:12]:
            text = item.get("text") if isinstance(item, dict) else str(item)
            prov = item.get("provenance", "explicit") if isinstance(item, dict) else "explicit"
            if text:
                lines.append(f"- [{prov}] {text}")
    return "\n".join(lines)


GUESS_CATEGORIES = ("product_hypothesis", "default_assumption")  # risk_engine's categories for what it had to guess


def experience_summary(job: dict[str, Any]) -> dict[str, Any]:
    """Structured experience-workspace state exposed to the web UI for a job."""
    spec = job.get("spec") if isinstance(job.get("spec"), dict) else {}
    versions = job.get("experience_versions") if isinstance(job.get("experience_versions"), list) else []
    version_label = current_version_label(job)
    iteration_num = int(job.get("experience_iteration") or (len(versions) if versions else 1))
    # Only real guesses the user might want otherwise: not what the planner was already sure of, nor one since corrected.
    hypotheses = [h for h in spec.get("product_hypotheses") or [] if isinstance(h, dict)
                  and h.get("category", "product_hypothesis") in GUESS_CATEGORIES and h.get("status") != "refined_by_user"]
    churn = assess_iteration_churn(job)  # worked out when read: a job may have saved one counted from planned files
    return {
        "version": version_label,
        "iteration": iteration_num,
        "preview_ready": job.get("status") == "review-needed",
        "ttfe_seconds": job.get("ttfe_seconds"),
        "first_experience_at": job.get("first_experience_at"),
        "product_hypotheses": hypotheses,
        "locked_behaviors": list(spec.get("locked_behaviors") or []),
        "versions": [
            {
                "version": v.get("version"),
                "iteration": v.get("iteration"),
                "feedback": v.get("feedback", ""),
                "feedback_type": v.get("feedback_type", ""),
                "action_taken": v.get("action_taken", ""),
                "summary": v.get("summary", ""),
                "commit": v.get("commit", ""),
                "refactor_recommended": bool(v.get("refactor_recommended")),
                "timestamp": v.get("timestamp", ""),
            }
            for v in versions if isinstance(v, dict)
        ],
        "churn_guardrail": {
            "refactor_recommended": bool(churn.get("refactor_recommended")),
            "hot_files": list(churn.get("hot_files") or []),
            "directive": str(churn.get("directive") or ""),
        },
    }


def compute_convergence_metrics(jobs: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute the 5 prototype-first Intent-Convergence Metrics across project job history:
    1. Time to First Experience (TTFE)
    2. Time per Feedback Iteration
    3. Iterations to Acceptance
    4. Rework & Regression Rate
    5. User Interaction Burden (questions + manual approvals before first experience)
    """
    ttfe_samples: list[float] = []
    iteration_durations: list[float] = []
    iterations_to_accept: list[int] = []
    total_refinements = 0
    regressed_or_undone_refinements = 0
    interaction_burdens: list[int] = []

    for j in jobs:
        if not isinstance(j, dict):
            continue
        # 1. TTFE
        ttfe = j.get("ttfe_seconds")
        if isinstance(ttfe, (int, float)) and not isinstance(ttfe, bool) and ttfe >= 0:
            ttfe_samples.append(float(ttfe))
        else:
            c_ts = _parse_iso(j.get("created_at"))
            f_ts = _parse_iso(j.get("first_experience_at"))
            if c_ts is not None and f_ts is not None and f_ts >= c_ts:
                ttfe_samples.append(f_ts - c_ts)

        # 2 & 4. Iteration durations & Rework/Regression Rate
        versions = [v for v in (j.get("experience_versions") or []) if isinstance(v, dict)]
        for idx, v in enumerate(versions):
            dur = v.get("duration_seconds")
            if isinstance(dur, (int, float)) and dur >= 0:
                iteration_durations.append(float(dur))
            elif idx > 0:
                prev_ts = _parse_iso(versions[idx - 1].get("timestamp"))
                cur_ts = _parse_iso(v.get("timestamp"))
                if prev_ts is not None and cur_ts is not None and cur_ts >= prev_ts:
                    iteration_durations.append(cur_ts - prev_ts)
            if v.get("feedback_type") and v.get("feedback_type") != "initial_prototype":
                total_refinements += 1
                if v.get("feedback_type") == "undo" or v.get("regressed") or v.get("refactor_recommended"):
                    regressed_or_undone_refinements += 1

        # 3. Iterations to Acceptance (for completed/merged jobs)
        if j.get("status") == "completed":
            iters = int(j.get("experience_iteration") or (len(versions) if versions else 1))
            iterations_to_accept.append(max(1, iters))

        # 5. User Interaction Burden (human questions + manual gate approvals before first experience)
        manual_questions = sum(
            1 for c in (j.get("clarification_history") or [])
            if isinstance(c, dict) and not c.get("auto")
        )
        manual_approval = 0 if (j.get("auto_passed_gates") or j.get("yolo") or j.get("is_yolo") or j.get("type") == "quick-fix") else (1 if j.get("approved") else 0)
        interaction_burdens.append(manual_questions + manual_approval)

    avg_ttfe = round(sum(ttfe_samples) / len(ttfe_samples), 1) if ttfe_samples else None
    avg_iter_time = round(sum(iteration_durations) / len(iteration_durations), 1) if iteration_durations else None
    avg_iters_accept = round(sum(iterations_to_accept) / len(iterations_to_accept), 2) if iterations_to_accept else None
    rework_rate = round((regressed_or_undone_refinements / total_refinements) * 100, 1) if total_refinements > 0 else 0.0
    avg_burden = round(sum(interaction_burdens) / len(interaction_burdens), 2) if interaction_burdens else 0.0

    return {
        "avg_ttfe_seconds": avg_ttfe,
        "ttfe_samples": len(ttfe_samples),
        "avg_iteration_seconds": avg_iter_time,
        "avg_iterations_to_accept": avg_iters_accept,
        "rework_regression_rate": rework_rate,
        "total_experience_refinements": total_refinements,
        "avg_interaction_burden": avg_burden,
        "top_rework_causes": summarize_rework_patterns(jobs),
    }


# ---- lessons: what went wrong, what was shown to work, and when each still applies (`.orchestrator/lessons.json`)
#
# A lesson is an observation until a later verified completion shows what worked; only then is it guidance. It is the same problem,
# not the same wording, that makes two lessons one (category plus shared requirement or finding ids, failing tests, files).
# Lessons travel with the jobs through the project's state ref (job_sync) and are merged there by `merge_lessons`.

LESSON_VERSION = 2
MAX_LESSONS = 40
MAX_SOLUTIONS = 20     # what worked has its own room, so it never pushes out what went wrong
MAX_ATTEMPTS = 40
MAX_JOBS = 8
MAX_REFS = 6
MAX_BLOCK_CHARS = 1600
RECENT_DAYS = (30, 90)

CATEGORIES = {
    "ineffective_attempts": "repeated attempts that changed nothing",
    "unsupported_verification": "a completion claim without evidence",
    "unnecessary_complexity": "duplicated or unneeded work",
    "ux_inconsistency": "a material UX or design inconsistency",
    "corrective_regression": "a correction that broke something that worked",
    "misunderstood_intent": "the requested outcome was not delivered",
    "proven_solution": "work that finished verified, and how",
    "other": "an unsuccessful job",
}
SOLUTION = "solution"  # the kind of a lesson that records what worked rather than what failed
KIND_CATEGORY = {
    SOLUTION: "proven_solution",
    "no_op_loop": "ineffective_attempts", "identical_code_state": "ineffective_attempts", "file_churn": "ineffective_attempts",
    "oscillating_hypothesis": "ineffective_attempts", "stagnant_failures": "ineffective_attempts", "stagnation": "ineffective_attempts",
    "debug_stall": "ineffective_attempts", "scope_runaway": "unnecessary_complexity",
}
# What each role should be told it can use a lesson for; categories a role cares most about rank a little higher for it.
ROLE_INTRO = {
    "planner": "Avoid repeating an approach that already failed here:",
    "builder": "Reuse what worked here and do not repeat what failed:",
    "debugger": "Known unsuccessful attempts and verified fixes; do not repeat a failed hypothesis:",
    "reviewer": "If one applies to this diff, check it:",
}
SOLUTION_INTRO = "Similar work that finished verified here; start from it where it fits:"
ROLE_CATEGORIES = {
    "planner": {"unnecessary_complexity", "misunderstood_intent"},
    "builder": {"unnecessary_complexity", "ux_inconsistency", "corrective_regression"},
    "debugger": {"ineffective_attempts", "corrective_regression"},
    "reviewer": {"corrective_regression", "unsupported_verification", "unnecessary_complexity", "ux_inconsistency"},
}
_STOP = frozenset("that this with from have been were when into than then them they their there what which while would could should "
                  "after before again over under about does done only also still same each other more most some such".split())


def _lessons_path(root: Path) -> Path:
    return root / ".orchestrator" / "lessons.json"


def _words(text: Any) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]{4,}", str(text or "").lower()) if w not in _STOP}


def _clean(text: Any, limit: int) -> str:
    """Short single-line text with anything secret-looking removed: lessons are shared between computers."""
    from orchestrator.project_scan import redact
    return " ".join(redact(str(text or "")).split())[:limit]


def _refs(values: Any, limit: int = MAX_REFS) -> list[str]:
    return list(dict.fromkeys(str(v).strip()[:200] for v in (values or []) if str(v).strip()))[:limit]


def _digest(root: Path, rel: str) -> str:
    """A short fingerprint of a file as it is now ("" when it is gone): what a lesson's files looked like when it was learned."""
    import hashlib
    try:
        path = Path(root) / rel
        return hashlib.sha1(path.read_bytes()[:1_000_000]).hexdigest()[:12] if path.is_file() else ""
    except OSError:
        return ""


def _subsystem(files: list[str]) -> str:
    parents = [str(Path(f).parent).replace("\\", "/") for f in files]
    return max(set(parents), key=parents.count) if parents and parents[0] != "." else ""


def _topic(text: str) -> str:
    from orchestrator.scripts.common import stable_finding_key
    return stable_finding_key(text)


_LOCAL_ID = re.compile(r"^(?:R|FR|NFR|AC|CR|REQ)-\d+$", re.I)


def _is_stable_key(key: str) -> bool:
    """A finding identity that means the same thing in any job: a topic key (`common.stable_finding_key`). Requirement numbers
    (`R-2`, `req:FR-1`) are numbered per job, and a bare file name only says where, so neither identifies a problem."""
    return "topic:" in key and "req:" not in key and not _LOCAL_ID.match(key)


def _upgrade_resolution(resolution: Any) -> dict[str, Any] | None:
    """A stored resolution in the current vocabulary. Before remedies were told apart from recoveries, "verified" meant only that
    the job finished verified, so it is read as that and claims no remedy."""
    if not isinstance(resolution, dict):
        return None
    status = resolution.get("status")
    status = "recovered" if status == "verified" else status
    return {**resolution, "status": status} if status in _RESOLUTION_RANK else None


def _upgrade(entry: Any) -> dict[str, Any] | None:
    """A stored lesson in the current shape; entries written before attempts were tracked keep their count as distinct attempts."""
    if not isinstance(entry, dict):
        return None
    what = _clean(entry.get("what") or entry.get("reason"), 220)
    if not what:
        return None
    kind = str(entry.get("kind") or "failure")[:40]
    attempts = _refs(entry.get("attempts"), MAX_ATTEMPTS)
    if not attempts:
        attempts = [f"legacy:{entry.get('job_id') or 'unknown'}:{n}" for n in range(min(int(entry.get("count") or 1), 5))]
    files = _refs(entry.get("files"))
    resolution = _upgrade_resolution(entry.get("resolution"))
    raw_ids = _refs(entry.get("ids"), MAX_REFS * 2)
    local = {str(j)[:80]: _refs(v) for j, v in (entry.get("local") or {}).items()} if isinstance(entry.get("local"), dict) else {}
    loose = [i for i in raw_ids if not _is_stable_key(i)]
    if loose:                                           # job-local ids belong to the job that recorded them
        owner = (_refs(entry.get("jobs") or [entry.get("job_id")], 1) or [""])[0]
        local[owner] = _refs([*local.get(owner, []), *loose])
    out = {
        "id": str(entry.get("id") or entry.get("pattern_key") or f"{kind}:{_topic(what)}")[:120],
        "category": entry.get("category") if entry.get("category") in CATEGORIES and kind != SOLUTION else KIND_CATEGORY.get(kind, "other"),
        "kind": kind, "what": what, "why": _clean(entry.get("why"), 200), "files": files, "symbols": _refs(entry.get("symbols")),
        "ids": [i for i in raw_ids if _is_stable_key(i)][:MAX_REFS], "local": dict(sorted(local.items())[:MAX_JOBS]),
        "subsystem": str(entry.get("subsystem") or _subsystem(files))[:200],
        "attempts": attempts, "jobs": _refs(entry.get("jobs") or [entry.get("job_id")], MAX_JOBS),
        "first_seen": str(entry.get("first_seen") or entry.get("last_seen") or ""), "last_seen": str(entry.get("last_seen") or ""),
        "resolution": resolution, "file_state": entry.get("file_state") if isinstance(entry.get("file_state"), dict) else {},
    }
    if isinstance(entry.get("decision"), dict) and entry["decision"].get("status") in ("promoted", "dismissed"):
        out["decision"] = entry["decision"]             # what a person said about making it lasting guidance (project_learning)
    out["count"] = len(attempts)
    return out


def stored_lessons(root: Path) -> list[dict[str, Any]]:
    """The stored lessons, whichever version wrote them."""
    try:
        data = json.loads(_lessons_path(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    items = data.get("lessons") if isinstance(data, dict) else data
    if not isinstance(items, list):
        return []
    return [e for e in (_upgrade(x) for x in items) if e]


def _strong_evidence(entry: dict[str, Any]) -> set[str]:
    """What identifies a problem in any job: the failing tests and the stable finding keys."""
    return set(entry["symbols"]) | set(entry["ids"])


def _same_problem(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """The same underlying problem: one category, and either the same failing test or stable finding, or, when a lesson names
    neither, the same described behavior in the same place. Sharing a file, or a requirement number that only means something
    inside one job, never makes two lessons one; two lessons that each name different tests or findings are different
    problems however alike their wording."""
    if a["category"] != b["category"]:
        return False
    if a["kind"] == SOLUTION:                           # the same work done again: alike in words, and in a place they share
        from orchestrator.job_overlap import similarity
        return bool(set(a["files"]) & set(b["files"])) and bool(similarity(a["what"], b["what"]))
    strong_a, strong_b = _strong_evidence(a), _strong_evidence(b)
    if strong_a and strong_b:
        return bool(strong_a & strong_b)
    placed = bool(set(a["files"]) & set(b["files"])) if (a["files"] and b["files"]) else not (a["files"] or b["files"])
    return placed and _topic(a["what"]) == _topic(b["what"])


# recovered: the job finished verified, nothing more is claimed; remedied: the correction history shows what resolved this
# specific failure; recurred: a remedy was recorded and the problem came back in a later attempt.
_RESOLUTION_RANK = {"recovered": 1, "remedied": 2, "recurred": 3}


def _resolution_order(resolution: dict[str, Any]) -> tuple[int, str, int, str]:
    """Which resolution to keep: anything that carries a remedy (remedied, or recurred after one) outranks a bare recovery, since
    a recovery claims nothing and must never wipe out what was established; otherwise the newest."""
    status = resolution.get("status")
    return (0 if status == "recovered" else 1, str(resolution.get("at")), _RESOLUTION_RANK.get(status, 0), str(resolution.get("job")))


def _fold(into: dict[str, Any], other: dict[str, Any]) -> None:
    """Merge `other` (the same problem) into `into`: every distinct attempt, job and reference is kept, and every choice between
    two values is made the same way whichever lesson came first, so two computers folding the same lessons agree byte for byte."""
    into["id"] = min(into["id"], other["id"])
    into["kind"] = min(into["kind"], other["kind"])
    for key, cap in (("attempts", MAX_ATTEMPTS), ("jobs", MAX_JOBS), ("files", MAX_REFS), ("symbols", MAX_REFS), ("ids", MAX_REFS)):
        into[key] = _refs(sorted({*into[key], *other[key]}), cap)
    into["local"] = dict(sorted({j: _refs(sorted({*into["local"].get(j, []), *other["local"].get(j, [])}))
                                 for j in {*into["local"], *other["local"]}}.items())[:MAX_JOBS])
    firsts = [x for x in (into["first_seen"], other["first_seen"]) if x]
    into["first_seen"] = min(firsts) if firsts else ""
    if (other["last_seen"], json.dumps(other["file_state"], sort_keys=True)) > (into["last_seen"], json.dumps(into["file_state"], sort_keys=True)):
        into["file_state"] = other["file_state"]
    into["last_seen"] = max(into["last_seen"], other["last_seen"])
    into["why"] = min((x for x in (into["why"], other["why"]) if x), default="")
    into["subsystem"] = min((x for x in (into["subsystem"], other["subsystem"]) if x), default="")
    mine, theirs = into.get("resolution"), other.get("resolution")
    if theirs and (not mine or _resolution_order(theirs) > _resolution_order(mine)):
        into["resolution"] = theirs
    decisions = [d for d in (into.get("decision"), other.get("decision")) if d]
    if decisions:
        into["decision"] = max(decisions, key=lambda d: (str(d.get("at")), json.dumps(d, sort_keys=True)))
    into["count"] = len(into["attempts"])


def merge_lessons(*stores: Any) -> list[dict[str, Any]]:
    """The union of lessons from several computers' stores, the same problem folded into one. Order of the stores does not matter."""
    items = sorted((e for store in stores for e in (_upgrade(x) for x in (store if isinstance(store, list) else [])) if e),
                   key=lambda e: (e["first_seen"], e["id"], json.dumps(e, sort_keys=True)))
    merged: list[dict[str, Any]] = []
    for entry in items:
        match = next((m for m in merged if _same_problem(m, entry)), None)
        if match is None:
            merged.append(entry)
        else:
            _fold(match, entry)
    merged.sort(key=lambda e: (len(e["jobs"]), e["count"], e["last_seen"]), reverse=True)
    solutions = [e for e in merged if e["kind"] == SOLUTION]
    return [e for e in merged if e["kind"] != SOLUTION][:MAX_LESSONS] + solutions[:MAX_SOLUTIONS]


def _update(root: Path, mutate) -> None:
    """Change the lessons under the file lock, so two writers on one computer never overwrite each other."""
    from orchestrator import private_files
    path = _lessons_path(root)

    def write() -> None:
        private_files.update_json(path, lambda _current: {"version": LESSON_VERSION, "lessons": mutate(stored_lessons(root))})

    try:
        write()
    except ValueError:                                  # the file is not JSON: keep it for diagnosis and start afresh, rather than
        kept = path.with_name(path.name + ".damaged")   # failing every later recording (callers do not stop a job over a lesson)
        os.replace(path, kept)
        print(f"  Lessons file was unreadable and was kept as {kept.name}; lessons start afresh.", file=sys.stderr, flush=True)
        write()


def sync_lessons(root: Path, remote: Any) -> list[dict[str, Any]]:
    """Fold another computer's lessons into this one's and return the merged set (what job_sync then shares back)."""
    result: list[list[dict[str, Any]]] = []
    merged = merge_lessons(stored_lessons(root), remote)
    if merged == merge_lessons(stored_lessons(root)):
        return merged                                   # nothing new from the other computer: leave the file alone

    def mutate(local: list[dict[str, Any]]) -> list[dict[str, Any]]:
        result.append(merge_lessons(local, remote))     # merged again under the lock, in case this computer recorded one meanwhile
        return result[0]

    _update(root, mutate)
    return result[0]


def not_a_mistake(kind: str, reason: str) -> bool:
    """Trouble that is not the agent's doing: the person's own feedback or scope change, a provider outage or usage limit, a missing
    tool, a full disk, a lapsed sign-in. None of these teaches anything about the project."""
    if kind in FEEDBACK_TYPES or kind in ("scope_change", "user_feedback"):
        return True
    from orchestrator import blockers, usage_limits
    return bool(blockers.detect(reason) or usage_limits.detect(reason)
                or re.search(r"\b(?:50[234]|service unavailable|bad gateway)\b", reason, re.I))


def job_evidence(job: dict[str, Any]) -> dict[str, Any]:
    """What the job already recorded about its failure: the requirement and finding ids and failing tests of its latest correction
    result, whether a correction introduced something new, and the facts that say why it mattered. Nothing is inferred."""
    cb = job.get("correction_budget") if isinstance(job.get("correction_budget"), dict) else {}
    history = [h for h in cb.get("history") or [] if isinstance(h, dict) and not h.get("resource_interrupted")]
    last = history[-1] if history else {}
    ids = sorted({*(last.get("unmet_ids") or []), *(last.get("blocking_ids") or [])})
    stable = [i for i in ids if _is_stable_key(i)]
    regression = any((set(cur.get("blocking_ids") or []) | set(cur.get("unmet_ids") or []))
                     - (set(prev.get("blocking_ids") or []) | set(prev.get("unmet_ids") or []))
                     for prev, cur in zip(history, history[1:]) if not cur.get("is_baseline"))
    bits = []
    if int(cb.get("total_attempts") or 0):
        bits.append(f"{int(cb['total_attempts'])} correction attempt(s) were used")
    if ids or last.get("failing_tests"):
        bits.append(f"{len(ids)} finding(s) or requirement(s) and {len(last.get('failing_tests') or [])} failing test(s) were still open")
    return {"ids": stable, "local_ids": [i for i in ids if i not in stable], "symbols": sorted(last.get("failing_tests") or []), "regression": regression, "why": "; ".join(bits),
            "attempt": int(cb.get("total_attempts") or job.get("iteration") or 0)}


def _category(kind: str, job: dict[str, Any], evidence: dict[str, Any]) -> str:
    if kind in KIND_CATEGORY:
        return KIND_CATEGORY[kind]
    review = job.get("review_outcome") if isinstance(job.get("review_outcome"), dict) else {}
    ux = [f for f in ((job.get("ux_review") or {}).get("findings") or []) if isinstance(f, dict)]
    if evidence["regression"]:
        return "corrective_regression"
    if review.get("missing_evidence") or review.get("unverified_criteria"):
        return "unsupported_verification"
    if review.get("architectural"):
        return "unnecessary_complexity"
    if review.get("unmet_criteria"):
        return "misunderstood_intent"
    if kind == "correction_exhausted" and ux:
        return "ux_inconsistency"
    return "other"


def record_failure_lesson(
    root: Path,
    job: dict[str, Any] | None,
    *,
    kind: str,
    reason: str,
    files: list[str] | None = None,
    now_iso: str = "",
    category: str = "",
    why: str = "",
    attempt: str = "",
) -> dict[str, Any] | None:
    """Record what went wrong in an unsuccessful or stalled job as an observation. The same job attempt recorded again changes
    nothing; the same problem from another job joins the existing lesson. Not recorded: anything that is not the agent's mistake."""
    clean_kind = str(kind or "failure").strip()[:40] or "failure"
    what = _clean(reason, 220)
    if not what or not_a_mistake(clean_kind, str(reason or "")):
        return None
    job_dict = job if isinstance(job, dict) else {}
    evidence = job_evidence(job_dict)
    rel_files = _refs(files) or _job_files(job_dict)
    job_id = str(job_dict.get("job_id") or "")
    stamp = now_iso or datetime.now(timezone.utc).isoformat()
    category = category if category in CATEGORIES else _category(clean_kind, job_dict, evidence)
    candidate = _upgrade({
        "id": f"{category}:{_topic(what)}", "category": category, "kind": clean_kind, "what": what,
        "why": why or evidence["why"], "files": rel_files, "symbols": evidence["symbols"], "ids": evidence["ids"],
        "local": {job_id: evidence["local_ids"]} if job_id and evidence["local_ids"] else {},
        "attempts": [attempt or f"{job_id}:{clean_kind}:{evidence['attempt']}"], "jobs": [job_id] if job_id else [],
        "first_seen": stamp, "last_seen": stamp, "file_state": {f: _digest(root, f) for f in rel_files},
    })
    kept: list[dict[str, Any]] = []

    def mutate(stored: list[dict[str, Any]]) -> list[dict[str, Any]]:
        match = next((e for e in stored if _same_problem(e, candidate)), None)
        if match is None:
            stored.append(candidate)
            kept.append(candidate)
        else:
            remedied = (match.get("resolution") or {}).get("status") == "remedied"
            if remedied and candidate["attempts"][0] not in match["attempts"]:
                match["resolution"] = {**match["resolution"], "status": "recurred", "at": stamp}  # the remedy didn't hold
            _fold(match, candidate)
            kept.append(match)
        return merge_lessons(stored)

    _update(Path(root), mutate)
    return next((e for e in stored_lessons(Path(root)) if e["id"] == kept[0]["id"] or _same_problem(e, kept[0])), kept[0])


def _job_files(job: dict[str, Any]) -> list[str]:
    """The files the job really changed; before it has any, the ones its plan expects to."""
    from orchestrator import acceptance
    return _refs(acceptance.changed_files(job) or job.get("touched_files") or (job.get("plan") or {}).get("likely_files"))


def record_solution(root: Path, job: dict[str, Any] | None, *, now_iso: str = "") -> dict[str, Any] | None:
    """A job finished with every mandatory outcome verified: keep what it was, where, and how, so similar work later starts from it.
    Read from the job's own record, with nothing inferred and no AI call. The same job recorded again changes nothing."""
    from orchestrator import acceptance
    job = job if isinstance(job, dict) else {}
    job_id, files = str(job.get("job_id") or ""), acceptance.changed_files(job)
    what = _clean(job.get("title"), 160)
    if not job_id or not files or not what:
        return None                                     # nothing was changed, so there is no solution to reuse
    plan = job.get("plan") if isinstance(job.get("plan"), dict) else {}
    tests = [f for f in files if acceptance.is_test_file(PurePosixPath(f))]
    approach = _clean(plan.get("approach") if isinstance(plan.get("approach"), str) else plan.get("summary"), 170)
    guidance = _clean(" ".join(filter(None, [approach, f"Its tests: {', '.join(tests[:2])}." if tests else ""])), 240)
    stamp = now_iso or datetime.now(timezone.utc).isoformat()
    kept = _refs([f for f in files if f not in tests] + tests)
    candidate = _upgrade({"id": f"solution:{_topic(what)}", "kind": SOLUTION, "what": what, "files": kept, "attempts": [f"{job_id}:{SOLUTION}"],
                          "jobs": [job_id], "first_seen": stamp, "last_seen": stamp, "file_state": {f: _digest(root, f) for f in kept},
                          "resolution": {"status": "remedied", "job": job_id, "at": stamp, "files": kept, "verified_by": "every mandatory outcome verified",
                                         "remedy": {"action": "approach", "resolved": [], "guidance": guidance}}})
    if candidate is None or any(candidate["attempts"][0] in e["attempts"] for e in stored_lessons(Path(root))):
        return None
    _update(Path(root), lambda stored: merge_lessons(stored, [candidate]))
    return candidate


def decide(root: Path, lesson_id: str, decision: dict[str, Any]) -> None:
    """Keep what a person decided about a lesson (project_learning)."""
    def mutate(stored: list[dict[str, Any]]) -> list[dict[str, Any]]:
        for entry in stored:
            if entry["id"] == lesson_id:
                entry["decision"] = decision
        return stored
    _update(Path(root), mutate)


def _open_items(entry: dict[str, Any]) -> set[str]:
    return set(entry.get("unmet_ids") or []) | set(entry.get("blocking_ids") or []) | set(entry.get("failing_tests") or [])


def established_remedy(job: dict[str, Any], lesson: dict[str, Any], touched: list[str]) -> dict[str, Any] | None:
    """What resolved this lesson's specific failure in this job, from the job's own correction history: the failing tests,
    findings and requirements the lesson recorded were open, a later corrective step (not a plain re-check) made them disappear
    and counted as progress, and they stayed gone through the last check. Without all of that nothing is claimed, since a job can
    finish verified for reasons that have nothing to do with the failure (a different fix, a changed requirement, a retry)."""
    job_id = str(job.get("job_id") or "")
    history = [h for h in ((job.get("correction_budget") or {}).get("history") or []) if isinstance(h, dict) and not h.get("resource_interrupted")]
    evidence = _strong_evidence(lesson) | set((lesson.get("local") or {}).get(job_id, []))
    first = next((i for i, h in enumerate(history) if evidence & _open_items(h)), None)
    if first is None or len(history) < 2:
        return None
    failing = evidence & _open_items(history[first])
    if failing & _open_items(history[-1]):
        return None                                      # still failing at the last check
    step = next((h for h in history[first + 1:] if not h.get("is_baseline") and h.get("kind") != "verification"
                 and not (failing & _open_items(h))), None)
    if step is None or not step.get("progressed"):
        return None
    action = str(step.get("kind") or "correction")[:40]
    shown = ", ".join(sorted(failing)[:3])
    files = ", ".join(touched[:3])
    guidance = _clean(f"A {action.replace('_', ' ')} correction resolved {shown}, and the job then verified"
                      + (f"; its changes touched {files}" if files else "") + ". Try that approach first.", 240)
    return {"action": action, "resolved": sorted(failing)[:MAX_REFS], "guidance": guidance}


def confirm_recovery(root: Path, job: dict[str, Any] | None, *, now_iso: str = "") -> int:
    """A job finished with every mandatory outcome verified. Each lesson it recorded is marked recovered, which claims only that.
    When the job's correction history shows what resolved that lesson's specific failure (`established_remedy`) the lesson also
    gets that remedy and short guidance, and becomes advice instead of a warning. Returns how many lessons it resolved."""
    job_dict = job if isinstance(job, dict) else {}
    job_id = str(job_dict.get("job_id") or "")
    if not job_id:
        return 0
    stamp = now_iso or datetime.now(timezone.utc).isoformat()
    touched = _job_files(job_dict)
    resolved: list[str] = []

    def mutate(stored: list[dict[str, Any]]) -> list[dict[str, Any]]:
        for entry in stored:
            current = entry.get("resolution") or {}
            if job_id not in entry["jobs"] or current.get("job") == job_id:
                continue                                 # not this job's lesson, or already settled by it
            remedy = established_remedy(job_dict, entry, touched)
            if current.get("status") in ("remedied", "recurred") and not remedy:
                continue                                 # a recorded remedy (or the fact that it failed) is never replaced by a bare recovery
            entry["resolution"] = {"status": "remedied" if remedy else "recovered", "job": job_id, "at": stamp, "files": touched,
                                   "verified_by": "every mandatory outcome verified", **({"remedy": remedy} if remedy else {})}
            entry["file_state"] = {f: _digest(root, f) for f in {*entry["files"], *touched}}
            resolved.append(entry["id"])
        return stored

    _update(Path(root), mutate)
    return len(resolved)


def _currency(root: Path, entry: dict[str, Any]) -> str:
    """Does the code a lesson was learned on still look the same? current, changed (qualify it), retired (all its files are gone)
    or unknown (learned before files were fingerprinted)."""
    state = entry.get("file_state") or {}
    if not any(state.values()):
        return "unknown"                               # nothing was fingerprinted: no way to tell whether the code has moved on
    now = {rel: _digest(root, rel) for rel in state}
    if not any(now[rel] for rel, digest in state.items() if digest):
        return "retired"
    return "current" if all(now[rel] == digest for rel, digest in state.items()) else "changed"


def _age_bonus(last_seen: str) -> int:
    try:
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(last_seen.replace("Z", "+00:00"))).days
    except ValueError:
        return 0
    return 2 if age <= RECENT_DAYS[0] else 1 if age <= RECENT_DAYS[1] else 0


def _lesson_line(entry: dict[str, Any], currency: str) -> str:
    files = f" [{', '.join(entry['files'][:3])}]" if entry["files"] else ""
    seen = f" Seen {entry['count']}x in {len(entry['jobs'])} job(s)." if entry["count"] > 1 else ""
    resolution = entry.get("resolution") or {}
    if entry["kind"] == SOLUTION:
        how = (resolution.get("remedy") or {}).get("guidance", "")
        since = " The code has changed since; check it first." if currency == "changed" else ""
        again = f" Done {len(entry['jobs'])} times." if len(entry["jobs"]) > 1 else ""
        return f"- {entry['what']} (job {resolution.get('job')}){files} {how}{again}{since}"[:420]
    if currency == "changed":
        tail = "Historical: the code has changed since; check it against the code as it is now before relying on this."
    elif resolution.get("status") == "remedied":
        tail = f"Resolved in job {resolution.get('job')}: {(resolution.get('remedy') or {}).get('guidance', '')}"
    elif resolution.get("status") == "recovered":
        tail = f"Job {resolution.get('job')} later completed verified, but what resolved this was not established: a warning, not a rule."
    elif resolution.get("status") == "recurred":
        tail = "An earlier remedy did not prevent it from happening again."
    else:
        tail = "Cause and remedy not established: a warning, not a rule."
    return f"- ({entry['category'].replace('_', ' ')}){files} {entry['what']} {tail}{seen}"[:420]


def relevant_lessons_block(
    root: Path,
    *,
    files: list[str] | None = None,
    query: str = "",
    limit: int = 4,
    role: str = "builder",
) -> str:
    """The few lessons that bear on this task, worded for the role reading them, as a context block the usual budgeting can trim.
    A lesson is relevant by where it happened (files, subsystem), which findings or tests it names, or the words of the task;
    how often it happened only orders lessons that are already relevant. Lessons about code that has changed are shown as
    history, and ones whose files are gone are left out."""
    from orchestrator import project_learning
    stored = stored_lessons(Path(root))
    if not stored:
        return ""
    target = {str(f).strip() for f in (files or []) if str(f).strip()}
    target_dirs = {str(Path(f).parent).replace("\\", "/") for f in target}
    text = str(query or "")
    words = _words(text)
    scored: list[tuple[float, dict[str, Any], str]] = []
    for entry in stored:
        relevance = 6 * len(target & set(entry["files"]))
        if not relevance and entry["subsystem"] and entry["subsystem"] in target_dirs:
            relevance += 3
        relevance += 4 * sum(1 for ref in (*entry["ids"], *entry["symbols"]) if ref and ref.lower() in text.lower())
        shared = len(words & _words(f"{entry['what']} {entry['why']} {entry['subsystem']}"))
        relevance += min(shared, 4) if shared >= 2 else 0
        if not relevance:
            continue
        currency = _currency(Path(root), entry)
        if currency == "retired" or project_learning.in_force(Path(root), entry):
            continue                                    # gone, or already said by the project's own instructions
        resolution = (entry.get("resolution") or {}).get("status")
        score = (relevance + (3 if resolution == "remedied" and currency == "current" else 0) + min(len(entry["jobs"]), 3)
                 + min(entry["count"], 5) * 0.5 + _age_bonus(entry["last_seen"])
                 + (2 if entry["category"] in ROLE_CATEGORIES.get(role, ()) else 0))
        scored.append((score, entry, currency))
    if not scored:
        return ""
    scored.sort(key=lambda item: (-item[0], item[1]["id"]))
    lines = ["### PRIOR PROJECT LESSONS (the request, approved requirements and the code as it is now take precedence over these)",
             ]
    worked = [x for x in scored if x[1]["kind"] == SOLUTION][:2]
    failed = [x for x in scored if x[1]["kind"] != SOLUTION][:limit - len(worked)]
    for intro, group in ((ROLE_INTRO.get(role, ROLE_INTRO["builder"]), failed), (SOLUTION_INTRO, worked)):
        for n, (_, entry, currency) in enumerate(group):
            added = ([intro] if n == 0 else []) + [_lesson_line(entry, currency)]
            if len("\n".join([*lines, *added])) > MAX_BLOCK_CHARS:
                break                                   # whole lessons only: a cut-off lesson would read as a different instruction
            lines += added
    body = "\n".join(lines)
    return f"<!-- ctx:begin priority=relevant category=prior_lessons source=experience_loop -->\n{body}\n<!-- ctx:end -->\n\n"


def summarize_rework_patterns(jobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Aggregate top recurring failure/rework patterns across project job history."""
    counts: dict[str, int] = {}
    for j in jobs:
        if not isinstance(j, dict):
            continue
        rh = str(j.get("rabbit_hole_kind") or "").strip()
        if rh:
            counts[rh] = counts.get(rh, 0) + 1
        for v in j.get("experience_versions") or []:
            if isinstance(v, dict) and (v.get("feedback_type") == "undo" or v.get("regressed") or v.get("refactor_recommended")):
                key = str(v.get("feedback_type") or "rework")
                counts[key] = counts.get(key, 0) + 1
        if j.get("status") in ("failed", "human-needed") and j.get("last_error"):
            err = str(j.get("last_error") or "")
            if "budget exhausted" in err.lower() or "unable to resolve" in err.lower():
                counts["correction_exhausted"] = counts.get("correction_exhausted", 0) + 1
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    return [{"kind": k, "count": v} for k, v in ranked[:5]]


def restore_version(root: Path, job: dict, version: str, expected: str, expected_commit: str) -> str:
    """Append a checkpoint on the job branch without rewriting later history."""
    versions = job.get("experience_versions") or []
    if not versions or versions[-1].get("version") != expected or job.get("archived"):
        raise ValueError("History changed or the job was archived. Refresh before restoring.")
    target = next((v for v in versions[:-1] if v.get("version") == version), None)
    if not target or target.get("commit") != expected_commit:
        raise ValueError("The selected checkpoint changed. Refresh version history.")
    latest = versions[-1]
    if any(v.get("action_taken") == "reverted_last_iteration" or
           not re.fullmatch(r"[a-f0-9]{7,40}", str(v.get("commit") or "")) for v in (target, latest)):
        raise ValueError("A reliable code snapshot is missing for this version.")

    def git(*args: str) -> str:
        result = subprocess.run(["git", *args], cwd=root, text=True, capture_output=True)
        if result.returncode:
            raise ValueError(result.stderr.strip()[:300] or "The selected commit is outside this branch’s history.")
        return result.stdout.strip()

    if not job.get("branch") or git("branch", "--show-current") != job["branch"]:
        raise ValueError("Switch to the job’s branch before restoring.")
    head = git("rev-parse", "HEAD")
    if git("rev-parse", latest["commit"] + "^{commit}") != head or git("status", "--porcelain", "-uno"):
        raise ValueError("The branch has newer or unsaved changes. Save them as a checkpoint first.")
    source = git("rev-parse", expected_commit + "^{commit}")
    git("merge-base", "--is-ancestor", source, head)
    tree = git("rev-parse", source + "^{tree}")
    changed = tree != git("rev-parse", "HEAD^{tree}")
    spec = target.get("spec_snapshot")
    if not changed and (not spec or spec == job.get("spec")):
        raise ValueError("This version already matches the current code and saved requirements.")
    plan = living_spec.merge_spec_into_plan(copy.deepcopy(job.get("plan") or {}), copy.deepcopy(spec),
                                            job.get("risk_assessment") or {}) if spec else job.get("plan")
    files = git("diff", "--name-only", head, source).splitlines()
    commit = head
    if changed:
        commit = git("commit-tree", tree, "-p", head, "-m", f"Restore version {version}")
        git("merge", "--ff-only", "--no-overwrite-ignore", commit)
    if spec:
        job.update(spec=copy.deepcopy(spec), plan=plan)
    number = len(versions) + 1
    now = datetime.now(timezone.utc).isoformat()
    versions.append(dict(version=f"0.{number}", iteration=number, loop="experience", feedback_type="restore",
                         summary=f"Restored v{version}", commit=commit, files_changed=files, timestamp=now,
                         spec_snapshot=copy.deepcopy(job.get("spec") or {})))
    job.update(experience_iteration=number, iteration_version=versions[-1]["version"], updated_at=now,
               status="review-needed", completed_task_indices=[], completed_tasks=[], task_commits={})
    for key in ("verification", "review_error", "last_error", "completed_at"):
        job.pop(key, None)
    return commit
