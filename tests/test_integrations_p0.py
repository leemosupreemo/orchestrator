from __future__ import annotations

import json
from pathlib import Path

from orchestrator import integrations
from orchestrator.web import server as ui


def test_public_catalog_health_capabilities_and_new_relic_hidden_from_picker() -> None:
    catalog = integrations.public_catalog(
        {
            "new_relic": {"api_key": "NRAK-123", "region": "us"},
            "figma": {"token": "figd_123", "expires": "2020-01-01"},
            "jira": {"host": "https://acme.atlassian.net", "email": "a@acme.com", "token": "tok"},
        },
        status={"jira": {"rejected_at": 100.0}},
    )
    by_id = {c["id"]: c for c in catalog}

    nr = by_id["new_relic"]
    assert nr["searchable"] is False
    assert nr["importable"] is False
    assert nr["health"] == "limited_access"
    assert nr["health_label"] == "Limited"
    assert nr["capabilities"]["import_context"] is False

    fig = by_id["figma"]
    assert fig["health"] == "reconnect"
    assert fig["health_label"] == "Authorization expired"

    jira = by_id["jira"]
    assert jira["health"] == "reconnect"

    dd = by_id["datadog"]
    assert "APM latency" not in dd["blurb"]
    assert "monitors" in dd["blurb"].lower()


def test_recognize_reference_url_covers_all_supported_providers() -> None:
    text = (
        "Investigate PROJ-142, https://trello.com/c/abc123/my-card, "
        "https://www.figma.com/design/FileKey123/App, "
        "https://www.figma.com/design/FileKey456/App?node-id=1-2, "
        "https://acme.sentry.io/issues/987654/, "
        "https://app.datadoghq.com/monitors/555, "
        "https://cloud.unity.com/orgs/o/projects/p/buildtargets/ios-production/builds/42"
    )
    found = integrations.recognize_reference_url(text)
    by_prov = [(r["provider"], r["ref"]) for r in found]
    assert ("jira", "PROJ-142") in by_prov
    assert ("trello", "abc123") in by_prov
    assert ("sentry", "987654") in by_prov
    assert ("datadog", "555") in by_prov
    assert ("unity", "ios-production/42") in by_prov

    # Short Jira key (< 8 chars) is recognized
    short_found = integrations.recognize_reference_url("ABC-12")
    assert len(short_found) == 1
    assert (short_found[0]["provider"], short_found[0]["ref"]) == ("jira", "ABC-12")

    # Lowercase Jira URL normalizes to uppercase key
    lower_jira = integrations.recognize_reference_url("https://acme.atlassian.net/browse/proj-142")
    assert len(lower_jira) == 1
    assert (lower_jira[0]["provider"], lower_jira[0]["ref"]) == ("jira", "PROJ-142")

    # Figma URL without a page-name segment preserves frame node-id
    no_slug_figma = integrations.recognize_reference_url("https://www.figma.com/design/FileKey456?node-id=1-2")
    assert len(no_slug_figma) == 1
    assert no_slug_figma[0]["has_frame"] is True
    assert no_slug_figma[0]["canonical_ref"] == "FileKey456#1:2"
    assert no_slug_figma[0]["ref"] == "https://www.figma.com/design/FileKey456?node-id=1-2"

    figma_items = [r for r in found if r["provider"] == "figma"]
    assert len(figma_items) == 2
    assert figma_items[0]["has_frame"] is False
    assert "Whole Figma file" in figma_items[0]["note"]
    assert figma_items[1]["has_frame"] is True
    assert figma_items[1]["canonical_ref"] == "FileKey456#1:2"
    assert "figma.com/design/FileKey456" in figma_items[1]["ref"]

    sentry_item = next(r for r in found if r["provider"] == "sentry")
    assert sentry_item["recommended_type"] == "bug"


