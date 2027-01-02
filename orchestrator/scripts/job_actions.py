#!/usr/bin/env python3
"""Non-menu entry points for actions that otherwise live only in the console,
so the web UI (and scripts) can run them. Each one reuses the console's own
implementation; the helpers below are shared with the console, not copies.

    job_actions.py merge   <job.json>                 # Merge & Mark Completed
    job_actions.py complete <job.json>                # archive a reviewed job that has no PR
    job_actions.py discard <job.json>                 # revert the job's AI changes, delete its branch, archive it
    job_actions.py answer  <job.json> --answer TEXT   # answer the planner's question
    job_actions.py approve <job.json>                 # accept suggestions / approve design / approve plan
    job_actions.py check-resource <job.json> --id ID [--ask need]  # look for something the job is missing (read-only)
    job_actions.py add-task <job.json> --request TEXT [--anyway]  # revises the plan for another step; starts nothing
    job_actions.py revise  <job.json> --change TEXT [--where TEXT] [--done-when TEXT]
    job_actions.py tests   [--json]                   # test suites, test plans, last coverage
    job_actions.py run-suite <name>                   # run one discovered test suite
    job_actions.py run-plan  <name>                   # run one .xctestplan
    job_actions.py coverage                           # measure code coverage
    job_actions.py add-framework <key>                # install / add a test framework listed on the Tests page
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from common import ROOT, now_iso, read_json, record_clarification, write_json
from orchestrator import oversight, quality_gate

SCRIPTS_DIR = Path(__file__).resolve().parent

# Job type -> new_job.py type when re-planning (same mapping the console uses).
REPLAN_TYPES = {
    "bug-fix": "bug",
    "bug-investigate": "bug",
    "feature-plan": "feature",
    "test-audit": "coverage",
    "feature-design": "design",
}


def replan_type(job: dict[str, Any]) -> str:
    return REPLAN_TYPES.get(job.get("type"), "feature")


def architect_feedback(job: dict[str, Any]) -> str | None:
    """Re-plan feedback from a rejected/concerned architect review, or None."""
    verification = job.get("verification")
    if job.get("status") != "human-needed" or not verification or verification.get("status") not in ("rejected", "concerns"):
        return None
    from new_job import format_architect_feedback
    return "Please re-plan and incorporate the Senior Architect's suggestions:\n" + format_architect_feedback(verification)


def apply_design_approval(job: dict[str, Any]) -> None:
    """Turns an approved design into a feature plan's input (mutates `job`)."""
    design_spec = job.get("plan", {})
    job["design_spec"] = design_spec
    job["status"] = "planned"
    job["type"] = "feature-plan"
    design_context = "\n\n### APPROVED DESIGN SPEC (Stitch AI) ###\n"
    design_context += f"Summary: {design_spec.get('summary')}\n"
    design_context += f"Vibe: {design_spec.get('vibe')}\n"
    design_context += "Visual Components:\n- " + "\n- ".join(design_spec.get("visual_components", [])) + "\n"
    design_context += "Interaction Flows:\n- " + "\n- ".join(design_spec.get("interaction_flows", [])) + "\n"
    job["raw_input"] = job.get("raw_input", "") + design_context


def revision_feedback(change: str, where: str = "", done_when: str = "") -> str:
    parts = [f"Requested change: {change}"]
    if where:
        parts.append(f"Affected area: {where}")
    if done_when:
        parts.append(f"Done when: {done_when}")
    return "\n".join(parts)


def run_script(name: str, args: list[str]) -> int:
    return subprocess.call([sys.executable, str(SCRIPTS_DIR / name), *args])


def load_job(path: Path) -> dict[str, Any]:
    job = read_json(path)
    job["_path"] = path
    return job


# --------------------------------------------------------------------------- job actions


def drop_worktree(job: dict, force: bool = False) -> None:
    """A job built alongside others has its own checkout (parallel_jobs.py): it goes once the job is finished with, before its
    branch is merged or deleted (git won't delete a branch a worktree has checked out)."""
    if job.get("worktree"):
        from orchestrator import parallel_jobs
        from common import ROOT
        parallel_jobs.remove(ROOT, job, force=force)


def _current_git_head(root: Path, branch: str | None = None) -> str | None:
    from orchestrator import verification_status
    return verification_status.current_head(root, branch)


def completion_refused(job: dict[str, Any], doing: str) -> str:
    """Why `job` can't be finished, or "". Everything that ends a job as completed asks this first, from the web app or the console:
    what it has to show is acceptance.missing_completion_evidence's to say."""
    if quality_gate.completion_blocked(ROOT, job):
        return f"Resolve the engineering quality hold before {'merging this job' if doing == 'merge' else 'marking this job complete'}."
    from orchestrator import acceptance, job_lineage, job_parts
    from orchestrator.project_config import PROJECT_CONFIG
    find = job_lineage.finder(PROJECT_CONFIG.runtime_dir)
    shared = job_parts.shared_branch_enabled(ROOT)
    above = job_lineage.parent_id(job)
    if above and (parent := find(above)):
        parent_branch = job_parts.shared_branch_name(parent, enabled=shared)
        if parent_branch and str(job.get("branch") or "").strip() == parent_branch:
            if not job_parts.outcome_done(parent, find, shared_branch=shared):
                return (f"This part shares branch '{parent_branch}' with '{parent.get('title') or above}'. "
                        "Merge the parent job once all parts and final verification pass.")
    merging_own_part = (
        doing == "merge"
        and bool(job.get("story"))
        and bool(job.get("pr_number"))
        and str(job.get("status") or "") != "completed"
        and job_parts.has_parts(job, find)
        and not job_parts.shared_branch_name(job, enabled=shared)
    )
    gaps = acceptance.missing_completion_evidence(
        job,
        root=ROOT,
        head=_current_git_head(ROOT, job.get("branch")),
        find=find,
        config=PROJECT_CONFIG,
        own_part_only=merging_own_part,
    )
    return f"Cannot {doing} while required outcomes remain unmet or unverified: " + "; ".join(gaps[:3]) if gaps else ""


def close_issue(job: dict[str, Any], finished: bool) -> None:
    """Close the job's GitHub issue to match how the job ended. A failure is reported; it doesn't undo the job's own ending."""
    number = job.get("issue_number")
    if not number or job.get("code_host") == "git" or not shutil.which("gh"):
        return
    done = subprocess.run(["gh", "issue", "close", str(number), "--reason", "completed" if finished else "not planned"],
                          cwd=str(ROOT), capture_output=True, text=True, check=False)
    print(f"Closed issue #{number} on GitHub." if done.returncode == 0
          else f"Issue #{number} couldn't be closed on GitHub: {(done.stderr or done.stdout).strip() or 'no reason given'}")


def _complete_shared_branch_parts(parent: dict[str, Any]) -> None:
    """When a parent job merges a shared branch PR, mark/archive child parts that built on that branch as completed."""
    from dev_console import archive_job
    from orchestrator import built_early, job_parts
    from orchestrator.project_config import PROJECT_CONFIG
    shared_branch = job_parts.shared_branch_name(parent, enabled=job_parts.shared_branch_enabled(ROOT))
    if not shared_branch:
        return
    jobs_dir = PROJECT_CONFIG.runtime_dir / "jobs"
    parent_issue = parent.get("issue_number")
    for pid in job_parts.part_ids(parent):
        candidate = jobs_dir / f"{pid}.json"
        if not candidate.is_file():
            continue
        child = load_job(candidate)
        if built_early.is_built(parent, child):  # an earlier part built it: it's delivered with that one
            if str(child.get("status") or "") == "backlog":
                archive_job(child, status="completed")
            continue
        if str(child.get("branch") or "").strip() != shared_branch:
            continue
        if str(child.get("status") or "") != "review-needed":
            continue
        if parent.get("delivered_commit") and not child.get("delivered_commit"):
            child["delivered_commit"] = parent["delivered_commit"]
        archive_job(child, status="completed")
        if child.get("issue_number") and child.get("issue_number") != parent_issue:
            close_issue(child, finished=True)


