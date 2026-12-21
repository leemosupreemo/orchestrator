"""Instant suggestions for a New job request (adaptive intake slice 2,
docs/superpowers/specs/2026-11-30-adaptive-intake-design.md).

Plain pattern rules, no AI: free, instant, the same offline and in free-only mode. From the words of the request they
suggest context worth adding (logs for a crash, a design link for a redesign, done-criteria for a ranking rule), notice
several bugs pasted together, and say when a new feature would be planned without knowing what the product is. Nothing
here attaches anything or changes the route: the page shows each suggestion as a chip the person may tap or dismiss. A
request that matches nothing simply gets no suggestions. The AI reading comes later (slice 3) and adds to these.
"""
from __future__ import annotations

from pathlib import Path
import os
import re
from typing import Any

from orchestrator import risk_engine, scope_level

PROBLEM = re.compile(
    r"\b(crash\w*|freez\w*|hangs?|hanging|stuck|errors?|exceptions?|stack ?traces?|broken|breaks|bugs?|buggy|fails?|failed|failing|failure|"
    r"doesn'?t work|does not work|not working|stopped working|won'?t|can'?t|closes|quits|glitch\w*|wrong|missing|disappear\w*)\b", re.I)
VISUAL = re.compile(
    r"\b(design\w*|look|looks|feel|visual\w*|ui|ux|screens?|layout|styl(e|es|ing)|theme|colou?rs?|fonts?|typography|animation\w*|"
    r"mockups?|figma|pretty|appealing|beautiful|modern|polish\w*|onboarding)\b", re.I)
TESTING = re.compile(r"\b(tests?|testing|tested|coverage|regressions?|flaky|qa|unit tests?|e2e|end-to-end)\b", re.I)
CREATE = re.compile(
    r"\b(build|add|create|implement|introduce|support|allow|new|feature|let (?:users|players|people|me|them)|make it possible)\b", re.I)
EDGE_CASES = re.compile(r"\b(exploit\w*|cheat\w*|abuse|fair|unfair|leaderboards?)\b", re.I)
LIST_LINE = re.compile(r"^\s*(?:[-*•]|\d+[.)]|#\d+|bug\s*\d+\b)", re.I)

# Capability ids are the New job page's (app.js CAPS). The reason is shown with the chip.
REASONS = {
    "logs": "A log from when it happened shows the AI what went wrong.",
    "repro": "Steps to make it happen let the fix be checked.",
    "look": "Say how it should look, or keep this project's own look.",
    "design_link": "A design or a reference to match.",
    "test_area": "Which part of the app the tests are for.",
    "test_cases": "Cases you already know should pass.",
    "done": "Rankings, payments, sign-in and privacy have edge cases worth stating.",
    "constraints": "What it must not do, so the plan doesn't drift.",
}
MAX_SUGGESTIONS = 3


def several_bugs(text: str) -> bool:
    """Several problems pasted together: a list, several lines, or a long message about something broken (the same test as
    the page's looksLikeSeveralBugs, plus words of a problem)."""
    t = (text or "").strip()
    if len(t) < 80 or not PROBLEM.search(t):
        return False
    lines = [line for line in t.splitlines() if line.strip()]
    listed = sum(1 for line in lines if LIST_LINE.match(line))
    return listed >= 2 or len(lines) >= 3


def suggest(text: str, *, shortcut: str = "freestyle", shown: list[str] | tuple[str, ...] = (),
            product_defined: bool = True) -> dict[str, Any]:
    """{"suggestions": [{"cap", "reason"}], "disciplines": [...], "several_bugs": bool, "product_nudge": bool}.
    Context already on the page (`shown`) isn't suggested again."""
    t = (text or "").strip()
    problem, visual, testing = bool(PROBLEM.search(t)), bool(VISUAL.search(t)), bool(TESTING.search(t))
    create = bool(CREATE.search(t))
    stakes = bool(risk_engine.HIGH_IMPACT_PATTERNS.search(t) or EDGE_CASES.search(t))
    small_ui = bool(risk_engine.LOW_RISK_UI_PATTERNS.search(t)) and len(t) < 120   # a colour or a label: nothing to add
    wanted: list[str] = []
    if testing:
        wanted += ["test_area", "test_cases"]
    elif problem:
        wanted += ["logs", "repro"]
    if visual and not small_ui:
        wanted += ["look", "design_link"]
    if stakes:
        wanted += ["done", "constraints"]
    have = set(shown)
    picks = [cap for cap in dict.fromkeys(wanted) if cap not in have][:MAX_SUGGESTIONS]
    disciplines = [name for name, on in (("engineering", problem or create or stakes), ("design", visual and not small_ui),
                                         ("testing", testing)) if on]
    return {
        "suggestions": [{"cap": cap, "reason": REASONS[cap]} for cap in picks],
        "disciplines": disciplines,
        "several_bugs": shortcut != "bug" and several_bugs(t),   # Bug fix already offers to split them
        # Feature and Design already show the nudge; anything else that builds something new gets it here.
        "product_nudge": not product_defined and create and not problem and shortcut not in ("feature", "design", "bug", "coverage"),
    }


