"""The project's module boundaries: which module owns what, which may depend on which, and what must stay true.

Continuous Engineering Quality, part 2. A lightweight architecture map kept in the approved architecture record
(`docs/architecture.json`, architecture.py) beside the stack it already holds, so it shares that record's approval,
versions, history and plan staleness (oversight fingerprints the architecture's version):

  modules      name, responsibility, owned paths (globs), public interfaces, and `shared` for services meant for reuse
  rules        permitted dependency directions, in import-linter's vocabulary so the same rules can drive that tool:
                 {"kind": "forbidden", "source": "core", "forbidden": ["web"]}   core must not import web
                 {"kind": "layers", "layers": ["web", "worker", "core"]}        a layer imports only those below it
                 {"kind": "independence", "modules": ["a", "b"]}                 none of these imports another
  invariants   short statements every planner, builder and reviewer is shown

Two views, never mixed: the approved map (what a person decided) and the observed structure (what the code does now,
derived on demand from the import graph). Comparing them gives the fitness function the quality gate runs on every job
(a new dependency a rule forbids) and the staleness report (owned paths that match nothing, source no module owns,
current violations). Nothing here rewrites the approved map: a change to it is a change to the architecture record, which
a person approves, and a job that edits it is stopped by the quality gate.

Proportionate by design: a small project can have two modules and no rules, or no map at all (every check then says
unchecked). Python dependencies are read from imports; other languages are owned and reported, not dependency-checked.

Pure over parsed data apart from `load_tree` and `planning_block`, which read the working tree.
"""
from __future__ import annotations

import fnmatch
import json
import subprocess
from pathlib import Path, PurePosixPath
from typing import Any

from orchestrator import cruft_check, import_graph, repo_paths, reuse_brief
from orchestrator.scope_check import _is_test

KEYS = ("modules", "rules", "invariants")
RULE_KINDS = ("forbidden", "layers", "independence")
MAX_MODULES = 40
MAX_CONTEXT_CHARS = 3500
MAX_TEXT = 400


# ------------------------------------------------------------------------------------------------------------ the map

def _text(value: Any, limit: int = MAX_TEXT) -> str:
    return " ".join(str(value or "").split())[:limit]


def _names(value: Any, limit: int = 40) -> list[str]:
    return [_text(v, 200) for v in value if _text(v, 200)][:limit] if isinstance(value, list) else []


def _list(raw: dict[str, Any], key: str) -> list[Any]:
    return raw.get(key) if isinstance(raw.get(key), list) else []


def _module(raw: Any, taken: set[str]) -> dict[str, Any] | str:
    m = raw if isinstance(raw, dict) else {}
    name, paths = _text(m.get("name"), 60), _names(m.get("paths"))
    if not name or not paths or name in taken:
        return f"module {name or '(unnamed)'} needs a unique name and at least one owned path"
    return {"name": name, "responsibility": _text(m.get("responsibility")), "paths": paths,
            "public": _names(m.get("public"), 20), "shared": bool(m.get("shared"))}


def _invariant(raw: Any, index: int) -> dict[str, str] | None:
    item = raw if isinstance(raw, dict) else {"text": raw}
    text = _text(item.get("text"))
    return {"id": _text(item.get("id"), 60) or f"I{index + 1}", "text": text} if text else None


def normalize(raw: Any) -> tuple[dict[str, list[dict[str, Any]]], list[str]]:
    """The boundary fields of an architecture record, validated. Problems are reported and the offending entry dropped,
    never half-applied: a rule naming a module that doesn't exist would check nothing and look like a pass."""
    raw = raw if isinstance(raw, dict) else {}
    problems = [f"{key} must be a list" for key in KEYS if key in raw and not isinstance(raw[key], list)]
    modules: list[dict[str, Any]] = []
    for m in _list(raw, "modules")[:MAX_MODULES]:
        item = _module(m, {x["name"] for x in modules})
        (problems.append if isinstance(item, str) else modules.append)(item)
    known = {m["name"] for m in modules}
    rules: list[dict[str, Any]] = []
    for r in _list(raw, "rules"):
        rule = _rule(r, known)
        (problems.append if isinstance(rule, str) else rules.append)(rule)
    invariants = [inv for i, raw_inv in enumerate(_list(raw, "invariants")) if (inv := _invariant(raw_inv, i))]
    return {"modules": modules, "rules": rules, "invariants": invariants[:30]}, problems


