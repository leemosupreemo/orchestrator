#!/usr/bin/env python3
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import re
import secrets
import sys
import time
from pathlib import Path

from common import (
    normalize_branch_mode,
    close_planning_allowance,
    open_planning_allowance,
    refund_file_check_corrections,
    ensure_labels,
    interactive,
    web_run,
    ROOT,
    PROMPTS_DIR,
    gh_text,
    make_job_paths,
    now_iso,
    read_json,
    prompt_multiline,
    prompt_radio,
    print_phase,
    timestamp,
    save_job_step,
    write_json,
    write_text,
    OUTPUT_DIR,
    prompt_checkbox,
    prompt_confirm,
    flush_stdin,
    StatusBar,
    format_clarification_history,
    auto_answer,
    can_autorespond,
    list_workspace_files,
)
from llm import current_tool_observations, run_llm, SUPPORTED_MODELS, DEFAULT_FALLBACKS, extract_json_block, free_only_testing, note_automatic_models
from model_router import AUTO, ModelRole, auto_assign_roles, get_prioritized_models, job_free_only, profile_job
from model_registry import get_model, ModelTier
from probe_machine import load_machines
from orchestrator.run_check import models_machines_can_run
from manual_run import capture_logs
import test_cases as tc
from orchestrator.project_config import PROJECT_CONFIG
from orchestrator import architecture, boundaries, prd, project_docs, reuse_brief
from orchestrator import architect_recovery, decisions, living_spec, new_job_form, oversight, plan_edit, risk_engine, usage_limits
from orchestrator import dependencies, job_runs, model_outcomes, plan_notes, plan_size, required_resources, resource_recovery, scope_level, slice_check, work_order

SCRIPTS_DIR = Path(__file__).resolve().parent

PRESETS = {
    "balanced": {"planner": "gemini", "builder": "codex", "reviewer": "gemini"},
    "hard-bug": {"planner": "gemini", "builder": "claude-opus-4-7", "reviewer": "gemini"},
    "architecture": {"planner": "claude-opus-4-7", "builder": "claude-opus-4-7", "reviewer": "gemini"},
    "fast": {"planner": "gemini-3-flash-preview", "builder": "codex", "reviewer": "gemini-3.1-flash-lite-preview"},
    "free": {"planner": "opencode/big-pickle", "builder": "qwen2.5-coder", "reviewer": "deepseek"},
}

BRANCH_MODE_CHOICES = ["new", "current", "manual"]
VERIFICATION_STATUSES = {"approved", "rejected", "concerns"}


def team_role_settings() -> dict[str, str]:
    """The AI tools page's role choices (settings "default_models"); a missing or "auto" role is picked per job."""
    try:
        from common import CONFIG_DIR, ROOT
        from orchestrator import ai_providers
        raw = read_json(CONFIG_DIR / "settings.json") if (CONFIG_DIR / "settings.json").exists() else {}
        saved = ai_providers.effective_default_models(ROOT, raw_settings=raw)
    except Exception:
        saved = {}
    return {role: str(model) for role, model in (saved or {}).items() if isinstance(saved, dict) and model and model != AUTO}


def create_issue(title: str, body: str, labels: list[str]) -> int:
    import subprocess
    labels = list(labels)
    while True:
        try:
            label_flags = []
            for label in labels:
                label_flags.extend(["--label", label])
            out = gh_text(
                "issue",
                "create",
                "--title",
                title,
                "--body",
                body,
                *label_flags,
            )
            issue_number = int(out.rstrip("/").split("/")[-1])
            return issue_number
        except subprocess.CalledProcessError as e:
            stderr = e.stderr or ""
            match = re.search(r"could not add label:\s*'([^']+)'\s*not found", stderr)
            if match and labels:
                missing_label = match.group(1)
                if missing_label in labels:
                    if not ensure_labels(missing_label):  # created it: try again with the label
                        continue
                    print(f"⚠️  could not add label: '{missing_label}' not found on repository and it couldn't be created. Retrying without this label...")
                    labels.remove(missing_label)
                    continue
            raise



def file_job(title: str, body: str, labels: list[str]) -> tuple[int | None, str]:
    """Record a new job where the project tracks work: (issue number, the reference that names the job).

    With GitHub (`code_host`), the job is a GitHub issue and its number names the job, its branch and its test cases.
    With plain git there is no issue: a short random reference names them instead."""
    if PROJECT_CONFIG.uses_github:
        print(f"      - Creating GitHub issue: {title}...", flush=True)
        number = create_issue(title, body, labels)
        return number, str(number)
    return None, secrets.token_hex(3)


def _list_items(val: Any) -> list[str]:
    if isinstance(val, list):
        return [str(x) for x in val if x is not None]
    if isinstance(val, str) and val.strip():
        return [val.strip()]
    return []


def costly_choice(text: str) -> bool:
    """A choice with a high impact or one that is costly to undo (`risk_engine.classify_decision_risk`): never left to the builder."""
    risk = risk_engine.classify_decision_risk({"question": text})
    return risk["impact"] == "high" or risk["reversibility"] == "costly"


def _trim_finding_text(text: Any, limit: int) -> str:
    """Trim finding text only when unusually long, breaking cleanly on a word boundary."""
    clean = str(text or "").strip()
    if len(clean) <= limit:
        return clean
    cut = clean[: max(1, limit - 1)].rstrip()
    if " " in cut and len(cut) > limit // 2:
        cut = cut.rsplit(" ", 1)[0].rstrip(" ,;:")
    return cut + "…"


def normalize_verification(payload: Any, verifier_model: str) -> dict | None:
    if not isinstance(payload, dict):
        if isinstance(payload, list) and len(payload) > 0 and isinstance(payload[0], dict):
            payload = payload[0]
        else:
            return None
    status = str(payload.get("status", "")).lower()
    comments = payload.get("comments")
    if status not in VERIFICATION_STATUSES or not isinstance(comments, str):
        return None
    from common import classify_finding_materiality, stable_finding_key

    raw_findings = payload.get("findings")
    structured_findings: list[dict[str, Any]] = []
    nonblocking_findings: list[str] = []
    material_findings: list[dict[str, Any]] = []
    unsupported_findings: list[str] = []
    optional_improvements = _list_items(payload.get("optional_improvements"))[:4]
    valid_kinds = (
        "technical_deficiency",
        *architect_recovery.BUILDER_KINDS,
        "missing_evidence",
        "external_prerequisite",
        "human_decision",
        "nonblocking_concern",
        "optional_improvement",
    )
    if isinstance(raw_findings, list):
        for idx_f, item in enumerate(raw_findings[:8]):
            if isinstance(item, dict) and str(item.get("summary") or "").strip():
                kind = str(item.get("kind") or "technical_deficiency").strip().lower()
                if kind not in valid_kinds:
                    kind = "technical_deficiency"
                fid = str(item.get("id") or f"finding-{idx_f + 1}").strip()[:64]
                summary_txt = _trim_finding_text(item.get("summary"), 1000)
                costly = kind == architect_recovery.BUILD_DETAIL and costly_choice(summary_txt)
                if costly:   # the reviewer's word isn't enough for what is costly to undo: it blocks, however it is worded
                    kind = "technical_deficiency"
                rec: dict[str, Any] = {"id": fid, "kind": kind, "summary": summary_txt}
                if kind == "human_decision":  # what the person is asked to decide: its options, what they mean, what is recommended
                    options = [str(o).strip()[:160] for o in (item.get("options") if isinstance(item.get("options"), list) else []) if str(o).strip()][:4]
                    if options:
                        rec["options"] = options
                    for extra in ("consequences", "recommendation"):
                        if str(item.get(extra) or "").strip():
                            rec[extra] = _trim_finding_text(item.get(extra), 500)
                if kind == "external_prerequisite":  # which approved requirements it blocks: the one thing that ties a blocker to them
                    ids = [str(x).strip()[:24] for x in (item.get("requirement_ids") if isinstance(item.get("requirement_ids"), list) else [])
                           if re.fullmatch(r"[A-Z]{1,4}-\d+", str(x).strip())][:8]
                    if ids:
                        rec["requirement_ids"] = ids
                    if str(item.get("resource") or "").strip():
                        rec["resource"] = str(item["resource"]).strip()[:64]
                if kind in ("nonblocking_concern", "optional_improvement"):
                    nonblocking_findings.append(summary_txt)
                    structured_findings.append(rec)
                    continue
                if kind in architect_recovery.BUILDER_KINDS:
                    rec["stable_key"] = stable_finding_key(summary_txt, fid)
                if kind in ("human_decision", "external_prerequisite", *architect_recovery.BUILDER_KINDS):
                    material_findings.append(rec)
                    structured_findings.append(rec)
                    continue
                mat = "material" if costly else classify_finding_materiality(summary_txt, structured=item)
                if mat == "stylistic":
                    rec["kind"] = "optional_improvement"
                    if summary_txt not in optional_improvements:
                        optional_improvements.append(summary_txt)
                    nonblocking_findings.append(summary_txt)
                elif mat == "unsupported":
                    rec["kind"] = "missing_evidence"
                    rec["unsupported_claim"] = True
                    unsupported_findings.append(summary_txt)
                else:
                    rec["stable_key"] = stable_finding_key(summary_txt, fid)
                    material_findings.append(rec)
                structured_findings.append(rec)

    raw_additions = _list_items(payload.get("suggested_additions"))
    raw_risks = _list_items(payload.get("risks_identified"))
    # What each addition fixes in the requester's words. Only a complete list can be matched to the additions.
    plain = [" ".join(p.split())[:160] for p in _list_items(payload.get("plain_problems"))]
    plain = plain if len(plain) == len(raw_additions) and all(plain) else []
    suggested_additions: list[str] = []
    plain_problems: list[str] = []
    for i, add in enumerate(raw_additions):
        mat = classify_finding_materiality(add)
        if mat == "stylistic":
            if add not in optional_improvements:
                optional_improvements.append(add)
        elif mat == "unsupported":
            unsupported_findings.append(add)
        else:
            suggested_additions.append(add)
            plain_problems += plain[i:i + 1]
    risks_identified: list[str] = []
    for risk in raw_risks:
        mat = classify_finding_materiality(risk)
        if mat == "stylistic":
            if risk not in optional_improvements:
                optional_improvements.append(risk)
        elif mat == "unsupported":
            unsupported_findings.append(risk)
        else:
            risks_identified.append(risk)

    optional_improvements = optional_improvements[:4]
    if (
        status in ("concerns", "rejected")
        and not material_findings
        and not suggested_additions
        and not risks_identified
        and not unsupported_findings
        and not structured_findings
    ):
        comment_mat = classify_finding_materiality(comments)
        if comment_mat == "stylistic":
            optional_improvements = (optional_improvements + [comments.strip()])[:4]
        elif comment_mat == "unsupported":
            unsupported_findings.append(comments.strip())

    # Feasible plans with only optional/nonblocking notes proceed without triggering replanning cycles.
    if (
        status in ("concerns", "rejected")
        and not material_findings
        and not suggested_additions
        and not risks_identified
        and not unsupported_findings
        and (nonblocking_findings or optional_improvements)
    ):
        status = "approved"
    needs_reverification = bool(
        status in ("concerns", "rejected")
        and unsupported_findings
        and not material_findings
        and not suggested_additions
        and not risks_identified
    )
    raw_resolved = payload.get("resolved_findings") or payload.get("resolved_finding_ids")
    resolved_findings: list[str] = []
    if isinstance(raw_resolved, list):
        for item in raw_resolved[:8]:
            if isinstance(item, dict):
                fid = str(item.get("id") or "").strip()
                ev = str(item.get("evidence") or "").strip()
                if fid and ("evidence" not in item or ev):
                    resolved_findings.append(f"{fid}: {ev}" if ev else fid)
            elif str(item or "").strip():
                resolved_findings.append(" ".join(str(item).split()).strip())
    raw_remaining = _list_items(payload.get("remaining_work"))
    if not raw_remaining and status != "approved":
        raw_remaining = [
            str(f["summary"]) for f in material_findings if f.get("summary")
        ] + suggested_additions + risks_identified
    remaining_work: list[str] = []
    for item in raw_remaining:
        txt = " ".join(str(item or "").split()).strip().rstrip(".")
        if txt and txt not in remaining_work:
            remaining_work.append(txt[:160])
        if len(remaining_work) >= 4:
            break
    # The reviewer has to say so and every finding has to agree; a list cut short can't show that.
    only_details = payload.get("only_builder_details") is True and isinstance(raw_findings, list) and 0 < len(raw_findings) == len(structured_findings) <= 8 and not unsupported_findings
    if only_details and any(f["kind"] == architect_recovery.BUILD_DETAIL for f in structured_findings):
        only_details = not any(costly_choice(t) for t in suggested_additions + risks_identified)
    return {
        "status": status,
        "comments": comments,
        **({"only_builder_details": True} if only_details else {}),
        "suggested_additions": suggested_additions,
        "risks_identified": risks_identified,
        **({"plain_problems": plain_problems} if plain_problems else {}),
        **({"optional_improvements": optional_improvements} if optional_improvements else {}),
        **({"non_blocking_findings": nonblocking_findings[:4]} if nonblocking_findings else {}),
        **({"unsupported_findings": unsupported_findings[:4], "needs_reverification": True} if needs_reverification else {}),
        **({"resolved_findings": resolved_findings} if resolved_findings else {}),
        **({"remaining_work": remaining_work} if remaining_work else {}),
        **({"findings": structured_findings} if structured_findings else {}),
        "verifier_model": verifier_model,
    }


def stronger_planner(writer: str, allowed_models: list[str] | None, *, free_only: bool = False) -> str | None:
    """The strongest other model this job may use to correct a plan `writer`'s own revision didn't: at least its equal, usable now,
    and not the same model from another provider. None when there is none, and `writer` tries again."""
    from llm import _is_free_only_allowlist, _out_of_usage
    from model_registry import runnable_here
    def name(model_id: str) -> str:
        return re.sub(r"[-:]free$", "", model_id.rsplit("/", 1)[-1])
    meta = get_model(writer)
    ranked = get_prioritized_models(role=ModelRole.PLANNER, allowed_models=allowed_models,
                                    free_only=free_only or free_only_testing() or _is_free_only_allowlist(allowed_models))
    others = [(int(m.tier), mid) for mid in ranked if (m := get_model(mid)) and name(mid) != name(meta.id if meta else writer)
              and (not meta or int(m.tier) <= int(meta.tier)) and runnable_here(m) and not _out_of_usage(mid)]
    return min(others, key=lambda pair: pair[0])[1] if others else None   # the first of equals is the router's own preference


def format_architect_feedback(found: dict) -> str:
    """Format only material blocking findings and suggested additions for architect replanning prompts."""
    feedback = f"### ARCHITECT FEEDBACK ({str(found.get('status') or '').upper()}) ###\nComments: {found.get('comments') or ''}\n"
    material_items = [
        f"[{f.get('id')}] {f.get('summary')}"
        for f in (found.get("findings") or [])
        if isinstance(f, dict)
        and str(f.get("kind") or "") not in ("nonblocking_concern", "optional_improvement")
        and not f.get("unsupported_claim")
        and str(f.get("summary") or "").strip()
    ]
    if material_items:
        feedback += "Material Blocking Findings:\n- " + "\n- ".join(material_items) + "\n"
    if found.get("suggested_additions"):
        feedback += "Suggested Additions:\n- " + "\n- ".join(found["suggested_additions"])
    return feedback


def report_replan_violations(violations: list[str], *, restored: list[str] | None = None,
                             plan: dict | None = None, job: dict | None = None) -> None:
    """Say in the run log exactly which approved requirement a re-plan would change, with its approved text and the proposed
    replacement: the gate's state alone ("replan invariant violation") never told anyone what to look at. Given the plan, it also
    lists each deferred entry that names or resembles a requirement, the rule that matched and what it means."""
    for line in restored or []:
        print(f"      - Requirement {line}", flush=True)
    if violations:
        print(f"\033[1;93m      - The re-plan would change approved requirements ({len(violations)}):\033[0m", flush=True)
        for violation in violations:
            print(f"        · {violation}", flush=True)
    meanings = {"violation": "deferred without an owner (enforced)", "assigned": "named, but a task builds it (not a deferral)",
                "possible": "words only (not enforced)"}
    for found in living_spec.deferral_findings(plan, job) if isinstance(plan, dict) else []:
        shared = f" shared words: {', '.join(found['words'])};" if found["words"] else ""
        print(f"        · deferred[{found['entry_index']}] {found['requirement_id']}: {meanings[found['status']]};{shared} "
              f"rule: {found['rule']}; entry: '{found['entry'][:160]}'", flush=True)


def architect_material_keys(ver: dict[str, Any] | None) -> list[str]:
    """Extract canonical stable finding keys for material architect findings, risks, and additions."""
    from common import stable_finding_key

    if not isinstance(ver, dict):
        return []
    keys: list[str] = []
    seen: set[str] = set()

    def _add(k: str) -> None:
        val = str(k or "").strip()
        if val and val not in seen:
            seen.add(val)
            keys.append(val)

    for f in (ver.get("findings") or []):
        if isinstance(f, dict):
            kind = str(f.get("kind") or "")
            if kind in ("nonblocking_concern", "optional_improvement") or f.get("unsupported_claim"):
                continue
            summary = str(f.get("summary") or "").strip()
            if summary:
                _add(str(f.get("stable_key") or stable_finding_key(summary, f.get("id"))))
    for item in list(ver.get("suggested_additions") or []) + list(ver.get("risks_identified") or []):
        txt = str(item or "").strip()
        if txt:
            _add(stable_finding_key(txt))
    return keys


