#!/usr/bin/env python3
from __future__ import annotations
import json
from pathlib import Path
from typing import Any
import re
from dataclasses import dataclass, field
try:
    from model_registry import get_all_models, ModelMetadata, ModelTier, ModelCapability, get_model, model_usable, runnable_here, abilities  # noqa: F401 (abilities: used through this module)
except ImportError:
    from orchestrator.scripts.model_registry import get_all_models, ModelMetadata, ModelTier, ModelCapability, get_model, model_usable, runnable_here, abilities  # noqa: F401 (abilities: used through this module)

from orchestrator import capability_checks, model_stats


class ModelRole:
    INTAKE = "intake"
    PLANNER = "planner"
    BUILDER = "builder"
    REVIEWER = "reviewer"
    DEBUGGER = "debugger"
    VERIFIER = "verifier"
    ARCHITECT = "architect"
    VISUAL = "visual"

ROLE_REQUIREMENTS = {
    ModelRole.INTAKE: {
        "min_tier": ModelTier.MEDIUM,
        "preferred_capabilities": [ModelCapability.SPEED],
        "required_abilities": frozenset({"structured_output"}),
    },
    ModelRole.PLANNER: {
        "min_tier": ModelTier.HIGH,
        "preferred_capabilities": [ModelCapability.REASONING, ModelCapability.CONTEXT],
        "required_abilities": frozenset({"repo_read", "structured_output"}),
    },
    ModelRole.BUILDER: {
        "min_tier": ModelTier.MEDIUM,
        "preferred_capabilities": [ModelCapability.CODING, ModelCapability.CONTEXT],
        "required_abilities": frozenset({"repo_read", "file_edit", "shell"}),
    },
    ModelRole.REVIEWER: {
        "min_tier": ModelTier.LOW,
        "preferred_capabilities": [ModelCapability.SPEED],
        "required_abilities": frozenset({"repo_read", "structured_output"}),
    },
    ModelRole.DEBUGGER: {
        "min_tier": ModelTier.HIGH,
        "preferred_capabilities": [ModelCapability.REASONING, ModelCapability.CODING],
        "required_abilities": frozenset({"repo_read", "shell"}),
    },
    ModelRole.VERIFIER: {
        "min_tier": ModelTier.EXTREME,
        "preferred_capabilities": [ModelCapability.REASONING, ModelCapability.CONTEXT],
        "required_abilities": frozenset({"repo_read", "structured_output"}),
    },
    ModelRole.ARCHITECT: {
        "min_tier": ModelTier.EXTREME,
        "preferred_capabilities": [ModelCapability.REASONING, ModelCapability.CONTEXT, ModelCapability.CODING],
        "required_abilities": frozenset({"repo_read", "structured_output"}),
    },
    ModelRole.VISUAL: {
        "min_tier": ModelTier.MEDIUM,
        "preferred_capabilities": [ModelCapability.VISION],
        "required_abilities": frozenset({"vision"}),
    },
}

def score_model(model: ModelMetadata, role: str) -> float:
    reqs = ROLE_REQUIREMENTS.get(role)
    if not reqs:
        return 0.0
    
    score = 0.0
    
    # 1. Tier score (lower tier is better/higher priority for quality)
    # We want Extreme (1) to be higher than High (2)
    score += (5 - int(model.tier)) * 20
    
    # 2. Capability match
    for cap in reqs["preferred_capabilities"]:
        if cap in model.capabilities:
            score += 10
            
    # 3. Penalty for being below min_tier
    if int(model.tier) > int(reqs["min_tier"]):
        score -= 50
        
    return score

