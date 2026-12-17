"""Exercise the Connections page renderer with analytics API responses."""
import json
from pathlib import Path
import shutil
import subprocess
import unittest

from orchestrator.analytics import public_providers

STATIC = Path(__file__).resolve().parents[1] / "orchestrator/web/static"


@unittest.skipUnless(shutil.which("node"), "node is required for UI rendering")
class AnalyticsConnectionsUITests(unittest.TestCase):
    def render(self, data, role="owner", plugins=None):
        script = r'''
const fs = require("fs");
const source = fs.readFileSync(process.argv[1], "utf8");
const input = JSON.parse(process.argv[2]);
const pages = {}, state = {you: {role: input.role}, project: {name: "Demo", branch: "main"}};
const esc = value => String(value).replaceAll("&", "&amp;").replaceAll('"', "&quot;").replaceAll("<", "&lt;").replaceAll(">", "&gt;");
const providerIcon = () => "";
const pill = (tone, label) => `<span class="pill ${tone}">${esc(label)}</span>`;
require(require("path").join(require("path").dirname(process.argv[1]), "html.js"));
require(require("path").join(require("path").dirname(process.argv[1]), "configuration.js"));
const ConfigurationPages = globalThis.ConfigurationPages;
eval(source.slice(source.indexOf("function connectionStatus("), source.indexOf("const MOBILE_CONTROL_TOOLS")));
eval(source.slice(source.indexOf("const MOBILE_CONTROL_TOOLS"), source.indexOf("pages.connections = async")));
async function api(path) {
  if (path === "integrations") return {integrations: input.plugins || []};
  if (path === "config") return {};
  if (path === "analytics") {
    if (input.data === null) throw new Error("Unavailable");
    return input.data;
  }
  throw new Error(`Unexpected request: ${path}`);
}
const start = source.indexOf("const ANALYTICS_BLURBS");
if (start >= 0 && start < source.indexOf("pages.measure = async")) {
  eval(source.slice(start, source.indexOf("pages.measure = async")));
}
const pageStart = source.indexOf("pages.connections = async");
eval(source.slice(pageStart, source.indexOf("\n};", pageStart) + 3));
pages.connections(undefined, new URLSearchParams()).then(page => console.log(JSON.stringify(page.html)));
'''
        result = subprocess.run(
            ["node", "-e", script, str(STATIC / "app.js"), json.dumps({"data": data, "role": role, "plugins": plugins})],
            text=True, capture_output=True, check=True,
        )
        return json.loads(result.stdout)

    def data(self, provider="", key_set=False):
        return {
            "providers": public_providers(), "provider": provider,
            "provider_name": next((p["name"] for p in public_providers() if p["id"] == provider), ""),
            "key_set": key_set, "region": "eu", "dashboard_url": None,
            "provider_mcp": {p["id"]: [
                {"org": "OpenAI (Codex)", "installed": True, "detected_via": "~/.codex/config.toml"},
                {"org": "Anthropic (Claude Code)", "installed": False, "cmd": f"configure {p['id']}"},
            ] for p in public_providers()},
        }

    def test_connections_is_narrowed_to_external_integrations_and_contextual_links(self):
        html = self.render(self.data())
        for section in ("connections-plugins", "connections-mobile", "connections-mcp"):
            self.assertIn(f'id="{section}"', html)
        for removed in ("connections-alerts", "connections-git", "connections-analytics"):
            self.assertNotIn(f'id="{removed}"', html)
        for link in ("#/config/alerts", "#/git", "#/measure", "#/delivery", "#/config/ai"):
            self.assertIn(f'href="{link}"', html)
        self.assertIn('data-rec-tool="shellfish"', html)
        self.assertIn('data-rec-mcp="context7"', html)
        self.assertNotIn('id="connections-plugins-title"', html)
        self.assertNotIn('>Plugins</h2>', html)

    def test_plugins_are_grouped_by_purpose_without_losing_unknown_providers(self):
        plugins = [{"id": pid, "name": pid, "blurb": "", "connected": False}
                   for pid in ("jira", "figma", "sentry", "trello", "future-provider")]
        html = self.render(self.data(), plugins=plugins)
        expected = {
            "design": ["figma"], "planning": ["jira", "trello"],
            "diagnostics": ["sentry"], "other": ["future-provider"],
        }
        for group, providers in expected.items():
            self.assertIn(f'id="connections-plugins-{group}"', html)
            body = html.split(f'id="connections-plugins-{group}"', 1)[1].split('<section class="connections-plugin-group"', 1)[0]
            for provider in providers:
                self.assertIn(f'data-conn="{provider}"', body)
                self.assertEqual(html.count(f'data-conn="{provider}"'), 1)

    def test_analytics_failure_keeps_connections_usable(self):
        html = self.render(None)
        self.assertIn('id="connections-plugins"', html)
        self.assertIn('href="#/measure"', html)
