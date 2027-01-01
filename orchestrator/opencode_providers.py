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
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

from orchestrator import ai_providers
from orchestrator.free_gateways import GATEWAYS
from orchestrator.tls import verified_context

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
        "verified_free": True,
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
        "verified_free": True,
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
        "verified_free": False,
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
        "verified_free": False,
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
        "verified_free": False,
        "key_url": "https://github.com/login/device",
    },
    *[{
        "id": pid, "name": gateway.name, "subtitle": "Free models",
        "auth_type": "api_key", "env_var": gateway.env, "setting_key": gateway.setting,
        "quota_group": pid, "model_prefixes": (pid + "/",),
        "free_tier": True, "verified_free": True, "key_url": gateway.keys,
    } for pid, gateway in GATEWAYS.items()],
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
    root: Path | None = None,
    opencode_installed: bool | None = None,
    opencode_auth: set[str] | None = None,
    usage_holds: list[dict[str, Any]] | None = None,
    ready_models: set[str] | list[str] | None = None,
) -> list[dict[str, Any]]:
    """Return connection, readiness, credential scope, and quota status for each OpenCode sub-provider."""
    settings = settings or {}
    installed = bool(_opencode_bin()) if opencode_installed is None else bool(opencode_installed)
    detected_auth = detect_opencode_auth() if opencode_auth is None else set(opencode_auth)
    ready_set: set[str] | None = set(ready_models) if ready_models is not None else None
    if ready_set is None and root is not None:
        try:
            from orchestrator import project_setup
            ready_set = set(project_setup.models_ready_here(root))
        except Exception:
            ready_set = None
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

        credential_scope = (
            "project" if source == "settings"
            else "computer" if source == "opencode"
            else "environment" if source == "env"
            else ""
        )

        if not connected:
            ready: bool | None = False
        elif ready_set is None:
            ready = None  # unknown readiness must never be treated as ready
        else:
            ready = any(subprovider_for_model(m) == pid for m in ready_set)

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
            "verified_free": bool(p.get("verified_free")),
            "key_url": p["key_url"],
            "uses_test_prompt": pid in GATEWAYS,
            "connected": connected,
            "ready": ready,
            "detected_in_opencode": in_opencode,
            "source": source,
            "credential_scope": credential_scope,
            "shared_with": ["gemini"] if pid == "google" and source == "settings" else [],
            "out_of_usage": out_of_usage,
            "hold_reason": str(hold.get("reason") or "") if out_of_usage and hold else "",
            "hold_until": float(hold.get("until") or 0) if out_of_usage and hold else 0.0,
        })
    return out


def _provider_has_eligible_model(
    pid: str,
    *,
    free_only: bool = False,
    allowed_models: list[str] | None = None,
    role: str = "builder",
    opencode_installed: bool = True,
) -> bool:
    """True when `pid` can realistically supply an eligible model for the job's constraints."""
    if not opencode_installed:
        return False
    meta = PROVIDER_BY_ID.get(pid)
    if not meta:
        return False
    if free_only and not meta.get("verified_free"):
        return False
    try:
        from orchestrator.scripts import model_registry, model_router
        needed = set((model_router.ROLE_REQUIREMENTS.get(role) or {}).get("required_abilities") or ())

        def _eligible(m: Any) -> bool:
            if free_only and m.cost_factor != 0.0:
                return False
            if model_registry._NOT_FOR_CODE.search(m.id) or not model_registry.model_usable(m):
                return False
            if needed and not (needed <= model_router.abilities(m)):
                return False
            return True

        if allowed_models:
            matched = []
            for raw_id in allowed_models:
                m_id = str(raw_id or "").strip()
                if subprovider_for_model(m_id) != pid:
                    continue
                m = model_registry.get_model(m_id)
                if m is not None:
                    matched.append(m)
            return any(_eligible(m) for m in matched)

        known = [m for m in model_registry.get_all_models() if subprovider_for_model(m.id) == pid]
        if known:
            return any(_eligible(m) for m in known)
        return True
    except Exception:
        return False


