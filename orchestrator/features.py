"""Features: the product-level things jobs add up to.

A feature groups jobs, owns a slice of the codebase (`paths`), and has a status
that is a statement about now, not forever: "complete" records when it was last
judged done and reopens the moment new work is attached. Stored in
`<runtime>/features.json`; jobs point at a feature with `job["feature"]`.

Overlap is what keeps features discrete: two features claiming the same paths,
or two in-flight jobs on different features touching the same file.
"""
from __future__ import annotations

import fnmatch
import functools
import json
import os
import re
import threading
import time
from pathlib import Path, PurePosixPath
from typing import Any

from orchestrator import analytics, integration_check, repo_paths

STATUSES = ("planned", "in-progress", "complete")
DONE_GROUPS = {"done"}
_WRITING = threading.RLock()   # a change reads the whole file and writes it back: two at once would lose one


def _one_at_a_time(change: Any) -> Any:
    @functools.wraps(change)
    def run(*args: Any, **kwargs: Any) -> Any:
        with _WRITING:
            return change(*args, **kwargs)
    return run


class Loaded(list):
    """The features as read, and where from: what `rollup` needs to keep their metrics up to date."""
    runtime: Path | None = None


class FeatureError(ValueError):
    pass


def store_path(runtime: Path) -> Path:
    return runtime / "features.json"


def load(runtime: Path) -> list[dict[str, Any]]:
    try:
        data = json.loads(store_path(runtime).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    found = Loaded(f for f in data.get("features", []) if isinstance(f, dict) and f.get("id")) if isinstance(data, dict) else Loaded()
    found.runtime = Path(runtime)
    return found


def save(runtime: Path, features: list[dict[str, Any]]) -> None:
    path = store_path(runtime)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"features": features}, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:48]


def _paths(raw: Any) -> list[str]:
    items = raw.splitlines() if isinstance(raw, str) else raw if isinstance(raw, list) else []
    out = []
    for item in items:
        p = repo_paths.clean(str(item))
        if p and p not in out:
            out.append(p)
    return out


def _deps(raw: Any, features: list[dict[str, Any]], self_id: str | None) -> list[str]:
    ids = raw.splitlines() if isinstance(raw, str) else raw if isinstance(raw, list) else []
    known = {f["id"] for f in features}
    out = []
    for item in ids:
        d = str(item).strip()
        if not d or d in out:
            continue
        if d == self_id:
            raise FeatureError("A feature can't depend on itself")
        if d not in known:
            raise FeatureError(f"Unknown feature: {d}")
        out.append(d)
    return out


def would_cycle(features: list[dict[str, Any]], feature_id: str, deps: list[str]) -> bool:
    """True if making `feature_id` depend on `deps` lets a dependency lead back to it."""
    graph = {f["id"]: list(f.get("depends_on") or []) for f in features}
    graph[feature_id] = deps
    seen, stack = set(), list(deps)
    while stack:
        node = stack.pop()
        if node == feature_id:
            return True
        if node not in seen:
            seen.add(node)
            stack.extend(graph.get(node, []))
    return False


def layers(features: list[dict[str, Any]]) -> dict[str, int]:
    """Depth of each feature: 0 has no dependencies, otherwise 1 + its deepest dependency.
    Dependencies on missing features are ignored."""
    graph = {f["id"]: [d for d in f.get("depends_on") or [] if d != f["id"]] for f in features}
    depth: dict[str, int] = {}

    def visit(node: str, trail: frozenset[str]) -> int:
        if node in depth:
            return depth[node]
        deps = [d for d in graph[node] if d in graph and d not in trail]  # `trail` guards hand-edited cycles
        depth[node] = 1 + max((visit(d, trail | {node}) for d in deps), default=-1)
        return depth[node]

    for node in graph:
        visit(node, frozenset())
    return depth


def get(features: list[dict[str, Any]], feature_id: str) -> dict[str, Any]:
    for f in features:
        if f["id"] == feature_id:
            return f
    raise FeatureError("Feature not found")


