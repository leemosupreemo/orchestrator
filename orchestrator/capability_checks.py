#!/usr/bin/env python3
"""Whether a model can do a piece of work on this computer, beyond what its catalog entry says.

`model_registry.abilities` is what a model's tool is made to do. That isn't the same as doing it here: a service can refuse
tool calls for one model, or a tool's settings can refuse every file change. When a call shows that, it is noted for this
computer (`note_lacking`) and the model stops being chosen for work that needs it: first choice, fallback, retry or
another task. Nothing is sent to a model to find this out. A note ends when the model's tool changes (updated, reinstalled, its
auto-approve switch turned) and after a day in any case, so a passing problem doesn't rule a model out for good.

`lacks` is the one question every choice asks. `explain` says, for a person, what no allowed model can do and what would help.
"""
from __future__ import annotations

import importlib
import json
import os
import platform
import re
import secrets
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Iterable

NOTED_FOR = 24 * 3600
_LOADED: dict[str, tuple[float, dict[str, Any]]] = {}   # path -> (its modification time, content): asked once per model per choice

# What a person calls each ability, for "this step needs to ...".
WORDS = {"repo_read": "read the project's files", "file_edit": "change files", "shell": "run commands", "vision": "look at images",
         "structured_output": "answer in a fixed format", "long_context": "take in very long context", "tool_calling": "use tools",
         "network": "look things up online", "safe_limits": "be kept to this step's permissions on this computer"}

# A service's own words for "this model can't", as opposed to "not now" (limits, sign-in, outages are handled elsewhere).
_REFUSALS = (
    (re.compile(r"(?:does(?:n't| not)|do not|don't) support (?:tools?\b|tool (?:use|calls?|calling)|function calling)|"
                r"no endpoints found that support tool use|tool (?:use|calling) is not supported", re.I),
     ("tool_calling", "repo_read", "file_edit", "shell")),
    (re.compile(r"(?:does(?:n't| not)|do not|don't) support (?:images?\b|image (?:input|content)|vision)|"
                r"no endpoints found that support image|image input is not (?:supported|enabled)", re.I), ("vision",)),
)


def _scripts(name: str) -> Any:
    """`model_registry` or `model_router` as the caller has it: a script loads it by itself, the package under its full name."""
    return sys.modules.get(name) or importlib.import_module(f"orchestrator.scripts.{name}")


class NoCapableModel(RuntimeError):
    """No model this work may use can do it. Trying again can't help until the models or their setup change."""


def default_path() -> Path:
    from orchestrator.project_config import user_state_dir
    return user_state_dir() / "capability_checks.json"


def _cache_key(model_id: str, runtime: str, machine: str | None = None) -> str:
    host = machine or platform.node() or "local"
    return f"{host}::{runtime}::{model_id}"


def load_capability_cache(cache_path: Path | None = None) -> dict[str, Any]:
    path = cache_path or default_path()
    try:
        changed = path.stat().st_mtime_ns
        if (known := _LOADED.get(str(path))) and known[0] == changed:
            return known[1]
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    _LOADED[str(path)] = (changed, data if isinstance(data, dict) else {})
    return _LOADED[str(path)][1]


def _update(key: str, change: Callable[[dict[str, Any]], dict[str, Any]], cache_path: Path | None) -> None:
    from orchestrator import private_files
    private_files.update_json(cache_path or default_path(), lambda cache: {**cache, key: change(dict(cache.get(key) or {}))})


def get_verified_capabilities(model_id: str, runtime: str, cache_path: Path | None = None,
                              machine: str | None = None, config_hash: str | None = None) -> frozenset[str]:
    entry = load_capability_cache(cache_path).get(_cache_key(model_id, runtime, machine)) or {}
    if config_hash is not None and entry.get("config_hash") != config_hash:
        return frozenset()
    return frozenset(str(c) for c in entry.get("verified") or [])


# ------------------------------------------------------------------------------------------------- what was seen here

def _program(model: Any) -> str:
    registry, clis = _scripts("model_registry"), list(getattr(model, "required_clis", None) or ())
    return registry.preferred_cli(clis[0]) if clis else registry.runtime_of(model)


