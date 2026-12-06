#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from common import OUTPUT_DIR, PROMPTS_DIR, ROOT, gh_text, run, write_text
from llm import run_llm
from model_router import ModelRole
from orchestrator import model_outcomes

MAX_DIFF_CHARS = 100_000


def summarize_pr_files(pr_json: str) -> str:
    try:
        metadata = json.loads(pr_json)
    except json.JSONDecodeError:
        return "PR file metadata was not valid JSON."

    files = metadata.get("files") or []
    commits = metadata.get("commits") or []
    lines = [
        "GitHub did not provide a unified diff for this PR, so this review uses PR metadata.",
        f"Changed files: {len(files)}",
        f"Commits: {len(commits)}",
        "",
        "Files:",
    ]

    for file_info in files[:300]:
        path = file_info.get("path", "<unknown>")
        additions = file_info.get("additions", "?")
        deletions = file_info.get("deletions", "?")
        lines.append(f"- {path} (+{additions}/-{deletions})")

    if len(files) > 300:
        lines.append(f"- ... {len(files) - 300} additional file(s) omitted from metadata summary")

    return "\n".join(lines)


def load_pr_diff(pr_number: int, pr_json: str) -> str:
    try:
        diff_text = gh_text("pr", "diff", str(pr_number))
    except subprocess.CalledProcessError as exc:
        output = (exc.stdout or "") + "\n" + (exc.stderr or "")
        if "maximum number of files" not in output and "PullRequest.diff too_large" not in output:
            raise
        return summarize_pr_files(pr_json)

    if len(diff_text) > MAX_DIFF_CHARS:
        return (
            diff_text[:MAX_DIFF_CHARS]
            + f"\n\n...[review_ready truncated diff: {len(diff_text) - MAX_DIFF_CHARS} chars omitted]..."
        )
    return diff_text


def load_branch_diff(branch: str, base: str) -> tuple[str, str]:
    """For a job without a pull request (plain git): (metadata, diff) of the branch against its base, from this repo."""
    stat = run(["git", "diff", "--stat", f"{base}...{branch}"], cwd=ROOT).stdout
    commits = run(["git", "log", "--oneline", f"{base}..{branch}"], cwd=ROOT).stdout
    diff_text = run(["git", "diff", f"{base}...{branch}"], cwd=ROOT).stdout
    if len(diff_text) > MAX_DIFF_CHARS:
        diff_text = diff_text[:MAX_DIFF_CHARS] + f"\n\n...[review_ready truncated diff: {len(diff_text) - MAX_DIFF_CHARS} chars omitted]..."
    return f"Branch {branch} against {base}\n\nCommits:\n{commits}\nFiles:\n{stat}", diff_text


def verification_warnings(job: dict, root: Path) -> list[str]:
    """Automated red flags on the builder's verification and scoping for the reviewer to check."""
    if not job:
        return []
    from orchestrator import builder_check

    warnings: list[str] = []
    override = (job.get("test_command_override") or "").strip()
    if override:
        grep_tests = builder_check.source_only_test_files(override, root)
        if grep_tests:
            warnings.append(
                f"Builder's `test_command_override` ({override}) targets source-text-only tests "
                f"({', '.join(grep_tests)}) that inspect source strings without executing behavior."
            )
    from orchestrator import acceptance
    warnings.extend(acceptance.diff_warnings(job))
    plan = job.get("plan") if isinstance(job.get("plan"), dict) else {}
    if job.get("type") == "quick-fix" and not (plan.get("likely_files") or []):
        warnings.append(
            "This was an unplanned `quick-fix` brief with no explicit acceptance criteria or target files: "
            "check closely for token tweaks, dead/uncalled helpers, or superficial fixes that do not meaningfully deliver the prompt."
        )
    return warnings


