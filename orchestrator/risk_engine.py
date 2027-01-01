"""Deterministic Ambiguity & Risk Engine and Lightweight Gate Policy.

Evaluates uncertain decisions along three qualitative dimensions:
- Confidence:    "high" | "low" (supported by explicit sources or repo evidence)
- Impact:        "low"  | "high" (how much getting it wrong matters to product/users/security)
- Reversibility: "easy" | "costly" (how expensive it is to change later)

Applies an explicit decision policy:
- Conflicting explicit requirements       -> Stop & clarify conflict (Intent Gate)
- High confidence, low risk               -> Proceed automatically
- Low confidence, low impact, reversible  -> Choose a reasonable default and document it in assumptions
- Low confidence, technically investigable-> Inspect the repository for evidence; proceed if resolved
- Low confidence, high impact / costly    -> Request targeted human input (Intent Gate)

Also evaluates the Plan Gate and determines when a clear, low-risk, reversible change
can auto-pass the Intent and Plan gates.
"""
from __future__ import annotations

from pathlib import Path, PurePosixPath
import re
from typing import Any

from orchestrator import first_packages, plan_size, reuse_brief, scope_check, slice_check

UNSAFE_OR_IRREVERSIBLE_PATTERNS = re.compile(
    r"\b("
    r"privacy|private|personal data|pii|expose account|public profile|auth|authentication|authorization|permission|role|token|secret|credential|"
    r"billing|payment|subscription|charge|price|pricing|"
    r"delete (?:production |user |customer )?data|drop table|destructive|irreversible"
    r")\b",
    re.IGNORECASE,
)

# Decisions YOLO never takes on a default, however settled they look: wider than the patterns above, since a miss here isn't asked about.
ALWAYS_ASK_PATTERNS = re.compile(
    r"\b(privacy|private|personal|pii|gdpr|public(?:ly)? (?:profile|visible)|auth\w*|log[- ]?ins?|sign[- ]?(?:ins?|ups?)|passwords?|permissions?|roles?|"
    r"tokens?|secrets?|credentials?|api keys?|encrypt\w*|keychain|billing|payments?|pay|checkout|purchases?|subscriptions?|charges?|prices?|pricing|"
    r"delet\w+|eras\w+|wip(?:e|es|ed|ing)|purg\w+|overwrit\w+|destructive|irreversible|drop table|data loss|"
    r"schemas?|migrat\w+|databases?|data models?|persistent formats?|wire protocol|api_version|breaking changes?|public apis?|third-party dependenc\w+)\b",
    re.IGNORECASE,
)
# What `evaluate` did with a decision that has an answer. "clarify" is the one that waits for the person.
SETTLED_ACTIONS = {"proceed", "investigated_and_resolved", "assume_default", "assume_hypothesis", "optional_question"}

PRODUCT_HYPOTHESIS_PATTERNS = re.compile(
    r"\b("
    r"rank|ranking|eligible score|tie|ties|tie-breaker|fairness|scoring rule|retry count|retries count|"
    r"sort order|filter default|bonus points|multiplier|threshold"
    r")\b",
    re.IGNORECASE,
)

HIGH_IMPACT_PATTERNS = re.compile(
    r"\b("
    r"privacy|private|personal data|pii|expose account|public profile|auth|authentication|authorization|permission|role|token|secret|credential|"
    r"billing|payment|subscription|charge|price|pricing|"
    r"rank|ranking|eligible score|tie|ties|tie-breaker|fairness|scoring rule|retry count|retries count|"
    r"delete (?:production |user |customer )?data|drop table|destructive|irreversible"
    r")\b",
    re.IGNORECASE,
)

COSTLY_REVERSIBILITY_PATTERNS = re.compile(
    r"\b("
    r"schema|migration|database|data model|persistent format|wire protocol|api_version|breaking change|public api|"
    r"encryption|keychain|third-party dependency|architecture overhaul"
    r")\b",
    re.IGNORECASE,
)