def test_find_linked_jobs_matches_canonical_figma_and_unity_refs(tmp_path: Path) -> None:
    jobs_dir = tmp_path / ".orchestrator" / "jobs"
    jobs_dir.mkdir(parents=True)
    (jobs_dir / "j-figma.json").write_text(json.dumps({
        "job_id": "j-figma",
        "title": "Design screen",
        "status": "planned",
        "external_links": [{"provider": "figma", "ref": "FileKey456#1:2"}],
    }), encoding="utf-8")
    matches = ui.find_linked_jobs(tmp_path, "figma", "https://www.figma.com/design/FileKey456/App?node-id=1-2")
    assert len(matches) == 1 and matches[0]["id"] == "j-figma"


def test_app_js_uses_st_attachments_and_chips_with_inline_preview() -> None:
    app = (Path(__file__).resolve().parents[1] / "orchestrator" / "web" / "static" / "app.js").read_text(encoding="utf-8")
    new_fn = app[app.index("pages.new = async"):app.index('pages["new-project"] = async')]
    assert "st.uploads" not in new_fn
    assert "renderChips" not in new_fn
    assert "st.attachments.push(" in new_fn
    assert "syncAttachments()" in new_fn
    assert "Preview requirements" in new_fn
    assert "/\\b[A-Z]{2,10}-\\d+\\b|https?:\\/\\//.test(text)" in new_fn


def test_create_composer_preserves_attachments_and_pending_preview_ref() -> None:
    import shutil
    import subprocess
    if not shutil.which("node"):
        return
    static = Path(__file__).resolve().parents[1] / "orchestrator" / "web" / "static"
    script = r"""
require(process.argv[1]);
require(process.argv[2]);
const saved = CreateComposer.cleanDraft({
  draftId: 'd-attach',
  intent: { mode: 'active', targetProjectRoot: '/p/daoc', originalRequest: 'Check PROJ-142 and figma' },
  v: { summary: 'Check PROJ-142 and figma' },
  attachments: [{ source: 'app', name: 'Jira: PROJ-142', link: { provider: 'jira', ref: 'PROJ-142', canonical_ref: 'PROJ-142' } }],
  pendingPreviewRef: { provider: 'figma', ref: 'https://www.figma.com/design/FileKey456?node-id=1-2', canonical_ref: 'FileKey456#1:2' },
});
console.log(JSON.stringify(saved));
"""
    res = subprocess.run(["node", "-e", script, str(static / "html.js"), str(static / "create-composer.js")], capture_output=True, text=True, timeout=10)
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    assert len(out["attachments"]) == 1
    assert out["attachments"][0]["link"]["ref"] == "PROJ-142"
    assert out["pendingPreviewRef"]["canonical_ref"] == "FileKey456#1:2"


def test_find_linked_jobs_detects_open_duplicates_only(tmp_path: Path) -> None:
    jobs_dir = tmp_path / ".orchestrator" / "jobs"
    jobs_dir.mkdir(parents=True)
    (jobs_dir / "j-open.json").write_text(json.dumps({
        "job_id": "j-open",
        "title": "Fix PROJ-142",
        "status": "planned",
        "external_links": [{"provider": "jira", "ref": "PROJ-142"}],
    }), encoding="utf-8")
    (jobs_dir / "j-done.json").write_text(json.dumps({
        "job_id": "j-done",
        "title": "Old PROJ-142",
        "status": "completed",
        "external_links": [{"provider": "jira", "ref": "PROJ-142"}],
    }), encoding="utf-8")

    matches = ui.find_linked_jobs(tmp_path, "jira", "PROJ-142")
    assert len(matches) == 1
    assert matches[0]["id"] == "j-open"


