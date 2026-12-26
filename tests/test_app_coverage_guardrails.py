"""Guardrails ensuring full-app E2E test coverage and complete, synchronized documentation."""
from __future__ import annotations

import re
import unittest
from pathlib import Path

from tests.e2e.test_app_e2e import COVERED_CONFIG_SECTIONS, COVERED_PAGES

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "orchestrator" / "web" / "static"
DOCS = ROOT / "docs"
STATIC_DOCS = STATIC / "docs"


class AppE2ECoverageGuardrailsTests(unittest.TestCase):
    """Every web UI page and Configuration section must be covered by the real-browser E2E suite."""

    def test_every_registered_web_page_is_covered_by_browser_e2e(self) -> None:
        app_js = (STATIC / "app.js").read_text(encoding="utf-8")
        registered = set(re.findall(r'^pages\.([a-zA-Z0-9_]+)\s*=\s*async', app_js, re.M))
        registered |= set(re.findall(r'^pages\["([^"]+)"\]\s*=\s*async', app_js, re.M))
        self.assertTrue(registered, "Expected registered pages.* handlers in app.js")
        missing = sorted(registered - set(COVERED_PAGES))
        extra = sorted(set(COVERED_PAGES) - registered)
        self.assertEqual(missing, [], f"Web UI pages missing from tests/e2e/test_app_e2e.py COVERED_PAGES: {missing}")
        self.assertEqual(extra, [], f"Stale entries in COVERED_PAGES no longer in app.js: {extra}")

    def test_every_configuration_section_is_covered_by_browser_e2e(self) -> None:
        config_js = (STATIC / "configuration.js").read_text(encoding="utf-8")
        sections = set(re.findall(r'route:\s*"#/config/([a-z0-9-]+)"', config_js))
        self.assertTrue(sections, "Expected #/config/* routes in configuration.js")
        missing = sorted(sections - set(COVERED_CONFIG_SECTIONS))
        self.assertEqual(missing, [], f"Configuration sections missing from COVERED_CONFIG_SECTIONS: {missing}")

    def test_every_route_alias_targets_a_valid_destination(self) -> None:
        routes_js = (STATIC / "routes.js").read_text(encoding="utf-8")
        aliases = dict(re.findall(r'"([^"]+)":\s*"([^"]+)"', routes_js))
        self.assertTrue(aliases)
        valid_prefixes = set(COVERED_PAGES) | {"", "jobs", "runs", "tests", "delivery", "config", "product"}
        for old, target in aliases.items():
            head = target.split("?")[0].split("/")[0]
            self.assertIn(head, valid_prefixes, f"Alias {old!r} points to unknown route prefix {head!r} ({target!r})")

    def test_every_session_manager_start_call_matches_signature(self) -> None:
        """Every *.sessions.start(...) call in server.py must bind cleanly to SessionManager.start."""
        import ast
        import inspect
        from orchestrator.web import server as ui_server

        sig = inspect.signature(ui_server.SessionManager.start)
        server_path = ROOT / "orchestrator" / "web" / "server.py"
        tree = ast.parse(server_path.read_text(encoding="utf-8"), filename=str(server_path))
        calls = [
            node for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "start"
            and isinstance(node.func.value, ast.Attribute)
            and node.func.value.attr == "sessions"
        ]
        self.assertGreaterEqual(len(calls), 9, "Expected all SessionManager.start call sites in server.py")
        for call in calls:
            has_star = any(isinstance(a, ast.Starred) for a in call.args) or any(k.arg is None for k in call.keywords)
            if has_star:
                continue
            pos = [object() for _ in call.args]
            kw = {k.arg: object() for k in call.keywords if k.arg is not None}
            try:
                sig.bind(object(), *pos, **kw)
            except TypeError as exc:
                self.fail(f"server.py:{call.lineno} calls .sessions.start() with invalid arguments: {exc}")


class AppDocumentationCompletenessTests(unittest.TestCase):
    """CLI commands, docs index, web UI reference, and bundled in-app docs stay complete and in sync."""

    def test_every_cli_subcommand_is_documented(self) -> None:
        cli_py = (ROOT / "orchestrator" / "cli.py").read_text(encoding="utf-8")
        subcommands = sorted(set(re.findall(r'subparsers\.add_parser\(\s*"([a-z0-9-]+)"', cli_py)))
        self.assertTrue(subcommands)
        docs_text = (
            (DOCS / "user-guide.md").read_text(encoding="utf-8")
            + "\n"
            + (DOCS / "automation.md").read_text(encoding="utf-8")
        )
        missing = [cmd for cmd in subcommands if cmd not in docs_text]
        self.assertEqual(missing, [], f"CLI subcommands undocumented in docs/user-guide.md or docs/automation.md: {missing}")

    def test_every_top_level_doc_is_linked_in_docs_index(self) -> None:
        index_text = (DOCS / "index.md").read_text(encoding="utf-8")
        md_files = sorted(p.name for p in DOCS.glob("*.md") if p.name != "index.md")
        missing = [name for name in md_files if name not in index_text]
        self.assertEqual(missing, [], f"Top-level docs missing from docs/index.md: {missing}")

    def test_bundled_static_docs_stay_in_sync_with_repo_docs(self) -> None:
        for name in ("getting-started.md", "recommended-mcp-plugins.md"):
            self.assertEqual(
                (DOCS / name).read_text(encoding="utf-8"),
                (STATIC_DOCS / name).read_text(encoding="utf-8"),
                f"orchestrator/web/static/docs/{name} has drifted from docs/{name}",
            )
        repo_h2 = re.findall(r"^## (.+)$", (DOCS / "user-guide.md").read_text(encoding="utf-8"), re.M)
        static_h2 = re.findall(r"^## (.+)$", (STATIC_DOCS / "user-guide.md").read_text(encoding="utf-8"), re.M)
        self.assertEqual(
            set(repo_h2),
            set(static_h2),
            f"Top-level sections diverged between docs/user-guide.md and static/docs/user-guide.md: "
            f"only in docs={sorted(set(repo_h2) - set(static_h2))}, only in static={sorted(set(static_h2) - set(repo_h2))}",
        )

    def test_web_ui_reference_documents_all_major_pages(self) -> None:
        ref = (DOCS / "web-ui-reference.md").read_text(encoding="utf-8")
        self.assertIn("## Page and route reference", ref)
        for route in ("#/", "#/new", "#/product", "#/jobs/", "#/activity", "#/runs/", "#/tests", "#/tests/cases",
                      "#/code-quality", "#/packages", "#/git", "#/delivery", "#/delivery/setup", "#/measure",
                      "#/ux-review", "#/project-docs", "#/checkup", "#/devlogs", "#/connections", "#/projects",
                      "#/new-project", "#/import-project", "#/config", "#/help", "#/docs", "#/console", "#/preview"):
            self.assertIn(f"`{route}`", ref, f"Route {route} missing from docs/web-ui-reference.md")


if __name__ == "__main__":
    unittest.main()