# ---- Slice 3: one AI reading on Continue -------------------------------------------------------------------------------
# One bounded call: a provisional classification, context worth adding, the deliverable and what the job may change,
# and zero to three optional questions. It never plans. Its answers go to the planner as already answered, so planning
# starts from them and doesn't ask again. If it fails, or no permitted model is available, the request goes on as typed.

INTENTS = ("create", "fix", "improve", "investigate", "maintain", "remove")
DISCIPLINES = ("design", "engineering", "testing", "research", "infrastructure")
DELIVERABLES = ("code", "mockup", "prototype", "report", "working product")
SCOPES = scope_level.SCOPES   # five levels (S1 to S5); an older "epic" or "product" reading is mapped by scope_level.normalize_scope
LEVELS = ("low", "medium", "high", "unknown")
AMBIGUITY = ("clear", "assumptions needed", "clarification required")
# What a job may change. Production is any normal job; mockup and tests are the enforced non-production kinds (job_scope.py).
EXECUTION_SCOPES = ("production", "mockup", "tests", "report", "unclear")
CAP_IDS = tuple(REASONS) + ("brief", "details")
MAX_QUESTIONS = 3
LET_AI_DECIDE = "Let AI decide"
SCOPE_QUESTION = {
    "id": "execution_scope",
    "question": "What should this job make?",
    "options": [{"value": "production", "label": "Change the app"},
                {"value": "mockup", "label": "A mockup only: no app code changed"},
                {"value": "tests", "label": "Tests only: no app code changed"},
                {"value": "report", "label": "An answer or report only: nothing changed"}],
}


def interpret_prompt(text: str, *, shortcut: str = "freestyle", shown: list[str] | tuple[str, ...] = (),
                     attachments: list[str] | tuple[str, ...] = ()) -> str:
    """The one intake prompt. Everything the model needs is in it (it runs in an empty folder)."""
    names = ", ".join(str(a) for a in attachments[:20]) or "none"
    return f"""You read a request someone typed into a software project's "New job" form, before any planning happens.
Do NOT plan, list tasks, choose files or design an architecture: planning comes later and looks at the code.
Your only job: classify the request, say what extra context would help, and ask at most {MAX_QUESTIONS} OPTIONAL questions.

Ask a question only when the answer changes what gets built in a way that matters (rules, eligibility, data that
persists, fairness, privacy, payments, who can do what) and the request and its attachments don't already answer it.
Never ask about styling details, naming, technology, architecture, testing or anything the code can tell. A clear,
small request gets no questions. Each question has 2 to 4 short options and a recommended one.

Shortcut chosen: {shortcut} ("freestyle" means none). Context already on the form: {", ".join(shown) or "none"}.
Attached files: {names}.

REQUEST:
<<<
{text.strip()[:20000]}
>>>

Allowed values:
- intent (one or more): {", ".join(INTENTS)}
- disciplines (one or more): {", ".join(DISCIPLINES)}
- deliverable: {", ".join(DELIVERABLES)}
- scope: {", ".join(SCOPES)}. Judge it by breadth, ambiguity, technical difficulty, dependencies, effect on the architecture,
  risk and how hard it is to verify, not by how long the request is. atomic change: one small, well-defined change (a
  colour, a label, a limit). feature: one capability added to a product that exists. small product: a whole small product
  with few features (tic-tac-toe, a to-do list). complex product: several major capabilities that depend on each other
  (a multiplayer card game). large product: a platform or world built from many systems over phases (an MMORPG).
- complexity and risk: {", ".join(LEVELS)}
- ambiguity: {", ".join(AMBIGUITY)}
- execution_scope: production (the app's code changes), mockup or tests (ONLY if the request asks for no app changes), report (it asks to investigate, explain or report, not to change anything), unclear (can't tell)
- suggested_context cap: {", ".join(CAP_IDS)}

Reply with ONE valid JSON object and nothing else, shaped exactly like this example (values here are only an example):
{{"summary": "A weekly leaderboard for photo mode",
 "classification": {{"intent": ["create"], "disciplines": ["engineering", "design"], "deliverable": "working product",
   "scope": "feature", "complexity": "medium", "risk": "medium", "ambiguity": "assumptions needed"}},
 "execution_scope": "production",
 "suggested_context": [{{"cap": "look", "reason": "the screen should match the app"}}],
 "questions": [{{"id": "ranking_attempts", "question": "Which attempts count toward the ranking?",
   "options": ["First attempt", "Best attempt", "All attempts"], "recommended": "Best attempt",
   "why": "Decides what is stored and whether retries help", "impact": "high", "reversibility": "costly"}}]}}"""