def test_jira_lookup_extracts_acceptance_criteria_subtasks_and_linked_figma(monkeypatch) -> None:
    issue = {
        "key": "PROJ-142",
        "fields": {
            "summary": "Improve character selection",
            "status": {"name": "In Progress"},
            "issuetype": {"name": "Story"},
            "priority": {"name": "High"},
            "labels": ["ui"],
            "subtasks": [
                {"key": "PROJ-143", "fields": {"summary": "Add avatar grid", "status": {"name": "To Do"}}},
            ],
            "description": {
                "type": "doc",
                "content": [
                    {"type": "heading", "attrs": {"level": 3}, "content": [{"type": "text", "text": "Acceptance Criteria"}]},
                    {"type": "bulletList", "content": [
                        {"type": "listItem", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "Show 3 character slots"}]}]},
                        {"type": "listItem", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "Highlight selected class"}]}]},
                    ]},
                    {"type": "paragraph", "content": [{"type": "text", "text": "Design: https://www.figma.com/design/FileKey123/CharSelect?node-id=10-20"}]},
                ],
            },
            "comment": {"comments": []},
        },
    }
    monkeypatch.setattr(integrations, "http_json", lambda url, headers=None, secrets=None: issue)
    ctx = integrations.Jira({"site": "acme.atlassian.net", "email": "a@acme.com", "token": "tok"}).lookup("PROJ-142")
    assert ctx.meta["acceptance_criteria"] == ["Show 3 character slots", "Highlight selected class"]
    assert ctx.meta["subtasks"] == [{"key": "PROJ-143", "summary": "Add avatar grid", "status": "To Do"}]
    assert len(ctx.meta["linked_designs"]) == 1
    assert ctx.meta["linked_designs"][0]["canonical_ref"] == "FileKey123#10:20"
    assert "### Subtasks" in ctx.markdown
    assert "### Linked Designs" in ctx.markdown


def test_figma_list_frames_and_describe_typography_padding(monkeypatch) -> None:
    doc = {
        "name": "CharSelect",
        "lastModified": "2026-01-01T00:00:00Z",
        "document": {
            "id": "0:0",
            "name": "Document",
            "type": "DOCUMENT",
            "children": [
                {
                    "id": "0:1",
                    "name": "Page 1",
                    "type": "CANVAS",
                    "children": [
                        {
                            "id": "10:20",
                            "name": "Character Screen",
                            "type": "FRAME",
                            "absoluteBoundingBox": {"x": 0, "y": 0, "width": 390, "height": 844},
                            "layoutMode": "VERTICAL",
                            "itemSpacing": 12,
                            "paddingTop": 16,
                            "paddingRight": 16,
                            "paddingBottom": 16,
                            "paddingLeft": 16,
                            "children": [
                                {
                                    "id": "10:21",
                                    "name": "Title",
                                    "type": "TEXT",
                                    "characters": "Select Hero",
                                    "style": {"fontFamily": "Mona Sans", "fontSize": 24, "fontWeight": 600},
                                }
                            ],
                        }
                    ],
                }
            ],
        },
    }
    monkeypatch.setattr(integrations, "http_json", lambda url, headers=None, secrets=None: doc)
    figma = integrations.Figma({"token": "figd_123"})
    frames = figma.list_frames("https://www.figma.com/design/FileKey123/CharSelect")
    assert len(frames) == 1
    assert frames[0]["id"] == "10:20"
    assert frames[0]["name"] == "Page 1 / Character Screen"
    assert "node-id=10-20" in frames[0]["url"]

    lines: list[str] = []
    figma._describe(doc["document"]["children"][0]["children"][0], 0, lines)
    joined = "\n".join(lines)
    assert "layout=vertical gap=12 pad=16" in joined
    assert "font=Mona Sans 24px/600" in joined