def architect_followup_block(
    prior_ver: dict[str, Any] | None,
    budget_target: dict[str, Any] | None = None,
) -> str:
    """Provide unresolved material findings to subsequent architect reviews and request evidence-backed resolution."""
    from common import stable_finding_key

    items: list[str] = []
    seen_keys: set[str] = set()
    if isinstance(prior_ver, dict):
        for f in (prior_ver.get("findings") or []):
            if isinstance(f, dict):
                kind = str(f.get("kind") or "")
                if kind in ("nonblocking_concern", "optional_improvement") or f.get("unsupported_claim"):
                    continue
                summary = str(f.get("summary") or "").strip()
                fid = str(f.get("id") or "finding").strip()
                key = str(f.get("stable_key") or stable_finding_key(summary, fid))
                if summary and key not in seen_keys:
                    seen_keys.add(key)
                    items.append(f"- [{fid}] {summary} (key: {key})")
        for extra in list(prior_ver.get("suggested_additions") or []) + list(prior_ver.get("risks_identified") or []):
            txt = str(extra or "").strip()
            key = stable_finding_key(txt)
            if txt and key not in seen_keys:
                seen_keys.add(key)
                items.append(f"- {txt} (key: {key})")
    cb = (budget_target or {}).get("correction_budget") if isinstance(budget_target, dict) else None
    if not items and isinstance(cb, dict):
        for h in reversed(cb.get("history") or []):
            if isinstance(h, dict) and h.get("kind") in ("baseline", "replan") and not h.get("resource_interrupted") and h.get("blocking_ids"):
                for bid in (h.get("blocking_ids") or []):
                    if bid not in seen_keys:
                        seen_keys.add(str(bid))
                        items.append(f"- Unresolved key: {bid}")
                break
    if not items:
        return ""
    return (
        "### PREVIOUS UNRESOLVED MATERIAL ARCHITECT FINDINGS ###\n"
        + "\n".join(items[:8])
        + "\nConfirm whether each item is genuinely resolved in the revised plan by listing resolved items with supporting "
        "evidence in `\"resolved_findings\"` (for example `[\"<id>: <where in the revised plan it is fixed>\"]`). "
        "Omitting an item without explicit confirmation and evidence does not count as resolution.\n"
        "This review is about whether those are fixed. A finding that is not in the list blocks the plan only when the revision broke "
        "something, the plan misses or contradicts an explicit requirement, or new evidence shows it can't work or isn't safe: say which "
        "in its summary. Anything else you notice now is a `test_detail`, a `build_detail` or an `optional_improvement`.\n\n"
    )


def evaluate_architect_revision_progress(
    budget_target: dict[str, Any],
    prev_ver: dict[str, Any],
    next_ver: dict[str, Any],
    *,
    plan_changed: bool,
) -> dict[str, Any]:
    """Measure genuine resolution of material architect findings via shared correction_budget without fake ID/wording/omission progress."""
    from common import record_correction_iteration, stable_finding_key

    prev_keys = architect_material_keys(prev_ver)
    next_keys = architect_material_keys(next_ver)
    resolved_ids: list[str] = []
    if next_ver.get("status") == "approved":
        resolved_ids = list(prev_keys)
    elif plan_changed:
        explicit_resolved: set[str] = set()
        explicit_resolved_keys: set[str] = set()
        for entry in (next_ver.get("resolved_findings") or []):
            txt = str(entry or "").strip()
            if not txt:
                continue
            explicit_resolved.add(txt.upper())
            m = re.match(r"^\[?([A-Za-z]{1,6}-?\d+|[A-Za-z]+-[A-Za-z0-9-]+)\]?(?:\s*[:\-–—]\s*(.+))?$", txt)
            if m:
                explicit_resolved.add(m.group(1).strip().upper())
                if m.group(2):
                    explicit_resolved_keys.add(stable_finding_key(m.group(2).strip()))
            explicit_resolved_keys.add(stable_finding_key(txt))
        prev_id_to_key = {
            str(f.get("id") or "").strip().upper(): str(f.get("stable_key") or stable_finding_key(str(f.get("summary") or ""), f.get("id")))
            for f in (prev_ver.get("findings") or [])
            if isinstance(f, dict) and f.get("id") and f.get("summary")
        }
        confirmed_keys = explicit_resolved_keys | {
            k for fid, k in prev_id_to_key.items() if fid in explicit_resolved
        }
        # Disappearance from the latest review alone does not confirm resolution unless explicitly confirmed.
        resolved_ids = [k for k in prev_keys if k not in next_keys and k in confirmed_keys]

    res = record_correction_iteration(
        budget_target,
        kind="replan",
        blocking_ids=next_keys,
        resolved_ids=resolved_ids,
    )
    return {
        "progressed": bool(res.get("progressed")),
        "prev_keys": prev_keys,
        "next_keys": next_keys,
        "resolved_ids": resolved_ids,
        "budget": res.get("budget"),
    }


def grounding_check(
    plan: dict[str, Any],
    spec: dict[str, Any] | None,
    job_id: str | None,
) -> tuple[list[dict[str, Any]], str]:
    """The plan's grounding gaps judged on what planning has observed so far, and a fingerprint of exactly what that was
    (the plan and the live observations) so an unchanged snapshot is never evaluated twice. Observations are read fresh on
    every call, so inspection a corrective revision just did is seen, and anything the repository has since changed is not."""
    work_order.normalize(plan)
    living_spec.canonical_new_files(plan)  # however the model spelled the files it creates, they are judged in one format
    observations = current_tool_observations(job_id, ROOT)
    if isinstance(spec, dict) and spec.get("evidence"):
        living_spec.verify_evidence_paths(spec, ROOT, tool_evidence=observations)
    gaps = living_spec.grounding_gaps(plan, spec, ROOT, observations=observations)
    judged = [{k: v for k, v in plan.items() if k != "grounding_gaps"},
              sorted((str(o.get("text")), str(o.get("revision"))) for o in observations)]
    return gaps, hashlib.sha256(json.dumps(judged, sort_keys=True, default=str).encode()).hexdigest()


def normalize_plan_dict(
    plan: Any,
    default_title: str = "",
    default_summary: str = "",
    job_type: str = "",
) -> dict:
    """Ensures plan is a dictionary even if the model returned an array or wrapper."""
    if not default_title:
        if job_type == "coverage":
            default_title = "[Tests] Expand test coverage"
        elif job_type == "bug":
            default_title = "[Bug] Fix issue"
        elif job_type == "design":
            default_title = "[Design] New design"
        elif job_type:
            default_title = f"[{job_type.capitalize()}] New {job_type}"
        else:
            default_title = "New Job"

    if isinstance(plan, list):
        # 1. Check if an item in the list is the plan dictionary
        plan_dict = next(
            (item for item in plan if isinstance(item, dict) and any(k in item for k in (
                "title", "summary", "audit_goals", "tasks", "target_subsystems", "complexity", "test_cases"
            ))),
            None,
        )
        if plan_dict:
            plan = plan_dict
        elif len(plan) == 1 and isinstance(plan[0], dict):
            plan = plan[0]
        elif all(isinstance(x, dict) for x in plan):
            if any("task_id" in x or "description" in x for x in plan):
                plan = {
                    "title": default_title,
                    "summary": default_summary or "Tasks",
                    "tasks": plan,
                    "recommended_job_type": "test-audit" if job_type == "coverage" else "feature-plan",
                }
            elif any("covers" in x or "expected" in x for x in plan):
                plan = {
                    "title": default_title,
                    "summary": default_summary or "Expand test coverage",
                    "test_cases": plan,
                    "audit_goals": [x.get("title", "") for x in plan if x.get("title")],
                    "recommended_job_type": "test-audit",
                }
            else:
                plan = {
                    "title": default_title,
                    "summary": default_summary or "Generated plan",
                    "tasks": plan,
                    "recommended_job_type": "test-audit" if job_type == "coverage" else "feature-plan",
                }
        elif all(isinstance(x, str) for x in plan):
            plan = {
                "title": default_title,
                "summary": "\n".join(plan),
                "audit_goals": plan,
                "recommended_job_type": "test-audit" if job_type == "coverage" else "feature-plan",
            }
        else:
            plan = {
                "title": default_title,
                "summary": str(plan),
                "recommended_job_type": "test-audit" if job_type == "coverage" else "feature-plan",
            }
    elif not isinstance(plan, dict):
        plan = {
            "title": default_title,
            "summary": str(plan),
            "recommended_job_type": "test-audit" if job_type == "coverage" else "feature-plan",
        }

    if not plan.get("title"):
        plan["title"] = default_title
    if default_summary and not plan.get("summary"):
        plan["summary"] = default_summary
    if job_type == "coverage" and not plan.get("recommended_job_type"):
        plan["recommended_job_type"] = "test-audit"
    plan = plan_notes.normalize(dict(plan))  # a copy: the raw answer is read again for its spec
    overview = plan_notes.overview(plan.pop("overview", None))
    if overview:
        plan["overview"] = overview
    return plan


def execution_plan_problem(payload: object, *, allow_question: bool = True) -> str:
    from common import classify_clarification
    plan = normalize_plan_dict(payload)
    if allow_question and classify_clarification(plan.get("clarification_needed"))[0] != "ignore":
        return ""
    tasks = plan.get("tasks")
    if not isinstance(tasks, list) or not any(isinstance(t, dict) and
            any(isinstance(t.get(k), str) and t[k].strip() for k in ("description", "title")) for t in tasks):
        return "Include an actionable implementation task addressing the original request."
    if not (plan.get("test_cases") or plan.get("success_criteria") or any(
            isinstance(t, dict) and (t.get("tests") or t.get("acceptance_criteria")) for t in tasks)):
        return "Include a test or acceptance criterion that verifies the requested outcome."
    return ""


def spec_or_plan_problem(payload: object) -> str:
    if isinstance(payload, dict) and not payload.get("tasks") and payload.get("pass") != "combined":
        if payload.get("intent") and (payload.get("stories") or payload.get("functional_requirements")):
            return ""
    return execution_plan_problem(payload)


def review_problem(payload: object) -> str:
    review = normalize_verification(payload, "")
    if review and review["comments"].strip():
        return ""
    return "Return a status of approved, rejected, or concerns and a nonempty comments string."


def issue_payload_for_job(
    requested_job_type: str,
    plan: dict,
    verification: dict | None,
    clarification: str | None,
    stitch: bool,
    yolo: bool = False,
) -> tuple[str, str, list[str], str, str]:
    if requested_job_type == "bug":
        title = plan.get("title") or "[Bug] Fix issue"
        body = build_bug_issue_body(plan, verification, yolo)
        labels = ["job:bug", "source:manual", "status:planned"]
        if clarification:
            labels = ["job:bug", "source:manual", "status:human-needed"]
        return title, body, labels, "bug", plan.get("recommended_job_type") or "bug-fix"

    if requested_job_type == "coverage":
        title = plan.get("title") or "[Tests] Expand test coverage"
        body = build_coverage_issue_body(plan, verification, yolo)
        labels = ["job:coverage", "status:planned"]
        if clarification:
            labels = ["job:coverage", "status:human-needed"]
        return title, body, labels, "coverage", "test-audit"

    if requested_job_type == "design" or stitch:
        title = plan.get("title") or "[Design] New design"
        body = build_design_issue_body(plan, verification, yolo)
        labels = ["job:design", "status:designing"]
        if clarification:
            labels = ["job:design", "status:human-needed"]
        return title, body, labels, "design", "feature-design"

    title = plan.get("title") or "[Feature] New feature"
    body = build_feature_issue_body(plan, verification, yolo)
    labels = ["job:feature", "status:planned"]
    if clarification:
        labels = ["job:feature", "status:human-needed"]
    return title, body, labels, "feature", plan.get("recommended_job_type") or "feature-plan"


def build_bug_issue_body(plan: dict, verification: dict | None = None, yolo: bool = False) -> str:
    yolo_status = "✅ ON (Automated)" if yolo else "❌ OFF (Manual Step Mode)"
    lines = [
        f"## Summary\n{plan.get('summary', '')}",
        "",
        "## Metadata",
        f"- **YOLO Mode**: {yolo_status}",
        f"- **Complexity**: {plan.get('complexity', 'unknown')}",
        f"- **Recommended Job Type**: {plan.get('recommended_job_type', 'bug-fix')}",
        "",
        "## Repro Steps",
        *[f"- {x}" for x in _list_items(plan.get("repro_steps"))],
        "",
        f"## Expected Behavior\n{plan.get('expected_behavior', '')}",
        "",
        "## Acceptance Criteria",
        *[f"- {x}" for x in _list_items(plan.get("acceptance_criteria"))],
        "",
        "## Constraints",
        *[f"- {x}" for x in _list_items(plan.get("constraints"))],
        "",
        "## Likely Files",
        *[f"- {x}" for x in _list_items(plan.get("likely_files"))],
        "",
        "## Test Recommendations",
        *[f"- {x}" for x in _list_items(plan.get("test_recommendations"))],
    ]

    if verification:
        lines.extend([
            "",
            "---",
            f"## 🛡️ Senior Architect Review ({verification['verifier_model']})",
            f"**Status**: {verification['status'].upper()}",
            f"\n{verification['comments']}",
        ])
        if verification.get("suggested_additions"):
            lines.extend(["", "**Suggested Additions**:", *[f"- {x}" for x in verification["suggested_additions"]]])
        if verification.get("risks_identified"):
            lines.extend(["", "**Risks Identified**:", *[f"- {x}" for x in verification["risks_identified"]]])

    return "\n".join(lines)


def build_feature_issue_body(plan: dict, verification: dict | None = None, yolo: bool = False) -> str:
    yolo_status = "✅ ON (Automated)" if yolo else "❌ OFF (Manual Step Mode)"
    lines = [
        f"## Summary\n{plan.get('summary', '')}",
        "",
        "## Metadata",
        f"- **YOLO Mode**: {yolo_status}",
        "",
        "## Assumptions",
        *[f"- {x}" for x in _list_items(plan.get("assumptions"))],
        "",
        "## Constraints",
        *[f"- {x}" for x in _list_items(plan.get("constraints"))],
        "",
        "## Risks",
        *[f"- {x}" for x in _list_items(plan.get("risks"))],
        *(["", "## Known limitations", *[f"- {x}" for x in _list_items(plan.get("limitations"))]] if plan.get("limitations") else []),
        "",
        "## Task Breakdown",
    ]
    tasks = plan.get("tasks")
    if isinstance(tasks, list):
        for i, task in enumerate(tasks, start=1):
            if isinstance(task, dict):
                lines.extend([
                    f"",
                    f"### Task {i}: {task.get('title', f'Task {i}')}",
                    str(task.get("description", "")),
                    "",
                    "Acceptance Criteria:",
                    *[f"- {x}" for x in _list_items(task.get("acceptance_criteria"))],
                    "",
                    "Likely Files:",
                    *[f"- {x}" for x in _list_items(task.get("likely_files"))],
                    "",
                    "Tests:",
                    *[f"- {x}" for x in _list_items(task.get("tests"))],
                    "",
                    f"Complexity: {task.get('complexity', 'medium')}",
                ])
            else:
                lines.extend([f"", f"### Task {i}: {task}"])
        
    if verification:
        lines.extend([
            "",
            "---",
            f"## 🛡️ Senior Architect Review ({verification['verifier_model']})",
            f"**Status**: {verification['status'].upper()}",
            f"\n{verification['comments']}",
        ])
        if verification.get("suggested_additions"):
            lines.extend(["", "**Suggested Additions**:", *[f"- {x}" for x in verification["suggested_additions"]]])
        if verification.get("risks_identified"):
            lines.extend(["", "**Risks Identified**:", *[f"- {x}" for x in verification["risks_identified"]]])

    return "\n".join(lines)


def build_coverage_issue_body(plan: dict, verification: dict | None = None, yolo: bool = False) -> str:
    yolo_status = "✅ ON (Automated)" if yolo else "❌ OFF (Manual Step Mode)"
    lines = [
        f"## Summary\n{plan.get('summary', '')}",
        "",
        "## Metadata",
        f"- **YOLO Mode**: {yolo_status}",
        f"- **Complexity**: {plan.get('complexity', 'simple')}",
        "",
        "## Audit Goals",
        *[f"- {x}" for x in _list_items(plan.get("audit_goals"))],
        "",
        "## Target Subsystems",
        *[f"- {x}" for x in _list_items(plan.get("target_subsystems"))],
        "",
        "## Expected Test Files",
        *[f"- {x}" for x in _list_items(plan.get("expected_test_files"))],
        "",
        "## Acceptance Criteria",
        *[f"- {x}" for x in _list_items(plan.get("acceptance_criteria"))],
        "",
        "## Likely Files",
        *[f"- {x}" for x in _list_items(plan.get('likely_files'))],
    ]

    if verification:
        lines.extend([
            "",
            "---",
            f"## 🛡️ Senior Architect Review ({verification['verifier_model']})",
            f"**Status**: {verification['status'].upper()}",
            f"\n{verification['comments']}",
        ])
        if verification.get("suggested_additions"):
            lines.extend(["", "**Suggested Additions**:", *[f"- {x}" for x in verification["suggested_additions"]]])
        if verification.get("risks_identified"):
            lines.extend(["", "**Risks Identified**:", *[f"- {x}" for x in verification["risks_identified"]]])

    return "\n".join(lines)


def build_design_issue_body(plan: dict, verification: dict | None = None, yolo: bool = False) -> str:
    yolo_status = "✅ ON (Automated)" if yolo else "❌ OFF (Manual Step Mode)"
    lines = [
        f"## Summary\n{plan.get('summary', '')}",
        "",
        "## Metadata",
        f"- **YOLO Mode**: {yolo_status}",
        f"- **Aesthetic Vibe**: {plan.get('vibe', 'modern')}",
        "",
        "## Design System",
        *[f"- {x}" for x in _list_items(plan.get("design_system"))],
        "",
        "## Visual Components",
        *[f"- {x}" for x in _list_items(plan.get("visual_components"))],
        "",
        "## Interaction Flows",
        *[f"- {x}" for x in _list_items(plan.get("interaction_flows"))],
        "",
        "## Acceptance Criteria (UI/UX)",
        *[f"- {x}" for x in _list_items(plan.get("acceptance_criteria"))],
        "",
        "## Implementation Notes",
        *[f"- {x}" for x in _list_items(plan.get('implementation_notes'))],
    ]

    if verification:
        lines.extend([
            "",
            "---",
            f"## 🛡️ Senior Architect Review ({verification['verifier_model']})",
            f"**Status**: {verification['status'].upper()}",
            f"\n{verification['comments']}",
        ])

    return "\n".join(lines)


def build_quick_issue_body(plan: dict, yolo: bool = False) -> str:
    yolo_status = "✅ ON (Automated)" if yolo else "❌ OFF (Manual Step Mode)"
    body = f"## Summary\n{plan['summary']}\n\n## Metadata\n- **YOLO Mode**: {yolo_status}\n\n## Instructions\n{plan['instructions']}"
    if plan.get("fast_tracked"):
        body += "\n\n## Fast-tracked plan\n" + "\n".join(
            f"{i}. **{t.get('title', f'Task {i}')}**" + (f": {t['description']}" if t.get("description") else "")
            for i, t in enumerate(plan.get("tasks") or [], start=1))
        sections = [("Acceptance Criteria", "acceptance_criteria"), ("Assumptions", "assumptions"), ("Likely Files", "likely_files")]
        for heading, key in sections:
            if _list_items(plan.get(key)):
                body += f"\n\n## {heading}\n" + "\n".join(f"- {x}" for x in _list_items(plan.get(key)))
    return body


