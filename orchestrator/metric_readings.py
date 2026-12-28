"""Success metrics read back from Mixpanel, so the number shown here is the provider's own.

Mixpanel owns the number and Orchestrator owns the target: nothing is written to Mixpanel, and a number read from it is never
typed over. A metric's saved report (`kpi["report"]`) gives its value, logged as a measurement with `source: "mixpanel"` (one a
day: a later reading that day replaces it). Its event is counted over the last week, which says whether the app is sending it at
all. `kpi["reading"]` keeps when that was, the count and what went wrong.

Read in the background when the metrics are looked at and the last reading is old (`refresh_soon`), so a page never waits for
Mixpanel. The login is the "mixpanel" connection (integrations.Mixpanel).
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
from pathlib import Path
from typing import Any

from orchestrator import analytics, integrations

SOURCE = "mixpanel"
STALE_SECONDS = 4 * 3600
RETRY_SECONDS = 15 * 60       # after a reading that failed
EVENT_DAYS = 7
MAX_REPORTS = 20              # a refresh: Mixpanel allows few queries an hour

_running: set[str] = set()
_running_lock = threading.Lock()


def connection(runtime: Path | None) -> dict[str, str]:
    """The saved Mixpanel login, or {}."""
    try:
        settings = json.loads((Path(runtime) / "config" / "settings.json").read_text(encoding="utf-8")) if runtime else {}
    except (OSError, json.JSONDecodeError):
        return {}
    saved = settings.get("integrations") if isinstance(settings, dict) else None
    creds = saved.get(SOURCE) if isinstance(saved, dict) else None
    return dict(creds) if isinstance(creds, dict) else {}


def _basis(kpi: dict[str, Any], creds: dict[str, str]) -> str:
    """What a reading was of: another event, report, project or login makes it out of date at once."""
    return hashlib.sha256(json.dumps([kpi.get("event"), kpi.get("report"), sorted(creds.items())]).encode()).hexdigest()[:12]


def due(kpi: dict[str, Any], creds: dict[str, str], now: float) -> bool:
    reading = kpi.get("reading") or {}
    if reading.get("basis") != _basis(kpi, creds):
        return True
    return now - float(reading.get("at") or 0) >= (RETRY_SECONDS if reading.get("error") else STALE_SECONDS)


def state(kpi: dict[str, Any], creds: dict[str, str]) -> dict[str, Any]:
    """What the page says about where a metric's number comes from; {} when Mixpanel isn't connected."""
    if not creds:
        return {}
    reading = kpi.get("reading") or {}
    if reading.get("basis") != _basis(kpi, creds):
        return {"source": SOURCE, "state": "reading"}
    found = "error" if reading.get("error") else "receiving" if reading.get("events") else "no-events"
    return {"source": SOURCE, "state": found, "at": reading.get("at"), "events": reading.get("events"), "days": EVENT_DAYS,
            **({"error": reading["error"]} if reading.get("error") else {})}


def refresh(runtime: Path, *, now: float | None = None) -> int:
    """Read every metric that is due and save what came back; how many were read. Each metric's failure is its own."""
    from orchestrator import features
    creds = connection(runtime)
    now = time.time() if now is None else now
    wanted = [(f["id"], dict(k)) for f in features.load(runtime) for k in f.get("kpis") or [] if creds and due(k, creds, now)]
    if not wanted:
        return 0
    source = integrations.Mixpanel(creds)
    counts: dict[str, int] = {}
    trouble = ""
    try:
        counts = source.event_counts(sorted({k["event"] for _, k in wanted}), EVENT_DAYS)
    except integrations.IntegrationError as exc:
        trouble = str(exc)
    found: dict[tuple[str, str], tuple[dict[str, Any], float | None]] = {}
    reports = 0
    for feature_id, kpi in wanted:
        reading: dict[str, Any] = {"at": now, "basis": _basis(kpi, creds), "events": counts.get(kpi["event"], 0)}
        value, error = None, trouble
        if kpi.get("report") and not trouble:
            reports += 1
            try:
                if reports > MAX_REPORTS:
                    raise integrations.IntegrationError("Too many reports to read at once. It is tried again shortly.")
                value = source.report_value(kpi["report"])
            except integrations.IntegrationError as exc:
                error = str(exc)
        if error:
            reading["error"] = error
        found[(feature_id, kpi["id"])] = (reading, value)

    def save(kpi: dict[str, Any], reading: dict[str, Any], value: float | None) -> None:
        if _basis(kpi, creds) != reading["basis"]:   # edited while Mixpanel was answering: this was of something else
            return
        kpi["reading"] = reading
        if value is not None:
            analytics.record_reading(kpi, value, SOURCE, now)
    features.update_kpis(runtime, {key: (lambda k, r=r, v=v: save(k, r, v)) for key, (r, v) in found.items()})
    return len(found)


def refresh_soon(runtime: Path, kpis: list[dict[str, Any]]) -> bool:
    """Start one background refresh when a metric is due; whether one was started."""
    creds = connection(runtime)
    if not creds or not any(due(k, creds, time.time()) for k in kpis):
        return False
    key = str(Path(runtime).resolve())
    with _running_lock:
        if key in _running:
            return False
        _running.add(key)

    def run() -> None:
        try:
            refresh(runtime)
        finally:
            with _running_lock:
                _running.discard(key)
    threading.Thread(target=run, name="metric-readings", daemon=True).start()
    return True
