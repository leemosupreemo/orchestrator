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

import hashlib
import re
from pathlib import Path, PurePosixPath
from typing import Any, Callable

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


# How Orchestrator's own notes to the AI begin. Before 249d098b a retry's note was saved as if the person had written it.
_RETRY_NOTE = re.compile(r"Changing approach — the previous attempt|Previous patch stalled\. Use a materially different approach|Review blockers:")
# And a check it added to the plan itself when it asked for a change to be trimmed, until that turned out to void the approval.
_OWN_CHECK = "no unplanned files: remove each of these unless the task needs it:"


def without_retry_notes(job: dict[str, Any]) -> dict[str, Any]:
    """`job` without requirements that are only sentences of Orchestrator's own retry notes: nothing can meet "Do not repeat
    them". A sentence that the plan or the person also asked for stays. The job itself when there are none; never changes it."""
    spec: dict[str, Any] = job["spec"] if isinstance(job.get("spec"), dict) else {}
    history = [str(h.get("feedback") or "") for h in spec.get("feedback_history") or [] if isinstance(h, dict)]
    ours: set[str] = set()
    asked: set[str] = set()
    for text in history:  # split exactly as experience_loop.apply_feedback_to_spec did
        (ours if _RETRY_NOTE.match(text) else asked).update(_text(s, None).strip(" .").lower() for s in re.split(r"(?<=[.!?])\s+|\n+", text))
    key = lambda item: _text(item.get("text") if isinstance(item, dict) else item, None).strip(" .").lower()  # noqa: E731
    asked |= {key(item) for name in ("acceptance_criteria", "functional_requirements") for item in spec.get(name) or []
              if not isinstance(item, dict) or item.get("source") != "user_experience_feedback"}
    ours -= asked
    ours |= {key(item) for item in spec.get("acceptance_criteria") or []
             if isinstance(item, dict) and item.get("source") == "orchestrator" and key(item).startswith(_OWN_CHECK)}
    if not ours:
        return job

    def cleaned(record: Any, *names: str) -> Any:
        return {**record, **{n: [x for x in record[n] if key(x) not in ours] for n in names if isinstance(record.get(n), list)}} \
            if isinstance(record, dict) else record

    out = {**job, "spec": cleaned(spec, "acceptance_criteria", "functional_requirements", "locked_behaviors")}
    for name in ("plan", "intent_baseline"):
        if name in job:
            out[name] = cleaned(job[name], "acceptance_criteria", "requirements")
    return cleaned(out, "outcome_verification")


def criteria(job: dict[str, Any], *, limit: int | None = MAX_CRITERIA) -> list[dict[str, Any]]:
    """[{"id", "text", "person"}] for the job: spec criteria, requirements that came from the person's feedback, and the plan's list.
    `person` is true when the person asked for it. Distinct by wording, the person's own first."""
    job = without_retry_notes(job)
    found: dict[str, dict[str, Any]] = {}
    max_chars = None if limit is None else MAX_TEXT
    waived = job.get("waived") if isinstance(job.get("waived"), dict) else {}

    def add(text: Any, person: bool, cid: Any = None) -> None:
        clean = _text(text, max_chars=max_chars)
        key = clean.lower()
        clean_id = str(cid).strip() if cid else ""
        if not clean or key in GENERIC or clean_id in waived:  # waived: the person decided, with why, that the job doesn't need it
            return
        if key in found:
            found[key]["person"] = found[key]["person"] or person
            if clean_id:
                sids = found[key].setdefault("source_ids", [found[key]["id"]] if found[key].get("id") else [])
                if clean_id not in sids:
                    sids.append(clean_id)
                if not found[key].get("id"):
                    found[key]["id"] = clean_id
        else:
            entry: dict[str, Any] = {"id": clean_id, "text": clean, "person": person}
            if clean_id:
                entry["source_ids"] = [clean_id]
            found[key] = entry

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
    for item in job.get("external_requirements") or []:
        if isinstance(item, dict):
            add(item.get("text"), True, item.get("id"))
        elif isinstance(item, str):
            add(item, True)
    has_figma = any(isinstance(l, dict) and l.get("provider") == "figma" for l in (job.get("external_links") or []))
    if has_figma and job.get("design_direction") == "custom":
        add("Match the attached Figma design's layout, spacing, typography, and colors closely", True, "AC-FIGMA-FIDELITY")
    elif has_figma and job.get("design_direction") == "match":
        add("Adapt the attached Figma design to the project's existing design system while preserving layout structure", True, "AC-FIGMA-FIDELITY")
    plan = job.get("plan") if isinstance(job.get("plan"), dict) else {}
    for item in plan.get("acceptance_criteria") or []:
        if isinstance(item, dict):
            add(item.get("text"), False, item.get("id"))
        else:
            add(item, False)
    # Delegated plan details need the same commit-bound evidence as other criteria.
    # Bind IDs to wording so a changed detail never inherits an earlier waiver.
    review = job.get("verification")
    if isinstance(review, dict) and review.get("status") == "approved":
        for finding in review.get("builder_obligations") or []:
            if isinstance(finding, dict) and (text := str(finding.get("summary") or "").strip()):
                key = hashlib.sha256(text.encode()).hexdigest()[:12]
                add("Verify the delegated detail: " + text, False, f"AC-DETAIL-{key}")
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
        sids = item.get("source_ids") or []
        if len(sids) <= 1:
            item.pop("source_ids", None)
    return ordered if limit is None else ordered[:limit]


