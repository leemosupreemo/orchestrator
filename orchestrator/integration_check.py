"""Do a feature's jobs work together?

Each job is built and tested alone on its own branch. This merges all of a feature's job branches onto the base
branch in a throwaway git worktree (your checkout is never touched) and runs the project's build and test commands
on the result. It reports which branches merge cleanly, which conflict and in which files, and whether the combined
code builds and passes. The result is stored with the heads it used, so it can say when it is out of date.
"""
from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

from orchestrator import worktrees

TAIL = 2500  # characters of command output kept


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)


def branch_heads(root: Path, branches: list[str]) -> dict[str, str]:
    """Branch -> commit, for branches that exist."""
    out = {}
    for b in branches:
        r = _git(root, "rev-parse", "--verify", "--quiet", f"refs/heads/{b}")
        if r.returncode == 0:
            out[b] = r.stdout.strip()
    return out


BLOCKING = ("conflict", "build-failed", "test-failed")   # "error" (no base branch) and "nothing" (fewer than two branches) prove nothing either way


def blocking(result: dict[str, Any] | None) -> bool:
    """Whether a check found the jobs don't work together: they conflict, or the combination doesn't build or pass its tests."""
    return bool(result) and result.get("status") in BLOCKING


def proves(result: dict[str, Any] | None) -> bool:
    """Whether a check is positive evidence the combined jobs work: it passed AND actually built or ran the tests. A pass in a project
    with neither command configured, a check that couldn't run (`error`) and "nothing to combine" prove nothing either way."""
    return bool(result) and result.get("status") == "pass" and bool((result.get("build") or {}).get("ran") or (result.get("test") or {}).get("ran"))


def why_not_proof(result: dict[str, Any]) -> str:
    if result.get("status") == "pass":
        return "it ran neither a build nor tests (no build or test command is set for this project)"
    return str(result.get("error") or "it couldn't run")


def describe(result: dict[str, Any]) -> str:
    status = result.get("status")
    if status == "conflict":
        return "the jobs conflict: " + ", ".join(c["branch"] for c in result.get("conflicts") or []) if result.get("conflicts") else "the jobs conflict"
    return {"build-failed": "the combined code doesn't build", "test-failed": "the combined code fails its tests"}.get(status, "the jobs don't work together")


PLAN_KEY = "plan"  # the result for the plan being built (Build the plan), beside each feature's


def result_path(runtime: Path, feature_id: str) -> Path:
    return runtime / "integration" / f"{feature_id}.json"


def load_result(runtime: Path, feature_id: str) -> dict[str, Any] | None:
    try:
        return json.loads(result_path(runtime, feature_id).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def is_stale(result: dict[str, Any] | None, base_head: str, heads: dict[str, str]) -> bool:
    """True when the base or a branch has moved since the check ran."""
    return bool(result) and (result.get("base_head") != base_head or result.get("heads") != heads)


def _run_command(command: str, cwd: Path, timeout: int) -> dict[str, Any]:
    try:
        res = subprocess.run(command, cwd=cwd, shell=True, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"ran": True, "ok": False, "timed_out": True, "tail": f"Timed out after {timeout} s."}
    text = ((res.stdout or "") + (res.stderr or "")).strip()
    return {"ran": True, "ok": res.returncode == 0, "tail": text[-TAIL:]}


def verify(root: Path, base: str, branches: list[str], build_command: str | None, test_command: str | None,
           timeout: int = 900, log: Callable[[str], None] = lambda s: None, keep_as: str | None = None, jobs: int = 0) -> dict[str, Any]:
    """`keep_as`: when everything merges, builds and passes, keep the combination as this local branch (to deliver it).
    `jobs`: how many jobs the thing being checked has in all. With fewer than two branches left to combine but two or more jobs,
    the rest are already merged, so the combination is the base branch (plus the one branch): it is built and tested as it stands."""
    heads = branch_heads(root, branches)
    base_head = _git(root, "rev-parse", f"refs/heads/{base}").stdout.strip() or _git(root, "rev-parse", base).stdout.strip()
    result: dict[str, Any] = {"at": time.time(), "base": base, "base_head": base_head, "heads": heads, "missing": [b for b in branches if b not in heads],
                              "merged": [], "conflicts": [], "build": {"ran": False}, "test": {"ran": False}, "status": "pass"}
    if not base_head:
        return {**result, "status": "error", "error": f"The base branch {base} wasn't found."}
    if len(heads) < 2 and jobs < 2:
        return {**result, "status": "nothing", "error": "Fewer than two of this feature's jobs have a branch, so there is nothing to combine."}

    try:
        with worktrees.scratch(root, base_head, prefix="orchestrator-verify-") as work:
            combined = _combine(work, heads, result, build_command, test_command, timeout, log)
            if keep_as and combined["status"] == "pass":
                kept = _git(work, "branch", "-f", keep_as, "HEAD")
                if kept.returncode == 0:
                    combined["branch"] = keep_as
                    log(f"Kept the combination as the branch {keep_as}.")
            return combined
    except worktrees.WorktreeError as exc:
        return {**result, "status": "error", "error": str(exc)}


def _combine(work: Path, heads: dict[str, str], result: dict[str, Any], build_command: str | None, test_command: str | None,
             timeout: int, log: Callable[[str], None]) -> dict[str, Any]:
    """Merges each branch into the scratch checkout, then builds and tests the result."""
    env_user = ["-c", "user.name=Orchestrator", "-c", "user.email=orchestrator@localhost"]
    for branch, sha in heads.items():
        log(f"Merging {branch}...")
        m = subprocess.run(["git", *env_user, "merge", "--no-ff", "--no-edit", sha], cwd=work, capture_output=True, text=True)
        if m.returncode == 0:
            result["merged"].append(branch)
            continue
        files = [f for f in _git(work, "diff", "--name-only", "--diff-filter=U").stdout.splitlines() if f]
        result["conflicts"].append({"branch": branch, "files": files})
        subprocess.run(["git", "merge", "--abort"], cwd=work, capture_output=True)
    if result["conflicts"]:
        result["status"] = "conflict"  # a partly merged tree says nothing useful about build or tests
        return result
    for key, command in (("build", build_command), ("test", test_command)):
        if not command:
            continue
        log(f"Running {key}: {command}")
        result[key] = _run_command(command, work, timeout)
        if not result[key]["ok"]:
            result["status"] = f"{key}-failed"
            break
    return result


def save_result(runtime: Path, feature_id: str, result: dict[str, Any]) -> None:
    path = result_path(runtime, feature_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(result, indent=2), encoding="utf-8")
