#!/usr/bin/env python3
from __future__ import annotations

import codecs
import functools
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections import Counter
from pathlib import Path
from typing import Any, Callable

from common import CONFIG_DIR, JOBS_DIR, INBOX_DIR, LOGS_DIR, ROOT, append_log, ProgressIndicator, colorize_diff_line, LoopTroubleDetector, UPSTREAM_REPEATED, emit_progress
from model_registry import abilities, get_model, ModelTier, get_all_models, get_free_models, preferred_cli, summarize_cli_error, model_usable, model_substitute, runnable_here, model_context_budget_chars
from model_router import get_prioritized_models, job_free_only, ModelRole, ROLE_REQUIREMENTS
from orchestrator import capability_checks, usage_limits, ai_tool_updates
from orchestrator.model_attempts import AttemptAudit

OPENCODE_VERSION_ERROR = re.compile(r"OpenCode\s+[\d.]+\s+or newer is required", re.IGNORECASE)


def upgrade_opencode() -> bool:
    """Ask the installed OpenCode CLI to upgrade itself once."""
    ok, message = ai_tool_updates.update_tool("opencode")
    print(message, flush=True)
    return ok


def model_cli(model: str) -> str:
    """Identify the CLI that actually runs the model, including Gemini's configured provider."""
    if model.startswith("opencode/") or model == "opencode":
        return "opencode"
    if model == "deepseek" or model.startswith("ollama/"):
        return "ollama"
    meta = get_model(model)
    if meta and meta.family == "opencode":
        return "opencode"
    if meta and meta.family == "gemini":
        return preferred_cli("gemini")
    if meta and (meta.family in ("ollama", "qwen") or "ollama" in meta.required_clis):
        return "ollama"
    if model.startswith(("gpt-5", "gpt-6")) or model == "codex":
        return "codex"
    if model.startswith("claude"):
        return "claude"
    if model.startswith("muse"):
        return "muse"
    if model.startswith(("kilo/", "kilo-auto/")) or model == "kilo":
        return "kilo"
    if meta and meta.family in ("hermes", "muse", "kilo"):
        return meta.family
    return "copilot" if model == "copilot" else ""

class LLMTimeoutError(RuntimeError):
    """Raised when an LLM call exceeds its timeout."""
    def __init__(self, model: str, timeout: int, duration: float, input_chars: int, output_chars: int, last_milestone: str):
        self.model = model
        self.timeout = timeout
        self.duration = duration
        self.input_chars = input_chars
        self.output_chars = output_chars
        self.last_milestone = last_milestone
        super().__init__(f"{model} timed out after {timeout}s")


class LLMRabbitHoleError(RuntimeError):
    """Raised when an LLM subprocess is stopped early due to a detected rabbit-hole loop."""
    def __init__(self, model: str, reason: str, duration: float, input_chars: int, output_chars: int, last_milestone: str,
                 attempted: list[str] | None = None):
        self.model = model
        self.reason = reason
        self.duration = duration
        self.input_chars = input_chars
        self.output_chars = output_chars
        self.last_milestone = last_milestone
        self.attempted = list(attempted or [])   # the operations it kept repeating: the next attempt must not
        super().__init__(f"{model} stopped in rabbit hole: {reason}")

    @property
    def failed_approach(self) -> str:
        """The reason recorded in the handoff: why it stopped and what it was repeating."""
        said = f"rabbit hole: {self.reason}"
        if self.attempted:
            said += "; kept repeating: " + ", ".join(self.attempted[-3:])
        return said[:300]

# For backward compatibility with scripts that still expect these
all_m = get_all_models()
SUPPORTED_MODELS = {m.id for m in all_m}
for m in all_m:
    SUPPORTED_MODELS.update(m.aliases)

DEFAULT_FALLBACKS = get_prioritized_models()

# Replies this process couldn't read, by model and role. Each costs a whole second call, so a model that
# keeps doing it is asked last, until it answers cleanly.
UNUSABLE_REPLY_LIMIT = 2
_unusable_replies: Counter = Counter()

def extract_json_object(text: str) -> dict:
    """The JSON object a model replied with. A reply holding only a list, a string or a number is unreadable, like broken JSON."""
    parsed = json.loads(extract_json_block(text), strict=False)
    if not isinstance(parsed, dict):
        raise json.JSONDecodeError("The reply is not a JSON object", str(text)[:200], 0)
    return parsed


def extract_json_block(text: str) -> str:
    # Strip ANSI escape sequences (CSI, OSC, cursor controls) so they do not break JSON decoding
    text = re.sub(r'\x1b(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])|\^\[\[?[A-Za-z0-9_~]*', '', text).strip()

    def _extract_balanced_span(s: str, opener: str, closer: str) -> tuple[str | None, int, int]:
        start = s.find(opener)
        if start == -1:
            return None, -1, -1
        stack = 0
        in_string = False
        escape = False
        for i in range(start, len(s)):
            c = s[i]
            if c == '"' and not escape:
                in_string = not in_string
            elif not in_string:
                if c == opener:
                    stack += 1
                elif c == closer:
                    stack -= 1
                    if stack == 0:
                        return s[start:i+1].strip(), start, i + 1
            if c == '\\' and not escape:
                escape = True
            else:
                escape = False
        return None, -1, -1

    def _strip_comments(value: str) -> str:
        # A URL or source-code comment inside a JSON string is literal content.
        value = re.sub(r'"(?:\\.|[^"\\])*"|//[^\n]*',
                       lambda match: "" if match.group().startswith("//") else match.group(), value)
        return re.sub(r'("(?:\\.|[^"\\])*")|,(?=\s*[}\]])', lambda match: match.group(1) or "", value).strip()

    # 1. Try markdown fences (all blocks)
    fenced_blocks = re.findall(r"```(?:json)?\s*(.*?)```", text, re.S)
    if fenced_blocks:
        # Prioritize any fenced block that parses as a JSON dict
        for b in fenced_blocks:
            b_clean = _strip_comments(b.strip())
            try:
                parsed = json.loads(b_clean)
                if isinstance(parsed, dict):
                    return b_clean
            except Exception:
                pass
        # Next, try any fenced block that parses as valid JSON (e.g. list)
        for b in fenced_blocks:
            b_clean = _strip_comments(b.strip())
            try:
                json.loads(b_clean)
                return b_clean
            except Exception:
                pass
        text = fenced_blocks[0].strip()
    else:
        # 2. Stack-based extraction:
        dict_cand, dict_start, dict_end = _extract_balanced_span(text, '{', '}')
        list_cand, list_start, list_end = _extract_balanced_span(text, '[', ']')

        dict_valid = False
        dict_clean = ""
        if dict_cand:
            dict_clean = _strip_comments(dict_cand)
            try:
                if isinstance(json.loads(dict_clean), dict):
                    dict_valid = True
            except Exception:
                pass

        list_valid = False
        list_clean = ""
        if list_cand:
            list_clean = _strip_comments(list_cand)
            try:
                json.loads(list_clean)
                list_valid = True
            except Exception:
                pass

        # If list_cand encloses dict_cand and is valid JSON, the top-level structure is the list!
        if list_valid and dict_valid and list_start <= dict_start and list_end >= dict_end:
            return list_clean

        # If dict_valid is true (e.g. dict after list, or no valid list), prioritize the dict
        if dict_valid:
            return dict_clean

        # If only list_valid is true
        if list_valid:
            return list_clean

        if dict_cand:
            text = dict_cand
        elif list_cand:
            text = list_cand

    # 3. Strip single-line comments (// ...) which some models (like deepseek) hallucinate into JSON
    text = _strip_comments(text)
    return text.strip()


_OPENCODE_LOG_DIR = Path.home() / ".local" / "share" / "opencode" / "log"
_OPENCODE_STREAM_ERROR_RE = re.compile(
    r'timestamp=(?P<ts>\S+)\s+level=ERROR\b.*?providerID=(?P<provider>\S+)\s+modelID=(?P<model>\S+).*?error\.error="(?P<err>[^"]+)"'
)
_OPENCODE_FATAL_ERROR_RE = re.compile(
    r"free usage limit reached|free-limit|usage limit reached|quota exceeded|insufficient credits"
    r"|rate limit exceeded|free-models-per-day|temporarily rate-limited upstream"
    r"|content safety screening is temporarily unavailable|requires more credits",
    re.I,
)


def _first_output_limit(idle_limit: int, model: str) -> int:
    """Cap silent zero-output wait before failover so hung models don't burn a 15-40m timeout."""
    override = os.environ.get("ORCHESTRATOR_FIRST_OUTPUT_TIMEOUT", "").strip()
    if override.isdigit() and int(override) > 0:
        return min(idle_limit, int(override))
    cap = 240 if str(model or "").startswith("ollama/") else 180
    return min(idle_limit, cap)


def _opencode_log_offsets(log_dir: Path | None = None) -> dict[Path, int]:
    """Snapshot byte offsets of OpenCode's newest log files before launching a call."""
    target = log_dir or _OPENCODE_LOG_DIR
    if not target.is_dir():
        return {}
    try:
        files = sorted(target.glob("*.log"), key=lambda p: p.stat().st_mtime, reverse=True)[:3]
        return {p: p.stat().st_size for p in files}
    except OSError:
        return {}


def _find_opencode_fatal_log_error(
    model: str,
    offsets: dict[Path, int],
    *,
    since_wall: float,
    log_dir: Path | None = None,
) -> str | None:
    """Detect fatal OpenCode stream errors (e.g. Free usage limit reached) logged silently without exiting."""
    target = log_dir or _OPENCODE_LOG_DIR
    if not target.is_dir():
        return None
    short_id = model.split("/", 1)[-1]
    provider = model.split("/", 1)[0] if "/" in model else "opencode"
    try:
        files = sorted(target.glob("*.log"), key=lambda p: p.stat().st_mtime, reverse=True)[:3]
    except OSError:
        return None
    for path in files:
        try:
            size = path.stat().st_size
        except OSError:
            continue
        start = offsets.get(path, 0)
        if size <= start:
            continue
        try:
            with path.open("rb") as fh:
                fh.seek(max(start, size - 65536))
                chunk = fh.read().decode("utf-8", errors="replace")
        except OSError:
            continue
        offsets[path] = size
        for line in chunk.splitlines():
            m = _OPENCODE_STREAM_ERROR_RE.search(line)
            if not m or not _OPENCODE_FATAL_ERROR_RE.search(m.group("err")):
                continue
            if m.group("model") != short_id or (provider and m.group("provider") != provider):
                continue
            try:
                from datetime import datetime
                ts = datetime.fromisoformat(m.group("ts").replace("Z", "+00:00")).timestamp()
                if ts < since_wall - 1.0:
                    continue
            except ValueError:
                continue
            return m.group("err")
    return None


def is_quota_error(error_msg: str) -> bool:
    keywords = [
        "usage limit", "quota", "rate limit", "credits", 
        "may not exist", "access to it", "not have access",
        "model not found", "unauthorized", "overloaded",
        "not logged in", "please run /login",
        "invalid api key", "fix external api key", "api key",
        "anthropic_api_key", "connectors are disabled",
        "auth source is set", "authentication", "forbidden",
        "bad credentials", "auth error"
    ]
    return any(x in error_msg.lower() for x in keywords)


def is_unusable_model_error(error_msg: str) -> tuple[bool, bool]:
    """Return `(is_unusable, is_key_rejected)` for persistent auth/provider/missing-model failures (not transient rate limits)."""
    target = summarize_cli_error(error_msg) if "\n" in error_msg else error_msg
    low = target.lower()
    norm = low.replace("-", " ").replace("_", " ")
    key_markers = (
        "invalid api key", "fix external api key", "api key rejected", "missing api key", "unauthorized",
        "bad credentials", "auth error", "authentication failed", "failed to authenticate", "not logged in", "please run /login",
        "auth source is set", "not signed in", "oauth access token has expired", "token has expired", "re authenticate",
    )
    has_forbidden = "forbidden" in norm and not re.search(r"\braise\b|\bvalueerror\b", norm)
    if has_forbidden or any(m in norm for m in key_markers) or re.search(r"\b(?:401|403)\b", low):
        return True, True
    unavailable_markers = (
        "model not found", "unknown model", "may not exist", "does not exist",
        "not have access", "access to it", "not supported", "not available", "providermodelnotfounderror",
        "is deactivated", "model_deactivated", "deactivated",
    )
    if any(m in norm for m in unavailable_markers) or "model_not_found" in low:
        return True, False
    return False, False


def _provider_of(model_id: str) -> str:
    try:
        from orchestrator.project_chat import provider_of
        return provider_of(model_id)
    except Exception:
        return ""


def silent_refusal(returncode: int, stdout: str, stderr: str) -> str:
    """The provider's refusal ("Error: Invalid API-key provided") from a CLI that printed it and still exited 0, or "".
    Only when no answer came with it, and only a refusal (a key, a missing model), never tool noise: the call is then a failure
    like any other, so a rejected key is recognised and the next model is tried."""
    if returncode != 0:
        return ""
    lines = [l.strip() for l in (stdout if stdout.strip() else stderr).splitlines() if l.strip()]
    if stdout.strip() and not (len(lines) == 1 and stdout.strip() == lines[0]):
        return ""
    return next((l for l in lines if l.lower().startswith("error:") and any(is_unusable_model_error(l))), "")


SIGN_IN_RETRY_AFTER = 4.0  # an expired token is often renewed by the tool's next call, so the model is asked once more


def is_expired_sign_in(error_msg: str) -> bool:
    """True when the sign-in's token ran out, which may mend itself, unlike a rejected key."""
    target = summarize_cli_error(error_msg) if "\n" in error_msg else error_msg
    norm = target.lower().replace("-", " ").replace("_", " ")
    return any(m in norm for m in ("token has expired", "oauth session expired"))


HANDOFF = ("\n\n### HANDOFF ###\nAnother model ({model}) was doing this task and stopped partway because it ran out of its usage "
           "limit. Anything it changed is already in the files. Start by reading `git status` and `git diff`, keep what is right, "
           "and finish the task from where it stopped rather than starting over.\n")


def _find_job_file(job_id: str | None, cwd: Path | str | None = None) -> Path | None:
    """Locate the authoritative job JSON using configured runtime dirs first, then cwd."""
    if not job_id:
        return None
    candidates = [JOBS_DIR / f"{job_id}.json", INBOX_DIR / f"{job_id}.json"]
    if cwd:
        candidates.append(Path(cwd) / ".orchestrator" / "jobs" / f"{job_id}.json")
    for p in candidates:
        try:
            if p.exists():
                return p
        except OSError:
            continue
    return None


_FILE_PATH_RE = re.compile(r"\b([A-Za-z0-9_.\-/]+/[A-Za-z0-9_.\-]+\.(?:py|swift|js|ts|tsx|jsx|json|md|yml|yaml|sql|sh))\b")


def _workspace_identity(cwd: Path | str | None) -> tuple[str, str]:
    """Return (resolved_workspace_path, short_git_rev) for checkpoint scoping and invalidation."""
    if not cwd:
        return "", ""
    try:
        ws = str(Path(cwd).resolve())
    except OSError:
        ws = str(cwd)
    rev = ""
    try:
        res = subprocess.run(["git", "-C", ws, "rev-parse", "--short", "HEAD"], capture_output=True, text=True, timeout=2)
        if res.returncode == 0:
            rev = (res.stdout or "").strip()
    except Exception:
        rev = ""
    return ws, rev


