"""Anti gold-plating: did the change stay inside what was planned?

Compares a job's plan (the files it expected to touch, how many tasks) with the
diff it actually produced, and reports work nobody asked for: files outside the
plan, new files, dependency or build changes, code outside the feature's own
paths, and a change far bigger than the plan justified. Pure over parsed data;
the web server supplies the git diff. Findings are prompts to look, not verdicts:
anything can be accepted as in scope, and acceptance sticks to the job.
"""
from __future__ import annotations

import fnmatch
import re
from pathlib import PurePosixPath
from typing import Any

from orchestrator import project_scan, repo_paths

LINES_PER_TASK = 400
MANIFESTS = {"package.json", "Package.swift", "Podfile", "Gemfile", "go.mod", "Cargo.toml", "pyproject.toml", "setup.py",
             "setup.cfg", "build.gradle", "build.gradle.kts", "pom.xml", "project.pbxproj"}
IGNORED = ("*.lock", "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "Package.resolved", "Podfile.lock", "go.sum",
           ".orchestrator/*", "docs/test-cases/*", "*.xcuserstate", ".gitignore", ".build/*", "*/.build/*")
INTERNAL_TOOL_PREFIXES = (
    ".orchestrator/",
    ".claude/",
    ".codex/",
    ".gemini/",
    ".poolside/",
    ".cursor/",
    ".agents/",
    ".superpowers/",
)
TEST_NAME = re.compile(r"(^test_|_test$|Tests?$|Spec$|\.test$|\.spec$)")


def is_internal_tool_path(path: str) -> bool:
    """True for Orchestrator or AI-tool dotfiles/folders that shouldn't pollute review diffs or scope checks."""
    norm = repo_paths.clean(path)
    return norm.startswith(INTERNAL_TOOL_PREFIXES) or norm in {p.rstrip("/") for p in INTERNAL_TOOL_PREFIXES}


def parse_numstat(numstat: str, name_status: str) -> list[dict[str, Any]]:
    """Merge `git diff --numstat` and `--name-status --no-renames` output into one list."""
    status = {}
    for line in name_status.splitlines():
        parts = line.split("\t", 1)
        if len(parts) == 2:
            status[parts[1].strip()] = parts[0].strip()[:1]
    out = []
    for line in numstat.splitlines():
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        added, deleted, path = parts
        out.append({"path": path.strip(), "status": status.get(path.strip(), "M"),
                    "added": int(added) if added.isdigit() else 0, "deleted": int(deleted) if deleted.isdigit() else 0})
    return out


def _stem(path: str) -> str:
    name = PurePosixPath(path).stem
    return TEST_NAME.sub("", name).strip("_.-").lower()


def _matches(path: str, pattern: str) -> bool:
    pattern = repo_paths.clean(pattern)
    if not pattern:
        return False
    if path == pattern or fnmatch.fnmatch(path, pattern):
        return True
    base = pattern.rstrip("/*")
    return path.startswith(base + "/")


def _ignored(path: str) -> bool:
    return is_internal_tool_path(path) or any(fnmatch.fnmatch(path, pat) or fnmatch.fnmatch(PurePosixPath(path).name, pat) for pat in IGNORED)


# What a new project's own rules have the builder add whether or not the plan lists it: its check settings and first documents.
FIRST_SETUP = ("eslint.config.*", ".prettierrc*", "prettier.config.*", ".prettierignore", "playwright.config.*", "tsconfig.json", ".gitignore",
               ".swiftlint.yml", ".swiftformat", "ruff.toml", "pyrightconfig.json", "README.md", "docs/design-system.md")


def without_code(files: list[str]) -> bool:
    """Whether a project's files hold no source yet: a new project, where the first job writes everything there is."""
    code = project_scan.SOURCE_SUFFIXES | set(project_scan.LANGUAGES)
    return not any(PurePosixPath(f).suffix.lower() in code for f in files if not is_internal_tool_path(f))


def _is_test(path: str) -> bool:
    parts = [p.lower() for p in PurePosixPath(path).parts]
    return bool(TEST_NAME.search(PurePosixPath(path).stem)) or any(p in ("test", "tests", "__tests__", "spec", "specs") or p.endswith("tests") for p in parts[:-1])


def planned(path: str, plan_files: list[str]) -> bool:
    if any(_matches(path, p) for p in plan_files):
        return True
    if _is_test(path):  # a test is in scope when it exercises a planned file
        stem = _stem(path)
        return bool(stem) and any(stem == _stem(p) or (len(stem) > 3 and stem in _stem(p)) for p in plan_files if not _is_test(p))
    return False