def test_jira_lookup_extracts_smart_links_hyperlinks_and_ac_boundaries(monkeypatch) -> None:
    issue = {
        "key": "PROJ-200",
        "fields": {
            "summary": "Checkout redesign",
            "status": {"name": "To Do"},
            "issuetype": {"name": "Story"},
            "priority": {"name": "Medium"},
            "description": {
                "type": "doc",
                "content": [
                    {"type": "paragraph", "content": [{"type": "text", "text": "**Acceptance Criteria:**"}]},
                    {"type": "bulletList", "content": [
                        {"type": "listItem", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "Display order total"}]}]},
                        {"type": "listItem", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "Show promo input"}]}]},
                    ]},
                    {"type": "paragraph", "content": [{"type": "text", "text": "Notes:"}]},
                    {"type": "bulletList", "content": [
                        {"type": "listItem", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "Legacy API stays unchanged"}]}]},
                    ]},
                    {"type": "inlineCard", "attrs": {"url": "https://www.figma.com/design/SmartKey111/Checkout?node-id=1-2"}},
                    {"type": "paragraph", "content": [
                        {"type": "text", "text": "Mobile spec", "marks": [{"type": "link", "attrs": {"href": "https://www.figma.com/design/LinkKey222/Mobile?node-id=3-4"}}]},
                    ]},
                ],
            },
            "comment": {"comments": []},
        },
    }
    monkeypatch.setattr(integrations, "http_json", lambda url, headers=None, secrets=None: issue)
    ctx = integrations.Jira({"site": "acme.atlassian.net", "email": "a@acme.com", "token": "tok"}).lookup("PROJ-200")
    assert ctx.meta["acceptance_criteria"] == ["Display order total", "Show promo input"]
    canons = {d["canonical_ref"] for d in ctx.meta["linked_designs"]}
    assert "SmartKey111#1:2" in canons
    assert "LinkKey222#3:4" in canons
    spec = integrations.spec_block([ctx])
    assert "### Required Verification Criteria" in spec
    assert "Display order total" in spec


def test_acceptance_maps_external_requirements_and_design_fidelity() -> None:
    from orchestrator import acceptance
    job = {
        "external_links": [{"provider": "figma", "ref": "https://www.figma.com/design/Key1/App?node-id=1-2"}],
        "external_requirements": [{"id": "PROJ-200:AC-1", "source": "jira", "ref": "PROJ-200", "text": "Display order total"}],
        "design_direction": "custom",
    }
    crit = acceptance.criteria(job)
    by_id = {c["id"]: c for c in crit}
    assert by_id["PROJ-200:AC-1"]["text"] == "Display order total"
    assert by_id["PROJ-200:AC-1"]["person"] is True
    assert "AC-FIGMA-FIDELITY" in by_id
    assert "closely" in by_id["AC-FIGMA-FIDELITY"]["text"]


def test_app_js_figma_oauth_recovery_and_provider_param() -> None:
    app_js = (Path(__file__).resolve().parent.parent / "orchestrator" / "web" / "static" / "app.js").read_text(encoding="utf-8")
    assert "figmaPkce?.returnTo === \"new\"" in app_js
    assert 'query?.get("connect") || query?.get("provider")' in app_js
    assert "data-rec-connect-ref=" in app_js


def test_ac_boundaries_no_truncation_and_source_id_preservation() -> None:
    from orchestrator import acceptance
    many = "\n".join(f"- Criterion {i}: " + ("x" * 320) for i in range(1, 26))
    text = f"Acceptance Criteria\n{many}\nNotes\n- Ignore note without colon\nnotes:\n- Ignore lowercase note"
    extracted = integrations.extract_acceptance_criteria(text)
    assert len(extracted) == 25
    assert len(extracted[0]) > 300
    assert all("Ignore" not in item for item in extracted)

    job = {
        "external_requirements": [{"id": "PROJ-300:AC-1", "source": "jira", "ref": "PROJ-300", "text": "Display order total"}],
        "plan": {"acceptance_criteria": [{"id": "AC-PLAN-1", "text": "Display order total"}]},
    }
    crit = acceptance.criteria(job)
    assert len(crit) == 1
    assert crit[0]["id"] == "PROJ-300:AC-1"
    assert crit[0]["source_ids"] == ["PROJ-300:AC-1", "AC-PLAN-1"]


