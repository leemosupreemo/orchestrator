"""Which AI usage pool each tool on this computer draws from, as an opaque identifier other computers on the same
Orchestrator account can match (compute placement design, "AI tools and quota pools").

    pool_id = HMAC-SHA256(account pool secret, provider : auth type : quota scope : provider account id)

- The provider's account identifier is read locally, used once, and never stored, logged or sent. Only the HMAC leaves
  this computer, so the control plane learns that two computers share a subscription (pseudonymous), not whose it is.
- The auth type and scope are part of it, so a Claude subscription and a Claude API key, or Claude through Bedrock, are
  different pools even for the same person.
- The secret is a random 256-bit value shared by the account's computers, kept in `~/.orchestrator/pool_secret`
  (readable by this user only) and separate from the machine's own secret. Without it, pools are unknown, never guessed.
- Recomputed on every inventory refresh, so signing in to another account moves the computer to that account's pool.

Identity sources, preferring each tool's own commands:
- Claude Code: `claude auth status --json` (sign-in method, API provider, organisation).
- Codex: `~/.codex/auth.json` (`auth_mode`, and the ChatGPT account id when signed in with ChatGPT).
- Gemini CLI and Antigravity: the Google sign-in in `~/.gemini` (auth type from `settings.json`, account from
  `google_accounts.json`). They are separate products, so separate pools.
- Everything else (API keys, OpenCode, Poolside, Copilot): unknown, for the person to group by hand.
Ollama runs on this computer and has no pool.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import subprocess
from pathlib import Path
from typing import Any, Callable

Runner = Callable[..., subprocess.CompletedProcess]
LOCAL_CLIS = frozenset({"ollama"})


def secret_path(home: Path | None = None) -> Path:
    return (home or Path.home()) / ".orchestrator" / "pool_secret"


def load_secret(home: Path | None = None) -> bytes | None:
    try:
        value = bytes.fromhex(secret_path(home).read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None
    return value if len(value) == 32 else None


def store_secret(value: bytes, home: Path | None = None) -> None:
    """Keep the account's pool secret (from the control plane, or made here for an account's first computer)."""
    if len(value) != 32:
        raise ValueError("A pool secret is 32 bytes.")
    path = secret_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path.with_suffix(".tmp"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(value.hex())
    os.replace(path.with_suffix(".tmp"), path)


def new_secret() -> bytes:
    return secrets.token_bytes(32)


def _json_file(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _claude(run: Runner) -> tuple[str, str, str] | None:
    try:
        done = run(["claude", "auth", "status", "--json"], capture_output=True, text=True, timeout=8)
        status = json.loads(done.stdout) if done.returncode == 0 else {}
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if not isinstance(status, dict) or not status.get("loggedIn") or not status.get("orgId"):
        return None
    return str(status.get("authMethod") or "unknown"), str(status.get("apiProvider") or "firstParty"), str(status["orgId"])


def _codex(home: Path) -> tuple[str, str, str] | None:
    auth = _json_file(home / ".codex" / "auth.json")
    account = (auth.get("tokens") or {}).get("account_id") if isinstance(auth.get("tokens"), dict) else None
    if str(auth.get("auth_mode") or "").lower() != "chatgpt" or not account:
        return None  # an API key's limits belong to the key, which we don't read
    return "chatgpt", "subscription", str(account)


def _google(home: Path) -> tuple[str, str, str] | None:
    auth = ((_json_file(home / ".gemini" / "settings.json").get("security") or {}).get("auth") or {})
    kind = str(auth.get("selectedType") or "") if isinstance(auth, dict) else ""
    account = _json_file(home / ".gemini" / "google_accounts.json").get("active")
    if not account or kind not in ("", "oauth-personal", "login-with-google"):
        return None
    return kind or "oauth-personal", "personal", str(account)


def identity(cli: str, run: Runner = subprocess.run, home: Path | None = None) -> tuple[str, str, str] | None:
    """(auth type, quota scope, provider account id) for the tool's current sign-in, or None when it can't be told.
    Local only: callers must not keep or show the result."""
    home = home or Path.home()
    if cli == "claude":
        return _claude(run)
    if cli == "codex":
        return _codex(home)
    if cli in ("gemini", "agy"):
        return _google(home)
    return None


def pool_id(secret: bytes, provider: str, auth_type: str, scope: str, account: str) -> str:
    message = ":".join((provider, auth_type, scope, account)).encode("utf-8")
    return "pool_" + hmac.new(secret, message, hashlib.sha256).hexdigest()[:32]


def pools(clis: list[str], run: Runner = subprocess.run, home: Path | None = None,
          secret: bytes | None = None) -> dict[str, dict[str, Any]]:
    """For each signed-in CLI: {"id": pool id or None, "how": "local" | "auto" | "unknown"}.
    "unknown" covers both an identity the tool doesn't expose and a computer that has no pool secret yet."""
    secret = load_secret(home) if secret is None else secret
    found: dict[str, dict[str, Any]] = {}
    for cli in clis:
        if cli in LOCAL_CLIS:
            found[cli] = {"id": None, "how": "local"}
            continue
        ident = identity(cli, run, home) if secret else None
        found[cli] = {"id": pool_id(secret, cli, *ident), "how": "auto"} if ident else {"id": None, "how": "unknown"}
    return found