def get_prioritized_models(role: str | None = None, allowed_models: list[str] | None = None, preferred_family: str | None = None,
                           avoid_family: str | None = None, required_abilities: set[str] | frozenset[str] | list[str] | tuple[str, ...] | None = None,
                           free_only: bool = False) -> list[str]:
    """
    Returns a list of model IDs prioritized by suitability for the role.
    - role: The role to prioritize for (planner, builder, etc.)
    - allowed_models: Restriction list (IDs or aliases)
    - preferred_family: If specified, models in this family get a boost
    - avoid_family: If specified, and another family has a model that meets the role's minimum tier, this family's
      models go after every other one (the architect verifying a plan is independent of the planner's family where a
      capable one is allowed). Without such a model the best one is used, whatever its family.
    """
    all_models = get_all_models()
    
    # Filter by allowed_models if provided
    if allowed_models:
        filtered = []
        for m_id in allowed_models:
            m = get_model(m_id)
            if m:
                filtered.append(m)
        models_to_score = filtered
    else:
        models_to_score = all_models

    # Filter by free_only if requested (never silently fall back to paid in free-only mode).
    if free_only:
        models_to_score = [m for m in models_to_score if m.cost_factor == 0.0]

    # Filter by required capabilities for the role (or explicit override).
    # Never restore incapable candidates when the eligible set is empty.
    needed = frozenset(required_abilities) if required_abilities is not None else capability_checks.needs(role)
    text_only: list[ModelMetadata] = []  # can still review: what one would have opened is looked up for it (llm.run_llm, project_lookup)
    if needed:
        able = [m for m in models_to_score if not capability_checks.lacks(m, needed, role)]
        if role == ModelRole.REVIEWER and "repo_read" in needed:
            text_only = [m for m in models_to_score if m not in able and not capability_checks.lacks(m, needed - {"repo_read"}, role)]
        models_to_score, text_only = (able, text_only) if able else (text_only, [])

    # Leave out models their provider can't run now, unless that would leave nothing to try.
    available = [m for m in models_to_score if model_usable(m)]
    models_to_score = available or [m for m in models_to_score if m.family != "opencode" and not m.id.startswith("groq/")]
    # Free AI only: they come after every model that can open files, for when those are out of usage, before or during the call.
    last_resort = [m.id for m in text_only if free_only and runnable_here(m)]

    if not role:
        # Default fallback list logic (High tier first, then Medium, then Low)
        sorted_models = sorted(models_to_score, key=lambda m: (m.tier, m.id))
        return [m.id for m in sorted_models] + last_resort

    # Score and sort
    min_tier = int((ROLE_REQUIREMENTS.get(role) or {}).get("min_tier", ModelTier.LOW))
    avoid = bool(avoid_family) and any(m.family != avoid_family and int(m.tier) <= min_tier for m in models_to_score)
    preferences = model_stats.builder_preferences() if role == ModelRole.BUILDER else {}
    scored_models = []
    for m in models_to_score:
        score = score_model(m, role) + preferences.get(m.id, 0.0)
        
        # Boost preferred family
        if preferred_family and m.family == preferred_family:
            score += 25
        if avoid and m.family == avoid_family:
            score -= 1000
            
        scored_models.append((m, score))
        
    # Sort by score (descending)
    scored_models.sort(key=lambda x: x[1], reverse=True)
    
    return [m[0].id for m in scored_models] + last_resort

def job_role(job: dict[str, Any] | None) -> str:
    """Map a job's pending stage or status to the ModelRole used for execution eligibility."""
    if not isinstance(job, dict):
        return ModelRole.BUILDER
    explicit = str(job.get("role") or job.get("stage") or "").strip().lower()
    if explicit in {"plan", "planning", "planner", "design", "designing", "intake", "clarifying"}:
        return ModelRole.PLANNER
    if explicit in {"verify", "verifying", "verification", "final_check", "verifier"}:
        return ModelRole.VERIFIER
    if explicit in {"review", "reviewing", "reviewer"}:
        return ModelRole.REVIEWER
    if explicit in {"build", "building", "debug", "debugging", "fix", "fixing", "builder"}:
        return ModelRole.BUILDER
    if isinstance(job.get("outcome_verification"), dict) and job["outcome_verification"].get("state") == "running":
        return ModelRole.VERIFIER
    status = str(job.get("status") or "").strip().lower()
    if status in {"planning", "designing", "new"}:
        return ModelRole.PLANNER
    if status in {"verifying"}:
        return ModelRole.VERIFIER
    if status in {"reviewing", "review-needed"}:
        return ModelRole.REVIEWER
    return ModelRole.BUILDER