LOW_RISK_UI_PATTERNS = re.compile(
    r"\b("
    r"button style|button styling|color|colour|spacing|padding|margin|icon|badge|tooltip|placeholder|copy|label| wording|"
    r"loading state|empty state|error toast|local variable|helper name"
    r")\b",
    re.IGNORECASE,
)

INVESTIGABLE_PATTERNS = re.compile(
    r"\b("
    r"existing|already exist|which file|which module|where is|how does current|current implementation|"
    r"existing model|existing service|existing endpoint|test framework|test runner|reuse"
    r")\b",
    re.IGNORECASE,
)

DOC_LABEL_SOURCE_RE = re.compile(r"(?:^|/)(?:readme(?:\.[a-z0-9]+)?|changelog(?:\.[a-z0-9]+)?|notes(?:\.[a-z0-9]+)?)$|\b(?:readme|doc label|comment)\b", re.IGNORECASE)
CODE_OR_MANIFEST_SOURCE_RE = re.compile(
    r"\.(?:json|asset|prefab|mat|meta|cs|swift|py|ts|tsx|js|jsx|go|rs|kt|java|rb|cpp|c|h|hpp|shader|hlsl|glsl|yaml|yml|toml|xml|plist|xcodeproj|pbxproj)$",
    re.IGNORECASE,
)
SELF_RESOLVED_CONFLICT_RE = re.compile(
    r"^(?:use|prefer|follow|trust|ground\s+in|rely\s+on|target)\s+(?:the\s+)?(?:verified|actual|existing|shipped|canonical|manifest|asset|code)\b",
    re.IGNORECASE,
)
AUTHORITATIVE_CONFLICT_SOURCES = {"prd.md#not this", "docs/architecture.json", "user_request#constraint"}
# A part of a bigger job inherits its job's constraints (progressive decomposition); its own assignment is more specific.
INHERITED_SOURCE_RE = re.compile(r"\binherited\b", re.IGNORECASE)
OWN_ASSIGNMENT_SOURCE_RE = re.compile(r"\b(?:assigned|assignment|final override|this part|own story|story-\d+|R-\d+)\b", re.IGNORECASE)
NON_GOAL_RE = re.compile(r"\b(?:non-goals?|out of scope|not this|won'?t do|must not)\b", re.IGNORECASE)


def _auto_resolve_repo_conflict(conflict: dict[str, Any]) -> tuple[bool, str, str]:
    """Return `(resolved, assumption_text, winning_source)` when a reported conflict is actually a doc/README label vs. verified code/manifest."""
    if not isinstance(conflict, dict):
        return False, "", ""
    src_a = str(conflict.get("source_a") or "").strip()
    src_b = str(conflict.get("source_b") or "").strip()
    desc = " ".join(str(conflict.get("description") or "").split()).strip()
    if src_a.lower() in AUTHORITATIVE_CONFLICT_SOURCES or src_b.lower() in AUTHORITATIVE_CONFLICT_SOURCES:
        return False, "", ""

    # What a part inherited from its job against the part's own assignment: the part's own, more specific one wins.
    # An inherited non-goal is the exception: it is how a job keeps its parts in scope, so that still needs a person.
    for inherited, own in ((src_a, src_b), (src_b, src_a)):
        if (INHERITED_SOURCE_RE.search(inherited) and OWN_ASSIGNMENT_SOURCE_RE.search(own) and not INHERITED_SOURCE_RE.search(own)
                and not NON_GOAL_RE.search(f"{inherited} {desc}")):
            return True, f"This part's own assignment ({own}) is followed over what it inherited from its job ({inherited}): {desc.rstrip('. ')}", own

    a_is_doc = bool(DOC_LABEL_SOURCE_RE.search(src_a))
    b_is_doc = bool(DOC_LABEL_SOURCE_RE.search(src_b))
    a_is_code = bool(CODE_OR_MANIFEST_SOURCE_RE.search(src_a)) and not a_is_doc
    b_is_code = bool(CODE_OR_MANIFEST_SOURCE_RE.search(src_b)) and not b_is_doc

    if (a_is_doc and b_is_code) or (b_is_doc and a_is_code):
        code_src = src_b if b_is_code else src_a
        doc_src = src_a if a_is_doc else src_b
        clean_desc = desc.rstrip(". ")
        text = (
            clean_desc
            if SELF_RESOLVED_CONFLICT_RE.search(clean_desc)
            else f"Use verified repository source `{code_src}` over `{doc_src}` ({clean_desc})"
        )
        return True, text, code_src

    if SELF_RESOLVED_CONFLICT_RE.search(desc):
        winner = src_b if b_is_code else (src_a if a_is_code else (src_b or src_a or "repository"))
        return True, desc.rstrip(". "), winner

    return False, "", ""


