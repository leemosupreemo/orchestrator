"""What a plan task asks for, in the terms placement decides with (compute placement design, "1. Work profile").

    {"task": 3, "reasoning": "low|medium|high", "compute": "low|medium|high", "risk": "low|medium|high",
     "capabilities": [...], "resources": [...]}

Derived from what already exists, with no AI call:
- reasoning: the planner's size label (`complexity`), else the number of files and acceptance criteria; raised to high
  for risky work and for the complex-work signals model routing already uses (concurrency, migrations, architecture...).
- risk: the risk engine's own patterns. Auth, billing, privacy, destructive or costly-to-reverse work (schemas,
  protocols, public APIs) is high; purely cosmetic work is low.
- compute: from the files it touches. Unity scenes, prefabs, shaders and assets are high (an editor import and build);
  Xcode and native code medium; documentation only low.
- capabilities: what the agent must be able to do (model_registry.ABILITIES): a builder reads, edits and runs commands;
  a large task needs long context.
- resources: exclusive things the task holds while it runs, such as a Unity editor on the project.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from orchestrator import risk_engine

LEVELS = ("low", "medium", "high")
SIZES = {"small": "low", "simple": "low", "medium": "medium", "large": "high", "complex": "high"}
UNITY_HEAVY = re.compile(r"\.(unity|prefab|shader|shadergraph|mat|asset|fbx|png|tga|psd|anim|controller)$|(^|/)Assets/", re.I)
NATIVE = re.compile(r"\.(swift|m|mm|kt|java|cpp|cc|c|h|hpp|cs|rs|go)$|\.xcodeproj/|\.pbxproj$", re.I)
DOCS = re.compile(r"\.(md|txt|rst|adoc)$|(^|/)docs?/", re.I)
COMPLEX = re.compile(r"race condition|deadlock|memory leak|concurren|thread|intermittent|flaky|data loss|corrupt|"
                     r"security|vulnerab|architect|refactor|rewrite|migrat|redesign|across the (app|codebase)", re.I)
BUILDER_CAPABILITIES = ["repo_read", "file_edit", "shell", "structured_output"]
LONG_CONTEXT_FILES = 10


def _text(task: dict[str, Any]) -> str:
    criteria = task.get("acceptance_criteria") if isinstance(task.get("acceptance_criteria"), list) else []
    return " ".join([str(task.get("title") or ""), str(task.get("description") or ""), *map(str, criteria)])


def _files(task: dict[str, Any]) -> list[str]:
    files = task.get("likely_files") if isinstance(task.get("likely_files"), list) else []
    return [str(f).strip().removeprefix("./") for f in files if str(f).strip()]


def risk(task: dict[str, Any]) -> str:
    text = f"{_text(task)} {' '.join(_files(task))}"
    if risk_engine.UNSAFE_OR_IRREVERSIBLE_PATTERNS.search(text) or risk_engine.COSTLY_REVERSIBILITY_PATTERNS.search(text):
        return "high"
    return "low" if risk_engine.LOW_RISK_UI_PATTERNS.search(text) else "medium"


def reasoning(task: dict[str, Any], task_risk: str) -> str:
    level = SIZES.get(str(task.get("complexity") or "").strip().lower())
    if level is None:
        files = len(_files(task))
        criteria = len(task.get("acceptance_criteria") or []) if isinstance(task.get("acceptance_criteria"), list) else 0
        level = "low" if files <= 2 and criteria <= 3 else "high" if files >= 6 or criteria >= 6 else "medium"
    if task_risk == "high" or COMPLEX.search(_text(task)):
        level = "high"
    return level


def compute(files: list[str], unity_dir: str | None) -> str:
    if not files:
        return "medium"  # unknown: neither cheap nor heavy
    if unity_dir is not None and any(UNITY_HEAVY.search(f) and (not unity_dir or f.startswith(unity_dir + "/")) for f in files):
        return "high"
    if all(DOCS.search(f) for f in files):
        return "low"
    return "medium" if any(NATIVE.search(f) for f in files) else "low"


def unity_dir(root: Path | None) -> str | None:
    """The Unity project's folder relative to the repository ("" for the root itself), or None without one."""
    if root is None:
        return None
    from orchestrator.stack_detection import unity_project_dir
    found = unity_project_dir(root)
    if found is None:
        return None
    return "" if found == root else str(found.relative_to(root))


def profile(task: dict[str, Any], number: int, unity_dir: str | None = None, job: dict[str, Any] | None = None) -> dict[str, Any]:
    files = _files(task)
    task_risk = risk(task)
    level = reasoning(task, task_risk)
    heavy = compute(files, unity_dir)
    unity = unity_dir is not None and any(UNITY_HEAVY.search(f) or f.endswith(".cs") for f in files
                                          if not unity_dir or f.startswith(unity_dir + "/"))
    return {
        "task": number, "reasoning": level, "compute": heavy, "risk": task_risk,
        "capabilities": BUILDER_CAPABILITIES + (["long_context"] if len(files) >= LONG_CONTEXT_FILES else []) + sorted(needs(task, job)),
        "resources": ["unity_editor"] if unity else [],
    }


IMAGE = re.compile(r"\.(png|jpe?g|webp|gif|heic)$", re.I)


def needs(task: dict[str, Any], job: dict[str, Any] | None = None) -> frozenset[str]:
    """What this task asks of a model beyond any building work: to look at images, when the images it names are its input."""
    from orchestrator.references import ref_id
    named = {str(n) for n in task.get("references") or []} if isinstance(task.get("references"), list) else set()
    images = any(isinstance(r, dict) and IMAGE.search(str(r.get("name") or "")) and ({ref_id(r), str(r.get("name"))} & named)
                 for r in (job or {}).get("reference_artifacts") or []) if named else False
    return frozenset({"vision"} if images else ())


def job_needs(job: dict[str, Any]) -> frozenset[str]:
    """What the work on `job`'s record asks of a model beyond its role: its current task's needs when it is one task's record
    (`task_needs`, set where the record is made), else those of every task, since one model then does them all."""
    if isinstance(job.get("task_needs"), list):
        return frozenset(str(n) for n in job["task_needs"])
    plan = job.get("plan") if isinstance(job.get("plan"), dict) else {}
    return frozenset().union(*(needs(t, job) for t in plan.get("tasks") or [] if isinstance(t, dict)))


def profiles(job: dict[str, Any], root: Path | None = None) -> list[dict[str, Any]]:
    """A profile for each task in the job's plan, in order."""
    plan = job.get("plan") if isinstance(job.get("plan"), dict) else {}
    tasks = [t for t in plan.get("tasks") or [] if isinstance(t, dict)]
    found = unity_dir(root)
    return [profile(task, i + 1, found, job) for i, task in enumerate(tasks)]