# Sent once more when the first reply couldn't be read.
REMINDER = "\n\nYour previous reply was not one valid JSON object. Reply with ONLY the JSON object, no other text."


def prefer_hosted(models: list[str]) -> list[str]:
    """The free models intake may use: the hosted ones (OpenCode's free models) when there are any. Small local models
    break the JSON or ask off-topic questions (checked 2026-11-30: "How long should it run for?" for a login crash), and a
    poor reading is worse than none. With only local models, those are used."""
    hosted = [m for m in models if str(m).startswith("opencode/")]
    return hosted or list(models)


class IntakeError(ValueError):
    pass


def _json_object(reply: str) -> dict[str, Any]:
    import json
    text = (reply or "").strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise IntakeError("The model's reply had no JSON in it.")
    try:
        data = json.loads(text[start:end + 1])
    except ValueError as exc:
        raise IntakeError(f"The model's reply wasn't valid JSON ({exc}).") from exc
    if not isinstance(data, dict):
        raise IntakeError("The model's reply wasn't a JSON object.")
    return data


def _one(value: Any, allowed: tuple[str, ...], default: str) -> str:
    v = str(value or "").strip().lower()
    return v if v in allowed else default


def _some(value: Any, allowed: tuple[str, ...]) -> list[str]:
    items = value if isinstance(value, list) else [value]
    return list(dict.fromkeys(v for v in (str(i or "").strip().lower() for i in items) if v in allowed))


def parse_interpretation(reply: str, *, shortcut: str = "freestyle", shown: list[str] | tuple[str, ...] = ()) -> dict[str, Any]:
    """The model's reply, checked: unknown values dropped, at most three questions that matter (risk_engine's guardrails
    decide what is cosmetic), and the scope question added when what the job may change is unclear and no shortcut says."""
    data = _json_object(reply)
    c = data.get("classification") if isinstance(data.get("classification"), dict) else {}
    classification = {
        "intent": _some(c.get("intent"), INTENTS), "disciplines": _some(c.get("disciplines"), DISCIPLINES),
        "deliverable": _one(c.get("deliverable"), DELIVERABLES, "code"), "scope": scope_level.normalize_scope(c.get("scope"), "feature"),
        "complexity": _one(c.get("complexity"), LEVELS, "unknown"), "risk": _one(c.get("risk"), LEVELS, "unknown"),
        "ambiguity": _one(c.get("ambiguity"), AMBIGUITY, "assumptions needed"),
    }
    have = set(shown)
    context = []
    for item in data.get("suggested_context") or []:
        if isinstance(item, dict) and item.get("cap") in CAP_IDS and item["cap"] not in have and item["cap"] not in {x["cap"] for x in context}:
            context.append({"cap": item["cap"], "reason": str(item.get("reason") or REASONS.get(item["cap"], ""))[:200]})
    questions = []
    for q in data.get("questions") or []:
        if not isinstance(q, dict) or len(questions) >= MAX_QUESTIONS:
            continue
        text = " ".join(str(q.get("question") or "").split())[:300]
        options = list(dict.fromkeys(" ".join(str(o).split())[:120] for o in (q.get("options") or []) if str(o).strip()))[:4]
        if not text or len(options) < 2:
            continue
        risk = risk_engine.classify_decision_risk({"question": text, "proposed_default": " ".join(options),
                                                    "impact": q.get("impact"), "reversibility": q.get("reversibility")})
        if risk.get("impact") != "high" and risk.get("reversibility") != "costly":
            continue  # cosmetic or easy to change later: the planner assumes it instead of asking
        recommended = str(q.get("recommended") or "").strip()
        questions.append({"id": re.sub(r"[^a-z0-9_]+", "_", str(q.get("id") or f"q{len(questions) + 1}").lower())[:40] or f"q{len(questions) + 1}",
                          "question": text, "options": options, "recommended": recommended if recommended in options else options[0],
                          "why": " ".join(str(q.get("why") or "").split())[:200]})
    scope = _one(data.get("execution_scope"), EXECUTION_SCOPES, "unclear")
    if shortcut in ("design", "coverage"):
        scope = "mockup" if shortcut == "design" else "tests"   # the shortcut already settled it
    elif shortcut in ("feature", "bug", "quick"):
        scope = "production"
    return {"summary": " ".join(str(data.get("summary") or "").split())[:200], "classification": classification,
            "execution_scope": scope, "suggested_context": context[:MAX_SUGGESTIONS], "questions": questions,
            # Skipping the optional questions never settles this one: a person says whether app code may change.
            "scope_question": SCOPE_QUESTION if scope != "production" and shortcut == "freestyle" else None}


