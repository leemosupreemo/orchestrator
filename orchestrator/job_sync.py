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

from orchestrator import account, experience_loop, job_files, job_runs, machine_fit, model_outcomes, project_instructions, state_ref, sync_health, workflows

CHECK_SECONDS = 60
JOBS_DIR = "jobs/"
PICTURES_DIR = "job-pictures/"
EVENTS = "job-events.json"
LESSONS = "lessons.json"   # what went wrong in unsuccessful jobs and what was shown to work (experience_loop), merged by problem
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
MAX_PICTURE_BYTES = 10 * 1024 * 1024
MAX_PICTURES_PER_JOB = 8
IGNORED_IN_COMPARISON = ("updated_at", "machine", "active_run")   # change by the minute without saying anything new
_TASK_SCRATCH_RE = re.compile(r"_task_\d+$")
MAX_BRIEF_CHARS = 64_000
# Rich job fields shared through the project's git ref (refs/orchestrator/state) — never Firestore — so taking over a job
# on another computer keeps its original prompt, Living Feature Spec, architect suggestions, question metadata, and context.
EXTRA_JOB_FIELDS = (
    "raw_input", "description", "prompt",
    "clarification_asker", "clarification_asked_at", "clarification_run_id",
    "spec", "risk_assessment", "design_spec",
    "deferred_job_ids", "parent_job_id", "story", "depends_on", "inherited", "output_scope", "approach", "execution_strategy",
    "experience_versions", "experience_iteration", "revision_tasks", "product_hypotheses",
    "build_no_changes", "test_validation", "already_failing_tests", "production_defects", "task_growth", "output_digests",
    "is_orchestrator_improvement", "tag", "scope_accepted", "cruft_accepted",
    # the engineering-quality gate (quality_gate): its baseline, verdict and hold, and the person's acceptances and reasons
    "quality_base", "quality_gate", "quality_hold", "quality_accepted", "quality_justifications",
    "linked_issues", "jira", "linked_logs", "context_files",
    # what a job's outcome is worked out from (job_parts): parts, their evidence, and the person's decisions about them
    "subtask_job_ids", "replaces", "part_key", "outcome_base", "outcome_verification", "review_outcome", "completed_at",
    "required_resources",  # what only the person can provide, and what supplied it
    "waived", "parts_set_aside", "already_built", "unplaced_parts", "merge_confirmed", "intake",
    "delivered_commit",  # what a finished job delivered, for the combined check of its feature (integration_check)
    # related work that isn't part of the job (job_lineage.RELATIONS)
    "discovered_in", "follow_up_to", "supersedes",
    "intake_measures",  # how making it went (intake.measures)
    "scope_check",  # the planner's "no app change" check and the person's answer (intake.planner_scope_gate)
    "continuations", "builder_stopped_because",  # carrying on after a builder ended early (worker_run.MAX_CONTINUATIONS)
    "verification_required", "plan_approval",  # what the architect had to approve, and the approval of the plan as it is (oversight)
    "repairs",  # what Orchestrator already put right by itself, so another computer doesn't try it again (job_repair)
    "replan_stop", "rejected_candidates",  # a re-plan that would change approved requirements: what it needs, and the candidate set aside
    "checkpoints", "architectural_findings", "intent_baseline", "correction_budget", "outcome_verification",  # the architect's checkpoints between parts; the review's re-plan findings
)


PRESENTATION_ONLY_FIELDS = frozenset({
    "experience_versions", "linked_logs", "intake_measures",
})
TRANSIENT_LOCAL_KEYS = frozenset({
    "worker_pid", "worker_host", "waiting_for", "active_run", "moved_to", "moved_at", "controller",
})


def _trim_presentation(value: Any, depth: int = 0) -> Any:
    if isinstance(value, str):
        return value[:16_000]
    if isinstance(value, list):
        return [_trim_presentation(v, depth + 1) for v in value[:50]] if depth < 6 else []
    if isinstance(value, dict):
        return {str(k)[:120]: _trim_presentation(v, depth + 1) for k, v in list(value.items())[:80]} if depth < 6 else {}
    return value if isinstance(value, (int, float, bool)) or value is None else str(value)[:400]


def _trim_extra(value: Any) -> Any:
    """Preserve authoritative execution data without silent truncation; normalize to JSON-safe values."""
    return json.loads(json.dumps(value, default=str))