def evaluate(plan_files: list[str], tasks: int, changed: list[dict[str, Any]], owned_paths: list[str] | None = None,
             accepted: list[str] | None = None, peer_files: dict[str, list[str]] | None = None, new_project: bool = False) -> dict[str, Any]:
    """`new_project`: the job started from no code (`without_code`). Its size says nothing then, since a whole app is many lines
    however small it is, and its first setup files are expected; other files the plan didn't mention still count."""
    accepted_set = set(accepted or [])
    plan_files = [p for p in plan_files if p]
    if new_project and plan_files:
        plan_files = [*plan_files, *FIRST_SETUP]
    files = [c for c in changed if not _ignored(c["path"])]
    findings: list[dict[str, Any]] = []

    def add(kind: str, severity: str, title: str, detail: str, paths: list[str]) -> None:
        paths = [p for p in paths if p not in accepted_set]
        if paths:
            findings.append({"id": kind, "kind": kind, "severity": severity, "title": title, "detail": detail, "files": paths})

    manifests = [c["path"] for c in files if PurePosixPath(c["path"]).name in MANIFESTS and not planned(c["path"], plan_files)]
    add("manifest", "high", "Dependencies or build settings changed", "Nothing in the plan called for this. New dependencies are the most common way a small change grows.", manifests)

    unplanned = [c for c in files if c["path"] not in manifests and not planned(c["path"], plan_files)]
    if plan_files:
        new = [c["path"] for c in unplanned if c["status"] == "A"]
        add("new_files", "medium", "New files the plan didn't mention", "Each new file is something to maintain. Keep it only if the task needs it.", new)
        add("outside_plan", "medium", "Changes outside the planned files", "These existing files weren't in the plan. Check each change is needed for the task.",
            [c["path"] for c in unplanned if c["status"] != "A"])
    else:
        findings.append({"id": "no_plan_files", "kind": "no_plan_files", "severity": "low", "title": "The plan doesn't list the files it expects to change",
                         "detail": "Without that, scope can't be checked file by file; only size is.", "files": []})

    if owned_paths:
        outside = [c["path"] for c in files if not _is_test(c["path"]) and not any(_matches(c["path"], p) for p in owned_paths)
                   and not planned(c["path"], plan_files)]
        add("outside_feature", "medium", "Code outside this feature's own area", "These paths belong to the rest of the product, not this feature.", outside)

    if peer_files:
        norm_peers = {repo_paths.clean(k): v for k, v in peer_files.items() if k and v}
        unaccepted_drifted = [c["path"] for c in files if repo_paths.clean(c["path"]) in norm_peers and c["path"] not in accepted_set]
        if unaccepted_drifted:
            peer_names = list(dict.fromkeys(
                name for path in unaccepted_drifted for name in norm_peers.get(repo_paths.clean(path), [])
            ))
            peer_label = ", ".join(f"“{n}”" for n in peer_names[:3]) + (f" +{len(peer_names) - 3} more" if len(peer_names) > 3 else "")
            add("peer_overlap", "medium", "Changes overlap another active job",
                f"Also claimed by {peer_label}. Merge one job first and rebase the other so changes don't collide.",
                unaccepted_drifted)

    total = sum(c["added"] for c in files)
    budget = LINES_PER_TASK * max(tasks, 1)
    if total > budget and not new_project:
        findings.append({"id": "oversized", "kind": "oversized", "severity": "medium", "title": "Bigger than the plan justifies",
                         "detail": f"{total} lines added for {max(tasks, 1)} task(s); about {budget} is typical. Look for extras: abstractions, options, or tidying nobody asked for.",
                         "files": []})

    flagged = {p for f in findings for p in f["files"]}
    order = {"high": 0, "medium": 1, "low": 2}
    findings.sort(key=lambda f: order[f["severity"]])
    return {"files": len(files), "added": total, "in_scope": len([c for c in files if c["path"] not in flagged]),
            "flagged": len(flagged), "findings": findings, "clear": not findings}


def is_trim_request(text: Any) -> bool:
    return 'Trim the change for "' in str(text or "")


def trim_request(findings: list[dict[str, Any]], title: str) -> str:
    """A job description asking for the extras to be removed or justified."""
    lines = [f"Trim the change for \"{title}\" back to its plan. Revert or remove each item below unless the task genuinely needs it; "
             "where it does, say why in the commit message. Do not add anything new."]
    for f in findings:
        lines.append(f"\n{f['title']}: {f['detail']}")
        lines += [f"- {p}" for p in f["files"][:20]]
    return "\n".join(lines)


def attribute_workspace_changes(
    pre_state: dict[str, Any],
    post_state: dict[str, Any],
    *,
    carried_modified: set[str] | list[str] = (),
    carried_untracked: set[str] | list[str] = (),
) -> dict[str, list[str]]:
    """Separate job-attributed changes from preexisting unrelated dirty files (P0.8).

    Files that were already dirty in `pre_state` (and not carried from this job's earlier attempts)
    are returned under `unrelated_dirty` so they are preserved and excluded from job commits.
    """
    pre_mod = {repo_paths.clean(p) for p in (pre_state.get("modified") or []) if p}
    pre_untracked = {repo_paths.clean(p) for p in (pre_state.get("untracked") or []) if p}
    post_mod = {repo_paths.clean(p) for p in (post_state.get("modified") or []) if p}
    post_untracked = {repo_paths.clean(p) for p in (post_state.get("untracked") or []) if p}
    carried_m = {repo_paths.clean(p) for p in carried_modified if p} & pre_mod
    carried_u = {repo_paths.clean(p) for p in carried_untracked if p} & pre_untracked

    job_modified = sorted(
        f for f in post_mod
        if (f not in pre_mod or f in carried_m) and not is_internal_tool_path(f)
    )
    job_untracked = sorted(
        f for f in post_untracked
        if (f not in pre_untracked or f in carried_u) and not is_internal_tool_path(f)
    )
    unrelated_dirty = sorted(
        ((pre_mod - carried_m) | (pre_untracked - carried_u)) - set(job_modified) - set(job_untracked)
    )
    return {
        "job_modified": job_modified,
        "job_untracked": job_untracked,
        "unrelated_dirty": [f for f in unrelated_dirty if not is_internal_tool_path(f)],
    }
