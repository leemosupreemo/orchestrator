import unittest
from unittest.mock import Mock, patch

from orchestrator import profile_server as profile
from orchestrator import servers


class ProfileSetupTests(unittest.TestCase):
    server = {"dir": "server", "file": "compose.profile.yml", "setup_script": profile.SCRIPT}

    def setUp(self):
        self.target = Mock()
        self.source = Mock()
        self.target.run.return_value = (0, "", False)
        self.source.run.return_value = (0, ".local/baseline/first", False)
        self.enterContext(patch.object(servers, "ensure_docker", return_value=True))
        self.enterContext(patch.object(servers, "status", side_effect=[{"state": "stopped"}, {"state": "running"}]))
        self.transfer = self.enterContext(patch.object(profile, "transfer"))

    def test_bootstrap_copies_snapshot_and_image_before_restore(self):
        def target_run(command, cwd, timeout):
            return (1 if command.startswith("docker image inspect") else 0, "", False)
        self.target.run.side_effect = target_run
        profile.provision(self.server, self.target, [self.source], Mock())
        self.assertEqual(self.transfer.call_count, 3)
        commands = [call.args[0] for call in self.target.run.call_args_list]
        restore = next(c for c in commands if c.startswith("python3") and "--check" not in c)
        self.assertLess(commands.index(restore + " --check"), commands.index(restore))

    def test_readiness_finds_snapshot_and_image_on_peer(self):
        self.target.run.return_value = (0, "", False)
        self.source.run.side_effect = lambda cmd, cwd, timeout: (0, "backup" if cmd == profile.SNAPSHOT_SEARCH else "", False)
        self.assertEqual(profile.readiness(self.target, [self.source]), {"snapshot": True, "image": True, "buildable": False, "unreachable": False})

    def test_readiness_reports_missing_inputs_and_unreachable_peer(self):
        self.target.run.side_effect = lambda cmd, cwd, timeout: (0, "", False) if cmd == profile.SNAPSHOT_SEARCH else (1, "", False)
        self.source.run.return_value = (255, "unreachable", False)
        self.assertEqual(profile.readiness(self.target, [self.source]), {"snapshot": False, "image": False, "buildable": False, "unreachable": True})

    def test_builds_missing_image_from_locked_source(self):
        def run(command, cwd, timeout):
            if command == profile.SNAPSHOT_SEARCH:
                return 0, ".local/baseline/first", False
            if command.startswith("docker image inspect"):
                return 1, "", False
            return 0, "", False
        self.target.run.side_effect = run
        self.source.run.return_value = (1, "", False)
        profile.provision(self.server, self.target, [self.source], Mock())
        commands = [call.args[0] for call in self.target.run.call_args_list]
        self.assertTrue(any("build-profile-server.py prepare" in command for command in commands))
        self.assertTrue(any("build-profile-server.py build" in command for command in commands))

    def test_existing_volume_blocks_restore(self):
        self.target.run.side_effect = lambda cmd, cwd, timeout: (0, "daoc-two-faction_db-data" if "volume ls" in cmd else "", False)
        with self.assertRaisesRegex(RuntimeError, "Existing profile"):
            profile.provision(self.server, self.target, [self.source])
        self.transfer.assert_not_called()
        self.assertFalse(any("python3" in call.args[0] for call in self.target.run.call_args_list))
