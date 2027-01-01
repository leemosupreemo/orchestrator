"""Ask AI: a conversation about the whole project, from Home.

Anyone can ask any question about the product or the code without starting a job. Three kinds of AI to ask:

    free      models that cost nothing to run (local models, free hosted ones, a subscription that includes them)
    balanced  good, paid models that aren't the most expensive: most questions
    complex   the strongest models, for hard questions

Which models fall in each comes from the model registry (its quality tier and cost), limited to the ones ready on this
computer. A tier never borrows from another: when none of its models can answer, the person is told, not upgraded quietly.

The model doesn't remember anything between turns. Every question is sent with the project as it is now (product
requirements, attached documents, notes and README, what it is built with, its folder structure and the start of its main
source files, Git history, jobs) and the conversation so far, so any model, of any tier, picked for any turn, knows the same
things. The model runs in an empty folder and can't change anything, so everything it should know is in the prompt. A
project whose requirements aren't written is described by its README, documents and code instead. A local model has a fixed
window, so what is sent is sized to fit it (see ollama_api).

The conversation is saved with the project (shared by its worktrees), so it is there on any device that opens it.
"""
from __future__ import annotations

import json
import re
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable

MAX_MESSAGE_CHARS = 4000
MAX_HISTORY_MESSAGES = 20
MAX_STORED_MESSAGES = 200
MAX_FALLBACKS = 2

TIERS = ("free", "balanced", "complex")
TIER_LABELS = {"free": "Free", "balanced": "Balanced", "complex": "Complex"}
TIER_HINTS = {
    "free": "No cost. Quick questions; answers may be simpler.",
    "balanced": "Good answers at a moderate cost. Right for most questions.",
    "complex": "The strongest models, for hard questions. Costs the most.",
}
# How much of the project goes with each question. Free models tend to have small context windows.
CONTEXT_BUDGET = {"free": 24_000, "balanced": 60_000, "complex": 90_000}

LOOKUP_SHARE = 0.3  # of the context, at most, for what was looked up for the question

LlmFn = Callable[[str, list[str]], tuple[str, str]]  # (prompt, models to try in order) -> (answer, model that answered)


class ChatError(ValueError):
    pass


# --------------------------------------------------------------------------- which models answer

def classify(model: Any) -> str:
    """The tier a model belongs to: free costs nothing; complex is the top quality tier; the rest are balanced."""
    from orchestrator.scripts.model_registry import ModelTier
    if float(getattr(model, "cost_factor", 1.0) or 0.0) == 0.0:
        return "free"
    return "complex" if int(model.tier) == int(ModelTier.EXTREME) else "balanced"


def local_sizes(models: Iterable[Any]) -> dict[str, tuple[float | None, str]]:
    """For the models that run in Ollama on this computer: {id: (billions of parameters, quantization)}, from the server itself.
    The registry labels every one of them "high", including a 1-billion-parameter model; what the server reports is what it is."""
    from orchestrator import ollama_api
    found: dict[str, tuple[float | None, str]] = {}
    for m in models:
        name = ollama_api.model_for(m.id, getattr(m, "required_clis", ()), getattr(m, "family", ""))
        if name:
            found[m.id] = ollama_api.size_of(name)
    return found


def quality_tier(model: Any, size: tuple[float | None, str] | None = None) -> int:
    """How good a model really is, on the registry's scale (1 best .. 4 lowest, 5 below it). A hosted model keeps its label. A local one
    is judged by its size: 20B or more is high, 6B or more middling, 3B or more low, smaller still lower. A heavily squeezed copy
    (2 or 3 bits) is a step worse, and one whose size isn't known isn't trusted with its label."""
    label = int(model.tier)
    if size is None:
        return label
    params, quant = size
    if not params:
        return min(label + 1, 5)
    tier = 2 if params >= 20 else 3 if params >= 6 else 4 if params >= 3 else 5
    if re.match(r"(?i)q[23]_", quant or ""):
        tier += 1
    return min(max(label, tier), 5)


def _band(quality: int) -> int:
    return 0 if quality <= 3 else 1 if quality == 4 else 2  # decent, weak, very weak


def _order(tier: str, models: list[Any], sizes: dict[str, tuple[float | None, str]] | None = None) -> list[Any]:
    """Best first, within the tier: complex by quality; balanced the cheaper of the good ones first. Free is by what each model really
    is (see quality_tier), in bands: decent models first, then weak, then very weak. Inside a band one on this computer comes before
    a hosted one (what is asked, and the project text that goes with it, stays here when a local model is good enough), then
    better, then smaller (quicker)."""
    if tier == "balanced":
        return sorted(models, key=lambda m: (int(m.tier), float(m.cost_factor), m.id))
    if tier == "free":
        sizes = sizes or {}

        def key(m: Any) -> tuple:
            quality = quality_tier(m, sizes.get(m.id))
            return (_band(quality), m.id not in sizes, quality, (sizes.get(m.id) or (0, ""))[0] or 0, m.id)
        from orchestrator import ollama_api
        ordered, seen = [], set()
        for m in sorted(models, key=key):
            name = ollama_api.model_for(m.id, getattr(m, "required_clis", ()), getattr(m, "family", ""))
            name = name.removesuffix(":latest") if name else None
            if name and name in seen:
                continue  # the same model under another id: trying it again after it failed would only fail again
            seen.add(name) if name else None
            ordered.append(m)
        return ordered
    return sorted(models, key=lambda m: (int(m.tier), -float(m.cost_factor), m.id))


