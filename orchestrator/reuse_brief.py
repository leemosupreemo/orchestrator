"""Tell the builder what the project already has before it writes anything.

The cheapest cruft to remove is the cruft never written. A coding agent that hasn't searched the project writes a new
`format_date` next to the one that exists. This lists the project's own top-level definitions that share words with the
task (its title, description and acceptance criteria) and puts the closest few in the builder's prompt, so reuse is the
first thing it considers. It is plain search over names, with no index to keep or model call to pay for: one `git grep`.

The list is a guess, and the prompt says so. A wrong entry costs the builder a glance; a missing one costs nothing it
wasn't already losing. Whether it helps is measured, not assumed: the job records what was suggested, and the job page
reports how many of those names the finished change actually uses.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

from orchestrator import cruft_check, repo_paths, scope_check

LIMIT = 8            # suggestions in the prompt: past this it is noise, not help
PER_FILE = 3         # from any one file, so one big module can't fill the list
STOP = {"add", "adds", "added", "new", "create", "make", "makes", "support", "implement", "feature", "update", "with", "from",
        "that", "this", "when", "then", "than", "should", "must", "have", "will", "into", "each", "every", "also", "your",
        "user", "users", "data", "code", "file", "files", "test", "tests", "function", "class", "page", "item", "items",
        "list", "value", "values", "show", "shows", "allow", "allows", "using", "used", "uses", "name", "type", "task",
        "job", "work", "works", "need", "needs", "only", "same", "other", "after", "before", "about", "there"}

Definition = tuple[str, int, str]   # path, line, name


def _stem(word: str) -> str:
    for suffix in ("ing", "ed", "er"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 4:
            word = word[:-len(suffix)]
            break
    if word.endswith("s") and len(word) > 4:
        word = word[:-1]
    return word[:-1] if word.endswith("e") and len(word) > 4 else word


def tokens(text: str) -> set[str]:
    """The meaningful words in text, with names split at underscores and capitals (`rankPlayers` -> rank, player)."""
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text)
    words = (w.lower() for w in re.split(r"[^A-Za-z0-9]+", spaced))
    return {_stem(w) for w in words if len(w) >= 4 and w not in STOP and not w.isdigit()}


def task_text(job: dict[str, Any]) -> str:
    """What the builder was asked for, as one string."""
    plan = job.get("plan") if isinstance(job.get("plan"), dict) else {}
    parts = [job.get("title"), plan.get("summary"), plan.get("description"), job.get("requirements")]
    for item in plan.get("acceptance_criteria") or []:
        parts.append(item.get("text") if isinstance(item, dict) else item)
    return " ".join(str(p) for p in parts if p)


def index(root: Path) -> list[Definition]:
    """Every top-level definition in the project's source (new, uncommitted files included), tests and lockfiles left out."""
    try:
        res = subprocess.run(["git", "grep", "-n", "-I", "--untracked", "-E", cruft_check.definition_pattern(), "--",
                              *cruft_check.SOURCE_GLOBS], cwd=root, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return []
    found = []
    for line in res.stdout.splitlines():
        path, _, rest = line.partition(":")
        number, _, text = rest.partition(":")
        name = cruft_check.definition_name(text) if number.isdigit() else None
        if name and cruft_check.existing_source(path):
            found.append((path, int(number), name))
    return found


def rank(defs: list[Definition], text: str, likely_files: list[str] | None = None) -> list[dict[str, Any]]:
    """The definitions whose names share words with the task, best first. A definition in a file the plan already means to
    change counts for more: that is the code the builder is about to be standing in."""
    wanted = tokens(text)
    planned = [repo_paths.clean(p) for p in likely_files or [] if p and p.strip()]
    scored = []
    for path, line, name in defs:
        shared = len(tokens(name) & wanted)
        if not shared:
            continue
        in_plan = any(path == p or path.startswith(p.rstrip("/") + "/") for p in planned)
        scored.append((-(2 * shared + (1 if in_plan else 0)), path, line, name))
    scored.sort()
    out, per_file = [], {}
    for _, path, line, name in scored:
        if per_file.get(path, 0) >= PER_FILE:
            continue
        per_file[path] = per_file.get(path, 0) + 1
        out.append({"name": name, "path": path, "line": line})
        if len(out) == LIMIT:
            break
    return out


def merge(known: list[dict[str, Any]] | None, new: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """A job's suggestions across its tasks: each task's list added to the job's, every definition once."""
    seen = {(s.get("path"), s.get("name")) for s in known or []}
    return list(known or []) + [s for s in new or [] if (s.get("path"), s.get("name")) not in seen]


def candidates(root: Path, job: dict[str, Any]) -> list[dict[str, Any]]:
    plan = job.get("plan") if isinstance(job.get("plan"), dict) else {}
    return rank(index(root), task_text(job), [str(p) for p in plan.get("likely_files") or []])


def prompt_block(found: list[dict[str, Any]], root: Path | None = None, likely_files: list[str] | None = None) -> str:
    """The section for the builder's prompt; empty when there is nothing worth saying."""
    existing = [p for p in likely_files or [] if root and (root / p).is_file()]
    if not found and not existing:
        return ""
    lines = ["### EXISTING CODE TO REUSE",
             "Matched by words from this task against the project's own definitions. It is a guess: ignore what doesn't apply. "
             "Before you write a new helper, class or dependency, read the closest entry and call or extend it. "
             "If you add something new anyway, say why in your summary."]
    lines += [f"- `{f['name']}` ({f['path']}:{f['line']})" for f in found]
    if existing:
        lines.append(f"These files the plan names already exist: {', '.join(existing[:8])}. Extend them rather than adding parallel ones.")
    return "<!-- ctx:begin priority=relevant category=reuse_candidates source=reuse_brief -->\n" + "\n".join(lines) + "\n<!-- ctx:end -->\n\n"


# ------------------------------------------------------------------------------------------------ the simplicity policy
# One statement of how to choose between reusing, extending, replacing and adding, for every prompt that decides how
# something gets built. It is a preference to weigh against the request, never a rule that forces reuse.

SIMPLICITY = """### SIMPLICITY
Deliver the requested outcome with the simplest sufficiently robust change. Decide from what the repository actually does, not from matching names. Prefer, in order:
1. Reuse existing functionality.
2. Extend or modify the implementation that already owns the behavior.
3. Replace an inadequate implementation: fix it at its source, update its callers, and remove what it supersedes once the replacement is verified.
4. Create something new only when the options above are insufficient.
This is a preference, not a rule: don't force reuse that would couple modules across their boundaries, and keep compatibility only for existing consumers, persisted data or supported interfaces. Don't delete behavior just because something else looks similar.
- Correct the responsible code at its source. Don't layer workarounds, fallbacks or compatibility shims over defective or obsolete logic.
- Keep one source of truth. Before adding state, configuration or a derived value, find its owner and derive from it. Don't re-implement status, eligibility, validation, configuration, business logic or recovery and routing decisions that already have an owner; unrelated code that merely shares a name is not an owner.
- In user-facing behavior prefer sensible defaults to settings, the existing controls and flows to new ones, one action per decision, and no internal distinctions the person doesn't care about. Keep optional complexity out of the way, and keep control and accessibility.
- Simplicity is not a line, file, function or abstraction count: a well-separated module can be simpler than one more responsibility in a large one. Never trade away functionality, tests, security or maintainability for it, and don't clean up or refactor anything the request doesn't touch.
"""

PLANNING_RULE = """A *material addition* is a new layer or abstraction, a service or dependency, a setting or configuration, persisted state or a second source of truth, a parallel workflow or implementation, or a compatibility layer or fallback. Each one needs a single sentence in the task description or `assumptions` naming the approved requirement or demonstrated engineering need it serves and why extending what exists is not enough. An ordinary change inside existing code needs no such sentence: don't add justification text, a section or a question for it.
"""

BUILDING_RULE = """If you add a material addition (a new layer or abstraction, dependency, setting, persisted state, parallel implementation, or compatibility fallback) that the plan didn't already justify, say why in your summary. Before you finish, read your own `git diff`: remove additions nothing needs and any code your change superseded.
"""

CORRECTIVE_RULE = """An earlier attempt at this did not settle it. Don't add another workaround on top of it: reconsider whether the code you keep patching is the right place for the fix, and replace that approach if it is not.
"""


def corrective(job: dict[str, Any] | None) -> bool:
    """Whether an earlier fix attempt already failed to settle this: a correction whose result was recorded (not one
    merely started, nor one a provider interrupted), or a second debug iteration."""
    if not isinstance(job, dict):
        return False
    budget = job.get("correction_budget") if isinstance(job.get("correction_budget"), dict) else {}
    finished = [h for h in budget.get("history") or []
                if isinstance(h, dict) and not h.get("is_baseline") and not h.get("resource_interrupted")]
    return bool(finished) or int(job.get("iteration") or 0) >= 2


def simplicity_block(role: str, job: dict[str, Any] | None = None) -> str:
    """The policy for a prompt. `role`: "planner" (adds when a material addition needs its sentence), "builder" (adds the
    self-review of the diff), or "debug"; a job already being corrected is also told not to pile on workarounds."""
    body = SIMPLICITY
    if role == "planner":
        body += PLANNING_RULE
    else:
        body += BUILDING_RULE
    if role != "planner" and corrective(job):
        body += CORRECTIVE_RULE
    return f"\n\n<!-- ctx:begin priority=relevant category=simplicity source=reuse_brief -->\n{body}<!-- ctx:end -->\n\n"


CONFIG_WORDS = {"config", "configuration", "setting", "settings", "option", "options", "flag", "flags", "preference", "preferences"}
MIN_SHARED = 2   # words a new file's task and an existing definition's name must share before it is offered as already there


def plan_review_block(root: Path, plan: dict[str, Any] | None, defs: list[Definition] | None = None) -> str:
    """What the repository says about the plan's additions, for the plan review: the files the plan creates that look like
    code the project already has, new dependency or configuration files, and nothing at all for a change inside existing
    files. It is evidence to weigh, not a verdict: matching words are not matching behavior."""
    from orchestrator import boundaries
    plan = plan if isinstance(plan, dict) else {}
    planned = boundaries.plan_files(plan)
    new_files = [p for p in planned if not (root / p).is_file() and not scope_check._is_test(p) and not scope_check._ignored(p)]
    if not new_files:
        return ""
    tasks = [t for t in plan.get("tasks") or [] if isinstance(t, dict)]
    lines: list[str] = []
    manifests = [p for p in new_files if Path(p).name in scope_check.MANIFESTS]
    configs = [p for p in new_files if set(re.split(r"[^a-z]+", Path(p).stem.lower())) & CONFIG_WORDS]
    if manifests:
        lines.append(f"- New dependency or build settings: {', '.join(manifests[:4])}")
    if configs:
        lines.append(f"- New configuration or settings: {', '.join(configs[:4])}")
    if defs is None:
        defs = index(root)
    for path in new_files:
        text = " ".join(f"{t.get('title') or ''} {t.get('description') or ''}" for t in tasks
                        if path in [str(f) for f in t.get("likely_files") or []]) or str(plan.get("summary") or "")
        wanted = tokens(f"{Path(path).stem} {text}")
        near = [d for d in defs if d[0] != path and len(tokens(d[2]) & wanted) >= MIN_SHARED]
        near.sort(key=lambda d: -len(tokens(d[2]) & wanted))
        if near:
            lines.append(f"- New file `{path}`; the project already has " + ", ".join(f"`{n}` ({p}:{ln})" for p, ln, n in near[:3]))
        else:
            lines.append(f"- New file `{path}`; nothing with matching names was found")
    return ("\n\n<!-- ctx:begin priority=relevant category=plan_additions source=reuse_brief -->\n### WHAT THE PLAN ADDS\n"
            "Found by matching words against the project's own definitions: a hint to read the code, not proof that anything "
            "duplicates it.\n" + "\n".join(lines[:12]) + "\n<!-- ctx:end -->\n\n")