def merge(path: Path) -> int:
    from dev_console import handle_merge_cleanup

    job = load_job(path)
    if why := completion_refused(job, "merge"):
        print(why)
        return 1
    drop_worktree(job)
    if handle_merge_cleanup(job) is False:
        return 1
    _complete_shared_branch_parts(job)
    return 0


def complete(path: Path) -> int:
    """Archive a reviewed job that has no PR to merge, and close its GitHub issue. Its branch is left alone."""
    from dev_console import archive_job

    job = load_job(path)
    if why := completion_refused(job, "mark complete"):
        print(why)
        return 1
    if job.get("pr_number"):
        print("This job has a pull request; use Merge & complete so the PR is merged.")
        return 1
    job["restore_status"] = job.get("status")  # so the web UI can undo this
    drop_worktree(job)
    archive_job(job, status="completed")
    close_issue(job, finished=True)
    print("Job marked complete.")
    return 0


def abandon(path: Path) -> int:
    """Put an unfinished job away because it is no longer wanted, and close its GitHub issue as not planned. Never completed; it can be restored."""
    from dev_console import archive_job

    job = load_job(path)
    job["restore_status"] = job.get("status")
    job["archived_at"] = time.time()
    archive_job(job, status="archived")
    close_issue(job, finished=False)
    print("Job abandoned. Restore it from the Archived filter to carry on.")
    return 0


def discard(path: Path, keep_changes: bool = False) -> int:
    from dev_console import handle_discard_job, archive_job

    job = load_job(path)
    if keep_changes:
        print(f"Deleting job {job.get('job_id')} and keeping changes...")
        archive_job(job, status="discarded")
        print("\n✅ Job deleted and code changes kept.")
        return 0
    drop_worktree(job, force=True)  # discarding throws the work away anyway
    handle_discard_job(job, confirmed=True)
    return 0


def _maybe_auto_schedule_yolo(path: Path) -> int:
    """When a YOLO job finishes re-planning, apply the same Plan Gate rule as new_job and record why it stopped if not."""
    from orchestrator import dependencies, risk_engine
    updated = read_json(path)
    if not (updated.get("yolo") or updated.get("is_yolo")):
        return 0
    if updated.get("status") != "planned" or updated.get("human_clarification_question"):
        return 0
    plan = updated.get("plan") or {}
    if plan.get("uncovered_requirements"):
        updated["yolo_stop_reason"] = "Plan has uncovered requirements."
        write_json(path, updated)
        return 0
    ver_state = oversight.verification_state(updated, ROOT)
    if ver_state not in ("not_required", "approved"):
        updated["yolo_stop_reason"] = "Unresolved Senior Architect concerns need your approval."
        write_json(path, updated)
        return 0
    if updated.get("verification_required") and oversight.dispatch_block(updated, ROOT):
        oversight.approve(updated, "architect", ROOT, now_iso())
    if oversight.dispatch_block(updated, ROOT):
        updated["yolo_stop_reason"] = str(oversight.dispatch_block(updated, ROOT))
        write_json(path, updated)
        return 0
    updated.pop("no_computer", None)  # a new try: the scheduler looks again
    updated.pop("start_failed", None)
    deps = [*(updated.get("dependencies") or []), *dependencies.collect_dependencies(updated, ROOT)]
    missing_deps = [d for d in deps if isinstance(d, dict) and d.get("status") != "ready" and d.get("impact") != "optional"]
    if missing_deps:
        updated["yolo_stop_reason"] = next((str(d["reason"]) for d in missing_deps if d.get("action") == "free_ai" and d.get("reason")),
                                           "Required setup or dependencies are missing.")
        write_json(path, updated)
        return 0
    spec = updated.get("spec") if isinstance(updated.get("spec"), dict) else {}
    risk = updated.get("risk_assessment") if isinstance(updated.get("risk_assessment"), dict) else {"intent_gate_passed": True}
    verification = updated.get("verification") if isinstance(updated.get("verification"), dict) else None
    from orchestrator import plan_edit
    gate = risk_engine.evaluate_plan_gate(spec, risk, plan, verification, yolo=True, root=ROOT, done=plan_edit._done(updated))
    updated["risk_assessment"] = gate
    if not gate.get("auto_pass"):
        updated["yolo_stop_reason"] = gate.get("stop_reason") or "Plan needs manual approval."
        write_json(path, updated)
        print(f"YOLO stopped for review: {updated['yolo_stop_reason']}\n", flush=True)
        return 0
    updated.pop("yolo_stop_reason", None)
    updated["approved"] = True
    try:
        from orchestrator import living_spec
        rt_dir = path.parent.parent if path.parent.name == "jobs" else Path(".orchestrator")
        created_deferred = living_spec.create_deferred_backlog_jobs(rt_dir, updated)
        if created_deferred:
            print(f"Queued {len(created_deferred)} deferred story slice(s) in the backlog.")
    except Exception:
        pass
    write_json(path, updated)
    print("YOLO mode active: plan auto-approved. Scheduling...\n", flush=True)
    return run_script("schedule_job.py", [str(path)])