def classify_decision_risk(decision: dict[str, Any]) -> dict[str, Any]:
    """Apply deterministic guardrails to a decision's qualitative risk labels."""
    d = dict(decision)
    text = f"{d.get('question', '')} {d.get('proposed_default', '')}".strip()

    confidence = str(d.get("confidence") or "low").strip().lower()
    if confidence not in ("high", "low"):
        confidence = "low"
    impact = str(d.get("impact") or "low").strip().lower()
    if impact not in ("high", "low"):
        impact = "low"
    reversibility = str(d.get("reversibility") or "easy").strip().lower()
    if reversibility not in ("easy", "costly"):
        reversibility = "easy"
    resolvable_by = str(d.get("resolvable_by") or "default_assumption").strip().lower()

    # Guardrail 1: High-impact product/privacy/security/fairness topics cannot be silently treated as low-impact
    if HIGH_IMPACT_PATTERNS.search(text):
        impact = "high"
    # Guardrail 2: Schema, migration, protocol, and public API decisions are costly to reverse
    if COSTLY_REVERSIBILITY_PATTERNS.search(text):
        reversibility = "costly"
    # Guardrail 3: Purely cosmetic / conventional UI styling defaults with no high-impact signal stay low-impact & reversible
    if LOW_RISK_UI_PATTERNS.search(text) and not HIGH_IMPACT_PATTERNS.search(text) and not COSTLY_REVERSIBILITY_PATTERNS.search(text):
        impact = "low"
        reversibility = "easy"
    # Guardrail 4: Questions about existing repo structure are technically investigable
    if INVESTIGABLE_PATTERNS.search(d.get("question", "")) and resolvable_by == "default_assumption" and confidence == "low":
        resolvable_by = "repo_inspection"

    d.update(confidence=confidence, impact=impact, reversibility=reversibility, resolvable_by=resolvable_by)
    return d


def investigate_decision_in_repo(decision: dict[str, Any], root: Path | None) -> dict[str, Any] | None:
    """Inspect the repository for definitions or files that answer a technically investigable decision."""
    if root is None or not Path(root).is_dir():
        return None
    root = Path(root).resolve()
    query_text = f"{decision.get('question', '')} {decision.get('proposed_default', '')}"
    defs = reuse_brief.index(root)
    matches = reuse_brief.rank(defs, query_text, decision.get("evidence") or [])
    if not matches:
        return None
    top = matches[:3]
    summary = ", ".join(f"`{m['name']}` ({m['path']}:{m['line']})" for m in top)
    paths = list(dict.fromkeys(m["path"] for m in top))
    return {
        "question": decision.get("question", ""),
        "finding": f"Found matching repository definitions: {summary}",
        "evidence": paths,
    }


def _add_assumption(spec: dict[str, Any], text: str, reason: str, source: str = "risk_engine") -> None:
    text = " ".join(str(text or "").split()).strip()
    if not text:
        return
    assumptions = spec.setdefault("assumptions", [])
    existing = {(a.get("text", "") if isinstance(a, dict) else str(a)).lower() for a in assumptions}
    if text.lower() not in existing:
        assumptions.append({
            "text": text,
            "provenance": "inferred",
            "source": source,
            "reason": " ".join(str(reason or "").split()).strip(),
        })


