"""Saved ways of doing a job: what to do, what to hand back and how to check it, kept so they needn't be written again.

A workflow is text a New job request starts from, nothing more. Choosing one adds it to the request (`request_block`), and the job is
then planned, approved, built and verified like any other: there is no second way to run work here, and a workflow can't grant
anything. Where they come from:

    built in    BUILTIN, for common work
    project     `.orchestrator/workflows.json`, shared with everyone on the project the way lessons are (job_sync)
    personal    `~/.orchestrator/workflows.json`, on this computer only
    skill       the SKILL.md files a project keeps for its AI tools, read as they are, so any provider can follow one

The job records which workflow it used and which version of it (`used`); the text itself is in the job's request, so a later edit
to the workflow never changes a job that already started.
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

FILE = "workflows.json"
SCOPES = ("project", "personal")
TYPES = ("freestyle", "feature", "bug", "design", "coverage", "quick")
MAX_WORKFLOWS = 100
LIMITS = {"name": 80, "summary": 200, "instructions": 8_000}
LISTS = {"deliverables": "Deliver", "tools": "Useful tools, if they are available here", "verification": "Done when"}
MAX_ITEMS, ITEM_CHARS = 12, 400
SKILL_FOLDERS = (".agents/skills", ".claude/skills", ".opencode/skills")


class WorkflowError(ValueError):
    pass


def _builtin(wid: str, name: str, summary: str, instructions: str, deliverables: list[str], verification: list[str],
             kind: str = "freestyle", tools: list[str] | None = None) -> dict[str, Any]:
    return {"id": wid, "name": name, "summary": summary, "type": kind, "instructions": instructions, "deliverables": deliverables,
            "tools": tools or [], "verification": verification}


BUILTIN = (
    _builtin("code-review", "Code review", "Review the latest commits and fix what is confirmed",
             "Review the commits since the last release, or the last ten when there is none. Look for incorrect behaviour, missing error "
             "handling, security problems and duplicated logic. Confirm each finding in the code before acting on it, and fix only confirmed ones.",
             ["A fix for each confirmed problem, kept small", "A list of what was reviewed and what was left alone, with reasons"],
             ["Each fix has a test that fails without it", "The project's existing tests pass"]),
    _builtin("architecture-review", "Architecture review", "Find and correct structural problems in recent work",
             "Compare recent changes with the project's documented architecture and module boundaries. Look for rules implemented twice, "
             "dependencies that point the wrong way and modules that have taken on unrelated work. Make the smallest correction that restores the design.",
             ["Corrections that keep behaviour the same", "Updated architecture notes where the design itself has changed"],
             ["Existing tests pass unchanged", "No rule has two implementations in the code that was changed"]),
    _builtin("fix-crashes", "Fix reported crashes", "Find the cause of the crashes reported and fix it",
             "Start from the crash reports, logs or errors attached or linked to this job. Group the ones with the same cause, reproduce each, and "
             "fix the cause rather than the symptom.",
             ["A fix for each cause, most frequent first"], ["A regression test reproduces each crash and now passes"], "bug",
             ["The project's error reporting, such as Sentry"]),
    _builtin("ux-audit", "UX audit", "Check the interface for consistency and fix what differs",
             "Go through the main screens against the project's design conventions: spacing, wording, controls, empty and error states, keyboard use "
             "and contrast. Reuse existing components. Fix inconsistencies; list larger redesigns instead of making them.",
             ["Consistent screens, with before and after pictures where they can be captured", "A list of larger changes worth considering"],
             ["Every changed screen works at phone and desktop widths", "Existing interface tests pass"], "freestyle", ["Screenshot capture"]),
    _builtin("regression-tests", "Regression tests", "Cover important behaviour that has no tests",
             "Find the behaviour people depend on that has no test, starting with code that changed recently or broke before. Test what it does, "
             "including failures, not how it is written.",
             ["Tests for the riskiest uncovered behaviour"], ["Each new test fails when the behaviour it covers is broken"], "coverage"),
    _builtin("release-check", "Release check", "Get the project ready to release",
             "Check that the version, changelog, documentation and configuration agree with what has changed since the last release. Fix what is "
             "out of date. Don't publish, tag or deploy anything.",
             ["Release notes for the changes since the last release", "A list of anything that should stop the release"],
             ["The project builds and all its tests pass", "Nothing was published"]),
)


def _path(root: Path, scope: str) -> Path:
    from orchestrator.project_config import user_state_dir
    return (user_state_dir() if scope == "personal" else Path(root) / ".orchestrator") / FILE


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(text or "").lower()).strip("-")[:60]


def clean(raw: Any) -> dict[str, Any]:
    """A workflow as it may be kept, or WorkflowError saying what to change. Nothing is cut short."""
    from orchestrator.project_scan import redact
    if not isinstance(raw, dict):
        raise WorkflowError("A workflow needs a name and instructions.")
    out: dict[str, Any] = {}
    for key, limit in LIMITS.items():
        text = redact(str(raw.get(key) or "")).strip()
        if len(text) > limit:
            raise WorkflowError(f"Keep the {key} under {limit} characters (it has {len(text)}).")
        out[key] = text
    if not out["name"] or not out["instructions"]:
        raise WorkflowError("Give the workflow a name and say what it should do.")
    if not (wid := _slug(raw.get("id") or out["name"])):
        raise WorkflowError("Use at least one letter or number in the name.")
    for key in LISTS:
        given = raw.get(key) or []
        items = [redact(str(x)).strip() for x in (given.splitlines() if isinstance(given, str) else given if isinstance(given, list) else [])]
        items = [x for x in items if x]
        if len(items) > MAX_ITEMS or any(len(x) > ITEM_CHARS for x in items):
            raise WorkflowError(f"Use at most {MAX_ITEMS} lines of {ITEM_CHARS} characters for {key}.")
        out[key] = items
    kind = str(raw.get("type") or "freestyle")
    if kind not in TYPES:
        raise WorkflowError(f"{kind} isn't a kind of job.")
    return {"id": wid, **out, "type": kind, **({"from_job": str(raw["from_job"])[:200]} if raw.get("from_job") else {})}


def _entry(raw: Any) -> dict[str, Any] | None:
    """A stored entry: a workflow with the time it was saved, or the mark a deleted one leaves so it doesn't come back from another computer."""
    if not isinstance(raw, dict) or not _slug(raw.get("id")) or not raw.get("updated_at"):
        return None
    if raw.get("deleted"):
        return {"id": _slug(raw["id"]), "deleted": True, "updated_at": str(raw["updated_at"])}
    try:
        return {**clean(raw), "updated_at": str(raw["updated_at"])}
    except WorkflowError:
        return None