def answer(path: Path, text: str) -> int:
    job = read_json(path)
    job.pop("yolo_stop_reason", None)
    question = job.get("human_clarification_question")
    if not question and job.get("status") == "human-needed":
        ver = job.get("verification") if isinstance(job.get("verification"), dict) else {}
        for f in (ver.get("findings") or []):
            if isinstance(f, dict) and str(f.get("kind") or "").lower() == "human_decision" and str(f.get("summary") or "").strip():
                question = str(f["summary"]).strip()
                job["human_clarification_question"] = question
                job.setdefault("clarification_asker", "architect")
                break
    if job.get("status") != "human-needed" or not question:
        print("This job isn't waiting on a question.")
        return 1
    original = json.loads(json.dumps(job))
    if job.get("clarification_asker") == quality_gate.HOLD_ASKER:
        code = answer_quality_hold(path, job, question, text)
        if code != 0 and read_json(path).get("status") not in ("human-needed", "review-needed", "debugging"):
            write_json(path, original)  # the follow-up never got going: put the question back to answer again
            print("The follow-up failed, so your question is back. Answer it again to retry.")
        return code
    was_debugger = (
        job.get("clarification_asker") == "debugger"
        or str(job.get("last_error") or "").startswith("Debugger clarification needed")
    )
    was_builder = not was_debugger and (
        job.get("clarification_asker") == "builder"
        or str(job.get("last_error") or "").startswith("Builder clarification needed")
        or str(question).startswith("Paused for unnecessary scope expansion")
    )
    record_clarification(job, question, text)
    from orchestrator import living_spec
    living_spec.record_user_intent_amendment(job, kind="clarification", summary=text)
    job["pending_clarification_answer"] = text
    if was_debugger and job.get("clarification_history"):
        job["clarification_history"][-1]["asker"] = "debugger"
    elif was_builder and job.get("clarification_history"):
        job["clarification_history"][-1]["asker"] = "builder"
    job.pop("clarification_asker", None)
    if was_debugger:
        job["status"] = "debugging"
        job["debug_phase"] = "propose"
        job.pop("debug_pause_reason", None)
        job["debug_convergence_reset_at"] = len(job.get("debug_history") or [])
        write_json(path, job)
        print("Answer recorded. Resuming fix attempt with it...\n")
        code = run_script("debug_job.py", [str(path), "--manual", "--feedback", f"### USER CLARIFICATION ###\n{text}"])
    elif was_builder:
        job["status"] = "executing"
        write_json(path, job)
        print("Answer recorded. Resuming build with it...\n")
        code = run_script("worker_run.py", [str(path), "--resume"])
    else:
        from orchestrator import living_spec
        replan_v = [i["text"] for i in (living_spec.replan_stop(job) or {}).get("items") or [] if i["kind"] == "scope"]
        if replan_v and living_spec.answer_affirms_scope_change(text):
            job["user_scope_amendment_pending"] = True
            job["user_amendment_summary"] = text
            job["confirmed_scope_ids"] = re.findall(r"\b(?:FR|AC)-\d+\b", "\n".join(str(v) for v in replan_v))
        write_json(path, job)
        print("Answer recorded. Re-planning with it...\n")
        code = run_script("new_job.py", [replan_type(job), "--no-dispatch", "--update", str(path),
                                         "--feedback", f"### USER CLARIFICATION ###\n{text}"])
        if code == 0:
            code = _maybe_auto_schedule_yolo(path)
    if code == 0:
        current = read_json(path)
        if "pending_clarification_answer" in current:
            current.pop("pending_clarification_answer", None)
            write_json(path, current)
    if code != 0:
        # The follow-up failed. Preserve both the question and the user's submitted response so they can retry.
        current = read_json(path)
        if not current.get("human_clarification_question") and current.get("status") in ("human-needed", "debugging", "executing"):
            current["status"] = "human-needed"
            current["human_clarification_question"] = question
            if original.get("clarification_asker"):
                current["clarification_asker"] = original["clarification_asker"]
            current["pending_clarification_answer"] = text
            write_json(path, current)
            print("The follow-up failed, so your question and answer were kept. Retry when ready.")
    return code


def confirm_prerequisite(path: Path, prereq_id: str = "") -> int:
    """Confirm one un-automatable external prerequisite (or re-verify an automatable one) and resume if all are satisfied."""
    from orchestrator import blockers, resource_recovery
    job = read_json(path)
    unresolved = blockers.unresolved_external_prerequisites(job, ROOT)
    confirmed = [str(x) for x in (job.get("confirmed_prerequisites") or []) if str(x).strip() and str(x).strip() != "all"]
    target = None
    if prereq_id:
        target = next((u for u in unresolved if u.get("id") == prereq_id or u.get("summary") == prereq_id), None)
    elif unresolved:
        target = unresolved[0]
    if target is not None:
        if not target.get("needs_confirmation"):
            print(f"Prerequisite '{target['summary']}' is still unresolved (automated check failed).")
            for step in (target.get("steps") or []):
                print(f"  - {step}")
            return 1
        pid = str(target.get("id") or target.get("summary") or "").strip()
        if pid and pid not in confirmed:
            confirmed.append(pid)
    job["confirmed_prerequisites"] = confirmed
    remaining = blockers.unresolved_external_prerequisites(job, ROOT)
    if remaining:
        write_json(path, job)
        print(f"Confirmed prerequisite, but {len(remaining)} prerequisite(s) still remain unresolved: {remaining[0]['summary']}")
        return 1
    if isinstance(job.get("blocker"), dict) and job["blocker"].get("kind"):
        if blockers.is_cleared(job["blocker"], ROOT, job=job) is not True:
            write_json(path, job)
            print("Prerequisite confirmed, but an unrelated resource blocker is still active. Saved until eligibility is restored.")
            return 0
        job.pop("blocker", None)
    try:
        from orchestrator import opencode_providers
        from orchestrator.scripts import model_router
        if not model_router.local_machine_permitted(ROOT, job) or not opencode_providers.has_available_route(ROOT, job=job):
            write_json(path, job)
            print("Prerequisite confirmed; waiting until an eligible model and machine are available.")
            return 0
    except Exception:
        pass
    ver = job.get("verification") if isinstance(job.get("verification"), dict) else {}
    findings = ver.get("findings") if isinstance(ver.get("findings"), list) else []
    has_tech = any(
        isinstance(f, dict) and str(f.get("kind") or "").lower() in ("technical_deficiency", "missing_evidence")
        for f in findings
    )
    if job.get("human_clarification_question") or any(
        isinstance(f, dict) and str(f.get("kind") or "").lower() == "human_decision" for f in findings
    ):
        write_json(path, job)
        print("Prerequisite confirmed; human decision still needed.")
        return 0
    if has_tech and ver.get("status") in ("rejected", "concerns"):
        write_json(path, job)
        feedback = architect_feedback(job) or str(ver.get("comments") or "Address remaining review findings.")
        code = run_script("new_job.py", [replan_type(job), "--no-dispatch", "--update", str(path), "--feedback", feedback])
        return _maybe_auto_schedule_yolo(path) if code == 0 else code
    resource_recovery.taken_up(job)  # only now: one that had to wait above still offers to resume
    interrupted_action = str((job.get("interrupted_run") or {}).get("action") or "")
    if job.get("completed_task_indices") or job.get("completed_tasks") or interrupted_action in ("resume", "execute"):
        job["status"] = "executing"
        write_json(path, job)
        return run_script("worker_run.py", [str(path), "--resume"])
    if job.get("plan"):
        job["status"] = "planned"
    write_json(path, job)
    return _maybe_auto_schedule_yolo(path)


def _read_only_llm(job: dict[str, Any]) -> Any:
    """A function that asks the reviewer model the job may use, with the project kept read-only. RuntimeError when there is none."""
    from llm import run_llm
    from model_router import ModelRole, get_prioritized_models
    allowed = job.get("allowed_models")
    options = get_prioritized_models(role=ModelRole.REVIEWER, allowed_models=allowed)
    if not options:
        raise RuntimeError("No AI model is available to look.")
    return lambda prompt: run_llm(options[0], prompt, cwd=ROOT, timeout=600, allowed_models=allowed, role=ModelRole.REVIEWER,
                                  job_type=job.get("type"), job_id=job.get("job_id"), protected_paths=[ROOT])[0]


def check_resource(path: Path, rid: str, ask: str = "availability", llm: Any = None) -> int:
    """Have the AI look for something the job is missing, in its references and the project, with everything kept read-only."""
    from orchestrator import dependencies, private_files, resource_check
    from common import PROMPTS_DIR
    from llm import extract_json_object
    job = read_json(path)
    print("Looking for it in this job's references and the project…", flush=True)
    try:
        answer = resource_check.run(job, rid, ask, (PROMPTS_DIR / "resource_check.md").read_text(encoding="utf-8"), llm or _read_only_llm(job), extract_json_object)
    except (resource_check.CheckError, RuntimeError) as exc:  # unreadable twice, or no model answered
        print(f"{exc}\nNothing was changed.")
        return 1
    said = ""

    def save(current: dict[str, Any]) -> None:
        nonlocal said
        said = resource_check.settle(current, rid, answer, ROOT)

    private_files.update_json(path, save)
    print(f"\n{said}")
    if kept := dependencies.remember(read_json(path), path.parent.parent):
        print(f"Kept for this project's other jobs: {', '.join(kept)}.")
    return 0