def block(job: dict[str, Any], *, limit: int | None = MAX_CRITERIA) -> str:
    """The criteria as a section for a model's prompt, or "" when the job has none."""
    items = criteria(job, limit=limit)
    if not items:
        return ""
    lines = [f"- [{c['id']}] {'[asked for by the person] ' if c['person'] else ''}{c['text']}" for c in items]
    return ("Acceptance criteria for this job. The work is only done when the change itself meets each one; passing tests "
            "does not satisfy them:\n" + "\n".join(lines) + "\n")


def _norm_text(text: Any) -> str:
    return " ".join(str(text or "").split()).lower()


def _record_matches_req(rec: dict[str, Any] | None, req: dict[str, Any]) -> bool:
    if not isinstance(rec, dict) or rec.get("invalidated"):
        return False
    req_norm = _norm_text(req.get("text"))
    rec_hash = str(rec.get("text_hash") or "").strip()
    if rec_hash and req_norm:
        import hashlib
        if rec_hash != hashlib.sha1(req_norm.encode("utf-8")).hexdigest()[:12]:
            return False
    rec_req_text = _norm_text(rec.get("requirement_text") or rec.get("text"))
    if rec_req_text and req_norm and rec_req_text != req_norm:
        return False
    return True


def requirement_evidence(job: dict[str, Any]) -> list[dict[str, Any]]:
    """Traceability table rows mapping job requirements (Jira/Figma/Spec) to verification evidence and status."""
    items = criteria(job, limit=None)
    if not items:
        return []
    lookup = verification_records(job)
    ext_by_id = {
        str(r.get("id") or "").strip(): r
        for r in (job.get("external_requirements") or []) if isinstance(r, dict) and r.get("id")
    }
    raw_ver = (job.get("verification") or {}).get("records") if isinstance(job.get("verification"), dict) else None
    ver_by_id = {str(r.get("id") or "").strip(): r for r in (raw_ver or []) if isinstance(r, dict) and r.get("id")}
    rows: list[dict[str, Any]] = []
    for c in items:
        cid = c["id"]
        rec = lookup(c)
        if rec and not _record_matches_req(rec, c):
            rec = None
        if not rec:
            cand = ver_by_id.get(cid)
            if cand and _record_matches_req(cand, c):
                rec = cand
        if not rec:
            for sid in c.get("source_ids") or []:
                cand = ver_by_id.get(sid)
                if cand and _record_matches_req(cand, c):
                    rec = cand
                    break
        ext = ext_by_id.get(cid)
        if not ext:
            for sid in c.get("source_ids") or []:
                if sid in ext_by_id:
                    ext = ext_by_id[sid]
                    break
        if cid == "AC-FIGMA-FIDELITY":
            source = "Figma"
        elif ext:
            source = f"{str(ext.get('source') or 'External').title()} {ext.get('ref') or ''}".strip()
        else:
            source = "Spec" if c.get("person") else "Plan"
        if isinstance(rec, dict):
            r_status = str(rec.get("status") or "").lower()
            if r_status in ("passed", "verified", "met") or rec.get("verified") is True or rec.get("met") is True:
                status = "Verified"
                default_ev = "Visually verified" if cid == "AC-FIGMA-FIDELITY" else "Verification passed"
            elif r_status in ("failed", "unmet") or rec.get("met") is False:
                status = "Failed"
                default_ev = "Visual differences found" if cid == "AC-FIGMA-FIDELITY" else "Verification failed"
            elif cid == "AC-FIGMA-FIDELITY" and rec.get("screenshot"):
                status = "Pending"
                default_ev = "Visual comparison completed" if rec.get("comparison_completed") else "Screenshot available"
            else:
                status = "Pending"
                default_ev = "Awaiting visual verification" if cid == "AC-FIGMA-FIDELITY" else "Awaiting verification"
            evidence = str(rec.get("evidence") or rec.get("kind") or rec.get("method") or default_ev)
        else:
            status = "Pending"
            evidence = "Awaiting visual verification" if cid == "AC-FIGMA-FIDELITY" else "Awaiting verification"
        rows.append({
            "id": cid,
            "source_ids": c.get("source_ids") or [cid],
            "source": source,
            "text": c["text"],
            "evidence": evidence,
            "status": status,
        })
    return rows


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


