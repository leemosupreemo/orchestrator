"""Summarize maintainability hotspots on a project's committed base branch."""

from __future__ import annotations

from collections import Counter
from functools import lru_cache
from pathlib import Path
import time
from typing import Any

from orchestrator import cruft_check, quality_gate
from orchestrator.import_graph import cycles, import_graph, module_name

HISTORY_COMMITS = 100
MAX_SOURCE_FILES = 4_000
MAX_SOURCE_BYTES = 16 * 1024 * 1024
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_HOTSPOTS = 10


def _source_sizes(repo: quality_gate.Repo, commit: str, exclusions: list[str]) -> dict[str, int]:
    listing = repo.text("ls-tree", "-r", "-l", "-z", commit, timeout=15)
    if listing is None:
        raise RuntimeError("Git could not list committed files.")
    files = {}
    for entry in filter(None, listing.split("\0")):
        header, _, path = entry.partition("\t")
        mode, kind, _, size = header.split()
        if kind == "blob" and mode in {"100644", "100755"} and cruft_check.reviewable(path) and not quality_gate.exempt(path, exclusions):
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
    graph_limited = len(python_sources) > settings["max_python_files"]
    groups = cycles(import_graph(python_sources)) if not graph_limited else []
    cycle_by_module = {member: group for group in groups for member in group}

    hotspots = []
    parse_failures = 0
    for path, text in sources.items():
        lines = len(text.splitlines())
        oversized = lines >= settings["oversized_file_lines"]
        cycle = cycle_by_module.get(module_name(path), [])
        complexity = None
        if path in python_sources:
            functions = quality_gate.python_functions(text)
            if functions is None:
                parse_failures += 1
            else:
                for name, measurement in functions.items():
                    decisions = measurement["complexity"]
                    if decisions > settings["complexity_max"] and (complexity is None or decisions > complexity["decisions"]):
                        complexity = {"symbol": name, "decisions": decisions, "line": measurement["line"]}
        if oversized or cycle or complexity:
            hotspots.append({"path": path, "lines": lines, "oversized": oversized, "complexity": complexity,
                             "cycle": cycle, "recent_commits": recent[path]})
    for item in hotspots:
        c_ratio = (item["complexity"]["decisions"] / settings["complexity_max"]) if item["complexity"] else 0.0
        s_ratio = (item["lines"] / settings["oversized_file_lines"]) if item["oversized"] else 0.0
        cycle_score = 1.5 if item["cycle"] else 0.0
        magnitude = max(c_ratio, s_ratio, cycle_score)
        churn_boost = 1.0 + min(item["recent_commits"], 10) * 0.15
        item["score"] = round(magnitude * churn_boost, 3)
    hotspots.sort(key=lambda item: (
        -item["score"], -item["recent_commits"], -item["lines"], item["path"],
    ))
    omitted = len(files) - len(paths) + sum(text is None for text in blobs.values())
    coverage = {"source_files": len(sources), "skipped_files": omitted, "python_files": len(python_sources),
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
