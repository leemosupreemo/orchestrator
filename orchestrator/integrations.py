"""Connections to Jira, Trello, Sentry, Figma, Mixpanel (reading its numbers) and Unity Build Automation.

Each provider can: validate credentials (`test`), find things (`search`), and
turn one item into plain-markdown context (`lookup`) that gets written into a
job's spec. Markdown is the common denominator, so any LLM can use it; Figma
frames also come with a PNG for vision-capable models.

Everything goes through `http_json` / `http_bytes`, so tests replace those two
functions and never touch the network. Credentials are never returned to
callers; errors are scrubbed of them.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable

TIMEOUT = 15
# Trello's "Allow" sign-in needs one app key (public, not a secret) from a Trello Power-Up registered for
# Orchestrator, with the hosted app and http://127.0.0.1:8765 listed as allowed origins. Set it here once it exists,
# or per computer with ORCHESTRATOR_TRELLO_APP_KEY (or `trello_app_key` in settings). Without it, Trello falls back to
# pasting a key and token.
TRELLO_APP_KEY = ""
FIGMA_CLIENT_ID = os.environ.get("ORCHESTRATOR_FIGMA_CLIENT_ID", "")
FIGMA_CLIENT_SECRET = os.environ.get("ORCHESTRATOR_FIGMA_CLIENT_SECRET", "")
EXPIRY_WARN_DAYS = 14
MAX_CONTEXT_CHARS = 20_000
MAX_IMAGE_BYTES = 8 * 1024 * 1024


class IntegrationError(Exception):
    """A problem worth showing to the user as-is."""


# --------------------------------------------------------------------------- http


def _ssl_context() -> ssl.SSLContext:
    try:
        import certifi  # type: ignore
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


def _request(url: str, headers: dict[str, str], secrets: list[str], method: str = "GET", body: Any = None) -> bytes:
    if urllib.parse.urlparse(url).scheme != "https":
        raise IntegrationError("Only https addresses are supported.")
    data = None
    extra = {}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        extra["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Accept": "application/json", "User-Agent": "orchestrator", **extra, **headers})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT, context=_ssl_context()) as resp:
            return resp.read(MAX_IMAGE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        reason = {400: "The service rejected the request.", 401: "The credentials were rejected.",
                  403: "That account isn't allowed to do this.", 404: "Not found. Check the address or id.",
                  429: "Rate limited. Try again shortly."}.get(exc.code, f"The service answered {exc.code}.")
        if exc.code == 401:
            raise RejectedCredentials(reason) from None
        raise IntegrationError(reason) from None
    except urllib.error.URLError as exc:
        raise IntegrationError(_scrub(f"Couldn't reach the service: {exc.reason}", secrets)) from None
    except TimeoutError:
        raise IntegrationError("The service took too long to answer.") from None


class RejectedCredentials(IntegrationError):
    """The service said the token is wrong or expired: the connection needs reconnecting."""


def _scrub(text: str, secrets: list[str]) -> str:
    for s in secrets:
        if s:
            text = text.replace(s, "***")
    return text


def http_json(url: str, headers: dict[str, str] | None = None, secrets: list[str] | None = None,
              method: str = "GET", body: Any = None) -> Any:
    raw = _request(url, headers or {}, secrets or [], method, body)
    if not raw.strip():
        return {}  # e.g. 204 No Content from a transition or a comment delete
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise IntegrationError("The service sent something that isn't JSON. Check the address.") from None


def http_text(url: str, headers: dict[str, str] | None = None, secrets: list[str] | None = None) -> str:
    """A plain-text answer, such as a build log. Anything past the size limit is dropped."""
    raw = _request(url, {"Accept": "text/plain", **(headers or {})}, secrets or [])
    return raw[:MAX_IMAGE_BYTES].decode("utf-8", errors="replace")


def http_bytes(url: str, headers: dict[str, str] | None = None) -> bytes:
    data = _request(url, headers or {}, [])
    if len(data) > MAX_IMAGE_BYTES:
        raise IntegrationError("That image is too large to attach.")
    return data


# --------------------------------------------------------------------------- helpers


def _clip(text: str, limit: int = MAX_CONTEXT_CHARS) -> str:
    return text if len(text) <= limit else text[:limit] + "\n…[truncated]…\n"


def _base_url(value: str, label: str) -> str:
    value = (value or "").strip().rstrip("/")
    if not value:
        raise IntegrationError(f"{label} is required.")
    if "://" not in value:
        value = "https://" + value
    parsed = urllib.parse.urlparse(value)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise IntegrationError(f"{label} must be a plain https address, like https://yourteam.atlassian.net.")
    return f"https://{parsed.netloc}"


def _adf_to_text(node: Any) -> str:
    """Atlassian Document Format (Jira descriptions) to readable text."""
    if node is None:
        return ""
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        return "".join(_adf_to_text(n) for n in node)
    if not isinstance(node, dict):
        return ""
    kind = node.get("type")
    attrs = node.get("attrs") if isinstance(node.get("attrs"), dict) else {}
    if kind == "text":
        text = str(node.get("text") or "")
        for mark in node.get("marks") or []:
            if isinstance(mark, dict) and mark.get("type") == "link":
                href = str((mark.get("attrs") or {}).get("href") or "").strip()
                if href and href not in text:
                    return f"[{text}]({href})" if text else href
        return text
    if kind in ("inlineCard", "blockCard", "embedCard"):
        url = str(attrs.get("url") or (attrs.get("data") or {}).get("url") or "").strip()
        if not url:
            return ""
        return url if kind == "inlineCard" else f"{url}\n\n"
    inner = _adf_to_text(node.get("content"))
    if kind in ("paragraph", "heading"):
        prefix = "#" * int(attrs.get("level", 2)) + " " if kind == "heading" else ""
        return f"{prefix}{inner}\n\n"
    if kind == "hardBreak":
        return "\n"
    if kind == "listItem":
        return f"- {inner.strip()}\n"
    if kind == "taskItem":
        mark = "x" if str(attrs.get("state") or "").upper() == "DONE" else " "
        return f"- [{mark}] {inner.strip()}\n"
    if kind in ("bulletList", "orderedList", "taskList"):
        return inner + "\n"
    if kind == "codeBlock":
        return f"```\n{inner}\n```\n\n"
    if kind == "mention":
        return str(attrs.get("text") or "")
    return inner


def _extract_adf_urls(node: Any) -> list[str]:
    """Collect structured URLs from ADF smart cards, link marks, and attrs."""
    urls: list[str] = []

    def walk(n: Any) -> None:
        if isinstance(n, list):
            for item in n:
                walk(item)
            return
        if not isinstance(n, dict):
            return
        attrs = n.get("attrs") if isinstance(n.get("attrs"), dict) else {}
        for key in ("url", "href"):
            val = str(attrs.get(key) or "").strip()
            if val.startswith(("http://", "https://")) and val not in urls:
                urls.append(val)
        data = attrs.get("data") if isinstance(attrs.get("data"), dict) else {}
        durl = str(data.get("url") or "").strip()
        if durl.startswith(("http://", "https://")) and durl not in urls:
            urls.append(durl)
        for mark in n.get("marks") or []:
            if isinstance(mark, dict):
                href = str((mark.get("attrs") or {}).get("href") or "").strip()
                if href.startswith(("http://", "https://")) and href not in urls:
                    urls.append(href)
        walk(n.get("content"))

    walk(node)
    return urls


@dataclass
class Item:
    """One thing found in a connected app."""
    provider: str
    ref: str
    title: str
    url: str = ""
    detail: str = ""

    def as_dict(self) -> dict[str, str]:
        return {"provider": self.provider, "ref": self.ref, "title": self.title, "url": self.url, "detail": self.detail}


@dataclass
class Context:
    """An item rendered for a job: markdown for any LLM, plus optional image bytes and structured metadata."""
    item: Item
    markdown: str
    image: bytes | None = None
    image_name: str = ""
    meta: dict[str, Any] = field(default_factory=dict)


_SECTION_STOP_WORDS = (
    "notes", "technical notes", "technical details", "out of scope", "in scope",
    "design", "background", "context", "references", "testing", "dependencies",
    "subtasks", "open questions", "implementation", "assumptions", "risks", "non-goals",
)


def extract_acceptance_criteria(text: str) -> list[str]:
    """Extract acceptance criteria bullets/checklist items from a Jira ticket description."""
    lines = str(text or "").splitlines()
    criteria: list[str] = []
    in_ac = False
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        unwrapped = re.sub(r"^(?:\*\*|__)(.+?)(?:\*\*|__)(:?)$", r"\1\2", stripped).strip()
        if re.match(r"^(?:#+\s*)?(?:acceptance\s+criteria|ac|requirements)\s*:?$", unwrapped, re.I):
            in_ac = True
            continue
        is_bullet = bool(re.match(r"^(?:[-*•]\s|\d+[.)]\s)", stripped))
        if in_ac and not is_bullet and (
            re.match(r"^#+\s+\S", stripped)
            or re.match(r"^[-*_]{3,}\s*$", stripped)
            or re.match(r"^(?:\*\*|__)[^*_]+(?:\*\*|__):?\s*$", stripped)
            or re.match(r"^[A-Za-z][A-Za-z0-9 &/_-]{1,40}:\s*$", unwrapped)
            or unwrapped.rstrip(":").strip().lower() in _SECTION_STOP_WORDS
        ):
            in_ac = False
            continue
        bullet = re.match(r"^(?:[-*•]\s*(?:\[[ xX]\]\s*)?|\d+[.)]\s+)(.+)$", stripped)
        if bullet and (in_ac or re.match(r"^[-*]\s*\[[ xX]\]\s+", stripped)):
            item = bullet.group(1).strip()
            if item and item not in criteria:
                criteria.append(item)
    return criteria


# --------------------------------------------------------------------------- providers


class Provider:
    id = ""
    name = ""
    blurb = ""
    # (key, label, secret?, placeholder, help)
    fields: list[tuple[str, str, bool, str, str]] = []
    token_url = ""                 # where to create the token, linked from the connect form
    token_max_days: int | None = None  # tokens there expire after at most this many days (None: they don't)

    def __init__(self, creds: dict[str, str]):
        self.c = {k: str(v).strip() for k, v in creds.items() if v is not None}

    def secrets(self) -> list[str]:
        return [self.c.get(k, "") for k, _, secret, _, _ in self.fields if secret]

    def test(self) -> str:
        raise NotImplementedError

    def search(self, query: str) -> list[Item]:
        raise NotImplementedError

    def lookup(self, ref: str) -> Context:
        raise NotImplementedError

    def describe(self) -> str:
        """Non-secret summary of what's connected."""
        return ""

    # Write-back. Providers that can't (Figma) leave `can_write` False and are skipped.
    can_write = False
    move_label = ""          # what "move on merge" means here, shown in the UI
    move_default = ""

    def comment(self, ref: str, text: str) -> str:
        raise IntegrationError(f"{self.name} can't be written to.")

    def move(self, ref: str, target: str) -> str:
        raise IntegrationError(f"{self.name} can't be moved.")


