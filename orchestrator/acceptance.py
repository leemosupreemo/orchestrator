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
from pathlib import PurePosixPath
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
