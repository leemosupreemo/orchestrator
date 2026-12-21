"""Build delivery, signing, servers, test discovery/setup, previews, UX passes, and visual checks API routes."""
from __future__ import annotations

from http import HTTPStatus
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any


def _delivery_get(handler: Any, srv: Any, root: Path, query: dict[str, list[str]]) -> None:
    authed_email = str((getattr(handler, "_principal", None) or {}).get("email") or "").strip()
    handler._json(srv.delivery_overview(root, branch=(query.get("branch") or [None])[0], user_email=authed_email))


def _delivery_release_route(handler: Any, srv: Any, root: Path, method: str) -> None:
    handler._require_owner("create release tags")
    base = srv.base_branch(root, srv.read_settings(root))
    try:
        if method == "GET":
            handler._json(srv.releases.options(root, base))
            return
        body = handler._body()
        if not isinstance(body.get("push", False), bool):
            raise srv.UIError("'push' must be true or false")
        result = srv.releases.create(
            root, base,
            srv._text(body, "tag", required=True, limit=120),
            srv._text(body, "commit", required=True, limit=64),
            push=body.get("push", False),
        )
        handler._audit("release_tag", tag=result["tag"], commit=result["commit"], pushed=result["pushed"])
        handler._json(result)
    except srv.releases.ReleaseError as exc:
        raise srv.UIError(str(exc), HTTPStatus.CONFLICT) from exc


