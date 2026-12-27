from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from unittest import mock

from orchestrator import account, local_connect

STATIC = Path(__file__).resolve().parents[1] / "orchestrator" / "web" / "static"


def test_secondary_account_access_keeps_original_owner_and_revokes_independently(tmp_path: Path) -> None:
    machine_file = tmp_path / "machine.json"
    auth_file = tmp_path / "authorized_accounts.json"
    primary = {
        "machine_id": "m-primary",
        "machine_secret": "sec-primary",
        "owner_email": "owner@example.com",
        "name": "Leemos MacBook Pro",
    }
    machine_file.write_text(json.dumps(primary), encoding="utf-8")

    with mock.patch.object(account, "authorized_accounts_path", return_value=auth_file), \
         mock.patch.object(account, "machine_path", return_value=machine_file), \
         mock.patch.object(account, "connect", return_value={
             "machine_id": "m-secondary",
             "machine_secret": "sec-secondary",
             "owner_email": "neemaa@example.com",
             "name": "Leemos MacBook Pro",
         }), \
         mock.patch.object(account, "call") as mock_call:
        granted = account.authorize_secondary_account(primary)
        assert granted["email"] == "neemaa@example.com"
        assert granted["role"] == "member"
        # Primary owner remains intact in machine.json and was never asked to leave
        assert json.loads(machine_file.read_text(encoding="utf-8"))["owner_email"] == "owner@example.com"
        mock_call.assert_not_called()

        # Revoking secondary account leaves primary owner intact and revokes both hosted share/invite and secondary pairing
        assert account.revoke_authorized_account("neemaa@example.com") is True
        assert account.load_authorized_accounts() == []
        called_paths = [c.args[0] for c in mock_call.call_args_list]
        assert "machine/revoke-access" in called_paths
        assert "machine/leave" in called_paths
        assert mock_call.call_args[1]["machine"]["machine_id"] == "m-secondary"
        assert json.loads(machine_file.read_text(encoding="utf-8"))["owner_email"] == "owner@example.com"


def test_local_pairing_secondary_prompt_does_not_disconnect_owner(tmp_path: Path) -> None:
    prompts: list[str] = []
    primary = {"machine_id": "m-1", "owner_email": "owner@example.com", "name": "Mac"}

    def fake_ask(msg: str) -> bool:
        prompts.append(msg)
        return True

    def fake_authorize(prev, **opts):
        opts["on_code"]("ABCD1234")
        assert opts["approve"]("neemaa@example.com") is True
        return {"email": "neemaa@example.com", "role": "member"}

    pairing = local_connect.LocalPairing(ask=fake_ask, poll_every=0.01)
    with mock.patch.object(account, "load_machine", return_value=primary), \
         mock.patch.object(account, "authorize_secondary_account", side_effect=fake_authorize):
        started = pairing.start(wait=2)
        assert started["code"] == "ABCD1234"
        pairing._thread.join(timeout=2)

    assert len(prompts) == 1
    assert "Allow access to this computer?" in prompts[0]
    assert "neemaa@example.com" in prompts[0]
    assert "owner@example.com remains connected" in prompts[0]
    # status() never exposes owner_email before authorization
    with mock.patch.object(account, "load_machine", return_value=primary):
        st = pairing.status()
    assert "owner_email" not in st


def test_account_js_renders_looking_for_orchestrator_and_request_access() -> None:
    if not shutil.which("node"):
        return
    script = r"""
require(process.argv[1]);
require(process.argv[2]);
const searching = Account.renderMachines([], { localSearching: true });
const other = Account.renderMachines(
  [{ id: 'm-other', name: 'Work Mini', online: true }],
  { local: { orchestrator: true, name: 'Leemos MacBook Pro', machine_id: 'm-primary' }, localSearching: false }
);
console.log(JSON.stringify({ searching, other }));
"""
    res = subprocess.run(["node", "-e", script, str(STATIC / "html.js"), str(STATIC / "account.js")], capture_output=True, text=True, timeout=10)
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    assert "Looking for Orchestrator…" in out["searching"]
    assert "Connected to another account" in out["other"]
    assert "Request access" in out["other"]
    assert "Connect another computer" in out["other"]


def test_configuration_render_access_allows_removing_secondary_member_and_hides_internal_labels() -> None:
    if not shutil.which("node"):
        return
    script = r"""
require(process.argv[1]);
require(process.argv[2]);
const html = ConfigurationPages.render('access', {
  allowed_emails: [
    { email: 'owner@example.com', source: 'account' },
    { email: 'neemaa@example.com', source: 'authorized_operator' },
  ],
  sign_ins: [],
  audit: [],
}).html;
console.log(html);
"""
    res = subprocess.run(["node", "-e", script, str(STATIC / "html.js"), str(STATIC / "configuration.js")], capture_output=True, text=True, timeout=10)
    assert res.returncode == 0, res.stderr
    assert "Owner" in res.stdout
    assert "Member" in res.stdout
    assert "authorized_operator" not in res.stdout
    assert 'data-config-action="access-remove" data-email="neemaa@example.com"' in res.stdout