def unconnected_free_providers(
    settings: dict[str, Any] | None = None,
    *,
    opencode_installed: bool | None = None,
    opencode_auth: set[str] | None = None,
    usage_holds: list[dict[str, Any]] | None = None,
    verified_only: bool = False,
    allowed_models: list[str] | None = None,
    role: str = "builder",
) -> list[dict[str, Any]]:
    """Return free-tier OpenCode providers that are not yet connected and can satisfy the job."""
    installed = bool(_opencode_bin()) if opencode_installed is None else bool(opencode_installed)
    return [
        p for p in provider_statuses(
            settings,
            opencode_installed=installed,
            opencode_auth=opencode_auth,
            usage_holds=usage_holds,
        )
        if p["free_tier"]
        and (not verified_only or p["verified_free"])
        and not p["connected"]
        and not p["out_of_usage"]
        and p["id"] not in ("opencode-zen", "groq")
        and _provider_has_eligible_model(
            p["id"],
            free_only=verified_only,
            allowed_models=allowed_models,
            role=role,
            opencode_installed=installed,
        )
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

    # `state` goes as its own parameter, which OpenRouter hands back unchanged. Folding it into the callback address
    # depends on how OpenRouter appends `code` to an address that already has a query string, which it doesn't promise.
    auth_url = (
        "https://openrouter.ai/auth"
        f"?callback_url={urllib.parse.quote(callback_url, safe='')}"
        f"&code_challenge={urllib.parse.quote(challenge, safe='')}"
        "&code_challenge_method=S256"
        f"&state={urllib.parse.quote(state, safe='')}"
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


def _strict_urlopen(req: urllib.request.Request, *, timeout: int = 15):
    """Open HTTPS requests with strict TLS certificate verification (never falls back to unverified SSL)."""
    return urllib.request.urlopen(req, timeout=timeout, context=verified_context())


def normalize_openrouter_return(code: str, state: str) -> tuple[str, str]:
    """Undo a provider appending `?code=…` to a callback that already had a query string.

    That yields `state=abc?code=xyz`, so the state no longer matches and the code is missing. Split it back apart.
    """
    code, state = (code or "").strip(), (state or "").strip()
    for sep in ("?", "&"):
        if sep in state:
            head, _, tail = state.partition(sep)
            glued = urllib.parse.parse_qs(tail)
            state = head
            if not code:
                code = (glued.get("code") or [""])[0]
            break
    return code, state


def pop_openrouter_oauth_context(state: str) -> dict[str, str]:
    """Pop and return stored OAuth context (`retry_job`, `return_hash`, `project_root`) on failure/cancel."""
    if not state:
        return {"retry_job": "", "return_hash": "", "project_root": ""}
    with _PKCE_LOCK:
        entry = _PKCE_PENDING.pop(state, None)
    if not isinstance(entry, dict):
        return {"retry_job": "", "return_hash": "", "project_root": ""}
    return {
        "retry_job": str(entry.get("retry_job") or ""),
        "return_hash": str(entry.get("return_hash") or ""),
        "project_root": str(entry.get("project_root") or ""),
    }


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
    open_fn = opener or _strict_urlopen
    try:
        with open_fn(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except ssl.SSLError as exc:
        raise RuntimeError(
            f"TLS certificate verification failed while contacting OpenRouter ({exc}). "
            "Check your system/Python CA certificates and try again."
        ) from exc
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
    if provider_id in GATEWAYS and (not key.isascii() or not key.isprintable()):
        return False, "Enter a valid API key."
    open_fn = opener or _strict_urlopen
    if provider_id == "openrouter":
        req = urllib.request.Request(
            "https://openrouter.ai/api/v1/auth/key",
            headers={"Authorization": f"Bearer {key}"},
        )
    elif provider_id in GATEWAYS:
        # A public model listing does not verify a credential. Never send project data.
        gateway = GATEWAYS[provider_id]
        req = urllib.request.Request(
            gateway.base + "/chat/completions",
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            data=json.dumps({"model": gateway.models[0], "max_tokens": 8,
                             "messages": [{"role": "user", "content": "Reply OK"}]}).encode(),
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
                if provider_id in GATEWAYS:
                    try:
                        response = json.loads(resp.read(65536))
                        if not isinstance(response["choices"][0]["message"], dict) or response.get("error"):
                            raise ValueError
                    except (TypeError, ValueError, KeyError, IndexError):
                        return False, "The provider did not confirm access to the free model."
                return True, ""
            return False, "Provider returned an unexpected status."
    except ssl.SSLError as exc:
        return False, (
            f"TLS certificate verification failed ({exc}). "
            "Check your system/Python CA certificates and try again."
        )
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return False, "That API key was rejected (invalid or revoked)."
        return False, f"Provider check failed (HTTP {exc.code})."
    except Exception as exc:
        if provider_id in GATEWAYS:
            return False, "Could not reach the provider. Check your connection and try again."
        return False, f"Could not reach provider to verify key: {exc}"


def has_available_route(
    root: Path,
    *,
    job: dict[str, Any] | None = None,
    free_only: bool | None = None,
    allowed_models: list[str] | None = None,
    role: str | None = None,
) -> bool:
    """Delegate to the authoritative execution router for job route eligibility."""
    try:
        from orchestrator.scripts import model_router
        return model_router.job_has_eligible_route(
            root,
            job,
            free_only=free_only,
            allowed_models=allowed_models,
            role=role,
        )
    except Exception:
        return False


def _recovery_alternatives(
    root: Path,
    settings: dict[str, Any],
    *,
    free_only: bool,
    allowed_models: list[str] | None,
    role: str,
) -> list[dict[str, str]]:
    """Reuse existing AI tool inventory to suggest non-OpenCode recovery options with capability checks."""
    try:
        from orchestrator import setup_checklist as checklist
        from orchestrator.scripts import model_registry, model_router
        search = ai_providers.tool_path()
        ready_clis = set(checklist.ready_llm_providers({}))
        inv = ai_providers.with_status(
            lambda cli: shutil.which(cli, path=search) is not None,
            lambda cli: cli in ready_clis,
            checklist.saved_api_keys(settings),
            settings,
        )
        needed = set((model_router.ROLE_REQUIREMENTS.get(role) or {}).get("required_abilities") or ())
        all_models = model_registry.get_all_models()
        out: list[dict[str, str]] = []
        for tool in inv.get("providers") or []:
            cid = str(tool.get("id") or "")
            if cid == "opencode" or tool.get("deprecated"):
                continue
            if free_only and tool.get("cost") != "free":
                continue
            pool = [
                m for m in (
                    [model_registry.get_model(str(mid)) for mid in allowed_models]
                    if allowed_models
                    else all_models
                )
                if m is not None and cid in (m.required_clis or ())
            ]
            has_capable = any(
                (not free_only or m.cost_factor == 0.0)
                and not model_registry._NOT_FOR_CODE.search(m.id)
                and model_registry.model_usable(m)
                and (not needed or needed <= model_router.abilities(m))
                for m in pool
            )
            if not has_capable:
                continue
            if cid == "ollama":
                action = "ollama_models" if tool.get("installed") else "ai_settings"
                label = "Add local Ollama models" if tool.get("installed") else "Install Ollama (local free AI)"
                out.append({"id": cid, "name": tool["name"], "action": action, "label": label})
            elif not tool.get("ready"):
                out.append({"id": cid, "name": tool["name"], "action": "ai_settings", "label": f"Set up {tool['name']}"})
        return out
    except Exception:
        return []


def quota_recovery_state(
    job: dict[str, Any],
    primary_state: dict[str, Any],
    root: Path | None,
    *,
    settings: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Derive canonical quota-exhaustion and provider-recommendation fields from execution eligibility."""
    if root is None:
        return {}
    blocker = job.get("blocker")
    is_quota = (
        primary_state.get("label") == "AI usage limit reached"
        or (isinstance(blocker, dict) and blocker.get("kind") == "usage_limit")
        or any(
            i.get("title") in ("AI usage limit reached", "No free AI models available")
            for i in (primary_state.get("issues") or [])
        )
    )
    if not is_quota:
        return {}
    from orchestrator.scripts import model_router
    free_only = model_router.job_free_only(job, settings)
    allowed_models = job.get("allowed_models") or None
    role = model_router.job_role(job)
    local_permitted = model_router.local_machine_permitted(root, job)
    from orchestrator import keep_moving
    waits_for_stronger = isinstance(blocker, dict) and bool(blocker.get("waits_for")) and not keep_moving.is_back(blocker)  # another AI is available, and isn't enough
    if local_permitted and not waits_for_stronger and has_available_route(root, job=job, free_only=free_only, allowed_models=allowed_models, role=role):
        return {}
    unconnected = (
        unconnected_free_providers(
            settings or {},
            verified_only=free_only,
            allowed_models=allowed_models,
            role=role,
        )
        if local_permitted
        else []
    )
    alternatives = (
        _recovery_alternatives(root, settings or {}, free_only=free_only, allowed_models=allowed_models, role=role)
        if local_permitted
        else []
    )
    auto_resume_enabled = isinstance(blocker, dict) and blocker.get("kind") == "usage_limit" and float(blocker.get("until") or 0) > 0
    return {
        "free_ai_exhausted": True,
        "auto_resume_enabled": auto_resume_enabled,
        "machine_restricted": not local_permitted,
        "recovery_alternatives": alternatives,
        "unconnected_free_providers": [
            {
                "id": p["id"],
                "name": p["name"],
                "subtitle": p["subtitle"],
                "auth_type": p["auth_type"],
                "key_url": p["key_url"],
                "verified_free": p["verified_free"],
                "uses_test_prompt": p.get("uses_test_prompt", False),
            }
            for p in unconnected
        ],
    }


def store_provider_key(
    root: Path,
    provider: str,
    api_key: str,
    read_settings: Callable[[Path], dict[str, Any]],
    write_settings: Callable[[Path, dict[str, Any]], None],
) -> None:
    """Persist an already-validated provider key in project-scoped settings and refresh readiness."""
    meta = PROVIDER_BY_ID.get(provider)
    if not meta or not meta.get("setting_key"):
        raise ValueError(f"Provider '{provider}' does not use an API key.")
    settings = read_settings(root)
    settings[meta["setting_key"]] = api_key
    write_settings(root, settings)
    try:
        from orchestrator import project_setup
        project_setup.refresh_ready_models(root)
    except Exception:
        pass


def save_provider_key(
    root: Path,
    provider: str,
    api_key: str,
    read_settings: Callable[[Path], dict[str, Any]],
    write_settings: Callable[[Path, dict[str, Any]], None],
    *,
    opener: Callable[..., Any] | None = None,
) -> None:
    """Validate and save a provider key strictly in project-scoped settings (never mutates process-wide os.environ)."""
    if provider not in PROVIDER_BY_ID or not PROVIDER_BY_ID[provider].get("setting_key"):
        raise ValueError(f"Provider '{provider}' does not use an API key.")
    ok, err_msg = validate_provider_key(provider, api_key, opener=opener)
    if not ok:
        raise ValueError(err_msg)
    store_provider_key(root, provider, api_key, read_settings, write_settings)


def after_provider_connected(
    root: Path,
    provider: str,
    *,
    retry_job: str = "",
    job_data: dict[str, Any] | None = None,
    settings: dict[str, Any] | None = None,
    refresh_models_fn: Callable[[Path], Any] | None = None,
    resume_fn: Callable[[], list[str]] | None = None,
) -> dict[str, Any]:
    """Refresh model availability, verify provider readiness & job eligibility, then resume if eligible."""
    try:
        from orchestrator import project_chat
        project_chat.forget_provider(provider)
    except Exception:
        pass
    discovery_ok = True
    if refresh_models_fn is not None:
        try:
            refresh_models_fn(root)
        except Exception:
            discovery_ok = False
    ready_models: set[str] | None = None
    try:
        from orchestrator import project_setup
        project_setup.refresh_ready_models(root)
        ready_models = set(project_setup.models_ready_here(root))
    except Exception:
        discovery_ok = False
        ready_models = None

    provider_ready: bool | None = (
        None if (not discovery_ok or ready_models is None)
        else any(subprovider_for_model(m) == provider for m in ready_models)
    )
    remaining_blocker = ""
    if retry_job:
        from orchestrator.scripts import model_router
        job = job_data if isinstance(job_data, dict) else {}
        if not discovery_ok or ready_models is None:
            eligible = False
            remaining_blocker = "Could not verify available models after connecting."
        elif not model_router.local_machine_permitted(root, job):
            eligible = False
            remaining_blocker = "This job is restricted to another machine."
        else:
            free_only = model_router.job_free_only(job, settings)
            role = model_router.job_role(job)
            allowed_models = job.get("allowed_models") or None
            eligible = has_available_route(root, job=job, free_only=free_only, allowed_models=allowed_models, role=role)
            if not eligible:
                remaining_blocker = (
                    f"No eligible models are ready for {PROVIDER_BY_ID.get(provider, {}).get('name', provider)}."
                    if not provider_ready
                    else "The connected provider does not satisfy this job's model or cost restrictions."
                )
    else:
        eligible = bool(provider_ready)

    resumed = resume_fn() if (eligible and resume_fn is not None) else []
    job_resumed = bool(retry_job and retry_job in resumed)
    if retry_job and eligible and not job_resumed and not remaining_blocker:
        blocker = (job_data or {}).get("blocker") if isinstance(job_data, dict) else None
        remaining_blocker = (
            str(blocker.get("title") or blocker.get("kind") or "Job still has an active blocker.")
            if isinstance(blocker, dict)
            else "The job did not resume yet."
        )

    return {
        "connected": True,
        "ready": provider_ready,
        "eligible": eligible,
        "resumed": list(resumed or []),
        "job_resumed": job_resumed,
        "remaining_blocker": remaining_blocker,
    }


def disconnect_provider(
    root: Path,
    provider: str,
    read_settings: Callable[[Path], dict[str, Any]],
    write_settings: Callable[[Path, dict[str, Any]], None],
    *,
    remove_shared: bool = False,
    runner: Callable[..., subprocess.CompletedProcess] | None = None,
) -> dict[str, Any]:
    """Disconnect a provider from project settings and OpenCode auth, verifying removal before returning."""
    if provider not in PROVIDER_BY_ID or provider == "opencode-zen":
        raise ValueError(f"Unknown or built-in provider: {provider}")
    meta = PROVIDER_BY_ID[provider]
    opencode_bin = _opencode_bin()
    if opencode_bin and provider in detect_opencode_auth(runner=runner):
        run = runner or subprocess.run
        try:
            res = run(
                [opencode_bin, "auth", "logout", provider],
                capture_output=True,
                text=True,
                timeout=8,
                check=False,
                env={**os.environ, "PATH": ai_providers.tool_path()},
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise RuntimeError(f"Could not log out of {meta['name']} in OpenCode: {exc}") from exc
        if res.returncode != 0:
            detail = (res.stderr or res.stdout or "").strip()
            raise RuntimeError(f"OpenCode failed to disconnect {meta['name']}: {detail or f'exit code {res.returncode}'}")
        if provider in detect_opencode_auth(runner=runner):
            raise RuntimeError(f"{meta['name']} is still authenticated in OpenCode after logout.")

    settings = read_settings(root)
    setting_key = meta.get("setting_key") or ""
    shared_kept = False
    if setting_key and setting_key in settings:
        gemini_installed = bool(shutil.which("gemini", path=ai_providers.tool_path()))
        if provider == "google" and setting_key == "gemini_api_key" and gemini_installed and not remove_shared:
            shared_kept = True
        else:
            settings.pop(setting_key, None)
            write_settings(root, settings)

    try:
        from orchestrator import project_setup
        project_setup.refresh_ready_models(root)
    except Exception:
        pass

    # Verify actual disconnection before reporting success.
    post = next(
        (
            p for p in provider_statuses(
                read_settings(root),
                opencode_installed=bool(opencode_bin),
                opencode_auth=detect_opencode_auth(runner=runner) if opencode_bin else set(),
                usage_holds=[],
            )
            if p["id"] == provider
        ),
        None,
    )
    if post and post["connected"]:
        if post["source"] == "env":
            raise RuntimeError(
                f"{meta['name']} is still connected via environment variable {meta['env_var']}. "
                "Unset it in your shell/environment to disconnect."
            )
        if shared_kept:
            raise RuntimeError(
                "Gemini API key is shared with Gemini CLI. Confirm removal to clear it from both tools."
            )
        raise RuntimeError(f"{meta['name']} is still connected after disconnect attempt.")
    return {"disconnected": True, "shared_key_kept": shared_kept}
