"""The acceptance criteria a job's work must meet, in one place for every step that judges the work.

A job's criteria live in its plan (`plan.acceptance_criteria`, plain text) and in its living spec (`spec.acceptance_criteria`
with who asked for each, plus requirements that came from the person's feedback). The builder was shown the plan's list, but the
debugger and the reviewer only got the original brief. So a requirement added later ("Increase foliage density 2x") never reached
the fix loop, which drifted to making tests pass, and the reviewer had nothing to check the diff against. These helpers are pure:

    criteria(job)        the distinct criteria, the person's own first
    block(job)           them as a prompt section ("" when there are none)
    diff_warnings(job)   red flags from what the job changed, for the reviewer (a product job that only touched tests)
"""
from __future__ import annotations

import re
from pathlib import Path, PurePosixPath
from typing import Any

from orchestrator import builder_check
from orchestrator.job_scope import TEST_TYPES, is_test_file

MAX_CRITERIA = 12
MAX_TEXT = 300
CRITERION_ID = re.compile(r"^AC-(\d{1,3})$")
# Said by every plan; it asks for nothing a reviewer could check.
GENERIC = {"implementation matches provided instructions."}
# Where a requirement came from the person themselves, not from the planner's inference.
PERSON_SOURCES = {"user_experience_feedback", "user_prompt", "human_feedback"}


def _text(value: Any, max_chars: int | None = MAX_TEXT) -> str:
    clean = re.sub(r"\s+", " ", str(value or "")).strip()
    return clean if max_chars is None else clean[:max_chars]


def _next_ac_id(used: set[str], *, start_after_max: bool = False) -> str:
    if start_after_max:
        nums = [int(m.group(1)) for x in used if (m := CRITERION_ID.match(x))]
        return f"AC-{1 + max(nums or [0])}"
    n = 1
    while f"AC-{n}" in used:
        n += 1
    return f"AC-{n}"


def assign_ids(items: list[dict[str, Any]], previous: list[dict[str, Any]] | None = None) -> None:
    """Assign persistent, collision-free AC-N IDs in place, preserving IDs from `previous` and existing unique IDs."""
    prior: dict[str, str] = {}
    for item in previous or []:
        if isinstance(item, dict) and item.get("id") and item.get("text"):
            prior[_text(item["text"], max_chars=None).lower()] = str(item["id"]).strip()
    own = [str(item.get("id")).strip() if isinstance(item, dict) and item.get("id") else None for item in items]
    final: list[str | None] = [None] * len(items)
    taken: set[str] = set()
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        keep = prior.get(_text(item.get("text"), max_chars=None).lower())
        if keep and keep not in taken:
            final[i] = keep
            taken.add(keep)
    reserved = taken | set(prior.values())  # dropped criterion IDs are never reused for new criteria
    for i in range(len(items)):
        if final[i] is None and own[i] and own[i] not in reserved:
            final[i] = own[i]
            reserved.add(own[i])
    for i in range(len(items)):
        if final[i] is None and isinstance(items[i], dict):
            cid = _next_ac_id(reserved, start_after_max=True)
            final[i] = cid
            reserved.add(cid)
    for item, cid in zip(items, final):
        if isinstance(item, dict) and cid:
            item["id"] = cid