def clean_stories(raw: Any, limit: int = 12) -> list[str]:
    """User stories ("As a …, I can …"): one per line or a list, trimmed, at most `limit`."""
    items = raw.splitlines() if isinstance(raw, str) else raw if isinstance(raw, list) else []
    out = []
    for item in items:
        story = " ".join(str(item).split()).lstrip("-• ").strip()[:400]
        if story and story not in out:
            out.append(story)
    return out[:limit]


def clean_requirements(raw: Any, limit: int = 12) -> list[str]:
    """What the feature must satisfy, one testable statement each; trimmed, deduplicated, at most `limit`."""
    items = raw.splitlines() if isinstance(raw, str) else raw if isinstance(raw, list) else []
    out = []
    for item in items:
        text = " ".join(str(item).split()).lstrip("-• ").strip()[:400]
        if text and text not in out:
            out.append(text)
    return out[:limit]


SLICES = ("MVP", "Next", "Later")


def clean_slice(raw: Any) -> str:
    """The release slice a story map puts a feature in; anything else is no slice."""
    return next((s for s in SLICES if str(raw or "").strip().lower() == s.lower()), "")


@_one_at_a_time
def create(runtime: Path, name: str, summary: str = "", paths: Any = None, depends_on: Any = None, serves: str = "",
           stories: Any = None, requirements: Any = None, slice: str = "") -> dict[str, Any]:
    name = (name or "").strip()
    if not name:
        raise FeatureError("A feature needs a name")
    if len(name) > 80:
        raise FeatureError("Keep the name under 80 characters")
    features = load(runtime)
    base = _slug(name) or "feature"
    taken = {f["id"] for f in features}
    fid, n = base, 2
    while fid in taken:
        fid, n = f"{base}-{n}", n + 1
    feature = {"id": fid, "name": name, "summary": (summary or "").strip()[:500], "paths": _paths(paths),
               "depends_on": _deps(depends_on, features, None), "serves": (serves or "").strip()[:300], "stories": clean_stories(stories),
               "requirements": clean_requirements(requirements), "slice": clean_slice(slice), "status": "planned", "created": time.time(), "completed_at": None, "reopened": False}
    save(runtime, features + [feature])
    return feature


@_one_at_a_time
def update(runtime: Path, feature_id: str, **fields: Any) -> dict[str, Any]:
    features = load(runtime)
    feature = get(features, feature_id)
    if "name" in fields:
        name = str(fields["name"] or "").strip()
        if not name:
            raise FeatureError("A feature needs a name")
        feature["name"] = name[:80]
    if "summary" in fields:
        feature["summary"] = str(fields["summary"] or "").strip()[:500]
    if "paths" in fields:
        feature["paths"] = _paths(fields["paths"])
    if "serves" in fields:
        feature["serves"] = str(fields["serves"] or "").strip()[:300]
    if "stories" in fields:
        feature["stories"] = clean_stories(fields["stories"])
    if "requirements" in fields:
        feature["requirements"] = clean_requirements(fields["requirements"])
    if "slice" in fields:
        feature["slice"] = clean_slice(fields["slice"])
    if "depends_on" in fields:
        deps = _deps(fields["depends_on"], features, feature_id)
        if would_cycle(features, feature_id, deps):
            raise FeatureError("That would make features depend on each other in a circle")
        feature["depends_on"] = deps
    save(runtime, features)
    return feature


def _waived(feature: dict[str, Any], result: dict[str, Any] | None) -> bool:
    waiver = feature.get("integration_waiver")
    return bool(result) and isinstance(waiver, dict) and waiver.get("result_at") == result.get("at")


