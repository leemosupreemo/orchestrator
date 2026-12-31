#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import time
import os
import re
import shlex
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any

from common import ROOT, OUTPUT_DIR, PROMPTS_DIR, now_iso, read_json, write_json, write_text, run_shell, print_phase, StatusBar, analyze_debug_loop_convergence, get_job_test_summary, can_attempt_correction, start_correction_attempt
from llm import run_llm, extract_json_block, extract_json_object
from model_router import ModelRole
from reference_artifacts import reference_context
from cloud_logs import CloudLogsError, is_log_ref, resolve_log_ref

SCRIPTS_DIR = Path(__file__).resolve().parent

MAX_LOG_SOURCE_PATH_CHARS = 512
MAX_LOG_LINE_CHARS = 2_000
MAX_LOG_ENTRY_CHARS = 15_000
MAX_RUNTIME_LOG_CHARS = 100_000


from orchestrator import run_result
from orchestrator.scope_check import INTERNAL_TOOL_PREFIXES, is_internal_tool_path as _is_internal_path


def build_iteration_ledger(job: dict[str, Any]) -> dict[str, Any]:
    """Compact structured memory of prior iterations so fix loops and fallback models never re-explore dead ends."""
    history = [h for h in (job.get("debug_history") or []) if isinstance(h, dict)]
    attempts = []
    ruled_out: list[str] = []
    for entry in history[-8:]:
        result = entry.get("result")
        failed = isinstance(result, dict) and (not result.get("build_ok", True) or not result.get("tests_ok", True))
        hyp = str(entry.get("hypothesis") or "").strip()
        if failed and hyp and hyp not in ruled_out:
            ruled_out.append(hyp)
        attempts.append({
            "iteration": entry.get("iteration"),
            "model": entry.get("model"),
            "action": entry.get("action"),
            "hypothesis": hyp,
            "result": result,
        })
    changed_files = sorted(
        f for f in set([*(job.get("ai_modified_files") or []), *(job.get("ai_untracked_files") or [])])
        if isinstance(f, str) and f.strip() and not _is_internal_path(f)
    )[:40]
    failures = []
    tv = job.get("test_validation") if isinstance(job.get("test_validation"), dict) else {}
    for item in (tv.get("failures") or [])[:15]:
        if isinstance(item, dict) and item.get("test"):
            msg = str(item.get("message") or "").strip().splitlines()[0][:160] if item.get("message") else ""
            failures.append(f"{item['test']}: {msg}" if msg else str(item["test"]))
    return {
        "iteration": int(job.get("iteration") or 0),
        "attempts": attempts,
        "ruled_out_hypotheses": ruled_out,
        "changed_files": changed_files,
        "failing_tests": failures,
    }


def format_iteration_ledger(job: dict[str, Any]) -> str:
    """Human/LLM-readable Iteration Ledger injected into debug prompts before raw history."""
    ledger = build_iteration_ledger(job)
    if not ledger["attempts"] and not ledger["failing_tests"] and not ledger["changed_files"]:
        return "No prior debug iterations."
    lines = ["### Iteration Ledger (Do NOT repeat ruled-out hypotheses)"]
    if ledger["failing_tests"]:
        lines.append("Failing tests:")
        for ft in ledger["failing_tests"]:
            lines.append(f"- {ft}")
    if ledger["changed_files"]:
        lines.append("Files already modified in this job: " + ", ".join(ledger["changed_files"][:20]))
    if ledger["ruled_out_hypotheses"]:
        lines.append("Ruled-out hypotheses (already tried and still failed):")
        for h in ledger["ruled_out_hypotheses"]:
            lines.append(f"- {h}")
    if ledger["attempts"]:
        lines.append("Recent attempts:")
        lines.append(json.dumps(ledger["attempts"], indent=2))
    return "\n".join(lines)


def split_log_sources(logs_path: str) -> list[str]:
    """Split comma-separated log paths without exploding pasted raw log text."""
    raw_log_markers = [
        "\n",
        "com.apple.dt.ActivityLogSectionAttachment",
        "ENAMETOOLONG",
        "Traceback (most recent call last)",
    ]
    if any(marker in logs_path for marker in raw_log_markers):
        return [logs_path]
    return [part.strip() for part in logs_path.split(",") if part.strip()]


