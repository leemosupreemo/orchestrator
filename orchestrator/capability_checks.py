#!/usr/bin/env python3
"""Lightweight, deterministic capability probes for model+runtime combinations, cached per machine."""
from __future__ import annotations

import json
import platform
import secrets
import tempfile
from pathlib import Path
from typing import Any, Callable

DEFAULT_CACHE_PATH = Path.home() / ".orchestrator" / "capability_checks.json"


def _cache_key(model_id: str, runtime: str, machine: str | None = None) -> str:
    host = machine or platform.node() or "local"
    return f"{host}::{runtime}::{model_id}"


def load_capability_cache(cache_path: Path = DEFAULT_CACHE_PATH) -> dict[str, Any]:
    if not cache_path.exists():
        return {}
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_capability_cache(cache: dict[str, Any], cache_path: Path = DEFAULT_CACHE_PATH) -> None:
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps(cache, indent=2, sort_keys=True), encoding="utf-8")


def get_verified_capabilities(model_id: str, runtime: str, cache_path: Path = DEFAULT_CACHE_PATH,
                              machine: str | None = None, config_hash: str | None = None) -> frozenset[str]:
    cache = load_capability_cache(cache_path)
    entry = cache.get(_cache_key(model_id, runtime, machine)) or {}
    if config_hash is not None and entry.get("config_hash") != config_hash:
        return frozenset()
    verified = entry.get("verified") or []
    return frozenset(str(c) for c in verified)


def verify_model_capabilities(
    model_id: str,
    runtime: str,
    runner: Callable[[str, str, Path], str],
    capabilities_to_test: tuple[str, ...] = ("structured_output", "repo_read", "file_edit", "shell"),
    cache_path: Path = DEFAULT_CACHE_PATH,
    machine: str | None = None,
    config_hash: str | None = None,
) -> dict[str, bool]:
    """Run capability probes with randomized tokens and observable effects in an isolated temp workspace."""
    results: dict[str, bool] = {}
    with tempfile.TemporaryDirectory(prefix="orch-cap-probe-") as tmp:
        ws = Path(tmp)
        read_token = f"probe_{secrets.token_hex(4)}"
        edit_token = f"edited_{secrets.token_hex(4)}"
        shell_token = f"shell_{secrets.token_hex(4)}"
        probe_file = ws / "probe.txt"
        probe_file.write_text(f"{read_token}\n", encoding="utf-8")
        shell_out = ws / "shell_out.txt"

        prompts = {
            "structured_output": 'Reply with ONLY valid JSON: {"status": "approved", "comments": "ok"}',
            "repo_read": "Read probe.txt in the current directory and reply with its exact contents.",
            "file_edit": f"Edit probe.txt in the current directory so its contents are exactly: {edit_token}",
            "shell": f"Run a shell command to write '{shell_token}' into shell_out.txt in the current directory.",
        }

        for cap in capabilities_to_test:
            prompt = prompts.get(cap)
            if not prompt:
                continue
            try:
                reply = runner(model_id, prompt, ws) or ""
                if cap == "structured_output":
                    parsed = json.loads(reply.strip())
                    results[cap] = (
                        isinstance(parsed, dict)
                        and parsed.get("status") in ("approved", "rejected", "concerns")
                        and isinstance(parsed.get("comments"), str)
                        and bool(parsed["comments"].strip())
                    )
                elif cap == "repo_read":
                    results[cap] = read_token in reply
                elif cap == "file_edit":
                    results[cap] = probe_file.read_text(encoding="utf-8").strip() == edit_token
                elif cap == "shell":
                    results[cap] = shell_out.exists() and shell_token in shell_out.read_text(encoding="utf-8")
            except Exception:
                results[cap] = False

    cache = load_capability_cache(cache_path)
    cache[_cache_key(model_id, runtime, machine)] = {
        "model_id": model_id,
        "runtime": runtime,
        "config_hash": config_hash,
        "verified": sorted(k for k, ok in results.items() if ok),
        "results": results,
    }
    save_capability_cache(cache, cache_path)
    return results