def integration_blocker(runtime: Path, feature: dict[str, Any], evidence: dict[str, Any] | None = None) -> str:
    """Why the epic can't be complete, from the combined check of its jobs (integration_check). Empty when nothing stands in the way.
    Each job passing alone isn't enough, so:
    - a check that found the jobs don't work together blocks, unless a person recorded that this failure is unrelated;
    - with `evidence` ({jobs: how many jobs the epic has, stale: whether a branch or the base moved since the check}), an epic of two or
      more jobs also needs positive proof: a check that passed and really built or ran tests, still current. No check yet, one that
      couldn't run or ran nothing, or an out-of-date one blocks. Callers that can't say (None) get only the first rule."""
    result = integration_check.load_result(runtime, feature["id"])
    if integration_check.blocking(result):
        if _waived(feature, result):
            return ""       # the person judged this very failure unrelated, and said why
        return (f"The last combined check of this epic's jobs failed ({integration_check.describe(result)}). Fix it and run the check "
                "again, or record that the failure is unrelated to this epic.")
    jobs = int((evidence or {}).get("jobs") or 0)
    if evidence is None or jobs < 2:
        return ""
    if not result:
        return f"Nothing shows that this epic's {jobs} jobs work together yet. Run Check together first."
    if not integration_check.proves(result):
        return "" if _waived(feature, result) else (f"The last combined check proved nothing ({integration_check.why_not_proof(result)}). "
                                                    "Fix that and run it again, or record why it can't prove this epic.")
    if evidence.get("stale"):
        return "The last combined check is out of date: a branch or the base branch changed since. Run Check together again."
    return ""


@_one_at_a_time
def waive_integration(runtime: Path, feature_id: str, reason: str, by: str = "you") -> dict[str, Any]:
    """Record that the last combined check, which failed or couldn't prove anything, doesn't bear on this epic's outcome (for example a
    test of something else that was already failing, or a project with no test command), so it no longer keeps the epic open. It covers
    that check only: the next check, failing again, blocks again."""
    reason = " ".join(str(reason or "").split())[:500]
    if not reason:
        raise FeatureError("Say why the failure is unrelated to this epic")
    features = load(runtime)
    feature = get(features, feature_id)
    result = integration_check.load_result(runtime, feature_id)
    if not result or integration_check.proves(result):
        raise FeatureError("There is no failed or inconclusive combined check to set aside")
    feature["integration_waiver"] = {"result_at": result.get("at"), "reason": reason, "by": str(by)[:80], "at": time.time()}
    save(runtime, features)
    return feature


@_one_at_a_time
def reopen_if_broken(runtime: Path, feature_id: str, result: dict[str, Any]) -> bool:
    """After a combined check: a complete epic whose jobs no longer work together is open again (as when new work arrives). True if it was."""
    features = load(runtime)
    feature = get(features, feature_id)
    if feature.get("status") != "complete" or not integration_check.blocking(result):
        return False
    waiver = feature.get("integration_waiver")
    if isinstance(waiver, dict) and waiver.get("result_at") == result.get("at"):
        return False
    feature["status"], feature["reopened"] = "in-progress", True
    save(runtime, features)
    return True


@_one_at_a_time
def set_status(runtime: Path, feature_id: str, status: str, evidence: dict[str, Any] | None = None) -> dict[str, Any]:
    """`evidence` is what the caller knows about the epic's jobs (see `integration_blocker`); completing needs it to hold up."""
    if status not in STATUSES:
        raise FeatureError(f"Status must be one of: {', '.join(STATUSES)}")
    features = load(runtime)
    feature = get(features, feature_id)
    if status == "complete" and feature.get("status") != "complete" and (blocker := integration_blocker(runtime, feature, evidence)):
        raise FeatureError(blocker)
    feature["status"] = status
    if status == "complete":
        feature["completed_at"], feature["reopened"] = time.time(), False
    save(runtime, features)
    return feature


ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,47}$")


def _clean_measurements(raw: Any) -> list[dict[str, Any]]:
    out = []
    for m in raw if isinstance(raw, list) else []:
        try:
            out.append({"t": float(m["t"]), "value": float(m["value"]), "note": str(m.get("note", ""))[:500],
                        "decision": m.get("decision", "") if m.get("decision", "") in analytics.DECISIONS else "",
                        **({"source": "mixpanel"} if m.get("source") == "mixpanel" else {})})
        except (KeyError, TypeError, ValueError):
            continue
    return out[-analytics.MAX_MEASUREMENTS:]


