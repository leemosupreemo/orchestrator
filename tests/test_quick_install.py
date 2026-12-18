import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "orchestrator/web/static/install.sh"


class InstallScriptTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.bin = self.home / "bin"
        self.bin.mkdir()
        self.orchestrator("exit 1")  # not set up, whatever this developer's computer has

    def fake(self, path: Path, body: str):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/sh\n" + body + "\n")
        path.chmod(0o755)

    def orchestrator(self, body: str, at: Path | None = None):
        self.fake(at or self.bin / "orchestrator", body)

    def run_script(self, *args):
        env = {**os.environ, "HOME": str(self.home), "PATH": f"{self.bin}:{os.environ['PATH']}"}
        return subprocess.run(["sh", str(SCRIPT), *args], capture_output=True, text=True, timeout=30, env=env)

    SET_UP = ('case "$*" in "connect --help") echo "  --switch  Move";; "connect --status") echo "Connected to a@x.com";; '
              '"service status") exit ${SERVICE_STATUS:-0};; esac')

    def test_running_it_again_on_a_set_up_mac_changes_nothing(self):
        (self.bin / "orchestrator").unlink()
        self.orchestrator(self.SET_UP, at=self.home / ".local/bin/orchestrator")  # where pipx puts it, not on PATH yet
        self.fake(self.bin / "uname", "echo Darwin")
        result = self.run_script("--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("already set up", result.stdout)
        self.assertIn("orchestrator connect --switch", result.stdout)
        self.assertNotIn("would run", result.stdout)
        self.assertIn("pipx install --force", self.run_script("--dry-run", "--reinstall").stdout)

    def test_a_mac_that_is_only_partly_set_up_is_finished(self):
        for body in (self.SET_UP.replace("--switch  Move", "--status"),          # an older version
                     self.SET_UP.replace('echo "Connected to a@x.com"', "exit 1"),  # installed, not connected
                     self.SET_UP.replace("${SERVICE_STATUS:-0}", "1")):           # connected, not running
            with self.subTest(body=body):
                self.orchestrator(body)
                result = self.run_script("--dry-run")
                self.assertIn("orchestrator service install", result.stdout, result.stderr)

    def test_the_script_parses(self):
        self.assertEqual(subprocess.run(["sh", "-n", str(SCRIPT)]).returncode, 0)

    def test_a_dry_run_shows_each_step_without_changing_anything(self):
        result = self.run_script("--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        for step in ("pipx install --force", "orchestrator connect", "orchestrator service install"):
            self.assertIn(step, result.stdout)
        self.assertIn("leemosupreemo/orchestrator.git", result.stdout)

    def test_no_service_skips_starting_at_login(self):
        result = self.run_script("--dry-run", "--no-service")
        self.assertNotIn("service install", result.stdout)
        self.assertIn("orchestrator ui --tunnel", result.stdout)

    def test_it_is_for_a_mac_and_stops_on_anything_else_before_changing_anything(self):
        """Linux used to be accepted; Orchestrator runs on a Mac (iOS, Android and web projects are built from there)."""
        self.fake(self.bin / "uname", "echo Linux")
        result = self.run_script("--dry-run")
        self.assertEqual(result.returncode, 1)
        self.assertIn("runs on a Mac", result.stderr)
        self.assertNotIn("would run", result.stdout)  # nothing was planned, let alone done

    def test_the_script_has_no_linux_branches_left(self):
        source = SCRIPT.read_text().lower()
        for word in ("linux", "apt install", "systemd", "$os"):
            self.assertNotIn(word, source)

    def test_the_install_docs_do_not_offer_linux(self):
        root = Path(__file__).resolve().parents[1]
        for name in ("docs/getting-started.md", "docs/user-guide.md", "README.md"):
            text = (root / name).read_text()
            self.assertNotIn("Mac or Linux", text, name)
            self.assertNotIn("Linux computer", text, name)

    def test_an_unknown_option_is_refused(self):
        result = self.run_script("--bogus")
        self.assertEqual(result.returncode, 2)


if __name__ == "__main__":
    unittest.main()