def answers_block(intake: dict[str, Any]) -> str:
    """The spec section the planner reads: what intake understood and what the person answered."""
    lines = []
    answers = [a for a in intake.get("answers") or [] if isinstance(a, dict) and a.get("question") and a.get("answer")]
    if answers:
        lines.append("ANSWERED BEFORE PLANNING (don't ask these again):")
        lines += [f"- {a['question']} → {a['answer']}" for a in answers]
    c = intake.get("classification") if isinstance(intake.get("classification"), dict) else {}
    if c:
        parts = [f"{k}: {', '.join(v) if isinstance(v, list) else v}" for k, v in c.items() if v]
        lines.append("FIRST READING OF THE REQUEST (provisional; correct it if the code says otherwise): " + "; ".join(parts))
    depth = scope_level.block(c)
    if depth:
        lines.append(depth)
    return "\n".join(lines)


def clarification_entries(intake: dict[str, Any], now: str) -> list[dict[str, Any]]:
    """The answers as already-asked questions (clarification_history), so the planner's own rounds start after them."""
    return [{"question": a["question"], "answer": a["answer"], "timestamp": now, "asker": "intake",
             "auto": a.get("chosen") == "ai"}
            for a in intake.get("answers") or [] if isinstance(a, dict) and a.get("question") and a.get("answer")]


def clean_intake(raw: Any) -> dict[str, Any]:
    """What the page sends with a new job, kept to known fields and sizes."""
    if not isinstance(raw, dict):
        return {}
    answers = []
    for a in (raw.get("answers") or [])[:MAX_QUESTIONS + 1]:
        if isinstance(a, dict) and str(a.get("question") or "").strip() and str(a.get("answer") or "").strip():
            answers.append({"id": str(a.get("id") or "")[:40], "question": str(a["question"]).strip()[:300],
                            "answer": str(a["answer"]).strip()[:1000], "chosen": _one(a.get("chosen"), ("option", "ai", "custom"), "option")})
    c = raw.get("classification") if isinstance(raw.get("classification"), dict) else {}
    classification = {k: (_some(c.get(k), allowed) if many else _one(c.get(k), allowed, ""))
                      for k, allowed, many in (("intent", INTENTS, True), ("disciplines", DISCIPLINES, True), ("deliverable", DELIVERABLES, False),
                                               ("scope", SCOPES, False), ("complexity", LEVELS, False), ("risk", LEVELS, False),
                                               ("ambiguity", AMBIGUITY, False))}
    if c.get("scope") in scope_level.LEGACY:  # a reading kept from before the five levels
        classification["scope"] = scope_level.normalize_scope(c.get("scope"))
    kept = {"classification": {k: v for k, v in classification.items() if v}, "answers": answers,
            "execution_scope": _one(raw.get("execution_scope"), EXECUTION_SCOPES, ""),
            "summary": str(raw.get("summary") or "")[:200]}
    r = raw.get("route")
    if isinstance(r, dict) and r.get("type") in (*SHORTCUT_LABELS, "freestyle"):  # set by the server (route), kept on the job
        kept["route"] = {"type": r["type"], "chosen_by": _one(r.get("chosen_by"), ("person", "reading", "default"), "default"),
                         "reason": str(r.get("reason") or "")[:300]}
    return kept


# ---- Slice 4: routing --------------------------------------------------------------------------------------------------
# Which planner a request goes to, decided on the server from what the person chose and what Continue read. A shortcut
# or an answer from the person always wins. The reading only ever moves a request between production planners (a plain
# fix goes to the bug planner): it never makes a mockup-only or tests-only job (those are permissions, so a person
# chooses them) and never a quick change (that starts without a plan to approve). Anything else is planned freestyle.
SHORTCUT_LABELS = {"feature": "Feature", "bug": "Bug fix", "design": "Design", "coverage": "Tests", "quick": "Quick change"}


