"""Looking for what a job is missing: one read-only AI turn over its references and the project, once by itself for what nobody has looked for yet
(dependencies.waiting), or asked for by the person.

It answers for each thing by itself whether it is there (required_resources.conclude) and, when asked for another way,
whether the same requirements can be met without it (required_resources.reassess). It changes no plan, requirement or acceptance
criterion, and proves none. Run by scripts/job_actions.py check-resource."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

from orchestrator import local_references, references, required_resources

AVAILABILITY, NEED = ASKS = ("availability", "need")
REMINDER = "\n\nReply with the JSON object only, in the form asked for."
_WITHOUT = """
When {name} ({id}) isn't there, also say whether the job can do without it: whether another approach meets
every requirement listed for it in full, with what is available now. Doing less, stand-in content, or calling something blocked is not another
way. Add this to the JSON object:
  "alternative": {{"possible": true, "how": "the other approach, in plain words under 60 words; when there is none, why it is needed", "meets": ["R-1"]}}
`meets` lists the ids of the requirements it meets in full.
"""


class CheckError(ValueError):
    pass


def _requirements(job: dict[str, Any], ids: list[str]) -> list[str]:
    spec = job.get("spec") if isinstance(job.get("spec"), dict) else {}
    listed = [r for r in spec.get("functional_requirements") or [] if isinstance(r, dict) and r.get("text")]
    return [f"  - {r.get('id')}: {r['text']}" for r in listed if not ids or str(r.get("id")) in ids]


def to_look_for(job: dict[str, Any], rid: str) -> list[dict[str, Any]]:
    """The one asked about, then the others a reference could have: looking for all of them costs one answer."""
    entries = required_resources.everything(job)
    asked = [n for n in entries if n["id"] == rid]
    open_ids = {n["id"] for n in required_resources.still_open(job)}
    unseen = lambda n: n["id"] in open_ids or (required_resources.suppliers(job, n) and not required_resources.verdict(job, n))
    return asked and [*asked, *(n for n in entries if n["id"] != rid and n["kind"] in required_resources.ADDABLE and n.get("required", True) and unseen(n))]


def prompt(job: dict[str, Any], rid: str, ask: str, template: str) -> str:
    wanted = to_look_for(job, rid)
    if not wanted:
        raise CheckError("This job doesn't ask for that any more.")
    things = []
    for n in wanted:
        said = required_resources.suppliers(job, n)
        things.append(f"- {n['id']}: {n['name']}" + (f". {n['why']}" if n.get("why") else "")
                      + (f" The person says it is in: {', '.join(references.ref_id(r) for r in said)}." if said else "")
                      + "".join(f"\n{r}" for r in (_requirements(job, n["requirement_ids"]) if n.get("requirement_ids") else [])))
    have = []
    for ref in job.get("reference_artifacts") or []:
        if not isinstance(ref, dict):
            continue
        where = local_references.prompt_line(ref) if local_references.is_local(ref) else f"`{ref.get('path') or ref.get('url')}`. Its id: {references.ref_id(ref)}."
        note = ref.get("description") or ref.get("note") or ""
        have.append(f"- {ref.get('name') or note or 'Reference'}" + (f" ({note})" if note and ref.get("name") else "") + f": {where}")
    plan = job.get("plan") if isinstance(job.get("plan"), dict) else {}
    parts = [template.strip(), f"## The job\n{job.get('title') or ''}\n{plan.get('summary') or ''}".strip(), "## Look for\n" + "\n".join(things),
             "## The job's references\n" + ("\n".join(have) or "None.")]
    if ask == NEED:
        every = _requirements(job, wanted[0].get("requirement_ids") or [])
        parts += [_WITHOUT.format(name=wanted[0]["name"], id=rid).strip(), "Requirements it is for:\n" + ("\n".join(every) or "  - What the job was asked to do, in full.")]
    return "\n\n".join(parts) + "\n"


def read(reply: Any, job: dict[str, Any], rid: str, ask: str) -> dict[str, Any]:
    """The answer, checked: results only for what was asked about, and the one the person asked for among them."""
    if not isinstance(reply, dict) or not isinstance(reply.get("results"), list):
        raise CheckError("The answer couldn't be read.")
    known = {n["id"] for n in to_look_for(job, rid)}
    results = {str(r.get("id")): r for r in reply["results"] if isinstance(r, dict) and str(r.get("id")) in known}
    if rid not in results:
        raise CheckError("The answer didn't say whether it is there.")
    other = reply.get("alternative")
    if ask == NEED and results[rid].get("found") is not True and not isinstance(other, dict):
        raise CheckError("The answer didn't say whether there is another way.")
    return {"results": results, "alternative": other if ask == NEED and isinstance(other, dict) else None}


def run(job: dict[str, Any], rid: str, ask: str, template: str, llm: Callable[[str], str], parse: Callable[[str], Any]) -> dict[str, Any]:
    """Ask once, and once more when the answer can't be read."""
    asked = prompt(job, rid, ask, template)
    for attempt in (asked, asked + REMINDER):
        try:
            return read(parse(llm(attempt)), job, rid, ask)
        except (json.JSONDecodeError, CheckError) as exc:
            failure = exc
    raise CheckError(f"The AI's answer couldn't be used: {failure}")


def settle(job: dict[str, Any], rid: str, answer: dict[str, Any], root: Path) -> str:
    """Put the answer on the job. Returns what to tell the person."""
    name = next((n["name"] for n in required_resources.everything(job) if n["id"] == rid), "")
    state = required_resources.conclude(job, rid, answer["results"][rid], root)
    if not state:
        return "This job doesn't ask for that any more."
    others = []
    for other, result in answer["results"].items():
        entry = next((n for n in required_resources.everything(job) if n["id"] == other), None)
        if other == rid or entry is None:
            continue
        if required_resources.conclude(job, other, result, root, asked_for=bool(required_resources.suppliers(job, entry))) == required_resources.FOUND:
            others.append(entry["name"])
    note = next((str((n.get("checked") or {}).get("note") or "") for n in required_resources.everything(job) if n["id"] == rid), "")
    said = {required_resources.FOUND: f"Found: {name}.", required_resources.ABSENT: f"Not found: {name}."}.get(state, f"Couldn't tell whether {name} is there.")
    if note:
        said += f" {note.rstrip('. ')}."
    if others:
        said += f" Also found: {', '.join(others)}."
    if state != required_resources.FOUND and answer.get("alternative"):
        possible = required_resources.reassess(job, rid, answer["alternative"])
        how = str(answer["alternative"].get("how") or "").strip().rstrip(".")
        said += (f" There may be another way: {how}. Update plan to use it." if possible else f" It's still needed{f': {how}' if how else ''}.")
    return said
