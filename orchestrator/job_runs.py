"""A job and its runs: what each run was for, all of a job's runs in one list, and what they mean for the job.

A *job* is a piece of work (plan, build, verify, document, finalize) kept in `.orchestrator/jobs/<id>.json`. A *run* is one
process doing part of it, started from the app: planning, a build pass, one fix attempt, a merge. A small job is often a
single run end to end (1:1); a larger one has a run per stage, several fix attempts, and so on.

The app keeps live runs in memory and drops finished ones after a while, and a restart forgets them, so a run's link to its
job used to vanish. `record` writes a small sidecar beside each run's log (`logs/ui/<run id>.json`) when the run ends;
`for_job` merges those with the live runs, labels each one by what it did ("Build", "Fix attempt 2"), and `relationship`
says what the runs add up to for the job: one run or several, which run is working now and on what step, how many runs each
stage took, and a failed run the job record doesn't reflect yet (a crash before the worker could save the job).

Pure functions over the runtime folder and run summaries; nothing here starts or stops a run.
"""
from __future__ import annotations

import json
import os
import re
import time
from functools import lru_cache
from pathlib import Path
from typing import Any
from uuid import uuid4

SIDECAR_DIR = ("logs", "ui")
MAX_SCAN = 400
LEGACY_TASK_RUN_LIMIT = 24
TASK_MARKER = "[task-run] "
TASK_ATTEMPT_MARKER = "[task-attempt] "
TASK_ID = re.compile(r"[0-9a-f]{32}")
LEGACY_TASK_HEADER = re.compile(r"^=+\s*[^\w\n]*SUB-TASK\s+\d+(?:-\d+)?/\d+\s*:\s*(.+?)\s*=+\s*$", re.I | re.M)
ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

PHASES = ("plan", "build", "verify", "document", "finalize")
PHASE_TITLES = {"plan": "Plan", "build": "Build", "verify": "Verify", "document": "Document", "finalize": "Finalize"}

# What each run of a job is for: (label, the job stage it belongs to). None marks a side errand that isn't work on the job.
KINDS: dict[str, tuple[str, str | None]] = {
    "new_job": ("Planning", "plan"),
    "fix": ("Planning", "plan"),
    "revise": ("Re-planning", "plan"),
    "add_task": ("Adding a task", "plan"),
    "answer": ("Planning", "plan"),
    "plan_epic": ("Planning", "plan"),
    "approve": ("Approval", "plan"),
    "splinter": ("Splitting into jobs", "plan"),
    "schedule": ("Build", "build"),
    "execute": ("Build", "build"),
    "resume": ("Build", "build"),
    "debug": ("Fix attempt", "verify"),
    "visual_check": ("Screen check", "verify"),
    "ux_review_job": ("UX check", "verify"),
    "deliver": ("Delivery to testers", "finalize"),
    "merge": ("Merge", "finalize"),
    "complete": ("Completion", "finalize"),
    "discard": ("Discard", "finalize"),
    "delete_job": ("Delete", "finalize"),
    "check_resource": ("Availability check", None),
    "export_job": ("Export", None),
    "web_preview": ("Preview link", None),
    "dev_preview": ("Live preview", None),
}
# What a run is to its job: the one *controller* plans, schedules and verifies it; *task* runs do assigned work for the controller
# (a parallel wave's tasks, recorded with `parent_run_id` and the `task_ids` they work on); a *side* run is an errand beside the job.
RUN_TYPES = ("controller", "task", "side")
NUMBERED = {"debug", "resume", "execute", "schedule", "revise", "add_task"}  # kinds that repeat, so each gets its number


def kind(action: str) -> tuple[str, str | None]:
    return KINDS.get(action, (action.replace("_", " ").capitalize() or "Run", None))


def _dir(runtime: Path) -> Path:
    return runtime.joinpath(*SIDECAR_DIR)