def setup_of(model: Any) -> str:
    """What a note depends on: the program that runs the model, and whether its auto-approve flag is on."""
    from orchestrator.ai_providers import tool_path, yolo_on
    program = _program(model)
    where = shutil.which(program, path=tool_path()) or ""
    try:
        stamp = os.stat(where).st_mtime_ns if where else 0
    except OSError:
        stamp = 0
    try:
        from orchestrator.scripts.common import CONFIG_DIR
        settings = json.loads((CONFIG_DIR / "settings.json").read_text(encoding="utf-8"))
    except (ImportError, OSError, ValueError):
        settings = {}
    return f"{os.path.realpath(where) if where else program}|{stamp}|{yolo_on(settings if isinstance(settings, dict) else {}, program)}"


def note_lacking(model: Any, abilities: Iterable[str], why: str, cache_path: Path | None = None, now: float | None = None) -> None:
    """Remember that `model` couldn't do this on this computer, as it is set up now."""
    at, setup, program = time.time() if now is None else now, setup_of(model), _program(model)
    noted = {name: {"why": why[:200], "at": at, "setup": setup} for name in abilities}
    _update(_cache_key(model.id, program), lambda entry: {**entry, "model_id": model.id, "runtime": program,
                                                          "lacking": {**(entry.get("lacking") or {}), **noted}}, cache_path)


def noted_lacking(model: Any, cache_path: Path | None = None, now: float | None = None) -> dict[str, str]:
    """{ability: why} for what `model` was seen unable to do here, while that still says something about now."""
    program = _program(model)
    noted = (load_capability_cache(cache_path).get(_cache_key(model.id, program)) or {}).get("lacking") or {}
    if not noted:
        return {}
    at, setup = time.time() if now is None else now, setup_of(model)
    return {name: str(n.get("why") or "") for name, n in noted.items()
            if isinstance(n, dict) and n.get("setup") == setup and 0 <= at - float(n.get("at") or 0) < NOTED_FOR}


def refused(error: str) -> tuple[str, ...]:
    """The abilities a service's error says its model doesn't have, or () when it says something else."""
    return next((names for pattern, names in _REFUSALS if pattern.search(error or "")), ())


# ------------------------------------------------------------------------------------------------------- the question

def needs(role: str | None, *, images: bool = False, also: Iterable[str] = ()) -> frozenset[str]:
    """What a call in `role` has to be able to do."""
    return frozenset((_scripts("model_router").ROLE_REQUIREMENTS.get(role or "") or {}).get("required_abilities") or ()) | frozenset(also) | (
        {"vision"} if images else frozenset())


def lacks(model: Any, needed: Iterable[str], role: str | None = None) -> frozenset[str]:
    """What `model` can't do of `needed`, on this computer and within `role`'s permissions. Empty when it can do the work."""
    from orchestrator import permissions
    registry, needed = _scripts("model_registry"), frozenset(needed)
    has_tools = model.family not in registry.TEXT_ONLY_FAMILIES
    missing = set(needed - registry.abilities(model))
    if has_tools and not getattr(model, "text_input_only", False) and registry.image_input(model) is not False:
        missing.discard("vision")  # the catalog often doesn't say; a service that refuses images is noted when it does
    missing |= needed & set(noted_lacking(model))
    if role and has_tools and not permissions.enforceable(_program(model), role):
        missing.add("safe_limits")
    return frozenset(missing)


NOT_INSTALLED, NOT_SIGNED_IN, NOT_OFFERED, ON_HOLD, OPERATIONAL = "not_installed", "not_signed_in", "not_offered", "on_hold", "operational"


def standing(model: Any, ready: Iterable[str]) -> str:
    """How far `model` is from working here. What its tool is made to do (`lacks`) is a separate question: an installed tool can be
    signed out, a signed-in one may not offer this model, and an offered model can be out of usage or just have failed."""
    from orchestrator import project_chat
    registry = _scripts("model_registry")
    if not all(registry.cli_is_available(cli) for cli in model.required_clis):
        return NOT_INSTALLED
    if project_chat.is_model_blocked(model.id) or project_chat.out_of_usage(model.id):
        return ON_HOLD
    if not registry.model_usable(model):
        return NOT_OFFERED
    return OPERATIONAL if model.id in set(ready) else NOT_SIGNED_IN


