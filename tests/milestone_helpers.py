"""Shared by the milestone tests: show a milestone the way a person has to, with evidence for each of its acceptance criteria."""
from orchestrator import milestones


def show(runtime, milestone_id, note="Shown", **kw):
    m = milestones.get(milestones.load(runtime), milestone_id)
    return milestones.record_demonstration(runtime, milestone_id, note, criteria=[f"{note}: {c}" for c in m["acceptance_criteria"]], **kw)