def record(runtime: Path, run: dict[str, Any]) -> Path | None:
    """Keep what a finished run did and which job it was for, beside its log, so the job still lists it after a restart.
    `run` is a run summary (the shape the run cards use). Runs that belong to no job aren't recorded."""
    job = run.get("job") or run.get("result_job")
    if not job or not run.get("id"):
        return None
    result = run.get("result") or {}
    data = {"id": run["id"], "action": run.get("action", ""), "title": run.get("title", ""), "job": job,
            "started": run.get("started"), "ended": run.get("ended"), "exit_code": run.get("exit_code"), "stopped": bool(run.get("stopped")),
            "headline": result.get("headline", "") if isinstance(result, dict) else "", "tone": result.get("tone", "") if isinstance(result, dict) else "",
            "log": f"{'/'.join(SIDECAR_DIR)}/{run['id']}-{run.get('action', '')}.log"}
    if isinstance(result, dict) and result.get("plan_outcome"):
        data["plan_outcome"] = result["plan_outcome"]
    if run.get("error_summary"):
        data["error"] = str(run["error_summary"])[-600:]  # what ended it, for a job whose worker couldn't say
    if isinstance(run.get("launch_settings"), dict):
        data["launch_settings"] = {k: bool(run["launch_settings"].get(k)) for k in ("yolo", "free_only")}
    if run.get("run_type") in RUN_TYPES:
        data["run_type"] = run["run_type"]
    if run.get("parent_run_id"):
        data["parent_run_id"] = str(run["parent_run_id"])[:120]
    if run.get("task_ids"):
        data["task_ids"] = [str(t) for t in run["task_ids"]][:50]
    if run.get("task_refs"):
        data["task_refs"] = run["task_refs"]
    if run.get("task_attempts"):
        data["task_attempts"] = run["task_attempts"]
    if run.get("stop_reason"):
        data["stop_reason"] = str(run["stop_reason"])[:40]
    if run.get("stop_requested_at"):
        data["stop_requested_at"] = run["stop_requested_at"]
    if run.get("resumable_action"):
        data["resumable_action"] = str(run["resumable_action"])[:40]
    if "corrective" in run:
        data["corrective"] = run["corrective"] is True
    if run.get("recovery_of_run_id"):
        data["recovery_of_run_id"] = str(run["recovery_of_run_id"])[:120]  # which earlier run this one picked the job back up from
    if isinstance(result, dict) and result.get("partial"):
        data["partial"] = True
    if isinstance(run.get("progress"), dict):
        p = run["progress"]
        snap = {k: p[k] for k in ("stage", "label", "percent", "pct", "stages", "metrics", "step", "total") if k in p}
        if snap:
            data["progress"] = snap
    if run.get("machine"):
        data["machine"] = str(run["machine"])[:120]
    if run.get("remote_log"):
        data["remote_log"] = True
    if run.get("running") and isinstance(run.get("pid"), int):
        data["running"] = True
        data["pid"] = run["pid"]
        if run.get("queued"):
            data["queued"] = True  # a wave's task still waiting for a free slot: it hasn't started
    folder = _dir(runtime)
    try:
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{run['id']}.json"
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
        return path
    except OSError:
        return None


def recorded(runtime: Path, job_id: str | None = None) -> list[dict[str, Any]]:
    """Recorded runs, newest first (all, or one job's)."""
    folder = _dir(runtime)
    if not folder.is_dir():
        return []
    out = []
    for path in sorted(folder.glob("*.json"), reverse=True)[:MAX_SCAN]:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("id") and (job_id is None or data.get("job") == job_id):
            out.append(data)
    return out


SYNC_FIELDS = (
    "id", "action", "title", "job", "run_type", "parent_run_id", "task_ids", "started", "ended", "exit_code",
    "stopped", "stop_reason", "stop_requested_at", "resumable_action", "recovery_of_run_id", "partial",
    "progress", "headline", "tone", "task_refs", "task_attempts", "machine",
)
RUN_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,120}$")


def _clean_sync_run(run: dict[str, Any], default_machine: str = "") -> dict[str, Any] | None:
    if not isinstance(run, dict):
        return None
    rid = str(run.get("id") or "").strip()
    job = str(run.get("job") or run.get("result_job") or "").strip()
    if not rid or not job or not RUN_ID_RE.fullmatch(rid):
        return None
    out: dict[str, Any] = {}
    for key in SYNC_FIELDS:
        val = run.get(key)
        if val is not None and val != "" and val != {}:
            out[key] = val
    if isinstance(run.get("corrective"), bool):
        out["corrective"] = run["corrective"]
    if run.get("plan_outcome") in ("failed", "review", "resource"):
        out["plan_outcome"] = run["plan_outcome"]
    settings = run.get("launch_settings")
    if isinstance(settings, dict) and all(isinstance(settings.get(k), bool) for k in ("yolo", "free_only")):
        out["launch_settings"] = {k: settings[k] for k in ("yolo", "free_only")}
    out["id"] = rid
    out["job"] = job
    if not out.get("machine") and default_machine:
        out["machine"] = str(default_machine)[:120]
    if isinstance(out.get("headline"), str):
        out["headline"] = out["headline"][:400]
    return out


def export_for_sync(runtime: Path, job_id: str, machine: str = "", limit: int = 40) -> list[dict[str, Any]]:
    """Compact finished-run summaries for one job, safe to share through refs/orchestrator/state."""
    out: list[dict[str, Any]] = []
    for run in recorded(runtime, job_id):
        if run.get("running") and run.get("exit_code") is None and not run.get("stopped"):
            continue
        cleaned = _clean_sync_run(run, default_machine=machine)
        if cleaned:
            out.append(cleaned)
        if len(out) >= limit:
            break
    out.sort(key=lambda r: float(r.get("started") or 0), reverse=True)
    return out


