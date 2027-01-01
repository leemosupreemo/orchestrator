#!/usr/bin/env python3
"""Final verification of a job with parts (progressive decomposition design, "Two statuses, and completion on evidence").

    final_check.py <job file>                 find the integrated code, reuse or run the checks, review, record
    final_check.py <job id> --in-worktree     internal: in a checkout of the integrated code, build and run the tests

1. Only when every required part is complete and every requirement fulfilled (job_parts.outcome).
2. The integrated code: when the job's branch still holds every part's commits, that branch's head (parts built on one
   branch); otherwise the base branch, which completed parts were merged into. A part whose branch still exists and
   isn't in it is waited for ("Waiting for Part 3 to be merged"). A part whose branch is gone counts as merged only
   with proof: its changes are in the base branch (a squash merge leaves no commit in common, so the part's whole
   change is checked to be already applied there, `changes_present`), or a person confirmed the merge
   (`merge_confirmed` on the part). Otherwise it waits, saying so; a deleted branch alone proves nothing.
3. Build and full tests: reused when a job's recorded evidence (verified.json) is for exactly that commit with nothing
   uncommitted; otherwise run once in a throwaway checkout of it (worktrees.scratch), as any job runs them. Its own
   evidence is kept (`<job>_final`), so checking the same code again reuses it.
4. One review of the job's own acceptance criteria and requirements against the whole change (`outcome_base`..commit),
   by the job's reviewer: parts that pass alone can still fail together. Skipped, and said so, for a job made before
   `outcome_base` was recorded.
5. The quality gate on the integrated change (`integrated_quality`), judged on the files the parts changed: a finding
   that blocks fails the check until the combined result is fixed.
6. Recorded as `outcome_verification`: commit, results, reused evidence, the review's verdict and findings, `result`.
   A failure is blocking: the job page offers a part to fix it (job_actions.py fix-part). It changes no code. The
   record keeps what it checked (`requirements`, job_parts.fingerprint): amending the requirements makes it stale.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

from common import OUTPUT_DIR, ROOT, read_json, write_json
from orchestrator import built_early, job_lineage, job_parts
from orchestrator.project_config import PROJECT_CONFIG

CLEAN = hashlib.sha1().hexdigest()  # builder_check.tree_fingerprint of a checkout with nothing uncommitted
CHECK_TIMEOUT = 4 * 3600
SCRIPTS_DIR = Path(__file__).resolve().parent


def _git(*args: str) -> str | None:
    try:
        done = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.strip() if done.returncode == 0 else None


def _contains(commit: str, ancestor: str) -> bool:
    try:
        return subprocess.run(["git", "merge-base", "--is-ancestor", ancestor, commit], cwd=ROOT, capture_output=True,
                              timeout=60).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _commits(part: dict[str, Any]) -> list[str]:
    return [str(c) for c in (part.get("task_commits") or {}).values() if c] if isinstance(part.get("task_commits"), dict) else []


def changes_present(commit: str, part: dict[str, Any]) -> bool:
    """Whether the part's whole change (from before its first commit to its last) is already applied in `commit`: how a
    squash-merged part is found once its branch and merge commit are gone. Checked against `commit`'s tree in a scratch
    index, so nothing is checked out. A part whose commits are no longer in the repository can't be proven."""
    import os
    import tempfile
    mine = _commits(part)
    if not mine:
        return False
    first = next((c for c in mine if all(_contains(o, c) for o in mine)), None)    # an ancestor of all the others
    last = next((c for c in mine if all(_contains(c, o) for o in mine)), None)     # contains all the others
    if not first or not last:
        return False
    try:
        diff = subprocess.run(["git", "diff", "--binary", f"{first}^", last], cwd=ROOT, capture_output=True, timeout=60)
        if diff.returncode != 0:
            return False
        if not diff.stdout.strip():
            return True   # it changed nothing
        with tempfile.TemporaryDirectory() as scratch:
            env = {**os.environ, "GIT_INDEX_FILE": str(Path(scratch) / "index")}
            if subprocess.run(["git", "read-tree", commit], cwd=ROOT, env=env, capture_output=True, timeout=60).returncode != 0:
                return False
            applied = subprocess.run(["git", "apply", "--cached", "--check", "--reverse", "-"], cwd=ROOT, env=env, input=diff.stdout,
                                     capture_output=True, timeout=60)
            return applied.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def integrated_commit(job: dict[str, Any], parts: list[dict[str, Any]], numbered: dict[str, int]) -> tuple[str | None, str]:
    """(the commit holding every part's work, "") or (None, what it waits for)."""
    branch = str(job.get("branch") or "")
    head = _git("rev-parse", "--verify", "--quiet", f"{branch}^{{commit}}") if branch else None
    if head and all(all(_contains(head, c) for c in _commits(p)) for p in parts):
        return head, ""
    base = str(job.get("base_branch") or PROJECT_CONFIG.base_branch or "main")
    _git("fetch", "--quiet", "origin", base)
    commit = _git("rev-parse", "--verify", "--quiet", f"origin/{base}^{{commit}}") or _git("rev-parse", "--verify", "--quiet", f"{base}^{{commit}}")
    if not commit:
        return None, f"The base branch {base} wasn't found."
    for part in parts:
        if part is job:
            continue
        mine = _commits(part)
        part_branch = str(part.get("branch") or "")
        branch_head = _git("rev-parse", "--verify", "--quiet", f"{part_branch}^{{commit}}") if part_branch else None
        if not mine or all(_contains(commit, c) for c in mine) or (branch_head and _contains(commit, branch_head)):
            continue   # merged (or changed nothing it recorded)
        number = numbered.get(str(part.get("replaces") or part.get("job_id")))
        name = f"Part {number}" if number else part.get("title") or "a part"
        if branch_head:
            return None, f"Waiting for {name} to be merged into {base}."
        if part.get("merge_confirmed") or changes_present(commit, part):
            continue   # a squash merge whose changes are there, or one a person confirmed
        return None, (f"Can't confirm {name}'s changes are in {base}: its branch is gone and its changes weren't found there. "
                      "If it was merged, confirm it on the job page.")
    return commit, ""