# A request typed without a shortcut that says, in so many words, that the app's code must not change (a mockup only, tests
# only, an answer or report only). Skipping Continue never sends such a request to a production planner: the page asks
# What should this job make? first (njScopeHint, the same patterns) and the server refuses it until that's answered.
NO_CHANGE_HINTS = (
    ("mockup", r"\b(?:mock-?ups?|wireframes?|designs?|prototypes?|concepts?)\s+only\b|\bonly\s+(?:an?\s+|the\s+)?(?:mock-?ups?|wireframes?|designs?|prototypes?)\b"),
    ("tests", r"\btests?\s+only\b|\bonly\s+(?:add|write)\s+(?:unit\s+|ui\s+)?tests\b|\bjust\s+(?:add|write)\s+tests\b"),
    ("report", r"\b(?:an?\s+)?(?:answer|report|explanation|analysis|summary)\s+only\b|\bjust\s+(?:investigate|explain|tell\s+me|report|analy[sz]e)\b"),
    ("unclear", r"\b(?:no|without|don'?t|do\s+not)\s+(?:any\s+)?(?:changes?\s+to\s+|changing\s+|touching\s+|modifying\s+|change\s+|touch\s+|modify\s+)?(?:the\s+)?(?:app'?s?\s+|production\s+|source\s+)?code\b"),
)


def scope_hint(text: str) -> str:
    """mockup, tests, report or unclear when the request says the app's code mustn't change; "" otherwise."""
    for kind, pattern in NO_CHANGE_HINTS:
        if re.search(pattern, str(text or ""), re.I):
            return kind
    return ""


# The planner's backstop (after the phrase rules and Continue): the feature planner says what the request asks the job to
# make (`execution_scope` in its plan). When it says no app change and nobody settled the scope, the job waits for the
# person to say, even in YOLO (never answered automatically: it is a permission, not a detail).
SCOPE_GATE_LABELS = {"mockup": "a mockup only", "tests": "tests only", "report": "an answer or report only"}


def planner_scope_gate(freestyle: bool, planner_scope: Any, seen: dict[str, Any] | None, settled: bool = False) -> str:
    """mockup, tests or report when a freestyle job must wait for the person's scope answer; "" otherwise."""
    scope = str(planner_scope or "").strip().lower()
    if not freestyle or settled or scope_answered(seen) or scope not in SCOPE_GATE_LABELS:
        return ""
    return scope


def scope_gate_question(scope: str) -> str:
    return (f"The planner read this as asking for {SCOPE_GATE_LABELS.get(scope, 'no change to the app')}, not a change to the app. "
            "What should this job make?")


def scope_answered(seen: dict[str, Any] | None) -> bool:
    return any(a.get("id") == "execution_scope" for a in (seen or {}).get("answers") or [] if isinstance(a, dict))


def route(shortcut: str, seen: dict[str, Any] | None) -> dict[str, str]:
    """{"type", "chosen_by": person|reading|default, "reason"} for a New job request."""
    seen = seen or {}
    if shortcut in SHORTCUT_LABELS:
        return {"type": shortcut, "chosen_by": "person", "reason": f"You chose {SHORTCUT_LABELS[shortcut]}."}
    said = next((a for a in seen.get("answers") or [] if a.get("id") == "execution_scope"), None)
    scope = seen.get("execution_scope")
    if said and scope == "mockup":
        return {"type": "design", "chosen_by": "person", "reason": "You said a mockup only, so it can't change the app's code."}
    if said and scope == "tests":
        return {"type": "coverage", "chosen_by": "person", "reason": "You said tests only, so it can't change the app's code."}
    if said and scope == "report":  # answered by Ask AI, which can't change anything: never a job (build_new_job refuses it)
        return {"type": "report", "chosen_by": "person", "reason": "You said an answer or report only, so nothing may change."}
    c = seen.get("classification") or {}
    if (c.get("intent") == ["fix"] and c.get("deliverable") in ("code", "working product")
            and set(c.get("disciplines") or []) <= {"engineering", "testing"} and scope in ("production", "")):
        return {"type": "bug", "chosen_by": "reading",
                "reason": "Continue read it as fixing something broken, so it's planned as a bug fix."}
    return {"type": "freestyle", "chosen_by": "default", "reason": "Planned from your own words: no shortcut was chosen."}


# ---- Success measures (intake gap 19) ---------------------------------------------------------------------------------
# What New job records about each job it makes (`intake_measures`) and what it adds up to: how long making a job takes, how
# often Continue is used and what its reading costs, questions the planner asked again after intake had asked them, and
# jobs routed by the reading or by default whose planner changed the kind of job.