# --------------------------------------------------------------------------- is it really there?
# "Ready" means the tool is installed and signed in and its provider lists the model. That isn't the same as the model
# answering: a plan may not include it, a quota may be used up, a provider may list models it then refuses. So each
# model's last real result is kept, from a one-word test question (check_tiers) and from every real question: one that
# failed recently is left out of its tier with the reason, and ones that answered come first.

CHECK_FRESH = 6 * 3600      # how long a model that answered counts as checked
FAIL_HOLD = 30 * 60         # how long one that failed is left out: a sign-in being renewed or a busy provider is often back soon
KEY_HOLD = 24 * 3600        # a rejected API key stays rejected until it is replaced, so it is left out far longer (or until the sign-in file changes)
# A service that has been shut down never says so: its calls just keep failing, each one costing a job a try. So failures are
# counted in a row (the first one's time is kept; one answer clears them), and a model that has failed DOWN_AFTER_FAILS times
# across at least DOWN_AFTER is called unreachable and left out for DOWN_HOLD, then asked once more. Being busy or out of
# allowance is not that (the service answered), so those failures are not counted.
DOWN_AFTER_FAILS = 3
DOWN_AFTER = 24 * 3600
DOWN_HOLD = 7 * 24 * 3600
_ANSWERED_BUT_NO = ("rate limit", "out of quota", "overloaded", "out of usage", "out of requests")
RETRY_AFTER = 4.0          # a check that fails is asked once more before it counts, so a blip doesn't take a model away
PROBE = "Reply with the single word OK."
MAX_PROBES_PER_TIER = 4


def checks_path() -> Path:
    from orchestrator.project_config import user_state_dir
    return user_state_dir() / "model_checks.json"  # the models are this computer's, whichever project asks


_CHECKS_LOCK = threading.Lock()  # the three tiers are checked at once: one read-change-write at a time
_CHECKS_MEMO: tuple[Path, float, dict[str, dict[str, Any]]] | None = None


def _read_checks_unlocked(path: Path) -> dict[str, dict[str, Any]]:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in data.items() if isinstance(v, dict)} if isinstance(data, dict) else {}


def load_checks() -> dict[str, dict[str, Any]]:
    global _CHECKS_MEMO
    path = checks_path()
    try:
        mtime = path.stat().st_mtime
    except OSError:
        mtime = -1.0
    with _CHECKS_LOCK:
        if _CHECKS_MEMO is not None and _CHECKS_MEMO[0] == path and _CHECKS_MEMO[1] == mtime:
            return dict(_CHECKS_MEMO[2])
        parsed = _read_checks_unlocked(path) if mtime >= 0 else {}
        _CHECKS_MEMO = (path, mtime, parsed)
        return dict(parsed)


def _key_hold(check: dict[str, Any]) -> int:
    """How long a refused sign-in or key leaves its models out. An expired token isn't a rejected key (the tool often
    renews it itself), so it is only left out for FAIL_HOLD."""
    return FAIL_HOLD if check.get("expired") else KEY_HOLD


def record_check(model: str, ok: bool, reason: str = "", now: float | None = None, *, expired: bool = False,
                 detail: str = "", help_url: str = "") -> None:
    global _CHECKS_MEMO
    if not model:
        return
    with _CHECKS_LOCK:
        path = checks_path()
        data = _read_checks_unlocked(path)
        before = data.get(model) if isinstance(data.get(model), dict) and not data[model].get("ok") else {}
        at = now or time.time()
        data[model] = {"ok": bool(ok), "reason": "" if ok else (reason or "didn't answer")[:200], "at": at}
        if expired and not ok:
            data[model]["expired"] = True
        if not ok and detail:  # what the provider itself said, and the page it pointed to
            data[model]["detail"] = detail[:240]
        if not ok and help_url:
            data[model]["help_url"] = help_url[:300]
        if not ok:
            fails, first = int(before.get("fails") or 0), float(before.get("first_failed") or 0)
            if not _answered_but_no(reason):
                fails, first = fails + 1, first or at
            if fails:
                data[model]["fails"], data[model]["first_failed"] = fails, first
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".checks-")
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=1)
        os.replace(tmp, path)
        try:
            _CHECKS_MEMO = (path, path.stat().st_mtime, data)
        except OSError:
            _CHECKS_MEMO = None


_NO_ANSWER = ("could not resolve host", "name or service not known", "temporary failure in name resolution", "connection refused",
              "connection reset", "network is unreachable", "bad gateway", "service unavailable", "gateway timeout",
              "provider returned no output", " 502", " 503", " 504")


def looks_unreachable(reason: str) -> bool:
    """True when a failure reads as the service not answering at all (not a refusal, a limit or a bad request)."""
    low = (reason or "").lower()
    return any(t in low for t in _NO_ANSWER)


def _answered_but_no(reason: str) -> bool:
    low = (reason or "").lower()
    return any(t in low for t in _ANSWERED_BUT_NO)


def is_unreachable(entry: Any) -> bool:
    """True when a model's failures in a row are enough to call it down: DOWN_AFTER_FAILS of them over at least DOWN_AFTER."""
    if not isinstance(entry, dict) or entry.get("ok"):
        return False
    first, at = float(entry.get("first_failed") or 0), float(entry.get("at") or 0)
    return int(entry.get("fails") or 0) >= DOWN_AFTER_FAILS and first > 0 and at - first >= DOWN_AFTER


def _unreachable_now(entry: Any, now: float) -> bool:
    return is_unreachable(entry) and now - float(entry.get("at") or 0) < DOWN_HOLD


def _family_of(model_id: str) -> str:
    try:
        from orchestrator import opencode_providers
        from orchestrator.scripts.model_registry import get_model
        m = get_model(model_id)
        family = str(m.family) if m and m.family else ""
        return opencode_providers.quota_group_of(model_id, family)
    except Exception:
        return ""