def _rule(raw: Any, known: set[str]) -> dict[str, Any] | str:
    kind = raw.get("kind") if isinstance(raw, dict) else None
    if kind not in RULE_KINDS:
        return f"rule kind must be one of {', '.join(RULE_KINDS)}"
    if kind == "forbidden":
        rule = {"kind": kind, "source": _text(raw.get("source"), 60), "forbidden": _names(raw.get("forbidden"))}
        named = [rule["source"], *rule["forbidden"]]
        ok = rule["source"] and rule["forbidden"]
    else:
        key = "layers" if kind == "layers" else "modules"
        rule = {"kind": kind, key: _names(raw.get(key))}
        named, ok = rule[key], len(rule[key]) >= 2
    unknown = [n for n in named if n not in known]
    if not ok or unknown:
        return f"{kind} rule names unknown modules: {', '.join(unknown)}" if unknown else f"{kind} rule is incomplete"
    if raw.get("why"):
        rule["why"] = _text(raw.get("why"), 200)
    return rule


def fingerprint(boundaries: dict[str, Any]) -> str:
    """The boundaries' content, for telling whether a change touched them."""
    return json.dumps({k: boundaries.get(k) or [] for k in KEYS}, sort_keys=True)


def of_record(record: Any) -> dict[str, list[dict[str, Any]]]:
    return normalize(record if isinstance(record, dict) else {})[0]


# --------------------------------------------------------------------------------------------------------- ownership

def _glob(path: str, pattern: str) -> bool:
    pattern = repo_paths.clean(pattern)
    if pattern.endswith("/"):
        pattern += "**"
    if fnmatch.fnmatch(path, pattern):
        return True
    base = pattern.split("*", 1)[0].rstrip("/")
    return pattern.endswith(("/**", "/*")) and bool(base) and path.startswith(base + "/") and (
        pattern.endswith("/**") or "/" not in path[len(base) + 1:])


def _specificity(pattern: str) -> int:
    return len(pattern.split("*", 1)[0])


def owner(path: str, modules: list[dict[str, Any]]) -> str | None:
    """The module that owns `path`: the one whose matching glob is most specific (`orchestrator/web/**` beats
    `orchestrator/*.py`-style catch-alls). None when no module claims it."""
    best: tuple[int, str] | None = None
    for m in modules:
        for pattern in m["paths"]:
            if _glob(path, pattern) and (best is None or _specificity(pattern) > best[0]):
                best = (_specificity(pattern), m["name"])
    return best[1] if best else None


# ---------------------------------------------------------------------------------------------------- dependency rules