def _add_hypothesis(spec: dict[str, Any], decision_id: str, question: str, chosen_default: str, category: str = "product_hypothesis") -> dict[str, str]:
    hypotheses = spec.setdefault("product_hypotheses", [])
    entry = {
        "id": decision_id or f"hyp-{len(hypotheses) + 1}",
        "question": " ".join(str(question or "").split()).strip(),
        "chosen_default": " ".join(str(chosen_default or "").split()).strip(),
        "category": category,
        "status": "active_hypothesis",
    }
    if not any(isinstance(h, dict) and h.get("question", "").lower() == entry["question"].lower() for h in hypotheses):
        hypotheses.append(entry)
    return entry


def evaluate(spec: dict[str, Any], *, root: Path | None = None, prototype_first: bool = False) -> dict[str, Any]:
    """Evaluate all conflicts and uncertain decisions in `spec` and determine Intent Gate outcome.

    When `prototype_first=True` (or `spec.get("prototype_first")`), reversible product-behavior
    questions (such as initial ranking, scoring, or tie-breaker rules) with a defensible default
    act by default as a v0.1 Product Hypothesis rather than blocking Time to First Experience (TTFE),
    while unsafe or irreversible decisions (privacy/PII, security/auth, billing, destructive data
    loss, or costly schema/protocol changes) still pause at the Intent Gate.
    """
    use_prototype_first = bool(prototype_first or spec.get("prototype_first"))
    raw_conflicts = list(spec.get("conflicts") or [])
    conflicts: list[dict[str, Any]] = []
    resolved_conflicts: list[dict[str, Any]] = []
    for c in raw_conflicts:
        is_resolved, assumption_text, winner_src = _auto_resolve_repo_conflict(c)
        if is_resolved:
            _add_assumption(
                spec,
                assumption_text,
                f"Verified repository code/manifest ({winner_src}) takes precedence over doc/README labels.",
                source=winner_src or "repo_inspection",
            )
            resolved_conflicts.append({**c, "resolved_by": winner_src, "assumption": assumption_text})
        else:
            conflicts.append(c)
    spec["conflicts"] = conflicts
    if resolved_conflicts:
        spec["resolved_conflicts"] = resolved_conflicts
    raw_decisions = list(spec.get("decisions") or [])

    evaluated_decisions: list[dict[str, Any]] = []
    investigations: list[dict[str, Any]] = []
    auto_assumed: list[dict[str, Any]] = []
    product_hypotheses: list[dict[str, str]] = []
    clarifications_needed: list[dict[str, Any]] = []
    optional_questions: list[dict[str, Any]] = []

    for raw in raw_decisions:
        d = classify_decision_risk(raw)
        text = f"{d.get('question', '')} {d.get('proposed_default', '')}".strip()
        is_unsafe_or_costly = bool(UNSAFE_OR_IRREVERSIBLE_PATTERNS.search(text) or COSTLY_REVERSIBILITY_PATTERNS.search(text))
        is_product_hypothesis = bool(PRODUCT_HYPOTHESIS_PATTERNS.search(text) and not is_unsafe_or_costly)

        # 1. High confidence and low risk -> Proceed automatically
        if d["confidence"] == "high" and d["impact"] == "low":
            d["action"] = "proceed"
            if d.get("proposed_default"):
                _add_assumption(spec, d["proposed_default"], "High-confidence, low-risk convention", source="risk_engine")
                product_hypotheses.append(_add_hypothesis(spec, d.get("id", ""), d["question"], d["proposed_default"], "convention"))
            evaluated_decisions.append(d)
            continue

        # 2. Technically investigable -> Inspect repository first
        if d["resolvable_by"] == "repo_inspection":
            inv = investigate_decision_in_repo(d, root)
            if inv:
                d["action"] = "investigated_and_resolved"
                d["evidence"] = list(dict.fromkeys([*(d.get("evidence") or []), *inv["evidence"]]))
                investigations.append(inv)
                resolution_text = d.get("proposed_default") or inv["finding"]
                _add_assumption(spec, resolution_text, inv["finding"], source="repo_inspection")
                evaluated_decisions.append(d)
                continue
            if d["impact"] == "low" and d["reversibility"] == "easy" and d.get("proposed_default"):
                d["action"] = "assume_default"
                _add_assumption(spec, d["proposed_default"], "Low-impact, reversible default after repo check", source="risk_engine")
                product_hypotheses.append(_add_hypothesis(spec, d.get("id", ""), d["question"], d["proposed_default"], "default_assumption"))
                auto_assumed.append(d)
                evaluated_decisions.append(d)
                continue

        # 3. Low confidence, low impact, reversible -> Choose reasonable default & document it
        if d["impact"] == "low" and d["reversibility"] == "easy":
            default_choice = d.get("proposed_default") or f"Follow existing codebase conventions for: {d['question']}"
            d["action"] = "assume_default"
            d["proposed_default"] = default_choice
            _add_assumption(spec, default_choice, f"Low-impact, reversible choice for '{d['question']}'", source="risk_engine")
            product_hypotheses.append(_add_hypothesis(spec, d.get("id", ""), d["question"], default_choice, "default_assumption"))
            auto_assumed.append(d)
            evaluated_decisions.append(d)
            continue

        # 4. Prototype-First TTFE optimization: reversible product-behavior hypotheses act by default for v0.1
        if use_prototype_first and is_product_hypothesis and d.get("proposed_default"):
            d["action"] = "assume_hypothesis"
            _add_assumption(
                spec,
                d["proposed_default"],
                f"v0.1 product hypothesis for '{d['question']}' (refine after experiencing preview)",
                source="prototype_hypothesis",
            )
            product_hypotheses.append(_add_hypothesis(spec, d.get("id", ""), d["question"], d["proposed_default"], "product_hypothesis"))
            auto_assumed.append(d)
            if d.get("options") or d.get("importance") in ("high_impact", "preference"):
                optional_questions.append(d)
            evaluated_decisions.append(d)
            continue

        # 4b. Explicitly classified non-blocking optional decisions (high_impact or preference) with a safe default
        if d.get("importance") in ("high_impact", "preference") and d.get("proposed_default") and not is_unsafe_or_costly and d["resolvable_by"] != "conflict_resolution":
            d["action"] = "optional_question"
            _add_assumption(
                spec,
                d["proposed_default"],
                f"Non-blocking {d['importance'].replace('_', '-')} default for '{d['question']}'",
                source="optional_question",
            )
            product_hypotheses.append(_add_hypothesis(spec, d.get("id", ""), d["question"], d["proposed_default"], "optional_default"))
            auto_assumed.append(d)
            optional_questions.append(d)
            evaluated_decisions.append(d)
            continue

        # 5. High confidence with an explicit proposed default that isn't marked human_decision
        if d["confidence"] == "high" and d.get("proposed_default") and d["resolvable_by"] != "human_decision":
            d["action"] = "proceed"
            _add_assumption(spec, d["proposed_default"], f"High-confidence interpretation for '{d['question']}'", source="risk_engine")
            product_hypotheses.append(_add_hypothesis(spec, d.get("id", ""), d["question"], d["proposed_default"], "high_confidence"))
            evaluated_decisions.append(d)
            continue

        # 6. Low confidence + (high impact or costly reversibility) -> Request targeted human clarification
        d["action"] = "clarify"
        clarifications_needed.append(d)
        evaluated_decisions.append(d)

    spec["decisions"] = evaluated_decisions

    # Build targeted human question if conflicts or high-impact clarifications exist
    question_lines: list[str] = []
    if conflicts:
        for idx, c in enumerate(conflicts, start=1):
            clean_desc = str(c.get("description") or "").strip().rstrip(".!?")
            question_lines.append(
                f"{idx}. Conflicting requirements between {c.get('source_a', 'request')} and {c.get('source_b', 'PRD')}: "
                f"{clean_desc}. Which requirement should take precedence?"
            )
    offset = len(question_lines)
    for idx, d in enumerate(clarifications_needed, start=1):
        q = d["question"]
        if d.get("proposed_default"):
            q = f"{q} (Proposed default: {d['proposed_default']})"
        if len(clarifications_needed) + offset > 1 and not re.match(r"^\d+[.)]\s", q):
            question_lines.append(f"{offset + idx}. {q}")
        else:
            question_lines.append(q)

    clarification_question = "\n".join(question_lines).strip()
    intent_gate_passed = not conflicts and not clarifications_needed

    if conflicts:
        overall_situation = "conflicting_requirements"
        behavior = "stop_conflict"
    elif clarifications_needed:
        overall_situation = "low_confidence_high_impact"
        behavior = "clarify"
    elif investigations:
        overall_situation = "low_confidence_investigated"
        behavior = "investigate"
    elif auto_assumed:
        overall_situation = "low_confidence_low_impact_reversible"
        behavior = "assume_default"
    else:
        overall_situation = "high_confidence_low_risk"
        behavior = "proceed"

    spec["open_questions"] = [d["question"] for d in clarifications_needed]

    return {
        "intent_gate_passed": intent_gate_passed,
        "situation": overall_situation,
        "behavior": behavior,
        "conflicts": conflicts,
        "decisions": evaluated_decisions,
        "investigations": investigations,
        "auto_assumed": auto_assumed,
        "product_hypotheses": product_hypotheses,
        "clarifications_needed": clarifications_needed,
        "clarification_question": clarification_question,
        "optional_questions": optional_questions,
    }