def test_jira_to_job_verification_end_to_end(monkeypatch) -> None:
    from orchestrator import acceptance
    issue = {
        "key": "PROJ-400",
        "fields": {
            "summary": "Add promo code",
            "status": {"name": "To Do"},
            "issuetype": {"name": "Story"},
            "priority": {"name": "High"},
            "description": {
                "type": "doc",
                "content": [
                    {"type": "heading", "attrs": {"level": 3}, "content": [{"type": "text", "text": "Acceptance Criteria"}]},
                    {"type": "bulletList", "content": [
                        {"type": "listItem", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "Apply valid promo code"}]}]},
                    ]},
                    {"type": "inlineCard", "attrs": {"url": "https://www.figma.com/design/Promo123/Cart?node-id=2-3"}},
                ],
            },
            "comment": {"comments": []},
        },
    }
    monkeypatch.setattr(integrations, "http_json", lambda url, headers=None, secrets=None: issue)
    ctx = integrations.Jira({"site": "acme.atlassian.net", "email": "a@acme.com", "token": "tok"}).lookup("PROJ-400")
    ext_reqs = [{"id": f"{ctx.item.ref}:AC-{i}", "source": "jira", "ref": ctx.item.ref, "text": t} for i, t in enumerate(ctx.meta["acceptance_criteria"], 1)]
    job = {
        "job_id": "j-400",
        "status": "implemented",
        "external_links": [ctx.item.as_dict(), {"provider": "figma", "ref": ctx.meta["linked_designs"][0]["ref"]}],
        "external_requirements": ext_reqs,
        "design_direction": "custom",
        "plan": {"tasks": [{"id": "T1", "title": "Promo", "status": "done"}]},
        "verification": {"records": []},
    }
    crit = acceptance.criteria(job)
    assert {c["id"] for c in crit} == {"PROJ-400:AC-1", "AC-FIGMA-FIDELITY"}

    # Unverified -> missing completion evidence
    missing = acceptance.missing_completion_evidence(job)
    assert missing

    # Once verified for every criterion -> no missing criterion evidence
    job["verification"] = {
        "records": [{"id": c["id"], "status": "passed", "evidence": "verified"} for c in crit],
    }
    missing_after = acceptance.missing_completion_evidence(job)
    assert not any("PROJ-400:AC-1" in m or "AC-FIGMA-FIDELITY" in m for m in missing_after)


def test_p1_requirement_evidence_change_detection_writeback_and_multiframe() -> None:
    from orchestrator import acceptance, integrations_sync
    job = {
        "job_id": "j-500",
        "title": "Checkout screen",
        "external_links": [
            {"provider": "jira", "ref": "PROJ-500"},
            {"provider": "figma", "ref": "https://www.figma.com/design/Key5/Checkout?node-id=1-2"},
        ],
        "external_requirements": [
            {"id": "PROJ-500:AC-1", "source": "jira", "ref": "PROJ-500", "text": "Display order total"},
        ],
        "design_direction": "custom",
        "verification": {
            "records": [{"id": "PROJ-500:AC-1", "status": "passed", "evidence": "Automated test"}],
        },
    }
    rows = acceptance.requirement_evidence(job)
    by_id = {r["id"]: r for r in rows}
    assert by_id["PROJ-500:AC-1"] == {
        "id": "PROJ-500:AC-1",
        "source_ids": ["PROJ-500:AC-1"],
        "source": "Jira PROJ-500",
        "text": "Display order total",
        "evidence": "Automated test",
        "status": "Verified",
    }
    assert by_id["AC-FIGMA-FIDELITY"]["source"] == "Figma"
    assert by_id["AC-FIGMA-FIDELITY"]["evidence"] == "Awaiting visual verification"
    assert by_id["AC-FIGMA-FIDELITY"]["status"] == "Pending"

    diff = integrations.diff_external_requirements(
        job["external_requirements"],
        ["Display order total", "Support Apple Pay"],
        ref="PROJ-500",
    )
    assert diff["changed"] is True
    assert diff["added"] == ["Support Apple Pay"]
    assert diff["removed"] == []
    assert diff["unchanged"] == ["Display order total"]

    msg = integrations_sync._message(job, "merged", "https://github.com/org/repo/pull/9", 9)
    assert "Verification evidence (1/2 verified):" in msg
    assert "Display order total [Verified: Automated test]" in msg

    app_js = (Path(__file__).resolve().parent.parent / "orchestrator" / "web" / "static" / "app.js").read_text(encoding="utf-8")
    assert "data-rec-attach-frames" in app_js
    assert "_selectedFrames" in app_js


