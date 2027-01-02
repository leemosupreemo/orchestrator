"""A plan's notes: its risks, assumptions, constraints and known limitations.

Each note is stored once, as the full technical sentence the builder works from (`plan["risks"]` and so on, plain strings). What a
person reads first, a short summary and a risk's severity, sits beside them in `plan["note_labels"]`, keyed by the note's text.

`normalize` runs whenever a plan is written, revised or repaired. Two notes become one only when one certainly contains the other,
or when they open with the same statement, and then whatever only one of them says is kept. Notes that merely look alike both stay:
the page shows them together, and the planner, which can tell, is asked to say each thing once. Running it again changes nothing."""
from __future__ import annotations

import hashlib
import re
from ast import literal_eval
from typing import Any

FIELDS = ("risks", "limitations", "constraints", "assumptions")
SEVERITIES = ("high", "medium", "low")
_EMPTY = {"", "no", "none", "n/a", "na", "nil", "none identified", "none known", "no risks", "no risks identified", "not applicable", "yes"}
_CONVENTION = r"High-confidence, low-risk convention|Low-impact, reversible default after repo check|Low-impact, reversible choice for '.+'"
_ALSO = " Also: "
_NEGATIONS = {"not", "no", "never", "without", "cannot"}
_QUALIFIERS = _NEGATIONS | {"unless", "except", "only", "if", "when", "until", "while", "before", "after"}
_SMALL = {"the", "and", "for", "are", "was", "this", "that", "with", "any", "its", "has", "have", "must", "should", "will"}
_LIMITATION_RE = re.compile(
    r"^no\b.*\b(?:available|provided|present|exists?)\b|^there (?:is|are) no\b"
    r"|\b(?:is|are) (?:unavailable|absent|missing|not (?:available|present|provided))\b", re.I)
# Something the person or the project already decided, which a planner sometimes lists as an assumption.
_SETTLED_RE = re.compile(r"\b(?:is|are|was|were|been) (?:already |now )?confirmed\b", re.I)
_OPEN_RE = re.compile(r"\b(?:if|once|unless|until|when|whether|assum\w+)\b", re.I)
_CODE_RE = re.compile(r"`[^`]+`|\b[\w.-]+/[\w./-]+\.\w{1,5}\b")


def overview(value: Any) -> dict[str, str]:
    """The plain wording the page leads with (what the job is for, when it is done), or {} when the planner gave none."""
    if not isinstance(value, dict):
        return {}
    return {k: " ".join(value[k].split()) for k in ("objective", "done_when") if isinstance(value.get(k), str) and value[k].strip()}


def _key(text: str) -> str:
    return hashlib.sha256(" ".join(text.split()).encode()).hexdigest()[:12]


def _clauses(text: str) -> list[str]:
    """The statements in a note. Code in backticks is never split."""
    spans: list[str] = []

    def hide(match: re.Match[str]) -> str:
        spans.append(match.group(0))
        return f"\0{len(spans) - 1}\0"

    masked = re.sub(r"`[^`]*`|[\w.]+\(\)", hide, text.replace(_ALSO, " "))
    parts = re.split(r"(?<=[.!?])(?<!e\.g\.)(?<!i\.e\.)\s+|;\s+|\s+\(|\)(?=[.;\s]|$)\s*", masked)
    whole = (re.sub(r"\0(\d+)\0", lambda m: spans[int(m.group(1))], part).strip() for part in parts)
    return [c for part in whole if re.search(r"\w", c := part[1:] if part.startswith("(") and ")" not in part else part)]


def _words(clause: str) -> list[str]:
    words = [w.strip("*_").rstrip(".:!?") for w in re.findall(r"[^\s,;`'\"()]+", clause.lower())]
    return [w for w in words if w and w not in ("a", "an", "the")]