def job_free_only(job: dict[str, Any] | None, settings: dict[str, Any] | None = None) -> bool:
    """Preserve existing job-level cost policies rather than overwriting them with later project settings."""
    if not isinstance(job, dict):
        return bool((settings or {}).get("free_only") is True)
    if "free_only" in job:
        return bool(job["free_only"])
    allowed = job.get("allowed_models")
    if isinstance(allowed, list) and allowed:
        metas = [m for mid in allowed if (m := get_model(str(mid)))]
        if metas and all(m.cost_factor == 0.0 for m in metas):
            return True
    return False


def local_machine_permitted(root: Path, job: dict[str, Any] | None) -> bool:
    """True when this local computer is permitted to run `job` per assigned_machine / allowed_machines."""
    if not isinstance(job, dict):
        return True
    assigned = str(job.get("assigned_machine") or "").strip()
    allowed_names = [str(m).strip() for m in (job.get("allowed_machines") or []) if str(m).strip()]
    machines: list[dict[str, Any]] = []
    try:
        from orchestrator import ai_providers
        machines = ai_providers.effective_machines(root)
    except Exception:
        machines = []

    if assigned:
        match = next((m for m in machines if str(m.get("name") or "").strip() == assigned), None)
        if match is not None:
            if match.get("enabled", True) is False or match.get("execution_mode", "local") != "local":
                return False
        elif assigned.lower() != "local":
            return False

    if allowed_names and "all" not in {m.lower() for m in allowed_names}:
        local_machines = [m for m in machines if m.get("execution_mode", "local") == "local"]
        if local_machines:
            enabled_local_names = {
                str(m.get("name") or "").strip()
                for m in local_machines
                if m.get("enabled", True) is not False and str(m.get("name") or "").strip()
            }
            if not (enabled_local_names & set(allowed_names)):
                return False
        elif "local" not in {m.lower() for m in allowed_names}:
            return False

    local_entries = [m for m in machines if m.get("execution_mode", "local") == "local"]
    if local_entries and not any(m.get("enabled", True) is not False for m in local_entries):
        return False
    return True


def may_use_what_is_ready(job: dict[str, Any] | None) -> bool:
    """Whether the job's list of models is only what was ready when it was made, so one connected since may do its work too."""
    return isinstance(job, dict) and (not job.get("allowed_models") or job.get("models_automatic") is True)


def job_has_eligible_route(
    root: Path,
    job: dict[str, Any] | None = None,
    *,
    free_only: bool | None = None,
    allowed_models: list[str] | None = None,
    role: str | None = None,
) -> bool:
    """Authoritative check: True when at least one eligible, unheld model is ready on a permitted local machine."""
    try:
        from orchestrator import project_chat, project_setup
        if job is not None and not local_machine_permitted(root, job):
            return False
        eff_free = job_free_only(job) if free_only is None else bool(free_only)
        eff_allowed = (job.get("allowed_models") or None) if (allowed_models is None and isinstance(job, dict)) else (allowed_models or None)
        eff_role = job_role(job) if role is None else role
        ready = set(project_setup.models_ready_here(root))
        if eff_allowed and may_use_what_is_ready(job):
            eff_allowed = [*eff_allowed, *sorted(ready - set(eff_allowed))]
        candidates = get_prioritized_models(
            role=eff_role,
            allowed_models=eff_allowed,
            free_only=eff_free,
        )
        checks = project_chat.load_checks()
        return any(
            mid in ready and not project_chat.out_of_usage(mid, checks)
            for mid in candidates
        )
    except Exception:
        return False