def part_paths(parts: list[dict[str, Any]]) -> set[str] | None:
    """The paths touched by the parts. Fall back to the whole range if their commit evidence is incomplete."""
    paths: set[str] = set()
    for part in parts:
        commits = _commits(part)
        if not commits:
            return None
        for commit in commits:
            changed = _git("diff-tree", "--no-commit-id", "--name-only", "-r", "--root", "-z", commit)
            if changed is None:
                return None
            paths.update(path for path in changed.split("\0") if path)
    return paths or None


def _resolve_outcome_base(job: dict[str, Any], commit: str) -> str:
    """Return `job['outcome_base']`, or recover it from a diverged merge-base in repository history when missing."""
    base = str(job.get("outcome_base") or "").strip()
    if base:
        return base
    target_base = str(job.get("base_branch") or getattr(PROJECT_CONFIG, "base_branch", "") or "").strip()
    branch = str(job.get("branch") or "").strip()
    if target_base and branch:
        mb = (_git("merge-base", target_base, branch) or "").strip()
        if mb and mb != commit:
            return mb
    if target_base and commit and job_parts.has_parts(job):
        mb = (_git("merge-base", target_base, commit) or "").strip()
        if mb and mb != commit:
            return mb
    return ""


def integrated_quality(job: dict[str, Any], parts: list[dict[str, Any]], commit: str) -> dict[str, Any]:
    """The quality gate on the integrated result (`outcome_base`..`commit`): parts that each passed it can still fail it
    together (two parts closing an import cycle, a function both made more complex). Judged only on the files the parts
    changed, since the range can also hold other jobs merged meanwhile. Individual job approvals are bound to their own commits."""
    from orchestrator import quality_gate
    base = _resolve_outcome_base(job, commit)
    if not base:
        return {"skipped": "No starting commit was recorded for this job."}
    record = quality_gate.evaluate(ROOT, base, commit, scope=part_paths(parts))
    return {**record, "held": record["blocking"], "summary": quality_gate.summary(record)}