def record_out_of_usage(model: str, message: str, now: float | None = None) -> dict[str, Any]:
    """`model` used up its tool's allowance (usage_limits.detect): every model of that tool (its family; a Claude or Codex
    limit is the whole account's) is left out until the time the message gives, then back in rotation by itself. A limit that is
    one model's alone (usage_limits.one_model_only) leaves out only that model. Returns the hold: {family, model, kind, until, reason}."""
    from orchestrator import usage_limits
    global _CHECKS_MEMO
    now = now or time.time()
    kind = usage_limits.detect(message) or "usage"
    family = _family_of(model) or model
    hold = {"ok": False, "family": family, "model": model, "kind": kind, "until": usage_limits.until(message, now), "at": now,
            "reason": f"out of {'usage' if kind == 'usage' else 'requests for now'} until {usage_limits.when(usage_limits.until(message, now))}"}
    if usage_limits.stated(message, now) is None:
        hold["estimated"] = True  # nobody said when: Home says "around"
    if alone := usage_limits.one_model_only(model, message):
        hold["one_model"] = True
    with _CHECKS_LOCK:
        path = checks_path()
        data = _read_checks_unlocked(path)
        data[f"limit:{model if alone else family}"] = hold
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".checks-")
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=1)
        os.replace(tmp, path)
        try:
            _CHECKS_MEMO = (path, path.stat().st_mtime, data)
        except OSError:
            _CHECKS_MEMO = None
    return hold


def record_shared_hold(family: str, until: float, computer: str, now: float | None = None) -> dict[str, Any] | None:
    """Another computer on the same subscription used up its allowance (usage_pools): leave `family` out here too until
    `until`. A longer hold already in force is kept. Marked `shared` so it isn't reported back as this computer's."""
    from orchestrator import usage_limits
    global _CHECKS_MEMO
    now = now or time.time()
    if until <= now:
        return None
    with _CHECKS_LOCK:
        path = checks_path()
        data = _read_checks_unlocked(path)
        current = data.get(f"limit:{family}")
        if isinstance(current, dict) and float(current.get("until") or 0) >= until:
            return current
        hold = {"ok": False, "family": family, "model": family, "kind": "usage", "until": until, "at": now, "shared": True,
                "reason": f"out of usage on {computer} (same subscription) until {usage_limits.when(until)}"}
        data[f"limit:{family}"] = hold
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".checks-")
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=1)
        os.replace(tmp, path)
        try:
            _CHECKS_MEMO = (path, path.stat().st_mtime, data)
        except OSError:
            _CHECKS_MEMO = None
    return hold


def usage_holds(checks: dict[str, dict[str, Any]] | None = None, now: float | None = None) -> list[dict[str, Any]]:
    """The tools out of usage right now, soonest back first: [{family, model, kind, until, reason, at}]."""
    checks = load_checks() if checks is None else checks
    now = now or time.time()
    return sorted((v for k, v in checks.items() if k.startswith("limit:") and not v.get("one_model") and float(v.get("until") or 0) > now),
                  key=lambda v: float(v.get("until") or 0))


def out_of_usage(model_id: str, checks: dict[str, dict[str, Any]] | None = None, now: float | None = None) -> dict[str, Any] | None:
    """The hold that leaves `model_id` out now (its family used up its allowance, or it hit a limit of its own), or None."""
    checks = load_checks() if checks is None else checks
    held = [hold for key in (_family_of(model_id) or model_id, model_id)
            if isinstance(hold := checks.get(f"limit:{key}"), dict) and float(hold.get("until") or 0) > (now or time.time())]
    return max(held, key=lambda hold: float(hold["until"])) if held else None


KEY_REJECTED = "its API key is rejected (check AI tools)"
MODEL_UNAVAILABLE = "it isn't available from this provider"
SHARED_KEY_EXEMPT = ("opencode", "ollama", "kilo")  # these providers have models that need no key of their own
_SINGLE_AUTH_CLIS = ("claude", "codex", "gemini")


def _auth_cli_of(model_id: str) -> str:
    """The single-account CLI that owns `model_id` (e.g. 'claude', 'codex', 'gemini'), or '' for multi-provider/local models."""
    try:
        from orchestrator.scripts.model_registry import get_model
        m = get_model(model_id)
        if m and len(m.required_clis) == 1 and m.required_clis[0] in _SINGLE_AUTH_CLIS:
            return m.required_clis[0]
    except Exception:
        pass
    return ""


def _cli_signed_in_at(cli: str) -> float:
    """When the person last finished signing in to `cli` via Orchestrator (0.0 if unknown)."""
    try:
        from orchestrator import job_problem
        names = (cli, "agy") if cli == "gemini" else (cli,)
        return max((job_problem.signed_in_at(name) for name in names), default=0.0)
    except Exception:
        return 0.0


def rejected_clis(checks: dict[str, dict[str, Any]] | None = None, now: float | None = None) -> dict[str, dict[str, Any]]:
    """Single-account CLIs (claude, codex, gemini/agy) whose login or API key was recently rejected and hasn't been
    re-signed-in since or proven working by a newer ok check."""
    checks = load_checks() if checks is None else checks
    now = now or time.time()
    latest_fail: dict[str, dict[str, Any]] = {}
    latest_ok: dict[str, float] = {}
    for model, check in checks.items():
        if not isinstance(check, dict) or model.startswith("limit:"):
            continue
        cli = _auth_cli_of(model)
        if not cli:
            continue
        at = float(check.get("at") or 0)
        if check.get("ok"):
            if at > latest_ok.get(cli, 0.0):
                latest_ok[cli] = at
            continue
        if str(check.get("reason") or "") != KEY_REJECTED:
            continue
        if now - at >= _key_hold(check):
            continue
        if cli not in latest_fail or at > float(latest_fail[cli].get("at") or 0):
            latest_fail[cli] = {**check, "model": model, "cli": cli}
    out: dict[str, dict[str, Any]] = {}
    for cli, check in latest_fail.items():
        at = float(check.get("at") or 0)
        if latest_ok.get(cli, 0.0) > at or _cli_signed_in_at(cli) > at:
            continue
        out[cli] = check
    return out