def _canonical(entry: dict[str, Any]) -> str:
    cleaned = {k: v for k, v in entry.items() if k not in IGNORED_IN_COMPARISON}
    if isinstance(cleaned.get("authoritative_job"), dict):  # the same minute-by-minute fields are noise inside the full record
        cleaned["authoritative_job"] = {k: v for k, v in cleaned["authoritative_job"].items() if k not in IGNORED_IN_COMPARISON}
    return json.dumps(cleaned, sort_keys=True, default=str)


def _rank(entry: dict[str, Any]) -> tuple[int, str]:
    return (account.job_epoch(entry), str(entry.get("updated_at") or ""))


def local_entries(root: Path, name: str, now: float | None = None) -> dict[str, dict[str, Any]]:
    """This computer's jobs as they would be shared: active ones, and those archived in the last 30 days."""
    now = time.time() if now is None else now
    runtime = Path(root) / ".orchestrator"
    jobs = runtime / "jobs"
    paths = sorted(jobs.glob("*.json")) + [p for p in sorted((jobs / "archive").glob("*.json")) if now - p.stat().st_mtime < account.ARCHIVE_WINDOW]
    repo = account.project_repo(Path(root))
    private: bool | None = None   # asked once, and only when a job has something that depends on it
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
        built = {i for i in entry["completed_task_indices"] if 0 <= i < entry["tasks_count"]}
        if entry["status"] == "completed" and len(built) < entry["tasks_count"]:
            # Marked complete before everything was built: any computer can reopen it, so its plan and history travel too.
            unfinished = account._job_entry({**job, "status": "review-needed"}, path.stem, Path(root), repo, None)
            entry.update(tasks=unfinished["tasks"], record=unfinished["record"])
        if isinstance(job.get("verification"), dict) and job["verification"]:
            entry["verification"] = _trim_extra(job["verification"])
        extra = {
            k: (_trim_presentation(job[k]) if k in PRESENTATION_ONLY_FIELDS else _trim_extra(job[k]))
            for k in EXTRA_JOB_FIELDS
            if job.get(k) not in (None, [], {}, "")
        }
        if extra:
            entry["extra"] = extra
        entry["authoritative_job"] = _trim_extra({
            k: v for k, v in job.items()
            if k not in PRESENTATION_ONLY_FIELDS and k not in TRANSIENT_LOCAL_KEYS and not str(k).startswith("_")
        })
        if mine := entry["authoritative_job"].get(project_instructions.JOB_FIELD):
            private = job_files.sendable(Path(root)) if private is None else private
            entry["authoritative_job"][project_instructions.JOB_FIELD] = project_instructions.for_sharing(mine, private)
        if entry["status"] not in ("completed", "archived") and (files := job_files.manifest(Path(root), job)):
            entry["authoritative_job"]["attached_files"] = files  # its uploads, whose contents go beside it (job_files)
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


def _picture_set_folder(rel_parts: tuple[str, ...]) -> tuple[str, ...]:
    folder = rel_parts[:-1]
    if folder and folder[-1] in ("before", "after"):
        folder = folder[:-1]
    return folder


def _local_pictures(root: Path, job_ids: list[str]) -> dict[str, Path]:
    """Newest check-picture set per job (matching `outputPicturesCard`), so every computer can show a job's Pictures card."""
    out_parent = Path(root) / ".orchestrator" / "output"
    if not out_parent.is_dir():
        return {}
    selected: dict[str, Path] = {}
    for job_id in job_ids:
        if _TASK_SCRATCH_RE.search(job_id):
            continue
        dirs = [d for d in [out_parent / job_id, *sorted(out_parent.glob(f"{job_id}_task_*"))] if d.is_dir()]
        found: list[tuple[float, Path, Path, tuple[str, ...]]] = []
        for d in dirs:
            for f in d.rglob("*"):
                try:
                    if not f.is_file() or f.is_symlink() or f.suffix.lower() not in IMAGE_SUFFIXES:
                        continue
                    rel = f.relative_to(d)
                    if not rel.parts or "ux-review" in rel.parts or any(p.startswith(".") or p == ".." for p in rel.parts):
                        continue
                    st = f.stat()
                    if 0 < st.st_size <= MAX_PICTURE_BYTES:
                        found.append((st.st_mtime, f, d, rel.parts))
                except OSError:
                    continue
        if not found:
            continue
        found.sort(key=lambda item: item[0], reverse=True)
        _, _, newest_dir, newest_parts = found[0]
        target_folder = _picture_set_folder(newest_parts)
        same_set = [
            (f, parts)
            for _, f, d, parts in found
            if d == newest_dir and _picture_set_folder(parts) == target_folder
        ][:MAX_PICTURES_PER_JOB]
        for f, parts in same_set:
            shared_key = f"{PICTURES_DIR}{job_id}/{'/'.join(parts)}"
            selected[shared_key] = f
    return selected