class Jira(Provider):
    id, name = "jira", "Jira"
    blurb = "Tie jobs to Jira tickets. The ticket's text goes to the AI with the job."
    fields = [
        ("site", "Jira site", False, "yourteam.atlassian.net", "Your Jira Cloud address."),
        ("email", "Account email", False, "you@company.com", "The email you sign in to Atlassian with."),
        ("token", "API token", True, "", "Create one at id.atlassian.com → Security → API tokens."),
        ("project", "Project key for epics (optional)", False, "ABC", "Where Orchestrator creates epics, and where it looks for ones to import."),
    ]
    token_url = "https://id.atlassian.com/manage-profile/security/api-tokens"
    token_max_days = 365
    KEY = re.compile(r"\b([A-Z][A-Z0-9_]+-\d+)\b")
    PROJECT = re.compile(r"^[A-Z][A-Z0-9_]{1,9}$")

    def _site(self) -> str:
        return _base_url(self.c.get("site", ""), "Jira site")

    def _headers(self) -> dict[str, str]:
        raw = f"{self.c.get('email', '')}:{self.c.get('token', '')}".encode()
        return {"Authorization": "Basic " + base64.b64encode(raw).decode()}

    def _get(self, path: str) -> Any:
        return http_json(self._site() + path, self._headers(), self.secrets())

    def describe(self) -> str:
        return f"{self.c.get('email', '')} · {urllib.parse.urlparse(self._site()).hostname}"

    def test(self) -> str:
        me = self._get("/rest/api/3/myself")
        return me.get("displayName") or me.get("emailAddress") or "connected"

    def search(self, query: str) -> list[Item]:
        q = query.strip()
        if self.KEY.fullmatch(q.upper()):
            jql = f'key = "{q.upper()}"'
        elif q:
            safe = q.replace("\\", " ").replace('"', " ")
            jql = f'text ~ "{safe}" ORDER BY updated DESC'
        else:
            jql = "assignee = currentUser() AND statusCategory != Done ORDER BY updated DESC"
        data = self._get("/rest/api/3/search/jql?" + urllib.parse.urlencode(
            {"jql": jql, "maxResults": 10, "fields": "summary,status"}))
        site = self._site()
        return [Item("jira", i["key"], i["fields"].get("summary", ""), f"{site}/browse/{i['key']}",
                     (i["fields"].get("status") or {}).get("name", "")) for i in data.get("issues", [])]

    can_write = True
    move_label = "Move ticket to this status when merged"
    move_default = "Done"

    def _key(self, ref: str) -> str:
        match = self.KEY.search(ref.upper() if "://" not in ref else ref)
        if not match:
            raise IntegrationError("That doesn't look like a Jira ticket.")
        return match.group(1)

    def _write(self, path: str, body: Any) -> Any:
        return http_json(self._site() + path, self._headers(), self.secrets(), "POST", body)

    def comment(self, ref: str, text: str) -> str:
        key = self._key(ref)
        adf = {"type": "doc", "version": 1, "content": [{"type": "paragraph", "content": [{"type": "text", "text": text}]}]}
        self._write(f"/rest/api/3/issue/{urllib.parse.quote(key)}/comment", {"body": adf})
        return f"Commented on {key}"

    def move(self, ref: str, target: str) -> str:
        key = self._key(ref)
        data = self._get(f"/rest/api/3/issue/{urllib.parse.quote(key)}/transitions")
        options = data.get("transitions", [])
        wanted = (target or self.move_default).strip().lower()
        match = next((t for t in options if t.get("name", "").lower() == wanted or (t.get("to") or {}).get("name", "").lower() == wanted), None)
        if not match:
            names = ", ".join(sorted({t.get("name", "") for t in options})) or "none available"
            raise IntegrationError(f"{key} has no transition to '{target or self.move_default}' (available: {names}).")
        self._write(f"/rest/api/3/issue/{urllib.parse.quote(key)}/transitions", {"transition": {"id": match["id"]}})
        return f"Moved {key} to {(match.get('to') or {}).get('name') or match.get('name')}"

    def project_key(self) -> str:
        key = self.c.get("project", "").strip().upper()
        if not self.PROJECT.match(key):
            raise IntegrationError("Set the Jira project key (like ABC) that epics belong to.")
        return key

    def create_epic(self, summary: str, description: str = "") -> Item:
        """A new epic in the configured project; returns it with its key and link."""
        paragraphs = [p.strip() for p in (description or "").split("\n\n") if p.strip()] or [""]
        adf = {"type": "doc", "version": 1, "content": [
            {"type": "paragraph", "content": [{"type": "text", "text": text}] if text else []} for text in paragraphs[:60]]}
        made = self._write("/rest/api/3/issue", {"fields": {
            "project": {"key": self.project_key()}, "summary": " ".join(summary.split())[:250] or "Epic",
            "issuetype": {"name": "Epic"}, "description": adf}})
        key = str(made.get("key") or "")
        if not self.KEY.fullmatch(key):
            raise IntegrationError("Jira didn't say which epic it created.")
        return Item("jira", key, summary, f"{self._site()}/browse/{key}", "To Do")

    def create_child_bug(self, parent_ref: str, summary: str, description: str = "") -> Item:
        """A bug filed under the ticket `parent_ref`: a child of an epic, a sub-task of a story or task, and otherwise a Bug linked to it."""
        parent = self._key(parent_ref)
        info = self._get(f"/rest/api/3/issue/{urllib.parse.quote(parent)}?fields=issuetype,project")["fields"]
        level = (info.get("issuetype") or {}).get("hierarchyLevel")
        paragraphs = [p.strip() for p in (description or "").split("\n\n") if p.strip()] or [""]
        fields = {"project": {"key": (info.get("project") or {}).get("key") or parent.split("-")[0]},
                  "summary": " ".join(summary.split())[:250] or "Bug",
                  "description": {"type": "doc", "version": 1, "content": [
                      {"type": "paragraph", "content": [{"type": "text", "text": text}] if text else []} for text in paragraphs[:60]]}}
        made = None
        kind = {1: "Bug", 0: "Sub-task"}.get(level)  # under an epic a Bug is a child; under a story or task, a Sub-task is
        if kind:
            try:  # the project may not have that type, or its hierarchy may not allow it: then a linked Bug does
                made = self._write("/rest/api/3/issue", {"fields": {**fields, "issuetype": {"name": kind}, "parent": {"key": parent}}})
            except IntegrationError:
                made = None
        direct = made is not None
        if not direct:
            made = self._write("/rest/api/3/issue", {"fields": {**fields, "issuetype": {"name": "Bug"}}})
        key = str(made.get("key") or "")
        if not self.KEY.fullmatch(key):
            raise IntegrationError("Jira didn't say which ticket it created.")
        if not direct:
            self._write("/rest/api/3/issueLink", {"type": {"name": "Relates"}, "inwardIssue": {"key": parent}, "outwardIssue": {"key": key}})
        return Item("jira", key, summary, f"{self._site()}/browse/{key}", "To Do")

    def list_epics(self, limit: int = 50) -> list[dict[str, str]]:
        """The project's epics that aren't done, newest first, with their text."""
        jql = f'project = "{self.project_key()}" AND issuetype = Epic AND statusCategory != Done ORDER BY created DESC'
        data = self._get("/rest/api/3/search/jql?" + urllib.parse.urlencode(
            {"jql": jql, "maxResults": max(1, min(limit, 100)), "fields": "summary,description,status"}))
        site = self._site()
        return [{"key": i["key"], "summary": i["fields"].get("summary", ""), "url": f"{site}/browse/{i['key']}",
                 "status": (i["fields"].get("status") or {}).get("name", ""),
                 "description": _clip(_adf_to_text(i["fields"].get("description")).strip(), 2000)} for i in data.get("issues", [])]

    def lookup(self, ref: str) -> Context:
        match = self.KEY.search(ref.upper() if "://" not in ref else ref)
        if not match:
            raise IntegrationError("That doesn't look like a Jira ticket. Use a key like ABC-123 or its link.")
        key = match.group(1)
        d = self._get(f"/rest/api/3/issue/{urllib.parse.quote(key)}?fields=summary,description,status,issuetype,priority,labels,assignee,comment,subtasks")
        f = d.get("fields", {})
        title = f.get("summary", key)
        url = f"{self._site()}/browse/{key}"
        lines = [f"## Jira {key}: {title}", f"- Link: {url}",
                 f"- Type: {(f.get('issuetype') or {}).get('name', '?')} · Status: {(f.get('status') or {}).get('name', '?')} · Priority: {(f.get('priority') or {}).get('name', '?')}"]
        if f.get("labels"):
            lines.append(f"- Labels: {', '.join(f['labels'])}")
        body = _adf_to_text(f.get("description")).strip()
        lines += ["", body or "_No description._"]
        subtasks = [
            {
                "key": st.get("key", ""),
                "summary": ((st.get("fields") or {}).get("summary") or "").strip(),
                "status": (((st.get("fields") or {}).get("status") or {}).get("name") or "").strip(),
            }
            for st in (f.get("subtasks") or []) if isinstance(st, dict) and st.get("key")
        ]
        if subtasks:
            lines += ["", "### Subtasks"]
            lines += [f"- **{st['key']}** ({st['status'] or '?'}): {st['summary']}" for st in subtasks[:15]]
        comments = ((f.get("comment") or {}).get("comments") or [])[-5:]
        comment_texts = [_adf_to_text(c.get("body")).strip()[:600] for c in comments]
        if comments:
            lines += ["", "### Recent comments"]
            lines += [f"- **{(c.get('author') or {}).get('displayName', 'Someone')}**: {txt}" for c, txt in zip(comments, comment_texts)]
        ac = extract_acceptance_criteria(body)
        adf_urls = _extract_adf_urls(f.get("description")) + [u for c in comments for u in _extract_adf_urls(c.get("body"))]
        linked_designs = [r for r in recognize_reference_url("\n".join([body, *comment_texts, *adf_urls])) if r["provider"] == "figma"]
        if linked_designs:
            lines += ["", "### Linked Designs"]
            lines += [f"- Figma: {d['ref']}" for d in linked_designs]
        meta = {
            "acceptance_criteria": ac,
            "subtasks": subtasks,
            "linked_designs": linked_designs,
            "priority": (f.get("priority") or {}).get("name", ""),
        }
        return Context(Item("jira", key, title, url, (f.get("status") or {}).get("name", "")), _clip("\n".join(lines)), meta=meta)


