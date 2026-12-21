"""Draft a product's feature map from its product requirements: epic-level features with their requirements (and user
stories where people use them), the technique that fits (a story map, a work breakdown or a short list), how much detail
to give, what each builds on, and the order to build them in.

The model proposes; this module checks the proposal before anyone sees it (unique names, dependencies that exist,
no circles, overlapping code flagged) and puts it in build order. Nothing is saved until the person accepts some or
all of it, and accepting creates the features in dependency order through the normal feature store.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from orchestrator import features as store
from orchestrator import prd, scope_level

MAX_FEATURES = 15
MAX_STORIES = 8
MAX_REQUIREMENTS = 6
TECHNIQUES = {"story_map": "Story map", "wbs": "Work breakdown", "list": "Short list"}
STATES = ("built", "partial", "new")  # how much of an epic the project already has
MAX_EVIDENCE = 6
# Roadmap mode (adaptive product planning, slice 3): a complex or large product is delivered in milestones, and only the first
# is broken down in detail. The reading of the whole product's scope is the same one intake uses (`scope_level`).
ROADMAP_SCOPES = ("complex product", "large product")
MAX_MILESTONES = 6
MIN_ROADMAP_EPICS = 4

# How much to write, by how much the person has told us. A thin brief gets a few big epics and questions, not invented detail.
DETAIL = {
    "sparse": {"epics": 6, "requirements": 2, "stories": 0,
               "words": "The requirements are brief. Propose only a few epics (3 to 6), each a name and one sentence. Add a requirement only if the text states it. "
                        "No user stories, and no code paths. List the questions whose answers would let you break it down further."},
    "moderate": {"epics": 10, "requirements": 4, "stories": 3,
                 "words": "The requirements have a fair amount of detail. Propose about 5 to 10 epics, each with a sentence, 2 to 4 requirements taken from the text, "
                          "and up to 3 user stories where a person uses it. Give code paths only where the project layout shows them."},
    "detailed": {"epics": 15, "requirements": 6, "stories": 8,
                 "words": "The requirements are detailed. Break the product down fully: up to 15 epics, each with 3 to 6 testable requirements drawn from the text "
                          "(keep the document's numbers and rules), user stories where a person uses it, and code paths where they are clear."},
}


class FeatureMapError(ValueError):
    pass


def detail_level(prd_text: str, extra_chars: int = 0) -> str:
    """"sparse", "moderate" or "detailed": how much the requirements (and any attached source document) actually say."""
    parts = prd.split(prd_text or "")
    bodies = [b for b in parts.values() if prd.is_filled(b)]
    chars = sum(len(b) for b in bodies)
    lines = [l for l in parts.get("features", "").splitlines() if l.strip() and not prd._GUIDANCE_LINE.fullmatch(l)]
    if extra_chars >= 3000 or chars >= 2500 or len(lines) >= 9:
        return "detailed"
    if chars >= 700 or len(lines) >= 4 or len(bodies) >= 4:
        return "moderate"
    return "sparse"


ROADMAP_BLOCK = """
Also judge how big the product is as a whole, and give it as "scope": atomic change, feature, small product, complex product or large product.
A small product has a few features (tic-tac-toe, a to-do list); a complex product has several major capabilities that depend on each other
(a multiplayer card game); a large product is a platform or world built from many systems over phases (an MMORPG).
For a "complex product" or "large product" ONLY, also give a roadmap: "milestones" in the order to deliver them. Each milestone is a measurable
outcome someone can demonstrate (not a list of tasks), with its acceptance criteria, the epics (by name) that deliver it and the milestones it needs first.
- Start with what everything else depends on: the foundations, the riskiest unknown, and a thin end-to-end slice that works, before breadth.
- Give requirements, stories and code paths ONLY for the epics of the first milestone. Epics of later milestones are a name, one sentence and
  what they depend on: they are planned when their turn comes, against what exists by then.
