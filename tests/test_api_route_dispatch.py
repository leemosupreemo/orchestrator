"""Regression tests for Phase 4 API route extraction and previously broken route bindings."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from orchestrator import quality_gate
from orchestrator.web import server as ui_server


def _make_handler(root: Path, body: dict | None = None, owner: bool = True) -> tuple[ui_server.UIHandler, list[tuple[int, dict]]]:
    sent: list[tuple[int, dict]] = []
    handler = ui_server.UIHandler.__new__(ui_server.UIHandler)
    handler.server = SimpleNamespace(
        root=root,
        bootstrap_enabled=False,
        tasks=SimpleNamespace(start=lambda fn, *a, **kw: ("task-1", fn())[0]),
    )
    handler._principal = {"kind": "owner", "role": "owner" if owner else "viewer", "email": "owner@example.org", "token": "tok"}
    handler._is_owner = lambda: owner
    handler._require_owner = lambda why: None
    handler._audit = lambda *a, **kw: None
    handler._body = lambda: dict(body or {})
    handler._json = lambda payload, status=200, extra=None: sent.append((int(status), payload))
    handler._error = lambda status, msg: sent.append((int(status), {"error": msg}))
    return handler, sent


class ApiRouteDispatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / ".orchestrator" / "config").mkdir(parents=True)

    def test_empty_api_root_returns_404_instead_of_index_error(self) -> None:
        handler, sent = _make_handler(self.root)
        handler._api("GET", "/api/", {})
        self.assertEqual(sent, [(404, {"error": "Not found"})])

    def test_unknown_api_route_returns_404(self) -> None:
        handler, sent = _make_handler(self.root)
        handler._api("GET", "/api/nonexistent/route", {})
        self.assertEqual(sent, [(404, {"error": "Not found"})])

    def test_code_quality_banner_post_persists_dismissal_via_private_files(self) -> None:
        handler, sent = _make_handler(self.root, body={"action": "dismiss", "fingerprint": "fp-123"})
        handler._api("POST", "/api/code-quality/banner", {})
        self.assertEqual(sent, [(200, {"ok": True})])
        saved = json.loads((self.root / ".orchestrator" / "ui" / "code_quality_banner.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["owner@example.org"]["fingerprint"], "fp-123")
        self.assertEqual(saved["owner@example.org"]["action"], "dismiss")

    def test_ollama_routes_read_project_settings_and_refresh_model_registry(self) -> None:
        (self.root / ".orchestrator" / "config" / "settings.json").write_text(
            json.dumps({"ollama_host": "http://127.0.0.1:11434"}),
            encoding="utf-8",
        )
        with mock.patch("orchestrator.ollama_models.catalog", return_value={"models": []}) as catalog, \
             mock.patch("orchestrator.ollama_models.recommendations", return_value={"recommended": []}) as recs:
            handler, sent = _make_handler(self.root)
            handler._api("GET", "/api/ollama/models", {})
            handler._api("GET", "/api/ollama/recommendations", {})
        self.assertEqual(len(sent), 2)
        self.assertEqual(catalog.call_args.kwargs["host"], "http://127.0.0.1:11434")
        self.assertEqual(recs.call_args.kwargs["host"], "http://127.0.0.1:11434")

        with mock.patch("orchestrator.ollama_models.validate_tag", return_value="qwen2.5:7b"), \
             mock.patch("orchestrator.ollama_models.delete_model", return_value={"ok": True}), \
             mock.patch("orchestrator.scripts.model_registry.refresh_provider_models") as refresh:
            handler, sent = _make_handler(self.root, body={"tag": "qwen2.5:7b"})
            handler._api("POST", "/api/ollama/delete", {})
        self.assertEqual(sent, [(200, {"ok": True})])
        refresh.assert_called_once()

    def test_ai_abilities_scan_route_resolves_ai_providers(self) -> None:
        with mock.patch("orchestrator.tool_abilities.load", return_value={"tools": {}}), \
             mock.patch("orchestrator.tool_abilities.scan", return_value={"tools": {}, "scanned": True}) as scan, \
             mock.patch("orchestrator.setup_checklist.ready_llm_providers", return_value=[]):
            handler, sent = _make_handler(self.root)
            handler._api("POST", "/api/ai/abilities/scan", {})
        self.assertEqual(sent[0][0], 200)
        self.assertTrue(sent[0][1]["scanned"])
        scan.assert_called_once()

    def test_ui_handler_api_and_extracted_route_modules_stay_within_complexity_and_size_budgets(self) -> None:
        web_dir = Path(ui_server.__file__).resolve().parent
        srv_fns = quality_gate.python_functions((web_dir / "server.py").read_text(encoding="utf-8"))
        self.assertIsNotNone(srv_fns)
        self.assertLessEqual(srv_fns["UIHandler._api"]["lines"], 40)
        self.assertLessEqual(srv_fns["UIHandler._api"]["complexity"], 10)

        route_files = sorted(web_dir.glob("routes_*.py"))
        self.assertEqual(len(route_files), 7)
        for route_file in route_files:
            fns = quality_gate.python_functions(route_file.read_text(encoding="utf-8"))
            self.assertIsNotNone(fns, route_file.name)
            for fn_name, metrics in fns.items():
                self.assertLessEqual(metrics["lines"], 100, f"{route_file.name}:{fn_name}")
                self.assertLessEqual(metrics["complexity"], 15, f"{route_file.name}:{fn_name}")


if __name__ == "__main__":
    unittest.main()