def fast_track_quick_plan(instructions: str, *, planner: str, allowed_models: list | None) -> tuple[dict | None, str, list[dict], str]:
    """One planner call for a Quick change: a short plan and its test cases, with no questions, verifier or approval.
    Returns (fields to merge into the plan, model used, llm sessions, note). Any failure returns (None, ...) so a
    Quick job still starts from the instruction alone."""
    template = (PROMPTS_DIR / "planner_quick.md").read_text(encoding="utf-8")
    design_ctx = ""
    try:
        from orchestrator import design_system
        design_ctx = design_system.context_block(
            ROOT, "planner", job={"title": instructions.split("\n")[0][:60], "raw_input": instructions},
        )
    except Exception:
        design_ctx = ""
    context = "\n".join(filter(None, [tc.PLANNER_INSTRUCTIONS, tc.allowed_checks_block(PROJECT_CONFIG), tc.library_index(ROOT), prd.context_block(ROOT),
                                      architecture.context_block(ROOT, "planner"), project_docs.context_block(ROOT),
                                      design_ctx, reuse_brief.simplicity_block("planner")]))
    try:
        raw, used, sid = run_llm(planner, f"{template}\n{context}\n\nThe person's request:\n{instructions}\n",
                                 cwd=ROOT, allowed_models=allowed_models, role=ModelRole.PLANNER, job_type="quick")
        found = json.loads(extract_json_block(raw), strict=False)
    except Exception as exc:  # no plan is never a reason to stop a Quick change
        return None, "user-prompt", [], f"Fast-track planning failed ({str(exc)[:200]}); building from the instruction alone."
    if isinstance(found, list):
        found = next((x for x in found if isinstance(x, dict)), {})
    tasks = [t for t in (found.get("tasks") or []) if isinstance(t, dict) and str(t.get("title") or "").strip()][:3] \
        if isinstance(found, dict) else []
    if not tasks:
        return None, used, [{"id": sid, "model": used}], "The fast-track planner returned no tasks; building from the instruction alone."
    fields = {"tasks": tasks, "fast_tracked": True}
    for key in ("likely_files", "acceptance_criteria", "assumptions", "test_cases"):
        if isinstance(found.get(key), list) and found[key]:
            fields[key] = found[key]
    if removed := tc.drop_unknown_checks(fields.get("test_cases"), PROJECT_CONFIG):
        fields["test_case_notes"] = removed
    if overview := plan_notes.overview(found.get("overview")):
        fields["overview"] = overview
    plan_notes.normalize(fields)
    if str(found.get("summary") or "").strip():
        fields["plan_summary"] = str(found["summary"]).strip()
    return fields, used, [{"id": sid, "model": used}], ""


def existing_job_raw_input(job: dict | None, fallback_feedback: str = "") -> str:
    """Recover the saved request text when re-planning an existing job (--update) so it never re-prompts."""
    if not isinstance(job, dict):
        return ""
    raw = str(job.get("raw_input") or "").strip()
    if raw:
        return raw
    spec = job.get("spec") if isinstance(job.get("spec"), dict) else {}
    plan = job.get("plan") if isinstance(job.get("plan"), dict) else {}
    for candidate in (spec.get("intent"), plan.get("summary"), plan.get("instructions"), job.get("title"), fallback_feedback):
        text = str(candidate or "").strip()
        if text:
            return text
    return ""


def build_targeted_correction_prompt(
    plan: dict[str, Any],
    *,
    tc_problems: list[str] | None = None,
    unowned_reqs: list[dict] | None = None,
) -> str:
    """Build a compact, problem-scoped correction prompt without resending the full spec or codebase context."""
    compact_tasks = [
        {"index": i + 1, "title": t.get("title", ""), "files": (t.get("likely_files") or [])[:5]}
        for i, t in enumerate(plan.get("tasks") or [])
        if isinstance(t, dict)
    ]
    sections: list[str] = [
        "### TARGETED PLAN CORRECTION ###",
        "Fix ONLY the specific validation issue(s) below. Return ONLY a JSON patch object containing the updated field(s) — do NOT regenerate the entire plan.",
        "### RELEVANT PLAN CONTEXT ###\n" + json.dumps({
            "title": plan.get("title", ""),
            "acceptance_criteria": plan.get("acceptance_criteria") or [],
            "tasks": compact_tasks,
            **({"test_cases": plan.get("test_cases") or []} if tc_problems else {}),
            **({"stories": plan.get("stories") or []} if unowned_reqs else {}),
        }, indent=2),
    ]
    if unowned_reqs:
        req_lines = "\n".join(f"- {r.get('id')}: {r.get('text')}" for r in unowned_reqs[:8])
        sections.append(
            "### UNCOVERED REQUIREMENTS ###\nAssign each requirement below to a story (`stories`) or task without dropping existing requirements:\n"
            + req_lines
        )
    if tc_problems:
        sections.append(
            "### TEST CASES REQUIRED ###\n"
            + "\n".join(tc_problems)
            + "\n\nReturn `{\"test_cases\": [...]}` covering every criterion above. Schema:\n"
            + tc.TEST_CASE_SCHEMA
            + "\n\n" + tc.allowed_checks_block(PROJECT_CONFIG)
        )
    return "\n\n".join(sections) + "\n"


def apply_targeted_plan_patch(
    plan: dict[str, Any],
    patch: dict[str, Any],
    *,
    allowed_fields: set[str] | None = None,
) -> dict[str, Any]:
    """Deterministically apply a restricted, validated JSON patch onto `plan`, preserving unaffected work."""
    if not isinstance(patch, dict) or not patch:
        raise ValueError("Targeted patch must be a non-empty JSON object.")
    permitted = set(allowed_fields or ())
    if not permitted:
        raise ValueError("No patch fields are permitted for this correction.")
    unauthorized = set(patch.keys()) - permitted
    if unauthorized:
        raise ValueError(f"Targeted patch attempted unauthorized field(s): {', '.join(sorted(unauthorized))}")

    updated = dict(plan)
    changed = False

    if "test_cases" in permitted and "test_cases" in patch:
        incoming = patch.get("test_cases")
        if not isinstance(incoming, list) or not incoming:
            raise ValueError("Targeted patch `test_cases` must be a non-empty list.")
        # Validate incoming test cases before merging.
        tc.normalize_cases(incoming, 0)
        existing = [dict(c) for c in (plan.get("test_cases") or []) if isinstance(c, dict)]
        by_key: dict[str, int] = {}
        for idx, c in enumerate(existing):
            key = str(c.get("id") or c.get("title") or "").strip().lower()
            if key:
                by_key[key] = idx
        merged = list(existing)
        for c in incoming:
            if not isinstance(c, dict):
                continue
            key = str(c.get("id") or c.get("title") or "").strip().lower()
            if key and key in by_key:
                merged[by_key[key]] = {**merged[by_key[key]], **c}
            else:
                merged.append(dict(c))
            changed = True
        updated["test_cases"] = merged

    if "stories" in permitted and "stories" in patch:
        incoming_stories = patch.get("stories")
        if not isinstance(incoming_stories, list) or not incoming_stories:
            raise ValueError("Targeted patch `stories` must be a non-empty list.")
        existing_stories = [dict(s) for s in (plan.get("stories") or []) if isinstance(s, dict)]
        by_key = {}
        for idx, s in enumerate(existing_stories):
            key = str(s.get("id") or s.get("title") or "").strip().lower()
            if key:
                by_key[key] = idx
        merged_stories = list(existing_stories)
        for s in incoming_stories:
            if not isinstance(s, dict):
                continue
            key = str(s.get("id") or s.get("title") or "").strip().lower()
            if key and key in by_key:
                merged_stories[by_key[key]] = {**merged_stories[by_key[key]], **s}
            else:
                merged_stories.append(dict(s))
            changed = True
        updated["stories"] = merged_stories

    if not changed:
        raise ValueError("Targeted patch made no effective changes.")
    return updated


def run_targeted_or_full_correction(
    plan: dict[str, Any],
    *,
    llm_output: str,
    tc_problems: list[str],
    unowned_reqs: list[dict],
    size_reasons: list[str],
    slice_problems: list[str],
    replan_blocks: list[str],
    run_llm_fn: Any,
    planner: str,
    actual_planner: str,
    allowed_models: list | None,
    job_type: str,
    active_job_id: str | None,
    prompt_template: str,
    raw_input_text: str,
    extra_input: str,
    title_input: str,
    spec: dict | None,
    risk_result: dict | None,
    strict_plan_check: Any,
    is_ui: bool | None = None,
    complexity: str | None = None,
    job: dict[str, Any] | None = None,
    dependency_problems: list[str] | None = None,
) -> tuple[dict[str, Any], str, str, list[dict]]:
    """Run a restricted targeted correction first when eligible; escalate once to bounded broader replanning on failure.
    Dependencies that can't be scheduled need the whole plan reconsidered, so they are never a targeted patch."""
    sessions: list[dict] = []
    is_targeted = not size_reasons and not slice_problems and not dependency_problems
    allowed_fields: set[str] = set()
    if tc_problems:
        allowed_fields.add("test_cases")
    if unowned_reqs:
        allowed_fields.add("stories")

    escalate = not is_targeted
    if is_targeted and allowed_fields:
        retry_input = build_targeted_correction_prompt(
            plan, tc_problems=tc_problems, unowned_reqs=unowned_reqs,
        )

        def patch_problem(payload: object) -> str:
            if not isinstance(payload, dict) or not payload:
                return "Return a non-empty JSON object with only the requested patch field(s)."
            bad = set(payload.keys()) - allowed_fields
            if bad:
                return f"Return only {', '.join(sorted(allowed_fields))} (unauthorized: {', '.join(sorted(bad))})."
            return ""

        try:
            t0 = time.monotonic()
            retry_raw, actual_planner, retry_sid = run_llm_fn(
                planner, retry_input, cwd=ROOT, allowed_models=allowed_models, role=ModelRole.PLANNER,
                job_type=job_type, job_id=active_job_id, preferred_model=actual_planner,
                response_problem=patch_problem,
                **({"is_ui": is_ui} if is_ui is not None else {}),
                **({"complexity": complexity} if complexity is not None else {}),
            )
            sessions.append({"id": retry_sid, "model": actual_planner})
            patch = json.loads(extract_json_block(retry_raw), strict=False)
            candidate = apply_targeted_plan_patch(plan, patch, allowed_fields=allowed_fields)
            if isinstance(spec, dict):
                candidate = living_spec.merge_spec_into_plan(candidate, spec, risk_result)
            # Revalidate full resulting plan (both test cases and requirement ownership) before accepting.
            remaining_tc = tc.plan_problems(candidate) if tc_problems else []
            remaining_unowned: list[str] = []
            if unowned_reqs and isinstance(spec, dict) and (spec.get("functional_requirements") or spec.get("requirements")):
                try:
                    from orchestrator import job_parts
                    recheck = job_parts.preview({
                        "job_id": active_job_id or "preview",
                        "status": "planned",
                        "spec": spec,
                        "plan": candidate,
                    })
                    remaining_unowned = [
                        str(r.get("id")) for r in ((recheck or {}).get("requirements") or [])
                        if r.get("state") == "unowned"
                    ]
                except Exception:
                    # Fail closed: if requirement ownership cannot be validated, escalate rather than accepting.
                    remaining_unowned = ["validation_error"]
            if remaining_tc or remaining_unowned:
                escalate = True
                why = []
                if remaining_tc:
                    why.append("test case issues")
                if remaining_unowned:
                    why.append("unowned requirements")
                print(f"      - Targeted correction left {' and '.join(why)}; escalating to bounded broader replanning...", flush=True)
            else:
                plan = candidate
                llm_output = json.dumps(plan, indent=2, ensure_ascii=False)
                print(f"      - Targeted plan correction applied in {time.monotonic() - t0:.1f}s.", flush=True)
                return plan, llm_output, actual_planner, sessions
        except Exception as e:
            escalate = True
            print(f"\033[1;93m      - Targeted plan correction failed ({e}); escalating to bounded broader replanning...\033[0m", flush=True)

    if escalate:
        combined_feedback = "\n\n".join(replan_blocks)
        base_plan_json = json.dumps(plan, indent=2, ensure_ascii=False)
        fallback_intent = living_spec.intent_comparison_block(
            raw_input=raw_input_text, spec=spec, job=job,
            assigned_requirement_ids=((job or {}).get("story") or {}).get("covers") if isinstance(job, dict) else None,
        )
        retry_input = (
            f"{prompt_template}\n\n{fallback_intent}### ORIGINAL REQUEST ###\n{raw_input_text}{extra_input}\n\n"
            f"### YOUR PREVIOUS PLAN ###\n{base_plan_json}\n\n{combined_feedback}"
        )
        try:
            retry_raw, actual_planner, retry_sid = run_llm_fn(
                planner, retry_input, cwd=ROOT, allowed_models=allowed_models, role=ModelRole.PLANNER,
                job_type=job_type, job_id=active_job_id, preferred_model=actual_planner,
                response_problem=strict_plan_check,
                **({"is_ui": is_ui} if is_ui is not None else {}),
                **({"complexity": complexity} if complexity is not None else {}),
            )
            sessions.append({"id": retry_sid, "model": actual_planner})
            llm_output = extract_json_block(retry_raw)
            plan = normalize_plan_dict(
                json.loads(llm_output, strict=False),
                default_title=title_input,
                default_summary=raw_input_text.splitlines()[0] if raw_input_text else "",
                job_type=job_type,
            )
            if isinstance(spec, dict):
                plan = living_spec.merge_spec_into_plan(plan, spec, risk_result)
            llm_output = json.dumps(plan, indent=2, ensure_ascii=False)
        except Exception as e:
            print(f"\033[1;91m      - Plan quality re-plan failed: {e}\033[0m")
    return plan, llm_output, actual_planner, sessions


def main(args_override: list[str] | None = None) -> None:
    """Plan a new job, or re-plan an existing one (`--update`). A re-plan changes a job that may be running, so it takes the job's
    controlling-run lease first (controller_lease) and is refused, changing nothing, while another run controls the job."""
    probe = argparse.ArgumentParser(add_help=False)
    probe.add_argument("--update")
    target = probe.parse_known_args(args_override)[0].update
    if not target or not Path(target).is_file():
        return _plan(args_override)
    from orchestrator import controller_lease
    with controller_lease.controlling(Path(target).resolve(), say=lambda text: print(f"\n{text}", flush=True)) as held:
        if not held:
            raise SystemExit(2)
        return _plan(args_override)


