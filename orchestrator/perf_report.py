"""How fast the web app is, worked out from the two logs this computer already keeps (connection_log.py):

- requests.jsonl  what each API call cost the server (the `ms` it took to answer)
- client.jsonl    what the page itself saw: `page_load` (opening the app) and `page_switch` (moving between pages)

Reported per endpoint and per page, because one average hides which call is slow. Background polling (a running job's
output, the log upload) is left out: it answers in about 0 ms, thousands of times, and would make everything look fast.
"""
from __future__ import annotations

import json
import re
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from orchestrator import connection_log

WINDOW_HOURS = 24
MAX_READ_BYTES = 8_000_000
MIN_SAMPLES = 5  # fewer than this is an anecdote, not a number worth ranking
# Calls the page makes on a timer or for the log itself. Not something a person waits for.
POLLING = re.compile(r"^/api/(runs/[^/]+/output|client-log|preview/remote)$")


def endpoint(path: str) -> str:
    """`/api/jobs/20261226-090728-feature-1?x=1` -> `/api/jobs/:id`, so calls to one endpoint add up."""
    path = str(path or "").split("?", 1)[0]
    return re.sub(r"^(/api/(?:jobs|runs|epics))/[^/]+", r"\1/:id", path)


def percentile(sorted_values: list[int], fraction: float) -> int:
    return sorted_values[min(len(sorted_values) - 1, int(len(sorted_values) * fraction))]


def _stats(values: list[int]) -> dict[str, int]:
    values = sorted(values)
    return {"n": len(values), "p50_ms": percentile(values, 0.5), "p95_ms": percentile(values, 0.95), "max_ms": values[-1]}


def read_entries(path: Path, since: float, max_bytes: int = MAX_READ_BYTES) -> list[dict[str, Any]]:
    """The entries newer than `since`, from the end of the file (the part that matters) and no more than `max_bytes` of it."""
    try:
        with path.open("rb") as fh:
            fh.seek(0, 2)
            start = max(0, fh.tell() - max_bytes)
            fh.seek(start)
            text = fh.read().decode("utf-8", "replace")
    except OSError:
        return []
    lines = text.splitlines()
    if start:
        lines = lines[1:]  # the first line is cut in half
    entries = []
    for line in lines:
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(entry, dict) and float(entry.get("at") or 0) >= since:
            entries.append(entry)
    return entries


def _ms(entry: dict[str, Any]) -> int | None:
    try:
        value = int(float(entry.get("ms")))
    except (TypeError, ValueError):
        return None
    return value if value >= 0 else None


def endpoints(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Per endpoint, slowest 95th percentile first. Only GETs a person waits on, not polling or CORS preflights."""
    by_path: dict[str, list[int]] = defaultdict(list)
    for entry in entries:
        if entry.get("event") != "request" or entry.get("method") != "GET":
            continue
        name = endpoint(entry.get("path"))
        ms = _ms(entry)
        if ms is None or not name.startswith("/api/") or POLLING.match(name):
            continue
        by_path[name].append(ms)
    rows = [{"path": name, **_stats(values)} for name, values in by_path.items() if len(values) >= MIN_SAMPLES]
    return sorted(rows, key=lambda row: -row["p95_ms"])


def pages(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Per page, slowest 95th percentile first: how long a person waited from the click until the page was drawn."""
    waits: dict[str, list[int]] = defaultdict(list)
    slowest: dict[str, Counter] = defaultdict(Counter)
    for entry in entries:
        if entry.get("event") not in ("page_switch", "page_load"):
            continue
        ms = _ms(entry)
        page = str(entry.get("page") or "")
        if ms is None or not page:
            continue
        key = f"{page} (opening the app)" if entry["event"] == "page_load" else page
        waits[key].append(ms)
        if entry.get("slow_path"):
            slowest[key][str(entry["slow_path"])] += 1
    rows = []
    for key, values in waits.items():
        if len(values) < MIN_SAMPLES:
            continue
        top = slowest[key].most_common(1)
        rows.append({"page": key, **_stats(values), "usually_waiting_on": top[0][0] if top else ""})
    return sorted(rows, key=lambda row: -row["p95_ms"])


def report(hours: float = WINDOW_HOURS, now: float | None = None) -> dict[str, Any]:
    since = (now if now is not None else time.time()) - hours * 3600
    folder = connection_log.logs_dir()
    server = read_entries(folder / "requests.jsonl", since)
    browser = read_entries(folder / "client.jsonl", since)
    rows = endpoints(server)
    waited = sorted(ms for e in server if e.get("event") == "request" and e.get("method") == "GET"
                    and not POLLING.match(endpoint(e.get("path"))) and (ms := _ms(e)) is not None)
    return {
        "hours": hours,
        "api_samples": len(waited),
        "api_p50_ms": percentile(waited, 0.5) if waited else None,
        "api_p95_ms": percentile(waited, 0.95) if waited else None,
        "endpoints": rows,
        "pages": pages(browser),
    }


def render(data: dict[str, Any], top: int = 12) -> str:
    out = [f"Performance over the last {data['hours']:g} hours (background polling left out)"]
    if data["api_samples"]:
        out.append(f"All API calls: {data['api_samples']} · median {data['api_p50_ms']} ms · 95th percentile {data['api_p95_ms']} ms")
    out.append("")
    if data["endpoints"]:
        out.append(f"{'API call (slowest first)':40}{'n':>6}{'median':>9}{'p95':>9}{'max':>9}")
        for row in data["endpoints"][:top]:
            out.append(f"{row['path'][:39]:40}{row['n']:>6}{row['p50_ms']:>9}{row['p95_ms']:>9}{row['max_ms']:>9}")
    else:
        out.append("No API calls logged in this window.")
    out.append("")
    if data["pages"]:
        out.append(f"{'Page, click to drawn (slowest first)':40}{'n':>6}{'median':>9}{'p95':>9}  usually waiting on")
        for row in data["pages"][:top]:
            out.append(f"{row['page'][:39]:40}{row['n']:>6}{row['p50_ms']:>9}{row['p95_ms']:>9}  {row['usually_waiting_on']}")
    else:
        out.append("No page timings yet: they appear once the web app has been opened since this version was installed.")
    return "\n".join(out)