def reusable_evidence(job_ids: list[str], commit: str, job: dict[str, Any]) -> str | None:
    """The job whose recorded build-and-test evidence is for exactly `commit` with nothing uncommitted, if any."""
    from run_build_and_tests import verification_requirements
    from orchestrator import test_commands
    requirements = verification_requirements(ROOT, job)
    if requirements is None:
        return None
    required = test_commands.mandatory_names(requirements["checks"], requirements["verification_mode"])
    for job_id in job_ids:
        try:
            evidence = json.loads((OUTPUT_DIR / job_id / "verified.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if (
            isinstance(evidence, dict)
            and evidence.get("head") == commit
            and evidence.get("changes") == CLEAN
            and evidence.get("requirements") == requirements
            and isinstance(evidence.get("passed_checks"), list)
            and all(isinstance(name, str) for name in evidence["passed_checks"])
            and required <= set(evidence["passed_checks"])
            and evidence.get("build_ok", True)
            and evidence.get("test_ok", True)
            and not evidence.get("empty_tests")
        ):
            return job_id
    return None


def run_checks(job_id: str, commit: str) -> dict[str, Any]:
    """Build and the full tests in a throwaway checkout of `commit`, by this script's --in-worktree mode."""
    from orchestrator import parallel_jobs, worktrees
    with worktrees.scratch(ROOT, commit, prefix="orchestrator-final-") as checkout:
        done = subprocess.run([sys.executable, "-P", "-m", "orchestrator", "script", "final_check.py", job_id, "--in-worktree"],
                              cwd=checkout, env=parallel_jobs.worker_env(ROOT, checkout, PROJECT_CONFIG.runtime_dir),
                              capture_output=True, text=True, timeout=CHECK_TIMEOUT)
    print(done.stdout[-4000:], flush=True)
    for line in reversed(done.stdout.splitlines()):
        try:
            result = json.loads(line)
        except ValueError:
            continue
        if isinstance(result, dict) and "build_ok" in result:
            return result
    return {"build_ok": False, "test_ok": False, "error": (done.stderr or "The check stopped without a result.")[-600:]}


def in_worktree(job_id: str) -> int:
    from run_build_and_tests import run_build_and_tests
    job = job_lineage.find(PROJECT_CONFIG.runtime_dir, job_id) or {}
    check = {**job, "job_id": f"{job_id}_final", "test_command_override": None, "task_profiles": None}
    summary = OUTPUT_DIR / f"{job_id}_final" / "final_verification.md"
    summary.parent.mkdir(parents=True, exist_ok=True)
    build_ok, test_ok = run_build_and_tests(check, summary)
    print(json.dumps({"build_ok": bool(build_ok), "test_ok": bool(test_ok)}), flush=True)
    return 0


def _structured_criteria(job: dict[str, Any]) -> list[dict[str, Any]]:
    """Authoritative criteria from `acceptance.criteria(job, limit=None)` plus any `functional_requirements` with IDs."""
    from orchestrator import acceptance
    items = acceptance.criteria(job, limit=None)
    seen = {c["text"].strip().lower() for c in items if c.get("text")}
    spec = job.get("spec") if isinstance(job.get("spec"), dict) else {}
    for r in spec.get("functional_requirements") or []:
        if isinstance(r, dict) and r.get("id"):
            text = str(r.get("text") or "").strip()
            label = f"{r['id']}: {text}"
            if label.strip().lower() not in seen and text.lower() not in seen:
                items.append({"id": str(r["id"]).strip(), "text": text, "display": label, "person": False})
                seen.add(label.strip().lower())
    # Built early, so never reviewed in a part of their own: judged here.
    for n, text in enumerate(built_early.credited_criteria(job), 1):
        if text.lower() not in seen:
            items.append({"id": f"EARLY-{n}", "text": text, "display": f"EARLY-{n}: {text}", "person": False})
            seen.add(text.lower())
    return items


def criteria(job: dict[str, Any]) -> list[str]:
    """What the whole job must do: its acceptance criteria and its requirements."""
    return [c.get("display") or c["text"] for c in _structured_criteria(job) if c.get("text")]


def review(job: dict[str, Any], commit: str, run: Callable[..., Any] = subprocess.run) -> dict[str, Any]:
    """One review of the job's criteria against everything its parts changed, kept apart from the job's own review."""
    base = _resolve_outcome_base(job, commit)
    if not base:
        return {
            "skipped": "This job has no starting commit and none could be recovered from repository history; "
                       "integrated changes are unverified.",
            "missing_outcome_base": True,
        }
    folder = OUTPUT_DIR / str(job["job_id"])
    folder.mkdir(parents=True, exist_ok=True)
    structured = _structured_criteria(job)
    wanted = [c.get("display") or c["text"] for c in structured if c.get("text")]
    from orchestrator import living_spec
    parent_copy = json.loads(json.dumps(job))
    baseline = living_spec.ensure_intent_baseline(parent_copy)
    parent_spec = parent_copy.get("spec") if isinstance(parent_copy.get("spec"), dict) else {}
    intent_block = living_spec.intent_comparison_block(job=parent_copy)
    brief = folder / "final_review_brief.md"
    brief.write_text(f"# Final review: {job.get('title')}\n\nEvery part of this job is complete. Review the whole change together: "
                     "parts that each passed can still fail together (stale data between them, a broken contract, a lost "
                     "behaviour). Judge architectural coherence too: logic duplicated between parts, a contract between parts that "
                     "doesn't hold, and departures from the approved architecture are Blockers.\n\n"
                     f"{intent_block}\n## Acceptance criteria\n\n"
                     + "".join(f"- {c}\n" for c in wanted), encoding="utf-8")
    review_job = folder / "final_review_job.json"
    # The job's model limits and canonical intent baseline come along
    # (a free-only job's final review stays free; review_ready evaluates the parent's effective intent).
    inherited_spec = {
        **parent_spec,
        "acceptance_criteria": [{"id": c["id"], "text": c["text"]} for c in structured],
    }
    write_json(review_job, {
        "integrated_review": True,
        "verification_source": {"owner": job.get("_verified_owner") or f"{job['job_id']}_final",
                                "plan": job.get("plan") or {}, "intent_baseline": job.get("intent_baseline") or {}},
        "job_id": f"{job['job_id']}_final",
        "title": f"Final review: {job.get('title')}",
        "raw_input": parent_copy.get("raw_input") or "",
        "intent_baseline": baseline,
        **({"user_intent_amendments": list(parent_copy["user_intent_amendments"])} if isinstance(parent_copy.get("user_intent_amendments"), list) else {}),
        **({"waived": dict(parent_copy["waived"])} if isinstance(parent_copy.get("waived"), dict) else {}),
        "spec": inherited_spec,
        "plan": {"acceptance_criteria": [c["text"] for c in structured]},
        **({"allowed_models": list(job["allowed_models"]), "models_automatic": job.get("models_automatic") is True} if job.get("allowed_models") else {}),
    })
    reviewer = str(job.get("reviewer") or job.get("planner") or "")
    argv = [sys.executable, str(SCRIPTS_DIR / "review_ready.py"), "--branch", commit, "--base", base, "--brief-file", str(brief),
            "--job-file", str(review_job)] + (["--reviewer", reviewer] if reviewer else [])
    done = run(argv, cwd=ROOT, capture_output=True, text=True, timeout=3600)
    outcome = read_json(review_job).get("review_outcome") if review_job.is_file() else None
    if not isinstance(outcome, dict):
        return {"error": ((getattr(done, "stderr", "") or "The review didn't finish.")[-600:])}
    return {
        **{k: outcome.get(k) for k in ("verdict", "unreadable_review", "missing_evidence", "needs_changes", "has_blockers", "unmet_criteria", "unverified_criteria", "met_criteria", "criteria_evidence", "feedback", "review_file")},
        "expected_ids": [c["id"] for c in structured if c.get("id")],
    }


def review_failures(verdict: dict[str, Any], wanted: list[str], expected_ids: list[str] | None = None) -> list[str]:
    """Why the whole-change review doesn't pass, or [] when it does."""
    if verdict.get("skipped"):
        return []
    if verdict.get("error"):
        return ["the review didn't finish"]
    why = []
    if verdict.get("verdict") not in ("approve", "approve_with_changes"):
        why.append("the review didn't approve" if verdict.get("verdict") == "request_changes" else "the review's verdict couldn't be read")
    if verdict.get("has_blockers"):
        why.append("the review found blockers")
    if verdict.get("unmet_criteria"):
        why.append(f"{len(verdict['unmet_criteria'])} criteria not met")
    if verdict.get("missing_evidence") or verdict.get("unverified_criteria"):
        why.append("some criteria lacked verification evidence")
    met_lines = [str(m) for m in (verdict.get("met_criteria") or [])]
    ids = expected_ids if expected_ids is not None else (verdict.get("expected_ids") if isinstance(verdict.get("expected_ids"), list) else None)
    if ids:
        missing_ids = [
            cid for cid in ids
            if cid and not any(re.search(rf"\b{re.escape(str(cid))}\b", line, re.I) for line in met_lines)
        ]
        if missing_ids:
            why.append(f"the review did not verify expected criteria ({', '.join(str(x) for x in missing_ids)})")
    else:
        met = len(met_lines)
        if wanted and met < len(wanted):
            why.append(f"the review marked {met} of {len(wanted)} criteria Met")
    return why


def check(path: Path, now: Callable[[], float] = time.time, run_checks: Callable[[str, str], dict] = run_checks,
          review: Callable[[dict, str], dict] = review,
          quality_check: Callable[[dict, list, str], dict] = integrated_quality) -> dict[str, Any]:
    """Final verification of the job at `path`; records `outcome_verification` on it and returns that record."""
    job = read_json(path)
    find = job_lineage.finder(PROJECT_CONFIG.runtime_dir)
    shared = job_parts.shared_branch_enabled(ROOT)
    out = job_parts.outcome(job, find, shared_branch=shared)
    if not job_parts.ready_for_final_check(out):
        return {"result": "not_ready", "reason": (out or {}).get("headline") or "This job has no parts."}
    started = now()
    from orchestrator import private_files
    private_files.update_json(path, lambda cur: {**cur, "outcome_verification": {"result": "running", "at": started}})
    parts = [job] + [p for p in (find(i) for i in job_parts.part_ids(job)) if p and job_parts.is_part_done(p, job, enabled=shared)
                     and not built_early.is_built(job, p)]  # one built early has no work of its own to look for
    numbered = job_parts.numbers(job)
    commit, waiting = integrated_commit(job, parts, numbered)
    fp = job_parts.fingerprint(job)
    from orchestrator import already_failing, test_commands
    record: dict[str, Any] = {"at": started, "finished_at": None, "commit": commit, "requirements": fp, "fingerprint": fp,
                              "setup": test_commands.setup_fingerprint(PROJECT_CONFIG)}
    if not commit:
        record.update(result="waiting", reason=waiting)
    else:
        ids = [f"{job['job_id']}_final"] + [str(p.get("job_id")) for p in parts]
        reused = reusable_evidence(ids, commit, job)
        results = {"build_ok": True, "test_ok": True} if reused else run_checks(str(job["job_id"]), commit)
        built = results.get("build_ok") and results.get("test_ok")
        verdict = review({**job, "_verified_owner": reused}, commit) if built else {"skipped": "The build or tests failed first."}
        if built:
            verdict["failures"] = review_failures(verdict, criteria(job))
        skipped_mandatory_review = bool(verdict.get("skipped") and not verdict.get("not_applicable"))
        incomplete_review = bool(
            verdict.get("error")
            or verdict.get("unreadable_review")
            or verdict.get("missing_evidence")
            or verdict.get("unverified_criteria")
        )
        explicit_failure = bool(
            verdict.get("verdict") == "request_changes"
            or verdict.get("has_blockers")
            or verdict.get("unmet_criteria")
        )
        failed_review = bool(verdict.get("needs_changes") or verdict.get("failures"))
        quality = quality_check(job, parts, commit)
        if not results.get("build_ok") or not results.get("test_ok") or explicit_failure or quality.get("held"):
            final_result = "failed"
        elif skipped_mandatory_review or incomplete_review:
            final_result = "unverified"
        elif failed_review:
            final_result = "failed"
        else:
            final_result = "passed"
        unverified_reason = (
            str(verdict.get("skipped") or verdict.get("error") or verdict.get("feedback")
                or "; ".join(verdict.get("failures") or []) or "Verification incomplete")
            if final_result == "unverified" else ""
        )
        record.update(
            reused=reused,
            build_ok=bool(results.get("build_ok")),
            test_ok=bool(results.get("test_ok")),
            error=results.get("error"),
            already_failing=already_failing.recorded(OUTPUT_DIR / (reused or f"{job['job_id']}_final")) if built else [],
            review=verdict,
            quality=quality,
            result=final_result,
            **({"reason": unverified_reason} if unverified_reason else {}),
            **({"missing_outcome_base": True} if verdict.get("missing_outcome_base") else {}),
            # the review didn't run or couldn't be read: a repeat may well fix it, unlike a review that found problems
            **({"recoverable": True} if final_result == "unverified" and (verdict.get("error") or verdict.get("unreadable_review")) else {}),
        )
    record["finished_at"] = now()
    # Automatic retries used on a verification that didn't finish; any other outcome starts the count again.
    private_files.update_json(path, lambda latest: {
        **latest, "outcome_verification": record,
        "verification_retries": int(latest.get("verification_retries") or 0) + 1 if record.get("recoverable") else 0})
    return record


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("job")
    parser.add_argument("--in-worktree", action="store_true")
    args = parser.parse_args(argv)
    if args.in_worktree:
        return in_worktree(args.job)
    path = Path(args.job).resolve()
    if not path.is_file():
        print(f"Job not found: {path}")
        return 1
    from orchestrator import controller_lease
    record = controller_lease.run_controlled(path, lambda: check(path))
    if record == 2:  # another run controls the job: nothing was checked
        return 2
    print({"passed": "Final verification passed.", "failed": "Final verification FAILED.", "waiting": record.get("reason"),
           "not_ready": record.get("reason")}.get(record["result"], record["result"]), flush=True)
    notify(read_json(path), record)
    return 0 if record["result"] == "passed" else 1


def notify(job: dict[str, Any], record: dict[str, Any], run: Callable[..., Any] = subprocess.run) -> None:
    """Tell the person the outcome was verified, or that its final check failed and needs them (job_parts.verified_notice),
    the same way the worker notifies (notify.py). Waiting or not ready isn't news."""
    notice = job_parts.verified_notice(job, record)
    if not notice:
        return
    try:
        run([sys.executable, str(Path(__file__).resolve().parent / "notify.py"), notice["title"], notice["body"], str(job.get("job_id") or "")],
            cwd=str(ROOT), check=False)
    except OSError:
        pass


if __name__ == "__main__":
    raise SystemExit(main())
