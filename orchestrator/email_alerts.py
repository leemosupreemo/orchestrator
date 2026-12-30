"""Local credentials and transports for Orchestrator's email notifications."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import smtplib
import time
from email.headerregistry import Address
from email.message import Message
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote_plus, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from orchestrator import private_files
from orchestrator.project_config import user_state_dir
from orchestrator.tls import verified_context

PROVIDERS = ("gmail", "resend")
SENDER_KEYS = {"gmail": "smtp_email", "resend": "resend_from_email"}
SECRET_KEYS = {"gmail": "smtp_password", "resend": "resend_api_key"}
GMAIL_SCOPE = "https://www.googleapis.com/auth/gmail.send"
SCOPES = {"gmail": f"openid email {GMAIL_SCOPE}", "resend": "emails:send"}
RESEND = "https://api.resend.com"
AUTHORIZE = {"gmail": "https://accounts.google.com/o/oauth2/v2/auth", "resend": RESEND + "/oauth/authorize"}
TOKEN = {"gmail": "https://oauth2.googleapis.com/token", "resend": RESEND + "/oauth/token"}
REVOKE = {"gmail": "https://oauth2.googleapis.com/revoke", "resend": RESEND + "/oauth/revoke"}
CALLBACK = "/email-auth.html"
ADDRESS = re.compile(r"[A-Za-z0-9_.+%'-]+@(?:[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?\.)+[A-Za-z0-9-]+")
LOOPBACK = {"localhost", "127.0.0.1", "::1"}


class EmailError(ValueError):
    pass


class ProviderError(EmailError):
    def __init__(self, status: int, kind: str = ""):
        self.status = status
        self.kind = kind
        super().__init__("The email provider could not complete the request. Try again.")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _request(url, *, body=None, form=False, bearer="", basic=""):
    headers = {"Accept": "application/json"}
    content = None
    if body is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded" if form else "application/json"
        content = (urlencode(body) if form else json.dumps(body)).encode()
    if bearer:
        headers["Authorization"] = f"Bearer {bearer}"
    if basic:
        headers["Authorization"] = f"Basic {basic}"
    try:
        with build_opener(NoRedirect()).open(Request(url, content, headers), timeout=10) as response:
            content = response.read(128_000)
            result = json.loads(content) if content else {}
            if not isinstance(result, dict):
                raise EmailError("The email provider returned an unexpected response. Try again.")
            return result
    except HTTPError as error:
        try:
            details = json.loads(error.read(8192))
            kind = (details.get("error") or details.get("name")) if isinstance(details, dict) else ""
        except (ValueError, OSError):
            kind = ""
        finally:
            error.close()
        raise ProviderError(error.code, kind if isinstance(kind, str) else "") from None
    except (URLError, OSError, ValueError):
        raise EmailError("Could not reach the email provider. Try again.") from None


def _path(root: Path) -> Path:
    project = hashlib.sha256(os.fsencode(root.resolve())).hexdigest()
    return user_state_dir() / "email" / f"{project}.json"


def _read(root: Path) -> dict:
    try:
        return json.loads(_path(root).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def _update(root: Path, mutate):
    return private_files.update_json(_path(root), mutate)


def sender_address(value: str) -> str:
    value = value.strip() if isinstance(value, str) else ""
    if len(value) > 254 or not ADDRESS.fullmatch(value):
        raise EmailError("Enter a valid sender email address.")
    return value


def _resend_sender(value: str) -> str:
    value = sender_address(value)
    if value.rsplit("@", 1)[1].lower() == "resend.dev":
        raise EmailError("Use a sender address on a domain already verified in your Resend account.")
    return value


def _manual(record, settings, provider):
    if provider in record.get("manual", {}):
        return record["manual"][provider]
    return {"sender": settings.get(SENDER_KEYS[provider], ""), "secret": settings.get(SECRET_KEYS[provider], "")}


def _provider(settings, record):
    provider = record.get("provider", settings.get("notification_provider"))
    return provider if provider in PROVIDERS else "gmail"


def view(root, settings):
    record = _read(root)
    provider = _provider(settings, record)
    mode = record.get("mode", "manual")
    grant = record.get("oauth", {}).get(provider, {})
    manual = {key: _manual(record, settings, key) for key in PROVIDERS}
    sender = grant.get("sender", "") if mode == "oauth" else manual[provider].get("sender", "")
    if mode == "off":
        sender = ""
    ready = bool(sender and (grant.get("refresh_token") if mode == "oauth" else manual[provider].get("secret")))
    return {
        "provider": provider, "providers": list(PROVIDERS), "recipients": list(settings.get("notification_emails", [])),
        "sender": sender, "status": "reconnect" if mode == "oauth" and grant.get("revoked") else "connected" if ready else "disconnected",
        "mode": mode, "display_name": _display_name(record, settings, provider),
        "manual": {key: {"sender": item.get("sender", ""), "saved": bool(item.get("secret"))} for key, item in manual.items()},
    }


def _display_name(record, settings, provider):
    legacy = settings.get("resend_display_name") if provider == "resend" else ""
    return record.get("display_name", legacy) or "Orchestrator"


def set_display_name(root, name):
    if len(name) > 100 or any(ord(char) < 32 or ord(char) == 127 for char in name):
        raise EmailError("Use a display name of up to 100 characters on one line.")
    _update(root, lambda record: {**record, "display_name": name.strip()})


def save_manual(root, settings, provider, sender, secret):
    if provider not in PROVIDERS:
        raise EmailError("Choose Gmail or Resend.")
    if len(secret) > 500 or any(ord(char) < 32 for char in secret):
        raise EmailError("Enter a valid app password or API key.")

    def save(record):
        previous = _manual(record, settings, provider)
        address = sender or previous.get("sender", "")
        password = secret or previous.get("secret", "")
        if not address or not password:
            raise EmailError("Enter the sender address and its app password or API key.")
        address = _resend_sender(address) if provider == "resend" else sender_address(address)
        record.setdefault("manual", {})[provider] = {"sender": address, "secret": password}
        record.update(provider=provider, mode="manual")
        record.pop("pending", None)
        record.pop("flow", None)

    _update(root, save)


def _google_client(redirect):
    remote = urlsplit(redirect).scheme == "https"
    prefix = "ORCHESTRATOR_GMAIL_WEB_OAUTH_" if remote else "ORCHESTRATOR_GMAIL_DESKTOP_OAUTH_"
    client_id = os.environ.get(prefix + "CLIENT_ID", "").strip()
    client_secret = os.environ.get(prefix + "CLIENT_SECRET", "").strip()
    if not client_id or not client_secret:
        raise EmailError("Gmail sign-in is unavailable here. Ask the administrator to configure Gmail OAuth or use an app password.")
    if remote and redirect != os.environ.get(prefix + "REDIRECT_URI", "").strip():
        raise EmailError("Open Orchestrator at its registered HTTPS address to connect Gmail.")
    return {"client_id": client_id, "client_secret": client_secret}


def _resend_client(record, redirect):
    clients = record.setdefault("resend_clients", {})
    if redirect in clients:
        return clients[redirect]
    confidential = urlsplit(redirect).scheme == "https"
    details = _request(RESEND + "/oauth/register", body={
        "client_name": "Orchestrator", "redirect_uris": [redirect], "scope": SCOPES["resend"],
        "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
        "token_endpoint_auth_method": "client_secret_basic" if confidential else "none",
    })
    if not details.get("client_id") or (confidential and not details.get("client_secret")):
        raise EmailError("Resend could not register this Orchestrator address. Try again.")
    if len(clients) >= 8:
        clients.pop(next(iter(clients)))
    client = {"client_id": details["client_id"], "client_secret": details.get("client_secret", "")}
    clients[redirect] = client
    return client


def _callback(origin):
    try:
        parsed = urlsplit(origin)
        _ = parsed.port
    except ValueError:
        raise EmailError("Open Orchestrator in your browser and try again.") from None
    if (not parsed.hostname or parsed.username is not None or parsed.path or parsed.query or parsed.fragment
            or (parsed.scheme != "https" and (parsed.scheme != "http" or parsed.hostname not in LOOPBACK))):
        raise EmailError("Open Orchestrator using its HTTPS address or on this computer to connect email.")
    return origin + CALLBACK


def start(root, provider, origin, session, sender=""):
    if provider not in PROVIDERS:
        raise EmailError("Choose Gmail or Resend.")
    redirect = _callback(origin)
    sender = _resend_sender(sender) if provider == "resend" else ""
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")

    def create(record):
        client = _google_client(redirect) if provider == "gmail" else _resend_client(record, redirect)
        record["flow"] = state
        record["pending"] = {"provider": provider, "redirect": redirect, "session": session, "state": state,
                             "verifier": verifier, "sender": sender, "expires": time.time() + 600, **client}

    pending = _update(root, create)["pending"]
    query = {"client_id": pending["client_id"], "redirect_uri": redirect, "response_type": "code",
             "scope": SCOPES[provider], "state": state, "code_challenge": challenge, "code_challenge_method": "S256"}
    if provider == "gmail":
        query.update(access_type="offline", prompt="consent select_account")
    return AUTHORIZE[provider] + "?" + urlencode(query)


def _token_request(url, provider, grant, body):
    client_id = grant["client_id"]
    secret = grant.get("client_secret")
    if secret and provider == "resend":
        basic = base64.b64encode(f"{quote_plus(client_id)}:{quote_plus(secret)}".encode()).decode()
        return _request(url, body=body, form=True, basic=basic)
    if provider != "gmail" or url != REVOKE["gmail"]:
        body["client_id"] = client_id
        if secret:
            body["client_secret"] = secret
    return _request(url, body=body, form=True)


def _tokens(provider, response, previous=None):
    previous = previous or {}
    access = response.get("access_token")
    refresh = response.get("refresh_token") or (previous.get("refresh_token") if provider == "gmail" else None)
    scope = response.get("scope")
    required = GMAIL_SCOPE if provider == "gmail" else SCOPES[provider]
    expires = response.get("expires_in")
    if (not isinstance(access, str) or not access or not isinstance(refresh, str) or not refresh
            or (scope is not None and (not isinstance(scope, str) or required not in scope.split()))
            or not isinstance(expires, (int, float)) or not 0 < expires <= 86400):
        raise EmailError("The provider did not grant ongoing send access. Reconnect and allow sending email.")
    return {"access_token": access, "refresh_token": refresh, "expires": time.time() + expires}


def finish(root, state, code, canceled, session, origin):
    pending = None
    redirect = _callback(origin)

    def consume(record):
        nonlocal pending
        saved = record.get("pending", {})
        if (not state or not hmac.compare_digest(saved.get("state", ""), state) or saved.get("session") != session
                or saved.get("redirect") != redirect or saved.get("expires", 0) < time.time()):
            raise EmailError("This email sign-in expired or did not match. Start again.")
        pending = record.pop("pending")

    _update(root, consume)
    if canceled or not code:
        raise EmailError("Email sign-in was canceled or denied. Connect again to grant send access.")

    provider = pending["provider"]

    def connect(record):
        if record.get("flow") != state:
            raise EmailError("Email settings changed during sign-in. Start again.")
        try:
            response = _token_request(TOKEN[provider], provider, pending, {
                "grant_type": "authorization_code", "code": code, "redirect_uri": redirect, "code_verifier": pending["verifier"],
            })
            tokens = _tokens(provider, response)
            sender = pending["sender"]
            if provider == "gmail":
                identity = _request("https://openidconnect.googleapis.com/v1/userinfo", bearer=tokens["access_token"])
                if identity.get("email_verified") is not True:
                    raise EmailError("Google did not confirm this sender address. Reconnect your Gmail account.")
                sender = sender_address(identity.get("email") or "")
        except ProviderError:
            raise EmailError("The provider rejected this sign-in. Reconnect and allow sending email.") from None
        record.setdefault("oauth", {})[provider] = {
            "sender": sender, "client_id": pending["client_id"], "client_secret": pending["client_secret"], **tokens,
        }
        record.update(provider=provider, mode="oauth")
        record.pop("flow", None)

    _update(root, connect)


def disconnect(root, settings):
    revoked = True

    def remove(record):
        nonlocal revoked
        provider = _provider(settings, record)
        mode = record.get("mode", "manual")
        if mode == "oauth":
            grant = record.get("oauth", {}).pop(provider, None)
            if grant and grant.get("refresh_token"):
                try:
                    body = {"token": grant["refresh_token"]}
                    if provider == "resend":
                        body["token_type_hint"] = "refresh_token"
                    _token_request(REVOKE[provider], provider, grant, body)
                except EmailError:
                    revoked = False
        elif mode == "manual":
            record.setdefault("manual", {})[provider] = {}
        record.update(provider=provider, mode="off")
        record.pop("pending", None)
        record.pop("flow", None)

    _update(root, remove)
    return revoked


def _grant(root, provider, rejected=""):
    failed = False

    def refresh(record):
        nonlocal failed
        grant = record.get("oauth", {}).get(provider)
        if record.get("mode") != "oauth" or record.get("provider") != provider or not grant or grant.get("revoked"):
            raise EmailError("Reconnect the email provider in Alerts.")
        if grant.get("expires", 0) > time.time() + 60 and grant.get("access_token") != rejected:
            return
        try:
            response = _token_request(TOKEN[provider], provider, grant, {
                "grant_type": "refresh_token", "refresh_token": grant["refresh_token"],
            })
            grant.update(_tokens(provider, response, grant))
        except ProviderError as error:
            if error.kind not in {"invalid_grant", "invalid_client"} and error.status != 401:
                raise
            grant["revoked"] = failed = True
            grant.pop("access_token", None)
            grant.pop("refresh_token", None)

    record = _update(root, refresh)
    if failed:
        raise EmailError("Email authorization expired or was revoked. Reconnect in Alerts.")
    return record["oauth"][provider]


def _oauth_send(provider, message, token):
    if provider == "gmail":
        _request("https://gmail.googleapis.com/gmail/v1/users/me/messages/send", bearer=token, body={
            "raw": base64.urlsafe_b64encode(message.as_bytes()).decode(),
        })
    else:
        body = {"from": str(message["From"]), "to": [str(message["To"])], "subject": str(message["Subject"])}
        for part in message.walk():
            kind = part.get_content_subtype()
            if kind in ("plain", "html"):
                body["text" if kind == "plain" else "html"] = part.get_payload(decode=True).decode(part.get_content_charset() or "utf-8")
        _request(RESEND + "/emails", bearer=token, body=body)


def deliver(root: Path, settings: dict, messages: list[Message], *, test=False) -> None:
    record = _read(root)
    provider = _provider(settings, record)
    mode = record.get("mode", "manual")
    if mode == "off":
        raise EmailError("Connect an email sender in Alerts.")
    if not messages:
        raise EmailError("Add an alert recipient before sending a test email." if test else "No email recipients are configured.")
    if mode == "oauth":
        grant = _grant(root, provider)
        for message in messages:
            message.replace_header("From", _from(record, settings, provider, grant["sender"]))
            try:
                try:
                    _oauth_send(provider, message, grant["access_token"])
                except ProviderError as error:
                    if error.status != 401:
                        raise
                    grant = _grant(root, provider, rejected=grant["access_token"])
                    _oauth_send(provider, message, grant["access_token"])
            except ProviderError as error:
                if provider == "resend" and error.status == 403 and error.kind == "validation_error":
                    raise EmailError("Resend rejected the sender. Use an address on a verified domain for the connected account.") from None
                if error.status == 401 or error.kind in {"invalid_token", "insufficient_scope"}:
                    def rejected(current):
                        saved = current.get("oauth", {}).get(provider, {})
                        if saved.get("access_token") == grant["access_token"]:
                            saved["revoked"] = True

                    _update(root, rejected)
                    raise EmailError("The provider denied email delivery. Reconnect and allow sending email.") from None
                if error.status == 403:
                    raise EmailError("The provider denied this email. Check the sender and provider account.") from None
                raise
        return

    candidates = [provider]
    if not test and "mode" not in record:
        candidates.extend(key for key in PROVIDERS if key != provider)  # preserve legacy SMTP failover
    for candidate in candidates:
        manual = _manual(record, settings, candidate)
        sender, secret = manual.get("sender"), manual.get("secret")
        if not sender and candidate == "resend" and "mode" not in record:
            sender = settings.get("smtp_email")  # legacy Resend settings used the Gmail address as fallback
        if not sender or not secret:
            continue
        sent = 0
        try:
            with smtplib.SMTP(f"smtp.{candidate}.com", 587, timeout=10) as smtp:
                smtp.starttls(context=verified_context())
                smtp.login("resend" if candidate == "resend" else sender, secret)
                for message in messages:
                    message.replace_header("From", _from(record, settings, candidate, sender))
                    smtp.send_message(message)
                    sent += 1
            return
        except (smtplib.SMTPException, OSError) as error:
            if sent or candidate == candidates[-1]:
                if isinstance(error, smtplib.SMTPAuthenticationError):
                    raise EmailError("The provider rejected the saved credential. Update it in Alerts.") from None
                if candidate == "resend" and (
                    isinstance(error, smtplib.SMTPSenderRefused)
                    or isinstance(error, smtplib.SMTPDataError) and b"domain" in error.smtp_error.lower()
                ):
                    raise EmailError("Resend rejected the sender. Use an address on a verified domain.") from None
                raise EmailError("Email delivery failed. Check the sender and try a test email.") from None
    raise EmailError("Connect an email sender in Alerts.")


def _from(record, settings, provider, sender):
    try:
        return str(Address(display_name=_display_name(record, settings, provider), addr_spec=sender))
    except ValueError:
        raise EmailError("Check the sender address and display name in Alerts.") from None
