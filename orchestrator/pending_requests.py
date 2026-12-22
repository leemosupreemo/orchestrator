"""New job requests whose planning hasn't produced a job yet, so one that dies keeps what the person asked for.

A New job run only writes its job file when planning finishes. Until then, what the person chose (the type, YOLO, start
automatically, the branch, files, links) lived only in the run's command line: a run that died (the service restarted,
the machine slept) took it along, and the job had to be retyped and its options guessed. So the request is saved when the
run starts (`<runtime>/ui/new-job-requests/<run id>.json`) and removed once the job file exists. One still there whose run
isn't going is a planning that didn't finish: Home offers to start it again exactly as asked, or to dismiss it. Nothing is
started by itself.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any

FOLDER = Path("ui") / "new-job-requests"
SAFE_ID = re.compile(r"[A-Za-z0-9._-]{1,80}")
KEEP_DAYS = 14


def _folder(runtime: Path) -> Path:
    return Path(runtime) / FOLDER


def request_key(params: dict[str, Any], fallback: str) -> str:
    key = str(params.get("idempotency_key") or "").strip()
    return "draft:" + key if SAFE_ID.fullmatch(key) else fallback


def fingerprint(params: dict[str, Any]) -> str:
    """Equivalent launch parameters suggest repeat attempts, while lineage proves completion."""
    comparable = {k: v for k, v in params.items() if k != "idempotency_key" and not str(k).startswith("_")}
    return hashlib.sha256(json.dumps(comparable, sort_keys=True, default=str).encode()).hexdigest()


def existing_work(runtime: Path, record: dict[str, Any], shared: list[dict[str, Any]] | None = None) -> tuple[list[str], bool]:
    """Return possible local/shared coverage and whether a job has verified request lineage."""
    from orchestrator import job_overlap
    params = record["params"]
    key = record.get("request_id") or request_key(params, record["id"])
    feature = params.get("feature")
    description = job_overlap.description_of(params)
    candidates = []
    represented = False
    folder = Path(runtime) / "jobs"
    jobs = []
    for path in [*folder.glob("*.json"), *(folder / "archive").glob("*.json")]:
        if re.search(r"_task_\d+$", path.stem):
            continue
        try:
            job = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(job, dict):
            jobs.append((path.stem, job))
    for entry in shared or []:
        if not isinstance(entry, dict) or not entry.get("job_id"):
            continue
        authoritative = entry.get("authoritative_job")
        jobs.append((str(entry["job_id"]), {**entry, **(authoritative if isinstance(authoritative, dict) else {})}))
    for job_id, job in jobs:
        if job.get("planning_run_id") == record["id"] or job.get("planning_request_id") == key:
            represented = True
        plan = job.get("plan") if isinstance(job.get("plan"), dict) else {}
        unknown_remote_scope = bool(job.get("machine") and not job.get("feature"))
        if (not feature or job.get("feature") == feature or unknown_remote_scope or any(
                job_overlap.similarity(description, str(text or "")) for text in
                (job.get("title"), job.get("raw_input"), plan.get("summary"), job.get("summary")))):
            candidates.append(job_id)
    return list(dict.fromkeys(candidates)), represented


def save(runtime: Path, run_id: str, params: dict[str, Any], title: str = "", now: float | None = None) -> None:
    """Keep the request a New job run was started with (the person's own fields; the server's `_` working keys left out)."""
    from orchestrator import private_files
    if not isinstance(run_id, str) or not SAFE_ID.fullmatch(run_id):
        return
    kept = {k: v for k, v in params.items() if not str(k).startswith("_") and k != "allow_duplicate"}
    private_files.write_json(_folder(runtime) / f"{run_id}.json",
                             {"id": run_id, "request_id": params.get("_retry_root") or request_key(params, run_id), "title": title, "params": json.loads(json.dumps(kept, default=str)),
                              "at": time.time() if now is None else now})


def done(runtime: Path, run_id: str) -> None:
    """The run made its job: nothing to keep."""
    if isinstance(run_id, str) and SAFE_ID.fullmatch(run_id):
        (_folder(runtime) / f"{run_id}.json").unlink(missing_ok=True)


def get(runtime: Path, run_id: str) -> dict[str, Any] | None:
    if not isinstance(run_id, str) or not SAFE_ID.fullmatch(run_id):
        return None
    try:
        data = json.loads((_folder(runtime) / f"{run_id}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return {**data, "id": run_id} if isinstance(data, dict) and isinstance(data.get("params"), dict) else None


def archive_attempt(runtime: Path, run_id: str, error: str = "") -> None:
    """Keep a compact retry receipt without retaining attachments or launch parameters."""
    from orchestrator import private_files
    record = get(runtime, run_id)
    if record is None:
        return
    receipt = {"id": run_id, "request_id": record.get("request_id") or request_key(record["params"], run_id),
               "at": record.get("at") or time.time(),
               "summary": str(record["params"].get("summary") or record.get("title") or "")[:200],
               "error": str(error or "")[:2000]}
    private_files.write_json(_folder(runtime) / "history" / f"{run_id}.json", receipt)
    done(runtime, run_id)


def history(runtime: Path) -> list[dict[str, Any]]:
    attempts = []
    for path in (_folder(runtime) / "history").glob("*.json"):
        try:
            receipt = json.loads(path.read_text(encoding="utf-8"))
            if time.time() - float(receipt["at"]) > KEEP_DAYS * 86400:
                path.unlink(missing_ok=True)
            else:
                attempts.append(receipt)
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return attempts


def unfinished(runtime: Path, running: set[str], now: float | None = None, *, shared: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Requests whose run is no longer going and made no job, newest first: what Home offers to start again. Ones older
    than KEEP_DAYS are dropped."""
    now = time.time() if now is None else now
    found = []
    folder = _folder(runtime)
    for path in sorted(folder.glob("*.json")) if folder.is_dir() else []:
        record = get(runtime, path.stem)
        if record is None or path.stem in running:
            continue
        if now - float(record.get("at") or 0) > KEEP_DAYS * 86400:
            path.unlink(missing_ok=True)
            continue
        params = record["params"]
        candidates, represented = existing_work(runtime, record, shared)
        found.append({"id": path.stem, "request_id": record.get("request_id") or request_key(params, path.stem), "at": record.get("at"), "summary": str(params.get("summary") or record.get("title") or "")[:200],
                      "type": str(params.get("type") or "freestyle"), "yolo": bool(params.get("yolo")),
                      "start": not bool(params.get("no_dispatch")), "feature": params.get("feature"),
                      "fingerprint": fingerprint(params), "candidate_job_ids": candidates, "represented": represented,
                      "description": str(params.get("summary") or record.get("title") or "")})
    return sorted(found, key=lambda r: -float(r.get("at") or 0))
