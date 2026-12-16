"""How well the orchestration does its work, measured the same way every time.

    python3 -m tests.e2e.orchestration_eval                      run every scenario and compare with the saved baseline
    python3 -m tests.e2e.orchestration_eval --scenario bug_fix   only that one (repeat for several)
    python3 -m tests.e2e.orchestration_eval --save-baseline      keep this run as the baseline (commit it with the change it belongs to)

Each scenario is a real job, from `orchestrator job create` to its outcome, in a throwaway repository with a scripted model. The model
always behaves the same, so a difference is the orchestration's: its prompts, routing, checks and recovery. Nothing here runs with an
ordinary job, and the numbers come from what jobs already record (execution_measures, model_attempts, the verification the job page
shows). Real models vary from run to run; their results are on the Activity page, not here.

Exits 1 when a scenario didn't end as it should, whatever the baseline says, or when something got worse than the baseline. A job
that should stop must also stop for the reason the scenario is about: one that crashed on the way would otherwise pass for it.
Exits 2 when the baseline itself can't be used. A run with a wrong ending is never saved as one.
Time is reported but never judged: it depends on the computer.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from orchestrator import blockers, design_system, execution_measures, experience_loop, model_attempts
from tests.e2e.quality_benchmark import MODEL, BenchmarkProject

BASELINE = Path(__file__).with_name("orchestration_baseline.json")
BONUS = "Add a long-word bonus: a word with 7 or more letters scores 10 extra points"
SCORING = {"wordgame/scoring.py", "tests/test_scoring.py"}
REFERENCE = "missing: Licensed word list folder"
TOGETHER = "the finished tasks failed the project's checks together"
NO_MODEL = "no allowed model can do the step"
NO_LICENSE = "the computer has no license for the build"
# what is asked, how the scripted model behaves, why the job should stop (when it should), and the files the work needs to touch
SCENARIOS = {
    "bug_fix": {"type": "bug", "request": "heavier('tea', 'zoo') returns 'tea'; it must return the higher-scoring word, 'zoo'", "behaviour": "bug_fix",
                "files": {"wordgame/compare.py", "tests/test_heavier.py"}},
    "feature": {"request": BONUS, "files": SCORING},
    "ui_change": {"request": "Say on the web page that words of seven or more letters score a bonus", "behaviour": "ui_change",
                  "files": {"web/index.html", "tests/test_page.py"}},
    "multi_task": {"request": BONUS, "behaviour": "two_tasks", "files": SCORING | {"README.md"}},
    "model_fallback": {"request": BONUS, "behaviour": "first_model_gone", "files": SCORING},
    "missing_reference": {"request": BONUS, "behaviour": "needs_reference", "files": set(), "stops": REFERENCE},
    "recovery": {"request": BONUS, "behaviour": "prose_first,builder_stops_early", "files": SCORING},
    "corrected": {"request": BONUS, "behaviour": "two_tasks,break_integration,fix_works", "files": SCORING | {"README.md", "tests/test_docs.py"}},
    "failed_verification": {"request": BONUS, "behaviour": "two_tasks,break_integration", "files": SCORING | {"README.md", "tests/test_docs.py"}, "stops": TOGETHER},
    "other_model_can": {"request": BONUS, "behaviour": "first_model_no_tools", "files": SCORING},
    "unlicensed_build": {"request": BONUS, "build": "echo 'No valid Unity Editor license found. Please activate your license.'; exit 1",
                         "files": set(), "stops": NO_LICENSE},
    "missing_capability": {"request": BONUS, "behaviour": "no_model_has_tools", "files": set(), "stops": NO_MODEL},
}
COMPARE = """from wordgame.scoring import score


def heavier(a: str, b: str) -> str:
    \"\"\"The word that scores more.\"\"\"
    return a if score(a) < score(b) else b
"""
SMOKE = """import unittest

from wordgame.compare import heavier


class SmokeTests(unittest.TestCase):
    def test_equal_words_return_a_word(self):
        self.assertEqual(heavier("tea", "tea"), "tea")