def _pictures_to_push(root: Path, head: str | None, job_ids: list[str]) -> dict[str, bytes]:
    there = set(state_ref.files(root, head, PICTURES_DIR))
    out: dict[str, bytes] = {}
    for shared, path in _local_pictures(root, job_ids).items():
        if shared not in there:
            try:
                out[shared] = path.read_bytes()
            except OSError:
                continue
    return out


def _pull_pictures(root: Path, head: str | None) -> list[str]:
    """Copy in shared check pictures this computer doesn't have yet (union; never overwrites local files)."""
    pulled: list[str] = []
    out_parent = Path(root) / ".orchestrator" / "output"
    for shared in state_ref.files(root, head, PICTURES_DIR):
        rest = shared.removeprefix(PICTURES_DIR)
        parts = [p for p in rest.split("/") if p]
        if len(parts) < 2:
            continue
        job_id, rel_parts = parts[0], parts[1:]
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", job_id) or _TASK_SCRATCH_RE.search(job_id):
            continue
        if any(p.startswith(".") or p == ".." for p in rel_parts):
            continue
        if Path(rel_parts[-1]).suffix.lower() not in IMAGE_SUFFIXES:
            continue
        target = out_parent / job_id / Path(*rel_parts)
        if target.exists():
            continue
        content = state_ref.read(root, head, shared)
        if content is None or len(content) == 0 or len(content) > MAX_PICTURE_BYTES:
            continue
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
            pulled.append(shared)
        except OSError:
            continue
    return pulled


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


def _remote_lessons(root: Path, head: str | None) -> list[dict[str, Any]]:
    raw = state_ref.read(root, head, LESSONS)
    try:
        data = json.loads(raw) if raw is not None else {}
    except ValueError:
        return []
    items = data.get("lessons") if isinstance(data, dict) else None
    return [e for e in items if isinstance(e, dict)] if isinstance(items, list) else []


def _lessons_bytes(lessons: list[dict[str, Any]]) -> bytes:
    return json.dumps({"version": experience_loop.LESSON_VERSION, "lessons": lessons}, sort_keys=True).encode("utf-8")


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
            if cur and cur.get("approved") is True and not merged.get("approved"):
                for k in ("approved", "approved_at", "approved_by"):
                    if k in cur:
                        merged[k] = cur[k]
            out[job_id] = merged
        elif cur:
            if cur.get("archived") is True and event.get("archived") is True and event.get("completed") and not cur.get("completed"):
                cur["completed"] = True
            if event.get("approved") is True and (not cur.get("approved") or float(event.get("approved_at") or 0) > float(cur.get("approved_at") or 0)):
                for k in ("approved", "approved_at", "approved_by"):
                    if k in event:
                        cur[k] = event[k]
    return out


def _remote_approvals_file(root: Path) -> Path:
    return Path(root) / ".orchestrator" / "remote-approvals.json"


def pending_approvals(root: Path) -> dict[str, dict[str, Any]]:
    """Remote plan approvals queued locally while their worker machine was offline or elsewhere."""
    try:
        data = json.loads(_remote_approvals_file(root).read_text(encoding="utf-8"))
        return {k: v for k, v in data.items() if isinstance(v, dict)} if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_pending_approvals(root: Path, data: dict[str, dict[str, Any]]) -> None:
    from orchestrator import private_files
    path = _remote_approvals_file(root)
    if not data:
        path.unlink(missing_ok=True)
        return
    private_files.write_json(path, data)


def record_approval(root: Path, job_id: str, *, by: str = "person", at: float | None = None,
                    push: bool = True) -> dict[str, Any]:
    """Queue an approval for a job owned by another machine so it dispatches when that machine syncs."""
    root = Path(root)
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", job_id or ""):
        raise ValueError("Invalid job id")
    ts = time.time() if at is None else float(at)
    event = {"approved": True, "approved_at": ts, "approved_by": by, "at": ts}
    queued = pending_approvals(root)
    queued[job_id] = event
    _save_pending_approvals(root, queued)
    pushed = False
    if push and state_ref.sharing(root, "jobs") and state_ref.remote_url(root):
        from orchestrator import product_sync
        name = product_sync.computer_name()
        for _ in range(3):
            head = state_ref.fetch(root)
            events = _merged_events({job_id: event}, _remote_events(root, head))
            sha = state_ref.commit(root, head, {EVENTS: json.dumps(events, sort_keys=True).encode("utf-8")}, "Approve", name)
            if state_ref.push(root, sha):
                pushed = True
                break
    return {"ok": True, "job_id": job_id, "queued": True, "pushed": pushed, "approved_at": ts}