def approve(path: Path) -> int:
    """The console's [A] Approve for everything except answering a question."""
    job = read_json(path)
    feedback = architect_feedback(job)
    verified = job.get("verification") if isinstance(job.get("verification"), dict) else {}
    if feedback and int(verified.get("round") or 1) < oversight.MAX_ROUNDS:
        print("Integrating the architect's suggestions and re-planning...\n")
        # One revision, then one independent re-verification (oversight.MAX_ROUNDS): never an endless loop, never unchecked.
        code = run_script("new_job.py", [replan_type(job), "--no-dispatch", "--update", str(path), "--feedback", feedback,
                                         "--architect-round", str(int(verified.get("round") or 1) + 1)])
        return _maybe_auto_schedule_yolo(path) if code == 0 else code
    if feedback:  # the architect still objects after a revision: the person has read it and goes ahead with this plan
        job["status"] = "planned"
        job["human_clarification_question"] = None
        print("Going ahead with this plan as it is, over the Senior Architect's remaining objection (your decision).\n")
    if job.get("status") == "designing":
        print("Design approved. Generating implementation tasks from it...\n")
        apply_design_approval(job)
        write_json(path, job)
        code = run_script("new_job.py", ["feature", "--no-dispatch", "--update", str(path)])
        return _maybe_auto_schedule_yolo(path) if code == 0 else code
    if job.get("status") != "planned":
        if oversight.dispatch_block(job, ROOT, resuming=True):  # under way, and its plan changed since it was approved
            oversight.approve(job, "person", ROOT, now_iso())
            write_json(path, job)
            print("The changed plan is approved. Resume the job to carry on with it.\n")
            return 0
        print(f"Nothing to approve: the job is '{job.get('status')}'.")
        return 1
    from orchestrator import free_ai, setup_checklist
    setup_checklist.invalidate_llm_readiness()  # a tool connected a moment ago counts
    if lacks := free_ai.missing(job, ROOT):  # said before anything is approved, not by the scheduler after it
        print(f"Not started: {lacks['reason']} Connect a free AI tool, or turn off Free AI only, then approve the plan.\n")
        return 1
    job["approved"] = True
    oversight.approve(job, "person", ROOT, now_iso())  # this plan, as it is now: an edit after this needs a new approval
    try:
        from orchestrator import living_spec
        rt_dir = path.parent.parent if path.parent.name == "jobs" else Path(".orchestrator")
        created_deferred = living_spec.create_deferred_backlog_jobs(rt_dir, job)
        if created_deferred:
            print(f"Queued {len(created_deferred)} deferred story slice(s) in the backlog.")
    except Exception:
        pass
    write_json(path, job)
    print("Plan approved. Scheduling...\n")
    return run_script("schedule_job.py", [str(path)])


def fix_part_from_checkpoint(path: Path, job: dict[str, Any], checkpoint: dict[str, Any]) -> int:
    """The architect's checkpoint said a finished part's code must be fixed first (oversight slice 3/4): its findings become
    a new part's "done when" (so the fix is judged against the findings, not just a passing build), the findings are
    marked as being fixed (not resolved: the next checkpoint, once the fix is done, confirms it), and the parts they held
    wait for the fix part."""
    from orchestrator import living_spec, oversight
    runtime = path.parent.parent if path.parent.name == "jobs" else path.parent.parent.parent
    if kind := living_spec.nonproduction_kind(runtime, job):
        print(f"Can't make a part to fix it: this is a {kind} job, or part of one. Make a separate job for it.")
        return 1
    findings = [f for f in checkpoint.get("findings") or [] if isinstance(f, dict)]
    criteria = [str(f.get("recommendation")) for f in findings if f.get("severity") in ("blocker", "major") and f.get("recommendation")]
    problem = (checkpoint.get("summary") or "The architect's checkpoint found a problem in a finished part.") + "\n\n" + "\n".join(
        f"- {f.get('recommendation')} ({', '.join(f.get('evidence') or [])})" for f in findings)
    held = oversight.held_parts(job)
    part_id = living_spec.add_fix_part(runtime, job, "Fix what the architect's checkpoint found", problem, criteria)
    for pid in held:  # the parts it held now wait for the fix instead of the person
        held_path = runtime / "jobs" / f"{pid}.json"
        if held_path.is_file() and (part := read_json(held_path)).get("status") == "backlog":
            part["depends_on"] = list(dict.fromkeys(list(part.get("depends_on") or []) + [part_id]))
            write_json(held_path, part)
    oversight.mark_fixing(job, part_id, now_iso())   # being fixed: a later checkpoint confirms it resolved
    write_json(path, job)
    print(f"Made part {part_id} to fix what the checkpoint found; its plan is made automatically.")
    return 0


def replan_from_review(path: Path) -> int:
    """Re-plan a job whose review found the approach itself wrong (worker_run: `architectural_findings`): the planner is told
    those findings and re-plans, and the new plan goes through the Senior Architect and approval as any plan does."""
    from common import can_attempt_correction, start_correction_attempt
    job = read_json(path)
    allowed, why_no = can_attempt_correction(job, kind="replan")
    if not allowed:
        print(f"Corrective budget exhausted: {why_no}")
        return 1
    findings = [str(f) for f in job.get("architectural_findings") or [] if str(f).strip()]
    if not findings:
        print("The review found no architectural problem to re-plan for.")
        return 1
    start_correction_attempt(job, kind="replan", blocking_ids=findings[:6])
    change = ("The review found the approach itself is wrong; re-plan so it no longer is:\n" + "\n".join(f"- {f}" for f in findings)
              + "\nKeep the work that is already right; change the approach, not just the code.")
    job.pop("architectural_findings", None)
    write_json(path, job)
    return revise(path, change, "", "", record_user_scope=False, corrective=True)


def revise(path: Path, change: str, where: str, done_when: str, *, brief_file: Path | None = None,
           record_user_scope: bool = True, confirmed_scope_ids: list[str] | None = None, corrective: bool = False, start: bool = True) -> int:
    """The console's Revise Plan (handle_tweak_revise) without the prompts. `corrective`: the change is Orchestrator's own
    correction against review findings, so the approved spec is kept and only the plan is revised. `start` False: not even a YOLO job goes on by itself."""
    job = read_json(path)
    if record_user_scope and confirmed_scope_ids and change.strip() and brief_file is None:
        from orchestrator import living_spec
        living_spec.record_user_intent_amendment(
            job, kind="user_revision", summary=change.strip(), requirement_ids=list(confirmed_scope_ids),
        )
        job["user_scope_amendment_pending"] = True
        job["user_amendment_summary"] = change.strip()
        job["confirmed_scope_ids"] = list(confirmed_scope_ids)
        write_json(path, job)
    if corrective:
        from orchestrator import architect_recovery
        change = architect_recovery.with_findings(change, job.get("verification"))
    args = [replan_type(job), "--no-dispatch", "--update", str(path)]
    if brief_file is not None:
        args += ["--revision-brief-file", str(brief_file)]
    else:
        args += ["--feedback", revision_feedback(change, where, done_when)]
    if corrective:
        args.append("--corrective")
    # Keep the job's own choices, so re-planning never stops to ask for models, machines or a branch mode.
    if job.get("allowed_models"):
        args += ["--allowed-models", ",".join(job["allowed_models"])]
    if job.get("allowed_machines"):
        args += ["--allowed-machines", ",".join(job["allowed_machines"])]
    args += ["--branch-mode", job.get("branch_mode") or ("current" if job.get("branch") else "new")]
    if job.get("design_spec") or job.get("status") == "designing" or "design" in str(job.get("type", "")):
        args.append("--stitch")
    print("Revising the plan with your feedback...\n")
    code = run_script("new_job.py", args)
    if code == 0:
        _answer_checkpoint(path)
    return _maybe_auto_schedule_yolo(path) if code == 0 and start else code


