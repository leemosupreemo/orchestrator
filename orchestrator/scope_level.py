"""Scope level: how much planning a request needs (adaptive product planning, slice 1;
docs/superpowers/specs/2026-12-12-adaptive-product-planning-audit.md).

New job's one reading (`intake.interpret_prompt`) already classifies a request, so this adds no model call. It gives the
`scope` of that reading five values, S1 to S5, and turns the one it chose into what the planner must produce, so a button's
colour is planned as a change and a multiplayer card game as a product, without anyone choosing:

    S1 atomic change    the approach and how it is verified
    S2 feature          requirements, acceptance criteria and a plan of jobs
    S3 small product    a lightweight product specification and a delivery plan
    S4 complex product  a product specification, the architecture, the major capabilities and the first increment
    S5 large product    a vision, a phased roadmap, the foundational decisions and the first bounded increment

Scope and risk are separate: a small request that is risky (`risk: high`) keeps its small plan and gets the Senior
Architect's independent review (`needs_oversight`), not a bigger hierarchy. Everything here is pure over the reading, and
the level is always read from `job["intake"]`, never stored beside it: the only thing a job records is that it was
reassessed (`reassess`), because that is new information.
"""
from __future__ import annotations

from typing import Any

from orchestrator import plan_size

SCOPES = ("atomic change", "feature", "small product", "complex product", "large product")
LEVELS = {scope: f"S{n}" for n, scope in enumerate(SCOPES, 1)}
NAMES = {"S1": "Quick change", "S2": "Feature", "S3": "Small product", "S4": "Complex product", "S5": "Large product"}

# Readings stored before the split into small, complex and large products. A "product" was the broad case, so it is read as
# the lighter one; planning can only be raised from there (`reassess`), never silently skipped.
LEGACY = {"epic": "complex product", "product": "small product"}

# What each level must produce (the brief's table).
REQUIRED = {
    "S1": ("the direct approach to the change", "how it will be verified"),
    "S2": ("requirements", "acceptance criteria", "a plan of jobs and tasks"),
    "S3": ("a lightweight product specification (what it is, who it is for, the core requirements, design direction)",
           "a single job with coordinated tasks (split into multiple jobs only when justified by genuine dependencies, complexity, or execution limits)"),
    "S4": ("a product specification", "the architecture and its constraints", "the major capabilities and what depends on what",
           "a plan for the first increment only"),
    "S5": ("the product vision", "a phased roadmap", "the foundational decisions that define the product",
           "a plan for the first bounded increment only"),
}


def normalize_scope(value: Any, default: str = "") -> str:
    """One of SCOPES for a reading's `scope` (an older value is mapped), else `default`."""
    v = str(value or "").strip().lower()
    v = LEGACY.get(v, v)
    return v if v in SCOPES else default


def level(classification: Any) -> str:
    """S1 to S5 for a reading, "" when it has no scope (no reading, or one that couldn't be read: planned as before)."""
    c = classification if isinstance(classification, dict) else {}
    scope = normalize_scope(c.get("scope"))
    if not scope:
        return ""
    # Judged by what it takes, not by what it was called: a "change" that is highly complex is planned as a feature.
    if scope == "atomic change" and c.get("complexity") == "high":
        return "S2"
    return LEVELS[scope]


def needs_oversight(classification: Any) -> bool:
    """A high-risk request gets the Senior Architect's independent review whatever its size (risk is not scope)."""
    return isinstance(classification, dict) and classification.get("risk") == "high"


def require_review(intake: Any, job_type: str) -> bool:
    """`require_intent_review` for `risk_engine.should_run_architect_verifier`: feature jobs always, and a risky request."""
    seen = intake if isinstance(intake, dict) else {}
    return job_type == "feature" or needs_oversight(seen.get("classification"))


# Planning budgets per scope level: keep planning proportional to complexity without truncating real requirements. The counts are
# soft (`_budget_line`); `corrections` and `minutes` bound YOLO's automatic corrections (`planning_limits`).
PLANNING_BUDGETS = {
    "S1": {"tasks": "1", "assumptions": 2, "constraints": 2, "risks": 1, "corrections": 1, "minutes": 5},
    "S2": {"tasks": "1-3", "assumptions": 5, "constraints": 5, "risks": 3, "corrections": 2, "minutes": 10},
    "S3": {"tasks": "1-5", "assumptions": 5, "constraints": 5, "risks": 3, "corrections": 2, "minutes": 10},
    "S4": {"tasks": "3-8", "assumptions": 10, "constraints": 10, "risks": 5, "corrections": 3, "minutes": 20},
    "S5": {"tasks": "3-8", "assumptions": None, "constraints": None, "risks": None, "corrections": 3, "minutes": 30},
}