def resolve_builder_model(job: dict[str, Any]) -> str:
    """Return the job's configured builder model, or fall back to planner/reviewer/prioritized builder. Work built in one piece that
    failed twice in a row goes to the strongest model of the job (step_up)."""
    from orchestrator import step_up
    if stronger := step_up.builder(job):
        return stronger
    configured = str(job.get("builder") or "").strip()
    if configured:
        return configured
    for key in ("planner", "reviewer"):
        candidate = str(job.get(key) or "").strip()
        if candidate:
            return candidate
    prioritized = get_prioritized_models(role=ModelRole.BUILDER, allowed_models=job.get("allowed_models"))
    if prioritized:
        return prioritized[0]
    raise RuntimeError("No builder model configured on job and no usable builder model is available.")


STRATEGIES = ("fastest", "balanced", "conserve")


def builder_for_task(task: dict[str, Any], job: dict[str, Any], index: int | None = None) -> str | None:
    """The builder for one plan task, within the job's allowed models. Follows the project's Speed vs AI usage setting
    (`job["compute_strategy"]`) and the task's profile (task_profile), so AI usage is spent where it matters most:

    - Finish fastest: always the job's builder.
    - Balanced (default): a task the planner marked small goes to a free or local coding model, then the least-cost one.
    - Save AI usage: medium tasks may go to them too.
    - Either way, risky work (auth, billing, privacy, schemas, protocols) or work that needs strong reasoning stays on the
      job's builder, and a model must be able to do what the task needs (edit files, run commands, long context).
    - A cheaper model whose record on this project (`job["model_track_record"]`, model_stats) shows it failing tasks like
      this one more often than not first time is passed over.
    - Whatever the setting, a task (`index` in the plan) that failed twice in a row goes to the strongest model of the job (step_up)."""
    from orchestrator import step_up, task_profile
    if index is not None and (stronger := step_up.builder(job, index)):
        return stronger
    configured_builder = job.get("builder")
    strategy = job.get("compute_strategy") if job.get("compute_strategy") in STRATEGIES else "balanced"
    shape = task_profile.profile(task, 0)
    complexity = str(task.get("complexity") or "").strip().lower()
    cheap_enough = complexity in {"small", "simple"} or (strategy == "conserve" and shape["reasoning"] in {"low", "medium"})
    if strategy == "fastest" or shape["risk"] == "high" or shape["reasoning"] == "high" or not cheap_enough:
        return configured_builder

    from orchestrator import model_stats
    allowed = job.get("allowed_models")
    needs = set(shape["capabilities"]) | task_profile.needs(task, job)
    record = job.get("model_track_record") or {}
    candidates = [
        model for model_id in get_prioritized_models(ModelRole.BUILDER, allowed_models=allowed, **({"free_only": True} if job_free_only(job) else {}))
        if (model := get_model(model_id)) and ModelCapability.CODING in model.capabilities and not capability_checks.lacks(model, needs, ModelRole.BUILDER)
        and not model_stats.unproven_for(record, model.id, shape["reasoning"])  # it keeps failing this kind of task here
    ]
    if not candidates:
        return configured_builder

    def is_free_or_local(model: ModelMetadata) -> bool:
        if model.family in {"ollama", "qwen"}:
            return True
        return model.family == "opencode" and model.cost_factor == 0

    def selection_key(model: ModelMetadata) -> tuple[int, int, float, int, str]:
        free_or_local = is_free_or_local(model)
        known_cost = model.cost_factor if model.cost_factor > 0 else float("inf")
        tier = -int(model.tier) if free_or_local else int(model.tier)
        proven = 0 if model_stats.proven_for(record, model.id, shape["reasoning"]) else 1  # a record of doing tasks like this here comes first
        return (0 if free_or_local else 1, proven, known_cost, tier, model.id)

    selected = min(candidates, key=selection_key)
    return selected.id