def apply_job_approvals(events: Any, roots: list[Path] | None = None, running: set[str] | None = None,
                        *, dispatch: bool = True) -> list[str]:
    """Apply remote plan approvals from `job-events.json` to local planned jobs and dispatch them."""
    if not isinstance(events, dict) or not events:
        return []
    if roots is None:
        from orchestrator.web.server import load_recent_projects
        roots = [Path(p["root"]).expanduser() for p in load_recent_projects().get("projects", []) if p.get("root")]
    approved: list[str] = []
    for job_id, event in events.items():
        if not isinstance(event, dict) or event.get("approved") is not True:
            continue
        if not isinstance(job_id, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", job_id):
            continue
        if running and job_id in running:
            continue
        for root in roots:
            job_path = Path(root) / ".orchestrator" / "jobs" / f"{job_id}.json"
            if not job_path.is_file():
                continue
            try:
                job = json.loads(job_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(job, dict) or job.get("moved_to") or job.get("approved") or job.get("status") != "planned":
                continue
            if job.get("human_clarification_question"):
                continue
            if dispatch:
                from orchestrator.scripts import job_actions
                if job_actions.approve(job_path) == 0:
                    approved.append(job_id)
            else:
                from orchestrator import oversight
                from datetime import datetime
                job["approved"] = True
                oversight.approve(job, str(event.get("approved_by") or "person"), root, datetime.now().isoformat())
                job_path.write_text(json.dumps(job, indent=2), encoding="utf-8")
                approved.append(job_id)
            queued = pending_approvals(root)
            if job_id in queued:
                queued.pop(job_id, None)
                _save_pending_approvals(root, queued)
    return approved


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
        _pull_pictures(root, head)
        remote_events = _remote_events(root, head)
        events = _merged_events(_merged_events(_repo_archive_events(root), pending_approvals(root)), remote_events)
        for job_id, ev in events.items():
            if ev.get("archived") is True and not ev.get("completed"):
                theirs = _remote_entry(root, head, job_id)
                if theirs and theirs.get("status") == "completed":
                    ev["completed"] = True
        archived += apply_job_archives(events, roots=[root], running=running or set())
        apply_job_approvals(events, roots=[root], running=running or set())
        mine = local_entries(root, name)
        changes: dict[str, bytes | None] = {}
        moves: dict[str, dict[str, Any]] = {}
        theirs_lessons = _remote_lessons(root, head)   # lessons learned here and elsewhere are merged by problem, never overwritten
        merged_lessons = experience_loop.sync_lessons(root, theirs_lessons)
        if merged_lessons and _lessons_bytes(merged_lessons) != _lessons_bytes(experience_loop.merge_lessons(theirs_lessons)):
            changes[LESSONS] = _lessons_bytes(merged_lessons)
        if (saved := workflows.sync(root, state_ref.read(root, head, workflows.FILE))) is not None:
            changes[workflows.FILE] = saved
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
            elif (
                theirs.get("machine") not in ("", name)
                and entry.get("moved_to") != theirs.get("machine")
                and (
                    account.job_epoch(theirs) > account.job_epoch(entry)
                    or (
                        _rank(theirs) > _rank(entry)
                        and _canonical(theirs) != _canonical(entry)
                        and not theirs.get("moved_to")
                        and theirs.get("status") != "archived"
                        and not (events.get(job_id) or {}).get("archived")
                        and (root / ".orchestrator" / "jobs" / f"{job_id}.json").is_file()
                    )
                )
            ):
                moves[job_id] = {"to": theirs["machine"], "epoch": account.job_epoch(theirs)}
        files = [e["authoritative_job"].get("attached_files") or {} for e in mine.values()]
        if any(files):
            changes.update(job_files.to_share(root, set(state_ref.files(root, head, job_files.FILES_DIR)), files))
        for job_id in mine:  # what a job continued here was given elsewhere, and arrived since
            job_files.bring(root, mine[job_id]["authoritative_job"], head)
        for pic_key, pic_bytes in _pictures_to_push(root, head, list(mine)).items():
            changes[pic_key] = pic_bytes
        changes.update(machine_fit.to_share(root, head))  # what this computer has for the project, for placing its jobs
        if events != remote_events:
            changes[EVENTS] = json.dumps(events, sort_keys=True).encode("utf-8")
        if moves:
            moved += apply_moved_jobs(moves, roots=[root])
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
    events = _remote_events(root, head)
    out = []
    for path in state_ref.files(root, head, JOBS_DIR):
        job_id = path.removeprefix(JOBS_DIR).removesuffix(".json")
        if _TASK_SCRATCH_RE.search(job_id):
            continue
        entry = _remote_entry(root, head, job_id)
        if entry and entry.get("machine") and entry.get("machine") != name:
            ev = events.get(job_id) or {}
            is_archived = ev.get("archived") is True or entry.get("status") == "archived"
            if ev.get("archived") is True and ev.get("completed") and entry.get("status") != "completed":
                entry = {
                    **entry,
                    "status": "completed",
                    "state": {"group": "done", "tone": "done", "label": "Completed", "reason": "Finished.", "next": None},
                }
            if is_archived:
                entry = {**entry, "archived": True}
            out.append(entry)
    return {"jobs": out, "synced_at": state_ref.committed_at(root, head)}


def shared_job_record(root: Path, job_id: str) -> dict[str, Any] | None:
    """Reconstruct a read-only job record from `refs/orchestrator/fetched-state` when a synced job isn't stored locally."""
    root = Path(root)
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", job_id or "") or _TASK_SCRATCH_RE.search(job_id):
        return None
    if not state_ref.sharing(root, "jobs"):
        return None
    head = state_ref.fetched(root)
    entry = _remote_entry(root, head, job_id)
    if not entry:
        return None
    events = _remote_events(root, head)
    ev = events.get(job_id) or {}
    status = str(entry.get("status") or "planned")
    if ev.get("archived") is True:
        status = "completed" if (ev.get("completed") or status == "completed") else "archived"
    tasks = entry.get("tasks") if isinstance(entry.get("tasks"), list) else []
    extra = entry.get("extra") if isinstance(entry.get("extra"), dict) else {}
    record = entry.get("record") if isinstance(entry.get("record"), dict) else {}
    auth_job = entry.get("authoritative_job") if isinstance(entry.get("authoritative_job"), dict) else None
    if auth_job is not None:
        doc = {
            **extra,
            **auth_job,
            "job_id": job_id,
            "status": status,
        }
    else:
        doc = {
            **record,
            **extra,
            "job_id": job_id,
            "title": str(entry.get("title") or job_id),
            "type": entry.get("type") or record.get("type") or "feature",
            "status": status,
            "branch": entry.get("branch"),
            "base_branch": entry.get("base_branch") or "main",
            "issue_number": entry.get("issue_number"),
            "pr_number": entry.get("pr_number"),
            "updated_at": entry.get("updated_at"),
            "created_at": entry.get("created_at"),
            "completed_task_indices": entry.get("completed_task_indices") or [],
            "plan": {
                **(record.get("plan") if isinstance(record.get("plan"), dict) else {}),
                "summary": entry.get("summary") or (record.get("plan") or {}).get("summary") or "",
                "tasks": tasks,
            },
        }
    if isinstance(entry.get("verification"), dict):
        doc["verification"] = entry["verification"]
    if entry.get("brief_md"):
        doc["_shared_brief"] = str(entry["brief_md"])
    if isinstance(entry.get("runs"), list) and entry["runs"]:
        doc["_shared_runs"] = entry["runs"]
        doc["_shared_machine"] = str(entry.get("machine") or "")
    doc["_shared_origin"] = {"machine": str(entry.get("machine") or ""), "synced_at": state_ref.committed_at(root, head),
                             "archived": ev.get("archived") is True or status == "archived",
                             "controlled_by": entry.get("controlled_by")}  # the run that was working on it when it was shared
    return doc


def run_round(root: Path | None, running: set[str] | None = None) -> int:
    from orchestrator import product_sync
    name = product_sync.computer_name()
    results = []
    project_results = {}
    for path in product_sync.project_roots(root):
        try:
            result = sync_project(path, name=name, running=running)
            results.append(result["outcome"])
            project_results[str(path)] = result["outcome"]
            if result["moved"] or result["archived"]:
                print(f"  From another computer: moved {', '.join(result['moved']) or 'none'}; archived or restored "
                      f"{', '.join(result['archived']) or 'none'}", flush=True)
        except Exception as exc:  # offline, no rights: that project waits, the others go on
            results.append(f"error: {exc}")
            project_results[str(path)] = results[-1]
    sync_health.record_projects("shared_jobs", project_results)
    failed = [r.removeprefix("error: ") for r in results if r.startswith("error:")]
    if any(r not in ("off", "no remote") for r in results):
        sync_health.record("shared_jobs", not failed, failed[0] if failed else "")
    return CHECK_SECONDS
