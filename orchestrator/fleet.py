"""What the owner's other computers offer, as the control plane last said (their inventory summaries). Asked for with
the heartbeat about once a minute and kept in `~/.orchestrator/fleet.json` (the per-user state folder), so placement can
weigh them without a network call. Only the owner's own computers, from the owner's own account.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

REFRESH_SECONDS = 60


def path() -> Path:
    from orchestrator.project_config import user_state_dir
    return user_state_dir() / "fleet.json"


def load(file: Path | None = None) -> dict[str, Any]:
    try:
        data = json.loads((file or path()).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"at": 0, "computers": []}
    if not isinstance(data, dict) or not isinstance(data.get("computers"), list):
        return {"at": 0, "computers": []}
    return data


def due(now: float | None = None, file: Path | None = None) -> bool:
    return (time.time() if now is None else now) - float(load(file).get("at") or 0) >= REFRESH_SECONDS


def save(computers: Any, now: float | None = None, file: Path | None = None) -> None:
    if not isinstance(computers, list):
        return
    clean = [{"id": str(c.get("id") or ""), "name": str(c.get("name") or ""), "online": c.get("online") is True,
              "inventory": c.get("inventory") if isinstance(c.get("inventory"), dict) else {}}
             for c in computers if isinstance(c, dict)]
    file = file or path()
    file.parent.mkdir(parents=True, exist_ok=True)
    temporary = file.with_suffix(".tmp")
    temporary.write_text(json.dumps({"at": time.time() if now is None else now, "computers": clean}), encoding="utf-8")
    os.chmod(temporary, 0o600)
    os.replace(temporary, file)