def provider_of(model_id: str) -> str:
    """The provider a model id names ("alibaba-token-plan/qwen3.7-max" -> "alibaba-token-plan"), "" when it names none."""
    if not model_id or model_id.startswith("limit:"):
        return ""
    head, sep, _ = model_id.partition("/")
    return head if sep and head not in SHARED_KEY_EXEMPT else ""


def credentials_file() -> Path:
    """Where OpenCode keeps its sign-ins (and its providers' API keys); it changes when someone signs in or out."""
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "opencode" / "auth.json"


_TRANSIENT_FAILURE = ("timed out", "didn't answer in time", "rate limit", "overloaded", "out of quota")


def _is_transient_reason(reason: str) -> bool:
    low = reason.lower()
    return any(t in low for t in _TRANSIENT_FAILURE)


def rejected_providers(checks: dict[str, dict[str, Any]], now: float | None = None) -> dict[str, dict[str, Any]]:
    """Providers whose API key was refused or where multiple models failed persistently with none working. Forgotten after
    KEY_HOLD, or as soon as the sign-in file is newer than the refusal (the key may have been replaced)."""
    now = now or time.time()
    try:
        changed = credentials_file().stat().st_mtime
    except OSError:
        changed = 0.0
    found: dict[str, dict[str, Any]] = {}
    ok_providers: set[str] = set()
    recent_fails: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    for model, check in checks.items():
        if not isinstance(check, dict) or model.startswith("limit:"):
            continue
        provider = provider_of(model)
        if not provider:
            continue
        at = float(check.get("at") or 0)
        if now - at >= _key_hold(check) or changed > at:
            continue
        if check.get("ok"):
            ok_providers.add(provider)
            continue
        reason = str(check.get("reason") or "")
        if _is_transient_reason(reason):
            continue
        recent_fails.setdefault(provider, []).append((model, check))
        if reason == KEY_REJECTED:
            if provider not in found or at > float(found[provider].get("at") or 0):
                found[provider] = {**check, "model": model}
    for provider, fails in recent_fails.items():
        if provider not in found and provider not in ok_providers and len(fails) >= 2:
            best_model, best_check = max(fails, key=lambda item: float(item[1].get("at") or 0))
            found[provider] = {**best_check, "model": best_model}
    return found


# Where to get or replace a key, for providers whose own error doesn't say.
KEY_PAGES = {
    "openrouter": "https://openrouter.ai/settings/keys",
    "opencode": "https://opencode.ai/auth",
    "anthropic": "https://console.anthropic.com/settings/keys",
    "openai": "https://platform.openai.com/api-keys",
    "google": "https://aistudio.google.com/apikey",
}
_URL = re.compile(r"https://[^\s<>\"')\]]+")


def help_url_for(model_id: str, message: str = "") -> str:
    """The page that says how to fix a rejected key: the one the provider's own error gives (they know best), else a known key page."""
    found = _URL.search(message or "")
    if found:
        return found[0].rstrip(".,;:")
    return KEY_PAGES.get(provider_of(model_id), "")


def record_model_failure(model_id: str, reason: str = "", *, key_rejected: bool = False, expired: bool = False, now: float | None = None) -> None:
    """Record a persistent model/provider failure so broken OpenCode/CLI models are weeded out automatically."""
    msg = KEY_REJECTED if key_rejected else (f"{MODEL_UNAVAILABLE}: {reason}" if reason else MODEL_UNAVAILABLE)
    record_check(model_id, False, msg, now=now, expired=expired,
                 detail=reason if key_rejected else "", help_url=help_url_for(model_id, reason) if key_rejected else "")


def is_model_blocked(model_id: str, checks: dict[str, dict[str, Any]] | None = None, now: float | None = None) -> bool:
    """True when `model_id` or its provider recently failed with a non-transient error."""
    if not model_id:
        return False
    checks = load_checks() if checks is None else checks
    now = now or time.time()
    if out_of_usage(model_id, checks, now):  # its tool used up its allowance: left out until it resets
        return True
    provider = provider_of(model_id)
    if provider and provider in rejected_providers(checks, now):
        return True
    cli = _auth_cli_of(model_id)
    if cli and cli in rejected_clis(checks, now):
        return True
    entry = checks.get(model_id)
    if not isinstance(entry, dict) or entry.get("ok"):
        return False
    if _unreachable_now(entry, now):  # it has failed every time for days: left out until its hold ends or it answers
        return True
    reason = str(entry.get("reason") or "")
    if _is_transient_reason(reason):
        return False
    hold = _key_hold(entry) if (reason == KEY_REJECTED or "deactivated" in reason.lower()) else FAIL_HOLD
    at = float(entry.get("at") or 0)
    if reason == KEY_REJECTED and cli and _cli_signed_in_at(cli) > at:
        return False
    try:
        changed = credentials_file().stat().st_mtime
    except OSError:
        changed = 0.0
    return (now - at) < hold and changed <= at


def provider_label(provider: str) -> str:
    from orchestrator.free_gateways import GATEWAYS
    if provider in GATEWAYS:
        return GATEWAYS[provider].name
    return " ".join(word.capitalize() for word in provider.replace("_", "-").split("-"))