# --------------------------------------------------------------------------- Auto: the best model for each role, per job

AUTO = "auto"
SIMPLE, STANDARD, COMPLEX = "simple", "standard", "complex"

# The tier each role should reach, so a small job doesn't pay for a frontier model.
_TARGET_TIER = {
    SIMPLE: {ModelRole.PLANNER: ModelTier.MEDIUM, ModelRole.BUILDER: ModelTier.MEDIUM, ModelRole.REVIEWER: ModelTier.LOW},
    STANDARD: {ModelRole.PLANNER: ModelTier.HIGH, ModelRole.BUILDER: ModelTier.HIGH, ModelRole.REVIEWER: ModelTier.MEDIUM},
    COMPLEX: {ModelRole.PLANNER: ModelTier.EXTREME, ModelRole.BUILDER: ModelTier.EXTREME, ModelRole.REVIEWER: ModelTier.HIGH},
}
_COMPLEX_SIGNALS = re.compile(
    r"race condition|deadlock|memory leak|concurren|thread|intermittent|flaky|data loss|corrupt|"
    r"security|vulnerab|architect|refactor|rewrite|migrat|redesign|across the (app|codebase)", re.IGNORECASE)
_BROAD_QUALITY_SIGNALS = re.compile(
    r"\b(realistic|realism|lifelike|visuals?|shader|shaders|render(?:ing)?|lighting|foliage|vegetation|"
    r"terrain|animation|physics|optimi[sz]e|performance|overhaul|polish|enhance|revamp|more\s+natural)\b", re.IGNORECASE)
_SIMPLE_SIGNALS = re.compile(r"\b(typo|rename|copy change|wording|label|tweak|bump|colou?r|spacing|padding)\b", re.IGNORECASE)
_LONG_BRIEF_CHARS = 4000
_SHORT_BRIEF_CHARS = 200


@dataclass
class JobProfile:
    job_type: str = "feature"
    complexity: str = STANDARD
    needs_vision: bool = False
    needs_context: bool = False
    reasons: list[str] = field(default_factory=list)


def profile_job(job_type: str, text: str = "", stitch: bool = False) -> JobProfile:
    """What the job needs, read from its type and brief by rules rather than a model call."""
    profile = JobProfile(job_type=job_type, needs_vision=stitch or job_type == "design")
    match = _COMPLEX_SIGNALS.search(text)
    if len(text) > _LONG_BRIEF_CHARS:  # needs a large context, but length alone doesn't make the job hard
        profile.needs_context = True
        profile.reasons.append("the brief is long, so the planner needs a large context")
    if match:
        profile.complexity = COMPLEX
        profile.reasons.append(f'the brief mentions "{match.group(0).lower()}"')
    elif job_type == "quick" and _BROAD_QUALITY_SIGNALS.search(text) and not _SIMPLE_SIGNALS.search(text):
        profile.complexity = STANDARD
        profile.reasons.append("the quick request asks for broad or qualitative changes")
    elif job_type == "quick":
        profile.complexity = SIMPLE
        profile.reasons.append("it is a quick job")
    elif len(text) <= _SHORT_BRIEF_CHARS and _SIMPLE_SIGNALS.search(text):
        profile.complexity = SIMPLE
        profile.reasons.append("it is a short, small change")
    if profile.needs_vision:
        profile.reasons.append("it involves visual design")
    if job_type == "bug":
        profile.reasons.append("bugs need a builder that can reason about causes")
    if not profile.reasons:
        profile.reasons.append("it looks like a standard job")
    return profile


