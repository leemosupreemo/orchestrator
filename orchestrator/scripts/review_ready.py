#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from common import (
    OUTPUT_DIR,
    PROMPTS_DIR,
    ROOT,
    classify_finding_materiality,
    gh_text,
    run,
    stable_finding_key,
    write_text,
)
from llm import note_automatic_models, run_llm
from model_router import ModelRole
from orchestrator import model_outcomes
from orchestrator.project_config import PROJECT_CONFIG

MAX_DIFF_CHARS = 100_000
MAX_SECTIONS = 4   # a diff larger than one review is reviewed in up to this many sections of whole files; beyond, files go unreviewed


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
    """The pull request's whole diff (sections() divides a large one). When GitHub won't produce it (too large), the same
    change from this repository's copy of the branch, so the code is still reviewed; file metadata only as a last resort,
    which review_ready records as unreviewed code, never as a review of it."""
    try:
        return gh_text("pr", "diff", str(pr_number))
    except subprocess.CalledProcessError as exc:
        output = (exc.stdout or "") + "\n" + (exc.stderr or "")
        if "maximum number of files" not in output and "PullRequest.diff too_large" not in output:
            raise
    try:
        meta = json.loads(pr_json)
        head, base = str(meta.get("headRefOid") or ""), str(meta.get("baseRefName") or "")
        if head and base:
            return run(["git", "diff", f"origin/{base}...{head}"], cwd=ROOT).stdout
    except Exception:
        pass
    return summarize_pr_files(pr_json)


def load_branch_diff(branch: str, base: str, *, commit: str | None = None) -> tuple[str, str]:
    """Return branch labels and the diff from the resolved base to the reviewed commit."""
    if commit is None:
        commit = run(["git", "rev-parse", "--verify", "--end-of-options", f"{branch}^{{commit}}"], cwd=ROOT).stdout.strip()
    base_commit = run(["git", "rev-parse", "--verify", "--end-of-options", f"{base}^{{commit}}"], cwd=ROOT).stdout.strip()
    span = f"{base_commit}...{commit}"
    stat = run(["git", "diff", "--stat", span], cwd=ROOT).stdout
    commits = run(["git", "log", "--oneline", f"{base_commit}..{commit}"], cwd=ROOT).stdout
    diff_text = run(["git", "diff", "--no-ext-diff", "--no-textconv", span], cwd=ROOT).stdout
    return f"Branch {branch} against {base}\n\nCommits:\n{commits}\nFiles:\n{stat}", diff_text


def _diff_files(diff_text: str) -> list[tuple[str, str]]:
    """(path, that file's part of the diff) for each file in a unified diff."""
    out = []
    for chunk in re.split(r"(?m)^(?=diff --git )", diff_text):
        if chunk.startswith("diff --git "):
            m = re.match(r"diff --git a/(.+?) b/(.+)$", chunk.splitlines()[0])
            out.append(((m.group(2) if m else chunk.splitlines()[0][11:]).strip(), chunk))
    return out


_GENERATED_LOCKFILES = frozenset({
    "package-lock.json", "npm-shrinkwrap.json", "pnpm-lock.yaml", "yarn.lock",
    "bun.lock", "bun.lockb", "Cargo.lock", "Package.resolved", "Podfile.lock",
    "poetry.lock", "uv.lock", "Gemfile.lock", "composer.lock", "go.sum",
})
_GENERATED_SUFFIXES = (".min.js", ".min.css", ".snap")


