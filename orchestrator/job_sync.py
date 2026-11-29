"""Jobs shared through the project's own repository (refs/orchestrator/state), phase 2 of docs/state-sync.md.

Each computer writes its jobs to the state ref as `jobs/<id>.json`: the same entry the account receives today
(`account._job_entry`: summary, state, plan and, for work still to do, its history), plus which computer wrote it. In phase 2
the account still receives them too, so computers on older versions keep working; the web app reads this copy first.

Rules, the same ones the control plane uses:
- **Ownership.** The copy with the higher ownership number (`owner_epoch`, raised by Continue here) wins; on a tie, the newer one.
  A computer never overwrites a winning copy, and when another computer's copy of one of its jobs wins, its own is marked
  moved (`apply_moved_jobs`), as the heartbeat's `moved_jobs` does.
- **Archive and restore.** `job-events.json` keeps the newest event per job; each computer applies the ones newer than its own
  (`apply_job_archives`), as the heartbeat's `job_archives` does.

On by default; the person can stop sharing this project's jobs separately from its product requirements (jobs carry their
answers and plans).
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

from orchestrator import account, job_runs, model_outcomes, state_ref, sync_health

CHECK_SECONDS = 60
JOBS_DIR = "jobs/"
EVENTS = "job-events.json"
IGNORED_IN_COMPARISON = ("updated_at", "machine", "active_run")   # change by the minute without saying anything new
_TASK_SCRATCH_RE = re.compile(r"_task_\d+$")
MAX_BRIEF_CHARS = 64_000
# Rich job fields shared through the project's git ref (refs/orchestrator/state) — never Firestore — so taking over a job
# on another computer keeps its original prompt, Living Feature Spec, architect suggestions, question metadata, and context.
EXTRA_JOB_FIELDS = (
    "raw_input", "description", "prompt",
    "clarification_asker", "clarification_asked_at", "clarification_run_id",
    "spec", "risk_assessment", "design_spec",
    "deferred_job_ids", "parent_job_id", "output_scope", "approach", "execution_strategy",
    "experience_versions", "experience_iteration", "product_hypotheses",
    "build_no_changes", "test_validation", "production_defects", "task_growth", "output_digests",
    "is_orchestrator_improvement", "tag", "scope_accepted", "cruft_accepted",
    "linked_issues", "jira", "linked_logs", "context_files",
)


def _trim_extra(value: Any, depth: int = 0) -> Any:
    if isinstance(value, str):
        return value[:16_000]
    if isinstance(value, list):
        return [_trim_extra(v, depth + 1) for v in value[:50]] if depth < 6 else []
    if isinstance(value, dict):
        return {str(k)[:120]: _trim_extra(v, depth + 1) for k, v in list(value.items())[:80]} if depth < 6 else {}
    return value if isinstance(value, (int, float, bool)) or value is None else str(value)[:400]


def _canonical(entry: dict[str, Any]) -> str:
    return json.dumps({k: v for k, v in entry.items() if k not in IGNORED_IN_COMPARISON}, sort_keys=True, default=str)


def _rank(entry: dict[str, Any]) -> tuple[int, str]:
    return (account.job_epoch(entry), str(entry.get("updated_at") or ""))


def local_entries(root: Path, name: str, now: float | None = None) -> dict[str, dict[str, Any]]:
    """This computer's jobs as they would be shared: active ones, and those archived in the last 30 days."""
    now = time.time() if now is None else now
    runtime = Path(root) / ".orchestrator"
    jobs = runtime / "jobs"
    paths = sorted(jobs.glob("*.json")) + [p for p in sorted((jobs / "archive").glob("*.json")) if now - p.stat().st_mtime < account.ARCHIVE_WINDOW]
    repo = account.project_repo(Path(root))
    out: dict[str, dict[str, Any]] = {}
    for path in paths:
        if _TASK_SCRATCH_RE.search(path.stem):  # scratch copy the worker makes per task; not a job
            continue
        try:
            job = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(job, dict) or not job.get("job_id"):
            continue
        entry = account._job_entry(job, path.stem, Path(root), repo, None)
        entry.pop("active_run", None)
        entry.update(job_id=path.stem, machine=name)
        if isinstance(job.get("verification"), dict) and job["verification"]:
            entry["verification"] = _trim_extra(job["verification"])
        extra = {k: _trim_extra(job[k]) for k in EXTRA_JOB_FIELDS if job.get(k) not in (None, [], {}, "")}
        if extra:
            entry["extra"] = extra
        brief_path = runtime / "output" / path.stem / "brief.md"
        if brief_path.is_file():
            try:
                brief_text = brief_path.read_text(encoding="utf-8", errors="replace").strip()
                if brief_text:
                    entry["brief_md"] = brief_text[:MAX_BRIEF_CHARS]
            except OSError:
                pass
        runs = job_runs.export_for_sync(runtime, path.stem, machine=name)
        if runs:
            entry["runs"] = runs
        outcomes = model_outcomes.merge(job.get(model_outcomes.FIELD))
        if outcomes:
            entry[model_outcomes.FIELD] = outcomes
        out[path.stem] = entry
    return out


