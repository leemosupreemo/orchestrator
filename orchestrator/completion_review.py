"""Bind the existing reviewer's outcome and design assessment to the diff it actually saw."""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

from orchestrator import ux_review


LEFT_OUT = {"INTENT": "The reviewer didn't show how the change meets the request.",
            "DESIGN": "The reviewer didn't show how the interface follows the design system."}


def fingerprint(intent: str) -> str:
    return hashlib.sha256(intent.encode()).hexdigest()[:24]


def instructions(design: bool) -> str:
    return (
        "\nBefore ## Blockers, give exactly one plain line per required check for this diff section. "
        "Compare the person's effective request and constraints to behavior in this section, within its assigned scope. "
        "Explain what the change does for the user. An approved plan or passing tests alone are insufficient. "
        "Replace PATH with an exact changed file path from this section. Use FAIL for a demonstrated material mismatch, "
        "UNKNOWN when evidence is missing, or PASS when supported. Do not infer runtime or visual proof from code.\n"
        "INTENT PASS | PATH | concrete behavior and why it meets the request\n"
        + ("DESIGN PASS | PATH | how the UI follows the chosen design system and supplied designs, or a justified exception\n"
           if design else "")
    )


def assess(reply: str, paths: list[str], check: str) -> dict:
    lines = [s.strip() for s in reply.splitlines() if re.match(rf"^\s*{check}\b", s, re.I)]
    if len(lines) == 1:
        fields = [s.strip() for s in lines[0].split("|", 2)]
        if len(fields) == 3:
            label, path, reason = fields
            if (label.upper() in (check + " PASS", check + " FAIL") and path in paths
                    and len(reason.split()) >= 4):
                return dict(check=check, status=label.split()[-1].lower(), path=path, reason=reason[:500])
    return dict(check=check, status="unknown", reason=LEFT_OUT.get(check, f"The reviewer left out its {check.lower()} check."))


def visual(job: dict, root: Path, revision: str, paths: list[str]) -> dict | None:
    """Integrated reviews use the individual parts' captures. Never credit them to another commit."""
    if job.get("integrated_review"):
        return None
    try:
        cfg = ux_review.from_project(root)
    except (OSError, ValueError):
        return dict(check="VISUAL", status="unknown", reason="Check the project’s UI review settings and retry verification.")
    if not ux_review.frontend_files(paths, cfg["paths"]):
        return None
    if not cfg["review_changes"]:
        return dict(check="VISUAL", status="unknown", reason="Enable UI review and capture this revision before retrying verification.")
    # Branch previews and detected devices can supply evidence without a configured URL.
    record = job.get("ux_review") or {}
    if (isinstance(record, dict) and revision and record.get("revision") == revision
            and record.get("model") and not record.get("error") and not record.get("skipped")):
        current = {s["file"] for s in record.get("screen_list") or []
                   if isinstance(s, dict) and isinstance(s.get("file"), str) and s["file"] and not s.get("before") and ux_review.evidence_current(s, revision)}
        for item in record.get("design_evidence") or []:
            if not isinstance(item, dict):
                continue
            note = str(item.get("note") or "")
            if len(note.split()) >= 3 and any(re.search(r"(?<![\w.-])" + re.escape(name) + r"(?![\w.-])", note) for name in current):
                if item.get("status") in ("pass", "fail"):
                    return dict(check="VISUAL", status=item["status"], reason=note[:300])
    if not ux_review.has_screens(cfg) and not record:
        return dict(check="VISUAL", status="unknown", reason="Start a branch preview or configure a capture target and retry UX review.")
    if record.get("revision") == revision and isinstance(record.get("waiting_for_ai"), dict):
        return dict(check="VISUAL", status="unknown", reason=str(record["waiting_for_ai"].get("detail") or ""))
    return dict(check="VISUAL", status="unknown", reason="Capture the current revision and rerun UX review with a screenshot citation.")


def apply(outcome: dict, checks: list[dict], intent: str) -> None:
    outcome["completion_checks"] = checks
    outcome["intent_fingerprint"] = fingerprint(intent)
    failed = [c for c in checks if c["status"] == "fail"]
    unknown = [c for c in checks if c["status"] == "unknown"]
    if not failed and not unknown:
        return
    issues = [f"{c['path']}: {c['reason']}" if c.get("path") else c["reason"] for c in failed + unknown]
    if not failed and {c["check"] for c in unknown} == {"VISUAL"} and not outcome.get("missing_evidence") and not outcome.get("needs_changes"):
        outcome["before_visual"] = {k: outcome.get(k) or "" for k in ("completion_status", "feedback")}  # review_recovery.finish_visual
    outcome["feedback"] = "\n".join([*issues, outcome.get("feedback") or ""]).strip()
    if failed:
        outcome.update(has_blockers=True, needs_changes=True, verdict="request_changes", completion_status="unable_to_complete")
        ids = outcome.setdefault("blocker_ids", [])
        for item in failed:
            key = "completion-" + item["check"].lower()
            if key not in ids:
                ids.append(key)
    if unknown and not outcome.get("has_blockers") and not outcome.get("architectural") and not outcome.get("unmet_criteria"):
        outcome.update(missing_evidence=True, completion_status="verification_incomplete")
        outcome["verification_reason"] = issues[0]
        outcome["capture_needed"] = any(c["check"] == "VISUAL" for c in unknown)