def _load(text: bytes | str) -> list[dict[str, Any]]:
    try:
        data = json.loads(text)
    except ValueError:
        return []
    items = data.get("workflows") if isinstance(data, dict) else None
    return [e for e in (_entry(x) for x in items) if e] if isinstance(items, list) else []


def merge(*stores: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Several computers' workflows as one list: the newest of each, whichever order they come in."""
    newest: dict[str, dict[str, Any]] = {}
    for entry in (e for store in stores for e in store):
        rank = lambda e: (e["updated_at"], json.dumps(e, sort_keys=True))
        if entry["id"] not in newest or rank(entry) > rank(newest[entry["id"]]):
            newest[entry["id"]] = entry
    return [newest[k] for k in sorted(newest)]


def dump(entries: list[dict[str, Any]]) -> bytes:
    return json.dumps({"version": 1, "workflows": entries}, sort_keys=True).encode()


def stored(root: Path, scope: str) -> list[dict[str, Any]]:
    try:
        return _load(_path(root, scope).read_text(encoding="utf-8"))
    except OSError:
        return []


def sync(root: Path, remote: bytes | None) -> bytes | None:
    """Take in the project's workflows from its shared state, and return what that state should now hold (None: nothing to change)."""
    theirs, mine = _load(remote or b""), stored(root, "project")
    merged = merge(mine, theirs)
    if merged != merge(mine):
        try:
            _update(root, "project", lambda current: merge(current, theirs))
        except WorkflowError as exc:   # sharing the jobs goes on; nothing here is replaced or sent
            print(f"  Workflows weren't synced: {exc}", file=sys.stderr, flush=True)
            return None
    return dump(merged) if merged and merged != theirs else None


def _update(root: Path, scope: str, change: Any) -> None:
    from orchestrator import private_files
    path = _path(root, scope)
    path.parent.mkdir(parents=True, exist_ok=True)

    def write(current: Any) -> dict[str, Any]:
        return {"version": 1, "workflows": change(_load(json.dumps(current)))}
    try:
        private_files.update_json(path, write)
    except WorkflowError:
        raise
    except ValueError as exc:
        raise WorkflowError(f"{path} isn't readable, so nothing was saved. Fix or remove it, then try again.") from exc


def save(root: Path, scope: str, raw: Any, *, replace: bool = False) -> dict[str, Any]:
    if scope not in SCOPES:
        raise WorkflowError("Save it for this project or for yourself.")
    entry = {**clean(raw), "updated_at": datetime.now(timezone.utc).isoformat()}

    def change(current: list[dict[str, Any]]) -> list[dict[str, Any]]:
        taken = next((e for e in current if e["id"] == entry["id"] and not e.get("deleted")), None)
        if taken and not replace:
            raise WorkflowError(f"There is already a workflow called {taken['name']}. Choose another name, or edit that one.")
        if not taken and sum(1 for e in current if not e.get("deleted")) >= MAX_WORKFLOWS:
            raise WorkflowError(f"There are already {MAX_WORKFLOWS} workflows. Delete one first.")
        return merge([e for e in current if e["id"] != entry["id"]], [entry])
    _update(root, scope, change)
    return {**entry, "scope": scope}


def delete(root: Path, scope: str, wid: str) -> None:
    if scope not in SCOPES or not any(e["id"] == wid and not e.get("deleted") for e in stored(root, scope)):
        raise WorkflowError("That workflow isn't there any more.")
    mark = {"id": wid, "deleted": True, "updated_at": datetime.now(timezone.utc).isoformat()}
    _update(root, scope, lambda current: merge([e for e in current if e["id"] != wid], [mark]))


def _skills(root: Path) -> list[dict[str, Any]]:
    """The skills a project keeps for its AI tools, as workflows. One with supporting files is followed where it is, so those are found."""
    found: dict[str, dict[str, Any]] = {}
    base = Path(root).resolve()
    for folder in SKILL_FOLDERS:
        for path in sorted((base / folder).glob("*/SKILL.md"))[:MAX_WORKFLOWS]:
            try:
                if not path.resolve().is_relative_to(base):
                    continue
                head = re.match(r"---\s*\n(.*?)\n---\s*\n?(.*)", path.read_text(encoding="utf-8"), re.S)
            except (OSError, UnicodeError):
                continue
            if not head:
                continue
            fields = dict(re.findall(r"^(name|description):\s*(.+?)\s*$", head[1], re.M))
            rel, body = path.relative_to(base).as_posix(), head[2].strip()
            alone = [p.name for p in path.parent.iterdir()] == ["SKILL.md"]
            text = body if alone and 0 < len(body) <= LIMITS["instructions"] else f"Read `{rel}` and follow it, with the files beside it where it uses them."
            try:
                skill = clean({"id": path.parent.name, "name": fields.get("name", path.parent.name).strip("\"'")[:LIMITS["name"]],
                               "summary": fields.get("description", "").strip("\"'")[:LIMITS["summary"]], "instructions": text})
            except WorkflowError:
                continue
            found.setdefault(skill["id"], {**skill, "scope": "skill", "path": rel})
    return list(found.values())


def available(root: Path, *, personal: bool = True) -> list[dict[str, Any]]:
    """Every workflow a New job here can start from: the project's, the person's, the project's skills, then the built-in ones."""
    own = [{**e, "scope": scope} for scope in (SCOPES if personal else ("project",)) for e in stored(root, scope) if not e.get("deleted")]
    return [*own, *_skills(root), *({**w, "scope": "builtin"} for w in BUILTIN)]


def find(root: Path, ref: str, *, personal: bool = True) -> dict[str, Any]:
    """The workflow `scope:id` names. An id alone finds the first in the order `available` lists them."""
    scope, _, wid = str(ref or "").rpartition(":")
    for workflow in available(root, personal=personal):
        if workflow["id"] == wid and scope in ("", workflow["scope"]):
            return workflow
    raise WorkflowError(f"There is no workflow called {ref} here.")


def request_block(workflow: dict[str, Any]) -> str:
    """The workflow as part of a job's request, which the planner, builder and reviewer all work from."""
    parts = [f"\n\n## Workflow: {workflow['name']}\n{workflow['instructions']}"]
    parts += [f"### {title}\n" + "\n".join(f"- {x}" for x in workflow[key]) for key, title in LISTS.items() if workflow.get(key)]
    return "\n\n".join(parts)


def used(workflow: dict[str, Any]) -> dict[str, str]:
    """What a job keeps about the workflow it started from."""
    return {"id": workflow["id"], "scope": workflow["scope"], "name": workflow["name"],
            "version": hashlib.sha1(request_block(workflow).encode()).hexdigest()[:12]}


def from_job(job: dict[str, Any]) -> dict[str, Any]:
    """A finished job as a workflow to edit and save: its request, what it had to deliver and how that was checked. Nothing is saved."""
    plan = job.get("plan") if isinstance(job.get("plan"), dict) else {}
    words = lambda item: str((item.get("text") or item.get("title") or "") if isinstance(item, dict) else item or "").strip()
    short = lambda items: [w for w in map(words, items or []) if w and len(w) <= ITEM_CHARS][:MAX_ITEMS]
    request = str(job.get("raw_input") or plan.get("summary") or "").split("\n\n## Attachments", 1)[0].strip()
    kind = {"bug-fix": "bug", "bug-investigate": "bug", "test-audit": "coverage", "quick-fix": "quick", "design": "design"}.get(str(job.get("type")), "freestyle")
    return {"name": str(job.get("title") or "")[:LIMITS["name"]], "summary": "", "type": kind,
            "instructions": request if len(request) <= LIMITS["instructions"] else str(plan.get("summary") or "")[:LIMITS["instructions"]],
            "deliverables": short(plan.get("acceptance_criteria")), "tools": [],
            "verification": short(plan.get("test_cases")), "from_job": str(job.get("job_id") or "")}