def provider_problems(models: Iterable[Any] | None = None, checks: dict[str, dict[str, Any]] | None = None, now: float | None = None) -> list[dict[str, Any]]:
    """What to fix so an AI provider works again: [{provider, name, reason, models, since, fix}], one per rejected provider."""
    checks = load_checks() if checks is None else checks
    ids = [m.id for m in (models or [])]
    out = []
    for provider, check in sorted(rejected_providers(checks, now).items()):
        if check.get("dismissed"):
            continue
        covered = sorted({m for m in [*ids, *checks] if provider_of(m) == provider})
        reason = str(check.get("reason") or "") or KEY_REJECTED
        out.append({"provider": provider, "name": provider_label(provider), "reason": reason, "models": len(covered),
                    "detail": str(check.get("detail") or ""),
                    "help_url": str(check.get("help_url") or KEY_PAGES.get(provider, "")),
                    "since": check.get("at"), "fix": f"Run `opencode auth login` on this computer, choose {provider_label(provider)} and enter a valid key."})
    for down in unreachable_models(checks, now):
        out.append({"provider": down["model"], "name": down["model"], "kind": "unreachable", "reason": down["reason"], "models": 1,
                    "since": down["since"], "last": down["last"], "fails": down["fails"], "until": down["until"],
                    "fix": "If the service has shut down there is nothing to fix; it is asked again by itself after a week. If it should be working, use Check again."})
    return out


def unreachable_models(checks: dict[str, dict[str, Any]] | None = None, now: float | None = None) -> list[dict[str, Any]]:
    """Models left out because they stopped answering: [{model, reason, fails, since, last, until}], longest-down first."""
    checks = load_checks() if checks is None else checks
    now = now or time.time()
    out = [{"model": m, "reason": str(c.get("reason") or ""), "fails": int(c.get("fails") or 0), "since": c.get("first_failed"),
            "last": c.get("at"), "until": float(c.get("at") or 0) + DOWN_HOLD}
           for m, c in checks.items() if not m.startswith("limit:") and isinstance(c, dict) and _unreachable_now(c, now)]
    return sorted(out, key=lambda x: float(x["since"] or 0))


def dismiss_provider(provider: str) -> int:
    """Hide the rejected-key notice for `provider` while keeping its broken models left out of Ask AI."""
    global _CHECKS_MEMO
    if not provider:
        return 0
    with _CHECKS_LOCK:
        path = checks_path()
        data = _read_checks_unlocked(path)
        marked = 0
        for m, entry in data.items():
            if provider_of(m) == provider and isinstance(entry, dict) and not entry.get("ok"):
                entry["dismissed"] = True
                marked += 1
        if marked:
            fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".checks-")
            with os.fdopen(fd, "w") as f:
                json.dump(data, f, indent=1)
            os.replace(tmp, path)
            try:
                _CHECKS_MEMO = (path, path.stat().st_mtime, data)
            except OSError:
                _CHECKS_MEMO = None
    return marked


def forget_provider(provider: str) -> int:
    """Drop every recorded failure for a provider (after its key was replaced), so its models are asked again. Returns how many."""
    global _CHECKS_MEMO
    if not provider:
        return 0
    with _CHECKS_LOCK:
        path = checks_path()
        data = _read_checks_unlocked(path)
        gone = [m for m in data if m == provider or provider_of(m) == provider]
        for m in gone:
            del data[m]
        if gone:
            fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".checks-")
            with os.fdopen(fd, "w") as f:
                json.dump(data, f, indent=1)
            os.replace(tmp, path)
            try:
                _CHECKS_MEMO = (path, path.stat().st_mtime, data)
            except OSError:
                _CHECKS_MEMO = None
    return len(gone)


def failure_reason(text: str) -> str:
    """What went wrong with a model, in a few words, from its error."""
    lowered = re.sub(r"api[-_ ]?key", "api key", text.lower())  # "API-key", "api_key" and "apikey" are all "api key"
    for words, reason in ((("invalid api key", "invalid x-api key", "incorrect api key", "api key is invalid", "api key not valid", "api key was rejected"), KEY_REJECTED),
                          (("quota", "rate limit", "usage limit", "429", "credits"), "out of quota for now"),
                          (("not supported", "not available", "does not exist", "not found", "unknown model", "model_not_found", "isn't available"), "not offered to this sign-in"),
                          (("auth", "login", "sign in", "401", "403", "api key", "unauthorized"), "not signed in, or no access"),
                          (("timed out", "timeout", "took too long"), "didn't answer in time")):
        if any(w in lowered for w in words):
            return reason
    from orchestrator.scripts.model_registry import summarize_cli_error
    return (summarize_cli_error(text) if text.strip() else "didn't answer")[:140]


def _why_skipped(model_id: str, checks: dict[str, dict[str, Any]], rejected: set[str]) -> str:
    if hold := out_of_usage(model_id, checks):
        return str(hold.get("reason") or "out of usage")
    own = checks.get(model_id) or {}
    if not own.get("ok") and own.get("reason"):
        return own["reason"]
    return KEY_REJECTED if provider_of(model_id) in rejected else "didn't answer"