class Trello(Provider):
    id, name = "trello", "Trello"
    blurb = "Tie jobs to Trello cards. The card's text and checklists go to the AI with the job."
    fields = [
        ("key", "API key", False, "", "From trello.com/power-ups/admin (create a Power-Up to get a key)."),
        ("token", "API token", True, "", "Generate a token from the same page."),
    ]
    token_url = "https://trello.com/power-ups/admin"
    CARD = re.compile(r"trello\.com/c/([A-Za-z0-9]+)")

    def _get(self, path: str, **params: str) -> Any:
        q = urllib.parse.urlencode({"key": self.c.get("key", ""), "token": self.c.get("token", ""), **params})
        return http_json(f"https://api.trello.com/1{path}?{q}", {}, self.secrets() + [self.c.get("key", "")])

    def describe(self) -> str:
        return self.c.get("member", "") or "Trello account"

    def test(self) -> str:
        me = self._get("/members/me", fields="fullName,username")
        self.c["member"] = me.get("fullName") or me.get("username") or ""
        return self.c["member"] or "connected"

    def search(self, query: str) -> list[Item]:
        q = query.strip()
        if q:
            data = self._get("/search", query=q, modelTypes="cards", cards_limit="10",
                             card_fields="name,url,shortLink,idList")
            cards = data.get("cards", [])
        else:
            cards = self._get("/members/me/cards", filter="open", fields="name,url,shortLink")[:10]
        return [Item("trello", c["shortLink"], c.get("name", ""), c.get("url", "")) for c in cards]

    can_write = True
    move_label = "Move card to this list when merged"
    move_default = "Done"

    def _card_id(self, ref: str) -> str:
        match = self.CARD.search(ref)
        card_id = match.group(1) if match else ref.strip()
        if not re.fullmatch(r"[A-Za-z0-9]{6,32}", card_id):
            raise IntegrationError("That doesn't look like a Trello card.")
        return card_id

    def _send(self, method: str, path: str, **params: str) -> Any:
        q = urllib.parse.urlencode({"key": self.c.get("key", ""), "token": self.c.get("token", ""), **params})
        return http_json(f"https://api.trello.com/1{path}?{q}", {}, self.secrets() + [self.c.get("key", "")], method)

    def comment(self, ref: str, text: str) -> str:
        self._send("POST", f"/cards/{self._card_id(ref)}/actions/comments", text=text)
        return "Commented on the Trello card"

    def move(self, ref: str, target: str) -> str:
        card_id = self._card_id(ref)
        board = self._get(f"/cards/{card_id}", fields="idBoard").get("idBoard")
        lists = self._get(f"/boards/{board}/lists", filter="open", fields="name")
        wanted = (target or self.move_default).strip().lower()
        match = next((l for l in lists if l.get("name", "").lower() == wanted), None)
        if not match:
            raise IntegrationError(f"The board has no list named '{target or self.move_default}' (lists: {', '.join(l.get('name', '') for l in lists)}).")
        self._send("PUT", f"/cards/{card_id}", idList=match["id"])
        return f"Moved the card to {match['name']}"

    def lookup(self, ref: str) -> Context:
        match = self.CARD.search(ref)
        card_id = match.group(1) if match else ref.strip()
        if not re.fullmatch(r"[A-Za-z0-9]{6,32}", card_id):
            raise IntegrationError("That doesn't look like a Trello card. Paste its link.")
        c = self._get(f"/cards/{card_id}", fields="name,desc,url,labels,due,shortLink", checklists="all")
        title = c.get("name", card_id)
        lines = [f"## Trello card: {title}", f"- Link: {c.get('url', '')}"]
        labels = [l.get("name") or l.get("color") for l in c.get("labels", []) if l.get("name") or l.get("color")]
        if labels:
            lines.append(f"- Labels: {', '.join(labels)}")
        if c.get("due"):
            lines.append(f"- Due: {c['due']}")
        lines += ["", (c.get("desc") or "").strip() or "_No description._"]
        for cl in c.get("checklists", []):
            lines += ["", f"### {cl.get('name', 'Checklist')}"]
            lines += [f"- [{'x' if i.get('state') == 'complete' else ' '}] {i.get('name', '')}" for i in cl.get("checkItems", [])]
        return Context(Item("trello", c.get("shortLink", card_id), title, c.get("url", "")), _clip("\n".join(lines)))


