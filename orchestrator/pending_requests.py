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
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def _folder(runtime: Path) -> Path:
    return Path(runtime) / FOLDER


def request_key(params: dict[str, Any], fallback: str) -> str:
    key = str(params.get("idempotency_key") or "").strip()
    return "draft:" + key if SAFE_ID.fullmatch(key) else fallback


def fingerprint(params: dict[str, Any]) -> str:
    """Equivalent launch parameters suggest repeat attempts, while lineage proves completion."""
    comparable = {k: v for k, v in params.items() if k != "idempotency_key" and not str(k).startswith("_")}
    return hashlib.sha256(json.dumps(comparable, sort_keys=True, default=str).encode()).hexdigest()


def clean_text(value: Any, limit: int = 2000) -> str:
    """Plain text for display: terminal escape sequences and control characters are removed."""
    text = _ANSI.sub("", str(value or ""))
    return _CONTROL.sub(" ", text).strip()[:limit]


_AI_LIMIT_RE = re.compile(r"usage limit|quota|rate limit|free_ai_exhausted|no eligible ai|no model with usage|all models.*(?:exhausted|limit)", re.I)
_OFFLINE_RE = re.compile(r"\boffline\b|disconnected|connection refused|timed out|network is unreachable|could not resolve|tunnel", re.I)
_INVALID_OUT_RE = re.compile(r"invalid json|jsondecodeerror|malformed|invalid output|could not parse|empty response", re.I)
_ARCHITECT_RE = re.compile(r"architect|verification failed|revis(?:e|ion)", re.I)
_INPUT_RE = re.compile(r"clarification|needs your input|missing information|answer question", re.I)
_REQ_RE = re.compile(r"disk space|no space left|enospc|license|not installed|missing tool|prerequisite", re.I)


def _cut_off(run: dict[str, Any]) -> bool:
    """The run was ended from outside (a signal, a restart, a stop nobody here asked for), so it never got to say how it went."""
    code = run.get("exit_code")
    killed = isinstance(code, int) and (code < 0 or code in (129, 130, 137, 143))
    return killed or bool(run.get("stopped") and run.get("stop_reason") != "user")


def classify_outcome(run: dict[str, Any] | None = None, error: str = "") -> dict[str, Any]:
    """Separate why planning stopped from the planning lifecycle state, so interruptions and waiting states aren't shown as failures."""
    run = run if isinstance(run, dict) else {}
    text = clean_text(error or run.get("error_summary") or "")
    if run.get("stopped") and run.get("stop_reason") == "user":
        return {
            "status": "paused",
            "headline": "Planning paused",
            "explanation": "You stopped this planning run. Your request is saved.",
            "auto_resume": False,
        }
    # A run that was cut off left only whatever it was printing, not a reason, so its text isn't read for one. One with nothing
    # recorded at all (Orchestrator restarted during it) isn't the AI's failure either.
    cut_off = _cut_off(run) or not (run or text)
    text = "" if cut_off else text
    result = run.get("result") if isinstance(run.get("result"), dict) else {}
    if result.get("free_ai_exhausted") or result.get("no_eligible_ai") or _AI_LIMIT_RE.search(text):
        return {
            "status": "waiting_ai",
            "headline": "Waiting for AI availability",
            "explanation": "Planning will resume automatically when an eligible model becomes available.",
            "auto_resume": True,
        }
    if _OFFLINE_RE.search(text):
        return {
            "status": "waiting_computer",
            "headline": "Waiting for computer",
            "explanation": "Planning will resume automatically when online.",
            "auto_resume": True,
        }
    if _REQ_RE.search(text):
        return {
            "status": "requirement_missing",
            "headline": "Requirement missing",
            "explanation": "A required tool, license, or disk space is missing before planning can finish.",
            "auto_resume": False,
        }
    if _INPUT_RE.search(text):
        return {
            "status": "needs_input",
            "headline": "Needs your input",
            "explanation": text or "More information is needed before planning can finish.",
            "auto_resume": False,
        }
    if _ARCHITECT_RE.search(text):
        return {
            "status": "refining",
            "headline": "Refining plan",
            "explanation": "The plan needed revisions before it could be finalized.",
            "auto_resume": False,
        }
    if cut_off or _INVALID_OUT_RE.search(text):
        return {
            "status": "interrupted",
            "headline": "Planning interrupted",
            "explanation": "Planning stopped before the plan was ready. Your request is saved.",
            "auto_resume": False,
            "cut_off": cut_off,
        }
    return {
        "status": "failed",
        "headline": "Planning failed",
        "explanation": "The AI couldn’t make a usable plan. Your request is saved.",
        "auto_resume": False,
    }