def chat_tiers(models: Iterable[Any], checks: dict[str, dict[str, Any]] | None = None, now: float | None = None,
               sizes: dict[str, tuple[float | None, str]] | None = None) -> dict[str, dict[str, Any]]:
    """For each tier: the model it uses, the ones it falls back to, whether that model has been checked, the models left
    out because they failed recently (and why), and, when it has none, why."""
    checks = load_checks() if checks is None else checks
    now = now or time.time()
    # A rejected key is the provider's, not one model's: every model of that provider fails with it until the key is replaced.
    rejected = set(rejected_providers(checks, now))
    failed = lambda m: ((c := checks.get(m.id)) and not c.get("ok") and now - float(c.get("at") or 0) < FAIL_HOLD) or provider_of(m.id) in rejected \
        or bool(out_of_usage(m.id, checks, now))
    answered = lambda m: (c := checks.get(m.id)) and c.get("ok") and now - float(c.get("at") or 0) < CHECK_FRESH
    groups: dict[str, list[Any]] = {t: [] for t in TIERS}
    for m in models:
        groups[classify(m)].append(m)
    sizes = local_sizes(groups["free"]) if sizes is None else sizes
    out = {}
    for tier in TIERS:
        ordered = _order(tier, groups[tier], sizes)
        skipped = [{"model": m.id, "reason": _why_skipped(m.id, checks, rejected)} for m in ordered if failed(m)]
        ordered = sorted([m for m in ordered if not failed(m)], key=lambda m: not answered(m))  # stable: checked ones first
        ids = [m.id for m in ordered]
        first = checks.get(ids[0]) if ids else None
        skipped_summary = ", ".join(f"{x['model']} ({x['reason']})" for x in skipped[:2])
        out[tier] = {
            "label": TIER_LABELS[tier], "hint": TIER_HINTS[tier],
            "model": ids[0] if ids else "", "models": ids[: 1 + MAX_FALLBACKS],
            "candidates": ids[:MAX_PROBES_PER_TIER],
            "checked": bool(ids) and bool(answered(ordered[0])), "checked_at": (first or {}).get("at") if ids and answered(ordered[0]) else None,
            "skipped": skipped[:5],
            "available": bool(ids),
            "reason": "" if ids else (
                f"None of its models answered: {skipped_summary}." if skipped else {
                "free": "No free model is set up. Install OpenCode or Ollama under AI tools.",
                "balanced": "No mid-priced model is set up. Connect an AI tool such as Claude, Codex or Gemini under AI tools.",
                "complex": "None of the strongest models is set up. Connect Claude or Codex under AI tools.",
            }[tier]),
        }
    return out


def needs_check(tiers: dict[str, dict[str, Any]]) -> bool:
    """True when an available tier's model hasn't answered recently (so the page should check before relying on it)."""
    return any(t["available"] and not t["checked"] for t in tiers.values())


def _probe_timed_out(reason: str) -> bool:
    low = (reason or "").lower()
    return "didn't answer in time" in low or "timed out" in low or "timeout" in low


def check_tiers(models: list[Any], probe: Callable[[str], tuple[bool, str, str]], retry_after: float = RETRY_AFTER) -> dict[str, dict[str, Any]]:
    """Ask each tier's models the one-word test question, best first, until one answers; record every result.
    `probe(model)` returns (answered, reason, the model that actually answered). All three tiers are checked at once."""
    from concurrent.futures import ThreadPoolExecutor
    tiers = chat_tiers(models)

    def one(tier: str) -> None:
        refused: set[str] = set()  # providers whose key was just rejected: their other models would fail the same way
        for model in tiers[tier]["candidates"]:
            if provider_of(model) in refused:
                continue
            ok, reason, used = probe(model)
            if not ok and not _probe_timed_out(reason):  # once more before it counts: a sign-in being renewed can refuse one call
                time.sleep(retry_after)
                ok, reason, used = probe(model)
            if ok and used and used != model:  # it ran a stand-in: this one isn't what answers
                ok, reason = False, f"answered by {used} instead"
            record_check(model, ok, reason)
            if ok:
                return
            if reason == KEY_REJECTED or failure_reason(reason) == KEY_REJECTED:
                refused.add(provider_of(model))
    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(one, [t for t in TIERS if tiers[t]["available"]]))
    return chat_tiers(models)


def check_provider(models: list[Any], provider: str, probe: Callable[[str], tuple[bool, str, str]],
                   retry_after: float = RETRY_AFTER) -> dict[str, dict[str, Any]]:
    """Probe only the models belonging to `provider` (a provider id or one specific model id),
    stopping as soon as one answers or the provider refuses the key."""
    matches = [m for m in models if m.id == provider or provider_of(m.id) == provider]
    ordered = sorted(matches, key=lambda m: (int(getattr(m, "tier", 9)), float(getattr(m, "cost_factor", 1.0)), m.id))
    for model in ordered[:2]:
        ok, reason, used = probe(model.id)
        if not ok and not _probe_timed_out(reason):
            time.sleep(retry_after)
            ok, reason, used = probe(model.id)
        if ok and used and used != model.id:
            ok, reason = False, f"answered by {used} instead"
        record_check(model.id, ok, reason)
        if ok or reason == KEY_REJECTED or failure_reason(reason) == KEY_REJECTED:
            break
    return chat_tiers(models)


def ready_models(root: Path) -> list[Any]:
    """The models this computer can run now (the same list jobs choose from)."""
    from orchestrator.project_setup import models_ready_here
    from orchestrator.scripts.model_registry import get_model
    found = {}
    for model_id in models_ready_here(root):
        meta = get_model(model_id)
        if meta:
            found[meta.id] = meta
    return list(found.values())


def default_tier(tiers: dict[str, dict[str, Any]]) -> str:
    return next((t for t in ("balanced", "free", "complex") if tiers[t]["available"]), "balanced")


# --------------------------------------------------------------------------- what the model is told