def _role_capabilities(role: str, profile: JobProfile) -> list[ModelCapability]:
    if role in (ModelRole.PLANNER, ModelRole.ARCHITECT):
        caps = [ModelCapability.REASONING, ModelCapability.CONTEXT]
        return caps + [ModelCapability.VISION] if profile.needs_vision else caps
    if role == ModelRole.BUILDER:
        return [ModelCapability.CODING, ModelCapability.REASONING if profile.job_type == "bug" else ModelCapability.CONTEXT]
    return [ModelCapability.REASONING, ModelCapability.SPEED]


def _unproven(model: ModelMetadata) -> bool:
    """A small local model, or an agent running whatever model it was set up with (Hermes): its strength isn't known."""
    return bool({"ollama", "hermes"} & set(model.required_clis))


def quality_tier(model: ModelMetadata) -> int:
    return ModelTier.LOW if _unproven(model) else model.tier  # shouldn't outrank a hosted model that is known to be strong


def _version(model: ModelMetadata) -> tuple[int, ...]:
    found = re.search(r"\d+(?:[.-]\d+)*", model.id)
    # A release date suffix (claude-haiku-4-5-20251001) names the same model, not a newer one.
    return tuple(int(part) for part in re.split(r"[.-]", found.group(0)) if len(part) < 8) if found else ()


def _role_key(model: ModelMetadata, role: str, profile: JobProfile) -> tuple:
    """Fit for a role: reach the target tier without overshooting, have what the role needs, then cost and recency."""
    target = _TARGET_TIER[profile.complexity][ModelRole.PLANNER if role == ModelRole.ARCHITECT else role]
    tier = quality_tier(model)
    lacking = ((role == ModelRole.BUILDER and ModelCapability.CODING not in model.capabilities)
               or (role == ModelRole.PLANNER and profile.needs_vision and ModelCapability.VISION not in model.capabilities)
               or (role == ModelRole.PLANNER and profile.needs_context and ModelCapability.CONTEXT not in model.capabilities))
    return (lacking, max(0, tier - target), max(0, target - tier), _unproven(model),  # on a tie, a known hosted model wins
            -sum(cap in model.capabilities for cap in _role_capabilities(role, profile)), model.cost_factor,
            (*(-part for part in _version(model)), 1), model.id)  # the trailing 1 sorts 6.1 ahead of 6


def auto_candidates(allowed_models: list[str]) -> list[ModelMetadata]:
    """Allowed models that can run here now: the tool is installed, the provider offers it, and it writes code."""
    found = {}
    for entry in allowed_models:
        meta = get_model(entry)
        if meta and runnable_here(meta):
            found[meta.id] = meta
    return list(found.values())


def auto_assign_roles(allowed_models: list[str], profile: JobProfile | None = None) -> dict[str, str]:
    """The best architect, planner, builder and reviewer for this job from the allowed models; {} when none can run.

    Separate from get_prioritized_models, whose quality-first order drives runtime fallbacks and would give every
    role the most expensive model."""
    profile = profile or JobProfile()
    candidates = auto_candidates(allowed_models)
    if not candidates:
        return {}
    preferences = model_stats.builder_preferences()
    def pick(role):
        def rank(m):
            key = _role_key(m, role, profile)
            return (*key[:-2], -preferences.get(m.id, 0.0), *key[-2:]) if role == ModelRole.BUILDER else key
        return min(candidates, key=rank)
    planner, builder, architect = pick(ModelRole.PLANNER), pick(ModelRole.BUILDER), pick(ModelRole.ARCHITECT)
    target = _TARGET_TIER[profile.complexity][ModelRole.REVIEWER]
    # An independent review: a different model, from another provider when that costs no quality.
    reviewer = min(candidates, key=lambda m: (model_stats.identity(m.id) == model_stats.identity(builder.id), max(0, quality_tier(m) - target), _unproven(m),
                                              m.family == builder.family, _role_key(m, ModelRole.REVIEWER, profile)))
    return {ModelRole.ARCHITECT: architect.id, ModelRole.PLANNER: planner.id, ModelRole.BUILDER: builder.id,
            ModelRole.REVIEWER: reviewer.id}