# Gaps that only running the build and checks again can close: the checks were recorded under another setup (or before setups
# were recorded), or their configuration needs fixing first. Nothing about the implementation is in question.
OUTDATED_SETUP_MARKERS = ("setup changed since this job was verified", "recorded before required checks were tracked")
AUTO_VERIFICATION_RETRIES = 1  # the checks are rerun by themselves this many times before a person is asked


def outdated_setup(gaps: list[str]) -> bool:
    """Whether the first reason a job can't complete is that its checks were run under a setup that no longer applies."""
    return bool(gaps) and any(marker in gaps[0] for marker in OUTDATED_SETUP_MARKERS)


def _changed_setup(recorded: Any, config: Any, job: dict[str, Any] | None = None) -> str | None:
    """Why the job's recorded evidence (`recorded`, a `test_commands.setup_fingerprint`) cannot authorize completion under
    `config`, or None. A job already completed or archived is history and is left alone, as is a caller without a config.
    An active job is refused when the configuration can't be read, when its evidence was recorded under another setup, and
    when its evidence has no fingerprint at all while mandatory checks apply: the fingerprint is never generated for
    evidence that was collected without one."""
    if config is None or str((job or {}).get("status") or "") in ("completed", "archived"):
        return None
    from orchestrator import test_commands
    mandatory, problems = test_commands.mandatory_for(config)
    if problems:
        return "The project's verification configuration can't be read (" + "; ".join(problems[:2]) + "). Fix it, then run the checks again."
    if isinstance(recorded, str) and recorded:
        if recorded == test_commands.setup_fingerprint(config):
            return None
        return "The project's build, test or check setup changed since this job was verified. Run the checks again."
    if mandatory:
        return ("This job's verification was recorded before required checks were tracked (" + ", ".join(mandatory[:3])
                + "). Run the checks again.")
    return None


BUG_TYPES = ("bug", "bug-fix")
NO_REPRODUCTION = {"unable_to_reproduce": "Unable to reproduce", "not_applicable": "Not applicable"}


def _reproducers(plan: dict[str, Any], test_cases: Any) -> list[dict[str, Any]]:
    """The plan's automated regression cases that say how to make the bug happen (`steps`) and what should happen instead
    (`expected`)."""
    found = []
    for case in plan.get("test_cases") or []:
        if not isinstance(case, dict) or test_cases.is_manual(case):
            continue
        try:
            purpose = test_cases.case_dimensions(case)["purpose"]
        except test_cases.TestCaseError:
            continue
        if purpose == "regression" and test_cases._list(case.get("steps")) and str(case.get("expected") or "").strip():
            found.append(case)
    return found


def _declared_no_reproduction(plan: dict[str, Any]) -> tuple[str, str] | None:
    """A bug fix may say, with a reason, that its failure could not be reproduced or that reproducing it does not apply
    (a typo, a wording or layout fix): that is the alternative evidence, and a claim with no reason is not one."""
    declared = plan.get("reproduction")
    if not isinstance(declared, dict):
        return None
    status, reason = str(declared.get("status") or "").strip().lower().replace(" ", "_").replace("-", "_"), str(declared.get("reason") or "").strip()
    return (status, reason) if status in NO_REPRODUCTION and reason else None


