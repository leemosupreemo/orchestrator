"""Instant suggestions for a New job request (adaptive intake slice 2,
docs/superpowers/specs/2026-11-30-adaptive-intake-design.md).

Plain pattern rules, no AI: free, instant, the same offline and in free-only mode. From the words of the request they
suggest context worth adding (logs for a crash, a design link for a redesign, done-criteria for a ranking rule), notice
several bugs pasted together, and say when a new feature would be planned without knowing what the product is. Nothing
here attaches anything or changes the route: the page shows each suggestion as a chip the person may tap or dismiss. A
request that matches nothing simply gets no suggestions. The AI reading comes later (slice 3) and adds to these.
"""
from __future__ import annotations

import re
from typing import Any

from orchestrator import risk_engine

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
