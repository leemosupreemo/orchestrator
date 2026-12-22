"""Whether a job limited to free AI has a free model to build with, known before its plan is approved.

What counts is what is installed and signed in on this computer (project_setup.models_ready_here), not only the models
saved for it in machines.json: that list can predate the free tool. The scheduler uses the same answer (`with_installed`), so
a job shown as ready isn't refused once it is approved."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

BEFORE_START = ("planned", "approved")


def _free_only(job: dict[str, Any]) -> bool:
    from orchestrator.scripts import model_router
    return model_router.job_free_only(job)


def installed(job: dict[str, Any], root: Path) -> list[str]:
    """The free models ready on this computer that `job` may build with, best first."""
    from orchestrator import project_setup
    from orchestrator.scripts import model_router
    ready = set(project_setup.models_ready_here(root))
    return [m for m in model_router.get_prioritized_models(model_router.ModelRole.BUILDER, job.get("allowed_models") or None, free_only=True)
            if m in ready]


def with_installed(job: dict[str, Any], root: Path, machines: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """`machines`, with the free models ready here added to this computer's when `job` may use only free ones."""
    if not _free_only(job):
        return machines
    found = installed(job, root)
    return [{**m, "models": list(dict.fromkeys([*found, *(m.get("models") or [])]))}
            if found and m.get("execution_mode", "local") == "local" else m for m in machines]


def _another_computer_has_one(job: dict[str, Any], machines: list[dict[str, Any]]) -> bool:
    from orchestrator.run_check import model_names_overlap
    from orchestrator.scripts.model_registry import get_model
    allowed = [str(a) for a in job.get("allowed_models") or []]
    free = lambda name: bool((m := get_model(name)) and m.cost_factor == 0.0)
    return any(any(model_names_overlap(a, str(have)) for a in allowed) if allowed else free(str(have))
               for m in machines if m.get("execution_mode", "local") != "local" for have in m.get("models") or [])


def project_is_free_only(root: Path) -> bool:
    try:
        return json.loads((Path(root) / ".orchestrator/config/settings.json").read_text(encoding="utf-8")).get("free_only") is True
    except (OSError, ValueError, AttributeError):
        return False


def missing(job: dict[str, Any], root: Path | None) -> dict[str, Any] | None:
    """Why a planned job limited to free AI can't be built, or None: {"reason", "project"}. `project` says the limit is the
    whole project's, so the job's own switch can't lift it. A check that can't be made holds nothing up."""
    if root is None or job.get("status") not in BEFORE_START or job.get("moved_to"):
        return None
    try:
        if not _free_only(job):
            return None
        from orchestrator import ai_providers, local_references
        names = {str(n) for n in job.get("allowed_machines") or []}
        machines = [m for m in ai_providers.effective_machines(Path(root))
                    if m.get("enabled", True) and m.get("takes_jobs") is not False and (not names or str(m.get("name")) in names)]
        if not machines or _another_computer_has_one(job, machines):
            return None
        here = any(m.get("execution_mode", "local") == "local" for m in machines)
        if here and installed(job, Path(root)):
            return None
        where = f"{local_references.this_computer()} has" if here else "the computers it may use have"
        project = project_is_free_only(Path(root))
    except Exception:
        return None
    return {"project": project,
            "reason": f"This {'project' if project else 'job'} is set to free AI only, and {where} no free model ready to build with."}
