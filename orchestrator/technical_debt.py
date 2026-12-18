"""Summarize maintainability hotspots on a project's committed base branch."""

from __future__ import annotations

from collections import Counter
from functools import lru_cache
from pathlib import Path, PurePosixPath
import re
import time
from typing import Any

from orchestrator import cruft_check, quality_gate
from orchestrator.import_graph import cycles, import_graph, module_name
from orchestrator.scope_check import _ignored, _is_test

HISTORY_COMMITS = 100
MAX_SOURCE_FILES = 4_000
MAX_SOURCE_BYTES = 16 * 1024 * 1024
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_HOTSPOTS = 10

_LANG_BY_EXT = {
    ".py": "Python",
    ".cs": "C#",
    ".swift": "Swift",
    ".js": "JavaScript",
    ".jsx": "JavaScript",
    ".mjs": "JavaScript",
    ".cjs": "JavaScript",
    ".ts": "TypeScript",
    ".tsx": "TypeScript",
    ".kt": "Kotlin",
    ".kts": "Kotlin",
    ".go": "Go",
    ".rs": "Rust",
}
_BRACE_COMPLEXITY_EXTS = {".cs", ".swift", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".kt", ".kts"}
_EXTRA_IGNORED_PARTS = {"library", "temp", "obj", "build", "builds", "packages", "deriveddata", "pods", "third_party", "thirdparty", "3rdparty", "assets/plugins"}
_FUNC_DECL = re.compile(
    r"^\s*(?:(?:public|private|protected|internal|static|virtual|override|abstract|sealed|async|export|default|final|open|suspend|inline|private\s+func|fileprivate)\s+)*"
    r"(?:func|function|fun|(?:[A-Za-z_][\w<>\[\],?\s]*\s+))?([A-Za-z_]\w*)\s*\([^;{}]*\)\s*(?:->\s*[^{]+|:\s*[^{]+|where\s+[^{]+)?\s*\{"
)
_CONTROL_KEYWORDS = {"if", "for", "foreach", "while", "switch", "catch", "using", "lock", "guard", "when"}
_DECISION_TOKEN = re.compile(r"\b(?:if|else\s+if|for|foreach|while|case|catch)\b|&&|\|\||\?(?!\?|\.|:)")
_JS_IMPORT = re.compile(r"""(?:import\s+(?:[^'"]+\s+from\s+)?|require\s*\()\s*['"](\.[^'"]+)['"]""")


def _reviewable_source(path: str) -> bool:
    ext = PurePosixPath(path).suffix.lower()
    if ext not in _LANG_BY_EXT:
        return False
    low = path.lower()
    parts = set(PurePosixPath(low).parts[:-1])
    if parts & _EXTRA_IGNORED_PARTS or any(seg in low for seg in ("/plugins/", "/thirdparty/", "/third_party/")):
        return False
    return not _ignored(path) and not _is_test(path)


def _brace_functions(text: str) -> dict[str, dict[str, int]]:
    """Lightweight brace-scoped decision-point counter for C#, Swift, JS/TS, and Kotlin."""
    lines = text.splitlines()
    found: dict[str, dict[str, int]] = {}
    i = 0
    while i < len(lines):
        line = lines[i]
        m = _FUNC_DECL.match(line)
        if not m:
            i += 1
            continue
        name = m.group(1)
        if name in _CONTROL_KEYWORDS or name in ("class", "struct", "interface", "enum", "namespace", "if", "for", "while", "switch", "catch"):
            i += 1
            continue
        start_line = i + 1
        depth = line.count("{") - line.count("}")
        body_lines = [line]
        j = i + 1
        while j < len(lines) and depth > 0:
            body_lines.append(lines[j])
            depth += lines[j].count("{") - lines[j].count("}")
            j += 1
        body = "\n".join(body_lines)
        decisions = 1 + len(_DECISION_TOKEN.findall(body))
        prev = found.get(name)
        if prev is None or decisions > prev["complexity"]:
            found[name] = {"complexity": decisions, "line": start_line}
        i = max(i + 1, j)
    return found


def _js_import_graph(js_sources: dict[str, str]) -> dict[str, set[str]]:
    known = set(js_sources)
    graph: dict[str, set[str]] = {}
    for path, text in js_sources.items():
        parent = PurePosixPath(path).parent
        deps: set[str] = set()
        for rel in _JS_IMPORT.findall(text):
            target = (parent / rel).as_posix()
            for cand in (target, *(f"{target}{ext}" for ext in (".ts", ".tsx", ".js", ".jsx", ".mjs")), *(f"{target}/index{ext}" for ext in (".ts", ".tsx", ".js", ".jsx"))):
                norm = str(PurePosixPath(cand))
                if norm in known and norm != path:
                    deps.add(norm)
                    break
        graph[path] = deps
    return graph