def merge_synced(a: list[dict[str, Any]] | None, b: list[dict[str, Any]] | None, limit: int = 50) -> list[dict[str, Any]]:
    """Union two run summary lists by id, keeping the more complete record when both computers have the same run."""
    by_id: dict[str, dict[str, Any]] = {}
    for source in (a or [], b or []):
        if not isinstance(source, list):
            continue
        for raw in source:
            cleaned = _clean_sync_run(raw)
            if not cleaned:
                continue
            rid = cleaned["id"]
            prev = by_id.get(rid)
            if prev is None:
                by_id[rid] = cleaned
                continue
            merged = dict(prev)
            for key, val in cleaned.items():
                if key not in merged or merged[key] in (None, "", {}):
                    merged[key] = val
                elif key in ("ended", "exit_code", "stopped", "headline", "tone", "task_refs", "task_attempts") and prev.get("exit_code") is None and cleaned.get("exit_code") is not None:
                    merged[key] = val
            by_id[rid] = merged
    return sorted(by_id.values(), key=lambda r: float(r.get("started") or 0), reverse=True)[:limit]


def import_synced(runtime: Path, runs: list[dict[str, Any]] | None, *, default_machine: str = "") -> int:
    """Write synced run sidecars into logs/ui/ when not already present locally, so run history travels across computers."""
    if not isinstance(runs, list) or not runs:
        return 0
    folder = _dir(runtime)
    written = 0
    for raw in runs:
        cleaned = _clean_sync_run(raw, default_machine=default_machine)
        if not cleaned:
            continue
        rid = cleaned["id"]
        path = folder / f"{rid}.json"
        action = str(cleaned.get("action") or "")
        local_log = folder / f"{rid}-{action}.log" if action else None
        has_local_log = bool(local_log and local_log.is_file())
        existing: dict[str, Any] = {}
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    existing = loaded
            except (OSError, ValueError):
                existing = {}
            if has_local_log or (existing.get("exit_code") is not None and existing.get("ended") is not None):
                continue
        payload = {**existing, **cleaned}
        if has_local_log:
            payload["log"] = f"{'/'.join(SIDECAR_DIR)}/{rid}-{action}.log"
            payload.pop("remote_log", None)
        else:
            payload["log"] = ""
            payload["remote_log"] = True
        try:
            folder.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, path)
            written += 1
        except OSError:
            continue
    return written


def _pid_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def status(run: dict[str, Any]) -> str:
    if run.get("running") and _pid_alive(run.get("pid")):
        return "waiting" if run.get("waiting") else "queued" if run.get("queued") else "running"
    if run.get("stopped"):
        return "stopped"
    code = run.get("exit_code")
    if code is None:
        return "unknown"  # the app stopped while it ran, so how it ended wasn't seen
    return "succeeded" if code == 0 else "failed"


def run_type(run: dict[str, Any], phase: str | None) -> str:
    """A run's type: as recorded, else a side errand when it isn't work on the job, a task run when it's a parallel wave's
    (runs recorded before the type existed), else the controller."""
    if run.get("run_type") in RUN_TYPES:
        return run["run_type"]
    if phase is None:
        return "side"
    return "task" if re.search(r"-wave-t\d+$", str(run.get("id") or "")) else "controller"


def for_job(runtime: Path, job_id: str, live: list[dict[str, Any]], now: float | None = None) -> list[dict[str, Any]]:
    """Every run of one job, live and recorded, newest first, each labelled by what it did and numbered where it repeats
    ("Fix attempt 3"). Live runs win over their own records."""
    now = now or time.time()
    by_id: dict[str, dict[str, Any]] = {r["id"]: {**r, "live": False} for r in recorded(runtime, job_id)}
    for r in live:
        if job_id in (r.get("job"), r.get("result_job")):
            result = r.get("result") or {}
            previous = by_id.get(r["id"], {})
            by_id[r["id"]] = {**previous, **r, "live": True,
                              "task_refs": r.get("task_refs") or previous.get("task_refs", {}),
                              "task_attempts": r.get("task_attempts") or previous.get("task_attempts", {}),
                              "headline": (result.get("headline") if isinstance(result, dict) else "") or by_id.get(r["id"], {}).get("headline", ""),
                              "tone": (result.get("tone") if isinstance(result, dict) else "") or by_id.get(r["id"], {}).get("tone", "")}
    runs = sorted(by_id.values(), key=lambda r: r.get("started") or 0)
    counts: dict[str, int] = {}
    totals: dict[str, int] = {}
    for r in runs:
        label, _ = kind(r.get("action", ""))
        totals[label] = totals.get(label, 0) + 1
    out = []
    for n, r in enumerate(runs, 1):
        action = r.get("action", "")
        label, phase = kind(action)
        counts[label] = counts.get(label, 0) + 1
        numbered = action in NUMBERED and totals[label] > 1
        started = r.get("started")
        end = r.get("ended") or (now if r.get("running") else None)
        seconds = round(end - started) if started and end else None
        out.append({**r, "kind": label, "label": f"{label} {counts[label]}" if numbered else label, "phase": phase,
                    "side": phase is None, "run_type": run_type(r, phase), "status": status(r), "seconds": seconds, "number": n})
    return list(reversed(out))


def ensure_task_ids(tasks: list[dict[str, Any]]) -> bool:
    """Keep an ID on each task so moving or renaming it preserves run links."""
    changed = False
    seen: set[str] = set()
    for task in tasks:
        task_id = task.get("run_history_id")
        if not isinstance(task_id, str) or not TASK_ID.fullmatch(task_id) or task_id in seen:
            task_id = uuid4().hex
            task["run_history_id"] = task_id
            changed = True
        seen.add(task_id)
    return changed