def test_requirement_identity_reorder_modify_insert_remove_and_visual_labels() -> None:
    from orchestrator import acceptance
    id_save = integrations.external_requirement_id("ABC-12", "Save profile")
    id_export = integrations.external_requirement_id("ABC-12", "Export data")
    id_delete = integrations.external_requirement_id("ABC-12", "Delete account")
    assert id_save != id_delete

    # 1. Reordered requirements preserve IDs and verified evidence
    reordered_job = {
        "external_requirements": [
            {"id": id_export, "source": "jira", "ref": "ABC-12", "text": "Export data"},
            {"id": id_save, "source": "jira", "ref": "ABC-12", "text": "Save profile"},
        ],
        "verification": {
            "records": [{"id": id_save, "status": "passed", "evidence": "Profile save test", "requirement_text": "Save profile"}],
        },
    }
    by_id = {r["id"]: r for r in acceptance.requirement_evidence(reordered_job)}
    assert by_id[id_save]["status"] == "Verified"
    assert by_id[id_save]["evidence"] == "Profile save test"
    assert by_id[id_export]["status"] == "Pending"
    assert by_id[id_export]["evidence"] == "Awaiting verification"

    diff_reorder = integrations.diff_external_requirements(
        [{"ref": "ABC-12", "text": "Save profile"}, {"ref": "ABC-12", "text": "Export data"}],
        ["Export data", "Save profile"],
        ref="ABC-12",
    )
    assert diff_reorder["changed"] is False
    assert diff_reorder["reordered"] is True

    # 2. Modified requirement sharing a legacy positional ID never inherits stale evidence
    legacy_modified_job = {
        "external_requirements": [
            {"id": "ABC-12:AC-1", "source": "jira", "ref": "ABC-12", "text": "Delete account"},
        ],
        "verification": {
            "records": [{"id": "ABC-12:AC-1", "status": "passed", "evidence": "Profile save test", "requirement_text": "Save profile"}],
        },
    }
    rows_mod = acceptance.requirement_evidence(legacy_modified_job)
    assert rows_mod[0]["status"] == "Pending"
    assert rows_mod[0]["evidence"] == "Awaiting verification"

    # 3. Inserted requirement is Pending while existing remains Verified
    inserted_diff = integrations.diff_external_requirements(
        [{"ref": "ABC-12", "text": "Save profile"}],
        ["Save profile", "Show promo"],
        ref="ABC-12",
    )
    assert inserted_diff["changed"] is True
    assert inserted_diff["added"] == ["Show promo"]
    assert inserted_diff["unchanged"] == ["Save profile"]

    # 4. Removed requirement detected cleanly
    removed_diff = integrations.diff_external_requirements(
        [{"ref": "ABC-12", "text": "Save profile"}, {"ref": "ABC-12", "text": "Export data"}],
        ["Export data"],
        ref="ABC-12",
    )
    assert removed_diff["changed"] is True
    assert removed_diff["removed"] == ["Save profile"]

    # 5. Visual evidence labels distinguish awaiting vs screenshot vs differences vs verified
    base_figma = {
        "external_links": [{"provider": "figma", "ref": "https://www.figma.com/design/F1/App?node-id=1-2"}],
        "design_direction": "custom",
    }
    assert acceptance.requirement_evidence(base_figma)[0]["evidence"] == "Awaiting visual verification"
    with_shot = {**base_figma, "verification": {"records": [{"id": "AC-FIGMA-FIDELITY", "status": "pending", "screenshot": "shot.png"}]}}
    assert acceptance.requirement_evidence(with_shot)[0]["evidence"] == "Screenshot available"
    with_diff = {**base_figma, "verification": {"records": [{"id": "AC-FIGMA-FIDELITY", "status": "failed"}]}}
    assert acceptance.requirement_evidence(with_diff)[0]["evidence"] == "Visual differences found"
    with_pass = {**base_figma, "verification": {"records": [{"id": "AC-FIGMA-FIDELITY", "status": "passed"}]}}
    assert acceptance.requirement_evidence(with_pass)[0]["evidence"] == "Visually verified"

    # 6. UI wiring checks in app.js
    app_js = (Path(__file__).resolve().parent.parent / "orchestrator" / "web" / "static" / "app.js").read_text(encoding="utf-8")
    assert "job-check-jira" in app_js
    assert "data-apply-jira-changes" in app_js
    assert "requirementEvidenceHtml" in app_js
    assert "data-rec-frame-search" in app_js
    assert "r._frames.slice(0, 12)" not in app_js


