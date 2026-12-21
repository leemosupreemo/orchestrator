"""App state, health, code quality, config/alerts, auth, computers, blockers, recovery, updates, and sync routes."""
from __future__ import annotations

import hashlib
from http import HTTPStatus
from pathlib import Path
import secrets
import sys
import time
from typing import Any


def _computers_nearby_get(handler: Any, _srv: Any, _root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("find nearby computers")
    from orchestrator.scripts.discover_machines import get_local_hostnames, get_local_ssh_hosts
    local_names = get_local_hostnames()
    hosts = [host for host in get_local_ssh_hosts() if host.lower() not in local_names]
    handler._json({"hosts": hosts})


def _computer_primary_post(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("change which computer is primary")
    handler._body()
    status = srv.claim_primary(root)
    handler._audit("primary_claimed", project=srv.project_key(root))
    machines = srv.read_json_file(srv.runtime_dir(root) / "config" / "machines.json").get("machines", []) or []
    handler._json({"computer": srv.session_computer(machines, root), "status": status})


def _client_log_post(handler: Any, srv: Any, _root: Path, _query: dict[str, list[str]]) -> None:
    body = handler._body()
    kept = srv.connection_log.record_client_events(
        handler.server.client_log, body.get("events"),
        handler._principal.get("email") or "access token", handler._client_ip(),
    )
    handler._json({"ok": True, "kept": kept})


def _state_get(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    from orchestrator import disk_space
    visible_runs = handler._sessions_view()
    disk_report = disk_space.status(root, srv.runtime_dir(root))
    disk_low = bool((disk_report.get("needed_bytes") or 0) > 0)
    webhook = srv.slack_alerts.connection(root, srv.read_settings(root))
    ws_root = handler._workspace_root(root, strict=True)
    handler._json({
        "project": srv.project_state(root, workspace_root=ws_root, sessions=handler.server.sessions),
        "runs": visible_runs,
        "disk_low": disk_low,
        "disk_free_bytes": disk_report.get("free_bytes"),
        "disk_required_bytes": disk_report.get("required_bytes"),
        "disk_needed_bytes": disk_report.get("needed_bytes"),
        **srv.inbox_state(root, handler.server.sessions, runs=visible_runs),
        "product_notice": srv.prd_doc.Prd(root, srv.runtime_dir(root)).notice(),
        "models_notice": srv.models_notice(),
        "packages_suggested": srv.package_store.suggested_count(srv.runtime_dir(root)),
        "alerts": {"webhook": bool(webhook.get("url")), "webhook_paused": bool(webhook.get("paused"))},
        "actions": {
            k: {"title": a.title, "confirm": a.confirm, "fields": a.fields, "owner_only": k in srv.OWNER_ONLY_ACTIONS}
            for k, a in srv.ACTIONS.items()
        },
        "token": handler._principal["token"],
        "runner": {
            "version": srv.account.package_version(),
            "api_version": srv.account.API_VERSION,
            "capabilities": dict(srv.account.CAPABILITIES),
        },
        "connection": handler.server.connection_manager.status() if handler.server.connection_manager else None,
        "you": {
            "kind": handler._principal["kind"],
            "email": handler._principal.get("email"),
            "role": handler._principal["role"],
        },
    })


def _connection_route(handler: Any, srv: Any, method: str) -> None:
    handler._require_owner("manage this computer's connection")
    manager = handler.server.connection_manager
    if manager is None:
        raise srv.UIError("Restart Orchestrator with managed remote access to repair this connection.", HTTPStatus.CONFLICT)
    if method == "POST":
        action = handler._body().get("action", "repair")
        if action not in ("repair", "setup_funnel"):
            raise srv.UIError("Choose repair or setup_funnel.")
        manager.request(secrets.token_hex(16), action)
        handler._json({"ok": True, "connection": manager.status()}, HTTPStatus.ACCEPTED)
    else:
        handler._json({"connection": manager.status()})


def _auth_logout_post(handler: Any, srv: Any, _root: Path, _query: dict[str, list[str]]) -> None:
    if handler._principal["kind"] == "sign_in":
        handler.server.sign_ins.revoke_token(handler._principal["token"])
        handler._audit("sign_out")
    handler._json({"ok": True}, extra={
        "Set-Cookie": f"{srv.COOKIE_NAME}=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0",
    })


def _feedback_post(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    body = handler._body()
    res = srv.dispatch_feedback(root, body)
    handler._audit(
        "feedback_submitted",
        who=body.get("userName") or "User",
        chars=len(body.get("feedbackText") or ""),
        delivered=res.get("delivered", False),
    )
    handler._json(res)


def _health_get(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._json({**srv.project_health.evaluate(srv.project_facts(root)), "name": srv.project_display_name(root)})


def _code_quality_banner_get(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    base = srv.base_branch(root, srv.read_settings(root))
    report = srv.technical_debt.scan(root, base, offset=0, limit=None, refresh=False)
    banner = srv.technical_debt.qualifying_banner(report)
    if not banner:
        handler._json({"show": False})
        return
    stored = srv.read_json_file(srv.runtime_dir(root) / "ui" / "code_quality_banner.json")
    who = str(handler._principal.get("email") or "owner").strip().lower()
    entry = (stored.get(who) if isinstance(stored, dict) else None) or {}
    suppressed = False
    if entry.get("fingerprint") == banner["fingerprint"]:
        act = entry.get("action")
        suppressed = act in ("dismiss", "review") or (act == "remind_later" and time.time() < float(entry.get("remind_at") or 0))
    handler._json({"show": not suppressed, **banner})


def _code_quality_banner_post(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    from orchestrator import private_files
    body = handler._body()
    act = srv._choice(body, "action", ["dismiss", "remind_later", "review"])
    fp = srv._text(body, "fingerprint", required=True, limit=40)
    who = str(handler._principal.get("email") or "owner").strip().lower()
    state_path = srv.runtime_dir(root) / "ui" / "code_quality_banner.json"
    now = time.time()
    rec = {"fingerprint": fp, "action": act, "at": now, **({"remind_at": now + 7 * 86400} if act == "remind_later" else {})}
    private_files.update_json(state_path, lambda cur: {**(cur if isinstance(cur, dict) else {}), who: rec})
    handler._json({"ok": True})


def _active_remediation_by_path(jobs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    active_by_path: dict[str, dict[str, Any]] = {}
    for j in jobs:
        if j.get("status") == "discarded" or j.get("state", {}).get("group") == "done":
            continue
        rem = j.get("remediation_target")
        rem_items = rem if isinstance(rem, list) else ([rem] if isinstance(rem, dict) else [])
        for item in rem_items:
            if isinstance(item, dict) and item.get("path"):
                active_by_path.setdefault(item["path"], {
                    "id": j["id"],
                    "title": j.get("title") or j["id"],
                    "status": j.get("status"),
                    "state_label": j.get("state", {}).get("label") or j.get("status"),
                })
    return active_by_path


def _parse_bounded_int(raw: str, default: int, minimum: int, maximum: int | None = None) -> int:
    try:
        val = max(minimum, int(raw))
        return min(maximum, val) if maximum is not None else val
    except ValueError:
        return default


def _code_quality_get(handler: Any, srv: Any, root: Path, query: dict[str, list[str]]) -> None:
    base = srv.base_branch(root, srv.read_settings(root))
    offset = _parse_bounded_int((query.get("offset") or ["0"])[0], 0, 0)
    limit = _parse_bounded_int((query.get("limit") or ["20"])[0], 20, 1, 100)
    category = (query.get("category") or ["all"])[0]
    if category not in {"all", "complexity", "size", "dependencies"}:
        category = "all"
    refresh = (query.get("refresh") or [""])[0] in {"1", "true", "yes"}
    report = srv.technical_debt.scan(root, base, offset=offset, limit=limit, category=category, refresh=refresh)
    active_by_path = _active_remediation_by_path(srv.list_jobs(root))
    if active_by_path and report.get("hotspots"):
        report["hotspots"] = [
            {**h, "job": active_by_path[h["path"]]} if h["path"] in active_by_path else h
            for h in report["hotspots"]
        ]
    handler._json(report)


def _home_status_route(handler: Any, srv: Any, root: Path, method: str, parts: list[str]) -> None:
    rt = srv.runtime_dir(root)
    try:
        requirements = srv.prd_doc.read_text(root) or ""
    except OSError:
        requirements = ""
    jobs = srv.list_jobs(root)
    if method == "GET" and parts == ["home-status"]:
        handler._json(srv.home_status.view(rt, requirements, jobs))
        return
    if method == "POST" and parts == ["home-status", "suggestions"]:
        handler._require_owner("generate project suggestions")
        handler._body()
        with handler.server._repository_lock:
            current = srv.home_status.view(rt, requirements, jobs)
            key = str(root.resolve())
            previous = handler.server._home_status_tasks.get(key)
            pending = handler.server.tasks.get(previous) if previous else None
            if not current["stale"]:
                task_id = None
            elif pending and pending["status"] == "running":
                task_id = previous
            else:
                task_id = handler.server.tasks.start(lambda: srv.home_status.generate(
                    rt, requirements, jobs, lambda prompt: handler._model_call(root, prompt, timeout=75),
                ))
                handler.server._home_status_tasks[key] = task_id
        handler._json({"task": task_id}, HTTPStatus.ACCEPTED)
        return
    raise srv.UIError("Not found", HTTPStatus.NOT_FOUND)


def _preflight_get(handler: Any, srv: Any, root: Path, query: dict[str, list[str]]) -> None:
    items = srv.preflight_overview(root, refresh=bool(query.get("refresh")))
    from orchestrator import manifest_deps
    handler._json({"items": items, "environment_setup": manifest_deps.summarize_environment_setup(items)})


def _inbox_get(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._json(srv.inbox_overview(root, handler.server.sessions, runs=handler._sessions_view()))


def _blockers_route(handler: Any, srv: Any, root: Path, method: str, parts: list[str]) -> None:
    from orchestrator import blockers
    resumed: list[str] = []
    if method == "POST":
        handler._require_owner("resume blocked jobs")
        if parts[-1] == "clear-lock" and not blockers.clear_git_lock(root):
            raise srv.UIError("Git is still using that lock. Wait a moment, then try again.", HTTPStatus.CONFLICT)
        resumed = handler._resume_cleared_jobs(root, force=parts[-1] == "clear-lock")
    handler._json({"blockers": srv.blocker_groups(root), "resumed": resumed})


def _dependencies_resolve_post(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("resolve shared dependencies")
    from orchestrator import blockers, dependencies
    body = handler._body()
    dep_kind = str(body.get("kind") or "").strip().lower()
    dep_action = str(body.get("action") or "").strip().lower()
    dep_id = str(body.get("id") or "").strip()
    if (dep_kind == "git_lock" or dep_action == "clear_lock") and not blockers.clear_git_lock(root):
        raise srv.UIError("Git is still using that lock. Wait a moment, then try again.", HTTPStatus.CONFLICT)
    resumed = handler._resume_cleared_jobs(root, force=True)
    reassessed: list[dict[str, Any]] = []
    for jid, _, jdata in srv.blocked_jobs(root):
        _, _, jdeps = srv._job_dependency_assessment(root, jdata)
        still_blocked = any(d["id"] == dep_id and d["status"] != dependencies.READY for d in jdeps) if dep_id else bool(jdeps)
        reassessed.append({"job_id": jid, "still_blocked": still_blocked, "open_count": len(jdeps)})
    handler._json({
        "ok": True,
        "id": dep_id,
        "scope": str(body.get("scope") or "").strip(),
        "scope_id": str(body.get("scope_id") or "").strip(),
        "resumed": resumed,
        "reassessed": reassessed,
    })


def _updates_get(handler: Any, srv: Any, _root: Path, _query: dict[str, list[str]]) -> None:
    data = srv.self_update.load()
    handler._json({
        "settings": {"auto_minor": data["auto_minor"], "auto_breaking": data["auto_breaking"]},
        "last_check": data.get("last_check"),
        "history": (data.get("history") or [])[-10:],
        "install": srv.self_update.install_kind(),
        "version": srv.account.package_version(),
        "api_version": srv.account.API_VERSION,
    })


def _updates_post(handler: Any, srv: Any, _root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("update Orchestrator")
    body = handler._body()
    op = srv._choice(body, "op", ["check", "install", "settings"])
    if op == "settings":
        auto_minor = body.get("auto_minor") if isinstance(body.get("auto_minor"), bool) else None
        auto_breaking = body.get("auto_breaking") if isinstance(body.get("auto_breaking"), bool) else None
        data = srv.self_update.set_options(auto_minor, auto_breaking)
        handler._json({"settings": {"auto_minor": data["auto_minor"], "auto_breaking": data["auto_breaking"]}})
        return
    if op == "check":
        handler._json({"last_check": srv.self_update.check()})
        return
    if any(run.get("running") for run in handler.server.sessions.list()):
        raise srv.UIError("A run is going. Orchestrator updates once it finishes, or try again then.", HTTPStatus.CONFLICT)
    result = srv.self_update.apply()
    handler._json(result)
    if result.get("ok") and result.get("restart"):
        srv._trigger_ui_restart(handler.server)


def _sync_health_diagnose(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("diagnose project sync")
    requested = srv._text(handler._body(), "project", required=True, limit=4096)
    roots = {str(path): path for path in srv.product_sync.project_roots(root)}
    if requested not in roots:
        raise srv.UIError("That project is not available on this computer.")
    project = roots[requested]

    def check_sync() -> dict[str, Any]:
        result = srv.diagnose_project_sync(project)
        handler.server.wake_state_sync()
        return result

    handler._json({"task": handler.server.tasks.start(check_sync)}, HTTPStatus.ACCEPTED)


def _sync_health_get(handler: Any, srv: Any, _root: Path, _query: dict[str, list[str]]) -> None:
    ov = srv.sync_health.overview() if srv.account.load_machine() else {"problems": [], "channels": []}
    if any(c.get("failing_since") for c in ov.get("channels") or []) and getattr(handler.server, "wake_state_sync", None):
        handler.server.wake_state_sync()
    handler._json(ov)


def _config_get(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    state = {**srv.config_state(root), "sign_ins": handler._sign_ins_view()}
    if handler._is_owner():
        state["audit"] = handler.server.audit.recent(30)
    else:
        state["allowed_emails"] = [e for e in state["allowed_emails"] if e["email"] == handler._principal.get("email")]
        for owner_field in (
            "keys", "ollama_host", "email", "analytics", "webhook", "instructions",
            "machines", "firebase", "role_prompts", "menus", "desktop_notifications",
        ):
            state.pop(owner_field, None)
    state["viewer"] = {"role": handler._principal["role"], "email": handler._principal.get("email")}
    handler._json(state)


def _sign_ins_revoke(handler: Any, srv: Any, _root: Path, _query: dict[str, list[str]]) -> None:
    target = srv._text(handler._body(), "id", required=True, limit=40)
    if not handler._is_owner() and not any(x["id"] == target for x in handler._sign_ins_view()):
        handler._require_owner("end someone else's sign-in")
    if not handler.server.sign_ins.revoke(target):
        raise srv.UIError("That sign-in has already ended.", HTTPStatus.NOT_FOUND)
    handler._audit("sign_in_ended", sign_in=target)
    handler._json({"sign_ins": handler._sign_ins_view()})


def _config_allowed_email(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("change who can sign in")
    body = handler._body()
    result = srv.config_update(root, "allowed-email", body)
    handler.server.forget_allowed_emails()
    if body.get("op") == "remove":
        srv.account.revoke_authorized_account(str(body.get("email") or ""))
        handler.server.sign_ins.revoke_email(str(body.get("email") or ""))
    handler._audit("access_granted" if body.get("op") == "add" else "access_revoked", email=str(body.get("email") or "").lower())
    handler._json(result)


def _config_doc_get(handler: Any, srv: Any, root: Path, query: dict[str, list[str]]) -> None:
    wanted = (query.get("id") or [""])[0]
    entry = next((d for d in srv.doc_entries(root) if d["id"] == wanted), None)
    if not entry:
        raise srv.UIError("Document not found", HTTPStatus.NOT_FOUND)
    text = Path(entry["path"]).read_text(encoding="utf-8", errors="replace")[:srv.MAX_FILE_BYTES]
    handler._json({"name": entry["name"], "text": text})


def _config_webhook_route(handler: Any, srv: Any, root: Path, step: str) -> None:
    handler._require_owner("connect Slack alerts")
    body = handler._body()
    origin = handler.headers.get("Origin", "")
    if not origin or not handler._origin_allowed(origin):
        raise srv.UIError("Open Orchestrator at its registered HTTPS address to connect Slack.")
    session = hashlib.sha256(handler._principal["token"].encode()).hexdigest()
    try:
        if step == "authorize":
            handler._json({"url": srv.slack_alerts.start(root, origin, session)})
        else:
            srv.slack_alerts.complete(
                root, origin, session,
                srv._text(body, "state", limit=128),
                srv._text(body, "code", limit=4096),
                body.get("canceled") is True,
            )
            handler._json({"ok": True})
            handler._audit("slack_alerts_connected")
    except srv.slack_alerts.SlackError as exc:
        raise srv.UIError(str(exc)) from None


def _config_email_route(handler: Any, srv: Any, root: Path, step: str) -> None:
    handler._require_owner("manage email alerts")
    body = handler._body()
    origin = handler.headers.get("Origin", "")
    session = hashlib.sha256(handler._principal["token"].encode()).hexdigest()
    try:
        if step in ("authorize", "complete") and (not origin or not handler._origin_allowed(origin)):
            raise srv.UIError("Open Orchestrator in your browser and try again.")
        if step == "authorize":
            provider = srv._choice(body, "provider", list(srv.email_alerts.PROVIDERS))
            url = srv.email_alerts.start(root, provider, origin, session, srv._text(body, "sender", limit=254))
            handler._json({"url": url})
        elif step == "complete":
            srv.email_alerts.finish(
                root, srv._text(body, "state", limit=128), srv._text(body, "code", limit=4096),
                body.get("canceled") is True, session, origin,
            )
            handler._json({"ok": True})
        else:
            from orchestrator.scripts.notify import send_email_notification
            settings = srv.read_settings(root)

            def send_test() -> dict[str, bool]:
                try:
                    send_email_notification("Test email", "Orchestrator email alerts are working.", root=root, settings=settings, test=True)
                except srv.email_alerts.EmailError as exc:
                    raise srv.UIError(str(exc)) from None
                return {"ok": True}

            handler._json({"task": handler.server.tasks.start(send_test)}, HTTPStatus.ACCEPTED)
        handler._audit("email_settings", operation=step)
    except srv.email_alerts.EmailError as exc:
        raise srv.UIError(str(exc)) from None


def _config_section_post(handler: Any, srv: Any, root: Path, section: str) -> None:
    if section in srv.OWNER_ONLY_CONFIG:
        handler._require_owner(f"change {section.replace('-', ' ')} settings")
    res = srv.config_update(root, section, handler._body())
    if section == "archived-restore" and getattr(handler.server, "wake_state_sync", None):
        handler.server.wake_state_sync()
    handler._json(res)
    handler._audit("settings_changed", part=section)


def _workspace_open_post(handler: Any, _srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._open_workspace(handler._body(), root)


def _keychain_unlock_post(handler: Any, _srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._unlock_keychain(root, handler._body())


def _recovery_disk_space_get(handler: Any, srv: Any, root: Path, query: dict[str, list[str]]) -> None:
    from orchestrator import disk_space
    job_id = (query.get("job") or [""])[0]
    machine = (query.get("machine") or [""])[0]
    if remote := machine or handler._disk_recovery_remote(root, job_id):
        handler._json({"remote_machine": remote, "caches": []})
        return
    report = disk_space.status(root, srv.runtime_dir(root))
    report["os"] = sys.platform
    report["caches"] = []
    if query.get("caches") == ["1"]:
        handler._require_owner("list removable build caches")
        report["caches"] = disk_space.cache_candidates(root, min_bytes=disk_space.MIB)
    handler._json(report)


_EXACT_SYSTEM_ROUTES: dict[tuple[str, tuple[str, ...]], Any] = {
    ("GET", ("computers", "nearby")): _computers_nearby_get,
    ("POST", ("computer", "primary")): _computer_primary_post,
    ("POST", ("client-log",)): _client_log_post,
    ("GET", ("state",)): _state_get,
    ("POST", ("auth", "logout")): _auth_logout_post,
    ("POST", ("feedback",)): _feedback_post,
    ("GET", ("health",)): _health_get,
    ("GET", ("code-quality", "banner")): _code_quality_banner_get,
    ("POST", ("code-quality", "banner")): _code_quality_banner_post,
    ("GET", ("code-quality",)): _code_quality_get,
    ("GET", ("preflight",)): _preflight_get,
    ("GET", ("inbox",)): _inbox_get,
    ("POST", ("dependencies", "resolve")): _dependencies_resolve_post,
    ("GET", ("updates",)): _updates_get,
    ("POST", ("updates",)): _updates_post,
    ("POST", ("sync-health", "diagnose")): _sync_health_diagnose,
    ("GET", ("sync-health",)): _sync_health_get,
    ("GET", ("config",)): _config_get,
    ("POST", ("sign-ins", "revoke")): _sign_ins_revoke,
    ("POST", ("config", "allowed-email")): _config_allowed_email,
    ("GET", ("config", "doc")): _config_doc_get,
    ("POST", ("workspace", "open")): _workspace_open_post,
    ("POST", ("keychain", "unlock")): _keychain_unlock_post,
    ("GET", ("recovery", "disk-space")): _recovery_disk_space_get,
}


def _dispatch_config_param(handler: Any, srv: Any, root: Path, parts: list[str]) -> bool:
    if parts in (["config", "webhook", "authorize"], ["config", "webhook", "complete"]):
        _config_webhook_route(handler, srv, root, parts[-1])
        return True
    if parts in (["config", "email", "authorize"], ["config", "email", "complete"], ["config", "email", "test"]):
        _config_email_route(handler, srv, root, parts[-1])
        return True
    if len(parts) == 2 and parts[0] == "config":
        _config_section_post(handler, srv, root, parts[1])
        return True
    return False


def dispatch_system(handler: Any, srv: Any, root: Path, method: str, parts: list[str], query: dict[str, list[str]]) -> bool:
    fn = _EXACT_SYSTEM_ROUTES.get((method, tuple(parts)))
    if fn is not None:
        fn(handler, srv, root, query)
        return True
    if parts == ["connection"] and method in ("GET", "POST"):
        _connection_route(handler, srv, method)
        return True
    if parts in (["home-status"], ["home-status", "suggestions"]):
        _home_status_route(handler, srv, root, method, parts)
        return True
    if parts in (["blockers"], ["blockers", "clear-lock"]):
        _blockers_route(handler, srv, root, method, parts)
        return True
    if method == "POST" and parts[0] == "config":
        return _dispatch_config_param(handler, srv, root, parts)
    if method == "POST" and len(parts) == 2 and parts[0] == "recovery":
        handler._handle_recovery(root, parts[1], handler._body())
        return True
    return False
