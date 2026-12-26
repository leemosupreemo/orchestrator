"""The checking AI's part played by a script, for the apps under tests/e2e/intents/*/app whose pages are known (check.json).

It sees exactly what an AI would (the prompt) and answers in the same way, so everything but the AI itself is tested with it: reading the
page, using it, and judging what it shows. It is honest: it says something is seen only when the page has it."""
from __future__ import annotations

import json
import re
from typing import Any

from tests.e2e import intent_judge as J

CARD = re.compile(r"Card (\d+): (\S)")
MOST = 3    # how often "until" tries before giving up


def ask_for(name: str) -> J.Ask:
    intent = J.load(name)
    script = json.loads((J.INTENTS / name / "check.json").read_text(encoding="utf-8"))["walk"]
    raw = json.loads((J.INTENTS / name / "intent.json").read_text(encoding="utf-8"))
    dates = {}
    for journey, filled in zip(raw["journeys"], intent["journeys"]):   # the same dates as the intent was given
        for step, done in zip(journey["steps"], filled["steps"]):
            for mark in re.findall(r"\{\w+\}", step.get("do", "")):
                dates[mark] = re.search(re.escape(step["do"]).replace(re.escape(mark), "(.+?)", 1).split(re.escape("{"))[0] + r"(?=\W|$)", done["do"])[1]
    text = json.dumps(script)
    for mark, value in dates.items():
        text = text.replace(mark, value)
    script = json.loads(text)
    parts = {}
    for journey in intent["journeys"]:
        assert len(script[journey["id"]]) == len(journey["steps"]), f"{name}/{journey['id']}: a line of the script for each step"
        for step, part in zip(journey["steps"], script[journey["id"]]):
            parts.setdefault(step.get("do") or step["see"], []).append(part)

    def ask(prompt: str) -> str:
        if "### THINGS\n" in prompt:
            things, plan = prompt.split("### THINGS\n", 1)[1].split("\n\n### PLAN\n", 1)
            rows = [line.split(": ", 1) for line in things.splitlines()]
            return json.dumps({"results": [{"id": i, "covered": text in plan, **({"quote": text} if text in plan else {})} for i, text in rows]})
        so_far, rest = prompt.split("### SO FAR\n", 1)[1].split("\n\n### STEP\n", 1)
        step, rest = rest.split("\n\n### PAGE\n", 1)
        page = rest.split("\n### END OF PAGE", 1)[0]
        [part] = [p for i, p in enumerate(parts[step]) if p not in parts[step][:i]]
        return json.dumps(_look(part, page) if "You are now LOOKING" in prompt else _do(part, page, so_far))
    return ask


def _look(part: dict[str, Any], page: str) -> dict[str, Any]:
    found = re.search(part["proof"], page, re.M) if "proof" in part else None
    if not found or part.get("absent") and re.search(part["absent"], page) or part.get("pairs_only") and _open(page):
        return {"seen": False, "why": "It isn't on the page."}
    return {"seen": True, "quote": found[0]}


def _act(action: list[Any], page: str) -> dict[str, Any]:
    what, label, text = [*action, "", ""][:3]
    if what in ("reload", "wait"):
        return {"act": what, "text": str(text)}
    if what == "press":
        out: dict[str, Any] = {"act": "press", "text": str(text or label)}
        if len(action) >= 4:
            out["repeat"] = int(action[3])
        return out
    if what == "click_at":
        coords = [float(c) for c in str(text or "0.5,0.5").split(",")]
        ref = next((int(m[1]) for m in re.finditer(r"^\[(\d+)\] (.*)$", page, re.M) if label and label in m[2]), None) if label else None
        out = {"act": "click_at", "x": coords[0], "y": coords[1] if len(coords) > 1 else 0.5}
        if ref is not None:
            out["ref"] = ref
        return out
    ref = next((int(m[1]) for m in re.finditer(r"^\[(\d+)\] (.*)$", page, re.M) if label in m[2]), None)
    return {"act": what, "ref": ref, "text": str(text)} if ref else {"stuck": f"there is no {label}"}


def _do(part: list[Any], page: str, so_far: str) -> dict[str, Any]:
    here = so_far.rsplit("Step: ", 1)[-1]
    done = len(re.findall(r"(?m)^- ", here))
    if part and part[0][0] in ("play", "mismatch"):
        return _play(page, so_far, here, to_the_end=part[0][0] == "play")
    if part and part[0][0] == "until":
        _, wanted, action = part[0]
        if re.search(wanted, page) or re.search(wanted, here):
            done = sum(1 for line in here.splitlines() if line.startswith("- ") and action[1] not in line)
            return _act(part[1 + done], page) if len(part) > 1 + done else {"done": True}
        return _act(action, page) if done < MOST else {"stuck": "it makes no difference"}
    return _act(part[done], page) if done < len(part) else {"done": True}


def _open(page: str) -> list[str]:
    """The cards that are up without their pair."""
    up = CARD.findall(page)
    return [number for number, face in up if sum(f == face for _, f in up) == 1]


def _play(page: str, so_far: str, here: str, *, to_the_end: bool) -> dict[str, Any]:
    """Plays pairs the way a person does: turns over what it knows to match, and otherwise a card it hasn't seen."""
    known = dict(CARD.findall(so_far)) | dict(CARD.findall(page))
    down = re.findall(r"Card (\d+), face down", page)
    alone = _open(page)
    if to_the_end and (not down or "You found them all" in here) or not to_the_end and "- wait" in here:
        return {"done": True}
    if len(alone) >= 2:
        return {"act": "wait", "text": "2"}
    if not to_the_end and not down:
        # A lucky shuffle can give four matches in a row. No mismatch has been tested yet.
        return _act(["click", "New game"], page)
    match = [n for n in down if n in known and (known[n] == known.get(alone[0]) if alone else sum(known.get(m) == known[n] for m in down) == 2)]
    unseen = [n for n in down if n not in known]
    turn = (match if match and to_the_end else unseen or down)[0]
    return _act(["click", f"Card {turn},"], page)
