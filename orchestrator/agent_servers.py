"""Which MCP servers an AI tool may use while it works on a job.

An MCP server acts from inside an agent's call with whatever sign-in it holds: it can send mail, close an issue or change a dashboard,
and the file boundary (permissions.py) doesn't see it. Tools load every server and connected app set up on the computer, so a job
could reach all of them. Here the rule is a list of what may be used, the same for every AI tool:

    SERVERS     they look things up, or work on this computer's files, where the boundary already applies
    and what the person adds for a project: `"agent_mcp_servers": ["sentry"]` in `.orchestrator/config/settings.json`, a file
    agents can't change

Anything else is off for the call; the tool's own settings aren't touched. Each tool is held with its own switch. One without a
switch gets the settings file that lists its servers made unreadable, or isn't started when that isn't possible either.
"""
from __future__ import annotations

import json
import os
import re
import shlex
from pathlib import Path

from orchestrator import mcp_status

SERVERS = ("context7", "exa", "swiftlens", "codebase-memory-mcp", "serena", "openspec", "superpowers", "xcodebuild", "xcodediagnostics", "rea", "rea-agents")
SETTING = "agent_mcp_servers"


def _key(name: str) -> str:
    """People name one server differently (context7-mcp, XcodeBuildMCP, a plugin's `plugin:context7:context7`)."""
    return re.sub(r"[^a-z0-9]", "", name.rsplit(":", 1)[-1].lower()).removeprefix("mcp").removesuffix("mcp")


def chosen(workspace: Path) -> list[str]:
    """The servers the person added for this project. An unreadable setting adds nothing."""
    from orchestrator.permissions import runtimes
    for folder in runtimes(workspace):
        try:
            named = json.loads((folder / "config" / "settings.json").read_text(encoding="utf-8")).get(SETTING)
        except (OSError, ValueError, AttributeError):
            continue
        if isinstance(named, list):
            return [n for n in named if isinstance(n, str) and n.strip()]
    return []


OPENCODE_READ_ONLY_PERMISSIONS = {"edit": "deny", "write": "deny", "bash": "deny", "patch": "deny"}


def hold(command: str, program: str, workspace: Path, *, read_only: bool = False) -> tuple[str, list[Path], str]:
    """`command` limited to the servers it may use, files it must not read for that, and why it can't be limited ("" when it is).
    When `read_only` is True for OpenCode, mutating/shell tools (`edit`, `write`, `bash`, `patch`) are also denied in its own
    permission config so read-only planners and verifiers don't waste minutes on blocked file edits or temp-file bash heredocs."""
    extra = chosen(workspace)
    allowed = {_key(n) for n in (*SERVERS, *extra)}
    try:
        configured = mcp_status.configured(program, Path.home(), workspace)
    except (OSError, ValueError, AttributeError, TypeError) as exc:
        return command, [], f"its MCP servers couldn't be read ({exc})"
    off = sorted(n for n in configured if _key(n) not in allowed)
    if program == "claude":
        names = sorted({*SERVERS, *(f"plugin:{n}:{n}" for n in SERVERS), *extra, *(n for n in configured if n not in off)})
        rule = json.dumps({"allowedMcpServers": [{"serverName": n} for n in names]})
        return command.replace("claude -p", f"claude -p --settings {shlex.quote(rule)}", 1), [], ""
    if program == "codex":  # its connected apps (mail, calendars, GitHub) and plugins bring servers that no setting lists
        flags = ["-c features.apps=false", "-c features.plugins=false", *(f"-c {shlex.quote(f'mcp_servers.{n}.enabled=false')}" for n in off)]
        return command.replace("codex exec", f"codex exec {' '.join(flags)}", 1), [], ""
    if program in ("opencode", "kilo"):
        from orchestrator import free_gateways
        route = free_gateways.for_command(command) if program == "opencode" else ""
        if not off and not read_only and not route:
            return command, [], ""
        env_var = "KILO_CONFIG_CONTENT" if program == "kilo" else "OPENCODE_CONFIG_CONTENT"
        run_verb = "kilo run" if program == "kilo" else "opencode run"
        # Only a whole entry replaces the one in its settings: `enabled` alone is ignored.
        try:
            given = json.loads(os.environ.get(env_var) or "{}")
            if not isinstance(given, dict):
                return command, [], f"{env_var} isn't readable"
            if route:
                free_gateways.configure(given, [route.partition("/")[0]])
                # Session titles and summaries must use the same route, even if the
                # user has configured a paid small model globally.
                given["small_model"] = route
            if off:
                given = {**given, "mcp": {**(given.get("mcp") or {}), **{n: {"type": "local", "command": ["true"], "enabled": False} for n in off}}}
            if read_only:
                existing_perm = given.get("permission")
                merged_perm = {**(existing_perm if isinstance(existing_perm, dict) else {}), **OPENCODE_READ_ONLY_PERMISSIONS}
                given = {**given, "permission": merged_perm}
        except (ValueError, AttributeError, TypeError):
            return command, [], f"{env_var} isn't readable"
        return command.replace(run_verb, f"env {env_var}={shlex.quote(json.dumps(given))} {run_verb}", 1), [], ""
    if program == "copilot":
        flags = ["--disable-builtin-mcps", *(f"--disable-mcp-server {shlex.quote(n)}" for n in off)]
        return re.sub(r"\bcopilot(?= |$)", lambda m: f"copilot {' '.join(flags)}", command, count=1), [], ""
    if program == "agy":  # no switch for one call
        return command, [Path.home() / ".gemini" / "config" / "mcp_config.json"] if off else [], ""
    if program == "gemini":
        names = ",".join([*("context7", "exa", "swiftlens"), *extra])
        return re.sub(r"--allowed-mcp-server-names \S+", lambda m: f"--allowed-mcp-server-names {shlex.quote(names)}", command), [], ""
    if off:
        return command, [], f"it has no way to leave out {', '.join(off[:3])} for one call"
    return command, [], ""