def _dirty_workspace_files(cwd: Path | str | None) -> set[str]:
    if not cwd:
        return set()
    try:
        res = subprocess.run(["git", "-C", str(cwd), "status", "--porcelain"], capture_output=True, text=True, timeout=2)
        if res.returncode != 0:
            return set()
        return {ln[3:].strip().strip('"') for ln in (res.stdout or "").splitlines() if len(ln) > 3}
    except Exception:
        return set()


def _extract_structured_from_output(raw_output: str | None, findings: list[str] | None) -> dict[str, list[str]]:
    """Extract structured files, confirmed findings, decisions, and unresolved questions without an LLM call."""
    files: list[str] = []
    confirmed: list[str] = []
    decisions: list[str] = []
    questions: list[str] = []

    def _add(target: list[str], items: object, limit: int = 8) -> None:
        if isinstance(items, str):
            items = [items]
        if not isinstance(items, list):
            return
        for item in items:
            s = str(item or "").strip()
            if s and s not in target:
                target.append(s[:220])
                if len(target) >= limit:
                    break

    for f in (findings or []):
        s = str(f or "").strip()
        if s:
            _add(confirmed, s, limit=8)
            for m in _FILE_PATH_RE.findall(s):
                _add(files, m, limit=12)

    if raw_output:
        try:
            parsed = json.loads(extract_json_block(raw_output), strict=False)
            if isinstance(parsed, dict):
                _add(confirmed, parsed.get("research_findings") or parsed.get("findings") or parsed.get("root_cause"), limit=8)
                _add(decisions, parsed.get("decisions") or parsed.get("selected_approach"), limit=6)
                _add(questions, parsed.get("unresolved_questions") or parsed.get("open_questions") or parsed.get("clarification_question"), limit=6)
                for t in (parsed.get("tasks") or []):
                    if isinstance(t, dict):
                        _add(files, t.get("likely_files") or [], limit=12)
        except Exception:
            pass

    return {
        "files_inspected": files,
        "confirmed_findings": confirmed,
        "decisions": decisions,
        "unresolved_questions": questions,
    }


def _checkpoint_storage(job_id: str | None, cwd: Path | str | None = None) -> tuple[Path | None, bool]:
    """Return (checkpoint_path, is_job_file). Falls back to a planning draft checkpoint when no job file exists yet."""
    job_path = _find_job_file(job_id, cwd)
    if job_path:
        return job_path, True
    if not job_id:
        return None, False
    safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(job_id))[:120]
    base = Path(cwd) if cwd else ROOT
    for cand in (base, *base.parents, ROOT):
        if (cand / ".orchestrator").is_dir():
            return cand / ".orchestrator" / "state" / "planning_checkpoints" / f"{safe_id}.json", False
    return base / ".orchestrator" / "state" / "planning_checkpoints" / f"{safe_id}.json", False


def consume_planning_checkpoint(job_id: str | None, cwd: Path | str | None = None, *, unlink: bool = True) -> dict | None:
    """Read (and optionally remove) a temporary planning draft checkpoint."""
    cp_path, is_job = _checkpoint_storage(job_id, cwd)
    if not cp_path or is_job or not cp_path.exists():
        return None
    try:
        data = json.loads(cp_path.read_text(encoding="utf-8"))
        cp = data.get("handoff_checkpoint") if isinstance(data, dict) else None
        if unlink:
            cp_path.unlink(missing_ok=True)
        return cp if isinstance(cp, dict) else None
    except Exception:
        return None


def clear_planning_checkpoint(job_id: str | None, cwd: Path | str | None = None) -> None:
    """Remove a temporary planning draft checkpoint after the permanent job file is safely written."""
    cp_path, is_job = _checkpoint_storage(job_id, cwd)
    if cp_path and not is_job:
        try:
            cp_path.unlink(missing_ok=True)
        except Exception:
            pass


def _invalidate_stale_entries(
    entries: list[Any],
    *,
    cur_rev: str,
    dirty_files: set[str],
    workspace_mismatch: bool,
) -> list[Any]:
    """Drop stale checkpoint findings whose workspace, git revision, or referenced files changed."""
    if workspace_mismatch:
        return []
    kept: list[Any] = []
    for item in entries:
        if isinstance(item, dict):
            ev_rev = str(item.get("revision") or "")
            ev_files = {str(f) for f in (item.get("files") or []) if str(f).strip()}
            if ev_rev and cur_rev and ev_rev != cur_rev:
                continue
            if ev_files & dirty_files:
                continue
            kept.append(item)
        elif isinstance(item, str) and item.strip():
            ev_files = {str(f) for f in _FILE_PATH_RE.findall(item) if str(f).strip()}
            if ev_files & dirty_files:
                continue
            kept.append(item)
    return kept


class ToolEventCapture:
    """What a provider's stream says its tools did, keeping an attempt apart from a result.

    A command line ("Running: ...", a shell wrapper line, "$ ...") only says something was attempted. It becomes evidence of
    inspection when the stream then reports that it succeeded (Codex prints ` succeeded in 12ms:` under the command) and the
    command retrieves what is in the files it names (`command_reads.content_reads`). A command that succeeded without doing
    that (`test -f`, `ls`, `stat`, a listing) is discovery: the handoff may show it, grounding never counts it. One that exited
    non-zero, never reported a result, or comes from a provider whose stream has no result lines proves nothing, so it is
    dropped and the uncertainty stays. What a command printed, `error:` lines, MCP start events and the model's own narration
    are never evidence. `reported` is what the handoff may show; `inspected` is the confirmed content reads, the only entries
    grounding accepts, each naming only the files that part of the command read."""

    LIMIT = 8
    _ENDED = re.compile(r"^(?:succeeded|exited\s+\d+|failed|declined|cancell?ed|timed\s+out)\b", re.I)
    _OK = re.compile(r"^succeeded\s+in\s+[\d.]+\s*m?s\b", re.I)
    _EDIT_DONE = re.compile(r"^(?:Updated|Created|Edited|Deleted)\s+\S+\.[A-Za-z0-9]{1,8}\b")
    _MARKERS = ("[progress]", "[task-run]", "[task-attempt]", "[spec]")

    def __init__(self) -> None:
        self.reported: list[str] = []
        self.inspected: list[str] = []
        self._pending: tuple[str, str] | None = None   # (summary, the whole command) of a command awaiting its result
        self._in_output = False

    def _keep(self, target: list[str], text: str) -> None:
        if text not in target and len(target) < self.LIMIT:
            target.append(text)

    def feed(self, chunk: str | None) -> None:
        if not chunk:
            return
        try:
            from orchestrator import command_reads
            from orchestrator.web.run_progress import shell_command, summarize_activity_line
        except ImportError:
            return
        for ln in chunk.splitlines():
            s = ln.strip()
            if not s:
                continue
            if self._pending is not None and self._ENDED.match(s):
                (summary, whole), self._pending, self._in_output = self._pending, None, True
                if self._OK.match(s):
                    self._keep(self.reported, summary)
                    for read in command_reads.content_reads(whole):
                        self._keep(self.inspected, read)
                        self._keep(self.reported, read)
                continue
            summary = summarize_activity_line(ln)
            is_command = bool(summary) and summary.startswith(("Running:", "$ "))
            if self._in_output and not is_command:
                continue  # what a command printed is the file's or the tool's text, not an event
            if is_command:
                whole = shell_command(ln) or re.sub(r"^(?:Running:|\$)\s*", "", s)
                self._pending, self._in_output = (summary, whole), False
            elif summary and not s.lower().startswith(("error:", "mcp:")) and (
                s.startswith(self._MARKERS) or s.startswith(("PASS", "FAIL")) or self._EDIT_DONE.match(s)
            ):
                self._keep(self.reported, summary)