def task_marker(job_id: str, tasks: list[dict[str, Any]]) -> str:
    return TASK_MARKER + json.dumps({"job": job_id, "ids": [task["run_history_id"] for task in tasks]})


def parse_task_marker(line: str) -> tuple[str, set[str]] | None:
    if not line.startswith(TASK_MARKER):
        return None
    try:
        payload = json.loads(line[len(TASK_MARKER):])
    except ValueError:
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("job"), str) or not isinstance(payload.get("ids"), list):
        return None
    ids = {value for value in payload["ids"] if isinstance(value, str) and TASK_ID.fullmatch(value)}
    return (payload["job"], ids) if ids else None


def task_attempt_marker(job_id: str, task: dict, status: str, detail: str) -> str:
    return TASK_ATTEMPT_MARKER + json.dumps({"job": job_id, "id": task["run_history_id"],
                                             "status": status, "detail": detail[:500]})


def parse_task_attempt(line: str) -> tuple[str, str, dict] | None:
    if not line.startswith(TASK_ATTEMPT_MARKER):
        return None
    try:
        payload = json.loads(line[len(TASK_ATTEMPT_MARKER):])
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    job, task_id, status, detail = (payload.get(key) for key in ("job", "id", "status", "detail"))
    if not all(isinstance(value, str) for value in (job, task_id, status, detail)):
        return None
    if not TASK_ID.fullmatch(task_id) or status not in ("running", "passed", "incomplete", "failed", "paused"):
        return None
    return job, task_id, {"status": status, "detail": detail[:500]}


def _title(value: str) -> str:
    return " ".join(value.split()).casefold()


@lru_cache(maxsize=400)
def _legacy_task_titles(path: Path, modified: int, size: int) -> tuple[str, ...]:
    try:
        with path.open("rb") as stream:
            contents = stream.read(512 * 1024)
            if size > len(contents):
                stream.seek(max(len(contents), size - 512 * 1024))
                contents += b"\n" + stream.read(512 * 1024)
    except OSError:
        return ()
    text = ANSI_ESCAPE.sub("", contents.decode("utf-8", errors="replace")).replace("\r", "\n")
    return tuple(_title(heading) for heading in LEGACY_TASK_HEADER.findall(text))


def task_runs(runtime: Path, job_id: str, tasks: list[Any], runs: list[dict[str, Any]], *,
              current_task_index: int | None = None) -> list[list[dict[str, Any]]]:
    """Group runs by durable task ID, with exact title matches for old transcripts and active-task fallback."""
    groups: list[list[dict[str, Any]]] = [[] for _ in tasks]
    ids = {task["run_history_id"]: index for index, task in enumerate(tasks)
           if isinstance(task, dict) and isinstance(task.get("run_history_id"), str)}
    titles: dict[str, list[int]] = {}
    for index, task in enumerate(tasks):
        title = task if isinstance(task, str) else (task.get("title") or task.get("name")) if isinstance(task, dict) else ""
        if isinstance(title, str) and title.strip():
            titles.setdefault(_title(title), []).append(index)
    if not groups:
        return groups
    legacy_reads = 0
    for run in runs:
        refs = run.get("task_refs") or {}
        matched = set()
        if isinstance(refs, dict) and refs:
            references = refs.get(job_id)
            if isinstance(references, list):
                matched.update(ids[ref] for ref in references if isinstance(ref, str) and ref in ids)
        elif (legacy_reads < LEGACY_TASK_RUN_LIMIT and not run.get("running")
              and run.get("action") in {"approve", "new_job", "schedule", "execute", "resume", "debug"}):
            run_id, action = run["id"], run["action"]
            if isinstance(run_id, str) and re.fullmatch(r"[\w-]+", run_id):
                path = _dir(runtime) / f"{run_id}-{action}.log"
                if not path.is_symlink():
                    try:
                        info = path.stat()
                    except OSError:
                        info = None
                    if info is not None:
                        legacy_reads += 1
                        for heading in _legacy_task_titles(path, info.st_mtime_ns, info.st_size):
                            names = [heading] if heading in titles else heading.split(" + ")
                            if all(len(titles.get(name, ())) == 1 for name in names):
                                matched.update(titles[name][0] for name in names)
        if (not matched and current_task_index is not None and 0 <= current_task_index < len(groups)
                and not run.get("side") and run.get("action") in {"schedule", "execute", "resume", "debug"}):
            matched.add(current_task_index)
        for index in matched:
            groups[index].append(run)
    return groups


def stale_recovery(job: dict[str, Any], runs: list[dict[str, Any]], run_id: str) -> str:
    """Why picking a job back up from the page of run `run_id` is out of date, or "" when it is not. A run page is a record of one
    attempt: once the job is complete, or has had a newer run of its own, what that page offers is no longer the job's next move.
    `runs` is `for_job`'s answer (newest first, with `side` set for errands). A run that is not on record can't be judged here."""
    if str(job.get("status") or "") in ("completed", "archived") or job.get("archived"):
        return "This job is already complete."
    latest = next((r for r in runs if not r.get("side")), None)
    if latest and latest.get("id") != run_id and any(r.get("id") == run_id for r in runs):
        return "This run is out of date: the job has had a newer run since. Open the job to see what to do now."
    return ""