def clean_measures(raw: Any) -> dict[str, Any]:
    """The page's numbers for one New job, bounded; {} when there are none."""
    if not isinstance(raw, dict):
        return {}

    def num(value: Any, top: float) -> float | None:
        try:
            n = float(value)
        except (TypeError, ValueError):
            return None
        return round(min(max(n, 0.0), top), 1)
    out: dict[str, Any] = {}
    for key, top in (("seconds_to_create", 86_400), ("questions_shown", 20), ("questions_answered", 20)):
        if (n := num(raw.get(key), top)) is not None:
            out[key] = n
    for key in ("continue_used", "draft_restored"):
        if key in raw:
            out[key] = bool(raw.get(key))
    reading = raw.get("reading") if isinstance(raw.get("reading"), dict) else {}
    if reading:
        out["reading"] = {k: v for k, v in (("seconds", num(reading.get("seconds"), 600)), ("attempts", num(reading.get("attempts"), 5)),
                                             ("free_only", bool(reading.get("free_only")))) if v is not None}
    return out


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", str(text or "").lower()) if len(w) > 2}


def repeated_questions(job: dict[str, Any]) -> int:
    """Questions the planner asked that intake had already asked and the person answered (most of their words shared)."""
    answered = [_words(a.get("question")) for a in (job.get("intake") or {}).get("answers") or [] if isinstance(a, dict) and a.get("answer")]
    later = [h for h in job.get("clarification_history") or [] if isinstance(h, dict) and h.get("asker") != "intake"]
    return sum(1 for h in later if (w := _words(h.get("question"))) and any(len(w & a) >= 0.6 * min(len(w), len(a)) for a in answered if a))


PLANNED_AS = {"freestyle": "feature", "bug": "bug", "feature": "feature", "design": "design", "coverage": "coverage", "quick": "quick"}


def rerouted(job: dict[str, Any]) -> bool:
    """A job the reading or the default routed (not the person) whose kind changed after it was made."""
    route = (job.get("intake") or {}).get("route") or {}
    if route.get("chosen_by") not in ("reading", "default"):
        return False
    planned = PLANNED_AS.get(str(route.get("type") or ""))
    kind = str(job.get("type") or "")
    family = {"bug-fix": "bug", "bug-investigate": "bug", "feature-plan": "feature", "feature-design": "design", "test-audit": "coverage",
              "quick-fix": "quick", "epic": "feature"}.get(kind, kind)
    return bool(planned and family and family != planned)