def _answer_checkpoint(path: Path) -> None:
    """A re-plan is the answer to a checkpoint that asked to revise the remaining parts: it stops waiting, its blockers are
    being fixed, and the next checkpoint confirms them."""
    from orchestrator import oversight
    job = read_json(path)
    last = oversight.last_checkpoint(job) or {}
    if last.get("decision") != "revise_remaining_plan" or last.get("resolved"):
        return
    for f in oversight.open_blockers(job):
        f.update(state="fixing", fix_part="re-plan")
    last["resolved"] = {"by": "re-plan", "at": now_iso()}
    write_json(path, job)


def add_task(path: Path, request: str, anyway: bool = False, llm: Any = None) -> int:
    """Add a step to the job's plan by revising it, if it belongs to the job (task_request). Starts nothing. The request stays on the job
    (`task_request`) until the plan has it or the person drops it, so it isn't lost when planning fails."""
    from orchestrator import plan_edit, private_files, task_request
    from llm import extract_json_object
    job = read_json(path)
    if job.get("status") in plan_edit.LOCKED_STATUSES:
        print("This job is finished; its plan can't be changed. Reopen it to change the plan.")
        return 1
    if not request or len(request) > task_request.MAX_REQUEST:
        print(f"Say what else needs to be done, in under {task_request.MAX_REQUEST} characters.")
        return 1

    def note(why: str, fits: bool | None) -> None:
        private_files.update_json(path, lambda current: current.update(task_request={"text": request, "why": why, "belongs": fits, "at": now_iso()}))

    if not anyway:
        print("Checking whether this step belongs to this job…", flush=True)
        try:
            fits, why = task_request.belongs(job, request, llm or _read_only_llm(job), extract_json_object)
        except (task_request.RequestError, RuntimeError) as exc:  # unreadable twice, or no model answered
            note("", None)
            print(f"{exc}\nThe plan wasn't changed.")
            return 1
        if not fits:
            note(why, False)
            print(f"This looks like separate work. {why}\nThe plan wasn't changed: add it here anyway or dismiss it.")
            return 0
    note("", None)
    code = revise(path, task_request.change(request), "", "", corrective=not anyway, start=False)
    if code == 0:
        private_files.update_json(path, lambda current: current.pop("task_request", None) and None)
        print("The plan has the new step. Nothing was started.")
    return code


def replay_candidate(path: Path) -> int:
    """Print what the job's latest set-aside re-plan deferred and whether it passes the approved-requirements check now.
    Reads the job and calls no AI; the job is not changed (promoting a candidate is a separate decision)."""
    from orchestrator import living_spec
    result = living_spec.replay_rejected_candidate(read_json(path))
    if result["candidate"] is None:
        print("This job has no set-aside re-plan.")
        return 0
    print(f"Set-aside re-plan from {result['candidate']['at']}: {len(result['candidate']['recorded_violations'])} violation(s) recorded "
          f"({len(set(result['candidate']['recorded_violations']))} unique).")
    for index, entry in enumerate(result["deferred"]):
        print(f"  deferred[{index}]: {entry}")
    for found in result["reconciled"]:
        print(f"  dropped as stale (a task now builds it): {found}")
    for found in result["findings"]:
        print(f"  {found['requirement_id']} {found['status']} in deferred[{found['entry_index']}] ({found['rule']})"
              + (f"; shared words: {', '.join(found['words'])}" if found["words"] else ""))
    print("With today's rules: " + ("it passes the approved-requirements check." if result["would_pass"]
                                    else f"{len(result['violations'])} violation(s):\n  - " + "\n  - ".join(result["violations"])))
    return 0


def refine(path: Path, feedback: str) -> int:
    """Prototype-first Human Experience Loop (`Build -> Experience -> Refine`):
    Classifies user reaction (`visual_or_copy`, `behavior_change`, `new_capability`,
    `fundamental_rethink`, `undo`), updates the Living Feature Spec and version history,
    checks the architectural churn/refactor guardrail, and executes the appropriate action.
    """
    from common import ROOT, now_iso, print_phase
    from orchestrator import experience_loop

    rt_dir = path.parent.parent if path.parent.name == "jobs" else ROOT / ".orchestrator"
    proj_root = rt_dir.parent if path.parent.name == "jobs" else ROOT
    job = read_json(path)
    print_phase("analyzing_feedback")
    outcome = experience_loop.apply_experience_feedback(
        job,
        feedback,
        root=proj_root,
        runtime_dir=rt_dir,
        now_iso=now_iso(),
    )
    cls = outcome["classification"]
    fb_type = cls["feedback_type"]
    ver = outcome["version"]
    print("[experience] " + json.dumps({
        "version": ver,
        "feedback_type": fb_type,
        "impact": f"{fb_type} · {cls['default_action']}",
        "stage": f"Experience v{ver} · {fb_type.replace('_', ' ')}",
        "label": (
            "Reverting last iteration" if fb_type == "undo"
            else "Consolidating & refactoring" if outcome.get("refactor_recommended")
            else "Refining from user feedback"
        ),
    }), flush=True)

    job["updated_at"] = now_iso()
    write_json(path, job)
    try:
        from orchestrator import living_spec
        spec_out = rt_dir / "output" / str(job.get("job_id") or path.stem)
        spec_out.mkdir(parents=True, exist_ok=True)
        write_json(spec_out / "spec.json", job.get("spec") or {})
        (spec_out / "spec.md").write_text(
            living_spec.to_markdown(job.get("spec") or {}, job.get("risk_assessment") or {}),
            encoding="utf-8",
        )
    except Exception:
        pass

    next_exec = outcome["next_execution"]
    if next_exec == "reverted":
        print_phase("reverting")
        print(f"✅ Reverted last iteration (now on v{ver}).")
        return 0
    if next_exec == "backlog_slice_created":
        created = outcome.get("created_backlog_jobs") or []
        print(f"✅ Added new capability as a rolling-wave story slice in the backlog ({', '.join(created) or 'deferred'}).")
        return 0
    if next_exec == "replan":
        print_phase("replanning")
        return revise(path, experience_loop.format_refinement_prompt(job, feedback, outcome), "", "")

    if outcome.get("refactor_recommended"):
        print_phase("refactoring")
    else:
        print_phase("refining")
    from worker_run import trigger_followup_iteration
    trigger_followup_iteration(path, job, feedback)
    return 0


# --------------------------------------------------------------------------- tests