def _missing_reproducer(job: dict[str, Any], plan: dict[str, Any], test_cases: Any) -> str | None:
    """A bug fix keeps its reproduction: an automated regression case that says how to make the bug happen and what should
    happen instead, so the fix stays checkable after the report is forgotten; or, when that is impractical, a stated reason
    (unable to reproduce, or not applicable)."""
    if str(job.get("type") or "") not in BUG_TYPES or _reproducers(plan, test_cases) or _declared_no_reproduction(plan):
        return None
    return ("This bug fix has no automated regression test case that keeps its reproduction. Add one (purpose regression, "
            "with the steps that reproduce the bug and the expected result), or say why it can't be reproduced "
            "(reproduction: status unable_to_reproduce or not_applicable, with a reason), then complete the job.")


def reproduction(job: dict[str, Any]) -> dict[str, str] | None:
    """Where a bug fix stands on its reproduction, from evidence the job already holds, or None for other jobs:
    `reproduced_before_fix` (a test assigned to the regression case is on record as failing before the fix, and the job's
    tests now pass), `verified_after_fix` (the regression case's tests pass now, but nothing shows they failed first; this
    is never reported as a reproduction), `unable_to_reproduce` or `not_applicable` (with the stated reason), or
    `unrecorded`."""
    if str(job.get("type") or "") not in BUG_TYPES:
        return None
    plan = job.get("plan") if isinstance(job.get("plan"), dict) else {}
    from orchestrator import test_commands
    from orchestrator.scripts import test_cases
    if declared := _declared_no_reproduction(plan):
        return {"status": declared[0], "label": NO_REPRODUCTION[declared[0]], "reason": declared[1]}
    cases = _reproducers(plan, test_cases)
    if not cases:
        return {"status": "unrecorded", "label": "No reproduction recorded", "reason": ""}
    history = (job.get("correction_budget") or {}).get("history") if isinstance(job.get("correction_budget"), dict) else []
    failed_first = [str(name) for entry in history or [] if isinstance(entry, dict) for name in entry.get("failing_tests") or []]
    assigned = [test for case in cases for test in test_cases._list(case.get("tests"))]
    passing = str(job.get("test_status") or "").lower() == "passed"
    if passing and any(test_commands.test_was_reported(test, failed_first) for test in assigned):
        return {"status": "reproduced_before_fix", "label": "Reproduced before the fix, verified after", "reason": ""}
    if passing:
        return {"status": "verified_after_fix", "label": "Verified after the fix (not shown failing first)", "reason": ""}
    return {"status": "unrecorded", "label": "No reproduction recorded", "reason": ""}


def _unmapped_requirements(job: dict[str, Any]) -> str | None:
    """Why the job's planned test cases no longer account for its acceptance criteria, judged on the plan as it is now
    (a plan can be edited, re-planned or approved with `test_case_problems` after it was checked), or None. Jobs planned
    without test cases are not judged."""
    job = without_retry_notes(job)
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


def verification_records(job: dict[str, Any]) -> Callable[[dict[str, Any]], dict[str, Any] | None]:
    """Looks up the review's record of a requirement, by its id, else its wording, ignoring invalidated records."""
    by_id: dict[str, dict[str, Any]] = {}
    by_text: dict[str, dict[str, Any]] = {}
    ov = job.get("outcome_verification")
    for rec in ov if isinstance(ov, list) else []:
        if not isinstance(rec, dict) or rec.get("invalidated"):
            continue
        rid = str(rec.get("id") or "").strip()
        rtxt = _text(rec.get("text"), max_chars=None).lower()
        if rid:
            by_id[rid] = rec
        if rtxt:
            by_text[rtxt] = rec
    return lambda req: by_id.get(str(req.get("id") or "").strip()) or by_text.get(_text(req.get("text"), max_chars=None).lower())


def _require_binding(job: dict[str, Any], mandatory: list[dict[str, Any]], head: str | None) -> bool:
    """Historical records without commit bindings cannot authorize a *new* completion decision when `head` is known."""
    return bool(head and str(job.get("status") or "") not in ("completed", "archived") and (job.get("review_outcome") or mandatory))


def evidence_stale(job: dict[str, Any], mandatory: list[dict[str, Any]], head: str | None) -> str:
    """Why the job's review no longer speaks for its current code and requirements, or ""."""
    from orchestrator import oversight
    current, why = oversight.review_current(job, head=head, require_binding=_require_binding(job, mandatory, head))
    return "" if current else str(why or "changed")


