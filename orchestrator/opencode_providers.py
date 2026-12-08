"""Nested free-tier provider connections, credential detection, and OAuth/key helpers for OpenCode.

Keeps OpenCode Zen, OpenRouter, Groq, Google Gemini, and GitHub Copilot as distinct
quota groups under the OpenCode harness so exhausting one provider does not block the rest.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

from orchestrator import ai_providers

OPENCODE_PROVIDERS: list[dict[str, Any]] = [
    {
        "id": "opencode-zen",
        "name": "OpenCode Zen",
        "subtitle": "Included",
        "auth_type": "included",
        "env_var": "",
        "setting_key": "",
        "quota_group": "opencode-zen",
        "model_prefixes": ("opencode/",),
        "free_tier": True,
        "key_url": "https://opencode.ai/docs",
    },
    {
        "id": "openrouter",
        "name": "OpenRouter",
        "subtitle": "Free tier",
        "auth_type": "oauth_pkce",
        "env_var": "OPENROUTER_API_KEY",
        "setting_key": "openrouter_api_key",
        "quota_group": "openrouter",
        "model_prefixes": ("openrouter/",),
        "free_tier": True,
        "key_url": "https://openrouter.ai/keys",
    },
    {
        "id": "groq",
        "name": "Groq",
        "subtitle": "Free tier",
        "auth_type": "api_key",
        "env_var": "GROQ_API_KEY",
        "setting_key": "groq_api_key",
        "quota_group": "groq",
        "model_prefixes": ("groq/",),
        "free_tier": True,
        "key_url": "https://console.groq.com/keys",
    },
    {
        "id": "google",
        "name": "Google Gemini",
        "subtitle": "Free tier",
        "auth_type": "api_key",
        "env_var": "GEMINI_API_KEY",
        "alt_env_var": "GOOGLE_GENERATIVE_AI_API_KEY",
        "setting_key": "gemini_api_key",
        "quota_group": "google",
        "model_prefixes": ("google/",),
        "free_tier": True,
        "key_url": "https://aistudio.google.com/apikey",
    },
    {
        "id": "github-copilot",
        "name": "GitHub Copilot",
        "subtitle": "Free tier available",
        "auth_type": "device_code",
        "env_var": "",
        "setting_key": "",
        "quota_group": "github-copilot",
        "model_prefixes": ("github-copilot/",),
        "free_tier": True,
        "key_url": "https://github.com/login/device",
    },
]

PROVIDER_BY_ID: dict[str, dict[str, Any]] = {p["id"]: p for p in OPENCODE_PROVIDERS}

# Extra API keys added to ai_providers.API_KEYS (gemini_api_key is already in PROVIDERS).
EXTRA_API_KEYS: list[tuple[str, str, str]] = [
    (p["setting_key"], p["name"], p["env_var"])
    for p in OPENCODE_PROVIDERS
    if p.get("setting_key") and p["setting_key"] != "gemini_api_key"
]

_PKCE_LOCK = threading.Lock()
_PKCE_PENDING: dict[str, dict[str, Any]] = {}
_PKCE_TTL_SECONDS = 900.0


def quota_group_of(model_id: str, family: str = "") -> str:
    """Return the quota/account group for `model_id` so OpenCode providers are tracked independently."""
    mid = str(model_id or "").strip().lower()
    for provider in OPENCODE_PROVIDERS:
        for prefix in provider["model_prefixes"]:
            if mid.startswith(prefix):
                return str(provider["quota_group"])
    return str(family or "")


def subprovider_for_model(model_id: str) -> str | None:
    """Return the OpenCode sub-provider ID for `model_id` (e.g. 'openrouter', 'groq'), or None."""
    mid = str(model_id or "").strip().lower()
    for provider in OPENCODE_PROVIDERS:
        for prefix in provider["model_prefixes"]:
            if mid.startswith(prefix):
                return str(provider["id"])
    return None


def _opencode_bin() -> str | None:
    return shutil.which("opencode", path=ai_providers.tool_path())


def detect_opencode_auth(*, runner: Callable[..., subprocess.CompletedProcess] | None = None) -> set[str]:
    """Detect providers already authenticated in OpenCode's own credential store (`opencode auth list`)."""
    run = runner or subprocess.run
    opencode = _opencode_bin()
    if not opencode:
        return set()
    if runner is None:
        data_home = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
        oc_dir = data_home / "opencode"
        if not (oc_dir / "auth.json").is_file() and not (oc_dir / "opencode.db").is_file():
            return set()
    try:
        res = run(
            [opencode, "auth", "list"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            env={**os.environ, "PATH": ai_providers.tool_path()},
        )
    except (OSError, subprocess.SubprocessError):
        return set()
    output = f"{res.stdout or ''}\n{res.stderr or ''}".lower()
    if not output.strip() or "no authenticated integrations" in output:
        return set()
    found: set[str] = set()
    aliases = {
        "openrouter": ("openrouter",),
        "groq": ("groq",),
        "google": ("google", "gemini"),
        "github-copilot": ("github-copilot", "copilot", "github copilot"),
    }
    for pid, needles in aliases.items():
        if any(needle in output for needle in needles):
            found.add(pid)
    return found


def provider_statuses(
    settings: dict[str, Any] | None = None,
    *,
    opencode_installed: bool | None = None,
    opencode_auth: set[str] | None = None,
    usage_holds: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Return connection and quota status for each OpenCode sub-provider."""
    settings = settings or {}
    installed = bool(_opencode_bin()) if opencode_installed is None else bool(opencode_installed)
    detected_auth = detect_opencode_auth() if opencode_auth is None else set(opencode_auth)
    holds_by_group: dict[str, dict[str, Any]] = {}
    if usage_holds is None:
        try:
            from orchestrator.project_chat import usage_holds as _get_holds
            usage_holds = _get_holds()
        except Exception:
            usage_holds = []
    for h in usage_holds:
        fam = str(h.get("family") or "").lower()
        if fam:
            holds_by_group[fam] = h

    out: list[dict[str, Any]] = []
    for p in OPENCODE_PROVIDERS:
        pid = p["id"]
        setting_key = p.get("setting_key") or ""
        env_var = p.get("env_var") or ""
        alt_env = p.get("alt_env_var") or ""
        has_setting = bool(setting_key and str(settings.get(setting_key) or "").strip())
        has_env = bool(
            (env_var and os.environ.get(env_var, "").strip())
            or (alt_env and os.environ.get(alt_env, "").strip())
        )
        in_opencode = pid in detected_auth

        if pid == "opencode-zen":
            connected = installed
            source = "opencode" if installed else ""
        else:
            connected = has_setting or has_env or in_opencode
            source = "settings" if has_setting else "env" if has_env else "opencode" if in_opencode else ""

        hold = holds_by_group.get(p["quota_group"])
        out_of_usage = bool(hold and float(hold.get("until") or 0) > time.time())
        out.append({
            "id": pid,
            "name": p["name"],
            "subtitle": p["subtitle"],
            "auth_type": p["auth_type"],
            "env_var": env_var,
            "setting_key": setting_key,
            "quota_group": p["quota_group"],
            "free_tier": p["free_tier"],
            "key_url": p["key_url"],
            "connected": connected,
            "detected_in_opencode": in_opencode,
            "source": source,
            "out_of_usage": out_of_usage,
            "hold_reason": str(hold.get("reason") or "") if out_of_usage and hold else "",
            "hold_until": float(hold.get("until") or 0) if out_of_usage and hold else 0.0,
        })
    return out


def unconnected_free_providers(
    settings: dict[str, Any] | None = None,
    *,
    opencode_installed: bool | None = None,
    opencode_auth: set[str] | None = None,
    usage_holds: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Return free-tier OpenCode providers that are not yet connected."""
    return [
        p for p in provider_statuses(
            settings,
            opencode_installed=opencode_installed,
            opencode_auth=opencode_auth,
            usage_holds=usage_holds,
        )
        if p["free_tier"] and not p["connected"] and p["id"] != "opencode-zen"
    ]


def start_openrouter_oauth(
    callback_url: str,
    *,
    retry_job: str = "",
    return_hash: str = "",
    project_root: str = "",
) -> dict[str, str]:
    """Create a PKCE challenge and return the OpenRouter OAuth authorization URL."""
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    state = secrets.token_urlsafe(24)

    sep = "&" if "?" in callback_url else "?"
    full_callback = f"{callback_url}{sep}state={urllib.parse.quote(state, safe='')}"
    auth_url = (
        "https://openrouter.ai/auth"
        f"?callback_url={urllib.parse.quote(full_callback, safe='')}"
        f"&code_challenge={urllib.parse.quote(challenge, safe='')}"
        "&code_challenge_method=S256"
    )
    now = time.time()
    with _PKCE_LOCK:
        # Prune expired states
        expired = [k for k, v in _PKCE_PENDING.items() if now - v["created_at"] > _PKCE_TTL_SECONDS]
        for k in expired:
            _PKCE_PENDING.pop(k, None)
        _PKCE_PENDING[state] = {
            "verifier": verifier,
            "created_at": now,
            "retry_job": retry_job,
            "return_hash": return_hash,
            "project_root": project_root,
        }
    return {"auth_url": auth_url, "state": state}


def exchange_openrouter_code(
    code: str,
    state: str,
    *,
    opener: Callable[..., Any] | None = None,
) -> dict[str, str]:
    """Exchange an OpenRouter PKCE authorization code for an API key."""
    if not code or not state:
        raise ValueError("Missing authorization code or state.")
    with _PKCE_LOCK:
        entry = _PKCE_PENDING.pop(state, None)
    if not entry or (time.time() - entry["created_at"] > _PKCE_TTL_SECONDS):
        raise ValueError("Authorization session expired. Please try connecting OpenRouter again.")

    payload = json.dumps({
        "code": code,
        "code_verifier": entry["verifier"],
        "code_challenge_method": "S256",
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://openrouter.ai/api/v1/auth/keys",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    if opener is None:
        from orchestrator.scripts.model_registry import urlopen_with_ssl_fallback
        open_fn = urlopen_with_ssl_fallback
    else:
        open_fn = opener
    try:
        with open_fn(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="ignore")
        except Exception:
            pass
        raise RuntimeError(f"OpenRouter rejected the authorization code ({exc.code}): {body or exc.reason}") from exc
    except Exception as exc:
        raise RuntimeError(f"Could not complete OpenRouter authorization: {exc}") from exc

    key = str(data.get("key") or "").strip()
    if not key:
        raise RuntimeError("OpenRouter did not return an API key.")
    return {
        "key": key,
        "retry_job": str(entry.get("retry_job") or ""),
        "return_hash": str(entry.get("return_hash") or ""),
        "project_root": str(entry.get("project_root") or ""),
    }


def validate_provider_key(
    provider_id: str,
    api_key: str,
    *,
    opener: Callable[..., Any] | None = None,
) -> tuple[bool, str]:
    """Validate an API key against the provider's official endpoint."""
    key = str(api_key or "").strip()
    if not key:
        return False, "Enter an API key."
    if opener is None:
        from orchestrator.scripts.model_registry import urlopen_with_ssl_fallback
        open_fn = urlopen_with_ssl_fallback
    else:
        open_fn = opener
    if provider_id == "openrouter":
        req = urllib.request.Request(
            "https://openrouter.ai/api/v1/auth/key",
            headers={"Authorization": f"Bearer {key}"},
        )
    elif provider_id == "groq":
        req = urllib.request.Request(
            "https://api.groq.com/openai/v1/models",
            headers={"Authorization": f"Bearer {key}"},
        )
    elif provider_id == "google":
        req = urllib.request.Request(
            f"https://generativelanguage.googleapis.com/v1beta/models?pageSize=1&key={urllib.parse.quote(key, safe='')}",
        )
    else:
        return False, f"Unknown key-based provider: {provider_id}"

    try:
        with open_fn(req, timeout=10) as resp:
            if 200 <= getattr(resp, "status", 200) < 300:
                return True, ""
            return False, "Provider returned an unexpected status."
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return False, "That API key was rejected (invalid or revoked)."
        return False, f"Provider check failed (HTTP {exc.code})."
    except Exception as exc:
        return False, f"Could not reach provider to verify key: {exc}"