def _ids(value: Any) -> set[str]:
    items = value if isinstance(value, (list, tuple, set)) else [value]
    return {str(item) for item in items if item not in (None, "")}


def associated(params: dict[str, Any], job: dict[str, Any]) -> bool:
    """A job is related to a request only through the same feature or an explicit requirement it names. Sharing a project, or
    similar wording, is not a relationship, and neither is a job with no feature: a request that names none matches nothing."""
    feature = params.get("feature")
    if feature and job.get("feature") == feature:
        return True
    wanted = _ids(params.get("requirement_ids") or params.get("requirement_id"))
    return bool(wanted & (_ids(job.get("requirement_ids")) | _ids(job.get("requirement_id"))))


def _jobs(runtime: Path, shared: list[dict[str, Any]] | None) -> list[tuple[str, dict[str, Any]]]:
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
    return jobs


def _product_jobs(runtime: Path, params: dict[str, Any]) -> list[str]:
    """The job of each approved part of the product plan ("" for one without), when the request is the product's own pitch, word
    for word: what Build project sends. Asking for the whole product again asks for exactly that plan."""
    from orchestrator import epics, prd
    parts = [str(e.get("job") or "") for e in epics.load(runtime)["epics"] if e.get("status") == "approved"]
    if not parts:
        return []
    pitch = clean_text(prd.split(prd.read_text(Path(runtime).parent) or "").get("pitch"), 20000)
    return parts if pitch and clean_text(params.get("summary"), 20000) == pitch else []


def existing_work(runtime: Path, record: dict[str, Any], shared: list[dict[str, Any]] | None = None) -> tuple[list[str], bool]:
    """The one reconciliation policy, from most to least certain. Returns (jobs to review, whether the request is proven done).

    1. A job carrying this exact planning request id, or this exact planning run id: the request produced work (done).
    2. (Equivalent failed attempts are grouped by `consolidate`; they never imply a job exists.)
    3. The request is the product's own pitch and every approved part of the product plan has its job (done). With only some of
       them there, those jobs are offered for review.
    4. A job with the same feature or an explicit requirement association: offered for review before a retry.
    5. Otherwise nothing relates, and the request can be retried independently.
    No model is asked, and a project's other jobs are never assumed to cover a request."""
    params = record["params"]
    key = record.get("request_id") or request_key(params, record["id"])
    jobs = _jobs(runtime, shared)
    known = {job_id for job_id, _ in jobs}
    parts = _product_jobs(runtime, params)
    candidates, represented = [p for p in parts if p in known], bool(parts) and all(p in known for p in parts)
    for job_id, job in jobs:
        if job.get("planning_run_id") == record["id"] or job.get("planning_request_id") == key:
            represented = True
        elif associated(params, job):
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


def archive_request(runtime: Path, record: dict[str, Any], running: set[str]) -> None:
    """Keep the original inputs for Restore, unlike dismissing an attempt."""
    from orchestrator import private_files
    ids = [record["id"], *siblings(runtime, record, running)]
    records = [item for key in ids if (item := get(runtime, key))]
    private_files.write_json(_folder(runtime) / "archived" / f"{record['id']}.json",
                             {"at": time.time(), "attempts": records})
    for key in ids:
        done(runtime, key)


def archived_requests(runtime: Path) -> list[dict[str, Any]]:
    """Home only needs the title and id, never the private launch parameters."""
    result = []
    for path in (_folder(runtime) / "archived").glob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if time.time() - data["at"] > KEEP_DAYS * 86400:
                path.unlink(missing_ok=True)
                continue
            record = data["attempts"][0]
            summary = record["params"].get("summary") or record.get("title") or "Planning request"
            result.append({"id": path.stem, "summary": clean_text(summary, 200), "at": data["at"]})
        except (OSError, ValueError, KeyError, IndexError, TypeError):
            continue
    return sorted(result, key=lambda item: -item["at"])


def restore_request(runtime: Path, run_id: str) -> bool:
    from orchestrator import private_files
    if not SAFE_ID.fullmatch(run_id):
        return False
    path = _folder(runtime) / "archived" / f"{run_id}.json"
    if not path.is_file():
        return False
    data = json.loads(path.read_text(encoding="utf-8"))
    records = data["attempts"]
    if time.time() - data["at"] > KEEP_DAYS * 86400 or any(not SAFE_ID.fullmatch(r["id"]) for r in records):
        return False
    for record in records:
        private_files.write_json(_folder(runtime) / f"{record['id']}.json", {**record, "restored_at": time.time()})
    path.unlink()
    return True


