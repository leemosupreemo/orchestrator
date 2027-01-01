"""Canonical intermediate specification: the Living Feature Spec.

Every incoming request—from a one-line prompt to a full PRD with designs and
acceptance criteria—is normalized into the same structure with provenance
(`explicit`, `code_derived`, `inferred`), deterministic conflict detection
against the product's non-goals and approved architecture, evidence path
verification (flagging stale/renamed file paths), and rolling-wave story
decomposition (`ready_story` for Pass B task planning, `deferred` for backlog).
"""
from __future__ import annotations

from datetime import datetime
import json
import copy
import re
from pathlib import Path, PurePosixPath
from typing import Any

from orchestrator import analytics, plan_notes, prd, private_files, repo_paths, required_resources, reuse_brief

PROVENANCE_VALUES = ("explicit", "code_derived", "inferred")
DEPTH_LEVELS = ("sparse", "partial", "detailed")
JOB_KINDS = ("feature", "bug", "design", "coverage", "quick")
EVIDENCE_KINDS = ("code", "prd", "architecture", "attachment", "test")
SLICES = ("MVP", "Next", "Later")

_PROVENANCE_PREFIX = re.compile(r"^\s*\[(explicit|code_derived|code-derived|inferred)\]\s*(.*)$", re.IGNORECASE)
_PATH_TOKEN = re.compile(r"(?:^|[\s`'\"(])([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+\.[A-Za-z0-9]{1,8})(?:$|[\s`'\"),.:;])")
_STOP_WORDS = {
    "no", "not", "never", "avoid", "without", "dont", "don't", "do", "must", "should", "will", "wont", "won't",
    "this", "that", "with", "from", "into", "only", "for", "the", "and", "or", "any", "all", "app", "project",
    "feature", "features", "support", "build", "add", "create", "make", "use", "using", "library", "system",
}


def _clean_text(value: Any, limit: int = 600) -> str:
    return " ".join(str(value or "").split()).strip()[:limit]


def _normalize_provenance(raw: Any, default: str = "inferred") -> str:
    val = str(raw or "").strip().lower().replace("-", "_")
    return val if val in PROVENANCE_VALUES else default


def normalize_item(
    raw: Any,
    default_provenance: str = "inferred",
    default_source: str = "agent_inference",
) -> dict[str, str] | None:
    """Turn a string or dict requirement/constraint/assumption into a provenance-tagged record."""
    if isinstance(raw, dict):
        text = _clean_text(raw.get("text") or raw.get("requirement") or raw.get("statement") or raw.get("title"))
        if not text:
            return None
        prov = _normalize_provenance(raw.get("provenance"), default_provenance)
        source = _clean_text(raw.get("source"), 200) or default_source
        out: dict[str, str] = {"text": text, "provenance": prov, "source": source}
        reason = _clean_text(raw.get("reason") or raw.get("rationale"), 300)
        if reason:
            out["reason"] = reason
        if summary := _clean_text(raw.get("summary"), 300):
            out["summary"] = summary
        if REQUIREMENT_ID.match(str(raw.get("requirement_id") or "")):  # the requirement an acceptance criterion belongs to
            out["requirement_id"] = str(raw["requirement_id"])
        if REQUIREMENT_ID.match(str(raw.get("id") or "")):
            out["id"] = str(raw["id"])
        return out

    text = _clean_text(raw)
    if not text:
        return None
    match = _PROVENANCE_PREFIX.match(text)
    if match:
        prov = _normalize_provenance(match.group(1), default_provenance)
        text = _clean_text(match.group(2))
        if not text:
            return None
        source = "user_prompt" if prov == "explicit" else "repository" if prov == "code_derived" else default_source
        return {"text": text, "provenance": prov, "source": source}
    return {"text": text, "provenance": default_provenance, "source": default_source}


_DEDUP_STOPWORDS = frozenset({
    "a", "an", "the", "and", "or", "of", "to", "in", "on", "for", "with", "by", "at",
    "from", "as", "is", "are", "be", "will", "should", "this", "that", "it", "its",
    "their", "our", "use", "using", "used", "uses", "stack",
})

_NEGATION_TOKENS = frozenset({
    "no", "not", "never", "without", "except", "dont", "doesnt", "cannot", "cant",
    "wont", "avoid", "forbidden", "disallow", "disallowed", "exclude", "excluded",
})


def _item_words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", str(text or "").lower().replace("'", ""))


def _item_tokens(text: str) -> frozenset[str]:
    words = _item_words(text)
    filtered = {w for w in words if len(w) > 1 and w not in _DEDUP_STOPWORDS}
    return frozenset(filtered or words)


def _has_negation(text: str) -> bool:
    return bool(set(_item_words(text)) & _NEGATION_TOKENS)


def _is_near_duplicate(text_a: str, tokens_a: frozenset[str], text_b: str, tokens_b: frozenset[str]) -> bool:
    """Conservative equivalence check for nonbinding commentary (never collapses negations, quantities, or extra qualifiers)."""
    if not tokens_a or not tokens_b:
        return False
    if _has_negation(text_a) != _has_negation(text_b):
        return False
    # Require identical content tokens (preserving numbers, platforms, qualifiers, and negations)
    # OR exact equality after removing only pure articles/filler when lengths differ minimally.
    return tokens_a == tokens_b


def _normalize_items(
    raw_list: Any,
    *,
    default_provenance: str = "inferred",
    default_source: str = "agent_inference",
    limit: int = 20,
    fuzzy_dedup: bool = False,
) -> list[dict[str, str]]:
    items = raw_list if isinstance(raw_list, list) else [raw_list] if isinstance(raw_list, (str, dict)) else []
    out: list[dict[str, str]] = []
    seen_exact: set[str] = set()
    seen_tokens: list[tuple[str, frozenset[str]]] = []
    for entry in items:
        norm = normalize_item(entry, default_provenance=default_provenance, default_source=default_source)
        if not norm:
            continue
        key = " ".join(norm["text"].lower().split())
        if key in seen_exact:
            continue
        if fuzzy_dedup:
            toks = _item_tokens(norm["text"])
            dup_idx = next((i for i, (pt, tok) in enumerate(seen_tokens) if _is_near_duplicate(pt, tok, norm["text"], toks)), None)
            if dup_idx is not None:
                cur = out[dup_idx]
                prefer_new = (
                    (norm.get("provenance") == "explicit" and cur.get("provenance") != "explicit")
                    or (norm.get("provenance") == cur.get("provenance") and len(norm["text"]) > len(cur["text"]))
                )
                if prefer_new:
                    out[dup_idx] = norm
                    seen_tokens[dup_idx] = (norm["text"], toks)
                    seen_exact.add(key)
                continue
            seen_tokens.append((norm["text"], toks))
        seen_exact.add(key)
        out.append(norm)
        if len(out) >= limit:
            break
    return out


def assess_input_depth(
    raw_input: str,
    prd_text: str = "",
    attachments: list[Any] | None = None,
) -> dict[str, Any]:
    """Evaluate how well the input resolves key product and technical decisions.

    Rather than measuring document length alone, checks decision resolution across:
    1. explicit acceptance criteria / testable outcomes
    2. technical anchoring (files, symbols, routes, or code examples)
    3. constraints or non-goals (in prompt or PRD)
    4. design/reference attachments or UI flow specifics
    """
    text = (raw_input or "").strip()
    lower = text.lower()
    att = attachments or []

    has_ac = bool(
        re.search(r"\b(acceptance criteria|done when|expected behavior|expected result|given\b.*\bthen|must\s+\w+|should\s+\w+)", lower)
        or "->" in text
        or "→" in text
        or len([line for line in text.splitlines() if re.match(r"^\s*(?:[-*•]|\d+[.)])\s+\S+", line)]) >= 3
    )
    has_tech = bool(
        _PATH_TOKEN.search(text)
        or "```" in text
        or re.search(r"\b(function|class|method|endpoint|route|schema|table|view|controller|service)\b", lower)
    )
    prd_parts = prd.split(prd_text) if prd_text else {}
    has_constraints = bool(
        re.search(r"\b(constraint|non-goal|out of scope|do not|don't|must not|leave out|exclude)\b", lower)
        or prd.is_filled(prd_parts.get("not", ""))
    )
    has_designs = bool(
        att
        or re.search(r"\b(figma\.com|\.fig\b|mockup|wireframe|sketch|screenshot|### reference files)\b", lower)
    )

    dimensions = {
        "acceptance_criteria": has_ac,
        "technical_anchoring": has_tech,
        "constraints_or_non_goals": has_constraints,
        "designs_or_examples": has_designs,
    }
    resolved_count = sum(1 for v in dimensions.values() if v)
    if resolved_count >= 3 or (has_ac and has_tech and len(text) >= 400):
        depth = "detailed"
    elif resolved_count >= 1 or len(text) >= 220:
        depth = "partial"
    else:
        depth = "sparse"

    return {
        "depth": depth,
        "resolved_count": resolved_count,
        "dimensions": dimensions,
    }


def _meaningful_phrases(line: str) -> list[str]:
    """Extract forbidden feature phrases from a 'Not this' line (e.g. 'No network play: library only' -> 'network play')."""
    cleaned = re.sub(r"^[-*•\d.)\s]+", "", line.strip())
    head = re.split(r"[:;—–(]", cleaned, maxsplit=1)[0].strip()
    phrases: list[str] = []
    for candidate in (head, cleaned):
        m = re.match(r"^(?:no|not|never|avoid|without|don'?t\s+(?:add|build|include|use|support)|do\s+not\s+(?:add|build|include|use|support))\s+(.+)$",
                     candidate.strip(), flags=re.IGNORECASE)
        target = (m.group(1) if m else candidate).strip(" .!?,")
        words = [w.lower() for w in re.findall(r"[A-Za-z0-9]+", target) if w.lower() not in _STOP_WORDS and len(w) >= 3]
        if words:
            phrases.append(" ".join(words[:4]))
    return list(dict.fromkeys(phrases))


def _request_affirmatively_asks_for(text: str, phrase: str) -> bool:
    """True when `text` asks for `phrase` without negating it ('no <phrase>', 'without <phrase>')."""
    words = phrase.split()
    if not words:
        return False
    pattern = r"\b" + r"[\s_-]+".join(re.escape(w) for w in words) + r"\b"
    for match in re.finditer(pattern, text, flags=re.IGNORECASE):
        start = max(0, match.start() - 35)
        prefix = text[start:match.start()].lower()
        if re.search(r"\b(no|not|never|without|avoid|exclude|excluding|don't|do not|leave out|stay out of)\s+$", prefix):
            continue
        return True
    return False


def _strip_injected_context(raw_input: str) -> str:
    """Keep only the user's request/attachments, stripping any appended Product context block."""
    text = raw_input or ""
    if "## Product context (source of truth" in text:
        text = text.split("## Product context (source of truth", 1)[0]
    return text.strip()


def detect_conflicts(
    raw_input: str,
    prd_text: str = "",
    arch_record: dict[str, Any] | None = None,
    explicit_items: list[dict[str, str]] | None = None,
) -> list[dict[str, str]]:
    """Detect contradictions between the user request, attached specs/designs, PRD non-goals, and approved architecture."""
    user_text = _strip_injected_context(raw_input)
    extra_texts = [item["text"] for item in (explicit_items or []) if isinstance(item, dict) and item.get("text")]
    combined_request = "\n".join([user_text, *extra_texts]).strip()
    if not combined_request:
        return []

    conflicts: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def add_conflict(req_a: str, src_a: str, req_b: str, src_b: str, desc: str) -> None:
        key = (req_a.lower()[:120], req_b.lower()[:120])
        if key not in seen:
            seen.add(key)
            conflicts.append({
                "requirement_a": _clean_text(req_a, 300),
                "source_a": _clean_text(src_a, 120),
                "requirement_b": _clean_text(req_b, 300),
                "source_b": _clean_text(src_b, 120),
                "description": _clean_text(desc, 400),
            })

    # 1. Check against PRD "Not this" (non-goals)
    if prd_text:
        parts = prd.split(prd_text)
        not_this = parts.get("not", "")
        if prd.is_filled(not_this):
            for raw_line in not_this.splitlines():
                line = raw_line.strip()
                if not line or prd._GUIDANCE_LINE.fullmatch(line) or line.upper().startswith("TBD:"):
                    continue
                for phrase in _meaningful_phrases(line):
                    if _request_affirmatively_asks_for(combined_request, phrase):
                        add_conflict(
                            req_a=user_text.splitlines()[0] if user_text else phrase,
                            src_a="user_request",
                            req_b=line.lstrip("-*• ").strip(),
                            src_b="prd.md#Not this",
                            desc=f"The request asks for '{phrase}', which conflicts with the PRD non-goal: '{line.lstrip('-*• ').strip()}'.",
                        )
                        break

    # 2. Check against Approved Architecture (if status == "approved")
    if isinstance(arch_record, dict) and arch_record.get("status") == "approved":
        stack = arch_record.get("stack") if isinstance(arch_record.get("stack"), dict) else {}
        primary_lang = str(stack.get("primary_language") or arch_record.get("primary_language") or "").strip()
        if primary_lang:
            rival_langs = {"swift": ("kotlin", "flutter", "react native"), "python": ("rust", "golang"), "typescript": ("swiftui",)}
            for rival in rival_langs.get(primary_lang.lower(), ()):
                if re.search(rf"\b(?:rewrite|build|implement)\s+(?:in|with|using)\s+{re.escape(rival)}\b", combined_request, re.IGNORECASE):
                    add_conflict(
                        req_a=user_text.splitlines()[0] if user_text else f"Use {rival}",
                        src_a="user_request",
                        req_b=f"Approved primary language is {primary_lang}",
                        src_b="docs/architecture.json",
                        desc=f"The request specifies {rival}, which conflicts with the approved architecture ({primary_lang}).",
                    )

    # 3. Check internal contradictions between explicit sections in the request (e.g. Acceptance Criteria vs Design/Constraints)
    lines = [l.strip() for l in user_text.splitlines() if l.strip()]
    negated_targets: list[tuple[str, str]] = []
    for line in lines:
        m = re.search(r"\b(?:must not|do not|don't|never|no)\s+((?:allow|expose|include|show|use|require|support)?\s*[A-Za-z0-9_-]+(?:\s+[A-Za-z0-9_-]+){0,3})",
                      line, flags=re.IGNORECASE)
        if m:
            for phrase in _meaningful_phrases("No " + m.group(1)):
                if len(phrase) >= 4:
                    negated_targets.append((phrase, line))
    for phrase, neg_line in negated_targets:
        for line in lines:
            if line == neg_line:
                continue
            if _request_affirmatively_asks_for(line, phrase):
                add_conflict(
                    req_a=line,
                    src_a="user_request",
                    req_b=neg_line,
                    src_b="user_request#constraint",
                    desc=f"Conflicting explicit requirements in request: '{line}' vs '{neg_line}'.",
                )

    return conflicts


def _extract_referenced_paths(text: str) -> list[str]:
    found: list[str] = []
    for match in _PATH_TOKEN.finditer(text or ""):
        candidate = repo_paths.clean(match.group(1))
        if candidate and not candidate.startswith(("http://", "https://", ".orchestrator/")) and candidate not in found:
            found.append(candidate)
    return found


def _find_replacement_candidates(missing_path: str, root: Path, defs: list[tuple[str, int, str]]) -> list[str]:
    stem = PurePosixPath(missing_path).stem.lower()
    suffix = PurePosixPath(missing_path).suffix.lower()
    tokens = reuse_brief.tokens(stem)
    candidates: list[str] = []

    # 1. Look for moved/renamed files in the repo with matching stem or tokens
    try:
        for p in root.rglob(f"*{suffix}" if suffix else "*"):
            if not p.is_file():
                continue
            rel = p.relative_to(root).as_posix()
            if rel.startswith((".git/", ".orchestrator/", "node_modules/", ".build/", "build/", "dist/")):
                continue
            p_stem = p.stem.lower()
            if p_stem == stem or (tokens and (tokens & reuse_brief.tokens(p_stem))):
                if rel not in candidates:
                    candidates.append(rel)
                    if len(candidates) >= 4:
                        break
    except OSError:
        pass

    # 2. Check symbol definitions via reuse_brief
    if len(candidates) < 4 and defs:
        ranked = reuse_brief.rank(defs, stem)
        for entry in ranked:
            path = str(entry.get("path") or "")
            if path and path not in candidates:
                candidates.append(path)
            if len(candidates) >= 4:
                break
    return candidates


def _observed_files(observations: list[Any] | None, root: Path) -> set[str]:
    """Repository-relative files a tool event actually touched. One authoritative reading of "observed" for the spec's
    evidence and for grounding: an entry counts only when the handoff recorded it as a tool event whose success the provider's
    stream confirmed (`tool_observed`, `result: succeeded`). A command that was merely started or failed, a model's list of
    files it says it looked at, and a plan that names a file never count."""
    prefix = str(root).rstrip("/") + "/"
    found: set[str] = set()
    for ev in observations or []:
        if not isinstance(ev, dict) or ev.get("source") != "tool_observed" or ev.get("result") != "succeeded":
            continue
        for f in ev.get("files") or []:
            path = str(f).strip()
            if path.startswith(prefix):
                path = path[len(prefix):]
            path = repo_paths.clean(path)
            if path:
                found.add(path)
    return found