"""
PAGE = "<!doctype html>\n<title>Word Duel</title>\n<main>\n  <h1>Word Duel</h1>\n</main>\n"
PLACEHOLDER = "import unittest  # tests go here\n"   # a plan may only name files the project has
# What Orchestrator itself adds on purpose: a bug's regression case, and the design standard a project's first UI job starts
OWN_FILES = ("docs/test-cases/", design_system.CANONICAL_PATH)
TOKEN_SLACK = 0.05   # prompts name temporary folders and dates, so their length moves a little between runs
# for each measure: whether more is better, and how much it may move before it counts
JUDGED = {"verified": (True, 0), "first_pass": (True, 0), "interventions": (False, 0), "corrections": (False, 0),
          "unneeded_files": (False, 0), "avoidable_attempts": (False, 0), "model_calls": (False, 0), "tokens": (False, TOKEN_SLACK)}


def stop_reason(job: dict) -> str:
    """Why the job stopped, from what it recorded: one of the reasons a scenario can be about, else its own last words."""
    said = str(job.get("last_error") or "")
    kind = (job.get("blocker") or blockers.detect(said) or {}).get("kind")  # as the job page reads it
    if reason := {"capability": NO_MODEL, "license": NO_LICENSE}.get(kind):
        return reason
    if missing := [r["name"] for r in job.get("required_resources") or [] if r["name"] in said]:
        return f"missing: {', '.join(missing)}"
    if not said and (job.get("final_verification") or {}).get("result") == "failed":
        return TOGETHER
    return f"something else: {said[:200] or (job.get('blocker') or {}).get('detail') or job.get('status')}"


def as_it_should(asked: dict, row: dict) -> bool:
    """Whether a job ended the way its scenario is about: verified, or stopped for a person for that very reason."""
    if "stops" in asked:
        return row["ends"] == "needs_person" and not row["verified"] and row["stopped_because"] == asked["stops"]
    return row["ends"] == "ok" and row["verified"]


def run(name: str) -> dict:
    """One scenario, from request to outcome."""
    asked = SCENARIOS[name]
    project = BenchmarkProject([MODEL])
    try:
        project.prepare(name, asked.get("behaviour", ""), control=False)
        if asked.get("behaviour") == "bug_fix":
            (project.root / "wordgame/compare.py").write_text(COMPARE)
            (project.root / "tests/test_heavier.py").write_text(SMOKE)
        if asked.get("behaviour") == "ui_change":
            (project.root / "web").mkdir()
            (project.root / "web/index.html").write_text(PAGE)
            (project.root / "tests/test_page.py").write_text(PLACEHOLDER)
        if "break_integration" in asked.get("behaviour", ""):
            (project.root / "tests/test_docs.py").write_text(PLACEHOLDER)
        if asked.get("build"):
            config = project.root / ".orchestrator/project.json"
            config.write_text(json.dumps({**json.loads(config.read_text()), "build_command": asked["build"]}, indent=2) + "\n")
        if project.git("status", "--porcelain"):
            project.git("add", "-A")
            project.git("commit", "-qm", "Prepare the scenario")
            project.git("push", "-q", "origin", "main")
        base, start = project.git("rev-parse", "main"), time.monotonic()
        made = project.orchestrator("job", "create", "--request", "-", "--type", asked.get("type", "feature"), "--start", "--yolo", "--free", "--json",
                                    input=asked["request"], timeout=180)
        created = json.loads(made.stdout or "{}")
        if "job" not in created:
            raise RuntimeError(f"{name}: no job was made. {made.stdout[-1500:]}\n{made.stderr[-1500:]}")
        waited = project.orchestrator("job", "wait", created["job"], "--json", "--timeout", "300", timeout=330)
        shown = json.loads(waited.stdout or "{}")
        seconds = round(time.monotonic() - start, 1)
        if "result" not in shown or shown["result"] == "timeout":
            raise RuntimeError(f"{name}: the job never came to an end. {waited.stdout[-1500:]}\n{waited.stderr[-1500:]}")
        runtime = project.root / ".orchestrator"
        path = next(p for folder in ("jobs", "jobs/archive") for p in (runtime / folder).glob(f"{created['job']}.json"))
        job = json.loads(path.read_text())
        spent = model_attempts.summary(runtime / "logs" / "model-attempts.jsonl")
        changed = set(project.git("diff", "--name-only", f"{base}...{shown['branch']}", check=False).splitlines()) if shown["branch"] else set()
        corrections = execution_measures.corrections(job)
        lessons = execution_measures.measures([job], experience_loop.stored_lessons(project.root))
        row = {"ends": shown["result"], "verified": shown["verified"],
                "first_pass": shown["verified"] and corrections == 0,
                # a stop nobody should have been needed for counts like an answer the person gave
                "interventions": execution_measures.person_interventions(job) + (shown["result"] == "needs_person"),
                "corrections": corrections, "unneeded_files": sorted(f for f in changed - asked["files"] if not f.startswith(OWN_FILES)), "model_calls": len(project.llm_calls()),
                "avoidable_attempts": spent["avoidable"], "tokens": sum(spent["tokens_by_job"].values()), "recurring_problems": lessons["problems_that_came_back"],
                "seconds": seconds, "stopped_on": (shown.get("state") or {}).get("label") if not shown["verified"] else None,
                "stopped_because": stop_reason(job) if not shown["verified"] else None}
        return {**row, "as_expected": as_it_should(asked, row)}
    finally:
        project.cleanup()


def summarize(rows: dict[str, dict]) -> dict:
    """The measures a change to the orchestration should move, over the scenarios that were run."""
    verified = [r for r in rows.values() if r["verified"]]
    each = lambda key: round(sum(r[key] for r in verified) / len(verified), 2) if verified else None
    return {"scenarios": len(rows), "ended_as_expected": sum(r["as_expected"] for r in rows.values()), "verified": len(verified),
            "first_pass_verified": sum(r["first_pass"] for r in rows.values()),
            "interventions_per_job": round(sum(r["interventions"] for r in rows.values()) / len(rows), 2) if rows else None,
            "tokens_per_verified": each("tokens"), "seconds_to_verified": each("seconds"),
            "unneeded_files": sum(len(r["unneeded_files"]) for r in rows.values()), "recurring_problems": sum(r["recurring_problems"] for r in rows.values())}


def compare(rows: dict[str, dict], baseline: dict[str, dict]) -> tuple[list[str], list[str]]:
    """(what got worse, what got better) against the baseline, scenario by scenario."""
    worse, better = [], []
    for name, row in rows.items():
        before = baseline.get(name)
        if before is None:
            continue
        for key, (more_is_better, slack) in JUDGED.items():
            was, now = (len(x[key]) if isinstance(x[key], list) else float(x[key]) for x in (before, row))
            if abs(now - was) <= slack * was:
                continue
            (better if (now > was) == more_is_better else worse).append(f"{name}: {key.replace('_', ' ')} {before[key]} → {row[key]}")
    return worse, better


def wrong(rows: dict[str, dict]) -> list[str]:
    """The scenarios that didn't end as they should, in words."""
    return [f"{name}: ended {row.get('ends')} ({row.get('stopped_because') or 'verified'}), expected {SCENARIOS[name].get('stops') or 'verified work'}"
            for name, row in rows.items() if not as_it_should(SCENARIOS[name], {"ends": None, "verified": False, "stopped_because": None, **row})]