def _covers(kept: str, clause: str) -> bool:
    """True when `clause` certainly says nothing `kept` does not: the same words in the same order, or one of the things a longer
    plain prohibition lists ("Do not A" in "Do not A or B"). Anything looser can change who, when or in which direction."""
    long, short = _words(kept), _words(clause)
    if long[:len(short)] != short:
        return False
    rest = long[len(short):]
    plain = [w for w in short if w in _QUALIFIERS] == ["not"]
    return not rest or (rest[0] == "or" and plain and not (_QUALIFIERS | {"and", "or"}) & set(rest[1:]))


def _missing(kept: list[str], clauses: list[str]) -> list[str]:
    """What is left of `clauses` from the first one `kept` doesn't already say, reading both in order (steps have an order)."""
    at = 0
    for i, clause in enumerate(clauses):
        found = next((k for k in range(at, len(kept)) if _covers(kept[k], clause)), None)
        if found is None:
            return clauses[i:]
        at = found + 1
    return []


def _topic(clause: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", clause.lower()) if len(w) >= 3 and w not in _SMALL}


def _similar(a: str, b: str) -> bool:
    """True when two opening statements look like they are about the same thing. Only good enough to show notes together: "copy A
    into B" and "copy B into A" look alike too, so it never decides that a note can go."""
    ta, tb = _topic(a), _topic(b)
    if min(len(ta), len(tb)) < 5 or len(ta & tb) / len(ta | tb) < 0.7:
        return False
    numbers = [{w for w in re.findall(r"[a-z0-9.]+", x.lower()) if any(c.isdigit() for c in w)} for x in (a, b)]
    negated = [bool(_NEGATIONS & set(_words(x))) for x in (a, b)]
    return numbers[0] == numbers[1] and negated[0] == negated[1]


def about(text: str, question: str, answer: str) -> bool:
    """True when `text` states this answer to this question: it has every word of the answer's opening and some of the question's."""
    wanted, said = _topic((_clauses(answer) or [""])[0]), _topic(text)
    return bool(wanted) and wanted <= said and bool((_topic(question) - wanted) & said)


def _joined(a: str, b: str) -> str | None:
    """One note for two when nothing either says is lost: one contains the other, or they open with the same statement and the rest
    is kept. None when they are different notes, or might be."""
    ca, cb = _clauses(a), _clauses(b)
    if not ca or not cb:
        return a if a == b else None
    new = _missing(ca, cb)
    if not new:
        return a
    if not _missing(cb, ca):
        return b
    if _words(ca[0]) != _words(cb[0]):
        return None
    tail = "; ".join(c.rstrip(".") for c in new) + "."
    return f"{a.rstrip()} {tail}" if _ALSO in a else f"{a.rstrip()}{'' if a.rstrip()[-1:] in '.!?)' else '.'}{_ALSO}{tail}"


def read(*sources: Any, labels: Any = None) -> list[dict[str, str]]:
    """Notes from any shape they have been stored in, as {text, reason?, summary?, severity?}. "No" and "None" are not notes."""
    labels = labels if isinstance(labels, dict) else {}
    out: list[dict[str, str]] = []
    for source in sources:
        for raw in source if isinstance(source, list) else [source]:
            if isinstance(raw, str) and len(raw) <= 4096 and raw.strip().startswith(("{'text':", '{"text":')):
                try:  # older plans stored a note as Python's dictionary representation
                    raw = literal_eval(raw.strip())
                except (SyntaxError, ValueError, RecursionError):
                    pass
            if isinstance(raw, str):
                label = labels.get(_key(raw))
                raw = {**(label if isinstance(label, dict) else {}), "text": raw}
                if match := re.fullmatch(rf"(.+) \(({_CONVENTION})\)", raw["text"].strip()):
                    raw["text"], raw["reason"] = match.groups()
            if not isinstance(raw, dict):
                continue
            text = raw.get("text") or raw.get("description") or raw.get("title") or raw.get("summary")
            if not isinstance(text, str) or text.strip(" .*_-—").casefold() in _EMPTY:
                continue
            note = {"text": text.strip()}
            for field, value in (("reason", raw.get("reason") or raw.get("rationale")), ("summary", raw.get("summary"))):
                if isinstance(value, str) and value.strip():
                    note[field] = " ".join(value.split())
            severity = raw.get("severity") or raw.get("level") or raw.get("impact")
            if isinstance(severity, str) and severity.strip().lower() in SEVERITIES:
                note["severity"] = severity.strip().lower()
            out.append(note)
    return out


def _full(note: dict[str, str]) -> str:
    text, reason = note["text"], note.get("reason", "")
    return f"{text} ({reason})" if reason and reason not in text else text


def _absorb(note: dict[str, str], into: list[dict[str, str]]) -> bool:
    for kept in into:
        text = _joined(kept["text"], note["text"])
        if text is None:
            continue
        kept["text"] = text
        if "summary" in note:
            kept.setdefault("summary", note["summary"])
        worst = [s for s in SEVERITIES if s in (kept.get("severity"), note.get("severity"))]
        if worst:
            kept["severity"] = worst[0]
        return True
    return False


def merge(notes: list[dict[str, str]]) -> list[dict[str, str]]:
    """`notes` with the ones that say the same thing joined, until nothing more joins."""
    flat = [{k: v for k, v in {**n, "text": _full(n)}.items() if k != "reason"} for n in notes]
    while True:
        out: list[dict[str, str]] = []
        for note in flat:
            if not _absorb(note, out):
                out.append(dict(note))
        if len(out) == len(flat):
            return out
        flat = out


def _collected(plan: dict[str, Any], spec: dict[str, Any]) -> dict[str, list[dict[str, str]]]:
    labels = plan.get("note_labels")
    found = {field: merge(read(plan.get(field), spec.get(field), labels=labels)) for field in FIELDS}
    # what is now known to be a limitation is no longer an assumption
    found["assumptions"] = [n for n in found["assumptions"] if not _absorb(n, found["limitations"])]
    return found


def normalize(plan: dict[str, Any], spec: dict[str, Any] | None = None) -> dict[str, Any]:
    """Store `plan`'s notes (with any `spec` adds) once each, as plain text with their labels beside them."""
    labels: dict[str, dict[str, str]] = {}
    for field, notes in _collected(plan, spec if isinstance(spec, dict) else {}).items():
        if notes or field in plan:
            plan[field] = [n["text"] for n in notes]
        for note in notes:
            keep = ("summary", "severity") if field == "risks" else ("summary",)
            if label := {k: note[k] for k in keep if note.get(k) and note[k] != note["text"]}:
                labels[_key(note["text"])] = label
    plan.pop("note_labels", None)
    if labels:
        plan["note_labels"] = labels
    return plan


def keep_labels(plan: dict[str, Any], previous: Any) -> None:
    """Give notes a revision left word for word the summary and severity they already had, when it didn't restate them."""
    old = previous.get("note_labels") if isinstance(previous, dict) else None
    for field in FIELDS if isinstance(old, dict) else ():
        for text in plan.get(field) or []:
            key = _key(str(text))
            if isinstance(old.get(key), dict) and key not in (plan.get("note_labels") or {}):
                plan.setdefault("note_labels", {})[key] = old[key]


def _short(text: str, question: str = "") -> str:
    """The opening statement of a note that has no summary of its own. The whole text is one press away, so nothing is cut mid-way."""
    clauses = _clauses(text)
    if not clauses:
        return text
    first = clauses[0]
    if len(_words(first)) < 3 and len(clauses) > 1:   # "No. Treat it as ...": an answer means nothing without its question
        first = f"{question} {first}" if question else f"{first} {clauses[1]}"
    if len(first) > 100 and (cut := re.search(r", (?:and|so|but) ", first)):
        first = first[:cut.start()]
    return first if first[-1:] in ".!?" else f"{first.rstrip(':,')}."


def for_page(job: dict[str, Any]) -> list[dict[str, Any]]:
    """The notes as the job page shows them: what could go wrong first, implementation detail last, and no empty group. Each item is
    {summary, detail?, severity?, similar?}; `detail` is the full wording, given only when the summary leaves something out, and
    `similar` how many more notes that look like this one it holds."""
    plan, spec, risk = (value if isinstance(value, dict) else {}
                        for value in (job.get("plan"), job.get("spec"), job.get("risk_assessment")))
    found = _collected(plan, spec)
    decisions = [d for d in risk.get("decisions") or spec.get("decisions") or plan.get("decisions") or [] if isinstance(d, dict)]

    def item(note: dict[str, str], question: str = "") -> dict[str, str]:
        out = {"summary": note.get("summary") or _short(note["text"], question)}
        if out["summary"].rstrip(".") != note["text"].rstrip("."):
            out["detail"] = note["text"]
        return out

    undecided = []
    for decision in decisions:
        question, default = (str(decision.get(k) or "").strip() for k in ("question", "proposed_default"))
        if decision.get("action") == "clarify" and question:
            undecided.append({"summary": question, **({"detail": f"Proposed answer: {default}"} if default else {})})
    answers = {_clauses(d["proposed_default"])[0]: str(d.get("question") or "").strip() for d in decisions
               if isinstance(d.get("proposed_default"), str) and _clauses(d["proposed_default"])}

    def together(notes: list[dict[str, str]]) -> list[dict[str, str]]:
        """The notes as items, with the ones that look alike under the first, each in full. One the planner summarized stands alone."""
        out: list[tuple[str, list[str], dict[str, str]]] = []
        for note in notes:
            opening = (_clauses(note["text"]) or [note["text"]])[0]
            like = None if "summary" in note else next((o for o in out if o[0] and _similar(o[0], opening)), None)
            # several ways of writing down one answer the person was asked for
            like = like or next((o for o in out for a, q in answers.items() if all(t == a or about(t, q, a) for t in (o[1][0], note["text"]))), None)
            if like:
                like[1].append(note["text"])
                like[2].update(detail="\n\n".join(like[1]), similar=len(like[1]) - 1)
            else:
                out.append(("" if "summary" in note else opening, [note["text"]], item(note, answers.get(opening, ""))))
        return [shown for _, _, shown in out]

    from orchestrator import open_gaps
    gaps = open_gaps.for_page(job)
    handled = (job.get("review_outcome") or {}).get("risks_handled") or {} if gaps else {}
    risks = [{**item(n), "severity": n.get("severity", ""), **({"handled": True} if _key(n["text"]) in handled else {})} for n in found["risks"]]
    risks.sort(key=lambda r: SEVERITIES.index(r["severity"]) if r["severity"] else 1.5)   # not rated sits above low, never as low
    limitations, assumptions, settled, technical = list(found["limitations"]), [], [], []
    for note in found["assumptions"]:
        opening = _clauses(note["text"])[0] if _clauses(note["text"]) else note["text"]
        if _LIMITATION_RE.search(opening):
            limitations.append(note)
        elif _SETTLED_RE.search(opening) and not _OPEN_RE.search(opening):
            settled.append(note)
        elif _CODE_RE.search(opening) and "summary" not in note:   # how to build it, not something taken on trust
            technical.append({"summary": note["text"]})
        else:
            assumptions.append(note)
    groups = [("risks", "Risks", risks), ("decisions", "Decisions to confirm", undecided), ("limitations", "Known limitations", together(limitations)),
              ("assumptions", "Assumptions", together(assumptions)), ("settled", "Already settled", together(settled)), ("constraints", "Constraints", together(found["constraints"])),
              ("test_cases", "Test cases", [{"summary": str(note)} for note in plan.get("test_case_notes") or []]),
              ("technical", "Technical details", technical)]
    return [{"kind": kind, "label": label, "items": items} for kind, label, items in groups if items] + ([gaps] if gaps else [])
