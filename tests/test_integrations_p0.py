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
    assert "Preview requirements" in new_fn
    assert "/\\b[A-Z]{2,10}-\\d+\\b|https?:\\/\\//.test(text)" in new_fn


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
