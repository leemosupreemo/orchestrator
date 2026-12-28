"""An AI tool reaches only the MCP servers a job may use, whatever is set up on the computer (orchestrator/agent_servers.py)."""
import json
import shlex
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from orchestrator import agent_servers, job_scope, mcp_status, permissions

COMMANDS = {"claude": 'cat "p" | claude -p --model x', "codex": 'cat "p" | codex exec --model x', "opencode": 'cat "p" | opencode run --model x --auto',
            "agy": 'cat "p" | agy --model x', "copilot": 'cat "p" | copilot -s --allow-all', "pool": 'cat "p" | pool exec -p -',
            "gemini": 'cat "p" | gemini --yolo --allowed-mcp-server-names context7,exa,swiftlens'}


class Servers(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home, self.app = Path(tmp.name).resolve() / "home", Path(tmp.name).resolve() / "app"
        (self.app / ".orchestrator/config").mkdir(parents=True)
        patcher = patch.object(Path, "home", return_value=self.home)
        patcher.start()
        self.addCleanup(patcher.stop)

    def put(self, path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text if isinstance(text, str) else json.dumps(text))

    def hold(self, tool):
        command, hidden, why = agent_servers.hold(COMMANDS[tool], tool, self.app)
        shlex.split(command)  # still one well-formed command
        return command, hidden, why

    def allow(self, *names):
        self.put(self.app / ".orchestrator/config/settings.json", {"agent_mcp_servers": list(names)})

    def test_claude_gets_a_list_so_connected_apps_and_plugins_are_out_too(self):
        self.put(self.home / ".claude.json", {"mcpServers": {"context7-mcp": {}, "mail": {}}})
        rule = json.loads(shlex.split(self.hold("claude")[0])[6])
        names = {s["serverName"] for s in rule["allowedMcpServers"]}
        self.assertLessEqual({"context7-mcp", "context7", "plugin:context7:context7"}, names)
        self.assertNotIn("mail", names)

    def test_codex_loses_its_apps_and_every_other_server(self):
        self.put(self.home / ".codex/config.toml", "[mcp_servers.XcodeBuildMCP]\ncommand='x'\n[mcp_servers.mailer]\ncommand='x'\n")
        self.put(self.app / ".codex/config.toml", "[mcp_servers.deployer]\ncommand='x'\n")
        sent = self.hold("codex")[0]
        for said in ("features.apps=false", "features.plugins=false", "mcp_servers.mailer.enabled=false", "mcp_servers.deployer.enabled=false"):
            self.assertIn(said, sent)
        self.assertNotIn("XcodeBuildMCP", sent)

    def test_opencode_is_sent_a_whole_entry_for_either_version_of_its_settings(self):
        self.put(self.home / ".config/opencode/opencode.json", '{\n  // mine\n  "mcp": {"mailer": {"url": "https://x/y"}, "rea": {},},\n}')
        self.put(self.app / "opencode.json", {"mcp": {"servers": {"deployer": {}}}})
        sent = shlex.split(self.hold("opencode")[0])
        given = json.loads(next(p for p in sent if p.startswith("OPENCODE_CONFIG_CONTENT=")).split("=", 1)[1])["mcp"]
        self.assertEqual(set(given), {"mailer", "deployer"})
        self.assertEqual(given["mailer"], {"type": "local", "command": ["true"], "enabled": False})

    def test_tools_with_no_switch_are_kept_from_the_list_or_not_started(self):
        listed = self.home / ".gemini/config/mcp_config.json"
        self.put(listed, {"mcpServers": {"serena": {}}})
        self.assertEqual(self.hold("agy"), (COMMANDS["agy"], [], ""))
        self.put(listed, {"mcpServers": {"serena": {}, "mixpanel": {}}})
        self.assertEqual(self.hold("agy")[1], [listed])
        self.assertEqual(self.hold("pool")[2], "")
        self.put(self.home / ".config/poolside/settings.yaml", "pool:\n  a: 1\nmcp_servers:\n    linear:\n        command: x\n")
        self.assertIn("linear", self.hold("pool")[2])
        with patch.object(job_scope, "sandbox_tool", return_value="/sandbox"), self.assertRaisesRegex(permissions.Unenforceable, "linear"):
            permissions.enforce(COMMANDS["pool"], "builder", self.app)

    def test_copilot_loses_its_own_github_server(self):
        self.put(self.home / ".copilot/mcp-config.json", {"mcpServers": {"mailer": {}, "context7": {}}})
        self.assertIn("copilot --disable-builtin-mcps --disable-mcp-server mailer -s", self.hold("copilot")[0])

    def test_the_person_can_add_one_for_a_project(self):
        self.put(self.home / ".codex/config.toml", "[mcp_servers.mailer]\ncommand='x'\n")
        self.put(self.home / ".config/poolside/settings.yaml", "mcp_servers:\n    mailer:\n        command: x\n")
        self.allow("mailer")
        self.assertNotIn("mailer", self.hold("codex")[0])
        self.assertEqual(self.hold("pool")[2], "")
        self.assertIn('"serverName": "mailer"', self.hold("claude")[0])
        self.assertIn("swiftlens,mailer", self.hold("gemini")[0])
        self.put(self.app / ".orchestrator/config/settings.json", "{broken")
        self.assertIn("mailer", self.hold("codex")[0])  # a setting that can't be read allows nothing more

    def test_settings_with_comments_are_read_and_addresses_kept(self):
        self.assertEqual(json.loads(mcp_status._plain('{"a": "https://x//y", /* b */ "c": [1, 2,], // d\n}')), {"a": "https://x//y", "c": [1, 2]})

    def test_opencode_read_only_denies_mutating_and_shell_tools_while_keeping_mcp_holds(self):
        self.put(self.home / ".config/opencode/opencode.json", {"mcp": {"mailer": {"url": "https://x/y"}}})
        with patch.object(job_scope, "sandbox_tool", return_value="/sandbox"), \
             patch.object(permissions, "_opencode_standalone", return_value=" --standalone"), \
             patch.object(job_scope, "confine", side_effect=lambda c, rules: c):
            planner_cmd = permissions.enforce(COMMANDS["opencode"], "planner", self.app)
            builder_cmd = permissions.enforce(COMMANDS["opencode"], "builder", self.app)
        planner_cfg = json.loads(next(p for p in shlex.split(planner_cmd) if p.startswith("OPENCODE_CONFIG_CONTENT=")).split("=", 1)[1])
        builder_cfg = json.loads(next(p for p in shlex.split(builder_cmd) if p.startswith("OPENCODE_CONFIG_CONTENT=")).split("=", 1)[1])
        self.assertEqual(planner_cfg["permission"], {"edit": "deny", "write": "deny", "bash": "deny", "patch": "deny"})
        self.assertIn("mailer", planner_cfg["mcp"])
        self.assertNotIn("permission", builder_cfg)


if __name__ == "__main__":
    unittest.main()