- Every epic is in exactly one milestone. Three to six milestones. The first is small enough to finish soon.
- Put only genuinely helpful product-refinement questions (not implementation details, already-stated facts, or generic meta questions like "Any success measures or non-goals?") in "open_questions". Never combine multiple unrelated decisions into one question. Each item may be {"question": "Concise single-decision question", "options": ["Choice A", "Choice B"], "default": "Choice A", "importance": "high_impact" | "preference"}.
For any other scope, give "milestones": [].
"""


def prompt(prd_text: str, existing: list[dict[str, Any]], layout: str, level: str = "moderate", source_text: str = "", technique: str = "",
           decided: list[dict[str, Any]] | None = None, code: str = "") -> str:
    done = "\n".join(f"- {e['name']} ({e.get('status')})" for e in decided or []) or "(none)"
    have = "\n".join(f"- {f['name']}: {f.get('summary') or ''} (owns {', '.join(f.get('paths') or []) or 'no paths yet'})"
                     for f in existing) or "(none yet)"
    detail = DETAIL.get(level, DETAIL["moderate"])
    chosen = (f'The person chose the technique, so use "{technique}" ({TECHNIQUES[technique]}) and name it. Its meaning:'
              if technique in TECHNIQUES else "Choose the planning technique that fits what the requirements say, and name it:")
    roadmap_text = ROADMAP_BLOCK if level != "sparse" else ""   # a thin brief gets a few big epics and questions, not a roadmap
    attached = f"\n## Attached source document (the detail behind the requirements)\n{source_text.strip()[:30000]}\n" if source_text.strip() else ""
    return f"""You are planning a product's epic-level features from its product requirements, for the person to approve or pick from.

{chosen}
- "story_map": people use the product through flows (an app, site, game, tool). Make each main thing a person does an epic, in the order they do it, with the stories under it. Put each epic in a release slice: "MVP" (the smallest thing that works end to end), "Next" or "Later".
- "wbs": the work is mostly technical or deliverable-based (an API, library, command-line tool, data pipeline, infrastructure), or the requirements are organised by component. Break it into deliverables by component, each with its requirements. Use stories only where a person interacts with it. No slices.
- "list": the requirements are too thin for either. A short list of epics only, and the questions that would let you break it down.

{detail['words']}{roadmap_text}
Match the document's own words and level of detail. Do not invent facts, users or numbers it doesn't give.

Each epic should be something that can be built and shipped on its own: small enough for one or a few jobs, large enough to matter to a user.
Size the breakdown to the product, not to a checklist: never split or pad to reach a count. An epic is a whole outcome someone can use, so do not split one outcome into its parts: for a small product (tic-tac-toe, a to-do list) one epic is a playable or usable whole, and detecting a win and detecting a draw, or a board and its turns, belong together. Split only where the pieces can be built and used apart, depend on different things, or carry different risk or uncertainty. Before you answer, merge any epics that the same job would always build together or that no one could use separately; a large product keeps as many epics as it has independently valuable capabilities.
Order matters: an epic should depend only on what it truly needs, so independent ones can be built in parallel. Two epics must not own the same code.
Do not repeat a feature that already exists; you may depend on one. Do not propose again any epic listed under "Epics already decided".

The project may already have some of this built. Judge each epic from the source tree, the project layout and the recent commits:
- "state": "built" if the code already does all of it, "partial" if some of it is there, "new" if none of it is.
- "evidence": up to 6 real file or folder paths from the source tree that show what exists. Empty for "new". Copy paths exactly; never invent one.
- Say "built" only when the tree or commits clearly show it. If you are not sure, say "partial" or "new".
- For "partial", write the summary and requirements as only what is still missing, so finished work is not done again.

Reply with ONLY this JSON, no commentary:
{{"technique": "story_map" | "wbs" | "list", "rationale": "one plain sentence on why this technique fits",
  "open_questions": [{{"question": "Concise single-decision question", "options": ["Choice A", "Choice B"], "default": "Choice A", "importance": "high_impact" | "preference"}}],
  "features": [{{"name": "...", "summary": "one sentence", "requirements": ["a testable statement"], "stories": ["As a ..., I can ..., so that ..."],
  "slice": "MVP" | "Next" | "Later" (story_map only), "paths": ["app/feature/"], "depends_on": ["name of another feature"],
  "state": "built" | "partial" | "new", "evidence": ["path/that/shows/it"],
  "serves": "which core feature or use case from the requirements"}}],
  "scope": "...", "milestones": [{{"name": "...", "outcome": "what can be demonstrated", "acceptance_criteria": ["..."], "epics": ["epic name"], "depends_on": ["milestone name"]}}]}}

## Product requirements
{prd_text.strip()[:20000]}
{attached}
## Features that already exist
{have}

## Epics already decided
{done}

## Project layout
{layout.strip()[:6000] or "(new project: nothing yet)"}