def _setup_step(models: list[Any], ready: set[str]) -> str:
    """The nearest way to a model that can do the work, when none is working: sign in to a tool that is here, else install one."""
    from orchestrator import ai_providers
    tools = {p["cli"]: p["name"] for p in ai_providers.PROVIDERS}
    for wanted, do in ((NOT_SIGNED_IN, "Sign in to {}"), (NOT_INSTALLED, "Install {}")):
        names = dict.fromkeys(tools[cli] for m in models if standing(m, ready) == wanted and (cli := _program(m)) in tools)
        if names:
            return f"{do.format(' or '.join(list(names)[:2]))} on the AI tools page."
    return "Set up an AI tool that can on the AI tools page."


def _listed(words: list[str]) -> str:
    return words[0] if len(words) == 1 else ", ".join(words[:-1]) + " and " + words[-1]


def can_do(needed: Iterable[str], role: str | None, allowed: list[str] | None, free_only: bool) -> list[str]:
    """The models this work may use that are able to do it, whether or not they can be asked right now."""
    registry = _scripts("model_registry")
    models = [m for i in allowed if (m := registry.get_model(i))] if allowed else registry.get_all_models()
    return [m.id for m in models if (not free_only or m.cost_factor == 0.0) and not lacks(m, needed, role)]


def explain(needed: Iterable[str], role: str | None, allowed: list[str] | None, free_only: bool, ready: Iterable[str]) -> str:
    """Why no allowed model can do this, and what would help. Suggests only models this job's cost rule permits."""
    from orchestrator import job_scope
    from orchestrator.blockers import NO_CAPABLE_MODEL
    registry, needed, ready = _scripts("model_registry"), frozenset(needed), set(ready)
    mine = [m for i in allowed or [] if (m := registry.get_model(i)) and (not free_only or m.cost_factor == 0.0)]
    if able := can_do(needed, role, [m.id for m in mine], free_only) if mine else []:  # ability isn't what is missing: say so, and never blame them
        others = " and others" if len(able) > 3 else ""
        return (f"{NO_CAPABLE_MODEL} right now: {_listed(able[:3])}{others} can, but can't be used on this computer at the moment. "
                + _setup_step([m for m in mine if m.id in able], ready) + (" This job uses free AI only, so no paid model was tried." if free_only else ""))
    short = [lacks(m, needed, role) for m in mine]
    what = sorted(frozenset.intersection(*short) if short else ()) or sorted(frozenset().union(*short)) or sorted(needed)
    if not what:
        return (f"{NO_CAPABLE_MODEL}. Connect a free model or wait for one to become available. No paid model was tried."
                if free_only else f"{NO_CAPABLE_MODEL}. Check the models available to this job.")
    said = f"{NO_CAPABLE_MODEL}: it has to {_listed([WORDS.get(w, w) for w in what])}"
    said += f", and {_listed([m.id for m in mine[:3]])}{' and others' if len(mine) > 3 else ''} can't. " if mine else ". "
    if what == ["safe_limits"]:
        return said + job_scope.SANDBOX_HELP
    able = [m for m in registry.get_all_models() if (not free_only or m.cost_factor == 0.0) and not lacks(m, needed, role)]
    working = [m.id for m in able if m.id in ready and standing(m, ready) == OPERATIONAL]
    said += f"Allow one that can for this job, such as {_listed(working[:2])}." if working else _setup_step(able, ready)
    return said + (" This job uses free AI only, so no paid model was tried." if free_only else "")


def tools_cannot(clis: Iterable[str]) -> dict[str, dict[str, list[str]]]:
    """For each AI tool here, what building work asks that none of its models can do on this computer: {"cannot": …}, and the same over
    its free models as "cannot_free". This is how another computer learns what was seen here, with no model named (inventory.summary)."""
    registry, router = _scripts("model_registry"), _scripts("model_router")
    asked, found = needs(router.ModelRole.BUILDER, images=True), {}
    models = [m for m in registry.get_all_models() if registry.runnable_here(m)]
    for cli in clis:
        mine = [m for m in models if _program(m) == cli]
        short = lambda some: sorted(frozenset.intersection(*(lacks(m, asked, router.ModelRole.BUILDER) for m in some))) if some else []
        found[cli] = {"cannot": short(mine), "cannot_free": short([m for m in mine if m.cost_factor == 0.0])}
    return found