def measures(jobs: list[dict[str, Any]]) -> dict[str, Any]:
    """The summary New job shows: over the jobs it made that recorded measures."""
    made = [j for j in jobs if isinstance(j, dict) and isinstance(j.get("intake_measures"), dict) and j["intake_measures"]]

    def median(values: list[float]) -> float | None:
        values = sorted(values)
        return None if not values else round(values[len(values) // 2] if len(values) % 2 else (values[len(values) // 2 - 1] + values[len(values) // 2]) / 2, 1)
    m = [j["intake_measures"] for j in made]
    readings = [x["reading"] for x in m if isinstance(x.get("reading"), dict)]
    return {
        "jobs": len(made),
        "median_seconds_to_create": median([x["seconds_to_create"] for x in m if "seconds_to_create" in x]),
        "continue_used": sum(1 for x in m if x.get("continue_used")),
        "questions_answered": sum(x.get("questions_answered", 0) for x in m),
        "repeated_questions": sum(repeated_questions(j) for j in made),
        "rerouted": sum(1 for j in made if rerouted(j)),
        "median_reading_seconds": median([r["seconds"] for r in readings if "seconds" in r]),
        "readings_retried": sum(1 for r in readings if r.get("attempts", 1) > 1),
        "readings_free": sum(1 for r in readings if r.get("free_only")),
    }


_STANDALONE_APP_RE = re.compile(
    r"\b(?:snake\s+game|tetris|pong|tic[- ]tac[- ]toe|flappy\s+bird|browser\s+game|standalone\s+(?:web|app|game)|"
    r"chrome\s+extension|personal\s+finance\s+app(?:lication)?|todo\s+app|calculator\s+app|landing\s+page)\b",
    re.I,
)


def assess_project_mismatch(root: Path | None, text: str) -> dict[str, Any] | None:
    """Fast, zero-LLM check for whether `text` looks like a separate product unrelated to `root`."""
    raw = str(text or "").strip()
    if root is None or len(raw) < 8 or not _STANDALONE_APP_RE.search(raw):
        return None
    import json
    from pathlib import Path
    cfg: dict[str, Any] = {}
    prod: dict[str, Any] = {}
    try:
        cfg = json.loads((Path(root) / ".orchestrator" / "project.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    try:
        prod = json.loads((Path(root) / ".orchestrator" / "product.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    project_name = str(cfg.get("name") or Path(root).name).strip()
    domain_text = " ".join([
        project_name,
        str(cfg.get("build_command") or ""),
        str(prod.get("summary") or prod.get("pitch") or ""),
    ])
    domain_words = {
        w for w in re.findall(r"[a-z0-9]{3,}", domain_text.lower())
        if w not in {
            "the", "and", "for", "with", "app", "web", "game", "project", "mobile",
            "core", "build", "create", "new", "make", "standalone", "browser",
            "batchmode", "quit", "test", "tests",
        }
    }
    req_words = set(re.findall(r"[a-z0-9]{3,}", raw.lower()))
    overlap = domain_words & req_words
    if len(overlap) >= 2:
        return None
    if len(overlap) == 1 and any(w in overlap for w in {"unity", "unreal", "godot", "swift", "xcode", "ios", "android", "daoc", "camelot"}):
        return None
    return {
        "mismatch": True,
        "project_name": project_name,
        "reason": f"This looks like a standalone app or game unrelated to {project_name}.",
    }


_STARTER_SKIP_DIRS = frozenset({
    ".git", ".orchestrator", "node_modules", ".venv", "venv", "__pycache__",
    ".build", "build", "dist", ".pytest_cache", ".mypy_cache", ".ruff_cache",
})
_STARTER_ROOT_FILES = frozenset({"readme.md", "agents.md", ".gitignore", ".ds_store"})

_LARGE_PRODUCT_RE = re.compile(
    r"\b("
    r"mmorpg|mmo\b|massive(?:ly)?\s+multiplayer|open[- ]world|persistent\s+world|virtual\s+world|"
    r"metaverse|game\s+engine|operating\s+system|enterprise\s+erp|cloud\s+platform"
    r")\b",
    re.I,
)
_ONLINE_MULTIPLAYER_RE = re.compile(
    r"\b("
    r"multiplayer|matchmaking|real[- ]?time\s+(?:online|sync|server|rooms?|game)|"
    r"online\s+service|authoritative\s+server|websocket\s+(?:server|rooms?|sync)|webrtc"
    r")\b",
    re.I,
)
_SYSTEM_DOMAINS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("realtime_net", re.compile(
        r"\b(multiplayer|matchmaking|websockets?|webrtc|netcode|shard(?:s|ed|ing)?|real[- ]?time\s+sync|"
        r"authoritative\s+server|game\s+servers?|lobbies|lobby|reconnect(?:s|ion)?|presence)\b", re.I)),
    ("identity_accounts", re.compile(
        r"\b(accounts?|auth(?:entication|orization)?|oauth2?|sso|jwt|user\s+profiles?|permissions?|roles?|rbac|multi[- ]tenant)\b", re.I)),
    ("commerce_economy", re.compile(
        r"\b(billing|payments?|stripe|subscriptions?|marketplace|auction\s+house|player\s+economy|trading|inventory|crafting|checkout)\b", re.I)),
    ("social_orgs", re.compile(
        r"\b(guilds?|clans?|live\s+chat|voice\s+chat|friends?\s+list|party\s+system|parties|alliances?|forums?|messaging)\b", re.I)),
    ("world_combat_progression", re.compile(
        r"\b(raids?|dungeons?|quests?|pvp|combat|character\s+progression|skill\s+trees?|zones?|realms?|campaigns?)\b", re.I)),
    ("data_infra", re.compile(
        r"\b(microservices?|distributed|kafka|redis|postgres(?:ql)?|database\s+cluster|analytics\s+pipeline|moderation|anti[- ]cheat|telemetry)\b", re.I)),
    ("competitive_ranking", re.compile(
        r"\b(ranked|leaderboards?|elo|mmr|tournaments?|seasons?|match\s+history|spectator)\b", re.I)),
)


def has_existing_codebase(root: Path | None) -> bool:
    """True when `root` already contains non-starter project files (an imported or existing codebase)."""
    if root is None:
        return False
    base = Path(root)
    if not base.is_dir():
        return False
    for cur, dirs, files in os.walk(base):
        rel_dir = Path(cur).relative_to(base)
        dirs[:] = [
            d for d in dirs
            if d not in _STARTER_SKIP_DIRS
            and not (rel_dir == Path("docs") and d == "product")
        ]
        for fname in files:
            low = fname.lower()
            if low == ".ds_store":
                continue
            if rel_dir == Path(".") and low in _STARTER_ROOT_FILES:
                continue
            return True
    return False


def infer_classification(
    text: str,
    *,
    platforms: list[str] | tuple[str, ...] = (),
    features: list[str] | tuple[str, ...] = (),
    existing_codebase: bool = False,
) -> dict[str, Any]:
    """Deterministically infer proportional scope (S1-S5), complexity, and independent risk when intake reading is absent."""
    feature_items = [str(f).strip() for f in (features or ()) if str(f).strip()]
    plat_items = [str(p).strip() for p in (platforms or ()) if str(p).strip()]
    sample = "\n".join(part for part in (str(text or "").strip(), *feature_items) if part)

    has_problem = bool(PROBLEM.search(sample))
    has_create = bool(CREATE.search(sample))
    has_visual = bool(VISUAL.search(sample))
    has_testing = bool(TESTING.search(sample))

    if existing_codebase:
        if has_problem and not has_create:
            intent = ["fix"]
        elif has_testing and not has_create:
            intent = ["maintain"]
        elif has_create:
            intent = ["create"]
        else:
            intent = ["improve"]
    else:
        intent = ["create"]

    matched_domains = [name for name, pat in _SYSTEM_DOMAINS if pat.search(sample)]
    domain_count = len(matched_domains)
    has_infra = bool({"realtime_net", "data_infra"} & set(matched_domains)) or "Backend / API" in plat_items
    disciplines = [
        name for name, on in (
            ("engineering", True),
            ("design", has_visual),
            ("testing", has_testing),
            ("infrastructure", has_infra),
        )
        if on
    ]

    # Independent risk evaluation reusing risk_engine guardrails (risk is never conflated with scope).
    high_stakes = bool(
        risk_engine.UNSAFE_OR_IRREVERSIBLE_PATTERNS.search(sample)
        or risk_engine.HIGH_IMPACT_PATTERNS.search(sample)
        or EDGE_CASES.search(sample)
        or re.search(
            r"\b(ranked\b|anti[- ]cheat|persistent\s+(?:player\s+|user\s+)?accounts?|user\s+accounts?|"
            r"player\s+economy|auction\s+house|oauth2?|sso|jwt|rbac|multi[- ]tenant|real[- ]money)\b",
            sample,
            re.I,
        )
    )
    costly_rev = bool(risk_engine.COSTLY_REVERSIBILITY_PATTERNS.search(sample))
    low_ui = bool(risk_engine.LOW_RISK_UI_PATTERNS.search(sample)) and not high_stakes and not costly_rev
    is_large_world = bool(_LARGE_PRODUCT_RE.search(sample)) or domain_count >= 5
    is_online_service = bool(_ONLINE_MULTIPLAYER_RE.search(sample)) and (domain_count >= 2 or "Backend / API" in plat_items or len(feature_items) >= 3)
    has_client_and_backend = "Backend / API" in plat_items and len(plat_items) >= 2

    if high_stakes:
        risk = "high"
    elif costly_rev or is_online_service or domain_count >= 2 or has_client_and_backend:
        risk = "medium"
    else:
        risk = "low"

    is_complex_product = (
        is_online_service
        or domain_count >= 3
        or (has_client_and_backend and (domain_count >= 2 or len(feature_items) >= 4))
        or (len(feature_items) >= 6 and domain_count >= 2)
    )

    if is_large_world and not (existing_codebase and intent == ["fix"]):
        scope = "large product"
        complexity = "high"
        deliverable = "working product"
    elif is_complex_product and not (existing_codebase and intent == ["fix"]):
        scope = "complex product"
        complexity = "high"
        deliverable = "working product"
    elif existing_codebase:
        if (low_ui or (intent == ["fix"] and not costly_rev)) and len(sample) < 240 and domain_count <= 1 and len(feature_items) <= 1:
            scope = "atomic change"
            complexity = "low" if low_ui else "medium"
        else:
            scope = "feature"
            complexity = "high" if (domain_count >= 2 or costly_rev) else "medium"
        deliverable = "code"
    else:
        scope = "small product"
        complexity = "high" if (domain_count >= 2 or costly_rev or len(plat_items) >= 2) else "medium"
        deliverable = "working product"

    return {
        "intent": intent,
        "disciplines": disciplines,
        "deliverable": deliverable,
        "scope": scope,
        "complexity": complexity,
        "risk": risk,
        "ambiguity": "assumptions needed" if len(sample) < 400 and len(feature_items) < 3 else "clear",
    }