## Source tree (folders with their source files)
{code.strip()[:7000] or "(no source files yet)"}
"""


def _features_from(reply: str) -> list[Any]:
    try:
        data = prd.json_reply(reply)
    except prd.PrdError:
        data = {}
    if not isinstance(data.get("features"), list) or not data["features"]:
        raise FeatureMapError("The model didn't answer with a list of features. Try again.")
    return data["features"]


def _text(value: Any, limit: int) -> str:
    return " ".join(str(value or "").split())[:limit]


def _strings(value: Any, limit: int, each: int) -> list[str]:
    out: list[str] = []
    for item in value if isinstance(value, list) else []:
        text = _text(item, each)
        if text and text not in out:
            out.append(text)
    return out[:limit]


def clean_state(raw: Any) -> str:
    return next((s for s in STATES if str(raw or "").strip().lower() == s), "new")


def check_evidence(proposal: dict[str, Any], root: Path) -> dict[str, Any]:
    """Keep only the evidence paths that exist in the project. An epic the model called built with nothing real to show for it
    is treated as partly built, and a partly built one with none as new, with a note for the person."""
    root = Path(root).resolve()
    warnings = proposal.setdefault("warnings", [])
    for feature in proposal.get("features") or []:
        real = []
        for item in feature.get("evidence") or []:
            path = (root / item.strip().lstrip("/")).resolve()
            if path == root or root not in path.parents or not path.exists():
                continue
            real.append(path.relative_to(root).as_posix())
        feature["evidence"] = real
        state = feature.get("state") or "new"
        if state == "built" and not real:
            feature["state"] = "partial"
            warnings.append(f"\"{feature['name']}\" was called built, but none of the files named for it exist, so it is treated as partly built.")
        elif state == "partial" and not real:
            feature["state"] = "new"
        elif state == "new":
            feature["evidence"] = []
    proposal["warnings"] = list(dict.fromkeys(warnings))
    return proposal


def _parse_open_questions(raw: Any) -> tuple[list[str], list[dict[str, Any]]]:
    """Accept either plain strings or structured question dicts; drop meta filler questions."""
    from orchestrator import decisions as decision_store
    strings: list[str] = []
    structured: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in (raw if isinstance(raw, list) else []):
        if isinstance(item, dict):
            q = _text(item.get("question"), 240)
            if not q or decision_store.is_meta_question(q) or q.lower() in seen:
                continue
            seen.add(q.lower())
            opts = _strings(item.get("options") or item.get("choices"), 4, 120)
            default = _text(item.get("default") or item.get("recommended") or (opts[0] if opts else ""), 120)
            raw_imp = str(item.get("importance") or "").strip().lower().replace("-", "_").replace(" ", "_")
            imp = raw_imp if raw_imp in ("high_impact", "preference", "required") else decision_store.importance_of({"question": q, "blocking": False})
            strings.append(q)
            structured.append({"question": q, "options": opts, "recommended": default, "importance": imp})
        else:
            q = _text(item, 240)
            if not q or decision_store.is_meta_question(q) or q.lower() in seen:
                continue
            seen.add(q.lower())
            strings.append(q)
            structured.append({"question": q, "options": [], "recommended": "", "importance": decision_store.importance_of({"question": q, "blocking": False})})
        if len(strings) >= 6:
            break
    return strings, structured


def parse(reply: str, existing: list[dict[str, Any]], level: str | None = None, technique: str = "") -> dict[str, Any]:
    """A model's reply, checked (see `validate`), with the technique it chose, why, and what it still needs to know."""
    try:
        data = prd.json_reply(reply)
    except prd.PrdError:
        data = {}
    proposal = validate(_features_from(reply), existing, level)
    technique = technique if technique in TECHNIQUES else data.get("technique") if data.get("technique") in TECHNIQUES else "list"
    if technique != "story_map":  # release slices belong to a story map
        for feature in proposal["features"]:
            feature["slice"] = ""
    open_qs, structured_qs = _parse_open_questions(data.get("open_questions"))
    proposal.update({"technique": technique, "technique_name": TECHNIQUES[technique], "rationale": _text(data.get("rationale"), 300),
                     "open_questions": open_qs, "structured_questions": structured_qs, "detail": level or ""})
    proposal["roadmap"] = roadmap(proposal, data)
    return proposal