def relationship(runs: list[dict[str, Any]], job: dict[str, Any]) -> dict[str, Any]:
    """What a job's runs add up to: 1:1 or several, the run working now, runs per stage, and a failure to bring to the job.
    `runs` is `for_job`'s list (newest first); `job` the job record. Only controlling runs count here: a parallel wave's task
    runs are alongside the controller, never mistaken for it, and are counted in `tasks_active`."""
    work = [r for r in runs if not r.get("side") and r.get("run_type") != "task"]  # the controllers: the job's state is theirs
    task_runs = [r for r in runs if r.get("run_type") == "task"]
    active = next((r for r in work if r["status"] in ("running", "waiting")), None)
    per_phase = {p: sum(1 for r in work if r.get("phase") == p) for p in PHASES}
    latest = work[0] if work else None
    try:
        from datetime import datetime
        job_updated = datetime.fromisoformat(str(job.get("updated_at"))).timestamp() if job.get("updated_at") else 0.0
    except ValueError:
        job_updated = 0.0
    # A run that failed or vanished after the job was last saved: the worker didn't get to say what happened.
    unreported = None
    if latest and not active and latest["status"] in ("failed", "unknown") and (latest.get("ended") or latest.get("started") or 0) >= job_updated - 1:
        unreported = {"id": latest["id"], "label": latest["label"], "status": latest["status"], "headline": latest.get("headline", ""),
                      "error": latest.get("error", "")}
    return {"count": len(work), "single": len(work) <= 1, "active": active and {"id": active["id"], "label": active["label"],
            "phase": active.get("phase"), "status": active["status"], "now": active.get("now", ""), "seconds": active.get("seconds")},
            "per_phase": per_phase, "latest": latest and {"id": latest["id"], "label": latest["label"], "status": latest["status"]},
            "unreported": unreported,
            "tasks_active": sum(1 for r in task_runs if r["status"] in ("running", "waiting")),  # its task runs, counted apart
            "tasks_queued": sum(1 for r in task_runs if r["status"] == "queued")}


COHESIVE_COMPLEXITIES = {"small", "low", "trivial"}
SINGLE_PASS_TYPES = {"bug-fix", "bug-investigate", "test-audit", "coverage", "feature-design", "design", "quick-fix"}
FOUNDATION_WORDS = (
    "schema", "migration", "database", "data model", "data layer", "models", "entities",
    "persistence", "repository", "types", "protocol", "interfaces", "scaffold", "boilerplate",
    "skeleton", "project setup", "infrastructure", "dependencies", "plumbing",
)
USER_FACING_WORDS = (
    "screen", "view", "page", "button", "form", "command", "cli", "ui", "ux", "flow",
    "user can", "users can", "can now", "end-to-end", "end to end", "displays", "shows",
    "visible", "launch", "runs", "menu", "tab", "dialog", "output",
)