@_one_at_a_time
def restore(runtime: Path, record: dict[str, Any]) -> dict[str, Any]:
    """Put back a feature that was just deleted (undo). Everything is re-validated; nothing is trusted."""
    if not isinstance(record, dict) or not ID_RE.match(str(record.get("id", ""))):
        raise FeatureError("That feature can't be restored")
    features = load(runtime)
    if any(f["id"] == record["id"] for f in features):
        raise FeatureError("A feature with that id already exists")
    name = str(record.get("name", "")).strip()
    if not name or len(name) > 80:
        raise FeatureError("A feature needs a name")
    known = {f["id"] for f in features}
    kpis = []
    for k in record.get("kpis") or []:
        try:
            cleaned = analytics.clean_kpi(k)
        except (analytics.AnalyticsError, AttributeError):
            continue
        cleaned["id"] = str(k.get("id") or cleaned["id"])[:40]
        cleaned["measurements"] = _clean_measurements(k.get("measurements"))
        kpis.append(cleaned)
    status = record.get("status") if record.get("status") in STATUSES else "planned"
    feature = {"id": record["id"], "name": name, "summary": str(record.get("summary", "")).strip()[:500], "serves": str(record.get("serves", "")).strip()[:300], "stories": clean_stories(record.get("stories")), "paths": _paths(record.get("paths")),
               "depends_on": [d for d in _paths(record.get("depends_on")) if d in known and d != record["id"]], "kpis": kpis, "status": status,
               "created": float(record["created"]) if isinstance(record.get("created"), (int, float)) else time.time(),
               "completed_at": float(record["completed_at"]) if isinstance(record.get("completed_at"), (int, float)) else None,
               "reopened": bool(record.get("reopened"))}
    save(runtime, features + [feature])
    return feature


@_one_at_a_time
def delete(runtime: Path, feature_id: str) -> None:
    features = load(runtime)
    get(features, feature_id)
    save(runtime, [{**f, "depends_on": [d for d in f.get("depends_on") or [] if d != feature_id]}
                   for f in features if f["id"] != feature_id])


@_one_at_a_time
def note_work_attached(runtime: Path, feature_id: str, job_group: str) -> None:
    """A job landing on a feature: planned -> in-progress; complete -> reopened (in-progress)."""
    features = load(runtime)
    feature = get(features, feature_id)
    if job_group in DONE_GROUPS:
        return
    if feature["status"] == "complete":
        feature["status"], feature["reopened"] = "in-progress", True
    elif feature["status"] == "planned":
        feature["status"] = "in-progress"
    save(runtime, features)


@_one_at_a_time
def _kpi_op(runtime: Path, feature_id: str, op) -> dict[str, Any]:
    features = load(runtime)
    feature = get(features, feature_id)
    try:
        result = op(feature)
    except analytics.AnalyticsError as exc:
        raise FeatureError(str(exc))
    save(runtime, features)
    return result


def kpi_add(runtime: Path, feature_id: str, raw: dict[str, Any]) -> dict[str, Any]:
    return _kpi_op(runtime, feature_id, lambda f: analytics.add_kpi(f, raw))


def kpi_update(runtime: Path, feature_id: str, kpi_id: str, raw: dict[str, Any]) -> dict[str, Any]:
    def op(f: dict[str, Any]) -> dict[str, Any]:
        old = analytics.find_kpi(f, kpi_id)
        f["kpis"] = [analytics.clean_kpi(raw, old) if k["id"] == kpi_id else k for k in f["kpis"]]
        return analytics.find_kpi(f, kpi_id)
    return _kpi_op(runtime, feature_id, op)


def kpi_delete(runtime: Path, feature_id: str, kpi_id: str) -> None:
    def op(f: dict[str, Any]) -> None:
        analytics.find_kpi(f, kpi_id)
        f["kpis"] = [k for k in f["kpis"] if k["id"] != kpi_id]
    _kpi_op(runtime, feature_id, op)


def kpi_restore(runtime: Path, feature_id: str, record: dict[str, Any]) -> dict[str, Any]:
    """Undo a KPI delete, measurements included."""
    def op(f: dict[str, Any]) -> dict[str, Any]:
        kpi = analytics.clean_kpi(record)
        kpi["id"] = str(record.get("id") or kpi["id"])[:40]
        if any(k["id"] == kpi["id"] for k in f.get("kpis", [])):
            raise analytics.AnalyticsError("That KPI already exists")
        kpi["measurements"] = _clean_measurements(record.get("measurements"))
        f.setdefault("kpis", []).append(kpi)
        return kpi
    return _kpi_op(runtime, feature_id, op)


