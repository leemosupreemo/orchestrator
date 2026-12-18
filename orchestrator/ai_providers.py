"""How to get an AI working with Orchestrator: each provider, what it costs, and how to install and sign in.

This is the one list of providers: the setup checklist's tool and API-key lists and the AI tools page (each service with its API key) come from it.

Facts here change (prices, free tiers, install commands), so they live in one place and say when they were last
checked. The web page shows them with what's already installed and signed in on this computer, free options first.
"""
from __future__ import annotations

import os
import subprocess
import threading
from pathlib import Path
from typing import Callable

CHECKED = "October 2026"
COST_ORDER = {"free": 0, "free-limited": 1, "subscription": 2, "pay-per-use": 3}
COST_LABELS = {"free": "Free", "free-limited": "Free, with limits", "subscription": "Subscription or pay as you go",
               "pay-per-use": "Pay as you go"}

PROVIDERS: list[dict[str, str]] = [
    {"id": "opencode", "name": "OpenCode", "cli": "opencode", "cost": "free",
     "what": "Free built-in models, no account or card needed. The easiest way to try Orchestrator.",
     "install": "curl -fsSL https://opencode.ai/install | bash", "install_alt": "brew install opencode",
     "sign_in": "Nothing to sign in to for the free models. Turn on \"Free models only\" when you start a job.",
     "link": "https://opencode.ai/docs"},
    {"id": "ollama", "name": "Ollama", "cli": "ollama", "cost": "free",
     "what": "Runs open models on this computer: free and private, but it needs a well-equipped Mac (16 GB of memory or more for coding models).",
     "install": "brew install ollama", "install_alt": "", "install_note": "Or download the app from ollama.com/download.",
     "sign_in": "Download a model with `ollama pull <model>`; ollama.com/library lists them.",
     "link": "https://ollama.com/download", "key": "ollama_api_key", "env": "OLLAMA_API_KEY", "key_label": "Ollama Cloud"},
    {"id": "agy", "name": "Antigravity CLI (Google)", "cli": "agy", "cost": "free-limited",
     "what": "Sign in with a Google account. The free allowance is small (about 20 agent requests a day); paid Google plans raise it. It replaced Gemini CLI's free tier.",
     "install": "curl -fsSL https://antigravity.google/cli/install.sh | bash", "install_alt": "",
     "sign_in": "Run `agy` once and sign in with Google.", "link": "https://antigravity.google"},
    {"id": "claude", "name": "Claude Code (Anthropic)", "cli": "claude", "cost": "subscription",
     "what": "Included with a Claude Pro or Max plan, or pay as you go with an Anthropic API key.",
     "install": "curl -fsSL https://claude.ai/install.sh | bash", "install_alt": "",
     "sign_in": "Run `claude` once and sign in, or add an Anthropic API key below.",
     "link": "https://docs.claude.com/en/docs/claude-code/overview", "key": "anthropic_api_key", "env": "ANTHROPIC_API_KEY",
     "key_label": "Claude"},
    {"id": "codex", "name": "Codex (OpenAI)", "cli": "codex", "cost": "subscription",
     "what": "Included with ChatGPT Plus, Pro and Business plans, or pay as you go with an OpenAI API key.",
     "install": "npm install -g @openai/codex@latest", "install_alt": "brew install --cask codex",
     "sign_in": "Run `codex` once and sign in with ChatGPT, or add an OpenAI API key below.",
     "link": "https://developers.openai.com/codex/cli", "key": "openai_api_key", "env": "OPENAI_API_KEY",
     "key_label": "Codex / OpenAI"},
    {"id": "gemini", "name": "Gemini CLI (Google)", "cli": "gemini", "cost": "pay-per-use",
     "deprecated": True, "replacement": "agy",
     "deprecation": "Personal Google-account access to Gemini CLI was retired on June 18, 2026. Use Antigravity CLI instead. Paid Gemini API keys and Gemini Code Assist Standard or Enterprise access remain supported.",
     "migration_link": "https://developers.googleblog.com/an-important-update-transitioning-gemini-cli-to-antigravity-cli/",
     "what": "Needs a Gemini API key now that free Google-account access has ended. For free Google access, use the Antigravity CLI.",
     "install": "npm install -g @google/gemini-cli", "install_alt": "",
     "sign_in": "Google sign-in no longer works for Gemini CLI. Add a Gemini API key below, or use the Antigravity CLI.",
     "key_only": True, "link": "https://github.com/google-gemini/gemini-cli",
     "key": "gemini_api_key", "env": "GEMINI_API_KEY", "key_label": "Antigravity / Gemini"},
    {"id": "pool", "name": "Poolside", "cli": "pool", "cost": "free",
     "what": "Poolside's coding agent and ACP runtime. Free developer access to Poolside-hosted models, with the option to bring your own endpoint (an OpenRouter key, an OpenAI-compatible gateway, or a local model server).",
     "install": "curl -fsSL https://downloads.poolside.ai/pool/install.sh | sh",
     "sign_in": "Run `pool login` once in a terminal and follow the prompts (Poolside Platform, a deployment, OpenRouter, or an OpenAI-compatible endpoint).",
     "link": "https://poolside.ai"},
    {"id": "muse", "name": "Muse Code (Meta)", "cli": "muse", "cost": "pay-per-use",
     "what": "Meta's terminal coding agent powered by Muse Spark models. Requires a Meta Model API key.",
     "install": "curl -fsSL https://dev.meta.ai/install.sh | bash", "install_alt": "",
     "sign_in": "Generate an API key at dev.meta.ai and add it below, or run `muse` once in a terminal.",
     "link": "https://dev.meta.ai",
     "key": "meta_api_key", "env": "MODEL_API_KEY", "key_label": "Meta / Muse"},
]