class Sentry(Provider):
    id, name = "sentry", "Sentry"
    blurb = "Pull a Sentry issue's stack trace, breadcrumbs and tags into a job as logs."
    fields = [
        ("host", "Sentry address", False, "sentry.io", "Leave as sentry.io unless you self-host."),
        ("org", "Organization slug (optional)", False, "my-org", "Auto-detected from your auth token if left blank."),
        ("project", "Project slug (optional)", False, "my-app", "Limits the suggestion list to one project."),
        ("token", "Auth token", True, "", ""),
    ]
    token_url = "https://sentry.io/settings/account/api/auth-tokens/"
    ISSUE = re.compile(r"/issues/(\d+)")

    def _host(self) -> str:
        return _base_url(self.c.get("host") or "sentry.io", "Sentry address")

    def _get(self, path: str) -> Any:
        return http_json(self._host() + path, {"Authorization": f"Bearer {self.c.get('token', '')}"}, self.secrets())

    def describe(self) -> str:
        return f"{self.c.get('org', '')}" + (f" / {self.c['project']}" if self.c.get("project") else "")

    def test(self) -> str:
        raw_org = (self.c.get("org") or "").strip()
        if not raw_org:
            orgs = self._get("/api/0/organizations/")
            if not isinstance(orgs, list) or not orgs or not isinstance(orgs[0], dict) or not orgs[0].get("slug"):
                raise IntegrationError("No Sentry organizations found for this token. Enter your organization slug manually.")
            self.c["org"] = str(orgs[0]["slug"]).strip()
            return str(orgs[0].get("name") or self.c["org"])
        org = urllib.parse.quote(raw_org, safe="")
        data = self._get(f"/api/0/organizations/{org}/")
        return data.get("name") or raw_org or "connected"

    def search(self, query: str) -> list[Item]:
        org = urllib.parse.quote(self.c.get("org", ""), safe="")
        q = query.strip() or "is:unresolved"
        base = f"/api/0/projects/{org}/{urllib.parse.quote(self.c['project'], safe='')}/issues/" if self.c.get("project") \
            else f"/api/0/organizations/{org}/issues/"
        issues = self._get(base + "?" + urllib.parse.urlencode({"query": q, "limit": 10}))
        return [Item("sentry", str(i["id"]), i.get("title", ""), i.get("permalink", ""),
                     f"{i.get('count', '?')} events · {i.get('level', '')}") for i in issues]

    can_write = True
    move_label = "Resolve the issue when merged"
    move_default = ""

    def _issue_id(self, ref: str) -> str:
        match = self.ISSUE.search(ref)
        issue_id = match.group(1) if match else ref.strip()
        if not issue_id.isdigit():
            raise IntegrationError("Use a Sentry issue link or its numeric id.")
        return issue_id

    def _send(self, method: str, path: str, body: Any) -> Any:
        return http_json(self._host() + path, {"Authorization": f"Bearer {self.c.get('token', '')}"}, self.secrets(), method, body)

    def comment(self, ref: str, text: str) -> str:
        self._send("POST", f"/api/0/issues/{self._issue_id(ref)}/comments/", {"text": text})
        return "Commented on the Sentry issue"

    def move(self, ref: str, target: str) -> str:
        self._send("PUT", f"/api/0/issues/{self._issue_id(ref)}/", {"status": "resolved"})
        return "Resolved the Sentry issue"

    def lookup(self, ref: str) -> Context:
        match = self.ISSUE.search(ref)
        issue_id = match.group(1) if match else ref.strip()
        if not issue_id.isdigit():
            raise IntegrationError("Use a Sentry issue link or its numeric id.")
        issue = self._get(f"/api/0/issues/{issue_id}/")
        title = issue.get("title", issue_id)
        lines = [f"## Sentry issue {issue.get('shortId', issue_id)}: {title}", f"- Link: {issue.get('permalink', '')}",
                 f"- Level: {issue.get('level', '?')} · Events: {issue.get('count', '?')} · Users: {issue.get('userCount', '?')}",
                 f"- First seen: {issue.get('firstSeen', '?')} · Last seen: {issue.get('lastSeen', '?')}"]
        if issue.get("culprit"):
            lines.append(f"- Culprit: `{issue['culprit']}`")
        try:
            event = self._get(f"/api/0/issues/{issue_id}/events/latest/")
        except IntegrationError:
            event = {}
        lines += self._event_lines(event)
        return Context(Item("sentry", issue_id, title, issue.get("permalink", ""), issue.get("level", "")), _clip("\n".join(lines)))

    @staticmethod
    def _event_lines(event: dict[str, Any]) -> list[str]:
        out: list[str] = []
        for entry in event.get("entries", []):
            if entry.get("type") == "exception":
                for exc in (entry.get("data") or {}).get("values", []):
                    out += ["", f"### {exc.get('type', 'Exception')}: {exc.get('value', '')}", "```"]
                    frames = ((exc.get("stacktrace") or {}).get("frames")) or []
                    for fr in frames[-15:][::-1]:  # innermost call first
                        where = f"{fr.get('filename') or fr.get('module') or '?'}:{fr.get('lineno', '?')}"
                        out.append(f"{where} in {fr.get('function') or '?'}" + (" [app]" if fr.get("inApp") else ""))
                        if fr.get("context_line"):
                            out.append(f"    {fr['context_line'].strip()}")
                    out.append("```")
            elif entry.get("type") == "breadcrumbs":
                crumbs = ((entry.get("data") or {}).get("values")) or []
                if crumbs:
                    out += ["", "### Breadcrumbs (latest 15)"]
                    out += [f"- {c.get('timestamp', '')} [{c.get('category', '')}] {c.get('message') or json.dumps(c.get('data') or {})[:200]}"
                            for c in crumbs[-15:]]
            elif entry.get("type") == "message":
                out += ["", "### Message", (entry.get("data") or {}).get("formatted", "")]
        tags = event.get("tags") or []
        if tags:
            out += ["", "### Tags", ", ".join(f"{t.get('key')}={t.get('value')}" for t in tags[:25])]
        return out


class Datadog(Provider):
    id, name = "datadog", "Datadog"
    blurb = "Search Datadog monitors and import monitor status and alert queries."
    fields = [
        ("site", "Datadog site", False, "datadoghq.com", "e.g. datadoghq.com, us5.datadoghq.com, datadoghq.eu"),
        ("api_key", "API key", True, "", "Datadog API key (DD-API-KEY)."),
        ("app_key", "Application key", True, "", "Datadog Application key (DD-APPLICATION-KEY)."),
    ]
    token_url = "https://app.datadoghq.com/organization-settings/api-keys"

    def _api_base(self) -> str:
        raw = str(self.c.get("site") or "datadoghq.com").strip().lower()
        raw = re.sub(r"^https?://", "", raw).strip("/")
        if raw.startswith("app."):
            raw = raw[4:]
        if not raw.startswith("api."):
            raw = f"api.{raw}"
        return f"https://{raw}"

    def _headers(self) -> dict[str, str]:
        return {
            "DD-API-KEY": str(self.c.get("api_key") or ""),
            "DD-APPLICATION-KEY": str(self.c.get("app_key") or ""),
        }

    def describe(self) -> str:
        return str(self.c.get("site") or "datadoghq.com").strip()

    def test(self) -> str:
        if not self.c.get("api_key") or not self.c.get("app_key"):
            raise IntegrationError("API key and Application key are required.")
        data = http_json(f"{self._api_base()}/api/v1/validate", self._headers(), self.secrets())
        if isinstance(data, dict) and data.get("valid") is False:
            raise IntegrationError("Datadog rejected the API key.")
        return self.describe()

    def search(self, query: str) -> list[Item]:
        q = urllib.parse.urlencode({"query": query.strip()})
        data = http_json(f"{self._api_base()}/api/v1/monitor/search?{q}", self._headers(), self.secrets())
        monitors = data.get("monitors") or [] if isinstance(data, dict) else []
        site = str(self.c.get("site") or "datadoghq.com").strip()
        return [
            Item("datadog", str(m.get("id", "")), str(m.get("name") or ""),
                 f"https://app.{site}/monitors/{m.get('id', '')}", str(m.get("status") or ""))
            for m in monitors[:10] if m.get("id")
        ]

    def lookup(self, ref: str) -> Context:
        mid = ref.strip().rstrip("/").rsplit("/", 1)[-1]
        if not mid.isdigit():
            raise IntegrationError("Use a Datadog monitor ID or monitor link.")
        m = http_json(f"{self._api_base()}/api/v1/monitor/{mid}", self._headers(), self.secrets())
        site = str(self.c.get("site") or "datadoghq.com").strip()
        url = f"https://app.{site}/monitors/{mid}"
        name = str(m.get("name") or mid)
        body = _clip(f"## Datadog monitor {mid}: {name}\n- State: {m.get('overall_state', '?')}\n- Query: `{m.get('query', '')}`\n- Message: {m.get('message', '')}")
        return Context(Item("datadog", mid, name, url, str(m.get("overall_state") or "")), body)