def looks_like_path(text: str) -> bool:
    if not text or len(text) > MAX_LOG_SOURCE_PATH_CHARS or "\n" in text or "\0" in text:
        return False
    if "com.apple.dt." in text or "{" in text or "}" in text:
        return False
    return True


def sanitize_runtime_log(text: str) -> str:
    dropped_activity_lines = 0
    dropped_tool_path_lines = 0
    sanitized_lines: list[str] = []

    for line in text.splitlines():
        if line.startswith("Error stating path ") and (
            "ENAMETOOLONG" in line or "com.apple.dt." in line or len(line) > MAX_LOG_LINE_CHARS
        ):
            dropped_tool_path_lines += 1
            continue

        if "com.apple.dt.ActivityLogSectionAttachment.TaskMetrics" in line:
            dropped_activity_lines += 1
            continue

        if re.match(r'^\d+"(?:Target|com\.apple\.dt\.)', line):
            dropped_activity_lines += 1
            continue

        if len(line) > MAX_LOG_LINE_CHARS:
            head = line[:1_200]
            tail = line[-400:]
            line = f"{head}\n...[truncated long log line: {len(line)} chars]...\n{tail}"

        sanitized_lines.append(line)

    notes = []
    if dropped_activity_lines:
        notes.append(f"[debug_job] Omitted {dropped_activity_lines} serialized Xcode activity-log line(s).")
    if dropped_tool_path_lines:
        notes.append(f"[debug_job] Omitted {dropped_tool_path_lines} tool path-stat error line(s) caused by serialized logs.")

    sanitized = "\n".join(notes + sanitized_lines)
    if len(sanitized) > MAX_LOG_ENTRY_CHARS:
        head_size = int(MAX_LOG_ENTRY_CHARS * 0.2)
        tail_size = int(MAX_LOG_ENTRY_CHARS * 0.8)
        omitted = len(sanitized) - (head_size + tail_size)
        sanitized = (
            sanitized[:head_size]
            + f"\n...[debug_job truncated {omitted} chars]...\n"
            + sanitized[-tail_size:]
        )
    return sanitized


_SENSITIVE_LOG_PATTERNS = [
    (re.compile(r"(Authorization\s*:\s*Bearer\s+)[^\s\"']+", re.IGNORECASE), r"\1[REDACTED]"),
    (re.compile(r"\b(Bearer\s+)[A-Za-z0-9._\-]{12,}", re.IGNORECASE), r"\1[REDACTED]"),
    (re.compile(r"((?:SENTRY_LOGS_TOKEN|SENTRY_AUTH_TOKEN|API_KEY|ACCESS_TOKEN|SECRET_KEY|PASSWORD)\s*[=:]\s*)[^\s\"']+", re.IGNORECASE), r"\1[REDACTED]"),
    (re.compile(r"\b(?:sntryu|sntrys|ghp|gho|github_pat|sk-ant|sk)-[A-Za-z0-9_\-]{10,}\b"), "[REDACTED_TOKEN]"),
]


def redact_sensitive_log_text(content: str) -> str:
    text = content
    for pattern, repl in _SENSITIVE_LOG_PATTERNS:
        text = pattern.sub(repl, text)
    return text