CLIS = [p["cli"] for p in PROVIDERS]

# Each tool's own sign-in, run in Orchestrator's terminal by Connect (scripts/ai_connect.py): it opens the browser to approve.
# OpenCode needs none (free models, see ai_setup.py); Ollama runs local models; Gemini CLI takes only an API key.
SIGN_IN_COMMANDS: dict[str, list[str]] = {"claude": ["auth", "login"], "codex": ["login", "--device-auth"], "pool": ["login"], "agy": []}
# What to do in a tool's sign-in, when it asks something before the browser opens.
SIGN_IN_HINTS = {
    "codex": "Open the sign-in link in your browser and enter the approval code shown below.",
    "pool": "It asks how to use Poolside: \"Use Poolside Platform for free\" is already chosen, so press Continue (or Enter), then sign in in your browser and paste the API key.",
    "agy": "It asks how to sign in: \"Google OAuth\" is already chosen, so press Continue, then open the link and paste the code.",
}
# What an install command needs on the computer, by its first word, and how to say it when it's missing.
INSTALLER_NEEDS = {"curl": ["curl", "bash"], "npm": ["npm"], "brew": ["brew"]}
MISSING_NEEDS = {"npm": "Node.js (download the LTS version from nodejs.org)", "brew": "Homebrew (brew.sh)",
                 "curl": "curl and bash, which every Mac has"}

# Where the installers put their tools: OpenCode's in ~/.opencode/bin, Claude's, Poolside's and Antigravity's in ~/.local/bin,
# Homebrew's in /opt/homebrew/bin or /usr/local/bin. A server started from the Dock or launchd has none of these on its PATH,
# and an installer's edit to the shell profile only reaches new terminals, so tools are looked for (and run) with them added.
TOOL_DIRS = [Path(".opencode/bin"), Path(".local/bin"), Path("/opt/homebrew/bin"), Path("/usr/local/bin"), Path("/usr/local/share/dotnet"), Path(".dotnet")]


def tool_path(base: str | None = None) -> str:
    """`base` (this process's PATH by default) with the installers' folders added after it. ORCHESTRATOR_TOOL_DIRS replaces
    those folders: `orchestrator sandbox` uses it so only tools installed inside the sandbox count."""
    parts = [p for p in (os.environ.get("PATH", "") if base is None else base).split(os.pathsep) if p]
    override = os.environ.get("ORCHESTRATOR_TOOL_DIRS")
    dirs = [d for d in override.split(os.pathsep) if d] if override is not None else [str(d if d.is_absolute() else Path.home() / d) for d in TOOL_DIRS]
    return os.pathsep.join(parts + [d for d in dirs if d not in parts])
API_KEYS = [(p["key"], p["key_label"], p["env"]) for p in PROVIDERS if p.get("key")] + [
    ("openrouter_api_key", "OpenRouter", "OPENROUTER_API_KEY"),
    ("groq_api_key", "Groq", "GROQ_API_KEY"),
]  # (setting, label, environment variable)

