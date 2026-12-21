"""AI providers, Ollama, tool abilities, MCP, connected integrations, and Git/GitHub API routes."""
from __future__ import annotations

import base64
from datetime import datetime
from http import HTTPStatus
from pathlib import Path
import platform
import re
import shutil
from typing import Any


def _git_setup_help(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    key = srv._choice(handler._body(), "option", list(srv.source_control.BY_KEY))
    if not key:
        raise srv.UIError("Choose an option first.")
    from orchestrator.setup_checklist import github_cli_state
    state = srv.git_state(root)
    sys_name = {"Darwin": "a Mac", "Linux": "Linux", "Windows": "Windows"}.get(platform.system(), platform.system())
    facts: dict[str, Any] = {
        "is_repo": state["is_repo"], "has_commits": state["has_commits"],
        "origin": state["origin"], "provider": state["provider"],
        "project": srv.project_display_name(root), "system": sys_name,
        "github": state.get("github") or github_cli_state(),
    }
    try:
        facts["stack"] = srv.detect_project_stack(root).display_name
    except Exception:
        pass
    request = srv.source_control.help_prompt(key, facts)

    def work() -> dict[str, Any]:
        text = handler._model_call(root, request, timeout=120).strip()
        if not text:
            raise srv.UIError("The model didn't write any steps. Try again.", HTTPStatus.BAD_GATEWAY)
        return {"option": key, "text": text[:4000]}

    handler._json({"task": handler.server.tasks.start(work)}, HTTPStatus.ACCEPTED)


def _git_check_or_repair(handler: Any, srv: Any, root: Path, repair: bool) -> None:
    handler._require_owner("repair GitHub job labels" if repair else "check repository access")
    handler._body()
    state = srv.git_state(root)
    if not state["is_repo"]:
        raise srv.UIError("Initialize this repository first.")
    if repair:
        try:
            srv.repository_health.github_repo(state["origin"], state["mode"])
        except srv.repository_health.RepositoryError as error:
            raise srv.UIError(str(error))

    def work() -> dict[str, Any]:
        try:
            rt = srv.runtime_dir(root)
            result = srv.repository_health.repair_labels(root, rt, state["origin"], state["mode"]) if repair else {}
            checked = srv.repository_health.check_connection(root, rt, state["origin"], state["mode"])
            from orchestrator.setup_checklist import github_cli_state
            checked["account"] = github_cli_state(fresh=True).get("user") if state["mode"] == "github" else None
            srv.repository_health.save(rt / "state" / "repository-health.json", checked)
            return {**checked, "detail": result.get("detail", "Repository check complete")}
        except srv.repository_health.RepositoryError as error:
            raise srv.UIError(str(error))

    handler._json({"task": handler.server.tasks.start(work)}, HTTPStatus.ACCEPTED)
    handler._audit("repository_labels_repaired" if repair else "repository_check")


def _git_connection_post(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("change Git connection settings")
    handler._json(srv.git_connection(root, handler._body()))
    handler._audit("settings_changed", part="git-connection")


def _git_tracking_post(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("change Git tracking settings")
    ws_root = handler._workspace_root(root, strict=True)
    if busy := handler._active_workspace_holder(root, ws_root):
        raise srv.UIError(
            f"“{busy.get('title') or 'A job'}” is working in this workspace on its branch. "
            "Wait for it to finish before changing tracking settings.",
            HTTPStatus.CONFLICT,
        )
    handler._json(srv.git_tracking(ws_root, handler._body()))
    handler._audit("settings_changed", part="git-tracking")


def _git_fetch_post(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._body()
    ws_root = handler._workspace_root(root, strict=True)
    handler._json(srv.git_fetch(ws_root, project_root=root))


def _git_diff_get(handler: Any, srv: Any, root: Path, query: dict[str, list[str]]) -> None:
    ws_root = handler._workspace_root(root, strict=True)
    handler._json(srv.git_file_diff(ws_root, (query.get("path") or [""])[0], (query.get("kind") or [""])[0]))


def _git_status_get(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    ws_root = handler._workspace_root(root, strict=True)
    state = srv.git_state(ws_root, project_root=root, sessions=handler.server.sessions)
    state["health"]["checking_task"] = srv.start_repository_check(handler.server, root, state)
    handler._json(state)


def _github_login_route(handler: Any, srv: Any, method: str) -> None:
    handler._require_owner("sign in to GitHub on this computer")
    if method == "POST":
        handler._body()
    handler._json(srv.start_github_login(handler.server) if method == "POST" else srv.github_login_status(handler.server))


def _ollama_models_get(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    from orchestrator import ollama_models
    settings = srv.read_settings(root)
    handler._json(ollama_models.catalog(host=settings.get("ollama_host") or None, disk_root=root))


def _ollama_recommendations_get(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    from orchestrator import ollama_models
    settings = srv.read_settings(root)
    handler._json(ollama_models.recommendations(host=settings.get("ollama_host") or None, disk_root=root))


def _ollama_pull_post(handler: Any, srv: Any, _root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("download a local Ollama model")
    from orchestrator import ollama_models
    from orchestrator.scripts import model_registry
    try:
        tag = ollama_models.validate_tag(handler._body().get("tag") or "")
    except ValueError as exc:
        raise srv.UIError(str(exc)) from None

    def _do_pull() -> dict[str, Any]:
        res = ollama_models.pull_model(tag)
        try:
            model_registry.refresh_provider_models()
        except Exception:
            pass
        return res

    handler._json({"task": handler.server.tasks.start(_do_pull)}, HTTPStatus.ACCEPTED)
    handler._audit("ollama_model_pull_started", tag=tag)


def _ollama_delete_post(handler: Any, srv: Any, _root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("remove a local Ollama model")
    from orchestrator import ollama_models
    from orchestrator.scripts import model_registry
    try:
        tag = ollama_models.validate_tag(handler._body().get("tag") or "")
    except ValueError as exc:
        raise srv.UIError(str(exc)) from None
    try:
        res = ollama_models.delete_model(tag)
    except RuntimeError as exc:
        raise srv.UIError(str(exc)) from None
    try:
        model_registry.refresh_provider_models()
    except Exception:
        pass
    handler._json(res)
    handler._audit("ollama_model_deleted", tag=tag)


def _ai_abilities_route(handler: Any, srv: Any, root: Path, method: str, parts: list[str]) -> None:
    from orchestrator import ai_providers, tool_abilities, usage_limits
    from orchestrator.project_chat import usage_holds
    from orchestrator.setup_checklist import ready_llm_providers
    runtime = srv.runtime_dir(root)
    data = tool_abilities.load(runtime)
    if method == "POST" and parts[-1] == "scan":
        handler._require_owner("scan the AI tools")
        search = srv.tool_search_path()
        installed = [p["cli"] for p in ai_providers.PROVIDERS if shutil.which(p["cli"], path=search)]
        data = tool_abilities.scan(root, runtime, installed)
    ready = set(ready_llm_providers({}))
    holds = [{**h, "back_at": usage_limits.when(float(h["until"]))} for h in usage_holds()]
    handler._json({
        **data,
        "stale": tool_abilities.is_stale(data),
        "highlights": tool_abilities.highlights(data, ready),
        "checked": tool_abilities.CHECKED,
        "out_of_usage": holds,
    })


def _mcp_route(handler: Any, srv: Any, root: Path, method: str, parts: list[str]) -> bool:
    if method == "GET" and parts == ["mcp", "status"]:
        handler._json(srv.mcp_status.status(project=root))
        return True
    if method == "POST" and parts == ["mcp", "install"]:
        handler._require_owner("add MCP servers to AI tools")
        body = handler._body()
        try:
            srv.mcp_status.install(str(body.get("server") or ""), str(body.get("tool") or ""))
        except ValueError as exc:
            raise srv.UIError(str(exc)) from exc
        handler._audit("mcp_installed", server=str(body.get("server")), tool=str(body.get("tool")))
        handler._json(srv.mcp_status.status(project=root))
        return True
    return False


def _ai_providers_get(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._json(srv.ai_providers_state(root))


def _ai_providers_recheck(handler: Any, srv: Any, _root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("check an AI provider again")
    provider = srv._text(handler._body(), "provider", limit=80)
    if not re.fullmatch(r"[A-Za-z0-9._-]+", provider or ""):
        raise srv.UIError("Say which provider to check again.")
    handler._json({"ok": True, "forgotten": srv.project_chat.forget_provider(provider)})
    handler._audit("ai_provider_recheck", provider=provider)


def _ai_providers_dismiss(handler: Any, srv: Any, _root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("dismiss an AI provider notice")
    provider = srv._text(handler._body(), "provider", limit=80)
    if not re.fullmatch(r"[A-Za-z0-9._-]+", provider or ""):
        raise srv.UIError("Say which provider notice to dismiss.")
    handler._json({"ok": True, "dismissed": srv.project_chat.dismiss_provider(provider)})
    handler._audit("ai_provider_dismiss", provider=provider)


def _ai_providers_free(handler: Any, _srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("set up an AI tool")
    handler._body()
    from orchestrator import ai_setup
    task = handler.server.tasks.start(lambda progress: ai_setup.ensure_free_ai(root, progress), progress=True)
    handler._json({"task": task}, HTTPStatus.ACCEPTED)
    handler._audit("ai_free_setup_started")


def _ai_providers_install(handler: Any, srv: Any, _root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("install an AI provider")
    from orchestrator import ai_providers
    provider_id = srv._choice(handler._body(), "provider", [p["id"] for p in ai_providers.PROVIDERS])
    handler._json({"task": handler.server.tasks.start(lambda: ai_providers.install_provider(provider_id))}, HTTPStatus.ACCEPTED)
    handler._audit("ai_provider_install_started", provider=provider_id)


def _ai_providers_uninstall(handler: Any, srv: Any, _root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("uninstall an AI provider")
    body = handler._body()
    from orchestrator import ai_providers, ai_tool_removal
    provider_id = srv._choice(body, "provider", [p["id"] for p in ai_providers.PROVIDERS])
    if body.get("confirmed") is not True:
        raise srv.UIError("Confirm that you want to uninstall this AI tool.")
    try:
        task = handler.server.tasks.start(lambda: ai_tool_removal.uninstall_provider(provider_id), exclusive="AI tool removal")
    except srv.BusyError as exc:
        raise srv.UIError(str(exc), HTTPStatus.CONFLICT) from exc
    handler._json({"task": task}, HTTPStatus.ACCEPTED)
    handler._audit("ai_provider_uninstall_started", provider=provider_id)


def _ai_providers_yolo(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("change how AI tools approve changes")
    body = handler._body()
    from orchestrator import ai_providers
    cli = srv._choice(body, "cli", sorted(ai_providers.YOLO_FLAGS))
    on = body.get("on") is True
    settings = srv.read_settings(root)
    existing = settings.get("cli_yolo") if isinstance(settings.get("cli_yolo"), dict) else {}
    settings["cli_yolo"] = {**existing, cli: on}
    srv.write_settings(root, settings)
    handler._audit("ai_tool_yolo_changed", cli=cli, on=on)
    handler._json({"cli": cli, "on": on})


def _models_dismiss(handler: Any, srv: Any, _root: Path, _query: dict[str, list[str]]) -> None:
    handler._body()
    srv.dismiss_models_notice()
    handler._json({"ok": True})


def _ai_providers_check_machines(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("check AI setup on secondary computers")
    handler._body()
    handler._json({"task": handler.server.tasks.start(lambda: srv.ai_machine_statuses(root))}, HTTPStatus.ACCEPTED)


def _ai_providers_opencode_connect(handler: Any, _srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("connect an OpenCode AI provider")
    handler._handle_opencode_connect(root, handler._body())


def _ai_providers_opencode_disconnect(handler: Any, _srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("disconnect an OpenCode AI provider")
    handler._handle_opencode_disconnect(root, handler._body())


def _integrations_get(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    settings = srv.read_settings(root)
    saved = srv.saved_integrations(root)
    suggest = {} if "sentry" in saved else {"sentry": srv.sentry_suggestion(root)}
    handler._json({"integrations": srv.integrations.public_catalog(
        saved, settings.get("integration_options"),
        status=settings.get("integration_status"), settings=settings, suggest=suggest,
    )})


def _integrations_sentry_start(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("change connected app credentials")
    handler._body()
    handler._json(srv.start_sentry_signin(root))


def _integrations_figma_oauth_app(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("change connected app credentials")
    handler._json(srv.save_figma_oauth_app(root, handler._body()))
    handler._audit("settings_changed", part="integrations")


def _integrations_figma_frames(handler: Any, srv: Any, root: Path, query: dict[str, list[str]]) -> None:
    ref = (query.get("ref") or [""])[0].strip()
    if not ref:
        raise srv.UIError("Figma URL is required.")
    saved = srv.saved_integrations(root)
    if "figma" not in saved:
        raise srv.UIError("Figma isn't connected.", HTTPStatus.CONFLICT)
    try:
        frames = srv.integrations.Figma(saved["figma"]).list_frames(ref)
        handler._json({"frames": frames})
    except srv.integrations.IntegrationError as exc:
        raise srv.UIError(str(exc)) from exc


def _invalidate_stale_records(
    recs: list[Any],
    old_reqs: list[dict[str, Any]],
    active_ids: set[str],
    active_hashes: set[Any],
    prefixes: tuple[str, ...],
    now_iso: str,
) -> list[Any]:
    old_ids = {o.get("id") for o in old_reqs}
    out_recs = []
    for rec in recs:
        if not isinstance(rec, dict):
            out_recs.append(rec)
            continue
        rid = str(rec.get("id") or "")
        rhash = str(rec.get("text_hash") or "")
        still_valid = (rid in active_ids) and (not rhash or rhash in active_hashes)
        if (rid in old_ids or rid.startswith(prefixes)) and not still_valid:
            out_recs.append({**rec, "invalidated": True, "invalidated_at": now_iso, "invalidated_reason": "Requirement changed or removed"})
        else:
            out_recs.append(rec)
    return out_recs


def _sync_job_external_reqs(
    srv: Any,
    path: Path,
    updated_reqs: list[dict[str, Any]],
    tickets: list[dict[str, Any]],
) -> dict[str, Any]:
    active_ids = {r["id"] for r in updated_reqs}
    active_hashes = {r.get("text_hash") for r in updated_reqs if r.get("text_hash")}
    prefixes = tuple(t["ref"] + ":" for t in tickets)
    now_iso = datetime.now().isoformat(timespec="seconds")

    def _apply_sync(j: dict[str, Any]) -> dict[str, Any]:
        old_reqs = [r for r in (j.get("external_requirements") or []) if isinstance(r, dict)]
        removed_reqs = [{**r, "removed_at": now_iso} for r in old_reqs if r.get("id") not in active_ids]
        history = list(j.get("external_requirements_history") or []) + removed_reqs
        ver = dict(j.get("verification") or {}) if isinstance(j.get("verification"), dict) else {}
        if isinstance(ver.get("records"), list):
            ver["records"] = _invalidate_stale_records(ver["records"], old_reqs, active_ids, active_hashes, prefixes, now_iso)
        raw_ov = j.get("outcome_verification")
        ov = _invalidate_stale_records(raw_ov, old_reqs, active_ids, active_hashes, prefixes, now_iso) if isinstance(raw_ov, list) else raw_ov
        return {
            **j,
            "external_requirements": updated_reqs,
            "external_requirements_history": history,
            "verification": ver,
            **({"outcome_verification": ov} if ov is not None else {}),
        }

    return srv.update_job_file(path, _apply_sync)


def _collect_jira_ticket_diffs(
    srv: Any,
    job: dict[str, Any],
    jira_links: list[dict[str, Any]],
    jira_cfg: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
    provider = srv.integrations.Jira(jira_cfg)
    tickets: list[dict[str, Any]] = []
    any_changed = False
    updated_reqs = [r for r in (job.get("external_requirements") or []) if isinstance(r, dict) and r.get("source") != "jira"]
    for link in jira_links:
        ctx = provider.lookup(link["ref"])
        live_ac = (ctx.meta or {}).get("acceptance_criteria") or []
        diff = srv.integrations.diff_external_requirements(job.get("external_requirements") or [], live_ac, ref=ctx.item.ref)
        if diff["changed"]:
            any_changed = True
        tickets.append({"ref": ctx.item.ref, **diff})
        for text in live_ac:
            updated_reqs.append({
                "id": srv.integrations.external_requirement_id(ctx.item.ref, text),
                "source": "jira", "ref": ctx.item.ref, "text": text,
                "text_hash": srv.integrations.requirement_text_hash(text),
            })
    return tickets, updated_reqs, any_changed


def _integrations_check_job_changes(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    body = handler._body()
    jid = srv._text(body, "job_id", required=True, limit=120)
    apply_sync = bool(body.get("apply"))
    path = srv.resolve_job_path(root, jid)
    job = srv.read_json_file(path)
    if not job:
        raise srv.UIError("Job not found.", HTTPStatus.NOT_FOUND)
    jira_links = [
        link for link in (job.get("external_links") or [])
        if isinstance(link, dict) and link.get("provider") == "jira" and link.get("ref")
    ]
    if not jira_links:
        handler._json({"ok": True, "changed": False, "tickets": []})
        return
    saved = srv.saved_integrations(root)
    if "jira" not in saved:
        raise srv.UIError("Jira isn't connected.", HTTPStatus.CONFLICT)
    tickets, updated_reqs, any_changed = _collect_jira_ticket_diffs(srv, job, jira_links, saved["jira"])
    if apply_sync and any_changed:
        synced_job = _sync_job_external_reqs(srv, path, updated_reqs, tickets)
        missing = srv.acceptance.missing_completion_evidence(synced_job)
        handler._json({
            "ok": True, "changed": True, "synced": True, "tickets": tickets,
            "completion_eligible": not bool(missing), "missing_evidence": missing,
            "requirement_evidence": srv.acceptance.requirement_evidence(synced_job),
        })
        return
    handler._json({"ok": True, "changed": any_changed, "synced": False, "tickets": tickets})


def _integrations_preview(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    body = handler._body()
    pid = srv._text(body, "provider", required=True, limit=40)
    ref = srv._text(body, "ref", required=True, limit=500)
    saved = srv.saved_integrations(root)
    if pid not in srv.integrations.PROVIDERS:
        raise srv.UIError("Unknown connection.")
    if pid not in saved:
        err = f"{srv.integrations.PROVIDERS[pid].name} isn't connected."
        handler._json({"ok": False, "provider": pid, "ref": ref, "status": "access_needed", "error": err})
        return
    try:
        ctx = srv.integrations.build_context([{"provider": pid, "ref": ref}], saved)[0]
        raw_img = getattr(ctx, "image", None)
        image_data_url = f"data:image/png;base64,{base64.b64encode(raw_img).decode('ascii')}" if raw_img else ""
        canon = srv.integrations.canonical_ref(pid, ref)
        meta = dict(getattr(ctx, "meta", None) or {})
        if meta.get("linked_designs"):
            settings = srv.read_settings(root)
            catalog = {
                c["id"]: c for c in srv.integrations.public_catalog(
                    saved, settings.get("integration_options"),
                    status=settings.get("integration_status"), settings=settings,
                )
            }
            for ld in meta["linked_designs"]:
                info = catalog.get(ld.get("provider", ""), {})
                ld["connected"] = bool(info.get("connected"))
                ld["health"] = info.get("health", "not_connected")
        handler._json({
            "ok": True, "provider": pid, "ref": ref, "canonical_ref": canon, "status": "ready",
            "title": ctx.item.title, "detail": ctx.item.detail,
            "url": ctx.item.url or (ref if ref.startswith("http") else ""),
            "markdown": ctx.markdown[:2000], "image_data_url": image_data_url,
            "existing_jobs": srv.find_linked_jobs(root, pid, canon), "meta": meta,
        })
    except srv.integrations.RejectedCredentials as exc:
        handler._json({"ok": False, "provider": pid, "ref": ref, "status": "access_needed", "error": str(exc)})
    except srv.integrations.IntegrationError as exc:
        handler._json({"ok": False, "provider": pid, "ref": ref, "status": "unavailable", "error": str(exc)})


def _dispatch_integration_item(handler: Any, srv: Any, root: Path, method: str, parts: list[str], query: dict[str, list[str]]) -> bool:
    if method == "POST" and len(parts) == 4 and parts[:3] == ["integrations", "sentry", "device"]:
        handler._require_owner("change connected app credentials")
        handler._body()
        result = srv.poll_sentry_signin(root, parts[3])
        if result.get("status") == "done":
            handler._audit("settings_changed", part="integrations")
        handler._json(result)
        return True
    if len(parts) != 3:
        return False
    provider, action = parts[1], parts[2]
    if method == "GET" and action == "search":
        handler._json({"items": srv.search_integration(root, provider, (query.get("q") or [""])[0])})
        return True
    if method == "POST" and action == "options":
        handler._require_owner("change connected app settings")
        handler._json({"options": srv.save_integration_options(root, provider, handler._body().get("options"))})
        handler._audit("settings_changed", part="integrations")
        return True
    if method == "POST" and action in ("connect", "disconnect"):
        handler._require_owner("change connected app credentials")
        if action == "connect":
            handler._json(srv.connect_integration(root, provider, handler._body().get("values") or {}))
        else:
            handler._body()
            srv.disconnect_integration(root, provider)
            handler._json({"ok": True})
        handler._audit("settings_changed", part="integrations")
        return True
    return False


_EXACT_INTEGRATION_ROUTES: dict[tuple[str, tuple[str, ...]], Any] = {
    ("POST", ("git", "setup-help")): _git_setup_help,
    ("POST", ("git", "connection")): _git_connection_post,
    ("POST", ("git", "tracking")): _git_tracking_post,
    ("POST", ("git", "fetch")): _git_fetch_post,
    ("GET", ("git", "diff")): _git_diff_get,
    ("GET", ("git",)): _git_status_get,
    ("GET", ("ollama", "models")): _ollama_models_get,
    ("GET", ("ollama", "recommendations")): _ollama_recommendations_get,
    ("POST", ("ollama", "pull")): _ollama_pull_post,
    ("POST", ("ollama", "delete")): _ollama_delete_post,
    ("GET", ("ai-providers",)): _ai_providers_get,
    ("POST", ("ai-providers", "recheck")): _ai_providers_recheck,
    ("POST", ("ai-providers", "dismiss")): _ai_providers_dismiss,
    ("POST", ("ai-providers", "free")): _ai_providers_free,
    ("POST", ("ai-providers", "install")): _ai_providers_install,
    ("POST", ("ai-providers", "uninstall")): _ai_providers_uninstall,
    ("POST", ("ai-providers", "yolo")): _ai_providers_yolo,
    ("POST", ("models", "dismiss")): _models_dismiss,
    ("POST", ("ai-providers", "check-machines")): _ai_providers_check_machines,
    ("POST", ("ai-providers", "opencode", "connect")): _ai_providers_opencode_connect,
    ("POST", ("ai-providers", "opencode", "disconnect")): _ai_providers_opencode_disconnect,
    ("GET", ("integrations",)): _integrations_get,
    ("POST", ("integrations", "sentry", "device")): _integrations_sentry_start,
    ("POST", ("integrations", "figma", "oauth-app")): _integrations_figma_oauth_app,
    ("GET", ("integrations", "figma", "frames")): _integrations_figma_frames,
    ("POST", ("integrations", "check-job-changes")): _integrations_check_job_changes,
    ("POST", ("integrations", "preview")): _integrations_preview,
}


def dispatch_integrations(handler: Any, srv: Any, root: Path, method: str, parts: list[str], query: dict[str, list[str]]) -> bool:
    if method == "POST" and parts == ["ai-providers", "refresh-models"]:
        handler._require_owner("refresh the AI model list")
        handler._body()
        handler._json({"task": handler.server.tasks.start(lambda: srv.refresh_models(root))}, HTTPStatus.ACCEPTED)
        handler._audit("ai_models_refresh_started")
        return True
    if parts[0] == "mcp":
        return _mcp_route(handler, srv, root, method, parts)
    fn = _EXACT_INTEGRATION_ROUTES.get((method, tuple(parts)))
    if fn is not None:
        fn(handler, srv, root, query)
        return True
    if parts in (["ai", "abilities"], ["ai", "abilities", "scan"]):
        _ai_abilities_route(handler, srv, root, method, parts)
        return True
    if method == "POST" and parts in (["git", "check"], ["git", "labels", "repair"]):
        _git_check_or_repair(handler, srv, root, parts[-1] == "repair")
        return True
    if parts == ["github", "login"] and method in ("GET", "POST"):
        _github_login_route(handler, srv, method)
        return True
    if parts[0] == "integrations":
        return _dispatch_integration_item(handler, srv, root, method, parts, query)
    return False
