"""What a part inherits from the job it is part of (progressive decomposition design, "Inherited context").

A part is a job with `parent_job_id` (or `deferred_from`, from before that link). When it is planned, its planner is
told, from the jobs above it, nearest first:

- the intent and expected outcome of the job it belongs to;
- every constraint and non-goal, from every job above it (never cut);
- the requirements this part owns (`story.covers`, by id, in the parent's spec);
- the whole job's success criteria, and what its other parts already delivered.

The block is bounded (BUDGET characters): constraints, non-goals and owned requirements always fit; the rest is cut
first. The part records what it inherited by reference (`inherited`: the jobs, the requirement ids and the non-goals),
so its page can show it and its plan is checked against those non-goals. Read-only over the jobs folder.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Callable

MAX_DEPTH = 3
BUDGET = 2000
SAFE_ID = re.compile(r"[A-Za-z0-9._-]{1,160}")


def parent_id(job: dict[str, Any]) -> str:
    above = str(job.get("parent_job_id") or job.get("deferred_from") or "")
    return "" if above and above == job.get("discovered_in") else above  # found by a job isn't part of it


# Links that don't make a job part of another (outcome-first A.4): they never count towards its outcome. Each is a job id
# on the later job: (field, what the later job says, what the earlier job says about it).
RELATIONS = (
    ("discovered_in", "Found in", "Found here"),        # a defect a Tests job (or a review, an investigation) found
    ("follow_up_to", "Follow-up to", "Follow-up"),      # a later change, extension or repair; the earlier job stays done
    ("supersedes", "Supersedes", "Superseded by"),       # replaces an earlier approach; changes its scope only by a decision
)


def related(job: dict[str, Any], others: Any) -> list[dict[str, str]]:
    """The job's related work, links out first, then the jobs that name it: {"id", "relation", "field", "direction"}. A
    link to itself, or to a job it is a part of, isn't related work."""
    me = str(job.get("job_id") or "")
    out: list[dict[str, str]] = []
    for field, says, _ in RELATIONS:
        target = job.get(field)
        if isinstance(target, str) and SAFE_ID.fullmatch(target) and target != me:
            out.append({"id": target, "relation": says, "field": field, "direction": "out"})
    for other in others:
        oid = str(other.get("job_id") or "") if isinstance(other, dict) else ""
        for field, _, said in RELATIONS:
            if oid and oid != me and other.get(field) == me:
                out.append({"id": oid, "relation": said, "field": field, "direction": "in"})
    seen: set[tuple[str, str]] = set()
    return [r for r in out if (r["id"], r["field"]) not in seen and not seen.add((r["id"], r["field"]))]


def inherits(job: dict[str, Any], find: Callable[[str], dict[str, Any] | None]) -> dict[str, Any] | None:
    """What a part's page shows it inherits: the jobs above it, top first, with its number in each ("trail"); the
    requirements it owns, by id and text; the non-goals and constraints from every job above. None for a job that isn't
    a part of another."""
    from orchestrator import job_parts
    trail: list[dict[str, Any]] = []
    seen = {str(job.get("job_id") or "")}
    current = job
    while len(trail) < job_parts.DEPTH_LIMIT and (above := parent_id(current)) and above not in seen:
        record = find(above)
        if record is None:
            trail.append({"id": above, "title": above, "number": None, "missing": True})
            break
        number = job_parts.numbers(record)
        trail.append({"id": str(record.get("job_id") or above), "title": record.get("title") or above,
                      "number": number.get(str(current.get("job_id") or "")) or number.get(str(current.get("replaces") or ""))})
        seen.add(above)
        current = record
    if not trail:
        return None
    above_jobs = [find(t["id"]) or {} for t in trail]
    parent_spec = _spec(above_jobs[0])
    texts = {str(r.get("id")): str(r.get("text") or "") for r in parent_spec.get("functional_requirements") or []
             if isinstance(r, dict) and r.get("id")}
    covers = [str(c) for c in ((job.get("story") or {}).get("covers") or [])]
    return {
        "trail": list(reversed(trail)),
        "owns": [{"id": c, "text": texts.get(c, "")} for c in covers],
        "non_goals": list(dict.fromkeys(t for a in above_jobs for t in _texts(_spec(a).get("non_goals")))),
        "constraints": list(dict.fromkeys(t for a in above_jobs for t in _texts(_spec(a).get("constraints"))
                                          + _texts((a.get("plan") or {}).get("constraints")))),
    }


def find(runtime: Path, job_id: str) -> dict[str, Any] | None:
    """A job by id, replacement id, or synced shared record."""
    return finder(runtime)(job_id)


