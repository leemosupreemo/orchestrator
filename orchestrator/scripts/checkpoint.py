#!/usr/bin/env python3
"""A parent-level checkpoint (architectural oversight slice 3: docs/superpowers/specs/2026-12-01-architectural-oversight-
design.md). Between waves of a consequential job's parts, the Senior Architect (a verifier model from another family than
the planner, where one is allowed) looks at what the finished parts built against the job's requirements, its non-goals and
the approved architecture, and answers with a structured decision (oversight.parse_checkpoint). The answer is recorded on
the job (`checkpoints`); a blocker holds the parts it names (oversight.held_parts) until the person decides.

Started by the parts loop (UIServer.parts_tick) when oversight.checkpoint_due; it never plans or builds anything itself.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Callable

from common import PROMPTS_DIR, ROOT, now_iso, read_json, write_json
from orchestrator import architecture, built_early, job_lineage, job_parts, oversight
from orchestrator.project_config import PROJECT_CONFIG


DIFF_PER_PART = 6000      # characters of each finished part's diff the architect is shown
DIFF_TOTAL = 30_000


def git_diff(sha: str) -> str:
    """What one commit changed (stat and patch), from the repository's objects, so a part built on another branch, or a
    worktree, is read from its own commit, not from what this checkout happens to have."""
    import subprocess
    done = subprocess.run(["git", "show", "--stat", "--patch", "--no-color", "--format=commit %H%n%s", sha],
                          cwd=str(ROOT), capture_output=True, text=True, timeout=60)
    return done.stdout if done.returncode == 0 else f"(commit {sha} isn't in this repository)"


def evidence(job: dict[str, Any], find: Callable[[str], dict[str, Any] | None], diff: Callable[[str], str] = git_diff) -> str:
    """What the architect is shown: the job's requirements, non-goals and constraints; the findings still open from earlier
    checkpoints (to confirm resolved or not); each piece of finished work, the job's own Part 1 included (what it owns, its
    summary, its review and the diff of its commits); and each remaining part (its done-when and what it waits for)."""
    spec = job.get("spec") if isinstance(job.get("spec"), dict) else {}
    lines = [f"# Job: {job.get('title')} ({job.get('job_id')})", "", "## Requirements"]
    lines += [f"- {r.get('id')}: {r.get('text')}" for r in spec.get("functional_requirements") or [] if isinstance(r, dict)]
    for title, key in (("Non-goals (must not be built)", "non_goals"), ("Constraints", "constraints")):
        items = [str(x.get("text") if isinstance(x, dict) else x) for x in spec.get(key) or []]
        if items:
            lines += ["", f"## {title}", *[f"- {x}" for x in items]]
    still_open = oversight.open_findings(job)
    if still_open:
        lines += ["", "## Findings still open (say which are now resolved, by id, in `resolved`)"]
        lines += [f"- {f.get('id')} ({f.get('state')}): {f.get('recommendation')} [{', '.join(f.get('evidence') or [])}]" for f in still_open]
    numbered = job_parts.numbers(job)
    done_ids = set(oversight._done_parts(job, find, shared_branch=job_parts.shared_branch_enabled(ROOT)))
    done, left, budget = [], [], DIFF_TOTAL
    entries = ([(str(job.get("job_id")), job)] if job.get("story") else []) + [(pid, find(pid)) for pid in job_parts.part_ids(job)]
    for pid, part in entries:
        if not part:
            continue
        story = part.get("story") if isinstance(part.get("story"), dict) else {}
        head = f"### Part {numbered.get(pid, '?')}: {story.get('title') if part is job else part.get('title')} (id {pid}; owns {', '.join(story.get('covers') or []) or 'no requirement'})"
        if pid in done_ids:
            review = part.get("review_outcome") if isinstance(part.get("review_outcome"), dict) else {}
            patch = ""
            for sha in oversight._commits(part):
                if budget <= 0:
                    break
                text = diff(sha)[:min(DIFF_PER_PART, budget)]
                budget -= len(text)
                patch += text + "\n"
            done += [head, f"Summary: {' '.join(str(part.get('builder_summary') or part.get('summary') or '').split())[:600]}",
                     f"Review: {review.get('verdict') or 'none'}" + (f"; {str(review.get('feedback'))[:400]}" if review.get("feedback") else ""),
                     "Diff:" if patch else "Diff: no commits recorded", *([patch.rstrip()] if patch else []), ""]
        elif part is not job:
            credited = built_early.credits(job, pid)
            left += [head, "Done when:" if built_early.wanted(part) else "Done when: not stated",
                     *[f"  {n}. {c}{' [credited as already built]' if c in credited else ''}" for n, c in enumerate(built_early.wanted(part), 1)],
                     f"Waits for: {', '.join(str(d) for d in part.get('depends_on') or []) or 'nothing'}", ""]
    return "\n".join(lines + ["", "## Finished work", *done, "## Remaining parts", *left])


def in_finished_work(job: dict[str, Any], find: Callable[[str], dict[str, Any] | None], completed: list[str]) -> Callable[[str], bool]:
    """Whether a file is in the code of some finished part: read from the commits, since this checkout may be elsewhere."""
    import subprocess
    commits = [c for pid in completed for c in oversight._commits(job if pid == job.get("job_id") else find(pid) or {})]

    def exists(path: str) -> bool:
        return bool(path) and any(subprocess.run(["git", "cat-file", "-e", f"{c}:{path}"], cwd=str(ROOT), capture_output=True,
                                                 timeout=15).returncode == 0 for c in commits)
    return exists


def record(path: Path, entry: dict[str, Any], apply: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]:
    latest = read_json(path)  # the job may have changed while the architect worked: add only the checkpoint
    if apply:
        apply(latest)
    oversight.add_checkpoint(latest, entry)
    latest.pop("checkpoint_running", None)
    write_json(path, latest)
    return entry


def run(path: Path, llm: Callable[..., Any] | None = None) -> dict[str, Any] | None:
    job = read_json(path)
    find = job_lineage.finder(PROJECT_CONFIG.runtime_dir)
    completed = oversight._done_parts(job, find)
    base = {"at": now_iso(), "completed": completed, "basis": oversight.checkpoint_basis(job, find, ROOT)}
    from model_registry import get_model
    from model_router import ModelRole, get_prioritized_models
    planner_family = getattr(get_model(str(job.get("actual_planner_used") or job.get("planner") or "")), "family", None)
    options = get_prioritized_models(role=ModelRole.VERIFIER, allowed_models=job.get("allowed_models"), avoid_family=planner_family)
    if not options:  # nothing can check it: say so, never hold the job for it
        return record(path, {**base, "decision": "proceed", "unavailable": True, "findings": [],
                             "summary": "No architect model is available here, so this checkpoint wasn't run."})
    if llm is None:
        from llm import extract_json_block, note_automatic_models, run_llm
        note_automatic_models(job)
        llm = lambda prompt: (lambda out: (extract_json_block(out[0]), out[1]))(  # noqa: E731
            run_llm(options[0], prompt, cwd=ROOT, allowed_models=job.get("allowed_models"), role=ModelRole.VERIFIER, job_type="feature-plan", avoid_family=planner_family))
    prompt = ((PROMPTS_DIR / "checkpoint.md").read_text(encoding="utf-8") + "\n" + architecture.context_block(ROOT, "verifier")
              + "\n" + evidence(job, find))
    reply = None
    for attempt in (1, 2):
        try:
            text, model = llm(prompt if attempt == 1 else prompt + "\n\nReply with the JSON object only.")
            raw = json.loads(text, strict=False)
            reply = {**oversight.parse_checkpoint(raw, job_parts.part_ids(job)), "model": model}
            break
        except (ValueError, oversight.CheckpointError) as exc:
            print(f"  Checkpoint answer unreadable ({exc}).", flush=True)
    if reply is None:
        return record(path, {**base, "decision": "proceed", "unavailable": True, "findings": [],
                             "summary": "The architect's checkpoint answer couldn't be read, so this checkpoint wasn't applied."})
    entry = {**base, **reply}
    builders = [pid for pid in completed if job_parts._review_evidence(job if pid == job.get("job_id") else find(pid) or {})[0]]

    def credit(latest: dict[str, Any]) -> None:
        for pid in built_early.apply(latest, raw, find, builders, in_finished_work(job, find, completed)):
            early = built_early.summary(latest, find(pid) or {}, job_parts.numbers(latest))
            print(f"  {(find(pid) or {}).get('title') or pid}: {(early or {}).get('label') or 'already built'}.", flush=True)
        built_early.settle(latest, entry, find, now_iso())

    record(path, entry, credit)
    print(f"Checkpoint: {entry['decision']}. {entry['summary']}", flush=True)
    correct(path)
    return entry


def correct(path: Path) -> str:
    """Bounded automatic correction within the approved scope (oversight.auto_correctable): "fix a finished part first"
    makes the corrective part the person's button makes; "revise the remaining plan" re-plans once per job
    (MAX_AUTO_REPLANS). The findings are then "being fixed": only a later checkpoint resolves them. Anything else, or
    anything outside the scope, waits for the person. Returns what it did ("fix part", "re-plan" or "")."""
    import job_actions
    job = read_json(path)
    last = oversight.last_checkpoint(job) or {}
    if last.get("resolved") or last.get("unavailable"):
        return ""
    targets = oversight.auto_correctable(job, last)
    if not targets:
        return ""
    if last.get("decision") == "correct_implementation":
        if job_actions.fix_part_from_checkpoint(path, job, last) != 0:
            return ""
        job = read_json(path)
        for f in oversight.open_findings(job):
            if f.get("state") == "fixing":
                f["auto_fixed"] = True
        write_json(path, job)
        print("  Made a part to fix it, within the job's approved scope; the next checkpoint checks it.", flush=True)
        return "fix part"
    if last.get("decision") == "revise_remaining_plan" and int(job.get("auto_replans") or 0) < oversight.MAX_AUTO_REPLANS:
        change = ("The architect's checkpoint found the remaining parts' plan no longer fits what was built:\n"
                  + "\n".join(f"- {f.get('recommendation')} ({', '.join(f.get('evidence') or [])})" for f in targets)
                  + "\nRevise only the parts not yet built, within the approved requirements.")
        job["auto_replans"] = int(job.get("auto_replans") or 0) + 1
        for f in targets:
            f.update(state="fixing", fix_part="re-plan", auto_fixed=True)
        last["resolved"] = {"by": "automatic re-plan", "at": now_iso()}
        write_json(path, job)
        job_actions.revise(path, change, "", "")
        print("  Re-planned the remaining parts once, within the approved scope; the next checkpoint checks it.", flush=True)
        return "re-plan"
    return ""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("job")
    args = parser.parse_args(argv)
    path = Path(args.job).resolve()
    if not path.is_file():
        print(f"Job not found: {path}")
        return 1
    from orchestrator import controller_lease
    entry = controller_lease.run_controlled(path, lambda: run(path))
    if entry == 2:  # another run controls the job: nothing was checked
        return 2
    job = read_json(path)
    if entry and oversight.needs_person(job):
        try:
            import subprocess
            subprocess.run([sys.executable, str(Path(__file__).resolve().parent / "notify.py"), "Architect checkpoint: needs you",
                            f"{job.get('title')}: {entry.get('summary')}", str(job.get("job_id") or "")], cwd=str(ROOT), check=False)
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