def roadmap(proposal: dict[str, Any], data: dict[str, Any]) -> dict[str, Any] | None:
    """The milestones a complex or large product is delivered in, checked, or None (no roadmap: a smaller product, or milestones
    that don't hold up). Only the first milestone's epics keep their requirements, stories and code paths; the others stay a
    headline (`headline`) however much the model wrote, so later milestones are planned when their turn comes. Each epic gets
    its `milestone`. An epic that depends on one in another milestone makes its milestone wait for that one."""
    if scope_level.normalize_scope(data.get("scope")) not in ROADMAP_SCOPES:
        return None
    features = proposal["features"]
    warnings = proposal.setdefault("warnings", [])
    by_name = {f["name"].lower(): f for f in features}
    raw = [m for m in data.get("milestones") or [] if isinstance(m, dict)][:MAX_MILESTONES]
    milestones: list[dict[str, Any]] = []
    owner: dict[str, str] = {}
    for m in raw:
        name, outcome, criteria = _text(m.get("name"), 80), _text(m.get("outcome"), 400), _strings(m.get("acceptance_criteria"), 10, 300)
        if not name or not outcome or not criteria:
            warnings.append(f"A milestone ({name or 'unnamed'}) had no outcome or acceptance criteria, so it was left out.")
            continue
        if any(x["name"].lower() == name.lower() for x in milestones):
            continue
        epics = []
        for epic in _strings(m.get("epics"), MAX_FEATURES, 80):
            f = by_name.get(epic.lower())
            if not f:
                warnings.append(f"Milestone \"{name}\" named \"{epic}\", which isn't a proposed epic; that was dropped.")
            elif f["name"] in owner:
                warnings.append(f"\"{f['name']}\" was in two milestones; it stays in \"{owner[f['name']]}\".")
            else:
                owner[f["name"]] = name
                epics.append(f["name"])
        if not epics:
            warnings.append(f"Milestone \"{name}\" has no epics, so it was left out.")
            continue
        milestones.append({"name": name, "outcome": outcome, "acceptance_criteria": criteria, "epics": epics,
                           "depends_on": _strings(m.get("depends_on"), 6, 80)})
    if len(milestones) < 2 or len(features) < MIN_ROADMAP_EPICS:
        if raw:
            warnings.append("The roadmap was left out: it needs at least two milestones that hold up and four epics.")
        return None
    names = {m["name"].lower(): m["name"] for m in milestones}
    for m in milestones:
        m["depends_on"] = [names[d.lower()] for d in m["depends_on"] if d.lower() in names and d.lower() != m["name"].lower()]
    for f in features:   # an epic that builds on one in another milestone: that milestone has to come first
        for dep in f["depends_on"]:
            a, b = owner.get(f["name"]), owner.get(by_name[dep.lower()]["name"]) if dep.lower() in by_name else None
            mine = next((m for m in milestones if m["name"] == a), None)
            if mine and b and a != b and b not in mine["depends_on"]:
                mine["depends_on"].append(b)
    graph = [{"id": m["name"], "depends_on": m["depends_on"]} for m in milestones]
    for m in milestones:
        if store.would_cycle(graph, m["name"], m["depends_on"]):
            raise FeatureMapError(f"The milestones depend on each other in a circle (through \"{m['name']}\"). Try again.")
    depth = store.layers(graph)
    position = {m["name"]: i for i, m in enumerate(milestones)}
    milestones.sort(key=lambda m: (depth[m["name"]], position[m["name"]]))
    first = milestones[0]["name"]
    for f in features:
        f["milestone"] = owner.get(f["name"], "")
        f["headline"] = f["milestone"] != first
        if f["headline"]:
            f["requirements"], f["stories"], f["paths"] = [], [], []
    left_out = [f["name"] for f in features if not f["milestone"]]
    if left_out:
        warnings.append(f"Not in any milestone, so planned later: {', '.join(left_out)}.")
    proposal["warnings"] = list(dict.fromkeys(warnings))
    return {"scope": scope_level.normalize_scope(data.get("scope")), "milestones": milestones, "first": first}