def verify_evidence_paths(
    spec: dict[str, Any],
    root: Path | None,
    *,
    tool_evidence: list[Any] | None = None,
) -> dict[str, Any]:
    """Verify file paths referenced in the spec/input against the actual repository tree.

    Flags outdated/renamed/deleted paths in `spec["stale_references"]` with candidate
    replacements from the repository so planners and builders do not target nonexistent paths.
    """
    if root is None or not Path(root).is_dir():
        return spec
    root = Path(root).resolve()
    defs: list[tuple[str, int, str]] | None = None

    def get_defs() -> list[tuple[str, int, str]]:
        nonlocal defs
        if defs is None:
            defs = reuse_brief.index(root)
        return defs

    verified_evidence: list[dict[str, Any]] = []
    stale: list[dict[str, Any]] = list(spec.get("stale_references") or [])
    stale_paths = {s.get("path") for s in stale if isinstance(s, dict)}

    for item in spec.get("evidence") or []:
        if isinstance(item, str):
            item = {"path": item, "kind": "code", "note": ""}
        if not isinstance(item, dict) or not item.get("path"):
            continue
        raw_path = str(item["path"]).strip().lstrip("/")
        if raw_path.startswith(("http://", "https://")):
            verified_evidence.append({**item, "exists": True})
            continue
        try:
            resolved = (root / raw_path).resolve()
            exists = (resolved == root or root in resolved.parents) and resolved.exists()
        except OSError:
            exists = False
        if exists:
            rel = resolved.relative_to(root).as_posix()
            observed_paths = _observed_files(tool_evidence, root)
            # Only a tool observation of this path counts. The item's own `kind`, `inspected` flag and note are the model's
            # words, and a file that exists is only a candidate until something has been seen of it.
            ev_inspected = rel in observed_paths
            verified_evidence.append({
                "path": rel,
                "kind": item.get("kind") if item.get("kind") in EVIDENCE_KINDS else "code",
                "note": _clean_text(item.get("note"), 240),
                "exists": True,
                "status": "observed_fact" if ev_inspected else "discovered_candidate",
                "inspected": ev_inspected,
                **({"replaces_stale": item["replaces_stale"]} if item.get("replaces_stale") else {}),
            })
        elif raw_path not in stale_paths:
            stale_paths.add(raw_path)
            replacements = _find_replacement_candidates(raw_path, root, get_defs())
            stale.append({
                "path": raw_path,
                "reason": "Referenced path does not exist in the repository (outdated or renamed).",
                "replacements": replacements,
                "inspected": False,
            })
            for rep in replacements[:2]:
                if not any(e.get("path") == rep for e in verified_evidence):
                    verified_evidence.append({
                        "path": rep,
                        "kind": "code",
                        "note": f"Candidate replacement in repository for stale reference '{raw_path}' — inspect behavior before relying on it",
                        "exists": True,
                        "status": "discovered_candidate",
                        "inspected": False,
                        "replaces_stale": raw_path,
                    })
            if replacements:
                spec.setdefault("assumptions", []).append({
                    "text": f"Candidate replacement `{replacements[0]}` found for missing `{raw_path}`; inspect its implementation before assuming equivalent behavior.",
                    "provenance": "inferred",
                    "status": "unverified_candidate",
                    "source": replacements[0],
                    "reason": "Referenced path does not exist in the repository; file match alone does not prove equivalent behavior.",
                })

    spec["evidence"] = verified_evidence
    spec["stale_references"] = stale
    return spec


def _normalize_decisions(raw_decisions: Any) -> list[dict[str, Any]]:
    from orchestrator import decisions as decision_store
    out: list[dict[str, Any]] = []
    for idx, entry in enumerate(raw_decisions if isinstance(raw_decisions, list) else [], start=1):
        if not isinstance(entry, dict):
            continue
        question = _clean_text(entry.get("question") or entry.get("decision"), 300)
        if not question or decision_store.is_meta_question(question):
            continue
        confidence = str(entry.get("confidence") or "low").strip().lower()
        if confidence not in ("high", "low"):
            confidence = "low"
        impact = str(entry.get("impact") or "low").strip().lower()
        if impact not in ("high", "low"):
            impact = "low"
        reversibility = str(entry.get("reversibility") or "easy").strip().lower()
        if reversibility not in ("easy", "costly"):
            reversibility = "easy"
        resolvable_by = str(entry.get("resolvable_by") or "default_assumption").strip().lower()
        if resolvable_by not in ("default_assumption", "repo_inspection", "human_decision", "conflict_resolution"):
            resolvable_by = "human_decision" if impact == "high" and confidence == "low" else "default_assumption"
        raw_imp = str(entry.get("importance") or "").strip().lower().replace("-", "_").replace(" ", "_")
        importance = raw_imp if raw_imp in ("required", "high_impact", "preference") else ""
        options = list(dict.fromkeys(_clean_text(o, 120) for o in (entry.get("options") or entry.get("choices") or []) if _clean_text(o, 120)))[:4]
        affected_tasks = list(dict.fromkeys(_clean_text(t, 120) for t in (entry.get("affected_tasks") or []) if _clean_text(t, 120)))[:8]
        evidence = [_clean_text(e, 200) for e in (entry.get("evidence") or []) if _clean_text(e, 200)][:6]
        record: dict[str, Any] = {
            "id": _clean_text(entry.get("id") or f"dec-{idx}", 40),
            "question": question,
            "proposed_default": _clean_text(entry.get("proposed_default") or entry.get("default"), 300),
            "confidence": confidence,
            "impact": impact,
            "reversibility": reversibility,
            "resolvable_by": resolvable_by,
            "evidence": evidence,
        }
        if importance:
            record["importance"] = importance
        if options:
            record["options"] = options
        if affected_tasks:
            record["affected_tasks"] = affected_tasks
        out.append(record)
    return out[:12]


