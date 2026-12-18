"""Connect Slack with OAuth and store the webhook used by the existing notifier."""
from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import json
import os
import re
import secrets
import time
from pathlib import Path
from urllib.parse import quote_plus, urlencode, urlsplit

from orchestrator import notifier, private_files
from orchestrator.project_config import user_state_dir

CALLBACK = "/slack-auth.html"
SCOPE = "incoming-webhook"
CLIENT_SECRET_ENV = "ORCHESTRATOR_SLACK_CLIENT_SECRET"
WEBHOOK_URL = re.compile(r"https://hooks\.slack\.com/services/[A-Za-z0-9]+/[A-Za-z0-9]+/[A-Za-z0-9_-]+")
MANAGE_URL = re.compile(r"https://[A-Za-z0-9-]+\.slack\.com/services/[A-Za-z0-9]+")


class SlackError(ValueError):
    pass


def _credentials() -> tuple[str, str, str]:
    client_id = os.environ.get("ORCHESTRATOR_SLACK_CLIENT_ID", "").strip()
    client_secret = os.environ.get(CLIENT_SECRET_ENV, "").strip()
    redirect = os.environ.get("ORCHESTRATOR_SLACK_REDIRECT_URI", "").strip()
    try:
        parsed = urlsplit(redirect)
    except ValueError:
        redirect = ""
    else:
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
                or parsed.path != CALLBACK or parsed.query or parsed.fragment):
            redirect = ""
    return client_id, client_secret, redirect


def _path(root: Path) -> Path:
    key = hashlib.sha256(os.fsencode(root.resolve())).hexdigest()
    return user_state_dir() / "slack-alerts" / f"{key}.json"


def _read(root: Path) -> dict:
    try:
        return json.loads(_path(root).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def _connection(record: dict, settings: dict) -> dict:
    return record.get("connection", {"url": settings.get("notification_webhook", ""),
                                     "paused": bool(settings.get("notification_webhook_paused"))})


def connection(root: Path, settings: dict) -> dict:
    return _connection(_read(root), settings)


def public_state(root: Path, settings: dict) -> dict:
    saved = connection(root, settings)
    url = saved.get("url", "")
    result = {"set": bool(url), "host": notifier.host_of(url), "paused": bool(saved.get("paused"))}
    if all(_credentials()):
        result["oauth_enabled"] = True
    for key in ("channel", "workspace", "manage_url"):
        if saved.get(key):
            result[key] = saved[key]
    return result


def configure(root: Path, settings: dict, op: str, url: str = "") -> None:
    def update(record):
        saved = _connection(record, settings)
        if op == "set":
            if not notifier.valid_webhook(url):
                raise SlackError("The webhook must be an https:// URL")
            saved = {"url": url, "paused": False}
        elif op == "clear":
            saved = {"url": "", "paused": False, "manage_url": saved.get("manage_url", "")}
        else:
            if not saved.get("url"):
                raise SlackError("Save a webhook first")
            saved["paused"] = op == "pause"
        if op in ("set", "clear"):
            record.pop("attempt", None)
        record["connection"] = saved

    private_files.update_json(_path(root), update)


def _registered_redirect(origin: str, redirect: str) -> None:
    if origin + CALLBACK != redirect:
        raise SlackError("Open Orchestrator at its registered HTTPS address to connect Slack.")


def start(root: Path, origin: str, session: str) -> str:
    client_id, secret, redirect = _credentials()
    if not client_id or not secret or not redirect:
        raise SlackError("Slack sign-in needs a configured Slack app. Use Manual setup or contact the administrator.")
    _registered_redirect(origin, redirect)
    state = secrets.token_urlsafe(32)
    private_files.update_json(_path(root), lambda record: {
        **record, "attempt": {"session": session, "state": state, "origin": origin, "expires": time.time() + 600},
    })
    return "https://slack.com/oauth/v2/authorize?" + urlencode({
        "client_id": client_id, "redirect_uri": redirect, "scope": SCOPE, "state": state,
    })


def _exchange(client_id: str, secret: str, redirect: str, code: str) -> dict:
    basic = base64.b64encode(f"{quote_plus(client_id)}:{quote_plus(secret)}".encode()).decode()
    # A fixed HTTPS endpoint keeps authorization headers off any redirect.
    conn = http.client.HTTPSConnection("slack.com", timeout=10)
    try:
        conn.request("POST", "/api/oauth.v2.access", urlencode({"redirect_uri": redirect, "code": code}), {
            "Authorization": f"Basic {basic}", "Content-Type": "application/x-www-form-urlencoded",
        })
        response = conn.getresponse()
        if response.status == 200:
            data = json.loads(response.read(128_000))
            if isinstance(data, dict) and data.get("ok") is True:
                return data
    except (OSError, http.client.HTTPException, ValueError):
        raise SlackError("Could not reach Slack. Try connecting again.") from None
    finally:
        conn.close()
    raise SlackError("Slack rejected the connection. Try again or check your workspace’s app approval settings.")


def complete(root: Path, origin: str, session: str, state: str, code: str, canceled: bool) -> None:
    client_id, secret, redirect = _credentials()
    _registered_redirect(origin, redirect)

    def consume(record):
        pending = record.get("attempt", {})
        if (not state.isascii() or not state or not hmac.compare_digest(pending.get("state", ""), state)
                or pending.get("session") != session or pending.get("origin") != origin or pending.get("expires", 0) < time.time()):
            raise SlackError("This Slack sign-in expired or did not match. Start again from Alerts.")
        record["attempt"] = {"claim": state}

    private_files.update_json(_path(root), consume)
    try:
        if canceled or not code:
            raise SlackError("Slack authorization was canceled or denied. Connect again when you’re ready.")
        if not client_id or not secret:
            raise SlackError("Slack sign-in is unavailable. Check the deployment’s Slack app settings.")
        data = _exchange(client_id, secret, redirect, code)
        webhook = data.get("incoming_webhook")
        url = webhook.get("url") if isinstance(webhook, dict) else None
        if not isinstance(url, str) or not WEBHOOK_URL.fullmatch(url):
            raise SlackError("Slack did not provide a channel webhook. Connect again and choose a channel.")
        team = data.get("team")
        manage_url = webhook.get("configuration_url", "")
        saved = {
            "url": url, "paused": False,
            "channel": str(webhook.get("channel") or "")[:120],
            "workspace": str(team.get("name") or "")[:120] if isinstance(team, dict) else "",
            "manage_url": manage_url if isinstance(manage_url, str) and MANAGE_URL.fullmatch(manage_url) else "",
        }

        def save(record):
            if record.get("attempt", {}).get("claim") != state:
                raise SlackError("Alert settings changed during sign-in. Start again from Alerts.")
            record["connection"] = saved
            record.pop("attempt", None)

        private_files.update_json(_path(root), save)
    finally:
        def clean(record):
            if record.get("attempt", {}).get("claim") == state:
                record.pop("attempt", None)

        private_files.update_json(_path(root), clean)