def kpi_measure(runtime: Path, feature_id: str, kpi_id: str, value: Any, note: str = "", decision: str = "") -> dict[str, Any]:
    return _kpi_op(runtime, feature_id, lambda f: analytics.log_measurement(analytics.find_kpi(f, kpi_id), value, note, decision))


@_one_at_a_time
def update_kpis(runtime: Path, changes: dict[tuple[str, str], Any]) -> None:
    """Apply each change to its KPI, by (feature id, KPI id), as the file is now; one deleted meanwhile is skipped."""
    features = load(runtime)
    for feature in features:
        for kpi in feature.get("kpis") or []:
            if change := changes.get((feature["id"], kpi.get("id"))):
                change(kpi)
    save(runtime, features)


def rollup(features: list[dict[str, Any]], jobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each feature with its job counts. `jobs` are web job summaries (need `feature`, `state`)."""
    out = []
    from orchestrator import metric_readings
    runtime = getattr(features, "runtime", None)
    login = metric_readings.connection(runtime)
    if login and runtime:
        metric_readings.refresh_soon(runtime, [k for f in features for k in f.get("kpis") or []])
    depth = layers(features)
    status = {f["id"]: f.get("status") for f in features}
    for f in features:
        mine = [j for j in jobs if j.get("feature") == f["id"]]
        deps = [d for d in f.get("depends_on") or [] if d in status]
        groups = [(j.get("state") or {}).get("group") for j in mine]
        waiting = [] if f.get("status") == "complete" else [d for d in deps if status[d] != "complete"]
        kpis = [{**k, "status": analytics.status(k), "reading": metric_readings.state(k, login)} for k in f.get("kpis") or []]
        out.append({**f, "kpis": kpis, "depends_on": deps, "layer": depth[f["id"]], "waiting_on": waiting, "jobs_total": len(mine), "jobs_done": groups.count("done"),
                    "jobs_working": groups.count("working"), "jobs_need_you": groups.count("needs_you"),
                    "job_ids": [j["id"] for j in mine]})
    return out


def _covers(a: str, b: str) -> bool:
    """True if path pattern `a` and `b` could name the same files."""
    if a == b or fnmatch.fnmatch(a, b) or fnmatch.fnmatch(b, a):
        return True
    pa, pb = PurePosixPath(a.rstrip("/*")), PurePosixPath(b.rstrip("/*"))
    return pa == pb or pa in pb.parents or pb in pa.parents


def overlaps(features: list[dict[str, Any]], jobs: list[dict[str, Any]],
             job_files: dict[str, list[str]] | None = None) -> list[dict[str, Any]]:
    """Pairs of features that step on each other, with why.

    `job_files` maps job id -> files that job touches (only in-flight jobs count)."""
    found: dict[tuple[str, str], list[str]] = {}

    def add(a: str, b: str, reason: str) -> None:
        key = tuple(sorted((a, b)))
        if reason not in found.setdefault(key, []):
            found[key].append(reason)

    for i, a in enumerate(features):
        for b in features[i + 1:]:
            for pa in a.get("paths", []):
                for pb in b.get("paths", []):
                    if _covers(pa, pb):
                        add(a["id"], b["id"], f"both claim {pa if pa == pb else f'{pa} and {pb}'}")
    by_file: dict[str, set[str]] = {}
    for j in jobs:
        if (j.get("state") or {}).get("group") == "done" or not j.get("feature"):
            continue
        for path in (job_files or {}).get(j["id"], []):
            by_file.setdefault(path, set()).add(j["feature"])
    for path, owners in by_file.items():
        ids = sorted(owners)
        for i, a in enumerate(ids):
            for b in ids[i + 1:]:
                add(a, b, f"in-flight jobs both change {path}")
    names = {f["id"]: f["name"] for f in features}
    return [{"features": list(key), "names": [names.get(k, k) for k in key], "reasons": reasons}
            for key, reasons in sorted(found.items())]