def computer_lacks(job: dict[str, Any], name: str, tools: list[dict[str, Any]] | None, also: Iterable[str] = ()) -> str:
    """Why another computer can't take a building task of `job`, for want of an AI tool that may and can do it, or "".
    `tools` is what it reported (inventory.summary), with what was seen there to be out of a tool's reach; `also` is what the task
    asks beyond building. Without a report there is nothing to judge by. That computer still checks each model when it runs the task."""
    from orchestrator import ai_providers
    model_registry, model_router = _scripts("model_registry"), _scripts("model_router")
    if not tools:
        return ""
    cli_of = {p["id"]: p["cli"] for p in ai_providers.PROVIDERS}
    signed_in = {cli_of.get(str(t.get("id")), str(t.get("id"))) for t in tools if t.get("signed_in")}
    free_only = model_router.job_free_only(job)
    needed = needs(model_router.ModelRole.BUILDER, also=also)
    said = {cli_of.get(str(t.get("id")), str(t.get("id"))): frozenset((t.get("cannot_free") if free_only else t.get("cannot")) or ()) for t in tools}
    allowed = job.get("allowed_models")
    models = [m for i in allowed if (m := model_registry.get_model(str(i)))] if allowed else model_registry.get_all_models()
    for model in models:
        if (free_only and model.cost_factor != 0.0) or needed - model_registry.abilities(model) - {"vision"}:
            continue  # notes about models here say nothing about that computer
        mine = [signed_in & set(model_registry.CLI_ALIASES.get(cli, (cli,))) for cli in model.required_clis]
        if all(any(not said.get(cli, frozenset()) & (needed | {"safe_limits"}) for cli in clis) for clis in mine):
            return ""
    extra = f" and {_listed([WORDS.get(w, w) for w in sorted(also)])}" if also else ""
    return f"{name} has no AI tool signed in that {'is free and ' if free_only else ''}can build{extra} with the models this job allows."


def task_blocks(job: dict[str, Any]) -> list[dict[str, Any]]:
    """The unfinished tasks no model this job may use can do, as prerequisites (task_states.compute): they wait, the others go on.
    Only ability counts here. A model that is signed out or out of usage is a different problem, with its own recovery."""
    from orchestrator import task_profile
    model_router = _scripts("model_router")
    tasks = [t for t in (job.get("plan") or {}).get("tasks") or [] if isinstance(t, dict)]
    allowed, free_only = job.get("allowed_models") or None, model_router.job_free_only(job)
    done, found = set(job.get("completed_task_indices") or []), []
    for i, task in enumerate(tasks):
        if i in done:
            continue
        needed = needs(model_router.ModelRole.BUILDER, also=task_profile.needs(task, job))
        if not can_do(needed, model_router.ModelRole.BUILDER, allowed, free_only):
            found.append({"id": f"capability-{i + 1}", "tasks": [i],
                          "summary": explain(needed, model_router.ModelRole.BUILDER, allowed, free_only, _ready())})
    return found


def _ready() -> list[str]:
    try:
        from orchestrator.project_setup import models_ready_here
        from orchestrator.scripts.common import ROOT
        return models_ready_here(ROOT)
    except Exception:
        return []  # only the suggestion is lost


# ------------------------------------------------------------------------------------- an explicit check of one model

def verify_model_capabilities(
    model_id: str,
    runtime: str,
    runner: Callable[[str, str, Path], str],
    capabilities_to_test: tuple[str, ...] = ("structured_output", "repo_read", "file_edit", "shell"),
    cache_path: Path | None = None,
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

    _update(_cache_key(model_id, runtime, machine), lambda entry: {
        **entry, "model_id": model_id, "runtime": runtime, "config_hash": config_hash,
        "verified": sorted(k for k, ok in results.items() if ok), "results": results}, cache_path)
    return results
