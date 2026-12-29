"""Update an AI CLI with the package manager that owns its executable."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

from orchestrator import ai_providers

BREW_PACKAGES = {
    "opencode": ("opencode", False), "claude": ("claude-code", True),
    "codex": ("codex", True), "gemini": ("gemini-cli", False),
    "ollama": ("ollama", False), "copilot": ("copilot-cli", True),
}
NPM_PACKAGES = {
    "opencode": "opencode-ai", "claude": "@anthropic-ai/claude-code",
    "codex": "@openai/codex", "gemini": "@google/gemini-cli",
    "copilot": "@github/copilot", "kilo": "@kilocode/cli",
}
NATIVE_UPDATERS = {"opencode": "upgrade", "claude": "update", "agy": "update", "pool": "update", "hermes": "update", "copilot": "update"}


def version_error(message: str) -> bool:
    """Only update for an explicit client-version requirement, not a hosted model version."""
    return bool(re.search(
        r"(?:(?:OpenCode|Claude(?: Code)?|Codex|Gemini(?: CLI)?|Ollama|Pool(?:side)?|Antigravity|agy|Hermes|Copilot)\s+[\d.]+\s+or newer is required|"
        r"(?:upgrade|update)\s+(?:your |the )?(?:CLI|client|tool|OpenCode|Claude|Codex|Gemini|Ollama|pool|agy|hermes)\b[^\n]{0,120}(?:version|newer)|"
        r"(?:CLI|client|tool)\s+version\s+(?:is\s+)?(?:too old|outdated|unsupported))",
        message, re.IGNORECASE,
    ))


def update_command(cli: str, executable: str) -> list[str] | None:
    path = Path(executable)
    parts = path.parts
    if "Cellar" in parts or "Caskroom" in parts:
        package = BREW_PACKAGES.get(cli)
        if package:
            return ["brew", "upgrade", *(["--cask"] if package[1] else []), package[0]]
        return None
    if "node_modules" in parts:
        package = NPM_PACKAGES.get(cli)
        return ["npm", "update", "-g", package] if package else None
    if cli == "codex" and ".local" in parts and "codex" in parts:
        return ["bash", "-o", "pipefail", "-c", "curl -fsSL https://chatgpt.com/codex/install.sh | sh"]
    if ".app" in executable or cli not in NATIVE_UPDATERS:
        return None
    command = [executable, NATIVE_UPDATERS[cli]]
    if cli == "hermes":
        command.append("--yes")
    return command


def update_tool(cli: str) -> tuple[bool, str]:
    path = shutil.which(cli, path=ai_providers.tool_path())
    if not path:
        return False, f"{cli} was not found on this computer."
    command = update_command(cli, os.path.realpath(path))
    if not command:
        if cli == "ollama" and ".app" in os.path.realpath(path):
            return False, "Ollama's app downloads updates automatically. Restart Ollama to apply its update."
        return False, f"Update {cli} using the installer or package manager that installed it."
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                timeout=180, check=False, env={**os.environ, "PATH": ai_providers.tool_path()})
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"Could not update {cli}: {exc}"
    if result.returncode:
        return False, f"Could not update {cli}: {(result.stderr or result.stdout or 'update failed').strip()[-500:]}"
    return True, f"Updated {cli}."
