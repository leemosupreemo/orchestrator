"""A computer without cloudflared is told so before the preview fails, and installs it only after the owner confirms."""
from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from orchestrator import tool_install  # noqa: E402


def found(*names):
    return lambda tool: f"/opt/bin/{tool}" if tool in names else None


class NeedTests(unittest.TestCase):
    def test_a_missing_tool_with_homebrew_can_be_installed(self):
        with mock.patch.object(tool_install, "find", found("brew")):
            need = tool_install.need("cloudflared")
        self.assertFalse(need["installed"])
        self.assertTrue(need["can_install"])
        self.assertEqual(need["command"], "brew install cloudflared")

    def test_without_homebrew_it_says_so_and_points_to_it(self):
        with mock.patch.object(tool_install, "find", found()):
            need = tool_install.need("cloudflared")
        self.assertFalse(need["can_install"])
        self.assertTrue(need["homebrew"].startswith("https://"))

    def test_an_installed_tool_is_reported_installed(self):
        with mock.patch.object(tool_install, "find", found("cloudflared", "brew")):
            self.assertTrue(tool_install.need("cloudflared")["installed"])


class InstallTests(unittest.TestCase):
    def test_it_runs_only_the_fixed_homebrew_command(self):
        state = {"done": False}

        def find(tool):
            if tool == "brew":
                return "/opt/bin/brew"
            return "/opt/bin/cloudflared" if state["done"] else None

        def run(cmd, **kw):
            state["done"] = True
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch.object(tool_install, "find", find), mock.patch("subprocess.run", side_effect=run) as ran:
            result = tool_install.install("cloudflared")
        self.assertEqual(ran.call_args.args[0], ["/opt/bin/brew", "install", "cloudflared"])
        self.assertIn("installed", result["detail"])

    def test_an_unknown_tool_runs_nothing(self):
        with mock.patch("subprocess.run") as ran:
            with self.assertRaises(ValueError):
                tool_install.install("rm -rf /")
        ran.assert_not_called()

    def test_already_installed_runs_nothing(self):
        with mock.patch.object(tool_install, "find", found("cloudflared")), mock.patch("subprocess.run") as ran:
            self.assertIn("already", tool_install.install("cloudflared")["detail"])
        ran.assert_not_called()

    def test_without_homebrew_it_explains_instead_of_running(self):
        with mock.patch.object(tool_install, "find", found()), mock.patch("subprocess.run") as ran:
            with self.assertRaisesRegex(RuntimeError, "Homebrew"):
                tool_install.install("cloudflared")
        ran.assert_not_called()

    def test_a_failed_install_reports_what_homebrew_said_and_frees_the_lock(self):
        failing = subprocess.CompletedProcess([], 1, "", "Error: no network")
        with mock.patch.object(tool_install, "find", found("brew")), mock.patch("subprocess.run", return_value=failing):
            with self.assertRaisesRegex(RuntimeError, "no network"):
                tool_install.install("cloudflared")
        self.assertEqual(tool_install._INSTALLING, set())

    def test_homebrew_succeeding_without_the_tool_appearing_is_an_error(self):
        ok = subprocess.CompletedProcess([], 0, "", "")
        with mock.patch.object(tool_install, "find", found("brew")), mock.patch("subprocess.run", return_value=ok):
            with self.assertRaisesRegex(RuntimeError, "still isn't"):
                tool_install.install("cloudflared")

    def test_a_timeout_is_explained(self):
        with mock.patch.object(tool_install, "find", found("brew")), \
             mock.patch("subprocess.run", side_effect=subprocess.TimeoutExpired("brew", 1)):
            with self.assertRaisesRegex(RuntimeError, "too long"):
                tool_install.install("cloudflared")


class PageWiringTests(unittest.TestCase):
    """The page asks before installing and retries by itself afterwards."""

    JS = (ROOT / "orchestrator/web/static/app.js").read_text(encoding="utf-8")
    SERVER = (ROOT / "orchestrator/web/server.py").read_text(encoding="utf-8")

    def test_the_remote_route_answers_needs_before_opening_a_tunnel(self):
        self.assertIn('tool_install.find("cloudflared")', self.SERVER)
        self.assertIn('{"needs": tool_install.need("cloudflared")}', self.SERVER)

    def test_the_install_route_is_owner_only_and_limited_to_listed_tools(self):
        block = self.SERVER.split('parts == ["tools", "install"]', 1)[1][:500]
        self.assertIn("_require_owner", block)
        self.assertIn("sorted(tool_install.TOOLS)", block)

    def test_the_page_confirms_in_a_dialog_naming_the_command_and_computer(self):
        body = self.JS.split("const installPreviewTool", 1)[1][:900]
        self.assertIn("formDialog(", body)
        self.assertIn("tool.command", body)
        self.assertIn("computer", body)
        self.assertLess(body.index("formDialog("), body.index('"tools/install"'))
        self.assertIn("showRemoteLive()", body)


if __name__ == "__main__":
    unittest.main()