def _normalize_stories(raw_stories: Any, default_title: str, default_summary: str, default_ac: list[str]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for idx, entry in enumerate(raw_stories if isinstance(raw_stories, list) else [], start=1):
        if isinstance(entry, str) and entry.strip():
            entry = {"id": f"story-{idx}", "title": entry.strip(), "summary": entry.strip()}
        if not isinstance(entry, dict):
            continue
        title = _clean_text(entry.get("title") or entry.get("name"), 160)
        if not title:
            continue
        slice_val = next((s for s in SLICES if str(entry.get("slice") or "").strip().lower() == s.lower()), "MVP" if idx == 1 else "Next")
        ac = [_clean_text(a, 300) for a in (entry.get("acceptance_criteria") or []) if _clean_text(a, 300)]
        deps = [_clean_text(d, 80) for d in (entry.get("depends_on") or []) if _clean_text(d, 80)]
        covers = [str(c) for c in (entry.get("covers") or []) if REQUIREMENT_ID.match(str(c))] \
            if isinstance(entry.get("covers"), list) else []
        out.append({
            "id": _clean_text(entry.get("id") or f"story-{idx}", 40),
            "title": title,
            "summary": _clean_text(entry.get("summary") or entry.get("description") or title, 400),
            "slice": slice_val,
            "acceptance_criteria": ac or (default_ac if idx == 1 else []),
            "depends_on": deps,
            "covers": covers,
        })
    if not out and (default_title or default_summary):
        out.append({
            "id": "story-1",
            "title": _clean_text(default_title or default_summary.splitlines()[0], 160),
            "summary": _clean_text(default_summary or default_title, 400),
            "slice": "MVP",
            "acceptance_criteria": list(default_ac),
            "depends_on": [],
            "covers": [],
        })
    return out[:15]


REQUIREMENT_ID = re.compile(r"^R-(\d{1,3})$")


def assign_requirement_ids(items: list[dict[str, Any]], previous: dict[str, Any] | None = None) -> dict[str, str]:
    """Give every functional requirement a stable id (R-1, R-2...), in place, in three passes: a requirement already in
    the previous spec (same text) keeps its id across a replan; then one the planner numbered keeps that number when no
    other requirement has it; the rest get the next free numbers. Returns {the planner's id: the final id} for ids that
    changed, so the stories that named them can be remapped."""
    prior = {str(r.get("text") or "").strip().lower(): str(r["id"])
             for r in (previous or {}).get("functional_requirements") or []
             if isinstance(r, dict) and REQUIREMENT_ID.match(str(r.get("id") or ""))}
    own = [item.get("id") if REQUIREMENT_ID.match(str(item.get("id") or "")) else None for item in items]
    final: list[str | None] = [None] * len(items)
    taken: set[str] = set()
    for i, item in enumerate(items):
        keep = prior.get(str(item.get("text") or "").strip().lower())
        if keep and keep not in taken:
            final[i] = keep
            taken.add(keep)
    reserved = taken | set(prior.values())  # a dropped requirement's id isn't reused for something else
    for i in range(len(items)):
        if final[i] is None and own[i] and own[i] not in reserved:
            final[i] = own[i]
            reserved.add(own[i])
    for i in range(len(items)):
        if final[i] is None:
            final[i] = f"R-{1 + max([int(REQUIREMENT_ID.match(x).group(1)) for x in reserved] or [0])}"
            reserved.add(final[i])
    renamed = {own[i]: final[i] for i in range(len(items)) if own[i] and own[i] != final[i]}
    for item, rid in zip(items, final):
        item["id"] = rid
    return renamed


def assign_story_owners(stories: list[dict[str, Any]], requirements: list[dict[str, Any]], renamed: dict[str, str]) -> None:
    """Which requirements each story owns (`covers`), in place: the planner's ids, remapped and checked; with one story,
    all of them; otherwise, for a story the planner gave none, the requirements its text matches (as parallel_mece
    matches sibling jobs)."""
    known = [str(r["id"]) for r in requirements if r.get("id")]
    for story in stories:
        story["covers"] = [c for c in dict.fromkeys(renamed.get(c, c) for c in story.get("covers") or []) if c in known]
    if len(stories) == 1:
        stories[0]["covers"] = list(known)
        return
    from orchestrator.parallel_mece import _requirement_matches_items
    for story in stories:
        if story["covers"]:
            continue
        text = [story.get("title") or "", story.get("summary") or "", *(story.get("acceptance_criteria") or [])]
        story["covers"] = [str(r["id"]) for r in requirements if r.get("id") and _requirement_matches_items(str(r.get("text") or ""), text)]


def _derive_event_slug(text: str, suffix: str = "completed") -> str:
    cleaned = re.sub(r"^\[[^\]]+\]\s*", "", str(text or "").strip())
    words = [w.lower() for w in re.findall(r"[A-Za-z0-9]+", cleaned) if w.lower() not in _STOP_WORDS and len(w) >= 2]
    stem = "_".join(words[:4]) if words else "feature_action"
    if not stem[0].isalpha():
        stem = f"feature_{stem}"
    candidate = f"{stem}_{suffix}" if suffix and not stem.endswith(f"_{suffix}") else stem
    candidate = re.sub(r"_+", "_", candidate).strip("_")[:58]
    if len(candidate) < 2:
        candidate = f"feature_{suffix or 'completed'}"
    return candidate


def _normalize_success_criteria(
    data: dict[str, Any],
    *,
    user_text: str,
    prd_text: str,
    expected_outcome: str,
    intent: str,
    ac_items: list[dict[str, str]],
    feature_record: dict[str, Any] | None = None,
) -> list[dict[str, str]]:
    """Ensure every feature has success criteria (explicit or implied based on context and info provided)."""
    has_explicit_heading = bool(re.search(r"\b(success criteria|success measures|kpi|goal|target|metric)\b", user_text, re.IGNORECASE))
    items = _normalize_items(
        data.get("success_criteria") or data.get("success_measures"),
        default_provenance="explicit" if has_explicit_heading else "inferred",
        default_source="user_prompt" if has_explicit_heading else "context_inference",
    )

    # Include PRD 'Success measures' if filled
    if prd_text:
        success_sec = prd.split(prd_text).get("success", "")
        if prd.is_filled(success_sec):
            prd_sc = [
                {"text": l.strip().lstrip("-*• ").strip(), "provenance": "explicit", "source": "prd.md#Success measures"}
                for l in success_sec.splitlines()
                if l.strip() and not prd._GUIDANCE_LINE.fullmatch(l.strip()) and not l.strip().upper().startswith("TBD:")
            ]
            for sc in _normalize_items(prd_sc, default_provenance="explicit", default_source="prd.md#Success measures"):
                if sc["text"].lower() not in {x["text"].lower() for x in items}:
                    items.append(sc)

    # Include feature-defined KPIs as code/feature-derived success criteria
    if isinstance(feature_record, dict):
        for k in feature_record.get("kpis") or []:
            if isinstance(k, dict) and k.get("name") and k.get("event"):
                goal = "" if k.get("target") is None else f" ({'at least' if k.get('direction', 'up') == 'up' else 'at most'} {k['target']:g}{(' ' + k['unit']) if k.get('unit') else ''})"
                sc_text = f"{k['name']} tracked via `{k['event']}`{goal}"
                if sc_text.lower() not in {x["text"].lower() for x in items}:
                    items.append({"text": sc_text, "provenance": "code_derived", "source": f"feature:{feature_record.get('id', 'kpis')}"})

    # If still empty, infer implied success criteria from expected_outcome, intent, or acceptance_criteria
    if not items:
        implied_text = expected_outcome or intent or (ac_items[0]["text"] if ac_items else "Users can complete the feature flow end to end without errors")
        items.append({
            "text": implied_text,
            "provenance": "inferred",
            "source": "context_inference",
        })
        if ac_items and ac_items[0]["text"].lower() != implied_text.lower():
            items.append({
                "text": ac_items[0]["text"],
                "provenance": ac_items[0].get("provenance", "inferred"),
                "source": ac_items[0].get("source", "context_inference"),
            })
    return items[:10]


def _normalize_kpi_metrics(
    data: dict[str, Any],
    *,
    title: str,
    intent: str,
    success_criteria: list[dict[str, str]],
    runtime_root: Path | None = None,
    feature_record: dict[str, Any] | None = None,
    kpi_policy: dict[str, Any] | None = None,
    consume_recommendation: bool = True,
) -> dict[str, Any]:
    """Tie feature success criteria to a primary KPI and guardrail / counter-KPI metrics when analytics is connected.

    If no analytics app is connected (and the feature has no pre-configured KPIs), recommends once that
    KPI/analytics should be set up in Setup / Analytics, and then ignores KPIs until analytics is connected.
    """
    policy = kpi_policy if isinstance(kpi_policy, dict) else analytics.resolve_kpi_setup_policy(runtime_root, consume=consume_recommendation)
    feature_kpis = [k for k in ((feature_record or {}).get("kpis") or []) if isinstance(k, dict) and k.get("name") and k.get("event")]
    is_active = bool(policy.get("analytics_connected") or feature_kpis)

    if not is_active:
        if policy.get("mode") == "recommend_once":
            return {
                "status": "recommend_setup_once",
                "analytics_connected": False,
                "connected_apps": [],
                "primary_kpi": None,
                "guardrail_kpis": [],
                "recommendation": policy.get("recommendation", ""),
            }
        return {
            "status": "ignored_until_connected",
            "analytics_connected": False,
            "connected_apps": [],
            "primary_kpi": None,
            "guardrail_kpis": [],
            "recommendation": "",
        }

    connected_apps = list(policy.get("connected_apps") or ([] if not policy.get("provider_name") else [policy["provider_name"]]))
    primary_app = policy.get("provider_name") or (connected_apps[0] if connected_apps else "Connected Analytics")
    guardrail_app = connected_apps[-1] if connected_apps else primary_app
    raw_km = data.get("kpi_metrics") if isinstance(data.get("kpi_metrics"), dict) else {}
    tied_sc = success_criteria[0]["text"] if success_criteria else (intent or title)
    short_title = re.sub(r"^\[[^\]]+\]\s*", "", title).strip()[:45] or "Feature"

    # 1. Primary KPI
    primary_kpi: dict[str, Any] | None = None
    primary_feature_kpis = [k for k in feature_kpis if k.get("role") not in ("guardrail", "counter")]
    if primary_feature_kpis:
        fk = primary_feature_kpis[0]
        primary_kpi = {
            "name": fk["name"],
            "event": fk["event"],
            "direction": fk.get("direction", "up"),
            "target": fk.get("target"),
            "unit": fk.get("unit", ""),
            "role": "primary",
            "provenance": "code_derived",
            "tied_to_success_criterion": tied_sc,
            "analytics_app": primary_app,
        }
    elif isinstance(raw_km.get("primary_kpi"), dict) and raw_km["primary_kpi"].get("name"):
        pk = raw_km["primary_kpi"]
        ev_raw = str(pk.get("event") or "").strip().lower()
        ev = ev_raw if analytics.EVENT_RE.match(ev_raw) else _derive_event_slug(pk.get("name") or short_title, "completed")
        primary_kpi = {
            "name": _clean_text(pk.get("name"), 78),
            "event": ev,
            "direction": pk.get("direction") if pk.get("direction") in ("up", "down") else "up",
            "target": pk.get("target") if isinstance(pk.get("target"), (int, float)) else None,
            "unit": _clean_text(pk.get("unit"), 20),
            "role": "primary",
            "provenance": _normalize_provenance(pk.get("provenance"), "inferred"),
            "tied_to_success_criterion": tied_sc,
            "analytics_app": primary_app,
        }
    else:
        primary_kpi = {
            "name": f"{short_title} completion rate"[:78],
            "event": _derive_event_slug(short_title, "completed"),
            "direction": "up",
            "target": None,
            "unit": "%",
            "role": "primary",
            "provenance": "inferred",
            "tied_to_success_criterion": tied_sc,
            "analytics_app": primary_app,
        }

    # 2. Guardrail / Counter-KPI Metrics
    guardrail_kpis: list[dict[str, Any]] = []
    for fk in feature_kpis:
        if fk.get("role") in ("guardrail", "counter"):
            guardrail_kpis.append({
                "name": fk["name"],
                "event": fk["event"],
                "direction": fk.get("direction", "down"),
                "target": fk.get("target"),
                "unit": fk.get("unit", ""),
                "role": "guardrail",
                "provenance": "code_derived",
                "analytics_app": guardrail_app,
                "why": f"Guardrail / counter-KPI for {primary_kpi['name']}",
            })
        if isinstance(fk.get("guardrail"), dict) and fk["guardrail"].get("name") and fk["guardrail"].get("event"):
            g = fk["guardrail"]
            guardrail_kpis.append({
                "name": g["name"],
                "event": g["event"],
                "direction": g.get("direction", "down"),
                "target": g.get("target"),
                "unit": g.get("unit", ""),
                "role": "guardrail",
                "provenance": "code_derived",
                "analytics_app": guardrail_app,
                "why": f"Guardrail / counter-KPI for {fk['name']}",
            })

    raw_guardrails = raw_km.get("guardrail_kpis") or raw_km.get("counter_kpis") or []
    if isinstance(raw_guardrails, dict):
        raw_guardrails = [raw_guardrails]
    for rg in raw_guardrails if isinstance(raw_guardrails, list) else []:
        if not isinstance(rg, dict) or not rg.get("name"):
            continue
        ev_raw = str(rg.get("event") or "").strip().lower()
        ev = ev_raw if analytics.EVENT_RE.match(ev_raw) else _derive_event_slug(rg.get("name") or short_title, "error")
        if any(existing["event"] == ev for existing in guardrail_kpis):
            continue
        guardrail_kpis.append({
            "name": _clean_text(rg.get("name"), 78),
            "event": ev,
            "direction": rg.get("direction") if rg.get("direction") in ("up", "down") else "down",
            "target": rg.get("target") if isinstance(rg.get("target"), (int, float)) else None,
            "unit": _clean_text(rg.get("unit"), 20),
            "role": "guardrail",
            "provenance": _normalize_provenance(rg.get("provenance"), "inferred"),
            "analytics_app": guardrail_app,
            "why": _clean_text(rg.get("why") or f"Counter-KPI ensuring {primary_kpi['name']} does not increase errors or drop-off", 240),
        })

    if not guardrail_kpis:
        g_ev = _derive_event_slug(short_title, "error_or_dropoff")
        if g_ev == primary_kpi["event"]:
            g_ev = f"{g_ev[:50]}_guardrail"
        guardrail_kpis.append({
            "name": f"{short_title} error & drop-off rate"[:78],
            "event": g_ev,
            "direction": "down",
            "target": None,
            "unit": "%",
            "role": "guardrail",
            "provenance": "inferred",
            "analytics_app": guardrail_app,
            "why": f"Guardrail / counter-KPI ensuring improvements to '{primary_kpi['name']}' do not increase failures, latency, or abandonment.",
        })

    return {
        "status": "active",
        "analytics_connected": True,
        "connected_apps": connected_apps or [primary_app],
        "primary_kpi": primary_kpi,
        "guardrail_kpis": guardrail_kpis,
        "recommendation": "",
    }


def normalize(
    raw: dict[str, Any] | None,
    *,
    raw_input: str = "",
    prd_text: str = "",
    arch_record: dict[str, Any] | None = None,
    root: Path | None = None,
    runtime_dir: Path | None = None,
    feature_record: dict[str, Any] | None = None,
    kpi_policy: dict[str, Any] | None = None,
    consume_kpi_recommendation: bool = True,
    attachments: list[Any] | None = None,
    previous_spec: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Produce a canonical LivingFeatureSpec from Pass A output, a plan dict, or raw input. `previous_spec` (a replan's)
    keeps each requirement's id."""
    data = raw if isinstance(raw, dict) else {}
    user_text = _strip_injected_context(raw_input)
    first_line = next((l.strip() for l in user_text.splitlines() if l.strip()), "")
    first_line = re.sub(r"^(?:VISION|REQUEST[^:]*|SUMMARY|DESIGN VISION|COVERAGE FOCUS):\s*", "", first_line, flags=re.IGNORECASE).strip()

    depth_info = assess_input_depth(user_text, prd_text=prd_text, attachments=attachments)
    title = _clean_text(data.get("title") or first_line or "Feature Specification", 160)
    intent = _clean_text(data.get("intent") or data.get("summary") or first_line or user_text, 500)
    expected_outcome = _clean_text(data.get("expected_outcome") or data.get("user_benefit") or data.get("summary") or intent, 500)
    inferred_kind = str(data.get("inferred_job_type") or "feature").strip().lower()
    if inferred_kind not in JOB_KINDS:
        inferred_kind = "feature"

    # Extract functional requirements (from Pass A or synthesized from request/tasks)
    func_reqs = _normalize_items(
        data.get("functional_requirements") or data.get("requirements"),
        default_provenance="explicit",
        default_source="user_prompt",
    )
    if not func_reqs and first_line:
        func_reqs = [{"text": first_line, "provenance": "explicit", "source": "user_prompt"}]
    renamed_requirements = assign_requirement_ids(func_reqs, previous_spec)

    nonfunc_reqs = _normalize_items(
        data.get("nonfunctional_requirements"),
        default_provenance="inferred",
        default_source="agent_inference",
    )

    # Extract acceptance criteria (from top-level or tasks)
    raw_ac = list(data.get("acceptance_criteria") or [])
    if not raw_ac and isinstance(data.get("tasks"), list):
        for t in data["tasks"]:
            if isinstance(t, dict):
                raw_ac.extend(t.get("acceptance_criteria") or [])
    ac_items = _normalize_items(
        raw_ac,
        default_provenance="explicit" if depth_info["dimensions"]["acceptance_criteria"] else "inferred",
        default_source="user_prompt" if depth_info["dimensions"]["acceptance_criteria"] else "agent_inference",
    )
    known_requirements = {r["id"] for r in func_reqs}
    for item in ac_items:
        if (owner := item.pop("requirement_id", None)) and (owner := renamed_requirements.get(owner, owner)) in known_requirements:
            item["requirement_id"] = owner
    from orchestrator import acceptance
    acceptance.assign_ids(
        ac_items,
        previous_spec.get("acceptance_criteria") if isinstance(previous_spec, dict) else None,
    )

    constraints = _normalize_items(
        data.get("constraints"),
        default_provenance="explicit" if depth_info["dimensions"]["constraints_or_non_goals"] else "code_derived",
        default_source="user_prompt" if depth_info["dimensions"]["constraints_or_non_goals"] else "repository",
    )

    # Non-goals: combine explicit non_goals from model + PRD 'Not this'
    non_goals = _normalize_items(
        data.get("non_goals"),
        default_provenance="explicit",
        default_source="user_prompt",
    )
    if prd_text:
        not_section = prd.split(prd_text).get("not", "")
        if prd.is_filled(not_section):
            prd_non_goals = [
                {"text": l.strip().lstrip("-*• ").strip(), "provenance": "explicit", "source": "prd.md#Not this"}
                for l in not_section.splitlines()
                if l.strip() and not prd._GUIDANCE_LINE.fullmatch(l.strip()) and not l.strip().upper().startswith("TBD:")
            ]
            for item in _normalize_items(prd_non_goals, default_provenance="explicit", default_source="prd.md#Not this"):
                if item["text"].lower() not in {g["text"].lower() for g in non_goals}:
                    non_goals.append(item)

    assumptions = _normalize_items(
        data.get("assumptions"),
        default_provenance="inferred",
        default_source="agent_inference",
        fuzzy_dedup=True,
    )

    decisions = _normalize_decisions(data.get("decisions"))
    open_questions = [_clean_text(q, 300) for q in (data.get("open_questions") or []) if _clean_text(q, 300)]

    # If the planner used `clarification_needed` string without adding a decision entry, wrap it as a high-impact decision
    clar_raw = _clean_text(data.get("clarification_needed"), 500)
    if clar_raw and not any(d["question"].lower() == clar_raw.lower() for d in decisions):
        from orchestrator.scripts.common import classify_clarification
        clar_kind, clar_clean = classify_clarification(clar_raw)
        if clar_kind == "question" and clar_clean:
            decisions.append({
                "id": f"dec-{len(decisions) + 1}",
                "question": clar_clean,
                "proposed_default": "",
                "confidence": "low",
                "impact": "high",
                "reversibility": "costly",
                "resolvable_by": "human_decision",
                "evidence": [],
            })
            if clar_clean not in open_questions:
                open_questions.append(clar_clean)

    # Evidence: from model + any paths explicitly cited in raw_input or tasks
    raw_evidence = list(data.get("evidence") or [])
    for path_str in _extract_referenced_paths(user_text):
        if not any((e.get("path") if isinstance(e, dict) else e) == path_str for e in raw_evidence):
            raw_evidence.append({"path": path_str, "kind": "code", "note": "Referenced in request"})
    if isinstance(data.get("tasks"), list):
        for t in data["tasks"]:
            if isinstance(t, dict):
                for lf in t.get("likely_files") or []:
                    lf_clean = repo_paths.clean(str(lf))
                    if lf_clean and not any((e.get("path") if isinstance(e, dict) else e) == lf_clean for e in raw_evidence):
                        raw_evidence.append({"path": lf_clean, "kind": "code", "note": "Target file in task plan"})

    # Conflicts: combine model-reported conflicts + deterministic conflict check
    model_conflicts: list[dict[str, str]] = []
    for c in data.get("conflicts") or []:
        if isinstance(c, dict) and (c.get("description") or c.get("requirement_a")):
            model_conflicts.append({
                "requirement_a": _clean_text(c.get("requirement_a"), 300),
                "source_a": _clean_text(c.get("source_a") or "user_request", 120),
                "requirement_b": _clean_text(c.get("requirement_b"), 300),
                "source_b": _clean_text(c.get("source_b") or "prd.md", 120),
                "description": _clean_text(c.get("description") or f"{c.get('requirement_a')} conflicts with {c.get('requirement_b')}", 400),
            })
    det_conflicts = detect_conflicts(
        user_text,
        prd_text=prd_text,
        arch_record=arch_record,
        explicit_items=[i for i in func_reqs + ac_items if i.get("provenance") == "explicit"],
    )
    all_conflicts = list(model_conflicts)
    existing_descs = {c["description"].lower() for c in all_conflicts}
    for dc in det_conflicts:
        if dc["description"].lower() not in existing_descs:
            all_conflicts.append(dc)

    stories = _normalize_stories(
        data.get("stories"),
        default_title=title,
        default_summary=intent,
        default_ac=[a["text"] for a in ac_items],
    )
    assign_story_owners(stories, func_reqs, renamed_requirements)
    ready_id = _clean_text(data.get("ready_story_id"), 40)
    ready_story = next((s for s in stories if s["id"] == ready_id), stories[0] if stories else None)

    deferred: list[str] = []
    for d in data.get("deferred") or []:
        text = _clean_text(d.get("title") or d.get("summary") if isinstance(d, dict) else d, 300)
        if text and text not in deferred:
            deferred.append(text)
    if ready_story and len(stories) > 1:
        for s in stories:
            if s["id"] != ready_story["id"]:
                label = f"{s['title']}: {s['summary']}" if s.get("summary") and s["summary"] != s["title"] else s["title"]
                if label not in deferred and s["title"] not in deferred:
                    deferred.append(label)

    resolved_runtime = Path(runtime_dir) if runtime_dir is not None else (Path(root) / ".orchestrator" if root is not None else None)
    success_criteria = _normalize_success_criteria(
        data,
        user_text=user_text,
        prd_text=prd_text,
        expected_outcome=expected_outcome,
        intent=intent,
        ac_items=ac_items,
        feature_record=feature_record,
    )
    kpi_metrics = _normalize_kpi_metrics(
        data,
        title=title,
        intent=intent,
        success_criteria=success_criteria,
        runtime_root=resolved_runtime,
        feature_record=feature_record,
        kpi_policy=kpi_policy,
        consume_recommendation=consume_kpi_recommendation,
    )

    spec: dict[str, Any] = {
        "version": "1.0",
        "title": title,
        "inferred_job_type": inferred_kind,
        "planning_depth": depth_info["depth"],
        "depth_assessment": depth_info,
        "intent": intent,
        "expected_outcome": expected_outcome,
        "success_criteria": success_criteria,
        "kpi_metrics": kpi_metrics,
        "functional_requirements": func_reqs,
        "nonfunctional_requirements": nonfunc_reqs,
        "acceptance_criteria": ac_items,
        "constraints": constraints,
        "non_goals": non_goals,
        "limitations": _normalize_items(data.get("limitations"), default_provenance="code_derived", default_source="repository"),
        "assumptions": assumptions,
        "open_questions": open_questions,
        "decisions": decisions,
        "conflicts": all_conflicts,
        "evidence": raw_evidence,
        "stale_references": [],
        "stories": stories,
        "ready_story": ready_story,
        "deferred": deferred,
    }
    if "required_resources" in data:  # absent says the planner wasn't asked, or didn't answer; an empty list says nothing is missing
        spec["required_resources"] = required_resources.read(data["required_resources"])
    return verify_evidence_paths(spec, root)


def pass_a_prompt(
    template: str,
    raw_input: str,
    *,
    extra_input: str = "",
    revision_context: str = "",
) -> str:
    """Construct the Pass A LLM input string."""
    return (
        f"{template}\n"
        "- **Vertical slices, not layers**: Order stories and tasks so that after the FIRST slice something real runs end to end.\n\n"
        f"Raw input:\n{raw_input}{extra_input}{revision_context}\n"
    )


def _clean_raw_request(raw: str) -> str:
    text = re.sub(r"\n*##\s+Anything left open\b.*?(?=\n+###\s|\Z)", "", str(raw or ""), flags=re.DOTALL).strip()
    return text


def without_restated(request: str, stated: str) -> str:
    """`request` without the long original request when `stated` (the intent block) already quotes it word for word."""
    cleaned = _clean_raw_request(request)
    if len(cleaned) >= 200 and cleaned in stated and cleaned in request:
        return request.replace(cleaned, "(Same as the original request quoted in this prompt.)", 1)
    return request


def ensure_intent_baseline(
    job: dict[str, Any],
    *,
    raw_input: str = "",
    spec: dict[str, Any] | None = None,
    source: str = "",
) -> dict[str, Any]:
    """Initialize or return the immutable canonical intent baseline on `job`.

    Once `intent_baseline` exists with an `original_request`, planning/review/recovery passes
    never overwrite its original request, requirements, constraints, or non-goals.
    """
    existing = job.get("intent_baseline")
    if isinstance(existing, dict) and (existing.get("original_request") or existing.get("requirements")):
        existing.setdefault("approved_clarifications", list(job.get("clarification_history") or []))
        existing.setdefault("user_amendments", [])
        return existing

    raw = _clean_raw_request(raw_input or str(job.get("raw_input") or job.get("summary") or job.get("title") or ""))
    sp = spec if isinstance(spec, dict) else (job.get("spec") if isinstance(job.get("spec"), dict) else {})
    reqs = [
        {
            "id": str(r.get("id") or f"FR-{i + 1}"),
            "text": str(r.get("text") or "").strip(),
            "provenance": str(r.get("provenance") or "explicit"),
        }
        for i, r in enumerate(sp.get("functional_requirements") or [])
        if isinstance(r, dict) and str(r.get("text") or "").strip()
    ]
    acs = [
        {
            "id": str(ac.get("id") or f"AC-{i + 1}"),
            "text": str(ac.get("text") or "").strip(),
            "provenance": str(ac.get("provenance") or "explicit"),
        }
        for i, ac in enumerate(sp.get("acceptance_criteria") or [])
        if isinstance(ac, dict) and str(ac.get("text") or "").strip()
    ]
    constraints = [
        str(c.get("text") if isinstance(c, dict) else c).strip()
        for c in (sp.get("constraints") or [])
        if str(c.get("text") if isinstance(c, dict) else c).strip()
    ]
    non_goals = [
        str(ng.get("text") if isinstance(ng, dict) else ng).strip()
        for ng in (sp.get("non_goals") or [])
        if str(ng.get("text") if isinstance(ng, dict) else ng).strip()
    ]
    baseline = {
        "original_request": raw,
        "intent": str(sp.get("intent") or "").strip(),
        "expected_outcome": str(sp.get("expected_outcome") or "").strip(),
        "requirements": reqs,
        "acceptance_criteria": acs,
        "constraints": constraints,
        "non_goals": non_goals,
        "approved_clarifications": list(job.get("clarification_history") or []),
        "user_amendments": [],
        "source": source or ("spec_generation" if sp else "backfilled_existing_job"),
    }
    job["intent_baseline"] = baseline
    return baseline


def record_user_intent_amendment(
    job: dict[str, Any],
    *,
    kind: str,
    summary: str,
    requirement_ids: list[str] | None = None,
    added_requirements: list[dict[str, Any]] | None = None,
    modified_requirements: list[dict[str, Any]] | None = None,
    waived_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Record an explicit user clarification or scope change separately from AI revisions."""
    baseline = ensure_intent_baseline(job)
    entry = {
        "kind": str(kind or "user_clarification"),
        "summary": str(summary or "").strip(),
        **({"requirement_ids": list(requirement_ids)} if requirement_ids else {}),
        **({"added_requirements": list(added_requirements)} if added_requirements else {}),
        **({"modified_requirements": list(modified_requirements)} if modified_requirements else {}),
        **({"waived_ids": list(waived_ids)} if waived_ids else {}),
    }
    amendments = baseline.setdefault("user_amendments", [])
    if entry["summary"] and entry not in amendments:
        amendments.append(entry)
    if kind == "clarification" and entry["summary"]:
        clar = baseline.setdefault("approved_clarifications", [])
        if not any(isinstance(c, dict) and c.get("answer") == entry["summary"] for c in clar):
            clar.append({"question": "User clarification", "answer": entry["summary"]})
    return baseline


def answer_affirms_scope_change(text: str) -> bool:
    """Return True only when the user explicitly affirms a proposed requirement change (never on 'keep original' or ambiguous replies)."""
    clean = " ".join(str(text or "").split()).strip().lower()
    if not clean:
        return False
    reject_or_keep = re.search(
        r"\b(?:keep(?:\s+the)?\s+original|preserve|reject|do\s+not\s+(?:change|remove|drop|waive)|don'?t\s+(?:change|remove|drop|waive)|keep\s+all|keep\s+both|no\b)\b",
        clean,
    )
    if reject_or_keep:
        return False
    return bool(re.search(
        r"\b(?:yes\b|approve(?:\s+the)?\s+(?:change|waiver|removal|amendment)|confirm(?:\s+the)?\s+(?:change|waiver|removal|amendment)|accept\s+the\s+scope\s+change|proceed\s+with\s+(?:removing|dropping|changing))\b",
        clean,
    ))


def apply_user_scope_amendment(
    job: dict[str, Any],
    new_spec: dict[str, Any],
    *,
    summary: str = "",
    confirmed_violation_ids: list[str] | None = None,
    explicit_additions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Update effective baseline via `user_amendments` ONLY for explicitly confirmed requirement IDs (no keyword matching)."""
    baseline = ensure_intent_baseline(job)
    if not isinstance(new_spec, dict):
        return baseline
    instruction = str(summary or job.get("user_amendment_summary") or "").strip()
    confirmed_ids = {str(x).strip() for x in (confirmed_violation_ids or job.get("confirmed_scope_ids") or []) if str(x).strip()}
    if not confirmed_ids and not explicit_additions:
        return baseline

    eff = effective_intent_baseline(job)
    old_by_id = {str(r.get("id")): str(r.get("text") or "").strip() for r in (eff.get("requirements") or []) if r.get("id")}
    new_by_id = {
        str(r.get("id")): str(r.get("text") or "").strip()
        for r in (new_spec.get("functional_requirements") or [])
        if isinstance(r, dict) and r.get("id") and str(r.get("text") or "").strip()
    }
    added = list(explicit_additions or [])
    modified = [
        {"id": rid, "text": txt, "provenance": "explicit"}
        for rid, txt in new_by_id.items()
        if rid in old_by_id and txt != old_by_id[rid] and rid in confirmed_ids
    ]
    waived = [
        rid for rid in old_by_id
        if new_by_id and rid not in new_by_id and rid in confirmed_ids
    ]
    if added or modified or waived:
        record_user_intent_amendment(
            job,
            kind="user_approved_scope_change",
            summary=instruction or "User-approved scope change",
            added_requirements=added or None,
            modified_requirements=modified or None,
            waived_ids=waived or None,
        )
    return baseline


def effective_intent_baseline(job: dict[str, Any] | None) -> dict[str, Any]:
    """Return the effective intent baseline (applying explicit user waivers and amendments, without mutating stored baseline)."""
    if not isinstance(job, dict):
        return {}
    from orchestrator import acceptance
    job = acceptance.without_retry_notes(job)
    raw_base = job.get("intent_baseline")
    if not isinstance(raw_base, dict) or not (raw_base.get("original_request") or raw_base.get("requirements")):
        sp = job.get("spec") if isinstance(job.get("spec"), dict) else {}
        base = {
            "original_request": _clean_raw_request(str(job.get("raw_input") or job.get("summary") or job.get("title") or "")),
            "intent": str(sp.get("intent") or "").strip(),
            "expected_outcome": str(sp.get("expected_outcome") or "").strip(),
            "requirements": [
                {"id": str(r.get("id") or f"FR-{i + 1}"), "text": str(r.get("text") or "").strip(), "provenance": str(r.get("provenance") or "explicit")}
                for i, r in enumerate(sp.get("functional_requirements") or [])
                if isinstance(r, dict) and str(r.get("text") or "").strip()
            ],
            "acceptance_criteria": [
                {"id": str(ac.get("id") or f"AC-{i + 1}"), "text": str(ac.get("text") or "").strip(), "provenance": str(ac.get("provenance") or "explicit")}
                for i, ac in enumerate(sp.get("acceptance_criteria") or [])
                if isinstance(ac, dict) and str(ac.get("text") or "").strip()
            ],
            "constraints": [str(c.get("text") if isinstance(c, dict) else c).strip() for c in (sp.get("constraints") or []) if str(c.get("text") if isinstance(c, dict) else c).strip()],
            "non_goals": [str(ng.get("text") if isinstance(ng, dict) else ng).strip() for ng in (sp.get("non_goals") or []) if str(ng.get("text") if isinstance(ng, dict) else ng).strip()],
            "approved_clarifications": list(job.get("clarification_history") or []),
            "user_amendments": [],
            "source": "backfilled_existing_job",
        }
    else:
        base = {
            **raw_base,
            "requirements": [dict(r) for r in (raw_base.get("requirements") or []) if isinstance(r, dict)],
            "acceptance_criteria": [dict(a) for a in (raw_base.get("acceptance_criteria") or []) if isinstance(a, dict)],
            "constraints": list(raw_base.get("constraints") or []),
            "non_goals": list(raw_base.get("non_goals") or []),
            "approved_clarifications": list(raw_base.get("approved_clarifications") or []),
            "user_amendments": list(raw_base.get("user_amendments") or []),
        }
    waived_ids = {str(k) for k in ((job.get("waived") or {}).keys() if isinstance(job.get("waived"), dict) else [])}
    for amend in base["user_amendments"]:
        if isinstance(amend, dict):
            for wid in (amend.get("waived_ids") or []):
                waived_ids.add(str(wid))
            for added in (amend.get("added_requirements") or []) + (amend.get("modified_requirements") or []):
                if isinstance(added, dict) and added.get("text"):
                    aid = str(added.get("id") or f"FR-{len(base['requirements']) + 1}")
                    existing_ids = {str(r.get("id")) for r in base["requirements"]}
                    if aid not in existing_ids:
                        base["requirements"].append({"id": aid, "text": str(added["text"]), "provenance": "explicit"})
                    else:
                        for r in base["requirements"]:
                            if str(r.get("id")) == aid:
                                r["text"] = str(added["text"])
    if waived_ids:
        base["requirements"] = [r for r in base["requirements"] if str(r.get("id")) not in waived_ids]
    base["waived_ids"] = sorted(waived_ids)
    return base


def intent_comparison_block(
    raw_input: str = "",
    spec: dict[str, Any] | None = None,
    job: dict[str, Any] | None = None,
    assigned_requirement_ids: list[str] | set[str] | None = None,
) -> str:
    """Present the canonical intent baseline (Original request, requirements, constraints, clarifications) as essential context."""
    base = effective_intent_baseline(job) if isinstance(job, dict) else {}
    stored_original = _clean_raw_request(str(base.get("original_request") or ""))
    passed_raw = _clean_raw_request(raw_input)
    fallback_raw = _clean_raw_request(str((job or {}).get("raw_input") or (job or {}).get("summary") or (job or {}).get("title") or ""))
    raw = stored_original or passed_raw or fallback_raw
    subsequent_guidance = passed_raw if (stored_original and passed_raw and passed_raw != stored_original) else ""
    sp = spec if isinstance(spec, dict) else ((job or {}).get("spec") if isinstance((job or {}).get("spec"), dict) else {})
    intent = str(base.get("intent") or sp.get("intent") or "").strip()
    outcome = str(base.get("expected_outcome") or sp.get("expected_outcome") or "").strip()

    # For child parts, scope to assigned requirement IDs without duplicating the entire parent spec.
    covers = set(str(x) for x in (assigned_requirement_ids or ((job or {}).get("story") or {}).get("covers") or []) if str(x).strip())
    reqs = base.get("requirements") or [r for r in (sp.get("functional_requirements") or []) if isinstance(r, dict)]
    if covers:
        scoped_reqs = [r for r in reqs if str(r.get("id") or "") in covers]
        if scoped_reqs:
            reqs = scoped_reqs

    constraints = base.get("constraints") or [
        str(c.get("text") if isinstance(c, dict) else c).strip() for c in (sp.get("constraints") or []) if str(c.get("text") if isinstance(c, dict) else c).strip()
    ]
    non_goals = base.get("non_goals") or [
        str(ng.get("text") if isinstance(ng, dict) else ng).strip() for ng in (sp.get("non_goals") or []) if str(ng.get("text") if isinstance(ng, dict) else ng).strip()
    ]
    clarifications = base.get("approved_clarifications") or ((job or {}).get("clarification_history") or [])
    amendments = base.get("user_amendments") or []

    assumptions: list[str] = []
    for item in sp.get("assumptions") or []:
        if isinstance(item, dict):
            text = str(item.get("text") or "").strip()
            reason = str(item.get("reason") or "").strip()
            if text:
                assumptions.append(f"{text} ({reason})" if reason else text)
        elif isinstance(item, str) and item.strip():
            assumptions.append(item.strip())
    if not raw and not intent and not outcome and not assumptions and not reqs and not constraints:
        return ""
    lines = [
        "<!-- ctx:begin priority=essential category=intent source=intent_baseline -->",
        "### INTENT & ASSUMPTIONS CHECK ###",
    ]
    if raw:
        lines.append(f"Original request (verbatim):\n{raw}")
    if subsequent_guidance:
        lines.append(f"Subsequent guidance:\n{subsequent_guidance}")
    if intent or outcome:
        lines.append("Interpreted outcome:")
        if intent:
            lines.append(f"- Intent: {intent}")
        if outcome:
            lines.append(f"- Expected outcome: {outcome}")
    if reqs:
        lines.append("Mandatory requirements:")
        for r in reqs:
            rid = str(r.get("id") or "").strip()
            rtxt = str(r.get("text") or "").strip()
            if rtxt:
                lines.append(f"- {rid + ': ' if rid else ''}{rtxt}")
    if constraints:
        lines.append("Explicit constraints:")
        for c in constraints:
            lines.append(f"- {c}")
    if non_goals:
        lines.append("Non-goals (do not build):")
        for ng in non_goals:
            lines.append(f"- {ng}")
    if clarifications:
        lines.append("Approved user clarifications:")
        for c in clarifications[-4:]:
            if isinstance(c, dict) and c.get("answer"):
                lines.append(f"- {str(c.get('question') or 'Clarification')[:100]} -> {str(c['answer'])[:200]}")
    if amendments:
        lines.append("Approved user scope changes:")
        for a in amendments[-4:]:
            if isinstance(a, dict) and a.get("summary"):
                lines.append(f"- {str(a['summary'])[:200]}")
    if assumptions:
        lines.append("Implementation assumptions:")
        for a in assumptions[:6]:
            lines.append(f"- {a}")
    lines.append("<!-- ctx:end -->")
    return "\n".join(lines) + "\n\n"


def pass_b_context(spec: dict[str, Any], risk_result: dict[str, Any], stated: str = "") -> str:
    """Format the synthesized Living Feature Spec and ready story for Pass B repository-aware task planning."""
    ready = spec.get("ready_story") or {"title": spec.get("title", ""), "summary": spec.get("intent", ""), "acceptance_criteria": []}
    def said(value: Any) -> bool:  # already worded in the intent block sent with this one: refer to it, don't repeat it
        value = str(value or "").strip()
        return bool(value) and value in stated

    def items(key: str) -> list[dict[str, Any]]:  # a saved spec may lack a detail (an older job): only the words are needed to plan
        return [{"provenance": "explicit", "source": "approved_requirement", **item} for item in spec.get(key) or [] if isinstance(item, dict) and item.get("text")]

    lines = [
        "\n### PASS B: EXECUTION PLAN FROM LIVING FEATURE SPEC ###",
        "Pass A has synthesized the Living Feature Spec and evaluated ambiguity and risk.",
        "Decompose ONLY the Ready Story below into concrete implementation tasks (at most 5 tasks and ~12 files, as vertical slices) and test cases. For user-facing apps and games, the first slice must leave a runnable, usable screen/playable loop (never a headless/engine-only layer).",
        *([] if said(spec.get("intent")) else [f"- **Intent**: {spec.get('intent', '')}"]),
        *([] if said(spec.get("expected_outcome")) else [f"- **Expected Outcome**: {spec.get('expected_outcome', '')}"]),
        f"- **Planning Depth**: {spec.get('planning_depth', 'partial')}",
        f"- **Ready Story to Plan Now**: {ready.get('title')}" + ("" if said(ready.get("summary")) else f" — {ready.get('summary')}"),
    ]
    if ready.get("covers"):
        lines.append(f"- **The Ready Story Owns**: {', '.join(ready['covers'])} (plan it so each of these is met)")
    if requirements := items("functional_requirements"):
        lines.append("\n**Functional Requirements (with provenance):**")
        for r in requirements:
            wording = "wording above" if r.get("id") and said(r.get("text")) else r["text"]
            lines.append(f"- {r['id'] + ' ' if r.get('id') else ''}[{r['provenance']}] {wording} (source: {r['source']})")
    if success := items("success_criteria"):
        lines.append("\n**Feature Success Criteria (Explicit or Implied):**")
        for sc in success:
            lines.append(f"- [{sc['provenance']}] {sc['text']} (source: {sc['source']})")
    km = spec.get("kpi_metrics") if isinstance(spec.get("kpi_metrics"), dict) else {}
    if km.get("status") == "active" and isinstance(km.get("primary_kpi"), dict):
        pk = km["primary_kpi"]
        apps = ", ".join(km.get("connected_apps") or []) or pk.get("analytics_app") or "Connected Analytics"
        lines.append(f"\n**KPI & Guardrail / Counter-KPI Metrics (Connected Analytics: {apps}):**")
        lines.append(f"- **Primary KPI**: `{pk['event']}` — {pk['name']} (direction: `{pk['direction']}`, tied to: {pk.get('tied_to_success_criterion', '')})")
        for gk in km.get("guardrail_kpis") or []:
            lines.append(f"- **Guardrail / Counter-KPI**: `{gk['event']}` — {gk['name']} (direction: `{gk['direction']}`, app: {gk.get('analytics_app', apps)}) — {gk.get('why', '')}")
    if criteria := items("acceptance_criteria"):
        lines.append("\n**Acceptance Criteria to Satisfy & Cover with Test Cases:**")
        for a in criteria:
            lines.append(f"- [{a['provenance']}] {a['text']}")
    if unsaid := [ng for ng in items("non_goals") if not said(ng.get("text"))]:
        lines.append("\n**Non-Goals (MUST NOT be built):**")
        for ng in unsaid:
            lines.append(f"- [{ng['provenance']}] {ng['text']}")
    if unsaid := [n for n in spec.get("limitations") or [] if not said(n.get("text"))]:
        lines.append("\n**Known Limitations (what this job cannot achieve or prove):**")
        lines.extend(f"- {n['text']}" for n in unsaid)
    if unsaid := [a for a in spec.get("assumptions") or [] if not said(a.get("text"))]:
        lines.append("\n**Resolved Assumptions & Defaults:**")
        for a in unsaid:
            reason = f" — {a['reason']}" if a.get("reason") else ""
            lines.append(f"- [inferred] {a['text']}{reason}")
    if risk_result.get("investigations"):
        lines.append("\n**Repository Investigation Evidence (from Risk Engine):**")
        for inv in risk_result["investigations"]:
            lines.append(f"- {inv['question']} → {inv['finding']}")
    if spec.get("stale_references"):
        lines.append("\n**Outdated / Stale Paths Detected in Input (DO NOT use missing paths; use replacements):**")
        for s in spec["stale_references"]:
            reps = f" → use {', '.join(s['replacements'])}" if s.get("replacements") else " → locate real path in repo"
            lines.append(f"- `{s['path']}` does not exist{reps}")
    if spec.get("deferred"):
        lines.append("\n**Deferred Follow-Up Stories (keep in top-level `deferred` array; do NOT create tasks for them in this job):**")
        for d in spec["deferred"]:
            lines.append(f"- {d}")
    return "\n".join(lines) + "\n"


_ABSENT_RE = re.compile(
    r"\b(?:absent|missing|does not exist|doesn't exist|do not exist|don't exist|not exist|not present|unavailable|not available|"
    r"no such|not found|not installed|isn't present|isn't available|is not present|is not available)\b", re.I)
_PRESENT_RE = re.compile(r"\b(?:exists?|is present|are present|present|available|found|installed|is there|are there)\b", re.I)


def _existence(text: str) -> str:
    """"absent" or "present" when an assumption says whether something exists; "" when it says neither."""
    if _ABSENT_RE.search(text):
        return "absent"
    return "present" if _PRESENT_RE.search(text) else ""


def _contradicts(a: str, b: str) -> bool:
    """True when two assumptions are about the same thing and one says it exists while the other says it doesn't."""
    ea, eb = _existence(a), _existence(b)
    if not ea or not eb or ea == eb:
        return False
    drop = _criterion_tokens(" ".join(m.group(0) for r in (_ABSENT_RE, _PRESENT_RE) for m in r.finditer(f"{a} {b}")))
    ta, tb = _criterion_tokens(a) - drop, _criterion_tokens(b) - drop
    shared = ta & tb
    return len(shared) >= 2 and len(shared) / max(1, min(len(ta), len(tb))) >= 0.6


def supersede_assumptions(newer: Any, older: Any) -> tuple[list[Any], list[str]]:
    """`older` without the assumptions that `newer` contradicts, and the texts left out. A re-plan states what it now knows
    (a file it found, a tool it ran); an assumption carried over from before that says the opposite is out of date, and
    keeping both leaves the plan arguing with itself."""
    entries = older if isinstance(older, list) else ([older] if older else [])
    current = [n["text"] for n in plan_notes.read(newer)]
    kept: list[Any] = []
    left_out: list[str] = []
    for raw in entries:
        notes = plan_notes.read(raw)
        text = notes[0]["text"] if notes else ""
        if text and any(_contradicts(c, text) for c in current):
            left_out.append(text)
        else:
            kept.append(raw)
    return kept, left_out


def merge_spec_into_plan(plan: dict[str, Any], spec: dict[str, Any], risk_result: dict[str, Any]) -> dict[str, Any]:
    """Ensure the Pass B plan carries the Living Feature Spec's assumptions, constraints, deferred slices, and metadata."""
    spec_assumptions, superseded = supersede_assumptions(plan.get("assumptions"), spec.get("assumptions"))
    if superseded:
        plan["superseded_assumptions"] = superseded
    else:
        plan.pop("superseded_assumptions", None)
    plan_notes.normalize(plan, {"assumptions": spec_assumptions, "limitations": spec.get("limitations"), "constraints": spec.get("constraints")})

    existing_deferred = [str(d).strip() for d in (plan.get("deferred") or []) if str(d).strip()]
    d_lower = {d.lower() for d in existing_deferred}
    assigned_now = task_assigned_ids(plan)
    reconciled: list[str] = []
    for d in spec.get("deferred") or []:
        if str(d).strip() and str(d).strip().lower() not in d_lower:
            if assigned_now & ids_named(d):   # an older deferral of something this plan now builds: the assignment wins
                reconciled.append(str(d).strip())
                continue
            existing_deferred.append(str(d).strip())
            d_lower.add(str(d).strip().lower())
    if existing_deferred:
        plan["deferred"] = existing_deferred
    if reconciled:
        plan["reconciled_deferrals"] = reconciled
    else:
        plan.pop("reconciled_deferrals", None)

    plan["planning_depth"] = spec.get("planning_depth", "partial")
    plan["gate_policy"] = risk_result.get("gate_policy", "human_approval")
    if spec.get("success_criteria"):
        plan["success_criteria"] = [item["text"] if isinstance(item, dict) else str(item) for item in spec["success_criteria"]]
    km = spec.get("kpi_metrics") if isinstance(spec.get("kpi_metrics"), dict) else {}
    if km:
        plan["kpi_metrics"] = km
        if km.get("status") == "recommend_setup_once" and km.get("recommendation"):
            plan["kpi_setup_recommendation"] = km["recommendation"]
        else:
            plan.pop("kpi_setup_recommendation", None)
    return plan


def to_markdown(spec: dict[str, Any], risk_result: dict[str, Any] | None = None) -> str:
    """Render the Living Feature Spec and Risk Assessment as a readable Markdown artifact."""
    lines = [
        f"# Living Feature Spec: {spec.get('title') or 'Untitled'}",
        "",
        f"- **Planning Depth**: `{spec.get('planning_depth', 'partial')}`",
        f"- **Intent**: {spec.get('intent') or '_Not specified_'}",
        f"- **Expected Outcome**: {spec.get('expected_outcome') or '_Not specified_'}",
    ]
    if risk_result:
        lines.append(f"- **Intent Gate**: `{'PASSED' if risk_result.get('intent_gate_passed') else 'NEEDS CLARIFICATION'}`")
        if risk_result.get("gate_policy"):
            lines.append(f"- **Gate Policy**: `{risk_result['gate_policy']}`")

    def section(heading: str, items: list[dict[str, str]]) -> None:
        if not items:
            return
        lines.extend(["", f"## {heading}"])
        for item in items:
            prov = item.get("provenance", "inferred")
            src = item.get("source", "")
            reason = f" — _{item['reason']}_" if item.get("reason") else ""
            src_note = f" (`{src}`)" if src else ""
            lines.append(f"- **[{prov}]** {item['text']}{src_note}{reason}")

    section("Success Criteria", spec.get("success_criteria") or [])
    km = spec.get("kpi_metrics") if isinstance(spec.get("kpi_metrics"), dict) else {}
    if km.get("status") == "active" and isinstance(km.get("primary_kpi"), dict):
        pk = km["primary_kpi"]
        apps = ", ".join(km.get("connected_apps") or []) or pk.get("analytics_app") or "Connected Analytics"
        lines.extend(["", f"## KPI & Guardrail Metrics ({apps})"])
        lines.append(f"- **Primary KPI**: **{pk['name']}** (`{pk['event']}`, direction: `{pk['direction']}`)")
        for gk in km.get("guardrail_kpis") or []:
            lines.append(f"- **Guardrail / Counter-KPI**: **{gk['name']}** (`{gk['event']}`, direction: `{gk['direction']}`) — _{gk.get('why', '')}_")
    elif km.get("status") == "recommend_setup_once" and km.get("recommendation"):
        lines.extend(["", "## KPI Setup Recommendation (One-Time)", f"- {km['recommendation']}"])

    section("Functional Requirements", spec.get("functional_requirements") or [])
    section("Nonfunctional Requirements", spec.get("nonfunctional_requirements") or [])
    section("Acceptance Criteria", spec.get("acceptance_criteria") or [])
    section("Constraints", spec.get("constraints") or [])
    section("Non-Goals", spec.get("non_goals") or [])
    section("Known Limitations", spec.get("limitations") or [])
    section("Assumptions", spec.get("assumptions") or [])

    if spec.get("conflicts"):
        lines.extend(["", "## ⚠️ Explicit Requirement Conflicts"])
        for c in spec["conflicts"]:
            lines.append(f"- **{c['description']}** (`{c['source_a']}` vs `{c['source_b']}`)")

    if spec.get("decisions"):
        lines.extend(["", "## Ambiguity & Risk Decisions"])
        for d in spec["decisions"]:
            action = d.get("action") or d.get("resolvable_by") or "default_assumption"
            default_note = f" → Default: {d['proposed_default']}" if d.get("proposed_default") else ""
            lines.append(
                f"- **{d['question']}** (confidence: `{d['confidence']}`, impact: `{d['impact']}`, "
                f"reversibility: `{d['reversibility']}`, action: `{action}`){default_note}"
            )

    if spec.get("stale_references"):
        lines.extend(["", "## Stale / Outdated References"])
        for s in spec["stale_references"]:
            rep = f" (candidates: `{', '.join(s['replacements'])}`)" if s.get("replacements") else ""
            lines.append(f"- `{s['path']}`: {s['reason']}{rep}")

    if spec.get("stories"):
        lines.extend(["", "## Story Breakdown"])
        ready_id = (spec.get("ready_story") or {}).get("id")
        for s in spec["stories"]:
            tag = " *(Ready Slice)*" if s.get("id") == ready_id else " *(Deferred)*"
            lines.append(f"- **[{s.get('slice') or 'MVP'}] {s['title']}**{tag}: {s.get('summary', '')}")

    if spec.get("deferred"):
        lines.extend(["", "## Deferred Slices (Rolling-Wave Backlog)"])
        for d in spec["deferred"]:
            lines.append(f"- {d}")

    return "\n".join(lines).strip() + "\n"


def replace_waiting_job(runtime: Path, waiting_id: str, planned: dict[str, Any]) -> bool:
    """A waiting backlog job was planned as `planned`: persist `planned` with its replacement lineage before removing
    the waiting job so an interruption never orphans the parent's reference. Idempotent across retries and never
    regresses an already-progressed replacement."""
    runtime = Path(runtime)
    path = runtime / "jobs" / f"{waiting_id}.json"
    new_id = str(planned.get("job_id") or "").strip()
    new_path = (runtime / "jobs" / f"{new_id}.json") if new_id and new_id != waiting_id else None
    waiting: dict[str, Any] | None = None
    try:
        loaded_waiting = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(loaded_waiting, dict) and loaded_waiting.get("status") == "backlog":
            waiting = loaded_waiting
    except (OSError, ValueError):
        waiting = None

    existing_new: dict[str, Any] | None = None
    if new_path and new_path.is_file():
        try:
            parsed_new = json.loads(new_path.read_text(encoding="utf-8"))
            if isinstance(parsed_new, dict):
                existing_new = parsed_new
        except (OSError, ValueError):
            existing_new = None

    if waiting is None:
        if isinstance(existing_new, dict) and existing_new.get("replaces") == waiting_id:
            waiting = existing_new
        else:
            return False

    planned["replaces"] = waiting_id
    for key in ("deferred_from", "parent_job_id", "story", "depends_on", "part_key"):
        if waiting.get(key) and not planned.get(key):
            planned[key] = waiting[key]
    if waiting.get("external_links") and not planned.get("external_links"):
        planned["external_links"] = waiting["external_links"]

    if new_path is not None:
        def _save_replacement(cur: dict[str, Any]) -> dict[str, Any]:
            progressed = bool(
                cur
                and cur.get("replaces") == waiting_id
                and (
                    cur.get("status") not in (None, "backlog", "planned")
                    or cur.get("completed_task_indices")
                    or cur.get("completed_tasks")
                    or int(cur.get("owner_epoch") or 0) > int(planned.get("owner_epoch") or 0)
                )
            )
            if progressed:
                planned.update(cur)
                return cur
            return planned

        private_files.update_json(new_path, _save_replacement, indent=2, ensure_ascii=True)
    path.unlink(missing_ok=True)
    return True


def _story_ref(story: dict[str, Any]) -> dict[str, Any]:
    """What a part keeps of the spec story it delivers."""
    return {k: story.get(k) for k in ("id", "title", "slice", "covers", "acceptance_criteria") if story.get(k) not in (None, "")}


_GENERIC_PART_ID_RE = re.compile(r"^(?:story|part|slice|task)[-_ ]?\d+$", re.I)


def repair_part_title(title: Any, summary: Any = "") -> str:
    """Keep the descriptive text after a colon instead of leaving a bare `story-2` id as the title."""
    raw_title = str(title or "").strip()
    raw_summary = str(summary or "").strip()
    if raw_title and not _GENERIC_PART_ID_RE.match(raw_title):
        return raw_title
    if raw_summary:
        first_line = raw_summary.splitlines()[0].strip()
        if ":" in first_line:
            head, tail = first_line.split(":", 1)
            if _GENERIC_PART_ID_RE.match(head.strip()) and tail.strip():
                return tail.strip()[:80]
        return first_line[:80]
    return raw_title


def deferred_parts(parent_job: dict[str, Any], split: bool = False) -> list[dict[str, Any]]:
    """The parts a job leaves for later, in order: its spec's other stories, whole (criteria, owned requirements, slice,
    order), then any deferred line no story accounts for (a plan-size re-plan adds those). Each is {title, summary,
    story (or None), after (the story ids or titles it depends on)}. With `split`, every story is a part, the ready one
    too: the job is split by outcome and builds none of them itself."""
    plan = parent_job.get("plan") if isinstance(parent_job.get("plan"), dict) else {}
    spec = parent_job.get("spec") if isinstance(parent_job.get("spec"), dict) else {}
    stories = [st for st in spec.get("stories") or [] if isinstance(st, dict) and st.get("title")]
    ready_id = (spec.get("ready_story") or {}).get("id")
    later = [st for st in stories if split or st.get("id") != ready_id] if len(stories) > 1 else []
    parts = [{"title": repair_part_title(st["title"], st.get("summary") or "")[:80], "summary": str(st.get("summary") or st["title"]), "story": _story_ref(st),
              "after": list(st.get("depends_on") or [])} for st in later]
    if parts:  # the stories are the parts: deferred lines are the planner restating them (often reworded, and they
        return parts  # pile up over replans), so making parts of them too would duplicate every story
    for item in [str(d).strip() for d in (plan.get("deferred") or spec.get("deferred") or []) if str(d).strip()]:
        if ":" in item:
            head, tail = item.split(":", 1)
            title = tail.strip()[:80] if _GENERIC_PART_ID_RE.match(head.strip()) and tail.strip() else item[:80]
        else:
            title = item[:80]
        parts.append({"title": title, "summary": item, "story": None, "after": []})
    return parts


MAX_LEVELS = 3  # a product or large feature -> a feature -> a part; a job two levels down can't have parts of its own


def _title_key(text: Any) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip()


def _part_slug(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(title or "").lower()).strip("-")[:30] or "slice"


def _slug_matches_pid(pid: str, slug: str) -> bool:
    return bool(re.search(rf"-slice-{re.escape(slug)}(?:-\d+)?$", str(pid or "")))


def _stable_slice_id(parent_id: str, story_id: str, title: str) -> str:
    safe_parent = re.sub(r"[^A-Za-z0-9._-]+", "-", str(parent_id or "")).strip("-")[:60] or "job"
    token = _part_slug(story_id) if str(story_id or "").strip() else _part_slug(title)
    return f"{safe_parent}-slice-{token}"


def _match_part_for_pid(parts: list[dict[str, Any]], parent_id: str, pid: str) -> dict[str, Any] | None:
    """Unambiguously match `pid` to a spec story/deferred part by stable ID or unique anchored slug.
    Never falls back to list index when slugs are ambiguous."""
    for p in parts:
        st_id = str(((p.get("story") or {}) if isinstance(p.get("story"), dict) else {}).get("id") or "")
        if st_id and pid == _stable_slice_id(parent_id, st_id, p["title"]):
            return p
    st_matches = [
        p for p in parts
        if (st_id := str(((p.get("story") or {}) if isinstance(p.get("story"), dict) else {}).get("id") or ""))
        and _slug_matches_pid(pid, _part_slug(st_id))
    ]
    if len(st_matches) == 1:
        return st_matches[0]
    exact_slug = [p for p in parts if _slug_matches_pid(pid, _part_slug(p["title"]))]
    if len(exact_slug) == 1:
        return exact_slug[0]
    return None


def _resolve_part_dependencies(
    parent_id: str,
    spec: dict[str, Any],
    split: bool,
    siblings: list[tuple[str, dict[str, Any]]],
    job_id: str,
    after: list[str],
) -> list[str]:
    ready = spec.get("ready_story") if isinstance(spec.get("ready_story"), dict) and not split else {}
    by_story: dict[str, str] = {str(k).strip().lower(): parent_id for k in (ready.get("id"), ready.get("title")) if k}
    for sid, rec in siblings:
        st = rec.get("story") if isinstance(rec.get("story"), dict) else {}
        for key in (st.get("id"), st.get("title"), rec.get("title")):
            if key:
                by_story.setdefault(str(key).strip().lower(), sid)
    needs: list[str] = []
    for raw_dep in after or []:
        dep_key = str(raw_dep or "").strip().lower()
        if not dep_key:
            continue
        target = by_story.get(dep_key)
        if target and target != job_id:
            needs.append(target)
        elif not target:
            # Never silently drop an unresolved dependency: record an explicit missing target so job_parts blocks execution.
            safe_dep = re.sub(r"[^A-Za-z0-9._-]+", "-", dep_key).strip("-")[:80] or "missing-dependency"
            needs.append(f"unresolved-{safe_dep}")
    return list(dict.fromkeys(needs))


def missing_part_title(parent_job: dict[str, Any], pid: str) -> str:
    """Best human-readable title for a missing part ID from `parent_job`'s spec/deferred parts, or `pid`."""
    parent_id = str(parent_job.get("job_id") or "")
    parts = deferred_parts(parent_job, split=bool(parent_job.get("split_parts")))
    matched = _match_part_for_pid(parts, parent_id, str(pid or ""))
    return matched["title"] if matched else pid


def reconcile_missing_parts(runtime: Path, parent_job: dict[str, Any]) -> list[str]:
    """Attempt automatic recovery of missing child job references on `parent_job` without creating duplicates.
    Runs under an exclusive lock; never reconstructs from an ambiguous match."""
    import fcntl
    runtime = Path(runtime)
    ids = [str(x) for x in (parent_job.get("deferred_job_ids") or []) if x]
    if not ids:
        return []
    folder = runtime / "jobs"
    folder.mkdir(parents=True, exist_ok=True)
    lock_path = folder / ".parts-reconcile.lock"
    with lock_path.open("a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            return _reconcile_missing_parts_locked(runtime, parent_job, ids)
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def _reconcile_missing_parts_locked(runtime: Path, parent_job: dict[str, Any], ids: list[str]) -> list[str]:
    from orchestrator import job_lineage
    find = job_lineage.finder(runtime)
    parent_id = str(parent_job.get("job_id") or "")
    spec = parent_job.get("spec") if isinstance(parent_job.get("spec"), dict) else {}
    split = bool(parent_job.get("split_parts"))
    folder = runtime / "jobs"
    aside = parent_job.get("parts_set_aside") if isinstance(parent_job.get("parts_set_aside"), dict) else {}

    # Index existing children of THIS parent only by part_key, story id, and normalized title.
    by_part_key: dict[str, str] = {}
    by_story_id: dict[str, str] = {}
    by_title: dict[str, str] = {}
    known_siblings: dict[str, dict[str, Any]] = {}
    for scan_dir in (folder, folder / "archive"):
        if not scan_dir.is_dir():
            continue
        for p in sorted(scan_dir.glob("*.json")):
            try:
                rec = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(rec, dict):
                continue
            if job_lineage.parent_id(rec) == parent_id or rec.get("deferred_from") == parent_id:
                jid = str(rec.get("job_id") or p.stem)
                known_siblings.setdefault(jid, rec)
                if rec.get("part_key"):
                    by_part_key.setdefault(str(rec["part_key"]), jid)
                if rec.get("title"):
                    by_title.setdefault(_title_key(rec["title"]), jid)
                st_id = str(((rec.get("story") or {}) if isinstance(rec.get("story"), dict) else {}).get("id") or "")
                if st_id:
                    by_story_id.setdefault(st_id.lower(), jid)

    for pid in ids:
        found = find(pid)
        if isinstance(found, dict):
            known_siblings.setdefault(str(found.get("job_id") or pid), found)

    parts = deferred_parts(parent_job, split=split)
    updated_ids: list[str] = []
    recreated: list[tuple[str, dict[str, Any], list[str]]] = []
    changed = False
    for pid in ids:
        if pid in aside or find(pid) is not None:
            updated_ids.append(pid)
            continue
        matched_part = _match_part_for_pid(parts, parent_id, pid)
        remapped = None
        if matched_part:
            st = matched_part.get("story") if isinstance(matched_part.get("story"), dict) else {}
            st_id = str(st.get("id") or "")
            if st_id and parent_id:
                remapped = by_part_key.get(f"{parent_id}:{st_id}") or by_story_id.get(st_id.lower())
            if not remapped:
                remapped = by_title.get(_title_key(matched_part["title"]))
        if remapped:
            updated_ids.append(remapped)
            changed = True
            continue
        if matched_part and job_lineage.SAFE_ID.fullmatch(pid):
            folder.mkdir(parents=True, exist_ok=True)
            st = matched_part.get("story") if isinstance(matched_part.get("story"), dict) else {}
            criteria = st.get("acceptance_criteria") or []
            title = matched_part["title"]
            description = (
                f"# Deferred Slice: {title}\n\n{matched_part['summary']}\n\n"
                + ("Done when:\n" + "".join(f"- {c}\n" for c in criteria) + "\n" if criteria else "")
                + f"Deferred from job `{parent_id}` ({parent_job.get('title')}).\n"
            )
            now_s = datetime.now().isoformat(timespec="seconds")
            record: dict[str, Any] = {
                "job_id": pid,
                "type": "epic",
                "title": title,
                "summary": matched_part["summary"],
                "status": "backlog",
                "parent_job_id": parent_id,
                "deferred_from": parent_id,
                "feature": parent_job.get("feature") or None,
                "description": description,
                "external_links": list(parent_job.get("external_links") or []),
                "created_at": now_s,
                "updated_at": now_s,
            }
            if st:
                record["story"] = st
                if st.get("id") and parent_id:
                    record["part_key"] = f"{parent_id}:{st['id']}"
            recreated.append((pid, record, list(matched_part.get("after") or [])))
            known_siblings[pid] = record
            by_title.setdefault(_title_key(title), pid)
            updated_ids.append(pid)
            continue
        updated_ids.append(pid)

    all_siblings = list(known_siblings.items())
    for pid, record, after in recreated:
        deps = _resolve_part_dependencies(parent_id, spec, split, all_siblings, pid, after)
        if deps:
            record["depends_on"] = deps
        private_files.write_json(folder / f"{pid}.json", record, indent=2)

    if changed:
        parent_job["deferred_job_ids"] = list(dict.fromkeys(updated_ids))
    return parent_job.get("deferred_job_ids") or []


def create_deferred_backlog_jobs(runtime: Path, parent_job: dict[str, Any], split: bool = False) -> list[str]:
    """Turn the parts a job leaves for later (`deferred_parts`) into waiting backlog jobs (`status: "backlog"`), each
    linked to the job (`parent_job_id`, and `deferred_from` for computers that predate it), carrying its story and the
    sibling jobs it depends on (`depends_on`: the job itself when it waits for the job's own first story). The job
    records the story it builds itself (`story`). Running it again makes nothing new.

    Like approved Epics, waiting backlog jobs never count as 'needs you' or send notifications,
    and sit ready in the Backlog filter until the person chooses to plan them.
    """
    runtime = Path(runtime)
    reconcile_missing_parts(runtime, parent_job)
    parts = deferred_parts(parent_job, split)
    if not parts:
        return []
    from orchestrator import job_lineage
    above = job_lineage.ancestors(runtime, parent_job)
    scoped = nonproduction_kind(runtime, parent_job)   # a part is planned as production work: never under a mockup or tests job
    if len(above) >= MAX_LEVELS - 1 or scoped:  # kept on the job until the person decides each one
        parent_job["parts_refused"] = (
            f"This is a {scoped} job, or part of one, so what it leaves for later can't become parts of it: they would change "
            "the product. Decide each: a separate job, or drop it."
            if scoped else f"This job is already {len(above) + 1} levels down, so what it leaves for later "
                           "can't become parts of their own. Decide each: a separate job, or drop it.")
        known = {_title_key(u.get("title")): u for u in parent_job.get("unplaced_parts") or [] if isinstance(u, dict)}
        parent_job["unplaced_parts"] = [known.get(_title_key(p["title"])) or {"title": p["title"], "story": p.get("story") or {}, "state": "open"}
                                        for p in parts]   # a re-plan keeps decisions already made
        return list(parent_job.get("deferred_job_ids") or [])
    # A part that repeats a job above it is the same work again: it isn't made.
    taken = {_title_key(t) for a in [parent_job, *above] for t in (a.get("title"), (a.get("story") or {}).get("title")) if t}
    if split:
        taken.discard(_title_key(parent_job.get("title")))
    parts = [p for p in parts if _title_key(p["title"]) not in taken]
    parent_id = str(parent_job.get("job_id") or "")
    spec = parent_job.get("spec") if isinstance(parent_job.get("spec"), dict) else {}
    if not split and any(p["story"] for p in parts) and isinstance(spec.get("ready_story"), dict) and not parent_job.get("story"):
        parent_job["story"] = _story_ref(spec["ready_story"])

    folder = runtime / "jobs"
    folder.mkdir(parents=True, exist_ok=True)
    find = job_lineage.finder(runtime)
    existing_ids = list(parent_job.get("deferred_job_ids") or [])
    existing_titles: set[str] = set()
    existing_story_ids: set[str] = set()
    existing_siblings: dict[str, dict[str, Any]] = {}
    for path in folder.glob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                continue
            cand_parent = job_lineage.parent_id(data)
            if cand_parent == parent_id or data.get("deferred_from") == parent_id:
                jid = str(data.get("job_id") or path.stem)
                existing_siblings[jid] = data
                if data.get("status") == "backlog":
                    existing_titles.add(_title_key(data.get("title")))
                    if jid not in existing_ids:
                        existing_ids.append(jid)
                st_id = str(((data.get("story") or {}) if isinstance(data.get("story"), dict) else {}).get("id") or "")
                if st_id:
                    existing_story_ids.add(st_id.lower())
            elif not cand_parent and data.get("status") == "backlog":
                existing_titles.add(_title_key(data.get("title")))
        except (OSError, json.JSONDecodeError):
            continue
    for eid in existing_ids:
        resolved = find(str(eid))
        if isinstance(resolved, dict):
            existing_siblings.setdefault(str(eid), resolved)
            if resolved.get("title"):
                existing_titles.add(_title_key(resolved["title"]))
            st_id = str(((resolved.get("story") or {}) if isinstance(resolved.get("story"), dict) else {}).get("id") or "")
            if st_id:
                existing_story_ids.add(st_id.lower())

    now = datetime.now()
    made: list[tuple[str, dict[str, Any], list[str]]] = []
    for part in parts[:10]:
        title = part["title"]
        st = part["story"] if isinstance(part.get("story"), dict) else {}
        st_id = str(st.get("id") or "")
        if _title_key(title) in existing_titles or (st_id and st_id.lower() in existing_story_ids):
            continue
        base_id = _stable_slice_id(parent_id, st_id, title)
        job_id, n = base_id, 2
        while ((folder / f"{job_id}.json").exists() or any(job_id == m[0] for m in made)):
            job_id, n = f"{base_id}-{n}", n + 1
        criteria = st.get("acceptance_criteria") or []
        description = (f"# Deferred Slice: {title}\n\n{part['summary']}\n\n"
                       + ("Done when:\n" + "".join(f"- {c}\n" for c in criteria) + "\n" if criteria else "")
                       + f"Deferred from job `{parent_id}` ({parent_job.get('title')}).\n")
        record = {
            "job_id": job_id,
            "type": "epic",
            "title": title,
            "summary": part["summary"],
            "status": "backlog",
            "parent_job_id": parent_id,
            "deferred_from": parent_id,
            "feature": parent_job.get("feature") or None,
            "description": description,
            "external_links": list(parent_job.get("external_links") or []),
            "created_at": now.isoformat(timespec="seconds"),
            "updated_at": now.isoformat(timespec="seconds"),
        }
        if st:
            record["story"] = st
            if st_id and parent_id:
                record["part_key"] = f"{parent_id}:{st_id}"
                existing_story_ids.add(st_id.lower())
        made.append((job_id, record, part["after"]))
        existing_titles.add(_title_key(title))

    # Resolve dependencies across BOTH existing siblings and newly created siblings (never dropping unresolved ones).
    all_siblings = list(existing_siblings.items()) + [(jid, rec) for jid, rec, _ in made]
    for job_id, record, after in made:
        needs = _resolve_part_dependencies(parent_id, spec, split, all_siblings, job_id, after)
        if needs:
            record["depends_on"] = needs
        private_files.write_json(folder / f"{job_id}.json", record, indent=2)

    created = list(dict.fromkeys(existing_ids + [job_id for job_id, _, _ in made]))
    parent_job["deferred_job_ids"] = created
    if made and not parent_job.get("outcome_base"):
        base = outcome_base(runtime.parent, parent_job)
        if base:
            parent_job["outcome_base"] = base  # the code before any part: the final review diffs the whole job from here
    return created


def parts_in_order(spec: dict[str, Any] | None, split: bool = False) -> list[dict[str, Any]]:
    """The parts a request breaks into, numbered as the job will show them: the ready story first (the job builds it
    itself, unless it is split), then the rest. Each is {number, story, needs (part numbers), when}: "now", "later",
    "alongside" or "after" (waiting for `needs`). [] for a single outcome."""
    spec = spec if isinstance(spec, dict) else {}
    stories = [st for st in spec.get("stories") or [] if isinstance(st, dict) and st.get("title")]
    if len(stories) < 2:
        return []
    ready_id = (spec.get("ready_story") or {}).get("id") or stories[0].get("id")
    ordered = stories if split else sorted(stories, key=lambda st: st.get("id") != ready_id)
    number = {}
    for n, st in enumerate(ordered, start=1):
        for key in (st.get("id"), st.get("title")):
            if key:
                number[str(key).strip().lower()] = n
    parts = []
    for n, st in enumerate(ordered, start=1):
        needs = sorted({number[d.strip().lower()] for d in st.get("depends_on") or [] if d.strip().lower() in number} - {n})
        when = ("later" if st.get("slice") == "Later" else "after" if needs else "now" if n == 1 and not split else "alongside")
        parts.append({"number": n, "story": st, "needs": needs, "when": when})
    return parts


def scope_message(spec: dict[str, Any] | None, split: bool = False) -> str:
    """At plan review, how many parts this is and how they'll run, before any is planned: "This is 3 parts. Part 1 is
    planned now; Part 2 can start alongside it; Part 3 waits for Part 1." "" for a single outcome."""
    parts = parts_in_order(spec, split)
    if not parts:
        return ""
    phrase = {"later": "is planned for later", "now": "is planned now",
              "alongside": "can start straight away" if split else "can start alongside it"}
    said = [f"Part {p['number']} waits for " + " and ".join(f"Part {d}" for d in p["needs"]) if p["when"] == "after"
            else f"Part {p['number']} {phrase[p['when']]}" for p in parts]
    return f"This is {len(parts)} parts. " + "; ".join(said) + "."


def name_the_outcome(plan: dict[str, Any], spec: dict[str, Any] | None) -> dict[str, Any]:
    """A request that breaks into parts is still one job about the whole outcome: the job keeps the outcome's title
    (the spec's), and its summary says it builds Part 1 of N, so nobody (the person, the architect) reads the plan of
    Part 1 as the whole request cut down. Unchanged for a single outcome. In place; returns the plan."""
    parts = parts_in_order(spec)
    if not parts or not isinstance(plan, dict):
        return plan
    if (spec or {}).get("title"):
        plan["title"] = spec["title"]
    first = str(parts[0]["story"].get("title") or "").strip()
    summary = str(plan.get("summary") or "").strip()
    if not summary.startswith("Part 1 of"):
        plan["summary"] = f"Part 1 of {len(parts)}: {first}." + (f" {summary}" if summary else "")
    return plan


def parts_block(spec: dict[str, Any] | None) -> str:
    """For the architect's review: the parts the request breaks into, so the plan of Part 1 is judged as Part 1 of an
    agreed sequence, not as the request cut down. "" for a single outcome."""
    parts = parts_in_order(spec)
    if not parts:
        return ""
    lines = ["### THE PARTS THIS REQUEST BREAKS INTO ###",
             "The request is the whole outcome; the plan below builds only Part 1. The other parts are not dropped: when "
             "the plan is approved each becomes a waiting part of this job, planned later against the code as it is then, "
             "and the job is complete only when every part is done and they are verified together. Judge the plan as "
             "Part 1 of this sequence, and say if the sequence itself is wrong (a part missing, out of order, or too big).",
             scope_message(spec)]
    for p in parts:
        st = p["story"]
        owns = f"owns {', '.join(st.get('covers') or [])}" if st.get("covers") else "owns no requirement"
        waits = f"; waits for {', '.join(f'Part {d}' for d in p['needs'])}" if p["needs"] else ""
        lines.append(f"- Part {p['number']}: {st.get('title')} ({st.get('slice') or 'Next'}; {owns}{waits})")
    return "\n".join(lines) + "\n"


def outcome_base(root: Path, job: dict[str, Any]) -> str:
    """The commit a job's parts start from: its base branch now (before any part is merged), "" when git can't say."""
    import subprocess
    base = str(job.get("base_branch") or "")
    if not base:
        try:
            base = str(json.loads((root / ".orchestrator" / "project.json").read_text(encoding="utf-8")).get("base_branch") or "")
        except (OSError, ValueError):
            base = ""
    for ref in [r for r in (base, "HEAD") if r]:
        try:
            done = subprocess.run(["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], cwd=root,
                                  capture_output=True, text=True, timeout=15)
        except (OSError, subprocess.SubprocessError):
            return ""
        if done.returncode == 0 and done.stdout.strip():
            return done.stdout.strip()
    return ""


def part_refusal(runtime: Path, job: dict[str, Any]) -> str:
    """Why `job` can't take a new required part, or "" when it can (outcome-first A.4: newly found work)."""
    from orchestrator import job_lineage, job_parts
    if str(job.get("status") or "") == "discarded":
        return "It was discarded: new work is a separate job."
    # Finished means the whole outcome, not its own build: a job whose Part 1 is built (and archived) while other parts
    # are open is still in progress and can take a required part.
    if job_parts.outcome_done(job, job_lineage.finder(Path(runtime))) or (
            not job_parts.has_parts(job) and (job.get("archived") or str(job.get("status") or "") == "archived")):
        return "It's finished, and stays finished: new work is a follow-up."
    if kind := nonproduction_kind(runtime, job):
        return f"It's a {kind} job, or part of one, so nothing under it may change the product: new work is a separate job."
    if len(job_lineage.ancestors(Path(runtime), job)) >= MAX_LEVELS - 1:
        return f"It's already {MAX_LEVELS} levels down, so it can't have parts of its own."
    return ""


def nonproduction_kind(runtime: Path, job: dict[str, Any]) -> str:
    """"tests-only" or "mockup-only" when `job`, or a job it is part of, is a non-production job (every spelling
    job_scope enforces: coverage, test-audit, design, feature-design), so nothing under it may change the product; ""
    otherwise."""
    from orchestrator import job_lineage, job_scope
    for record in [job, *job_lineage.ancestors(Path(runtime), job, max_depth=8)]:
        kind = str(record.get("type") or "")
        if kind in job_scope.TEST_TYPES:
            return "tests-only"
        if kind in job_scope.DESIGN_TYPES:
            return "mockup-only"
    return ""


def add_required_part(runtime: Path, parent_job: dict[str, Any], title: str, summary: str) -> str:
    """Work the person decided is needed for `parent_job`'s outcome (A.4): their decision amends its scope on record (a new
    requirement, `added_by: person`, so final verification runs again) and a new part owns it. A job without parts yet
    becomes its own Part 1 first, owning its requirements. The part waits for that Part 1 while it's being built (one
    folder, one branch). Returns the part's id; the caller saves `parent_job`."""
    spec = parent_job["spec"] = parent_job.get("spec") if isinstance(parent_job.get("spec"), dict) else {}
    reqs = spec["functional_requirements"] = spec.get("functional_requirements") if isinstance(spec.get("functional_requirements"), list) else []
    taken = {int(m.group(1)) for r in reqs if isinstance(r, dict) and (m := re.fullmatch(r"R-(\d+)", str(r.get("id") or "")))}
    rid = f"R-{max(taken, default=0) + 1}"
    reqs.append({"id": rid, "text": title[:300], "added_by": "person", "added_at": datetime.now().isoformat(timespec="seconds")})
    from orchestrator import job_parts
    if not job_parts.has_parts(parent_job) and not parent_job.get("story"):
        parent_job["story"] = {"id": "own", "title": parent_job.get("title") or "", "slice": "Now",
                               "covers": [str(r.get("id")) for r in reqs if isinstance(r, dict) and r.get("id") and r.get("id") != rid]}
    waits = [str(parent_job.get("job_id"))] if parent_job.get("story") and str(parent_job.get("status") or "") != "completed" else []
    description = (f"# Part: {title}\n\n{summary}\n\nAdded to `{parent_job.get('job_id')}` ({parent_job.get('title')}) as {rid}: "
                   "the person decided it is needed for that job's outcome.\n")
    return add_fix_part(runtime, parent_job, title, summary, [title], covers=[rid], depends_on=waits, description=description)


def add_fix_part(runtime: Path, parent_job: dict[str, Any], title: str, problem: str, criteria: list[str],
                 covers: list[str] | None = None, depends_on: list[str] | None = None, description: str = "") -> str:
    """A new part of `parent_job` that fixes what final verification found (decision: a failure is fixed by a part,
    never by a builder run on the job itself). It waits for nothing and is planned like any ready part. Returns its id;
    the caller saves `parent_job`. `covers`, `depends_on` and `description`: a required part instead (add_required_part)."""
    runtime = Path(runtime)
    folder = runtime / "jobs"
    folder.mkdir(parents=True, exist_ok=True)
    now = datetime.now()
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:30] or "fix"
    job_id, n = f"{now:%Y%m%d-%H%M%S}-slice-{slug}", 2
    while (folder / f"{job_id}.json").exists():
        job_id, n = f"{now:%Y%m%d-%H%M%S}-slice-{slug}-{n}", n + 1
    criteria = [c for c in criteria if c][:8] or ["The job's final verification passes."]
    record = {
        "job_id": job_id, "type": "epic", "title": title[:80], "summary": problem[:400], "status": "backlog",
        "parent_job_id": parent_job.get("job_id"), "deferred_from": parent_job.get("job_id"),
        "feature": parent_job.get("feature") or None,
        "story": {"id": f"{'part' if covers else 'fix'}-{job_id[-6:]}", "title": title[:80], "slice": "Next", "covers": list(covers or []),
                  "acceptance_criteria": criteria},
        "description": (description or f"# Fix: {title}\n\nFinal verification of `{parent_job.get('job_id')}` ({parent_job.get('title')}) found:\n\n"
                        f"{problem}\n\n") + "Done when:\n" + "".join(f"- {c}\n" for c in criteria),
        **({"depends_on": list(depends_on)} if depends_on else {}),
        "created_at": now.isoformat(timespec="seconds"), "updated_at": now.isoformat(timespec="seconds"),
    }
    private_files.write_json(folder / f"{job_id}.json", record, indent=2)
    parent_job["deferred_job_ids"] = list(parent_job.get("deferred_job_ids") or []) + [job_id]
    return job_id


def _criterion_tokens(text: str) -> set[str]:
    words = [w.lower() for w in re.findall(r"[A-Za-z0-9]+", text or "")]
    return {reuse_brief._stem(w) for w in words if len(w) >= 3 and w not in _STOP_WORDS and w not in reuse_brief.STOP}


_WEAKENING_RE = re.compile(
    r"\b(?:optional|optionally|if possible|when possible|best[- ]effort|stub|placeholder|mock only|report[- ]only|log only|defer|skipped?)\b",
    re.I,
)
_NUMBER_RE = re.compile(r"\b\d+(?:\.\d+)?\b")


_ANTONYM_PAIRS = (
    ("preserve", "delete"),
    ("preserve", "remove"),
    ("keep", "remove"),
    ("keep", "delete"),
    ("retain", "purge"),
    ("retain", "delete"),
    ("enable", "disable"),
    ("allow", "block"),
    ("encrypt", "plaintext"),
    ("require", "skip"),
    ("include", "exclude"),
    ("save", "discard"),
)


def _meaning_weakened(baseline_text: str, revised_text: str) -> str:
    """Detect when a requirement or criterion retains its ID/topic while weakening or inverting its meaning."""
    base_clean = str(baseline_text or "").strip()
    rev_clean = str(revised_text or "").strip()
    if not base_clean or not rev_clean:
        return ""
    if base_clean.lower() == rev_clean.lower():
        return ""
    base_low = base_clean.lower()
    rev_low = rev_clean.lower()
    for pos_word, neg_word in _ANTONYM_PAIRS:
        if (re.search(rf"\b{pos_word}\b", base_low) and re.search(rf"\b{neg_word}\b", rev_low)) or (
            re.search(rf"\b{neg_word}\b", base_low) and re.search(rf"\b{pos_word}\b", rev_low)
        ):
            return f"inverted or contradicted requirement meaning ({pos_word} vs {neg_word})"
    if _WEAKENING_RE.search(rev_clean) and not _WEAKENING_RE.search(base_clean):
        return "introduces optional/stub/best-effort weakening"
    base_nums = set(_NUMBER_RE.findall(base_clean))
    rev_nums = set(_NUMBER_RE.findall(rev_clean))
    if base_nums and not (base_nums <= rev_nums):
        return f"changed or dropped numeric constraint(s) {', '.join(sorted(base_nums - rev_nums))}"
    base_tokens = _criterion_tokens(base_clean)
    rev_tokens = _criterion_tokens(rev_clean)
    if base_tokens:
        overlap = len(base_tokens & rev_tokens) / len(base_tokens)
        if overlap < 0.5:
            return "altered or omitted core requirement terms"
    return ""


# Violations that are the plan reducing or breaking what was asked for (as opposed to losing a requirement along the way).
_SCOPE_MARKERS = ("substitutes a simpler deliverable", "deferred without an assigned part", "introduces excluded non-goal",
                  "violates explicit constraint")


def _quoted(text: str) -> str:
    """The requirement text a violation message quotes (between its first and last quote), or the whole message."""
    first, last = text.find("'"), text.rfind("'")
    return text[first + 1:last] if 0 <= first < last else text


_REQUIREMENT_ID_RE = re.compile(r"\b[A-Z]{1,4}-\d+\b")
REPLAN_KINDS = ("drift", "feasibility", "scope")


def violation_requirement_ids(text: str) -> list[str]:
    """The requirement ids a violation message names (before it quotes the requirement's text)."""
    return list(dict.fromkeys(_REQUIREMENT_ID_RE.findall(str(text).split("'", 1)[0])))


def describe_replan_stop(violations: list[str], job: dict[str, Any] | None) -> dict[str, Any]:
    """A re-plan that still changes approved requirements, as the job records it (`job["replan_stop"]`). Each violation is one of:

    - "feasibility": the requirement stays valid but needs something that isn't available. Only a stated association counts: an
      unresolved external prerequisite whose review finding names the requirement id (`requirement_ids`, or the id in its text).
      Correcting the plan can't conjure it, so the requirement is kept, blocked, and what it waits on is named.
    - "scope": the plan reduced or broke what was asked for (a simpler deliverable, a deferral nobody approved, a non-goal).
      Only the person can authorise that.
    - "drift": the planner lost or reworded a requirement. The plan needs correcting, not the person.

    A prerequisite that merely shares words with the requirement is recorded as `suggested` and decides nothing: two requirements
    about the same asset can have different blockers.
    """
    from orchestrator import blockers
    prereqs = blockers.unresolved_external_prerequisites(job) if isinstance(job, dict) else []
    items: list[dict[str, Any]] = []
    for violation in violations:
        text = str(violation)
        ids = violation_requirement_ids(text)
        stated = [p for p in prereqs if ids and set(ids) & set(p.get("requirement_ids") or [])]
        wanted = _criterion_tokens(_quoted(text))
        suggested = [p for p in prereqs if p not in stated and len(wanted & _criterion_tokens(p["summary"])) >= 2]
        kind = "feasibility" if stated else "scope" if any(m in text.lower() for m in _SCOPE_MARKERS) else "drift"
        items.append({"text": text, "requirement_ids": ids, "kind": kind,
                      "waits_on": [{"id": p["id"], "summary": p["summary"]} for p in stated],
                      "suggested": [{"id": p["id"], "summary": p["summary"]} for p in suggested]})
    return {"at": datetime.now().isoformat(timespec="seconds"), "items": items}


def replan_stop(job: dict[str, Any] | None) -> dict[str, Any] | None:
    """The job's re-plan stop as it stands now: what was recorded, with a requirement that waited on a prerequisite counted as
    drift once that prerequisite is resolved (the plan then needs correcting). A job saved before the stop was structured
    (`plan.replan_violations`) is read the same way."""
    if not isinstance(job, dict):
        return None
    stop = job.get("replan_stop") if isinstance(job.get("replan_stop"), dict) else None
    if stop is None:
        legacy = (job.get("plan") or {}).get("replan_violations") if isinstance(job.get("plan"), dict) else None
        if not legacy:
            return None
        stop = describe_replan_stop([str(v) for v in legacy], job)
    from orchestrator import blockers
    open_ids = {p["id"] for p in blockers.unresolved_external_prerequisites(job)}
    items = []
    for item in stop.get("items") or []:
        if isinstance(item, dict):
            kind = item.get("kind")
            if kind == "feasibility" and not any(w.get("id") in open_ids for w in item.get("waits_on") or []):
                kind = "drift"
            items.append({**item, "kind": kind if kind in REPLAN_KINDS else "drift"})
    if not items:
        return None
    # A stop recorded by a check that has since been corrected: if the set-aside re-plan passes today's rules, nothing is wrong with
    # it. The plan needs running again, not a decision, so it reads as plan work (and says why).
    if job.get("rejected_candidates") and replay_rejected_candidate(job)["would_pass"] is True:
        return {**stop, "items": [{**item, "kind": "drift", "waits_on": []} for item in items], "superseded": True}
    return {**stop, "items": items}


def replan_stop_action(job: dict[str, Any] | None) -> str:
    """What a re-plan stop needs, which decides the job's state, whether it is a question and the one action offered:
    "decision" (a scope change only the person can authorise), "prerequisite" (something unavailable must be resolved),
    "correction" (the plan needs another go: Retry planning) or "" (no stop)."""
    stop = replan_stop(job)
    kinds = {item["kind"] for item in (stop or {}).get("items") or []}
    return "decision" if "scope" in kinds else "prerequisite" if "feasibility" in kinds else "correction" if kinds else ""


def replan_stop_message(stop: dict[str, Any]) -> str:
    """The text a job is left with when a re-plan still changes approved requirements: which requirements, then what each kind
    needs. Nothing here reduces the job: a blocked requirement stays required."""
    items = stop.get("items") or []
    kinds = {item["kind"] for item in items}
    lines = ["Mid-execution replan cannot silently alter approved product requirements:\n- " + "\n- ".join(i["text"] for i in items)]
    if "feasibility" in kinds:
        waits = "; ".join(dict.fromkeys(w["summary"] for i in items for w in i["waits_on"]))
        lines.append("Blocked, not dropped: these requirements are still required and wait on something that isn't available yet"
                     + (f" ({waits})" if waits else "") + ". Nothing was reduced; once it is available, confirm it and planning continues.")
    if "scope" in kinds:
        lines.append("The plan reduced what was asked for. Confirm whether to change these requirements or keep the original acceptance criteria.")
    if "drift" in kinds:
        lines.append("Planning kept drifting from these after a focused correction. The approved requirements are unchanged: Retry planning.")
        maybe = "; ".join(dict.fromkeys(w["summary"] for i in items if i["kind"] == "drift" for w in i["suggested"]))
        if maybe:
            lines.append(f"A review noted something that may be related, but didn't tie it to these requirements: {maybe}.")
    return "\n".join(lines)


def restore_canonical_requirements(spec: dict[str, Any] | None, job: dict[str, Any] | None) -> list[str]:
    """Put an approved requirement back to its approved text when a re-planned spec dropped or weakened it.

    The requirements the person approved are the job's intent baseline, and a correction to the plan changes how the work is
    done, not what was asked for. A spec that was re-synthesised from scratch can lose or reword one; that is repaired here
    in place, so only a plan that really fails to deliver the requirement is held back: a restored requirement is remembered on
    the spec (`restored_requirement_ids`), and `validate_replan_invariants` still reports it until the plan itself addresses it.
    Waived requirements are left as they are. Returns one line per requirement restored, for the run log."""
    if not isinstance(spec, dict) or not isinstance(job, dict):
        return []
    base = effective_intent_baseline(job)
    base_reqs = [r for r in (base.get("requirements") or []) if isinstance(r, dict) and r.get("id")]
    if not base_reqs:
        return []
    waived = {str(x) for x in (base.get("waived_ids") or [])}
    current = spec.setdefault("functional_requirements", [])
    if not isinstance(current, list):
        return []
    by_id = {str(r.get("id")): r for r in current if isinstance(r, dict) and r.get("id")}
    restored: list[str] = []
    for approved in base_reqs:
        rid, text = str(approved["id"]), str(approved.get("text") or "")
        if rid in waived:
            continue
        now = by_id.get(rid)
        if now is None:
            current.append({"source": "approved_requirement", **approved})  # the baseline keeps no source; a spec's requirement has one
            restored.append(f"{rid}: put back, it was dropped. Approved: '{text}'")
            _remember_restored(spec, rid)
        elif _meaning_weakened(text, str(now.get("text") or "")):
            was = str(now.get("text") or "")
            now["text"] = text
            restored.append(f"{rid}: restored to its approved text. Approved: '{text}' Re-planned as: '{was}'")
            _remember_restored(spec, rid)
    return restored


def _remember_restored(spec: dict[str, Any], rid: str) -> None:
    ids = [str(x) for x in (spec.get("restored_requirement_ids") or [])]
    if rid not in ids:
        spec["restored_requirement_ids"] = [*ids, rid]


_ID_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9-])([A-Z]{1,4}-\d+)(?![A-Za-z0-9-])")
# A clause that says what something is NOT ("blocked follow-up; not R-1/R-3"): the ids in it are named to exclude them.
_NEGATED_CLAUSE_RE = re.compile(r"\b(?:not|never|excluding|except|other than|apart from|separate from|unrelated to|rather than|instead of)\b[^;.)\]]*", re.I)


def ids_named(text: Any, *, negated: bool = False) -> set[str]:
    """The requirement ids a text names: whole ids only (R-1 is not R-10, nor the R-1 inside FR-1), and not the ones a "not R-1"
    clause names to exclude them. With `negated`, the ids that clause excludes instead."""
    text = str(text or "")
    if negated:
        return {i for clause in _NEGATED_CLAUSE_RE.findall(text) for i in _ID_TOKEN_RE.findall(clause)}
    return set(_ID_TOKEN_RE.findall(_NEGATED_CLAUSE_RE.sub(" ", text)))


def task_requirement_ids(task: Any, *, stated_only: bool = False) -> set[str]:
    """The requirement ids one task is assigned: stated (`covers`, `requirement_ids`, `satisfies`) or named in its title,
    description or criteria (not with `stated_only`: a task that merely mentions an id isn't claiming it)."""
    if not isinstance(task, dict):
        return set()
    ids: set[str] = set()
    for key in ("covers", "requirement_ids", "satisfies"):
        value = task.get(key)
        ids |= {str(x).strip() for x in (value if isinstance(value, list) else [value]) if str(x or "").strip()}
    if stated_only:
        return ids
    ids |= ids_named(" ".join([str(task.get("title") or ""), str(task.get("description") or ""),
                               *[str(c.get("text") if isinstance(c, dict) else c) for c in task.get("acceptance_criteria") or []]]))
    return ids


def task_assigned_ids(plan: dict[str, Any] | None) -> set[str]:
    """The requirement ids the plan's own tasks are assigned (see `task_requirement_ids`)."""
    ids: set[str] = set()
    for task in (plan or {}).get("tasks") or []:
        ids |= task_requirement_ids(task)
    return ids


def deferral_findings(plan: dict[str, Any] | None, job: dict[str, Any] | None = None,
                      baseline: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Every approved requirement a deferred entry of the plan names or resembles, and what that means:

    - "violation": the entry names the requirement by id, and nothing in the plan is assigned it (no part, no task).
    - "assigned": it names the requirement, but the plan assigns it to a task or part: the entry is stale and the plan builds it.
    - "possible": the entry only shares words with it. Never enforced: words are not ownership, and two requirements about the
      same asset are different requirements.
    Each finding says which entry (`entry_index`, `entry`), which requirement, the `rule` that matched and the shared `words`."""
    plan = plan if isinstance(plan, dict) else {}
    eff_base = baseline if isinstance(baseline, dict) else (effective_intent_baseline(job) if isinstance(job, dict) else {})
    reqs = [r for r in (eff_base.get("requirements") or []) if isinstance(r, dict) and r.get("id")]
    waived = {str(x) for x in (eff_base.get("waived_ids") or [])}
    in_parts = {str(c) for p in ((job or {}).get("parts") or []) if isinstance(p, dict) for c in (p.get("covers") or [])} \
        | {str(c) for c in (((job or {}).get("story") or {}).get("covers") or [])}
    in_tasks = task_assigned_ids(plan)
    found: list[dict[str, Any]] = []
    for index, item in enumerate(plan.get("deferred") or []):
        entry = str(item.get("id") or item.get("text") or item) if isinstance(item, dict) else str(item)
        named = ids_named(entry)
        if isinstance(item, dict):
            named |= {str(x) for key in ("covers", "requirement_ids") for x in (item.get(key) or []) if x}
        for r in reqs:
            rid = str(r["id"])
            if rid in waived:
                continue
            base = {"requirement_id": rid, "entry_index": index, "entry": entry}
            if rid in named:
                status = "assigned" if (rid in in_tasks or rid in in_parts) else "violation"
                found.append({**base, "status": status, "rule": "the entry names the requirement by id", "words": []})
            else:
                shared = sorted(_criterion_tokens(str(r.get("text") or "")) & _criterion_tokens(entry))
                if len(shared) >= 2 and rid not in in_tasks and rid not in in_parts and rid not in ids_named(entry, negated=True):
                    found.append({**base, "status": "possible", "rule": "shares words only (not enforced)", "words": shared[:6]})
    return found


def validate_replan_invariants(
    original_spec: dict[str, Any] | None,
    revised_plan: dict[str, Any],
    revised_spec: dict[str, Any] | None = None,
    *,
    baseline: dict[str, Any] | None = None,
    job: dict[str, Any] | None = None,
) -> list[str]:
    """Verify that a revision preserves the canonical intent baseline (requirements, meaning, ACs, constraints, scope).

    Allows implementation-approach changes when the requested outcome remains intact.
    Returns a list of violation messages (empty when safe).
    """
    if not isinstance(revised_plan, dict):
        return []
    eff_base = baseline if isinstance(baseline, dict) else (effective_intent_baseline(job) if isinstance(job, dict) else {})
    if not eff_base and not isinstance(original_spec, dict):
        return []

    base_reqs = eff_base.get("requirements") if eff_base.get("requirements") else (
        original_spec.get("functional_requirements") if isinstance(original_spec, dict) else []
    ) or []
    base_acs = eff_base.get("acceptance_criteria") if eff_base.get("acceptance_criteria") else (
        original_spec.get("acceptance_criteria") if isinstance(original_spec, dict) else []
    ) or []
    base_non_goals = eff_base.get("non_goals") if eff_base.get("non_goals") else (
        original_spec.get("non_goals") if isinstance(original_spec, dict) else []
    ) or []
    base_constraints = eff_base.get("constraints") or (
        original_spec.get("constraints") if isinstance(original_spec, dict) else []
    ) or []
    waived_ids = set(str(x) for x in (eff_base.get("waived_ids") or []))

    violations: list[str] = []
    if isinstance(revised_spec, dict):
        rev_reqs = {
            str(r.get("id")): r
            for r in (revised_spec.get("functional_requirements") or [])
            if isinstance(r, dict) and r.get("id")
        }
        for r in base_reqs:
            if not isinstance(r, dict) or not r.get("id"):
                continue
            rid = str(r["id"])
            if rid in waived_ids:
                continue
            if rid not in rev_reqs:
                violations.append(f"Approved requirement {rid} was dropped during replanning: '{r.get('text') or ''}'")
            else:
                reason = _meaning_weakened(str(r.get("text") or ""), str(rev_reqs[rid].get("text") or ""))
                if reason:
                    violations.append(f"Requirement {rid} retained its ID but changed/weakened its meaning ({reason}). "
                                      f"Approved: '{r.get('text') or ''}' Proposed: '{rev_reqs[rid].get('text') or ''}'")

    # Requirements deferred without an assigned part or approved/waived reason: only a deferred entry that names the requirement
    # by id counts, once per requirement, and not when the plan assigns it to a task or part.
    reported: set[str] = set()
    for finding in deferral_findings(revised_plan, job, eff_base):
        if finding["status"] == "violation" and finding["requirement_id"] not in reported:
            reported.add(finding["requirement_id"])
            violations.append(
                f"Requirement {finding['requirement_id']} was deferred without an assigned part or approved reason. "
                f"Deferred entry [{finding['entry_index']}] names it: '{finding['entry']}'. "
                f"Assign it to a task, or take it out of that entry.")

    # Substitution of a simpler deliverable (e.g., report-only / mockup-only / tests-only when baseline requires implementation).
    rev_scope = str(revised_plan.get("execution_scope") or "").strip().lower()
    base_scope = str((original_spec or {}).get("execution_scope") or "").strip().lower()
    if rev_scope in ("report-only", "mockup-only", "tests-only", "read-only") and base_scope not in ("report-only", "mockup-only", "tests-only", "read-only"):
        if base_reqs:
            violations.append(f"Revised plan substitutes a simpler deliverable ({rev_scope}) instead of delivering the requested outcome "
                              f"(approved scope: {base_scope or 'implementation'}; requirements: "
                              + ", ".join(str(r.get("id")) for r in base_reqs if isinstance(r, dict) and r.get("id"))[:160] + ").")

    combined_plan = _plan_text(revised_plan)
    covered_tokens = _criterion_tokens(combined_plan)

    # A requirement put back in the spec (restore_canonical_requirements) is only safe if the plan sets out to deliver it.
    restored_ids = {str(x) for x in ((revised_spec or {}).get("restored_requirement_ids") or [])}
    for r in base_reqs:
        rid = str(r.get("id") or "") if isinstance(r, dict) else ""
        if rid and rid in restored_ids and rid not in waived_ids:
            text = str(r.get("text") or "")
            tokens = _criterion_tokens(text)
            if tokens and len(tokens & covered_tokens) < max(1, (len(tokens) + 1) // 2):
                violations.append(f"Approved requirement {rid} is not delivered by the revised plan: '{text}'")

    # 1. Explicit acceptance criteria must still be represented and not weakened.
    rev_acs = [
        (ac.get("id") if isinstance(ac, dict) else None, ac.get("text") if isinstance(ac, dict) else str(ac))
        for ac in (revised_plan.get("acceptance_criteria") or (revised_spec or {}).get("acceptance_criteria") or [])
    ]
    for item in base_acs:
        if not isinstance(item, dict) or item.get("provenance") != "explicit":
            continue
        req_text = str(item.get("text") or "").strip()
        req_id = str(item.get("id") or "").strip()
        if req_id and req_id in waived_ids:
            continue
        req_tokens = _criterion_tokens(req_text)
        needed = max(1, (len(req_tokens) + 1) // 2)
        if req_tokens and len(req_tokens & covered_tokens) < needed:
            violations.append(f"Explicit acceptance criterion {req_id or ''} was dropped during replanning: '{req_text}'".strip())
        else:
            for r_ac_id, r_ac_text in rev_acs:
                if req_id and r_ac_id == req_id and (w_reason := _meaning_weakened(req_text, str(r_ac_text or ""))):
                    violations.append(f"Acceptance criterion {req_id} was weakened ({w_reason}). "
                                      f"Approved: '{req_text}' Proposed: '{r_ac_text or ''}'")

    # 2. Explicit non-goals & constraints must not be violated by the revised plan.
    violations += [f"Revised plan introduces excluded non-goal '{text}' (matched '{phrase}')."
                   for text, phrase in non_goal_violations(base_non_goals, revised_plan)]
    for c in base_constraints:
        c_text = str(c.get("text") if isinstance(c, dict) else c).strip()
        if re.search(r"\b(?:no|never|without|do not|must not)\b", c_text, re.I):
            for phrase in _meaningful_phrases(c_text):
                if _request_affirmatively_asks_for(combined_plan, phrase):
                    violations.append(f"Revised plan violates explicit constraint '{c_text}' (matched '{phrase}').")
                    break
    return list(dict.fromkeys(violations))   # the same finding once, however many entries or checks raised it


def replay_rejected_candidate(job: dict[str, Any]) -> dict[str, Any]:
    """The job's latest set-aside re-plan, checked again by today's rules with no AI call: what it deferred, what each entry
    means for each requirement, and whether it would now pass the approved-requirements check."""
    candidates = [c for c in (job.get("rejected_candidates") or []) if isinstance(c, dict) and isinstance(c.get("plan"), dict)]
    if not candidates:
        return {"candidate": None, "violations": [], "findings": [], "would_pass": None}
    plan = copy.deepcopy(candidates[-1]["plan"])
    spec = job.get("spec") if isinstance(job.get("spec"), dict) else None
    if spec is not None:
        merge_spec_into_plan(plan, copy.deepcopy(spec), {})   # as a re-plan does: a stale inherited deferral is reconciled
    violations = validate_replan_invariants(spec, plan, copy.deepcopy(spec) if spec else None, job=job)
    return {"candidate": {"at": candidates[-1].get("at"), "recorded_violations": candidates[-1].get("violations") or []},
            "deferred": [str(d) for d in plan.get("deferred") or []], "reconciled": plan.get("reconciled_deferrals") or [],
            "findings": deferral_findings(plan, job), "violations": violations, "would_pass": not violations}


def _plan_text(plan: dict[str, Any]) -> str:
    """A plan's summary, criteria and tasks as one text, for checking what it sets out to build."""
    parts = [str(plan.get("summary") or "")]
    for ac in plan.get("acceptance_criteria") or []:
        parts.append(ac.get("text", "") if isinstance(ac, dict) else str(ac))
    for task in plan.get("tasks") or []:
        if isinstance(task, dict):
            parts += [str(task.get("title") or ""), str(task.get("description") or "")]
            parts += [str(ac) for ac in task.get("acceptance_criteria") or []]
    return "\n".join(parts)


def non_goal_violations(non_goals: list[Any], plan: dict[str, Any]) -> list[tuple[str, str]]:
    """[(non-goal, matched phrase)] for each non-goal the plan sets out to build."""
    text, found = _plan_text(plan), []
    for ng in non_goals:
        ng_text = ng.get("text", "") if isinstance(ng, dict) else str(ng)
        for phrase in _meaningful_phrases(ng_text):
            if _request_affirmatively_asks_for(text, phrase):
                found.append((ng_text, phrase))
                break
    return found


# The one format a plan declares the files it creates in: `new_files`, a list of repo-relative paths, on the plan and on each task.
# Models spell it in other ways (the planner prompts used to give them no field at all); `declared_new_files` reads every
# spelling below and `canonical_new_files` rewrites the plan to the one format, so what is declared is judged the same way
# wherever it came from. A declaration covers exactly the paths it names, never a sibling or a directory.
NEW_FILE_KEYS = ("new_files", "creates", "create", "files_to_create", "new_file_paths", "created_files", "new_paths")
_NEW_MARK = re.compile(r"\s*[\(\[]\s*new(?:\s+file)?\s*[\)\]]\s*$|^\s*(?:new|create)\s*:\s*", re.I)


def _declared_path(item: Any) -> str:
    """A repo-relative path from one declaration: "a/b.py", "./a/b.py", "a/b.py (new)" or {"path": "a/b.py"}; "" for anything else."""
    if isinstance(item, dict):
        item = next((item.get(k) for k in ("path", "file", "name") if isinstance(item.get(k), str)), "")
    if not isinstance(item, str):
        return ""
    path = _NEW_MARK.sub("", item.strip()).strip().strip("`'\"").strip()
    path = repo_paths.clean(path)
    return path if path and not path.endswith("/") and not any(c in path for c in "*?<>|\n") else ""


def _declarations(holder: Any) -> set[str]:
    out: set[str] = set()
    if isinstance(holder, dict):
        for key in NEW_FILE_KEYS:
            value = holder.get(key)
            for item in value if isinstance(value, list) else [value] if isinstance(value, (str, dict)) else []:
                if path := _declared_path(item):
                    out.add(path)
    return out


def declared_new_files(plan: dict[str, Any], tasks: list[dict[str, Any]] | None = None) -> set[str]:
    """Every path the plan declares it creates, in whichever spelling (`NEW_FILE_KEYS`), on the plan or on any task."""
    found = _declarations(plan)
    for task in tasks if tasks is not None else plan.get("tasks") or []:
        found |= _declarations(task)
    return found


def canonical_new_files(plan: dict[str, Any]) -> dict[str, Any]:
    """Rewrite the plan's new-file declarations to the one format (`new_files`, sorted, repo-relative) on the plan and on each
    task, dropping the other spellings. Declares nothing that wasn't declared; returns the plan."""
    for holder in [plan, *[t for t in plan.get("tasks") or [] if isinstance(t, dict)]]:
        paths = sorted(_declarations(holder))
        for key in NEW_FILE_KEYS:
            holder.pop(key, None)
        if paths:
            holder["new_files"] = paths
    return plan


def _file_explicitly_declared_new(rel: str, plan: dict[str, Any], tasks: list[dict[str, Any]]) -> bool:
    """Validate new-file declarations individually per path (one new file never excuses another). A declaration in prose, as older
    plans made it, has to name the whole repo-relative path: "create frontend/config.py" says nothing about backend/config.py."""
    if repo_paths.clean(rel) in declared_new_files(plan, tasks):
        return True
    create_pat = re.compile(
        rf"(?i:\b(?:create|new file|add file|introduce)\b)[^\n]*?{repo_paths.pattern(rel)}"
    )
    texts = [f"{t.get('title') or ''} {t.get('description') or ''}" for t in tasks] + [str(plan.get("summary") or "")]
    return any(create_pat.search(text) for text in texts)


# A task that brings a new helper, component or abstraction into being, wherever it will live: new file or existing one.
_INTRODUCES_RE = re.compile(
    r"\b(?:add|create|introduce|implement|write|build)\b[^.;\n]{0,60}?\b(?:helpers?|utilit(?:y|ies)|utils?|functions?|methods?|"
    r"class(?:es)?|components?|services?|modules?|abstractions?|wrappers?|managers?|handlers?)\b",
    re.I,
)
_CALLERS_NEEDED = 2        # shared code: a plan has looked at this many of its callers, or all of them if there are fewer
_CONSUMER_FILE_LIMIT = 60  # candidate files read to confirm who imports a module: narrowed by name first, never the whole tree
_SKIPPED_DIRS = {"node_modules", "venv", ".venv", "__pycache__", "site-packages", "build", "dist"}


def _python_consumers(root: Path, rel: str) -> list[str]:
    """Project source (not tests) that imports the module at `rel`, found by narrowing on the module's name first and only
    then reading those few files with the shared import graph. Outside a git checkout it falls back to a bounded walk."""
    import ast
    import subprocess

    from orchestrator import cruft_check, import_graph

    mod = import_graph.module_name(rel)
    if not mod:
        return []
    leaf = mod.rsplit(".", 1)[-1]
    named: list[str] = []
    try:
        res = subprocess.run(["git", "grep", "-l", "-w", "-I", "--untracked", "-e", leaf, "--", "*.py"],
                             cwd=root, capture_output=True, text=True, timeout=5)
        git_ok = res.returncode in (0, 1)
        named = res.stdout.splitlines() if git_ok else []
    except (OSError, subprocess.TimeoutExpired):
        git_ok = False
    if not git_ok:
        word = re.compile(rf"\b{re.escape(leaf)}\b")
        for p in root.rglob("*.py"):
            parts = p.relative_to(root).parts
            if any(part.startswith(".") or part in _SKIPPED_DIRS for part in parts):
                continue
            try:
                if p.stat().st_size < 300_000 and word.search(p.read_text(encoding="utf-8", errors="replace")):
                    named.append(p.relative_to(root).as_posix())
            except OSError:
                continue
            if len(named) > _CONSUMER_FILE_LIMIT:
                break
    sources: dict[str, str] = {}
    for path in [rel] + [n for n in named if n != rel and cruft_check.existing_source(n)][:_CONSUMER_FILE_LIMIT]:
        try:
            text = (root / path).read_text(encoding="utf-8", errors="replace")
            ast.parse(text)
        except (OSError, SyntaxError, ValueError):
            continue
        sources[path] = text
    if rel not in sources:
        return []
    by_module = {import_graph.module_name(p): p for p in sources}
    graph = import_graph.import_graph(sources)
    return sorted(by_module[m] for m, deps in graph.items() if mod in deps and m != mod and m in by_module)


def _referenced_files(plan: dict[str, Any], tasks: list[dict[str, Any]]) -> list[str]:
    """Every file the plan points at: its own `likely_files`, then each task's `likely_files` (where the planner puts them)
    and `files`, one entry per file however it was written ("./a.py", "/a.py", "a.py")."""
    found: list[str] = []
    seen: set[str] = set()
    for source in [plan.get("likely_files")] + [v for t in tasks for v in (t.get("likely_files"), t.get("files"))]:
        for f in source if isinstance(source, list) else []:
            ref = f.strip() if isinstance(f, str) else ""
            key = repo_paths.clean(ref)
            if key and key not in seen:
                seen.add(key)
                found.append(ref)
    return found


def grounding_gaps(
    plan: dict[str, Any] | None,
    spec: dict[str, Any] | None,
    root: Path | None,
    *,
    observations: list[Any] | None = None,
) -> list[dict[str, Any]]:
    """What a plan still has to look at before its decisions stand on the repository, as {kind, text, inspect}.

    `observations` are the current tool-observed evidence for this planning attempt (the caller supplies them fresh, already
    checked against the workspace revision and changed files; see `llm.current_tool_observations`). Nothing else counts as
    having looked: not a file or caller named in the plan, not a path in the spec's evidence, not a list of files a model says
    it inspected. A name that matches an existing definition is a hint to go and look, never proof it does the same thing.

    kind "path": the plan targets a path that does not exist, or one the spec found renamed (a defect to correct or ask about).
    kind "inspection": discovery is owed and is carried as an unverified assumption when no inspection evidence turns up. It is
    `material` when the affected behavior should not be built on a guess (callers of shared code) and not when it is only a
    hint (an existing candidate that a new helper might duplicate).

    Discovery is proportional: a plan that edits unshared code and introduces nothing new reads nothing beyond its own files.
    """
    if not isinstance(plan, dict) or root is None or not Path(root).is_dir():
        return []
    root = Path(root).resolve()
    sp = spec if isinstance(spec, dict) else {}
    tasks = [t for t in (plan.get("tasks") or []) if isinstance(t, dict)]
    plan_txt = _plan_text(plan)
    observed = _observed_files(observations, root)

    gaps: list[dict[str, Any]] = []

    def add(kind: str, text: str, inspect: list[str] | None = None, *, material: bool = True) -> None:
        gaps.append({"kind": kind, "text": text, "inspect": list(inspect or [])[:4], "material": material})

    referenced_files = _referenced_files(plan, tasks)

    # 1. Stale references / uninspected replacement candidates
    named_files = {repo_paths.clean(f) for f in referenced_files}
    for st in (sp.get("stale_references") or []):
        if isinstance(st, dict) and st.get("path"):
            spath = str(st["path"])
            reps = [str(r).strip().lstrip("/") for r in (st.get("replacements") or []) if str(r).strip()]
            # A path the plan says it creates isn't stale: the spec only listed it as evidence before it existed (a new product's plan).
            creating = not (root / spath.lstrip("/")).exists() and _file_explicitly_declared_new(spath, plan, tasks)
            if not creating and not any(r in observed for r in reps) and (repo_paths.clean(spath) in named_files or re.search(repo_paths.pattern(spath), plan_txt)):
                hint = f" Inspect candidate replacement(s): {', '.join(reps[:2])}." if reps else ""
                add("path", f"Plan references stale path '{spath}' without observed inspection of its replacement.{hint}", reps)

    # 2. Validate every referenced file individually (exists OR explicitly declared new for that specific path)
    missing_refs: list[str] = []
    new_declared_refs: list[str] = []
    for rel in referenced_files:
        if rel.startswith(("http://", "https://")):
            continue
        try:
            res = (root / rel.lstrip("/")).resolve()
            exists = (res == root or root in res.parents) and res.exists()
        except OSError:
            exists = False
        if not exists:
            if _file_explicitly_declared_new(rel, plan, tasks):
                new_declared_refs.append(rel)
            else:
                missing_refs.append(rel)
    if missing_refs:
        add("path", f"Referenced path(s) not found in repository ({', '.join(missing_refs[:4])}); inspect actual paths or explicitly declare new files.")

    # 3. Existing functionality before a new helper, component or abstraction, in a new file or an existing one.
    introducing = [t for t in tasks if _INTRODUCES_RE.search(f"{t.get('title') or ''} {t.get('description') or ''}")]
    if introducing or new_declared_refs or missing_refs:
        intro_text = " ".join(f"{t.get('title') or ''} {t.get('description') or ''}" for t in introducing) or plan_txt
        try:
            found = reuse_brief.rank(reuse_brief.index(root), intro_text, referenced_files)
        except (OSError, ValueError):
            found = []
        wanted = reuse_brief.tokens(intro_text)
        overlooked = [
            c for c in found
            if c.get("name")
            and str(c.get("path") or "").lstrip("/") not in observed
            and str(c.get("path") or "").lstrip("/") not in referenced_files
            and len(reuse_brief.tokens(c["name"]) & wanted) >= 2
        ][:3]
        if overlooked:
            add(
                "inspection",
                "Existing candidate(s) with matching functionality found ("
                + ", ".join(f"{c['name']} ({c['path']})" for c in overlooked[:2])
                + "); inspect before creating duplicates.",
                [str(c["path"]) for c in overlooked],
                material=False,  # a lexical hint: worth a look, never a reason to hold work up
            )

    # 4. Shared code: the callers' contracts must have been looked at, not just named. Existing, importable files only.
    for rel in [r for r in referenced_files if r.endswith(".py")][:5]:
        if not (root / rel.lstrip("/")).is_file():
            continue
        callers = _python_consumers(root, rel.lstrip("/"))
        if len(callers) >= _CALLERS_NEEDED and sum(c in observed for c in callers) < _CALLERS_NEEDED:
            unseen = [c for c in callers if c not in observed]
            add(
                "inspection",
                f"Shared module '{rel}' has {len(callers)} callers ({', '.join(callers[:3])}); inspect caller contracts.",
                unseen,
            )
    return gaps


def grounding_brief_part(plan: dict[str, Any] | None) -> str:
    """The plan's unresolved grounding gaps as instructions for the builder, for its brief ("" when there are none).

    A gap is something planning could not confirm from the repository, so the builder is told to read exactly what it names
    before building on it. A material gap (callers of shared code) is checked before the behavior it affects is changed; a hint
    (a candidate a new helper might duplicate) is looked at only if it bears on the change, and never holds the task up."""
    raw = plan.get("grounding_gaps") if isinstance(plan, dict) else None
    entries = []
    for g in raw if isinstance(raw, list) else []:
        if isinstance(g, str):
            g = {"text": g, "material": True}
        if isinstance(g, dict) and str(g.get("text") or "").strip():
            read = [str(f).strip() for f in (g.get("inspect") or []) if str(f).strip()][:4]
            line = " ".join(str(g["text"]).split())[:300] + (f" (read: {', '.join(read)})" if read else "")
            entries.append((bool(g.get("material", True)), line))
    if not entries:
        return ""
    material = [f"- {line}" for is_material, line in entries if is_material][:6]
    hints = [f"- {line}" for is_material, line in entries if not is_material][:4]
    body = ["Planning could not confirm these from the repository: treat each as an unverified assumption, not a fact."]
    if material:
        body.append("Before you change the behavior each one affects, read only what it names, and let what you find decide "
                    "whether to reuse, extend or adjust the plan:\n" + "\n".join(material))
    if hints:
        body.append("Hints: look only if one bears on your change. Do not stop or ask a question for these:\n" + "\n".join(hints))
    body.append("If what you read contradicts the plan, follow the code and say so in your summary. "
                "Do not survey the repository beyond what is named here.")
    return "## Check before building\n\n" + "\n\n".join(body) + "\n"


def evaluate_context_grounding(
    plan: dict[str, Any] | None,
    spec: dict[str, Any] | None,
    root: Path | None,
    *,
    observations: list[Any] | None = None,
) -> list[str]:
    """`grounding_gaps` as plain messages."""
    return [g["text"] for g in grounding_gaps(plan, spec, root, observations=observations)]


def _dedupe_records(items: list[Any], *, id_key: str = "id", text_key: str = "text") -> list[Any]:
    """Consolidate duplicate prose or structured records by normalized ID/text, keeping latest."""
    by_key: dict[str, Any] = {}
    order: list[str] = []
    for item in items or []:
        if isinstance(item, dict):
            rid = str(item.get(id_key) or "").strip()
            txt = " ".join(str(item.get(text_key) or item.get("summary") or "").split())
            key = f"id:{rid}" if rid else f"txt:{txt.lower()}"
            if not rid and not txt:
                continue
        else:
            txt = " ".join(str(item or "").split())
            if not txt:
                continue
            key = f"txt:{txt.lower()}"
        if key not in by_key:
            order.append(key)
        by_key[key] = item
    return [by_key[k] for k in order]


def deduplicate_planning_context(job: dict[str, Any], *, mutate: bool = True) -> dict[str, Any]:
    """Consolidate duplicate assumptions, constraints, and findings across plan revisions (P0.9).

    - Replaces resolved findings with their current disposition rather than accumulating stale prose.
    - Separates confirmed facts (verified requirements/evidence refs) from unverified assumptions.
    - References existing evidence by ID/commit rather than embedding full contents repeatedly.
    """
    spec = job.get("spec") if isinstance(job.get("spec"), dict) else {}
    plan = job.get("plan") if isinstance(job.get("plan"), dict) else {}
    verification = job.get("verification") if isinstance(job.get("verification"), dict) else {}

    constraints = _dedupe_records(list(spec.get("constraints") or []) + list(plan.get("constraints") or []))
    assumptions = _dedupe_records(list(plan.get("assumptions") or []) + list(spec.get("assumptions") or []))

    raw_findings = [f for f in (verification.get("findings") or []) if isinstance(f, dict)]
    deduped_findings = _dedupe_records(raw_findings, id_key="id", text_key="summary")
    open_findings = [
        f for f in deduped_findings
        if not (f.get("resolved") is True or str(f.get("status") or "").lower() == "resolved")
    ]
    resolved_findings = [
        {"id": f.get("id"), "summary": f.get("summary"), "status": "resolved", "disposition": f.get("disposition") or "resolved"}
        for f in deduped_findings
        if f.get("resolved") is True or str(f.get("status") or "").lower() == "resolved"
    ]

    ov = job.get("outcome_verification") if isinstance(job.get("outcome_verification"), list) else []
    confirmed_facts = [
        {"id": r.get("id"), "status": r.get("status"), "commit": r.get("reviewed_commit"), "evidence_ref": str(r.get("evidence") or "")[:160]}
        for r in ov
        if isinstance(r, dict) and str(r.get("status") or "").lower() == "met"
    ]

    if mutate:
        if spec:
            spec["constraints"] = constraints
        if plan:
            plan["constraints"] = constraints
            plan["assumptions"] = assumptions
        if verification and raw_findings:
            verification["findings"] = deduped_findings

    return {
        "constraints": constraints,
        "assumptions": assumptions,
        "open_findings": open_findings,
        "resolved_findings": resolved_findings,
        "confirmed_facts": confirmed_facts,
        "requirements": effective_intent_baseline(job).get("requirements") or [],
    }
