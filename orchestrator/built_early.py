"""Parts of a job whose work an earlier part already built.

A builder sometimes builds more than its own part. The architect's checkpoint (scripts/checkpoint.py), which reads the
finished code before more parts are planned, says which "done when" criteria of the waiting parts the code already meets.
Each one it can show is credited, on the parent, by part and criterion text:

    already_built: {part id: {"criteria": {text: {"by": part id, "evidence": ["src/ui.ts:10"]}}}}

A waiting part with every criterion credited is complete without being planned, built or reviewed (`is_built`), and what
waits for it can start. One with some credited is planned for what's left (`planner_lines`). Nobody is asked. The job's
final verification judges the credited criteria again on the combined code. The person can have the part built anyway
(`decline`), and a later checkpoint can take back a credit the code no longer earns. Pure over job dicts.
"""
from __future__ import annotations

from typing import Any, Callable

MAX_EVIDENCE = 3


def _key(text: Any) -> str:
    return " ".join(str(text or "").split())


def wanted(part: dict[str, Any] | None) -> list[str]:
    """The part's "done when" criteria, in order: the numbers a checkpoint answers with count from 1 in this list."""
    story = (part or {}).get("story")
    found = (story.get("acceptance_criteria") if isinstance(story, dict) else None) or []
    return [t for c in found if (t := _key(c.get("text") if isinstance(c, dict) else c))]


def _record(parent: dict[str, Any] | None, pid: Any) -> dict[str, Any]:
    every = (parent or {}).get("already_built")
    found = every.get(str(pid)) if isinstance(every, dict) else None
    return found if isinstance(found, dict) else {}


def credits(parent: dict[str, Any] | None, pid: Any) -> dict[str, dict[str, Any]]:
    """{criterion: {"by", "evidence"}} credited to the waiting part `pid`; none when the person wants it built anyway."""
    record = _record(parent, pid)
    found = record.get("criteria")
    return found if isinstance(found, dict) and not record.get("declined") else {}


def _never_built(part: dict[str, Any]) -> bool:
    """A part still waiting, or completed with its job without work of its own. A planned one is its own job from then on."""
    return str(part.get("status") or "") in ("backlog", "completed") and not part.get("task_commits")


def is_built(parent: dict[str, Any] | None, part: dict[str, Any] | None) -> bool:
    """Whether an earlier part already built everything this one is for."""
    if not part or not (found := credits(parent, part.get("job_id"))) or not _never_built(part):
        return False
    criteria = wanted(part)
    return bool(criteria) and all(c in found for c in criteria)


def summary(parent: dict[str, Any], part: dict[str, Any], numbered: dict[str, int]) -> dict[str, Any] | None:
    """What the Parts list shows for a part with credited criteria: {"complete", "done", "of", "label", "items"}."""
    found = credits(parent, part.get("job_id"))
    criteria = wanted(part)
    met = [c for c in criteria if c in found]
    if not met or not _never_built(part):
        return None
    by = sorted({numbered[b] for c in met if (b := str(found[c].get("by"))) in numbered})
    where = " in Part " + " and ".join(str(n) for n in by) if by else ""
    complete = len(met) == len(criteria)
    return {"complete": complete, "done": len(met), "of": len(criteria),
            "label": f"Already built{where}" if complete else f"{len(met)} of {len(criteria)} already built{where}",
            "items": [{"text": c, "evidence": list(found[c].get("evidence") or [])} for c in met]}


def planner_lines(parent: dict[str, Any], part: dict[str, Any]) -> list[str]:
    """The credited criteria of a part about to be planned, each with where the code is."""
    found = credits(parent, part.get("job_id")) or credits(parent, part.get("replaces"))  # re-planning it: its first id
    return [f"{c} ({', '.join(found[c].get('evidence') or [])})" for c in wanted(part) if c in found]


def credited_criteria(parent: dict[str, Any]) -> list[str]:
    """Every credited criterion, for the final verification to judge on the combined code."""
    every = parent.get("already_built")
    return list(dict.fromkeys(c for pid in (every if isinstance(every, dict) else {}) for c in credits(parent, pid)))


def decline(parent: dict[str, Any], pid: str) -> bool:
    """The person wants the part built anyway: its credits no longer count, and later checkpoints don't bring them back."""
    if not credits(parent, pid):
        return False
    parent["already_built"] = {**parent["already_built"], str(pid): {"declined": True}}
    return True


def _claims(raw: Any) -> list[tuple[str, int, dict[str, Any]]]:
    out = []
    for c in raw if isinstance(raw, list) else []:
        if isinstance(c, dict):
            try:
                out.append((str(c.get("part") or ""), int(c.get("criterion")) - 1, c))
            except (TypeError, ValueError):
                continue
    return out


def apply(parent: dict[str, Any], answer: dict[str, Any], find: Callable[[str], dict[str, Any] | None],
          builders: list[str], file_exists: Callable[[str], bool]) -> list[str]:
    """Take a checkpoint's `already_built` and `no_longer_built` ([{part, criterion, built_by, evidence}]) into `parent`.
    A claim counts only for a waiting part of this job, built by one of `builders` (finished parts whose reviews hold),
    and with evidence naming a file that exists. Returns the parts credited now."""
    from orchestrator import job_parts
    mine = set(job_parts.part_ids(parent))
    records = dict(parent.get("already_built") or {})

    def criterion(pid: str, index: int) -> str:
        part = find(pid) if pid in mine else None
        criteria = wanted(part) if part and str(part.get("job_id") or "") == pid and str(part.get("status") or "") == "backlog" else []
        return criteria[index] if 0 <= index < len(criteria) else ""

    def update(pid: str, change: Callable[[dict[str, Any]], None]) -> None:
        criteria = dict(credits(parent, pid))
        change(criteria)
        records[pid] = {"criteria": criteria}
        parent["already_built"] = records

    for pid, index, _ in _claims(answer.get("no_longer_built")):
        if (text := criterion(pid, index)) in credits(parent, pid):
            update(pid, lambda found: found.pop(text))
    credited = []
    for pid, index, claim in _claims(answer.get("already_built")):
        text, by = criterion(pid, index), str(claim.get("built_by") or "")
        cited = claim.get("evidence") if isinstance(claim.get("evidence"), list) else []
        places = [p for e in cited[:MAX_EVIDENCE] if (p := str(e).strip()[:200]) and file_exists(p.split(":", 1)[0])]
        if not text or by not in builders or not places or _record(parent, pid).get("declined"):
            continue
        update(pid, lambda found: found.update({text: {"by": by, "evidence": places}}))
        credited.append(pid)
    return list(dict.fromkeys(credited))


def settle(parent: dict[str, Any], entry: dict[str, Any], find: Callable[[str], dict[str, Any] | None], now: str = "") -> None:
    """A checkpoint that asked to revise the remaining plan only over parts that turned out to be built already needs nobody:
    nothing is left of them to plan. A part with anything left still asks, since the finding may be about the rest."""
    if entry.get("decision") != "revise_remaining_plan" or not entry.get("findings"):
        return
    for f in entry["findings"]:
        named = f.get("affected_parts") or []
        if not named or not all(is_built(parent, find(pid)) for pid in named):
            return
    for f in entry["findings"]:
        if f.get("severity") == "blocker":
            f.update(state="resolved", resolved_by="already built")
    entry["resolved"] = {"by": "already built", **({"at": now} if now else {})}