def _norm_files(files: Any) -> list[str]:
    if not isinstance(files, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for raw in files:
        val = str(raw or "").strip().removeprefix("./")
        if val and not val.endswith("/") and val not in seen:
            seen.add(val)
            out.append(val)
    return out


def _is_foundation_task(task: Any) -> bool:
    if not isinstance(task, dict):
        return False
    if task.get("foundation") is True:
        return True
    parts = [str(task.get("title", "")), str(task.get("description", ""))] + [str(a) for a in task.get("acceptance_criteria") or []]
    text = " ".join(parts).lower()
    has_found = any(re.search(rf"(?<![a-z]){re.escape(w)}(?![a-z])", text) for w in FOUNDATION_WORDS)
    has_user = any(re.search(rf"(?<![a-z]){re.escape(w)}(?![a-z])", text) for w in USER_FACING_WORDS)
    return has_found and not has_user


def cohesive_batch_indices(tasks: list[Any], completed: list[int] | set[int]) -> list[int]:
    """Contiguous uncompleted task indices (2-3 tasks) that can execute in one combined builder call."""
    if not isinstance(tasks, list) or len(tasks) < 2:
        return []
    done = {int(i) for i in (completed or []) if str(i).isdigit()}
    remaining = [i for i in range(len(tasks)) if i not in done]
    if not (2 <= len(remaining) <= 3):
        return []
    if remaining != list(range(remaining[0], remaining[0] + len(remaining))):
        return []
    all_files: set[str] = set()
    prev_files: set[str] = set()
    for pos, idx in enumerate(remaining):
        t = tasks[idx]
        if not isinstance(t, dict):
            return []
        comp = str(t.get("complexity") or "").strip().lower()
        if comp not in COHESIVE_COMPLEXITIES:
            return []
        t_files = set(_norm_files(t.get("likely_files")))
        if not t_files:
            return []
        if pos > 0 and not (prev_files & t_files):
            return []
        prev_files = t_files
        all_files.update(t_files)
    if len(all_files) > 4:
        return []
    return remaining


def explicit_deps(task: Any, index: int, tasks: list[Any]) -> tuple[list[int], list[Any]]:
    """A task's explicit `depends_on` references (1-based index, T<n>, run_history_id, or title) as (0-based task indices, the
    references that name no task in the plan). A task naming itself resolves to its own index: `dependency_problems` reports it."""
    if not isinstance(task, dict):
        return [], []
    raw_deps = task.get("depends_on")
    if not isinstance(raw_deps, list):
        return [], []
    by_id = {
        str(t.get("run_history_id")): idx
        for idx, t in enumerate(tasks)
        if isinstance(t, dict) and t.get("run_history_id")
    }
    by_title = {
        _title(str(t.get("title") or t.get("name") or "")): idx
        for idx, t in enumerate(tasks)
        if isinstance(t, dict) and (t.get("title") or t.get("name"))
    }
    resolved: list[int] = []
    unresolved: list[Any] = []
    for ref in raw_deps:
        target: int | None = None
        if isinstance(ref, int) and not isinstance(ref, bool):
            target = ref - 1 if 1 <= ref <= len(tasks) else (ref if 0 <= ref < len(tasks) else None)
        elif isinstance(ref, str):
            s = ref.strip()
            m = re.fullmatch(r"(?:[tT]|task\s*)?(\d+)", s, re.I)
            if m:
                n = int(m.group(1))
                target = n - 1 if 1 <= n <= len(tasks) else None
            elif s in by_id:
                target = by_id[s]
            elif _title(s) in by_title:
                target = by_title[_title(s)]
        if target is None or not 0 <= target < len(tasks):
            unresolved.append(ref)
        elif target not in resolved:
            resolved.append(target)
    return resolved, unresolved


def _resolve_explicit_deps(task: Any, index: int, tasks: list[Any]) -> list[int]:
    return [t for t in explicit_deps(task, index, tasks)[0] if t != index]


def uses_shared_branch(job: dict[str, Any]) -> bool:
    """Whether the job builds on a branch it shares (current or manual), so its tasks can only run one after another."""
    mode = str(job.get("branch_mode") or "new").lower()
    return "current" in mode or "manual" in mode


def dependency_graph(tasks: list[Any], shared: bool = False) -> list[set[int]]:
    """What each task waits for, as the indices of the tasks that must finish first: its explicit `depends_on`, every earlier task
    when the branch is shared, and every earlier task it may share files with (a task or an earlier one with no files named is
    treated as sharing them: unknown ownership runs one after another). The one place the schedule's dependencies are decided."""
    n = len(tasks)
    files_by_idx = [_norm_files(t.get("likely_files")) if isinstance(t, dict) else [] for t in tasks]
    explicit_by_idx = [_resolve_explicit_deps(t, i, tasks) for i, t in enumerate(tasks)]
    any_explicit = any(bool(d) for d in explicit_by_idx)
    first_is_foundation = bool(tasks) and _is_foundation_task(tasks[0])
    deps: list[set[int]] = [set() for _ in range(n)]
    for i in range(n):
        deps[i].update(explicit_by_idx[i])
        if shared and i > 0:
            deps[i].add(i - 1)
            continue
        my_files = set(files_by_idx[i])
        for prev in range(i):
            prev_files = set(files_by_idx[prev])
            if not my_files or not prev_files or (my_files & prev_files):
                deps[i].add(prev)
        if i > 0 and first_is_foundation and not any_explicit:
            deps[i].add(0)
    return deps


def dependency_problems(tasks: list[Any], shared: bool = False) -> list[str]:
    """What is wrong with a plan's task dependencies, in words for the planner and the person: a reference to a task that isn't in the
    plan, a task waiting on itself, tasks waiting on each other in a circle. Empty when the plan can be scheduled."""
    problems: list[str] = []
    for i, task in enumerate(tasks):
        resolved, unresolved = explicit_deps(task, i, tasks)
        for ref in unresolved:
            problems.append(f"Task {i + 1} depends on {ref!r}, which is not a task in this plan.")
        if i in resolved:
            problems.append(f"Task {i + 1} depends on itself.")
    graph = dependency_graph(tasks, shared)
    index_of: dict[int, int] = {}
    low: dict[int, int] = {}
    on_stack: set[int] = set()
    stack: list[int] = []
    counter = [0]

    def visit(v: int) -> None:  # Tarjan: a strongly connected group of two or more tasks is a circle
        index_of[v] = low[v] = counter[0]
        counter[0] += 1
        stack.append(v)
        on_stack.add(v)
        for w in sorted(graph[v]):
            if w == v:
                continue
            if w not in index_of:
                visit(w)
                low[v] = min(low[v], low[w])
            elif w in on_stack:
                low[v] = min(low[v], index_of[w])
        if low[v] == index_of[v]:
            group = []
            while True:
                w = stack.pop()
                on_stack.discard(w)
                group.append(w)
                if w == v:
                    break
            if len(group) > 1:
                problems.append("Tasks " + ", ".join(str(g + 1) for g in sorted(group)) + " wait on each other in a circle, so none of them can start.")

    for v in range(len(tasks)):
        if v not in index_of:
            visit(v)
    return problems


def replan_request(problems: list[str]) -> str:
    """What to tell the planner when a plan's dependencies can't be scheduled."""
    return ("### TASK DEPENDENCIES CAN'T BE SCHEDULED ###\nFix `depends_on` so every entry names a task in this plan (by its number, T<n>, or "
            "exact title) and no task waits, directly or through others, on itself:\n" + "\n".join(f"- {p}" for p in problems[:8]))


def execution_order(tasks: list[Any], shared: bool = False) -> list[int]:
    """The order to run a plan's tasks in: each one after everything it waits for (a dependency later in the list runs first), the
    plan's own order where nothing says otherwise. Tasks left in a circle (`dependency_problems` refuses those plans) come last."""
    graph = dependency_graph(tasks, shared)
    waiting = {i: {d for d in graph[i] if d != i} for i in range(len(tasks))}
    order: list[int] = []
    ready = sorted(i for i, deps in waiting.items() if not deps)
    import heapq
    heapq.heapify(ready)
    while ready:
        i = heapq.heappop(ready)
        order.append(i)
        for j, deps in waiting.items():
            if i in deps:
                deps.discard(i)
                if not deps and j not in order and j not in ready:
                    heapq.heappush(ready, j)
    return order + [i for i in range(len(tasks)) if i not in order]


def breakdown(job: dict[str, Any]) -> dict[str, Any]:
    """Dynamically determine how a job breaks down into runs:
    - `single_run`: taskless jobs (bug-fix, investigate, test-audit, design), quick-fix, 1-task feature-plan, or a 2-3 task cohesive batch.
    - `sequential_runs`: multi-task feature-plan whose tasks share files, depend on each other linearly, or run on a shared branch.
    - `parallel_runs`: multi-task feature-plan with >= 2 tasks in the same dependency wave that touch disjoint likely_files.
    """
    if not isinstance(job, dict):
        job = {}
    job_type = str(job.get("type") or "")
    if not job_type:
        if job.get("source") == "manual" or "repro_steps" in (job.get("plan") or {}):
            job_type = "bug-fix"
        elif job.get("source") == "quick" or "quick" in str(job.get("job_id") or ""):
            job_type = "quick-fix"
        else:
            job_type = "feature-plan"
    plan = job.get("plan") if isinstance(job.get("plan"), dict) else {}
    raw_tasks = [t for t in (plan.get("tasks") or []) if t] if isinstance(plan.get("tasks"), list) else []
    completed = {int(i) for i in (job.get("completed_task_indices") or []) if str(i).isdigit()}
    shared_branch = uses_shared_branch(job)
    job_done = str(job.get("status") or "") in ("completed", "review-needed")

    if job_type in SINGLE_PASS_TYPES or not raw_tasks:
        files = _norm_files(plan.get("likely_files"))
        for t in raw_tasks:
            if isinstance(t, dict):
                for f in _norm_files(t.get("likely_files")):
                    if f not in files:
                        files.append(f)
        task_ids = [str(t["run_history_id"]) for t in raw_tasks if isinstance(t, dict) and isinstance(t.get("run_history_id"), str)]
        all_done = job_done or (bool(raw_tasks) and all(i in completed for i in range(len(raw_tasks))))
        reason = (
            "Quick change builds all tasks together in one pass."
            if job_type == "quick-fix" and len(raw_tasks) > 1
            else "Single-pass job without separate task runs."
        )
        return {
            "mode": "single_run",
            "label": "1 run",
            "reason": reason,
            "parallel": False,
            "planned_runs": 1,
            "waves": 1,
            "groups": [{
                "group_id": "MAIN",
                "title": str(job.get("title") or plan.get("title") or "Build"),
                "task_indices": list(range(len(raw_tasks))),
                "task_ids": task_ids,
                "likely_files": files,
                "depends_on": [],
                "wave": 0,
                "parallel": False,
                "cohesive_batch": len(raw_tasks) > 1,
                "status": "completed" if all_done else "pending",
            }],
        }

    if len(raw_tasks) == 1:
        t0 = raw_tasks[0] if isinstance(raw_tasks[0], dict) else {"title": str(raw_tasks[0])}
        tid = [str(t0["run_history_id"])] if isinstance(t0.get("run_history_id"), str) else []
        return {
            "mode": "single_run",
            "label": "1 run",
            "reason": "Single task runs in one build pass.",
            "parallel": False,
            "planned_runs": 1,
            "waves": 1,
            "groups": [{
                "group_id": "T1",
                "title": str(t0.get("title") or t0.get("name") or "Task 1"),
                "task_indices": [0],
                "task_ids": tid,
                "likely_files": _norm_files(t0.get("likely_files") or plan.get("likely_files")),
                "depends_on": [],
                "wave": 0,
                "parallel": False,
                "cohesive_batch": False,
                "status": "completed" if (0 in completed or job_done) else "pending",
            }],
        }

    if not job.get("retry_tasks_individually"):
        full_batch = cohesive_batch_indices(raw_tasks, set())
        if full_batch == list(range(len(raw_tasks))):
            titles = [str((raw_tasks[i].get("title") if isinstance(raw_tasks[i], dict) else raw_tasks[i]) or f"Task {i + 1}") for i in full_batch]
            files: list[str] = []
            task_ids: list[str] = []
            for i in full_batch:
                t = raw_tasks[i]
                if isinstance(t, dict):
                    if isinstance(t.get("run_history_id"), str):
                        task_ids.append(t["run_history_id"])
                    for f in _norm_files(t.get("likely_files")):
                        if f not in files:
                            files.append(f)
            all_done = job_done or all(i in completed for i in full_batch)
            return {
                "mode": "single_run",
                "label": "1 batched run",
                "reason": f"{len(raw_tasks)} small tasks share files and run together in one pass.",
                "parallel": False,
                "planned_runs": 1,
                "waves": 1,
                "groups": [{
                    "group_id": f"T1-T{len(raw_tasks)}",
                    "title": " + ".join(titles),
                    "task_indices": full_batch,
                    "task_ids": task_ids,
                    "likely_files": files,
                    "depends_on": [],
                    "wave": 0,
                    "parallel": False,
                    "cohesive_batch": True,
                    "status": "completed" if all_done else "pending",
                }],
            }

    # Build per-task groups and infer dependencies from explicit depends_on, file overlaps, foundation slice, and branch mode.
    n = len(raw_tasks)
    files_by_idx = [_norm_files(t.get("likely_files")) if isinstance(t, dict) else [] for t in raw_tasks]
    deps_by_idx = dependency_graph(raw_tasks, shared_branch)

    # A circle can't be scheduled (`dependency_problems` says so and the plan is refused); this only keeps the display from looping.
    waves_by_idx = [0] * n
    visiting: set[int] = set()
    computed: dict[int, int] = {}

    def compute_wave(idx: int) -> int:
        if idx in computed:
            return computed[idx]
        if idx in visiting:
            return 0
        visiting.add(idx)
        valid_deps = [d for d in sorted(deps_by_idx[idx]) if 0 <= d < n and d != idx]
        w = 0 if not valid_deps else 1 + max(compute_wave(d) for d in valid_deps)
        visiting.remove(idx)
        computed[idx] = w
        return w

    for i in range(n):
        waves_by_idx[i] = compute_wave(i)

    # Transitive reduction of depends_on for clean display
    reduced_deps: list[list[int]] = []
    for i in range(n):
        direct = sorted(d for d in deps_by_idx[i] if 0 <= d < n and d != i and waves_by_idx[d] < waves_by_idx[i])
        ancestors_of_direct: set[int] = set()
        stack = list(direct)
        while stack:
            cur = stack.pop()
            for parent in deps_by_idx[cur]:
                if parent not in ancestors_of_direct and parent != cur:
                    ancestors_of_direct.add(parent)
                    stack.append(parent)
        reduced_deps.append([d for d in direct if d not in ancestors_of_direct])

    wave_counts: dict[int, int] = {}
    for w in waves_by_idx:
        wave_counts[w] = wave_counts.get(w, 0) + 1

    groups: list[dict[str, Any]] = []
    for i, t in enumerate(raw_tasks):
        t_dict = t if isinstance(t, dict) else {"title": str(t)}
        tid = [str(t_dict["run_history_id"])] if isinstance(t_dict.get("run_history_id"), str) else []
        w = waves_by_idx[i]
        groups.append({
            "group_id": f"T{i + 1}",
            "title": str(t_dict.get("title") or t_dict.get("name") or f"Task {i + 1}"),
            "task_indices": [i],
            "task_ids": tid,
            "likely_files": files_by_idx[i],
            "depends_on": [f"T{d + 1}" for d in reduced_deps[i]],
            "wave": w,
            "parallel": wave_counts.get(w, 0) > 1,
            "cohesive_batch": False,
            "status": "completed" if (i in completed or job_done) else "pending",
        })

    total_waves = (max(waves_by_idx) + 1) if waves_by_idx else 1
    has_parallel = any(count > 1 for count in wave_counts.values())
    if has_parallel:
        mode = "parallel_runs"
        label = f"{n} runs · {total_waves} wave{'s' if total_waves != 1 else ''} (parallel)"
        reason = f"Independent tasks touch non-overlapping files and run concurrently across {total_waves} wave{'s' if total_waves != 1 else ''}."
    else:
        mode = "sequential_runs"
        label = f"{n} sequential runs"
        reason = (
            "Current-branch mode runs tasks sequentially in the project folder."
            if shared_branch
            else "Tasks share files or build on earlier tasks, so they run one after another."
        )

    return {
        "mode": mode,
        "label": label,
        "reason": reason,
        "parallel": has_parallel,
        "planned_runs": len(groups),
        "waves": total_waves,
        "groups": groups,
        "problems": dependency_problems(raw_tasks, shared_branch),  # a plan with any isn't dispatched
    }