def violation(source: str, target: str, rules: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The first rule that forbids module `source` depending on module `target`, or None."""
    for rule in rules:
        if rule["kind"] == "forbidden" and rule["source"] == source and target in rule["forbidden"]:
            return rule
        if rule["kind"] == "layers" and source in rule["layers"] and target in rule["layers"] \
                and rule["layers"].index(target) < rule["layers"].index(source):
            return rule
        if rule["kind"] == "independence" and source in rule["modules"] and target in rule["modules"]:
            return rule
    return None


def describe(rule: dict[str, Any]) -> str:
    if rule["kind"] == "forbidden":
        text = f"{rule['source']} must not depend on {', '.join(rule['forbidden'])}"
    elif rule["kind"] == "layers":
        text = "layers, each depending only on those after it: " + " → ".join(rule["layers"])
    else:
        text = f"{', '.join(rule['modules'])} must stay independent of each other"
    return text + (f" ({rule['why']})" if rule.get("why") else "")


def module_edges(graph: dict[str, list[str]], paths: dict[str, str],
                 modules: list[dict[str, Any]]) -> dict[tuple[str, str], list[tuple[str, str]]]:
    """Dependencies between modules from the Python import graph: (from module, to module) -> example (file, file)
    imports, sorted. `paths` maps each Python module name to its file."""
    owners = {name: owner(path, modules) for name, path in paths.items()}
    edges: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for src, targets in sorted(graph.items()):
        a = owners.get(src)
        for dst in targets:
            b = owners.get(dst)
            if a and b and a != b:
                edges.setdefault((a, b), []).append((paths[src], paths[dst]))
    return edges


def violations(edges: dict[tuple[str, str], list[tuple[str, str]]], rules: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for (a, b), examples in sorted(edges.items()):
        rule = violation(a, b, rules)
        if rule:
            out.append({"from": a, "to": b, "rule": describe(rule), "examples": [list(e) for e in examples[:3]],
                        "count": len(examples)})
    return out


def violating_imports(edges: dict[tuple[str, str], list[tuple[str, str]]],
                      rules: list[dict[str, Any]]) -> dict[tuple[str, str], tuple[str, str]]:
    """Every file-to-file import that breaks a rule: (importing file, imported file) -> (from module, to module). Compared
    import by import, so one old violation between two modules never hides a new one."""
    return {pair: (a, b) for (a, b), pairs in edges.items() if violation(a, b, rules) for pair in pairs}


def python_paths(files: list[str]) -> dict[str, str]:
    return {name: p for p in files if (name := import_graph.module_name(p))}


# ------------------------------------------------------------------------------------------- observed vs approved

def _coverage(modules: list[dict[str, Any]], files: list[str]) -> tuple[list[str], list[str]]:
    """Production source no module owns (tests may sit outside the map), and modules whose paths match nothing."""
    unowned = [p for p in files if p.endswith(cruft_check.SOURCE) and not _is_test(p) and owner(p, modules) is None]
    empty = [m["name"] for m in modules if not any(_glob(p, g) for p in files for g in m["paths"])]
    return unowned, empty


def report(boundaries: dict[str, Any], files: list[str], sources: dict[str, str]) -> dict[str, Any]:
    """The approved map against the code as it is: what nothing owns, what owns nothing, the dependencies between
    modules and which of them break a rule. Never changes the map; a person decides what to do about drift."""
    modules = boundaries.get("modules") or []
    if not modules:
        return {"status": "unmapped", "modules": 0}
    unowned, empty = _coverage(modules, files)
    edges = module_edges(import_graph.import_graph(sources), python_paths(list(sources)), modules)
    broken = violations(edges, boundaries.get("rules") or [])
    return {"status": "stale" if unowned or empty or broken else "current", "modules": len(modules),
            "unowned": unowned[:20], "unowned_count": len(unowned), "empty_modules": empty, "violations": broken,
            "dependencies": [{"from": a, "to": b, "count": len(v)} for (a, b), v in sorted(edges.items())],
            "languages_unchecked": sorted({PurePosixPath(p).suffix for p in files if p.endswith(cruft_check.SOURCE)} - {".py"})}


def _folders(source: list[str]) -> list[str]:
    """One folder per top-level source folder, one level deeper (plus a catch-all for its own files) when a single
    folder holds most of the code."""
    tops: dict[str, int] = {}
    for p in source:
        parts = PurePosixPath(p).parts
        tops[parts[0] if len(parts) > 1 else "."] = tops.get(parts[0] if len(parts) > 1 else ".", 0) + 1
    biggest = max(tops, key=lambda k: tops[k]) if tops else ""
    deep = biggest not in ("", ".") and tops[biggest] > 0.6 * len(source)
    folders = set()
    for p in source:
        parts = PurePosixPath(p).parts
        if deep and parts[0] == biggest:
            folders.add("/".join(parts[:2]) if len(parts) > 2 else f"{biggest}/*")
        elif len(parts) > 1:
            folders.add(parts[0])
    return sorted(folders)


def draft(files: list[str]) -> dict[str, list[dict[str, Any]]]:
    """A starting map from the folder layout, for a person to edit and approve. No rules: which directions are allowed
    is a decision, not something to read off the code."""
    source = [p for p in files if p.endswith(cruft_check.SOURCE) and not _is_test(p)]
    modules: list[dict[str, Any]] = []
    for folder in _folders(source):
        name = PurePosixPath(folder.removesuffix("/*")).name
        while name in {m["name"] for m in modules}:  # two folders with the same last segment
            name += "_"
        modules.append({"name": name, "responsibility": "", "paths": [folder if folder.endswith("/*") else f"{folder}/**"],
                        "public": [], "shared": False})
    return {"modules": modules, "rules": [], "invariants": []}


# ------------------------------------------------------------------------------------------------- planning context

def rank_modules(modules: list[dict[str, Any]], text: str, likely_files: list[str] | None = None) -> list[tuple[int, str]]:
    """Modules by how likely they are to own the requested behavior: files the plan names count most, then words shared
    with the module's name and responsibility."""
    wanted = reuse_brief.tokens(text)
    scored = []
    for m in modules:
        owned = sum(1 for f in likely_files or [] if owner(repo_paths.clean(f), [m]))
        words = len(wanted & reuse_brief.tokens(f"{m['name']} {m['responsibility']} {' '.join(m['public'])}"))
        if owned or words:
            scored.append((3 * owned + words, m["name"]))
    return sorted(scored, key=lambda s: (-s[0], s[1]))


def _owner_lines(m: dict[str, Any], modules: dict[str, dict[str, Any]], rules: list[dict[str, Any]],
                 edges: dict[tuple[str, str], list[tuple[str, str]]], tests: dict[str, list[str]]) -> list[str]:
    name = m["name"]
    forbidden = sorted(t for t in modules if t != name and violation(name, t, rules))
    callers = sorted({a for (a, b) in edges if b == name})
    lines = [f"\n### Likely owner: {name}" + (f" — {m['responsibility']}" if m["responsibility"] else ""),
             f"- Owns: {', '.join(m['paths'][:6])}"]
    if m["public"]:
        lines.append(f"- Public interface (use these from other modules): {', '.join(m['public'][:10])}")
    if forbidden:
        lines.append(f"- Must not depend on: {', '.join(forbidden)}")
    if callers:
        lines.append(f"- Used by: {', '.join(callers[:8])} (keep their interface working)")
    if tests.get(name):
        lines.append(f"- Tests that exercise it: {', '.join(tests[name][:6])}")
    return lines


def _titled_list(title: str, items: list[str]) -> list[str]:
    return [f"\n### {title}", *[f"- {i}" for i in items]] if items else []


MAX_SHOWN_INVARIANTS = 10


def relevant_invariants(invariants: list[dict[str, str]], text: str, likely_files: list[str] | None = None,
                        limit: int = MAX_SHOWN_INVARIANTS) -> list[str]:
    """The invariants to show for this request, in their own order. Up to `limit` of them are all shown; with more, the
    ones sharing the most words with the request and the files the plan names, then the earliest of the rest, so an
    invariant recorded late is not hidden from the one change it governs."""
    texts = [i["text"] for i in invariants if isinstance(i, dict) and i.get("text")]
    if len(texts) <= limit:
        return texts
    wanted = reuse_brief.tokens(f"{text} {' '.join(likely_files or [])}")
    ranked = sorted(range(len(texts)), key=lambda n: (-len(wanted & reuse_brief.tokens(texts[n])), n))
    return [texts[n] for n in sorted(ranked[:limit])]


def _shared_context(boundaries: dict[str, Any], modules: dict[str, dict[str, Any]], owners: list[str],
                    reuse: list[dict[str, Any]], text: str = "", likely_files: list[str] | None = None) -> list[str]:
    """What every request should know beyond its owner: shared services, the rules, the invariants, what exists."""
    shared = [f"{m['name']}: {m['responsibility'] or ', '.join(m['paths'][:3])}"
              for m in modules.values() if m["shared"] and m["name"] not in owners]
    return (_titled_list("Shared services (reuse rather than re-implement)", shared[:8])
            + _titled_list("Dependency rules", [describe(r) for r in (boundaries.get("rules") or [])[:10]])
            + _titled_list("Invariants", relevant_invariants(boundaries.get("invariants") or [], text, likely_files))
            + _titled_list("Existing definitions that may already do part of this",
                           [f"`{r['name']}` ({r['path']}:{r['line']})" for r in reuse[:6]]))


def context(boundaries: dict[str, Any], text: str, *, likely_files: list[str] | None = None,
            edges: dict[tuple[str, str], list[tuple[str, str]]] | None = None, tests: dict[str, list[str]] | None = None,
            reuse: list[dict[str, Any]] | None = None, status: str = "approved") -> str:
    """The architecture an agent needs for this request, not the whole repository: the module that should own it, what
    it may and may not depend on, its public interface and callers, the shared services to reuse, the invariants, and
    the closest existing definitions. Empty when there is no map."""
    modules = {m["name"]: m for m in boundaries.get("modules") or []}
    if not modules:
        return ""
    rules = boundaries.get("rules") or []
    owners = [name for _, name in rank_modules(list(modules.values()), text, likely_files)[:2]]
    lines = [f"## Module boundaries ({'approved' if status == 'approved' else 'working assumption'}, `docs/architecture.json`)",
             "Put the change in the module that owns the behavior and reuse what exists before adding anything. A change "
             "that needs a new dependency between modules a rule forbids, or a different owner for existing code, is a "
             "boundary change: say so in the plan; a person approves it separately."]
    for name in owners:
        lines += _owner_lines(modules[name], modules, rules, edges or {}, tests or {})
    if not owners:
        lines.append("\nNo module clearly owns this request. Name the module you choose in the plan, and why.")
    lines += _shared_context(boundaries, modules, owners, reuse or [], text, likely_files)
    out = "\n".join(lines)
    body = out[:MAX_CONTEXT_CHARS].rsplit("\n", 1)[0] if len(out) > MAX_CONTEXT_CHARS else out
    return f"\n\n<!-- ctx:begin priority=relevant category=module_boundaries source=boundaries -->\n{body}\n<!-- ctx:end -->\n"


def plan_files(plan: Any) -> list[str]:
    """Every file a plan says it will touch: its own `likely_files` and its tasks'."""
    plan = plan if isinstance(plan, dict) else {}
    files = [str(f) for f in plan.get("likely_files") or []]
    for task in plan.get("tasks") or []:
        if isinstance(task, dict):
            files += [str(f) for f in task.get("likely_files") or []]
    return list(dict.fromkeys(f for f in files if f.strip()))


def tests_by_module(graph: dict[str, list[str]], paths: dict[str, str], modules: list[dict[str, Any]]) -> dict[str, list[str]]:
    """For each module, the test files that import it."""
    out: dict[str, set[str]] = {}
    for src, targets in graph.items():
        path = paths.get(src, "")
        if not _is_test(path):
            continue
        for dst in targets:
            name = owner(paths.get(dst, ""), modules)
            if name:
                out.setdefault(name, set()).add(path)
    return {k: sorted(v) for k, v in out.items()}


# ------------------------------------------------------------------------------------------------------- the tree

def load_tree(root: Path) -> tuple[list[str], dict[str, str]]:
    """The repository's tracked and new files, and the text of its Python ones."""
    try:
        done = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard"], cwd=root,
                              capture_output=True, text=True, timeout=20)
        files = sorted(set(done.stdout.splitlines())) if done.returncode == 0 else []
    except (OSError, subprocess.SubprocessError):
        files = []
    sources = {}
    for p in files:
        if p.endswith(".py"):
            try:
                sources[p] = (root / p).read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
    return files, sources


