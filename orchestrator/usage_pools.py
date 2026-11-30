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
- Gemini CLI: the Google sign-in in `~/.gemini` (auth type from `settings.json`, account from `google_accounts.json`).
- Everything else: unknown, until the person groups it by hand on the Computers page ("same subscription"). The control
  plane then hands each grouped computer an opaque pool id for that tool (`manual_path`), used while the tool is signed in;
  a detected identity always wins over a hand-made group. That includes API keys, OpenCode, Poolside, Copilot, and
  Antigravity, which keeps its sign-in in its own store: the Gemini CLI's account file may be a different Google account,
  and a wrong match would hold a subscription that still has usage.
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


def manual_path(home: Path | None = None) -> Path:
    return (home or Path.home()) / ".orchestrator" / "pool_manual.json"


def load_manual(home: Path | None = None) -> dict[str, str]:
    """{tool: pool id} for the tools the person grouped by hand."""
    try:
        data = json.loads(manual_path(home).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return _valid_manual(data)


def _valid_manual(data: Any) -> dict[str, str]:
    import re
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if isinstance(k, str) and re.fullmatch(r"[a-z0-9_-]{1,20}", k)
            and isinstance(v, str) and re.fullmatch(r"pool_[0-9a-f]{32}", v)}


def save_manual(reply: Any, home: Path | None = None) -> bool:
    """Keep the hand-made groups the heartbeat reply carries (an empty one clears them). True when they changed."""
    if not isinstance(reply, dict) or "manual" not in reply:
        return False
    groups = _valid_manual(reply.get("manual"))
    if groups == load_manual(home):
        return False
    path = manual_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(groups), encoding="utf-8")
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)
    return True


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
    if cli == "gemini":
        return _google(home)
    return None


def pool_id(secret: bytes, provider: str, auth_type: str, scope: str, account: str) -> str:
    message = ":".join((provider, auth_type, scope, account)).encode("utf-8")
    return "pool_" + hmac.new(secret, message, hashlib.sha256).hexdigest()[:32]


def pools(clis: list[str], run: Runner = subprocess.run, home: Path | None = None,
          secret: bytes | None = None, manual: dict[str, str] | None = None) -> dict[str, dict[str, Any]]:
    """For each signed-in CLI: {"id": pool id or None, "how": "local" | "auto" | "manual" | "unknown"}.
    "unknown" covers both an identity the tool doesn't expose and a computer that has no pool secret yet."""
    secret = load_secret(home) if secret is None else secret
    manual = load_manual(home) if manual is None else manual
    found: dict[str, dict[str, Any]] = {}
    for cli in clis:
        if cli in LOCAL_CLIS:
            found[cli] = {"id": None, "how": "local"}
            continue
        ident = identity(cli, run, home) if secret else None
        if ident:
            found[cli] = {"id": pool_id(secret, cli, *ident), "how": "auto"}
        elif manual.get(cli):
            found[cli] = {"id": manual[cli], "how": "manual"}
        else:
            found[cli] = {"id": None, "how": "unknown"}
    return found


def families_of(cli: str) -> set[str]:
    """The model families a CLI runs, which is how usage holds are kept (project_chat: `limit:<family>`)."""
    from orchestrator.scripts.model_registry import CLI_ALIASES, get_all_models
    names = {cli} | {required for required, aliases in CLI_ALIASES.items() if cli in aliases and required != "qwen"}
    return {m.family for m in get_all_models() if names & set(m.required_clis) and m.family}


def report(ai: dict[str, Any], need_secret: bool, families: Callable[[str], set[str]] = families_of,
           active: dict[str, int] | None = None) -> dict[str, Any]:
    """What the heartbeat says about pools: the ids this computer draws from, the usage holds it has on them (an allowance
    used up, not a passing rate limit, and not a hold that came from another computer), and whether it needs the
    account's secret."""
    tools = [t for t in ai.get("tools") or [] if (t.get("pool") or {}).get("id")]
    holds: dict[str, float] = {}
    for hold in ai.get("holds") or []:
        if hold.get("kind") != "usage" or hold.get("shared") or not hold.get("until"):
            continue
        for tool in tools:
            if hold.get("family") in families(tool["cli"]):
                holds[tool["pool"]["id"]] = max(float(hold["until"]), holds.get(tool["pool"]["id"], 0.0))
    running: dict[str, int] = {}  # AI calls running here per pool (ai_slots), so others on the subscription hold back
    for tool in tools:
        count = sum((active or {}).get(f, 0) for f in families(tool["cli"]))
        if count:
            running[tool["pool"]["id"]] = max(count, running.get(tool["pool"]["id"], 0))
    return {"ids": sorted({t["pool"]["id"] for t in tools}), "holds": holds, "want_secret": need_secret, "active": running}


def busy_by_family(reply: Any, ai: dict[str, Any], families: Callable[[str], set[str]] = families_of) -> dict[str, int]:
    """The heartbeat reply's calls running on other computers per pool, as counts per model family (for ai_slots)."""
    busy = reply.get("busy") if isinstance(reply, dict) and isinstance(reply.get("busy"), dict) else {}
    found: dict[str, int] = {}
    for tool in ai.get("tools") or []:
        count = busy.get((tool.get("pool") or {}).get("id"))
        if isinstance(count, int) and count > 0:
            for family in families(tool["cli"]):
                found[family] = max(found.get(family, 0), count)
    return found


def apply_reply(reply: Any, ai: dict[str, Any], home: Path | None = None, families: Callable[[str], set[str]] = families_of,
                record: Callable[[str, float, str], Any] | None = None) -> list[str]:
    """Keep the account's secret if it came, and hold every family of each local tool in a pool another computer used up.
    Returns the families now held because of another computer."""
    if not isinstance(reply, dict):
        return []
    if isinstance(reply.get("secret"), str) and load_secret(home) is None:
        try:
            store_secret(bytes.fromhex(reply["secret"]), home)
        except ValueError:
            pass
    if record is None:
        from orchestrator.project_chat import record_shared_hold as record
    held: list[str] = []
    for pool, hold in (reply.get("holds") or {}).items() if isinstance(reply.get("holds"), dict) else []:
        if not isinstance(hold, dict) or not isinstance(hold.get("until"), (int, float)):
            continue
        for tool in ai.get("tools") or []:
            if (tool.get("pool") or {}).get("id") == pool:
                for family in sorted(families(tool["cli"])):
                    record(family, float(hold["until"]), str(hold.get("name") or "another computer"))
                    held.append(family)
    return held