# Providers the orchestrator runs with an explicit flag that auto-accepts all tool / permission requests
# ("yolo"), so they never stall mid-job waiting for a human to approve a tool call:
#   gemini -> --yolo, agy -> --dangerously-skip-permissions, pool -> --unsafe-auto-allow, opencode -> --auto
# (see orchestrator/scripts/llm.py get_llm_command for the flags). The flag only decides whether the tool stops to ask. What it
# may change is decided by orchestrator/permissions.py, the same for every provider and whatever this is set to.
# Providers not listed here don't need one (claude -p, codex exec, ollama) or aren't used in headless runs (copilot). This is surfaced on the AI tools page so a user can pick
# a yolo provider for fully-unattended jobs.
YOLO_FLAGS = {"agy": "--dangerously-skip-permissions", "gemini": "--yolo", "pool": "--unsafe-auto-allow", "opencode": "--auto", "muse": "--yolo"}
AUTO_APPROVE_CLIS = set(YOLO_FLAGS)


def yolo_on(settings: dict, cli: str) -> bool:
    """Whether `cli` runs with its auto-approve flag: on unless the owner turned it off (settings["cli_yolo"][cli])."""
    choice = (settings.get("cli_yolo") or {}).get(cli) if isinstance(settings.get("cli_yolo"), dict) else None
    return cli in YOLO_FLAGS and choice is not False


def without_yolo(command: str, cli: str) -> str:
    """`command` with `cli`'s auto-approve flag taken out; tools stop and ask before changing files."""
    flag = YOLO_FLAGS.get(cli)
    return " ".join(part for part in command.split(" ") if part != flag) if flag else command

# Optional helpers for the AI tools themselves (docs/recommended-mcp-plugins.md has the detail; a test keeps them in step).
PLUGINS: list[dict[str, str]] = [
    {"name": "GitHub MCP or GitHub plugin", "why": "Issues, pull requests, reviews and checks with full context."},
    {"name": "XcodeBuildMCP or build-ios-apps plugin", "why": "Build, run and screenshot iOS Simulator apps."},
    {"name": "Sentry MCP or Sentry plugin", "why": "Read crashes and errors while debugging."},
    {"name": "Playwright MCP", "why": "Drive and inspect web apps in a browser."},
    {"name": "Unity MCP", "why": "Read the console, run tests and inspect scenes in a Unity Editor."},
]

_INSTALL_LOCK = threading.Lock()
_INSTALLING: set[str] = set()


def with_status(installed: Callable[[str], bool], ready: Callable[[str], bool], saved_keys: set[str],
                settings: dict | None = None) -> dict:
    """The providers, free first, each with `installed`, `ready` (signed in, or an API key saved) and its YOLO switch,
    and the plugins."""
    out = []
    for provider in sorted(PROVIDERS, key=lambda p: COST_ORDER[p["cost"]]):
        has_cli = installed(provider["cli"])
        key_saved = provider.get("key") in saved_keys
        out.append({**provider, "cost_label": COST_LABELS[provider["cost"]], "installed": has_cli,
                    "ready": (has_cli and ready(provider["cli"])) or key_saved, "key_saved": key_saved,
                    "auto_approve": yolo_on(settings or {}, provider["cli"]),
                    "can_connect": provider["id"] in SIGN_IN_COMMANDS,  # Connect installs it and runs its sign-in
                    "yolo_supported": provider["cli"] in YOLO_FLAGS})
    return {"providers": out, "any_ready": any(p["ready"] for p in out), "plugins": PLUGINS, "checked": CHECKED}


def install_provider(provider_id: str) -> dict[str, str]:
    """Run the fixed, provider-owned installer after the UI has asked the owner to confirm."""
    provider = next((item for item in PROVIDERS if item["id"] == provider_id), None)
    if provider is None:
        raise ValueError("Unknown AI provider")
    command = provider.get("install", "").strip()
    if not command:
        raise ValueError("This AI tool does not have an automatic installer")
    with _INSTALL_LOCK:
        if provider_id in _INSTALLING:
            raise RuntimeError(f"{provider['name']} is already being installed")
        _INSTALLING.add(provider_id)
    try:
        try:
            result = subprocess.run(["bash", "-lc", command], stdin=subprocess.DEVNULL, capture_output=True,
                                    text=True, timeout=360, check=False)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"Installing {provider['name']} took too long. Check its official instructions and try again.") from exc
        except OSError as exc:
            raise RuntimeError(f"Couldn't start the installer for {provider['name']}: {exc}") from exc
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "Installer exited without details.").strip()[-1200:]
            raise RuntimeError(f"Couldn't install {provider['name']}. {detail}")
    finally:
        with _INSTALL_LOCK:
            _INSTALLING.discard(provider_id)
    return {"provider": provider["name"], "detail": "Installed. Finish sign-in if this tool requires it."}