def scaffold_canary() -> int:
    from dev_console import ROOT, PROJECT_CONFIG
    tt = PROJECT_CONFIG.test_target or "AppTests"
    tt_dir = ROOT / tt
    tt_dir.mkdir(parents=True, exist_ok=True)
    sample_file = tt_dir / "SampleSwiftTestingTests.swift"
    scheme = PROJECT_CONFIG.scheme or PROJECT_CONFIG.project_name or "App"
    sample_code = f"""import Testing
@testable import {scheme}

@Suite("Sample Orchestrator Suite")
struct SampleSwiftTestingTests {{

    @Test("Basic arithmetic validation with expect")
    func basicAssertion() {{
        #expect(2 + 2 == 4)
    }}

    @Test("Parameterized calculation validation", arguments: [
        (2, 3, 5),
        (10, 20, 30),
        (-5, 5, 0)
    ])
    func parameterizedTest(a: Int, b: Int, expected: Int) {{
        #expect(a + b == expected)
    }}

    @Test("Async requirement verification")
    func asyncRequirement() async throws {{
        let value: Int? = 42
        let unwrapped = try #require(value, "Value must be present")
        #expect(unwrapped > 0)
    }}
}}
"""
    if sample_file.exists():
        print(f"File already exists: {sample_file}")
        return 0
    sample_file.write_text(sample_code, encoding="utf-8")
    print(f"✅ Created canary test suite: {sample_file}")
    return 0


def add_framework(key: str) -> int:
    """Install or add one framework from the Tests page, and write a starter test where there is one."""
    import shutil
    from dev_console import ROOT, PROJECT_CONFIG
    from orchestrator import test_tooling as tooling

    if key == "xcbeautify":
        if not shutil.which("brew"):
            print("Homebrew isn't installed, so xcbeautify can't be installed automatically. Install it from https://brew.sh and try again.")
            return 1
        print("Installing xcbeautify with Homebrew...")
        return subprocess.run(["brew", "install", "xcbeautify"]).returncode
    if key in ("swift_testing", "canary_suite"):
        return scaffold_canary()
    if key not in tooling.SPM_FRAMEWORKS:
        print(f"Don't know how to add '{key}' automatically.")
        return 1

    manifest_path = ROOT / "Package.swift"
    if not manifest_path.is_file():
        print("This project has no Package.swift, so the package can't be added automatically. Use 'Create test job' and the AI will wire it into the Xcode project.")
        return 1
    manifest = manifest_path.read_text(encoding="utf-8")
    target = tooling.find_test_target(manifest, PROJECT_CONFIG.test_target)
    packages = [tooling.SPM_FRAMEWORKS[key], *tooling.EXTRA_PACKAGES.get(key, [])]
    updated = target and tooling.add_spm_packages(manifest, packages, target)
    if not updated:
        print("Package.swift has no test target in a layout this can edit safely. Use 'Create test job' and the AI will add the package.")
        return 1
    if updated != manifest:
        manifest_path.write_text(updated, encoding="utf-8")
        print(f"✅ Added {', '.join(p.package_name for p in packages)} to Package.swift and linked it into {target}")
    else:
        print(f"Package.swift already has {', '.join(p.package_name for p in packages)} linked into {target}")
    name, code = tooling.STARTER_FILES[key]
    directory = tooling.starter_dir(ROOT, target)
    if (directory / name).exists():
        print(f"File already exists: {directory / name}")
    else:
        directory.mkdir(parents=True, exist_ok=True)
        (directory / name).write_text(code, encoding="utf-8")
        print(f"✅ Created starter test: {directory / name}")
    print("Resolving packages...")
    return subprocess.run(["swift", "package", "resolve"], cwd=str(ROOT)).returncode


def _extra_test_commands(config: Any) -> list[dict[str, Any]]:
    """`test_commands` for the Tests page: settings, what is missing right now, and the latest result of each."""
    from orchestrator import test_commands
    return test_commands.view(config, test_commands.latest_results(config.runtime_dir))


