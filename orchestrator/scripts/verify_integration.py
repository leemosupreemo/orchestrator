#!/usr/bin/env python3
"""Merge a feature's job branches (or, with --plan, every branch of the plan being built) in a scratch worktree, build and
test the result, and store the outcome. A plan whose branches work together is kept as the branch integration/plan-<id>, so
that one build can be sent to testers."""
from __future__ import annotations

import argparse
import sys

from common import ROOT, JOBS_DIR, ORCHESTRATOR_RUNTIME_DIR, read_json
from orchestrator import features as feature_store
from orchestrator import integration_check, plan_run
from orchestrator.project_config import PROJECT_CONFIG

DONE = {"discarded", "archived"}


def jobs_of(feature_ids: set[str], finished: bool = False) -> list[dict]:
    """The jobs of these features that are not discarded. `finished` adds merged and archived ones: what an epic is made of."""
    paths = sorted(JOBS_DIR.glob("*.json")) + (sorted((JOBS_DIR / "archive").glob("*.json")) if finished else [])
    jobs = []
    for path in paths:
        if "_task_" in path.stem:
            continue
        job = read_json(path)
        if job.get("feature") in feature_ids and job.get("status") not in DONE:
            jobs.append({**job, "id": path.stem})
    return jobs


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("feature", nargs="?")
    ap.add_argument("--plan", action="store_true", help="every branch of the plan being built (Build the plan)")
    args = ap.parse_args()
    runtime = ORCHESTRATOR_RUNTIME_DIR
    base = PROJECT_CONFIG.base_branch or "main"
    if args.plan:
        run = plan_run.load(runtime)
        if not run:
            print("No plan is being built.")
            return 1
        key, keep_as, what = integration_check.PLAN_KEY, f"integration/plan-{run['id']}", "The plan"
        jobs, branches = None, integration_check.branches_of(jobs_of(set(run.get("features") or [])))
    else:
        if not args.feature:
            ap.error("name a feature, or use --plan")
        feature = feature_store.get(feature_store.load(runtime), args.feature)
        key, keep_as, what = feature["id"], None, f"Feature {feature['name']}"
        jobs = jobs_of({feature["id"]}, finished=True)
        branches = integration_check.branches_of(jobs)
    print(f"{what}: combining {len(branches)} branch(es) onto {base} in a scratch checkout (yours is not touched).")
    result = integration_check.verify(ROOT, base, branches, PROJECT_CONFIG.build_command, PROJECT_CONFIG.test_command, log=print, keep_as=keep_as, jobs=jobs)
    integration_check.save_result(runtime, key, result)
    if not args.plan and feature_store.reopen_if_broken(runtime, key, result):
        print(f"\nFeature {what.removeprefix('Feature ')} was complete and is open again: its jobs no longer work together.")
    print(f"\nResult: {result['status']}")
    for m in result.get("unaccounted") or []:
        print(f"  not in the combination: {m['job']}: {m['why']}")
    for c in result["conflicts"]:
        print(f"  conflict: {c['branch']} ({', '.join(c['files']) or 'files unknown'})")
    for key in ("build", "test"):
        if result[key].get("ran") and not result[key]["ok"]:
            print(f"\n{key} output:\n{result[key]['tail']}")
    return 0 if result["status"] in {"pass", "nothing"} else 1


if __name__ == "__main__":
    sys.exit(main())