def _manifest_files(plan: dict[str, Any]) -> set[str]:
    files: set[str] = set()
    for f in plan.get("likely_files") or []:
        if str(f).strip():
            files.add(PurePosixPath(str(f).strip()).name)
    for task in plan.get("tasks") or []:
        if isinstance(task, dict):
            for f in task.get("likely_files") or []:
                if str(f).strip():
                    files.add(PurePosixPath(str(f).strip()).name)
    return files


def _touches_manifests(plan: dict[str, Any]) -> bool:
    return bool(_manifest_files(plan) & scope_check.MANIFESTS)


_THIRD_PARTY_PKG_NEGATED_RE = re.compile(
    r"\b(?:no|without|zero|not\s+adding)\s+(?:any\s+)?(?:new\s+)?(?:third[- ]party|external)\s+(?:package|dependency|library)\b",
    re.I,
)
_THIRD_PARTY_PKG_RE = re.compile(
    r"\b(?:add|adding|install|import|introduce)\b.*\b(?:third[- ]party|external)\b.*\b(?:package|dependency|library)\b"
    r"|\.package\s*\("
    r"|\bnew\s+(?:third[- ]party|external)\s+(?:package|dependency)\b",
    re.I,
)


def _adds_third_party_package(plan: dict[str, Any], spec: dict[str, Any] | None = None) -> bool | None:
    """True if adding a third-party package, False if explicitly none, None if Package.swift is touched without saying."""
    explicit = plan.get("adds_third_party_package")
    if explicit is None and isinstance(spec, dict):
        explicit = spec.get("adds_third_party_package")
    if isinstance(explicit, bool):
        return explicit
    texts = [str(plan.get("summary") or "")]
    for task in plan.get("tasks") or []:
        if isinstance(task, dict):
            texts.append(str(task.get("title") or ""))
            texts.append(str(task.get("description") or ""))
    if any(_THIRD_PARTY_PKG_NEGATED_RE.search(t) for t in texts):
        return False
    if any(_THIRD_PARTY_PKG_RE.search(t) for t in texts):
        return True
    return None