def record_gap(req: dict[str, Any], rec: dict[str, Any] | None, job: dict[str, Any], mandatory: list[dict[str, Any]],
               head: str | None) -> str | None:
    """Why the review's record doesn't prove this requirement on the current code, or None when it does."""
    rid = str(req.get("id") or "").strip()
    rtxt = _text(req.get("text"), max_chars=None).lower()
    name = f"Requirement {rid or req.get('text')}"
    if not rec:
        return f"{name} has no verification record."
    if rtxt and _text(rec.get("text"), max_chars=None).lower() != rtxt:
        return f"{name} wording changed after verification."
    if str(rec.get("status") or "").lower() != "met":
        return f"{name} is {rec.get('status') or 'unverified'}."
    if str(rec.get("evidence_kind") or "").lower() == "unsupported" or not str(rec.get("evidence") or "").strip():
        return f"{name} is missing supporting evidence."
    if head and not rec.get("reviewed_commit") and _require_binding(job, mandatory, head):
        return f"{name} evidence is not bound to current commit."
    if head and rec.get("reviewed_commit") and rec.get("reviewed_commit") != head:
        return f"{name} evidence is stale for current commit."
    return None


def _left_open(job: dict[str, Any], review: dict[str, Any], waived: dict[str, Any]) -> tuple[bool, list[Any]]:
    """(whether the review lacks evidence, the criteria it couldn't confirm), without those the person has since waived. Its
    "lacks evidence" is lifted only when waived criteria are all it was about: files nobody read or claims nobody proved still count."""
    unverified = review.get("unverified_criteria") or []
    lacking = bool(review.get("missing_evidence"))
    ov = job.get("outcome_verification")
    lines, names = set(), []  # how the review words a waived criterion: its own line on it, or a note ending in its id and wording
    for rec in ov if isinstance(ov, list) else []:
        if isinstance(rec, dict) and str(rec.get("id") or "").strip() in waived:
            lines.add(str(rec.get("evidence") or ""))
            names.append(f" {rec['id']}: {rec.get('text') or ''}")
    if not names or not isinstance(unverified, list):
        return lacking, unverified
    left = [u for u in unverified if str(u) not in lines and not str(u).endswith(tuple(names))]
    only_waived = bool(unverified) and not left and not review.get("unsupported_blockers") and not review.get("unreviewed_files")
    return lacking and not only_waived, left