def current_tool_observations(job_id: str | None, cwd: Path | str | None = None) -> list[dict]:
    """Tool-observed evidence recorded for this job (or its planning draft) that still describes the workspace as it is now.

    Only entries a tool event produced count: model conclusions, decisions and the self-reported `files_inspected` list are
    not observations. Entries from another workspace or git revision, or about a file that has changed since, are dropped
    by the same checks the handoff uses. A provider that reports no tool events yields nothing: the uncertainty stays."""
    cp_path, _is_job = _checkpoint_storage(job_id, cwd)
    if not cp_path or not cp_path.exists():
        return []
    try:
        data = json.loads(cp_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    cp = data.get("handoff_checkpoint") if isinstance(data, dict) else None
    if not isinstance(cp, dict):
        return []
    ws, rev = _workspace_identity(cwd)
    cp_ws = str(cp.get("workspace") or "")
    observed = [e for e in (cp.get("tool_evidence") or [])
                if isinstance(e, dict) and e.get("source") == "tool_observed" and e.get("result") == "succeeded"]
    return _invalidate_stale_entries(
        observed, cur_rev=rev, dirty_files=_dirty_workspace_files(cwd), workspace_mismatch=bool(cp_ws and ws and cp_ws != ws),
    )


def _persist_handoff_checkpoint(
    job_id: str | None,
    cwd: Path | str | None = None,
    *,
    failed_attempt: tuple[str, str] | None = None,
    findings: list[str] | None = None,
    inspected: list[str] | None = None,
    succeeded_model: str | None = None,
    role: str | None = None,
    raw_output: str | None = None,
    reuse_candidates: list[str] | None = None,
    integration_points: list[str] | None = None,
) -> None:
    """Atomically persist structured investigation findings, provenance, and failed attempts."""
    cp_path, _is_job = _checkpoint_storage(job_id, cwd)
    if not cp_path:
        return
    try:
        from orchestrator import private_files
        ws, rev = _workspace_identity(cwd)
        dirty = _dirty_workspace_files(cwd)
        extracted = _extract_structured_from_output(raw_output, findings)
        tool_files = extracted.get("files_inspected") or []

        def _mutate(job_data: dict) -> dict:
            cp = job_data.get("handoff_checkpoint")
            if not isinstance(cp, dict):
                cp = {}

            cp_ws = str(cp.get("workspace") or "")
            ws_mismatch = bool(cp_ws and ws and cp_ws != ws)
            for key in ("files_inspected", "tool_evidence", "model_conclusions", "decisions", "reuse_candidates", "integration_points"):
                if isinstance(cp.get(key), list):
                    cp[key] = _invalidate_stale_entries(
                        cp[key], cur_rev=rev, dirty_files=dirty, workspace_mismatch=ws_mismatch,
                    )
            # Remove legacy un-provenanced string lists once superseded by provenance-aware entries.
            cp.pop("confirmed_findings", None)
            cp.pop("findings", None)
            if ws_mismatch:
                cp["unresolved_questions"] = []

            if ws:
                cp["workspace"] = ws
            if rev:
                cp["git_revision"] = rev
            if failed_attempt:
                mid, reason = failed_attempt
                attempts = [a for a in (cp.get("failed_attempts") or []) if isinstance(a, dict)]
                entry = {"model": mid, "reason": reason}
                if not attempts or attempts[-1] != entry:
                    attempts.append(entry)
                cp["failed_attempts"] = attempts[-6:]
            if succeeded_model:
                cp["last_success_model"] = succeeded_model
                if role:
                    cp["last_success_role"] = role

            # Record observed tool evidence separately from model conclusions with file/revision provenance.
            if findings:
                obs = [x for x in (cp.get("tool_evidence") or []) if isinstance(x, dict)]
                by_text = {str(x.get("text") or ""): x for x in obs}
                confirmed = {str(i or "").strip()[:220] for i in (inspected or [])}
                for f in list(findings) + [i for i in (inspected or []) if i not in findings]:
                    txt = str(f or "").strip()[:220]
                    if not txt:
                        continue
                    # "succeeded" only for a confirmed content read; anything else (discovery, markers) is reported, not observed.
                    result = "succeeded" if txt in confirmed else "reported"
                    if txt in by_text:
                        if result == "succeeded":
                            by_text[txt]["result"] = result
                        continue
                    entry = {
                        "text": txt,
                        "source": "tool_observed",
                        "result": result,
                        "revision": rev,
                        "files": _FILE_PATH_RE.findall(txt)[:6],
                    }
                    by_text[txt] = entry
                    obs.append(entry)
                cp["tool_evidence"] = obs[-16:]

            if raw_output:
                raw_conclusions = extracted.get("confirmed_findings") or []
                if raw_conclusions:
                    concs = [x for x in (cp.get("model_conclusions") or []) if isinstance(x, dict)]
                    seen_c = {str(x.get("text") or "") for x in concs}
                    for c in raw_conclusions:
                        if c not in seen_c:
                            seen_c.add(c)
                            concs.append({
                                "text": c,
                                "source": "model_conclusion",
                                "revision": rev,
                                "files": tool_files[:6],
                            })
                    cp["model_conclusions"] = concs[-6:]

                raw_decisions = extracted.get("decisions") or []
                if raw_decisions:
                    decs = [x for x in (cp.get("decisions") or []) if isinstance(x, dict)]
                    seen_d = {str(x.get("text") or "") for x in decs}
                    for d in raw_decisions:
                        if d not in seen_d:
                            seen_d.add(d)
                            decs.append({
                                "text": d,
                                "source": "model_decision",
                                "revision": rev,
                                "files": tool_files[:6],
                            })
                    cp["decisions"] = decs[-6:]

            for key, limit in (("files_inspected", 12), ("unresolved_questions", 6)):
                vals = extracted.get(key) or []
                if vals:
                    existing = [str(x) for x in (cp.get(key) or []) if str(x).strip()]
                    for v in vals:
                        if v not in existing:
                            existing.append(v)
                    cp[key] = existing[-limit:]
            rc_inputs = list(reuse_candidates or []) + [
                f"{r.get('name')} ({r.get('path')})"
                for r in (job_data.get("reuse_suggested") or [])
                if isinstance(r, dict) and r.get("name") and r.get("path")
            ]
            for field, vals in (("reuse_candidates", rc_inputs), ("integration_points", list(integration_points or []))):
                if vals:
                    cur_list = [x for x in (cp.get(field) or []) if isinstance(x, dict)]
                    seen_v = {str(x.get("text") or "") for x in cur_list}
                    for v in vals:
                        txt = str(v or "").strip()[:220]
                        if txt and txt not in seen_v:
                            seen_v.add(txt)
                            cur_list.append({
                                "text": txt,
                                "source": field,
                                "revision": rev,
                                "files": _FILE_PATH_RE.findall(txt)[:6] or tool_files[:4],
                            })
                    cp[field] = cur_list[-6:]
            job_data["handoff_checkpoint"] = cp
            return job_data

        private_files.update_json(cp_path, _mutate)
    except Exception:
        pass


def build_handoff(
    attempt_errors: list[tuple[str, str]],
    *,
    cwd: Path | str | None = None,
    job_id: str | None = None,
    edits_files: bool = True,
    independent_review: bool = False,
) -> str:
    """Build a compact, provider-independent handoff block across fallbacks, corrections, verification, and resume."""
    job_data: dict = {}
    cp_path, _is_job = _checkpoint_storage(job_id, cwd)
    if cp_path and cp_path.exists():
        try:
            parsed = json.loads(cp_path.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                job_data = parsed
        except Exception:
            job_data = {}

    cp = job_data.get("handoff_checkpoint") if isinstance(job_data.get("handoff_checkpoint"), dict) else {}
    prior_persisted = [
        (str(a.get("model") or ""), str(a.get("reason") or ""))
        for a in (cp.get("failed_attempts") or [])
        if isinstance(a, dict) and a.get("model")
    ]
    all_errors = list(dict.fromkeys([*prior_persisted, *attempt_errors]))
    has_structured = any(
        cp.get(k) for k in ("tool_evidence", "model_conclusions", "confirmed_findings", "findings", "files_inspected", "decisions", "unresolved_questions")
    )
    if not all_errors and not has_structured:
        return ""

    cur_ws, cur_rev = _workspace_identity(cwd)
    cp_ws = str(cp.get("workspace") or "")
    cp_rev = str(cp.get("git_revision") or "")
    workspace_mismatch = bool(cp_ws and cur_ws and cp_ws != cur_ws)
    rev_changed = bool(cp_rev and cur_rev and cp_rev != cur_rev)
    dirty_files = _dirty_workspace_files(cwd)

    header = "### HANDOFF ###" if edits_files else "### PRIOR ATTEMPT CONTEXT ###"
    lines = [f"\n\n<!-- ctx:begin priority=essential category=handoff source=handoff -->\n{header}"]
    if all_errors:
        lines.append(f"Another model ({all_errors[0][0]}) was doing this task and stopped partway ({all_errors[0][1]}).")
        if len(all_errors) > 1:
            lines.append("Failed approaches (do not repeat):")
            for mid, reason in all_errors[1:][-3:]:
                lines.append(f"- {mid}: {reason}")
        if any(str(reason).startswith("rabbit hole:") for _mid, reason in all_errors):
            lines.append("That attempt was stopped because it kept repeating steps without anything changing. Do not repeat "
                         "those steps: take a materially different approach, and keep the work already done that is correct.")
    elif not independent_review and cp.get("last_success_model"):
        lines.append(f"Continuing from prior {cp.get('last_success_role') or 'stage'} work by {cp['last_success_model']}.")

    if job_data:
        tasks = (job_data.get("plan") or {}).get("tasks") or []
        done_indices = set(job_data.get("completed_task_indices") or [])
        done_count = len(done_indices) if done_indices else len(job_data.get("completed_tasks") or [])
        if done_count:
            lines.append(f"Completed tasks so far: {done_count}" + (f" of {len(tasks)}" if tasks else ""))
        if tasks and len(done_indices) < len(tasks):
            remaining_titles = [
                str(t.get("title") or f"Task {i + 1}")
                for i, t in enumerate(tasks)
                if i not in done_indices and isinstance(t, dict)
            ][:4]
            if remaining_titles:
                lines.append("Remaining tasks: " + "; ".join(remaining_titles))
        if job_data.get("test_status"):
            lines.append(f"Latest test status: {job_data['test_status']}")

        if not workspace_mismatch:
            inspected = [
                str(f) for f in (cp.get("files_inspected") or [])
                if str(f).strip() and str(f) not in dirty_files
            ][:8]
            if inspected and not rev_changed:
                lines.append("Files/symbols inspected:\n- " + "\n- ".join(inspected))
            obs_items = _invalidate_stale_entries(
                cp.get("tool_evidence") or [], cur_rev=cur_rev, dirty_files=dirty_files, workspace_mismatch=False,
            )
            if obs_items:
                lines.append("Observed tool evidence:\n- " + "\n- ".join(str(x.get("text") or x) for x in obs_items[:6]))
            if not independent_review:
                conc_items = _invalidate_stale_entries(
                    cp.get("model_conclusions") or [], cur_rev=cur_rev, dirty_files=dirty_files, workspace_mismatch=False,
                )
                fallback_notes = [] if conc_items else _invalidate_stale_entries(
                    cp.get("confirmed_findings") or cp.get("findings") or [], cur_rev=cur_rev, dirty_files=dirty_files, workspace_mismatch=False,
                )
                notes = [str(x.get("text") if isinstance(x, dict) else x) for x in (conc_items or fallback_notes)][:6]
                if notes and not rev_changed:
                    lines.append("Prior model conclusions (unverified — confirm before relying on them):\n- " + "\n- ".join(notes))
                plan_research = str((job_data.get("plan") or {}).get("research_findings") or "").strip()
                if plan_research and plan_research not in notes:
                    lines.append("Plan research findings:\n- " + plan_research[:400])
                decisions_raw = _invalidate_stale_entries(
                    cp.get("decisions") or [], cur_rev=cur_rev, dirty_files=dirty_files, workspace_mismatch=False,
                )
                decisions = [str(d.get("text") if isinstance(d, dict) else d) for d in decisions_raw if str(d.get("text") if isinstance(d, dict) else d).strip()][:4]
                if decisions and not rev_changed:
                    lines.append("Decisions made:\n- " + "\n- ".join(decisions))
                reuse_raw = _invalidate_stale_entries(
                    cp.get("reuse_candidates") or [], cur_rev=cur_rev, dirty_files=dirty_files, workspace_mismatch=False,
                )
                if reuse_raw and not rev_changed:
                    lines.append("Reuse candidates:\n- " + "\n- ".join(str(x.get("text") if isinstance(x, dict) else x) for x in reuse_raw[:4]))
                integ_raw = _invalidate_stale_entries(
                    cp.get("integration_points") or [], cur_rev=cur_rev, dirty_files=dirty_files, workspace_mismatch=False,
                )
                if integ_raw and not rev_changed:
                    lines.append("Affected integration points:\n- " + "\n- ".join(str(x.get("text") if isinstance(x, dict) else x) for x in integ_raw[:4]))
                questions = [str(q) for q in (cp.get("unresolved_questions") or []) if str(q).strip()][:4]
                if questions:
                    lines.append("Unresolved questions:\n- " + "\n- ".join(questions))
        else:
            lines.append("Prior workspace-specific file findings were invalidated because the workspace changed.")

        try:
            from orchestrator import acceptance, living_spec
            base = living_spec.effective_intent_baseline(job_data)
            orig_req = str(base.get("original_request") or "").strip()
            if orig_req:
                lines.append(f"Original request (immutable): {orig_req}")
            covers = {str(x).strip() for x in ((job_data.get("story") or {}).get("covers") or []) if str(x).strip()}
            req_items = [
                f"{r.get('id')}: {r.get('text')}" if r.get("id") else str(r.get("text") or "")
                for r in (base.get("requirements") or [])
                if isinstance(r, dict) and str(r.get("text") or "").strip() and (not covers or str(r.get("id") or "") in covers)
            ]
            if req_items:
                lines.append("Mandatory requirements:\n- " + "\n- ".join(req_items))
            ac_items = acceptance.criteria(job_data, limit=None)
            if ac_items:
                lines.append("Acceptance criteria to satisfy:\n" + "\n".join(f"- [{c['id']}] {c['text']}" for c in ac_items))
        except Exception:
            pass

    if edits_files and cwd:
        try:
            st = subprocess.run(["git", "-C", str(cwd), "status", "--short"], capture_output=True, text=True, timeout=2)
            changed = [ln for ln in (st.stdout or "").splitlines() if ln.strip()][:15]
            if changed:
                lines.append("Changed files in workspace:\n" + "\n".join(changed))
        except Exception:
            pass
    if edits_files:
        lines.append(
            "Start by inspecting `git status` and `git diff`, preserve valid changes and completed investigation, "
            "do not weaken acceptance criteria, and finish from where the previous model stopped."
        )
    else:
        lines.append("Preserve the original objective and constraints, avoid repeating failed approaches, and complete the step.")
    lines.append("<!-- ctx:end -->")
    return "\n".join(lines) + "\n"


_PROMPT_SCOPE_NOTE = (
    "\n\n<!-- ctx:begin priority=essential category=workspace_scope source=workspace_scope -->\n"
    "### WORKSPACE SCOPE ###\n"
    "Scope repository searches to this active workspace; prefer tracked files (`git ls-files` / `git grep`) "
    "and skip unrelated worktrees, `.git`, build caches, and generated output unless directly needed.\n"
    "<!-- ctx:end -->\n"
)


_CTX_BLOCK_RE = re.compile(r"<!--\s*ctx:begin\s+([^>]+?)\s*-->\n?(.*?)\n?<!--\s*ctx:end\s*-->", re.DOTALL)
_ROLE_KEEP_ORDER: dict[str, tuple[str, ...]] = {
    "planner": ("instructions", "product_requirements", "architecture", "reuse_candidates", "module_boundaries", "design_system", "peer_lanes"),
    "verifier": ("instructions", "architecture", "module_boundaries", "product_requirements", "test_cases", "design_system"),
    "builder": ("instructions", "reuse_candidates", "test_cases", "module_boundaries", "design_system", "iteration_ledger", "architecture", "peer_lanes"),
    "debugger": ("instructions", "iteration_ledger", "test_cases", "module_boundaries", "architecture", "reuse_candidates", "product_requirements"),
    "reviewer": ("instructions", "test_cases", "architecture", "module_boundaries", "product_requirements", "design_system"),
    "architect": ("instructions", "architecture", "product_requirements", "module_boundaries", "peer_lanes"),
}


TARGET_PROMPT_CHARS = 60_000   # past this, reference material a model can open itself is left out, unless the work is complex


def _parse_ctx_attrs(attr_str: str) -> tuple[str, str, str]:
    """Parse canonical (priority, category, source_id) from an explicit `ctx:begin` header."""
    priority = "essential"
    category = "core"
    source_id = ""
    for kv in attr_str.split():
        if "=" in kv:
            k, v = kv.split("=", 1)
            if k == "priority" and v in ("essential", "relevant", "supplementary"):
                priority = v
            elif k == "category" and v:
                category = v.lower()
            elif k == "source" and v:
                source_id = v
    return priority, category, source_id


def budget_prompt_context(
    prompt: str,
    handoff: str = "",
    cwd: Path | str | None = None,
    role: str | None = None,
    *,
    model_id: str | None = None,
    job_type: str | None = None,
    is_ui: bool | None = None,
    complexity: str | None = None,
    correction: bool = False,
) -> tuple[str, dict[str, Any]]:
    """Prioritize, deduplicate, and budget explicit `ctx:begin`/`ctx:end` blocks by role and model capacity.
    Everything outside explicit context boundaries is treated as unclassified essential content and never removed."""
    handoff_text = "" if (handoff and handoff.strip() and handoff.strip() in prompt) else handoff
    combined = prompt + handoff_text if handoff_text else prompt
    if cwd and role in (ModelRole.PLANNER, ModelRole.BUILDER, ModelRole.DEBUGGER, ModelRole.VERIFIER, ModelRole.ARCHITECT):
        if "### WORKSPACE SCOPE ###" not in combined and "Scope repository searches" not in combined:
            combined += _PROMPT_SCOPE_NOTE

    orig_chars = len(combined)
    _PRIORITY_RANK = {"essential": 3, "relevant": 2, "supplementary": 1}
    seen_blocks: dict[str, dict[str, Any]] = {}
    seen_sources: dict[str, tuple[str, dict[str, Any]]] = {}
    sections: list[dict[str, Any]] = []
    omitted_cats: list[str] = []
    reasons: list[str] = []

    def _in_fenced_code(text: str, index: int) -> bool:
        return text[:index].count("```") % 2 == 1

    def _promote_priority(prev_sec: dict[str, Any], new_priority: str, new_category: str) -> None:
        if _PRIORITY_RANK.get(new_priority, 0) > _PRIORITY_RANK.get(prev_sec["priority"], 0):
            prev_sec["priority"] = new_priority
            if new_priority == "essential" and new_category:
                prev_sec["category"] = new_category
            def _rewrite_hdr(hm: re.Match) -> str:
                attrs = hm.group(1)
                if re.search(r"\bpriority=\S+", attrs):
                    attrs = re.sub(r"\bpriority=\S+", f"priority={new_priority}", attrs)
                else:
                    attrs = f"{attrs} priority={new_priority}".strip()
                if new_priority == "essential" and new_category:
                    if re.search(r"\bcategory=\S+", attrs):
                        attrs = re.sub(r"\bcategory=\S+", f"category={new_category}", attrs)
                    else:
                        attrs = f"{attrs} category={new_category}".strip()
                return f"<!-- ctx:begin {attrs} -->"
            prev_sec["text"] = re.sub(r"<!--\s*ctx:begin\s+([^>]*?)-->", _rewrite_hdr, prev_sec["text"], count=1)

    pos = 0
    for m in _CTX_BLOCK_RE.finditer(combined):
        if _in_fenced_code(combined, m.start()):
            continue
        if m.start() > pos:
            sections.append({
                "text": combined[pos:m.start()],
                "priority": "essential",
                "category": "core",
                "explicit": False,
                "dropped": False,
            })
        pos = m.end()
        priority, category, source_id = _parse_ctx_attrs(m.group(1))
        body = m.group(2).strip()
        full_block = m.group(0)
        if body in seen_blocks:
            _promote_priority(seen_blocks[body], priority, category)
            reasons.append("deduplicated")
            continue
        if source_id and source_id in seen_sources:
            prev_body, prev_sec = seen_sources[source_id]
            if body == prev_body or (body and body in prev_body):
                _promote_priority(prev_sec, priority, category)
                reasons.append("deduplicated_source")
                continue
        sec_obj = {
            "text": full_block,
            "priority": priority,
            "category": category,
            "explicit": True,
            "dropped": False,
        }
        seen_blocks[body] = sec_obj
        if source_id and source_id not in seen_sources:
            seen_sources[source_id] = (body, sec_obj)
        sections.append(sec_obj)
    if pos < len(combined):
        sections.append({
            "text": combined[pos:],
            "priority": "essential",
            "category": "core",
            "explicit": False,
            "dropped": False,
        })

    if is_ui is None:
        jt = str(job_type or "").lower()
        if jt in ("design", "ux_review", "ux-review"):
            is_ui = True
        elif cwd:
            try:
                from orchestrator import design_system
                is_ui = design_system.is_ui_job(Path(cwd), job={"type": jt} if jt else None)
            except Exception:
                is_ui = None

    # Role & task relevance filtering: never remove essential or unclassified content.
    for sec in sections:
        if not sec["explicit"] or sec["priority"] == "essential":
            continue
        if is_ui is False and sec["category"] == "design_system":
            sec["dropped"] = True
            omitted_cats.append(sec["category"])
            reasons.append("non_ui_job")
        elif complexity == "small" and sec["priority"] == "supplementary":
            sec["dropped"] = True
            omitted_cats.append(sec["category"])
            reasons.append("small_job")

    def _current_text() -> str:
        return "".join(s["text"] for s in sections if not s["dropped"])

    # A large window is no reason to send everything: aim lower, dropping only supplementary blocks (largest first).
    if complexity != "high":
        for sec in sorted((s for s in sections if s["explicit"] and s["priority"] == "supplementary"), key=lambda s: -len(s["text"])):
            if len(_current_text()) <= TARGET_PROMPT_CHARS:
                break
            if not sec["dropped"]:
                sec["dropped"] = True
                omitted_cats.append(sec["category"])
                reasons.append("target")

    budget_info = model_context_budget_chars(model_id, role=role, correction=correction) if model_id else {"known": False, "budget_chars": None, "source": "unknown"}
    budget_chars = budget_info.get("budget_chars")

    if isinstance(budget_chars, int) and len(_current_text()) > budget_chars:
        # 1. Omit supplementary explicit sections first.
        for sec in sections:
            if sec["explicit"] and not sec["dropped"] and sec["priority"] == "supplementary":
                sec["dropped"] = True
                omitted_cats.append(sec["category"])
                reasons.append("budget_supplementary")
                if len(_current_text()) <= budget_chars:
                    break
        # 2. Omit lower-priority relevant explicit sections by canonical category for this role.
        if len(_current_text()) > budget_chars:
            keep_order = _ROLE_KEEP_ORDER.get(str(role or "").lower(), ())
            rel = [s for s in sections if s["explicit"] and not s["dropped"] and s["priority"] == "relevant"]
            rel.sort(key=lambda s: keep_order.index(s["category"]) if s["category"] in keep_order else 99, reverse=True)
            for sec in rel:
                sec["dropped"] = True
                omitted_cats.append(sec["category"])
                reasons.append("budget_relevant")
                if len(_current_text()) <= budget_chars:
                    break

    final_prompt = _current_text()
    if role in (ModelRole.PLANNER, ModelRole.BUILDER, ModelRole.DEBUGGER, ModelRole.VERIFIER, ModelRole.ARCHITECT):
        omitted_set = set(omitted_cats)
        if omitted_set & {"project_docs", "test_inventory"}:
            ref_note = "\n\n<!-- ctx:begin priority=essential category=omitted_refs -->\n### OMITTED SUPPORTING DOCS ###\nSupporting docs/test inventories were omitted for brevity; inspect `README.md`, `docs/`, or `tests/` directly if needed.\n<!-- ctx:end -->\n"
            if not isinstance(budget_chars, int) or len(final_prompt) + len(ref_note) <= budget_chars:
                final_prompt += ref_note
    essential_chars = sum(len(s["text"]) for s in sections if s["priority"] == "essential")
    essential_exceeded = bool(isinstance(budget_chars, int) and essential_chars > budget_chars)
    retained_cats = list(dict.fromkeys(s["category"] for s in sections if not s["dropped"]))
    omitted_unique = list(dict.fromkeys(omitted_cats))
    reason_str = ",".join(dict.fromkeys(reasons)) or "none"
    stats = {
        "model": model_id or "unknown",
        "role": role or "general",
        "orig_chars": orig_chars,
        "final_chars": len(final_prompt),
        "est_tokens": max(1, (len(final_prompt) + 2) // 3),
        "budget_chars": budget_chars,
        "known_budget": bool(budget_info.get("known")),
        "budget_source": budget_info.get("source", "unknown"),
        "retained": retained_cats,
        "omitted": omitted_unique,
        "chars_by_category": {c: sum(len(s["text"]) for s in sections if not s["dropped"] and s["category"] == c) for c in retained_cats},
        "reason": reason_str,
        "essential_exceeded": essential_exceeded,
    }
    return final_prompt, stats


def _prepare_attempt_prompt(
    prompt: str,
    handoff: str,
    cwd: Path | str | None,
    role: str | None,
    *,
    model_id: str | None = None,
    job_type: str | None = None,
    is_ui: bool | None = None,
    complexity: str | None = None,
    correction: bool = False,
) -> str:
    """Backward-compatible wrapper around `budget_prompt_context`."""
    final_prompt, stats = budget_prompt_context(
        prompt, handoff, cwd, role,
        model_id=model_id, job_type=job_type, is_ui=is_ui, complexity=complexity, correction=correction,
    )
    if len(final_prompt) >= 20000:
        print(
            f"        [input] Context breakdown: base={len(prompt)} chars, handoff={len(handoff)} chars, total={len(final_prompt)} chars",
            flush=True,
        )
    return final_prompt


def _out_of_usage(model_id: str) -> dict | None:
    try:
        from orchestrator.project_chat import out_of_usage
        return out_of_usage(model_id)
    except Exception:
        return None


JSON_REMINDER = (
    "\n\n### FORMAT CORRECTION ###\n"
    "Your previous reply was not a single JSON object. Reply again with ONLY the JSON object, as plain text in your message. "
    "Do not write it to a file, do not use tools, and do not add commentary before or after it."
)


_SCHEMA_MARKER_RE = re.compile(r"single JSON object|JSON schema|MUST be a valid JSON object|matching this schema", re.I)

JSON_REPAIR = (
    "### FORMAT CORRECTION ###\n"
    "The work is finished; only its report is in the wrong format. Restate the reply below as ONE JSON object of the expected "
    "shape, as plain text in your message. This is formatting only: do not use tools, read or write files, or redo any work. "
    "Take every value from the reply. Never add, guess or complete one: leave out a field the reply doesn't state. Keep "
    "everything it says about unfinished work, failures or missing evidence. Do not write it to a file."
)


def left_out(allowed_models: list[str] | None, attempts: list[str]) -> list[str]:
    """Why models the job may use weren't asked at all: a line per tool out of usage (soonest back first), then per other reason.
    The time is worded so that `usage_limits.until` reads it back from the error these lines become part of."""
    from datetime import datetime
    from orchestrator import comeback, project_chat
    held: dict[tuple[str, bool], tuple[float, int]] = {}
    other: dict[str, int] = {}
    checks = project_chat.load_checks()
    for mid in dict.fromkeys(m.id for name in allowed_models or [] if (m := get_model(name))):
        if mid in attempts:
            continue
        if hold := project_chat.out_of_usage(mid, checks):
            tool = (str(hold.get("family") or mid), bool(hold.get("one_model")))
            before = held.get(tool)
            held[tool] = (min(float(hold["until"]), before[0]) if before else float(hold["until"]), (before[1] if before else 0) + 1)
        elif project_chat.is_model_blocked(mid, checks):
            reason = str((checks.get(mid) or {}).get("reason") or "it failed a short while ago")[:80]
            other[reason] = other.get(reason, 0) + 1
    count = lambda n: f"{n} model{'s' if n != 1 else ''}"  # noqa: E731
    lines = []
    for (tool, one_model), (until, n) in sorted(held.items(), key=lambda item: item[1][0]):
        back = datetime.fromtimestamp(-(-until // 60) * 60)  # the minute after, never before: asked too soon, it would only refuse again
        when = f"at {back:%-I:%M %p}" if back.date() == datetime.now().date() else f"at {back:%b %-d, %Y %-I:%M %p}"  # "resets at" is what marks it a usage limit
        name = comeback.tool_name(tool)
        lines.append(f"{name} rate limited {count(n)}; try again {when}" if one_model else f"{name} is out of usage ({count(n)}); its limit resets {when}")
    return lines + [f"{count(n)} left out: {reason.rstrip('.')}" for reason, n in other.items()]


def _reply_schema(prompt: str) -> str:
    """The reply shape a prompt asks for: the braced block that follows where it names one. Empty when it shows none."""
    marker = _SCHEMA_MARKER_RE.search(prompt)
    start = prompt.find("{", marker.end()) if marker else -1
    if start < 0 or start - marker.end() > 600:
        return ""
    depth = 0
    for i in range(start, len(prompt)):
        depth += {"{": 1, "}": -1}.get(prompt[i], 0)
        if not depth:
            return prompt[start:i + 1]
    return ""


def format_repair_prompt(prompt: str, reply: str, role: str | None) -> str | None:
    """A small formatting-only request when the answer is already in the reply. None when it may not be (cut off, or a plan
    or verdict that was only described or written to a file), so the task is asked again in full."""
    schema = _reply_schema(prompt)
    body = re.sub(r"^json\s*", "", str(reply or "").strip().strip("`").strip())
    if not schema or not body:
        return None
    cut_off = "{" in body and (not body.endswith("}") or body.count("{") > body.count("}"))
    if body.startswith("{"):
        if cut_off:
            return None
    # In prose, only a builder's reply is a report: its work is in the project. Anything else may hold only part of the answer.
    elif role != ModelRole.BUILDER or body.count("{") > body.count("}"):
        return None
    return f"{JSON_REPAIR}\n\n### EXPECTED SHAPE ###\n{schema}\n\n### REPLY TO RESTATE ###\n{reply}\n"


# What the provider says a call used. Only Codex prints it in the text mode these calls run in; others are estimated.
_usage = threading.local()
_CODEX_TOKENS_RE = re.compile(r"^\s*tokens used:?\s*\n?\s*(\d[\d,]*)\s*$", re.I | re.M)


def _note_call(cmd: str, stdout: str, stderr: str) -> None:
    """Keep the whole reply (a formatting repair needs what the model said, not only the braces found in it) and the usage."""
    _usage.reply = re.sub(r'\x1b(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])', '', stdout).strip()
    found = _CODEX_TOKENS_RE.findall(stderr) if "codex exec" in cmd else []
    _usage.tokens = int(found[-1].replace(",", "")) if found else None


def _is_free_only_allowlist(allowed_models: list[str] | None) -> bool:
    """True when `allowed_models` is non-empty and every resolvable model in it is free (`cost_factor == 0.0`)."""
    if not allowed_models:
        return False
    metas = [m for mid in allowed_models if (m := get_model(mid))]
    return bool(metas) and all(m.cost_factor == 0.0 for m in metas)


def _job_record(job_id: str | None, cwd: Path | str | None) -> dict | None:
    path = _find_job_file(job_id, cwd)
    try:
        found = json.loads(path.read_text(encoding="utf-8")) if path else None
    except (OSError, ValueError):
        return None
    return found if isinstance(found, dict) else None


def _looked_up(model: Any, role: str | None, prompt: str, cwd: Path | None, budget_chars: int) -> tuple[str, list[str]]:
    """What a model that can't open files would have opened (project_lookup), as a prompt section, and what was read. Nothing for a
    model with tools, or a call that isn't about the project's files."""
    from orchestrator import project_lookup
    if role not in (ModelRole.REVIEWER, ModelRole.PLANNER, ModelRole.VERIFIER, ModelRole.DEBUGGER) or model is None:
        return "", []
    if not capability_checks.lacks(model, {"repo_read"}) or Path(cwd or ROOT).resolve() != ROOT.resolve():
        return "", []
    try:
        found = project_lookup.look(ROOT, prompt, budget=max(0, min(12_000, budget_chars)))
    except Exception as exc:
        print(f"        [warning] Couldn't look up the project's files for {model.id}: {exc}", flush=True)
        return "", []
    return project_lookup.prompt_block(found), [f"Read {e['path']} lines {e['lines']}" for e in found.evidence]


def _instructions(role: str | None, prompt: str, cwd: Path | None, job_id: str | None) -> tuple[str, list[dict[str, Any]]]:
    """The project's and the person's instructions for this call (project_instructions), as a prompt section, and which they were.
    The same whichever model answers. Nothing for a call that isn't work on the project: a question, or one made elsewhere."""
    from orchestrator import project_instructions
    if role is None or not (job_id or role in (ModelRole.PLANNER, ModelRole.BUILDER, ModelRole.DEBUGGER)) or Path(cwd or ROOT).resolve() != ROOT.resolve():
        return "", []
    try:
        job = _job_record(job_id, cwd)
        found = project_instructions.effective(ROOT, files=project_instructions.work_files(job, prompt), about=prompt[-20_000:], job=job)
    except Exception as exc:
        print(f"        [warning] Couldn't read the project's instructions: {exc}", flush=True)
        return "", []
    from orchestrator import run_events
    if found.unavailable:
        print(f"        [warning] {found.notes[0] if found.notes else found.unavailable}", flush=True)
    run_events.emit("instructions", role=role, job=job_id, sources=[f"{s.path}@{s.sha}" for s in found.sources],
                    left_out=[f"{s.path}: {name}" for s in found.sources for name in s.left_out], elsewhere=found.elsewhere, notes=found.notes)
    return project_instructions.prompt_block(found), [s.record() for s in found.sources]


def without_signed_out(attempts: list[str]) -> list[str]:
    """`attempts` without the models whose tool is installed here but not signed in, when others are ready: asking those only fails,
    and enough of them use up the tries. A tool whose sign-in can't be checked stays, and so does everything when nothing is ready."""
    from orchestrator.setup_checklist import LLM_CLIS
    ready = set(_ready_ids())
    if not any(mid in ready for mid in attempts):
        return attempts
    checked = lambda meta: any(cli in LLM_CLIS for cli in meta.required_clis or ())
    return [mid for mid in attempts if mid in ready or not (meta := get_model(mid)) or not checked(meta)]


def _ready_ids() -> list[str]:
    try:
        from orchestrator.project_setup import models_ready_here
        return models_ready_here(ROOT)
    except Exception:
        return []  # only the suggestion in a message depends on it


_automatic_models: frozenset[str] = frozenset()


def note_automatic_models(job: dict) -> None:
    """Remember that `job`'s list of models was filled in by Orchestrator (`models_automatic`), for this run's calls that don't name
    the job, or are made before it is saved."""
    global _automatic_models
    _automatic_models = frozenset(job.get("allowed_models") or ()) if job.get("models_automatic") is True else frozenset()


def _may_expand(allowed_models: list[str] | None, job: dict | None) -> bool:
    """Whether models outside the list may stand in when it fails. Never for a list a person chose; only for one Orchestrator
    filled in with what was ready, which says what it found and isn't a limit."""
    if not allowed_models or (job or {}).get("models_automatic") is True:
        return True
    return frozenset(allowed_models) == _automatic_models


FREE_ONLY_ENV = "ORCHESTRATOR_FREE_ONLY"


def free_only_testing() -> bool:
    """A testing switch for this computer (ORCHESTRATOR_FREE_ONLY=1): every model call uses free or local models only."""
    return os.environ.get(FREE_ONLY_ENV, "").strip() == "1"


def _free_only_choice(model: str, allowed_models: list[str] | None, role: str | None, needed: frozenset[str]) -> tuple[str, list[str]]:
    """The model to ask first and the models that may stand in, all free: the job's own free picks when it has any."""
    from orchestrator.project_setup import models_ready_here
    ready = set(models_ready_here(ROOT))
    edits = role in (ModelRole.BUILDER, ModelRole.DEBUGGER)
    free = [m.id for m in get_free_models() if m.id in ready and model_usable(m)
            and not (edits and capability_checks.lacks(m, needed, role))]
    if not free:
        raise RuntimeError(f"No model could answer: {FREE_ONLY_ENV} is on and no free model is ready for this step.")
    resolve = lambda mid: meta.id if (meta := get_model(mid)) else mid
    asked = {resolve(mid) for mid in allowed_models or []}
    allowed = [mid for mid in free if mid in asked] or free
    primary = resolve(model)
    if primary not in allowed:
        primary = get_prioritized_models(role=role, allowed_models=allowed)[0]
        print(f"🆓 Free-only testing: using {primary} instead of {model}.", flush=True)
    return primary, allowed


def _cheapest_adequate_first(candidates: list[str], role: str | None, primary_id: str) -> list[str]:
    """Order sign-in fallbacks so the work moves to the cheapest model that is still up to it, instead of to the strongest.

    The router ranks by suitability, which puts the top tier first: when a Sonnet sign-in expired, the fallback was the
    Antigravity-hosted Opus (twice the price) ahead of its Sonnet. A model is adequate when it is no weaker than the one that
    failed and meets the role's own minimum tier (a verifier needs the top tier, a builder doesn't). Adequate models come
    first, cheapest first, and the router's order breaks ties; the rest follow in the router's order, in case nothing adequate
    works. The caller's "hosted Claude first" grouping is applied after this and keeps this order inside each group."""
    floor = ROLE_REQUIREMENTS.get(role or "", {}).get("min_tier")
    tiers = [int(floor)] if floor is not None else []
    failed = get_model(primary_id)
    if failed:
        tiers.append(int(failed.tier))
    if not tiers:
        return candidates
    bar = min(tiers)  # a smaller tier number is a stronger model
    primary_family = failed.family if failed else ""
    demote_free_local = primary_family not in {"", "opencode", "ollama", "qwen"}

    def key(mid: str) -> tuple[bool, bool, float]:
        meta = get_model(mid)
        if not meta or int(meta.tier) > bar:
            return (True, True, 0.0)
        is_free_local = demote_free_local and meta.family in {"opencode", "ollama", "qwen"}
        return (False, is_free_local, meta.cost_factor)

    return sorted(candidates, key=key)  # stable: ties and the weaker models keep the router's order


def _auth_fallback_models(
    role: str | None,
    failed_clis: set[str],
    already_tried: set[str],
    primary_id: str,
    max_fallbacks: int = 20,
    free_only: bool = False,
    allowed_models: list[str] | None = None,
    avoid_family: str | None = None,
    needed: frozenset[str] | None = None,
) -> list[str]:
    """Ready, signed-in models on this computer from OTHER providers when every allowed model's tool rejected auth."""
    try:
        from orchestrator.project_setup import models_ready_here
        ready_ids = set(models_ready_here(ROOT))
    except Exception:
        ready_ids = set()
    if not ready_ids:
        return []
    prioritized = get_prioritized_models(role=role, allowed_models=list(ready_ids), **({"avoid_family": avoid_family} if avoid_family else {}),
                                         **({"required_abilities": needed} if needed is not None else {}))
    candidates: list[str] = []
    for mid in prioritized:
        if mid in already_tried:
            continue
        m = get_model(mid)
        if not m or not model_usable(m):
            continue
        if free_only and m.cost_factor != 0.0:
            continue
        if set(m.required_clis) & failed_clis:
            continue
        candidates.append(mid)
    if not candidates:
        return []
    candidates = _cheapest_adequate_first(candidates, role, primary_id)
    if avoid_family:
        independent = [mid for mid in candidates if getattr(get_model(mid), "family", None) != avoid_family]
        same_family = [mid for mid in candidates if getattr(get_model(mid), "family", None) == avoid_family]
        if independent:
            candidates = independent + same_family
    # If Claude CLI's sign-in expired, try Antigravity-hosted Claude models first before other providers,
    # unless avoid_family == "claude" requires an independent provider.
    if avoid_family != "claude" and ("claude" in failed_clis or primary_id.startswith("claude-")):
        hosted_claude = [mid for mid in candidates if mid.startswith("claude-")]
        others = [mid for mid in candidates if not mid.startswith("claude-")]
        candidates = hosted_claude + others
    return candidates[:max_fallbacks]


def _when_none_can_be_asked(role: str | None, needed: frozenset[str], allowed_models: list[str] | None, primary_id: str, *, free_only: bool,
                            avoid_family: str | None, expand: bool, must: bool) -> list[str]:
    """None of the models this call may use can be asked now: the ones that are ready instead, when its list isn't a person's choice.
    Else why, told apart, since a limit passes by itself and a missing ability needs setting up."""
    if expand and (found := _auth_fallback_models(role, set(), set(), primary_id, free_only=free_only, avoid_family=avoid_family, needed=needed)):
        print(f"ℹ️  None of this job's models can be used now; using {found[0]} instead.", flush=True)
        return found
    if not must:
        return []
    able = capability_checks.can_do(needed, role, allowed_models or [primary_id], free_only)
    if any(_out_of_usage(mid) for mid in able):
        raise RuntimeError(f"No model could answer: every {'free ' if free_only else ''}AI model that can do this step reached its usage limit or "
                           f"isn't available. Not asked: {'. '.join(left_out(able, []))}." + (" No paid model was tried." if free_only else ""))
    raise capability_checks.NoCapableModel(capability_checks.explain(needed, role, allowed_models or [primary_id], free_only, _ready_ids()))


def _prefer_unattended(attempts, settings):
    """Keep model ranking within each permission group. Never change tool permissions."""
    from orchestrator.ai_providers import YOLO_FLAGS, yolo_on
    def unattended(mid):
        metadata = get_model(mid)
        return any(cli in YOLO_FLAGS and yolo_on(settings, cli) for cli in getattr(metadata, "required_clis", []))

    if attempts and not any(map(unattended, attempts)):
        print("No eligible tool has automatic command approval. This job may pause for permission.", flush=True)
    return sorted(attempts, key=lambda mid: not unattended(mid))


def run_llm(model: str, prompt: str, cwd: Path | None = None, timeout: int = 300, allowed_models: list[str] | None = None, role: str | None = None, session_id: str | None = None, stream: bool = False, images: list[Path] | None = None, protected_paths: list[Path] | None = None, web: bool = False, raw: bool = False, on_chunk: Callable[[str | None], None] | None = None, *, job_type: str | None = None, job_id: str | None = None, response_problem: Callable[[object], str] | None = None, avoid_family: str | None = None, preferred_model: str | None = None, is_ui: bool | None = None, complexity: str | None = None, report_files: list[Path] | None = None, private_files: list[Path] | None = None, also_needs: frozenset[str] = frozenset()) -> tuple[str, str, str]:
    """`raw` returns the whole answer. Otherwise only its JSON part comes back, which cuts prose and links from a conversational answer.

    `role` also decides what the call may change (orchestrator/permissions.py), whichever model answers; `report_files` are the files
    outside the project a builder is asked to write, and `private_files` ones its tools may not read. `also_needs` is what this
    piece of work asks beyond its role (task_profile.needs): every model tried has to have it, the first and any that stands in."""
    from orchestrator import permissions
    from orchestrator.project_chat import PROBE
    requested_allowlist = allowed_models
    needed = capability_checks.needs(role, images=bool(images), also=also_needs)
    if free_only_testing() and prompt != PROBE:  # "does this model answer?" is only worth asking of that model
        model, allowed_models = _free_only_choice(model, allowed_models, role, needed)

    # Resolve actual model ID if it's an alias or generic name
    resolved_model = get_model(model)
    primary_id = resolved_model.id if resolved_model else model

    if primary_id not in {m.id for m in get_all_models()}:
        raise ValueError(f"Unsupported model: {model}")

    # A model its provider can't run now would only fail first. Use the one the provider offers that stands in for it.
    substituted = False
    if resolved_model and not model_usable(resolved_model):
        stand_in = model_substitute(resolved_model)
        if stand_in and (not allowed_models or stand_in.id in allowed_models):
            print(f"ℹ️  {primary_id} isn't available to the {resolved_model.family} login on this computer. Using {stand_in.id} instead.")
            primary_id, resolved_model, substituted = stand_in.id, stand_in, True

    # Define fallback sequence based on the role and allowed models
    preferred_family = resolved_model.family if resolved_model else None
    # A job in Free AI mode stays free whatever its list of models says, or when it has none.
    record = _job_record(job_id, cwd) if prompt != PROBE else None
    from common import read_json
    settings_path = CONFIG_DIR / "settings.json"
    settings = read_json(settings_path) if prompt != PROBE and settings_path.is_file() else {}
    free_only = prompt != PROBE and (settings.get("free_only") is True or free_only_testing() or _is_free_only_allowlist(allowed_models) or job_free_only(record))
    attempts = get_prioritized_models(
        role=role, 
        allowed_models=allowed_models, 
        preferred_family=preferred_family,
        **({"avoid_family": avoid_family} if avoid_family else {}),
        **({"required_abilities": needed} if images or also_needs else {}),
        **({"free_only": True} if free_only else {}),
    )
    unfit = prompt != PROBE and resolved_model is not None and primary_id not in attempts and (
        (free_only and resolved_model.cost_factor != 0.0) or bool(capability_checks.lacks(resolved_model, needed, role)))
    
    # Ensure the requested primary model (or preferred_model from a preceding successful step) is tried first
    if primary_id in attempts:
        attempts.remove(primary_id)
        attempts.insert(0, primary_id)
    elif unfit:
        if attempts:
            print(f"ℹ️  {primary_id} can't be used for this step here. Using {attempts[0]} instead.", flush=True)
    elif not allowed_models or substituted:
        attempts.insert(0, primary_id)

    if free_only:
        attempts = [mid for mid in attempts if (meta := get_model(mid)) and meta.cost_factor == 0.0]
    if not attempts and prompt != PROBE:
        attempts = _when_none_can_be_asked(role, needed, allowed_models, primary_id, free_only=free_only, avoid_family=avoid_family,
                                           expand=_may_expand(requested_allowlist, record), must=bool(free_only or unfit or allowed_models))

    skipped = left_out(allowed_models, attempts) if prompt != PROBE and allowed_models else []
    for line in skipped:
        print(f"⏭️  {line}.", flush=True)

    if (record and (record.get("yolo") or record.get("is_yolo")) and not record.get("builder")
            and role in (ModelRole.BUILDER, ModelRole.DEBUGGER)):
        attempts = _prefer_unattended(attempts, settings)

    ws_id, _ = _workspace_identity(cwd)
    cooldowns: dict = {}
    if prompt != PROBE and attempts:
        cooldowns = AttemptAudit.recent_cooldowns(
            LOGS_DIR / "model-attempts.jsonl", attempts,
        )

    if preferred_model:
        pref_resolved = get_model(preferred_model)
        pref_id = pref_resolved.id if pref_resolved else preferred_model
        if pref_id in attempts:
            has_faster_alt = pref_id in cooldowns and any(mid not in cooldowns for mid in attempts)
            if has_faster_alt:
                if prompt != PROBE:
                    info = cooldowns[pref_id]
                    why_skip = f"took {info.get('elapsed', 0):.0f}s" if info.get("reason") == "slow" else "on cooldown"
                    print(f"⏱️  Not pinning {pref_id} ({why_skip}); trying faster model first.", flush=True)
            else:
                attempts.remove(pref_id)
                attempts.insert(0, pref_id)
                if prompt != PROBE:
                    print(f"ℹ️  Preferring {pref_id} (succeeded in preceding step).", flush=True)

    if images and prompt != PROBE:
        # Prefer confirmed image support over an unknown endpoint, preserving order within each group.
        attempts.sort(key=lambda mid: not ((meta := get_model(mid)) and "vision" in abilities(meta)))
    if cooldowns:
        active_attempts = [mid for mid in attempts if mid not in cooldowns]
        cooled_attempts = [mid for mid in attempts if mid in cooldowns]
        if active_attempts:
            only_slow = all(cooldowns[m].get("reason") == "slow" for m in cooled_attempts)
            if only_slow:
                print(f"⏱️  Deferring slow model(s) ({', '.join(cooled_attempts[:3])}); using {active_attempts[0]} first.", flush=True)
            else:
                print(f"⏸️  Deferring cooled-down model(s) ({', '.join(cooled_attempts[:3])}); using {active_attempts[0]} first.", flush=True)
            attempts = active_attempts + cooled_attempts
        elif not all(cooldowns[m].get("reason") == "slow" for m in cooled_attempts):
            print(f"🔁 All eligible models failed a moment ago; retrying {cooled_attempts[0]} within budget.", flush=True)

    if prompt != PROBE and (struggling := [mid for mid in attempts if _unusable_replies[(mid, role)] >= UNUSABLE_REPLY_LIMIT]):
        if others := [mid for mid in attempts if mid not in struggling]:
            print(f"⏭️  {struggling[0]} keeps giving unusable replies; using {others[0]} first.", flush=True)
            attempts = others + struggling

    if response_problem:
        permitted = {m.id for mid in requested_allowlist or [] if (m := get_model(mid))}
        attempts = [mid for mid in dict.fromkeys(attempts)
                    if (not requested_allowlist or mid in permitted)
                    and (meta := get_model(mid)) and runnable_here(meta) and not _out_of_usage(mid)][:None if free_only else 5]  # each paid try costs; free ones are all asked
        if not attempts:
            raise RuntimeError(f"No eligible {role} model is available for this job.")

    def validate_reply(reply: str) -> None:
        payload = json.loads(extract_json_block(reply), strict=False)
        if response_problem and (reason := response_problem(payload)):
            raise ValueError(reason)

    audit = None
    if prompt != PROBE:
        try:
            ready = [candidate for candidate in attempts
                     if (meta := get_model(candidate)) and runnable_here(meta) and not _out_of_usage(candidate)]
        except Exception:
            ready = []  # Availability checks for shadow recommendations are advisory.
        audit = AttemptAudit(LOGS_DIR / "model-attempts.jsonl", role or "general", job_type or "general", ready,
                             job_id=job_id, requested_model=model, workspace=ws_id or None)

    def report(result: str) -> None:
        if audit:
            audit.record(current_model, result, time.monotonic() - started, format_retry=format_retry, usage=spent)

    def call(sent: str, where: Path | None, **options) -> str:
        """One provider call, counted whether or not it answers: retries are part of what the work cost."""
        spent["calls"] += 1
        spent["prompt_chars"] += len(sent)
        spent["est_input_tokens"] += (len(sent) + 2) // 3
        _usage.tokens = _usage.reply = None
        try:
            reply = _run_llm_single(current_model, sent, where, timeout, **options)
            spent["output_chars"] += len(reply or "")
            spent["est_output_tokens"] += (len(reply or "") + 2) // 3
            return reply
        finally:
            if (tokens := getattr(_usage, "tokens", None)) is not None:
                spent["provider_tokens"] = spent.get("provider_tokens", 0) + tokens
                spent["provider_calls"] = spent.get("provider_calls", 0) + 1

    protection = {**({"protected_paths": protected_paths} if protected_paths else {}), **({"report_files": report_files} if report_files else {}),
                  **({"private_files": private_files} if private_files else {})}
    last_error = None
    quota_error = None
    actual_session_id = session_id or str(uuid.uuid4())

    edits_files = role in (ModelRole.BUILDER, ModelRole.DEBUGGER)
    independent_review = role == ModelRole.VERIFIER
    handoff = build_handoff([], cwd=cwd, job_id=job_id, edits_files=edits_files, independent_review=independent_review) if job_id else ""
    instructions, instruction_sources = _instructions(role, prompt, cwd, job_id) if prompt != PROBE else ("", [])
    failed_auth_clis: set[str] = set()
    failed_providers: set[str] = set()  # providers (one key each, behind the same tool) whose key was refused during this call
    retested_sign_ins: set[str] = set()
    attempted_updates: set[str] = set()
    unavailable_clis: set[str] = set()
    opencode_update_attempted = False
    from orchestrator.opencode_providers import quota_group_of
    exhausted_groups: set[str] = set()
    attempted_models: list[str] = []
    attempt_errors: list[tuple[str, str]] = []
    incapable: set[str] = set()
    auth_failed_count = 0
    expanded_auth_fallback = False
    idx = 0
    while True:
        if idx >= len(attempts):
            if (
                not expanded_auth_fallback and not response_problem
                and any(reason != "invalid JSON" for _, reason in attempt_errors)
                and prompt != PROBE and _may_expand(requested_allowlist, record)
            ):
                expanded_auth_fallback = True
                extras = _auth_fallback_models(role, failed_auth_clis, set(attempts), primary_id,
                                               free_only=free_only, avoid_family=avoid_family, needed=needed)
                if extras:
                    if auth_failed_count > 0:
                        print(f"ℹ️  Primary tool sign-in expired or rejected; switching to ready signed-in AI model(s) on this computer: {', '.join(extras[:3])}...")
                    else:
                        print(f"ℹ️  Configured models couldn't finish; switching to ready signed-in AI model(s) on this computer: {', '.join(extras[:3])}...")
                    attempts.extend(extras)
                    continue
            break
        current_model = attempts[idx]
        idx += 1
        group = quota_group_of(current_model)
        if group in exhausted_groups or group == "groq":
            continue
        cli = model_cli(current_model)
        if cli in unavailable_clis:
            continue
        current_meta = get_model(current_model)
        if failed_providers and _provider_of(current_model) in failed_providers:
            print(f"⏭️  Skipping {current_model}: its provider's key was rejected.")
            continue
        if current_meta and failed_auth_clis and (set(current_meta.required_clis) & failed_auth_clis):
            print(f"⏭️  Skipping {current_model}: its tool's sign-in was rejected.")
            continue
        if len(attempted_models) > 0 and _out_of_usage(current_model):  # its tool ran out a moment ago, in this same call
            print(f"⏭️  Skipping {current_model}: {_out_of_usage(current_model).get('reason')}.")
            continue
        attempted_models.append(current_model)
        started = time.monotonic()
        spent: dict[str, Any] = {"calls": 0, "prompt_chars": 0, "output_chars": 0, "est_input_tokens": 0, "est_output_tokens": 0}
        format_retry = False
        fallback_note = "Attempting fallback..." if idx < len(attempts) else "No fallback models remain."
        capture = ToolEventCapture()
        captured_findings = capture.reported  # same list: what the stream confirmed, filled in as chunks arrive

        def _capture_chunk(chunk: str | None) -> None:
            if on_chunk:
                on_chunk(chunk)
            capture.feed(chunk)

        try:
            if attempt_errors:
                prev_model, prev_reason = attempt_errors[-1]
                print(f"🔁 Model handoff: {prev_model} ({prev_reason}) -> {current_model} (previous work preserved).", flush=True)
                handoff = build_handoff(attempt_errors, cwd=cwd, job_id=job_id, edits_files=edits_files, independent_review=independent_review)
            supplied, read_for_it = ("", []) if not job_id else _looked_up(
                current_meta, role, prompt, cwd, (model_context_budget_chars(current_model, role=role).get("budget_chars") or 40_000) - len(prompt))
            supplied = instructions + supplied + permissions.build_note(role, Path(cwd or ROOT))
            capture.inspected.extend(read_for_it)  # Orchestrator read these itself: evidence like a tool's own reads
            attempt_prompt, ctx_stats = budget_prompt_context(
                prompt + supplied, handoff, cwd, role,
                model_id=current_model, job_type=job_type, is_ui=is_ui, complexity=complexity,
            )
            if prompt != PROBE:
                budget_label = str(ctx_stats["budget_chars"]) if ctx_stats["known_budget"] else "unknown"
                print(
                    f"        [context] model={current_model} role={ctx_stats['role']} "
                    f"orig_chars={ctx_stats['orig_chars']} final_chars={ctx_stats['final_chars']} "
                    f"est_tokens=~{ctx_stats['est_tokens']} budget_chars={budget_label} "
                    f"retained={','.join(ctx_stats['retained'][:6]) or 'none'} "
                    f"omitted={','.join(ctx_stats['omitted'][:6]) or 'none'} "
                    f"reason={ctx_stats['reason']} essential_exceeded={ctx_stats['essential_exceeded']}",
                    flush=True,
                )
            if ctx_stats["essential_exceeded"]:
                err_msg = f"Essential context ({ctx_stats['final_chars']} chars) exceeds {current_model} context budget ({ctx_stats['budget_chars']} chars)"
                last_error = RuntimeError(f"Error: {err_msg}; split the job or choose a larger allowed model.")
                attempt_errors.append((current_model, "essential context exceeds window"))
                if idx < len(attempts):
                    print(f"⏭️  {err_msg}; trying larger allowed model...", flush=True)
                    continue
                raise last_error
            spent["context_chars"] = ctx_stats.get("chars_by_category", {})
            if instruction_sources:  # what this attempt was told, or that its window had no room for it
                spent["instructions"] = [] if "instructions" in ctx_stats["omitted"] else instruction_sources
            raw_output = call(attempt_prompt, cwd, role=role, session_id=session_id, images=images, on_chunk=_capture_chunk if (on_chunk or job_id) else None, **protection, **({"web": True} if web else {}), **({"raw": True} if raw else {}))
            full_reply = getattr(_usage, "reply", None) or raw_output
            
            # A review is the answer. A model that returns nothing (a rate limit that came back as silence, a model too small for the
            # prompt) hasn't reviewed anything: try the next one, instead of accepting no review.
            if role == ModelRole.REVIEWER and prompt != PROBE and not str(full_reply or "").strip():
                print(f"⚠️  {current_model} returned an empty {role} response. {fallback_note}")
                last_error = RuntimeError(f"Error: {current_model} returned an empty {role} response.")
                attempt_errors.append((current_model, "returned an empty response"))
                report("empty_response")
                if on_chunk:
                    on_chunk(None)
                continue

            # Validation: if role expects JSON, verify we have it but DO NOT overwrite raw_output
            if role in [ModelRole.PLANNER, ModelRole.BUILDER, ModelRole.DEBUGGER, ModelRole.VERIFIER]:
                try:
                    validate_reply(raw_output)
                    _unusable_replies.pop((current_model, role), None)
                except ValueError as exc:
                    _unusable_replies[(current_model, role)] += 1
                    if response_problem and len(attempted_models) > 1:
                        report("invalid_json")
                        last_error = RuntimeError(f"{current_model}: {exc}")
                        attempt_errors.append((current_model, str(exc)[:160]))
                        continue
                    format_retry = True
                    repair = format_repair_prompt(prompt, full_reply, role) if isinstance(exc, json.JSONDecodeError) else None
                    if repair:
                        print(f"⚠️  {current_model}'s reply wasn't valid JSON. Asking it to reformat the reply; the work isn't redone...")
                        if on_chunk:
                            on_chunk(None)
                        try:
                            # An empty folder to work in, and the project read-only: a formatting request can change nothing.
                            with tempfile.TemporaryDirectory(prefix="orchestrator-reformat-") as scratch:
                                repaired = extract_json_block(call(repair, Path(scratch), session_id=session_id, raw=True,
                                                                   protected_paths=[Path(cwd or ROOT), *(protected_paths or [])]))
                            if not json.loads(repaired, strict=False):
                                raise ValueError("the reply holds no result")
                            validate_reply(repaired)
                            raw_output = repaired
                        except (ValueError, RuntimeError) as bad:
                            print(f"        [retry] Reformatting didn't work ({str(bad)[:160]}); asking for the answer again.")
                            repair = None
                    if not repair:
                        # Agentic models often do the work, then write the answer to a file or describe it in prose.
                        # Ask the SAME model once to restate it as plain JSON before moving on to another model;
                        # with only one model allowed (a free-only setup) there is no other to move on to.
                        problem = f"returned an unusable {role} response: {exc}" if response_problem else "produced invalid JSON"
                        print(f"⚠️  {current_model} {problem.rstrip('.')}. Asking for a corrected response...")
                        if on_chunk:
                            on_chunk(None)
                        try:
                            corr_prompt, corr_stats = budget_prompt_context(
                                attempt_prompt + JSON_REMINDER + (f"\nCorrect this problem: {exc}" if response_problem else ""),
                                "", cwd, role, model_id=current_model, job_type=job_type, is_ui=is_ui, complexity=complexity, correction=True,
                            )
                            if corr_stats["essential_exceeded"]:
                                err_msg = f"Essential context ({corr_stats['final_chars']} chars) exceeds {current_model} correction budget ({corr_stats['budget_chars']} chars)"
                                last_error = RuntimeError(f"Error: {err_msg}; split the job or choose a larger allowed model.")
                                attempt_errors.append((current_model, "essential context exceeds correction window"))
                                if idx < len(attempts):
                                    print(f"⏭️  {err_msg}; trying larger allowed model...", flush=True)
                                    continue
                                raise last_error
                            raw_output = call(corr_prompt, cwd, role=role, session_id=session_id, images=images, on_chunk=on_chunk, **protection)
                            validate_reply(raw_output)
                        except ValueError as exc2:
                            reason = f"returned an unusable {role} response" if response_problem else "produced invalid JSON"
                            print(f"⚠️  {current_model} {reason}: {exc2} {fallback_note}")
                            # The headline comes first and starts with "Error:", which is the line summarize_cli_error picks. Otherwise
                            # the person is told only "Expecting value: line 1 column 1", with no model and no hint it was the answer's format.
                            last_error = RuntimeError(f"Error: {current_model} {reason} ({exc2}).")
                            attempt_errors.append((current_model, str(exc2)[:160] if response_problem else "invalid JSON"))
                            report("invalid_json")
                            if on_chunk:
                                on_chunk(None)
                            continue

            # Clear any prior recorded failure for this model now that it answered cleanly.
            try:
                from orchestrator.project_chat import load_checks, record_check
                if load_checks().get(current_model, {}).get("ok") is False:
                    record_check(current_model, True)
            except Exception:
                pass

            # Return the full raw output so callers see research/thoughts
            report("response_accepted")
            if prompt != PROBE:
                print(
                    f"        [efficiency] model={current_model} attempts={len(attempted_models)} "
                    f"prompt_chars={len(attempt_prompt)} duration={time.monotonic() - started:.1f}s "
                    f"cooldown_deferred={len(cooldowns) if cooldowns else 0}",
                    flush=True,
                )
            if job_id:
                _persist_handoff_checkpoint(
                    job_id, cwd, succeeded_model=current_model, role=role,
                    findings=captured_findings, inspected=capture.inspected, raw_output=raw_output,
                )
            if audit:
                audit.finish(current_model)
            return raw_output, current_model, actual_session_id
        except LLMTimeoutError as exc:
            report("timeout")
            attempt_errors.append((current_model, "timed out"))
            _persist_handoff_checkpoint(job_id, cwd, failed_attempt=attempt_errors[-1], findings=captured_findings, inspected=capture.inspected)
            if on_chunk:
                on_chunk(None)
            print(f"⚠️  {current_model} timed out. {fallback_note}")
            last_error = exc
            continue
        except LLMRabbitHoleError as exc:
            report("error")
            attempt_errors.append((current_model, exc.failed_approach))
            _persist_handoff_checkpoint(job_id, cwd, failed_attempt=attempt_errors[-1], findings=captured_findings, inspected=capture.inspected)
            if on_chunk:
                on_chunk(None)
            print(f"🛑  {current_model} stopped in rabbit hole ({exc.reason}). {fallback_note}")
            last_error = exc
            continue
        except RuntimeError as exc:
            if on_chunk:
                on_chunk(None)
            err_str = str(exc)
            if cli and ai_tool_updates.version_error(err_str):
                update_detail = ""
                if cli not in attempted_updates:
                    attempted_updates.add(cli)
                    opencode_update_attempted = cli == "opencode" or opencode_update_attempted
                    print(f"{cli} needs an update. Updating it and retrying this model...", flush=True)
                    if cli == "opencode":
                        updated = upgrade_opencode()
                    else:
                        updated, detail = ai_tool_updates.update_tool(cli)
                        update_detail = detail if not updated else ""
                        print(detail, flush=True)
                    if updated:
                        attempted_models.pop()
                        idx -= 1
                        continue
                unavailable_clis.add(cli)
                report("unavailable")
                attempt_errors.append((current_model, summarize_cli_error(err_str)))
                last_error = RuntimeError(f"{err_str}\n{update_detail}") if update_detail else exc
                print(f"{cli} is still unavailable. Trying other allowed models.", flush=True)
                continue
            summary = summarize_cli_error(err_str) or "provider returned no output"
            if usage_limits.detect(err_str):
                report("quota")
                if group and not usage_limits.one_model_only(current_model, err_str):
                    exhausted_groups.add(group)
                # Its allowance is used up: left out (every job; this tool's whole family, unless the limit is this model's alone)
                # until it resets, then back by itself.
                quota_reason = "out of usage"
                try:
                    from orchestrator.project_chat import record_out_of_usage
                    hold = record_out_of_usage(current_model, err_str)
                    quota_reason = str(hold.get("reason") or quota_reason)
                except Exception:
                    pass
                print(f"⏸️  {current_model} is {quota_reason}.", flush=True)
                attempt_errors.append((current_model, quota_reason))
                _persist_handoff_checkpoint(job_id, cwd, failed_attempt=attempt_errors[-1], findings=captured_findings, inspected=capture.inspected)
                quota_error = exc
                last_error = exc
                continue
            if current_meta and (missing := capability_checks.refused(summary)):
                # Not a passing failure: this model can't do this kind of work, so it isn't asked again here, by this job or another.
                capability_checks.note_lacking(current_meta, missing, summary)
                report("incapable")
                incapable.add(current_model)
                attempt_errors.append((current_model, summary[:80]))
                print(f"⏭️  {current_model} can't {capability_checks.WORDS[missing[0]]}. {fallback_note}", flush=True)
                last_error = exc
                continue
            unusable, key_rejected = is_unusable_model_error(err_str)
            expired = key_rejected and is_expired_sign_in(err_str)
            if expired and not response_problem and current_model not in retested_sign_ins:
                retested_sign_ins.add(current_model)
                print(f"🔁 {current_model}'s sign-in had expired. Trying it once more...", flush=True)
                emit_progress("retry", model=current_model, reason="Sign-in expired", scheduled=True)
                time.sleep(SIGN_IN_RETRY_AFTER)
                attempted_models.pop()
                idx -= 1
                continue
            if unusable:
                try:
                    from orchestrator.project_chat import record_model_failure
                    record_model_failure(current_model, summary, key_rejected=key_rejected, expired=expired)
                except Exception:
                    pass
                if key_rejected:
                    auth_failed_count += 1
                    if group:
                        exhausted_groups.add(group)
                    elif _provider_of(current_model):  # one provider's key behind a shared tool: the tool's other providers are fine
                        failed_providers.add(_provider_of(current_model))
                    elif current_meta:
                        failed_auth_clis.update(current_meta.required_clis)
            if not unusable:
                try:
                    from orchestrator import project_chat
                    if project_chat.looks_unreachable(f"{summary} {err_str[:400]}"):  # counted: a service that never answers is called down
                        project_chat.record_check(current_model, False, summary)
                except Exception:
                    pass
            report("auth" if key_rejected else "unavailable" if unusable else "provider_busy" if UPSTREAM_REPEATED in err_str else "execution_error")
            attempt_errors.append((current_model, summary[:80]))
            _persist_handoff_checkpoint(job_id, cwd, failed_attempt=attempt_errors[-1], findings=captured_findings, inspected=capture.inspected)
            print(f"⚠️  {current_model} failed ({summary}). {fallback_note}")
            last_error = exc
            continue
        except Exception as exc:
            report("execution_error")
            attempt_errors.append((current_model, (summarize_cli_error(str(exc)) or str(exc))[:80]))
            _persist_handoff_checkpoint(job_id, cwd, failed_attempt=attempt_errors[-1], findings=captured_findings, inspected=capture.inspected)
            if on_chunk:
                on_chunk(None)
            print(f"⚠️  {current_model} failed ({exc}). {fallback_note}")
            last_error = exc
            continue

    if audit:
        audit.finish(None)
    if attempt_errors and {model_id for model_id, _ in attempt_errors} <= incapable:  # each was asked, and each turned out unable
        raise capability_checks.NoCapableModel(capability_checks.explain(needed, role, allowed_models or sorted(incapable), free_only, _ready_ids()))
    if opencode_update_attempted and attempt_errors:
        causes = []
        for model_id, reason in attempt_errors:
            if model_id.startswith("opencode/") and OPENCODE_VERSION_ERROR.search(reason):
                cause = "OpenCode needs an update"
            elif model_id.startswith("deepseek") and reason == "invalid JSON":
                cause = "DeepSeek returned invalid JSON"
            else:
                break  # Preserve other errors, including quota reset times, for recovery.
            if cause not in causes:
                causes.append(cause)
        else:
            raise RuntimeError(f"No model could answer. {'; '.join(causes)}. See the run log for details." + (f" Not asked: {'. '.join(skipped)}." if skipped else ""))
    # When the first of those asked is back: a job waiting for one resumes by itself then.
    limits = left_out(attempted_models, []) if quota_error is not None else []
    if (len(attempt_errors) > 1 and len({reason for _, reason in attempt_errors}) == 1
            and (quota_error is None or quota_error is last_error)):
        reason = summarize_cli_error(str(last_error))
        raise RuntimeError(
            f"{len(attempt_errors)} AI models were tried, but each returned an error. "
            f"{reason} See the run output for individual attempts." + (f" Not asked: {'. '.join(skipped)}." if skipped else "")
            + (f" Limits: {'. '.join(limits)}." if limits else "")
        )
    if len(attempt_errors) > 1:
        tried = ", ".join(f"{model_id} ({reason})" for model_id, reason in attempt_errors)
    else:
        tried = ", ".join(attempted_models) or primary_id
    last = summarize_cli_error(str(last_error)) if last_error is not None else "none of them was asked (each is left out until it is fixed)"
    error_message = f"No model could answer (tried: {tried}). Last error: {last}"
    if quota_error is not None and quota_error is not last_error:
        error_message += f" Earlier usage error: {summarize_cli_error(str(quota_error))}"
    if skipped:
        error_message += f" Not asked: {'. '.join(skipped)}."
    if limits:
        error_message += f" Limits: {'. '.join(limits)}."
    raise RuntimeError(error_message)


import selectors

def image_args(cmd_base: str, images: list[Path] | None) -> str:
    """Flags that let a model CLI see screenshots: attached where the CLI can attach images, otherwise their folder is
    opened to its file tools (the prompt lists the paths). CLIs without either (Ollama) get nothing and the prompt
    asks the model to say it couldn't look."""
    if not images:
        return ""
    files = [shlex.quote(str(p)) for p in images]
    folders = sorted({shlex.quote(str(Path(p).parent)) for p in images})
    program = cmd_base.split(" ", 1)[0]
    if program == "codex":
        return "".join(f" -i {f}" for f in files)
    if program == "opencode":
        return "".join(f" -f {f}" for f in files)
    if program in ("claude", "agy"):
        return "".join(f" --add-dir {d}" for d in folders)
    if " --prompt - " in cmd_base:  # the Gemini CLI
        return "".join(f" --include-directories {d}" for d in folders)
    return ""


def web_capable(model: str) -> bool:
    """Can this model look things up on the web when asked (`web=True`)? Claude Code and the Gemini CLI can; the others answer from memory."""
    m_meta = get_model(model)
    model_id = m_meta.id if m_meta else model
    if model_id.startswith("gemini-") or model_id == "gemini" or (m_meta and m_meta.family == "gemini"):
        return preferred_cli("gemini") != "agy"
    if model_id.startswith("claude-") or model_id == "claude":
        return True
    return False


def _claude_edit_mode(role: str | None) -> str:
    """Claude Code in print mode refuses file edits unless something allows them, so a builder or debugger would finish having
    written nothing. Those two roles may edit files (as the other CLIs' builders already can); every other role stays read-only."""
    return " --permission-mode acceptEdits" if role in (ModelRole.BUILDER, ModelRole.DEBUGGER) else ""


@functools.lru_cache(maxsize=1)
def _codex_exec_auto_flag() -> str:
    """Return the auto-approve workspace-write flag supported by the installed `codex exec` (`--approve-for-me` in 0.171+, `--full-auto` on older CLIs)."""
    try:
        res = subprocess.run(["codex", "exec", "--help"], capture_output=True, text=True, timeout=5)
        help_text = (res.stdout or "") + "\n" + (res.stderr or "")
        if "--approve-for-me" in help_text:
            return "--approve-for-me"
        if "--full-auto" in help_text:
            return "--full-auto"
    except (OSError, subprocess.SubprocessError):
        pass
    return "--approve-for-me"


def get_llm_command(model: str, prompt_file: str, role: str | None = None, session_id: str | None = None, images: list[Path] | None = None, web: bool = False) -> str:
    # Resolve actual model ID
    m_meta = get_model(model)
    model_id = m_meta.id if m_meta else model

    # Use api_model_id if set (e.g. gpt-5.5-medium maps to gpt-5.5)
    cli_model_id = m_meta.api_model_id if m_meta and m_meta.api_model_id else model_id

    # Codex refuses to run outside a Git repository it trusts. A question asked from Ask AI or a job's chat runs in an empty
    # scratch folder on purpose (so the model can't change the project), so the check is skipped; inside a repository it
    # changes nothing.
    if model_id == "codex":
        cmd_base = "codex exec --skip-git-repo-check"
        if role in [ModelRole.BUILDER, ModelRole.DEBUGGER]:
            cmd_base += f" {_codex_exec_auto_flag()}"
    elif model_id.startswith(("gpt-5", "gpt-6")) or (m_meta and m_meta.family == "openai" and "codex" in m_meta.required_clis):
        cmd_base = f"codex exec --model {cli_model_id}"
        if m_meta and m_meta.reasoning_effort:
            cmd_base += f" -c model_reasoning_effort={m_meta.reasoning_effort}"
        cmd_base += " --skip-git-repo-check"
        if role in [ModelRole.BUILDER, ModelRole.DEBUGGER]:
            cmd_base += f" {_codex_exec_auto_flag()}"
    elif model_id.startswith("gemini-") or (m_meta and m_meta.family == "gemini"):
        provider_cli = preferred_cli("gemini")
        # Safe Agentic Planning: Allow read/search/docs servers for intelligence, 
        # but hide mutating/heavy servers (maestro, XcodeBuildMCP, ssh-manager, github) 
        # to prevent recursive loops and security blocks that cause hangs.
        safe_servers = "context7,exa,swiftlens"
        safe_tools = "read_file,grep_search,glob"
        if role in [ModelRole.BUILDER, ModelRole.DEBUGGER]:
            safe_tools += ",replace,write_file"
        if web:
            safe_tools += ",google_web_search,web_fetch"
        if provider_cli == "agy":
            # No --conversation: agy reads it as "resume an existing conversation by ID", so the fresh id every call gets
            # made it fail at once ("conversation ... not found"). agy can't start one under an id we choose; each call
            # carries its whole prompt anyway.
            cmd_base = f"agy --model {shlex.quote(cli_model_id)} --dangerously-skip-permissions"
        else:
            cmd_base = f"{provider_cli} --model {shlex.quote(cli_model_id)} --skip-trust --prompt - --yolo --allowed-mcp-server-names {safe_servers} --allowed-tools {safe_tools} --raw-output --accept-raw-output-risk"
            if session_id:
                cmd_base += f" --session-id {session_id}"
    elif model_id == "gemini":
        provider_cli = preferred_cli("gemini")
        if provider_cli == "agy":
            cmd_base = "agy --dangerously-skip-permissions"  # no --conversation: see above
        else:
            safe_servers = "context7,exa,swiftlens"
            safe_tools = "read_file,grep_search,glob"
            if role in [ModelRole.BUILDER, ModelRole.DEBUGGER]:
                safe_tools += ",replace,write_file"
            if web:
                safe_tools += ",google_web_search,web_fetch"
            cmd_base = f"{provider_cli} --skip-trust --prompt - --yolo --allowed-mcp-server-names {safe_servers} --allowed-tools {safe_tools} --raw-output --accept-raw-output-risk"
            if session_id:
                cmd_base += f" --session-id {session_id}"
    elif model_id.startswith("claude-"):
        cmd_base = f"claude -p --model {model_id}{_claude_edit_mode(role)}"
        if session_id:
            cmd_base += f" --session-id {session_id}"
        if web:
            cmd_base += ' --allowedTools "WebSearch,WebFetch"'
    elif model_id == "claude":
        cmd_base = f"claude -p --model claude-sonnet-4-6{_claude_edit_mode(role)}"
        if session_id:
            cmd_base += f" --session-id {session_id}"
        if web:
            cmd_base += ' --allowedTools "WebSearch,WebFetch"'
    elif model_id == "deepseek":
        cmd_base = _ollama_command("deepseek-coder", prompt_file)
    elif model_id.startswith("ollama/"):
        cmd_base = _ollama_command(model_id.removeprefix("ollama/"), prompt_file)
    elif m_meta and ("ollama" in m_meta.required_clis or m_meta.family == "ollama" or m_meta.family == "qwen"):
        cmd_base = _ollama_command(model_id, prompt_file)
    elif model_id == "copilot":
        cmd_base = "copilot -s --no-ask-user --no-color --allow-all"  # it can't ask here; the boundary limits it, not its own list
    # OpenCode: pass --auto so a headless job doesn't stall waiting for a human to approve a tool
    # call (the same auto-accept posture gemini/agy/pool already run with via --yolo/--unsafe-auto-allow).
    elif model_id.startswith("opencode/"):
        cmd_base = f"opencode run --model {shlex.quote(model_id)} --auto"
    elif model_id == "opencode":
        cmd_base = "opencode run --model opencode/big-pickle --auto"
    elif m_meta and m_meta.family == "opencode":
        route = model_id if "/" in model_id else f"opencode/{model_id}"
        cmd_base = f"opencode run --model {shlex.quote(route)} --auto"
    elif model_id.startswith(("kilo/", "kilo-auto/")) or model_id == "kilo" or (m_meta and m_meta.family == "kilo"):
        route = "kilo-auto/free" if model_id == "kilo" else model_id
        cmd_base = f"kilo run --model {shlex.quote(route)} --auto"
    elif model_id == "hermes" or (m_meta and m_meta.family == "hermes"):
        cmd_base = "hermes chat --query-file - -Q"  # refused before it starts (permissions._OUTSIDE)
    elif model_id == "muse" or (m_meta and m_meta.family == "muse"):
        cmd_base = f"muse exec --yolo --prompt-file {shlex.quote(prompt_file)}"
        return f"{cmd_base}{image_args(cmd_base, images)}"
    else:
        cmd_base = f"{model_id}"

    cmd_base = _apply_yolo_choice(cmd_base)
    return f'cat "{shlex.quote(prompt_file)}" | {cmd_base}{image_args(cmd_base, images)}'


def _ollama_command(model: str, prompt_file: str) -> str:
    """`ollama run` for a prompt that fits Ollama's default window. A longer one would silently lose its beginning (for Ask AI, the
    whole project), so it goes through the API, which can ask for a bigger window (see orchestrator/ollama_api.py)."""
    from orchestrator import ollama_api
    model = str(model or "").removeprefix("ollama/")
    try:
        size = os.path.getsize(prompt_file)
    except OSError:
        size = 0
    if size <= ollama_api.RUN_MAX_CHARS:
        return f"ollama run {shlex.quote(model)} --nowordwrap"
    return f"{shlex.quote(sys.executable)} -P -m orchestrator script ollama_generate.py --model {shlex.quote(model)}"


def _apply_yolo_choice(cmd_base: str) -> str:
    """Drop the tool's auto-approve flag when the owner turned YOLO off for it on the AI tools page."""
    from orchestrator.ai_providers import YOLO_FLAGS, yolo_on, without_yolo
    cli = cmd_base.split(" ", 1)[0]
    if cli not in YOLO_FLAGS:
        return cmd_base
    try:
        from common import read_json
        settings = read_json(CONFIG_DIR / "settings.json") if (CONFIG_DIR / "settings.json").exists() else {}
    except Exception:
        settings = {}
    return cmd_base if yolo_on(settings, cli) else without_yolo(cmd_base, cli)


def get_llm_env(model: str = "") -> dict[str, str]:
    """Returns the environment dictionary with common CLI paths added to PATH and keys from settings."""
    from orchestrator.free_gateways import GATEWAYS, approved
    gateway = GATEWAYS.get(model.partition("/")[0])
    env = os.environ.copy()
    for other in GATEWAYS.values():
        if other != gateway:
            env.pop(other.env, None)
    env["GEMINI_CLI_TRUST_WORKSPACE"] = "true"
    env["ANTIGRAVITY_CLI_TRUST_WORKSPACE"] = "true"
    env["AGY_CLI_TRUST_WORKSPACE"] = "true"
    
    # Load keys from settings.json as fallbacks
    try:
        from common import read_json
        settings_path = CONFIG_DIR / "settings.json"
        if settings_path.exists():
            settings = read_json(settings_path)
            
            # Map of setting_key -> env_var_name
            key_map = {
                "gemini_api_key": "GEMINI_API_KEY",
                "anthropic_api_key": "ANTHROPIC_API_KEY",
                "codex_api_key": "CODEX_API_KEY",
                "openai_api_key": "OPENAI_API_KEY",
                "ollama_api_key": "OLLAMA_API_KEY",
                "ollama_host": "OLLAMA_HOST",
                "openrouter_api_key": "OPENROUTER_API_KEY",
                "groq_api_key": "GROQ_API_KEY",
            }
            
            if gateway:
                key_map[gateway.setting] = gateway.env
            for s_key, e_var in key_map.items():
                if e_var not in env and settings.get(s_key):
                    env[e_var] = settings[s_key]
            if "GOOGLE_GENERATIVE_AI_API_KEY" not in env and env.get("GEMINI_API_KEY"):
                env["GOOGLE_GENERATIVE_AI_API_KEY"] = env["GEMINI_API_KEY"]
    except:
        pass

    if gateway and (not approved(model) or not env.get(gateway.env)):
        raise RuntimeError(f"Connect {gateway.name} and choose a supported free model.")

    # Ensure common CLI paths are in PATH, especially for remote SSH workers
    paths = env.get("PATH", "").split(os.pathsep)
    extra_paths = [
        "/opt/homebrew/bin",
        "/usr/local/bin",
        str(Path.home() / ".local" / "bin"),
    ]
    for p in extra_paths:
        if p not in paths:
            paths.insert(0, p)
    env["PATH"] = os.pathsep.join(paths)
    return env


def _claude_plugin_warnings(model: str, cwd: Path) -> list[str]:
    """Why a Claude Code call in `cwd` might never answer (a project plugin in a macOS-protected folder), said before it starts.
    Never raises: a warning must not stop the call it is about."""
    if not (model.startswith("claude-") or model == "claude"):
        return []
    try:
        from orchestrator import claude_plugins
        return [claude_plugins.describe(f) for f in claude_plugins.findings(cwd)]
    except Exception:
        return []


def _run_llm_single(model: str, prompt: str, *args, **kwargs) -> str:
    """One AI call, holding one of its subscription's slots while it runs (ai_slots), so parallel tasks don't trip the
    provider's rate limit."""
    from orchestrator import ai_slots
    with ai_slots.slot(model):
        return _run_llm_single_unlimited(model, prompt, *args, **kwargs)


def _run_llm_single_unlimited(model: str, prompt: str, cwd: Path | None = None, timeout: int = 300, role: str | None = None, session_id: str | None = None, images: list[Path] | None = None, protected_paths: list[Path] | None = None, web: bool = False, raw: bool = False, on_chunk: Callable[[str], None] | None = None, report_files: list[Path] | None = None, private_files: list[Path] | None = None) -> str:
    source = os.environ.get("AI_REQUEST_SOURCE")
    if source:
        prompt = f"[SOURCE: {source}]\n\n{prompt}"

    with tempfile.NamedTemporaryFile("w", delete=False, suffix=".md", encoding="utf-8") as f:
        f.write(prompt)
        prompt_file = f.name

    actual_session_id = session_id or str(uuid.uuid4())
    cmd = get_llm_command(model, prompt_file, role=role, session_id=actual_session_id, images=images, web=web)
    from orchestrator import local_references, permissions
    local = local_references.named_in(prompt, cwd or ROOT)
    try:
        cmd = permissions.enforce(local_references.opened(cmd, local), role, Path(cwd or ROOT), [*(protected_paths or []), *local],
                                  report_files, private_files)
        env = permissions.environment(get_llm_env(model))
    except RuntimeError:
        os.remove(prompt_file)
        raise

    prompt_chars = len(prompt)
    print(f"      - Running LLM ({model}, timeout={timeout}s)...", flush=True)
    print(f"        [input] Sending {prompt_chars} chars of prompt context", flush=True)
    for warning in _claude_plugin_warnings(model, cwd or ROOT):
        print(f"        [warning] {warning}", flush=True)

    stdout_chunks = []
    stderr_chunks = []
    last_milestone = "Sending prompt"

    # The supervisor owns the model's process group and watches a pipe held by
    # this caller. Even SIGKILL closes that pipe and stops an abandoned model.
    watch_read, watch_write = os.pipe()
    try:
        process = subprocess.Popen(
            [sys.executable, "-P", str(Path(__file__).with_name("llm_supervisor.py")), str(watch_read), cmd],
            cwd=str(cwd or ROOT), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=env, start_new_session=True, pass_fds=(watch_read,),
        )
    except BaseException:
        os.close(watch_write)
        if os.path.exists(prompt_file):
            os.remove(prompt_file)
        raise
    finally:
        os.close(watch_read)

    def stop_call() -> None:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            process.kill()
        try:
            process.wait(timeout=5)   # reap it: a killed child left unwaited stays a zombie until this process exits
        except subprocess.TimeoutExpired:
            pass

    sel = selectors.DefaultSelector()
    sel.register(process.stdout, selectors.EVENT_READ)
    sel.register(process.stderr, selectors.EVENT_READ)
    out_fd, err_fd = process.stdout.fileno(), process.stderr.fileno()
    decoders = {fd: codecs.getincrementaldecoder("utf-8")(errors="replace") for fd in (out_fd, err_fd)}
    partial = {out_fd: "", err_fd: ""}

    import time
    start_time = time.monotonic()
    start_wall = time.time()
    last_activity = start_time
    last_meaningful_activity = start_time
    productive_events = 0
    recent_stderr: list[str] = []
    last_heartbeat = start_time
    last_opencode_log_check = start_time
    is_opencode = model_cli(model) == "opencode"
    opencode_offsets = _opencode_log_offsets() if is_opencode else {}
    exited_at = None
    is_dev_console = os.environ.get("AI_REQUEST_SOURCE") == "dev_console"

    # Initialize stylized progress indicator
    thinking_label = "Thinking"
    if prompt_chars > 100000:
        thinking_label = f"Deep Reasoning: Large Context ({prompt_chars} chars)... Please wait."
    elif model.startswith("gemini-3.1") or model.startswith("gpt-5.5") or model.startswith("claude-opus") or "qwen" in model.lower():
        thinking_label = "Thinking: Deep Reasoning model active"
    indicator = ProgressIndicator(label=thinking_label, hint="Ctrl-C to cancel")
    def _code_state() -> str | None:
        from orchestrator import builder_check
        return builder_check.tree_fingerprint(Path(cwd), content=True)

    detector = LoopTroubleDetector(start_time=start_wall, fingerprint=_code_state if cwd else None)
    stderr_noise = [
        "Ripgrep is not available",
        "MCP issues detected",
        "Prompt with name",
        "Tool with name",
        "registered. Overwriting",
        "DeprecationWarning",
        "AssignCodingAgent",
        "issue_to_fix_workflow",
        "exec /bin/zsh",
        "succeeded in 0ms",
        "no such file or directory: /Users",
        "sed -n",
        "stat -f",
        "find ai/output",
        "tokens used",
        "Received",
        "chars in",
        "codex",
        "connectors are disabled",
        "conversation \""
    ]

    def handle_line(line: str, from_stdout: bool) -> None:
        nonlocal last_milestone, last_meaningful_activity, productive_events
        now_mono = time.monotonic()
        line_notices = detector.record_line(line, now=time.time())
        if line_notices:
            indicator.clear()
            for notice in line_notices:
                print(f"\n{notice}\n", flush=True)
        rabbit_reason = detector.should_stop_rabbit_hole()
        if rabbit_reason:
            indicator.clear()
            stop_call()
            full_stdout = "".join(stdout_chunks)
            full_stderr = "".join(stderr_chunks)
            append_log(f"llm-{model}", (
                f"PROMPT:\n{prompt}\n\nMODEL: {model}\nCMD: {cmd}\nSESSION_ID: {actual_session_id}\nRETURN CODE: RABBIT_HOLE ({rabbit_reason})\n\n"
                f"STDOUT:\n{full_stdout}\n\nSTDERR:\n{full_stderr}\n"))
            raise LLMRabbitHoleError(
                model=model, reason=rabbit_reason, duration=time.monotonic() - start_time,
                input_chars=prompt_chars, output_chars=len(full_stdout), last_milestone=last_milestone,
                attempted=(detector.stagnation_evidence() or {}).get("attempted"),
            )
        resource_reason = detector.should_stop_resource_failure()
        if resource_reason:
            # The provider is failing, not the agent looping: an ordinary provider error, so model fallback handles it
            # and it never counts as the work's stagnation.
            indicator.clear()
            stop_call()
            raise RuntimeError(f"{model} failed: {resource_reason}")
        if from_stdout:
            stdout_chunks.append(line)
            s_out = line.strip()
            is_spinner_out = bool(re.match(r"^[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏]\s*(?:Thinking|Working|Waiting)|^Ctrl-C to (?:abort|cancel)", s_out))
            is_structured_out = s_out.startswith(("{", "}", "[", "]", "mcp:", "[progress]", "[task-run]", "[task-attempt]", "[spec]", "Running:", "Updated ", "Created ", "Edited "))
            if s_out and not is_spinner_out:
                if is_structured_out or s_out not in recent_stderr:
                    if not is_structured_out:
                        recent_stderr.append(s_out)
                        if len(recent_stderr) > 8:
                            recent_stderr.pop(0)
                    last_meaningful_activity = now_mono
                if is_structured_out:
                    productive_events += 1
            indicator.label = f"Generating ({len(stdout_chunks)} lines received)"
            if len(stdout_chunks) % 15 == 0:
                indicator.clear()
                last_milestone = f"Received {len(stdout_chunks)} lines"
                print(f"        [progress] received {len(stdout_chunks)} lines of response...", flush=True)
            return
        stderr_chunks.append(line)
        s_line = line.strip()
        is_spinner = bool(re.match(r"^[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏]\s*(?:Thinking|Working|Waiting)|^Ctrl-C to (?:abort|cancel)", s_line))
        if s_line and not is_spinner and not any(n.lower() in s_line.lower() for n in stderr_noise):
            if s_line not in recent_stderr:
                recent_stderr.append(s_line)
                if len(recent_stderr) > 8:
                    recent_stderr.pop(0)
                last_meaningful_activity = now_mono
                if re.search(r"\b(?:mcp:|Running:|Updated |Created |Edited |PASS|FAIL|error:|warning:)", s_line, re.I):
                    productive_events += 1
            indicator.clear()
            print(f"        [stderr] {colorize_diff_line(s_line)}", flush=True)
            indicator.label = "Thinking (Active stderr)"

    def give_up(reason: str, limit: int) -> None:
        indicator.clear()
        stop_call()
        full_stdout = "".join(stdout_chunks)
        full_stderr = "".join(stderr_chunks)
        append_log(f"llm-{model}", (
            f"PROMPT:\n{prompt}\n\nMODEL: {model}\nCMD: {cmd}\nSESSION_ID: {actual_session_id}\nRETURN CODE: TIMEOUT\n\n"
            f"STDOUT:\n{full_stdout}\n\nSTDERR:\n{full_stderr}\n"))
        raise LLMTimeoutError(model=model, timeout=limit, duration=time.monotonic() - start_time, input_chars=prompt_chars,
                              output_chars=len(full_stdout), last_milestone=f"{reason} (Last: {last_milestone})")

    # Two limits: `timeout` with no output at all, and a hard cap on the whole call (output such as tool chatter on stderr
    # resets the first, so on its own a call could run forever). Before ANY output arrives, use a tighter first-output cap.
    idle_limit = timeout * 2 if is_dev_console else timeout
    first_output_limit = _first_output_limit(idle_limit, model)
    hard_limit = idle_limit * 3
    max_extended_limit = hard_limit + min(300, idle_limit // 2)

    try:
        while True:
            now = time.monotonic()
            no_output_yet = not stdout_chunks and last_meaningful_activity == start_time
            if no_output_yet and now - start_time > first_output_limit:
                give_up(f"No output received within {first_output_limit}s", first_output_limit)
            if now - last_meaningful_activity > idle_limit:
                give_up(f"Stalled for {int(now - last_meaningful_activity)}s", idle_limit)
            if now - start_time > hard_limit:
                # Bounded extension when demonstrably productive work is actively streaming.
                if productive_events >= 10 and (now - last_meaningful_activity) < 60 and (now - start_time) <= max_extended_limit:
                    pass
                else:
                    give_up(f"Still running after {int((now - start_time) // 60)}m", hard_limit)

            # Check time-based loop/stall warnings
            time_notices = detector.check_time_triggers(now=time.time(), last_output_time=time.time() - (now - last_meaningful_activity))
            if time_notices:
                indicator.clear()
                for notice in time_notices:
                    print(f"\n{notice}\n", flush=True)

            indicator.render(last_activity_time=time.time() - (now - last_activity))

            # OpenCode sometimes logs fatal quota/free-limit errors silently and hangs instead of exiting.
            if is_opencode and not stdout_chunks and now - last_opencode_log_check >= 2.0:
                last_opencode_log_check = now
                fatal_err = _find_opencode_fatal_log_error(model, opencode_offsets, since_wall=start_wall)
                if fatal_err:
                    indicator.clear()
                    stop_call()
                    append_log(f"llm-{model}", (
                        f"PROMPT:\n{prompt}\n\nMODEL: {model}\nCMD: {cmd}\nSESSION_ID: {actual_session_id}\n"
                        f"RETURN CODE: OPENCODE_FATAL_LOG_ERROR\n\nSTDERR:\n{fatal_err}\n"
                    ))
                    raise RuntimeError(f"{model} failed: {fatal_err}")

            # A line in the log every minute, so a long call visibly isn't frozen.
            if now - last_heartbeat >= 60:
                last_heartbeat = now
                indicator.clear()
                print(f"        [waiting] {model}: {int((now - start_time) // 60)}m so far, last output {int(now - last_activity)}s ago"
                      f" (gives up after {idle_limit // 60}m with no output, or {hard_limit // 60}m in all)", flush=True)

            # Read whatever is there without waiting for a full line: a tool that writes half a line and pauses
            # must not freeze this loop (and with it the timeouts above).
            for key, _ in sel.select(timeout=0.1):
                fd = key.fileobj.fileno()
                try:
                    data = os.read(fd, 65536)
                except OSError:
                    data = b""
                if not data:
                    sel.unregister(key.fileobj)
                    continue
                last_activity = time.monotonic()
                decoded = decoders[fd].decode(data)
                if fd == out_fd and on_chunk and decoded:
                    on_chunk(decoded)
                text = partial[fd] + decoded
                *lines, partial[fd] = text.split("\n")
                for line in lines:
                    handle_line(line + "\n", fd == out_fd)

            if process.poll() is not None:
                exited_at = exited_at or time.time()
                # Done once both streams are closed (or shortly after exit, if something it started still holds them).
                if not sel.get_map() or time.time() - exited_at > 5:
                    break
        for fd in (out_fd, err_fd):
            final_decoded = decoders[fd].decode(b"", final=True)
            if fd == out_fd and on_chunk and final_decoded:
                on_chunk(final_decoded)
            rest = partial[fd] + final_decoded
            if rest:
                handle_line(rest, fd == out_fd)
    finally:
        os.close(watch_write)
        indicator.clear()
        sel.close()
        for pipe in (process.stdout, process.stderr):
            try:
                pipe.close()
            except OSError:
                pass
        if os.path.exists(prompt_file):
            os.remove(prompt_file)

    duration = time.monotonic() - start_time
    full_stdout = "".join(stdout_chunks)
    full_stderr = "".join(stderr_chunks)
    
    _note_call(cmd, full_stdout, full_stderr)
    print(f"        [output] Received {len(full_stdout)} chars in {duration:.1f}s")

    full_log = (
        f"PROMPT:\n{prompt}\n\n"
        f"MODEL: {model}\n"
        f"CMD: {cmd}\n"
        f"SESSION_ID: {actual_session_id}\n"
        f"RETURN CODE: {process.returncode}\n\n"
        f"STDOUT:\n{full_stdout}\n\n"
        f"STDERR:\n{full_stderr}\n"
    )
    append_log(f"llm-{model}", full_log)

    version_failure = (not full_stdout.strip() and ai_tool_updates.version_error(full_stderr)) or (
        full_stdout.lstrip().lower().startswith("error:") and ai_tool_updates.version_error(full_stdout)
    )
    quiet_error = silent_refusal(process.returncode, full_stdout, full_stderr) if not version_failure else ""
    if process.returncode != 0 or version_failure or quiet_error:
        combined_output = f"{full_stdout}\n{full_stderr}".strip()
        raise RuntimeError(f"{model} failed (code {process.returncode}):\n{combined_output}")

    if raw:
        return re.sub(r'\x1b(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])', '', full_stdout).strip()
    return extract_json_block(full_stdout)
