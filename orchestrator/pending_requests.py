"""New job requests whose planning hasn't produced a job yet, so one that dies keeps what the person asked for.

A New job run only writes its job file when planning finishes. Until then, what the person chose (the type, YOLO, start
automatically, the branch, files, links) lived only in the run's command line: a run that died (the service restarted,
the machine slept) took it along, and the job had to be retyped and its options guessed. So the request is saved when the
run starts (`<runtime>/ui/new-job-requests/<run id>.json`) and removed once the job file exists. One still there whose run
isn't going is a planning that didn't finish: Home offers to start it again exactly as asked, or to dismiss it. Nothing is
started by itself.
"""
from __future__ import annotations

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


def save(runtime: Path, run_id: str, params: dict[str, Any], title: str = "", now: float | None = None) -> None:
    """Keep the request a New job run was started with (the person's own fields; the server's `_` working keys left out)."""
    from orchestrator import private_files
    if not isinstance(run_id, str) or not SAFE_ID.fullmatch(run_id):
        return
    kept = {k: v for k, v in params.items() if not str(k).startswith("_") and k != "allow_duplicate"}
    private_files.write_json(_folder(runtime) / f"{run_id}.json",
                             {"id": run_id, "title": title, "params": json.loads(json.dumps(kept, default=str)),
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
    return data if isinstance(data, dict) and isinstance(data.get("params"), dict) else None


def unfinished(runtime: Path, running: set[str], now: float | None = None) -> list[dict[str, Any]]:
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
        found.append({"id": path.stem, "at": record.get("at"), "summary": str(params.get("summary") or record.get("title") or "")[:200],
                      "type": str(params.get("type") or "freestyle"), "yolo": bool(params.get("yolo")),
                      "start": not bool(params.get("no_dispatch"))})
    return sorted(found, key=lambda r: -float(r.get("at") or 0))
