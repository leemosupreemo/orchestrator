import subprocess
import unittest
from unittest.mock import patch

from orchestrator import ai_tool_updates


class UpdateCommandTests(unittest.TestCase):
    def test_supported_installations_use_their_own_updater(self):
        cases = [
            ("opencode", "/Users/me/.opencode/bin/opencode", ["/Users/me/.opencode/bin/opencode", "upgrade"]),
            ("claude", "/Users/me/.local/bin/claude", ["/Users/me/.local/bin/claude", "update"]),
            ("agy", "/Users/me/.local/bin/agy", ["/Users/me/.local/bin/agy", "update"]),
            ("pool", "/Users/me/.local/bin/pool", ["/Users/me/.local/bin/pool", "update"]),
            ("hermes", "/Users/me/.local/bin/hermes", ["/Users/me/.local/bin/hermes", "update", "--yes"]),
            ("codex", "/opt/homebrew/Caskroom/codex/1/codex", ["brew", "upgrade", "--cask", "codex"]),
            ("gemini", "/opt/homebrew/Cellar/gemini-cli/1/bin/gemini", ["brew", "upgrade", "gemini-cli"]),
            ("claude", "/opt/homebrew/Caskroom/claude-code/1/claude", ["brew", "upgrade", "--cask", "claude-code"]),
            ("copilot", "/opt/homebrew/Caskroom/copilot-cli/1.0.49/copilot", ["brew", "upgrade", "--cask", "copilot-cli"]),
            ("ollama", "/opt/homebrew/Cellar/ollama/1/bin/ollama", ["brew", "upgrade", "ollama"]),
            ("codex", "/opt/npm/lib/node_modules/@openai/codex/bin/codex.js", ["npm", "update", "-g", "@openai/codex"]),
            ("codex", "/Users/me/.local/share/codex/versions/1/codex", ["bash", "-o", "pipefail", "-c", "curl -fsSL https://chatgpt.com/codex/install.sh | sh"]),
        ]
        for cli, path, expected in cases:
            with self.subTest(cli=cli, path=path):
                self.assertEqual(ai_tool_updates.update_command(cli, path), expected)

    def test_unknown_install_and_ollama_app_are_not_replaced(self):
        self.assertIsNone(ai_tool_updates.update_command("codex", "/usr/local/custom/codex"))
        self.assertIsNone(ai_tool_updates.update_command("ollama", "/Applications/Ollama.app/Contents/Resources/ollama"))

    def test_deactivated_model_and_auth_errors_do_not_trigger_updates(self):
        self.assertFalse(ai_tool_updates.version_error("Model version qvml0p9 is deactivated"))
        self.assertFalse(ai_tool_updates.version_error("401 token has expired"))
        self.assertTrue(ai_tool_updates.version_error("OpenCode 1.18.0 or newer is required to use the free tier"))
        self.assertTrue(ai_tool_updates.version_error("Codex 2.0 or newer is required"))
        self.assertTrue(ai_tool_updates.version_error("Please upgrade your CLI to version 2.0 or newer"))

    def test_update_runs_noninteractively_and_reports_failure(self):
        with patch.object(ai_tool_updates.shutil, "which", return_value="/Users/me/.local/bin/pool"), \
             patch.object(ai_tool_updates.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "", "permission denied")) as run:
            ok, message = ai_tool_updates.update_tool("pool")
        self.assertFalse(ok)
        self.assertIn("permission denied", message)
        self.assertEqual(run.call_args.args[0], ["/Users/me/.local/bin/pool", "update"])
        self.assertEqual(run.call_args.kwargs["stdin"], subprocess.DEVNULL)