class NewRelic(Provider):
    id, name = "new_relic", "New Relic"
    blurb = "Verify New Relic credentials. Entity search and context import are not yet supported (Limited)."
    fields = [
        ("region", "Region", False, "us", "Use 'us' (api.newrelic.com) or 'eu' (api.eu.newrelic.com)."),
        ("account_id", "Account ID", False, "1234567", "Numeric New Relic account ID."),
        ("api_key", "User API key", True, "", "New Relic User API key (NRAK-...)."),
    ]
    token_url = "https://one.newrelic.com/api-keys"

    def _graphql_url(self) -> str:
        region = str(self.c.get("region") or "us").strip().lower()
        return "https://api.eu.newrelic.com/graphql" if region == "eu" else "https://api.newrelic.com/graphql"

    def describe(self) -> str:
        acct = str(self.c.get("account_id") or "").strip()
        region = str(self.c.get("region") or "us").strip().upper()
        return f"Account {acct} ({region})" if acct else region

    def test(self) -> str:
        key = str(self.c.get("api_key") or "").strip()
        if not key:
            raise IntegrationError("User API key is required.")
        data = http_json(
            self._graphql_url(),
            {"API-Key": key},
            self.secrets(),
            "POST",
            {"query": "{ actor { user { email } } }"},
        )
        email = (((data or {}).get("data") or {}).get("actor") or {}).get("user", {}).get("email")
        return email or self.describe()

    def search(self, query: str) -> list[Item]:
        return []

    def lookup(self, ref: str) -> Context:
        raise IntegrationError("Link a New Relic alert or entity URL directly in job notes.")


class Mixpanel(Provider):
    """Reads Mixpanel's numbers for the success metrics (metric_readings). Sending events needs only the project token, which is
    set apart from this on the metrics page: that token can't read anything."""
    id, name = "mixpanel", "Mixpanel numbers"
    blurb = "Shows your success metrics with Mixpanel's own numbers. Only reads: nothing is changed in Mixpanel."
    fields = [
        ("username", "Service account username", False, "orchestrator.abc123.mp-service-account", "Mixpanel → Organization settings → Service accounts. Give it the lowest role that can view reports."),
        ("secret", "Service account secret", True, "", "Shown once, when the service account is created."),
        ("project", "Project ID", False, "1234567", "Mixpanel → Project settings → Overview."),
        ("region", "Region (optional)", False, "us", "us, eu or in: where the project's data is kept. Blank means us."),
    ]
    token_url = "https://mixpanel.com/settings/org#serviceaccounts"
    HOSTS = {"us": "https://mixpanel.com", "eu": "https://eu.mixpanel.com", "in": "https://in.mixpanel.com"}

    def _region(self) -> str:
        region = str(self.c.get("region") or "us").lower()
        if region not in self.HOSTS:
            raise IntegrationError("Region must be us, eu or in.")
        return region

    def describe(self) -> str:
        return f"Project {self.c.get('project', '')} ({self._region().upper()})"

    def _query(self, path: str, **params: Any) -> Any:
        project = str(self.c.get("project") or "")
        if not project.isdigit():
            raise IntegrationError("Project ID must be a number.")
        login = base64.b64encode(f"{self.c.get('username', '')}:{self.c.get('secret', '')}".encode()).decode()
        url = f"{self.HOSTS[self._region()]}/api/query/{path}?" + urllib.parse.urlencode({"project_id": project, **params})
        try:
            return http_json(url, {"Authorization": f"Basic {login}"}, self.secrets())
        except RejectedCredentials:
            raise
        except IntegrationError as exc:
            if "402" in str(exc) or "isn't allowed" in str(exc):
                raise IntegrationError("Mixpanel didn't allow this. Check that the service account can open the project, and that your plan includes the Query API.") from None
            raise

    def test(self) -> str:
        self._query("events/names", type="general", limit=1)
        return self.describe()

    def event_counts(self, events: list[str], days: int) -> dict[str, int]:
        """How often each event arrived over the last `days` days, today included."""
        today = date.today()
        data = self._query("events", event=json.dumps(events), type="general", unit="day",
                           from_date=(today - timedelta(days=days - 1)).isoformat(), to_date=today.isoformat())
        values = ((data or {}).get("data") or {}).get("values") if isinstance(data, dict) else None
        if not isinstance(values, dict):
            raise IntegrationError("Mixpanel answered in a form this version can't read.")
        return {e: sum(int(n) for n in days_seen.values() if isinstance(n, (int, float)))
                for e in events if isinstance(days_seen := values.get(e), dict)}

    def report_value(self, report: str, now: datetime | None = None) -> float:
        """The one number a saved Insights report shows. For a report over time, that is its last finished period: the current
        one is still counting. A report with several lines has no single number, so it is refused rather than guessed at."""
        data = self._query("insights", bookmark_id=report)
        node = data.get("series") if isinstance(data, dict) else None
        while isinstance(node, dict) and node:
            days = sorted(k for k in node if re.match(r"\d{4}-\d{2}-\d{2}", k))
            if len(days) == len(node):
                numbers = [node[d] for d in days]
                node = numbers[-2] if len(numbers) > 1 and self._still_counting(data, now) else numbers[-1]
            elif len(node) == 1 or "all" in node or "$overall" in node:
                node = node.get("all", node.get("$overall", next(iter(node.values()))))
            else:
                raise IntegrationError("That report shows more than one number. Choose one with a single metric.")
        if isinstance(node, bool) or not isinstance(node, (int, float)):
            raise IntegrationError("That report has no number yet.")
        return float(node)

    @staticmethod
    def _still_counting(data: dict[str, Any], now: datetime | None) -> bool:
        try:
            end = datetime.fromisoformat(str((data.get("date_range") or {}).get("to_date")))
        except ValueError:
            return True
        now = now or datetime.now(timezone.utc)
        return end >= (now if end.tzinfo else now.replace(tzinfo=None))

    def search(self, query: str) -> list[Item]:
        return []

    def lookup(self, ref: str) -> Context:
        raise IntegrationError("Mixpanel's numbers show on Success metrics; there is nothing to attach to a job.")


