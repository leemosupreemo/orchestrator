#!/usr/bin/env python3
"""Lightweight, deterministic capability probes for model+runtime combinations, cached per machine."""
from __future__ import annotations

import json
import platform
import tempfile
from pathlib import Path
from typing import Any, Callable

DEFAULT_CACHE_PATH = Path.home() / ".orchestrator" / "capability_checks.json"

CAPABILITY_PROBES: dict[str, dict[str, str]] = {
    "structured_output": {
        "prompt": 'Reply with ONLY valid JSON: {"ok": true, "status": "approved"}',
    },
    "repo_read": {
        "prompt": "Read the file probe.txt in the current directory and reply with its exact contents.",
    },
    "file_edit": {
        "prompt": "Edit probe.txt in the current directory so its contents are exactly: verified",
    },
    "shell": {
        "prompt": "Run `echo probe_ok` in the shell and reply with the output.",
    },
}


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
                              machine: str | None = None) -> frozenset[str]:
    cache = load_capability_cache(cache_path)
    entry = cache.get(_cache_key(model_id, runtime, machine)) or {}
    verified = entry.get("verified") or []
    return frozenset(str(c) for c in verified)


def verify_model_capabilities(
    model_id: str,
    runtime: str,
    runner: Callable[[str, str, Path], str],
    capabilities_to_test: tuple[str, ...] = ("structured_output", "repo_read", "file_edit", "shell"),
    cache_path: Path = DEFAULT_CACHE_PATH,
    machine: str | None = None,
) -> dict[str, bool]:
    """Run deterministic capability probes in an isolated temporary workspace and cache results."""
    results: dict[str, bool] = {}
    with tempfile.TemporaryDirectory(prefix="orch-cap-probe-") as tmp:
        ws = Path(tmp)
        probe_file = ws / "probe.txt"
        probe_file.write_text("probe_secret_42\n", encoding="utf-8")
        for cap in capabilities_to_test:
            probe = CAPABILITY_PROBES.get(cap)
            if not probe:
                continue
            try:
                reply = runner(model_id, probe["prompt"], ws) or ""
                if cap == "structured_output":
                    parsed = json.loads(reply.strip())
                    results[cap] = isinstance(parsed, dict) and parsed.get("ok") is True
                elif cap == "repo_read":
                    results[cap] = "probe_secret_42" in reply
                elif cap == "file_edit":
                    results[cap] = probe_file.read_text(encoding="utf-8").strip() == "verified"
                elif cap == "shell":
                    results[cap] = "probe_ok" in reply
            except Exception:
                results[cap] = False

    cache = load_capability_cache(cache_path)
    cache[_cache_key(model_id, runtime, machine)] = {
        "model_id": model_id,
        "runtime": runtime,
        "verified": sorted(k for k, ok in results.items() if ok),
        "results": results,
    }
    save_capability_cache(cache, cache_path)
    return results