def _settled(decision: dict[str, Any]) -> bool:
    """The Intent Gate already took this decision on a stated default, and it isn't of a kind that always waits for the person."""
    text = " ".join(str(decision.get(k) or "") for k in ("question", "proposed_default", "why"))
    return bool(decision.get("action") in SETTLED_ACTIONS and str(decision.get("proposed_default") or "").strip()
                and not ALWAYS_ASK_PATTERNS.search(text))


def _plan_check_stop(problems: list[Any]) -> str:
    """Which problem the plan's checks found, in its own first sentence, and how many more there are. What is in brackets is
    there for the planner that fixes it."""
    first = re.sub(r"\s*\([^)]*\)", "", str(problems[0]).strip().splitlines()[0].replace("`", ""))
    first = re.split(r"(?<=[.!?])\s", first)[0].rstrip(" .:")
    more = len(problems) - 1
    return f"Check before approving: {first}{f' (and {more} more)' if more else ''}."


def _decision_stop(decision: dict[str, Any]) -> str:
    """The decision a plan is held for, so the person knows what they approve."""
    question = " ".join(str(decision.get("question") or "").split())
    default = " ".join(str(decision.get("proposed_default") or "").split()).rstrip(".")
    if not question:
        return "A high-impact or costly decision needs your approval."
    return f"Approve this decision: {question[:160]}" + (f" The plan uses: {default[:160]}." if default else "")