def planning_limits(classification: Any, *, stories: int = 0, tasks: int = 0) -> dict[str, Any]:
    """How long YOLO may go on correcting a plan its review sent back: {level, corrections, minutes}.

    By the request's level, raised when the plan came out bigger than the request was read to be (`reassess`). A high-risk request,
    and one with no reading, gets the full allowance (S4's): a small budget has to be earned by a reading that says it is small."""
    lv = level(classification)
    if lv:
        lv = (reassess(lv, stories=stories, tasks=tasks) or {}).get("level", lv)
    full = not lv or needs_oversight(classification)
    corrections, minutes = (PLANNING_BUDGETS[lv][k] if lv else 0 for k in ("corrections", "minutes"))
    if full:
        corrections, minutes = (max(v, PLANNING_BUDGETS["S4"][k]) for v, k in ((corrections, "corrections"), (minutes, "minutes")))
    return {"level": lv, "corrections": corrections, "minutes": minutes}


def review_block(depth: str) -> str:
    """What the request's own detail (`living_spec.assess_input_depth`) means for reviewing its plan: "" when it is in between."""
    if depth == "sparse":
        return ("### HOW MUCH THE REQUEST SAYS ###\nVery little. What it leaves open and is cheap to change later is the builder's to choose, "
                "not a gap in the plan. A choice that is costly to undo, or that changes what the person gets, still matters.\n\n")
    if depth == "detailed":
        return ("### HOW MUCH THE REQUEST SAYS ###\nA lot. Check that the plan covers each thing it asks for; what it already settles is not open "
                "to another preference.\n\n")
    return ""


def _budget_line(lv: str) -> str:
    b = PLANNING_BUDGETS.get(lv)
    if not b:
        return ""
    parts = []
    if b.get("assumptions") is not None:
        parts.append(f"<={b['assumptions']} assumptions")
    if b.get("constraints") is not None:
        parts.append(f"<={b['constraints']} constraints")
    if b.get("risks") is not None:
        parts.append(f"<={b['risks']} material risks")
    if b.get("tasks"):
        parts.append(f"{b['tasks']} tasks")
    if not parts:
        return ""
    return f"Soft budget (do not drop real requirements): aim for {', '.join(parts[:-1])}, and {parts[-1]}." if len(parts) > 1 else f"Soft budget: aim for {parts[0]}."


def block(classification: Any) -> str:
    """The planner's instruction for this request's level ("" for no reading, which leaves planning exactly as it was).

    It names what to produce and, above S2, to plan only the first increment in detail and leave the rest as headlines
    (the rolling wave `living_spec` already follows: one ready story, the others deferred)."""
    lv = level(classification)
    if not lv:
        return ""
    produce = "; ".join(REQUIRED[lv])
    lines = [f"PLANNING DEPTH ({lv}, {NAMES[lv].lower()}): produce {produce}."]
    budget = _budget_line(lv)
    if lv == "S1":
        lines.append("Keep it to the change itself: no new requirements document, no extra stories, no new structure.")
        if budget:
            lines.append(budget)
    elif lv == "S2":
        lines.append("Keep it to one coherent feature; no product-level documents.")
        if budget:
            lines.append(budget)
    elif lv == "S3":
        lines.append("Plan the whole small product as a single job with coordinated tasks; split into multiple jobs only when justified by genuine dependencies, complexity, or execution limits. Keep the specification short.")
        if budget:
            lines.append(f"{budget} Define verification outcomes rather than prescribing every test function name.")
        lines.append("Distinguish explicit requirements, essential inferred functionality, and optional enhancements. Keep optional enhancements as suggestions; do not create deferred jobs or unrequested delivery phases.")
    else:
        lines.append("Plan only the first increment in detail and keep every later one as a one-line headline with what it "
                     "needs first; do not decompose work that depends on something not yet built or decided.")
        if budget:
            lines.append(budget)
        lines.append("Put the choices that define the product (not implementation details) to the person as questions, "
                     "each with a recommendation, and continue with whatever does not depend on them.")
    if needs_oversight(classification):
        lines.append("This request is high risk: say what could go wrong and how each risk is checked; it is reviewed independently.")
    return "\n".join(lines)


# Outcomes (user stories) in one plan from which it is a product, not a feature: a feature's plan is one to three of them.
PRODUCT_STORIES = 4


def reassess(current: str, *, stories: int, tasks: int) -> dict[str, str] | None:
    """A higher level once planning shows the request is bigger than it was read to be, else None.

    From what the plan came to: a quick change (S1) that came to more than one outcome or more tasks than a small plan holds is a
    feature (S2); a quick change or a feature whose plan came to `PRODUCT_STORIES` outcomes or more is a small product (S3). Only
    ever up, and never past S3: S4 and S5 mean architecture and a phased roadmap, which a plan's size can't show, so only a person
    (or a fresh reading of the request) makes it one. A level is never lowered by this: a larger reading that planning finds small
    is still planned in full once."""
    if current in ("S1", "S2") and stories >= PRODUCT_STORIES:
        return {"level": "S3", "from": current, "reason": f"The plan came to {stories} outcomes, more than a feature: it is a small product."}
    if current == "S1" and (stories > 1 or tasks > plan_size.SMALL_TASKS):
        why = f"{stories} outcomes" if stories > 1 else f"{tasks} tasks"
        return {"level": "S2", "from": "S1", "reason": f"The plan came to {why}, more than a quick change."}
    return None