class Figma(Provider):
    id, name = "figma", "Figma"
    blurb = "Turn a Figma frame into a text spec (and a PNG) the AI can build from."
    fields = [("token", "Personal access token", True, "", "Figma → Settings → Security → Personal access tokens (file read access).")]
    token_url = "https://www.figma.com/settings"
    token_max_days = 90
    URL = re.compile(r"figma\.com/(?:design|file|proto|board)/([A-Za-z0-9]+)")

    def _headers(self) -> dict[str, str]:
        token = self.c.get("token", "").strip()
        auth_type = self.c.get("auth_type", "")
        if auth_type == "oauth" or token.startswith("figo_") or token.startswith("Bearer "):
            bearer = token[7:] if token.startswith("Bearer ") else token
            return {"Authorization": f"Bearer {bearer}"}
        return {"X-Figma-Token": token}

    def _get(self, path: str) -> Any:
        return http_json("https://api.figma.com" + path, self._headers(), self.secrets())

    def describe(self) -> str:
        return self.c.get("handle", "") or "Figma account"

    def test(self) -> str:
        me = self._get("/v1/me")
        self.c["handle"] = me.get("handle") or me.get("email") or ""
        return self.c["handle"] or "connected"

    def search(self, query: str) -> list[Item]:
        return []  # Figma has no search API for a personal token: designs are linked by URL

    @classmethod
    def parse(cls, ref: str) -> tuple[str, str | None]:
        match = cls.URL.search(ref)
        if not match:
            raise IntegrationError("Paste a Figma link to a file or frame.")
        node = urllib.parse.parse_qs(urllib.parse.urlparse(ref).query).get("node-id", [None])[0]
        return match.group(1), (node.replace("-", ":") if node else None)

    def list_frames(self, ref: str) -> list[dict[str, str]]:
        """List top-level pages and frames in a Figma file so users can pick individual screens."""
        key, _ = self.parse(ref)
        data = self._get(f"/v1/files/{key}?depth=2")
        pages = ((data.get("document") or {}).get("children") or [])
        frames: list[dict[str, str]] = []
        for page in pages:
            if not isinstance(page, dict):
                continue
            page_name = str(page.get("name") or "Page")
            for child in page.get("children") or []:
                if not isinstance(child, dict) or not child.get("id"):
                    continue
                if child.get("type") in ("FRAME", "COMPONENT", "COMPONENT_SET", "SECTION"):
                    nid = str(child["id"])
                    frames.append({
                        "id": nid,
                        "name": f"{page_name} / {child.get('name') or nid}",
                        "url": f"https://www.figma.com/design/{key}?node-id={nid.replace(':', '-')}",
                    })
        return frames[:50]

    def lookup(self, ref: str) -> Context:
        key, node_id = self.parse(ref)
        if node_id:
            data = self._get(f"/v1/files/{key}/nodes?ids={urllib.parse.quote(node_id)}&depth=6")
            name = data.get("name", key)
            roots = [n.get("document") for n in (data.get("nodes") or {}).values() if n and n.get("document")]
        else:
            data = self._get(f"/v1/files/{key}?depth=3")
            name = data.get("name", key)
            roots = (data.get("document") or {}).get("children", [])
        if not roots:
            raise IntegrationError("Couldn't find that frame in the file.")
        title = f"{name} / {roots[0].get('name', '')}" if node_id else name
        url = ref.split("#")[0]
        lines = [f"## Figma design: {title}", f"- Link: {url}", "", "Layer tree (name · size · text · colors):", "```"]
        for root in roots[:3]:
            self._describe(root, 0, lines)
        lines.append("```")
        image, image_name = None, ""
        if node_id:
            try:
                imgs = self._get(f"/v1/images/{key}?ids={urllib.parse.quote(node_id)}&format=png&scale=2").get("images") or {}
                img_url = next(iter(imgs.values()), None)
                if img_url:
                    image, image_name = http_bytes(img_url), f"figma-{re.sub(r'[^A-Za-z0-9]+', '-', node_id)}.png"
                    lines += ["", f"A rendered image of this frame is attached as `{image_name}`."]
            except IntegrationError:
                lines += ["", "_(Couldn't render an image of this frame.)_"]
        return Context(Item("figma", f"{key}{'#' + node_id if node_id else ''}", title, url), _clip("\n".join(lines)), image, image_name)

    @staticmethod
    def _hex(color: dict[str, float]) -> str:
        return "#%02X%02X%02X" % tuple(round(color.get(c, 0) * 255) for c in "rgb")

    def _describe(self, node: dict[str, Any], depth: int, out: list[str], budget: list[int] | None = None) -> None:
        budget = budget if budget is not None else [250]
        if budget[0] <= 0 or depth > 8:
            return
        budget[0] -= 1
        box = node.get("absoluteBoundingBox") or {}
        bits = [f"{node.get('type', '?')} {node.get('name', '')!r}"]
        if box:
            bits.append(f"{round(box.get('width', 0))}x{round(box.get('height', 0))}")
        if node.get("characters"):
            bits.append(f"text={node['characters'][:120]!r}")
        style = node.get("style") if isinstance(node.get("style"), dict) else {}
        if style.get("fontFamily"):
            bits.append(f"font={style['fontFamily']} {round(style.get('fontSize', 0))}px/{style.get('fontWeight', 400)}")
        fills = [self._hex(f["color"]) for f in node.get("fills", []) if f.get("type") == "SOLID" and f.get("visible", True) and f.get("color")]
        if fills:
            bits.append("fill=" + ",".join(fills[:2]))
        if node.get("layoutMode"):
            pad = node.get("paddingTop") or node.get("paddingLeft") or 0
            bits.append(f"layout={node['layoutMode'].lower()} gap={node.get('itemSpacing', 0)} pad={round(pad)}")
        out.append("  " * depth + " · ".join(bits))
        for child in node.get("children", []) or []:
            self._describe(child, depth + 1, out, budget)


class UnityBuild(Provider):
    id, name = "unity", "Unity Build Automation"
    blurb = "Pull a failed Unity Cloud build's error and log into a job, so the AI fixes what broke the build."
    fields = [
        ("org", "Organization ID", False, "1234567890123", "The number after /organizations/ in your Unity Cloud dashboard address."),
        ("project", "Project ID (optional)", False, "", "Limits the suggestion list to one project. Use the project's ID, not its name."),
        ("token", "API key", True, "", "The Build Automation API key from your Unity Cloud project settings."),
    ]
    token_url = "https://cloud.unity.com/"
    HOST = "https://build-api.cloud.unity3d.com"
    BUILD = re.compile(r"/buildtargets/([^/?#]+)/builds/(\d+)")
    # (buildtarget id, build number), as "target/number" or just a Build Automation build link
    REF = re.compile(r"^([A-Za-z0-9_.-]+)/(\d+)$")
    ERROR_LINE = re.compile(r"error CS\d+|\bexception\b|\berror\b|\bfailed\b|\bfailure\b", re.IGNORECASE)

    def _org(self) -> str:
        org = urllib.parse.quote(self.c.get("org", ""), safe="")
        if not org:
            raise IntegrationError("Organization ID is required.")
        return org

    def _scope(self, target: str = "_all") -> str:
        project = self.c.get("project", "")
        if not project and target == "_all":
            return f"/api/v1/orgs/{self._org()}"
        if not project:
            raise IntegrationError("Project ID is required to open a single build.")
        return f"/api/v1/orgs/{self._org()}/projects/{urllib.parse.quote(project, safe='')}/buildtargets/{urllib.parse.quote(target, safe='')}"

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Basic {self.c.get('token', '')}"}

    def _get(self, path: str) -> Any:
        return http_json(self.HOST + path, self._headers(), self.secrets())

    def describe(self) -> str:
        return self.c.get("org", "") + (f" / {self.c['project']}" if self.c.get("project") else "")

    def test(self) -> str:
        self._get(f"/api/v1/orgs/{self._org()}/builds?per_page=1")
        return f"Organization {self.c.get('org', '')}"

    def _list_path(self, query: str) -> str:
        params = {"per_page": 10}
        words = query.strip().lower()
        if words in ("", "failed", "failure", "failing"):
            params["buildStatus"] = "failure"
        elif words in ("all", "any"):
            pass
        elif words in ("canceled", "cancelled", "success", "succeeded", "started", "queued"):
            params["buildStatus"] = {"cancelled": "canceled", "succeeded": "success"}.get(words, words)
        else:
            params["search"] = query.strip()
        return f"{self._scope()}/builds?{urllib.parse.urlencode(params)}"

    def search(self, query: str) -> list[Item]:
        builds = self._get(self._list_path(query))
        if not isinstance(builds, list):
            builds = []
        return [Item("unity", f"{b.get('buildtargetid', '')}/{b.get('build', '')}",
                     f"{b.get('buildTargetName') or b.get('buildtargetid', '')} #{b.get('build', '')}",
                     "", f"{b.get('buildStatus', '?')} · {b.get('platform', '')} · {b.get('scmBranch', '')}".strip(" ·"))
                for b in builds if isinstance(b, dict)]

    def _target_and_number(self, ref: str) -> tuple[str, str]:
        match = self.BUILD.search(ref) or self.REF.match(ref.strip())
        if not match:
            raise IntegrationError("Use a build like my-target/12, or a Build Automation build link.")
        return match.group(1), match.group(2)

    @classmethod
    def error_lines(cls, log: str, limit: int = 40) -> list[str]:
        seen: list[str] = []
        for line in log.splitlines():
            line = line.strip()
            if line and cls.ERROR_LINE.search(line) and line not in seen:
                seen.append(line[:300])
        return seen[-limit:]

    def lookup(self, ref: str) -> Context:
        target, number = self._target_and_number(ref)
        base = f"{self._scope(target)}/builds/{number}"
        build = self._get(base)
        if not isinstance(build, dict):
            raise IntegrationError("Unity sent an unexpected answer for that build.")
        name = f"{build.get('buildTargetName') or target} #{number}"
        lines = [f"## Unity build {name}: {build.get('buildStatus', '?')}",
                 f"- Platform: {build.get('platform', '?')} · Unity {build.get('unityVersion', '?')}",
                 f"- Branch: {build.get('scmBranch', '?')} · Revision: {build.get('lastBuiltRevision') or build.get('changeset') or '?'}",
                 f"- Started: {build.get('created', '?')} · Finished: {build.get('finished', '?')}"]
        if build.get("error"):
            lines += ["", "### Error", str(build["error"])]
        try:
            log = http_text(self.HOST + base + "/log", self._headers(), self.secrets())
        except IntegrationError:
            log = ""
        errors = self.error_lines(log)
        if errors:
            lines += ["", "### Errors in the build log", "```", *errors, "```"]
        if log:
            lines += ["", "### End of the build log", "```", *log.strip().splitlines()[-40:], "```"]
        item = Item("unity", f"{target}/{number}", name, "", build.get("buildStatus", ""))
        return Context(item, _clip("\n".join(lines)))