def evaluate_plan_gate(
    spec: dict[str, Any],
    risk_result: dict[str, Any],
    plan: dict[str, Any],
    verification: dict[str, Any] | None = None,
    *,
    yolo: bool = False,
    root: Path | None = None,
) -> dict[str, Any]:
    """Evaluate the Plan Gate and determine whether the job auto-passes without manual approval.

    A plan auto-passes when:
    - Intent Gate passed (no conflicts, no unresolved high-impact/costly decisions)
    - No high-impact or costly-reversibility decision is open. Under YOLO, with the Senior Architect's approval, one the
      Intent Gate settled on a stated default isn't open, unless it is of a kind that always asks (`ALWAYS_ASK_PATTERNS`)
    - Plan size is Small (<= 3 tasks, <= 6 files, not too_large), OR Medium under YOLO when the Senior Architect approved it
    - Slice check has zero warnings (tasks are vertical slices with acceptance criteria)
    - Test case check has zero problems
    - No dependency/build manifest files are modified (except `Package.swift` under YOLO when the Senior Architect approved
      it and no third-party package is added, and a project's first `package.json` when all it adds is the development
      tools its rules require, `first_packages`; that needs `root`)
    - Senior Architect verification (if run) approved the plan, leaving no test details to the builder unless under YOLO
    """
    size = plan_size.measure(plan)
    slices = slice_check.problems(plan)
    tc_problems = list(plan.get("test_case_problems") or [])
    manifests = _manifest_files(plan) & scope_check.MANIFESTS
    touches_manifest = bool(manifests)
    adds_third_party = _adds_third_party_package(plan, spec) if touches_manifest else False
    verifier_status = (verification or {}).get("status")
    verifier_ok = verification is None or verifier_status == "approved"

    approved_yolo = bool(yolo) and verifier_status == "approved"
    open_decision = next((d for d in risk_result.get("decisions") or [] if (d.get("impact") == "high" or d.get("reversibility") == "costly")
                          and not (approved_yolo and _settled(d))), None)
    has_costly_decision = open_decision is not None

    plan_gate_passed = (
        bool(risk_result.get("intent_gate_passed"))
        and not size["too_large"]
        and not slices
        and not tc_problems
        and verifier_ok
    )

    size_eligible = (
        size["label"] == "Small"
        or (bool(yolo) and size["label"] == "Medium" and verifier_status == "approved")
    )

    # Allow Package.swift edits under YOLO once the architect approves, unless adding a third-party package or unclear.
    first_ok = approved_yolo and manifests == {first_packages.MANIFEST} and adds_third_party is not True and first_packages.allowed(plan, root)
    manifest_ok = (
        not touches_manifest
        or first_ok
        or (bool(yolo) and manifests == {"Package.swift"} and verifier_status == "approved" and adds_third_party is False)
    )

    left_for_builder = bool((verification or {}).get("builder_notes")) and not yolo   # the person reads these before approving
    auto_pass = (
        plan_gate_passed
        and not left_for_builder
        and not has_costly_decision
        and size_eligible
        and manifest_ok
    )

    stop_reason = ""
    if not auto_pass:
        if not risk_result.get("intent_gate_passed"):
            stop_reason = "The requirements need review before automatic dispatch."
        elif size["too_large"]:
            stop_reason = "This plan exceeds the automatic approval size limit."
        elif open_decision is not None:
            stop_reason = _decision_stop(open_decision)
        elif not verifier_ok:
            stop_reason = "Unresolved Senior Architect concerns need your approval."
        elif left_for_builder:
            stop_reason = "The builder will settle some test details. Read them, then approve."
        elif not manifest_ok:
            if manifests == {first_packages.MANIFEST} and (names := first_packages.named(plan)):
                stop_reason = f"Approve the packages this plan adds: {', '.join(names[:6])}{f' and {len(names) - 6} more' if len(names) > 6 else ''}."
            elif adds_third_party is True:
                stop_reason = "This plan adds a third-party package."
            elif manifests == {"Package.swift"} and adds_third_party is None:
                stop_reason = "Confirm whether this Package.swift change adds a third-party package."
            else:
                stop_reason = "This plan changes a project manifest."
        elif slices or tc_problems:
            stop_reason = _plan_check_stop([*slices, *tc_problems])
        elif not size_eligible:
            stop_reason = f"{size['label']} plans require manual approval."

    gate_policy = "auto_pass" if auto_pass else "intent_gate" if not risk_result.get("intent_gate_passed") else "human_approval"
    return {
        **risk_result,
        "plan_gate_passed": plan_gate_passed,
        "auto_pass": auto_pass,
        "gate_policy": gate_policy,
        "stop_reason": stop_reason,
        "plan_checks": {
            "size_label": size["label"],
            "too_large": size["too_large"],
            "slice_warnings": slices,
            "test_case_problems": tc_problems,
            "touches_manifest": touches_manifest,
            "adds_third_party_package": adds_third_party,
            **({"first_packages": True} if first_ok and auto_pass else {}),
            "verifier_status": verifier_status or "not_needed",
        },
    }