def _source_sizes(repo: quality_gate.Repo, commit: str, exclusions: list[str]) -> dict[str, int]:
    listing = repo.text("ls-tree", "-r", "-l", "-z", commit, timeout=15)
    if listing is None:
        raise RuntimeError("Git could not list committed files.")
    files = {}
    for entry in filter(None, listing.split("\0")):
        header, _, path = entry.partition("\t")
        mode, kind, _, size = header.split()
        if kind == "blob" and mode in {"100644", "100755"} and _reviewable_source(path) and not quality_gate.exempt(path, exclusions):
            files[path] = int(size)
    return files


def _scan_paths(files: dict[str, int], recent: Counter) -> list[str]:
    selected = []
    remaining = MAX_SOURCE_BYTES
    for path in sorted(files, key=lambda path: (-recent[path], path)):
        size = files[path]
        if size <= min(remaining, MAX_FILE_BYTES):
            selected.append(path)
            remaining -= size
            if len(selected) >= MAX_SOURCE_FILES:
                break
    return selected


@lru_cache(maxsize=12)
def _snapshot(root: Path, commit: str) -> dict[str, Any]:
    repo = quality_gate.Repo(root)
    inputs = repo.blobs(commit, [quality_gate.CONFIG_FILE, ".gitattributes"])
    settings, problems = quality_gate.load_settings(inputs[quality_gate.CONFIG_FILE])
    exclusions = settings["exclude"] + quality_gate.attribute_exemptions(inputs[".gitattributes"])
    history = repo.text("log", "--format=", "--name-only", "-z", "--first-parent",
                        "--diff-merges=first-parent", "--no-renames", "-n", str(HISTORY_COMMITS), commit, "--", timeout=15)
    recent = Counter(history.split("\0") if history else ())
    files = _source_sizes(repo, commit, exclusions)
    paths = _scan_paths(files, recent)
    blobs = repo.blobs(commit, paths)
    sources = {path: text for path, text in blobs.items() if text is not None and not quality_gate.generated_text(text)}
    python_sources = {path: text for path, text in sources.items() if path.endswith(".py")}
    js_sources = {path: text for path, text in sources.items() if PurePosixPath(path).suffix.lower() in {".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx"}}
    graph_limited = len(python_sources) > settings["max_python_files"]
    groups = cycles(import_graph(python_sources)) if not graph_limited else []
    cycle_by_module = {member: group for group in groups for member in group}
    js_groups = cycles(_js_import_graph(js_sources)) if len(js_sources) <= settings["max_python_files"] else []
    js_cycle_by_path = {member: group for group in js_groups for member in group}

    languages = Counter(_LANG_BY_EXT.get(PurePosixPath(p).suffix.lower(), "Other") for p in sources)
    complexity_supported = 0
    hotspots = []
    parse_failures = 0
    for path, text in sources.items():
        ext = PurePosixPath(path).suffix.lower()
        lang = _LANG_BY_EXT.get(ext, "Other")
        lines = len(text.splitlines())
        oversized = lines >= settings["oversized_file_lines"]
        cycle = cycle_by_module.get(module_name(path), []) if ext == ".py" else js_cycle_by_path.get(path, [])
        complexity = None
        if path in python_sources:
            complexity_supported += 1
            functions = quality_gate.python_functions(text)
            if functions is None:
                parse_failures += 1
            else:
                for name, measurement in functions.items():
                    decisions = measurement["complexity"]
                    if decisions > settings["complexity_max"] and (complexity is None or decisions > complexity["decisions"]):
                        complexity = {"symbol": name, "decisions": decisions, "line": measurement["line"]}
        elif ext in _BRACE_COMPLEXITY_EXTS:
            complexity_supported += 1
            for name, measurement in _brace_functions(text).items():
                decisions = measurement["complexity"]
                if decisions > settings["complexity_max"] and (complexity is None or decisions > complexity["decisions"]):
                    complexity = {"symbol": name, "decisions": decisions, "line": measurement["line"]}
        if oversized or cycle or complexity:
            hotspots.append({"path": path, "language": lang, "lines": lines, "oversized": oversized, "complexity": complexity,
                             "cycle": cycle, "recent_commits": recent[path]})
    for item in hotspots:
        c_ratio = (item["complexity"]["decisions"] / settings["complexity_max"]) if item["complexity"] else 0.0
        s_ratio = (item["lines"] / settings["oversized_file_lines"]) if item["oversized"] else 0.0
        cycle_score = 1.5 if item["cycle"] else 0.0
        magnitude = max(c_ratio, s_ratio, cycle_score)
        churn_boost = 1.0 + min(item["recent_commits"], 10) * 0.15
        item["score"] = round(magnitude * churn_boost, 3)
        item["severity"] = "high" if (c_ratio >= 2.0 or s_ratio >= 2.0 or item["cycle"]) else "medium"
    hotspots.sort(key=lambda item: (
        -item["score"], -item["recent_commits"], -item["lines"], item["path"],
    ))
    omitted = len(files) - len(paths) + sum(text is None for text in blobs.values())
    coverage = {"source_files": len(sources), "skipped_files": omitted, "python_files": len(python_sources),
                "complexity_supported_files": complexity_supported,
                "cycle_supported_files": len(python_sources) + len(js_sources),
                "languages": dict(languages.most_common()),
                "python_parse_failures": parse_failures, "python_graph_limited": graph_limited,
                "history_available": history is not None, "history_limit": HISTORY_COMMITS}
    partial = bool(omitted or parse_failures or graph_limited or history is None or problems)
    thresholds = {"complexity_max": settings["complexity_max"], "oversized_file_lines": settings["oversized_file_lines"]}
    counts = {
        "all": len(hotspots),
        "complexity": sum(1 for h in hotspots if h["complexity"]),
        "size": sum(1 for h in hotspots if h["oversized"]),
        "dependencies": sum(1 for h in hotspots if h["cycle"]),
    }
    return {"commit": commit, "scanned_at": int(time.time()), "status": "partial" if partial else "checked",
            "coverage": coverage, "thresholds": thresholds, "counts": counts,
            "hotspots": hotspots, "hotspot_count": len(hotspots), "config_problems": problems}