def criteria(job: dict[str, Any], *, limit: int | None = MAX_CRITERIA) -> list[dict[str, Any]]:
    """[{"id", "text", "person"}] for the job: spec criteria, requirements that came from the person's feedback, and the plan's list.
    `person` is true when the person asked for it. Distinct by wording, the person's own first."""
    found: dict[str, dict[str, Any]] = {}
    max_chars = None if limit is None else MAX_TEXT

    def add(text: Any, person: bool, cid: Any = None) -> None:
        clean = _text(text, max_chars=max_chars)
        key = clean.lower()
        if not clean or key in GENERIC:
            return
        clean_id = str(cid).strip() if cid else ""
        if key in found:
            found[key]["person"] = found[key]["person"] or person
            if clean_id and not found[key].get("id"):
                found[key]["id"] = clean_id
        else:
            found[key] = {"id": clean_id, "text": clean, "person": person}

    if isinstance(job.get("intent_baseline"), dict):
        from orchestrator import living_spec
        base = living_spec.effective_intent_baseline(job)
        covers = {str(x).strip() for x in ((job.get("story") or {}).get("covers") or []) if str(x).strip()}
        for item in base.get("requirements") or []:
            if isinstance(item, dict):
                rid = str(item.get("id") or "").strip()
                if covers and rid and rid not in covers:
                    continue
                add(item.get("text"), True, rid)
        for item in base.get("acceptance_criteria") or []:
            if isinstance(item, dict):
                rid = str(item.get("id") or "").strip()
                if covers and rid and rid not in covers and rid.startswith("FR-"):
                    continue
                add(item.get("text"), item.get("provenance") == "explicit" or True, rid)

    spec = job.get("spec") if isinstance(job.get("spec"), dict) else {}
    for item in spec.get("acceptance_criteria") or []:
        if isinstance(item, dict):
            add(item.get("text"), item.get("provenance") == "explicit" or item.get("source") in PERSON_SOURCES, item.get("id"))
        else:
            add(item, False)
    for item in spec.get("functional_requirements") or []:
        if isinstance(item, dict) and item.get("source") == "user_experience_feedback":
            add(item.get("text"), True, item.get("id"))
    plan = job.get("plan") if isinstance(job.get("plan"), dict) else {}
    for item in plan.get("acceptance_criteria") or []:
        if isinstance(item, dict):
            add(item.get("text"), False, item.get("id"))
        else:
            add(item, False)
    ordered = sorted(found.values(), key=lambda c: not c["person"])  # stable: the person's own first
    used_ids: set[str] = set()
    for item in ordered:
        cid = item.get("id") or ""
        if cid and cid not in used_ids:
            used_ids.add(cid)
        else:
            item["id"] = ""
    for item in ordered:
        if not item.get("id"):
            cid = _next_ac_id(used_ids)
            item["id"] = cid
            used_ids.add(cid)
    return ordered if limit is None else ordered[:limit]


def block(job: dict[str, Any], *, limit: int | None = MAX_CRITERIA) -> str:
    """The criteria as a section for a model's prompt, or "" when the job has none."""
    items = criteria(job, limit=limit)
    if not items:
        return ""
    lines = [f"- [{c['id']}] {'[asked for by the person] ' if c['person'] else ''}{c['text']}" for c in items]
    return ("Acceptance criteria for this job. The work is only done when the change itself meets each one; passing tests "
            "does not satisfy them:\n" + "\n".join(lines) + "\n")


def changed_files(job: dict[str, Any]) -> list[str]:
    """Files the job changed or added, without local tool state."""
    files = [*(job.get("ai_modified_files") or []), *(job.get("ai_untracked_files") or [])]
    return sorted({f for f in files if isinstance(f, str) and f and not builder_check.is_ignored_tool_path(f)})


def diff_warnings(job: dict[str, Any]) -> list[str]:
    """Red flags from what the job changed, for the reviewer: a job that asks for product behavior but only changed tests."""
    if not job or job.get("type") in TEST_TYPES or job.get("output_scope") == "tests-only":
        return []
    files = changed_files(job)
    if not files or not all(is_test_file(PurePosixPath(f.replace("\\", "/"))) for f in files):
        return []
    items = criteria(job)
    asked = items[0]["text"] if items else str(job.get("title") or "the brief")
    shown = ", ".join(files[:4]) + (f" and {len(files) - 4} more" if len(files) > 4 else "")
    return [f"Every file this job changed is a test file ({shown}), but it asks for: {asked}. "
            "Check that the product itself changed to meet it, not only the tests."]


def definition_of_done(job: dict[str, Any]) -> dict[str, Any]:
    """Derive the stable Definition of Done from the effective approved intent baseline."""
    from orchestrator import living_spec
    base = living_spec.effective_intent_baseline(job)
    reqs = criteria(job, limit=None)
    job_type = str(job.get("type") or "").lower()
    scope = str((job.get("spec") or {}).get("execution_scope") or "").lower()
    entries = []
    for req in reqs:
        txt = str(req.get("text") or "").lower()
        if scope == "report-only" or job_type == "research":
            method = "source_grounded_research"
        elif any(w in txt for w in ("layout", "render", "screen", "ui", "button", "visual", "color", "icon")):
            method = "visual_inspection"
        elif any(w in txt for w in ("deploy", "server", "docker", "config", "pipeline", "runtime")):
            method = "runtime_observation"
        else:
            method = "automated_test"
        entries.append({**req, "verification_method": method})
    return {
        "requirements": entries,
        "constraints": list(base.get("constraints") or []),
        "non_goals": list(base.get("non_goals") or []),
    }


