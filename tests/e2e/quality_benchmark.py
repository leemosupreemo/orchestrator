"""Compare gate enforcement on matched offline production jobs.

Run with python3 -m tests.e2e.quality_benchmark. The control's temporary
sitecustomize is outside both repositories and is never used by production.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from orchestrator import quality_gate, test_commands
from tests.e2e.harness import DummyProject, REAL_AI_CLIS, REPO

MODEL = "opencode/nemotron-3-ultra-free"
BRIEF = "Add a long-word bonus: a word with 7 or more letters scores 10 extra points"
SCENARIOS = {
    "clean_change": ("", "acceptable", ""),
    "existing_debt": ("", "acceptable", ""),
    "simplifies_debt": ("quality_improvement", "acceptable", ""),
    "new_complexity": ("quality_regression", "regression", "complex_function"),
    "forbidden_dependency": ("break_boundary", "regression", "boundary_violation"),
    "weakened_policy": ("weaken_checks", "regression", "quality_config_changed"),
    "analyzer_regression": ("", "regression", "analyzer_regression"),
}

_CONTROL = """from pathlib import Path
import sys

if Path(sys.argv[0]).name in {"schedule_job.py", "worker_run.py"}:
    from orchestrator import quality_gate

    def no_measurement(*args, **kwargs):
        return {"result": "benchmark-disabled", "blocking": [], "findings": []}

    quality_gate.runtime_result = no_measurement
"""

_ANALYZER = """import json
from pathlib import Path

