from __future__ import annotations

import base64
import email
import stat
import tempfile
import unittest
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

from orchestrator import email_alerts as alerts
from orchestrator import private_files


class EmailAlertsTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.state = self.root / "user-state"
        self.enterContext(patch.object(alerts, "user_state_dir", return_value=self.state))
        self.request = self.enterContext(patch.object(alerts, "_request"))
        self.origin = "https://orchestrator.example.com"
        self.session = "one-owner"
        self.settings = {"notification_emails": ["recipient@example.net"]}
        self.enterContext(patch.dict("os.environ", {
            "ORCHESTRATOR_GMAIL_WEB_OAUTH_CLIENT_ID": "gmail-client",
            "ORCHESTRATOR_GMAIL_WEB_OAUTH_CLIENT_SECRET": "gmail-secret",
            "ORCHESTRATOR_GMAIL_WEB_OAUTH_REDIRECT_URI": self.origin + alerts.CALLBACK,
            "ORCHESTRATOR_GMAIL_DESKTOP_OAUTH_CLIENT_ID": "desktop-client",
            "ORCHESTRATOR_GMAIL_DESKTOP_OAUTH_CLIENT_SECRET": "desktop-secret",
        }))

    def message(self):
        result = EmailMessage()
        result["From"] = "Orchestrator"
        result["To"] = self.settings["notification_emails"][0]
        result["Subject"] = "Test alert"
        result.set_content("Hello!")
        return result

    def start(self, provider, origin=None, sender=""):
        url = alerts.start(self.root, provider, origin or self.origin, self.session, sender)
        return parse_qs(urlsplit(url).query)

    def finish(self, query, origin=None, session=None):
        alerts.finish(self.root, query["state"][0], "one-time-code", False, session or self.session, origin or self.origin)

    def tokens(self, provider):
        return {"access_token": "access", "refresh_token": "refresh", "expires_in": 900, "scope": alerts.SCOPES[provider]}

    def connect_resend(self):
        self.request.side_effect = [{"client_id": "resend-client", "client_secret": "resend-secret"}, self.tokens("resend")]
        query = self.start("resend", sender="alerts@example.com")
        self.finish(query)
        registration, token = self.request.call_args_list
        self.assertEqual(registration.kwargs["body"]["scope"], "emails:send")
        self.assertEqual(registration.kwargs["body"]["token_endpoint_auth_method"], "client_secret_basic")
        self.assertIn("basic", token.kwargs)
        self.request.reset_mock(side_effect=True)

    def test_gmail_uses_verified_identity_send_scope_and_private_storage(self):
        query = self.start("gmail")
        self.assertEqual(query["scope"], [alerts.SCOPES["gmail"]])
        self.assertEqual(query["code_challenge_method"], ["S256"])
        self.request.side_effect = [self.tokens("gmail"), {"email": "account@example.net", "email_verified": True}, {}]
        self.finish(query)
        token_request = self.request.call_args_list[0].kwargs["body"]
        self.assertEqual(token_request["redirect_uri"], self.origin + alerts.CALLBACK)
        self.assertGreaterEqual(len(token_request["code_verifier"]), 43)
        alerts.set_display_name(self.root, "Build Alerts")
        alerts.deliver(self.root, self.settings, [self.message()], test=True)
        sent = self.request.call_args
        self.assertIn("/users/me/messages/send", sent.args[0])
        raw = base64.urlsafe_b64decode(sent.kwargs["body"]["raw"])
        self.assertEqual(email.message_from_bytes(raw)["From"], "Build Alerts <account@example.net>")
        self.assertEqual(sent.kwargs["bearer"], "access")
        self.assertEqual(stat.S_IMODE(alerts._path(self.root).stat().st_mode), 0o600)
        self.assertNotIn("refresh", str(alerts.view(self.root, self.settings)))

    def test_gmail_desktop_callback_and_bad_remote_address(self):
        query = self.start("gmail", origin="http://127.0.0.1:9876")
        self.assertEqual(query["redirect_uri"], ["http://127.0.0.1:9876/email-auth.html"])
        self.assertEqual(query["client_id"], ["desktop-client"])
        with self.assertRaisesRegex(alerts.EmailError, "registered HTTPS"):
            self.start("gmail", origin="https://other.example.net")
        with self.assertRaisesRegex(alerts.EmailError, "HTTPS address"):
            self.start("gmail", origin="http://other.example.net")

    def test_resend_registers_least_scope_and_reports_unverified_domain(self):
        self.connect_resend()
        self.request.side_effect = alerts.ProviderError(403, "validation_error")
        with self.assertRaisesRegex(alerts.EmailError, "verified domain"):
            alerts.deliver(self.root, self.settings, [self.message()], test=True)
        self.assertEqual(self.request.call_args.kwargs["body"]["from"], "Orchestrator <alerts@example.com>")
        with self.assertRaisesRegex(alerts.EmailError, "verified"):
            self.start("resend", sender="onboarding@resend.dev")
        with self.assertRaisesRegex(alerts.EmailError, "valid sender"):
            self.start("resend", sender="not-an-address")

    def test_resend_refresh_rotation_and_invalid_grant_require_reconnect(self):
        self.connect_resend()
        path = alerts._path(self.root)
        private_files.update_json(path, lambda record: record["oauth"]["resend"].update(expires=0))
        self.request.side_effect = [{**self.tokens("resend"), "access_token": "next-access", "refresh_token": "rotated"}, {}, {}]
        alerts.deliver(self.root, self.settings, [self.message()])
        alerts.deliver(self.root, self.settings, [self.message()])
        first, *sends = self.request.call_args_list
        self.assertEqual(first.kwargs["body"]["refresh_token"], "refresh")
        self.assertTrue(all(call.kwargs["bearer"] == "next-access" for call in sends))
        private_files.update_json(path, lambda record: record["oauth"]["resend"].update(expires=0))
        self.request.side_effect = alerts.ProviderError(400, "invalid_grant")
        with self.assertRaisesRegex(alerts.EmailError, "Reconnect"):
            alerts.deliver(self.root, self.settings, [self.message()])
        self.assertEqual(self.request.call_args.kwargs["body"]["refresh_token"], "rotated")
        self.assertEqual(alerts.view(self.root, self.settings)["status"], "reconnect")

    def test_state_is_single_use_and_bound_to_session_and_origin(self):
        query = self.start("gmail")
        for options in ({"session": "another-owner"}, {"origin": "https://other.example.org"}):
            with self.assertRaisesRegex(alerts.EmailError, "did not match"):
                self.finish(query, **options)
        self.request.assert_not_called()
        with self.assertRaisesRegex(alerts.EmailError, "canceled"):
            alerts.finish(self.root, query["state"][0], "", True, self.session, self.origin)
        with self.assertRaisesRegex(alerts.EmailError, "did not match"):
            self.finish(query)
        self.request.assert_not_called()

    def test_manual_credentials_are_retained_when_switching_or_disconnecting_oauth(self):
        legacy = {**self.settings, "smtp_email": "old@example.com", "smtp_password": "app-password"}
        alerts.save_manual(self.root, legacy, "gmail", "", "")
        alerts.save_manual(self.root, legacy, "resend", "manual@example.com", "api-key")
        self.connect_resend()
        self.request.return_value = {}
        self.assertTrue(alerts.disconnect(self.root, legacy))
        self.assertIn("/revoke", self.request.call_args.args[0])
        self.assertEqual(self.request.call_args.kwargs["body"]["token"], "refresh")
        view = alerts.view(self.root, legacy)
        self.assertEqual(view["status"], "disconnected")
        self.assertTrue(view["manual"]["gmail"]["saved"])
        self.assertTrue(view["manual"]["resend"]["saved"])
        with self.assertRaisesRegex(alerts.EmailError, "Connect"):
            alerts.deliver(self.root, legacy, [self.message()])
        alerts.save_manual(self.root, {}, "gmail", "", "")
        with patch.object(alerts.smtplib, "SMTP") as smtp:
            alerts.deliver(self.root, legacy, [self.message()], test=True)
        smtp.return_value.__enter__.return_value.login.assert_called_once_with("old@example.com", "app-password")

    def test_failed_reconnect_and_explicit_disconnect_keep_safe_state(self):
        self.connect_resend()
        query = self.start("resend", sender="another@example.com")
        self.request.side_effect = alerts.ProviderError(400, "invalid_grant")
        with self.assertRaisesRegex(alerts.EmailError, "rejected"):
            self.finish(query)
        self.assertEqual(alerts.view(self.root, self.settings)["sender"], "alerts@example.com")
        self.assertFalse(alerts.disconnect(self.root, self.settings))
        self.assertEqual(alerts.view(self.root, self.settings)["status"], "disconnected")