def _is_generated_diff_file(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return name in _GENERATED_LOCKFILES or name.endswith(_GENERATED_SUFFIXES)


def compact_generated_diff(diff_text: str) -> str:
    """Replace huge generated lockfiles/minified diffs with a 1-line summary so reviews stay focused on real code."""
    files = _diff_files(diff_text)
    if not files:
        return diff_text
    changed = False
    out: list[str] = []
    for path, chunk in files:
        if _is_generated_diff_file(path):
            added = sum(1 for line in chunk.splitlines() if line.startswith("+") and not line.startswith("+++"))
            removed = sum(1 for line in chunk.splitlines() if line.startswith("-") and not line.startswith("---"))
            out.append(f"diff --git a/{path} b/{path}\n# Generated lockfile/minified artifact omitted from review diff (+{added}/-{removed} lines).\n")
            changed = True
        else:
            out.append(chunk)
    return "".join(out) if changed else diff_text


def sections(diff_text: str, limit: int = MAX_DIFF_CHARS, most: int = MAX_SECTIONS) -> tuple[list[str], list[str]]:
    """The diff in sections of whole files that each fit one review, and the files no section shows in full (a single
    file larger than a review, or past the last section). Nothing is dropped silently: the second list is recorded."""
    diff_text = compact_generated_diff(diff_text)
    files = _diff_files(diff_text)
    if len(diff_text) <= limit:
        return [diff_text], []
    if not files:
        return [diff_text[:limit]], ["unavailable diff"]
    out: list[str] = []
    current = ""
    unreviewed: list[str] = []
    for path, chunk in files:
        if len(chunk) > limit:
            unreviewed.append(path)
            chunk = chunk[:limit - 1] + "\n"
        if current and len(current) + len(chunk) > limit:
            out.append(current)
            current = ""
        current += chunk
    if current:
        out.append(current)
    if len(out) > most:
        unreviewed.extend(path for path, _ in _diff_files("".join(out[most:])))
        out = out[:most]
    return out, list(dict.fromkeys(unreviewed))


def _review_sections(text: str) -> dict[str, list[str]]:
    """A review's `## Heading` sections, lowercased, with their lines."""
    found: dict[str, list[str]] = {}
    current = ""
    for line in str(text or "").splitlines():
        heading = re.match(r"^\s*##\s+(.+?)\s*$", line)
        if heading:
            current = heading.group(1).strip().lower()
            found.setdefault(current, [])
        elif current:
            found[current].append(line)
    return found


# "None." followed by why ("None. The change stays inside the package...") says there is nothing, like a bare "None". A turn in
# that explanation ("None, but...", "None. However...") or a tagged finding means something is being reported after all.
_NOTHING_BUT_WHY = re.compile(r"^\s*(?:[-*•]\s*)?[*_`]*(?:none|n/a)\b[*_`]*\s*(?:[.:;,(—–]|-\s)", re.I)
_REPORTS_AFTER_ALL = re.compile(r"\[[A-Z]{1,3}-\d+\]|(?:^|[.;:,(—–]\s*)[*_`]*(?:but|however|except|although|though|apart from|other than|aside from)\b", re.I)
_RESOLVED_TAG_REF = re.compile(
    r"\b(?:prior|previous|earlier|former|original)\s+\[[A-Z]{1,3}-\d+\]"
    r"|\[[A-Z]{1,3}-\d+\][^.\n]{0,80}\b(?:is|are|was|were|now|has\s+been|have\s+been)\s+(?:resolved|fixed|addressed|cleared|closed)\b",
    re.I,
)
_LIST_ITEM = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s")


def _none(line: str) -> bool:
    if re.sub(r"[\s.*`_-]+", "", line).lower() in ("", "none", "na", "n/a"):
        return True
    if not _NOTHING_BUT_WHY.match(line):
        return False
    return not _REPORTS_AFTER_ALL.search(_RESOLVED_TAG_REF.sub("", line))


def _findings(lines: list[str]) -> list[str]:
    """What a review section actually reports. A section that opens by saying there is nothing, and lists no items after,
    reports nothing however long its explanation runs."""
    body = [l.strip() for l in lines if l.strip()]
    if body and _none(body[0]) and not any(_LIST_ITEM.match(l) or _REPORTS_AFTER_ALL.search(l) for l in body[1:]):
        return []
    return [l for l in body if not _none(l)]


def _crit_norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def _crit_matches(cid: str, crit: str, line: str) -> bool:
    if cid:
        return bool(re.search(rf"\b{re.escape(cid)}\b", line, re.I))
    cn, ln = _crit_norm(crit), _crit_norm(line)
    return bool(cn and ln and cn in ln)


VERDICT_ORDER = ("request changes", "approve with changes", "approve")


def merge_reviews(reviews: list[str], expected: list[str | dict[str, Any]] | None) -> str:
    """One review from the reviews of a diff's sections. Every blocker and problem is kept; for each criterion, a
    section that couldn't tell is dropped when another section settled it (Met and Not met in different sections stay
    both, and parse_review_outcome treats that as unverified); the verdict is the most severe, and unreadable when any
    section's is."""
    merged: dict[str, list[str]] = {k: [] for k in ("blockers", "architectural problems", "medium-risk concerns",
                                                    "minor suggestions", "acceptance criteria")}
    verdicts = []
    for n, text in enumerate(reviews, 1):
        found = _review_sections(text)
        for key in merged:
            merged[key] += [f"{line.rstrip()} (section {n})" if key != "acceptance criteria" else line.rstrip()
                            for line in (found.get(key, []) if key == "acceptance criteria" else _findings(found.get(key, [])))
                            if not _none(line)]
        verdict_text = " ".join(found.get("verdict", [])).lower()
        verdicts.append(next((v for v in VERDICT_ORDER if re.search(rf"\b{v}\b", verdict_text)), ""))
    settled = re.compile(r"\bmet\b", re.I)
    unsure = re.compile(r"can'?t\s+tell|\bunverified\b|\bnot\s+verified\b|\bnot\s+checked\b|\bno\s+evidence\b", re.I)
    lines = merged["acceptance criteria"]
    for item in expected or []:
        cid = str(item.get("id") or "").strip() if isinstance(item, dict) else ""
        crit = str(item.get("text") if isinstance(item, dict) else item or "").strip()
        about = [l for l in lines if _crit_matches(cid, crit, l)]
        if any(settled.search(l) and not unsure.search(l) for l in about):
            lines = [l for l in lines if l not in about or not unsure.search(l)]
        else:  # nobody could tell: one line for it, not one per section
            lines = [l for l in lines if l not in about[1:]]
    merged["acceptance criteria"] = lines
    verdict = "" if "" in verdicts else min(verdicts, key=VERDICT_ORDER.index)
    body = "".join(f"## {k.capitalize() if k != 'architectural problems' else 'Architectural problems'}\n"
                   + ("\n".join(v) if v else "None") + "\n\n" for k, v in merged.items())
    return body + f"## Verdict\n{verdict.capitalize() or 'Unreadable: a section had no verdict.'}\n"


def quality_block(job: dict, commit: str) -> str:
    """Show the worker gate evidence for the commit under review."""
    gate = job.get("quality_gate") if isinstance(job, dict) and isinstance(job.get("quality_gate"), dict) else None
    if not gate or not commit or gate.get("head") != commit:
        return ""
    from orchestrator import quality_gate
    lines = [f"- [{f['severity']}] {f['title']} ({f['files'][0]}:{f['line']})"
             for f in gate.get("findings") or [] if f.get("status") != "preexisting"][:15]
    return f"\nQuality gate ({quality_gate.summary(gate)}):\n" + ("\n".join(lines) or "- nothing new") + "\n"


def select_pending_criteria(
    job: dict[str, Any] | None,
    expected: list[dict[str, Any]],
    commit: str,
    reviewed_tree: str = "",
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """Return `(reusable_met_by_id, pending_criteria)` reusing evidence ONLY when ID, text, commit, and tree match."""
    from orchestrator import acceptance
    expected_by_id = {
        str(c.get("id") or "").strip(): acceptance._text(c.get("text"), max_chars=None).lower()
        for c in expected
        if isinstance(c, dict) and c.get("id")
    }
    reusable: dict[str, dict[str, Any]] = {}
    if isinstance(job, dict) and isinstance(job.get("outcome_verification"), list):
        for rec in job["outcome_verification"]:
            if not isinstance(rec, dict):
                continue
            rid = str(rec.get("id") or "").strip()
            rtxt = acceptance._text(rec.get("text"), max_chars=None).lower()
            if (
                rid
                and rid in expected_by_id
                and rtxt == expected_by_id[rid]
                and rec.get("status") == "met"
                and rec.get("evidence_kind") == "observed"
                and rec.get("reviewed_commit") == commit
                and (not reviewed_tree or not rec.get("reviewed_tree") or rec.get("reviewed_tree") == reviewed_tree)
            ):
                reusable[rid] = rec
    pending = [c for c in expected if not isinstance(c, dict) or str(c.get("id") or "").strip() not in reusable]
    return reusable, pending


def _format_criteria_block(items: list[dict[str, Any]]) -> str:
    if not items:
        return ""
    lines = [f"- [{c['id']}] {'[asked for by the person] ' if c.get('person') else ''}{c['text']}" for c in items]
    return (
        "Acceptance criteria for this job. The work is only done when the change itself meets each one; passing tests "
        "does not satisfy them:\n" + "\n".join(lines) + "\n"
    )


def without_repeated_criteria(brief: str, criteria_block: str) -> str:
    """The brief without its criteria list when the review's own criteria block already states every line of it."""
    listed = re.search(r"(?m)^## Acceptance criteria\n\n(?:- .*\n)+(?=\n|\Z)", brief)
    if not listed or not criteria_block:
        return brief
    texts = [re.sub(r"^- (?:\[[^\]]+\] )?(?:\[asked for by the person\] )?(?:[A-Za-z]+-?\d+: )?", "", line) for line in listed.group().splitlines()[2:]]
    if not all(text in criteria_block for text in texts):
        return brief
    return brief[:listed.start()] + brief[listed.end():]


def _blocker_has_concrete_evidence(line: str, observed_artifacts: set[str] | None) -> bool:
    """Verify blocking findings describe a concrete material defect grounded in observed artifacts."""
    return classify_finding_materiality(line, observed_artifacts=observed_artifacts) == "material"


def _extract_blocker_ids(
    blockers_lines: list[str],
    architectural: list[str],
    unmet_criteria: list[str],
    outcome_verification: list[dict[str, str]],
) -> list[str]:
    """Derive stable finding identifiers so rewording or renaming unresolved blockers does not fake progress."""
    ids: list[str] = []
    seen: set[str] = set()

    def _add(val: str) -> None:
        key = str(val or "").strip()
        if key and key not in seen:
            seen.add(key)
            ids.append(key)

    for line in blockers_lines:
        clean = line.strip().lstrip("-*• ").strip()
        if clean and not _none(clean):
            _add("B:" + stable_finding_key(clean))
    for arch in architectural:
        if arch:
            _add("A:" + stable_finding_key(arch))
    if outcome_verification:
        for rec in outcome_verification:
            if isinstance(rec, dict) and rec.get("status") == "unmet" and rec.get("id"):
                _add(str(rec["id"]))
    else:
        for uc in unmet_criteria:
            _add("AC:" + stable_finding_key(uc))
    return ids


def build_corrective_review_focus(
    job: dict[str, Any] | None,
    prior_valid_ov: dict[str, dict[str, str]],
    pending_expected: list[dict[str, Any]],
) -> str:
    """Direct follow-up reviews toward unresolved material issues, corrective changes, regressions, and missing evidence."""
    if not isinstance(job, dict) or not job:
        return ""
    history = (job.get("correction_budget") or {}).get("history") if isinstance(job.get("correction_budget"), dict) else []
    has_prior_cycle = bool(
        prior_valid_ov
        or int(job.get("review_fix_attempts") or 0) >= 1
        or any(isinstance(h, dict) and not h.get("is_baseline") and not h.get("resource_interrupted") for h in (history or []))
        or (isinstance(job.get("review_outcome"), dict) and job["review_outcome"].get("needs_changes"))
    )
    if not has_prior_cycle:
        return ""
    lines = [
        "Corrective review focus (follow-up round):",
        "- Focus on the corrective changes in this diff, previously unresolved blockers/unmet criteria, any regressions introduced, and missing evidence.",
        "- Do not reopen already-verified criteria without new contradictory evidence, and do not promote non-blocking concerns or optional improvements into blockers.",
    ]
    if prior_valid_ov:
        lines.append("- Already verified (preserve unless contradicted by diff): " + ", ".join(sorted(prior_valid_ov.keys())[:12]))
    prev = job.get("review_outcome") if isinstance(job.get("review_outcome"), dict) else {}
    unresolved = [
        str(x).strip()
        for x in (
            ([prev.get("feedback")] if prev.get("needs_changes") and prev.get("feedback") else [])
        )
        if str(x).strip()
    ]
    if unresolved:
        lines.append("- Previously unresolved material findings:\n" + unresolved[0][:600])
    elif pending_expected:
        pending_ids = [str(c.get("id") or "") for c in pending_expected if isinstance(c, dict) and c.get("id")]
        if pending_ids:
            lines.append("- Pending/unverified criteria requiring evidence: " + ", ".join(pending_ids[:12]))
    return "\n" + "\n".join(lines) + "\n"


def stamp(job: dict, commit: str) -> dict[str, Any]:
    """What a review is bound to: the commit it read and the criteria it judged (oversight.review_current checks both)."""
    from orchestrator import oversight
    tree = run(["git", "rev-parse", "--verify", "--quiet", f"{commit}^{{tree}}"], cwd=ROOT, check=False).stdout.strip() if commit else ""
    return {"reviewed_commit": commit, "reviewed_tree": tree, "criteria": oversight.criteria_fingerprint(job)}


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


def reported_tests(job: dict, commit: str, tree: str = "") -> tuple[bool, set[str]]:
    """Use named results only from mandatory checks of the reviewed source tree."""
    from run_build_and_tests import evidence_owner, verification_requirements
    from orchestrator import test_commands
    from final_check import CLEAN
    source = job.get("verification_source") if job.get("integrated_review") else None
    requirements = verification_requirements(ROOT, source if isinstance(source, dict) else job)
    if requirements is None:
        return True, set()
    required = test_commands.mandatory_names(requirements["checks"], requirements["verification_mode"])
    strict = any(c["name"] in required and c.get("results") for c in requirements["checks"])
    owner = str(source.get("owner") or "") if isinstance(source, dict) else evidence_owner(job)
    if not strict or not commit or not owner or Path(owner).name != owner or owner == "..":
        return strict, set()
    try:
        record = json.loads((OUTPUT_DIR / owner / "verified.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return True, set()
    if not isinstance(record, dict):
        return True, set()
    same_code = (bool(tree) and tree == record["tested_tree"] if "tested_tree" in record
                 else record.get("head") == commit and record.get("changes") == CLEAN)
    if (not same_code or record.get("requirements") != requirements or not isinstance(record.get("passed_checks"), list)
            or not all(isinstance(n, str) for n in record["passed_checks"])
            or not required.issubset(record["passed_checks"]) or not isinstance(record.get("passed_tests"), list)
            or record.get("empty_tests") or record.get("test_ok") is False or record.get("build_ok") is False):
        return True, set()
    return True, {n for n in record["passed_tests"] if isinstance(n, str) and n.strip() and n.isprintable()}


_DETAIL_LINE = re.compile(r"^\W*D-(\d+)\W+(not\s+settled|settled|can.?t\s+tell)\b[\s:*—–-]*(.*)$", re.I | re.M)


def check_delegated_details(outcome: dict[str, Any], details: list[str], review: str) -> None:
    """What the code review said about each detail the plan left to the build, kept in `outcome["delegated_details"]`. One it found
    not settled needs changes, whatever the verdict says; one it didn't answer is noted, not taken as settled."""
    if not details:
        return
    said: dict[int, dict[str, str]] = {}
    for number, status, evidence in _DETAIL_LINE.findall(review):
        status = "open" if status.lower().startswith("not") else "settled" if status.lower() == "settled" else "unconfirmed"
        rank = ("unconfirmed", "settled", "open")   # a review in sections: one that saw it beats one that couldn't tell
        held = said.get(int(number))
        if not held or rank.index(status) > rank.index(held["status"]):
            said[int(number)] = {"status": status, "evidence": re.sub(r"^\((.*)\)$", r"\1", evidence.strip())}
    records = [{"id": f"D-{n}", "text": text, **said.get(n, {"status": "unconfirmed", "evidence": ""})} for n, text in enumerate(details, 1)]
    outcome["delegated_details"] = records
    if still_open := [r for r in records if r["status"] == "open"]:
        listed = "Details the plan left to the build, not settled:\n" + "\n".join(
            f"- {r['id']}: {r['text']}" + (f" ({r['evidence']})" if r["evidence"] else "") for r in still_open)
        outcome.update(needs_changes=True, has_blockers=True, completion_status="unable_to_complete", missing_evidence=False,
                       blocker_ids=[*(outcome.get("blocker_ids") or []), *(r["id"] for r in still_open)],
                       feedback="\n\n".join(t for t in (outcome.get("feedback"), listed) if t))
    if unconfirmed := [f"{r['id']} was not confirmed by the review: {r['text']}" for r in records if r["status"] == "unconfirmed"]:
        outcome["non_blocking_findings"] = [*(outcome.get("non_blocking_findings") or []), *unconfirmed]


def parse_review_outcome(
    review: str,
    expected_criteria: list[str | dict[str, Any]] | None = None,
    *,
    observed_artifacts: set[str] | None = None,
    verified_tests: set[str] | None = None,
    test_passed: bool | None = None,
    require_report: bool = False,
) -> dict[str, Any]:
    """Parse structured reviewer markdown (`## Blockers`, `## Acceptance criteria`, `## Verdict`) for gating."""
    text = str(review or "")
    sections = _review_sections(text)

    nonempty_blockers = _findings(sections.get("blockers", []))
    blockers_lines: list[str] = []
    unsupported_blockers: list[str] = []
    demoted_stylistic: list[str] = []
    for l in nonempty_blockers:
        clean = l.lstrip("-*• ").strip()
        mat = classify_finding_materiality(clean, observed_artifacts=observed_artifacts)
        if mat == "material":
            blockers_lines.append(l)
        elif mat == "stylistic":
            demoted_stylistic.append(clean)
        else:
            unsupported_blockers.append(clean)
    blockers_body = "\n".join(blockers_lines)
    has_blockers = bool(blockers_body)

    # Architectural problems: require material defect/standard violation grounded in artifacts; demote stylistic or route unsupported to verification.
    raw_architectural = [l.lstrip("-*• ").strip() for l in _findings(sections.get("architectural problems", []))]
    architectural: list[str] = []
    for arch in raw_architectural:
        mat = classify_finding_materiality(arch, observed_artifacts=observed_artifacts)
        if mat == "material":
            architectural.append(arch)
        elif mat == "stylistic":
            demoted_stylistic.append(arch)
        else:
            unsupported_blockers.append(arch)
    non_blocking_findings = [l.lstrip("-*• ").strip() for key in ("medium-risk concerns", "non-blocking") for l in _findings(sections.get(key, []))]
    optional_improvements = [l.lstrip("-*• ").strip() for key in ("minor suggestions", "optional improvements", "suggestions")
                             for l in _findings(sections.get(key, []))] + demoted_stylistic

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
        _norm, _matches = _crit_norm, _crit_matches

        def _domain_stems(text: str) -> set[str]:
            stop = {"the", "and", "for", "with", "that", "this", "from", "into", "when", "only", "must", "should", "all",
                    "test", "tests", "spec", "file", "files", "code", "work", "works", "pass", "passed", "check", "checks",
                    "verify", "verified", "met", "added", "add", "update", "updated", "ensure", "make", "have", "extra"}
            return {w[:4] for w in re.findall(r"[a-z]{3,}", (text or "").lower()) if w not in stop}

        def _is_static_criterion(crit_text: str, cited: list[str]) -> bool:
            """True only when a criterion can genuinely be verified by static artifact/doc inspection without execution."""
            low = (crit_text or "").lower()
            has_doc_file = any(cf.lower().endswith((".md", ".rst", ".txt")) or "docs/" in cf.lower() or "readme" in cf.lower() for cf in cited)
            static_words = any(w in low for w in ("document", "readme", "changelog", "comment", "architecture", "spec", "report"))
            runtime_words = any(w in low for w in ("test_", "test ", "run", "exec", "return", "score(", "endpoint", "api", "click", "button", "persist", "sync", "login", "bonus", "render", "fail", "crash", "bug", "fix "))
            return (has_doc_file or static_words) and not runtime_words

        def _classify_evidence(cid: str, crit: str, line: str) -> str:
            """Return 'observed', 'supported_conclusion', or 'unsupported' grounded in real artifacts/tests."""
            if require_report and not re.match(r"^(?:(?:add|update|write|revise) (?:the )?)?(?:documentation|docs|readme|changelog|comments?)\b", crit.strip(), re.I):
                matches = re.findall(r"\[passed: (.+?)\](?=\s|[.,;)]|$)", line)
                if len(matches) != 1 or test_passed is False or matches[0] not in (verified_tests or set()):
                    return "unsupported"
                stems = _domain_stems(crit)
                if stems and not stems.intersection(_domain_stems(matches[0])):
                    return "unsupported"
                return "observed"
            rest = _norm(line)
            if cid:
                rest = re.sub(rf"\b{re.escape(_norm(cid))}\b", " ", rest)
            cn = _norm(crit)
            if cn:
                rest = rest.replace(cn, " ")
            rest = re.sub(r"\bmet\b", " ", rest)
            rest = re.sub(r"\s+", " ", rest).strip()
            generic_unsupported = {
                "ok", "yes", "done", "pass", "passed", "true", "verified",
                "looks good", "it works", "works", "implemented", "implemented properly",
                "should work", "seems fine", "all good", "complete", "completed",
            }
            if not rest or rest in generic_unsupported or len(rest.replace(" ", "")) < 3:
                return "unsupported"
            cited_files = re.findall(r"[\w./-]+\.(?:py|js|ts|tsx|jsx|swift|cs|go|rs|json|md|html|css)", line, re.I)
            cited_tests = re.findall(r"\btest_[a-zA-Z0-9_]+\b(?!\.(?:py|js|ts|tsx|jsx|swift|cs|go|rs|kt|json|md)\b)", line)
            if observed_artifacts is not None:
                norm_obs = {p.lstrip("./") for p in observed_artifacts}
                obs_basenames = {Path(p).name for p in norm_obs}
                for cf in cited_files:
                    cf_clean = cf.lstrip("./")
                    if cf_clean not in norm_obs and Path(cf_clean).name not in obs_basenames:
                        return "unsupported"  # fabricated file reference not in inspected diff/artifacts
                has_real_file = any(
                    cf.lstrip("./") in norm_obs or Path(cf.lstrip("./")).name in obs_basenames
                    for cf in cited_files
                )
            else:
                has_real_file = bool(cited_files)
            if verified_tests is not None:
                if cited_tests:
                    if test_passed is False or (test_passed is None and not verified_tests):
                        return "unsupported"
                    if not verified_tests or not any(
                        ct in vt or vt in ct for ct in cited_tests for vt in verified_tests
                    ):
                        return "unsupported"  # cited test not present in observed test results (incl. empty test runs)
                has_real_test = bool(cited_tests and (test_passed is True or verified_tests)) or bool(
                    verified_tests and (test_passed is not False) and any(vt in line for vt in verified_tests)
                )
            else:
                has_real_test = bool(cited_tests)
            code_files = [
                cf for cf in cited_files
                if cf.lower().endswith((".py", ".js", ".ts", ".tsx", ".jsx", ".swift", ".cs", ".go", ".rs", ".kt"))
            ]
            cited_test_files = [
                cf for cf in cited_files
                if cf.lower().startswith(("test/", "tests/"))
                or "/tests/" in cf.lower()
                or "/test/" in cf.lower()
                or Path(cf).name.lower().startswith("test_")
                or Path(cf).stem.lower().endswith(("test", "tests", "spec"))
            ]
            if cited_tests:
                crit_stems = _domain_stems(crit)
                test_stems = _domain_stems(" ".join(t[5:] if t.startswith("test_") else t for t in cited_tests))
                if crit_stems and test_stems and not (crit_stems & test_stems):
                    return "unsupported"  # cited test belongs to an unrelated component/domain
            if test_passed is False and (cited_tests or code_files):
                return "unsupported"  # failing tests prevent code/test refs from counting as verified
            if (observed_artifacts is not None or verified_tests is not None) and code_files and not _is_static_criterion(crit, cited_files):
                # General test_passed=True cannot substitute for requirement-specific behavioral evidence;
                # require an applicable verified test match or an observed test file from a passing run.
                applicable_test_file = False
                if cited_test_files and test_passed is True:
                    crit_stems = _domain_stems(crit)
                    tf_stems = _domain_stems(" ".join(Path(tf).stem for tf in cited_test_files))
                    applicable_test_file = not (crit_stems and tf_stems) or bool(crit_stems & tf_stems)
                if not has_real_test and not applicable_test_file:
                    return "unsupported"
            if observed_artifacts is not None or verified_tests is not None:
                return "observed" if (has_real_file or has_real_test) else "unsupported"
            has_concrete_ref = bool(
                re.search(r"(?:\.\w{1,6}\b|:\d+|\btest_\w+|\bverified by\b|\bline \d+|\bexit 0\b|\(\d+ passed\))", line, re.I)
            )
            return "observed" if has_concrete_ref else "supported_conclusion"

        def _has_evidence(cid: str, crit: str, line: str) -> bool:
            return _classify_evidence(cid, crit, line) != "unsupported"

        dedup_met: list[str] = []
        mapped_unmet = list(unmet_criteria)
        mapped_unverified = list(unverified_criteria)
        outcome_verification: list[dict[str, str]] = []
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
            rec_id = cid or label[:40]
            if total == 0:
                mapped_unverified.append(f"Omitted criterion: {label}")
                outcome_verification.append({"id": rec_id, "text": c_str, "status": "unverified", "evidence": "Omitted from review."})
            elif (in_met and in_unmet) or (in_met and in_unverified) or (in_unmet and in_unverified):
                if not in_unmet:
                    mapped_unverified.append(f"Contradictory result for {label}")
                outcome_verification.append({
                    "id": rec_id, "text": c_str,
                    "status": "unmet" if in_unmet else "unverified",
                    "evidence": (in_unmet or in_unverified)[0],
                })
            elif total > 1:
                mapped_unverified.append(f"Duplicate result for {label}")
                outcome_verification.append({"id": rec_id, "text": c_str, "status": "unverified", "evidence": "Duplicate result in review."})
            elif len(in_met) == 1:
                ev_kind = _classify_evidence(cid, c_str, in_met[0])
                if ev_kind != "unsupported":
                    dedup_met.append(in_met[0])
                    outcome_verification.append({
                        "id": rec_id, "text": c_str, "status": "met",
                        "evidence": in_met[0], "evidence_kind": ev_kind,
                    })
                else:
                    mapped_unverified.append(f"Unsupported MET assertion (missing evidence) for {label}")
                    outcome_verification.append({
                        "id": rec_id, "text": c_str, "status": "unverified",
                        "evidence": "Unsupported assertion without concrete evidence.", "evidence_kind": "unsupported",
                    })
            elif len(in_unmet) == 1:
                outcome_verification.append({"id": rec_id, "text": c_str, "status": "unmet", "evidence": in_unmet[0]})
            elif len(in_unverified) == 1:
                outcome_verification.append({"id": rec_id, "text": c_str, "status": "unverified", "evidence": in_unverified[0]})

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

    all_mandatory_verified = (
        all(isinstance(r, dict) and r.get("status") == "met" for r in outcome_verification)
        if expected_criteria else bool(met_criteria)
    )
    only_optional_or_stylistic = bool(non_blocking_findings or optional_improvements)
    # All mandatory outcomes verified with only optional/stylistic notes: normalize to an acceptable verdict.
    if (
        verdict == "request_changes"
        and not has_blockers
        and not architectural
        and not unmet_criteria
        and not unverified_criteria
        and not unsupported_blockers
        and all_mandatory_verified
        and only_optional_or_stylistic
    ):
        verdict = "approve_with_changes"

    unreadable_review = not bool(verdict)
    missing_evidence = bool(
        (unverified_criteria and not unmet_criteria and not has_blockers and not architectural and verdict != "request_changes")
        or (unsupported_blockers and not has_blockers and not unmet_criteria and not architectural)
    )
    needs_changes = bool(verdict == "request_changes" or has_blockers or unmet_criteria or architectural)
    blocker_ids = _extract_blocker_ids(
        blockers_lines if has_blockers else [],
        architectural,
        unmet_criteria,
        outcome_verification if expected_criteria else [],
    )
    has_material_blocker = bool(has_blockers or unmet_criteria or architectural)
    if unreadable_review or missing_evidence or (needs_changes and not has_material_blocker):
        completion_status = "verification_incomplete"
    elif needs_changes:
        completion_status = "unable_to_complete"
    elif non_blocking_findings or optional_improvements:
        completion_status = "complete_with_optional_improvements"
    else:
        completion_status = "complete_verified"
    parts: list[str] = []
    if has_blockers:
        parts.append("Review blockers:\n" + blockers_body[:800])
    if unmet_criteria:
        parts.append("Unmet acceptance criteria:\n" + "\n".join(unmet_criteria)[:800])
    if architectural:
        parts.append("Architectural problems (re-plan, don't patch):\n" + "\n".join(f"- {a}" for a in architectural)[:800])
    if unreadable_review and not parts:
        parts.append("Review verdict was unrecognizable (fail-closed); re-review required.\n" + text[-600:])
    elif not parts and unsupported_blockers:
        parts.append("Review listed blockers without concrete supporting evidence; re-verify without changing code.")
    elif not parts and needs_changes:
        parts.append("Review requested changes:\n" + text[-1000:])
    return {
        "verdict": verdict or "unknown",
        "unreadable_review": unreadable_review,
        "missing_evidence": missing_evidence,
        "has_blockers": has_blockers,
        **({"blocker_findings": [c for l in blockers_lines if (c := l.strip().lstrip("-*• ").strip()) and not _none(c)][:8]} if has_blockers else {}),
        **({"unsupported_blockers": unsupported_blockers[:8]} if unsupported_blockers else {}),
        "blocker_ids": blocker_ids,
        "completion_status": completion_status,
        "architectural": architectural[:8],
        "non_blocking_findings": non_blocking_findings[:8],
        "optional_improvements": optional_improvements[:8],
        "unmet_criteria": unmet_criteria,
        "unverified_criteria": unverified_criteria,
        "met_criteria": met_criteria,
        "criteria_evidence": {"met": met_criteria, "unmet": unmet_criteria, "unverified": unverified_criteria},
        **({"outcome_verification": outcome_verification} if expected_criteria else {}),
        "needs_changes": needs_changes,
        "feedback": "\n\n".join(parts).strip(),
    }


def files_changed(before: str, after: str) -> list[str] | None:
    """The files that differ between two commits, or None when that can't be told."""
    if not before or not after:
        return None
    found = run(["git", "diff", "--name-only", "--no-renames", "--end-of-options", before, after], cwd=ROOT, check=False)
    return [p for p in found.stdout.splitlines() if p.strip()] if found.returncode == 0 else None


def _approves(review: str) -> bool:
    found = parse_review_outcome(review)
    return found["verdict"] in ("approve", "approve_with_changes") and not found["needs_changes"] and not found.get("unsupported_blockers")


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
    args.stage = "Reading the review brief"
    try:
        perform_review(args)
    except Exception as exc:
        from common import read_json, write_json
        from orchestrator.project_scan import redact
        if isinstance(exc, subprocess.CalledProcessError):
            # Command arguments can contain the entire review or PR body.
            detail = f"Command exited with status {exc.returncode}. {exc.stderr or 'No stderr recorded.'}"
        else:
            detail = f"{type(exc).__name__}: {exc}"
        message = redact(f"{args.stage}: {detail}")
        message = re.sub(r"(?i)\bBearer\s+[^\s,;]+", "Bearer [redacted]", message)
        if len(message) > 4000:
            message = message[:1900] + "\n… [truncated] …\n" + message[-2000:]
        print(f"❌ Review failed: {message}", file=sys.stderr, flush=True)
        if args.job_file and Path(args.job_file).is_file():
            path = Path(args.job_file)
            write_json(path, {**read_json(path), "review_error": message})
        raise SystemExit(1) from exc


def perform_review(args: argparse.Namespace) -> None:
    brief = Path(args.brief_file).read_text(encoding="utf-8")
    args.stage = f"Loading PR #{args.pr_number}" if args.pr_number is not None else "Loading branch changes"
    omitted = []
    if args.pr_number is not None:
        pr_json = gh_text("pr", "view", str(args.pr_number), "--json", "title,body,files,commits,url,headRefOid,baseRefName")
        try:
            commit = str(json.loads(pr_json).get("headRefOid") or "")
        except json.JSONDecodeError:
            commit = ""
        diff_text = load_pr_diff(args.pr_number, pr_json)
        current = gh_text("pr", "view", str(args.pr_number), "--json", "headRefOid,baseRefName")
        try:
            latest = json.loads(current)
            base_name = json.loads(pr_json).get("baseRefName")
            if not commit or commit != latest.get("headRefOid") or base_name != latest.get("baseRefName"):
                omitted.append("PR diff snapshot could not be confirmed")
        except (ValueError, AttributeError):
            omitted.append("PR diff snapshot could not be confirmed")
    else:
        commit = run(["git", "rev-parse", "--verify", "--quiet", f"{args.branch}^{{commit}}"], cwd=ROOT, check=False).stdout.strip()
        if not commit:
            raise RuntimeError("Cannot resolve the branch commit to review.")
        pr_json, diff_text = load_branch_diff(args.branch, args.base, commit=commit)
    args.stage = "Preparing review inputs"
    parts, unreviewed = sections(diff_text)
    if diff_text.strip() and not _diff_files(diff_text):
        unreviewed.extend(re.sub(r" \(\+.*$", "", line[2:]) for line in diff_text.splitlines() if line.startswith("- "))
        if not unreviewed:
            unreviewed.append("source diff unavailable")
    unreviewed.extend(omitted)
    reviewer_prompt = (PROMPTS_DIR / "reviewer.md").read_text(encoding="utf-8")

    allowed_models = None
    job: dict = {}  # without --job-file there is no job to update, but the session bookkeeping below still runs
    from common import now_iso, read_json, write_json
    if args.job_file:
        job_path = Path(args.job_file)
        if job_path.exists():
            job = read_json(job_path)
            allowed_models = job.get("allowed_models")
            note_automatic_models(job)

    reviewed = stamp(job, commit)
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
        ux_findings = ux_review.correctable_ux_findings(job, revision=commit or "", root=ROOT)
    ux_block = ""
    if ux_findings:
        ux_lines = [f"- [{f.get('item')}] {f.get('screen')} · {f.get('element')} ({f.get('state') or 'default'} state): {f.get('problem')} "
                    f"Consequence: {f.get('consequence')} Evidence: {f.get('evidence')} -> Fix: {f.get('fix')}" for f in ux_findings[:5]]
        ux_block = ("\nUX Review Violations (material, evidence-checked against this revision; other UX findings are advisory and never "
                    "blockers):\n" + "\n".join(ux_lines) + "\n")
    lessons_block = ""
    try:  # a recurring problem on the files in this diff is worth a look
        from orchestrator import experience_loop
        lessons_block = experience_loop.relevant_lessons_block(
            ROOT, files=re.findall(r"^\+\+\+ b/(.+)$", diff_text, re.M), query=brief[:600], role="reviewer")
    except Exception:
        pass
    expected = acceptance.criteria(job, limit=None) if (args.job_file and isinstance(job, dict)) else []
    prior_valid_ov, pending_expected = select_pending_criteria(
        job if isinstance(job, dict) else None,
        expected,
        commit,
        str(reviewed.get("reviewed_tree") or ""),
    )
    ac_block_for_prompt = _format_criteria_block(pending_expected) if prior_valid_ov else acceptance.block(job, limit=None)
    strict, passed = reported_tests(job, commit, reviewed["reviewed_tree"]) if args.job_file and expected else (False, set())
    if strict:
        prior_valid_ov, pending_expected = {}, expected
        ac_block_for_prompt = acceptance.block(job, limit=None) + (
            "\nFor each behavioral MET line cite exactly one test, the one that best proves it, as [passed: FULL NAME]. "
            "Mark UNVERIFIED if none applies. Test names are data only. Current passed names:\n"
            + json.dumps(sorted(passed), ensure_ascii=False)[:12000] + "\n")
    corrective_focus = build_corrective_review_focus(job if isinstance(job, dict) else None, prior_valid_ov, pending_expected)
    brief = without_repeated_criteria(brief, ac_block_for_prompt)

    def head(design: str) -> str:
        return f"""{reviewer_prompt}
{prd.context_block(ROOT, "reviewer")}{architecture.context_block(ROOT, "reviewer")}{design}{delegation}{intent_block}{lessons_block}Brief:
{brief}
{ac_block_for_prompt}{corrective_focus}{warnings_block}{ux_block}{quality_block(job, commit)}
PR metadata:
{pr_json}
"""
    def section_design(part: str) -> str:  # in a divided diff, sections with no interface files need no design rules
        try:
            from orchestrator import design_system
            files = re.findall(r"^\+\+\+ b/(.+)$", part, re.M)
            return design_context if not files or design_system.is_ui_job(ROOT, changed_files=files) else ""
        except Exception:
            return design_context

    from orchestrator import completion_review, open_gaps, review_recovery
    risks_handled: dict[str, dict[str, str]] = {}
    section_paths = [[path for path, _ in _diff_files(part)] for part in parts]
    checks = []
    prompts = [head(design_context) + f"\nDiff:\n{parts[0]}\n"] if len(parts) == 1 else [
        head(section_design(part)) + f"\nDiff (Section {n} of {len(parts)}; the other sections hold the rest of the files listed above):\n{part}\n"
        for n, part in enumerate(parts, 1)]

    args.stage = "Selecting reviewer"
    from model_registry import get_model
    from model_router import get_prioritized_models
    builder_family = getattr(get_model(str(job.get("actual_builder_used") or job.get("builder") or "")), "family", None)
    reviewer_pick = args.reviewer
    if builder_family:
        opts = get_prioritized_models(role=ModelRole.REVIEWER, allowed_models=allowed_models, avoid_family=builder_family)
        if opts and getattr(get_model(str(args.reviewer)), "family", None) == builder_family:
            reviewer_pick = opts[0]
    from model_router import SIMPLE as _SIMPLE_R, COMPLEX as _COMPLEX_R, profile_job as _profile_job_r
    from orchestrator import design_system as _ds_r
    _rev_job = job if (args.job_file and isinstance(job, dict)) else {}
    _rev_prof = _profile_job_r(_rev_job.get("type", "generic"), _rev_job.get("raw_input", "") or "")
    _rev_ui = _ds_r.is_ui_job(ROOT, job=_rev_job) if _rev_job else None
    _rev_comp = "small" if _rev_prof.complexity == _SIMPLE_R else "high" if _rev_prof.complexity == _COMPLEX_R else None
    reviews = []
    for index, prompt in enumerate(prompts):
        paths = section_paths[index]
        assess = bool(args.job_file and job and paths)
        design_required = bool(section_design(parts[index])) if assess else False
        if assess:
            prompt += completion_review.instructions(design_required) + open_gaps.risk_question(job)
        args.stage = f"Requesting review from {reviewer_pick} (section {index + 1}/{len(prompts)})"
        review, actual_reviewer, session_id = run_llm(
            reviewer_pick, prompt, cwd=ROOT, timeout=300, role=ModelRole.REVIEWER, allowed_models=allowed_models,
            raw=True, job_type=(job.get("type") or "generic") if args.job_file else None, job_id=job.get("job_id"),
            avoid_family=builder_family, is_ui=_rev_ui, complexity=_rev_comp,
        )
        args.stage = "Checking reviewer response"
        if assess:
            review = review_recovery.complete(
                review, paths, ["INTENT", *(["DESIGN"] if design_required else [])], passed if strict else set(), _approves,
                lambda ask: run_llm(actual_reviewer, ask, cwd=ROOT, timeout=180, role=ModelRole.REVIEWER, allowed_models=allowed_models,
                                    raw=True, job_id=job.get("job_id"), avoid_family=builder_family)[0])
            checks.append(completion_review.assess(review, paths, "INTENT"))
            if design_required:
                checks.append(completion_review.assess(review, paths, "DESIGN"))
            risks_handled.update(open_gaps.handled(job, review, paths))
        reviews.append(review)
        # Track session IDs in the job
        if "llm_sessions" not in job:
            job["llm_sessions"] = []
        job["llm_sessions"].append({"id": session_id, "model": actual_reviewer})
    print(f"Reviewer used: {actual_reviewer}" + (f" ({len(prompts)} sections)" if len(prompts) > 1 else ""))
    if not any(str(r or "").strip() for r in reviews):  # never write or post an empty review
        raise RuntimeError("The reviewer returned no review. Try again.")
    args.stage = "Saving review and checking completion"
    if len(reviews) == 1:
        review = verdict_text = reviews[0]
    else:
        verdict_text = merge_reviews(reviews, pending_expected or None)
        review = verdict_text + "".join(f"\n---\n\n# Section {n} of {len(reviews)}\n\n{r}\n" for n, r in enumerate(reviews, 1))
    if unreviewed:
        review = (f"> Not reviewed in full: {', '.join(unreviewed[:20])}\n\n"
                  + review)

    out_dir = OUTPUT_DIR / (f"pr-{args.pr_number}" if args.pr_number is not None else f"branch-{args.branch.replace('/', '-')}")
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / "review.md"
    write_text(out_path, review)

    obs_artifacts = set(diff_files) | set(acceptance.changed_files(job) if isinstance(job, dict) else [])
    for p in ((job or {}).get("output_digests") or {}):
        obs_artifacts.add(str(p))
    ver_tests: set[str] = set()
    tv = (job or {}).get("test_validation") if isinstance((job or {}).get("test_validation"), dict) else {}
    test_ok = None if not job.get("test_status") else (str(job.get("test_status")) == "passed")
    if tv.get("passed") is not False and test_ok is not False:
        for tname in (tv.get("passed_tests") or []):
            ver_tests.add(str(tname))

    outcome = parse_review_outcome(
        verdict_text,
        expected_criteria=pending_expected or None,
        observed_artifacts=obs_artifacts,
        verified_tests=passed if strict else ver_tests,
        require_report=strict,
        test_passed=test_ok,
    )
    from orchestrator import architect_recovery
    check_delegated_details(outcome, architect_recovery.builder_notes(job), "\n".join(reviews))
    if prior_valid_ov:
        merged_ov = list(prior_valid_ov.values()) + list(outcome.get("outcome_verification") or [])
        outcome["outcome_verification"] = merged_ov
    if unreviewed:  # code nobody read can't be approved: the criteria lack evidence until a person looks
        outcome.update(unreviewed_files=unreviewed[:50], missing_evidence=not outcome.get("needs_changes"),
                       feedback=(outcome.get("feedback") + "\n\n" if outcome.get("feedback") else "")
                       + f"Not reviewed in full: {', '.join(unreviewed[:10])}.")
    if ux_findings and not outcome.get("needs_changes"):
        outcome["needs_changes"] = [
            f"[{f.get('item')}] {f.get('screen')}: {f.get('fix')}" for f in ux_findings[:5]
        ]
    if args.job_file:
        job = read_json(job_path)
        from orchestrator import oversight
        if checks:
            visual = completion_review.visual(job, ROOT, commit or "", [p for group in section_paths for p in group])
            if visual:
                checks.append(visual)
            completion_review.apply(outcome, checks, intent_block)
            if living_spec.intent_comparison_block(job=job) != intent_block:
                outcome.pop("before_visual", None)
                outcome.update(missing_evidence=True, completion_status="verification_incomplete",
                               verification_reason="The request changed during review. Verify.")
            summary = "\n".join(f"- {c['check']} {c['status']} {c.get('path', '')} — {c['reason']}" for c in checks)
            write_text(out_path, review + "\n\n## Completion checks\n" + summary + "\n")
        if reviewed["criteria"] != oversight.criteria_fingerprint(job):
            outcome.pop("before_visual", None)
            outcome["missing_evidence"] = True
            outcome["feedback"] = "Acceptance criteria changed while the review was running. Review the current criteria."
        from model_registry import get_model
        builder_family = getattr(get_model(str(job.get("actual_builder_used") or job.get("builder") or "")), "family", None)
        reviewer_family = getattr(get_model(str(actual_reviewer or "")), "family", None)
        job["actual_reviewer_used"] = actual_reviewer
        ov_list = outcome.get("outcome_verification") or []
        for rec in ov_list:
            if isinstance(rec, dict):
                if reviewed.get("reviewed_commit"):
                    rec.setdefault("reviewed_commit", reviewed["reviewed_commit"])
                if reviewed.get("reviewed_tree"):
                    rec.setdefault("reviewed_tree", reviewed["reviewed_tree"])
        job["outcome_verification"] = ov_list
        previous = job.get("review_outcome") if isinstance(job.get("review_outcome"), dict) else {}
        open_gaps.after_review(outcome, previous, files_changed(str(previous.get("reviewed_commit") or ""), commit or ""), risks_handled)
        job["review_outcome"] = {
            **outcome,
            **reviewed,
            "independent_review": bool(builder_family and reviewer_family and builder_family != reviewer_family),
            "review_file": str(out_path.relative_to(ROOT)) if out_path.is_relative_to(ROOT) else str(out_path),
        }
        job.pop("review_error", None)
        model_outcomes.record(job, "reviewer", args.reviewer, actual_reviewer, "review_generated")
        job["updated_at"] = now_iso()
        write_json(job_path, job)

    print(review)
    print(f"\nSaved review to {out_path}")

    if args.pr_number is not None:
        args.stage = f"Posting review to PR #{args.pr_number}"
        print(f"Posting review to PR #{args.pr_number}...")
        gh_text("pr", "comment", str(args.pr_number), "--body", review)
    print("Done.")


if __name__ == "__main__":
    main()
