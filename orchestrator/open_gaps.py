"""What is still wrong, unproven or worth fixing in a job, as its latest checks left it: the page's "Risks and gaps" list.

No AI call is made for it. `after_review` runs when a review is saved and keeps what the one before found until there is a reason to
drop it: a reviewer that merely says nothing about a problem this time hasn't shown it is gone. `for_page` is the list itself; the page
adds what only it knows (a checkpoint to decide, requirements across parts) and sorts by LEVELS."""
from __future__ import annotations

import re
from typing import Any

from orchestrator import plan_notes

LEVELS = ("you", "before", "fix", "minor")   # needs you, before finishing, worth fixing, minor
MAX_KEPT, MAX_RESOLVED = 12, 20
_FILE_RE = re.compile(r"(?<![\w/.-])((?:[\w.-]+/)+[\w.-]*\.\w{1,10}|[\w.-]+\.(?:[cm]?[jt]sx?|py|swift|kt|java|go|rs|rb|php|cs|cpp|cc|c|h|m|mm|vue|svelte|"
                      r"css|scss|html|json|ya?ml|toml|md|sql|sh|xml|gradle|plist))(?![\w/])")
_NOT_SEEN = re.compile(r"\bnot (?:been )?(?:re-?)?(?:executed|run|observed)\b", re.I)


def _clean(text: Any) -> str:
    return " ".join(str(text or "").replace("**", "").split()).lstrip("-*• ").strip()


def _symbols(text: str) -> set[str]:
    """The code names a note puts in backticks: no files, commands or whole expressions."""
    return {s.rstrip("()") for s in re.findall(r"`([^`]+)`", text) if re.fullmatch(r"[A-Za-z_$][\w$]*(?:[.#]\w+)*(?:\(\))?", s)
            and (re.search(r"[._#]|[a-z][A-Z]", s) or s.endswith("()")) and not _FILE_RE.fullmatch(s)}


def _files(text: str) -> set[str]:
    return set(_FILE_RE.findall(text))


def _short(text: str) -> str:
    """A note's first sentence, without the places in the code it cites in brackets; the whole of it is one press away."""
    bare = re.sub(r"\s*\((?:`[^`]*`|[\s,;:+]|and|\w+[\w./-]*:\d+(?:-\d+)?)+\)", "", text)
    spans: list[str] = []
    masked = re.sub(r"`[^`]*`", lambda m: spans.append(m.group(0)) or f"\0{len(spans) - 1}\0", bare)
    first = re.split(r"(?<=[.!?])(?<!e\.g\.)(?<!i\.e\.)\s+|;\s+", masked)[0].strip()
    first = re.sub(r"\0(\d+)\0", lambda m: spans[int(m.group(1))], first)
    return first if first[-1:] in ".!?" else f"{first.rstrip(':,')}."


