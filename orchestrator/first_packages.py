"""A new project's first `package.json` under YOLO: allowed without asking when all it adds is the development tools the
project's own rules require (app_quality), and checked again once it is built.

The plan names every package it adds (`new_packages`), so nothing is inferred from its prose. The names allowed are a fixed list,
never a pattern: anyone can publish an `eslint-plugin-…`. A plan that names something else, or doesn't say, still asks the person.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from orchestrator import app_quality, repo_paths

MANIFEST = "package.json"
# Each required check (app_quality.GROUPS) and the packages that set it up.
PACKAGES = {
    "eslint": {"eslint", "@eslint/js", "globals", "eslint-config-prettier", "eslint-plugin-html"},
    "prettier": {"prettier"},
    "playwright": {"playwright", "@playwright/test"},
    "tsc": {"typescript", "typescript-eslint", "@types/node"},
}
TEST_RUNNERS = {"vitest"}  # a new project's plan needs one for the tests it promises, whatever its rules check
INSTALL_SCRIPTS = {"preinstall", "install", "postinstall", "prepare", "prepublish", "preprepare", "postprepare"}
# A published version or range. Not an address, a folder or `npm:another-package@…`, which would install something else.
VERSION = re.compile(r"[\^~<>=]*\s*\d[\w.+-]*(\s+[<>=]*\s*\d[\w.+-]*)*|latest")


def required(root: Path) -> set[str]:
    """The packages this project's rules call for, and a test runner; none when it has no rules or they can't be read."""
    try:
        off = app_quality.disabled(Path(root) / app_quality.POLICY)
    except (OSError, ValueError):
        return set()
    return TEST_RUNNERS.union(*(names for check, names in PACKAGES.items() if check not in off))


def named(plan: dict[str, Any]) -> list[str] | None:
    """Every package the plan says it adds; None when it doesn't say."""
    listed = plan.get("new_packages")
    if not isinstance(listed, list) or not all(isinstance(p, dict) and str(p.get("name") or "").strip() for p in listed):
        return None
    return [str(p["name"]).strip() for p in listed]


def allowed(plan: dict[str, Any], root: Path | None) -> bool:
    """Whether the plan's only manifest is this project's first package.json and all it adds is what the rules call for."""
    names = named(plan)
    if root is None or names is None or (Path(root) / MANIFEST).exists():
        return False
    tasks = [t for t in plan.get("tasks") or [] if isinstance(t, dict)]
    paths = {repo_paths.clean(str(f)) for t in tasks for f in [*(t.get("likely_files") or []), *(t.get("new_files") or [])]}
    paths |= {repo_paths.clean(str(f)) for f in plan.get("likely_files") or []}
    return ({p for p in paths if Path(p).name == MANIFEST} == {MANIFEST} and ".npmrc" not in {Path(p).name for p in paths}
            and set(names) <= required(root) and all(p.get("for") == "development" for p in plan["new_packages"]))


def unexpected(root: Path, job: dict[str, Any]) -> list[str]:
    """What the built package.json has beyond what YOLO was allowed to add. Only for a plan that was let through here."""
    checks = (job.get("risk_assessment") or {}).get("plan_checks") or {}
    if not checks.get("first_packages"):
        return []
    try:
        manifest = json.loads((Path(root) / MANIFEST).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, ValueError):
        return ["a package.json that can't be read"]
    if not isinstance(manifest, dict):
        return ["a package.json that can't be read"]
    ok, found = required(root), []
    for kind in ("dependencies", "optionalDependencies", "peerDependencies", "devDependencies"):
        for name, version in (manifest.get(kind) or {}).items():
            if kind != "devDependencies" or name not in ok or not VERSION.fullmatch(str(version).strip()):
                found.append(f"{name} ({version})" if name in ok else name)
    found += [f"a script that runs on install ({s})" for s in sorted(INSTALL_SCRIPTS & set(manifest.get("scripts") or {}))]
    found += [f"“{key}”" for key in ("overrides", "bundleDependencies", "bundledDependencies", "workspaces") if manifest.get(key)]
    if (Path(root) / ".npmrc").exists():
        found.append("an .npmrc file")
    return found


def question(root: Path, job: dict[str, Any]) -> str:
    """What to ask the person about the built package.json, once for the same things; "" when it is as allowed."""
    found = unexpected(root, job)
    if not set(found) - set(job.get("packages_asked") or []):
        return ""
    job["packages_asked"] = found
    # "third-party dependency" keeps this a costly decision, which YOLO never answers for the person.
    return (f"The build added more to package.json than the plan listed: {', '.join(found[:5])}. "
            "Each is a third-party dependency or install setting nobody approved. Keep them, or say what to remove?")