def _git(root: Path, *args: str) -> str:
    try:
        return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _clip(text: str, n: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= n else text[:n].rstrip() + "\n…(trimmed)"


def _quote(text: str, n: int) -> str:
    """A document inside the context: trimmed, its headings pushed below the context's own, so its "## Install" isn't read as a section of the project."""
    import re
    return re.sub(r"^(#{1,6})(\s)", lambda m: "#" * min(6, len(m.group(1)) + 4) + m.group(2), _clip(text, n), flags=re.M)


TEXT_SUFFIXES = {".md", ".txt", ".markdown", ".rst", ".json", ".yaml", ".yml", ".csv", ".html", ".xml"}


def _attached_documents(root: Path, limit: int) -> str:
    """Documents attached to the product requirements. The model can't open files, so readable ones are quoted."""
    from orchestrator import prd
    text = prd.read_text(root) or ""
    parts = []
    for item in prd.sources(text):
        path = prd.asset_folder(root, "source") / Path(item["target"]).name
        if path.suffix.lower() in TEXT_SUFFIXES and path.is_file():
            try:
                parts.append(f"#### {item['label']}\n{_quote(path.read_text(encoding='utf-8', errors='replace'), limit)}")
                continue
            except OSError:
                pass
        parts.append(f"#### {item['label']}\n(attached as {path.name}; its contents aren't readable as text)")
    return "\n\n".join(parts)


def _project_notes(root: Path, limit: int, total: int | None = None) -> str:
    """README, AGENTS/CLAUDE notes and the markdown under docs/. The notes at the top (README first) get `limit` each, the docs half of it."""
    from orchestrator import prd, project_docs
    parts, used = [], 0
    for f in project_docs.project_files(root):
        if f["path"] == prd.PATH:
            continue  # the requirements are their own section
        try:
            part = f"#### {f['path']}\n{_quote(project_docs.read_project_file(root, f['path']), limit if '/' not in f['path'] else limit // 2)}"
        except Exception:
            continue
        if total is not None and parts and used + len(part) > total:
            break  # the rest of the docs wouldn't fit; the README and agent notes come first, so they are in
        parts.append(part)
        used += len(part)
    return "\n\n".join(parts)


def _jobs(jobs: list[dict[str, Any]]) -> str:
    lines = []
    for j in jobs[:40]:
        state = (j.get("state") or {}).get("label") or j.get("status") or ""
        lines.append(f"- {j.get('title') or j.get('id')}{f' ({state})' if state else ''}{f' · branch {j['branch']}' if j.get('branch') else ''}")
    return "\n".join(lines)


def context_budget(tier: str, max_chars: int | None = None) -> int:
    budget = CONTEXT_BUDGET.get(tier, CONTEXT_BUDGET["balanced"])
    return min(budget, max_chars) if max_chars else budget


def find_for(root: Path, question: str, history: list[dict[str, Any]], budget: int) -> Any:
    """What the question is about in the project's own files (project_lookup). A follow-up that names nothing itself ("and why?") is
    about what was asked before it, and starts from the files that answer used, if they haven't changed since."""
    from orchestrator import project_lookup
    try:
        found = project_lookup.look(root, question, budget=budget)
        if found.block or not history:
            return found
        before = next((m for m in reversed(history) if m.get("role") == "user"), {})
        used = next((m for m in reversed(history) if m.get("role") == "assistant"), {}).get("sources")
        files = [e["path"] for e in project_lookup.still_current(root, used)]
        return project_lookup.look(root, f"{before.get('text') or ''}\n{question}", budget=budget, files=files)
    except Exception as exc:  # must never stop a question: the general view of the project still answers it
        print(f"Ask AI couldn't look up the project's files: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        return project_lookup.Found()


def project_context(root: Path, tier: str = "balanced", jobs: list[dict[str, Any]] | None = None, name: str = "",
                    max_chars: int | None = None, found: str = "") -> str:
    """Everything known about the project, in priority order, within the tier's budget (and `max_chars`, a local model's window).
    Rebuilt for every question. Without written requirements, the README, documents, build files, structure and code speak for it.
    `found`, the parts of the project this question is about, takes the place of the general look at its main files."""
    from orchestrator import prd, project_scan
    budget = context_budget(tier, max_chars)
    small = tier == "free"
    branch = _git(root, "branch", "--show-current") or "(detached)"
    try:
        scanned = project_scan.scan(root, tier)
    except Exception:  # an unreadable repository must never stop a question
        scanned = {}
    requirements = _quote(prd.read_text(root) or "", min(8_000 if small else 24_000, int(budget * .22)))
    if not prd.is_filled(requirements):
        requirements = "(Not written yet. Work out what the project is from its README and notes, what it is built with, its structure and its code below, and say so when you do.)"
    share = lambda fraction: int(budget * fraction)  # no section may take more than its share: a big docs folder used to leave no room for the rest
    sections = [
        ("Project", f"Name: {name or root.name}\nFolder: {root.name}\nCurrent branch: {branch}"),
        ("From the project's files, looked up for this question (with line numbers, as they are now)", found),
        ("Product requirements (the source of truth for what is being built)", requirements),
        ("Documents attached to the requirements", _clip(_attached_documents(root, 3_000 if small else 12_000), share(.10))),
        ("What it is built with", _clip(scanned.get("What it's built with", ""), share(.05))),
        ("Project notes and docs (README first)", _project_notes(root, 2_500 if small else 8_000, share(.25))),
        ("Project structure (folders, with how many files each holds)", _clip(scanned.get("Project structure", ""), share(.08))),
        ("Recent commits (newest first)", _clip(_git(root, "log", "-n", "25" if small else "60", "--date=short", "--format=%h %ad %an: %s"), share(.08))),
        ("Key source files (the start of each)", "" if found else _clip(scanned.get("Key source files (the start of each)", ""), share(.22))),
        ("Jobs (planned, in progress and done)", _clip(_jobs(jobs or []), share(.05))),
        ("Uncommitted changes", _clip(_git(root, "status", "--short"), min(2_000, share(.03)))),
        ("Branches", _clip(_git(root, "branch", "--format=%(refname:short)"), min(1_500, share(.02)))),
    ]
    out, used = [], 0
    for title, body in sections:
        body = (body or "").strip()
        if not body:
            continue
        block = f"## {title}\n{body}"
        if used + len(block) > budget:
            room = budget - used - len(title) - 20
            if room < 400:
                continue  # this one doesn't fit; a smaller one after it still might
            block = f"## {title}\n{_clip(body, room)}"
        out.append(block)
        used += len(block)
    return "\n\n".join(out)


def context_cap(models: list[str]) -> int | None:
    """The most prompt, in characters, that every local model this turn may use can take in whole; None when none is local or it can't be known."""
    from orchestrator import ollama_api
    from orchestrator.scripts.model_registry import get_model
    caps = []
    for model_id in models:
        meta = get_model(model_id)
        local = ollama_api.model_for(model_id, getattr(meta, "required_clis", ()), getattr(meta, "family", "")) if meta else None
        window = ollama_api.window_chars(local) if local else None
        if window:
            caps.append(window)
    return min(caps) if caps else None


def may_explore(root: Path) -> bool:
    """Whether a question can be answered from inside the project: only where the operating system keeps it read-only and its keys
    unread (permissions.enforce)."""
    from orchestrator import job_scope, project_scan
    return job_scope.sandbox_tool() is not None and project_scan.secret_files(root) is not None


def build_prompt(context: str, history: list[dict[str, Any]], question: str, explore: bool = False) -> str:
    transcript = "\n".join(f"{'User' if m.get('role') == 'user' else 'Assistant'}: {m.get('text', '')}"
                           for m in history[-MAX_HISTORY_MESSAGES:])
    return "\n\n".join(part for part in [
        "You answer questions about one software project for the people building it, inside an AI coding orchestrator. "
        "Everything known about the project is below: its product requirements (when written), attached documents, README and notes, what it is built with, "
        "its folder structure, the start of its main source files, Git history and jobs. "
        "Answer from it, concisely and concretely. When the requirements aren't written, say what the project is from the README, documents and code. "
        "Name the file and line behind what you say about the code, and keep what you saw apart from what you infer. "
        "Say plainly when the project information doesn't settle something instead of guessing. "
        + ("When what is below doesn't settle the question and you have tools that open files, the current folder is the project, read-only: "
           "open only what the question needs. " if explore else "") +
        "You can't change code or files; when something should change, say what, and suggest starting a job for it from Home.",
        f"# The project\n\n{context}" if context else "",
        f"# Conversation so far\n{transcript}" if transcript else "",
        f"# New question\n{question}",
    ] if part)


# --------------------------------------------------------------------------- the conversation, saved with the project

def thread_path(root: Path) -> Path:
    from orchestrator import prd
    return prd.shared_runtime(root) / "chat" / "project.json"


def messages(root: Path) -> list[dict[str, Any]]:
    try:
        data = json.loads(thread_path(root).read_text())
    except (OSError, ValueError):
        return []
    return [m for m in (data.get("messages") or []) if isinstance(m, dict)] if isinstance(data, dict) else []


def _save(root: Path, thread: list[dict[str, Any]]) -> None:
    path = thread_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".chat-")
    with os.fdopen(fd, "w") as f:
        json.dump({"messages": thread[-MAX_STORED_MESSAGES:]}, f, indent=1)
    os.replace(tmp, path)


def clear(root: Path) -> None:
    try:
        thread_path(root).unlink()
    except FileNotFoundError:
        pass


def check_question(question: str) -> str:
    question = (question or "").strip()
    if not question:
        raise ChatError("Type a question first.")
    if len(question) > MAX_MESSAGE_CHARS:
        raise ChatError(f"Keep it under {MAX_MESSAGE_CHARS} characters.")
    return question


def ask(root: Path, question: str, tier: str, llm: LlmFn, tiers: dict[str, dict[str, Any]],
        jobs: list[dict[str, Any]] | None = None, name: str = "") -> list[dict[str, Any]]:
    """Answer with a model of `tier` only, and save both messages."""
    question = check_question(question)
    if tier not in TIERS:
        raise ChatError("Choose Free, Balanced or Complex.")
    choice = tiers.get(tier) or {}
    if not choice.get("available"):
        raise ChatError(choice.get("reason") or f"No {TIER_LABELS[tier]} model is set up.")
    asked_at = time.time()
    history = messages(root)
    cap = context_cap(list(choice["models"]))
    room = None if cap is None else max(3_000, cap - len(build_prompt("", history, question)) - 500)  # what is left for the project once the rest is counted
    found = find_for(root, question, history, int(context_budget(tier, room) * LOOKUP_SHARE))
    prompt = build_prompt(project_context(root, tier, jobs, name, max_chars=room, found=found.block), history, question,
                          explore=may_explore(root))
    reply, used = llm(prompt, list(choice["models"]))
    reply = (reply or "").strip()
    if not reply:
        raise ChatError("The model returned an empty answer. Try again.")
    if used:
        record_check(used, True)  # a real answer is the best check there is
    thread = messages(root) + [{"role": "user", "text": question, "t": asked_at, "tier": tier},
                               {"role": "assistant", "text": reply, "t": time.time(), "tier": tier, "model": used or choice["model"],
                                **({"sources": found.evidence} if found.evidence else {})}]
    _save(root, thread)
    return thread