PROVIDERS: dict[str, type[Provider]] = {p.id: p for p in (Jira, Trello, Sentry, Datadog, NewRelic, Mixpanel, Figma, UnityBuild)}


def provider_for(provider_id: str, creds: dict[str, str]) -> Provider:
    cls = PROVIDERS.get(provider_id)
    if not cls:
        raise IntegrationError("Unknown connection.")
    return cls(creds)


WRITEBACK_DEFAULTS = {"comment_pr": True, "comment_merge": True, "move_on_merge": False, "target": ""}


def writeback_options(options: dict[str, Any] | None) -> dict[str, Any]:
    merged = dict(WRITEBACK_DEFAULTS)
    for key, default in WRITEBACK_DEFAULTS.items():
        if options and key in options and isinstance(options[key], type(default)):
            merged[key] = options[key]
    merged["target"] = str(merged["target"]).strip()[:80]
    return merged


def trello_app_key(settings: dict[str, Any] | None = None) -> str:
    return (os.environ.get("ORCHESTRATOR_TRELLO_APP_KEY") or str((settings or {}).get("trello_app_key") or "")
            or TRELLO_APP_KEY).strip()


def _sentry_client_id(settings: dict[str, Any] | None = None) -> str:
    from orchestrator import sentry_device
    return sentry_device.client_id(settings)


def figma_client_id(settings: dict[str, Any] | None = None) -> str:
    return (os.environ.get("ORCHESTRATOR_FIGMA_CLIENT_ID") or str((settings or {}).get("figma_client_id") or "")
            or FIGMA_CLIENT_ID).strip()


def figma_client_secret(settings: dict[str, Any] | None = None) -> str:
    return (os.environ.get("ORCHESTRATOR_FIGMA_CLIENT_SECRET") or str((settings or {}).get("figma_client_secret") or "")
            or FIGMA_CLIENT_SECRET).strip()


def exchange_figma_token(code: str, code_verifier: str = "", redirect_uri: str = "",
                         client_id: str = "", client_secret: str = "") -> dict[str, Any]:
    params = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
    }
    if code_verifier:
        params["code_verifier"] = code_verifier
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/x-www-form-urlencoded",
        "User-Agent": "orchestrator",
    }
    basic = ""
    if client_secret:
        basic = base64.b64encode(f"{client_id}:{client_secret}".encode("utf-8")).decode("ascii")
        headers["Authorization"] = f"Basic {basic}"
    else:
        params["client_id"] = client_id
    data = urllib.parse.urlencode(params).encode("utf-8")
    req = urllib.request.Request(
        "https://api.figma.com/v1/oauth/token",
        data=data,
        method="POST",
        headers=headers,
    )
    secrets = [s for s in (client_secret, basic, code, code_verifier) if s]
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT, context=_ssl_context()) as resp:
            raw = resp.read()
            return json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="ignore")
        try:
            msg = json.loads(err_body).get("message") or json.loads(err_body).get("error")
        except Exception:
            msg = None
        raise IntegrationError(_scrub(msg or f"Figma authorization failed ({exc.code}).", secrets)) from None
    except Exception as exc:
        raise IntegrationError(_scrub(f"Couldn't reach Figma: {exc}", secrets)) from None


def expiry_view(expires: str, today: date | None = None) -> dict[str, Any] | None:
    """When a saved token stops working, and whether to warn: None when it doesn't expire (or wasn't recorded)."""
    try:
        when = date.fromisoformat(expires)
    except (TypeError, ValueError):
        return None
    left = (when - (today or date.today())).days
    return {"on": when.isoformat(), "days_left": left, "expired": left < 0, "soon": 0 <= left <= EXPIRY_WARN_DAYS}


_PROVIDER_CATEGORIES = {
    "figma": "plan_design",
    "jira": "plan_design",
    "trello": "plan_design",
    "sentry": "monitor_fix",
    "datadog": "monitor_fix",
    "new_relic": "monitor_fix",
    "mixpanel": "analytics",
    "unity": "builds",
}


def _provider_health(pid: str, connected: bool, rejected: bool, expiry: dict[str, Any] | None) -> tuple[str, str]:
    if not connected:
        return "not_connected", "Not connected"
    if rejected or (isinstance(expiry, dict) and expiry.get("expired")):
        return "reconnect", "Authorization expired"
    if pid == "new_relic":
        return "limited_access", "Limited"
    return "connected", "Connected"


def public_catalog(saved: dict[str, dict[str, str]], options: dict[str, dict[str, Any]] | None = None,
                   *, status: dict[str, dict[str, Any]] | None = None, settings: dict[str, Any] | None = None,
                   suggest: dict[str, dict[str, str]] | None = None) -> list[dict[str, Any]]:
    """What the UI shows: never any secret values."""
    out = []
    for pid, cls in PROVIDERS.items():
        creds = saved.get(pid) or {}
        connected = bool(creds)
        try:
            summary = cls(creds).describe() if connected else ""
        except IntegrationError:
            summary = ""
        expiry = expiry_view(creds.get("expires", "")) if connected else None
        rejected = bool(connected and (status or {}).get(pid, {}).get("rejected_at"))
        health, health_label = _provider_health(pid, connected, rejected, expiry)
        searchable = pid not in ("figma", "new_relic", "mixpanel")
        importable = pid not in ("new_relic", "mixpanel")
        out.append({
            "id": pid, "name": cls.name, "blurb": cls.blurb, "connected": connected, "summary": summary,
            "category": _PROVIDER_CATEGORIES.get(pid, "plan_design"),
            "health": health, "health_label": health_label,
            "searchable": searchable, "importable": importable,
            "capabilities": {
                "search": searchable,
                "import_context": importable,
                "writeback": bool(cls.can_write),
            },
            "can_write": cls.can_write, "move_label": cls.move_label, "move_default": cls.move_default,
            "options": writeback_options((options or {}).get(pid)),
            "fields": [{"key": k, "label": label, "secret": secret, "placeholder": ph, "help": hlp, "required": field_required(k, label)}
                       for k, label, secret, ph, hlp in cls.fields],
            "token_url": cls.token_url, "token_max_days": cls.token_max_days,
            "expiry": expiry,
            "rejected": rejected,
            "suggest": (suggest or {}).get(pid) or {},
            **({"authorize_key": trello_app_key(settings)} if pid == "trello" and trello_app_key(settings) else {}),
            **({"authorize_key": figma_client_id(settings)} if pid == "figma" and figma_client_id(settings) else {}),
            **({"authorize_secret_set": bool(figma_client_secret(settings))} if pid == "figma" else {}),
            # Sentry's sign-in (a code approved in the browser) once Orchestrator's Sentry app id is set; see sentry_device.py
            **({"authorize_key": _sentry_client_id(settings)} if pid == "sentry" and _sentry_client_id(settings) else {}),
        })
    return out


def field_required(key: str, label: str) -> bool:
    """Whether a connection field must be filled in: the same rule `connect` enforces and the form marks with an asterisk.
    Optional fields say so in their label; a Sentry address left blank means sentry.io."""
    return "optional" not in label.lower() and key != "host"


