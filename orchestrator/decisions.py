"""Product decisions: one record for each decision that shapes the product, with a stable id (random, so computers can share them), a category, a recommendation and
its reasons, what it affects and who made it (adaptive product planning, slice 4;
docs/superpowers/specs/2026-12-12-adaptive-product-planning-audit.md).

This adds no approval workflow. The questions already come from intake (at most three, each with a recommendation), from the
planner (`human_clarification_question`) and from the Senior Architect, and are answered through the existing decision-needed
and plan-revision paths. What was missing is a place where an accepted decision *lives*: found by id, with its rationale and
history, read by every planner that it concerns, and able to tell which plans it changes.

Category (how much a person is needed), from `risk_engine.classify_decision_risk`, the same signal `common.route_question`
uses: its `product` kind is product-defining and its `architecture` kind is high-impact technical.

    product-defining         ask the person, or an explicit delegation (Autopilot / YOLO)
    high-impact technical    a recommendation the person confirms; delegable
    reversible design        a reasonable default is chosen and recorded
    implementation detail    decided without asking, and recorded

A decision that expands the product's scope is always asked, delegated or not. Stored in `<runtime>/decisions.json`, written whole
and under a lock; a decision is never edited in place after it is accepted, it is superseded by a new one that keeps the old
answer and reasons in its `history`.
"""
from __future__ import annotations

import functools
import hashlib
import json
import secrets
import time
from pathlib import Path
from typing import Any

from orchestrator import private_files, risk_engine

CATEGORIES = ("product-defining", "high-impact technical", "reversible design", "implementation detail")
STATUSES = ("open", "accepted", "superseded", "dismissed")
MAX_BATCH = 3
CONTEXT_CHARS = 1800


class DecisionError(ValueError):
    pass


@functools.lru_cache(maxsize=32)
def runtime_for(root: Path) -> Path:
    """The runtime folder decisions live in: the main checkout's, shared by its linked worktrees like the product requirements."""
    from orchestrator import prd
    return prd.shared_runtime(Path(root))


def store_path(runtime: Path) -> Path:
    return Path(runtime) / "decisions.json"


