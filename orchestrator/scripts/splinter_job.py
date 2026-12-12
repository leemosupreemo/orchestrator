#!/usr/bin/env python3
"""Split a job into parts by outcome ("Split into jobs"; progressive decomposition design, "Planning in waves").

Each of the job's spec stories becomes a part: a waiting job with the story's outcome, its "done when", the requirements
it owns and the parts it waits for (living_spec.create_deferred_backlog_jobs, split). The job itself becomes
`decomposed`: it coordinates its parts and never builds. Its tasks are how one part gets done, so they are never turned
into jobs. The parts whose dependencies are done are planned automatically (job_parts.ready_wave).

A plan with one story is one outcome and can't be split by outcome: it is refused with the reason, and the person can
re-plan it as smaller parts with Revise.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from common import now_iso, read_json, write_json
from orchestrator.project_config import PROJECT_CONFIG

ONE_OUTCOME = ("This plan is one outcome, so it can't be split into parts. Use Revise to re-plan it as smaller parts, "
               "each working and verifiable on its own.")
FINISHED = ("decomposed", "completed", "archived", "discarded")


def splinter_job(job_path: Path) -> list[str]:
    """The parts made (their job ids); [] when the job can't be split, with the reason printed."""
    from orchestrator import living_spec, parallel_mece
    job = read_json(job_path)
    if job.get("status") in FINISHED:
        print(f"This job is {job.get('status')}: there is nothing to split.")
        return []
    stories = [s for s in ((job.get("spec") or {}).get("stories") or []) if isinstance(s, dict) and s.get("title")]
    if len(stories) < 2:
        print(ONE_OUTCOME)
        return []
    runtime = PROJECT_CONFIG.runtime_dir
    parts = living_spec.create_deferred_backlog_jobs(runtime, job, split=True)
    if not parts:
        print(job.get("parts_refused") or "No parts were made: each story repeats a job above this one.")
        write_json(job_path, job)
        return []
    job["status"] = "decomposed"
    jobs = [(pid, data) for pid in parts if (data := read_json(runtime / "jobs" / f"{pid}.json"))]
    coverage = parallel_mece.evaluate_parent_coverage(str(job.get("job_id")), job, jobs)
    if coverage:
        job["mece_coverage"] = coverage
        if coverage.get("summary"):
            print(f"      - Coverage (advisory): {coverage['summary']}")
    job["updated_at"] = now_iso()
    write_json(job_path, job)
    print(f"Split into {len(parts)} parts: {living_spec.scope_message(job.get('spec'), split=True)} "
          "Parts that can start are planned automatically.")
    return parts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("job_file", help="Path to the job's JSON file")
    args = parser.parse_args(argv)
    from orchestrator import controller_lease
    made = controller_lease.run_controlled(Path(args.job_file), lambda: splinter_job(Path(args.job_file)))
    return 2 if made == 2 else 0 if made else 1


if __name__ == "__main__":
    sys.exit(main())