def _remote_entry(root: Path, head: str | None, job_id: str) -> dict[str, Any] | None:
    raw = state_ref.read(root, head, f"{JOBS_DIR}{job_id}.json")
    try:
        data = json.loads(raw) if raw is not None else None
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _remote_events(root: Path, head: str | None) -> dict[str, dict[str, Any]]:
    raw = state_ref.read(root, head, EVENTS)
    try:
        data = json.loads(raw) if raw is not None else {}
    except ValueError:
        return {}
    return {k: v for k, v in data.items() if isinstance(v, dict)} if isinstance(data, dict) else {}


def _repo_archive_events(root: Path) -> dict[str, dict[str, Any]]:
    """Repository archive events (`job-events.json`): adds `completed: True` when an archived job finished cleanly,
    so applying the archive event on another computer keeps its `completed` outcome instead of downgrading to `archived`."""
    events = account.job_archive_events([root])
    archive_dir = Path(root) / ".orchestrator" / "jobs" / "archive"
    out: dict[str, dict[str, Any]] = {}
    for job_id, ev in events.items():
        item = dict(ev)
        if item.get("archived") is True:
            try:
                data = json.loads((archive_dir / f"{job_id}.json").read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("status") == "completed":
                    item["completed"] = True
            except (OSError, ValueError):
                pass
        out[job_id] = item
    return out


def _merged_events(mine: dict[str, dict[str, Any]], theirs: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    out = {k: dict(v) for k, v in theirs.items()}
    for job_id, event in mine.items():
        cur = out.get(job_id)
        my_at = float(event.get("at") or 0)
        cur_at = float((cur or {}).get("at") or 0)
        if my_at > cur_at:
            merged = dict(event)
            if cur and cur.get("archived") is True and merged.get("archived") is True and cur.get("completed"):
                merged["completed"] = True
            out[job_id] = merged
        elif cur and cur.get("archived") is True and event.get("archived") is True and event.get("completed") and not cur.get("completed"):
            cur["completed"] = True
    return out


def sync_project(root: Path, *, name: str, running: set[str] | None = None) -> dict[str, Any]:
    """One round for one project: push this computer's winning copies and newer events, apply other computers' moves and
    archives here. Returns {"outcome": off | no remote | idle | pushed | busy, "moved": [...], "archived": [...]}."""
    root = Path(root)
    if not state_ref.sharing(root, "jobs"):
        return {"outcome": "off", "moved": [], "archived": []}
    if not state_ref.remote_url(root):
        return {"outcome": "no remote", "moved": [], "archived": []}
    from orchestrator.web.server import apply_job_archives, apply_moved_jobs  # the same steps the heartbeat's replies take
    moved: list[str] = []
    archived: list[str] = []
    for _ in range(3):
        head = state_ref.fetch(root)
        mine = local_entries(root, name)
        changes: dict[str, bytes | None] = {}
        moves: dict[str, dict[str, Any]] = {}
        for job_id, entry in mine.items():
            theirs = _remote_entry(root, head, job_id)
            if theirs is not None:
                outcomes = model_outcomes.merge(theirs.get(model_outcomes.FIELD), entry.get(model_outcomes.FIELD))
                if outcomes:
                    entry[model_outcomes.FIELD] = outcomes
                merged_runs = job_runs.merge_synced(theirs.get("runs"), entry.get("runs"))
                if merged_runs:
                    entry["runs"] = merged_runs
                if theirs.get("runs"):
                    job_runs.import_synced(root / ".orchestrator", theirs.get("runs"),
                                           default_machine=str(theirs.get("machine") or ""))
            if theirs is None or (_rank(entry) >= _rank(theirs) and _canonical(entry) != _canonical(theirs)
                                  and (_rank(entry) > _rank(theirs) or theirs.get("machine") == name)):
                changes[f"{JOBS_DIR}{job_id}.json"] = json.dumps(entry, sort_keys=True, default=str).encode("utf-8")
            elif account.job_epoch(theirs) > account.job_epoch(entry) and theirs.get("machine") not in ("", name) and entry.get("moved_to") != theirs.get("machine"):
                moves[job_id] = {"to": theirs["machine"], "epoch": account.job_epoch(theirs)}
        remote_events = _remote_events(root, head)
        events = _merged_events(_repo_archive_events(root), remote_events)
        for job_id, ev in events.items():
            if ev.get("archived") is True and not ev.get("completed"):
                theirs = _remote_entry(root, head, job_id)
                if theirs and theirs.get("status") == "completed":
                    ev["completed"] = True
        if events != remote_events:
            changes[EVENTS] = json.dumps(events, sort_keys=True).encode("utf-8")
        if moves:
            moved += apply_moved_jobs(moves, roots=[root])
        archived += apply_job_archives(events, roots=[root], running=running or set())
        if not changes:
            return {"outcome": "idle", "moved": moved, "archived": archived}
        sha = state_ref.commit(root, head, changes, "Jobs", name)
        if state_ref.push(root, sha):
            return {"outcome": "pushed", "moved": moved, "archived": archived}
    return {"outcome": "busy", "moved": moved, "archived": archived}


def shared_jobs(root: Path, name: str) -> dict[str, Any]:
    """Other computers' jobs for this project, from the last fetched shared state, for the web app: {"jobs": [...],
    "synced_at": when that state was written}. Nothing when this project's jobs aren't shared."""
    root = Path(root)
    if not state_ref.sharing(root, "jobs"):
        return {"jobs": [], "synced_at": 0}
    head = state_ref.fetched(root)
    out = []
    for path in state_ref.files(root, head, JOBS_DIR):
        job_id = path.removeprefix(JOBS_DIR).removesuffix(".json")
        if _TASK_SCRATCH_RE.search(job_id):
            continue
        entry = _remote_entry(root, head, job_id)
        if entry and entry.get("machine") and entry.get("machine") != name:
            out.append(entry)
    return {"jobs": out, "synced_at": state_ref.committed_at(root, head)}


def run_round(root: Path | None, running: set[str] | None = None) -> int:
    from orchestrator import product_sync
    name = product_sync.computer_name()
    results = []
    for path in product_sync.project_roots(root):
        try:
            result = sync_project(path, name=name, running=running)
            results.append(result["outcome"])
            if result["moved"] or result["archived"]:
                print(f"  From another computer: moved {', '.join(result['moved']) or 'none'}; archived or restored "
                      f"{', '.join(result['archived']) or 'none'}", flush=True)
        except Exception as exc:  # offline, no rights: that project waits, the others go on
            results.append(f"error: {exc}")
    failed = [r.removeprefix("error: ") for r in results if r.startswith("error:")]
    if any(r not in ("off", "no remote") for r in results):
        sync_health.record("shared_jobs", not failed, failed[0] if failed else "")
    return CHECK_SECONDS