def parse_review_outcome(review: str, expected_criteria: list[str | dict[str, Any]] | None = None) -> dict[str, Any]:
    """Parse structured reviewer markdown (`## Blockers`, `## Acceptance criteria`, `## Verdict`) for gating."""
    text = str(review or "")
    sections: dict[str, list[str]] = {}
    current = ""
    for line in text.splitlines():
        heading = re.match(r"^\s*##\s+(.+?)\s*$", line)
        if heading:
            current = heading.group(1).strip().lower()
            sections.setdefault(current, [])
        elif current:
            sections[current].append(line)

    blockers_lines = [l.strip() for l in sections.get("blockers", []) if l.strip()]
    blockers_body = "\n".join(blockers_lines)
    has_blockers = bool(
        blockers_body
        and re.sub(r"[\s.*`_-]+", "", blockers_body).lower() not in ("", "none", "na", "n/a")
    )

    # Architectural problems: the approach is wrong, so they go back to planning, not to another fix of the same code
    architectural = [l.strip().lstrip("-*• ").strip() for l in sections.get("architectural problems", [])
                     if l.strip() and re.sub(r"[\s.*`_-]+", "", l).lower() not in ("", "none", "na", "n/a")]

    unmet_criteria = [
        l.strip()
        for l in sections.get("acceptance criteria", [])
        if re.search(r"\bnot\s+met\b", l, re.I)
    ]
    unverified_criteria = [
        l.strip()
        for l in sections.get("acceptance criteria", [])
        if re.search(r"can'?t\s+tell|\bunverified\b|\bnot\s+verified\b|\bnot\s+checked\b|\bno\s+evidence\b", l, re.I)
        and not re.search(r"\bnot\s+met\b", l, re.I)
    ]
    # The reviewer's evidence for each criterion it judged Met: what fulfils a part's requirements
    met_criteria = [
        l.strip()
        for l in sections.get("acceptance criteria", [])
        if re.search(r"\bmet\b", l, re.I) and not re.search(r"\bnot\s+met\b|can'?t\s+tell|\bunverified\b", l, re.I)
    ]

    if expected_criteria:
        def _norm(s: str) -> str:
            return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()

        def _matches(cid: str, crit: str, line: str) -> bool:
            if cid:
                return bool(re.search(rf"\b{re.escape(cid)}\b", line, re.I))
            cn = _norm(crit)
            ln = _norm(line)
            return bool(cn and ln and cn in ln)

        def _has_evidence(cid: str, crit: str, line: str) -> bool:
            rest = _norm(line)
            if cid:
                rest = re.sub(rf"\b{re.escape(_norm(cid))}\b", " ", rest)
            cn = _norm(crit)
            if cn:
                rest = rest.replace(cn, " ")
            rest = re.sub(r"\bmet\b", " ", rest)
            rest = re.sub(r"\s+", " ", rest).strip()
            if not rest or rest in {"ok", "yes", "done", "pass", "passed", "true", "verified"}:
                return False
            return len(rest.replace(" ", "")) >= 3

        dedup_met: list[str] = []
        mapped_unmet = list(unmet_criteria)
        mapped_unverified = list(unverified_criteria)
        matched_lines: set[str] = set()
        for item in expected_criteria:
            cid = str(item.get("id") or "").strip() if isinstance(item, dict) else ""
            c_str = str(item.get("text") if isinstance(item, dict) else item or "").strip()
            if not c_str and not cid:
                continue
            in_met = [l for l in met_criteria if _matches(cid, c_str, l)]
            in_unmet = [l for l in unmet_criteria if _matches(cid, c_str, l)]
            in_unverified = [l for l in unverified_criteria if _matches(cid, c_str, l)]
            matched_lines.update(in_met + in_unmet + in_unverified)
            total = len(in_met) + len(in_unmet) + len(in_unverified)
            label = f"{cid}: {c_str}" if cid else c_str
            if total == 0:
                mapped_unverified.append(f"Omitted criterion: {label}")
            elif (in_met and in_unmet) or (in_met and in_unverified) or (in_unmet and in_unverified):
                if not in_unmet:
                    mapped_unverified.append(f"Contradictory result for {label}")
            elif total > 1:
                mapped_unverified.append(f"Duplicate result for {label}")
            elif len(in_met) == 1:
                if _has_evidence(cid, c_str, in_met[0]):
                    dedup_met.append(in_met[0])
                else:
                    mapped_unverified.append(f"Unsupported MET assertion (missing evidence) for {label}")

        for line in met_criteria + unverified_criteria:
            if line not in matched_lines:
                mapped_unverified.append(f"Unknown criterion result: {line}")

        met_criteria = dedup_met
        unmet_criteria = mapped_unmet
        unverified_criteria = mapped_unverified

    verdict_text = "\n".join(sections.get("verdict", [])) or text
    verdict = ""
    if re.search(r"\brequest\s+changes\b", verdict_text, re.I):
        verdict = "request_changes"
    elif re.search(r"\bapprove\s+with\s+changes\b", verdict_text, re.I):
        verdict = "approve_with_changes"
    elif re.search(r"\bapprove\b", verdict_text, re.I) and not re.search(r"\b(?:cannot|can't|do\s+not|don't|not|unable\s+to)\s+approve\b", verdict_text, re.I):
        verdict = "approve"

    unreadable_review = not bool(verdict)
    missing_evidence = bool(unverified_criteria and not unmet_criteria and not has_blockers and not architectural and verdict != "request_changes")
    needs_changes = bool(verdict == "request_changes" or has_blockers or unmet_criteria or architectural)
    parts: list[str] = []
    if has_blockers:
        parts.append("Review blockers:\n" + blockers_body[:800])
    if unmet_criteria:
        parts.append("Unmet acceptance criteria:\n" + "\n".join(unmet_criteria)[:800])
    if architectural:
        parts.append("Architectural problems (re-plan, don't patch):\n" + "\n".join(f"- {a}" for a in architectural)[:800])
    if unreadable_review and not parts:
        parts.append("Review verdict was unrecognizable (fail-closed); re-review required.\n" + text[-600:])
    elif not parts and needs_changes:
        parts.append("Review requested changes:\n" + text[-1000:])
    return {
        "verdict": verdict or "unknown",
        "unreadable_review": unreadable_review,
        "missing_evidence": missing_evidence,
        "has_blockers": has_blockers,
        "architectural": architectural[:8],
        "unmet_criteria": unmet_criteria,
        "unverified_criteria": unverified_criteria,
        "met_criteria": met_criteria,
        "criteria_evidence": {"met": met_criteria, "unmet": unmet_criteria, "unverified": unverified_criteria},
        "needs_changes": needs_changes,
        "feedback": "\n\n".join(parts).strip(),
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("pr_number", type=int, nargs="?", help="The pull request to review (GitHub)")
    parser.add_argument("--branch", help="Review this branch against --base instead of a pull request (plain git)")
    parser.add_argument("--base", default="main")
    parser.add_argument("--reviewer", default="gemini")
    parser.add_argument("--brief-file", required=True)
    parser.add_argument("--job-file", help="Path to job JSON file to update")
    args = parser.parse_args()

    if args.pr_number is None and not args.branch:
        parser.error("Give a pull request number, or --branch to review a branch.")
    brief = Path(args.brief_file).read_text(encoding="utf-8")
    if args.pr_number is not None:
        pr_json = gh_text("pr", "view", str(args.pr_number), "--json", "title,body,files,commits,url")
        diff_text = load_pr_diff(args.pr_number, pr_json)
    else:
        pr_json, diff_text = load_branch_diff(args.branch, args.base)
    reviewer_prompt = (PROMPTS_DIR / "reviewer.md").read_text(encoding="utf-8")

    allowed_models = None
    job: dict = {}  # without --job-file there is no job to update, but the session bookkeeping below still runs
    if args.job_file:
        from common import now_iso, read_json, write_json
        job_path = Path(args.job_file)
        if job_path.exists():
            job = read_json(job_path)
            allowed_models = job.get("allowed_models")

    warnings = verification_warnings(job, ROOT)
    warnings_block = (
        "\nAutomated verification warnings (must inspect closely):\n" + "\n".join(f"- {w}" for w in warnings) + "\n"
        if warnings else ""
    )
    from orchestrator import prd
    from orchestrator import acceptance
    try:  # a part: what the job above owns and rules out; any job: architect concerns approved over (oversight slice 2)
        from orchestrator import job_lineage
        delegation = job_lineage.delegation_block(PROJECT_CONFIG.runtime_dir, job, "reviewer") if job else ""
    except Exception:
        delegation = ""
    from orchestrator import architecture, living_spec
    intent_block = living_spec.intent_comparison_block(job=job) if job else ""
    try:
        from orchestrator import design_system
        diff_files = re.findall(r"^\+\+\+ b/(.+)$", diff_text, re.M)
        design_context = design_system.context_block(ROOT, "reviewer", job=job or None, changed_files=diff_files)
    except Exception:
        design_context = ""
    ux_findings: list[dict[str, Any]] = []
    if args.job_file:
        from orchestrator import ux_review
        ux_findings = ux_review.correctable_ux_findings(job)
    ux_block = ""
    if ux_findings:
        ux_lines = [f"- [{f.get('item')}] {f.get('screen')}: {f.get('finding') or ''} -> Fix: {f.get('fix')}" for f in ux_findings[:5]]
        ux_block = "\nUX Review Violations (correctable, evidence-backed):\n" + "\n".join(ux_lines) + "\n"
    prompt = f"""{reviewer_prompt}
{prd.context_block(ROOT, "reviewer")}{architecture.context_block(ROOT, "reviewer")}{design_context}{delegation}{intent_block}Brief:
{brief}
{acceptance.block(job, limit=None)}{warnings_block}{ux_block}
PR metadata:
{pr_json}

Diff:
{diff_text}
"""
            
    try:
        from model_registry import get_model
        from model_router import get_prioritized_models
        builder_family = getattr(get_model(str(job.get("actual_builder_used") or job.get("builder") or "")), "family", None)
        reviewer_pick = args.reviewer
        if builder_family:
            opts = get_prioritized_models(role=ModelRole.REVIEWER, allowed_models=allowed_models, avoid_family=builder_family)
            if opts and getattr(get_model(str(args.reviewer)), "family", None) == builder_family:
                reviewer_pick = opts[0]
        review, actual_reviewer, session_id = run_llm(
            reviewer_pick, prompt, cwd=ROOT, timeout=300, role=ModelRole.REVIEWER, allowed_models=allowed_models,
            raw=True, job_type=(job.get("type") or "generic") if args.job_file else None, job_id=job.get("job_id"),
            avoid_family=builder_family,
        )
        
        # Track session IDs in the job
        if "llm_sessions" not in job:
            job["llm_sessions"] = []
        job["llm_sessions"].append({"id": session_id, "model": actual_reviewer})
        print(f"Reviewer used: {actual_reviewer}")
    except Exception as e:
        print(f"❌ Review failed: {e}")
        sys.exit(1)

    out_dir = OUTPUT_DIR / (f"pr-{args.pr_number}" if args.pr_number is not None else f"branch-{args.branch.replace('/', '-')}")
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / "review.md"
    write_text(out_path, review)

    expected = acceptance.criteria(job, limit=None) if (args.job_file and isinstance(job, dict)) else []
    outcome = parse_review_outcome(review, expected_criteria=expected or None)
    if ux_findings and not outcome.get("needs_changes"):
        outcome["needs_changes"] = [
            f"[{f.get('item')}] {f.get('screen')}: {f.get('fix')}" for f in ux_findings[:5]
        ]
    if args.job_file:
        job = read_json(job_path)
        from model_registry import get_model
        builder_family = getattr(get_model(str(job.get("actual_builder_used") or job.get("builder") or "")), "family", None)
        reviewer_family = getattr(get_model(str(actual_reviewer or "")), "family", None)
        job["actual_reviewer_used"] = actual_reviewer
        job["review_outcome"] = {
            **outcome,
            "independent_review": bool(builder_family and reviewer_family and builder_family != reviewer_family),
            "review_file": str(out_path.relative_to(ROOT)) if out_path.is_relative_to(ROOT) else str(out_path),
        }
        model_outcomes.record(job, "reviewer", args.reviewer, actual_reviewer, "review_generated")
        job["updated_at"] = now_iso()
        write_json(job_path, job)

    print(review)
    print(f"\nSaved review to {out_path}")

    if args.pr_number is not None:
        print(f"Posting review to PR #{args.pr_number}...")
        gh_text("pr", "comment", str(args.pr_number), "--body", review)
    print("Done.")


if __name__ == "__main__":
    main()