def test_build_new_job_scopes_design_fidelity_and_persists_external_requirements(tmp_path: Path, monkeypatch) -> None:
    # 1. Custom design_direction without Figma link must not mention Figma
    no_figma_params = {
        "type": "feature",
        "summary": "Build settings screen",
        "design_direction": "custom",
    }
    argv1 = ui.build_new_job(no_figma_params, tmp_path)
    spec1 = Path(argv1[argv1.index("--spec-file") + 1]).read_text(encoding="utf-8")
    assert "Use a custom visual design tailored to this feature" in spec1
    assert "Figma" not in spec1

    # 2. Custom design_direction with Jira + Figma links injects Figma fidelity + persists hashed external_requirements
    ctx_jira = integrations.Context(
        item=integrations.Item("jira", "PROJ-600", "Char screen", "https://acme.atlassian.net/browse/PROJ-600"),
        markdown="## Jira PROJ-600: Char screen",
        meta={"acceptance_criteria": ["Show 3 character slots"]},
    )
    ctx_figma = integrations.Context(
        item=integrations.Item("figma", "Key600#1:2", "Char frame", "https://www.figma.com/design/Key600/App?node-id=1-2"),
        markdown="## Figma: Char frame",
    )
    monkeypatch.setattr(ui, "saved_integrations", lambda root: {"jira": {"token": "t"}, "figma": {"token": "f"}})
    monkeypatch.setattr(integrations, "build_context", lambda links, saved: [ctx_jira, ctx_figma])
    with_figma_params = {
        "type": "feature",
        "summary": "Build char screen",
        "design_direction": "custom",
        "links": [
            {"provider": "jira", "ref": "PROJ-600"},
            {"provider": "figma", "ref": "https://www.figma.com/design/Key600/App?node-id=1-2"},
        ],
    }
    argv2 = ui.build_new_job(with_figma_params, tmp_path)
    spec2 = Path(argv2[argv2.index("--spec-file") + 1]).read_text(encoding="utf-8")
    assert "Match the attached design closely: preserve the Figma layout" in spec2
    ext_reqs = with_figma_params["_fields"]["external_requirements"]
    assert len(ext_reqs) == 1
    assert ext_reqs[0]["id"] == integrations.external_requirement_id("PROJ-600", "Show 3 character slots")
    assert ext_reqs[0]["text_hash"] == integrations.requirement_text_hash("Show 3 character slots")