def should_run_architect_verifier(
    spec: dict[str, Any],
    risk_result: dict[str, Any],
    plan: dict[str, Any],
    planner_meta: Any = None,
    *,
    require_intent_review: bool = False,
) -> bool:
    """Return True when the Senior Architect's independent review is needed: every consequential plan, whatever the
    planner's tier (a strong planner isn't an independent judge of its own plan).

    Skips the extra verifier LLM call only for a plan that isn't consequential, from a capable paid planner (Extreme or
    High tier): the deterministic Plan Gate auto-passes (Small size, working vertical slices, 100% test-case coverage, no
    manifest edits, no high-impact/costly decisions), it's a single story with nothing deferred, at most 3 tasks, and
    every task is grounded in concrete files and tests. A free, Medium- or Low-tier planner is always checked. A planner
    the registry doesn't know (`planner_meta` None) is judged by its plan alone, like a capable one: a consequential plan
    is verified, a small grounded one isn't.
    """
    if require_intent_review:
        return True
    tier_val = int(getattr(planner_meta, "tier", 2)) if planner_meta is not None else 2
    cost_factor = float(getattr(planner_meta, "cost_factor", 1.0) or 0.0) if planner_meta is not None else 1.0
    if cost_factor <= 0.0 or tier_val >= 3:
        # Free or medium/low-tier models benefit from Senior Architect verification
        return True
    pre_gate = evaluate_plan_gate(spec, risk_result, plan, verification=None)
    if not pre_gate.get("auto_pass"):
        return True
    if plan.get("deferred") or spec.get("deferred") or len(spec.get("stories") or []) > 1:
        return True
    tasks = [t for t in (plan.get("tasks") or []) if isinstance(t, dict)]
    if not tasks or len(tasks) > 3:
        return True
    for task in tasks:
        if not (task.get("likely_files") and task.get("tests")):
            return True
    return False