def missing_completion_evidence(
    job: dict[str, Any],
    *,
    root: Path | None = None,
    head: str | None = None,
    find: Any = None,
    config: Any = None,
    own_part_only: bool = False,
) -> list[str]:
    """Authoritative completion check: return reasons why `job` lacks positive verified evidence. With the project's
    `config`, evidence recorded under a different build, test or check setup is stale.
    Set `own_part_only=True` when merging a multi-part job's own Part 1 PR so Part 1 is verified on its own
    evidence without deadlocking on Parts 2+ that wait for Part 1 to be merged."""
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
            if held := quality_gate.hold_reason(root, job):
                return [held]
        except Exception:
            pass

    if blocked := job.get("verification_blocked"):
        names = ", ".join(str(b.get("name")) for b in blocked if isinstance(b, dict))
        if all(isinstance(b, dict) and b.get("kind") == "setup" for b in blocked):
            return [f"The plan's test cases name checks this project can't use ({names}). Edit those test cases, then run the checks again."]
        return [f"Required checks could not run ({names or 'unknown'}): their environment is unavailable. Resolve it and run the checks again."]

    try:
        from orchestrator import blockers
        if prereqs := blockers.unresolved_external_prerequisites(job, root):
            first_p = prereqs[0]
            summary = str(first_p.get("summary") or first_p.get("id") or "").strip().rstrip(".")
            return [f"Unresolved external prerequisite: {summary}."]
    except Exception:
        pass

    if gap := _unmapped_requirements(job):
        return [gap]

    look = find
    if look is None and root is not None and job_parts.part_ids(job):
        from orchestrator import job_lineage
        from orchestrator.project_config import load_project_config
        look = job_lineage.finder((config or load_project_config(Path(root))).runtime_dir)
    if not own_part_only and job_parts.has_parts(job, look):
        ov_parent = job.get("outcome_verification")
        if not isinstance(ov_parent, dict) or ov_parent.get("result") != "passed":
            return ["Integrated parent verification has not passed."]
        rev_meta = ov_parent.get("review") if isinstance(ov_parent.get("review"), dict) else {}
        if rev_meta.get("skipped") and not rev_meta.get("not_applicable"):
            return ["Integrated parent verification review was skipped."]
        parent_fp = ov_parent.get("fingerprint") or ov_parent.get("requirements")
        if not parent_fp or parent_fp != job_parts.fingerprint(job):
            return ["Integrated parent verification is missing or stale after parts or requirements changed."]
        if gap := _changed_setup(ov_parent.get("setup"), config, job):
            return [gap]
        if find is not None and not job_parts.outcome_done(job, find, shared_branch=job_parts.shared_branch_enabled(root)):
            return ["One or more parent requirements or child parts are not yet fulfilled."]
        return []

    if gap := _changed_setup(job.get("verification_setup"), config, job):
        return [gap]
    ro = job.get("review_outcome") if isinstance(job.get("review_outcome"), dict) else {}
    mandatory = criteria(job, limit=None)
    require_binding = _require_binding(job, mandatory, head)
    if why_stale := evidence_stale(job, mandatory, head):
        return [f"Verification is stale ({why_stale})."]

    if (job.get("_test_execution") or {}).get("empty_tests"):
        return ["The test command ran, but it executed zero tests."]
    if str(job.get("test_status") or "").lower() == "failed":
        return ["Required tests failed."]
    tv = job.get("test_validation") if isinstance(job.get("test_validation"), dict) else None
    if tv is not None and tv.get("passed") is False:
        return [f"Required test validation did not pass ({tv.get('kind') or 'failed'})."]

    if ro.get("unreadable_review"):
        return ["Review verdict was unreadable; cannot verify outcomes."]
    waived = job.get("waived") if isinstance(job.get("waived"), dict) else {}
    lacking, unverified = _left_open(job, ro, waived)
    if lacking:
        return ["Acceptance criteria lack verification evidence."]
    if ro.get("needs_changes"):
        return ["Review requested changes or found unmet criteria."]
    if ro.get("unmet_criteria") or unverified:
        return ["Some mandatory acceptance criteria remain unmet or unverified."]
    ov = job.get("outcome_verification")
    if isinstance(ov, list):
        ov_gaps = [
            f"Requirement {r.get('id') or r.get('text')} is {r.get('status') or 'unverified'}."
            for r in ov
            if isinstance(r, dict) and str(r.get("id") or "").strip() not in waived and (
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
    record_for = verification_records(job)
    return [gap for req in mandatory if (gap := record_gap(req, record_for(req), job, mandatory, head))]


def canonical_completion_state(
    job: dict[str, Any],
    *,
    root: Path | None = None,
    head: str | None = None,
    find: Any = None,
    config: Any = None,
) -> dict[str, Any]:
    """Single canonical completion state derived from reconciled evidence and mandatory requirements (P0.7)."""
    gaps = missing_completion_evidence(job, root=root, head=head, find=find, config=config)
    from orchestrator import blockers, requirement_status
    tally = requirement_status.counts(requirement_status.rows(
        job, find=find, head=head, prerequisites=blockers.unresolved_external_prerequisites(job, root)))

    findings = ((job.get("verification") or {}).get("findings") or []) if isinstance(job.get("verification"), dict) else []
    resolved_findings = sum(
        1 for f in findings
        if isinstance(f, dict) and (f.get("resolved") is True or str(f.get("status") or "").lower() == "resolved")
    )
    active_findings = sum(
        1 for f in findings
        if isinstance(f, dict)
        and not (f.get("resolved") is True or str(f.get("status") or "").lower() == "resolved")
        and str(f.get("kind") or "").lower() not in ("nonblocking_concern", "optional_improvement")
    )
    return {
        "complete": not gaps,
        "gaps": gaps,
        "requirements": {
            "total": sum(tally.values()) - tally["waived"],
            "met": tally["verified"],
            "blocked": tally["blocked"],
            "failed": tally["failed"],
            "unverified": tally["unverified"] + tally["not_implemented"],
        },
        "resolved_findings_count": resolved_findings,
        "active_findings_count": active_findings,
    }