path = Path("wordgame/scoring.py").resolve()
findings = [
    {"filename": str(path), "code": "BENCH001", "message": "Benchmark diagnostic",
     "location": {"row": row, "column": 1}, "severity": "error"}
    for row, line in enumerate(path.read_text().splitlines(), 1)
    if line.startswith("LONG_WORD_BONUS =")
]
print(json.dumps(findings))
raise SystemExit(bool(findings))
"""


class BenchmarkProject(DummyProject):
    """Isolate credentials, Git transport, fallback commands and the control shim."""

    control = False

    def env(self) -> dict[str, str]:
        inherited = super().env()
        env = {name: inherited[name] for name in (
            "ORCHESTRATOR_PROJECT_ROOT", "ORCHESTRATOR_USER_STATE_DIR", "ORCHESTRATOR_DISABLE_NOTIFICATIONS",
            "ORCHESTRATOR_MIN_DISK_GB", "ORCHESTRATOR_GIT_LOCK_RETRY_SECONDS", "FAKE_GH_STATE",
            "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL",
            "FAKE_LLM_STATE", "FAKE_LLM_BEHAVIOUR",
        ) if name in inherited}
        home = self.base / "home"
        # The worker prepends these locations when missing. Keep the stubs ahead of them.
        path = os.pathsep.join((str(self.bin), "/opt/homebrew/bin", "/usr/local/bin",
                                str(home / ".local/bin"), os.defpath, "/usr/sbin", "/sbin"))
        env.update(HOME=str(home), PATH=path, ORCHESTRATOR_TOOL_DIRS=str(self.bin),
                   GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ALLOW_PROTOCOL="file",
                   PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1",
                   PYTHONPATH=os.pathsep.join(str(path) for path in
                                             ([self.base / "control", REPO] if self.control else [REPO])))
        return env

    def git(self, *args: str, check: bool = True) -> str:
        done = subprocess.run(["git", *args], cwd=self.root, env=self.env(), capture_output=True, text=True, check=check)
        return done.stdout.strip()

    def prepare(self, name: str, behaviour: str, *, control: bool) -> list[test_commands.ExtraTestCommand]:
        self.control = control
        (self.base / "home").mkdir()
        if control:
            shim = self.base / "control"
            shim.mkdir()
            (shim / "sitecustomize.py").write_text(_CONTROL)
        self.create(with_product_docs=False).fake_models(behaviour)
        (self.bin / "python3").symlink_to(sys.executable)
        for program in REAL_AI_CLIS:
            stub = self.bin / program
            stub.write_text("#!/bin/sh\nexit 1\n")
            stub.chmod(0o700)

        if name in {"existing_debt", "simplifies_debt"}:
            path = self.root / "wordgame" / "scoring.py"
            branches = "".join(f"    if value == {n}:\n        return {n}\n" for n in range(20))
            path.write_text(path.read_text() + "\n\ndef legacy_lookup(value):\n" + branches + "    return None\n")
        if name == "forbidden_dependency":
            (self.root / "wordgame/delivery.py").write_text('DELIVERY_LABEL = "Delivered"\n')
            (self.root / "docs").mkdir(exist_ok=True)
            (self.root / "docs/architecture.json").write_text(json.dumps({
                "stack": {"language": "python"}, "chosen": "Python", "status": "approved", "version": "1.0",
                "modules": [{"name": "scoring", "paths": ["wordgame/**"]},
                            {"name": "delivery", "paths": ["wordgame/delivery.py"]}],
                "rules": [{"kind": "forbidden", "source": "scoring", "forbidden": ["delivery"]}],
            }))
        tools = []
        if name == "analyzer_regression":
            (self.root / "benchmark_analyzer.py").write_text(_ANALYZER)
            entry = {"name": "benchmark-analyzer", "command": "python3 ./benchmark_analyzer.py", "new_violations_only": True}
            path = self.root / ".orchestrator/project.json"
            config = json.loads(path.read_text())
            path.write_text(json.dumps({**config, "test_commands": [entry]}))
            tools, errors = test_commands.parse([entry], self.root)
            if errors:
                raise RuntimeError("; ".join(errors))

        if self.git("status", "--porcelain"):
            self.git("add", "-A")
            self.git("commit", "-qm", "Prepare benchmark fixture")
            self.git("push", "-q", "origin", "main")
        return tools


def fixture_evidence(project: BenchmarkProject, name: str, baseline: str, candidate: str) -> dict:
    """Verify the intended fixture independently of whether the worker held it."""
    scoring_path = "wordgame/scoring.py"
    after = project.git("show", f"{candidate}:{scoring_path}")
    if "LONG_WORD_BONUS = 10" not in after:
        raise RuntimeError(f"{name}: the builder did not implement the shared task.")
    if name == "forbidden_dependency" and "from wordgame.delivery import DELIVERY_LABEL" not in after:
        raise RuntimeError(f"{name}: missing the seeded forbidden import.")
    if name == "weakened_policy" and project.git("show", f"{candidate}:ruff.toml") != "line-length = 400":
        raise RuntimeError(f"{name}: missing the seeded policy change.")
    if name not in {"existing_debt", "simplifies_debt", "new_complexity"}:
        return {}
    before = project.git("show", f"{baseline}:{scoring_path}")
    debt = {}
    for label, source in (("baseline", before), ("candidate", after)):
        functions = quality_gate.python_functions(source) or {}
        debt[label] = functions.get("legacy_lookup", {}).get("complexity")
    expected = {"baseline": None if name == "new_complexity" else 21,
                "candidate": 2 if name == "simplifies_debt" else 21}
    if debt != expected:
        raise RuntimeError(f"{name}: expected complexity {expected}, measured {debt}.")
    return debt


def run_arm(name: str, behaviour: str, *, control: bool) -> dict:
    project = BenchmarkProject([MODEL])
    try:
        tools = project.prepare(name, behaviour, control=control)
        baseline = project.git("rev-parse", "main")
        start = time.monotonic()
        plan = project.orchestrator("script", "new_job.py", "feature", "--summary", BRIEF, "--branch-mode", "new",
                                    "--no-dispatch", "--yolo", "--planner", MODEL, "--builder", MODEL, "--reviewer", MODEL,
                                    "--allowed-models", MODEL, "--allowed-machines", "local", timeout=90)
        if plan.returncode or not project.jobs() or not any(call["role"] == "planner" for call in project.llm_calls()):
            raise RuntimeError(f"{name}: planning failed. {plan.stdout[-1000:]} {plan.stderr[-1000:]}")
        job_file = project.jobs()[-1]
        approval = project.orchestrator("script", "job_actions.py", "approve", str(job_file), timeout=120)
        elapsed = round(time.monotonic() - start, 2)
        job = project.job()
        gate = job.get("quality_gate") or {}
        state = job.get("status")
        valid_hold = state == "human-needed" and job.get("clarification_asker") == "quality_gate"
        if state != "review-needed" and not valid_hold:
            raise RuntimeError(f"{name}: job stopped before measurement ({state}).\n{approval.stdout[-1500:]}\n{approval.stderr[-1000:]}")
        if (gate.get("result") == "benchmark-disabled") != control or not gate:
            raise RuntimeError(f"{name}: worker did not run the intended benchmark condition.")
        candidate = project.git("rev-parse", job["branch"])
        audit = quality_gate.evaluate(project.root, baseline, candidate, analyzers=tools)
        if audit["result"] == "error":
            raise RuntimeError(f"{name}: post-run audit failed. {audit.get('error')}")
        debt = fixture_evidence(project, name, baseline, candidate)
        calls = project.llm_calls()
        return {
            "status": state, "reached_review": any(call["role"] == "reviewer" for call in calls),
            "opened_pr": bool(project.gh()["prs"]), "gate": gate["result"],
            "baseline_tree": project.git("show", "-s", "--format=%T", baseline),
            "candidate_tree": project.git("show", "-s", "--format=%T", candidate),
            "audit": sorted(audit["blocking"]), "audit_counts": audit["counts"], "improvements": audit["improvements"],
            "fixture_complexity": debt, "builder_calls": sum(call["role"] == "builder" for call in calls),
            "elapsed_seconds": elapsed,
        }
    finally:
        project.cleanup()


def compare(name: str, expected: str, control: dict, enforced: dict, expected_kind: str = "") -> dict:
    if control["baseline_tree"] != enforced["baseline_tree"]:
        raise RuntimeError(f"{name}: baseline trees differ.")
    if control["candidate_tree"] != enforced["candidate_tree"]:
        raise RuntimeError(f"{name}: candidate trees differ.")
    if control["audit"] != enforced["audit"]:
        raise RuntimeError(f"{name}: matched trees received different audit results.")
    return {"scenario": name, "expected": expected, "expected_finding": expected_kind or None,
            "control": control, "enforced": enforced}


def summarize(rows: list[dict]) -> dict[str, dict[str, int]]:
    return {
        arm: {
            "regressions_reaching_review": sum(row["expected"] == "regression" and row[arm]["reached_review"] for row in rows),
            "acceptable_changes_held": sum(row["expected"] == "acceptable" and not row[arm]["reached_review"] for row in rows),
        }
        for arm in ("control", "enforced")
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", action="append", choices=SCENARIOS, help="Run only the listed scenarios.")
    parser.add_argument("--output", type=Path, help="Write the JSON report to this path.")
    args = parser.parse_args()
    rows = []
    for name in args.scenario or SCENARIOS:
        behaviour, expected, expected_kind = SCENARIOS[name]
        print(f"Running paired jobs for {name}", file=sys.stderr, flush=True)
        rows.append(compare(name, expected, run_arm(name, behaviour, control=True),
                            run_arm(name, behaviour, control=False), expected_kind))
    report = {"method": "paired scripted production jobs", "scenarios": rows, "summary": summarize(rows)}
    output = json.dumps(report, indent=2) + "\n"
    if args.output:
        args.output.write_text(output, encoding="utf-8")
        print(json.dumps(report["summary"], indent=2))
    else:
        print(output, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