def _plan(args_override: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("job_type", choices=["bug", "feature", "design", "coverage", "quick"])
    parser.add_argument("--planner")
    parser.add_argument("--builder")
    parser.add_argument("--reviewer")
    parser.add_argument("--preset", choices=PRESETS.keys())
    parser.add_argument("--no-dispatch", action="store_true")
    parser.add_argument("--branch-mode", type=normalize_branch_mode, choices=BRANCH_MODE_CHOICES)
    parser.add_argument("--branch", help="Manual branch name override")
    parser.add_argument("--allowed-models", help="Comma-separated list of allowed models. No other model is used")
    parser.add_argument("--models-automatic", action="store_true", help="The list is what was ready, not a choice: others may stand in when it fails")
    parser.add_argument("--allowed-machines", help="Comma-separated list of allowed machines")
    parser.add_argument("--yolo", action="store_true", help="Automate post-implementation steps (e.g. distribution)")
    parser.add_argument("--spec-file", help="Path to a file containing the feature/bug/coverage spec")
    parser.add_argument("--intake-file", type=Path, help="What New job's Continue read and the person answered (intake.py), as JSON")
    parser.add_argument("--stitch", action="store_true", help="Enable Google Stitch AI design phase")
    parser.add_argument("--feedback", help="User feedback for design or plan revision")
    parser.add_argument("--revision-brief-file", type=Path, help="Saved job brief for a plan revision")
    parser.add_argument("--update", help="Path to an existing job JSON to update/re-plan")
    parser.add_argument("--free", action="store_true", help="Restrict allowed models to free models only (cost_factor == 0.0)")
    parser.add_argument("--feature", help="Put the new job under this feature (its id)")
    parser.add_argument("--epic", help="This job plans that epic (its id): it takes the place of the epic's waiting job")
    parser.add_argument("--replaces", help="This job plans that waiting backlog job (its id): it takes its place")
    parser.add_argument("--freestyle", action="store_true",
                        help="The request is in the person's own words with no job type chosen: plan it as a feature, and ask first if it's unclear")
    # Set by "Build the plan" (orchestrator/plan_run.py): the run this job belongs to.
    parser.add_argument("--plan-run", help=argparse.SUPPRESS)
    parser.add_argument("--summary", help="Summary or area of focus for the job (skips interactive input prompt if provided)")
    parser.add_argument("--corrective", action="store_true", help="This re-plan only corrects the plan against review findings: the job's approved spec is kept, not synthesised again")
    parser.add_argument("--architect-round", type=int, default=1, help="Which round of the Senior Architect's review this plan is (2: re-planned with its suggestions, verified once more; oversight.MAX_ROUNDS)")
    args = parser.parse_args(args_override)

    if args.revision_brief_file is not None:
        if not args.update:
            parser.error("A revision brief requires an existing job to update.")
        try:
            revised_brief = args.revision_brief_file.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            parser.error("Could not read the saved brief for this revision.")
        if not revised_brief:
            parser.error("Save the brief before revising the plan.")
        args.feedback = (
            "Revise the plan to match the edited job brief below. Use the edited brief as the current "
            "scope and acceptance criteria where it differs from the previous plan.\n\n" + revised_brief
        )

    existing_job = None
    if args.update:
        job_path = Path(args.update)
        if job_path.exists():
            existing_job = read_json(job_path)
            print(f"      - Updating existing job: {existing_job.get('job_id')}")
    # A re-plan is a candidate: it replaces the job's plan only once the approved requirements still hold (see "the previous plan is kept").
    replan_stop: dict | None = None
    if existing_job:
        required_resources.record(existing_job)  # what the last review found missing outlives that review
        plan_edit.completed_keys(existing_job)  # every finished task has its id before the plan is copied and replanned
    previous_done = set(plan_edit._done(existing_job)) if existing_job else set()  # by position in the plan as it stands now
    previous_state = copy.deepcopy({k: existing_job.get(k) for k in ("plan", "spec", "verification", "plan_approval")}) if existing_job else {}

    # A re-plan keeps the job's own choices; only what is passed explicitly changes them.
    # (Otherwise the first re-plan resets a free-only or restricted job to the paid defaults.)
    saved = existing_job or {}
    team = team_role_settings()

    def chosen(role: str) -> str:
        """Passed in, else the job's own, else a preset, else the AI tools page's choice; "auto" picks per job below."""
        return (getattr(args, role) or saved.get(role) or (PRESETS[args.preset][role] if args.preset else "")
                or team.get(role) or AUTO)

    planner, builder, reviewer = chosen("planner"), chosen("builder"), chosen("reviewer")
    freestyle = bool(args.freestyle or saved.get("freestyle"))  # kept through re-plans
    # Intake (New job's Continue): the answers count as questions already asked, so planning starts after them.
    intake_seen: dict = {}
    if args.intake_file:
        try:
            from orchestrator import intake as intake_mod
            intake_seen = intake_mod.clean_intake(json.loads(Path(args.intake_file).read_text(encoding="utf-8")))
        except (OSError, ValueError):
            intake_seen = {}
    intake_history = []
    if intake_seen:
        from datetime import datetime as _datetime
        from orchestrator import intake as intake_mod
        intake_history = intake_mod.clarification_entries(intake_seen, _datetime.now().isoformat())
    yolo_enabled = bool(args.yolo or saved.get("yolo") or saved.get("is_yolo"))
    existing_raw_input = existing_job_raw_input(existing_job, args.feedback or "")
    if existing_job:
        from orchestrator import references
        existing_raw_input = references.without_removed(existing_raw_input, existing_job)

    # Load spec from file or URL if provided
    file_spec_content = ""
    if args.spec_file:
        spec_str = args.spec_file.strip("'\"")
        if spec_str.startswith(("http://", "https://")):
            print(f"      - Fetching spec from URL: {spec_str}")
            try:
                import urllib.request
                from orchestrator.tls import verified_context
                # Add User-Agent to avoid being blocked by some sites (like ChatGPT share links)
                req = urllib.request.Request(spec_str, headers={'User-Agent': 'Mozilla/5.0'})
                with urllib.request.urlopen(req, timeout=10, context=verified_context()) as response:
                    file_spec_content = response.read().decode("utf-8")
                print(f"      - Successfully fetched {len(file_spec_content)} characters.")
            except Exception as e:
                print(f"⚠️  Failed to fetch URL: {e}")
        else:
            spec_path = Path(spec_str)
            if not spec_path.is_absolute():
                spec_path = ROOT / spec_path
            if spec_path.exists():
                print(f"      - Loading spec from file: {spec_path}")
                file_spec_content = spec_path.read_text(encoding="utf-8")
            else:
                print(f"⚠️  Spec file not found: {spec_path}")

    # Model Selection
    all_models = sorted(list(SUPPORTED_MODELS))
    from orchestrator.project_setup import models_ready_here, refresh_ready_models
    refresh_ready_models(ROOT)  # the computer set up in the app follows the AI tools ready on it
    args.free = args.free or free_only_testing()
    if args.free:
        from model_registry import get_free_models
        ready_here = set(models_ready_here(ROOT))  # installed isn't enough: a signed-out tool would only fail
        free_models = [m.id for m in get_free_models() if m.id in ready_here]
        if not free_models:
            print("\n\033[1;91m⚠️  ERROR: Free models only was chosen, but no free model is set up.\033[0m")
            print("\033[90m(Install OpenCode for free hosted models, or turn off Free models only.)\033[0m")
            sys.exit(1)
        allowed_models, models_automatic = free_models, True  # free_only is the limit; the list is what is ready now
        print(f"      - Free-models-only mode active: Restricted to {len(allowed_models)} free models: {', '.join(allowed_models)}")
    elif args.allowed_models:
        allowed_models = args.allowed_models.split(",")
        models_automatic = args.models_automatic or (saved.get("models_automatic") is True and set(allowed_models) == set(saved.get("allowed_models") or []))
    elif saved.get("allowed_models"):
        allowed_models, models_automatic = list(saved["allowed_models"]), saved.get("models_automatic") is True
    else:
        footer = (
            "[\033[1;96mA\033[0m] Select All  [\033[1;92mF\033[0m] Free Only  [\033[1;93mN\033[0m] Deselect All  [\033[1;91mB\033[0m] Back"
        )
        from model_registry import get_all_models, runnable_here
        usable = [m.id for m in get_all_models() if runnable_here(m)]
        # A model no machine has switched on would only be refused later; one this computer can't run fails the plan.
        usable_defaults = [m for m in DEFAULT_FALLBACKS if m in usable]
        runnable = models_machines_can_run(usable_defaults, load_machines())
        if not runnable and not interactive():
            if usable_defaults:
                print("ℹ️  Planning with models ready on this computer. To schedule the job, enable one of its models on an eligible worker.")
                runnable = usable_defaults
            else:
                print("\n\033[1;91m⚠️  ERROR: No AI tool or API key is ready on this computer right now.\033[0m")
                print("\033[90m(Sign in to an AI tool under AI tools or add an API key in Settings.)\033[0m")
                sys.exit(1)
        if DEFAULT_FALLBACKS and not runnable:
            print("\033[1;93m⚠️  None of the models you can use is switched on for a machine, so this job will not be able to start.\033[0m")
            print("\033[90m(Turn a model on for a machine under Machines, then run the job again.)\033[0m")
        allowed_models = prompt_checkbox("select models", all_models, runnable or DEFAULT_FALLBACKS, footer=footer)
        models_automatic = set(allowed_models) == set(runnable or DEFAULT_FALLBACKS)  # nobody changed what was ready
    
    if not allowed_models:
        print("\n\033[1;91m⚠️  ERROR: No AI models selected.\033[0m")
        print("A job requires at least one LLM to perform planning and code generation.")
        print("\033[90m(Run with --allowed-models <ids> or select models in the interactive prompt.)\033[0m")
        sys.exit(1)
        
    note_automatic_models({"allowed_models": allowed_models, "models_automatic": models_automatic})

    # Auto: the best usable model for each role, for this job's brief and the models it may use.
    auto_roles = [role for role, value in (("planner", planner), ("builder", builder), ("reviewer", reviewer)) if value == AUTO]
    auto_assignment = None
    if auto_roles:
        profile = profile_job(args.job_type, f"{args.summary or existing_raw_input}\n{file_spec_content}")
        picks = auto_assign_roles(allowed_models, profile)
        if not picks and args.free:
            print("\n\033[1;91m⚠️  ERROR: None of the free models can run on this computer right now.\033[0m")
            print("\033[90m(Install or sign in to OpenCode, or turn off Free models only.)\033[0m")
            sys.exit(1)
        if picks:
            planner, builder, reviewer = (picks[r] if v == AUTO else v for r, v in
                                          (("planner", planner), ("builder", builder), ("reviewer", reviewer)))
            auto_assignment = {"roles": {role: picks[role] for role in auto_roles}, "complexity": profile.complexity,
                               "reasons": profile.reasons}
            print(f"      - Auto picked {', '.join(f'{r} {picks[r]}' for r in auto_roles)} ({profile.complexity} job: {'; '.join(profile.reasons)})")

    # Ensure initial choices are within allowed set (resolve aliases first)
    p_meta = get_model(planner)
    b_meta = get_model(builder)
    r_meta = get_model(reviewer)
    
    planner = p_meta.id if p_meta else planner
    builder = b_meta.id if b_meta else builder
    reviewer = r_meta.id if r_meta else reviewer

    if planner not in allowed_models:
        best_planners = get_prioritized_models(role=ModelRole.PLANNER, allowed_models=allowed_models)
        planner = best_planners[0] if best_planners else allowed_models[0]
    if builder not in allowed_models:
        best_builders = get_prioritized_models(role=ModelRole.BUILDER, allowed_models=allowed_models)
        builder = best_builders[0] if best_builders else allowed_models[0]
    if reviewer not in allowed_models:
        best_reviewers = get_prioritized_models(role=ModelRole.REVIEWER, allowed_models=allowed_models)
        reviewer = best_reviewers[0] if best_reviewers else allowed_models[0]

    # Machine Selection
    machines_config = load_machines()
    if not machines_config:
        print("\n\033[1;91m⚠️  ERROR: No worker machines configured or enabled.\033[0m")
        print("A job requires at least one worker machine to execute build and test tasks.")
        print("\033[90m(Configure machines in .orchestrator/config/machines.json or use the wizard.)\033[0m")
        sys.exit(1)

    machine_names = sorted([m["name"] for m in machines_config])
    if args.allowed_machines:
        allowed_machines = args.allowed_machines.split(",")
    elif saved.get("allowed_machines"):
        allowed_machines = list(saved["allowed_machines"])
    else:
        print("\nMachine Selection (restrict workflow to these computers):")
        initial_machines = [m["name"] for m in machines_config if m.get("enabled", True)]
        allowed_machines = prompt_checkbox("Select allowed machines:", machine_names, initial_machines)
    
    if not allowed_machines:
        print("\n\033[1;91m⚠️  ERROR: No machines selected.\033[0m")
        print("A job requires at least one machine to be selected for the fleet.")
        print("\033[90m(Run with --allowed-machines <names> or select machines in the interactive prompt.)\033[0m")
        sys.exit(1)

    branch_mode = args.branch_mode or saved.get("branch_mode")
    if not branch_mode and existing_job and saved.get("branch"):
        branch_mode = "current"
    if not branch_mode:
        if args.job_type == "coverage":
            branch_mode = "current"
        else:
            labels = [
                "new (creates a new branch automatically)",
                "current (use existing branch + git pull)",
                "manual (no git actions; skip checkout/pull)"
            ]
            branch_mode = prompt_radio("Branch selection:", labels, labels[0])
    branch_mode = normalize_branch_mode(branch_mode)

    selected_branch = args.branch or (saved.get("branch") if branch_mode == "current" else None)
    if branch_mode == "current" and not selected_branch:
        import subprocess
        selected_branch = subprocess.check_output(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=str(ROOT)).decode("utf-8").strip()
        print(f"      - Using current branch: {selected_branch}")
        
    if branch_mode == "current" and selected_branch:
        try:
            import subprocess
            # Check if upstream exists and how many commits we are ahead
            upstream_res = subprocess.run(
                ["git", "rev-parse", "--abbrev-ref", "@{u}"],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                check=False
            )
            if upstream_res.returncode == 0:
                upstream = upstream_res.stdout.strip()
                ahead_count = int(subprocess.check_output(
                    ["git", "rev-list", "--count", f"{upstream}..{selected_branch}"],
                    cwd=str(ROOT)
                ).decode("utf-8").strip())
                if ahead_count > 10:
                    print(f"\n\033[1;93m⚠️  WARNING: Your local branch '{selected_branch}' is ahead of '{upstream}' by {ahead_count} commits.\033[0m")
                    print("   If you proceed, your Pull Request will include all of these commits and files,")
                    print("   which may cause the GitHub PR diff to exceed limits (300+ files) or clutter the review.")
                    print("   Consider rebasing/merging first, or using 'new' branch mode.")
        except Exception:
            pass
    elif branch_mode == "manual":
        selected_branch = None
        print("      - No branch will be assigned (Builder will skip Git operations).")
    elif branch_mode == "new":
        # Keep an already-created branch on re-plan; otherwise the scheduler/builder creates one from the job ID.
        selected_branch = saved.get("branch") if existing_job else None
        if args.no_dispatch:  # planning only: nothing is checked out or created yet
            print("      - No branch is created while planning; one is made when the job starts building.")
        else:
            print("      - A new branch will be created automatically.")

    print("\n" + "="*40)
    print(f"   CREATING NEW {args.job_type.upper()}")
    print("="*40)

    title_input = ""
    raw_input_text = ""
    extra_input = ""
    
    if args.job_type == "quick":
        print("\n" + "="*40)
        print(f"   CREATING QUICK PROMPT JOB")
        print("="*40)
        
        if args.summary:
            instructions = args.summary
        elif existing_raw_input:
            instructions = existing_raw_input
        else:
            flush_stdin()
            instructions = prompt_multiline("What would you like to change or improve?")
        if not instructions.strip():
            raise ValueError("No input provided.")
            
        summary = instructions.split("\n")[0][:60]
        if len(instructions.split("\n")[0]) > 60: summary += "..."
        
        plan = {
            "title": f"Quick: {summary}",
            "summary": summary,
            "instructions": instructions,
            "likely_files": [],
            "acceptance_criteria": ["Implementation matches provided instructions."]
        }
        
        # Fast track: one planner call turns the instruction into a short plan and test cases, with no questions,
        # verifier or approval, so the job still starts at once. If it fails, the instruction alone is the plan.
        print(f"[1/3] Fast-tracking a plan and test cases using {planner}...", flush=True)
        fast, actual_planner, llm_sessions, fast_note = fast_track_quick_plan(instructions, planner=planner, allowed_models=allowed_models)
        if fast:
            fast_summary = fast.pop("plan_summary", "")
            plan.update(fast)
            if fast_summary:
                plan["summary"] = fast_summary
            problems = tc.plan_problems(plan) if plan.get("test_cases") else []
            if problems:
                plan["test_case_problems"] = problems
            print(f"      - {len(plan['tasks'])} task(s), {len(plan.get('test_cases') or [])} test case(s).", flush=True)
        else:
            print(f"      - {fast_note}", flush=True)

        title = plan["title"]
        body = build_quick_issue_body(plan, yolo=yolo_enabled)
        labels = ["job:quick", "status:planned"]

        # No verifier and no approval: the job and its one issue are created below and start right away.
        job_id_kind = "quick"
        verification = None
        verification_required = False
        job_type = "quick-fix"
        raw_input_text = instructions
        clarification = None
        clarification_history = []
        last_manual_logs = []
        needs_test_cases = bool(plan.get("test_cases"))

    else:
        if file_spec_content:
            print("\nSpec loaded successfully.")
            if args.summary:
                raw_input_text = f"{file_spec_content}\n\n### ADDITIONAL CONTEXT / OVERRIDES ###\n{args.summary}"
            elif existing_job or web_run():
                raw_input_text = file_spec_content
            else:
                flush_stdin()
                additional = prompt_multiline("Additional Context / Overrides (optional):")
                if additional.strip():
                    raw_input_text = f"{file_spec_content}\n\n### ADDITIONAL CONTEXT / OVERRIDES ###\n{additional}"
                else:
                    raw_input_text = file_spec_content
        elif args.summary:
            if args.job_type == "bug":
                raw_input_text = f"SUMMARY: {args.summary}\n\nREPRO STEPS:\n\nEXPECTED BEHAVIOR:"
            elif args.job_type == "coverage":
                raw_input_text = f"COVERAGE FOCUS: {args.summary}\n\nSUBSYSTEMS: {args.summary}"
            elif args.stitch or args.job_type == "design":
                raw_input_text = f"DESIGN VISION: {args.summary}\nPREFERRED VIBE: minimalist"
            else:
                raw_input_text = f"VISION: {args.summary}"
        elif existing_raw_input:
            raw_input_text = existing_raw_input
        else:
            flush_stdin()
            if args.job_type == "bug":
                summary = prompt_multiline("Summary / Area Of Focus:")
                repro = prompt_multiline("Repro Steps (one per line, optional):")
                expected = prompt_multiline("Expected Behavior (optional):")
                raw_input_text = f"SUMMARY: {summary}\n\nREPRO STEPS:\n{repro}\n\nEXPECTED BEHAVIOR:\n{expected}"
            elif args.job_type == "coverage":
                summary = prompt_multiline("Summary / Area Of Focus:")
                subsystems = prompt_multiline("Specific Subsystems To Audit (optional):")
                raw_input_text = f"COVERAGE FOCUS: {summary}\n\nSUBSYSTEMS: {subsystems}"
            elif args.stitch or args.job_type == "design":
                vision = prompt_multiline("Design Vision & Requirements (describe the feature, UX goals, and any specific constraints):")
                
                vibe_options = [
                    "minimalist (clean, focused, white space)",
                    "glassmorphism (frosted glass, depth, vibrant colors)",
                    "brutalist (bold, raw, high contrast)",
                    "high-energy (animations, playful, dynamic)",
                    "gothic-noir (dark, moody, elegant)",
                    "custom (type your own vibe)"
                ]
                vibe_choice = prompt_radio("Select Aesthetic Vibe:", vibe_options, "minimalist (clean, focused, white space)", clear_screen=False)
                
                vibe = "minimalist"
                if "custom" in vibe_choice:
                    print("\n    (Enter a custom design style, e.g., 'Cyberpunk 2077', 'Soft UI')")
                    vibe = input("\033[1;96m    Custom Vibe:\033[0m ").strip()
                else:
                    vibe = vibe_choice.split(" ")[0]
                
                raw_input_text = f"DESIGN VISION: {vision}\nPREFERRED VIBE: {vibe}"
            else:
                vision = prompt_multiline("Feature Vision & Requirements (describe the feature and acceptance criteria):")
                raw_input_text = f"VISION: {vision}"

        if title_input.strip():
            extra_input += f"\n\nTITLE OVERRIDE: {title_input}"

        last_manual_logs = []
        if args.job_type == "bug":
            # ... (rest of log logic)
            pass

        if not raw_input_text.strip():
            raise ValueError("No input provided.")

    if args.job_type == "coverage" and not existing_job and architecture.is_codeless(ROOT):
        print("❌ This project has no source files or package manifests yet. Build your first feature before starting a test coverage job.", flush=True)
        sys.exit(1)

    planning_context = {
        "job_id": f"new-{args.job_type}",
        "title": f"Planning {args.job_type.capitalize()}",
        "allowed_models": allowed_models or [],
        "allowed_machines": allowed_machines or [],
        "actual_planner_used": planner
    }
    try:
        prd_doc = prd.Prd(ROOT, ROOT / ".orchestrator")
        current_prd_text = prd_doc.read() if prd_doc.exists() else ""
    except Exception:
        current_prd_text = ""
    try:
        current_arch_record = architecture.read_record(ROOT)
    except Exception:
        current_arch_record = None
    linked_feature_record = None
    active_feature_id = args.feature or (existing_job or {}).get("feature")
    if active_feature_id:
        try:
            from orchestrator import features as feature_store
            linked_feature_record = feature_store.get(feature_store.load(ROOT / ".orchestrator"), active_feature_id)
        except Exception:
            linked_feature_record = None
    try:
        from orchestrator import analytics
        kpi_policy = analytics.resolve_kpi_setup_policy(ROOT / ".orchestrator", consume=not bool(existing_job))
    except Exception:
        kpi_policy = None

    # A part of a larger job (a deferred story, or a replan of one) inherits that job's intent and non-goals.
    lineage_block, lineage_inherited = "", None
    try:
        from orchestrator import job_lineage
        lineage_source = existing_job if existing_job and job_lineage.parent_id(existing_job) else (
            job_lineage.find(PROJECT_CONFIG.runtime_dir, args.replaces) if args.replaces else None)
        if lineage_source:
            lineage_block, lineage_inherited = job_lineage.context(PROJECT_CONFIG.runtime_dir, lineage_source)
    except Exception as exc:
        print(f"      - Couldn't read the job this is part of ({exc}); planning it on its own.", flush=True)

    spec: dict = {}
    risk_result: dict = {}
    with StatusBar(planning_context, is_processing=True):
        if args.job_type == "quick":
            spec = living_spec.normalize(
                plan,
                raw_input=raw_input_text,
                prd_text=current_prd_text,
                arch_record=current_arch_record,
                root=ROOT,
                feature_record=linked_feature_record,
                kpi_policy=kpi_policy,
                previous_spec=(existing_job or {}).get("spec"),
            )
            risk_result = risk_engine.evaluate(spec, root=ROOT)
        else:  # a quick job is its own plan (see above)
            print_phase("planning")
        
            prompt_file = "planner_bug.md"
            if args.stitch:
                prompt_file = "designer.md"
            elif args.job_type == "feature":
                prompt_file = "planner_feature.md"
            elif args.job_type == "coverage":
                prompt_file = "planner_coverage.md"
            elif args.job_type == "design":
                prompt_file = "designer.md"
            
            prompt_template = (PROMPTS_DIR / prompt_file).read_text(encoding="utf-8")
        
            revision_context = ""
            if existing_job and args.feedback:
                prev_plan = existing_job.get("plan", {})
                revision_context = f"\n\n### PREVIOUS DESIGN/PLAN ###\n{json.dumps(prev_plan, indent=2)}\n\n### USER FEEDBACK ###\n{args.feedback}\n"
            if existing_job:  # what the person added after the job was made: its request only names what it was made with
                from reference_artifacts import reference_context
                revision_context += reference_context(existing_job, added_since_planned=True)
        
            # Feature, bug and coverage plans must specify test cases tied to real tests (enforced below).
            needs_test_cases = args.job_type in ("feature", "bug", "coverage") and not args.stitch
            test_case_context = ""
            if needs_test_cases:
                test_case_context = tc.PLANNER_INSTRUCTIONS + "\n" + tc.allowed_checks_block(PROJECT_CONFIG) + "\n" + tc.library_index(
                    ROOT, query=raw_input_text, likely_files=boundaries.plan_files((existing_job or {}).get("plan")),
                    invariants=boundaries.relevant_invariants(
                        boundaries.of_record(architecture.load_decision(ROOT))["invariants"], raw_input_text))
                prompt_template = f"{prompt_template}\n{test_case_context}"
            # The product's own documents (brief, use cases and non-goals, journey, screens, decisions, plan) come first,
            # so each plan is judged against what the product is for. It is part of the template, so retries keep it.
            product_context = prd.context_block(ROOT)
            if product_context:
                prompt_template = f"{prompt_template}\n{product_context}"
            from orchestrator import local_references, references
            if project_refs := references.project_index(OUTPUT_DIR.parent, existing_job):
                prompt_template = f"{prompt_template}\n{project_refs}"
            if still_missing := required_resources.planning_block(existing_job):
                prompt_template = f"{prompt_template}\n{still_missing}"
            if local_references.mentioned(raw_input_text + revision_context):
                prompt_template += ("\nA job's files and folders on a computer limit where it can run. When only some tasks need one, list its "
                                    'id in those tasks\' "references" (an array of strings); the others may then run elsewhere.\n')
            # The approved architecture is a constraint on every plan; an undecided new project gets a warning instead of a silent pick.
            arch_context = architecture.context_block(ROOT, "planner")
            if arch_context:
                prompt_template = f"{prompt_template}\n{arch_context}"
            # The accepted product decisions that concern this job (by id, with why), not the whole record.
            decision_context = decisions.context_block(decisions.load(decisions.runtime_for(ROOT)),
                                                       {**(existing_job or {}), "feature": active_feature_id, "id": (existing_job or {}).get("job_id")})
            if decision_context:
                prompt_template = f"{prompt_template}\n{decision_context}"
            # Which module should own this request, what it may depend on, and what already exists (boundaries.py).
            module_context = boundaries.planning_block(ROOT, raw_input_text) + reuse_brief.simplicity_block("planner", existing_job)
            prompt_template = f"{prompt_template}\n{module_context}"
            lessons_context = ""
            try:
                from orchestrator import experience_loop
                lessons_context = experience_loop.relevant_lessons_block(ROOT, query=raw_input_text, role="planner")
                if lessons_context:
                    prompt_template = f"{prompt_template}\n{lessons_context}"
            except Exception:
                pass
            docs_context = project_docs.context_block(ROOT)
            if docs_context:
                prompt_template = f"{prompt_template}\n{docs_context}"
            design_context = ""
            try:
                from orchestrator import design_system
                design_role = "designer" if (args.stitch or args.job_type == "design") else "planner"
                # As raw_input, so attached logs don't count as the request and its "look and feel" line is read.
                design_job = {"type": args.job_type, **(existing_job or {}),
                              "raw_input": (existing_job or {}).get("raw_input") or raw_input_text}
                design_context = design_system.context_block(ROOT, design_role, job=design_job)
                if design_context:
                    prompt_template = f"{prompt_template}\n{design_context}"
            except Exception:
                design_context = ""
            try:
                from orchestrator import parallel_mece
                peer_lanes = parallel_mece.lane_context(
                    parallel_mece.load_active_peers(
                        PROJECT_CONFIG.runtime_dir / "jobs",
                        current_job_id=(existing_job or {}).get("job_id"),
                        current_job=existing_job,
                    ),
                    role="planner",
                )
            except Exception:
                peer_lanes = ""
            if peer_lanes:
                prompt_template = f"{prompt_template}\n{peer_lanes}"
            if lineage_block:  # a part: what the job it belongs to asks for and rules out
                prompt_template = f"{prompt_template}\n{lineage_block}"
            # Every question asked and answered so far, so a re-plan (and a follow-up question) builds on all of them.
            asked_so_far = (existing_job or {}).get("clarification_history") or intake_history
            if asked_so_far:
                revision_context += f"\n\n{format_clarification_history(asked_so_far)}\n"
            if freestyle:
                revision_context += new_job_form.freestyle_note(len(asked_so_far))

            use_two_pass = args.job_type == "feature" and not args.stitch
            spec_prompt_template = ""
            pass_b_prompt_template = prompt_template
            if use_two_pass:
                spec_prompt_template = (PROMPTS_DIR / "planner_spec.md").read_text(encoding="utf-8")
                for ctx_block in (test_case_context, product_context, arch_context, module_context, lessons_context, docs_context, design_context, peer_lanes, lineage_block):
                    if ctx_block:
                        spec_prompt_template = f"{spec_prompt_template}\n{ctx_block}"
                # Pass B already receives the distilled LivingFeatureSpec in pass_b_block; avoid re-sending full project_docs.
                pass_b_base = (PROMPTS_DIR / prompt_file).read_text(encoding="utf-8")
                for ctx_block in (test_case_context, product_context, arch_context, module_context, lessons_context, design_context, peer_lanes, lineage_block):
                    if ctx_block:
                        pass_b_base = f"{pass_b_base}\n{ctx_block}"
                pass_b_prompt_template = pass_b_base

            # If re-planning purely to incorporate Senior Architect verification suggestions on Pass B tasks, reuse Pass A spec.
            # A re-plan that only corrects the plan (an architect round, or a system-made correction: --corrective) keeps the approved
            # spec as it is; a person's own change is the one thing that may rewrite it.
            reuse_existing_spec = bool(use_two_pass and existing_job and (args.architect_round > 1 or args.corrective)
                                       and not existing_job.get("user_scope_amendment_pending")
                                       and isinstance(existing_job.get("spec"), dict))

            # Where the request's own words lead in the project; without a match, a compact list of the workspace's files.
            if "Workspace files" not in extra_input and not reuse_existing_spec:
                try:
                    codeless_repo = architecture.is_codeless(ROOT)
                except Exception:
                    codeless_repo = False
                if codeless_repo:
                    try:
                        ws_files = list_workspace_files(ROOT, limit=30)
                    except Exception:
                        ws_files = []
                    listing = ", ".join(ws_files) if ws_files else "(none)"
                    extra_input += (
                        "\n\nWorkspace snapshot: Greenfield repository — no source code or package manifests exist yet. "
                        f"Existing files: {listing}. Use this snapshot directly without re-scanning the directory."
                    )
                else:
                    try:
                        from orchestrator import project_lookup
                        starts = project_lookup.starting_points(ROOT, raw_input_text)
                    except Exception as exc:
                        print(f"      - Couldn't look up where to start in the project ({exc}).", flush=True)
                        starts = ""
                    if starts:
                        extra_input += f"\n\n{starts}"
                    try:
                        ws_files = [] if starts else list_workspace_files(ROOT, limit=60)
                        if ws_files:
                            extra_input += "\n\nWorkspace files (active workspace only):\n- " + "\n- ".join(ws_files)
                    except Exception:
                        pass
            elif reuse_existing_spec and "Workspace snapshot" not in extra_input:
                # Keep a compact greenfield snapshot on revisions/YOLO rounds too so planners don't re-scan an empty repo.
                try:
                    if architecture.is_codeless(ROOT):
                        ws_files = list_workspace_files(ROOT, limit=30)
                        listing = ", ".join(ws_files) if ws_files else "(none)"
                        extra_input += (
                            "\n\nWorkspace snapshot: Greenfield repository — no source code or package manifests exist yet. "
                            f"Existing files: {listing}. Use this snapshot directly without re-scanning the directory."
                        )
                except Exception:
                    pass

            safe_raw_input = re.sub(r"<!--\s*(ctx:(?:begin|end)\b)", r"<!-- literal-\1", raw_input_text)
            planner_intent_block = living_spec.intent_comparison_block(
                raw_input=raw_input_text,
                spec=(existing_job or {}).get("spec") if existing_job else None,
                job=existing_job,
                assigned_requirement_ids=((existing_job or {}).get("story") or {}).get("covers") if existing_job else None,
            )
            planner_raw = living_spec.without_restated(safe_raw_input, planner_intent_block)
            if reuse_existing_spec:
                spec = dict(existing_job["spec"])
                risk_result = risk_engine.evaluate(spec, root=ROOT)
                pass_b_block = living_spec.pass_b_context(spec, risk_result, stated=planner_intent_block)
                llm_input = f"{pass_b_prompt_template}\n{planner_intent_block}{pass_b_block}\nRaw input:\n{planner_raw}{extra_input}{revision_context}\n"
            elif use_two_pass:
                llm_input = living_spec.pass_a_prompt(spec_prompt_template, planner_raw, extra_input=f"{planner_intent_block}{extra_input}", revision_context=revision_context)
            else:
                llm_input = f"{prompt_template}\n\n{planner_intent_block}Raw input:\n{planner_raw}{extra_input}{revision_context}\n"
        
            llm_sessions = []
        
            print(f"\n[1/3] Planning {args.job_type} (Stitch AI Mode: {'Enabled' if args.stitch else 'Off'}) using {planner}...", flush=True)
            if reuse_existing_spec:
                print("[spec] " + json.dumps({"stage": "Pass B · Execution planning", "depth": spec.get("planning_depth", ""), "label": "Planning execution tasks"}), flush=True)
            elif use_two_pass:
                print("[spec] " + json.dumps({"stage": "Pass A · Spec synthesis", "label": "Synthesizing feature spec"}), flush=True)
            initial_check = execution_plan_problem if reuse_existing_spec else spec_or_plan_problem
            from model_router import SIMPLE as _SIMPLE_P, COMPLEX as _COMPLEX_P
            _plan_prof = profile_job(args.job_type, raw_input_text, stitch=args.stitch)
            _plan_comp = "small" if _plan_prof.complexity == _SIMPLE_P else "high" if _plan_prof.complexity == _COMPLEX_P else None
            try:
                from orchestrator import design_system as _ds
                _plan_ui = _ds.is_ui_job(ROOT, job={"type": args.job_type, "raw_input": raw_input_text})
            except Exception:
                _plan_ui = None
            active_job_id = (existing_job or {}).get("job_id") or f"draft-{os.getpid()}-{int(time.time())}"
            llm_raw_output, actual_planner, sid = run_llm(
                planner, llm_input, cwd=ROOT, allowed_models=allowed_models, role=ModelRole.PLANNER,
                job_type=args.job_type, job_id=active_job_id,
                response_problem=initial_check if use_two_pass else None,
                is_ui=_plan_ui, complexity=_plan_comp,
            )
            llm_sessions.append({"id": sid, "model": actual_planner})

            llm_output = extract_json_block(llm_raw_output)
        
            # Print research findings if present
            research_part = llm_raw_output.replace(llm_output, "").strip()
            # Remove markdown noise (fences and leading/trailing markers)
            research_part = re.sub(r"```(?:json|markdown)?", "", research_part).strip()
        
            if research_part:
                print("\n--- Research & Discovery ---")
                print(research_part)
                print("-" * 30 + "\n")

            try:
                raw_parsed = json.loads(llm_output, strict=False)
                plan = normalize_plan_dict(
                    raw_parsed,
                    default_title=title_input,
                    default_summary=raw_input_text.splitlines()[0] if raw_input_text else "",
                    job_type=args.job_type,
                )
            except json.JSONDecodeError:
                print("\n\033[1;91mFAILED TO PARSE PLANNER OUTPUT AS JSON\033[0m")
                print("-" * 40)
                print(llm_output)
                print("-" * 40)
                raise

            has_tasks = isinstance(raw_parsed, dict) and isinstance(raw_parsed.get("tasks"), list) and len(raw_parsed.get("tasks")) > 0
            is_pass_a_only = bool(
                use_two_pass
                and not reuse_existing_spec
                and isinstance(raw_parsed, dict)
                and not has_tasks
                and (raw_parsed.get("pass") == "spec" or "tasks" not in raw_parsed)
            )
            if not reuse_existing_spec:
                spec = living_spec.normalize(
                    raw_parsed if isinstance(raw_parsed, dict) else plan,
                    raw_input=raw_input_text,
                    prd_text=current_prd_text,
                    arch_record=current_arch_record,
                    root=ROOT,
                    feature_record=linked_feature_record,
                    kpi_policy=kpi_policy,
                    previous_spec=(existing_job or {}).get("spec"),
                )
                km = spec.get("kpi_metrics") if isinstance(spec.get("kpi_metrics"), dict) else {}
                if km.get("status") == "recommend_setup_once" and km.get("recommendation"):
                    print(f"      - KPI setup tip (shown once): {km['recommendation']}", flush=True)
                print("[spec] " + json.dumps({"stage": "Pass A · Risk & ambiguity assessment", "depth": spec.get("planning_depth", ""), "label": "Assessing ambiguity & risk"}), flush=True)
                risk_result = risk_engine.evaluate(spec, root=ROOT)

            # Check for clarification needed from planner or Risk Engine (Intent Gate)
            from common import classify_clarification
            clar_kind, clarification = classify_clarification(plan.get("clarification_needed"))
            if clar_kind == "blocking":
                raise RuntimeError(f"Planner blocked: {clarification}")
            if clar_kind == "ignore":
                if clarification:
                    print(f"      - Ignoring non-question planner note: {clarification}")
                clarification = ""
            if not clarification and not risk_result.get("intent_gate_passed") and risk_result.get("clarification_question"):
                # In freestyle mode, respect FREESTYLE_MAX_ROUNDS cap unless there is an explicit conflict
                at_round_cap = freestyle and len(asked_so_far) >= new_job_form.FREESTYLE_MAX_ROUNDS and not risk_result.get("conflicts")
                if not at_round_cap:
                    clarification = risk_result["clarification_question"]

            if clarification:
                intent_state = "Intent gate · conflicting requirements" if risk_result.get("conflicts") else "Intent gate · waiting for clarification"
            else:
                intent_state = f"Intent gate · passed ({risk_result.get('behavior', 'proceed')})"
            print("[gate] " + json.dumps({"state": intent_state, "label": "Evaluating intent gate"}), flush=True)

            clarification_history = existing_job.get("clarification_history", []) if existing_job else list(intake_history)
            if clarification:
                print("\n" + "!"*60)
                print(f"\033[1;93mPAUSED: Planner needs clarification\033[0m")
                print(f"\033[1;96mQuestion:\033[0m {clarification}")
                print("!"*60 + "\n")

                # Inline interactive prompt when running in an interactive terminal; in YOLO mode nobody is waiting, so
                # Orchestrator answers for the person (common.autorespond), up to MAX_AUTO_RESPONSES times a job.
                yolo_on = yolo_enabled
                ask_person = interactive() and not getattr(args, "non_interactive", False) and not yolo_on
                # Except a high-impact or costly one (privacy, access, payments, data): that always waits for the person.
                from common import route_question
                route = route_question(clarification, ROOT)
                auto = not ask_person and not route["material"] and can_autorespond({"yolo": yolo_on, "clarification_history": clarification_history})
                if ask_person or auto:
                    if auto:
                        user_ans = route.get("answer") or auto_answer(clarification)
                        print(f"\n🤖 YOLO autoresponse: the planner asked \"{clarification[:200]}\". Answered: \"{user_ans}\"\n", flush=True)
                    else:
                        print("\033[97m💡 Answer now to revise the plan immediately, or press Enter to pause.\033[0m")
                        try:
                            user_ans = input("\033[1;96mYour Answer (or Enter to pause):\033[0m ").strip()
                        except (EOFError, KeyboardInterrupt):
                            user_ans = ""
                    if user_ans:
                        clarification_history.append({
                            "question": clarification,
                            "answer": user_ans,
                            "timestamp": now_iso(),
                            **({"auto": True, "asker": "planner"} if auto else {}),
                        })
                        print(f"\n      - Re-planning with your answer...", flush=True)
                        clarification_feedback = f"### USER CLARIFICATION ###\nQuestion: {clarification}\nAnswer: {user_ans}\n"
                        active_template = spec_prompt_template if is_pass_a_only else prompt_template
                        clar_intent = living_spec.intent_comparison_block(
                            raw_input=raw_input_text, spec=spec, job=existing_job,
                            assigned_requirement_ids=((existing_job or {}).get("story") or {}).get("covers") if existing_job else None,
                        )
                        recursive_input = f"{active_template}\n\n{clar_intent}### ORIGINAL REQUEST ###\n{raw_input_text}\n\n### PREVIOUS PLAN WITH QUESTION ###\n{llm_output}\n\n{clarification_feedback}\nPlease update the plan JSON to address the user's clarification and proceed."
                        try:
                            new_llm_raw_output, actual_planner, sid = run_llm(planner, recursive_input, cwd=ROOT, allowed_models=allowed_models, role=ModelRole.PLANNER, job_type=args.job_type, job_id=active_job_id, preferred_model=actual_planner, response_problem=spec_or_plan_problem if use_two_pass else None, is_ui=_plan_ui, complexity=_plan_comp)
                            llm_sessions.append({"id": sid, "model": actual_planner})
                            llm_output = extract_json_block(new_llm_raw_output)
                            raw_parsed = json.loads(llm_output, strict=False)
                            plan = normalize_plan_dict(
                                raw_parsed,
                                default_title=title_input,
                                default_summary=raw_input_text.splitlines()[0] if raw_input_text else "",
                                job_type=args.job_type,
                            )
                            has_tasks = isinstance(raw_parsed, dict) and isinstance(raw_parsed.get("tasks"), list) and len(raw_parsed.get("tasks")) > 0
                            is_pass_a_only = bool(
                                use_two_pass
                                and isinstance(raw_parsed, dict)
                                and not has_tasks
                                and (raw_parsed.get("pass") == "spec" or "tasks" not in raw_parsed)
                            )
                            spec = living_spec.normalize(
                                raw_parsed if isinstance(raw_parsed, dict) else plan,
                                raw_input=raw_input_text,
                                prd_text=current_prd_text,
                                arch_record=current_arch_record,
                                root=ROOT,
                                feature_record=linked_feature_record,
                                kpi_policy=kpi_policy,
                                previous_spec=(existing_job or {}).get("spec"),
                            )
                            risk_result = risk_engine.evaluate(spec, root=ROOT)
                            clar_kind, clarification = classify_clarification(plan.get("clarification_needed"))
                            if clar_kind == "blocking":
                                raise RuntimeError(f"Planner blocked: {clarification}")
                            if clar_kind == "ignore":
                                clarification = ""
                            if not clarification:
                                print(f"      - Plan revised successfully! Proceeding...")
                        except Exception as e:
                            print(f"\033[1;91m      - Re-planning attempt failed: {e}\033[0m")

            # --- PASS B: REPOSITORY-AWARE EXECUTION PLANNING ---
            # Runs when Pass A produced a Living Feature Spec without tasks and the Intent Gate passed (no blocking clarification).
            if use_two_pass and not reuse_existing_spec and not is_pass_a_only and not clarification:
                print(f"      - Single-pass fast-track: Pass A synthesized both Living Feature Spec and execution tasks (skipping Pass B).", flush=True)
            if is_pass_a_only and not clarification:
                print("[spec] " + json.dumps({"stage": "Pass B · Execution planning", "depth": spec.get("planning_depth", ""), "label": "Planning execution tasks"}), flush=True)
                print(f"      - Pass A Intent Gate passed ({risk_result.get('behavior', 'proceed')}). Running Pass B execution planner with {planner}...", flush=True)
                pass_b_revision = revision_context
                if clarification_history and not asked_so_far:
                    pass_b_revision += f"\n\n{format_clarification_history(clarification_history)}\n"
                pass_b_intent = living_spec.intent_comparison_block(
                    raw_input=raw_input_text, spec=spec, job=existing_job,
                    assigned_requirement_ids=((existing_job or {}).get("story") or {}).get("covers") if existing_job else None,
                )
                pass_b_block = living_spec.pass_b_context(spec, risk_result, stated=pass_b_intent)
                pass_b_input = f"{pass_b_prompt_template}\n{pass_b_intent}{pass_b_block}\nRaw input:\n{living_spec.without_restated(raw_input_text, pass_b_intent)}{extra_input}{pass_b_revision}\n"
                llm_raw_output, actual_planner, sid = run_llm(planner, pass_b_input, cwd=ROOT, allowed_models=allowed_models, role=ModelRole.PLANNER, job_type=args.job_type, job_id=active_job_id, preferred_model=actual_planner, response_problem=execution_plan_problem if use_two_pass else None, is_ui=_plan_ui, complexity=_plan_comp)
                llm_sessions.append({"id": sid, "model": actual_planner})
                llm_output = extract_json_block(llm_raw_output)
                try:
                    plan = normalize_plan_dict(
                        json.loads(llm_output, strict=False),
                        default_title=spec.get("title") or title_input,
                        default_summary=spec.get("intent") or (raw_input_text.splitlines()[0] if raw_input_text else ""),
                        job_type=args.job_type,
                    )
                except json.JSONDecodeError:
                    print("\n\033[1;91mFAILED TO PARSE PASS B PLANNER OUTPUT AS JSON\033[0m")
                    print("-" * 40)
                    print(llm_output)
                    print("-" * 40)
                    raise
                clar_kind, pass_b_clar = classify_clarification(plan.get("clarification_needed"))
                if clar_kind == "blocking":
                    raise RuntimeError(f"Planner blocked: {pass_b_clar}")
                if clar_kind == "question" and pass_b_clar:
                    clarification = pass_b_clar

            plan = living_spec.merge_spec_into_plan(plan, spec, risk_result)

            slices_matter = args.job_type == "feature" and not args.stitch

            def revised_plan_problem(payload: object) -> str:
                return execution_plan_problem(payload, allow_question=False)

            strict_plan_check = revised_plan_problem if use_two_pass else None

            def enforce_plan_quality(
                plan: dict,
                llm_output: str,
                actual_planner: str,
                *,
                check_size: bool = True,
            ) -> tuple[dict, str, str]:
                """Consolidates test-case coverage, job size budget, and vertical-slice checks into a single combined
                re-plan round-trip (at most 1 LLM call instead of up to 4 sequential retries)."""
                tc_problems = tc.plan_problems(plan) if needs_test_cases else []
                size_reasons = plan_size.measure(plan)["reasons"] if (slices_matter and check_size) else []
                slice_problems = slice_check.problems(plan) if slices_matter else []
                dependency_problems = job_runs.dependency_problems(plan.get("tasks") or [], job_runs.uses_shared_branch({"branch_mode": branch_mode})) if isinstance(plan.get("tasks"), list) else []
                unowned_reqs: list[dict] = []
                if isinstance(spec, dict) and (spec.get("functional_requirements") or spec.get("requirements")):
                    try:
                        from orchestrator import job_parts
                        preview = job_parts.preview({
                            "job_id": (existing_job or {}).get("job_id") or "preview",
                            "status": "planned",
                            "spec": spec,
                            "plan": plan,
                        })
                        if isinstance(preview, dict):
                            unowned_reqs = [r for r in (preview.get("requirements") or []) if r.get("state") == "unowned"]
                    except Exception:
                        unowned_reqs = []

                replan_blocks: list[str] = []
                if unowned_reqs:
                    print("      - Some requirements are uncovered; asking the planner to assign them...", flush=True)
                    lines = "\n".join(f"- {r.get('id')}: {r.get('text')}" for r in unowned_reqs[:6])
                    replan_blocks.append(
                        "### UNCOVERED REQUIREMENTS ###\nEvery requirement must be owned by a story/part or task without dropping existing requirements:\n"
                        + lines
                    )
                if tc_problems:
                    print("      - Test cases incomplete; asking the planner to fix them...", flush=True)
                    for problem in tc_problems:
                        print(f"        · {problem.splitlines()[0]}")
                    replan_blocks.append(tc.replan_request(tc_problems))
                if size_reasons:
                    print("      - The plan is too big for one job; asking the planner to cut it down...", flush=True)
                    for reason in size_reasons:
                        print(f"        · {reason}")
                    replan_blocks.append(plan_size.replan_request(size_reasons))
                if dependency_problems:
                    print("      - Task dependencies can't be scheduled; asking the planner to fix them...", flush=True)
                    for problem in dependency_problems:
                        print(f"        · {problem}")
                    replan_blocks.append(job_runs.replan_request(dependency_problems))
                if slice_problems:
                    print("      - The plan looks layered; asking the planner to cut it into working slices...", flush=True)
                    for problem in slice_problems:
                        print(f"        · {problem}")
                    replan_blocks.append(slice_check.replan_request(slice_problems))

                if replan_blocks:
                    plan, llm_output, actual_planner, corr_sessions = run_targeted_or_full_correction(
                        plan,
                        llm_output=llm_output,
                        tc_problems=tc_problems,
                        unowned_reqs=unowned_reqs,
                        size_reasons=size_reasons,
                        slice_problems=slice_problems,
                        dependency_problems=dependency_problems,
                        replan_blocks=replan_blocks,
                        run_llm_fn=run_llm,
                        planner=planner,
                        actual_planner=actual_planner,
                        allowed_models=allowed_models,
                        job_type=args.job_type,
                        is_ui=_plan_ui,
                        complexity=_plan_comp,
                        active_job_id=active_job_id,
                        prompt_template=prompt_template,
                        raw_input_text=raw_input_text,
                        extra_input=extra_input,
                        title_input=title_input,
                        spec=spec,
                        risk_result=risk_result,
                        strict_plan_check=strict_plan_check,
                        job=existing_job,
                    )
                    llm_sessions.extend(corr_sessions)

                if needs_test_cases:
                    remaining_tc = tc.plan_problems(plan)
                    if remaining_tc:
                        print("\033[1;93m      - Plan still lacks adequate test cases; flagging it for your review.\033[0m")
                        plan["test_case_problems"] = remaining_tc
                    else:
                        plan.pop("test_case_problems", None)
                if slices_matter:
                    if check_size and plan_size.measure(plan)["too_large"]:
                        print("\033[1;93m      - Plan is still too big for one job; it will be offered as a split.\033[0m")
                    remaining_slices = slice_check.problems(plan)
                    if remaining_slices:
                        print("\033[1;93m      - Plan still looks layered; flagging it for your review.\033[0m")
                        plan["slice_warnings"] = remaining_slices
                    else:
                        plan.pop("slice_warnings", None)
                if isinstance(spec, dict) and (spec.get("functional_requirements") or spec.get("requirements")):
                    try:
                        from orchestrator import job_parts
                        recheck = job_parts.preview({
                            "job_id": (existing_job or {}).get("job_id") or "preview",
                            "status": "planned", "spec": spec, "plan": plan,
                        })
                        still_unowned = [r.get("id") for r in ((recheck or {}).get("requirements") or []) if r.get("state") == "unowned"]
                        if still_unowned:
                            plan["uncovered_requirements"] = still_unowned
                        else:
                            plan.pop("uncovered_requirements", None)
                        plan.pop("verification_incomplete", None)
                    except Exception as exc:
                        # Fail closed: inability to validate requirement coverage must not silently pass.
                        print(f"\033[1;93m      - Verification incomplete: requirement coverage check failed ({exc}).\033[0m")
                        plan["uncovered_requirements"] = ["validation_error"]
                        plan["verification_incomplete"] = f"Requirement coverage validation failed: {exc}"
                return plan, llm_output, actual_planner

            if (needs_test_cases or slices_matter or (isinstance(spec, dict) and (spec.get("functional_requirements") or spec.get("requirements")))) and not clarification:
                plan, llm_output, actual_planner = enforce_plan_quality(plan, llm_output, actual_planner, check_size=True)

            # --- VERIFICATION STEP --- (architectural oversight slice 1: docs/superpowers/specs/2026-12-01-architectural-oversight-design.md)
            # Every consequential plan gets the Senior Architect's independent review, whatever the planner's tier. After it
            # asks for changes there is one revision and one fresh verification (YOLO revises itself; otherwise the person's
            # Approve starts round 2, job_actions.approve); still not approved after that, the person decides, even in YOLO.
            verification = None
            planner_meta = get_model(actual_planner)
            verification_required = risk_engine.should_run_architect_verifier(
                spec, risk_result, plan, planner_meta, require_intent_review=scope_level.require_review(intake_seen, args.job_type)
            )
            architect_round = max(1, int(args.architect_round or 1))
            if not verification_required:
                print("      - Small, grounded plan: the deterministic Plan Gate covers it, so no Senior Architect call.", flush=True)

            def verify_plan(plan_obj: dict[str, Any] | str, round_no: int, *, prior_verification: dict[str, Any] | None = None,
                            budget: dict[str, Any] | None = None) -> dict:
                """One independent Senior Architect review of the canonical normalized `plan_obj`."""
                plan_output = json.dumps(plan_obj, indent=2, ensure_ascii=False) if isinstance(plan_obj, dict) else str(plan_obj)
                planner_family = getattr(get_model(actual_planner), "family", None)
                options = get_prioritized_models(role=ModelRole.VERIFIER, allowed_models=allowed_models, avoid_family=planner_family)
                if not options:
                    return {"status": "unavailable", "comments": "No eligible plan verifier is available.", "round": round_no,
                            "verifier_model": "no verifier available", "suggested_additions": [], "risks_identified": []}
                verifier_model = options[0]
                print(f"      - Plan generated by {actual_planner}. Verifying with {verifier_model} (round {round_no})...", flush=True)
                verifier_prompt = (PROMPTS_DIR / "verifier.md").read_text(encoding="utf-8")
                if needs_test_cases:
                    verifier_prompt = f"{verifier_prompt}\n{tc.VERIFIER_INSTRUCTIONS}"
                verifier_prompt = f"{verifier_prompt}\n{prd.context_block(ROOT, 'verifier')}{architecture.context_block(ROOT, 'verifier')}"
                # the module boundaries for the files this plan names, so the architect can check it puts code in the right place
                verifier_prompt += boundaries.planning_block(ROOT, raw_input_text, boundaries.plan_files(plan))
                try:
                    verifier_prompt += reuse_brief.plan_review_block(ROOT, plan_obj if isinstance(plan_obj, dict) else plan)
                except Exception:   # evidence for the review, never a reason to skip it
                    pass
                if design_context:
                    verifier_prompt = f"{verifier_prompt}\n{design_context}"
                # a part: the job above's ownership, non-goals and constraints, so its plan is judged against the parent outcome
                intent_block = living_spec.intent_comparison_block(
                    raw_input=raw_input_text, spec=spec, job=existing_job,
                    assigned_requirement_ids=((existing_job or {}).get("story") or {}).get("covers") if existing_job else None,
                )
                prior_ref = prior_verification if isinstance(prior_verification, dict) else (
                    (existing_job or {}).get("verification") if (existing_job and round_no >= 2 and isinstance((existing_job or {}).get("verification"), dict)) else None
                )
                followup_block = architect_followup_block(prior_ref, budget) if round_no >= 2 else ""
                verifier_input = (f"{verifier_prompt}\n\n{intent_block}{lineage_block}"
                                  f"{followup_block}{architect_recovery.finished_block(plan_obj if isinstance(plan_obj, dict) else None, len(kept_done))}{scope_level.review_block((spec or {}).get('planning_depth', ''))}{living_spec.parts_block(spec)}### GENERATED PLAN ###\n{plan_output}")
                v_raw_output, actual_verifier, sid = run_llm(verifier_model, verifier_input, cwd=ROOT, allowed_models=allowed_models, role=ModelRole.VERIFIER, job_type=args.job_type, job_id=active_job_id, response_problem=review_problem, avoid_family=planner_family, is_ui=_plan_ui, complexity=_plan_comp)
                llm_sessions.append({"id": sid, "model": actual_verifier})
                v_output = extract_json_block(v_raw_output)
                v_thoughts = re.sub(r"```(?:json|markdown)?", "", v_raw_output.replace(v_output, "").strip()).strip()
                if v_thoughts:
                    print(f"      - Verifier thoughts: {v_thoughts}")
                result = normalize_verification(json.loads(v_output, strict=False), actual_verifier)
                if not result:
                    raise ValueError("Verifier output missing required status/comments fields")
                result["round"] = round_no
                print(f"      - Verification complete: {result['status'].upper()}")
                return result

            resource_stop: dict[str, str] = {}   # set when a revision could not run because no allowed AI had usage left

            def revise_for_architect(found: dict, strategy: str = "full", other: str | None = None):
                """One revision of the plan addressing the architect (YOLO): (plan, llm_output, planner) or None.
                "targeted" is the change of approach after a revision that resolved nothing: the same prompt would get the same
                answer, so the planner is told to leave the plan alone except for the named concerns. `other` is the model to ask
                instead of the plan's own planner (stronger_planner)."""
                feedback = format_architect_feedback(found)
                canonical_plan_json = json.dumps(plan, indent=2, ensure_ascii=False)
                rev_intent = living_spec.intent_comparison_block(
                    raw_input=raw_input_text, spec=spec, job=existing_job,
                    assigned_requirement_ids=((existing_job or {}).get("story") or {}).get("covers") if existing_job else None,
                )
                recursive_input = (f"{prompt_template}\n\n{rev_intent}### PREVIOUS PLAN ###\n{canonical_plan_json}\n\n{feedback}\n\n"
                                   "Please update the plan JSON to address the architect's feedback while preserving all original requirements. "
                                   "Never resolve a review concern by reducing requested scope or weakening verification.")
                if strategy == "targeted":
                    recursive_input += ("\n\nA previous revision did not clear these concerns. Do not rewrite the plan. Keep every task, "
                                        "requirement and test that is not named above exactly as it is, and change only the task, acceptance "
                                        "criterion or test each concern points at, so that the concern is answered by something a reviewer can "
                                        "read in the plan itself (a concrete, checkable acceptance criterion, file or test).")
                print(f"      - Re-planning with {other or actual_planner}...", flush=True)
                try:
                    raw, used, sid = run_llm(other or planner, recursive_input, cwd=ROOT, allowed_models=allowed_models, role=ModelRole.PLANNER, job_type=args.job_type, job_id=active_job_id, preferred_model=None if other or strategy == "targeted" else actual_planner, response_problem=strict_plan_check, is_ui=_plan_ui, complexity=_plan_comp)
                except Exception as exc:
                    if not usage_limits.detect(str(exc)):
                        raise
                    # Every AI allowed for this job is out of usage (run_llm already tried the others): the plan improvements are
                    # known, nothing could apply them. That is a resource problem, not a failed review.
                    resource_stop["error"] = str(exc).strip().splitlines()[0][:300] if str(exc).strip() else "AI usage limit reached"
                    print("\033[1;93m      - No eligible AI could apply the revision: its usage limit is reached.\033[0m", flush=True)
                    return None
                llm_sessions.append({"id": sid, "model": used})
                try:
                    output = extract_json_block(raw)
                    revised = normalize_plan_dict(json.loads(output, strict=False), default_title=title_input,
                                                  default_summary=raw_input_text.splitlines()[0] if raw_input_text else "", job_type=args.job_type)
                    output = json.dumps(revised, indent=2, ensure_ascii=False)
                except Exception:
                    print("\033[1;91m      - Failed to parse revised plan. The person decides.\033[0m")
                    return None
                if isinstance(plan.get("test_cases"), list):
                    # test cases already written and accepted are kept when the revision left them out and still needs them:
                    # the plan is asked to fix coverage once, not again after each regeneration
                    carried = tc.carry_over_cases(plan, revised)
                    if existing_job:  # the last accepted plan too: the plan being revised may already have lost them
                        carried += tc.carry_over_cases(existing_job.get("plan"), revised)
                    if carried:
                        print(f"      - Kept {len(carried)} test case(s) from the plan being revised: {'; '.join(carried[:3])}", flush=True)
                        output = json.dumps(revised, indent=2, ensure_ascii=False)
                if needs_test_cases or slices_matter:
                    revised, output, used = enforce_plan_quality(revised, output, used, check_size=False)
                return revised, output, used

            kept_done: list = []   # the finished tasks a re-plan keeps, first in the plan
            if existing_job:
                if existing_job.get("user_scope_amendment_pending"):
                    living_spec.apply_user_scope_amendment(
                        existing_job,
                        spec,
                        summary=str(existing_job.get("user_amendment_summary") or ""),
                    )
                    existing_job.pop("user_scope_amendment_pending", None)
                    existing_job.pop("user_amendment_summary", None)
                    existing_job.pop("confirmed_scope_ids", None)
                kept_done = plan_edit.carry_completed(existing_job, plan)
                plan_notes.keep_labels(plan, existing_job.get("plan"))
                if existing_job.get("spec") or existing_job.get("intent_baseline"):
                    # The approved requirements are canonical: a spec re-synthesised for this re-plan gets them back as approved,
                    # so only a plan that doesn't deliver them is held up.
                    restored_reqs = living_spec.restore_canonical_requirements(spec, existing_job)
                    violations = living_spec.validate_replan_invariants(
                        existing_job.get("spec"), plan, spec, job=existing_job,
                    )
                    report_replan_violations(violations, restored=restored_reqs, plan=plan, job=existing_job)
                    # a requirement blocked by something that isn't available can't be fixed by rewording the plan: it is kept, and named
                    fixable = [i["text"] for i in living_spec.describe_replan_stop(violations, existing_job)["items"] if i["kind"] != "feasibility"]
                    if violations and not fixable and not clarification:
                        print("      - These requirements are blocked, not dropped: nothing in the plan can supply what they wait on.", flush=True)
                    if fixable and not clarification and yolo_enabled:
                        print("      - Intent drift detected; automatically revising plan within approved scope...", flush=True)
                        existing_job.pop("plan_approval", None)
                        verification = None
                        drift_ver = {
                            "status": "rejected",
                            "comments": "Correct intent drift while preserving completed work and original requirements: " + "; ".join(fixable[:6]),
                            "suggested_additions": fixable[:6],
                            "risks_identified": [],
                        }
                        revised = revise_for_architect(drift_ver, "targeted")  # a focused edit: the rest of the plan was fine
                        if revised:
                            plan, llm_output, actual_planner = revised
                            if kept_done:
                                plan_edit.carry_completed(existing_job, plan)
                            restored_reqs = living_spec.restore_canonical_requirements(spec, existing_job)
                            violations = living_spec.validate_replan_invariants(
                                existing_job.get("spec"), plan, spec, job=existing_job,
                            )
                            report_replan_violations(violations, restored=restored_reqs, plan=plan, job=existing_job)
                    if violations and not clarification:
                        replan_stop = living_spec.describe_replan_stop(violations, existing_job)
                        clarification = living_spec.replan_stop_message(replan_stop)

            if not clarification:
                budget_target = existing_job if isinstance(existing_job, dict) else {}
                refund_file_check_corrections(budget_target)
                grounding_gaps, grounding_snapshot = grounding_check(plan, spec, active_job_id)
                if grounding_gaps:
                    # One try a run, and never out of the job's correction allowance: that is for what the architect finds.
                    print("      - Context grounding gap detected; running targeted repository inspection revision...", flush=True)
                    if existing_job:
                        existing_job.pop("plan_approval", None)
                    verification = None
                    gap_texts = [g["text"] for g in grounding_gaps]
                    to_inspect = list(dict.fromkeys(f for g in grounding_gaps for f in g["inspect"]))[:6]
                    grounding_ver = {
                        "status": "concerns",
                        "comments": (
                            "Read the repository before deciding; do not guess. "
                            + (f"Inspect: {', '.join(to_inspect)}. " if to_inspect else "")
                            + "Keep every task the inspection does not contradict, and change only what it does. Gaps: "
                            + "; ".join(gap_texts[:3])
                        ),
                        "suggested_additions": gap_texts[:3],
                        "risks_identified": [],
                    }
                    revised = revise_for_architect(grounding_ver)
                    if revised:
                        plan, llm_output, actual_planner = revised
                        if existing_job and kept_done:
                            plan_edit.carry_completed(existing_job, plan)
                    # Judge again only on what the revision changed: the inspection it did is in the checkpoint by now.
                    refreshed_gaps, refreshed_snapshot = grounding_check(plan, spec, active_job_id)
                    if refreshed_snapshot != grounding_snapshot:
                        grounding_gaps = refreshed_gaps
                    if existing_job and (existing_job.get("spec") or existing_job.get("intent_baseline")):
                        g_drift = living_spec.validate_replan_invariants(
                            existing_job.get("spec"), plan, spec, job=existing_job,
                        )
                        report_replan_violations(g_drift, plan=plan, job=existing_job)
                        if g_drift:
                            replan_stop = living_spec.describe_replan_stop(g_drift, existing_job)
                            clarification = living_spec.replan_stop_message(replan_stop)
                # What is still unresolved travels with the plan as unverified: the architect reviews it and the builder checks it
                # first (living_spec.grounding_brief_part). It is never a question for the person: the repository has the answer.
                plan.pop("grounding_gaps", None)
                if grounding_gaps:
                    plan["grounding_gaps"] = [
                        {k: g[k] for k in ("kind", "text", "inspect", "material")} for g in grounding_gaps
                    ]

            if verification_required and not clarification:   # a plan waiting on a question is re-planned (and verified) after the answer
                prior_job_verification = (
                    existing_job.get("verification")
                    if (existing_job and architect_round >= 2 and isinstance(existing_job.get("verification"), dict))
                    else None
                )
                verification = None  # invalidate any prior verification before verifying the current canonical plan
                recovery_note = ""
                try:
                    from common import can_attempt_correction, start_correction_attempt
                    verification = verify_plan(plan, architect_round, prior_verification=prior_job_verification, budget=budget_target)
                    if prior_job_verification:
                        # Cross-process round 2 (the person's Approve): measure resolution of the stored findings the same way
                        # the in-process YOLO loop does. No stored fingerprint means no evidence the plan changed.
                        prior_fp = prior_job_verification.get("fingerprint")
                        evaluate_architect_revision_progress(
                            budget_target,
                            prior_job_verification,
                            verification,
                            plan_changed=bool(prior_fp) and prior_fp != oversight.fingerprint(
                                plan, spec, ROOT, existing_job, int(prior_job_verification.get("fingerprint_version") or 1)),
                        )
                    if not yolo_enabled and architect_recovery.only_builder_details(verification):
                        verification = architect_recovery.leave_to_builder(verification)   # listed on the plan the person approves
                    if verification["status"] in ("rejected", "concerns") and yolo_enabled:
                        revisions = 0

                        def attempt_revision(found: dict, strategy: str) -> str:
                            """One revision of the plan for what the architect found: "changed", "unchanged", "failed" or "blocked"."""
                            nonlocal plan, llm_output, actual_planner, clarification, replan_stop, revisions
                            plan_before_fp = oversight.fingerprint(plan, spec, ROOT, existing_job)
                            revisions += 1
                            other = stronger_planner(actual_planner, allowed_models, free_only=job_free_only(existing_job)) if revisions > 1 or limits["corrections"] == 1 else None
                            revised = revise_for_architect(found, strategy, other)
                            if not revised and resource_stop:
                                from common import record_correction_iteration
                                # the attempt never ran: left open as interrupted, so resuming joins it without charging another
                                record_correction_iteration(budget_target, kind="replan", blocking_ids=architect_material_keys(found),
                                                            resource_interrupted=True)
                                return "resource"
                            if not revised:
                                return "failed"
                            plan, llm_output, actual_planner = revised
                            if existing_job:
                                if kept_done:
                                    plan_edit.carry_completed(existing_job, plan)
                                existing_job.pop("plan_approval", None)
                                if existing_job.get("spec") or existing_job.get("intent_baseline"):
                                    rev_drift = living_spec.validate_replan_invariants(
                                        existing_job.get("spec"), plan, spec, job=existing_job,
                                    )
                                    report_replan_violations(rev_drift, plan=plan, job=existing_job)
                                    if rev_drift:
                                        replan_stop = living_spec.describe_replan_stop(rev_drift, existing_job)
                                        clarification = living_spec.replan_stop_message(replan_stop)
                                        return "blocked"
                            return "changed" if oversight.fingerprint(plan, spec, ROOT, existing_job) != plan_before_fp else "unchanged"

                        limits = scope_level.planning_limits(
                            (intake_seen or (existing_job or {}).get("intake") or {}).get("classification"),
                            stories=len((spec or {}).get("stories") or []), tasks=len((plan or {}).get("tasks") or []))
                        depth = (spec or {}).get("planning_depth", "partial")
                        limits["depth"] = depth
                        limits["minutes"] = round(limits["minutes"] * {"detailed": .75, "partial": .9}.get(depth, 1))
                        if not architect_recovery.only_builder_details(verification):
                            print("\n\033[1;92mYOLO MODE: integrating the Architect's suggestions, then verifying the revision...\033[0m")
                            print(f"      - Planning budget{' (' + limits['level'] + ')' if limits['level'] else ''}: up to "
                                  f"{limits['corrections']} automatic correction(s), about {limits['minutes']} minutes.", flush=True)
                        open_planning_allowance(budget_target, settled=bool(
                            previous_state.get("plan_approval") or (previous_state.get("verification") or {}).get("status") == "approved"))
                        recovery = architect_recovery.recover(
                            verification, architect_round, budget=budget_target,
                            verify=lambda round_no, prior: verify_plan(plan, round_no, prior_verification=prior, budget=budget_target),
                            revise=attempt_revision, material_keys=architect_material_keys,
                            progress=evaluate_architect_revision_progress,
                            can_attempt=can_attempt_correction, start_attempt=start_correction_attempt, limits=limits,
                            log=lambda message: print(f"      - {message}", flush=True),
                        )
                        verification, architect_round = recovery["verification"], recovery["round"]
                        if (recovery["stopped"] in (architect_recovery.STOPPED_BUDGET, architect_recovery.STOPPED_EXHAUSTED, architect_recovery.STOPPED_FAILED)
                                and architect_recovery.only_checks_left(plan, len(kept_done))
                                and (settled := architect_recovery.leave_to_final_check(verification))):
                            print("      - Everything is built and only checks are left: what the review still raises goes to the final check.", flush=True)
                            verification, recovery["stopped"] = settled, ""
                        verification["planning"] = {**limits, "used": len(recovery["attempts"]), "elapsed_s": recovery["elapsed_s"],
                                                    "limit": recovery.get("limit", ""), "delegated": len(verification.get("builder_notes", [])),
                                                    "rounds": architect_round, "stopped": recovery["stopped"]}
                        print(f"[planning-result] {json.dumps(verification['planning'])}", flush=True)
                        if recovery["stopped"] and verification.get("status") in ("rejected", "concerns"):
                            verification["recovery"] = {"attempts": recovery["attempts"], "stopped": recovery["stopped"]}
                            if recovery["stopped"] == architect_recovery.STOPPED_RESOURCE:
                                verification["recovery"]["error"] = resource_stop.get("error", "")
                            recovery_note = architect_recovery.explain_stop(recovery)
                        elif notes := architect_recovery.builder_notes({"verification": verification}):
                            print(f"      - Only details are left: the builder settles {len(notes)}, and the code review checks each one.", flush=True)
                except Exception as e:
                    print(f"⚠️  Verification failed: {e}")
                    verification = {"status": "unavailable", "comments": f"Verification failed: {str(e)[:300]}", "round": architect_round,
                                    "verifier_model": "verification failed", "suggested_additions": [], "risks_identified": []}
                finally:
                    close_planning_allowance(budget_target)
                if isinstance(verification, dict):
                    if verification.get("status") == "unavailable":
                        clarification = clarification or f"Plan ready · AI review couldn’t finish: {verification['comments']}"
                    elif verification.get("status") in ("rejected", "concerns"):
                        status_str = "rejected it" if verification["status"] == "rejected" else "raised concerns"
                        print(f"\n\033[1;93mSenior Architect {status_str} (round {verification['round']}).\033[0m")
                        human_findings = [
                            str(f.get("summary") or "").strip()
                            for f in (verification.get("findings") or [])
                            if isinstance(f, dict) and str(f.get("kind") or "").lower() == "human_decision" and str(f.get("summary") or "").strip()
                        ]
                        if human_findings and not clarification:
                            clarification = human_findings[0]
                        elif verification.get("needs_reverification") and not clarification:
                            clarification = (
                                f"Verification incomplete: architect claims lacked concrete defect and consequence evidence ({verification['comments']})."
                            )
                        elif (verification.get("recovery") or {}).get("stopped") and recovery_note:   # YOLO tried and stopped: say why
                            clarification = clarification or recovery_note
                        elif verification["round"] >= oversight.MAX_ROUNDS:   # one revision didn't resolve it: never overridden automatically
                            clarification = clarification or (
                                f"The Senior Architect still {status_str} after one revision: {verification['comments']} "
                                "Approve to go ahead with this plan as it is, or Revise it.")
                        else:
                            clarification = clarification or f"Architect {status_str.replace(' it', '')}: {verification['comments']}"

            last_manual_logs = [] # Initialized but handled inside bug block above if needed

            # Mid-execution adaptive replanning: protect completed tasks and explicitly approved requirements
            if existing_job:
                if previous_done:
                    print("[spec] " + json.dumps({"stage": "Mid-run replanning", "depth": spec.get("planning_depth", ""), "label": "Replanning remaining tasks"}), flush=True)
                    plan_edit.carry_completed(existing_job, plan)

            # A part's plan must not build what the job it belongs to rules out.
            lineage_conflicts = job_lineage.conflicts(lineage_inherited, plan) if lineage_inherited else []
            if lineage_conflicts and not clarification:
                plan["lineage_violations"] = lineage_conflicts
                clarification = ("This plan includes something the job it is part of rules out:\n- " + "\n- ".join(lineage_conflicts)
                                 + "\nConfirm whether this part should do it anyway, or re-plan it without.")

            if replan_stop and (previous_state.get("plan") or {}).get("tasks") and isinstance(previous_state.get("spec"), dict):
                # The candidate failed the approved-requirements check, so it does not replace the plan: the job keeps the plan that
                # was valid, with its spec, review and approval, and the candidate is kept aside (never dispatched) for the record.
                existing_job["rejected_candidates"] = (list(existing_job.get("rejected_candidates") or []) + [{
                    "at": now_iso(), "reason": "The re-plan would change approved requirements",
                    "violations": [i["text"] for i in replan_stop["items"]], "plan": plan}])[-3:]
                plan, spec, verification = previous_state["plan"], previous_state["spec"], previous_state.get("verification")
                if previous_state.get("plan_approval"):
                    existing_job["plan_approval"] = previous_state["plan_approval"]
                print("      - The previous plan is kept: this re-plan was set aside because it would change approved requirements.", flush=True)

            living_spec.name_the_outcome(plan, spec)  # a request in parts keeps its outcome's title; the plan is Part 1 of N
            title, body, labels, job_id_kind, job_type = issue_payload_for_job(
                args.job_type,
                plan,
                verification,
                clarification,
                args.stitch,
                yolo=yolo_enabled,  # the job's mode (a re-plan or Revise run has no --yolo; the saved job does)
            )

        if existing_job:
            job_id = existing_job["job_id"]
            issue_number = existing_job.get("issue_number")
            job_ref = existing_job.get("job_ref") or str(issue_number)
            paths = make_job_paths(job_id)

            if issue_number:
                print(f"[2/3] Updating GitHub issue: #{issue_number}...", flush=True)
                gh_text("issue", "edit", str(issue_number), "--body", body)
        else:
            print(f"[2/3] Creating job: {title}...", flush=True)
            issue_number, job_ref = file_job(title, body, labels)
            job_id = f"{timestamp()}-{job_id_kind}-{job_ref}"
            paths = make_job_paths(job_id)

        status = "planned"
        # The planner's backstop for "no change wanted" (intake.planner_scope_gate): it said this asks for a mockup, tests or a
        # report only and nobody settled what the job makes. It waits for the person, even in YOLO; never answered for them.
        from orchestrator import intake as intake_gate
        scope_gate = "" if clarification else intake_gate.planner_scope_gate(
            freestyle, (plan or {}).get("execution_scope"), intake_seen, settled=bool(((existing_job or {}).get("scope_check") or {}).get("answer")))
        if scope_gate:
            clarification = intake_gate.scope_gate_question(scope_gate)
            print(f"      - Waiting for you: the planner read this as {intake_gate.SCOPE_GATE_LABELS[scope_gate]}.", flush=True)
        if clarification:
            status = "human-needed"

        if needs_test_cases and isinstance(plan.get("test_cases"), list):
            previous = (existing_job or {}).get("plan", {}).get("test_cases") or []
            already_said = plan.pop("test_case_notes", None) or []  # a quick plan's names were checked as it came back
            if case_notes := [*already_said, *tc.drop_unknown_checks(plan["test_cases"], PROJECT_CONFIG)]:
                plan["test_case_notes"] = case_notes
                for note in case_notes:
                    print(f"      - {note}", flush=True)
            try:
                plan["test_cases"] = tc.normalize_cases(plan["test_cases"], issue_number or job_ref, job_id, existing=previous)
            except tc.TestCaseError as e:
                plan.setdefault("test_case_problems", []).append(f"`test_cases` is malformed: {e}.")
                plan["test_cases"] = []
            section = tc.issue_section(plan["test_cases"])
            if plan.get("test_case_problems"):
                section += ["", "> ⚠️ **Test cases need attention:** " + " ".join(p.splitlines()[0] for p in plan["test_case_problems"])]
            section += ["", *(f"> {note}" for note in case_notes)] if case_notes else []
            if section:
                body = body + "\n" + "\n".join(section)
            if section and issue_number:
                try:
                    gh_text("issue", "edit", str(issue_number), "--body", body)
                except Exception as e:
                    print(f"      - Note: could not add test cases to issue #{issue_number}: {e}")

        built: dict[str, Any] = {"plan": plan, "completed_task_indices": []}  # where the finished tasks are in this plan
        if existing_job and previous_done:
            built["completed_task_indices"] = sorted(previous_done)
            plan_edit.realign_completed(built, (previous_state.get("plan") or {}).get("tasks") or [], previous_done)
        gate_result = risk_engine.evaluate_plan_gate(spec, risk_result, plan, verification, yolo=bool(getattr(args, "yolo", False) or (existing_job or {}).get("yolo")), root=ROOT,
                                                     done=built["completed_task_indices"])
        plan["gate_policy"] = gate_result.get("gate_policy", "human_approval")
        if clarification:
            if replan_stop:
                final_gate_state = "Plan gate · replan invariant violation"
            elif risk_result.get("conflicts"):
                final_gate_state = "Intent gate · conflicting requirements"
            elif ((verification or {}).get("recovery") or {}).get("stopped") == architect_recovery.STOPPED_RESOURCE:
                final_gate_state = "Plan gate · waiting for an available AI"
            elif verification and verification.get("status") in ("rejected", "concerns"):
                final_gate_state = "Plan gate · architect review needs attention"
            else:
                final_gate_state = "Intent gate · waiting for clarification"
        elif gate_result.get("auto_pass"):
            final_gate_state = "Plan gate · auto-passed"
        elif gate_result.get("plan_gate_passed"):
            final_gate_state = "Plan gate · ready for review"
        else:
            final_gate_state = "Plan gate · needs attention"
        print("[gate] " + json.dumps({"state": final_gate_state}), flush=True)

        job = existing_job or {}
        if not existing_job and os.environ.get("ORCHESTRATOR_RUN_ID"):
            job["planning_run_id"] = os.environ["ORCHESTRATOR_RUN_ID"]
            job["planning_request_id"] = os.environ.get("ORCHESTRATOR_PLANNING_REQUEST") or job["planning_run_id"]
        job.update({
            "job_id": job_id,
            "type": job_type if not existing_job else job.get("type", job_type),
            "source": "manual" if args.job_type == "bug" else "planned_feature",
            "issue_number": issue_number,
            "job_ref": job_ref,
            "code_host": "github" if issue_number else "git",
            "title": title if not existing_job else job.get("title", title),
            "status": status,
            "planner": planner,
            "actual_planner_used": actual_planner,
            "verification": verification,
            "verification_required": bool(verification_required),  # oversight.dispatch_block: it starts only with a current approval
            "builder": builder,
            "reviewer": reviewer,
            "auto_assignment": auto_assignment or job.get("auto_assignment"),
            "yolo": yolo_enabled,
            "branch_mode": branch_mode,
            "branch": selected_branch,
            "allowed_models": allowed_models,
            "models_automatic": models_automatic,  # False: a person chose the list, and nothing outside it is used (llm._may_expand)
            "allowed_machines": allowed_machines,
            "last_manual_log_paths": last_manual_logs,
            "reference_artifacts": job.get("reference_artifacts", []),
            "pr_number": job.get("pr_number"),
            "created_at": job.get("created_at", now_iso()),
            "updated_at": now_iso(),
            "raw_input": (existing_job.get("raw_input") if existing_job and existing_job.get("raw_input") else raw_input_text),
            "spec": spec,
            "risk_assessment": gate_result,
            "auto_passed_gates": bool(gate_result.get("auto_pass") and not clarification),
            **({"yolo_stop_reason": gate_result.get("stop_reason")} if (getattr(args, "yolo", False) or (existing_job or {}).get("yolo")) and not gate_result.get("auto_pass") and gate_result.get("stop_reason") else {}),
            "plan": plan,
            "llm_sessions": llm_sessions,
            "clarification_history": clarification_history if clarification_history else job.get("clarification_history", []),
            "interactive_investigations": existing_job.get("interactive_investigations", []) if existing_job else job.get("interactive_investigations", []),
            "investigation_notes": existing_job.get("investigation_notes", []) if existing_job else job.get("investigation_notes", []),
            **({"correction_budget": budget_target["correction_budget"]} if isinstance(locals().get("budget_target"), dict) and budget_target.get("correction_budget") else {}),
        })
        if existing_job and previous_done:  # the finished tasks, wherever the new plan put them
            plan_edit.realign_completed(job, (previous_state.get("plan") or {}).get("tasks") or [], previous_done)
        # What went wrong last is what is true now: a provider limit that stopped this run's revision is the current error; whatever
        # was recorded before a review that has since completed is history and is not shown as the blocker.
        recovery_error = ((verification or {}).get("recovery") or {}) if isinstance(verification, dict) else {}
        if recovery_error.get("stopped") == architect_recovery.STOPPED_RESOURCE and recovery_error.get("error"):
            job["last_error"] = recovery_error["error"]
        elif isinstance(verification, dict) and verification.get("status") in ("approved", "concerns", "rejected"):
            job["last_error"] = None
        from orchestrator import project_instructions
        project_instructions.snapshot(ROOT, job)
        # Recorded as the job is created, so jobs created at the same time each know their own feature.
        if args.feature:
            job["feature"] = args.feature
            try:
                from orchestrator import features as feature_store
                feature_store.note_work_attached(PROJECT_CONFIG.runtime_dir, args.feature, "working")
            except Exception:
                pass  # a feature deleted meanwhile: the job still exists, unassigned work shows up on the page
        if args.plan_run:
            job["plan_run"] = args.plan_run
        if args.epic:
            job["epic"] = args.epic
        if freestyle:
            job["freestyle"] = True
            intake_gate.tag_kind(job, plan, intake_seen or job.get("intake"))
        if intake_seen:
            job["intake"] = intake_seen
            # Planning showed the request is bigger than it was read to be: said once, here, not stored as a second level.
            grown = scope_level.reassess(scope_level.level(intake_seen.get("classification")),
                                         stories=len((spec or {}).get("stories") or []) if isinstance(spec, dict) else 0,
                                         tasks=len((plan or {}).get("tasks") or []) if isinstance(plan, dict) else 0)
            if grown:
                job["scope_level"] = grown
        if args.revision_brief_file is not None:
            job["approved"] = False
        
        # Special override for design-to-feature transition
        if existing_job and args.job_type == "feature":
            job["type"] = "feature-plan"
        
        if isinstance(verification, dict) and verification.get("status") == "approved":
            # what it approved, the job as recorded (plan, spec, scope, dependencies): stale after a material change
            verification.update(fingerprint=oversight.job_fingerprint(job, ROOT), fingerprint_version=oversight.FINGERPRINT_VERSION)
        if scope_gate:
            job["scope_check"] = {"planner_said": scope_gate, "request": str(args.summary or "")[:20_000], "at": now_iso()}
        if clarification:
            job["human_clarification_question"] = clarification
            job["clarification_asked_at"] = now_iso()
            job["clarification_run_id"] = os.environ.get("ORCHESTRATOR_RUN_ID") or job.get("clarification_run_id")
            if scope_gate:
                job["clarification_asker"] = "scope"   # answered on the page with its four choices (POST jobs/<id>/scope-answer)
            elif verification and verification.get("status") in ("rejected", "concerns"):
                job["clarification_asker"] = "architect"
            else:
                job["clarification_asker"] = "planner"
        else:
            job["human_clarification_question"] = None
            job.pop("clarification_asked_at", None)
            job.pop("clarification_run_id", None)
            job.pop("clarification_asker", None)
            if job.get("auto_passed_gates") and not args.no_dispatch:
                job["approved"] = True
                # what was approved, and by whom: the architect's review or, for a plan that needed none, the Plan Gate
                oversight.approve(job, "architect" if (verification or {}).get("status") == "approved" else "gate", ROOT, now_iso())
                try:
                    living_spec.create_deferred_backlog_jobs(PROJECT_CONFIG.runtime_dir, job)
                except Exception:
                    pass

        resource_recovery.planned(job)
        if "required_resources" not in plan and isinstance(spec, dict) and "required_resources" in spec:  # said while the spec was written
            plan["required_resources"] = spec["required_resources"]
        required_resources.planned(job, ROOT)
        dependencies.remember(job, OUTPUT_DIR.parent)
        if got := dependencies.supply(job, ROOT, OUTPUT_DIR.parent):
            print(f"      - Already in this project, so added to the job: {', '.join(got)}.")
        if replan_stop:
            job["replan_stop"] = replan_stop   # what each violation is and what it needs: the job page, the question gate and dispatch read it
        else:
            job.pop("replan_stop", None)

        # Persist nonblocking optional questions from the planner response without extra LLM calls.
        try:
            opt_qs = (risk_result or {}).get("optional_questions") if isinstance(risk_result, dict) else None
            if opt_qs and active_job_id:
                dec_rt = decisions.runtime_for(ROOT)
                existing_norms = {
                    " ".join(str(item.get("question") or "").split()).lower()
                    for item in decisions.load(dec_rt)
                    if item.get("status") in ("open", "accepted", "dismissed")
                }
                for oq in opt_qs[:4]:
                    q_text = " ".join(str(oq.get("question") or "").split())[:300]
                    if not q_text or q_text.lower() in existing_norms or decisions.is_meta_question(q_text):
                        continue
                    decisions.open_decision(
                        dec_rt,
                        q_text,
                        options=oq.get("options") or [],
                        recommended=str(oq.get("proposed_default") or ""),
                        importance=str(oq.get("importance") or ""),
                        impact=str(oq.get("impact") or ""),
                        reversibility=str(oq.get("reversibility") or ""),
                        affects={"jobs": [active_job_id], "tasks": list(oq.get("affected_tasks") or []), "product": oq.get("importance") == "high_impact"},
                        blocking=False,
                        show_optional=True,
                        source=f"planner:{active_job_id}",
                    )
                    existing_norms.add(q_text.lower())
        except Exception:
            pass
        if existing_job and isinstance(existing_job.get("intent_baseline"), dict):
            job["intent_baseline"] = existing_job["intent_baseline"]
        living_spec.ensure_intent_baseline(
            job,
            raw_input=job.get("raw_input") or raw_input_text,
            spec=spec,
            source="spec_generation",
        )
        if isinstance(plan.get("tasks"), list):
            job_runs.ensure_task_ids([t for t in plan["tasks"] if isinstance(t, dict)])
        job["run_breakdown"] = job_runs.breakdown(job)

        if not clarification and gate_result.get("plan_gate_passed") and llm_sessions:
            model_outcomes.record(job, "planner", planner, actual_planner, "plan_gate_passed")
        if lineage_inherited:
            job["inherited"] = lineage_inherited
        # Preserve handoff checkpoints written during planning (existing job file or initial draft checkpoint).
        _draft_cp_to_clear = False
        try:
            from orchestrator.scripts import llm as _llm_mod
            draft_cp = _llm_mod.consume_planning_checkpoint(active_job_id, ROOT, unlink=False)
            disk_cp = None
            if paths.job_file.exists():
                disk_cp = (json.loads(paths.job_file.read_text(encoding="utf-8")) or {}).get("handoff_checkpoint")
            if isinstance(disk_cp, dict):
                job["handoff_checkpoint"] = disk_cp
            elif isinstance(draft_cp, dict):
                job["handoff_checkpoint"] = draft_cp
            _draft_cp_to_clear = bool(draft_cp is not None)
        except Exception:
            pass
        if existing_job:
            job.pop("revision_tasks", None)
            if not replan_stop and (args.feedback or args.revision_brief_file):
                job["revision_tasks"] = plan_edit.revision_tasks(
                    (previous_state.get("plan") or {}).get("tasks") or [], plan.get("tasks") or [])
            save_job_step(paths.job_file, job)
        else:
            write_json(paths.job_file, job)
        if _draft_cp_to_clear:
            try:
                from orchestrator.scripts import llm as _llm_mod
                _llm_mod.clear_planning_checkpoint(active_job_id, ROOT)
            except Exception:
                pass
        write_text(paths.brief_file, body)
        # Only once the planned job is safely on disk does the waiting one go.
        if args.replaces and not existing_job and living_spec.replace_waiting_job(PROJECT_CONFIG.runtime_dir, args.replaces, job):
            write_json(paths.job_file, job)
        if not existing_job:
            from orchestrator import run_events
            run_events.emit("job_created", job_id=job["job_id"])  # how `orchestrator job create` learns which job it made
        try:
            write_json(paths.output_dir / "spec.json", spec)
            write_text(paths.output_dir / "spec.md", living_spec.to_markdown(spec, gate_result))
        except Exception:
            pass
        if args.epic and not existing_job:
            try:
                from orchestrator import epics as epic_store
                epic_store.attach_job(PROJECT_CONFIG.runtime_dir, args.epic, job_id)
            except Exception:
                pass  # the epic was removed meanwhile: the job still exists

    # --- DESIGN PREVIEW ---
    if (args.stitch or args.job_type == "design") and not clarification:
        print("\n" + "\033[1;96m🎨 \033[0m" * 15)
        print(f"\033[1;96mDESIGN SPEC READY: {plan.get('title', 'Untitled')}\033[0m")
        print(f"\033[1;96mSummary:\033[0m {plan.get('summary', 'N/A')}")
        print(f"\033[1;96mVibe:\033[0m    \033[1;97m{plan.get('vibe', 'N/A')}\033[0m")
        
        comps = plan.get('visual_components', [])
        if comps:
            print("\033[1;96mKey Components:\033[0m")
            for comp in comps[:3]:
                print(f"  - {comp}")
            if len(comps) > 3:
                print(f"  \033[90m...and {len(comps)-3} more\033[0m")
        
        print("\033[1;96m🎨 \033[0m" * 15 + "\n")

    # --- COVERAGE & TEST EXPANSION REPORT ---
    if (args.job_type == "coverage" or job_type == "test-audit") and not clarification:
        suites = plan.get("target_suites") or plan.get("expected_test_files", [])
        if isinstance(suites, str):
            suites = [suites]
        subsystems = plan.get("target_subsystems", [])
        if isinstance(subsystems, str):
            subsystems = [subsystems]
        est_tests = plan.get("estimated_tests_added") or f"~{max(3, len(plan.get('audit_goals', [])) * 2)} focused unit tests"
        est_cov = plan.get("estimated_coverage_increase") or "+5.0% - +10.0% (target subsystems)"
        user_benefit = plan.get("user_benefit")
        if not user_benefit:
            sub_name = ', '.join(subsystems) if subsystems else 'core application modules'
            user_benefit = f"Eliminates regressions, ensures reliable error recovery, and prevents unexpected crashes across {sub_name}."

        if suites:
            print("[suites] " + json.dumps([str(x) for x in suites]))  # the live run status counts these
        print("\n" + "\033[1;92m=" * 58 + "\033[0m")
        print(f"   \033[1;92m🧪 TEST COVERAGE EXPANSION REPORT\033[0m")
        print("\033[1;92m=" * 58 + "\033[0m")
        print(f"   \033[1;36m• Target Title:\033[0m          \033[1;97m{plan.get('title', title)}\033[0m")
        if subsystems:
            print(f"   \033[1;36m• Focus Subsystems:\033[0m      \033[97m{', '.join(subsystems)}\033[0m")
        if suites:
            suite_str = ", ".join(suites[:4])
            if len(suites) > 4:
                suite_str += f" (+{len(suites)-4} more)"
            print(f"   \033[1;36m• Target Test Suite(s):\033[0m  \033[1;93m{suite_str}\033[0m")
        print(f"   \033[1;36m• Anticipated Tests:\033[0m     \033[1;92m{est_tests}\033[0m")
        print(f"   \033[1;36m• Estimated Coverage Δ:\033[0m  \033[1;95m{est_cov}\033[0m")
        print(f"   \033[1;36m• End-User Benefit:\033[0m      \033[97m{user_benefit}\033[0m")
        print("\033[1;92m=" * 58 + "\033[0m\n")

    try:
        job_file_display = str(paths.job_file.relative_to(ROOT))
    except ValueError:
        job_file_display = str(paths.job_file)

    verb = "Updated" if existing_job else "Created"
    print(f"      - {verb} job file: {job_file_display}")
    if issue_number:
        print(f"      - {verb} issue: #{issue_number}")

    if not args.no_dispatch and status == "planned" and (waits := oversight.dispatch_block(read_json(paths.job_file), ROOT)):
        print(f"[3/3] Skipping dispatch: {waits}", flush=True)  # for the person to approve, which isn't a failed run
    elif not args.no_dispatch and status == "planned":
        print(f"[3/3] Scheduling job {job_id}...", flush=True)
        import subprocess
        subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "schedule_job.py"), str(paths.job_file)],
            check=True,
            cwd=str(ROOT),
        )
        print("Done.", flush=True)
    else:
        print("[3/3] Skipping dispatch (--no-dispatch).", flush=True)


if __name__ == "__main__":
    main()