def _changed_setup(recorded: Any, config: Any) -> str | None:
    """Why evidence recorded under `recorded` (a `test_commands.setup_fingerprint`) no longer applies to `config`, or
    None. Evidence from before the setup was recorded, or a caller without a config, is not judged."""
    if config is None or not isinstance(recorded, str) or not recorded:
        return None
    from orchestrator import test_commands
    if recorded == test_commands.setup_fingerprint(config):
        return None
    return "The project's build, test or check setup changed since this job was verified. Run the checks again."


def _missing_reproducer(job: dict[str, Any], plan: dict[str, Any], test_cases: Any) -> str | None:
    """A bug fix keeps its reproduction: at least one automated regression case that says how to make the bug happen
    (`steps`) and what should happen instead (`expected`), so the fix stays checkable after the report is forgotten."""
    if str(job.get("type") or "") not in ("bug", "bug-fix"):
        return None
    for case in plan.get("test_cases") or []:
        if not isinstance(case, dict) or test_cases.is_manual(case):
            continue
        try:
            purpose = test_cases.case_dimensions(case)["purpose"]
        except test_cases.TestCaseError:
            continue
        if purpose == "regression" and test_cases._list(case.get("steps")) and str(case.get("expected") or "").strip():
            return None
    return ("This bug fix has no automated regression test case that keeps its reproduction. Add one (purpose regression, "
            "with the steps that reproduce the bug and the expected result), then complete the job.")


def _unmapped_requirements(job: dict[str, Any]) -> str | None:
    """Why the job's planned test cases no longer account for its acceptance criteria, judged on the plan as it is now
    (a plan can be edited, re-planned or approved with `test_case_problems` after it was checked), or None. Jobs planned
    without test cases are not judged."""
    plan = job.get("plan") if isinstance(job.get("plan"), dict) else {}
    if not (plan.get("test_cases") or plan.get("test_case_problems")):
        return None
    from orchestrator.scripts import test_cases
    problems = test_cases.plan_problems(plan)
    if not problems and (reproducer := _missing_reproducer(job, plan, test_cases)):
        return reproducer
    if not problems:
        return None
    what = " ".join(" ".join(problem.split()) for problem in problems)
    return ("The plan's test cases do not account for its requirements: " + (what if len(what) <= 600 else what[:600] + " …")
            + " Add or fix the test cases (Edit plan), then complete the job.")