def finder(runtime: Path) -> Callable[[str], dict[str, Any] | None]:
    """A lookup over every job, active and archived, read on first use and then kept: by id, and a planned part also by
    the id of the waiting job it replaced (its `replaces`), which is the id its parent and siblings still name."""
    loaded: dict[str, dict[str, Any]] = {}
    replaced: dict[str, dict[str, Any]] = {}

    def load() -> None:
        for folder in (runtime / "jobs", runtime / "jobs" / "archive"):
            for path in sorted(folder.glob("*.json")) if folder.is_dir() else []:
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if isinstance(data, dict):
                    loaded.setdefault(path.stem, data)  # an active copy wins over an archived one
        replaced.update({str(j["replaces"]): j for j in loaded.values() if j.get("replaces")})
        loaded.setdefault("", {})  # marks it loaded

    synced_scanned = False

    def _from_synced(job_id: str) -> dict[str, Any] | None:
        nonlocal synced_scanned
        if not SAFE_ID.fullmatch(job_id or ""):
            return None
        repo = Path(runtime).parent
        if not (repo / ".git").exists():
            return None
        try:
            from orchestrator import job_sync, state_ref
            doc = job_sync.shared_job_record(repo, job_id)
            if isinstance(doc, dict):
                loaded[job_id] = doc
                if doc.get("replaces"):
                    replaced[str(doc["replaces"])] = doc
                return doc
            if not synced_scanned and state_ref.sharing(repo, "jobs"):
                synced_scanned = True
                head = state_ref.fetched(repo)
                if head:
                    for rel in state_ref.files(repo, head, job_sync.JOBS_DIR):
                        cand_id = Path(rel).stem
                        if cand_id in loaded:
                            continue
                        cand = job_sync.shared_job_record(repo, cand_id)
                        if isinstance(cand, dict):
                            loaded.setdefault(cand_id, cand)
                            if cand.get("replaces"):
                                replaced.setdefault(str(cand["replaces"]), cand)
                return replaced.get(job_id)
        except (OSError, ValueError):
            return None
        return None

    def find_job(job_id: str) -> dict[str, Any] | None:
        if not loaded:
            load()
        if not job_id:
            return None
        if job_id in replaced:
            return replaced[job_id]
        return loaded.get(job_id) or _from_synced(job_id)
    return find_job


def ancestors(runtime: Path, job: dict[str, Any], max_depth: int = MAX_DEPTH) -> list[dict[str, Any]]:
    """The jobs above `job`, nearest first, at most `max_depth`; a loop or a missing job ends the walk."""
    found: list[dict[str, Any]] = []
    seen = {str(job.get("job_id") or "")}
    lookup = finder(runtime)
    current = job
    while len(found) < max_depth and (above := parent_id(current)) and above not in seen:
        record = lookup(above)
        if record is None:
            break
        found.append(record)
        seen.add(above)
        current = record
    return found


def _texts(items: Any) -> list[str]:
    out = []
    for item in items if isinstance(items, list) else []:
        text = (item.get("text") if isinstance(item, dict) else str(item) if item else "") or ""
        if text.strip():
            out.append(text.strip())
    return out


def _spec(job: dict[str, Any]) -> dict[str, Any]:
    return job.get("spec") if isinstance(job.get("spec"), dict) else {}


def delivered_siblings(runtime: Path, parent: dict[str, Any], job_id: str) -> list[str]:
    """"title: outcome" for each completed part of `parent` other than `job_id`, and the parent's own first part when
    it's done."""
    done = []
    if parent.get("story") and str(parent.get("status") or "") == "completed":
        done.append(f"{parent['story'].get('title') or parent.get('title')} (built by the job itself)")
    lookup = finder(runtime)
    for sibling_id in dict.fromkeys(list(parent.get("deferred_job_ids") or []) + list(parent.get("subtask_job_ids") or [])):
        if sibling_id == job_id:
            continue
        sibling = lookup(str(sibling_id))
        if sibling and str(sibling.get("status") or "") == "completed":
            outcome = (sibling.get("plan") or {}).get("summary") or sibling.get("summary") or ""
            done.append(f"{sibling.get('title')}: {str(outcome)[:160]}" if outcome else str(sibling.get("title")))
    return done