def unusable(rows: object) -> list[str]:
    """Why these rows can't serve as a baseline, or []: every scenario, every measure, and every one of them ended as it should."""
    if not isinstance(rows, dict) or not all(isinstance(r, dict) for r in rows.values()):
        return ["it holds no scenarios"]
    found = [f"{name} is missing" for name in SCENARIOS if name not in rows] + [f"{name} isn't a scenario" for name in rows if name not in SCENARIOS]
    for name, row in rows.items():
        for key in JUDGED:
            value = row.get(key)
            if not isinstance(value, list if key == "unneeded_files" else (int, float)) or (not isinstance(value, list) and not 0 <= value < float("inf")):
                found.append(f"{name} has no usable {key.replace('_', ' ')}")
    return found + (wrong(rows) if not found else [])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--scenario", action="append", choices=SCENARIOS)
    parser.add_argument("--output", type=Path, help="Write the report here as JSON")
    parser.add_argument("--save-baseline", action="store_true")
    args = parser.parse_args(argv)
    if args.save_baseline and args.scenario:
        parser.error("a baseline holds every scenario, so leave out --scenario")
    baseline = {}
    if not args.save_baseline:
        try:
            baseline = json.loads(BASELINE.read_text(encoding="utf-8"))["scenarios"]
            bad = unusable(baseline)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            bad = [str(exc)]
        if bad:
            print(f"{BASELINE.name} can't be compared with: {'; '.join(bad)}. Make a new one with --save-baseline.", file=sys.stderr)
            return 2
    rows = {}
    for name in args.scenario or SCENARIOS:
        print(f"Running {name}", file=sys.stderr, flush=True)
        rows[name] = run(name)
    worse, better = compare(rows, baseline)
    failed = wrong(rows)
    report = {"summary": summarize(rows), "wrong": failed, "worse": worse, "better": better, "scenarios": rows}
    text = json.dumps(report, indent=2, ensure_ascii=False) + "\n"
    if args.output:
        args.output.write_text(text, encoding="utf-8")
    print(text, end="")
    if args.save_baseline:
        if bad := unusable(rows):
            print(f"Not saved as the baseline: {'; '.join(bad)}", file=sys.stderr)
            return 1
        BASELINE.write_text(json.dumps({"summary": report["summary"], "scenarios": rows}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return 1 if worse or failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