def _filter_hotspots(hotspots: list[dict[str, Any]], category: str | None) -> list[dict[str, Any]]:
    if category == "complexity":
        return [h for h in hotspots if h.get("complexity")]
    if category == "size":
        return [h for h in hotspots if h.get("oversized")]
    if category == "dependencies":
        return [h for h in hotspots if h.get("cycle")]
    return hotspots


def scan(root: Path, branch: str, *, offset: int = 0, limit: int | None = MAX_HOTSPOTS,
         category: str | None = None, refresh: bool = False) -> dict[str, Any]:
    """Report current debt from the immutable base commit. Never read pending changes or invoke analyzers."""
    if refresh:
        _snapshot.cache_clear()
    repo = quality_gate.Repo(root)
    commit = repo.resolve(f"refs/heads/{branch}") or repo.resolve(f"refs/remotes/origin/{branch}")
    if not commit:
        return {"status": "unavailable", "branch": branch, "hotspots": [], "hotspot_count": 0,
                "counts": {"all": 0, "complexity": 0, "size": 0, "dependencies": 0},
                "reason": "The configured base branch has no local Git history."}
    local_head = repo.resolve(f"refs/heads/{branch}")
    remote_head = repo.resolve(f"refs/remotes/origin/{branch}")
    base_synced = (local_head == remote_head) if (local_head and remote_head) else None
    try:
        snap = _snapshot(root.resolve(), commit)
        filtered = _filter_hotspots(snap["hotspots"], category)
        start = max(0, int(offset))
        end = start + max(1, int(limit)) if limit is not None else None
        return {
            "branch": branch,
            "base_synced": base_synced,
            **snap,
            "hotspots": filtered[start:end],
            "filtered_count": len(filtered),
            "offset": start,
            "limit": limit,
        }
    except (RuntimeError, ValueError, OSError):
        return {"status": "unavailable", "branch": branch, "hotspots": [], "hotspot_count": 0,
                "counts": {"all": 0, "complexity": 0, "size": 0, "dependencies": 0},
                "reason": "The committed source could not be read."}


def qualifying_banner(report: dict[str, Any]) -> dict[str, Any] | None:
    """Return a compact Home banner payload when a completed scan finds significant maintenance risks."""
    if not isinstance(report, dict) or report.get("status") != "checked":
        return None
    qualifying = [
        h for h in (report.get("hotspots") or [])
        if isinstance(h, dict) and h.get("path") and (h.get("severity") == "high" or h.get("cycle"))
    ]
    if not qualifying:
        return None
    import hashlib
    import json
    by_path: dict[str, tuple[str, bool, bool, bool]] = {}
    cats = Counter()
    for h in qualifying:
        p = str(h["path"])
        by_path[p] = (p, bool(h.get("cycle")), bool(h.get("complexity")), bool(h.get("oversized")))
        if h.get("cycle"):
            cats["dependencies"] += 1
        elif h.get("complexity"):
            cats["complexity"] += 1
        elif h.get("oversized"):
            cats["size"] += 1
    sig = json.dumps(sorted(by_path.values()), separators=(",", ":"))
    fp = hashlib.sha1(sig.encode("utf-8")).hexdigest()[:12]
    dominant = cats.most_common(1)[0][0] if len(cats) == 1 else "all"
    return {"count": len(by_path), "fingerprint": fp, "category": dominant}