def _plan_test_count(plan_path: Path, suites: list[dict[str, Any]]) -> int | None:
    """Count individual tests targeted by an .xctestplan using discovered suites."""
    try:
        data = json.loads(plan_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    targets = data.get("testTargets") or []
    if not targets:
        return None
    suite_counts = {s["name"]: int(s.get("test_count", 0)) for s in suites if s.get("name")}
    total_all = sum(suite_counts.values())
    total = 0
    for target in targets:
        selected = target.get("selectedTests") or []
        skipped = target.get("skippedTests") or []
        if selected:
            for item in selected:
                total += 1 if "/" in str(item) else suite_counts.get(str(item), 1)
        elif skipped:
            sub = sum(1 if "/" in str(item) else suite_counts.get(str(item), 0) for item in skipped)
            total += max(0, total_all - sub)
        else:
            total += total_all
    return total


def test_inventory() -> dict[str, Any]:
    from dev_console import ROOT, PROJECT_CONFIG, discover_test_suites, get_coverage_data
    from orchestrator.coverage import count_source_lines

    suites = discover_test_suites(ROOT, PROJECT_CONFIG.test_target)
    from orchestrator import platforms as platform_view, test_groups, test_frameworks
    try:
        raw_config = json.loads((PROJECT_CONFIG.runtime_dir / "project.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw_config = {}
    platform_data = platform_view.analyze(ROOT, raw_config, suites)  # all suites: a cloned server's tests count for the server
    suites = test_groups.outside_nested_repos(ROOT, suites)
    groups, suite_extras = test_groups.build(ROOT, suites, {"test_command": PROJECT_CONFIG.test_command,
                                                            "test_commands": PROJECT_CONFIG.test_commands})
    plans_root = ROOT / (PROJECT_CONFIG.test_target or "") / "TestPlans"
    plans = sorted(plans_root.glob("*.xctestplan")) if PROJECT_CONFIG.test_target and plans_root.exists() else []
    cov = get_coverage_data()
    total_tests = sum(s.get("test_count", 0) for s in suites)
    if total_tests == 0 and (not cov or cov.get("overall_coverage_pct") is None):
        cov = {
            **(cov or {}),
            "overall_coverage_pct": 0,
            "total_lines": count_source_lines(ROOT),
            "covered_lines": 0,
            "total_tests": 0,
            "total_suites": 0,
            "metric": (cov or {}).get("metric") or "lines",
        }
    elif cov and not cov.get("total_lines"):
        lines_cnt = count_source_lines(ROOT)
        if lines_cnt > 0:
            cov["total_lines"] = lines_cnt
    return {
        "suites": [{"name": s["name"], "tests": s["test_count"], "path": str(s.get("rel_path") or ""),
                    "language": s.get("language", "swift"), **(suite_extras.get(Path(str(s.get("rel_path") or "")).as_posix()) or {})}
                   for s in suites],
        "groups": groups,
        "platforms": platform_data,
        "plans": [{"name": p.stem, "tests": _plan_test_count(p, suites)} for p in plans],
        "coverage": cov,
        "frameworks": test_frameworks.inventory(ROOT, suites, groups, platform_data["platforms"],
                                                PROJECT_CONFIG.test_command or "", PROJECT_CONFIG.test_target or ""),
        "commands": _extra_test_commands(PROJECT_CONFIG),
        "main_command": PROJECT_CONFIG.test_command or "",
    }


def probe_groups(group_ids: list[str] | None) -> int:
    """Ask each test framework what its tests are (and whether it can run here), and save the answers for the Tests page."""
    import time
    from dev_console import ROOT, PROJECT_CONFIG
    from orchestrator import test_probe

    groups = [g for g in test_inventory()["groups"] if g["toggle"] and (not group_ids or g["id"] in group_ids)]
    if not groups:
        print("Nothing to check: no test group here can be listed by its framework.")
        return 0
    results = {}
    for g in groups:
        print(f"Checking {g['framework']} {g['folder']} …", flush=True)
        result = test_probe.probe(g, ROOT)
        results[g["id"]] = {**result, "at": time.time(), "scan": g["tests"]}
        if result["status"] == "ok":
            print(f"  {result['tests']} tests (counted by {result.get('how')}); the files suggested about {g['tests']}", flush=True)
        else:
            print(f"  {'Needs setup' if result['status'] == 'needs-setup' else 'Could not check'}: {result.get('reason')}", flush=True)
    test_probe.write_cache(PROJECT_CONFIG.runtime_dir, results)
    print("Saved. The Tests page now shows these results.")
    return 0


def _measure_platforms() -> int:
    """Run the measurable test groups under a coverage tool and save per-file line coverage for the Tests page. Returns
    how many files were measured."""
    from dev_console import PROJECT_CONFIG, ROOT
    from orchestrator import line_coverage, test_probe

    groups = [g for g in test_inventory()["groups"] if g["toggle"]]
    if not groups:
        print("Nothing to measure by platform: no test group with a command of its own was found (.NET, Python, Android or JavaScript).")
        return 0
    probes = test_probe.read_cache(PROJECT_CONFIG.runtime_dir)
    blocked = {gid for gid, r in probes.items() if r.get("status") == "needs-setup"}
    result = line_coverage.measure(groups, ROOT, blocked=blocked, log=lambda line: print(line, flush=True))
    line_coverage.write_cache(PROJECT_CONFIG.runtime_dir, result)
    if result["files"]:
        print(f"Saved line coverage for {len(result['files'])} files. The Tests page now shows it by platform.")
    else:
        print("No lines could be measured. The reasons are above, and the Tests page shows them for each group.")
    return len(result["files"])


def measure_coverage() -> int:
    """Per-platform line coverage only (the `measure-coverage` command)."""
    _measure_platforms()
    return 0


def run_suite(name: str) -> int:
    from dev_console import ROOT, PROJECT_CONFIG, discover_test_suites, test_command_for_suite

    suite = next((s for s in discover_test_suites(ROOT, PROJECT_CONFIG.test_target) if s["name"] == name), None)
    if not suite:
        print(f"No test suite named '{name}'.")
        return 1
    if suite.get("language", "swift") == "swift":
        target = PROJECT_CONFIG.test_target or ""
        flag = f"-only-testing:{target}/{name}" if target else f"-only-testing:{name}"
        return run_script("manual_run.py", ["test", "--test-only", flag])
    return run_script("manual_run.py", ["test", "--test-command", test_command_for_suite(suite, PROJECT_CONFIG)])


def run_plan(name: str) -> int:
    from dev_console import ROOT, PROJECT_CONFIG
    from common import get_test_plan_flags

    plan = ROOT / (PROJECT_CONFIG.test_target or "") / "TestPlans" / f"{name}.xctestplan"
    if not plan.is_file():
        print(f"No test plan named '{name}'.")
        return 1
    return run_script("manual_run.py", ["test", "--test-only", get_test_plan_flags(plan)])


def coverage() -> int:
    """The Tests page's one coverage button: line coverage by platform (.NET, Python, Gradle and JavaScript test groups), then the
    project's overall measurement, which is skipped when it would only run the same tests under coverage again."""
    from dev_console import PROJECT_CONFIG, project_uses_xcode, run_calculate_coverage
    from orchestrator import coverage as coverage_tools

    measured_files = _measure_platforms()
    uses_xcode = project_uses_xcode()
    tool = None if uses_xcode else coverage_tools.chosen_tool(PROJECT_CONFIG.root, PROJECT_CONFIG.test_command)
    # The per-platform run already measured these tests (Python, JavaScript, Gradle, .NET). The overall step would run them
    # again, and fails for a package or module that isn't at the project root. Go, Rust and Swift packages aren't measured per
    # platform, and an Xcode project's headline figure is the overall one, so those still get it.
    if measured_files and not uses_xcode and tool in (None, "python", "javascript"):
        print("The overall figure comes from the per-platform run above (those tests were measured directly).")
        return 0
    overall = run_calculate_coverage([], [], interactive=False)
    return 0 if overall is not None or measured_files else 1



# --------------------------------------------------------------------------- CLI


def fix_part(path: Path) -> int:
    """A failed final verification is fixed by a new part (never a builder run on the job itself): what failed becomes
    the part's problem and its "done when", and it is planned like any ready part."""
    from orchestrator import living_spec
    job = read_json(path)
    record = job.get("outcome_verification") if isinstance(job.get("outcome_verification"), dict) else {}
    from orchestrator import oversight
    last = oversight.last_checkpoint(job)
    if record.get("result") != "failed" and last and oversight.needs_person(job) and last.get("decision") == "correct_implementation":
        return fix_part_from_checkpoint(path, job, last)
    if record.get("result") != "failed":
        print("Final verification hasn't failed: there's nothing to fix.")
        return 1
    review = record.get("review") if isinstance(record.get("review"), dict) else {}
    problems, criteria = [], []
    if not record.get("build_ok"):
        problems.append("The combined code doesn't build.")
        criteria.append("The combined code builds.")
    elif not record.get("test_ok"):
        problems.append("The project's tests fail on the combined code.")
        criteria.append("The project's full test suite passes on the combined code.")
    if record.get("error"):
        problems.append(str(record["error"])[:600])
    if review.get("feedback"):
        problems.append(str(review["feedback"])[:1500])
    criteria += [str(c).lstrip("-* ").split(":", 1)[0].strip() or str(c) for c in review.get("unmet_criteria") or []]
    runtime = path.parent.parent if path.parent.name == "jobs" else path.parent.parent.parent
    if kind := living_spec.nonproduction_kind(runtime, job):  # a fix part is production work: never under a mockup or tests job
        print(f"Can't make a part to fix it: this is a {kind} job, or part of one, so a fix may not change the product. "
              "Make a separate job for it.")
        return 1
    part_id = living_spec.add_fix_part(runtime, job, "Make the combined result pass final verification",
                                       "\n\n".join(problems) or "Final verification failed.", criteria)
    write_json(path, job)
    print(f"Made part {part_id} to fix it; its plan is made automatically.")
    return 0


def quality_accept(path: Path, ids: list[str], reason: str) -> int:
    """A person accepts quality-gate findings (quality_gate.py), by default the ones blocking the job. Same record as the
    job page's endpoint: the job's next run no longer counts them."""
    job = read_json(path)
    chosen = quality_gate.accept(job, reason, now_iso(), ids, root=ROOT)
    if not chosen:
        print("Nothing to accept: the quality gate isn't blocking this job.")
        return 1
    write_json(path, job)
    print(f"Accepted {len(chosen)} quality finding(s). Run the job again to continue from the quality gate.")
    return 0


def answer_quality_hold(path: Path, job: dict[str, Any], question: str, text: str) -> int:
    """An answer to the quality gate's hold. "revert ..." asks the builder to undo what blocked it (a re-plan with that
    feedback); anything else accepts it, with the answer as the justification, and carries on from the gate."""
    record_clarification(job, question, text)
    from orchestrator import living_spec
    living_spec.record_user_intent_amendment(job, kind="clarification", summary=text)
    job.pop("clarification_asker", None)
    if quality_gate.rejects(text):
        job.pop("quality_hold", None)
        write_json(path, job)
        print("Answer recorded. Re-planning to undo what the quality gate stopped...\n")
        code = run_script("new_job.py", [replan_type(job), "--no-dispatch", "--update", str(path),
                                         "--feedback", f"### QUALITY GATE ###\nUndo these changes: {question}\n{text}"])
        return _maybe_auto_schedule_yolo(path) if code == 0 else code
    if not quality_gate.accept(job, text, now_iso(), root=ROOT):
        print("Give a reason for accepting the current quality findings.")
        return 1
    job["status"] = "executing"
    job.pop("human_clarification_question", None)
    write_json(path, job)
    print("Accepted. Carrying on from the quality gate...\n")
    return run_script("worker_run.py", [str(path), "--resume"])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="action", required=True)
    for name, help_text in [("merge", "Merge the job's PR, clean up its branch and archive it"),
                            ("approve", "Accept architect suggestions, approve a design, or approve a plan"),
                            ("complete", "Archive a reviewed job that has no PR to merge"),
                            ("fix-part", "Make a part that fixes what the job's final verification found"),
                            ("replan-from-review", "Re-plan a job whose review found the approach itself wrong")]:
        sub.add_parser(name, help=help_text).add_argument("job_file")
    for name, help_text in [("discard", "Revert the job's AI changes, delete its AI branch and archive it"),
                            ("delete", "Delete a job, optionally keeping code changes and branch")]:
        p = sub.add_parser(name, help=help_text)
        p.add_argument("job_file")
        p.add_argument("--keep-changes", action="store_true", help="Keep code changes instead of reverting")
    answer_p = sub.add_parser("answer", help="Answer the planner's clarification question and re-plan")
    answer_p.add_argument("job_file")
    answer_p.add_argument("--answer", required=True)
    replay_p = sub.add_parser("replay-candidate", help="Check the job's set-aside re-plan against today's rules (no AI call, changes nothing)")
    replay_p.add_argument("job_file")
    prereq_p = sub.add_parser("confirm-prerequisite", help="Confirm an external prerequisite and resume the workflow")
    prereq_p.add_argument("job_file")
    prereq_p.add_argument("--id", default="", help="Optional specific prerequisite ID")
    look_p = sub.add_parser("check-resource", help="Look for something the job is missing, without changing anything else")
    look_p.add_argument("job_file")
    look_p.add_argument("--id", required=True)
    look_p.add_argument("--ask", choices=["availability", "need"], default="availability")
    revise_p = sub.add_parser("revise", help="Re-plan a job with requested changes")
    revise_p.add_argument("job_file")
    revision_input = revise_p.add_mutually_exclusive_group(required=True)
    revision_input.add_argument("--change")
    revision_input.add_argument("--brief-file", type=Path)
    revise_p.add_argument("--where", default="")
    revise_p.add_argument("--done-when", default="")
    revise_p.add_argument("--corrective", action="store_true")
    step_p = sub.add_parser("add-task", help="Add a step to a job's plan, in your own words, without starting anything")
    step_p.add_argument("job_file")
    step_p.add_argument("--request", required=True)
    step_p.add_argument("--anyway", action="store_true", help="Add it even if it looks like separate work")
    refine_p = sub.add_parser("refine", help="Refine a working preview from user experience feedback")
    refine_p.add_argument("job_file")
    refine_p.add_argument("--feedback", required=True)
    tests_p = sub.add_parser("tests", help="List test suites, test plans and the last coverage result")
    tests_p.add_argument("--json", action="store_true")
    probe_p = sub.add_parser("probe", help="Ask the test frameworks what their tests are and whether they can run here")
    probe_p.add_argument("--group", action="append", help="Only this group (repeat for several)")
    sub.add_parser("measure-coverage", help="Run the .NET and Python test groups under a coverage tool, per file")
    sub.add_parser("run-suite", help="Run one test suite").add_argument("name")
    sub.add_parser("run-plan", help="Run one test plan").add_argument("name")
    sub.add_parser("coverage", help="Measure code coverage")
    sub.add_parser("scaffold-canary", help="Generate sample Swift Testing canary suite")
    sub.add_parser("add-framework", help="Install or add a test framework from the Tests page").add_argument("key")
    quality_p = sub.add_parser("quality-accept", help="Accept quality-gate findings for the evaluated commit")
    quality_p.add_argument("--reason", required=True)
    quality_p.add_argument("job_file")
    quality_p.add_argument("ids", nargs="*", help="Finding ids (default: the ones blocking the job)")
    args = parser.parse_args(argv)

    if args.action == "tests":
        inventory = test_inventory()
        if args.json:
            print(json.dumps(inventory))
        else:
            for s in inventory["suites"]:
                print(f"{s['name']:40} {s['tests']:4} tests  {s['path']}")
            for p in inventory["plans"]:
                name = p if isinstance(p, str) else p.get("name", "")
                print(f"plan: {name}")
        return 0
    if args.action == "measure-coverage":
        return measure_coverage()
    if args.action == "probe":
        return probe_groups(args.group)
    if args.action == "run-suite":
        return run_suite(args.name)
    if args.action == "run-plan":
        return run_plan(args.name)
    if args.action == "coverage":
        return coverage()
    if args.action == "scaffold-canary":
        return scaffold_canary()
    if args.action == "add-framework":
        return add_framework(args.key)

    path = Path(args.job_file).resolve()
    if not path.is_file():
        print(f"Job not found: {path}")
        return 1
    if args.action in CONTROLLED_ACTIONS:
        # These change a job that a run may be working on: they take its controlling-run lease first and are refused,
        # changing nothing, while another run controls it (discarding is allowed: that is how a stuck job is cleared away).
        from orchestrator import controller_lease
        with controller_lease.controlling(path, say=lambda text: print(f"\n{text}", flush=True)) as held:
            return _job_action(args, path) if held else 2
    return _job_action(args, path)


CONTROLLED_ACTIONS = {"merge", "approve", "complete", "fix-part", "replan-from-review", "quality-accept", "revise", "refine",
                      "confirm-prerequisite", "answer", "check-resource", "add-task"}


def _job_action(args: argparse.Namespace, path: Path) -> int:
    if args.action == "merge":
        return merge(path)
    if args.action == "approve":
        return approve(path)
    if args.action == "complete":
        return complete(path)
    if args.action == "fix-part":
        return fix_part(path)
    if args.action == "replan-from-review":
        return replan_from_review(path)
    if args.action == "quality-accept":
        return quality_accept(path, args.ids, args.reason)
    if args.action in ("discard", "delete"):
        return discard(path, keep_changes=bool(getattr(args, "keep_changes", False)))
    if args.action == "revise":
        if args.corrective:
            from orchestrator import architect_recovery
            job = read_json(path)
            if architect_recovery.renew_allowance(job):
                write_json(path, job)
        return revise(path, (args.change or "").strip(), args.where.strip(), args.done_when.strip(),
                      brief_file=args.brief_file, corrective=args.corrective)
    if args.action == "add-task":
        return add_task(path, args.request.strip(), args.anyway)
    if args.action == "refine":
        return refine(path, args.feedback.strip())
    if args.action == "confirm-prerequisite":
        return confirm_prerequisite(path, (args.id or "").strip())
    if args.action == "check-resource":
        return check_resource(path, args.id.strip(), args.ask)
    if args.action == "replay-candidate":
        return replay_candidate(path)
    return answer(path, args.answer.strip())


if __name__ == "__main__":
    raise SystemExit(main())