def validate(raw: list[Any], existing: list[dict[str, Any]], level: str | None = None) -> dict[str, Any]:
    """Proposed features, checked and in build order (each with a `layer`), plus warnings to show the person.
    Used on the model's reply and again on what the page sends back to accept. `level` caps how much is kept."""
    detail = DETAIL.get(level or "detailed", DETAIL["detailed"])
    existing_by_name = {f["name"].strip().lower(): f for f in existing}
    warnings: list[str] = []
    proposed: list[dict[str, Any]] = []
    for entry in raw if isinstance(raw, list) else []:
        if not isinstance(entry, dict) or not _text(entry.get("name"), 80):
            continue
        name = _text(entry.get("name"), 80)
        if name.lower() in existing_by_name:
            warnings.append(f"\"{name}\" already exists, so it isn't proposed again.")
            continue
        if any(f["name"].lower() == name.lower() for f in proposed):
            raise FeatureMapError(f"\"{name}\" is listed twice. Try again.")
        proposed.append({"name": name, "summary": _text(entry.get("summary"), 500),
                         "requirements": store.clean_requirements(entry.get("requirements"), detail["requirements"]),
                         "stories": store.clean_stories(entry.get("stories"), detail["stories"]),
                         "slice": store.clean_slice(entry.get("slice")), "state": clean_state(entry.get("state")),
                         "evidence": _strings(entry.get("evidence"), MAX_EVIDENCE, 200),
                         "paths": _strings(entry.get("paths"), 12, 200), "serves": _text(entry.get("serves"), 300),
                         "depends_on": _strings(entry.get("depends_on"), 10, 80)})
        if len(proposed) == min(MAX_FEATURES, detail["epics"]):
            break
    if not proposed:
        raise FeatureMapError("Every proposed feature already exists.")
    # Everything below works on one graph keyed by name: existing features plus proposed ones.
    names = {f["name"].lower(): f["name"] for f in existing} | {f["name"].lower(): f["name"] for f in proposed}
    for feature in proposed:
        kept = []
        for dep in feature["depends_on"]:
            if dep.lower() in names and dep.lower() != feature["name"].lower():
                kept.append(names[dep.lower()])
            else:
                warnings.append(f"\"{feature['name']}\" depended on \"{dep}\", which isn't a feature; that was dropped.")
        feature["depends_on"] = list(dict.fromkeys(kept))
    by_id = {f["id"]: f["name"] for f in existing}
    graph = [{"id": f["name"], "name": f["name"], "paths": f.get("paths") or [],
              "depends_on": [by_id.get(d, d) for d in f.get("depends_on") or []]} for f in existing]
    graph += [{"id": f["name"], "name": f["name"], "paths": f["paths"], "depends_on": f["depends_on"]} for f in proposed]
    for feature in proposed:
        if store.would_cycle(graph, feature["name"], feature["depends_on"]):
            raise FeatureMapError(f"The proposed features depend on each other in a circle (through \"{feature['name']}\"). Try again.")
    depth = store.layers(graph)
    for feature in proposed:
        feature["layer"] = depth[feature["name"]]
    proposed_names = {f["name"] for f in proposed}
    for overlap in store.overlaps(graph, []):
        if proposed_names & set(overlap["features"]):  # clashes only among existing features aren't this draft's business
            warnings.append(f"{' and '.join(overlap['names'])} would overlap: {'; '.join(overlap['reasons'])}.")
    position = {f["name"]: i for i, f in enumerate(proposed)}
    proposed.sort(key=lambda f: (f["layer"], position[f["name"]]))
    return {"features": proposed, "warnings": list(dict.fromkeys(warnings))}


def accept(runtime: Path, proposed: list[dict[str, Any]], chosen: list[str]) -> list[dict[str, Any]]:
    """Create the chosen features, dependencies first. Refuses if one depends on a proposed feature not chosen."""
    chosen_keys = {c.strip().lower() for c in chosen}
    picked = [f for f in proposed if f["name"].lower() in chosen_keys]
    proposed_keys = {f["name"].lower() for f in proposed}
    for feature in picked:
        missing = [d for d in feature["depends_on"] if d.lower() in proposed_keys and d.lower() not in chosen_keys]
        if missing:
            raise FeatureMapError(f"\"{feature['name']}\" builds on {', '.join(missing)}; choose that too, or leave both out.")
    created: list[dict[str, Any]] = []
    for feature in sorted(picked, key=lambda f: f["layer"]):
        ids = {f["name"].lower(): f["id"] for f in store.load(runtime)}
        created.append(store.create(runtime, feature["name"], feature["summary"], feature["paths"],
                                    [ids[d.lower()] for d in feature["depends_on"] if d.lower() in ids], feature["serves"],
                                    stories=feature["stories"], requirements=feature.get("requirements"), slice=feature.get("slice", "")))
    return created
