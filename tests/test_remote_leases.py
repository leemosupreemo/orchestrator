"""Helpers decide on their own capacity: another computer asks over SSH for a lease (orchestrator/admission.py)."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from orchestrator import admission, remote_command, verification_transport
from orchestrator.verification_placement import PROTOCOL_VERSION
from orchestrator.verification_transport import repository_identity

from tests import test_verification_candidate as candidate_tests


class RemoteCommandTests(unittest.TestCase):
    def test_the_machines_own_python_and_orchestrators_code_are_used(self):
        command = remote_command.python_module(
            {"python": "/Library/Frameworks/Python.framework/Versions/3.13/bin/python3",
             "orchestrator_package_path": "~/Projects/swift orchestrator"}, "orchestrator.workspace_readiness", "/Users/me/My Game")
        self.assertEqual(command, "PYTHONPATH=$HOME/'Projects/swift orchestrator':$PYTHONPATH "
                                  "/Library/Frameworks/Python.framework/Versions/3.13/bin/python3 -m orchestrator.workspace_readiness '/Users/me/My Game'")

    def test_without_settings_the_installed_package_and_python3(self):
        self.assertEqual(remote_command.python_module({}, "m"), "PYTHONPATH=$HOME/.orchestrator/package:$PYTHONPATH python3 -m m")


class RemoteLeaseLedgerTests(unittest.TestCase):
    def test_a_lease_held_for_another_computer_lives_only_while_it_is_renewed(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            calm = {"hardware": {"cores": 8, "memory_bytes": 16 * 1024 ** 3}, "memory": {"pressure": "normal"}, "disk": []}
            lease, _ = admission.reserve("check", admission.demand("low"), remote="Pro", snapshot=calm, base=base, now=1000.0)
            self.assertEqual((lease["pid"], lease["remote"]), (None, "Pro"))
            self.assertEqual(len(admission.active(base=base, now=1030.0)), 1)   # no process here to watch: still held
            self.assertEqual(admission.active(base=base, now=1061.0), [])       # not renewed: gone


def calm_state(folder: Path) -> str:
    """A helper state folder with a fresh, calm inventory snapshot, so its lease decision doesn't depend on how busy the
    computer running the tests is (a full test run makes it swap)."""
    import time
    from orchestrator import inventory
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "inventory.json").write_text(json.dumps({
        "version": inventory.VERSION, "at": time.time(), "hardware": {"cores": 8, "memory_bytes": 16 * 1024 ** 3},
        "memory": {"pressure": "normal", "swapouts_per_minute": 0}, "disk": [], "power": {"source": "ac"}}))
    return str(folder)


class HelperLeaseTests(unittest.TestCase):
    setUp = candidate_tests.CandidateTests.setUp

    def call(self, wire):
        out = subprocess.run([sys.executable, "-m", "orchestrator.scripts.verification_worker", str(self.helper)],
                             input=json.dumps(wire), text=True, capture_output=True, check=True, timeout=20,
                             env={**os.environ, "ORCHESTRATOR_USER_STATE_DIR": calm_state(self.root / "helper-state")})
        return json.loads(out.stdout)

    def wire(self, operation, **fields):
        return {"protocol": PROTOCOL_VERSION, "repository": repository_identity(self.owner), "operation": operation, **fields}

    def test_the_helper_grants_renews_and_releases_from_its_own_ledger(self):
        granted = self.call(self.wire("lease-reserve", kind="check", label="Protocol tests", asker="Pro",
                                      demand={"cores": 1, "memory_gb": 1.0}))
        self.assertTrue(granted["ok"], granted)
        ledger = json.loads((self.root / "helper-state" / "admission.json").read_text())["leases"]
        self.assertEqual([(l["remote"], l["label"], l["pid"]) for l in ledger.values()], [("Pro", "Protocol tests", None)])
        self.assertTrue(self.call(self.wire("lease-renew", lease_id=granted["lease_id"]))["ok"])
        self.assertTrue(self.call(self.wire("lease-release", lease_id=granted["lease_id"]))["ok"])
        self.assertEqual(json.loads((self.root / "helper-state" / "admission.json").read_text())["leases"], {})
        self.assertFalse(self.call(self.wire("lease-renew", lease_id=granted["lease_id"]))["ok"])

    def test_another_project_or_a_bad_lease_id_is_refused(self):
        wrong = {**self.wire("lease-reserve", demand={"cores": 1}), "repository": "0" * 64}
        self.assertEqual(self.call(wrong), {"ok": False, "reason": "Not the same project here."})
        self.assertFalse(self.call(self.wire("lease-renew", lease_id="../../x"))["ok"])


class RemoteLeaseClientTests(unittest.TestCase):
    MACHINE = {"name": "Air", "execution_mode": "ssh", "enabled": True, "verification_helper": True,
               "ssh_target": "air.local", "repo_path": "/Users/me/game"}

    def test_a_granted_lease_is_released_after_the_work_and_a_refusal_says_why(self):
        calls = []

        def responses(machine, allowed, wire, timeout, **kwargs):
            calls.append(wire["operation"])
            yield {"ok": True, "lease_id": "abc"} if wire["operation"] == "lease-reserve" else {"ok": True}
        with patch.object(verification_transport, "_responses", side_effect=responses):
            with verification_transport.RemoteLease(self.MACHINE, None, "repo", {"cores": 1}, label="Tests") as lease:
                self.assertTrue(lease.granted)
        self.assertEqual(calls, ["lease-reserve", "lease-release"])

        def refuse(machine, allowed, wire, timeout, **kwargs):
            yield {"ok": False, "reason": "Memory is nearly full on this computer."}
        with patch.object(verification_transport, "_responses", side_effect=refuse):
            with verification_transport.RemoteLease(self.MACHINE, None, "repo", {"cores": 1}) as lease:
                self.assertEqual((lease.granted, lease.reason), (False, "Memory is nearly full on this computer."))

    def test_an_unreachable_helper_is_a_refusal(self):
        with patch.object(verification_transport, "_responses", return_value=iter([])):
            reply = verification_transport.ssh_lease(self.MACHINE, None, "lease-reserve", "repo")
        self.assertEqual((reply["ok"], reply["reason"]), (False, "Air couldn't be reached."))


if __name__ == "__main__":
    unittest.main()


class RoleTests(unittest.TestCase):
    CALM = {"hardware": {"cores": 8, "memory_bytes": 16 * 1024 ** 3}, "memory": {"pressure": "normal"}, "disk": [],
            "power": {"source": "ac"}, "idle_seconds": 5}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def ask(self, role, remote="Pro", **state):
        admission.save_role(role, self.base)
        snapshot = {**self.CALM, **state}
        return admission.reserve("check", admission.demand("low"), remote=remote, snapshot=snapshot, base=self.base)

    def test_each_role_decides_when_this_computer_helps_others(self):
        self.assertTrue(self.ask("dedicated", power={"source": "battery"}, idle_seconds=0)[0])
        self.assertTrue(self.ask("personal")[0])
        self.assertIn("on battery", self.ask("personal", power={"source": "battery"})[1])
        self.assertIn("10 minutes", self.ask("background", idle_seconds=60)[1])
        self.assertTrue(self.ask("background", idle_seconds=900)[0])
        self.assertIn("Disabled", self.ask("disabled")[1])

    def test_a_computers_own_work_is_never_limited_by_its_role(self):
        lease, why = self.ask("disabled", remote="", power={"source": "battery"})
        self.assertTrue(lease, why)

    def test_the_role_defaults_to_personal_and_only_known_roles_are_kept(self):
        self.assertEqual(admission.role(self.base), "personal")
        admission.save_role("turbo", self.base)
        self.assertEqual(admission.role(self.base), "personal")
        admission.save_role("background", self.base)
        self.assertEqual(admission.role(self.base), "background")


class RenamedRepositoryTests(unittest.TestCase):
    """Two copies of one repository under different remote addresses (a renamed GitHub repository) are one project."""
    setUp = candidate_tests.CandidateTests.setUp

    def renamed_helper(self):
        alias = self.root / "renamed.git"
        alias.symlink_to(self.remote)  # the same repository, reached by another address
        subprocess.run(["git", "-C", str(self.helper), "remote", "set-url", "origin", str(alias)], check=True)

    def test_the_first_commit_fingerprint_recognises_a_renamed_repository(self):
        from orchestrator.verification_transport import project_identity, repository_roots
        self.renamed_helper()
        owner_id, helper_id = repository_identity(self.owner), repository_identity(self.helper)
        self.assertNotEqual(owner_id, helper_id)                               # the addresses differ
        roots = repository_roots(self.owner)
        self.assertEqual(roots, repository_roots(self.helper))                 # the history doesn't
        self.assertEqual(project_identity(self.helper, {"repository": owner_id, "roots": roots}), owner_id)
        self.assertEqual(project_identity(self.helper, {"repository": owner_id}), helper_id)     # no fingerprint: refused
        self.assertEqual(project_identity(self.helper, {"repository": owner_id, "roots": "0" * 64}), helper_id)

    def test_a_renamed_helper_grants_leases_for_the_project(self):
        self.renamed_helper()
        from orchestrator.verification_transport import repository_roots
        wire = {"protocol": PROTOCOL_VERSION, "repository": repository_identity(self.owner), "operation": "lease-reserve",
                "roots": repository_roots(self.owner), "demand": {"cores": 1, "memory_gb": 1.0}}
        out = subprocess.run([sys.executable, "-m", "orchestrator.scripts.verification_worker", str(self.helper)],
                             input=json.dumps(wire), text=True, capture_output=True, check=True, timeout=20,
                             env={**os.environ, "ORCHESTRATOR_USER_STATE_DIR": calm_state(self.root / "state")})
        self.assertTrue(json.loads(out.stdout)["ok"])

    def test_an_unrelated_repository_is_still_refused(self):
        from orchestrator.verification_transport import project_identity
        other = self.root / "other"
        subprocess.run(["git", "init", "-q", str(other)], check=True)
        subprocess.run(["git", "-C", str(other), "-c", "user.name=t", "-c", "user.email=t@e.com", "commit", "-q", "--allow-empty", "-m", "x"], check=True)
        from orchestrator.verification_transport import repository_roots
        request = {"repository": "f" * 64, "roots": repository_roots(other)}
        self.assertNotEqual(project_identity(self.helper, request), "f" * 64)
