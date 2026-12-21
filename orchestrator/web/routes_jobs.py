"""Job listing, detail, lifecycle, parts, settings, references, chat, and export API routes."""
from __future__ import annotations

from datetime import datetime
from http import HTTPStatus
import io
import mimetypes
from pathlib import Path
import re
import socket
import subprocess
import time
from typing import Any
import zipfile


def _shared_jobs_get(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    if getattr(handler.server, "_state_sync_running", False) and time.time() - getattr(handler.server, "_last_state_sync_at", 0.0) > 10.0:
        handler.server.wake_state_sync()
    handler._json(srv.job_sync.shared_jobs(root, srv.product_sync.computer_name()))


def _job_image_get(handler: Any, srv: Any, root: Path, query: dict[str, list[str]]) -> None:
    target = srv.job_image(root, (query.get("path") or [""])[0])
    if not target:
        handler._error(HTTPStatus.NOT_FOUND, "Image not found")
        return
    if (query.get("size") or [""])[0] == "preview":
        target = srv.job_image_preview(target)
    handler._send(HTTPStatus.OK, target.read_bytes(), mimetypes.guess_type(target.name)[0] or "image/png", {})


def _jobs_list(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    running = handler.server.sessions.running_job_ids()
    jobs = srv.list_jobs(root)
    jobs += srv.open_parent_jobs(root, jobs)
    for job in jobs:
        job["active_run"] = job["id"] in running
    handler._json({"jobs": jobs})


def _jobs_archived(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._json({"archived": srv.archived_jobs(root)})


def _jobs_split_bugs(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    text = srv._text(handler._body(), "text", required=True, limit=20_000)
    try:
        titles = [
            j["title"] for j in srv.list_jobs(root)
            if str(j.get("type") or "").startswith("bug") and j["state"]["group"] != "done"
        ]
    except Exception:
        titles = []
    request = srv.bug_split.prompt(text, titles)

    def work() -> dict[str, Any]:
        try:
            return srv.bug_split.parse(handler._model_call(root, request, timeout=150))
        except srv.bug_split.BugSplitError:
            try:
                return srv.bug_split.parse(handler._model_call(root, request + srv.bug_split.REMINDER, timeout=150))
            except srv.bug_split.BugSplitError as exc:
                raise srv.UIError(str(exc), HTTPStatus.BAD_GATEWAY)

    handler._json({"task": handler.server.tasks.start(work)}, HTTPStatus.ACCEPTED)


def _jobs_yolo_all(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    on = handler._body().get("on", True)
    if not isinstance(on, bool):
        raise srv.UIError("on must be true or false.")
    handler._json(handler._yolo_all(root) if on else handler._yolo_all_off(root))


def _jobs_archive(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    ids = handler._body().get("ids")
    if not isinstance(ids, list) or not ids or not all(isinstance(i, str) for i in ids) or len(ids) > 500:
        raise srv.UIError("Choose the jobs to archive")
    archived = srv.archive_jobs(root, ids, set(handler.server.sessions.running_job_ids()))
    srv._sync_snapshot_async(root)
    handler.server.wake_state_sync()
    handler._json({"archived": archived})


def _jobs_archive_remote(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    body = handler._body()
    ids = body.get("ids")
    valid = (
        isinstance(ids, list) and bool(ids) and len(ids) <= 100
        and all(isinstance(i, str) and re.fullmatch(r"[A-Za-z0-9._-]{1,120}", i) for i in ids)
    )
    if not valid:
        raise srv.UIError("Choose the jobs to archive")
    if srv.account.load_machine() is None:
        raise srv.UIError("Sign this computer in to your account to archive a job that lives on another computer.")
    srv.account.record_remote_archives(root, ids, archived=body.get("archived") is not False)
    srv._sync_snapshot_async(root)
    handler._json({"archived": ids})


def _jobs_import_remote(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("continue a job from another computer")
    result = srv.import_remote_job(root, handler._body())
    job_path = srv.resolve_job_path(root, result["id"])
    job = srv.read_json_file(job_path)
    backup = job.get("wip_backup") if isinstance(job.get("wip_backup"), dict) else {}
    local_machine = (srv.account.load_machine() or {}).get("name") or socket.gethostname()
    commit = backup.get("commit")
    already_restored = (job.get("wip_restored") or {}).get("commit") == commit
    if commit and backup.get("machine") == local_machine and not already_restored:
        srv.update_job_file(job_path, lambda current: {
            **current, "wip_restored": {"commit": commit, "at": time.time(), "machine": local_machine},
        })
    elif commit and not already_restored and result["id"] not in handler.server.sessions.running_job_ids():
        repo = Path(job["worktree"]) if job.get("worktree") and Path(job["worktree"]).is_dir() else root
        try:
            result["restored_files"] = srv.wip_backup.restore(repo, result["id"], job)
            restored = {"commit": commit, "at": time.time()}
            srv.update_job_file(job_path, lambda current: {**current, "wip_restored": restored})
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            result["restore_note"] = str(exc)
    srv._sync_snapshot_async(root)
    handler.server.wake_state_sync()
    handler._json(result)


def _job_detail_get(handler: Any, srv: Any, root: Path, parts: list[str]) -> None:
    runs = handler._sessions_view(job_id=parts[1])
    live_run = next(
        (
            r for r in runs
            if r.get("running")
            and not r.get("waiting")
            and r.get("action") not in srv.SIDE_RUN_ACTIONS
            and r.get("action") not in srv.NON_AI_SESSION_ACTIONS
        ),
        None,
    )
    detail = srv.job_detail(root, parts[1], live_run=live_run)
    detail["runs"] = runs
    detail.update(handler._job_runs_view(root, parts[1], detail["runs"], detail["job"]))
    if live_run and detail.get("job", {}).get("status") in srv.LIVE_RUN_OVERRIDES_STATUS | {"debugging"}:
        detail["summary"]["state"] = srv.job_state(detail["job"], root, active_run=live_run)
        detail["problem"] = None
    handler._json(detail)


def _job_delete(handler: Any, srv: Any, root: Path, method: str, job_id: str) -> None:
    if job_id in handler.server.sessions.running_job_ids():
        raise srv.UIError("This job is running right now. Stop it before deleting.", HTTPStatus.CONFLICT)
    body = handler._body() if (method == "POST" or handler.headers.get("Content-Length")) else {}
    revert = bool(body.get("revert", False))
    srv.delete_job(root, job_id, revert=revert)
    handler._json({"ok": True, "deleted": job_id, "reverted": revert})


def _job_outcome_post(handler: Any, srv: Any, root: Path, job_id: str) -> None:
    from orchestrator import job_lineage, job_parts
    if job_id in handler.server.sessions.running_job_ids():
        raise srv.UIError("This job is running right now. Decide once it stops.", HTTPStatus.CONFLICT)
    body = handler._body()
    op, target, reason = str(body.get("op") or ""), str(body.get("target") or ""), str(body.get("reason") or "")
    path = srv.resolve_job_path(root, job_id)

    def _apply_outcome(job: dict[str, Any]) -> dict[str, Any]:
        if op == "waive":
            job_parts.waive(job, target, reason, undo=bool(body.get("undo")))
        elif op == "set_aside":
            if target not in job_parts.part_ids(job):
                raise ValueError("That isn't one of this job's parts.")
            job_parts.set_aside(job, target, reason, undo=bool(body.get("undo")))
        elif op == "unplaced":
            job_parts.decide_unplaced(job, int(target or -1), str(body.get("decision") or ""), reason)
        elif op == "checkpoint":
            from orchestrator import oversight
            oversight.resolve_checkpoint(job, reason, datetime.now().isoformat(timespec="seconds"))
        elif op == "confirm_merged":
            part = job_lineage.finder(srv.runtime_dir(root))(target)
            if not part or target not in job_parts.part_ids(job):
                raise ValueError("That isn't one of this job's parts.")
            part_path = srv.resolve_job_path(root, str(part.get("job_id")), include_archived=True)
            srv.update_job_file(part_path, lambda cur: {**cur, "merge_confirmed": {"at": time.time()}})
            if (job.get("outcome_verification") or {}).get("result") == "waiting":
                job.pop("outcome_verification", None)
        else:
            raise ValueError("Unknown decision.")
        return job

    try:
        srv.update_job_file(path, _apply_outcome)
    except ValueError as exc:
        raise srv.UIError(str(exc))
    handler._audit("outcome_decision", job=job_id, op=op, target=target)
    handler._json({"ok": True})


def _job_scope_answer_post(handler: Any, srv: Any, root: Path, job_id: str) -> None:
    if job_id in handler.server.sessions.running_job_ids():
        raise srv.UIError("This job is running right now. Answer once it stops.", HTTPStatus.CONFLICT)
    path = srv.resolve_job_path(root, job_id)
    out = srv.answer_scope(path, str(handler._body().get("scope") or ""))
    if out.get("launch"):
        action, params = out.pop("launch")
        session = handler._launch_run(action, params, root)
        if action == "new_job":
            handler._watch_for_created_job(session, root, params.get("_linked"), params.get("_attachments"), fields=params.get("_fields"))
        out["run"] = session.summary()
    if out.pop("archive", False):  # after its replacement started, so the `supersedes` link found it here
        srv.archive_jobs(root, [job_id], set(handler.server.sessions.running_job_ids()))
    handler._audit("scope_answered", job=job_id, scope=out["scope"])
    handler._json(out)


def _job_parts_post(handler: Any, srv: Any, root: Path, job_id: str) -> None:
    from orchestrator import job_parts, living_spec
    if job_id in handler.server.sessions.running_job_ids():
        raise srv.UIError("This job is running right now. Add the part once it stops.", HTTPStatus.CONFLICT)
    summary = str(handler._body().get("summary") or "").strip()[:20_000]
    if not summary:
        raise srv.UIError("Say what the part should do.")
    path = srv.resolve_job_path(root, job_id)
    title = summary.splitlines()[0].strip()[:80] or "New part"
    part_id = ""

    def add_part(job: dict[str, Any]) -> None:
        nonlocal part_id
        if why := living_spec.part_refusal(srv.runtime_dir(root), job):
            raise srv.UIError(why, HTTPStatus.CONFLICT)
        part_id = living_spec.add_required_part(srv.runtime_dir(root), job, title, summary)

    job = srv.update_job_file(path, add_part)
    handler._audit("required_part_added", job=job_id, part=part_id)
    handler._json({"part": part_id, "number": job_parts.numbers(job).get(part_id)}, HTTPStatus.CREATED)


def _job_moved_post(handler: Any, srv: Any, root: Path, job_id: str) -> None:
    handler._require_owner("mark a job as continued on another computer")
    moved_now = srv.mark_job_moved(root, job_id, str(handler._body().get("machine") or ""))
    if moved_now:
        srv._sync_snapshot_async(root)
        handler.server.wake_state_sync()
    handler._json({"moved": moved_now})


def _job_yolo_post(handler: Any, srv: Any, root: Path, job_id: str) -> None:
    handler._require_owner("change YOLO mode for a job")
    on = handler._body().get("on")
    if not isinstance(on, bool):
        raise srv.UIError("on must be true or false.")
    job_path = srv.resolve_job_path(root, job_id)
    record = srv.update_job_file(job_path, lambda cur: {**cur, "yolo": on, "is_yolo": on} if cur else cur)
    handler._audit("job_yolo_changed", job=job_id, on=on)
    handler._json({"id": job_id, "yolo": srv._is_yolo(record)})


def _job_scope_post(handler: Any, srv: Any, root: Path, job_id: str) -> None:
    job_path = srv.resolve_job_path(root, job_id)
    body = handler._body()
    op = srv._choice(body, "op", ["accept", "reset", "adopt"])

    def edit_scope(job: dict[str, Any]) -> None:
        if op == "accept":
            raw = body.get("paths")
            if not isinstance(raw, list) or not raw or len(raw) > 200:
                raise srv.UIError("Choose the files to accept")
            job["scope_accepted"] = sorted(set(job.get("scope_accepted") or []) | {str(p)[:300] for p in raw})
        elif op == "adopt":
            raw = body.get("paths")
            if not isinstance(raw, list) or len(raw) > 200:
                raise srv.UIError("Choose the files to adopt")
            if not isinstance(job.get("plan"), dict):
                job["plan"] = {}
            existing = set(job["plan"].get("likely_files") or [])
            job["plan"]["likely_files"] = sorted(existing | {str(p)[:300] for p in raw if str(p).strip()})
        else:
            job.pop("scope_accepted", None)

    job = srv.update_job_file(job_path, edit_scope)
    handler._json({"ok": True, "scope": srv.job_scope(root, job, job_id=job_path.stem)})


def _job_cruft_post(handler: Any, srv: Any, root: Path, job_id: str) -> None:
    job_path = srv.resolve_job_path(root, job_id)
    body = handler._body()

    def edit_cruft(job: dict[str, Any]) -> None:
        if srv._choice(body, "op", ["accept", "reset"]) == "accept":
            raw = body.get("ids")
            if not isinstance(raw, list) or not raw or len(raw) > 200:
                raise srv.UIError("Choose the findings to accept")
            job["cruft_accepted"] = sorted(set(job.get("cruft_accepted") or []) | {str(i)[:400] for i in raw})
        else:
            job.pop("cruft_accepted", None)

    job = srv.update_job_file(job_path, edit_cruft)
    handler._json({"ok": True, "cruft": srv.job_cruft(root, job)})


def _job_quality_post(handler: Any, srv: Any, root: Path, job_id: str) -> None:
    handler._require_owner("accept engineering quality findings")
    job_path = srv.resolve_job_path(root, job_id)
    body = handler._body()

    def decide_quality(job: dict[str, Any]) -> None:
        if srv._choice(body, "op", ["accept", "reset"]) == "accept":
            raw = body.get("ids")
            if not isinstance(raw, list) or not raw or len(raw) > 200:
                raise srv.UIError("Choose the findings to accept")
            reason = srv._text(body, "reason", required=True, limit=2000)
            now = datetime.now().isoformat(timespec="seconds")
            if not srv.quality_gate.accept(job, reason, now, [str(i) for i in raw], root=root):
                raise srv.UIError("Run the quality gate again before accepting findings.")
        else:
            srv.quality_gate.reset_approval(root, job)

    job = srv.update_job_file(job_path, decide_quality)
    handler._json({"ok": True, "quality_accepted": job.get("quality_accepted") or []})


def _job_restore_wip_post(handler: Any, srv: Any, root: Path, job_id: str) -> None:
    handler._require_owner("bring back a job's unfinished work")
    if job_id in handler.server.sessions.running_job_ids():
        raise srv.UIError("This job has a run going. Wait for it to finish.", HTTPStatus.CONFLICT)
    job_path = srv.resolve_job_path(root, job_id)
    job = srv.read_json_file(job_path)
    if job.get("moved_to"):
        raise srv.UIError(f"This job continues on {job['moved_to']}. Continue it here first.")
    overwrite = bool(handler._body().get("overwrite"))
    repo = Path(job["worktree"]) if job.get("worktree") and Path(job["worktree"]).is_dir() else root
    try:
        files = srv.wip_backup.restore(repo, job_id, job, overwrite=overwrite)
    except srv.wip_backup.WipConflictError as exc:
        handler._json({"error": str(exc), "conflicts": exc.files}, HTTPStatus.CONFLICT)
        return
    except RuntimeError as exc:
        raise srv.UIError(str(exc))
    restored = {"commit": (job.get("wip_backup") or {}).get("commit"), "at": time.time()}
    srv.update_job_file(job_path, lambda current: {**current, "wip_restored": restored})
    srv._sync_snapshot_async(root)
    handler.server.wake_state_sync()
    handler._json({"ok": True, "files": files})


def _job_plan_tasks_post(handler: Any, srv: Any, root: Path, job_id: str) -> None:
    job_path = srv.resolve_job_path(root, job_id)
    if job_id in handler.server.sessions.running_job_ids():
        raise srv.UIError("A worker is running this job. Pause it before changing its plan.", HTTPStatus.CONFLICT)
    body = handler._body()
    op = srv._choice(body, "op", ["edit", "remove", "move", "drop_request"])

    def edit_plan(job: dict[str, Any]) -> None:
        try:
            if op == "edit":
                srv.plan_edit.edit(job, body.get("index"), body)
            elif op == "drop_request":
                job.pop("task_request", None)
            elif op == "remove":
                srv.plan_edit.remove(job, body.get("index"))
            else:
                srv.plan_edit.move(job, body.get("index"), str(body.get("direction") or ""))
        except srv.plan_edit.PlanEditError as exc:
            raise srv.UIError(str(exc))

    job = srv.update_job_file(job_path, edit_plan)
    handler._json({"ok": True, "tasks": job["plan"]["tasks"], "completed": job.get("completed_task_indices", [])})


def _infer_job_issue_number(job: dict[str, Any], job_id: str) -> Any:
    if job.get("issue_number"):
        return job["issue_number"]
    m = re.search(r"issue-(\d+)", str(job.get("branch") or ""))
    if m:
        return int(m.group(1))
    m2 = re.search(r"-(\d+)$", job_id)
    return int(m2.group(1)) if m2 else job_id


def _job_plan_cases_post(handler: Any, srv: Any, root: Path, job_id: str) -> None:
    job_path = srv.resolve_job_path(root, job_id)
    if job_id in handler.server.sessions.running_job_ids():
        raise srv.UIError("A worker is running this job. Pause it before changing its test cases.", HTTPStatus.CONFLICT)
    body = handler._body()
    op = srv._choice(body, "op", ["add", "edit", "remove"])

    def edit_cases(job: dict[str, Any]) -> None:
        issue_num = _infer_job_issue_number(job, job_id)
        try:
            if op == "add":
                srv.plan_edit.add_case(job, body, issue_number=issue_num)
                srv.test_case_lib.sync_job_cases(root, job)
            elif op == "edit":
                srv.plan_edit.edit_case(job, str(body.get("id") or ""), body)
                srv.test_case_lib.sync_job_cases(root, job)
            else:
                removed = srv.plan_edit.remove_case(job, str(body.get("id") or ""))
                if removed and removed.get("id"):
                    srv.test_case_lib.delete_library_case(root, str(removed["id"]))
        except srv.plan_edit.PlanEditError as exc:
            raise srv.UIError(str(exc))

    job = srv.update_job_file(job_path, edit_cases)
    due = {c["id"] for c in srv.test_case_lib.due_cases(job)}
    handler._json({"ok": True, "test_cases": srv.test_case_view(root, srv.test_case_lib.job_cases(job), due)})


def _job_brief_route(handler: Any, srv: Any, root: Path, method: str, job_id: str, query: dict[str, list[str]]) -> None:
    if method == "GET":
        job_path, job = srv._load_job_for_read(root, job_id)
    else:
        job_path = srv.resolve_job_path(root, job_id)
        job = srv.read_json_file(job_path)
    out_dir = srv.runtime_dir(root) / "output" / job_id
    brief_file = out_dir / "brief.md"
    if method == "POST":
        if job_id in handler.server.sessions.running_job_ids():
            raise srv.UIError("A worker is running this job. Pause it before editing its brief.", HTTPStatus.CONFLICT)
        text = handler._body().get("text")
        if not isinstance(text, str) or not text.strip():
            raise srv.UIError("Brief text cannot be empty.")
        out_dir.mkdir(parents=True, exist_ok=True)
        brief_file.write_text(text, encoding="utf-8")
        srv.update_job_file(job_path, lambda cur: {**cur, "updated_at": datetime.now().isoformat()})
        handler.server.wake_state_sync()
    else:
        full = query.get("full") == ["1"] and brief_file.is_file()
        text = brief_file.read_text(encoding="utf-8", errors="replace") if full else srv.read_limited(brief_file)
        if text is None:
            text = str(job.get("_shared_brief") or "") or srv.generate_job_brief(job)
    try:
        rel_path = str(brief_file.relative_to(root))
    except ValueError:
        rel_path = f".orchestrator/output/{job_id}/brief.md"
    try:
        runtime_path = str(brief_file.relative_to(srv.runtime_dir(root)))
    except ValueError:
        runtime_path = f"output/{job_id}/brief.md"
    handler._json({"ok": True, "text": text, "path": rel_path, "runtime_path": runtime_path})


def _job_revert_task_post(handler: Any, srv: Any, root: Path, job_id: str) -> None:
    job_path = srv.resolve_job_path(root, job_id)
    if job_id in handler.server.sessions.running_job_ids():
        raise srv.UIError("A worker is running this job. Pause it first.", HTTPStatus.CONFLICT)
    index = handler._body().get("index")
    if not isinstance(index, int) or isinstance(index, bool):
        raise srv.UIError("Which task?")
    commit = ""

    def revert_task(job: dict[str, Any]) -> None:
        nonlocal commit
        try:
            commit = srv.task_revert.revert_latest(root, job, index)
        except srv.task_revert.RevertError as exc:
            raise srv.UIError(str(exc), HTTPStatus.CONFLICT)
        job["updated_at"] = datetime.now().isoformat()

    job = srv.update_job_file(job_path, revert_task)
    handler._json({"ok": True, "commit": commit, "completed": job.get("completed_task_indices", [])})


def _job_experience_post(handler: Any, srv: Any, root: Path, job_id: str) -> None:
    job_path = srv.resolve_job_path(root, job_id)
    if job_id in handler.server.sessions.running_job_ids():
        raise srv.UIError("A worker is running this job. Pause it first.", HTTPStatus.CONFLICT)
    feedback = srv._text(handler._body(), "feedback", required=True, limit=10_000)
    outcome: dict[str, Any] = {}

    def apply_feedback(job: dict[str, Any]) -> None:
        nonlocal outcome
        outcome = srv.experience_loop.apply_experience_feedback(job, feedback, root=root, runtime_dir=srv.runtime_dir(root))
        job["updated_at"] = datetime.now().isoformat()

    job = srv.update_job_file(job_path, apply_feedback)
    try:
        out_dir = srv.runtime_dir(root) / "output" / str(job.get("job_id") or job_path.stem)
        out_dir.mkdir(parents=True, exist_ok=True)
        srv.write_json_file(out_dir / "spec.json", job.get("spec") or {})
        (out_dir / "spec.md").write_text(
            srv.living_spec.to_markdown(job.get("spec") or {}, job.get("risk_assessment") or {}),
            encoding="utf-8",
        )
    except Exception:
        pass
    handler._json({
        "ok": True,
        "outcome": {k: v for k, v in outcome.items() if k != "entry"},
        "experience": srv.experience_loop.experience_summary(job),
    })


def _job_settings_get(handler: Any, srv: Any, root: Path, job_id: str) -> None:
    job = srv.read_json_file(srv.resolve_job_path(root, job_id))
    handler._json({
        "feature": job.get("feature") or "",
        "planner": job.get("planner") or "",
        "builder": job.get("builder") or "",
        "reviewer": job.get("reviewer") or "",
        "free_only": srv.project_free_only(root) or srv.only_free_models(job.get("allowed_models")),
        "yolo": srv._is_yolo(job),
        "computers": srv.machine_fit.choices(job, root),
    })


def _job_settings_post(handler: Any, srv: Any, root: Path, job_id: str) -> None:
    handler._require_owner("change a job's settings")
    job_path = srv.resolve_job_path(root, job_id)
    if job_id in handler.server.sessions.running_job_ids():
        raise srv.UIError("This job is running. Change its settings when the run finishes.", HTTPStatus.CONFLICT)
    body = handler._body()
    job = srv.update_job_file(job_path, lambda current: srv.apply_job_settings(root, current, body))
    handler._audit("job_settings_changed", job=job_id, changed=sorted(body))
    handler._json({"ok": True, "feature": job.get("feature"), "computers": srv.machine_fit.choices(job, root)})


def _job_diff_get(handler: Any, srv: Any, root: Path, job_id: str, query: dict[str, list[str]]) -> None:
    job = srv.read_json_file(srv.resolve_job_path(root, job_id, include_archived=True))
    if (query.get("full") or [""])[0] in ("1", "true"):
        handler._json(srv.job_full_diff(root, job, job_id))
    else:
        handler._json(srv.job_file_diff(root, job, (query.get("path") or [""])[0]))


def _job_startup_check(handler: Any, srv: Any, root: Path, job_id: str) -> None:
    handler._require_owner("refresh this job's startup checks")
    job = srv.read_json_file(srv.resolve_job_path(root, job_id))
    handler._json({"blockers": srv.job_blockers(root, job, refresh=True)})


def _job_check_requirement(handler: Any, _srv: Any, root: Path, job_id: str) -> None:
    handler._require_owner("check what a job needs")
    handler._json(handler._check_requirement(root, job_id))


def _job_runs_get(handler: Any, srv: Any, root: Path, job_id: str) -> None:
    _, job = srv._load_job_for_read(root, job_id)
    handler._json({
        "job": {"id": job_id, "title": job.get("title") or job_id, "status": job.get("status")},
        **handler._job_runs_view(root, job_id, handler._sessions_view(job_id=job_id), job),
    })


def _job_models_post(handler: Any, srv: Any, root: Path, job_id: str) -> None:
    handler._require_owner("change a job's AI models")
    body = handler._body()
    job = srv.update_job_file(srv.resolve_job_path(root, job_id), lambda current: srv.apply_job_models(root, current, body))
    handler._json({
        "ok": True,
        "planner": job.get("planner"),
        "builder": job.get("builder"),
        "reviewer": job.get("reviewer"),
        "allowed_models": job.get("allowed_models"),
        "free_only": srv.only_free_models(job.get("allowed_models")),
    })


def _job_chat_post(handler: Any, srv: Any, root: Path, job_id: str) -> None:
    job_path = srv.resolve_job_path(root, job_id)
    chat_job = srv.read_json_file(job_path)
    allow = srv.free_models_allowed(root, chat_job)
    if allow == []:
        raise srv.UIError("This job uses free AI only, and no free model is ready on this computer.")

    def llm(prompt: str, model: str) -> str:
        return handler._model_call(root, prompt, model, allow=allow)

    try:
        thread = srv.job_chat.ask(
            job_path, str(handler._body().get("message") or ""),
            llm, root, srv.read_json_file, srv.update_job_file,
        )
    except srv.job_chat.ChatError as exc:
        raise srv.UIError(str(exc))
    handler._json({"ok": True, "conversation": thread})


def _job_publish_post(handler: Any, srv: Any, root: Path, job_id: str) -> None:
    handler._body()
    job_file = srv.resolve_job_path(root, job_id)
    state = srv.git_state(root)
    key = (str(root), job_id)
    with handler.server._repository_lock:
        if job_id in handler.server.sessions.running_job_ids() or key in handler.server._publishing_jobs:
            raise srv.UIError("This job is busy. Wait for it to finish before publishing.", HTTPStatus.CONFLICT)
        handler.server._publishing_jobs.add(key)

    def publish() -> dict[str, Any]:
        try:
            return srv.repository_health.republish(
                root, srv.runtime_dir(root), state["origin"], state["mode"], job_file, state["base_branch"],
            )
        except srv.repository_health.RepositoryError as error:
            raise srv.UIError(str(error))
        finally:
            with handler.server._repository_lock:
                handler.server._publishing_jobs.discard(key)

    try:
        task = handler.server.tasks.start(publish)
    except Exception:
        with handler.server._repository_lock:
            handler.server._publishing_jobs.discard(key)
        raise
    handler._json({"task": task}, HTTPStatus.ACCEPTED)
    handler._audit("job_publish_retried", job=job_id)


def _job_export_zip_get(handler: Any, srv: Any, root: Path, job_id: str) -> None:
    try:
        job_path = srv.resolve_job_path(root, job_id, include_archived=True)
    except srv.UIError:
        handler._error(HTTPStatus.NOT_FOUND, "Job not found")
        return
    if not job_path.is_file():
        handler._error(HTTPStatus.NOT_FOUND, "Job not found")
        return
    rt = srv.runtime_dir(root)
    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.write(job_path, arcname=f"{job_id}/job.json")
        for p, arc in [
            (rt / "jobs" / f"{job_id}-brief.md", f"{job_id}/brief.md"),
            (rt / "jobs" / f"{job_id}-plan.md", f"{job_id}/plan.md"),
            (rt / "jobs" / f"{job_id}-diff.patch", f"{job_id}/diff.patch"),
            (rt / "logs" / f"{job_id}.log", f"{job_id}/execution.log"),
            (rt / "output" / f"{job_id}-verification.md", f"{job_id}/verification.md"),
        ]:
            if p.is_file():
                zf.write(p, arcname=arc)
    handler._send(HTTPStatus.OK, zip_buffer.getvalue(), "application/zip", {
        "Content-Disposition": f'attachment; filename="{job_id}-export.zip"',
    })


def _job_defect_report_post(handler: Any, srv: Any, root: Path, job_id: str, defect_idx_raw: str) -> None:
    handler._body()
    job_path = srv.resolve_job_path(root, job_id)
    session = None
    response: dict[str, Any] = {}

    def report_defect(job: dict[str, Any]) -> None:
        nonlocal session, response
        defects = job.get("production_defects") or []
        if not defect_idx_raw.isdigit() or int(defect_idx_raw) >= len(defects) or not isinstance(defects[int(defect_idx_raw)], dict):
            raise srv.UIError("That defect isn't on this job", HTTPStatus.NOT_FOUND)
        defect = defects[int(defect_idx_raw)]
        if defect.get("bug_job"):
            response = {"job": defect["bug_job"], "existing": True}
            return
        try:
            pending = handler.server.sessions.get(str(defect.get("reporting_run") or ""))
        except Exception:
            pending = None
        if pending is not None and pending.running:
            response = {"run": pending.summary()}
            return
        session = handler._launch_run("new_job", srv.defect_bug_params(job, defect), root)
        defect["reporting_run"] = session.id

    srv.update_job_file(job_path, report_defect)
    if session is None:
        handler._json(response)
        return
    handler._watch_for_created_job(session, root, defect_of=(job_id, int(defect_idx_raw)))
    handler._json({"run": session.summary()}, HTTPStatus.CREATED)


_EXACT_JOB_ROUTES: dict[tuple[str, tuple[str, ...]], Any] = {
    ("GET", ("shared-jobs",)): _shared_jobs_get,
    ("GET", ("job-image",)): _job_image_get,
    ("GET", ("jobs",)): _jobs_list,
    ("GET", ("jobs", "archived")): _jobs_archived,
    ("POST", ("jobs", "split-bugs")): _jobs_split_bugs,
    ("POST", ("jobs", "yolo-all")): _jobs_yolo_all,
    ("POST", ("jobs", "archive")): _jobs_archive,
    ("POST", ("jobs", "archive-remote")): _jobs_archive_remote,
    ("POST", ("jobs", "import-remote")): _jobs_import_remote,
}

_JOB_POST_SUBROUTES: dict[str, Any] = {
    "outcome": _job_outcome_post,
    "scope-answer": _job_scope_answer_post,
    "parts": _job_parts_post,
    "moved": _job_moved_post,
    "yolo": _job_yolo_post,
    "scope": _job_scope_post,
    "cruft": _job_cruft_post,
    "quality": _job_quality_post,
    "restore-wip": _job_restore_wip_post,
    "plan-tasks": _job_plan_tasks_post,
    "plan-test-cases": _job_plan_cases_post,
    "revert-task": _job_revert_task_post,
    "experience": _job_experience_post,
    "settings": _job_settings_post,
    "startup-check": _job_startup_check,
    "check-requirement": _job_check_requirement,
    "models": _job_models_post,
    "chat": _job_chat_post,
    "publish": _job_publish_post,
}


def _dispatch_job_get_subroute(handler: Any, srv: Any, root: Path, job_id: str, sub: str, query: dict[str, list[str]]) -> bool:
    if sub == "relate":
        handler._json(srv.relate_info(root, job_id))
    elif sub == "settings":
        _job_settings_get(handler, srv, root, job_id)
    elif sub == "diff":
        _job_diff_get(handler, srv, root, job_id, query)
    elif sub == "runs":
        _job_runs_get(handler, srv, root, job_id)
    elif sub == "export-zip":
        _job_export_zip_get(handler, srv, root, job_id)
    else:
        return False
    return True


def _dispatch_job_item(handler: Any, srv: Any, root: Path, method: str, parts: list[str], query: dict[str, list[str]]) -> bool:
    if len(parts) == 2:
        if method == "GET":
            _job_detail_get(handler, srv, root, parts)
            return True
        if method == "DELETE":
            _job_delete(handler, srv, root, method, parts[1])
            return True
        return False
    if len(parts) == 3 and parts[2] == "brief" and method in ("GET", "POST"):
        _job_brief_route(handler, srv, root, method, parts[1], query)
        return True
    if len(parts) == 3 and method == "POST" and parts[2] == "delete":
        _job_delete(handler, srv, root, method, parts[1])
        return True
    if len(parts) == 3 and method == "POST" and parts[2] in _JOB_POST_SUBROUTES:
        _JOB_POST_SUBROUTES[parts[2]](handler, srv, root, parts[1])
        return True
    if len(parts) == 3 and method == "GET":
        return _dispatch_job_get_subroute(handler, srv, root, parts[1], parts[2], query)
    return False


def dispatch_jobs(handler: Any, srv: Any, root: Path, method: str, parts: list[str], query: dict[str, list[str]]) -> bool:
    fn = _EXACT_JOB_ROUTES.get((method, tuple(parts)))
    if fn is not None:
        fn(handler, srv, root, query)
        return True
    if parts[0] != "jobs":
        return False
    if _dispatch_job_item(handler, srv, root, method, parts, query):
        return True
    if method == "POST" and len(parts) in (3, 4, 5) and parts[2] == "references" and parts[4:] in ([], ["remove"]):
        ref = parts[3] if len(parts) > 3 else ""
        running = parts[1] in handler.server.sessions.running_job_ids()
        handler._json(srv.change_references(root, parts[1], handler._body(), ref=ref, remove=len(parts) == 5, running=running))
        return True
    if method == "POST" and len(parts) == 5 and parts[2] == "defects" and parts[4] == "report":
        _job_defect_report_post(handler, srv, root, parts[1], parts[3])
        return True
    return False