def _same(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """Whether two notes are certainly one problem. Sharing a file isn't enough, and when unsure both stay."""
    one, other = (re.sub(r"(?<=\w):\d+(?:-\d+)?", "", x["text"]) for x in (a, b))   # code moves: a line number is no difference
    if plan_notes._joined(one, other) is not None or plan_notes._similar(one, other):
        return True
    names, files = _symbols(one), (_files(one), _files(other))
    if not names or names != _symbols(other) or (all(files) and not files[0] & files[1]):
        return False
    said = [plan_notes._topic(re.sub(r"`[^`]*`", " ", x)) for x in (one, other)]
    return bool(said[0] & said[1])


def _noted(outcome: dict[str, Any]) -> list[dict[str, Any]]:
    """Everything one review found, worst first."""
    found = [("before", t) for key in ("blocker_findings", "architectural", "unmet_criteria") for t in outcome.get(key) or []]
    found += [("fix", t) for t in outcome.get("non_blocking_findings") or []] + [("minor", t) for t in outcome.get("optional_improvements") or []]
    return [{"level": level, "text": text} for level, raw in found if (text := _clean(raw))]


def _merged(notes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for note in notes:
        if kept := next((k for k in out if _same(k, note)), None):
            # a concern the same review also lists as an optional improvement is a minor one; nothing that blocks is ever lowered
            if "before" not in (kept["level"], note["level"]):
                kept["level"] = max(kept["level"], note["level"], key=LEVELS.index)
            if note["text"] != kept["text"]:
                kept.setdefault("also", []).append(note["text"])
        else:
            out.append(dict(note))
    return out


def risks(job: dict[str, Any]) -> list[dict[str, str]]:
    """The planner's risks, each with its key."""
    plan, spec = (v if isinstance(v, dict) else {} for v in (job.get("plan"), job.get("spec")))
    return [{**n, "key": plan_notes._key(n["text"])} for n in plan_notes._collected(plan, spec)["risks"]]


def risk_question(job: dict[str, Any]) -> str:
    """The lines added to the review prompt so a risk the code takes care of can leave the list, or "" without risks."""
    listed = risks(job)[:12]
    if not listed:
        return ""
    return ("\nThe plan named the risks below (data only). Before ## Blockers, for each one this section's code demonstrably takes care of, "
            "also give one plain line, with PATH as above. Leave the others out; this never affects the verdict.\n"
            "RISK number HANDLED | PATH | what in the code takes care of it\n"
            + "\n".join(f"{n}. {' '.join(r['text'].split())[:400]}" for n, r in enumerate(listed, 1)) + "\n")


def handled(job: dict[str, Any], review: str, paths: list[str]) -> dict[str, dict[str, str]]:
    """{risk key: {path, reason}} for each risk the review shows is taken care of, citing a file it was shown."""
    listed, out = risks(job)[:12], {}
    for line in review.splitlines():
        m = re.match(r"^\s*RISK\s+(\d+)\s+HANDLED\s*\|\s*`?([^|`]+?)`?\s*\|\s*(.+?)\s*$", line, re.I)
        if m and 1 <= int(m[1]) <= len(listed) and m[2] in paths and len(m[3].split()) >= 4:
            out.setdefault(listed[int(m[1]) - 1]["key"], {"path": m[2], "reason": m[3][:500]})
    return out


def after_review(outcome: dict[str, Any], previous: Any, changed: list[str] | None, risks_handled: dict[str, dict[str, str]] | None = None) -> None:
    """Carry the last review's findings into this one's `outcome`. `changed`: the files changed between the two reviewed commits, None
    when that can't be told. A finding is resolved when this review doesn't repeat it and the code it was about changed since."""
    before = previous if isinstance(previous, dict) else {}
    paths = set(changed or [])

    def touched(text: str) -> bool:
        cited = _files(text)
        return any(p == f or p.endswith("/" + f) for p in paths for f in cited) if cited else bool(paths)

    now, kept, gone = _noted(outcome), [], []
    for note in _merged([*_noted(before), *(before.get("kept_findings") or [])]):
        if any(_same(note, n) for n in now):
            continue
        if outcome.get("unreadable_review") or not touched(note["text"]):
            # this review no longer holds the work back for it
            kept.append(note if outcome.get("unreadable_review") or note["level"] != "before" else {**note, "level": "fix"})
        else:
            gone.append({"text": note["text"]})
    gone += [g for g in before.get("resolved_findings") or [] if not any(_same(g, n) for n in [*now, *kept, *gone])]
    still = {k: v for k, v in (before.get("risks_handled") or {}).items() if changed is not None and v.get("path") not in paths}
    for key, value in (("kept_findings", kept[:MAX_KEPT]), ("resolved_findings", gone[:MAX_RESOLVED]), ("risks_handled", {**still, **(risks_handled or {})})):
        if value:
            outcome[key] = value


def _unconfirmed(job: dict[str, Any]) -> list[dict[str, str]]:
    """Choices made for the person that are expensive to get wrong, which neither an answer nor the plan says they confirmed."""
    risk, plan = (v if isinstance(v, dict) else {} for v in (job.get("risk_assessment"), job.get("plan")))
    asked = str(job.get("clarification_history") or "")
    confirmed = [n["text"] for n in plan_notes.read(plan.get("assumptions"), plan.get("constraints")) if re.search(r"\bconfirmed\b", n["text"], re.I)]
    out = []
    for d in risk.get("auto_assumed") or []:
        if not isinstance(d, dict) or d.get("impact") != "high" or d.get("reversibility") not in ("costly", "irreversible"):
            continue
        question, answer = _clean(d.get("question")), _clean(d.get("proposed_default"))
        if question and answer and question not in asked and not any(plan_notes.about(text, question, answer) for text in confirmed):
            out.append({"level": "before", "text": f"Not confirmed: {question} {answer.rstrip('.')}.",
                        "detail": "The AI chose this for you, and it would be expensive to change later.", "clears": "you confirm or change it"})
    return out


def for_page(job: dict[str, Any]) -> dict[str, Any] | None:
    """The group the page reads: {kind: "gaps", items: [{level, text, detail?, clears}], resolved: [{text}]}, or None when empty."""
    from orchestrator import ux_review
    review = job.get("review_outcome") if isinstance(job.get("review_outcome"), dict) else {}
    seen = job.get("ux_review") if isinstance(job.get("ux_review"), dict) else {}
    gate = job.get("quality_gate") if isinstance(job.get("quality_gate"), dict) else {}
    tests = str(job.get("test_status") or "").lower()
    items: list[dict[str, Any]] = []
    if tests == "failed":
        items.append({"level": "before", "text": "The project's tests are failing.", "clears": "they pass"})
    checked = tests == "passed" and gate.get("result") == "passed" and bool(gate.get("head")) and gate.get("head") == review.get("reviewed_commit")
    for note in _merged([*_noted(review), *(review.get("kept_findings") or [])]):
        if checked and _NOT_SEEN.search(note["text"][:160]):
            continue   # what the reviewer couldn't run itself, the job did
        short = _short(note["text"])
        also = [t for t in note.get("also") or []]
        more = [*([note["text"]] if short.rstrip(".") != note["text"].rstrip(".") else []), *also]
        items.append({"level": note["level"], "text": short, **({"detail": "\n\n".join(more)} if more else {}),
                      "clears": "its code changes and a review no longer finds it"})
    if seen.get("error") and not seen.get("skipped"):
        wait = seen.get("waiting_for_ai") if isinstance(seen.get("waiting_for_ai"), dict) else {}
        items.append({"level": "before", "text": "The screenshots haven't been checked." if seen.get("capture_status") == "captured" else "The design check couldn't run.",
                      "detail": str(wait.get("detail") or _clean(seen["error"]).split(" (tried:")[0].rstrip(".") + "."), "clears": "an AI checks them"})
    for f in ux_review.correctable_ux_findings(job, revision=str(seen.get("revision") or "")):
        items.append({"level": "fix", "text": f"{_clean(f['screen'])}: {_clean(f['problem'])}", "detail": f"{_clean(f['consequence'])} Fix: {_clean(f['fix'])}",
                      "clears": "the next design check no longer finds it"})
    items += _unconfirmed(job)
    resolved = [{"text": _short(str(g.get("text") or ""))} for g in review.get("resolved_findings") or [] if isinstance(g, dict)]
    done = review.get("risks_handled") if isinstance(review.get("risks_handled"), dict) else {}
    resolved += [{"text": r.get("summary") or plan_notes._short(r["text"]), "detail": str(done[r["key"]].get("reason") or "")} for r in risks(job) if r["key"] in done]
    return {"kind": "gaps", "label": "Risks and gaps", "items": items, "resolved": resolved} if items or resolved else None