def test_style_css_has_single_font_face_declaration_per_font() -> None:
    css = (STATIC / "style.css").read_text(encoding="utf-8")
    assert css.count("@font-face") == 3


def test_control_plane_invite_accept_shared_discovery_isolation_and_revoke() -> None:
    import sys
    cf_dir = Path(__file__).resolve().parents[1] / "cloud" / "functions"
    if str(cf_dir) not in sys.path:
        sys.path.insert(0, str(cf_dir))
    import control_plane as cp

    store = cp.MemoryStore()
    now = [1000.0]
    plane = cp.ControlPlane(store, now=lambda: now[0])
    owner = {"uid": "u-owner", "email": "owner@example.com", "email_verified": True}
    invitee = {"uid": "u-guest", "email": "guest@example.com", "email_verified": True}
    stranger = {"uid": "u-stranger", "email": "stranger@example.com", "email_verified": True}

    mid = "m_0123456789abcdef"
    mid, _machine, secret = plane._create_machine(owner["uid"], owner["email"], {"name": "Leemos MacBook Pro", "os": "macOS", "version": "1.0"}, mid)
    store.update("machines", mid, {"last_seen": now[0], "endpoint": "https://mac.example.com"})
    auth_hdr = f"Machine {mid}:{secret}"

    # 1. Owner invites guest
    res = plane.invite_email(auth_hdr, {"email": "guest@example.com"})
    assert res["ok"] is True

    # Stranger sees nothing
    stranger_view = plane.list_machines(stranger)
    assert stranger_view["machines"] == []
    assert stranger_view["invitations"] == []

    # Invitee sees pending invitation
    inv_view = plane.list_machines(invitee)
    assert inv_view["machines"] == []
    assert len(inv_view["invitations"]) == 1
    assert inv_view["invitations"][0]["machine_id"] == mid

    # 2. Invitee accepts without Terminal
    accepted = plane.accept_invite(invitee, {"machine_id": mid})
    assert accepted["ok"] is True
    assert accepted["machine"]["shared"] is True

    # Invitee now discovers the shared computer automatically
    shared_view = plane.list_machines(invitee)
    assert shared_view["invitations"] == []
    assert len(shared_view["machines"]) == 1
    assert shared_view["machines"][0]["shared"] is True
    assert shared_view["machines"][0]["access_role"] == "member"
    assert shared_view["machines"][0]["shared_by"] == "owner@example.com"

    # Invitee can open (issue_ticket) and read snapshot, but cannot remove owner's machine
    ticket = plane.issue_ticket(invitee, {"machine_id": mid})
    assert ticket["ticket"]
    try:
        plane.remove_machine(invitee, {"machine_id": mid})
        raise AssertionError("Expected owner-only error")
    except cp.ControlError as exc:
        assert exc.status == 404

    # 3. Owner revokes access -> computer disappears from invitee's account immediately
    plane.revoke_access(auth_hdr, {"email": "guest@example.com"})
    after_revoke = plane.list_machines(invitee)
    assert after_revoke["machines"] == []
    assert after_revoke["invitations"] == []


def test_cli_connect_warns_before_switching_connected_mac(capsys) -> None:
    from orchestrator import cli
    with mock.patch.object(account, "load_machine", return_value={"name": "Mac", "owner_email": "owner@example.com"}):
        rc = cli.connect_command(None, status_only=False, switch=False)
    out = capsys.readouterr().out
    assert rc == 0
    assert "already connected to owner@example.com" in out
    assert "Settings -> Access & permissions" in out
    assert "orchestrator connect --switch" in out


def test_account_render_machines_shows_shared_and_invitations() -> None:
    if not shutil.which("node"):
        return
    script = r"""
require(process.argv[1]);
require(process.argv[2]);
const html = Account.renderMachines(
  [{ id: 'm1', name: 'Leemos MacBook Pro', online: true, reachable: true, shared: true, shared_by: 'owner@example.com', access_role: 'member', connection: { state: 'ok' } }],
  {
    email: 'guest@example.com',
    invitations: [{ machine_id: 'm2', name: 'MacBook Air', owner_email: 'owner@example.com' }],
  }
);
console.log(html);
"""
    res = subprocess.run(["node", "-e", script, str(STATIC / "html.js"), str(STATIC / "account.js")], capture_output=True, text=True, timeout=10)
    assert res.returncode == 0, res.stderr
    assert "Shared with you" in res.stdout
    assert "Shared by owner@example.com" in res.stdout
    assert "Computers available to you" in res.stdout
    assert "Accept access" in res.stdout
    assert 'data-account-action="accept-invite" data-id="m2"' in res.stdout
    assert "Settings → Access &amp; permissions → Add email" in res.stdout  # where an owner really shares a computer
