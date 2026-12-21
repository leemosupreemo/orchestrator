"""Product, architecture, features, epics, decisions, docs, analytics, learning, workflow, and package routes."""
from __future__ import annotations

from datetime import datetime
from http import HTTPStatus
from pathlib import Path
import time
from typing import Any


def _learning_get(handler: Any, _srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    from orchestrator import project_learning
    handler._json({"suggestions": project_learning.suggestions(root) if handler._is_owner() else []})


def _learning_act(handler: Any, srv: Any, root: Path, op: str) -> None:
    from orchestrator import project_learning
    handler._require_owner("change the project's instructions")
    body = handler._body()
    lesson = str(body.get("id") or "")
    try:
        if op == "promote":
            done = project_learning.promote(root, lesson, str(body.get("text") or ""))
        elif op == "remove":
            done = project_learning.remove(root, lesson)
        else:
            workflow = str(body.get("workflow") or "")[:100]
            project_learning.settle(root, lesson, "promoted" if workflow else "dismissed", workflow)
            done = {"ok": True}
    except project_learning.LearningError as exc:
        raise srv.UIError(str(exc))
    handler._audit(f"learning_{op}", lesson=lesson)
    handler._json(done)


def _workflows_get(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._json({"workflows": srv.workflows.available(root, personal=handler._is_owner())})


def _workflows_write(handler: Any, srv: Any, root: Path, is_delete: bool) -> None:
    handler._require_owner("change workflows")
    body = handler._body()
    scope = str(body.get("scope") or "")
    try:
        if is_delete:
            srv.workflows.delete(root, scope, str(body.get("id") or ""))
            handler._json({"ok": True})
        else:
            saved = srv.workflows.save(root, scope, body.get("workflow"), replace=bool(body.get("replace")))
            handler._json({"workflow": saved}, HTTPStatus.CREATED)
    except srv.workflows.WorkflowError as exc:
        raise srv.UIError(str(exc))
    if scope == "project" and getattr(handler.server, "_state_sync_running", False):
        handler.server.wake_state_sync()


def _analytics_get(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._json(srv.analytics_overview(root))


def _analytics_plan(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    plan = srv.analytics.tracking_plan(srv.feature_store.load(srv.runtime_dir(root)))
    target = root / "docs" / "analytics" / "tracking-plan.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(plan, encoding="utf-8")
    handler._json({"ok": True, "path": str(target.relative_to(root))})


def _docs_write_file(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("edit project documentation")
    body = handler._body()
    try:
        saved = srv.project_docs.write_project_file(root, str(body.get("path") or ""), str(body.get("markdown") or ""))
    except srv.project_docs.DocsError as exc:
        raise srv.UIError(str(exc), HTTPStatus.BAD_REQUEST)
    handler._json({"ok": True, "path": saved})


def _docs_get_route(handler: Any, srv: Any, root: Path, parts: list[str], query: dict[str, list[str]]) -> None:
    try:
        if parts == ["docs"]:
            handler._json(srv.docs_index(root))
        elif len(parts) == 3 and parts[1] == "job":
            title, md = srv.docs_job_markdown(root, parts[2])
            handler._json({"title": title, "markdown": md})
        elif len(parts) == 3 and parts[1] == "feature":
            title, md = srv.docs_feature_markdown(root, parts[2])
            handler._json({"title": title, "markdown": md})
        elif parts == ["docs", "file"]:
            rel = (query.get("path") or [""])[0]
            md = srv.project_docs.read_project_file(root, rel)
            title = next((f["title"] for f in srv.project_docs.project_files(root) if f["path"] == rel), rel)
            handler._json({"path": rel, "title": title, "markdown": md})
        elif parts == ["docs", "export"]:
            handler._json({"markdown": srv.docs_export(root), "name": f"{srv.project_display_name(root)}-documentation.md"})
        else:
            raise srv.UIError("Not found", HTTPStatus.NOT_FOUND)
    except srv.project_docs.DocsError as exc:
        raise srv.UIError(str(exc), HTTPStatus.NOT_FOUND)


def _features_get(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._json({**srv.features_overview(root), "plan": handler.server.plan_view(root)})


def _features_create(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    body = handler._body()
    try:
        srv.feature_store.create(
            srv.runtime_dir(root), str(body.get("name") or ""), str(body.get("summary") or ""),
            body.get("paths"), body.get("depends_on"), str(body.get("serves") or ""),
        )
    except srv.feature_store.FeatureError as exc:
        raise srv.UIError(str(exc))
    handler._json(srv.features_overview(root))


def _features_restore(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    body = handler._body()
    try:
        feature = srv.feature_store.restore(srv.runtime_dir(root), body.get("feature"))
    except srv.feature_store.FeatureError as exc:
        raise srv.UIError(str(exc))
    for job_id in [j for j in (body.get("jobs") or []) if isinstance(j, str)][:500]:
        try:
            job_path = srv.resolve_job_path(root, job_id)
            srv.update_job_file(job_path, lambda job: {**job, "feature": feature["id"]} if job and not job.get("feature") else job)
        except srv.UIError as exc:
            if exc.status != HTTPStatus.NOT_FOUND:
                raise
    handler._json(srv.features_overview(root))


def _features_update(handler: Any, srv: Any, root: Path, feature_id: str) -> None:
    body = handler._body()
    try:
        if "status" in body:
            evidence = srv.completion_evidence(root, feature_id) if body["status"] == "complete" else None
            srv.feature_store.set_status(srv.runtime_dir(root), feature_id, str(body["status"]), evidence=evidence)
        fields = {k: body[k] for k in ("name", "summary", "paths", "depends_on", "serves") if k in body}
        if fields:
            srv.feature_store.update(srv.runtime_dir(root), feature_id, **fields)
    except srv.feature_store.FeatureError as exc:
        raise srv.UIError(str(exc), HTTPStatus.NOT_FOUND if "not found" in str(exc) else HTTPStatus.BAD_REQUEST)
    handler._json(srv.features_overview(root))


def _features_delete(handler: Any, srv: Any, root: Path, feature_id: str) -> None:
    record = next((f for f in srv.feature_store.load(srv.runtime_dir(root)) if f["id"] == feature_id), None)
    try:
        srv.feature_store.delete(srv.runtime_dir(root), feature_id)
    except srv.feature_store.FeatureError as exc:
        raise srv.UIError(str(exc), HTTPStatus.NOT_FOUND)
    moved: list[str] = []
    for path in srv.jobs_dir(root).glob("*.json"):
        if srv.read_json_file(path).get("feature") != feature_id:
            continue

        def clear_feature(job: dict[str, Any], stem: str = path.stem) -> None:
            if job.get("feature") == feature_id:
                job.pop("feature")
                moved.append(stem)

        try:
            srv.update_job_file(path, clear_feature)
        except srv.UIError as exc:
            if exc.status != HTTPStatus.NOT_FOUND:
                raise
    handler._json({**srv.features_overview(root), "undo": {"feature": record, "jobs": moved}})


def _feature_kpi_suggest(handler: Any, srv: Any, root: Path, feature_id: str) -> None:
    handler._body()
    rt = srv.runtime_dir(root)
    feature = next((f for f in srv.feature_store.load(rt) if f["id"] == feature_id), None)
    if feature is None:
        raise srv.UIError("Feature not found", HTTPStatus.NOT_FOUND)
    try:
        titles = [str(j.get("title") or "") for j in srv.list_jobs(root) if j.get("feature") == feature["id"]]
    except Exception:
        titles = []
    request = srv.kpi_suggest.prompt(feature, srv.prd_doc.context_block(root, "planner"), [t for t in titles if t])

    def work() -> dict[str, Any]:
        try:
            return srv.kpi_suggest.parse(handler._model_call(root, request, timeout=150), feature)
        except srv.kpi_suggest.KpiSuggestError:
            try:
                return srv.kpi_suggest.parse(handler._model_call(root, request + srv.kpi_suggest.REMINDER, timeout=150), feature)
            except srv.kpi_suggest.KpiSuggestError as exc:
                raise srv.UIError(f"{exc} Try again, or add the KPI yourself.", HTTPStatus.BAD_GATEWAY)

    handler._json({"task": handler.server.tasks.start(work)}, HTTPStatus.ACCEPTED)


def _feature_kpi_mutate(handler: Any, srv: Any, root: Path, feature_id: str) -> None:
    body = handler._body()
    op = srv._choice(body, "op", ["add", "update", "delete", "measure", "restore"])
    rt = srv.runtime_dir(root)
    kpi_id = str(body.get("kpi") or "")
    try:
        if op == "add":
            srv.feature_store.kpi_add(rt, feature_id, body)
        elif op == "update":
            srv.feature_store.kpi_update(rt, feature_id, kpi_id, body)
        elif op == "delete":
            gone = next((k for f in srv.feature_store.load(rt) if f["id"] == feature_id for k in f.get("kpis", []) if k["id"] == kpi_id), None)
            srv.feature_store.kpi_delete(rt, feature_id, kpi_id)
            handler._json({**srv.analytics_overview(root), "undo": {"kpi": gone}})
            return
        elif op == "restore":
            srv.feature_store.kpi_restore(rt, feature_id, body.get("kpi") if isinstance(body.get("kpi"), dict) else {})
        else:
            srv.feature_store.kpi_measure(rt, feature_id, kpi_id, body.get("value"), str(body.get("note") or ""), str(body.get("decision") or ""))
    except srv.feature_store.FeatureError as exc:
        raise srv.UIError(str(exc), HTTPStatus.NOT_FOUND if "not found" in str(exc) else HTTPStatus.BAD_REQUEST)
    handler._json(srv.analytics_overview(root))


def _feature_waiver(handler: Any, srv: Any, root: Path, feature_id: str) -> None:
    try:
        srv.feature_store.waive_integration(srv.runtime_dir(root), feature_id, str(handler._body().get("reason") or ""))
    except srv.feature_store.FeatureError as exc:
        raise srv.UIError(str(exc), HTTPStatus.NOT_FOUND if "not found" in str(exc) else HTTPStatus.BAD_REQUEST)
    handler._audit("integration_failure_set_aside", feature=feature_id)
    handler._json(srv.features_overview(root))


def _milestones_get(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._json(srv.milestones_overview(root))


def _milestones_act(handler: Any, srv: Any, root: Path, milestone_id: str, action: str) -> None:
    body = handler._body()
    try:
        if action == "demonstrate":
            srv.milestone_store.record_demonstration(
                srv.runtime_dir(root), milestone_id, str(body.get("evidence") or ""),
                "you", body.get("improvements"), criteria=body.get("criteria"),
            )
        else:
            srv.milestone_store.add_improvements(srv.runtime_dir(root), milestone_id, body.get("improvements") or body.get("text"))
    except srv.milestone_store.MilestoneError as exc:
        raise srv.UIError(str(exc), HTTPStatus.NOT_FOUND if str(exc).startswith("No milestone named") else HTTPStatus.BAD_REQUEST)
    handler._audit("milestone_" + action, milestone=milestone_id)
    handler._json(srv.milestones_overview(root))


def _plan_run_get(handler: Any, _srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._json({"plan": handler.server.plan_view(root)})


def _plan_run_start(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    body = handler._body()
    chosen = body.get("features")
    if not isinstance(chosen, list):
        rolled = srv.feature_store.rollup(
            srv.feature_store.load(srv.runtime_dir(root)),
            srv.list_jobs(root) + srv.archived_feature_jobs(root),
        )
        chosen = [f["id"] for f in sorted(rolled, key=lambda f: f["layer"]) if f["status"] == "planned" and not f["jobs_total"]]
    try:
        with handler.server._plan_lock:
            srv.plan_run.start(
                srv.runtime_dir(root), [str(c) for c in chosen],
                srv.feature_store.load(srv.runtime_dir(root)), body.get("auto_approve") is True,
            )
    except srv.plan_run.PlanRunError as exc:
        raise srv.UIError(str(exc))
    handler._audit("plan_run_started", features=len(chosen))
    handler._json({"plan": handler.server.plan_tick() or handler.server.plan_view(root)}, HTTPStatus.CREATED)


def _plan_run_control(handler: Any, srv: Any, root: Path, op: str) -> None:
    body = handler._body()
    with handler.server._plan_lock:
        run = srv.plan_run.load(srv.runtime_dir(root))
        if not run:
            raise srv.UIError("No plan is being built.", HTTPStatus.NOT_FOUND)
        if op == "stop":
            srv.plan_run.clear(srv.runtime_dir(root))
        else:
            run["paused"] = body.get("paused") is True
            if not run["paused"]:
                alive = handler.server._planning_alive(run.get("starting") or {})
                run["starting"] = {
                    fid: entry for fid, entry in (run.get("starting") or {}).items()
                    if alive[fid] and time.time() - float(entry.get("at", 0)) < srv.plan_run.STARTING_TIMEOUT
                }
            srv.plan_run.save(srv.runtime_dir(root), run)
    stopped = op == "stop"
    plan = None if stopped else (handler.server.plan_tick() if not run["paused"] else None) or handler.server.plan_view(root)
    handler._json({"plan": plan})


def _decisions_optional(handler: Any, srv: Any, root: Path, query: dict[str, list[str]]) -> None:
    job_id = str((query.get("job") or [""])[0] or "").strip()
    handler._json(srv._optional_questions_payload(root, job_id=job_id))


def _decisions_answer(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    body = handler._body()
    handler._json(srv.answer_optional_decision(
        root,
        decision_id=str(body.get("id") or ""),
        answer=str(body.get("answer") or ""),
        job_id=str(body.get("job_id") or ""),
        retry=body.get("retry") is True,
    ))


def _decisions_dismiss(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    body = handler._body()
    decision_id = str(body.get("id") or "").strip()
    job_id = str(body.get("job_id") or "").strip()
    dismiss_all = body.get("all") is True or str(body.get("scope") or "").strip().lower() == "optional"
    rt = srv.decision_store.runtime_for(root)
    if dismiss_all:
        closed = srv.decision_store.dismiss_all_optional(rt, job_id=job_id)
        if closed:
            srv.epic_store.answered(srv.runtime_dir(root), [d.get("question", "") for d in closed if d.get("question")])
        handler._json({"dismissed": [d["id"] for d in closed], "dismissed_count": len(closed), **srv._optional_questions_payload(root, job_id=job_id)})
        return
    if not decision_id:
        raise srv.UIError("Provide a decision id.")
    try:
        saved = srv.decision_store.dismiss(rt, decision_id)
    except srv.decision_store.DecisionError as exc:
        raise srv.UIError(str(exc), HTTPStatus.BAD_REQUEST)
    srv.epic_store.answered(srv.runtime_dir(root), [saved.get("question", "")])
    handler._json({"decision": saved, **srv._optional_questions_payload(root, job_id=job_id)})


def _epics_get(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._json(srv.epics_overview(root))


def _epics_breakdown(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    body = handler._body()
    technique = str(body.get("technique") or "")
    if technique and technique not in srv.feature_map.TECHNIQUES:
        raise srv.UIError("Choose story map, work breakdown or short list, or let Orchestrator choose.")
    prd_text = srv.prd_doc.Prd(root, srv.runtime_dir(root)).read() or ""
    if not srv.prd_doc.is_filled_doc(prd_text):
        raise srv.UIError("Write the product requirements first (Product), so there's something to break down.")
    existing = srv.feature_store.load(srv.runtime_dir(root))
    source_folder = srv.prd_doc.asset_folder(root, "source")
    source_text = (
        "\n\n".join(
            (srv.read_limited(p) or "") for p in sorted(source_folder.glob("*"))
            if p.suffix.lower() in {".md", ".markdown", ".txt"} and p.is_file()
        )[:30000]
        if source_folder.is_dir() else ""
    )
    level = srv.feature_map.detail_level(prd_text, len(source_text))
    commits = srv.git(root, "log", "--format=%s", "-n", "40").splitlines()
    request = srv.feature_map.prompt(
        prd_text, existing, srv.prd_doc.project_digest(root, commits), level, source_text, technique,
        decided=srv.epic_store.load(srv.runtime_dir(root))["epics"], code=srv.prd_doc.code_tree(root),
    )

    def work() -> dict[str, Any]:
        try:
            proposal = srv.feature_map.parse(handler._model_call(root, request, timeout=240), existing, level, technique)
        except srv.feature_map.FeatureMapError:
            proposal = srv.feature_map.parse(handler._model_call(root, request + srv.prd_doc.FORMAT_REMINDER, timeout=240), existing, level, technique)
        return srv.feature_map.check_evidence(proposal, root)

    def commit(proposal: dict[str, Any]) -> dict[str, Any]:
        try:
            srv.epic_store.add_suggestions(srv.runtime_dir(root), proposal)
        except srv.epic_store.EpicError as exc:
            raise srv.UIError(str(exc))
        return srv.epics_overview(root)

    handler._json({"task": handler.server.tasks.start(work, commit)}, HTTPStatus.ACCEPTED)


def _collect_epic_answers(srv: Any, raw_answers: Any) -> tuple[dict[str, list[str]], list[str]]:
    by_section: dict[str, list[str]] = {}
    done: list[str] = []
    items = raw_answers if isinstance(raw_answers, list) else []
    for item in items[:12]:
        if not isinstance(item, dict):
            continue
        answer = " ".join(str(item.get("answer") or "").split())[:1000]
        question = " ".join(str(item.get("question") or "").split())[:300]
        section = str(item.get("section") or "features")
        if section not in srv.prd_doc.BY_ID:
            raise srv.UIError("Choose where each answer goes.")
        if answer and question:
            by_section.setdefault(section, []).append(f"- {question} → {answer}")
            done.append(question)
    if not done:
        raise srv.UIError("Write an answer to at least one question.")
    return by_section, done


def _epics_answers(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    body = handler._body()
    doc = srv.prd_doc.Prd(root, srv.runtime_dir(root))
    text = doc.read() or srv.prd_doc.template()
    by_section, done = _collect_epic_answers(srv, body.get("answers"))
    for section, lines in by_section.items():
        text = srv.prd_doc.append_to_section(text, section, lines)
    try:
        suffix = "" if len(done) == 1 else "s"
        doc.write(text, "answers", f"Answered {len(done)} breakdown question{suffix}")
    except srv.prd_doc.PrdError as exc:
        raise srv.UIError(str(exc))
    srv.epic_store.answered(srv.runtime_dir(root), done)
    handler._json(srv.epics_overview(root))


def _epics_decide(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    body = handler._body()
    ids = [str(i) for i in body.get("ids") or [] if isinstance(i, str)][:100]
    decision = srv._choice(body, "decision", ["approve", "decline", "restore"])
    also: list[str] = []
    try:
        if decision == "approve":
            approved = srv.epic_store.approve(srv.runtime_dir(root), ids)
            also = [e["name"] for e in approved if e["id"] not in ids]
        elif decision == "decline":
            srv.epic_store.decline(srv.runtime_dir(root), ids)
        else:
            srv.epic_store.restore(srv.runtime_dir(root), ids)
    except srv.epic_store.EpicError as exc:
        raise srv.UIError(str(exc))
    handler._json({**srv.epics_overview(root), "also_approved": also})


def _epics_jira_project(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("choose the Jira project for epics")
    project = str(handler._body().get("project") or "").strip().upper()
    if not srv.integrations.Jira.PROJECT.match(project):
        raise srv.UIError("A Jira project key is capital letters and digits, like ABC.")
    srv.jira_for_epics(root)
    settings = srv.read_settings(root)
    settings["integrations"]["jira"]["project"] = project
    srv.write_settings(root, settings)
    handler._audit("settings_changed", part="integrations")
    handler._json(srv.epics_overview(root))


def _epics_jira_list(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("read epics from Jira")
    jira = srv.jira_for_epics(root)
    have = {(e.get("jira") or {}).get("key") for e in srv.epic_store.load(srv.runtime_dir(root))["epics"]}
    try:
        found = [i for i in jira.list_epics() if i["key"] not in have]
    except srv.integrations.IntegrationError as exc:
        raise srv.integration_error(exc, root, "jira")
    handler._json({"epics": found, "project": jira.c.get("project", "")})


def _epics_jira_import(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("import epics from Jira")
    keys = {str(k).upper() for k in handler._body().get("keys") or [] if isinstance(k, str)}
    if not keys:
        raise srv.UIError("Choose at least one Jira epic.")
    try:
        found = [i for i in srv.jira_for_epics(root).list_epics() if i["key"] in keys]
        if not found:
            raise srv.UIError("Those epics weren't found in the Jira project. Refresh the list.")
        srv.epic_store.import_issues(srv.runtime_dir(root), found)
    except srv.integrations.IntegrationError as exc:
        raise srv.integration_error(exc, root, "jira")
    except srv.epic_store.EpicError as exc:
        raise srv.UIError(str(exc))
    handler._audit("epics_imported_from_jira", count=len(found))
    handler._json(srv.epics_overview(root))


def _epics_jira_send(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._require_owner("create epics in Jira")
    ids = {str(i) for i in handler._body().get("ids") or [] if isinstance(i, str)}
    jira = srv.jira_for_epics(root)
    todo = [
        e for e in srv.epic_store.load(srv.runtime_dir(root))["epics"]
        if e["status"] == "approved" and not e.get("jira") and (not ids or e["id"] in ids)
    ]
    if not todo:
        raise srv.UIError("Every approved epic is already in Jira.")
    try:
        jira.project_key()
    except srv.integrations.IntegrationError as exc:
        raise srv.UIError(str(exc))
    sent, errors = [], []
    for epic in todo:
        try:
            made = jira.create_epic(epic["name"], srv.epic_store.brief(epic, heading=False).strip())
            srv.epic_store.link_jira(srv.runtime_dir(root), epic["id"], made.ref, made.url)
            sent.append(made.ref)
        except srv.integrations.IntegrationError as exc:
            errors.append(f"{epic['name']}: {srv.integration_error(exc, root, 'jira')}")
            if isinstance(exc, srv.integrations.RejectedCredentials):
                break
    handler._audit("epics_sent_to_jira", count=len(sent))
    handler._json({**srv.epics_overview(root), "sent": sent, "errors": errors})


def _architecture_audit(handler: Any, srv: Any, root: Path) -> None:
    record = srv.architecture.load_decision(root)
    if not record:
        raise srv.UIError("There's no architecture to check against yet.")
    prompt = srv.architecture.audit_prompt(record, srv.architecture.evidence(root), srv.recent_job_changes(root))
    version = str(record.get("version") or "")
    allow = srv.free_models_allowed(root)
    if allow == []:
        raise srv.UIError("This project uses free AI only, and no free model is ready on this computer.")

    def audit_work() -> dict[str, Any]:
        try:
            found = srv.architecture.parse_audit(
                handler._model_call(root, prompt, timeout=240, allow=allow),
                version, datetime.now().isoformat(timespec="seconds"),
            )
        except ValueError as exc:
            raise srv.UIError(f"The alignment check couldn't be read: {exc}", HTTPStatus.BAD_GATEWAY)
        srv.architecture.save_audit(srv.runtime_dir(root), found)
        return found

    handler._json({"task": handler.server.tasks.start(audit_work)}, HTTPStatus.ACCEPTED)


def _architecture_edit(handler: Any, srv: Any, root: Path) -> None:
    handler._require_owner("decide the architecture")
    body = handler._body()
    rt = srv.runtime_dir(root)
    proposal = srv.architecture.load_proposal(rt)
    if not proposal:
        raise srv.UIError("There's no proposal to change. Ask for one first.", HTTPStatus.NOT_FOUND)
    allowed_keys = ("chosen", "language", "framework", "build_command", "test_command", "summary")
    try:
        edited = srv.architecture.edit_proposal(proposal, {k: v for k, v in body.items() if k in allowed_keys})
        srv.architecture.save_proposal(rt, edited)
    except srv.architecture.ArchitectureError as exc:
        raise srv.UIError(str(exc))
    handler._json(srv.architecture_view(root))


def _architecture_get_route(handler: Any, srv: Any, root: Path, parts: list[str]) -> bool:
    if parts == ["architecture"]:
        handler._json(srv.architecture_view(root))
        return True
    if parts == ["architecture", "summary"]:
        prd_text = srv.prd_doc.Prd(root, srv.runtime_dir(root)).read() or ""
        waiting = srv.architecture.load_proposal(srv.runtime_dir(root)) is not None
        handler._json({**srv.architecture.summary(root, prd_text), "proposal_waiting": waiting})
        return True
    return False


def _architecture_post_route(handler: Any, srv: Any, root: Path, parts: list[str]) -> bool:
    if parts == ["architecture", "propose"]:
        handler._require_owner("decide the architecture")
        body = handler._body()
        feedback = str(body.get("feedback") or "")[:srv.architecture.MAX_FEEDBACK_CHARS]
        mode = str(body.get("mode") or "")
        if mode and mode not in srv.architecture.MODES:
            raise srv.UIError("Unknown kind of architecture change.")
        work, commit = srv.architecture_review_job(root, lambda r, prompt, **kw: handler._research_call(r, prompt, **kw), feedback, mode)
        handler._json({"task": handler.server.tasks.start(work, commit, progress=True)}, HTTPStatus.ACCEPTED)
    elif parts == ["architecture", "audit"]:
        _architecture_audit(handler, srv, root)
    elif parts == ["architecture", "edit"]:
        _architecture_edit(handler, srv, root)
    elif parts == ["architecture", "approve"]:
        handler._require_owner("decide the architecture")
        handler._body()
        handler._json(srv.approve_architecture(root))
    elif parts == ["architecture", "skip"]:
        handler._require_owner("decide the architecture")
        handler._body()
        handler._json(srv.skip_architecture(root))
    elif parts == ["architecture", "discard"]:
        handler._require_owner("decide the architecture")
        handler._body()
        srv.architecture.clear_proposal(srv.runtime_dir(root))
        handler._json(srv.architecture_view(root))
    else:
        return False
    return True


def _packages_get(handler: Any, _srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._json(handler._packages_view(root))


def _packages_lookup(handler: Any, srv: Any, root: Path, query: dict[str, list[str]]) -> None:
    try:
        ecosystems = [i["ecosystem"] for i in srv.package_store.detect(root)]
        found = srv.package_lookup.lookup((query.get("url") or [""])[0][:500], ecosystems)
    except srv.package_lookup.PackageLookupError as exc:
        raise srv.UIError(str(exc)) from exc
    handler._json(found)


def _packages_mutate(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    body = handler._body()
    op = srv._choice(body, "op", ["add", "update", "status", "remove", "auto"])
    rt = srv.runtime_dir(root)
    try:
        if op == "auto":
            srv.package_store.set_auto(rt, bool(body.get("enabled")))
        elif op == "add":
            srv.package_store.add(rt, body, [i["ecosystem"] for i in srv.package_store.detect(root)])
        elif op == "update":
            srv.package_store.update(rt, str(body.get("id") or ""), body)
        elif op == "status":
            srv.package_store.set_status(rt, str(body.get("id") or ""), str(body.get("status") or ""))
        else:
            srv.package_store.remove(rt, str(body.get("id") or ""))
    except srv.package_store.PackageError as exc:
        raise srv.UIError(str(exc), HTTPStatus.NOT_FOUND if "isn't in the list" in str(exc) else HTTPStatus.BAD_REQUEST)
    handler._json(handler._packages_view(root))


def _packages_review(handler: Any, srv: Any, root: Path, _query: dict[str, list[str]]) -> None:
    handler._body()
    work, commit = srv.package_review_job(handler.server, root, lambda r, prompt, **kw: handler._research_call(r, prompt, **kw))
    handler._json({"task": handler.server.tasks.start(work, commit, progress=True)}, HTTPStatus.ACCEPTED)


_EXACT_PLANNING_ROUTES: dict[tuple[str, tuple[str, ...]], Any] = {
    ("GET", ("learning",)): _learning_get,
    ("GET", ("workflows",)): _workflows_get,
    ("GET", ("analytics",)): _analytics_get,
    ("POST", ("analytics", "plan")): _analytics_plan,
    ("POST", ("docs", "file")): _docs_write_file,
    ("GET", ("features",)): _features_get,
    ("POST", ("features",)): _features_create,
    ("POST", ("features", "restore")): _features_restore,
    ("GET", ("milestones",)): _milestones_get,
    ("GET", ("plan-run",)): _plan_run_get,
    ("POST", ("plan-run",)): _plan_run_start,
    ("GET", ("decisions", "optional")): _decisions_optional,
    ("POST", ("decisions", "answer")): _decisions_answer,
    ("POST", ("decisions", "dismiss")): _decisions_dismiss,
    ("GET", ("epics",)): _epics_get,
    ("POST", ("epics", "breakdown")): _epics_breakdown,
    ("POST", ("epics", "answers")): _epics_answers,
    ("POST", ("epics", "decide")): _epics_decide,
    ("POST", ("epics", "jira", "project")): _epics_jira_project,
    ("GET", ("epics", "jira")): _epics_jira_list,
    ("POST", ("epics", "jira", "import")): _epics_jira_import,
    ("POST", ("epics", "jira", "send")): _epics_jira_send,
    ("GET", ("packages",)): _packages_get,
    ("GET", ("packages", "lookup")): _packages_lookup,
    ("POST", ("packages",)): _packages_mutate,
    ("POST", ("packages", "review")): _packages_review,
}


def _dispatch_features_param(handler: Any, srv: Any, root: Path, method: str, parts: list[str]) -> bool:
    if method == "POST" and len(parts) == 4 and parts[2:] == ["kpis", "suggest"]:
        _feature_kpi_suggest(handler, srv, root, parts[1])
    elif method == "POST" and len(parts) == 3 and parts[2] == "kpis":
        _feature_kpi_mutate(handler, srv, root, parts[1])
    elif method == "POST" and len(parts) == 3 and parts[2] == "integration-waiver":
        _feature_waiver(handler, srv, root, parts[1])
    elif method == "POST" and len(parts) == 2:
        _features_update(handler, srv, root, parts[1])
    elif method == "DELETE" and len(parts) == 2:
        _features_delete(handler, srv, root, parts[1])
    else:
        return False
    return True


def _dispatch_workflows_or_learning(handler: Any, srv: Any, root: Path, method: str, parts: list[str]) -> bool:
    if method == "POST" and len(parts) == 2 and parts[0] == "learning" and parts[1] in ("promote", "remove", "settle"):
        _learning_act(handler, srv, root, parts[1])
        return True
    if method == "GET" and len(parts) == 3 and parts[:2] == ["workflows", "from-job"]:
        job_data = srv.read_json_file(srv.resolve_job_path(root, parts[2], include_archived=True))
        handler._json({"workflow": srv.workflows.from_job(job_data)})
        return True
    if method == "POST" and parts in (["workflows"], ["workflows", "delete"]):
        _workflows_write(handler, srv, root, parts[-1] == "delete")
        return True
    return False


def dispatch_planning(handler: Any, srv: Any, root: Path, method: str, parts: list[str], query: dict[str, list[str]]) -> bool:
    if parts[0] == "product":
        handler._product_route(root, method, parts, query)
        return True
    if parts[0] == "architecture":
        return _architecture_get_route(handler, srv, root, parts) if method == "GET" else (
            _architecture_post_route(handler, srv, root, parts) if method == "POST" else False
        )
    fn = _EXACT_PLANNING_ROUTES.get((method, tuple(parts)))
    if fn is not None:
        fn(handler, srv, root, query)
        return True
    if method == "GET" and parts[0] == "docs":
        _docs_get_route(handler, srv, root, parts, query)
        return True
    if parts[0] == "features":
        return _dispatch_features_param(handler, srv, root, method, parts)
    if method == "POST" and len(parts) == 3 and parts[0] == "milestones" and parts[2] in ("demonstrate", "improvements"):
        _milestones_act(handler, srv, root, parts[1], parts[2])
        return True
    if method == "POST" and parts in (["plan-run", "pause"], ["plan-run", "stop"]):
        _plan_run_control(handler, srv, root, parts[1])
        return True
    return _dispatch_workflows_or_learning(handler, srv, root, method, parts)