def append_runtime_log(current: str, header: str, content: str) -> str:
    cleaned = redact_sensitive_log_text(content).strip()
    if not cleaned:
        return current

    entry = f"{header}\n{cleaned}\n"
    if len(entry) > MAX_LOG_ENTRY_CHARS:
        entry = (
            entry[: MAX_LOG_ENTRY_CHARS // 2]
            + f"\n...[debug_job truncated large log: {len(entry) - MAX_LOG_ENTRY_CHARS} chars omitted]...\n"
            + entry[-MAX_LOG_ENTRY_CHARS // 2 :]
        )

    combined = current + entry
    if len(combined) > MAX_RUNTIME_LOG_CHARS:
        overflow = len(combined) - MAX_RUNTIME_LOG_CHARS
        head_size = MAX_RUNTIME_LOG_CHARS // 4
        tail_size = MAX_RUNTIME_LOG_CHARS - head_size
        return (
            combined[:head_size]
            + f"\n...[debug_job truncated older runtime log context: {overflow} chars omitted]...\n"
            + combined[-tail_size:]
        )
    return combined


def describe_log_source(source: str) -> str:
    if looks_like_path(source):
        return source
    return f"inline runtime log ({len(source)} chars)"


def run_debug_iteration(
    job_path: Path,
    logs: str | None = None,
    feedback: str | None = None,
    max_iterations: int | None = None,
    manual: bool = False,
) -> None:
    job = read_json(job_path)

    from orchestrator.job_scope import NONPRODUCTION_TYPES
    if job.get("type") in NONPRODUCTION_TYPES:
        # Design and Tests jobs have no debug loop: the builder rewrites its own files, and is told which of its tests failed and why
        # (and anything the person said), so a separate diagnosis step would only repeat what it reads for itself.
        if feedback:
            job["debug_feedback"] = feedback
        write_json(job_path, job)
        print_phase("implementation", subtext="rewriting the failing tests" if job.get("output_scope") == "tests-only" else "revising")
        run_implement(job, job_path)
        return
    
    # 1. State Machine Initialization
    if job.get("status") != "debugging":
        job["status"] = "debugging"
        job["debug_phase"] = "propose"
        job["iteration"] = 0
        job["debug_history"] = []
        job.pop("debug_convergence_reset_at", None)
        job.pop("debug_pause_reason", None)
        if "max_iterations" not in job:
            job["max_iterations"] = 8

    # 2. Handle Iteration Overrides & Explicit Human Resume/Steer
    human_steered = bool(manual or feedback or logs or max_iterations is not None)
    was_paused = job.get("debug_phase") == "paused"
    if max_iterations is not None:
        job["max_iterations"] = max_iterations
    if was_paused:
        job["debug_phase"] = "propose"
    if human_steered and (manual or was_paused or feedback or logs):
        # An explicit Run fix (whether or not the job had been called paused yet) or new human guidance starts a fresh convergence window
        # instead of immediately deadlocking on prior pre-guidance history.
        job["debug_convergence_reset_at"] = len(job.get("debug_history") or [])
        job.pop("debug_pause_reason", None)
    if was_paused or max_iterations is not None or (human_steered and (manual or feedback or logs)):
        write_json(job_path, job)

    # 3. Check for Intelligent Convergence / Loop Termination
    test_summary = get_job_test_summary(job)
    convergence = analyze_debug_loop_convergence(job, test_summary)
    safety_ceiling = max_iterations if max_iterations is not None else 30

    if not human_steered:
        cb = job.get("correction_budget") if isinstance(job.get("correction_budget"), dict) else {}
        if not isinstance(cb.get("active_attempt"), dict):
            can_dbg, dbg_why = can_attempt_correction(job, kind="debug")
            if not can_dbg:
                reason = f"Shared corrective budget exhausted: {dbg_why}"
                print(f"\n⚠️  {reason}", flush=True)
                job["status"] = "human-needed"
                job["debug_phase"] = "paused"
                job["debug_pause_reason"] = reason
                job["last_error"] = reason
                write_json(job_path, job)
                return
        # Participates in active_attempt if already authorized, or starts one logical attempt once.
        start_correction_attempt(job, kind="debug", failing_tests=list(test_summary.get("failing_tests") or []))
        write_json(job_path, job)

    if not (manual or human_steered and was_paused) and (convergence["is_stuck"] or (job["iteration"] >= safety_ceiling and convergence["health"] != "converging")):
        if convergence["is_stuck"]:
            reason = f"Loop/Stall detected: {convergence['description']}"
            if convergence.get("rabbit_hole_kind"):
                job["rabbit_hole_kind"] = convergence["rabbit_hole_kind"]
        else:
            reason = f"Automated repair paused after {job['iteration']} attempts without passing all tests."

        print(f"\n\033[1;93m!!! {reason} Pausing for human review.\033[0m")
        job["status"] = "debugging"
        job["debug_phase"] = "paused"
        job["debug_pause_reason"] = reason
        try:
            from orchestrator import experience_loop
            experience_loop.record_failure_lesson(
                ROOT, job,
                kind=convergence.get("rabbit_hole_kind") or "debug_stall",
                reason=reason, now_iso=now_iso(),
            )
        except Exception:
            pass
        write_json(job_path, job)
        
        # Send failure notification
        try:
            run_shell(f'{shlex.quote(sys.executable)} {shlex.quote(str(SCRIPTS_DIR / "notify.py"))} "Job Paused: {reason}" "Issue #{job.get("issue_number", "")} reached pause condition.\nReason: {reason}\nTitle: {job.get("title", "")}" "{job.get("job_id", "")}"', cwd=ROOT, check=False)
        except:
            pass
        return

    if isinstance(job.get("blocker"), dict):
        from orchestrator import dependencies
        if not (feedback or logs) and (held := dependencies.held(job, ROOT, by_person=True)):  # it needs more than what stopped it
            print(f"\n⏸ {held}", flush=True)
            job["status"] = "human-needed"
            write_json(job_path, job)
            return
        job["last_blocker"] = job.pop("blocker")
        write_json(job_path, job)

    if os.environ.get("ORCHESTRATOR_SKIP_TOOL_PREFLIGHT") != "1" and job.get("type") not in ("design", "feature-design", "bug-investigate"):
        try:
            cfg_path = ROOT / ".orchestrator" / "project.json"
            if cfg_path.is_file():
                from orchestrator import blockers as _blockers, build_tools as _build_tools, machine_fit as _machine_fit, manifest_deps as _manifest_deps
                cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
                if isinstance(cfg, dict):
                    missing_tool = _machine_fit.blocker_here(job, OUTPUT_DIR.parent.parent) or _blockers.missing_tool_blocker(_build_tools.missing_project_tools(cfg))
                    if not missing_tool:
                        unhydrated = _manifest_deps.unhydrated_manifests(ROOT, cfg)
                        if unhydrated:
                            names = ", ".join(m["name"] for m in unhydrated)
                            missing_tool = {
                                "kind": "tool",
                                "scope": "project",
                                "key": unhydrated[0]["tool"],
                                "title": "Project packages aren't installed yet",
                                "detail": f"Found lockfiles without local packages installed ({names}). Click Set up environment to install them.",
                            }
                    if missing_tool:
                        from worker_run import switch_computers
                        if not switch_computers(job, missing_tool):
                            print(f"\n⚠️ {missing_tool['title']}. {missing_tool['detail']} Stopping before calling the AI so you can set it up.")
                        _blockers.record(job, missing_tool)
                        job["status"] = "human-needed"
                        job["last_error"] = f"{missing_tool['title']}. {missing_tool['detail']}"
                        job["updated_at"] = now_iso()
                        write_json(job_path, job)
                        return
        except Exception:
            pass

    from orchestrator import dependencies
    dependencies.supply(job, ROOT, OUTPUT_DIR.parent)
    # A fix can't supply it, so no attempt is spent finding that out again. New words or logs from the person are worth one.
    if not (feedback or logs) and (still_missing := dependencies.stopped(job, ROOT)):
        print(f"\n⏸ {still_missing}", flush=True)
        job.update(status="human-needed", last_error=still_missing, stopped_for_resource=True, updated_at=now_iso())
        write_json(job_path, job)
        return

    job["iteration"] += 1
    iteration = job["iteration"]
    owns_worker_pid = job.get("worker_pid") != os.getpid()
    if owns_worker_pid:
        job["worker_pid"] = os.getpid()
        job["worker_host"] = socket.gethostname()
        write_json(job_path, job)

    try:
        # 3. Print Iteration Header
        print("\n" + "="*80)
        print(f"\033[1;93m🔄 DEBUG ITERATION #{iteration}\033[0m")
        print("="*80 + "\n")

        print_phase("debug_loop", subtext=f"Iteration {iteration} (Phase: {job['debug_phase']})")

        # 3. Handle Phases
        if job["debug_phase"] == "propose":
            run_propose(job, job_path, logs, feedback)
        elif job["debug_phase"] == "implement":
            run_implement(job, job_path)
        elif job["debug_phase"] == "verify":
            run_verify(job, job_path)
    finally:
        if owns_worker_pid:
            try:
                if job_path.is_file():
                    latest = read_json(job_path)
                    if latest.get("worker_pid") == os.getpid():
                        latest["worker_pid"] = None
                        write_json(job_path, latest)
            except Exception:
                pass

def run_propose(job: dict, job_path: Path, logs_path: str | None, feedback: str | None) -> None:
    print_phase("investigation", subtext="ingesting logs & brief")
    
    # Prepare artifacts directory
    iter_dir = OUTPUT_DIR / job["job_id"] / f"iter_{job['iteration']}"
    iter_dir.mkdir(parents=True, exist_ok=True)

    # Build prompt
    prompt_template = (PROMPTS_DIR / "debug_agent.md").read_text(encoding="utf-8")
    from orchestrator import prd
    from orchestrator import reuse_brief
    prompt_template = f"{prompt_template}\n{prd.context_block(ROOT, 'builder')}{reuse_brief.simplicity_block('debug', job)}"
    try:  # what already failed or was fixed here, for the files and tests in play
        from orchestrator import experience_loop
        failing = [t for h in (job.get("correction_budget") or {}).get("history") or [] if isinstance(h, dict) for t in h.get("failing_tests") or []]
        prompt_template += experience_loop.relevant_lessons_block(
            ROOT, files=list(job.get("touched_files") or (job.get("plan") or {}).get("likely_files") or []),
            query=" ".join([str(job.get("title") or ""), *failing]), role="debugger")
    except Exception:
        pass
    
    # Ingest context
    brief_file = OUTPUT_DIR / job["job_id"] / "brief.md"
    brief = brief_file.read_text(encoding="utf-8") if brief_file.exists() else "No brief available"
    brief += reference_context(job)
    # The fix loop's goal is the job's criteria, not green tests: a requirement added after the brief (feedback) must stay in view.
    from orchestrator import acceptance, living_spec
    intent_block = living_spec.intent_comparison_block(job=job)
    if intent_block:
        brief += "\n" + intent_block
    from common import preserve_intent_context
    intent_anchor = str(job.get("preserved_intent_context") or preserve_intent_context(job) or "").strip()
    refinement_ctx = str(job.get("refinement_context") or "").strip()
    if intent_anchor and "Original request:" not in brief and intent_anchor not in refinement_ctx:
        brief += "\n\n## Original Intent & Acceptance Criteria\n" + intent_anchor
    brief += "\n" + acceptance.block(job)
    
    prev_impl = ""
    builder_summary = OUTPUT_DIR / job["job_id"] / "builder_summary.md"
    if builder_summary.exists():
        prev_impl = builder_summary.read_text(encoding="utf-8")
    runtime_logs = ""
    
    # 1. Build & Test Auto-Discovery
    auto_logs = []
    job_out_dir = OUTPUT_DIR / job["job_id"]
    
    # Only include build log if it contains actual build failure output (skip "** BUILD SUCCEEDED **" marker)
    build_log = job_out_dir / "build.log"
    if build_log.exists():
        try:
            b_text = build_log.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            b_text = ""
        if b_text and not b_text.startswith("** BUILD SUCCEEDED"):
            auto_logs.append(str(build_log))
        
    # Always include test log
    test_log = job_out_dir / "test.log"
    if test_log.exists():
        auto_logs.append(str(test_log))
        
    # Include xcresult summary if available
    test_results = job_out_dir / "test_results.txt"
    if test_results.exists():
        auto_logs.append(str(test_results))

    # 2. User-Linked Manual Logs
    manual_paths = job.get("last_manual_log_paths", [])
    if manual_paths:
        print(f"      - Including {len(manual_paths)} manually linked log(s)...")
        auto_logs.extend(manual_paths)

    # Combine all discovered logs into logs_path string
    if auto_logs:
        discovered_str = ",".join(auto_logs)
        if logs_path:
            logs_path += f",{discovered_str}"
        else:
            logs_path = discovered_str

    if logs_path:
        # Split and deduplicate
        raw_list = split_log_sources(logs_path)
        seen = set()
        log_list = []
        for l in raw_list:
            if l not in seen:
                log_list.append(l)
                seen.add(l)

        # Sort logs by name (which contains YYYYMMDD-HHMMSS) to ensure chronological order
        # Newest first
        log_list.sort(reverse=True)

        print(f"\n      - Ingesting {len(log_list)} log(s) (newest first) for debugging proposal...")
        for i, lp in enumerate(log_list):
            label = "MOST RECENT" if i == 0 else f"HISTORICAL ({i})"
            source_description = describe_log_source(lp)
            print(f"        [link] {source_description} -> {label}")

            section_header = f"\n=== LOG SOURCE: {source_description} [{label}] ===\n"

            raw_ref = lp
            if is_log_ref(lp):
                # `cloud:latest` / `cloud:<session>`: pull fresh device logs each iteration, preferring matching build/version/device.
                try:
                    lp = resolve_log_ref(
                        lp,
                        build=str(job.get("build_number") or job.get("delivery_build") or "") or None,
                        version=str(job.get("app_version") or "") or None,
                        device=str(job.get("device") or "") or None,
                    )
                    print(f"        [cloud] pulled -> {lp}")
                    used_sources = job.setdefault("debug_log_sources", [])
                    if isinstance(used_sources, list):
                        used_sources.append({"ref": raw_ref, "resolved": lp, "at": int(time.time())})
                        job["debug_log_sources"] = used_sources[-20:]
                except CloudLogsError as exc:
                    print(f"        [skip] cloud logs unavailable: {exc}")
                    continue
            elif not looks_like_path(lp):
                runtime_logs = append_runtime_log(runtime_logs, section_header, lp)
                continue

            p = ROOT / lp if not Path(lp).is_absolute() else Path(lp)

            if p.is_dir():
                runtime_logs += section_header
                for lf in sorted(list(p.glob("*.log"))):
                    log_text = lf.read_text(encoding="utf-8", errors="replace")
                    runtime_logs = append_runtime_log(runtime_logs, f"\n[{lf.name}]:\n", log_text)
            elif p.exists():
                log_text = p.read_text(encoding="utf-8", errors="replace")
                runtime_logs = append_runtime_log(runtime_logs, section_header, log_text)
            else:
                print(f"        [skip] log path not found: {lp}")

    ledger = build_iteration_ledger(job)
    job["iteration_ledger"] = ledger
    full_prompt = prompt_template.replace("{{brief}}", brief)
    full_prompt = full_prompt.replace("{{previous_implementation}}", prev_impl)
    full_prompt = full_prompt.replace("{{debug_history}}", format_iteration_ledger(job))
    full_prompt = full_prompt.replace("{{runtime_logs}}", runtime_logs)
    combined_feedback = str(feedback or job.get("debug_feedback") or "").strip()
    if refinement_ctx and refinement_ctx not in combined_feedback:
        combined_feedback = f"{combined_feedback}\n\n{refinement_ctx}".strip() if combined_feedback else refinement_ctx
    full_prompt = full_prompt.replace("{{human_feedback}}", combined_feedback or "None")

    from run_build_and_tests import passed_note
    full_prompt += passed_note(job)
    write_text(iter_dir / "prompt.md", full_prompt)

    # Call LLM
    print_phase("agent_thinking", subtext="proposing debug fix")
    try:
        repair_started = time.monotonic()
        from model_router import SIMPLE, COMPLEX, profile_job
        from orchestrator import design_system as _ds
        _dbg_prof = profile_job(job.get("type", "bug"), job.get("raw_input", "") or feedback or "")
        _dbg_ui = _ds.is_ui_job(ROOT, job=job)
        _dbg_comp = "small" if _dbg_prof.complexity == SIMPLE else "high" if _dbg_prof.complexity == COMPLEX else None
        from orchestrator import task_profile
        asks = task_profile.job_needs(job)
        from orchestrator import step_up
        where = str((job.get("build_failures") or {}).get("key") or "")
        thinker = step_up.diagnoser(job, int(where) if where.isdigit() else None)
        print(f"      - {thinker} works out the fix.", flush=True)
        raw_output, actual_model, session_id = run_llm(
            thinker, 
            full_prompt, 
            cwd=ROOT, 
            timeout=1200, 
            allowed_models=job.get("allowed_models"),
            role=ModelRole.DEBUGGER,
            job_type=job.get("type"),
            job_id=job.get("job_id"),
            is_ui=_dbg_ui,
            complexity=_dbg_comp,
            **({"also_needs": asks} if asks else {}),
        )
    except Exception as exc:
        # Don't burn an iteration when the model/tool couldn't even run (expired sign-in, quota, env blocker).
        # Record a structured blocker so the UI offers 1-click sign-in + auto-retry and the server auto-resumes.
        job["iteration"] = max(0, int(job.get("iteration") or 1) - 1)
        job["last_error"] = str(exc)
        job["updated_at"] = now_iso()
        from orchestrator import blockers
        if blocker := blockers.detect(f"{exc}\n{getattr(exc, 'stderr', '') or ''}"):
            blockers.record(job, blocker)
            job["status"] = "human-needed"
        write_json(job_path, job)
        raise

    from orchestrator import step_timings
    step_timings.record(OUTPUT_DIR.parent, job, "ai", time.monotonic() - repair_started, ok=True, model=actual_model,
                        attempt="repair", role="debugger")

    # Track session IDs in the job
    if "llm_sessions" not in job:
        job["llm_sessions"] = []
    job["llm_sessions"].append({"id": session_id, "model": actual_model})
    write_text(iter_dir / "llm_response.json", raw_output)

    try:
        json_output = extract_json_block(raw_output)
        
        # Print debug thoughts if present
        debug_thoughts = raw_output.replace(json_output, "").strip()
        debug_thoughts = re.sub(r"```(?:json|markdown)?", "", debug_thoughts).strip()
        if debug_thoughts:
            print(f"      - Debugger analysis: {debug_thoughts}")

        plan = extract_json_object(raw_output)
        job["debug_proposal"] = plan
        if isinstance(plan.get("targeted_tests"), list):
            job["targeted_tests"] = [str(t).strip() for t in plan["targeted_tests"] if str(t).strip()][:10]

        if str(plan.get("action") or "").strip().lower() == "ask_human":
            question = str(plan.get("clarification_question") or plan.get("summary") or plan.get("hypothesis") or "").strip()
            if question:
                job.setdefault("debug_history", []).append({
                    "iteration": job["iteration"],
                    "model": actual_model,
                    "hypothesis": plan.get("hypothesis"),
                    "action": "ask_human",
                    "result": {
                        "build_ok": False,
                        "tests_ok": False,
                        "aborted": True,
                        "notes": "Asked human for clarification",
                    },
                })
                job["status"] = "human-needed"
                job["human_clarification_question"] = question
                job["clarification_asker"] = "debugger"
                job["clarification_asked_at"] = now_iso()
                if os.environ.get("ORCHESTRATOR_RUN_ID"):
                    job["clarification_run_id"] = os.environ["ORCHESTRATOR_RUN_ID"]
                job["last_error"] = f"Debugger clarification needed: {question[:200]}"
                job["debug_phase"] = "paused"
                job["debug_pause_reason"] = "Waiting for your answer"
                job["updated_at"] = now_iso()
                write_json(job_path, job)
                print(f"\n\033[1;93m❓ Debugger needs your input:\033[0m {question}")
                try:
                    notify_body = f"Debugger needs your input on {job.get('title', '')}:\n{question}"
                    run_shell(
                        f'{shlex.quote(sys.executable)} {shlex.quote(str(SCRIPTS_DIR / "notify.py"))} '
                        f'{shlex.quote(run_result.NEEDS_ANSWER)} {shlex.quote(notify_body)} {shlex.quote(str(job.get("job_id") or ""))}',
                        cwd=ROOT,
                        check=False,
                    )
                except Exception:
                    pass
                return

        job["debug_phase"] = "implement"
        
        # Record iteration in history
        job.setdefault("debug_history", []).append({
            "iteration": job["iteration"],
            "model": actual_model,
            "hypothesis": plan.get("hypothesis"),
            "action": plan.get("action"),
            "result": "pending"
        })
        
        print(f"      - Proposal received: {plan.get('action')}")
        print(f"      - Hypothesis: {plan.get('hypothesis')}")

        # Check if hypothesis repeats previous attempts
        prev_hypotheses = [
            h.get("hypothesis", "").strip().lower() 
            for h in job.get("debug_history", [])[:-1] 
            if h.get("hypothesis")
        ]
        curr_hyp = (plan.get("hypothesis") or "").strip().lower()
        if curr_hyp and curr_hyp in prev_hypotheses:
            print(f"\n\033[1;93m⚠️  [Loop Notice] Debugger produced duplicate hypothesis already attempted in a previous iteration.\033[0m")
            print(f"\033[96m   👉 You may press Ctrl-C to abort and steer with [Q] Ask AI or supply guidance.\033[0m\n")
    except json.JSONDecodeError:
        print("!!! LLM response was not valid JSON. Check ai/logs.")
    
    job["updated_at"] = now_iso()
    write_json(job_path, job)
    
    # Move to implementation
    run_implement(job, job_path)

def _close_paused_attempt(job_path: Path) -> None:
    """A fix attempt whose run ended paused (a question, or a task not done) is no longer pending: record where it stopped,
    so the job's history doesn't show it as still running."""
    try:
        fresh = read_json(job_path)
    except Exception:
        return
    hist = fresh.get("debug_history")
    if fresh.get("status") == "human-needed" and isinstance(hist, list) and hist and isinstance(hist[-1], dict) \
            and hist[-1].get("result") == "pending":
        hist[-1]["result"] = {"build_ok": None, "tests_ok": None, "paused": True,
                              "notes": str(fresh.get("last_error") or "Paused for your answer")[:300]}
        fresh["updated_at"] = now_iso()
        write_json(job_path, fresh)


def run_implement(job: dict, job_path: Path) -> None:
    print(f"      - Implementing debug step...")
    try:
        run_shell(
            f'{shlex.quote(sys.executable)} {shlex.quote(str(SCRIPTS_DIR / "worker_run.py"))} {shlex.quote(str(job_path))}',
            cwd=ROOT,
            check=True,
            capture=False,
            env={"AI_DEBUG_CHILD": "1"},
        )
        _close_paused_attempt(job_path)
    except Exception as exc:
        # Don't leave a dangling `result: "pending"` entry when worker_run aborts early (e.g. DiskFullError / quota).
        try:
            fresh = read_json(job_path)
            hist = fresh.get("debug_history")
            if isinstance(hist, list) and hist and isinstance(hist[-1], dict) and hist[-1].get("result") == "pending":
                hist[-1]["result"] = {
                    "build_ok": False,
                    "tests_ok": False,
                    "aborted": True,
                    "notes": f"Implementation aborted before completing: {str(exc)[:200]}",
                }
                fresh["updated_at"] = now_iso()
                write_json(job_path, fresh)
        except Exception:
            pass
        if isinstance(exc, subprocess.CalledProcessError) and exc.returncode == 2:  # refused before it began: say why, not the command
            from worker_run import start_refusal
            if why := start_refusal(read_json(job_path)):
                raise RuntimeError(f"The fix didn't start: {why}") from exc
        raise

def run_verify(job: dict, job_path: Path) -> None:
    print(f"      - Verification complete. Result recorded.")

def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("job_file", help="Path to the job JSON file")
    parser.add_argument("--logs", help="Path to runtime logs file")
    parser.add_argument("--feedback", help="Human feedback for this iteration")
    parser.add_argument("--max-iterations", type=int)
    parser.add_argument("--manual", action="store_true", help="Explicit user-initiated fix run (resets paused loop gate)")
    args = parser.parse_args()

    from orchestrator import controller_lease  # a fix attempt controls the job while it runs, like a build does
    with controller_lease.controlling(Path(args.job_file)) as started:
        if started:
            run_debug_iteration(Path(args.job_file), args.logs, args.feedback, max_iterations=args.max_iterations, manual=args.manual)

if __name__ == "__main__":
    main()
