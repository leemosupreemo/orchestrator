from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

from orchestrator import slack_alerts


class SlackAlertsTests(unittest.TestCase):
    ORIGIN = "https://orchestrator.example.com"
    MANUAL = {"notification_webhook": "https://hooks.example.com/legacy", "notification_webhook_paused": True}
    WEBHOOK = "https://hooks.slack.com/services/T123/B456/webhook-secret"

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(slack_alerts, "user_state_dir", return_value=self.root / "user"))
        self.enterContext(patch.dict("os.environ", {
            "ORCHESTRATOR_SLACK_CLIENT_ID": "client",
            "ORCHESTRATOR_SLACK_CLIENT_SECRET": "client-secret",
            "ORCHESTRATOR_SLACK_REDIRECT_URI": self.ORIGIN + "/slack-auth.html",
        }))

    def start(self):
        url = slack_alerts.start(self.root, self.ORIGIN, "owner")
        params = parse_qs(urlsplit(url).query)
        self.assertEqual(params["scope"], ["incoming-webhook"])
        self.assertEqual(params["redirect_uri"], [self.ORIGIN + "/slack-auth.html"])
        self.assertNotIn("client-secret", url)
        return params["state"][0]

    def complete(self, state, session="owner", origin=None):
        slack_alerts.complete(self.root, origin or self.ORIGIN, session, state, "one-time-code", False)

    def reply(self):
        return {"ok": True, "scope": "incoming-webhook", "access_token": "unused-bot-token",
                "team": {"name": "My Workspace"}, "incoming_webhook": {
                    "url": self.WEBHOOK, "channel": "#builds",
                    "configuration_url": "https://team.slack.com/services/B456",
                }}

    def test_oauth_connection_replaces_delivery_and_disconnect_keeps_it_off(self):
        state = self.start()
        with patch.object(slack_alerts, "_exchange", return_value=self.reply()):
            self.complete(state)
        self.assertEqual(slack_alerts.connection(self.root, self.MANUAL)["url"], self.WEBHOOK)
        public = slack_alerts.public_state(self.root, self.MANUAL)
        self.assertEqual((public["channel"], public["workspace"], public["paused"]), ("#builds", "My Workspace", False))
        saved = slack_alerts._path(self.root).read_text()
        self.assertNotIn("unused-bot-token", saved)
        for secret in ("webhook-secret", "client-secret", "one-time-code"):
            self.assertNotIn(secret, str(public))
        slack_alerts.configure(self.root, self.MANUAL, "clear")
        self.assertFalse(slack_alerts.connection(self.root, self.MANUAL)["url"])
        self.assertEqual(slack_alerts.public_state(self.root, self.MANUAL)["manage_url"],
                         "https://team.slack.com/services/B456")

    def test_state_is_one_time_and_tied_to_owner_project_and_origin(self):
        state = self.start()
        with patch.object(slack_alerts, "_exchange", return_value=self.reply()) as exchange:
            for kwargs in ({"session": "other"}, {"origin": "https://other.example.com"}):
                with self.assertRaises(slack_alerts.SlackError):
                    self.complete(state, **kwargs)
            with self.assertRaises(slack_alerts.SlackError):
                slack_alerts.complete(self.root / "other", self.ORIGIN, "owner", state, "one-time-code", False)
            exchange.assert_not_called()
            self.complete(state)
            with self.assertRaises(slack_alerts.SlackError):
                self.complete(state)
            self.assertEqual(exchange.call_count, 1)

    def test_rejected_or_unsafe_oauth_preserves_manual_webhook(self):
        with self.assertRaisesRegex(slack_alerts.SlackError, "HTTPS"):
            slack_alerts.start(self.root, "http://127.0.0.1:8765", "owner")
        state = self.start()
        reply = self.reply()
        reply["incoming_webhook"]["url"] = "https://other.example.com/services/T/B/token"
        with patch.object(slack_alerts, "_exchange", return_value=reply):
            with self.assertRaisesRegex(slack_alerts.SlackError, "webhook"):
                self.complete(state)
        conn = slack_alerts.connection(self.root, self.MANUAL)
        self.assertEqual(conn["url"], self.MANUAL["notification_webhook"])
        self.assertTrue(conn["paused"])
        state = self.start()
        slack_alerts.configure(self.root, self.MANUAL, "clear")
        with patch.object(slack_alerts, "_exchange") as exchange:
            with self.assertRaises(slack_alerts.SlackError):
                self.complete(state)
            exchange.assert_not_called()

    def test_a_canceled_authorization_changes_nothing_and_cannot_be_replayed(self):
        state = self.start()
        with patch.object(slack_alerts, "_exchange") as exchange:
            with self.assertRaisesRegex(slack_alerts.SlackError, "canceled"):
                slack_alerts.complete(self.root, self.ORIGIN, "owner", state, "", True)
            exchange.assert_not_called()
            with self.assertRaises(slack_alerts.SlackError):          # the attempt is spent
                self.complete(state)
        self.assertEqual(slack_alerts.connection(self.root, self.MANUAL)["url"], self.MANUAL["notification_webhook"])

    def test_a_misconfigured_slack_app_hides_sign_in_instead_of_half_working(self):
        for redirect in ("http://orchestrator.example.com/slack-auth.html", self.ORIGIN + "/elsewhere",
                         self.ORIGIN + "/slack-auth.html?x=1", "https://user@orchestrator.example.com/slack-auth.html", ""):
            with self.subTest(redirect=redirect), patch.dict("os.environ", {"ORCHESTRATOR_SLACK_REDIRECT_URI": redirect}):
                self.assertNotIn("oauth_enabled", slack_alerts.public_state(self.root, self.MANUAL))
                with self.assertRaisesRegex(slack_alerts.SlackError, "configured Slack app"):
                    slack_alerts.start(self.root, self.ORIGIN, "owner")
        self.assertTrue(slack_alerts.public_state(self.root, self.MANUAL)["oauth_enabled"])
        with patch.dict("os.environ", {"ORCHESTRATOR_SLACK_CLIENT_ID": ""}):
            self.assertNotIn("oauth_enabled", slack_alerts.public_state(self.root, self.MANUAL))

    def test_manual_webhook_can_be_set_paused_resumed_and_must_be_https(self):
        with self.assertRaisesRegex(slack_alerts.SlackError, "https"):
            slack_alerts.configure(self.root, {}, "set", "http://hooks.example.com/x")
        with self.assertRaisesRegex(slack_alerts.SlackError, "Save a webhook first"):
            slack_alerts.configure(self.root, {}, "pause")
        slack_alerts.configure(self.root, {}, "set", "https://hooks.example.com/mine")
        self.assertEqual(slack_alerts.connection(self.root, {}), {"url": "https://hooks.example.com/mine", "paused": False})
        slack_alerts.configure(self.root, {}, "pause")
        self.assertTrue(slack_alerts.connection(self.root, {})["paused"])
        slack_alerts.configure(self.root, {}, "resume")
        self.assertFalse(slack_alerts.connection(self.root, {})["paused"])