def archive_attempt(runtime: Path, run_id: str, error: str = "") -> None:
    """Keep a compact retry receipt without retaining attachments or launch parameters."""
    from orchestrator import private_files
    record = get(runtime, run_id)
    if record is None:
        return
    receipt = {"id": run_id, "request_id": record.get("request_id") or request_key(record["params"], run_id),
               "at": record.get("at") or time.time(),
               "summary": clean_text(record["params"].get("summary") or record.get("title") or "", 200),
               "error": clean_text(error)}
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


def unfinished(runtime: Path, running: set[str], now: float | None = None, *, shared: list[dict[str, Any]] | None = None,
               coverage_known: bool = True) -> list[dict[str, Any]]:
    """Requests whose run is no longer going and made no job, newest first: what Home offers to start again. Ones older
    than KEEP_DAYS are dropped. `coverage_known` is False when other computers' jobs couldn't be read, so nothing can be
    ruled out: those requests need a review before any retry."""
    now = time.time() if now is None else now
    found = []
    folder = _folder(runtime)
    for path in sorted(folder.glob("*.json")) if folder.is_dir() else []:
        record = get(runtime, path.stem)
        if record is None or path.stem in running:
            continue
        if now - float(record.get("restored_at") or record.get("at") or 0) > KEEP_DAYS * 86400:
            path.unlink(missing_ok=True)
            continue
        params = record["params"]
        candidates, represented = existing_work(runtime, record, shared)
        text = clean_text(params.get("summary") or record.get("title") or "")
        found.append({"id": path.stem, "request_id": record.get("request_id") or request_key(params, path.stem), "at": record.get("at"),
                      "summary": text[:200], "type": str(params.get("type") or "freestyle"), "yolo": bool(params.get("yolo")),
                      "start": not bool(params.get("no_dispatch")), "feature": params.get("feature"),
                      "fingerprint": fingerprint(params), "candidate_job_ids": candidates, "represented": represented,
                      "coverage_unknown": not coverage_known and not represented, "description": text})
    return sorted(found, key=lambda r: -float(r.get("at") or 0))


def consolidate(requests: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One entry per request: attempts sharing a request id, or equivalent launch parameters, are the same request tried again.
    The newest attempt leads; every attempt id stays so they can all be settled together."""
    entries: list[dict[str, Any]] = []
    index: dict[str, dict[str, Any]] = {}
    for attempt in sorted(requests, key=lambda r: -float(r.get("at") or 0)):
        keys = [k for k in (attempt.get("request_id"), attempt.get("fingerprint")) if k]
        entry = next((index[k] for k in keys if k in index), None)
        if entry is None:
            entry = {**attempt, "attempts": []}
            entries.append(entry)
        else:
            entry["candidate_job_ids"] = list(dict.fromkeys([*entry["candidate_job_ids"], *attempt["candidate_job_ids"]]))
            entry["coverage_unknown"] = entry["coverage_unknown"] or attempt["coverage_unknown"]
        entry["attempts"].append(attempt)
        for k in keys:
            index[k] = entry
    return entries


def planning_now(runtime: Path, running: set[str]) -> tuple[set[str], set[str]]:
    """The request ids and launch fingerprints of the planning runs going now: another start of the same request is refused."""
    ids, prints = set(), set()
    for run_id in running:
        record = get(runtime, run_id)
        if record is not None:
            ids.add(record.get("request_id") or request_key(record["params"], run_id))
            prints.add(fingerprint(record["params"]))
    return ids, prints


def siblings(runtime: Path, record: dict[str, Any], running: set[str]) -> list[str]:
    """The other attempts of the same request (same request id or equivalent launch parameters) that aren't running."""
    key = record.get("request_id") or request_key(record["params"], record["id"])
    print_ = fingerprint(record["params"])
    found = []
    folder = _folder(runtime)
    for path in sorted(folder.glob("*.json")) if folder.is_dir() else []:
        other = get(runtime, path.stem)
        if other is None or path.stem == record["id"] or path.stem in running:
            continue
        if (other.get("request_id") or request_key(other["params"], path.stem)) == key or fingerprint(other["params"]) == print_:
            found.append(path.stem)
    return found
