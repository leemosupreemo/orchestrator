"""The one decision of what a job's main button does: the job's own state (`web/server.py` `job_state`), settled against what is
actually proven. Home, the job header and the run page all show the result; the job page's cards report and never choose.

`job_state` knows where the job is in its life. It can't see whether the work is proven, so on its own it offered Merge or Mark
complete for a job the completion gate would refuse, and Resume for one with nothing left to build.
"""
from __future__ import annotations

from typing import Any

from orchestrator import verification_status

FINISH = ("merge", "complete")
STOPPED = ("Partially complete", "Stopped")  # the general "it stopped" states, not one that names its own way on


def wants_verification(state: dict[str, Any]) -> bool:
    """Whether the verification summary can change this state's button, so a list needn't work it out for every job."""
    action = (state.get("next") or {}).get("action")
    return action in FINISH or (action == "resume" and state.get("label") in STOPPED)


def decide(state: dict[str, Any], verification: dict[str, Any] | None) -> dict[str, Any]:
    """`state` with the button its evidence allows. `verification` is `verification_status.summarize` of the same job."""
    if not verification or not wants_verification(state) or verification["state"] == verification_status.COMPLETE:
        return state
    action = verification.get("action")
    finishing = state["next"]["action"] in FINISH  # the gate would refuse to finish it: say what is missing instead
    asking = bool(action) and action["action"] == "add_reference"
    checking = bool(action) and (asking or action["action"] == verification_status.RETRY["action"]) and not _unbuilt(verification)
    if not finishing and not checking:
        return state
    said = [verification["why"], verification["next"]] if finishing else ["Everything is built.", verification["why"], "" if asking else "Retrying won't rebuild it."]
    label = "Work isn't finished" if verification["state"] == verification_status.PENDING else verification["headline"]
    return {**state, "label": label, "tone": "failed" if verification["state"] == verification_status.FAILED else "attention",
            "reason": " ".join(p if p.endswith((".", "!", "?", "…")) else f"{p}." for p in said if p), "next": action}


def _unbuilt(verification: dict[str, Any]) -> bool:
    from orchestrator import requirement_status
    rows = verification.get("requirements") or []
    return not rows or any(r["status"] == requirement_status.NOT_IMPLEMENTED for r in rows)