def load(runtime: Path) -> list[dict[str, Any]]:
    try:
        data = json.loads(store_path(runtime).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    return [d for d in data.get("decisions", []) if isinstance(d, dict) and d.get("id")] if isinstance(data, dict) else []


def _change(runtime: Path, mutate) -> Any:
    answer: list[Any] = []

    def apply(data: dict[str, Any]) -> dict[str, Any]:
        items = [d for d in data.get("decisions", []) if isinstance(d, dict) and d.get("id")]
        answer.append(mutate(items))
        return {"decisions": items}

    private_files.update_json(store_path(runtime), apply)
    return answer[0]


def _text(raw: Any, limit: int) -> str:
    return " ".join(str(raw or "").split())[:limit]


def _new_id(items: list[dict[str, Any]]) -> str:
    """`D-` and six hex digits: unique on this computer and, for practical purposes, across computers, so two computers that each
    record a decision while apart never claim the same id and the records can be shared without renumbering."""
    taken = {d["id"] for d in items}
    while True:
        made = f"D-{secrets.token_hex(3)}"
        if made not in taken:
            return made


def _list(raw: Any, limit: int = 12, each: int = 200) -> list[str]:
    items = raw if isinstance(raw, list) else []
    return list(dict.fromkeys(t for t in (_text(i, each) for i in items) if t))[:limit]


def category(question: str, *, kind: str = "", impact: str = "", reversibility: str = "", proposed: str = "") -> str:
    """One of CATEGORIES. `kind` ("product", "technical" or "design") settles it when the asker knows."""
    risk = risk_engine.classify_decision_risk({"question": question, "proposed_default": proposed, "impact": impact, "reversibility": reversibility})
    text = f"{question} {proposed}"
    technical = kind == "technical" or bool(risk_engine.COSTLY_REVERSIBILITY_PATTERNS.search(text))
    if kind == "product" or (risk["impact"] == "high" and not technical):
        return CATEGORIES[0]
    if risk["impact"] == "high" or risk["reversibility"] == "costly" or kind == "technical":
        return CATEGORIES[1]
    if kind == "design" or risk_engine.LOW_RISK_UI_PATTERNS.search(text):
        return CATEGORIES[2]
    return CATEGORIES[3]


def policy(cat: str, *, delegated: bool = False, expands_scope: bool = False) -> str:
    """What to do with a decision: "ask" (the person answers), "recommend" (shown with a recommendation to confirm), "default"
    (a default is chosen and recorded) or "decide" (resolved and recorded without asking)."""
    if expands_scope:
        return "ask"                       # never a silent scope expansion, delegation or not
    if cat == CATEGORIES[0]:
        return "decide" if delegated else "ask"
    if cat == CATEGORIES[1]:
        return "decide" if delegated else "recommend"
    return "default" if cat == CATEGORIES[2] else "decide"


def _affects(raw: Any) -> dict[str, Any]:
    a = raw if isinstance(raw, dict) else {}
    return {"product": bool(a.get("product")), **{k: _list(a.get(k)) for k in ("features", "jobs", "requirements")}}


def open_decision(runtime: Path, question: str, *, options: Any = None, recommended: str = "", rationale: str = "",
                  trade_offs: Any = None, kind: str = "", impact: str = "", reversibility: str = "", affects: Any = None,
                  blocking: bool = True, expands_scope: bool = False, delegated: bool = False, source: str = "",
                  show_optional: bool = False) -> dict[str, Any]:
    """Record a decision that has come up. Per `policy`, it is either left open for the person or resolved at once with its
    recommendation (and says so in `decided_by`); a decision with nothing recommended is always left open.
    When `show_optional=True` and `blocking=False`, keep the decision open as a nonblocking optional clarification
    while its `recommended` value remains the stated default assumption."""
    question = _text(question, 300)
    if not question:
        raise DecisionError("A decision needs the question it settles")
    opts, recommended = _list(options, 4, 120), _text(recommended, 300)
    cat = category(question, kind=kind, impact=impact, reversibility=reversibility, proposed=recommended)
    action = policy(cat, delegated=delegated, expands_scope=expands_scope)

    def add(items: list[dict[str, Any]]) -> dict[str, Any]:
        d = {"id": _new_id(items), "question": question, "category": cat, "options": opts, "recommended": recommended,
             "rationale": _text(rationale, 600), "trade_offs": _list(trade_offs, 6, 240), "affects": _affects(affects),
             "blocking": bool(blocking), "expands_scope": bool(expands_scope), "source": _text(source, 80), "status": "open",
             "answer": "", "decided_by": "", "decided_at": None, "created": time.time(), "revision": 1, "history": [], "supersedes": ""}
        if action in ("default", "decide") and recommended and not (show_optional and not blocking):
            d.update(status="accepted", answer=recommended, decided_at=time.time(),
                     decided_by="delegated" if delegated and cat in CATEGORIES[:2] else "default" if action == "default" else "autonomous")
        items.append(d)
        return d

    return _change(runtime, add)


def replace_all(runtime: Path, items: list[dict[str, Any]]) -> None:
    """Write the whole list (a sync's merged result), under the same lock as every other change."""
    _change(runtime, lambda current: current.__setitem__(slice(None), items))


def get(decisions: list[dict[str, Any]], decision_id: str) -> dict[str, Any]:
    for d in decisions:
        if d["id"] == decision_id:
            return d
    raise DecisionError(f"No decision named {decision_id}")


def accept(runtime: Path, decision_id: str, answer: str, *, by: str = "person", rationale: str = "") -> dict[str, Any]:
    """Settle an open decision. `by` is "person" or "delegated" (Autopilot/YOLO answered for them)."""
    answer = _text(answer, 600)
    if not answer:
        raise DecisionError("A decision needs its answer")
    if by not in ("person", "delegated"):
        raise DecisionError("A decision is accepted by the person or by delegation")

    def settle(items: list[dict[str, Any]]) -> dict[str, Any]:
        d = get(items, decision_id)
        if d["status"] != "open":
            raise DecisionError(f"{decision_id} is already {d['status']}; supersede it to change the answer")
        d.update(status="accepted", answer=answer, decided_by=by, decided_at=time.time())
        if rationale:
            d["rationale"] = _text(rationale, 600)
        return d

    return _change(runtime, settle)


def supersede(runtime: Path, decision_id: str, answer: str, *, by: str = "person", rationale: str = "") -> dict[str, Any]:
    """Change an accepted decision. The old one stays, marked superseded; the new one carries the old answer and reasons in its
    `history` and has the same `affects`, so everything that relied on the old answer is known."""
    answer = _text(answer, 600)
    if not answer:
        raise DecisionError("A decision needs its answer")

    def change(items: list[dict[str, Any]]) -> dict[str, Any]:
        old = get(items, decision_id)
        if old["status"] != "accepted":
            raise DecisionError(f"Only an accepted decision can be superseded ({decision_id} is {old['status']})")
        old["status"] = "superseded"
        new = {**old, "id": _new_id(items), "status": "accepted", "answer": answer, "decided_by": by, "decided_at": time.time(),
               "created": time.time(), "revision": int(old.get("revision") or 1) + 1, "supersedes": old["id"],
               "rationale": _text(rationale, 600) or old.get("rationale", ""),
               "history": [*old.get("history", []), {"id": old["id"], "answer": old["answer"], "rationale": old.get("rationale", ""),
                                                      "decided_by": old.get("decided_by", ""), "decided_at": old.get("decided_at")}]}
        items.append(new)
        return new

    return _change(runtime, change)


def _concerns(d: dict[str, Any], job: dict[str, Any], requirement_ids: set[str] | None = None) -> bool:
    a = d.get("affects") or {}
    ident = job.get("id") or job.get("job_id")
    return bool(a.get("product") or (ident and ident in (a.get("jobs") or [])) or (job.get("feature") and job["feature"] in (a.get("features") or []))
                or (requirement_ids and requirement_ids & set(a.get("requirements") or [])))


def _requirement_ids(job: dict[str, Any]) -> set[str]:
    spec = job.get("spec") if isinstance(job.get("spec"), dict) else {}
    return {str(r.get("id")) for r in spec.get("functional_requirements") or [] if isinstance(r, dict) and r.get("id")}


def for_job(decisions: list[dict[str, Any]], job: dict[str, Any]) -> list[dict[str, Any]]:
    """The accepted decisions that apply to a job (it, its epic, one of its requirements, or the whole product). Not the ones that
    came out of the job's own questions: those are its own history (`clarification_history`), already in front of its planner, and
    counting them would make answering a question mid-build look like a change to the decisions the plan was approved under."""
    ids = _requirement_ids(job)
    own = _job_prefix(str(job.get("id") or job.get("job_id") or "")) if (job.get("id") or job.get("job_id")) else None
    return [d for d in decisions if d.get("status") == "accepted" and _concerns(d, job, ids)
            and not (own and str(d.get("source") or "").startswith(own))]


def digest(decisions: list[dict[str, Any]], job: dict[str, Any]) -> str:
    """What the job's plan was made under: the id, revision and answer of each accepted decision that applies to it. "" when
    none do, so a job no decision touches has nothing here to go stale."""
    mine = sorted((d["id"], int(d.get("revision") or 1), d.get("answer", "")) for d in for_job(decisions, job))
    return hashlib.sha256(json.dumps(mine, ensure_ascii=False).encode("utf-8")).hexdigest()[:12] if mine else ""


def context_block(decisions: list[dict[str, Any]], job: dict[str, Any], limit: int = CONTEXT_CHARS) -> str:
    """The accepted decisions a planner must follow for this job, by id: only the ones that apply, never the whole record."""
    mine = for_job(decisions, job)
    if not mine:
        return ""
    lines = ["\n## Accepted decisions that apply (follow them; do not reopen them in the plan)"]
    used = len(lines[0])
    for d in mine:
        line = f"- {d['id']} ({d['category']}): {d['question']} → {d['answer']}" + (f". Why: {d['rationale']}" if d.get("rationale") else "")
        if used + len(line) > limit:
            lines.append(f"- … and {len(mine) - len(lines) + 1} more (ask for them by id)")
            break
        lines.append(line)
        used += len(line)
    return "\n".join(lines) + "\n"


# ---- the jobs' own questions and answers
#
# Every question an agent or the intake page puts to the person, and every answer (the person's, YOLO's, the router's, the
# architect's), ends up in the job: `human_clarification_question` while one is waiting and `clarification_history` once answered
# (common.record_clarification, intake.clarification_entries). That is the one record all those paths share, so the store is made to
# agree with it here, not by editing each path: idempotent, and safe to run as often as the jobs change.

PROMOTED = CATEGORIES[:2]   # the answers the rest of the product must know: product-defining and high-impact technical


def _h(*parts: Any) -> str:
    return hashlib.sha1("\x1f".join(str(p) for p in parts).encode("utf-8")).hexdigest()[:8]


def _job_prefix(job_id: str) -> str:
    return f"job:{_h(job_id)}:"


def _decided_by(entry: dict[str, Any]) -> str:
    if entry.get("routed"):
        return "autonomous" if entry["routed"] == "architect" else "default"
    return "delegated" if entry.get("auto") else "person"       # "let AI decide" and YOLO are the person's delegation


def _job_decision(items: list[dict[str, Any]], q: str, cat: str, affects: dict[str, Any], source: str) -> dict[str, Any]:
    return {"id": _new_id(items), "question": q, "category": cat, "options": [], "recommended": "", "rationale": "", "trade_offs": [],
            "affects": affects, "blocking": False, "expands_scope": False, "source": source, "status": "open", "answer": "",
            "decided_by": "", "decided_at": None, "created": time.time(), "revision": 1, "history": [], "supersedes": ""}


def reconcile_jobs(runtime: Path, jobs: list[dict[str, Any]], existing_ids: set[str] | None = None) -> dict[str, int]:
    """Make the decision store agree with what the given jobs' questions and answers say. An answer becomes an accepted decision
    (who decided it is kept: person, delegated, default or autonomous); a question still waiting becomes an open one, closed with
    its answer when that comes; one nobody is waiting on any more is withdrawn. An answer in a high-impact category is made known
    to the whole product, so later plans follow it; the rest stays with its job. Returns what it did."""
    done = {"recorded": 0, "opened": 0, "closed": 0, "withdrawn": 0}

    def apply(items: list[dict[str, Any]]) -> None:
        by_source = {str(d.get("source")): d for d in items if str(d.get("source") or "").startswith("job:")}
        waiting_now: dict[str, str] = {}
        for job in jobs:
            jid = str(job.get("job_id") or job.get("id") or "")
            if not jid:
                continue
            prefix = _job_prefix(jid)
            pending = _text(job.get("human_clarification_question"), 300)
            waiting_now[jid] = f"{prefix}p:{_h(pending)}" if pending else ""
            for entry in job.get("clarification_history") or []:
                if not isinstance(entry, dict):
                    continue
                q, a = _text(entry.get("question"), 300), _text(entry.get("answer"), 600)
                source = f"{prefix}a:{_h(q, entry.get('timestamp') or '')}"
                if not q or not a or source in by_source:
                    continue
                cat = category(q)
                affects = _affects({"jobs": [jid], "product": cat in PROMOTED})
                open_one = by_source.get(f"{prefix}p:{_h(q)}")
                if open_one is not None and open_one.get("status") == "open":
                    open_one.update(status="accepted", answer=a, decided_by=_decided_by(entry), decided_at=time.time(), source=source,
                                    affects=affects, blocking=False)
                    by_source[source] = open_one
                    done["closed"] += 1
                    continue
                d = _job_decision(items, q, cat, affects, source)
                d.update(status="accepted", answer=a, decided_by=_decided_by(entry), decided_at=time.time())
                items.append(d)
                by_source[source] = d
                done["recorded"] += 1
            if waiting_now[jid] and waiting_now[jid] not in by_source:
                d = _job_decision(items, pending, category(pending), _affects({"jobs": [jid]}), waiting_now[jid])
                d["blocking"] = True
                items.append(d)
                by_source[waiting_now[jid]] = d
                done["opened"] += 1
        for d in items:   # a question nobody waits on any more (answered another way, or its job is gone) must not stay open
            source = str(d.get("source") or "")
            if d.get("status") != "open" or not source.startswith("job:") or ":p:" not in source:
                continue
            jid = next(iter((d.get("affects") or {}).get("jobs") or []), "")
            gone = existing_ids is not None and jid not in existing_ids and jid not in waiting_now
            if gone or (jid in waiting_now and waiting_now[jid] != source):
                d["status"] = "withdrawn"
                done["withdrawn"] += 1

    _change(runtime, apply)
    return done


def dismiss(runtime: Path, decision_id: str) -> dict[str, Any]:
    """Dismiss an open nonblocking (optional) question; its default assumption remains in effect."""
    def close(items: list[dict[str, Any]]) -> dict[str, Any]:
        d = get(items, decision_id)
        if d["status"] != "open":
            raise DecisionError(f"{decision_id} is already {d['status']}")
        if d.get("blocking"):
            raise DecisionError(f"{decision_id} is blocking and cannot be dismissed")
        d.update(status="dismissed", answer=d.get("recommended", ""), decided_by="default", decided_at=time.time())
        return d

    return _change(runtime, close)


def optional_for_ui(decisions: list[dict[str, Any]], *, job_id: str = "") -> dict[str, Any] | None:
    """Return the single most relevant open nonblocking question for Home or a job/run page."""
    candidates = [
        d for d in decisions
        if d.get("status") == "open" and not d.get("blocking") and _text(d.get("question"), 300)
    ]
    if job_id:
        matching = [d for d in candidates if job_id in ((d.get("affects") or {}).get("jobs") or []) or (d.get("affects") or {}).get("product")]
        candidates = matching
    if not candidates:
        return None
    rank = {c: i for i, c in enumerate(CATEGORIES)}
    candidates.sort(key=lambda d: (rank.get(d.get("category"), 9), d.get("created", 0)))
    return candidates[0]


def holds(decisions: list[dict[str, Any]], feature_ids: list[str]) -> dict[str, list[str]]:
    """Feature id -> the open blocking decisions its work waits for. A decision about the whole product holds every feature;
    one that names features holds only those, so independent work carries on."""
    held: dict[str, list[str]] = {}
    for d in decisions:
        if d.get("status") != "open" or not d.get("blocking"):
            continue
        a = d.get("affects") or {}
        for fid in (feature_ids if a.get("product") else [f for f in a.get("features") or [] if f in feature_ids]):
            held.setdefault(fid, []).append(f"{d['id']}: {d['question']}"[:160])
    return held


def batch(decisions: list[dict[str, Any]], *, relevant_features: set[str] | None = None, limit: int = MAX_BATCH) -> dict[str, Any]:
    """The decisions to put to the person now: at most `limit`, blocking before the rest and product-defining first. A decision
    is raised only when it is relevant: it concerns the product as a whole, or a feature whose turn has come
    (`relevant_features`; None means everything). The rest wait, so nobody is asked everything up front."""
    rank = {c: i for i, c in enumerate(CATEGORIES)}
    due = [d for d in decisions if d.get("status") == "open" and (
        relevant_features is None or (d.get("affects") or {}).get("product") or not (d.get("affects") or {}).get("features")
        or set(d["affects"]["features"]) & relevant_features)]
    due.sort(key=lambda d: (not d.get("blocking"), rank.get(d.get("category"), 9), d.get("created", 0)))
    return {"ask": due[:limit], "later": max(0, len([d for d in decisions if d.get("status") == "open"]) - len(due[:limit]))}
