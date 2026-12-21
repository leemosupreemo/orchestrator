"""Execution runs, interactive console, project chat, activity measures, and log API routes."""
from __future__ import annotations

from http import HTTPStatus
from pathlib import Path
import re
from typing import Any


def _activity_measures_get(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    from orchestrator import execution_measures, experience_loop, model_attempts
    jobs = [
        srv.read_json_file(p)
        for folder in (srv.jobs_dir(root), srv.jobs_dir(root) / "archive") if folder.is_dir()
        for p in sorted(folder.glob("*.json")) if not re.search(r"_task_\d+$", p.stem)
    ]
    attempts = model_attempts.summary(srv.runtime_dir(root) / "logs" / "model-attempts.jsonl")
    handler._json(execution_measures.measures(jobs, experience_loop.stored_lessons(root), attempts))


def _recent_logs_get(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._json({"logs": srv.recent_logs(root)})


def _devlogs_get(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._json({"pulls": srv.device_log_pulls(root), "sessions": handler._device_sessions(root)})


def _chat_get(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    models = srv.project_chat.ready_models(root)
    tiers = srv.free_only_tiers(root, srv.project_chat.chat_tiers(models))
    handler._json({
        "messages": srv.project_chat.messages(root),
        "tiers": tiers,
        "default": srv.project_chat.default_tier(tiers),
        "needs_check": srv.project_chat.needs_check(tiers),
        "problems": srv.project_chat.provider_problems(models),
    })


def _chat_check(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    models, server = srv.project_chat.ready_models(root), handler.server

    def work() -> dict[str, Any]:
        tiers = srv.project_chat.check_tiers(models, lambda m: srv.probe_model(server, root, m))
        return {"tiers": tiers, "problems": srv.project_chat.provider_problems(models)}

    handler._json({"task": handler.server.tasks.start(work)}, HTTPStatus.ACCEPTED)


def _chat_ask(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    body = handler._body()
    tier = str(body.get("tier") or "")
    try:
        question = srv.project_chat.check_question(str(body.get("message") or ""))
        tiers = srv.free_only_tiers(root, srv.project_chat.chat_tiers(srv.project_chat.ready_models(root)))
        if tier not in srv.project_chat.TIERS or not tiers[tier]["available"]:
            raise srv.project_chat.ChatError((tiers.get(tier) or {}).get("reason") or "Choose Free, Balanced or Complex.")
    except srv.project_chat.ChatError as exc:
        raise srv.UIError(str(exc))
    jobs, name, server = srv.list_jobs(root), srv.project_display_name(root), handler.server

    def work(progress: Any) -> dict[str, Any]:
        llm = lambda prompt, models: srv.chat_call(server, root, prompt, models, progress=progress)
        try:
            return {"messages": srv.project_chat.ask(root, question, tier, llm, tiers, jobs, name)}
        except srv.project_chat.ChatError as exc:
            raise srv.UIError(str(exc))

    handler._json({"task": handler.server.tasks.start(work, progress=True)}, HTTPStatus.ACCEPTED)


def _chat_clear(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    srv.project_chat.clear(root)
    handler._json({"ok": True, "messages": []})


def _runs_list(handler: Any, _srv: Any, _root: Path, _query: dict[str, list[str]]) -> None:
    handler._json({"runs": handler._sessions_view()})


def _runs_history(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("read earlier run logs")
    live = {r["id"] for r in handler._sessions_view()}
    handler._json({"runs": [r for r in srv.run_history(root) if r["id"] not in live]})


def _runs_start(handler: Any, _srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._start_run(handler._body(), root)


def _console_start(handler: Any, _srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._console_start(handler._body(), root)


def _console_get(handler: Any, sid: str) -> None:
    handler._require_owner("access developer console")
    session = handler.server.sessions.get(sid)
    session.reconcile()
    session.touch_client()
    handler._json({"session": session.summary(), "foreground_busy": session.foreground_busy()})


def _console_act(handler: Any, sid: str, op: str) -> None:
    handler._require_owner("access developer console")
    if op == "close":
        handler._body()
        closed = handler.server.sessions.close_session(sid, reason="user")
        handler._json({"ok": True, "closed": closed})
        return
    session = handler.server.sessions.get(sid)
    handler._body()
    if op == "heartbeat":
        session.touch_client()
    else:
        session.mark_client_disconnected()
    handler._json({"ok": True, "running": session.running})


_EXACT_RUN_ROUTES: dict[tuple[str, tuple[str, ...]], Any] = {
    ("GET", ("recent-logs",)): _recent_logs_get,
    ("GET", ("devlogs",)): _devlogs_get,
    ("GET", ("chat",)): _chat_get,
    ("POST", ("chat", "check")): _chat_check,
    ("POST", ("chat",)): _chat_ask,
    ("POST", ("chat", "clear")): _chat_clear,
    ("GET", ("runs",)): _runs_list,
    ("GET", ("runs", "history")): _runs_history,
    ("POST", ("runs",)): _runs_start,
    ("POST", ("console", "start")): _console_start,
}


def dispatch_runs(handler: Any, srv: Any, root: Path, method: str, parts: list[str], query: dict[str, list[str]]) -> bool:
    if method == "GET" and parts == ["activity", "measures"]:
        _activity_measures_get(handler, srv, root, query)
        return True
    fn = _EXACT_RUN_ROUTES.get((method, tuple(parts)))
    if fn is not None:
        fn(handler, srv, root, query)
        return True
    if method == "GET" and len(parts) == 2 and parts[0] == "console":
        _console_get(handler, parts[1])
        return True
    if method == "POST" and len(parts) == 3 and parts[0] == "console" and parts[2] in ("heartbeat", "disconnect", "close"):
        _console_act(handler, parts[1], parts[2])
        return True
    if len(parts) == 3 and parts[0] == "runs":
        handler._run_op(method, parts[1], parts[2], query, root)
        return True
    return False