def context(runtime: Path, job: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
    """(the planner's block, what was inherited) for a part; ("", None) for a job that isn't part of another."""
    above = ancestors(runtime, job)
    if not above:
        return "", None
    from orchestrator import built_early
    parent = above[0]
    non_goals = list(dict.fromkeys(t for a in above for t in _texts(_spec(a).get("non_goals"))))
    constraints = list(dict.fromkeys(t for a in above for t in _texts(_spec(a).get("constraints"))
                                     + _texts((a.get("plan") or {}).get("constraints"))))
    owned_ids = [str(c) for c in ((job.get("story") or {}).get("covers") or [])]
    requirements = {str(r.get("id")): str(r.get("text") or "") for r in _spec(parent).get("functional_requirements") or []
                    if isinstance(r, dict) and r.get("id")}
    owned = [f"{rid}: {requirements[rid]}" for rid in owned_ids if rid in requirements]

    def section(title: str, lines: list[str]) -> str:
        return f"{title}\n" + "".join(f"- {line}\n" for line in lines) if lines else ""

    spec = _spec(parent)
    purpose_lines = []
    for label, value in (("Parent intent", spec.get("intent")), ("Expected outcome", spec.get("expected_outcome"))):
        text = str(value or "").strip()
        if text:
            purpose_lines.append(f"{label}: {text[:240]}")
    purpose = "".join(f"{line}\n" for line in purpose_lines)
    head = (f"### FROM THE JOB THIS IS PART OF ###\n"
            f"This job is one part of \"{parent.get('title') or parent_id(job)}\". Plan and build only this part; the "
            f"job's other parts are planned separately.\n"
            f"{purpose}")
    required = (section("Must not be built (non-goals, from every job above this one):", non_goals)
                + section("Constraints:", constraints)
                + section("This part owns these requirements (plan it so each is met):", owned)
                + section("Already built by an earlier part (build on that code and plan only what's left; where a requirement "
                          "needs a task, have it check or extend this code, not build it again):", built_early.planner_lines(parent, job)))
    optional = [
        section("Success criteria of the whole job:", _texts(spec.get("success_criteria"))),
        section("Already delivered by other parts (build on these, don't redo them):",
                delivered_siblings(runtime, parent, str(job.get("job_id") or ""))),
    ]
    block = head + required
    for extra in optional:  # cut first: whatever no longer fits
        if extra and len(block) + len(extra) <= BUDGET:
            block += extra
    inherited = {"from": [str(a.get("job_id") or "") for a in above], "requirements": [r.split(":", 1)[0] for r in owned],
                 "non_goals": non_goals}
    return block, inherited


def conflicts(inherited: dict[str, Any] | None, plan: dict[str, Any]) -> list[str]:
    """The inherited non-goals this part's plan sets out to build, as questions for the person."""
    from orchestrator import living_spec
    if not inherited or not inherited.get("non_goals") or not isinstance(plan, dict):
        return []
    return [f"The job this is part of rules out '{text}', but this plan includes it (matched '{phrase}')."
            for text, phrase in living_spec.non_goal_violations(inherited["non_goals"], plan)]


def architect_notes(job: dict[str, Any]) -> list[str]:
    """The Senior Architect's findings the person went ahead over (its review still objected when they approved the plan:
    oversight.MAX_ROUNDS), so the builder and reviewer keep them in view. [] when the architect approved, or wasn't asked."""
    v = job.get("verification") if isinstance(job.get("verification"), dict) else {}
    if v.get("status") not in ("concerns", "rejected") or (job.get("plan_approval") or {}).get("by") != "person":
        return []
    notes = [str(v.get("comments") or "").strip()] + [str(x).strip() for x in v.get("suggested_additions") or []]
    return [n for n in dict.fromkeys(notes) if n][:5]


def delegation_block(runtime: Path, job: dict[str, Any], role: str = "builder") -> str:
    """What the builder or reviewer of a delegated piece of work must keep to (architectural oversight slice 2): for a part,
    what the job above owns, rules out and constrains (`context`); for any job, the architect's findings the person approved
    the plan over, and the details a plan left to the build. "" when there's nothing to say."""
    out = ""
    block, _ = context(Path(runtime), job) if parent_id(job) else ("", None)
    if block:
        body = block + ("Check the change keeps to this: nothing ruled out above is built, and the requirements this part owns are met.\n"
                        if role == "reviewer" else "")
        out += f"<!-- ctx:begin priority=essential category=delegation source=job_lineage -->\n{body}<!-- ctx:end -->\n"
    notes = architect_notes(job)
    if notes:
        out += ("<!-- ctx:begin priority=essential category=delegation source=job_lineage_concerns -->\n"
                "### THE SENIOR ARCHITECT'S OPEN CONCERNS ###\nThe person approved this plan over these. "
                + ("Say whether the change makes any of them worse.\n" if role == "reviewer"
                   else "Don't make them worse, and address them where this task allows.\n")
                + "".join(f"- {n}\n" for n in notes)
                + "<!-- ctx:end -->\n")
    if ((job.get("risk_assessment") or {}).get("plan_checks") or {}).get("first_packages"):
        from orchestrator import first_packages
        names = ", ".join(first_packages.named(job.get("plan") or {}) or []) or "none"
        out += ("<!-- ctx:begin priority=essential category=delegation source=first_packages -->\n"
                f"### PACKAGES ###\npackage.json may add only these, as devDependencies with plain versions: {names}. No install scripts. "
                "If the work needs another, stop and ask instead of adding it.\n<!-- ctx:end -->\n")
    from orchestrator import architect_recovery
    if details := architect_recovery.builder_notes(job):
        out += ("<!-- ctx:begin priority=essential category=delegation source=plan_details -->\n"
                "### DETAILS LEFT TO THE BUILD ###\nThe plan was approved with these left for the build. "
                + ("Check each one in the code and the tests themselves. Under \"## Details left to the build\" give each its own line, "
                   "`D-1: SETTLED (file and line)`, `D-1: NOT SETTLED (what is missing)` or `D-1: CAN'T TELL`. One that is not settled is a "
                   "blocking issue.\n" if role == "reviewer"
                   else "Settle each one this task touches, and cover it with a test where it can be tested. Pick the usual choice where one is "
                        "open, and say in your summary what you chose. Don't change what was asked for, or loosen a check, to get there.\n")
                + "".join(f"- D-{i}: {n}\n" for i, n in enumerate(details, 1))
                + "<!-- ctx:end -->\n")
    return out