def connect(provider_id: str, values: dict[str, str], previous: dict[str, str] | None = None,
            *, settings: dict[str, Any] | None = None) -> tuple[dict[str, str], str]:
    """Validate against the live service; returns (creds to store, who we're connected as).
    Blank secret fields keep the previously saved value."""
    cls = PROVIDERS.get(provider_id)
    if not cls:
        raise IntegrationError("Unknown connection.")

    if provider_id == "figma" and values.get("code"):
        cid = values.get("client_id") or figma_client_id(settings)
        if not cid:
            raise IntegrationError("Figma Client ID is required to complete authorization.")
        secret = values.get("client_secret") or figma_client_secret(settings)
        token_data = exchange_figma_token(
            code=values["code"],
            code_verifier=values.get("code_verifier", ""),
            redirect_uri=values.get("redirect_uri", ""),
            client_id=cid,
            client_secret=secret,
        )
        values = {
            **values,
            "token": token_data.get("access_token") or "",
            "auth_type": "oauth",
        }
        if token_data.get("refresh_token"):
            values["refresh_token"] = token_data["refresh_token"]
        if token_data.get("expires_in"):
            values["expires"] = (date.today() + timedelta(seconds=int(token_data["expires_in"]))).isoformat()

    creds: dict[str, str] = {}
    for key, label, secret, _, _ in cls.fields:
        value = str(values.get(key) or "").strip() or (previous or {}).get(key, "")
        if not value and field_required(key, label):
            raise IntegrationError(f"{label} is required.")
        if value:
            creds[key] = value
    for extra_key in ("auth_type", "refresh_token"):
        if values.get(extra_key):
            creds[extra_key] = str(values[extra_key])
    if not cls.token_max_days and values.get("auth_type") == "oauth" and values.get("expires"):
        creds["expires"] = str(values["expires"])  # a signed-in token's own end date, so the usual reminder says to sign in again
    if cls.token_max_days:
        raw = str(values.get("expires") or "").strip()
        latest = date.today() + timedelta(days=cls.token_max_days)
        if raw:
            try:
                when = date.fromisoformat(raw)
            except ValueError:
                raise IntegrationError("Expires on must be a date, like 2027-01-31.") from None
            if when < date.today():
                raise IntegrationError("That token has already expired. Create a new one.")
            creds["expires"] = min(when, latest).isoformat()
        elif (previous or {}).get("expires") and not str(values.get("token") or "").strip():
            creds["expires"] = previous["expires"]  # same token as before: same expiry
        else:
            creds["expires"] = latest.isoformat()  # the longest it can live; the person can set the real date
    provider = cls(creds)
    who = provider.test()
    # keep anything learned during the test (e.g. display name), minus nothing secret
    creds.update({k: v for k, v in provider.c.items() if k not in creds and v})
    return creds, who


def build_context(links: list[dict[str, str]], saved: dict[str, dict[str, str]],
                  fetch: Callable[[Provider, str], Context] | None = None) -> list[Context]:
    """Fetch every linked item; raises IntegrationError naming the one that failed."""
    contexts: list[Context] = []
    for link in links:
        pid, ref = str(link.get("provider", "")), str(link.get("ref", "")).strip()
        if pid not in PROVIDERS:
            raise IntegrationError("Unknown connection.")
        if pid not in saved:
            raise IntegrationError(f"{PROVIDERS[pid].name} isn't connected.")
        provider = PROVIDERS[pid](saved[pid])
        try:
            contexts.append(fetch(provider, ref) if fetch else provider.lookup(ref))
        except IntegrationError as exc:
            err = type(exc)(f"{PROVIDERS[pid].name}: {exc}")  # keeps RejectedCredentials a RejectedCredentials
            err.provider = pid
            raise err from None
    return contexts


_RECOGNIZERS: list[tuple[str, re.Pattern[str], str]] = [
    ("jira", re.compile(r"https?://[^\s/]+/browse/([A-Z][A-Z0-9]+-\d+)\b", re.I), "Jira issue"),
    ("jira", re.compile(r"\b([A-Z]{2,10}-\d+)\b"), "Jira issue"),
    ("trello", re.compile(r"https?://trello\.com/c/([A-Za-z0-9]+)(?:/[^\s]*)?", re.I), "Trello card"),
    ("figma", re.compile(r"https?://(?:www\.)?figma\.com/(?:design|file|proto|board)/([A-Za-z0-9]+)(?:[/?][^\s,)>]*)?", re.I), "Figma design"),
    ("sentry", re.compile(r"https?://(?:[A-Za-z0-9-]+\.)?sentry\.io/(?:organizations/[^/]+/)?issues/(\d+)", re.I), "Sentry issue"),
    ("datadog", re.compile(r"https?://app\.[A-Za-z0-9.-]+/monitors/(\d+)", re.I), "Datadog monitor"),
    ("unity", UnityBuild.BUILD, "Unity build"),
]


def canonical_ref(provider: str, ref: str) -> str:
    """Canonical reference identity for deduplicating links, previews, and existing jobs across URLs and short keys."""
    pid = str(provider or "").strip().lower()
    raw = str(ref or "").strip()
    if not pid or not raw:
        return raw
    try:
        if pid == "jira":
            m = Jira.KEY.search(raw) or re.search(r"(?:/browse/)?([A-Za-z][A-Za-z0-9]+-\d+)\b", raw)
            return m.group(1).upper() if m else raw.upper()
        if pid == "trello":
            m = Trello.CARD.search(raw)
            return m.group(1) if m else raw
        if pid == "figma":
            if "#" in raw and "figma.com" not in raw.lower():
                return raw
            key, node = Figma.parse(raw)
            return f"{key}#{node}" if node else key
        if pid == "sentry":
            m = Sentry.ISSUE.search(raw)
            return m.group(1) if m else raw
        if pid == "datadog":
            m = re.search(r"/monitors/(\d+)", raw)
            return m.group(1) if m else raw
        if pid == "unity":
            m = UnityBuild.BUILD.search(raw) or UnityBuild.REF.match(raw)
            return f"{m.group(1)}/{m.group(2)}" if m else raw
    except Exception:
        pass
    return raw


def recognize_reference_url(text: str) -> list[dict[str, Any]]:
    """Recognize supported external integration URLs/keys in arbitrary user text."""
    raw = str(text or "").strip()
    if not raw:
        return []
    found: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for pid, pattern, kind_label in _RECOGNIZERS:
        for match in pattern.finditer(raw):
            full = match.group(0)
            canon = canonical_ref(pid, full)
            key = (pid, canon)
            if key in seen:
                continue
            seen.add(key)
            retrievable_ref = full if pid == "figma" else canon
            entry: dict[str, Any] = {
                "provider": pid,
                "provider_name": PROVIDERS[pid].name,
                "kind_label": kind_label,
                "ref": retrievable_ref,
                "canonical_ref": canon,
                "matched_text": full,
            }
            if pid == "figma":
                entry["has_frame"] = "node-id=" in full.lower()
                if not entry["has_frame"]:
                    entry["note"] = "Whole Figma file linked; add a frame URL (?node-id=...) for a specific screen preview."
            if pid in ("sentry", "unity"):
                entry["recommended_type"] = "bug"
            found.append(entry)
    return found



def requirement_text_hash(text: str) -> str:
    """Normalized content hash for a requirement so reordering preserves identity and edits invalidate stale evidence."""
    norm = " ".join(str(text or "").split()).lower()
    return hashlib.sha1(norm.encode("utf-8")).hexdigest()[:12]


def external_requirement_id(ref: str, text: str) -> str:
    """Content-addressed stable identifier for an imported external requirement."""
    return f"{ref}:AC-{requirement_text_hash(text)[:8]}"


def diff_external_requirements(stored: list[dict[str, Any]], live_ac: list[str], *, ref: str = "") -> dict[str, Any]:
    """Compare stored job external_requirements against live acceptance criteria from Jira."""
    prev_texts = [
        str(r.get("text") or "").strip()
        for r in (stored or [])
        if isinstance(r, dict) and str(r.get("text") or "").strip() and (not ref or str(r.get("ref") or "") == ref)
    ]
    prev_keys = { " ".join(t.split()).lower(): t for t in prev_texts }
    live_clean = [str(t or "").strip() for t in (live_ac or []) if str(t or "").strip()]
    live_keys = { " ".join(t.split()).lower(): t for t in live_clean }
    added = [t for k, t in live_keys.items() if k not in prev_keys]
    removed = [t for k, t in prev_keys.items() if k not in live_keys]
    unchanged = [t for k, t in live_keys.items() if k in prev_keys]
    prev_order = [k for k in prev_keys if k in live_keys]
    live_order = [k for k in live_keys if k in prev_keys]
    reordered = prev_order != live_order and len(unchanged) > 1
    return {
        "changed": bool(added or removed),
        "reordered": reordered,
        "added": added,
        "removed": removed,
        "unchanged": unchanged,
    }


def spec_block(contexts: list[Context]) -> str:
    if not contexts:
        return ""
    blocks = [c.markdown for c in contexts]
    req_lines: list[str] = []
    for c in contexts:
        ac = (c.meta or {}).get("acceptance_criteria") or []
        if ac:
            req_lines.append(f"From {c.item.provider.title()} {c.item.ref} (map each to acceptance_criteria and verification evidence):")
            shown = ac[:20]
            req_lines.extend(f"- {item}" for item in shown)
            if len(ac) > len(shown):
                req_lines.append(f"- ... and {len(ac) - len(shown)} more criteria preserved in job external_requirements ({len(ac)} total).")
    req_section = ("\n\n### Required Verification Criteria\n" + "\n".join(req_lines)) if req_lines else ""
    return "\n\n---\n# Context from connected apps\n\n" + "\n\n".join(blocks) + req_section + "\n"
