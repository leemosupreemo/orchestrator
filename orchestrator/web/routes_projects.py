"""Project lifecycle, setup, new-job intake, and reference file API routes."""
from __future__ import annotations

import argparse
import contextlib
from http import HTTPStatus
import io
import json
import os
from pathlib import Path
import re
import time
from typing import Any


def _projects_list(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._json({"projects": srv.all_projects_info(root), "active": str(srv.safe_resolve(root))})


def _projects_scan(handler: Any, srv: Any, _root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("look for projects on this computer")
    body = handler._body()
    paths_input = body.get("paths")
    custom_paths = [Path(p).expanduser() for p in paths_input] if isinstance(paths_input, list) else None
    handler._json({"discovered": srv.scan_for_projects(custom_paths)})


def _projects_github(handler: Any, srv: Any, _root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("list your GitHub repositories")
    handler._json(srv.github_repos())


def _projects_clone(handler: Any, srv: Any, _root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("download a repository to this computer")
    repo = str(handler._body().get("repo") or "").strip()
    if not srv.GITHUB_REPO.match(repo) or ".." in repo:
        raise srv.UIError("Choose a repository as owner/name.")
    dest = srv.clone_destination(repo.split("/", 1)[1])
    if dest.exists():
        raise srv.UIError(
            f"There's already a folder at {dest}. Add it from Discovered or Custom Path instead.",
            HTTPStatus.CONFLICT,
        )
    task = handler.server.tasks.start(lambda progress: srv.clone_github_repo(repo, progress), progress=True)
    handler._json({"task": task}, HTTPStatus.ACCEPTED)


def _projects_add(handler: Any, srv: Any, _root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("add a project folder")
    body = handler._body()
    target_str = str(body.get("root") or "").strip()
    if not target_str:
        raise srv.UIError("Project root path is required")
    p = srv.safe_resolve(Path(target_str).expanduser())
    if not p.is_dir():
        raise srv.UIError(f"Directory not found: {p}")
    name = str(body.get("name") or "").strip() or srv.project_display_name(p)
    p_cfg = srv.read_json_file(srv.runtime_dir(p) / "project.json")
    s_type, s_label, g_repo = srv.detect_project_source(p, p_cfg)
    active = bool(body.get("active", False))
    srv.remember_project(p, name, active=active, source_type=s_type, source_label=s_label, github_repo=g_repo)
    handler._audit("project_added", project=name, path=str(p))
    if active:
        handler.server.set_root(p)
    handler._json({"ok": True, "project": {"name": name, "root": str(p), "active": active}})


def _projects_import_info(handler: Any, srv: Any, _root: Path, query: dict[str, list[str]]) -> None:
    handler._require_owner("inspect a project for import")
    path = (query.get("path") or [""])[0]
    if not path:
        raise srv.UIError("A 'path' query parameter is required")
    p = srv.safe_resolve(Path(path).expanduser())
    if not p.is_dir():
        raise srv.UIError(f"Directory not found: {p}")
    stack = srv.detect_project_stack(p)
    handler._json({
        "root": str(p),
        "display_name": stack.display_name,
        "language": stack.language,
        "framework": stack.framework or "",
        "build_command": stack.build_command or "",
        "test_command": stack.test_command or "",
        "uses_xcode": stack.uses_xcode,
        "scheme": stack.scheme or "",
        "manifest_file": stack.manifest_file or "",
        "has_config": (p / srv.DEFAULT_RUNTIME_DIRNAME / "project.json").exists(),
        "has_readme": (p / "README.md").exists() or (p / "README.rst").exists(),
        "has_git": (p / ".git").is_dir(),
        "name": srv.project_display_name(p),
        "sharing": srv.state_ref.status(p),
    })


def _start_import_prd_draft(handler: Any, srv: Any, p: Path, body: dict[str, Any]) -> str:
    commits = srv.git(p, "log", "--format=%s", "-n", "30").splitlines()
    current = srv.prd_doc.template()
    digest = srv.prd_doc.project_digest(p, commits)
    chosen_model = str(body.get("model") or "") or srv._product_model(srv.read_settings(p)) or ""
    prompt = srv.prd_doc.draft_prompt(digest, current)

    def work() -> dict[str, Any]:
        try:
            proposal = srv.prd_doc.parse_draft(handler._model_call(p, prompt, model=chosen_model, timeout=270))
        except srv.prd_doc.PrdError:
            proposal = srv.prd_doc.parse_draft(
                handler._model_call(p, prompt + srv.prd_doc.FORMAT_REMINDER, model=chosen_model, timeout=270)
            )
        return {
            **proposal,
            "sections": srv.prd_doc.sections_view(proposal["markdown"]),
            "diff": srv.prd_doc.unified_diff(current, proposal["markdown"]),
        }

    return handler.server.tasks.start(work)


def _resolve_existing_project_dir(srv: Any, raw_root: Any) -> Path:
    target_str = str(raw_root or "").strip()
    if not target_str:
        raise srv.UIError("Project root path is required")
    p = srv.safe_resolve(Path(target_str).expanduser())
    if not p.is_dir():
        raise srv.UIError(f"Directory not found: {p}")
    return p


def _projects_import(handler: Any, srv: Any, _root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("import a project")
    body = handler._body()
    p = _resolve_existing_project_dir(srv, body.get("root"))
    project_name = str(body.get("name") or "").strip() or p.name
    build_cmd = str(body.get("build_command") or "").strip() or None
    test_cmd = str(body.get("test_command") or "").strip() or None
    init_args = argparse.Namespace(
        root=None, project=str(p), project_name=project_name,
        scheme=None, test_target=None, base_branch="main", force=bool(body.get("force")),
        build_command=build_cmd, test_command=test_cmd,
        with_starter_docs=True, with_helper_script=True,
    )
    from orchestrator.cli import init_project
    with contextlib.redirect_stdout(io.StringIO()):
        init_project(init_args)
    if isinstance(body.get("share"), bool):
        for scope in srv.state_ref.SCOPES:
            srv.state_ref.set_consent(p, body["share"], scope)
    stack = srv.detect_project_stack(p)
    result: dict[str, Any] = {
        "ok": True, "root": str(p), "name": project_name,
        "display_name": stack.display_name,
        "build_command": build_cmd or stack.build_command or "",
        "test_command": test_cmd or stack.test_command or "",
        "config_created": True, "docs_created": True,
    }
    can_draft = bool(body.get("draft_prd")) and srv.prd_doc.can_draft(p)
    if can_draft:
        result["task_id"] = _start_import_prd_draft(handler, srv, p, body)
        result["drafting_prd"] = True
    handler._audit("project_imported", project=project_name, path=str(p), prd=can_draft)
    handler._json(result)


def _projects_delete(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("remove a project")
    body = handler._body()
    target_str = str(body.get("root") or "").strip()
    if not target_str:
        raise srv.UIError("Project root path is required")
    p = srv.safe_resolve(Path(target_str).expanduser())
    next_root = root
    switched = False
    if p == srv.safe_resolve(root):
        if handler.server.sessions.running_job_ids():
            raise srv.UIError("Cannot remove the active project while jobs are running. Stop them first.", HTTPStatus.CONFLICT)
        others = [
            srv.safe_resolve(Path(entry["root"]).expanduser())
            for entry in srv.load_recent_projects().get("projects", [])
            if entry.get("root")
            and srv.safe_resolve(Path(entry["root"]).expanduser()) != p
            and srv.safe_resolve(Path(entry["root"]).expanduser()).is_dir()
        ]
        if not others:
            raise srv.UIError("Cannot remove your only accessible project. Add another project first.")
        next_root = others[0]
        if handler.server.bootstrap_enabled:
            handler.server.selected_root = next_root
        else:
            handler.server.set_root(next_root)
        switched = True
    srv.forget_project(p)
    handler._audit("project_removed", path=str(p), switched=switched)
    handler._json({"ok": True, "switched": switched, "projects": srv.all_projects_info(next_root)})


def _project_switch(handler: Any, _srv: Any, _root: Path, _query: dict[str, list[str]]) -> None:
    handler._switch_project(handler._body())


def _new_job_suggest(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    from orchestrator import intake
    body = handler._body()
    shown = [str(c) for c in (body.get("shown") or []) if isinstance(c, str)][:20]
    text = str(body.get("text") or "")[:20_000]
    res = intake.suggest(
        text, shortcut=str(body.get("shortcut") or "freestyle"),
        shown=shown, product_defined=body.get("product_defined") is not False,
    )
    if mismatch := intake.assess_project_mismatch(root, text):
        res["mismatch"] = mismatch
    if recognized := srv._recognized_refs_for_text(root, text):
        res["recognized_refs"] = recognized
    handler._json(res)


def _new_job_interpret(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    from orchestrator import intake
    body = handler._body()
    text = srv._text(body, "text", required=True, limit=20_000)
    shortcut = str(body.get("shortcut") or "freestyle")
    shown = [str(c) for c in (body.get("shown") or []) if isinstance(c, str)][:20]
    allow: list[str] | None = None
    if body.get("free") or srv.project_free_only(root):
        from orchestrator.project_setup import models_ready_here
        from orchestrator.scripts.model_registry import get_free_models
        ready = set(models_ready_here(root))
        allow = intake.prefer_hosted([m.id for m in get_free_models() if m.id in ready])
        if not allow:
            handler._json({"unavailable": "No free AI model is set up, so the request wasn't read first. Create it as written."})
            return
    attachments = [str(a) for a in (body.get("attachments") or []) if isinstance(a, str)]
    prompt = intake.interpret_prompt(text, shortcut=shortcut, shown=shown, attachments=attachments)

    def work() -> dict[str, Any]:
        started = time.time()
        cost = lambda attempts: {"cost": {"seconds": round(time.time() - started, 1), "attempts": attempts, "free_only": bool(allow)}}
        try:
            reply = handler._model_call(root, prompt, timeout=90, allow=allow)
            return {**intake.parse_interpretation(reply, shortcut=shortcut, shown=shown), **cost(1)}
        except intake.IntakeError:
            try:
                reply = handler._model_call(root, prompt + intake.REMINDER, timeout=90, allow=allow)
                return {**intake.parse_interpretation(reply, shortcut=shortcut, shown=shown), **cost(2)}
            except intake.IntakeError as exc:
                raise srv.UIError(f"Couldn't read the request: {exc}", HTTPStatus.BAD_GATEWAY)

    handler._json({"task": handler.server.tasks.start(work)}, HTTPStatus.ACCEPTED)


def _new_job_measures(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    from orchestrator import intake
    jobs = [
        srv.read_json_file(p)
        for folder in (srv.jobs_dir(root), srv.jobs_dir(root) / "archive") if folder.is_dir()
        for p in sorted(folder.glob("*.json")) if not re.search(r"_task_\d+$", p.stem)
    ]
    handler._json(intake.measures([j for j in jobs if isinstance(j, dict)]))


def _new_job_unfinished_get(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    from orchestrator import pending_requests
    runs = {r["id"]: r for r in handler.server.sessions.list()}
    running = {sid for sid, run in runs.items() if run.get("running")}
    requests = pending_requests.unfinished(srv.runtime_dir(root), running)
    for request in requests:
        request["error"] = runs.get(request["id"], {}).get("error_summary", "")
    handler._json({"requests": requests})


def _new_job_unfinished_act(handler: Any, srv: Any, root: Path, req_id: str, action: str) -> None:
    from orchestrator import pending_requests
    record = pending_requests.get(srv.runtime_dir(root), req_id)
    if record is None:
        raise srv.UIError("That request isn't waiting any more.", HTTPStatus.NOT_FOUND)
    if action == "dismiss":
        pending_requests.done(srv.runtime_dir(root), req_id)
        handler._json({"ok": True})
        return
    params = {**record["params"], "allow_duplicate": True}
    session = handler._launch_run("new_job", params, root)
    handler._watch_for_created_job(
        session, root, params.get("_linked"), params.get("_attachments"),
        tag=params.get("tag"), fields=params.get("_fields"),
    )
    pending_requests.done(srv.runtime_dir(root), req_id)
    handler._json({"run": session.summary()}, HTTPStatus.CREATED)


def _new_job_context_files(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._json(srv.context_files(root))


def _new_project_get(handler: Any, srv: Any, _root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("create a project")
    handler._json(srv.new_project_state())


def _new_project_draft(handler: Any, srv: Any, _root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("create a project")
    handler._json({"draft": srv.new_project.save_draft(handler._body())})


def _new_project_design(handler: Any, srv: Any, _root: Path, query: dict[str, list[str]]) -> None:
    handler._require_owner("create a project")
    name = (query.get("name") or [""])[0]
    data = handler._read_upload()
    try:
        if srv.new_job_form.upload_kind(name) == "log":
            raise srv.UIError("Add an image, PDF, Figma export or HTML file.")
        handler._json({"draft": srv.new_project.add_design(name, data)})
    except (srv.new_job_form.FormError, srv.new_project.NewProjectError) as exc:
        raise srv.UIError(str(exc))


def _new_project_discard(handler: Any, srv: Any, _root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("create a project")
    handler._body()
    srv.new_project.clear_draft()
    handler._json({"ok": True})


def _new_project_create(handler: Any, srv: Any, _root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("create a project")
    handler._json(srv.create_new_project(handler.server, handler._body()))


def _new_project_publish(handler: Any, srv: Any, _root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("publish a project")
    body = handler._body()
    step = srv.publish_known_project(str(body.get("root") or ""), str(body.get("visibility") or "private"))
    handler._json({"step": step})


def _setup_get(handler: Any, srv: Any, root: Path, query: dict[str, list[str]]) -> None:
    setup = srv.setup_checklist(root, srv.runtime_dir(root), fresh=bool(query.get("refresh")))
    setup["root"] = str(root)
    config = srv.read_json_file(srv.runtime_dir(root) / "project.json")
    setup["workflow_checks"] = []
    has_xcode = (
        config.get("xcode_project") or config.get("xcode_workspace")
        or any(root.glob("*.xcodeproj")) or any(root.glob("*.xcworkspace"))
    )
    if has_xcode:
        from orchestrator.project_config import load_project_config
        errors = load_project_config(root).validate_distribution_config()
        selected = bool(config.get("firebase_distribution") or config.get("delivery_provider") or config.get("delivery_method"))
        detail = (
            " ".join(errors)
            if errors
            else "Signing configuration is present. Certificates and account access are checked when distributing."
        )
        setup["workflow_checks"].append({
            "id": "apple-signing", "title": "Apple signing and distribution",
            "selected": selected, "status": "todo" if errors else "ok",
            "detail": detail, "route": "#/delivery", "label": "Review app delivery",
        })
    srv.publish_setup_async(root, setup)
    local_settings = srv.read_settings(root)
    srv.setup_copy.annotate(setup, local_settings)
    if isinstance(local_settings.get("master_config_synced"), dict):
        setup["master_sync"] = local_settings["master_config_synced"]
    if srv._master_sync_errors.get(srv.project_key(root)):
        setup["master_sync_error"] = srv._master_sync_errors[srv.project_key(root)]
    handler._json(setup)


def _setup_sources(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._json(srv.setup_sources(root))


def _setup_sync_master(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("sync master config")
    body = handler._body()
    push = bool(body.get("push"))
    result = srv.sync_master_config(root, push=push, raise_on_error=True)
    handler._audit("master_config_synced", root=str(root), push=push)
    handler._json(result)


def _setup_copy(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("copy setup from another computer")
    machine_id = srv._text(handler._body(), "machine_id", required=True, limit=80)
    result = srv.copy_setup_from(root, machine_id)
    handler._audit("setup_copied", root=str(root), source=str(result.get("from") or ""))
    handler._json(result)


def _setup_git_init(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("initialize git repository")
    handler._body()
    result = srv.init_git_repo(root)
    handler._audit("git_initialized", root=str(root))
    handler._json(result)


def _setup_configure(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("configure the project")
    handler._body()
    path = srv.runtime_dir(root) / "project.json"
    existing = ""
    try:
        existing = path.read_text().strip()
    except OSError:
        pass
    if existing:
        try:
            settings = json.loads(existing)
        except ValueError:
            raise srv.UIError(f"{path} exists but isn't valid JSON, so it wasn't changed. Fix or delete it, then configure again.")
        if isinstance(settings, dict) and settings:
            handler._json({"ok": True, "already": True})
            return
    synced = srv.sync_master_config(root)
    if synced.get("synced") and path.is_file():
        handler._audit("project_configured", root=str(root), synced_from=str(synced.get("from") or ""))
        handler._json({"ok": True, "already": False, "synced_from": synced.get("from")})
        return
    try:
        if path.exists():
            path.unlink()
        srv.new_project.configure(root, srv.project_display_name(root))
    except Exception as exc:
        raise srv.UIError(f"Couldn't configure the project: {exc}")
    srv._publish_master_async(root)
    handler._audit("project_configured", root=str(root))
    handler._json({"ok": True, "already": False})


def _setup_github_create(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("create a GitHub repository")
    body = handler._body()
    visibility = srv._choice(body, "visibility", ["private", "public"], default="private")
    name = srv._text(body, "name", limit=80)
    result = srv.create_github_repo_for_project(root, visibility, name=name)
    handler._audit("github_repo_created", root=str(root), visibility=visibility)
    handler._json(result)


def _uploads_post(handler: Any, srv: Any, root: Path, query: dict[str, list[str]]) -> None:
    handler._json(srv.save_upload(root, (query.get("name") or [""])[0], handler._read_upload()))


def _project_refs_get(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._json({"references": srv.project_references(root)})


def _runtime_file_get(handler: Any, srv: Any, root: Path, query: dict[str, list[str]]) -> None:
    target = srv.resolve_runtime_file(root, (query.get("path") or [""])[0])
    relative = target.relative_to(srv.safe_resolve(srv.runtime_dir(root)))
    if not handler._is_owner() and (not relative.parts or relative.parts[0] not in {"jobs", "output"}):
        handler._require_owner("read private Orchestrator files")
    truncated = target.stat().st_size > srv.MAX_FILE_BYTES
    if truncated:
        with target.open("rb") as fh:
            fh.seek(-srv.MAX_FILE_BYTES, os.SEEK_END)
            text = "[showing the last 2 MB]\n" + fh.read().decode("utf-8", "replace")
    else:
        text = target.read_text(encoding="utf-8", errors="replace")
    preview = (
        not truncated and len(relative.parts) == 4
        and relative.parts[0] == "output" and relative.parts[2] == "references"
        and relative.suffix.lower() in {".html", ".svg"}
    )
    handler._json({"path": str(relative), "text": text, "preview": preview})


def _local_files_route(handler: Any, srv: Any, method: str, parts: list[str], query: dict[str, list[str]]) -> bool:
    if parts[1:] not in ([], ["allow"], ["disallow"]) or method != ("GET" if len(parts) == 1 else "POST"):
        return False
    try:
        if len(parts) == 2:
            handler._require_owner("choose which folders references can use")
            path = srv._text(handler._body(), "path", required=True, limit=2000)
            srv.local_references.allow(path) if parts[1] == "allow" else srv.local_references.disallow(path)
        handler._json(srv.local_references.browse((query.get("path") or [""])[0] if len(parts) == 1 else ""))
    except srv.local_references.LocalReferenceError as exc:
        raise srv.UIError(str(exc))
    return True


_EXACT_ROUTES: dict[tuple[str, tuple[str, ...]], Any] = {
    ("GET", ("projects",)): _projects_list,
    ("POST", ("projects", "scan")): _projects_scan,
    ("GET", ("projects", "github")): _projects_github,
    ("POST", ("projects", "clone")): _projects_clone,
    ("POST", ("projects", "add")): _projects_add,
    ("GET", ("projects", "import-info")): _projects_import_info,
    ("POST", ("projects", "import")): _projects_import,
    ("DELETE", ("projects",)): _projects_delete,
    ("POST", ("project",)): _project_switch,
    ("POST", ("new-job", "suggest")): _new_job_suggest,
    ("POST", ("new-job", "interpret")): _new_job_interpret,
    ("GET", ("new-job", "measures")): _new_job_measures,
    ("GET", ("new-job", "unfinished")): _new_job_unfinished_get,
    ("GET", ("new-job", "context-files")): _new_job_context_files,
    ("GET", ("new-project",)): _new_project_get,
    ("POST", ("new-project", "draft")): _new_project_draft,
    ("POST", ("new-project", "design")): _new_project_design,
    ("POST", ("new-project", "discard")): _new_project_discard,
    ("POST", ("new-project", "create")): _new_project_create,
    ("POST", ("new-project", "publish")): _new_project_publish,
    ("GET", ("setup",)): _setup_get,
    ("GET", ("setup", "sources")): _setup_sources,
    ("POST", ("setup", "sync-master")): _setup_sync_master,
    ("POST", ("setup", "copy")): _setup_copy,
    ("POST", ("setup", "git-init")): _setup_git_init,
    ("POST", ("setup", "configure")): _setup_configure,
    ("POST", ("setup", "github-create")): _setup_github_create,
    ("POST", ("uploads",)): _uploads_post,
    ("GET", ("project-references",)): _project_refs_get,
    ("GET", ("file",)): _runtime_file_get,
}


def dispatch_projects(handler: Any, srv: Any, root: Path, method: str, parts: list[str], query: dict[str, list[str]]) -> bool:
    fn = _EXACT_ROUTES.get((method, tuple(parts)))
    if fn is not None:
        fn(handler, srv, root, query)
        return True
    if method == "POST" and len(parts) == 4 and parts[:2] == ["new-job", "unfinished"] and parts[3] in ("restart", "dismiss"):
        _new_job_unfinished_act(handler, srv, root, parts[2], parts[3])
        return True
    if parts[0] == "local-files":
        return _local_files_route(handler, srv, method, parts, query)
    if method == "POST" and len(parts) in (1, 2, 3) and parts[0] == "project-references" and parts[2:] in ([], ["remove"]):
        ref = parts[1] if len(parts) > 1 else ""
        handler._json(srv.change_project_references(root, handler._body(), ref=ref, remove=len(parts) == 3))
        return True
    return False