def _delivery_group_post(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    body = handler._body()
    name = srv._text(body, "name", required=True, limit=100).strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
        raise srv.UIError("Group name should only contain letters, numbers, hyphens, and underscores.")
    settings = srv.read_settings(root)
    current_groups = [g.strip() for g in str(settings.get("firebase_tester_groups", "")).split(",") if g.strip()]
    if name not in current_groups:
        current_groups.append(name)
        settings["firebase_tester_groups"] = ", ".join(current_groups)
        srv.write_settings(root, settings)
    if shutil.which("firebase"):
        try:
            subprocess.run(["firebase", "appdistribution:group:create", name, name], cwd=root, capture_output=True, timeout=15)
        except Exception:
            pass
    handler._json({"ok": True, "groups": current_groups, "created": name})


def _delivery_rerun_post(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    run_id = handler._body().get("run_id")
    if not isinstance(run_id, int) or isinstance(run_id, bool) or run_id <= 0:
        raise srv.UIError("Which run?")
    try:
        res = subprocess.run(["gh", "run", "rerun", str(run_id), "--failed"], cwd=root, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise srv.UIError(f"Couldn't reach GitHub: {exc}", HTTPStatus.BAD_GATEWAY)
    if res.returncode != 0:
        msg = (res.stderr or res.stdout).strip()
        raise srv.UIError(msg.splitlines()[-1][:200] if msg else "GitHub refused the re-run.", HTTPStatus.BAD_GATEWAY)
    srv._GH_CACHE.clear()
    handler._json({"ok": True})


def _delivery_target_post(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("change where builds are delivered")
    result = srv.save_delivery_target(root, handler._body())
    handler._audit("delivery_target_changed", root=str(root), platform=result["target"]["delivery_platform"])
    handler._json(result)


def _delivery_unity_ios_post(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("install Unity iOS Build Support")
    if handler._body().get("confirmed") is not True:
        raise srv.UIError("Confirm that you want to install Unity iOS Build Support.")
    config = srv.read_json_file(srv.runtime_dir(root) / "project.json")
    from orchestrator import delivery_setup
    try:
        task = handler.server.tasks.start(
            lambda: delivery_setup.install_unity_ios(root, config),
            exclusive="Unity iOS module install",
        )
    except srv.BusyError as exc:
        raise srv.UIError(str(exc), HTTPStatus.CONFLICT) from exc
    handler._json({"task": task}, HTTPStatus.ACCEPTED)
    handler._audit("unity_ios_install_started")


def _test_cases_get(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._json(srv.test_case_view(root, srv.test_case_lib.load_library(root)))


def _test_cases_post(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    body = handler._body()
    op = srv._choice(body, "op", ["create", "edit", "delete"])
    try:
        if op == "delete":
            case_id = str(body.get("id") or "").strip()
            if not case_id:
                raise srv.UIError("Which test case?")
            srv.test_case_lib.delete_library_case(root, case_id)
        else:
            payload = body.get("case") if isinstance(body.get("case"), dict) else body
            srv.test_case_lib.create_or_update_library_case(root, payload, is_new=(op == "create"))
    except (srv.test_case_lib.TestCaseError, ValueError) as exc:
        raise srv.UIError(str(exc))
    handler._json({"ok": True, **srv.test_case_view(root, srv.test_case_lib.load_library(root))})


def _tests_overview_get(handler: Any, srv: Any, root: Path, query: dict[str, list[str]]) -> None:
    data = dict(handler._tests(root, refresh=bool(query.get("refresh"))))
    data["suites"] = srv.with_last_runs(root, data.get("suites") or [])
    data["plans"] = srv.with_plan_last_runs(root, data.get("plans") or [])
    data["main_last"] = srv.read_json_file(srv._suite_runs_path(root)).get("all")
    if data.get("commands") or data.get("groups"):
        from orchestrator import test_commands, test_probe
        latest = test_commands.latest_results(srv.runtime_dir(root))
        data["commands"] = [{**c, "last": latest.get(c["name"])} for c in data.get("commands") or []]
        data["groups"] = [{**g, "last": latest.get(g.get("extra") or "")} for g in data.get("groups") or []]
        data["groups"] = test_probe.overlay(data["groups"], test_probe.read_cache(srv.runtime_dir(root)))
    if data.get("platforms", {}).get("platforms"):
        from orchestrator import line_coverage
        data["platforms"] = line_coverage.apply(data["platforms"], line_coverage.read_cache(srv.runtime_dir(root)))
    handler._json(data)


def _test_setup_get(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    from orchestrator import test_setup
    found = test_setup.suggest(root, srv.read_json_file(srv.runtime_dir(root) / "project.json"))
    handler._json({k: found[k] for k in ("test_command", "commands", "notes")})


def _test_setup_apply(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("change the project's test setup")
    from orchestrator import test_setup
    accept = [str(x) for x in (handler._body().get("accept") or []) if isinstance(x, str)][:50]
    changes, problems = test_setup.apply(root, srv.read_json_file(srv.runtime_dir(root) / "project.json"), accept)
    if problems:
        raise srv.UIError(" ".join(problems))
    if changes:
        srv.update_project_json(root, changes)
        handler.server.tests_cache = None
        handler._audit("test_setup_applied", root=str(root), changed=sorted(changes))
    handler._json({"saved": bool(changes), "changed": sorted(changes)})


def _test_commands_post(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("change the project's test commands")
    result = srv.save_test_command(root, handler._body())
    handler.server.tests_cache = None
    handler._audit("test_commands_changed", root=str(root))
    handler._json(result)


def _test_groups_post(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("change when tests run")
    body = handler._body()
    result = srv.save_test_group_mode(root, handler._tests(root).get("groups") or [], body)
    handler.server.tests_cache = None
    if result["changed"]:
        handler._audit("test_group_mode_changed", root=str(root), group=str(body.get("group")), mode=str(body.get("mode")))
    handler._json(result)


def _platforms_post(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("change the project's platforms")
    result = srv.save_platforms(root, handler._body())
    handler.server.tests_cache = None
    handler._audit("platforms_changed", root=str(root), automatic=result["automatic"])
    handler._json(result)


def _preview_get(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    ws_root = handler._workspace_root(root)
    srv.REMOTE_PREVIEWS.reap(root, srv.live_previews(root))
    handler._json({"preview": srv.project_preview(ws_root, project_root=root)})


def _preview_remote_post(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    branch = str(handler._body().get("branch") or "")
    live = next((p for p in srv.live_previews(root) if p.get("branch") == branch), None)
    if not live:
        raise srv.UIError("The live preview isn't running. Start it first.", HTTPStatus.CONFLICT)
    handler._json({"url": srv.REMOTE_PREVIEWS.open(root, live)})


def _preview_url_post(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("change what the preview shows")
    url = str(handler._body().get("url") or "").strip().rstrip("/")
    if url and not re.fullmatch(r"https?://(?:localhost|127\.0\.0\.1|\[::1\])(?::\d{1,5})?(?:/[^\s]*)?", url, re.I):
        raise srv.UIError("Use an address on this computer, like http://localhost:3000.")
    path = srv.runtime_dir(root) / "project.json"
    config = srv.read_json_file(path)
    if url:
        config["preview_url"] = url
    else:
        config.pop("preview_url", None)
    srv.write_json_file(path, config)
    handler._json({"preview": srv.project_preview(root)})


def _previews_shot_post(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._json({"path": srv.save_preview_shot(root, "", str(handler._body().get("image") or ""))})


def _previews_auto_post(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("change automatic previews")
    settings = srv.read_settings(root)
    settings["auto_preview"] = bool(handler._body().get("on"))
    srv.write_settings(root, settings)
    handler._audit("auto_preview", on=settings["auto_preview"])
    handler._json({"auto": settings["auto_preview"]})


def _signing_get(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._json(srv.signing_view(root))


def _signing_setup_get(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("look for a downloaded signing key")
    handler._json(srv.signing_setup_help(root))


def _signing_find_post(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("look for the signing key on your other computers")
    platform = srv._choice(handler._body(), "platform", ["ios", "android"])
    task = handler.server.tasks.start(lambda: srv.signing_find(root, platform or "ios"))
    handler._audit("signing_key_search", platform=platform)
    handler._json({"task": task}, HTTPStatus.ACCEPTED)


def _servers_job_readiness(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("check the servers needed by job tests")
    handler._json(srv.job_test_servers(root))


def _servers_start_for_job(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("start servers needed by job tests")
    from orchestrator import servers as server_tools
    needed = srv.job_test_servers(root)
    if not needed["servers"]:
        raise srv.UIError("No matching stopped server is available to start.")

    def start_job_servers() -> dict[str, Any]:
        messages: list[str] = []
        ok = server_tools.ensure_running(
            needed["servers"], server_tools.find(root),
            lambda machine: server_tools.LocalShell(root), messages.append,
        )
        return {"ok": ok, "message": " ".join(messages)}

    handler._json({"task": handler.server.tasks.start(start_job_servers)}, HTTPStatus.ACCEPTED)


def _servers_profile_readiness(handler: Any, srv: Any, root: Path, query: dict[str, list[str]]) -> None:
    handler._require_owner("check profile server setup")
    from orchestrator import profile_server, servers as server_tools
    machine = (query.get("machine") or ["local"])[0]
    server_id = (query.get("id") or [""])[0]
    found = next((s for s in server_tools.find(root) if s["id"] == server_id), None)
    if not found or not profile_server.supported(found):
        raise srv.UIError("That server does not support profile setup.")
    machines = srv.read_json_file(srv.runtime_dir(root) / "config" / "machines.json").get("machines", [])
    chosen = next((m for m in machines if isinstance(m, dict) and m.get("name") == machine), None) if machine != "local" else None
    if machine != "local" and chosen is None:
        raise srv.UIError("That computer isn't set up for servers.")
    target = server_tools.shell_for(root, chosen)
    handler._json(profile_server.readiness(target, profile_server.sources_for(root, target, machines)))


def _servers_get(handler: Any, srv: Any, root: Path, query: dict[str, list[str]]) -> None:
    handler._json(srv.servers_view(root, (query.get("machine") or [None])[0]))


def _servers_app_post(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("choose which servers start before a build is sent")
    result = srv.save_servers_for_app(root, handler._body())
    handler._audit("servers_for_app_changed", root=str(root), count=len(result["app"]))
    handler._json(result)


def _servers_logs_get(handler: Any, srv: Any, root: Path, query: dict[str, list[str]]) -> None:
    from orchestrator import servers as server_tools
    wanted = (query.get("id") or [""])[0]
    machine = (query.get("machine") or ["local"])[0]
    server = next((s for s in server_tools.find(root) if s["id"] == wanted), None)
    if server is None:
        raise srv.UIError("No such server.", HTTPStatus.NOT_FOUND)
    raw = srv.read_json_file(srv.runtime_dir(root) / "config" / "machines.json").get("machines", [])
    chosen = next((m for m in raw if isinstance(m, dict) and m.get("name") == machine), None) if machine != "local" else None
    handler._json({"logs": server_tools.logs(server, server_tools.shell_for(root, chosen))})


def _ux_passes_get(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._json({"passes": srv.ux_passes(root), "captures": srv.ux_captures(root), **srv.ui_review_settings(root)})


def _ui_review_post(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("change which screens are reviewed")
    handler._json(srv.save_ui_review(root, handler._body()))


def _visual_checks_get(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._json({"checks": srv.visual_checks_inventory(root)})


def _send_screenshot_file(handler: Any, target: Path | None) -> None:
    if not target:
        handler._error(HTTPStatus.NOT_FOUND, "Screenshot not found")
        return
    mime = "image/jpeg" if target.suffix.lower() == ".jpg" else "image/png"
    handler._send(HTTPStatus.OK, target.read_bytes(), mime, {})


def _dispatch_visual_or_ux_media(handler: Any, srv: Any, root: Path, parts: list[str]) -> bool:
    if len(parts) == 2 and parts[0] == "ux-pass":
        handler._json(srv.ux_pass_detail(root, parts[1]))
        return True
    if len(parts) == 4 and parts[0] == "ux-screens":
        _send_screenshot_file(handler, srv.ux_screen(root, parts[1], parts[2], parts[3]))
        return True
    if len(parts) >= 4 and parts[0] == "visual-checks" and parts[2] == "screenshots":
        _send_screenshot_file(handler, srv.visual_check_image(root, parts[1], parts[3]))
        return True
    if len(parts) >= 4 and parts[0] == "visual-checks" and parts[2] == "video":
        target = srv.visual_check_video(root, parts[1], parts[3])
        if not target:
            handler._error(HTTPStatus.NOT_FOUND, "Video not found")
            return True
        handler._send_media_file(target, "video/mp4")
        return True
    return False


_EXACT_DELIVERY_ROUTES: dict[tuple[str, tuple[str, ...]], Any] = {
    ("GET", ("delivery",)): _delivery_get,
    ("POST", ("delivery", "group")): _delivery_group_post,
    ("POST", ("delivery", "rerun")): _delivery_rerun_post,
    ("POST", ("delivery", "target")): _delivery_target_post,
    ("POST", ("delivery", "unity-ios")): _delivery_unity_ios_post,
    ("GET", ("test-cases",)): _test_cases_get,
    ("POST", ("test-cases",)): _test_cases_post,
    ("GET", ("tests",)): _tests_overview_get,
    ("GET", ("test-setup",)): _test_setup_get,
    ("POST", ("test-setup", "apply")): _test_setup_apply,
    ("POST", ("test-commands",)): _test_commands_post,
    ("POST", ("test-groups",)): _test_groups_post,
    ("POST", ("platforms",)): _platforms_post,
    ("GET", ("preview",)): _preview_get,
    ("POST", ("preview", "remote")): _preview_remote_post,
    ("POST", ("preview", "url")): _preview_url_post,
    ("POST", ("previews", "shot")): _previews_shot_post,
    ("POST", ("previews", "auto")): _previews_auto_post,
    ("GET", ("signing",)): _signing_get,
    ("GET", ("signing", "setup")): _signing_setup_get,
    ("POST", ("signing", "find")): _signing_find_post,
    ("GET", ("servers", "job-test-readiness")): _servers_job_readiness,
    ("POST", ("servers", "start-for-job")): _servers_start_for_job,
    ("GET", ("servers", "profile-readiness")): _servers_profile_readiness,
    ("GET", ("servers",)): _servers_get,
    ("POST", ("servers", "app")): _servers_app_post,
    ("GET", ("servers", "logs")): _servers_logs_get,
    ("GET", ("ux-pass",)): _ux_passes_get,
    ("POST", ("ui-review",)): _ui_review_post,
    ("GET", ("visual-checks",)): _visual_checks_get,
}


def dispatch_delivery(handler: Any, srv: Any, root: Path, method: str, parts: list[str], query: dict[str, list[str]]) -> bool:
    if method == "GET" and parts == ["tests", "gap-brief"]:
        handler._json(srv.test_gap_brief(
            root, (query.get("path") or [""])[0],
            (query.get("platform") or [""])[0], (query.get("uncovered") or [""])[0],
        ))
        return True
    if parts == ["delivery", "release"] and method in {"GET", "POST"}:
        _delivery_release_route(handler, srv, root, method)
        return True
    fn = _EXACT_DELIVERY_ROUTES.get((method, tuple(parts)))
    if fn is not None:
        fn(handler, srv, root, query)
        return True
    if method == "GET":
        return _dispatch_visual_or_ux_media(handler, srv, root, parts)
    return False