def planning_block(root: Path, text: str, likely_files: list[str] | None = None, *, with_reuse: bool = True) -> str:
    """`context` for a request in this repository, from the architecture record and the code as it is now. Empty when the
    record has no modules. A failure to read the code leaves the dependency details out, never the boundaries."""
    from orchestrator import architecture
    record = architecture.load_decision(root)
    bounds = of_record(record)
    reuse = reuse_brief.rank(reuse_brief.index(root), text, likely_files) if with_reuse else []
    if not bounds["modules"]:
        return reuse_brief.prompt_block(reuse, root=root, likely_files=likely_files) if with_reuse else ""
    edges: dict[tuple[str, str], list[tuple[str, str]]] = {}
    tests: dict[str, list[str]] = {}
    try:
        files, sources = load_tree(root)
        graph, paths = import_graph.import_graph(sources), python_paths(list(sources))
        edges = module_edges(graph, paths, bounds["modules"])
        tests = tests_by_module(graph, paths, bounds["modules"])
    except Exception as exc:  # the boundaries still reach the prompt without the dependency details
        print(f"      - Note: couldn't read the module dependencies ({exc}).", flush=True)
    return context(bounds, text, likely_files=likely_files, edges=edges, tests=tests, reuse=reuse,
                   status=str((record or {}).get("status") or "approved"))


def main(argv: list[str] | None = None) -> int:
    """`python3 -m orchestrator.boundaries check|draft [root]`: the staleness report, or a starting map, as JSON."""
    import argparse
    parser = argparse.ArgumentParser(description=main.__doc__)
    parser.add_argument("action", choices=["check", "draft"])
    parser.add_argument("root", nargs="?", default=".")
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    files, sources = load_tree(root)
    if args.action == "draft":
        print(json.dumps(draft(files), indent=2))
        return 0
    from orchestrator import architecture
    map_, problems = normalize(architecture.load_decision(root))
    result = report(map_, files, sources)
    if problems:
        result["problems"] = problems
    print(json.dumps(result, indent=2))
    return 1 if problems or result.get("violations") else 0


if __name__ == "__main__":
    raise SystemExit(main())
