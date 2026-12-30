"""Helper programs one feature needs, and installing one after the owner has confirmed.

The live preview, seen from another device, runs through a tunnel of its own, and that is `cloudflared`. A computer without
it should be told so before anything fails, with the one thing to do about it. Installing is limited to the programs listed
here, each with a fixed command (never text from the browser), so the page can offer it without being able to run anything else.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import threading
from typing import Any

from orchestrator import ai_providers

TOOLS: dict[str, dict[str, str]] = {
    "cloudflared": {
        "name": "cloudflared",
        "brew": "cloudflared",
        "why": "It gives the live preview a private link of its own, so another device can open it.",
    },
}
INSTALL_TIMEOUT = 600
HOMEBREW = "https://brew.sh"

_LOCK = threading.Lock()
_INSTALLING: set[str] = set()


def find(tool: str) -> str | None:
    """Where `tool` is on this computer, looking in the folders installers use as well as the PATH a service starts with."""
    return shutil.which(tool, path=ai_providers.tool_path())


def need(tool: str) -> dict[str, Any]:
    """What the page needs to ask for `tool`: whether it is here, whether it can be installed, and the exact command."""
    spec = TOOLS[tool]
    brew = find("brew")
    return {"tool": tool, "name": spec["name"], "why": spec["why"], "installed": bool(find(tool)),
            "can_install": bool(brew), "command": f"brew install {spec['brew']}", "homebrew": HOMEBREW}


def install(tool: str) -> dict[str, str]:
    """Install `tool` with Homebrew. The caller has the owner's confirmation; this runs only the fixed command."""
    spec = TOOLS.get(tool)
    if spec is None:
        raise ValueError("Orchestrator doesn't install that.")
    if find(tool):
        return {"tool": tool, "detail": f"{spec['name']} is already installed."}
    brew = find("brew")
    if not brew:
        raise RuntimeError(f"Homebrew isn't installed on this computer, and it installs {spec['name']}. Install it from {HOMEBREW}, then try again.")
    with _LOCK:
        if tool in _INSTALLING:
            raise RuntimeError(f"{spec['name']} is already being installed.")
        _INSTALLING.add(tool)
    try:
        env = {**os.environ, "NONINTERACTIVE": "1", "PATH": ai_providers.tool_path()}
        try:
            done = subprocess.run([brew, "install", spec["brew"]], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                  timeout=INSTALL_TIMEOUT, check=False, env=env)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"Installing {spec['name']} took too long. Run `brew install {spec['brew']}` in a terminal to see why.") from exc
        except OSError as exc:
            raise RuntimeError(f"Couldn't start Homebrew: {exc}") from exc
        if done.returncode != 0:
            detail = (done.stderr or done.stdout or "Homebrew exited without details.").strip()[-1200:]
            raise RuntimeError(f"Couldn't install {spec['name']}. {detail}")
        if not find(tool):
            raise RuntimeError(f"Homebrew finished, but {spec['name']} still isn't on this computer's path. Restart Orchestrator and try again.")
    finally:
        with _LOCK:
            _INSTALLING.discard(tool)
    return {"tool": tool, "detail": f"{spec['name']} installed."}