def missing_completion_evidence(
    job: dict[str, Any],
    *,
    root: Path | None = None,
    head: str | None = None,
    find: Any = None,
    config: Any = None,
) -> list[str]:
    """Authoritative completion check: return reasons why `job` lacks positive verified evidence. With the project's
    `config`, evidence recorded under a different build, test or check setup is stale."""
    from orchestrator import job_parts, oversight
    blk = job.get("blocker")
    if isinstance(blk, dict) and blk.get("kind"):
        if root is not None:
            try:
                from orchestrator import blockers
                if blockers.is_cleared(blk, root, job=job) is not True:
                    return [f"Unresolved blocker: {blk.get('title') or blk.get('kind')}."]
            except Exception:
                return [f"Unresolved blocker: {blk.get('title') or blk.get('kind')}."]
        else:
            return [f"Unresolved blocker: {blk.get('title') or blk.get('kind')}."]
    if root is not None:
        try:
            from orchestrator import quality_gate
            if quality_gate.completion_blocked(root, job):
                return ["Engineering quality gate is holding completion."]
        except Exception:
            pass

    if gap := _unmapped_requirements(job):
        return [gap]

    if job_parts.has_parts(job):
        ov_parent = job.get("outcome_verification")
        if not isinstance(ov_parent, dict) or ov_parent.get("result") != "passed":
            return ["Integrated parent verification has not passed."]
        rev_meta = ov_parent.get("review") if isinstance(ov_parent.get("review"), dict) else {}
        if rev_meta.get("skipped") and not rev_meta.get("not_applicable"):
            return ["Integrated parent verification review was skipped."]
        parent_fp = ov_parent.get("fingerprint") or ov_parent.get("requirements")
        if not parent_fp or parent_fp != job_parts.fingerprint(job):
            return ["Integrated parent verification is missing or stale after parts or requirements changed."]
        if gap := _changed_setup(ov_parent.get("setup"), config):
            return [gap]
        if find is not None and not job_parts.outcome_done(job, find):
            return ["One or more parent requirements or child parts are not yet fulfilled."]
        return []

    if str(job.get("test_status") or "").lower() == "passed" and (gap := _changed_setup(job.get("verification_setup"), config)):
        return [gap]
    ro = job.get("review_outcome") if isinstance(job.get("review_outcome"), dict) else {}
    mandatory = criteria(job, limit=None)
    # Historical records without commit bindings cannot authorize a *new* completion decision when `head` is known.
    require_binding = bool(head and str(job.get("status") or "") not in ("completed", "archived") and (ro or mandatory))
    current, why_stale = oversight.review_current(job, head=head, require_binding=require_binding)
    if not current:
        return [f"Verification is stale ({why_stale})."]

    if str(job.get("test_status") or "").lower() == "failed" or (job.get("_test_execution") or {}).get("empty_tests"):
        return ["Required tests failed or executed zero tests."]
    tv = job.get("test_validation") if isinstance(job.get("test_validation"), dict) else None
    if tv is not None and tv.get("passed") is False:
        return [f"Required test validation did not pass ({tv.get('kind') or 'failed'})."]

    if ro.get("unreadable_review"):
        return ["Review verdict was unreadable; cannot verify outcomes."]
    if ro.get("missing_evidence"):
        return ["Acceptance criteria lack verification evidence."]
    if ro.get("needs_changes"):
        return ["Review requested changes or found unmet criteria."]
    if ro.get("unmet_criteria") or ro.get("unverified_criteria"):
        return ["Some mandatory acceptance criteria remain unmet or unverified."]
    ov = job.get("outcome_verification")
    if isinstance(ov, list):
        ov_gaps = [
            f"Requirement {r.get('id') or r.get('text')} is {r.get('status') or 'unverified'}."
            for r in ov
            if isinstance(r, dict) and (
                str(r.get("status") or "").lower() != "met"
                or str(r.get("evidence_kind") or "").lower() == "unsupported"
                or (head and not r.get("reviewed_commit") and require_binding)
                or (head and r.get("reviewed_commit") and r.get("reviewed_commit") != head)
            )
        ]
        if ov_gaps:
            return ov_gaps
    if not mandatory:
        return []
    if not isinstance(ov, list) or not ov:
        return ["Missing outcome verification records for mandatory requirements."]
    by_id: dict[str, dict[str, Any]] = {}
    by_text: dict[str, dict[str, Any]] = {}
    for rec in ov:
        if not isinstance(rec, dict):
            continue
        rid = str(rec.get("id") or "").strip()
        rtxt = _text(rec.get("text"), max_chars=None).lower()
        if rid:
            by_id[rid] = rec
        if rtxt:
            by_text[rtxt] = rec
    gaps: list[str] = []
    for req in mandatory:
        rid = str(req.get("id") or "").strip()
        rtxt = _text(req.get("text"), max_chars=None).lower()
        rec = by_id.get(rid) or by_text.get(rtxt)
        if not rec:
            gaps.append(f"Requirement {rid or req.get('text')} has no verification record.")
        elif rtxt and _text(rec.get("text"), max_chars=None).lower() != rtxt:
            gaps.append(f"Requirement {rid or req.get('text')} wording changed after verification.")
        elif str(rec.get("status") or "").lower() != "met":
            gaps.append(f"Requirement {rid or req.get('text')} is {rec.get('status') or 'unverified'}.")
        elif str(rec.get("evidence_kind") or "").lower() == "unsupported" or not str(rec.get("evidence") or "").strip():
            gaps.append(f"Requirement {rid or req.get('text')} is missing supporting evidence.")
        elif head and not rec.get("reviewed_commit") and require_binding:
            gaps.append(f"Requirement {rid or req.get('text')} evidence is not bound to current commit.")
        elif head and rec.get("reviewed_commit") and rec.get("reviewed_commit") != head:
            gaps.append(f"Requirement {rid or req.get('text')} evidence is stale for current commit.")
    return gaps
