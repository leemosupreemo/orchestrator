"""What the heartbeat carries for compute placement, and what it does with the reply (UIServer.start_heartbeat).

Out: this computer's AI usage pools (usage_pools.report, with the AI calls running here), its inventory summary, and
whether it wants the owner's other computers (fleet.due). The inventory is refreshed in the background when it is more
than INVENTORY_MAX_AGE old, so a heartbeat never waits for it.

In: the owner's other computers (fleet.json), this computer's role (admission), and from the pools part the account's
pool secret, hand-made subscription groups, usage holds another computer hit, and AI calls running elsewhere (ai_slots).

Never raises: a heartbeat must not fail over placement.
"""
from __future__ import annotations

import threading
import time
from typing import Any

INVENTORY_MAX_AGE = 300
_refreshing = threading.Event()


def _refresh() -> None:
    try:
        from orchestrator import inventory
        inventory.refresh()
    except Exception:
        pass
    finally:
        _refreshing.clear()


def outgoing() -> dict[str, Any]:
    """{"pools", "inventory", "fleet"} for account.heartbeat."""
    try:
        from orchestrator import ai_slots, fleet, inventory, usage_pools
        current = inventory.load()
        if time.time() - float(current.get("at") or 0) > INVENTORY_MAX_AGE and not _refreshing.is_set():
            _refreshing.set()
            threading.Thread(target=_refresh, name="inventory", daemon=True).start()
        ai = current.get("ai") or {}
        need_secret = usage_pools.load_secret() is None
        pools = usage_pools.report(ai, need_secret, active=ai_slots.active()) if ai or need_secret else None
        return {"pools": pools, "inventory": inventory.summary(current), "fleet": fleet.due()}
    except Exception:
        return {"pools": None, "inventory": None, "fleet": False}


def incoming(reply: Any) -> list[str]:
    """Keep what the reply says. Returns the model families now held because another computer on the same
    subscription used up its allowance."""
    if not isinstance(reply, dict):
        return []
    from orchestrator import admission, ai_slots, fleet, inventory, usage_pools
    if "fleet" in reply:
        try:
            fleet.save(reply["fleet"])
        except Exception:
            pass
    if "role" in reply:
        try:
            admission.save_role(reply["role"])
        except Exception:
            pass
    held: list[str] = []
    if reply.get("pools"):
        try:
            ai = inventory.load().get("ai") or {}
            had_secret = usage_pools.load_secret() is not None
            regrouped = usage_pools.save_manual(reply["pools"])
            ai_slots.save_busy(usage_pools.busy_by_family(reply["pools"], ai))
            held = usage_pools.apply_reply(reply["pools"], ai)
            if regrouped or (not had_secret and usage_pools.load_secret() is not None):
                inventory.path().unlink(missing_ok=True)  # recompute pool ids on the next beat
        except Exception:
            pass
    return held
