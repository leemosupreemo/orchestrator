#!/usr/bin/env python3
from __future__ import annotations

import argparse
import contextlib
import copy
import json
import os
os.environ["AI_REQUEST_SOURCE"] = "orchestrator"
import re
import shlex
import shutil
import socket
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

# Force line-buffering for stdout/stderr to ensure logs stream immediately
try:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(line_buffering=True)
except:
    pass

SCRIPTS_DIR = Path(__file__).resolve().parent

from common import (
    normalize_branch_mode,
    emit_progress,
    interactive,
    CONFIG_DIR,
    LOGS_DIR,
    OUTPUT_DIR,
    ROOT,
    StatusBar,
    find_latest_runtime_log,
    format_job_id,
    get_repo_state,
    PROJECT_CONFIG_FILE,
    dirty_file_hashes,
    project_config_hash,
    files_changed_between,
    gh_comment,
    is_firebase_configured,
    now_iso,
    print_phase,
    read_json,
    record_clarification,
    answer_without_person,
    run,
    run_shell,
    slugify,
    update_issue_status,
    write_json as _write_json,
)
from open_or_update_pr import open_or_update_pr, push_branch_for_review
from run_builder import BuilderClarificationNeeded, run_builder
from run_build_and_tests import DiskFullError, already_verified, rebind_verified_commit, require_build_space, run_build_and_tests
from llm import extract_json_block, note_automatic_models
from orchestrator.project_config import PROJECT_CONFIG
from orchestrator import blockers, builder_check, controller_lease, first_packages, job_runs, keep_moving, model_outcomes, quality_gate, required_resources, reuse_brief, run_events, scope_check, step_up, task_growth, usage_limits, work_order
from model_router import builder_for_task, resolve_builder_model


from typing import Callable, List, Optional, Tuple

VERIFY_ONLY_ENV = "ORCHESTRATOR_VERIFY_ONLY"  # set by `--verify-only`: rerun the checks and rejudge, build nothing
YOLO_KEYS = ("yolo", "is_yolo")  # the app's YOLO switch; the app writes both spellings


def refresh_yolo(job: dict[str, Any], job_path: Path) -> bool:
    """Pick up the YOLO switch from the job file: the app can turn it on or off while this worker runs (YOLO all)."""
    try:
        on_disk = read_json(job_path)
    except Exception:
        return bool(job.get("is_yolo"))
    for key in YOLO_KEYS:
        if key in on_disk:
            job[key] = on_disk[key]
    return bool(job.get("is_yolo") or job.get("yolo"))


EXTERNAL_JOB_KEYS = (
    "yolo", "is_yolo", "waived", "parts_set_aside", "already_built", "checkpoint_running",
    "outcome_verification", "merge_confirmed", "restored_at",
    "discovered_in", "follow_up_to", "supersedes", "intake_measures",
    "intent_baseline", "controller",
)


class OwnershipTransferredError(RuntimeError):
    """Raised when a job's ownership moved or its owner_epoch advanced on disk while this worker ran."""


def write_json(path: Path, data: Any) -> None:
    """Atomically save `data` under an exclusive advisory lock for job files, preserving concurrent external UI/sync fields
    and fencing against ownership transfer (`moved_to` or higher `owner_epoch`)."""
    if isinstance(data, dict) and path.parent.name == "jobs" and path.is_file():
        from orchestrator import account, private_files

        def _merge(on_disk: dict[str, Any]) -> dict[str, Any]:
            disk_epoch = account.job_epoch(on_disk)
            mem_epoch = account.job_epoch(data)
            if (on_disk.get("moved_to") and not data.get("moved_to")) or disk_epoch > mem_epoch:
                raise OwnershipTransferredError(
                    f"Ownership transferred while worker ran (moved_to={on_disk.get('moved_to')!r}, epoch={disk_epoch} > {mem_epoch})."
                )
            from orchestrator import controller_lease
            if other := controller_lease.superseded(on_disk, controller_lease.HELD.get("run_id")):  # another run controls this job now
                raise OwnershipTransferredError(
                    f"Another run took over controlling this job (run {other.get('run_id')} on {other.get('machine')}); this one stops writing to it.")
            for key in EXTERNAL_JOB_KEYS:
                if key in on_disk:
                    data[key] = on_disk[key]
            if "controller" not in on_disk:
                data.pop("controller", None)  # given up on disk: this copy must not write it back
            return data

        private_files.update_json(path, _merge)
        return
    _write_json(path, data)

def is_process_running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    else:
        return True


def current_git_branch() -> str:
    return subprocess.check_output(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        cwd=str(ROOT),
    ).decode("utf-8").strip()


def job_branch_name(job: dict, issue_number: int | None) -> str:
    """`ai/issue-<n>-<title>` for a GitHub job; plain git has no issue, so its local reference names the branch."""
    if issue_number:
        return f'ai/issue-{issue_number}-{slugify(job["title"])}'
    return f'ai/job-{job.get("job_ref") or job["job_id"].rsplit("-", 1)[-1]}-{slugify(job["title"])}'


def _cleanup_stale_git_state(cwd: Path) -> None:
    """Best-effort cleanup of stale git lockfiles and orphaned worktree registrations."""
    git_dir = cwd / ".git"
    if git_dir.is_file():
        try:
            content = git_dir.read_text(encoding="utf-8", errors="replace").strip()
            if content.startswith("gitdir:"):
                raw = Path(content.split(":", 1)[1].strip())
                git_dir = raw if raw.is_absolute() else (cwd / raw)
        except OSError:
            pass
    if git_dir.is_dir():
        for lock_name in ("index.lock", "HEAD.lock"):
            lock_path = git_dir / lock_name
            if lock_path.is_file():
                try:
                    lock_path.unlink()
                except OSError:
                    pass
        worktrees_dir = git_dir / "worktrees"
        if worktrees_dir.is_dir():
            try:
                for wt in worktrees_dir.iterdir():
                    locked = wt / "locked"
                    gitdir_ref = wt / "gitdir"
                    if locked.is_file() and gitdir_ref.is_file():
                        target = Path(gitdir_ref.read_text(encoding="utf-8", errors="replace").strip())
                        if not target.exists():
                            locked.unlink(missing_ok=True)
            except OSError:
                pass
    subprocess.run(["git", "worktree", "prune"], cwd=str(cwd), capture_output=True, text=True, check=False)


def _format_git_checkout_error(branch: str, base_branch: str, exc: subprocess.CalledProcessError, detail: str = "") -> RuntimeError:
    """Turn a raw git checkout CalledProcessError into an actionable message with steps to fix it."""
    msg = (detail or getattr(exc, "stderr", "") or getattr(exc, "stdout", "") or "").strip()
    lower = msg.lower()
    if "already used by worktree" in lower or "already checked out" in lower:
        steps = (
            "How to fix:\n"
            "- Switch away from that branch in the other worktree, or open that worktree folder to run the job.\n"
            "- Or change the job's branch mode to 'Create a new branch' (or 'Don't create or switch branches')."
        )
        headline = f"Could not check out branch '{branch}' because it is already checked out in another git worktree."
    elif "invalid reference" in lower or "did not match any file" in lower or "pathspec" in lower:
        steps = (
            "How to fix:\n"
            "- Run `git fetch origin` and `git branch -a` in the project folder to verify the branch name.\n"
            f"- Or change the job's branch mode to 'Create a new branch' to start from '{base_branch}'."
        )
        headline = f"Could not check out branch '{branch}' because it does not exist locally or on origin."
    elif ".lock" in lower or "unable to create" in lower:
        steps = (
            "How to fix:\n"
            "- Wait for any other git command or IDE git operation to finish, then retry.\n"
            "- If no git process is running, remove the stale `.git/index.lock` file and retry."
        )
        headline = f"Could not check out branch '{branch}' because git's lockfile is held by another process."
    else:
        steps = (
            "How to fix:\n"
            "- Run `git status` and `git worktree list` in the project folder to see what is blocking checkout.\n"
            "- Or change the job's branch mode to 'Create a new branch' (or 'Don't create or switch branches')."
        )
        headline = f"Could not check out branch '{branch}' (git exited with status {exc.returncode})."
    parts = [headline]
    if msg:
        parts.append(msg)
    parts.append(steps)
    return RuntimeError("\n\n".join(parts))


def _checkout_branch_with_recovery(
    branch: str,
    base_branch: str,
    job: dict,
    *,
    allow_current_fallback: bool = False,
) -> str:
    """Check out `branch`, autocorrecting stale locks, orphaned worktrees, remote-only refs, or stale branch metadata."""
    try:
        run(["git", "checkout", "-f", branch], cwd=ROOT)
        return branch
    except subprocess.CalledProcessError as exc:
        _cleanup_stale_git_state(ROOT)
        retry = subprocess.run(["git", "checkout", "-f", branch], cwd=str(ROOT), capture_output=True, text=True, check=False)
        if retry.returncode == 0:
            return branch

        has_remote = subprocess.run(
            ["git", "show-ref", "--verify", "--quiet", f"refs/remotes/origin/{branch}"],
            cwd=str(ROOT), capture_output=True, check=False,
        ).returncode == 0
        if has_remote:
            track = subprocess.run(
                ["git", "checkout", "-f", "-B", branch, f"origin/{branch}"],
                cwd=str(ROOT), capture_output=True, text=True, check=False,
            )
            if track.returncode == 0:
                return branch

        if allow_current_fallback:
            try:
                active = current_git_branch()
            except Exception:
                active = ""
            if active and active != "HEAD" and active != branch:
                print(f"      - Could not check out '{branch}'; continuing on current branch '{active}'.")
                job["branch"] = active
                return active
            if base_branch and base_branch != branch:
                print(f"      - Could not check out '{branch}'; falling back to '{base_branch}'.")
                run(["git", "checkout", "-f", base_branch], cwd=ROOT)
                job["branch"] = base_branch
                return base_branch

        raise _format_git_checkout_error(branch, base_branch, exc, getattr(retry, "stderr", "") or getattr(retry, "stdout", "")) from exc


def _resolve_git_dir(root: Path) -> Path:
    """Resolve the real .git directory, following gitdir: files for worktrees."""
    git_dir = root / ".git"
    if git_dir.is_file():
        try:
            content = git_dir.read_text(encoding="utf-8", errors="replace").strip()
            if content.startswith("gitdir:"):
                resolved = Path(content.split(":", 1)[1].strip())
                if not resolved.is_absolute():
                    resolved = (root / resolved).resolve()
                return resolved
        except OSError:
            pass
    return git_dir


def _try_clear_stale_index_lock(root: Path, min_age_seconds: float = 10.0) -> bool:
    """Remove .git/index.lock only when older than min_age_seconds and lsof confirms no process holds it."""
    lock = _resolve_git_dir(root) / "index.lock"
    if not lock.exists():
        return False
    try:
        age = time.time() - lock.stat().st_mtime
    except OSError:
        return False
    if age < min_age_seconds:
        return False
    lsof_bin = shutil.which("lsof") or ("/usr/sbin/lsof" if Path("/usr/sbin/lsof").exists() else None)
    if not lsof_bin:
        return False
    try:
        probe = subprocess.run([lsof_bin, str(lock)], capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return False
    # lsof exits 1 with empty stdout when no process has the file open; fail closed on 0 or >1.
    if probe.returncode != 1 or probe.stdout.strip():
        return False
    try:
        lock.unlink(missing_ok=True)
        print(f"      - Removed stale {lock.name} (no active process, age {int(age)}s).")
        return True
    except OSError:
        return False


def _parse_untracked_overwrite_paths(detail: str) -> list[str]:
    """Extract relative file paths from git's 'untracked working tree files would be overwritten' error."""
    paths: list[str] = []
    collecting = False
    for raw_line in detail.splitlines():
        lower = raw_line.lower()
        if "untracked working tree files would be overwritten" in lower:
            collecting = True
            continue
        if not collecting:
            continue
        if "please move or remove them" in lower or (raw_line and not raw_line[0].isspace()):
            break
        item = raw_line.strip()
        if not item:
            continue
        if len(item) >= 2 and item[0] == '"' and item[-1] == '"':
            try:
                item = item[1:-1].encode("utf-8").decode("unicode_escape")
            except UnicodeDecodeError:
                item = item[1:-1]
        paths.append(item)
    return paths


def _remove_identical_untracked_files(root: Path, branch: str, paths: list[str]) -> tuple[list[str], list[str]]:
    """Unlink colliding untracked files whose git blob hash matches origin/<branch>:<path>."""
    removed: list[str] = []
    remaining: list[str] = []
    root_resolved = root.resolve()
    env = {**os.environ, "LC_ALL": "C"}
    for rel in paths:
        if not rel or rel.startswith("-") or Path(rel).is_absolute():
            remaining.append(rel)
            continue
        candidate = root / rel
        try:
            resolved = candidate.resolve()
        except OSError:
            remaining.append(rel)
            continue
        if not resolved.is_relative_to(root_resolved) or not candidate.exists() or candidate.is_dir() or candidate.is_symlink():
            remaining.append(rel)
            continue
        local_hash = subprocess.run(
            ["git", "hash-object", "--", rel],
            cwd=str(root), env=env, capture_output=True, text=True, check=False,
        )
        remote_hash = subprocess.run(
            ["git", "rev-parse", f"origin/{branch}:{rel}"],
            cwd=str(root), env=env, capture_output=True, text=True, check=False,
        )
        local_sha = local_hash.stdout.strip()
        remote_sha = remote_hash.stdout.strip()
        if local_hash.returncode == 0 and remote_hash.returncode == 0 and local_sha and local_sha == remote_sha:
            try:
                candidate.unlink()
                removed.append(rel)
                continue
            except OSError:
                pass
        remaining.append(rel)
    if removed:
        print(f"      - Removed {len(removed)} untracked file(s) identical to origin/{branch}.")
    return removed, remaining


def _is_index_lock_error(detail: str) -> bool:
    return "index.lock" in detail or "Another git process seems to be running" in detail


GIT_LOCK_RETRY_SECONDS = float(os.environ.get("ORCHESTRATOR_GIT_LOCK_RETRY_SECONDS") or 10)  # between commit retries on a held lock


def _git_commit_step(cmd: str) -> None:
    """One git command committing the job's finished work. A leftover .git/index.lock (a git command that was killed, often a
    tool's status check that timed out) is cleared and the command retried, instead of failing a job whose tests passed."""
    try:
        run_shell(cmd, cwd=ROOT)
        return
    except subprocess.CalledProcessError as exc:
        res = exc
    detail = f"{res.stderr or ''}\n{res.stdout or ''}"
    if _is_index_lock_error(detail):
        for _ in range(3):  # a live git command finishes in moments; wait out the clear-by-age rule and retry
            if _try_clear_stale_index_lock(ROOT) or not (_resolve_git_dir(ROOT) / "index.lock").exists():
                try:
                    run_shell(cmd, cwd=ROOT)
                    return
                except subprocess.CalledProcessError as retry_exc:
                    res = retry_exc
                detail = f"{res.stderr or ''}\n{res.stdout or ''}"
                if not _is_index_lock_error(detail):
                    break
            time.sleep(GIT_LOCK_RETRY_SECONDS)
        if _is_index_lock_error(detail):
            raise RuntimeError(
                "The work is done and its tests passed, but committing it failed: another git command is holding this project's "
                f"git lock ({_resolve_git_dir(ROOT) / 'index.lock'}).\n\nHow to fix:\n- Wait for other git tools (an IDE, Codex, a "
                "status line) to finish, then Resume.\n- If nothing is running git, delete that file, then Resume.")
    raise res


def commit_paths_command(files: list[str], message: str) -> str:
    """`git commit` of exactly these paths. A bare `git commit` also takes whatever else is staged in the project (a tool's
    helper files, a parallel session's work), which once put six `.claude/helpers` files into a job's commit; a pathspec
    commits only the named files and leaves everything else staged where it was."""
    return f"git commit -m {shlex.quote(message)} -- " + " ".join(shlex.quote(f) for f in files)


def commit_job_files(files: list[str], message: str) -> None:
    """Stage and commit the job's own files, and nothing else."""
    for f in files:
        _git_commit_step(f"git add -- {shlex.quote(f)}")
    _git_commit_step(commit_paths_command(files, message))


def _pull_branch_with_recovery(branch: str, *, allow_missing_remote: bool = False) -> None:
    """Fast-forward `branch` from origin; recover stale locks/identical untracked files or rebase, else raise."""
    git_env = {"LC_ALL": "C"}

    def _detail_from_exc(exc: subprocess.CalledProcessError) -> str:
        return "\n".join(
            part.strip()
            for part in (getattr(exc, "stderr", "") or "", getattr(exc, "stdout", "") or "")
            if part and part.strip()
        )

    def _raise_lock_error(detail: str, cause: Exception | None = None) -> None:
        raise RuntimeError(
            f"Could not update branch '{branch}' from 'origin/{branch}' because a Git index lock file (.git/index.lock) is present.\n\n"
            f"{detail}\n\n"
            "How to fix:\n"
            "- Remove the stale `.git/index.lock` file (or use the UI 'Unlock & rerun' recovery button) if no git process is running, then rerun the job."
        ) from cause

    def _raise_untracked_error(detail: str, cause: Exception | None = None, *, remaining: list[str] | None = None, removed: list[str] | None = None) -> None:
        shown_detail = detail
        if removed and remaining:
            shown_detail = (
                "The following untracked working tree files would be overwritten:\n"
                + "\n".join(f"\t{p}" for p in remaining)
                + "\nPlease move or remove them before you merge."
            )
        raise RuntimeError(
            f"Could not update branch '{branch}' from 'origin/{branch}' because untracked local files would be overwritten by incoming commits.\n\n"
            f"{shown_detail}\n\n"
            "How to fix:\n"
            "- Move, commit, stash, or remove the listed untracked files in the project folder, then rerun the job.\n"
            "- Or change the job's branch mode to 'Create a new branch' (or 'Don't create or switch branches')."
        ) from cause

    try:
        run(["git", "pull", "--ff-only", "origin", branch], cwd=ROOT, env=git_env)
        return
    except subprocess.CalledProcessError as exc:
        has_remote = subprocess.run(
            ["git", "show-ref", "--verify", "--quiet", f"refs/remotes/origin/{branch}"],
            cwd=str(ROOT), capture_output=True, check=False,
        ).returncode == 0
        if allow_missing_remote and not has_remote:
            print(f"      - Remote branch origin/{branch} does not exist yet; continuing with local branch.")
            return

        ff_detail = _detail_from_exc(exc)
        if _is_index_lock_error(ff_detail):
            if _try_clear_stale_index_lock(ROOT):
                try:
                    run(["git", "pull", "--ff-only", "origin", branch], cwd=ROOT, env=git_env)
                    return
                except subprocess.CalledProcessError as retry_exc:
                    ff_detail = _detail_from_exc(retry_exc)
                    if _is_index_lock_error(ff_detail):
                        _raise_lock_error(ff_detail, retry_exc)
            else:
                _raise_lock_error(ff_detail, exc)

        if "untracked working tree files would be overwritten" in ff_detail:
            paths = _parse_untracked_overwrite_paths(ff_detail)
            removed, remaining = _remove_identical_untracked_files(ROOT, branch, paths) if paths else ([], [])
            if paths and not remaining:
                try:
                    run(["git", "pull", "--ff-only", "origin", branch], cwd=ROOT, env=git_env)
                    return
                except subprocess.CalledProcessError as retry_exc:
                    ff_detail = _detail_from_exc(retry_exc)
                    if "untracked working tree files would be overwritten" in ff_detail:
                        _raise_untracked_error(ff_detail, retry_exc)
            else:
                _raise_untracked_error(ff_detail, exc, removed=removed, remaining=remaining)

        print(f"      - Fast-forward pull failed for '{branch}'; attempting rebase onto origin/{branch}...")
        rebase_env = {**os.environ, **git_env}
        rebase = subprocess.run(
            ["git", "pull", "--rebase", "origin", branch],
            cwd=str(ROOT), env=rebase_env, capture_output=True, text=True, check=False,
        )
        if rebase.returncode == 0:
            print(f"      - Rebased '{branch}' onto origin/{branch}.")
            return

        detail = (rebase.stderr or rebase.stdout or ff_detail or "").strip()
        if _is_index_lock_error(detail) and _try_clear_stale_index_lock(ROOT):
            rebase = subprocess.run(
                ["git", "pull", "--rebase", "origin", branch],
                cwd=str(ROOT), env=rebase_env, capture_output=True, text=True, check=False,
            )
            if rebase.returncode == 0:
                print(f"      - Rebased '{branch}' onto origin/{branch}.")
                return
            detail = (rebase.stderr or rebase.stdout or ff_detail or "").strip()

        if "untracked working tree files would be overwritten" in detail:
            paths = _parse_untracked_overwrite_paths(detail)
            _, remaining = _remove_identical_untracked_files(ROOT, branch, paths) if paths else ([], [])
            if paths and not remaining:
                rebase = subprocess.run(
                    ["git", "pull", "--rebase", "origin", branch],
                    cwd=str(ROOT), env=rebase_env, capture_output=True, text=True, check=False,
                )
                if rebase.returncode == 0:
                    print(f"      - Rebased '{branch}' onto origin/{branch}.")
                    return
                detail = (rebase.stderr or rebase.stdout or ff_detail or "").strip()

        subprocess.run(["git", "rebase", "--abort"], cwd=str(ROOT), capture_output=True, check=False)
        if _is_index_lock_error(detail):
            _raise_lock_error(detail, exc)
        if "untracked working tree files would be overwritten" in detail:
            _raise_untracked_error(detail, exc)
        raise RuntimeError(
            f"Could not update branch '{branch}' from 'origin/{branch}' because local and remote commits have diverged"
            f" and automatic rebase could not complete cleanly.\n\n"
            f"{(detail + chr(10) + chr(10)) if detail else ''}"
            "How to fix:\n"
            f"- In the project folder, run `git pull --rebase origin {branch}` and resolve any conflicts, then rerun the job.\n"
            f"- Or run `git reset --hard origin/{branch}` if you want to discard unpushed local commits on '{branch}'.\n"
            "- Or change the job's branch mode to 'Create a new branch' (or 'Don't create or switch branches')."
        ) from exc


def keep_unfinished_work(job: dict, branch: str) -> bool:
    """Uncommitted changes to tracked files must survive branch preparation: `git checkout -f` throws them away, even on the
    branch they were made on. True when they're on `branch` already, so nothing may be checked out; otherwise they're set
    aside in a stash before anything is."""
    status = subprocess.run(["git", "status", "--porcelain", "--untracked-files=no", "--ignore-submodules=all"],
                            cwd=str(ROOT), capture_output=True, text=True, check=False)
    changed = [line for line in str(getattr(status, "stdout", "") or "").splitlines() if line.strip()]
    if not changed:
        return False
    current = current_git_branch()
    if current == branch:
        return True
    files = f"{len(changed)} uncommitted file{'' if len(changed) == 1 else 's'}"
    label = f"orchestrator-kept-{job.get('job_id') or 'job'}-{int(time.time())}"
    stashed = subprocess.run(["git", "stash", "push", "-m", label], cwd=str(ROOT), capture_output=True, text=True, check=False)
    if stashed.returncode != 0:
        raise RuntimeError(f"This project has {files} on '{current}', and they couldn't be set aside before switching to "
                           f"'{branch}': {(stashed.stderr or stashed.stdout).strip()[-300:]}\n\n"
                           "How to fix:\n- Commit or stash them, then run the job again.")
    print(f"      - Set aside {files} from '{current}' in a git stash named {label}. `git stash list` shows it; "
          "`git stash pop` brings it back.")
    return False


def prepare_git_branch(job: dict, issue_number: int | None) -> Tuple[str, str]:
    base_branch = job.get("base_branch") or os.environ.get("BASE_BRANCH", PROJECT_CONFIG.base_branch)
    generated_branch = job_branch_name(job, issue_number)
    branch_mode = normalize_branch_mode(job.get("branch_mode"))

    if branch_mode == "manual":
        branch = job.get("branch") or current_git_branch()
        print(f"\n[1/5] Manual branch mode. Using current branch metadata: {branch}")
        print("      - Branch mode is 'manual'. Skipping git operations.")
        return branch, base_branch

    target = job.get("branch") or (current_git_branch() if branch_mode == "current" else generated_branch)
    if keep_unfinished_work(job, target):  # an earlier attempt's work, waiting here for this one
        print(f"\n[1/5] Staying on {target}: it has unfinished changes, which checking it out again would discard.")
        run(["git", "fetch", "origin"], cwd=ROOT, check=False)
        pulled = run(["git", "pull", "--ff-only", "origin", target], cwd=ROOT, check=False)  # refuses to overwrite them
        if pulled.returncode != 0:
            print(f"      - Couldn't update from origin/{target}; carrying on with what is here.")
        job["branch"] = target
        return target, base_branch

    if branch_mode == "current":
        branch = job.get("branch") or current_git_branch()
        print(f"\n[1/5] Preparing current branch: {branch}...")
        print(f"      - Pulling latest for current branch {branch}...")
        if PROJECT_CONFIG.git_remote:
            run(["git", "remote", "set-url", "origin", PROJECT_CONFIG.git_remote], cwd=ROOT)
        try:
            from orchestrator.setup_checklist import ensure_gh_git_credentials
            ensure_gh_git_credentials()
        except Exception:
            pass
        run(["git", "fetch", "origin"], cwd=ROOT)
        branch = _checkout_branch_with_recovery(branch, base_branch, job, allow_current_fallback=False)
        _pull_branch_with_recovery(branch, allow_missing_remote=True)
        return branch, base_branch

    branch = job.get("branch") or generated_branch
    from orchestrator import parallel_jobs
    if os.environ.get(parallel_jobs.ENV_MAIN):
        return prepare_worktree_branch(job, branch, base_branch)
    print(f"\n[1/5] Preparing git branch: {branch}...")
    print(f"      - Fetching origin and updating {base_branch}...")
    if PROJECT_CONFIG.git_remote:
        run(["git", "remote", "set-url", "origin", PROJECT_CONFIG.git_remote], cwd=ROOT)
    run(["git", "fetch", "origin"], cwd=ROOT)
    _checkout_branch_with_recovery(base_branch, base_branch, job, allow_current_fallback=False)
    _pull_branch_with_recovery(base_branch, allow_missing_remote=False)

    checkout_res = subprocess.run(["git", "checkout", "-f", branch], cwd=str(ROOT), capture_output=True)
    if checkout_res.returncode == 0:
        print(f"      - Switched to existing branch: {branch}")
        subprocess.run(["git", "pull", "origin", branch], cwd=str(ROOT), capture_output=True)
    else:
        print(f"      - Creating new branch from {base_branch}: {branch}")
        run(["git", "checkout", "-f", "-b", branch], cwd=ROOT)

    return branch, base_branch


def mark_human_needed(job_path: Path, job: dict, question: str, task_index: Optional[int] = None) -> None:
    job["status"] = "human-needed"
    job["human_clarification_question"] = question
    job["clarification_asker"] = "builder"
    job["clarification_asked_at"] = now_iso()
    if os.environ.get("ORCHESTRATOR_RUN_ID"):
        job["clarification_run_id"] = os.environ["ORCHESTRATOR_RUN_ID"]
    job["last_error"] = f"Builder clarification needed: {question}"
    if task_index is not None:
        job["paused_at_task_index"] = task_index
    job["updated_at"] = now_iso()
    write_json(job_path, job)


def format_distributed_status(status_str: Optional[str]) -> str:
    if not status_str:
        return ""
    if status_str.startswith("SUCCESS"):
        rest = status_str[len("SUCCESS"):]
        return f"\033[1;92mSUCCESS\033[0m{rest}"
    elif status_str.startswith("FAILED"):
        rest = status_str[len("FAILED"):]
        return f"\033[1;91mFAILED\033[0m{rest}"
    elif status_str.startswith("Skipped") or status_str.startswith("Not Triggered"):
        return f"\033[90m{status_str}\033[0m"
    return status_str


def print_status_report(job: dict, build_ok: bool, test_ok: bool, pr_number: Optional[int] = None, pr_url: Optional[str] = None, distributed_status: Optional[str] = None) -> None:
    is_success = build_ok and test_ok
    status = job.get("status", "unknown")
    
    try:
        cols, _ = os.get_terminal_size()
    except Exception:
        cols = 80
    box_width = max(20, min(60, cols - 2))
    
    if is_success:
        print("\n\033[92m" + "=" * box_width)
        print("  🎉 SUCCESS: Implementation Verified  🎉")
        print("=" * box_width)
        
        accomplishment = job.get("builder_summary")
        if not accomplishment and job.get("debug_history"):
            last_debug = job["debug_history"][-1]
            accomplishment = last_debug.get("summary") or last_debug.get("action")
        if not accomplishment:
            brief_dir = OUTPUT_DIR / job.get("job_id", "")
            summary_file = brief_dir / "builder_summary.md"
            if summary_file.exists():
                try:
                    import json
                    content = summary_file.read_text(encoding="utf-8")
                    parsed = json.loads(extract_json_block(content))
                    accomplishment = parsed.get("summary")
                except Exception:
                    pass

        summary = accomplishment or job.get("plan", {}).get("summary")
        summary_label = "Accomplishment:" if accomplishment else "Plan Summary:"
        if summary:
            import textwrap
            wrap_width = max(20, min(80, cols - 4))
            wrapped = textwrap.fill(
                summary,
                width=wrap_width,
                initial_indent="  ",
                subsequent_indent="  ",
                break_long_words=False,
                break_on_hyphens=False
            )
            print(f"\n  \033[1;97m{summary_label}\033[0m")
            print(f"\033[90m{wrapped}\033[0m")

        print("""
     _      _      _
    ( )    ( )    ( )
     X      X      X
    / \\    / \\    / \\ 
        """)
        print(f"  Job ID:      {job['job_id']}")
        print(f"  Status:      {status}")
        if job.get("completion_summary"):
            print(f"  Outcome:     {job['completion_summary']}")
        if pr_number:
            print(f"  PR:          #{pr_number}")
        if distributed_status:
            print(f"  Distributed: {format_distributed_status(distributed_status)}")
        print("\033[0m")
        
        print("\n\033[1;97mNEXT STEPS:\033[0m")
        if pr_url:
            clickable_pr = f"\033]8;;{pr_url}\033\\{pr_url}\033]8;;\033\\"
            print(f"  1. Review PR changes on GitHub:\n     \033[4;96m{clickable_pr}\033[0m")
        elif pr_number:
            print(f"  1. Review PR changes on GitHub:\n     \033[1;96mgh pr view {pr_number} --web\033[0m")
        elif job.get("merge_request_url"):
            print(f"  1. Review the branch {job.get('branch')}, or open a merge request:\n     \033[4;96m{job['merge_request_url']}\033[0m")
        else:
            print(f"  1. Review the changes on branch {job.get('branch')}.")
        
        print("  2. Test and verify manually on device (via Firebase App Distribution) or simulator.")
        print("  3. Follow up based on your verification:")
        print("     • \033[1;92mIf verified & working:\033[0m Merge PR on GitHub or run \033[1;96morchestrator console\033[0m -> \033[92m[M] Merge\033[0m.")
        job_type = job.get("type", "")
        if job_type in {"feature-plan", "feature", "feature-design"}:
            print("     • \033[1;93mIf bug / missing functionality:\033[0m Enter feedback below or run \033[1;96morchestrator console\033[0m -> \033[1;93m[H] Bug/Missing Functionality\033[0m.")
        else:
            print("     • \033[1;93mIf issues persist / iterate:\033[0m Enter feedback below or run \033[1;96morchestrator console\033[0m -> \033[1;91m[H] Bug Still Happening?\033[0m.")
        print("       \033[90m💡 Tip: Runtime logs are automatically detected and attached for the next AI pass.\033[0m")
    else:
        print("\n\033[1;91m" + "!" * box_width)
        print("  ⚠️  FAILURE: Human Intervention Needed  ⚠️")
        print("!" * box_width)
        print("""
     _______
    |  ___  |
    | |   | |
    | |___| |
    |  ___  |
    | |   | |
    |_|   |_|
        """)
        print(f"  Job ID:      {job['job_id']}")
        print(f"  Status:      {status}")
        print(f"  Build:       {'✅ OK' if build_ok else '❌ FAILED'}")
        print(f"  Tests:       {'✅ OK' if test_ok else '❌ FAILED'}")
        if distributed_status:
            print(f"  Distributed: {format_distributed_status(distributed_status)}")
        print("\033[0m")
        
        print("\n\033[1;97mNEXT STEPS:\033[0m")
        print(f"  1. Inspect build/test failure logs in: \033[1;96m.orchestrator/output/{job['job_id']}/\033[0m")
        print(f"  2. Open \033[1;96morchestrator console\033[0m to link reproduction logs (\033[1;93m[L] Link Logs\033[0m) or provide hints (\033[1;93m[F] Tweak\033[0m).")
        print(f"  3. Resume or auto-fix (\033[1;92m[D]\033[0m Auto-Fix / \033[1;93m[U]\033[0m Resume) once feedback or logs are linked.")


def print_clarification_report(job: dict, question: Optional[str] = None) -> None:
    try:
        cols, _ = os.get_terminal_size()
    except Exception:
        cols = 80
    box_width = max(20, min(60, cols - 2))
    
    print("\n\033[1;93m" + "!" * box_width)
    print("  ⏸️  PAUSED: Builder Needs Clarification  ")
    print("!" * box_width + "\033[0m")
    print(f"Job ID:      {job['job_id']}")
    print(f"Status:      {job.get('status', 'human-needed')}")
    print("\nQuestion:")
    q_text = question or job.get("human_clarification_question", "No clarification question recorded.")
    import textwrap
    wrap_width = max(20, min(80, cols - 4))
    wrapped_q = textwrap.fill(
        q_text,
        width=wrap_width,
        initial_indent="  ",
        subsequent_indent="  ",
        break_long_words=False,
        break_on_hyphens=False
    )
    print(wrapped_q)
    print("\nNEXT STEPS:")
    print("  1. Open \033[1;96morchestrator console\033[0m to answer the question (\033[1;96m[A] Answer Question\033[0m).")
    print("  2. The answer will be supplied to the AI builder and execution will resume automatically.")
    print("=" * box_width + "\n")


def waiting_for_ai(error: Exception) -> Optional[dict]:
    """The usage limit that stopped the work, or None when it was anything else."""
    blocker = blockers.detect(str(error))
    return blocker if blocker and blocker["kind"] == "usage_limit" else None


def comeback_news(blocker: Optional[dict]) -> bool:
    """Whether starting or stopping for an AI is worth telling the person: the first time round, not each time a job that waits for a
    usage limit tries again and finds it still out."""
    return isinstance(blocker, dict) and (blocker.get("kind") != "usage_limit" or int(blocker.get("auto_resumes") or 0) < 2)


def run_review(job: dict, job_path: Path, target: str, brief_file: Path) -> None:
    """Review the job's change in its own process. When that fails, raise what the review said, not which command it was."""
    try:
        run_shell(
            f'{shlex.quote(sys.executable)} {shlex.quote(str(SCRIPTS_DIR / "review_ready.py"))} {target} --reviewer {shlex.quote(job["reviewer"])} --brief-file {shlex.quote(str(brief_file))} --job-file {shlex.quote(str(job_path))}',
            cwd=ROOT, check=True, capture=False,
        )
    except subprocess.CalledProcessError as exc:
        if why := str(read_json(job_path).get("review_error") or ""):
            raise RuntimeError(f"The review couldn't run. {why}") from exc
        raise


def change_approach(job_path: Path, job: dict, issue_number, *, kind: str, reason: str, attempted: list[str] | None = None,
                    files: list[str] | None = None, instructions: str, **baseline) -> bool:
    """Respond to work that has stopped making progress: record it, then try a materially different approach.

    The finding goes into the correction budget (it travels with the job), and the change of approach spends the one
    strategy-pivot allowance. True when a new approach was started (the caller returns); False when the allowance is used
    up: the job is then stopped incomplete with an explanation, and nothing retries it automatically."""
    from orchestrator import experience_loop, rabbit_hole
    from common import can_initiate_recovery, record_stagnation, start_correction_attempt
    job["rabbit_hole_kind"] = kind
    record_stagnation(job, kind=kind, reason=reason, attempted=attempted, files=files)
    try:  # a confirmed stall is a consequential observation; a verified completion later turns it into guidance
        experience_loop.record_failure_lesson(ROOT, job, kind=kind, reason=reason, files=files, now_iso=now_iso())
    except Exception:
        pass
    can_pivot, _why = can_initiate_recovery(job)
    if can_pivot:
        start_correction_attempt(job, kind="strategy_pivot", **baseline)
        job["correction_budget"]["strategy_pivot_used"] = True   # this change of approach is the one allowed
        write_json(job_path, job)
        print(f"\n🛑  {rabbit_hole.CHANGING_APPROACH} ({reason})", flush=True)
        trigger_followup_iteration(job_path, job, rabbit_hole.pivot_prompt(job, instructions), from_orchestrator=True)
        return True
    job["status"] = "human-needed"
    job["verification_state"] = "unverified"
    job["last_error"] = rabbit_hole.exhaustion_message(job, reason)
    job["completion_summary"] = "Incomplete — stopped because the work wasn't making progress."
    job["worker_pid"] = None
    job["updated_at"] = now_iso()
    write_json(job_path, job)
    update_issue_status(issue_number, "status:human-needed", ["status:review-needed", "status:executing"])
    print(f"\n⏸️  {job['last_error']}", flush=True)
    return False


def trigger_followup_iteration(job_path: Path, job: dict, feedback: str, *, from_orchestrator: bool = False) -> None:
    recent_log = find_latest_runtime_log(job.get("job_id"))
    log_paths = job.get("last_manual_log_paths", [])
    if not isinstance(log_paths, list):
        log_paths = []
    if recent_log and recent_log not in log_paths:
        log_paths.append(recent_log)
        print(f"\n  ✅ Attached latest log file: \033[97m{recent_log}\033[0m")

    try:
        from common import preserve_intent_context
        intent_anchor = preserve_intent_context(job)
        if intent_anchor:
            job["preserved_intent_context"] = intent_anchor
    except Exception:
        pass

    try:
        from orchestrator import experience_loop
        print_phase("analyzing_feedback")
        exp_outcome = experience_loop.apply_experience_feedback(job, feedback, root=ROOT, now_iso=now_iso(), from_orchestrator=from_orchestrator)
        cls = exp_outcome.get("classification") or {}
        print("[experience] " + json.dumps({
            "version": exp_outcome.get("version", "0.2"),
            "feedback_type": cls.get("feedback_type", "behavior_change"),
            "impact": f"{cls.get('feedback_type', 'behavior_change')} · {cls.get('default_action', '')}",
            "stage": "Experience loop · Refining",
            "label": "Consolidating & refactoring" if exp_outcome.get("refactor_recommended") else "Refining from user feedback",
        }), flush=True)
        if exp_outcome.get("refactor_recommended"):
            print_phase("refactoring")
        else:
            print_phase("refining")
        job["refinement_context"] = experience_loop.format_refinement_prompt(job, feedback, exp_outcome)
    except Exception:
        pass
        
    job["status"] = "debugging"
    job["debug_phase"] = "propose"
    job["debug_feedback"] = feedback
    job["last_manual_log_paths"] = log_paths
    
    if "debug_history" not in job:
        job["debug_history"] = []
        
    iter_num = job.get("iteration", 0) + 1
    job_type = job.get("type", "")
    if job_type in ["feature-plan", "feature", "feature-design"]:
        hypothesis = "User reported bug or missing functionality in new feature."
    else:
        hypothesis = "User follow-up / observation on latest run."

    job["debug_history"].append({
        "iteration": iter_num,
        "hypothesis": hypothesis,
        "action": "Iterate fix based on user feedback.",
        "implementation_plan": feedback,
        "expected_signal": "Validation successful",
        "result": "pending"
    })
    job["iteration"] = iter_num
    job["updated_at"] = now_iso()
    write_json(job_path, job)
    
    print("\n🚀 Starting automated debugging iteration based on your follow-up...")
    from debug_job import run_debug_iteration
    run_debug_iteration(job_path)


def send_notifications(job: dict, title: str, message: str, summary: str | None = None) -> None:
    job_id = job.get("job_id")
    try:
        args = [sys.executable, str(SCRIPTS_DIR / "notify.py"), title, message, job_id or ""]
        if summary:
            args.append(summary)
        subprocess.run(args, cwd=str(ROOT), check=False)
    except:
        pass


def carry_setup_problem(job: dict, output: object) -> None:
    """Bring what the checks said about the plan's own check names (`kind` setup) from the copy they ran on to the job, replacing
    what an earlier run left there, so the job pauses for it instead of asking an AI to fix code that passed."""
    found = output.get("_verification_blocked") if isinstance(output, dict) else None
    job["_verification_blocked"] = [b for b in found or [] if isinstance(b, dict) and b.get("kind") == "setup"]


def unpack_builder_result(result):
    if len(result) == 3:
        build_ok, test_ok, summary_path = result
        return build_ok, test_ok, summary_path, {}
    return result


# Job types whose whole point is to change code. An investigation may rightly change nothing.
NO_CHANGE_EXEMPT_TYPES = {"bug-investigate"}
BLOCKED_EDIT_WORDS = ("permission", "blocked", "not allowed", "denied", "read-only", "read only")
ALREADY_COVERED_WORDS = ("already in place", "already implemented", "already covered", "already exists", "no changes needed", "unchanged")


def _job_target_files(job: dict, task: Optional[dict] = None) -> set[str]:
    files: set[str] = set()
    if isinstance(task, dict):
        for f in task.get("likely_files") or []:
            if isinstance(f, str) and f.strip():
                files.add(f.strip().removeprefix("./"))
    plan = job.get("plan") if isinstance(job.get("plan"), dict) else {}
    for f in plan.get("likely_files") or []:
        if isinstance(f, str) and f.strip():
            files.add(f.strip().removeprefix("./"))
    for t in plan.get("tasks") or []:
        if isinstance(t, dict):
            for f in t.get("likely_files") or []:
                if isinstance(f, str) and f.strip():
                    files.add(f.strip().removeprefix("./"))
    return files


def overlapping_completed_job_question(job: dict, job_path: Optional[Path] = None, task: Optional[dict] = None) -> str:
    """When a build changes no files and another completed job already touched the same target files (or the builder
    explicitly reports the change is already in place), return a clear stopping clarification question for the user."""
    target_files = _job_target_files(job, task)
    my_id = str(job.get("job_id") or (job_path.stem if job_path else ""))
    model_used = str(job.get("actual_builder_used") or job.get("builder") or "The builder")
    summary = " ".join(str(job.get("builder_summary") or "").split())
    short_summary = (summary[:220] + "…") if len(summary) > 220 else summary

    if job_path and job_path.parent.is_dir() and target_files:
        folders = [job_path.parent, job_path.parent / "archive"]
        candidates: list[Path] = []
        for folder in folders:
            if folder.is_dir():
                candidates.extend(sorted(folder.glob("*.json"), reverse=True))
        for other_path in candidates:
            if other_path.stem == my_id or re.search(r"_task_\d+$", other_path.stem):
                continue
            try:
                other = read_json(other_path)
            except Exception:
                continue
            if not isinstance(other, dict) or other.get("status") != "completed":
                continue
            other_files = {
                str(f).strip().removeprefix("./")
                for f in (
                    *(other.get("ai_modified_files") or []),
                    *(other.get("ai_untracked_files") or []),
                    *_job_target_files(other),
                )
                if isinstance(f, str) and f.strip()
            }
            shared = sorted(
                tf for tf in target_files
                if any(tf == of or tf.endswith("/" + of) or of.endswith("/" + tf) for of in other_files)
            )
            if shared:
                other_title = str(other.get("title") or other.get("job_id") or other_path.stem)
                files_list = ", ".join(shared[:3]) + (f" (+{len(shared) - 3} more)" if len(shared) > 3 else "")
                note = f' Builder note: "{short_summary}"' if short_summary else ""
                return (
                    f'Completed job "{other_title}" ({other.get("job_id") or other_path.stem}) already modified {files_list}, '
                    f"and {model_used} made no file changes in this run.{note} "
                    "Does that completed job already cover this requirement (so this job can be closed), or what specific changes still need to be built?"
                )

    if summary and any(w in summary.lower() for w in ALREADY_COVERED_WORDS) and not any(w in summary.lower() for w in BLOCKED_EDIT_WORDS):
        return (
            f'{model_used} made no file changes and reported that the work may already be in place: "{short_summary}". '
            "Should this job be closed as already covered, or what specific changes still need to be made?"
        )
    return ""


def no_change_stop(job: dict, changed_now: list[str], *, debug_attempt: bool = False) -> str:
    """Why the job must stop because the builder changed no files, or "" to carry on. The build step only counts as done
    when files changed: a job that has never changed a file stops; a fix attempt that changed nothing stops too, since
    running the same failing tests again can't tell anyone anything new."""
    if job.get("type") in NO_CHANGE_EXEMPT_TYPES or changed_now:
        return ""
    # Finished tasks count: each was only marked done after it changed files, and those were committed then (checkpoint_task).
    ever_changed = bool(job.get("ai_modified_files") or job.get("ai_untracked_files") or job.get("completed_task_indices"))
    if ever_changed and not debug_attempt:
        return ""
    summary = " ".join(str(job.get("builder_summary") or "").split())
    blocked = any(w in summary.lower() for w in BLOCKED_EDIT_WORDS)
    what = "The fix attempt" if debug_attempt and ever_changed else "The build"
    model_used = str(job.get("actual_builder_used") or "").strip()
    model_note = f" ({model_used})" if model_used else ""
    summary_note = f' Builder reported: "{summary[:180]}".' if summary and not blocked and summary != "Implemented it." else ""
    reason = (" The AI said its file edits were blocked, so check that its tool may edit files, then run the job again."
              if blocked else f"{summary_note} If the change was already in place, close the job; otherwise run it again, or describe the change more specifically.")
    asked = int(job.get("continuations") or 0)
    carried = (f" It was asked to carry on {asked} time{'s' if asked != 1 else ''}"
               + (f"; its reason for stopping: {job['builder_stopped_because']}." if job.get("builder_stopped_because") else ".")) if asked else ""
    return f"{what}{model_note} finished without changing any files, so nothing was built.{carried}{reason}"


def blocker_in_logs(job: dict) -> Optional[dict]:
    """A blocker named in this run's build or test log (a git lock, a sign-in, a missing tool, a full disk), if any.

    A planned task builds in a folder of its own, so the latest logs may be those of a task that isn't done yet."""
    owner, names = str(job.get("job_id") or ""), ("build.log", "test.log", "environment_failure.md")
    done = set(job.get("completed_task_indices") or [])
    tasks = range(len((job.get("plan") or {}).get("tasks") or []))
    folders = [OUTPUT_DIR / owner, *(OUTPUT_DIR / f"{owner}_task_{n + 1}" for n in tasks if n not in done)]

    def written(folder: Path) -> float:
        return max((f.stat().st_mtime for name in names if (f := folder / name).is_file()), default=0.0)

    out_dir = max(folders, key=written)
    text = ""
    for name in names:
        try:
            text += (out_dir / name).read_text(encoding="utf-8", errors="replace")[-200_000:] + "\n"
        except OSError:
            pass
    return blockers.detect(text)


def other_job_in_folder(job_path: Path) -> Optional[dict]:
    """A blocker when another open job's uncommitted work is in the project folder (blockers.other_jobs_work)."""
    jobs = []
    for path in sorted(Path(job_path).parent.glob("*.json")):
        try:
            jobs.append((path.stem, read_json(path)))
        except Exception:
            continue
    try:
        return blockers.other_jobs_work(ROOT, Path(job_path).stem, jobs, current_git_branch())
    except Exception:
        return None  # can't tell: carry on as before rather than stop every job


def missing_build_tool_blocker(job: dict) -> Optional[dict]:
    """Check before starting work whether this computer is missing a tool required by build_command/test_command."""
    if os.environ.get("ORCHESTRATOR_SKIP_TOOL_PREFLIGHT") == "1":
        return None
    if job.get("passed_uncommitted") or job.get("type") in ("design", "feature-design", "bug-investigate"):
        return None
    cfg_path = ROOT / ".orchestrator" / "project.json"
    if not cfg_path.is_file():
        return None
    try:
        from orchestrator import build_tools, dependencies, machine_fit, manifest_deps
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        if not isinstance(cfg, dict):
            return None
        if unlicensed := machine_fit.blocker_here(job, OUTPUT_DIR.parent.parent):
            return unlicensed
        missing = [m for m in build_tools.missing_project_tools(cfg) if dependencies.tool_applies_to_job(m["id"], job, cfg, root=ROOT)[0]]
        if missing:
            return blockers.missing_tool_blocker(missing)
        unhydrated = manifest_deps.unhydrated_manifests(ROOT, cfg)
        if unhydrated:
            names = ", ".join(m["name"] for m in unhydrated)
            return {
                "kind": "tool",
                "scope": "project",
                "key": unhydrated[0]["tool"],
                "title": "Project packages aren't installed yet",
                "detail": f"Found lockfiles without local packages installed ({names}). Click Set up environment to install them.",
            }
        return None
    except Exception:
        return None


def look_for_dependencies(job: dict) -> str:
    """Before any AI is asked: add what the project already has of what this job lacks. Returns why the attempt can't help, or ""."""
    from orchestrator import dependencies, resource_recovery
    if got := dependencies.supply(job, ROOT, OUTPUT_DIR.parent):
        print(f"      - Already here, so this job can use it: {', '.join(got)}.", flush=True)
        if (move := resource_recovery.next_move(job, ROOT)) and move["action"] == "revise":
            return move["reason"]  # the plan was made around its absence, so building it isn't what was asked for
    return dependencies.stopped(job, ROOT)


def switch_computers(job: dict, blocker: dict) -> Optional[dict]:
    """Offer the job to another of the person's computers when this one lacks what it needs (machine_fit.hand_over)."""
    from orchestrator import machine_fit
    if not machine_fit.movable(blocker):
        return None
    try:
        move = machine_fit.hand_over(job, OUTPUT_DIR.parent.parent, ROOT)
    except Exception as exc:  # moving it is an offer: the job still pauses here, saying what it needs
        print(f"      - Couldn't look for another computer to carry on at: {exc}", flush=True)
        return None
    if move:
        print(f"\n🔁 Switching computers. {move['why']} Continuing on {move['to']} instead; completed work is kept.", flush=True)
    return move


def can_run_elsewhere(job: dict, blocker: dict) -> bool:
    from orchestrator import machine_fit
    try:
        return machine_fit.movable(blocker) and machine_fit.elsewhere(job, OUTPUT_DIR.parent.parent) is not None
    except Exception:
        return False


def pause_on_blocker(job_path: Path, job: dict, blocker: dict, issue_number: Optional[int]) -> None:
    moving = switch_computers(job, blocker)
    if not moving:
        print(f"\n⚠️ {blocker['title']}. {blocker['detail']} This isn't a code problem, so no fix attempt is started; "
              "the job resumes once it's cleared.")
    blockers.record(job, blocker)
    from common import record_correction_iteration
    record_correction_iteration(job, kind="implementation", resource_interrupted=True)
    job["status"] = "human-needed"
    job["last_error"] = f"{blocker['title']}. {blocker['detail']}"
    job["worker_pid"] = None
    job["updated_at"] = now_iso()
    write_json(job_path, job)
    if moving:
        return  # nothing for the person to do
    update_issue_status(issue_number, "status:human-needed", ["status:executing"])
    if comeback_news(job["blocker"]):
        send_notifications(job, f"Job Paused: {blocker['title']}", f"{blocker['detail']}\nTitle: {job['title']}")


def out_of_usage(error: BaseException) -> Optional[dict]:
    """The blocker for a build call no AI could answer because of a limit, so the job waits for it and resumes by itself."""
    blocker = blockers.detect(f"{error}\n{getattr(error, 'stderr', '') or ''}")
    return blocker if blocker and blocker["kind"] == "usage_limit" else None


def link_run_to_tasks(job_path: Path, job: dict, tasks: list, indices: list[int]) -> None:
    members = [tasks[index] for index in indices if isinstance(tasks[index], dict)]
    if not members:
        return
    if job_runs.ensure_task_ids([task for task in tasks if isinstance(task, dict)]):
        write_json(job_path, job)
    print(job_runs.task_marker(job["job_id"], members), flush=True)


ARCHITECT_QUESTION = """You are the Senior Architect of this project. The builder working on a job asked a question that is costly
to reverse (a data format, a schema, an API, a dependency) but isn't a product or permissions decision. Decide it if the
approved architecture, the plan and the existing code settle it; say a person must decide if it changes what users get,
what the product promises, or a trade-off only the owner can make. Use your tools to look at the code.
{architecture}
Job: {title}
Plan: {summary}
{objective_block}
Question: {question}

Reply with ONE JSON object and nothing else:
{{"decide": true, "answer": "The decision and why, in at most three sentences.", "why": ""}}
or {{"decide": false, "answer": "", "why": "Why the person must decide, in one sentence."}}"""


def _objective_block(job: dict) -> str:
    """The job's original objective, canonical intent baseline, and acceptance criteria."""
    from orchestrator import acceptance, living_spec
    intent_block = living_spec.intent_comparison_block(job=job)
    ac_block = acceptance.block(job, limit=None)
    objective_parts = ([intent_block.strip()] if intent_block else []) + ([ac_block.strip()] if ac_block else [])
    return ("\n" + "\n".join(objective_parts) + "\n") if objective_parts else ""


def _ask_architect(job: dict, prompt: str) -> Optional[dict]:
    """One answer from the Senior Architect as a JSON object: a verifier model from another family than the builder,
    within the job's allowed models (free-only included). None when none can run."""
    from llm import run_llm
    from model_registry import get_model
    from model_router import ModelRole, get_prioritized_models
    builder_family = getattr(get_model(str(job.get("actual_builder_used") or job.get("builder") or "")), "family", None)
    options = get_prioritized_models(role=ModelRole.VERIFIER, allowed_models=job.get("allowed_models"), avoid_family=builder_family)
    if not options:
        return None
    output, _model, _sid = run_llm(options[0], prompt, cwd=ROOT, allowed_models=job.get("allowed_models"),
                                   role=ModelRole.VERIFIER, job_type=job.get("type") or "feature", avoid_family=builder_family)
    data = json.loads(extract_json_block(output), strict=False)
    return data if isinstance(data, dict) else None


def architect_for(job: dict) -> Callable[[str], Optional[dict]]:
    """The Senior Architect, for an agent's costly-to-reverse question (common.answer_without_person)."""
    def ask(question: str) -> Optional[dict]:
        from orchestrator import architecture
        plan = job.get("plan") if isinstance(job.get("plan"), dict) else {}
        prompt = ARCHITECT_QUESTION.format(architecture=architecture.context_block(ROOT, "verifier"), title=job.get("title") or "",
                                           summary=str(plan.get("summary") or "")[:1500], objective_block=_objective_block(job),
                                           question=question)
        data = _ask_architect(job, prompt)
        if data is None:
            return None
        return {"decide": data.get("decide") is True, "answer": str(data.get("answer") or ""), "why": str(data.get("why") or "")}
    return ask


CODE_HEALTH_QUESTION = """You are the Senior Architect of this project. The quality gate measured the work committed so far on a
job and found the code getting harder to maintain. Decide whether the builder should carry on, change course, or stop for a
person, before the remaining tasks build on it. Use your tools to look at the code.
{architecture}
Job: {title}
Plan: {summary}
{objective_block}
Remaining tasks: {remaining}
Why you are asked: {reasons}
Findings (made by this job):
{findings}
Changes so far ({base}..HEAD):
{changes}

Reply with ONE JSON object and nothing else:
{{"decision": "continue" | "simplify" | "refactor" | "stop", "why": "One or two sentences.", "alternative": ""}}
"continue": the complexity is warranted by the request. "simplify" or "refactor": "alternative" MUST name the concrete
approach (which code, what replaces it, where it goes); without one, answer "continue" or "stop". "stop": a person must
decide, because the request itself seems to need more than was planned."""


def code_health_question(job: dict, gate: dict, trigger: dict, remaining: list[str], changes: str) -> str:
    from orchestrator import architecture
    plan = job.get("plan") if isinstance(job.get("plan"), dict) else {}
    wanted = set(trigger.get("ids") or [])
    findings = "\n".join(f"- [{f['severity']}] {f['title']} ({f['files'][0]}:{f['line']}): {f.get('detail', '')}"[:400]
                         for f in gate.get("findings") or [] if f.get("id") in wanted) or "- (none listed)"
    return CODE_HEALTH_QUESTION.format(architecture=architecture.context_block(ROOT, "verifier"), title=job.get("title") or "",
                                       summary=str(plan.get("summary") or "")[:1500], objective_block=_objective_block(job),
                                       remaining="; ".join(remaining)[:1200] or "(none)", reasons="; ".join(trigger["reasons"]),
                                       findings=findings[:6000], base=str(gate.get("base") or "")[:12], changes=changes[:4000])


def supervise_code_health(job_path: Path, job: dict, index: int, tasks: list, base_branch: str,
                          issue_number: Optional[int]) -> bool:
    """Between tasks: the quality gate on the work so far, and an architect's decision only when it found something
    worth one (task_growth.check_quality: routine work makes no model call). "simplify"/"refactor" come with a concrete
    alternative that the next tasks are told; "stop" pauses for a person. An unavailable or unusable answer is recorded
    and the job carries on: an uncertain finding never blocks by itself (the gate still holds significant deterioration
    at the end). True when the job stopped here."""
    gate = run_quality_gate(job, base_branch, final=False)
    trigger = task_growth.check_quality(job, gate)
    if not trigger:
        return False
    job["quality_supervised_ids"] = sorted(set(job.get("quality_supervised_ids") or []) | set(trigger["ids"]))
    completed = set(job.get("completed_task_indices") or ()) | {index}
    remaining = [str((task or {}).get("title") or task) for n, task in enumerate(tasks) if n not in completed]
    changes = quality_gate.Repo(ROOT).text("diff", "--stat", f"{gate.get('base')}..HEAD") or ""
    try:
        decision = task_growth.parse_quality_decision(_ask_architect(job, code_health_question(job, gate, trigger, remaining, changes)))
    except Exception as error:
        print(f"      - Architect unavailable: {error}", flush=True)
        decision = None
    outcome = decision["decision"] if decision else "unavailable"
    guidance = (decision or {}).get("alternative") or (decision or {}).get("why") or ""
    task_growth.record_supervision_event(job, "code_health", trigger["reasons"], outcome, guidance)
    said = f"After Task {index + 1}, the quality gate found " + "; ".join(trigger["reasons"]) + "."
    print(f"      - {said} Architect: {outcome}.", flush=True)
    if outcome in ("simplify", "refactor"):
        record_clarification(job, f"{said} How should the remaining tasks proceed?",
                             f"Senior Architect ({outcome}): {decision['alternative']} Apply this before building further.")
        job["clarification_history"][-1].update(auto=True, routed=True, asker="architect")
    if outcome != "stop":
        write_json(job_path, job)
        return False
    mark_human_needed(job_path, job, f"{said} The Senior Architect recommends stopping: {decision['why']} "
                                     "Reply with how to proceed, or re-plan the job.")
    job["worker_pid"] = None
    write_json(job_path, job)
    remove_task_views(job_path)
    update_issue_status(issue_number, "status:human-needed", ["status:executing"])
    send_notifications(job, "Job Paused: code health", f"{said}\nTitle: {job['title']}")
    return True


def supervise_event(job: dict, trigger: str, reasons: list[str], question: str) -> dict:
    """Consult the Senior Architect on a supervision event, record the outcome on `job`, and return the decision."""
    try:
        decision = architect_for(job)(question) or {}
    except Exception as error:
        print(f"      - Architect unavailable: {error}", flush=True)
        decision = {}
    outcome = "continue" if decision.get("decide") is True else ("stop" if decision else "unavailable")
    guidance = str(decision.get("answer") or decision.get("why") or "").strip()
    task_growth.record_supervision_event(job, trigger, reasons, outcome, guidance)
    return decision


SCOPE_PAUSE = "Paused for unnecessary scope expansion"


def _diff_scope_expansion(job: dict) -> Optional[dict]:
    """Check whether everything the job changed expanded past its planned files. Settled once a person answered about it."""
    from orchestrator import rabbit_hole
    if any(str(c.get("question") or "").startswith(SCOPE_PAUSE) and c.get("answer") for c in job.get("clarification_history") or [] if isinstance(c, dict)):
        return None
    try:
        changes = rabbit_hole.job_changes(ROOT, job)
    except (OSError, subprocess.SubprocessError):
        return None
    if changes is None:
        return None
    return task_growth.check_scope_expansion(job, scope_check.parse_numstat(*changes), accepted=rabbit_hole.accepted_paths(job),
                                             new_project=rabbit_hole.is_new_project(ROOT, job))


def run_quality_gate(job: dict, base_branch: str, *, final: bool = True) -> dict:
    """The engineering-quality regression gate (quality_gate.py) on the job's committed change, recorded on the job as
    `quality_gate`. Every way a job finishes passes through here: CLI, web and whole jobs run on a helper, YOLO included.
    The worker derives the verdict from Git and the supervisor's private baseline."""
    record = quality_gate.runtime_result(ROOT, job, base_branch, PROJECT_CONFIG, final=final)
    if final:
        job["quality_gate"] = record
    print(f"      - {quality_gate.summary(record)}", flush=True)
    for finding in [f for f in record.get("findings") or [] if f["status"] != "preexisting"][:8]:
        print(f"        · [{finding['severity']}] {finding['title']} ({finding['files'][0]}:{finding['line']})", flush=True)
    return record


def quality_hold_answered(job: dict) -> bool:
    """A person answered the gate's hold, and the code is still what they answered about."""
    return quality_gate.approval_current(ROOT, job)


def hold_for_quality(job_path: Path, job: dict, base_branch: str, issue_number: Optional[int]) -> bool:
    """Run the gate and stop for a person when it blocks or needs a justification (the job waits on a question only they can answer, asked by the
    gate, so job_actions.answer accepts or reverts rather than re-planning). True when the job stopped here."""
    gate = run_quality_gate(job, base_branch)
    waiting = gate["blocking"]
    if not waiting:
        job.pop("quality_hold", None)
        write_json(job_path, job)
        return False
    job["quality_hold"] = {"base": gate.get("base"), "head": gate.get("head"), "blocking": gate["blocking"], "at": now_iso()}
    mark_human_needed(job_path, job, quality_gate.hold_question(gate))
    job["clarification_asker"] = quality_gate.HOLD_ASKER
    job["last_error"] = f"Stopped by the quality gate: {quality_gate.summary(gate)}"
    job["worker_pid"] = None
    write_json(job_path, job)
    update_issue_status(issue_number, "status:human-needed", ["status:executing"])
    send_notifications(job, "Job Paused: quality gate", f"{job['human_clarification_question']}\nTitle: {job['title']}")
    return True


# A builder that ends a task without writing it is told why it isn't done and carries on, this many times, before the person
# is asked (persistent execution slice 2: docs/superpowers/specs/2026-12-01-persistent-execution-design.md).
MAX_CONTINUATIONS = 2


def remaining_work(output: dict | None) -> str:
    output = output or {}
    criteria = output.get("unmet_criteria")
    if isinstance(criteria, list):
        remaining = "; ".join(c.strip() for c in criteria if isinstance(c, str) and c.strip())
        if remaining:
            return remaining[:1000]
    return str(output.get("stopped_because") or "").strip()[:400]


def continuation_reason(output: dict | None) -> str:
    """Why the builder says it stopped (`stopped_because`, which its prompt asks for when it ends without finishing), else
    what it said it did, else that it gave no reason."""
    output = output if isinstance(output, dict) else {}
    if remaining := remaining_work(output):
        return remaining
    for key in ("summary", "risks"):
        text = " ".join(str(output.get(key) or "").split())
        if text:
            return text[:400] if key == "stopped_because" else f"it gave no reason; it said: {text[:300]}"
    return "it gave no reason"


def _prior_job_files(job: dict) -> set[str]:
    """Files already written by earlier attempts of this job (not pre-existing user edits)."""
    return set(job.get("ai_modified_files") or []) | set(job.get("ai_untracked_files") or [])


def _task_files_touched(
    job: dict,
    pre_state: dict,
    pre_hashes: dict,
    task_pre_hashes: dict,
    post_state: dict,
    post_hashes: dict,
) -> list[str]:
    """Files created or modified by this task attempt.

    Genuinely pre-existing user edits stay out of job commits, while edits made during a debug retry
    to files this job itself wrote and kept uncommitted from an earlier attempt still count.
    """
    prior_job = _prior_job_files(job)
    user_pre_hashes = {f for f in pre_hashes if f not in prior_job}
    if task_pre_hashes or post_hashes:
        changed_paths = files_changed_between(task_pre_hashes, post_hashes)
        return sorted(
            f for f in changed_paths
            if f not in user_pre_hashes and not builder_check.is_ignored_tool_path(f)
        )
    task_modified = [f for f in post_state["modified"] if f not in pre_state["modified"] and not builder_check.is_ignored_tool_path(f)]
    task_untracked = [f for f in post_state["untracked"] if f not in pre_state["untracked"] and not builder_check.is_ignored_tool_path(f)]
    return sorted(set(task_modified + task_untracked))


def _carried_uncommitted_job_files(
    job: dict,
    post_state: dict,
    post_hashes: dict | None = None,
    *,
    exclude: set[str] | frozenset[str] = frozenset(),
) -> list[str]:
    """Uncommitted files still in the working tree that were written by an earlier attempt of this job."""
    prior_job = _prior_job_files(job)
    if not prior_job:
        return []
    dirty = set(post_state.get("modified") or []) | set(post_state.get("untracked") or []) | set((post_hashes or {}).keys())
    prior_dirs = tuple(p for p in prior_job if p.endswith("/"))
    return sorted(
        f for f in dirty
        if f not in exclude
        and not builder_check.is_ignored_tool_path(f)
        and (f in prior_job or (prior_dirs and f.startswith(prior_dirs)))
    )


def _future_task_planned_files(tasks: list[dict], completed_indices: list[int], active_indices: list[int]) -> set[str]:
    """Planned files explicitly owned by unfinished later tasks (and not also listed on the active task(s))."""
    done_or_active = set(completed_indices) | set(active_indices)
    active_files: set[str] = set()
    for idx in active_indices:
        if 0 <= idx < len(tasks) and isinstance(tasks[idx], dict):
            active_files.update(str(f).strip() for f in (tasks[idx].get("files") or tasks[idx].get("likely_files") or []) if str(f).strip())
    future: set[str] = set()
    for idx, t in enumerate(tasks):
        if idx in done_or_active or not isinstance(t, dict):
            continue
        for f in (t.get("files") or t.get("likely_files") or []):
            path = str(f).strip()
            if path and path not in active_files:
                future.add(path)
    return future


def _record_uncommitted_attempt_files(job: dict, pre_state: dict, pre_hashes: dict) -> None:
    """Remember files this attempt created or modified before an interruption, so resume treats them as this job's work."""
    try:
        cur_state = get_repo_state()
        cur_hashes = dirty_file_hashes(ROOT)
    except Exception:
        return
    prior_job = _prior_job_files(job)
    user_pre = {f for f in pre_hashes if f not in prior_job}
    changed = files_changed_between(pre_hashes, cur_hashes) if (pre_hashes or cur_hashes) else []
    mod_set = set(cur_state.get("modified") or [])
    new_mod = {
        f for f in cur_state.get("modified") or []
        if f not in pre_state.get("modified", []) and not builder_check.is_ignored_tool_path(f)
    }
    new_untracked = {
        f for f in cur_state.get("untracked") or []
        if f not in pre_state.get("untracked", []) and not builder_check.is_ignored_tool_path(f)
    }
    for f in changed:
        if f in user_pre or builder_check.is_ignored_tool_path(f):
            continue
        if f in mod_set:
            new_mod.add(f)
        else:
            new_untracked.add(f)
    if new_mod:
        job["ai_modified_files"] = sorted(set(job.get("ai_modified_files") or []) | new_mod)
    if new_untracked:
        job["ai_untracked_files"] = sorted(set(job.get("ai_untracked_files") or []) | new_untracked)


def task_validation(files: list[str], output: dict, build_ok: bool, test_ok: bool) -> tuple[str, str]:
    """A task is done when the build and the project's own tests pass and the AI wrote code. The plan's file and test lists
    guide the builder; they don't decide whether the work counts."""
    if not build_ok or not test_ok:
        return "failed", "The build or tests failed. See the run log."
    if remaining := remaining_work(output):
        return "incomplete", remaining
    action = output.get("action")
    if action not in ("patch", "add_logging") and (action or not files):
        return "incomplete", "AI did not write code. The task was not implemented."
    execution = output.get("_test_execution") or {}
    evidence = "Project tests passed" if execution.get("full_suite") else "Tests passed" if execution.get("command") else "Build passed"
    if already := execution.get("already_failing"):
        evidence += f" ({len(already)} already failing before this job)"
    return "passed", evidence + (" · Changed " + ", ".join(files[:8]) + (" …" if len(files) > 8 else "") if files else "")


def needs_project_tests(output: dict, task_job: dict | None = None, task: dict | None = None, *, integrated_check: bool = False) -> bool:
    """Keep the full suite unless a low-risk task has report-backed case evidence and an integrated check follows."""
    execution = (output or {}).get("_test_execution")
    if not (PROJECT_CONFIG.test_command and execution and not execution.get("full_suite")):
        return False
    if not integrated_check or not isinstance(task_job, dict) or not isinstance(task, dict):
        return True
    from orchestrator import task_profile
    from test_cases import is_manual
    plan = task_job.get("plan") if isinstance(task_job.get("plan"), dict) else {}
    cases = plan.get("test_cases") if isinstance(plan.get("test_cases"), list) else []
    verified = (output or {}).get("_verified_case_ids")
    if (task_profile.risk(task) == "high" or not execution.get("command") or execution.get("empty_tests")
            or not cases or not isinstance(verified, list) or not all(isinstance(value, str) for value in verified)):
        return True
    return not all(isinstance(case, dict) and not is_manual(case) and case.get("id") in verified and case.get("checks")
                   for case in cases)


def confirm_with_project_tests(task_job: dict, summary_file: Path, output: dict) -> tuple[bool, bool, dict]:
    """Run the project's own test command over the work the AI just did. Returns the build and test results, and the output
    describing what ran."""
    print("\n      - The AI ran a narrower set of tests. Running the project's own tests...", flush=True)
    check = {**task_job, "test_command_override": None}
    build_ok, test_ok = run_build_and_tests(check, summary_file)
    return build_ok, test_ok, {**output, "_test_execution": check.get("_test_execution") or {},
                               "_verification_blocked": check.get("_verification_blocked") or []}


def note_unconfirmed(job: dict, outcomes: dict[int, tuple[str, str]]) -> None:
    """Marks the job when its build and tests passed but a task wasn't done (nothing failed, so nothing to fix)."""
    open_tasks = {index: detail for index, (status, detail) in outcomes.items() if status != "passed"}
    if not open_tasks or any(status == "failed" for status, _ in outcomes.values()):
        return
    numbers = [str(index + 1) for index in sorted(open_tasks)]
    job["unverified_task"] = {"label": ("Task " if len(numbers) == 1 else "Tasks ") + ", ".join(numbers),
                              "detail": " ".join(dict.fromkeys(open_tasks.values())), "error": job.get("last_error")}


def pause_unconfirmed(job_path: Path, job: dict, issue_number: Optional[int]) -> None:
    note = job["unverified_task"]
    said = f"The build and tests passed, but {note['label']} {'are' if note['label'].startswith('Tasks') else 'is'} not done."
    print(f"\n⏸️  {said} {note['detail']}\n      - Nothing failed, so no fix attempt is started. The changes are kept; "
          "the job waits for you.")
    history = job.get("debug_history")
    if history and history[-1].get("result") == "pending":
        history[-1]["result"] = {"build_ok": True, "tests_ok": True, "notes": f"{said} {note['detail']}"}
    job.update(status="human-needed", worker_pid=None, updated_at=now_iso())
    write_json(job_path, job)
    update_issue_status(issue_number, "status:human-needed", ["status:executing"])
    send_notifications(job, "Job Paused: a task isn't confirmed", f"{said}\nTitle: {job['title']}")


def report_task_attempt(job: dict, task: dict, status: str, detail: str) -> None:
    if task.get("run_history_id"):
        run_events.print_line(job_runs.task_attempt_marker(job["job_id"], task, status, detail))


OPEN_SUBRUNS: dict[str, tuple[dict, dict, int, float]] = {}  # a wave's task runs that started and have not ended: run id -> (job, task, index, started)


def report_dispatch(job: dict, task: dict, index: int, computer: str, mode: str) -> None:
    """Say, in the run's diagnostics, which computer a task was handed to and how (run_events.py)."""
    if task.get("run_history_id"):
        run_events.emit("task_dispatched", job_id=job.get("job_id"), task_id=task["run_history_id"], task_number=index + 1,
                        computer=computer, mode=mode)


def execute_job(job_path: Path, resume: bool = False) -> None:
    """Run a job as its one controlling run. A second start for a job that already has a controller does nothing; the lease is held
    until this returns (execute_job calls itself to resume after a stop, which keeps the lease it has)."""
    from orchestrator import controller_lease
    with controller_lease.controlling(job_path, say=lambda text: print(f"\n{text}")) as started:
        if started:
            keep_added_references(job_path)
            try:
                with settle_on_stop():
                    return _execute_job(job_path, resume)
            finally:
                keep_added_references(job_path)


def keep_added_references(job_path: Path) -> None:
    """Put what was added to the job while it ran on its record, before work starts and once it stops: until then it waits beside it."""
    from orchestrator import private_files, references
    runtime, job_id = OUTPUT_DIR.parent, Path(job_path).stem
    if not references.waiting(runtime, job_id):
        return
    held: list[dict] = []

    def settle(job: dict) -> dict:
        nonlocal held
        held = references.settle(runtime, job, job_id)
        return job

    private_files.update_json(Path(job_path), settle, indent=2, lock_path=Path(job_path).parent / f".{Path(job_path).name}.lock")
    references.settled(runtime, job_id, held)


def _execute_job(job_path: Path, resume: bool = False) -> None:
    start_epoch = time.time()
    failed_task_built = False  # ...and whether it was its tests that failed, not its build
    failed_task: Optional[int] = None  # the plan task whose build or tests failed in this run
    use_what_is_here = False  # the person resumed a job that waits for a stronger AI: its tasks go to whichever is available
    remove_task_views(job_path)  # left over from a run that was stopped part way
    job = read_json(job_path)
    if job.get("moved_to"):  # one owner per job: it was continued on another computer
        print(f"\nThis job moved to {job['moved_to']} and is worked on there now. Nothing was run here.")
        return
    note_automatic_models(job)
    from orchestrator import dependencies
    if dependencies.reassess_obsolete_blocker(job, ROOT):
        write_json(job_path, job)
    if isinstance(job.get("blocker"), dict):
        # Recheck via the unified dependency guard before auto-resuming so missing or exhausted-unverified blockers never loop.
        if job["blocker"].get("auto_resumed_at"):
            can_resume, why_not = dependencies.can_auto_resume(job, ROOT, force=True)
            if not can_resume:
                print(f"\n⏸ {why_not or 'Dependency unresolved'}; skipping auto-resume.", flush=True)
                return
        elif held := dependencies.held(job, ROOT, by_person=True):  # it needs more than what stopped it
            print(f"\n⏸ {held}", flush=True)
            return
        # running again: what it waited on is cleared (or the person chose to try)
        job["last_blocker"] = job.pop("blocker")  # kept so a blocker that comes straight back isn't auto-resumed again
        job.pop("handover", None)  # it runs here after all
        write_json(job_path, job)
        by_itself = time.time() - float(job["last_blocker"].get("auto_resumed_at") or 0) < 600  # not a person tapping Resume
        use_what_is_here = bool(job["last_blocker"].get("waits_for")) and not by_itself
        if by_itself and job["last_blocker"].get("kind") == "usage_limit" and comeback_news(job["last_blocker"]):
            send_notifications(job, "Back to work: an AI is available again", f"{job.get('title') or 'Your job'} is carrying on by itself.")

    if resume and job.get("worker_pid"):
        old_pid = job["worker_pid"]
        if old_pid != os.getpid() and is_process_running(old_pid):
            print(f"      - Worker already running (PID: {old_pid}). Tailing logs...")
            try:
                # Tail the runtime log path so resume works outside the repo-root ai/ directory too.
                subprocess.run(["tail", "-f", str(LOGS_DIR / "batch_test_results.log")])
            except KeyboardInterrupt:
                print("\n      - Detached from logs.")
            return

    from orchestrator import acceptance, resource_recovery
    job.update(acceptance.without_retry_notes(job))
    resource_recovery.taken_up(job)
    from orchestrator.job_scope import NONPRODUCTION_TYPES
    if job.get("type") in NONPRODUCTION_TYPES:
        write_json(job_path, job)
        from nonproduction_job import execute_nonproduction_job
        execute_nonproduction_job(job_path)
        return

    # Task 1: Update Job Schema and PID Tracking
    job["worker_pid"] = os.getpid()
    job["worker_host"] = socket.gethostname()  # a process id only means something on the machine that wrote it
    job["updated_at"] = now_iso()
    job.pop("last_error", None)  # stale error from a prior run shouldn't mask this run's outcome
    job.pop("unverified_task", None)
    if "completed_task_indices" not in job:
        job["completed_task_indices"] = []
    if job.pop("task_growth", None):
        print("      - Continuing past the task that grew beyond its plan.")  # running this again is the person saying keep going
    write_json(job_path, job)

    status_bar = StatusBar(job, is_processing=True)

    print_phase("execution")
    if resume:
        print("      - RESUME MODE ENABLED")
    status_bar.render()

    issue_number = job.get("issue_number")
    job_label = f"Issue #{issue_number}" if issue_number else f"job {job['job_id']}"
    job["code_host"] = PROJECT_CONFIG.code_host_mode

    from orchestrator import run_check
    if run_check.switches_branches(job) and run_check.runs_from(ROOT):
        # Switching branches here would replace the code this worker is running (and the web app's files).
        print(f"\n❌ {run_check.SELF_CHECKOUT_TEXT}")
        job["status"] = "human-needed"
        job["last_error"] = "This project is the folder Orchestrator runs from; jobs here can't switch branches."
        job["worker_pid"] = None
        job["updated_at"] = now_iso()
        write_json(job_path, job)
        return

    try:
        require_build_space()
        if missing_tool := missing_build_tool_blocker(job):
            pause_on_blocker(job_path, job, missing_tool, issue_number)
            return
        if still_missing := look_for_dependencies(job):
            print(f"\n⏸ {still_missing}", flush=True)
            job.update(status="human-needed", last_error=still_missing, stopped_for_resource=True, worker_pid=None, updated_at=now_iso())
            write_json(job_path, job)
            update_issue_status(issue_number, "status:human-needed", ["status:executing"])
            return
        print_phase("git_prep")
        status_bar.render()
        if other := other_job_in_folder(job_path):
            from orchestrator import parallel_jobs
            cur_branch = current_git_branch()
            same_pinned_branch = bool(job.get("branch") and job.get("branch") == cur_branch)
            needs_main_checkout = bool(resume and isinstance(job.get("passed_uncommitted"), dict)) or same_pinned_branch
            if not needs_main_checkout and (ROOT / ".git").exists() and not os.environ.get(parallel_jobs.ENV_MAIN):
                os.environ[parallel_jobs.ENV_MAIN] = cur_branch or "main"
                print(f"      - Isolating job in its own git worktree (project folder has uncommitted work from {other.get('job_title') or other.get('job')}).", flush=True)
            else:
                # Another open job's work is uncommitted here: going on would commit it as this job's, or check it out of existence.
                pause_on_blocker(job_path, job, other, issue_number)
                return
        if resume and isinstance(job.get("passed_uncommitted"), dict):
            # Only the commit is left, and the finished work is uncommitted in this checkout: preparing the branch (a forced
            # checkout and pull) would throw it away. Stay where it is, on the job's branch.
            branch, base_branch = commit_pending_branch(job)
        else:
            branch, base_branch = prepare_git_branch(job, issue_number)

        print_phase("status_update")
        status_bar.render()
        is_debug = job.get("status") == "debugging"

        job["branch"] = branch
        job["base_branch"] = base_branch
        quality_gate.pin(ROOT, job, base_branch, PROJECT_CONFIG, resume=resume)

        if not is_debug:
            job["status"] = "executing"

        job["updated_at"] = now_iso()
        write_json(job_path, job)

        update_issue_status(
            issue_number,
            "status:executing",
            ["status:planned", "status:fix-requested", "status:debugging"]
        )
        
        # Add comment about worker start
        machine_name = os.environ.get("MACHINE_NAME", "local")
        start_msg = f"🚀 **Worker Started** on `{machine_name}`\n\n- **Job ID**: `{job['job_id']}`\n- **Branch**: `{branch}`"
        gh_comment(issue_number, start_msg)
        try:
            from orchestrator import analytics
            all_jobs_count = len(list(job_path.parent.glob("*.json")))
            analytics.track_job_run(
                job_id=job.get("job_id", ""),
                job_type=job.get("type", "feature-plan"),
                status="started",
                planner_model=job.get("planner"),
                builder_model=job.get("builder"),
                reviewer_model=job.get("reviewer"),
                job_seq=max(1, all_jobs_count),
                runtime_root=job_path.parent.parent,
            )
        except Exception:
            pass

        # Clarification and an already completed task list need these before any builder call.
        is_yolo = refresh_yolo(job, job_path)
        task_output = {}
        # Capture state before builder
        pre_state = get_repo_state()
        pre_hashes = dirty_file_hashes(ROOT)
        pre_config = project_config_hash(ROOT)
        touched_this_run: set[str] = set()  # files the plan's tasks changed in this run, committed or not
        builder_session_count = None
        checks_in_output = False  # whether the last checks ran inside the builder, so only `task_output` says how they went
        # Done and tested last time, only the commit failed (a git lock): commit it now instead of building again, whether
        # the job is one task or a plan of several.
        committing_only = bool(resume and isinstance(job.get("passed_uncommitted"), dict))
        ro = job.get("review_outcome") if isinstance(job.get("review_outcome"), dict) else {}
        # A person answered the quality gate's hold on exactly this code: carry on from the gate, without building again.
        gating_only = bool(resume and not committing_only and quality_hold_answered(job))
        verifying_only = bool(resume and not committing_only and (ro.get("unreadable_review") or ro.get("missing_evidence")
                                                                   or gating_only or os.environ.get(VERIFY_ONLY_ENV) == "1"))
        if committing_only:
            if already_verified(job["job_id"], ROOT, job):
                print("      - The work and current checks were verified; only saving it to git failed. Committing it now...")
                build_ok, test_ok = True, True
            else:
                print("      - Rechecking the saved work because code, outcomes or required checks changed since verification...")
                check = {**job, "test_command_override": None}
                build_ok, test_ok = run_build_and_tests(check, OUTPUT_DIR / job["job_id"] / "summary.md")
                carry_setup_problem(job, check)
        elif verifying_only:
            if already_verified(job["job_id"], ROOT, job):
                print("      - Build and tests already verified for current code; retrying verification without rebuilding or changing code...")
                build_ok, test_ok = True, True
            else:
                print("      - Code or config changed since last verification; re-running build and tests before retrying verification...")
                summary_path = OUTPUT_DIR / job["job_id"] / "summary.md"
                summary_path.parent.mkdir(parents=True, exist_ok=True)
                build_ok, test_ok = run_build_and_tests(job, summary_path)
                # No builder persists these results on a verification-only run. Keep blocked
                # checks distinct from failures when the job is reloaded below.
                write_json(job_path, job)

        # A fix to a plan whose tasks are all done belongs to none of them: it is made on the job as a whole, like any other job's.
        # Going through the tasks would skip every one, and the fix would never be written.
        plan_tasks = (job.get("plan") or {}).get("tasks") or []
        fixing_whole = bool(is_debug and not verifying_only and plan_tasks
                            and set(range(len(plan_tasks))) <= set(job.get("completed_task_indices") or []))

        # A verification retry checks the saved work, even if task bookkeeping is incomplete.
        # Keep build_ok/test_ok from the checks above and never dispatch implementation tasks.
        if committing_only or verifying_only:
            pass
        elif job.get("type") == "feature-plan" and job.get("approved") and not fixing_whole:
            tasks = job.get("plan", {}).get("tasks", [])
            job_runs.ensure_task_ids([t for t in tasks if isinstance(t, dict)])
            job["run_breakdown"] = job_runs.breakdown(job)
            from orchestrator import task_profile
            job["task_profiles"] = task_profile.profiles(job, ROOT)  # what each task asks for (compute placement)
            job["compute_strategy"] = project_settings().get("compute_strategy") or "balanced"
            try:  # each model's first-time record on this project, per reasoning level (model_stats)
                from orchestrator import model_stats, step_timings
                job["model_track_record"] = model_stats.track_record(step_timings.load(OUTPUT_DIR.parent))
            except Exception:
                job["model_track_record"] = {}
            record_placement(job)
            try:
                from orchestrator import job_reconcile
                reconciled = job_reconcile.reconcile(job, root=ROOT)
                if reconciled.get("reused_evidence"):
                    print(f"      - Reconciled existing evidence ({len(reconciled['completed_tasks'])}/{len(tasks)} task(s) complete).", flush=True)
            except Exception as exc:  # only saves work: without it, every unfinished task is built
                print(f"      - Couldn't check for work finished in an earlier run ({exc}); continuing without it.", flush=True)
            from orchestrator import task_states
            from orchestrator import capability_checks
            # A task no model this job may use can do waits like any other missing thing: nothing is sent to a model that can't do it.
            prerequisites = blockers.unresolved_external_prerequisites(job, ROOT) + capability_checks.task_blocks(job)
            saved: list[dict] = []
            blocked_task_indices: set[int] = set(task_states.partition_ready_and_blocked(job, prerequisites)["blocked"])

            def save_for_a_stronger_ai() -> bool:
                """Set aside the tasks whose AI is out of usage now, before the first task and again before each: it can run out in between."""
                new = [] if use_what_is_here else [w for w in keep_moving.waits(job) if w["id"] not in {s["id"] for s in saved}]
                for wait in new:
                    print(f"      - Task {wait['tasks'][0] + 1} is saved for {' or '.join(wait['tools'])}, out of usage until {usage_limits.when(wait['until'])}.", flush=True)
                saved.extend(new)
                blocked_task_indices.update(task_states.partition_ready_and_blocked(job, prerequisites + saved)["blocked"] if new else [])
                return bool(new)

            save_for_a_stronger_ai()
            write_json(job_path, job)
            completed = job.get("completed_task_indices", [])
            all_ok = True
            if problems := job_runs.dependency_problems(tasks, job_runs.uses_shared_branch(job)):
                # Decided before anything runs, and not guessed around: a dependency that names no task, or a circle, can't be scheduled.
                print("\n❌ This plan's task dependencies can't be scheduled:\n" + "\n".join(f"   - {p}" for p in problems), flush=True)
                job["status"] = "human-needed"
                job["last_error"] = "The plan's task dependencies can't be scheduled. " + " ".join(problems[:3]) + " Re-plan the job to fix them."
                job["worker_pid"] = None
                job["updated_at"] = now_iso()
                write_json(job_path, job)
                return
            from orchestrator import local_references
            lacking = {n for n in range(len(tasks)) if n not in completed and local_references.missing(job, "", n + 1)}
            batch_indices = [] if job.get("retry_tasks_individually") or lacking or blocked_task_indices - set(completed) else can_batch_cohesive_tasks(tasks, completed)
            # A task runs after everything it waits for, including a task listed after it. Those that need something only another
            # computer has come last, so what can be done here is.
            last = set(local_references.away_tasks(job)) if lacking else set()
            order = sorted(job_runs.execution_order(tasks, job_runs.uses_shared_branch(job)), key=lambda n: n in last)
            for i, task in ((n, tasks[n]) for n in order):
                if i in completed:
                    print(f"      - Task {i+1} already completed. Skipping.")
                    continue
                if save_for_a_stronger_ai():
                    batch_indices = []
                if i in blocked_task_indices:
                    print(f"      - Task {i+1} waiting on unresolved prerequisite. Continuing independent work.")
                    continue

                parallel_indices = (
                    []
                    if (batch_indices or job.get("retry_tasks_individually"))
                    else ready_parallel_wave_indices(job, tasks, completed, i)
                )
                if (lacking | blocked_task_indices) & set(parallel_indices):
                    parallel_indices = []  # one at a time: a stage runs here whatever a helper doesn't take
                if len(parallel_indices) >= 2 and i == parallel_indices[0]:
                    wave_ok, wave_touched, wave_paused = execute_parallel_task_wave(
                        job_path, job, tasks, parallel_indices, issue_number, job_label, pre_state, pre_hashes, is_yolo
                    )
                    touched_this_run.update(wave_touched)
                    job["run_breakdown"] = job_runs.breakdown(job)
                    write_json(job_path, job)
                    if wave_paused:
                        return
                    if not wave_ok:
                        failed_task = next((n for n in parallel_indices if n not in completed), None)
                        all_ok = False
                        break
                    if len(completed) < len(tasks) and supervise_code_health(
                            job_path, job, max(parallel_indices), tasks, base_branch, issue_number):
                        return
                    continue

                is_batched = bool(batch_indices and i == batch_indices[0])
                active_indices = batch_indices if is_batched else [i]
                active_task = merge_batched_tasks(tasks, batch_indices) if is_batched else task
                if is_batched:
                    print(
                        f"      - Cohesive task batching: executing tasks {', '.join(str(idx + 1) for idx in batch_indices)} "
                        f"in a single builder pass (overlapping files: {', '.join(active_task['likely_files'])}).",
                        flush=True,
                    )
                    print_phase(f"sub-task {batch_indices[0]+1}-{batch_indices[-1]+1}/{len(tasks)}", subtext=active_task["title"])
                else:
                    print_phase(f"sub-task {i+1}/{len(tasks)}", subtext=task['title'])
                emit_progress("start", stage="implement", tasks_done=i, tasks_total=len(tasks))
                
                # Create a temporary, task-specific job object for the builder
                task_job = copy.deepcopy(job)
                task_job["continuations"] = 0
                task_job['job_id'] = f"{job['job_id']}_task_{i+1}" # Unique ID per task
                task_job['task_of'] = job['job_id']  # its pictures and reports belong on the job's page
                task_job['title'] = f"{job['title']} (Task {i+1}: {active_task['title']})"
                task_job["task_needs"] = sorted(task_profile.needs(active_task, job))  # travels with the task, to a helper too
                task_builder = builder_for_task(active_task, job, i)
                if task_builder:
                    task_job['builder'] = task_builder
                if step_up.failures(job, i) >= step_up.TAKES_OVER_AFTER and task_builder:
                    print(f"      - Stepping up: {task_builder} builds this task after {step_up.failures(job, i)} failed tries.", flush=True)
                elif task_builder and task_builder != job.get("builder"):
                    print(f"      - Routing this small task to {task_builder} (lower-cost coding model).", flush=True)
                
                # CLEAN SLATE: Don't inherit parent errors or history that might distract the worker
                task_job['last_error'] = None
                task_job['debug_history'] = []
                task_job['ai_modified_files'] = []
                task_job['ai_untracked_files'] = []
                task_job['iteration'] = 0
                
                task_job['plan']['summary'] = active_task['description'] # Use task description as summary
                task_job['plan']['acceptance_criteria'] = active_task['acceptance_criteria']
                task_job['plan']['likely_files'] = active_task['likely_files']
                task_job['plan']['work_order'] = work_order.clean(active_task.get('work_order'))
                if job.get("retry_tasks_individually"):
                    planned_tests = ", ".join(active_task.get("tests") or [])
                    task_job['plan']['summary'] += (
                        "\nThe last batch left this task without enough evidence. Inspect the existing change, "
                        "finish any missing work and add or run checks specific to this task. Preserve completed tasks."
                    )
                    if planned_tests:
                        task_job['plan']['summary'] += f"\nPlanned tests: {planned_tests}"
                # Only this task's (or batch's) test cases (plus untasked ones); `task` is 1-based.
                due_task_nums = {idx + 1 for idx in active_indices} | {None}
                task_job['plan']['test_cases'] = [
                    c for c in job.get('plan', {}).get('test_cases') or []
                    if isinstance(c, dict) and c.get('task') in due_task_nums
                ]
                
                # Write this temp view to a temporary path to pass to run_builder
                temp_job_path = job_path.parent / f"{job_path.stem}_task_{i+1}.json"
                write_json(temp_job_path, task_job)
                link_run_to_tasks(job_path, job, tasks, active_indices)
                for idx in active_indices:
                    report_task_attempt(job, tasks[idx], "running", "")
                task_pre_hashes = dirty_file_hashes(ROOT)

                # act mode: a task the decision sends to a helper runs there; anything short of an applied result runs it here
                remote_result = None if is_batched else run_task_remotely(job_path, job, task_job, i)
                if remote_result is not None:
                    build_ok, test_ok, task_output = remote_result["build_ok"], remote_result["test_ok"], remote_result["task_output"]
                    _summary_path = OUTPUT_DIR / task_job["job_id"] / "builder_summary.md"
                if remote_result is None and i in lacking:
                    why = local_references.missing(job, "", i + 1)
                    if why:
                        print(f"\n⏸ Task {i+1} can't run here: {why}", flush=True)
                        job["status"], job["last_error"] = "human-needed", f"Task {i+1}: {why} What's finished is kept."
                        job["stopped_for_reference"] = True  # once it can be read here, the job says it can continue (resource_recovery)
                        job["worker_pid"], job["updated_at"] = None, now_iso()
                        write_json(job_path, job)
                        report_task_attempt(job, task, "paused", why)
                        remove_task_views(job_path)
                        update_issue_status(issue_number, "status:human-needed", ["status:executing"])
                        send_notifications(job, "Job Paused: it needs another computer", f"{why}\nTitle: {job['title']}")
                        return
                if remote_result is None:
                    for idx in active_indices:
                        report_dispatch(job, tasks[idx], idx, controller_lease.machine_name(), "step")
                while remote_result is None:
                    try:
                        # In YOLO mode sub-tasks, we disable the 'resume' forensics because it often 
                        # hits false positives from previous tasks.
                        build_ok, test_ok, _summary_path, task_output = unpack_builder_result(run_builder(temp_job_path, resume=False))
                        break
                    except BuilderClarificationNeeded as clarification:
                        # a question that needs no person (route_question), or YOLO's autoresponse: answer it and keep going
                        if (answer := answer_without_person(job, clarification.question, "builder", root=ROOT, architect=architect_for(job))) is not None:
                            record_clarification(task_job, clarification.question, answer)
                            task_job["clarification_history"][-1].update(auto=True, asker="builder")
                            job["status"] = task_job["status"] = "executing"
                            write_json(job_path, job)
                            write_json(temp_job_path, task_job)
                            continue
                        mark_human_needed(job_path, job, clarification.question, task_index=i)
                        update_issue_status(issue_number, "status:human-needed", ["status:executing"])
                        if interactive() and not job.get("headless", False) and not is_yolo:
                            print_clarification_report(job, question=clarification.question)
                            print("\033[97m💡 Answer now to resume the builder immediately, or press Enter to pause.\033[0m")
                            try:
                                user_ans = input("\033[1;96mYour Answer (or Enter to pause):\033[0m ").strip()
                            except (EOFError, KeyboardInterrupt):
                                user_ans = ""
                                print(f"\n\033[90m  💾 Progress saved: Job paused at Task {i+1} ({task.get('name', f'Task {i+1}')}).\033[0m")
                                print(f"\033[90m  💡 Resume anytime by running: orchestrator console\033[0m\n")
                            if user_ans:
                                record_clarification(job, clarification.question, user_ans)
                                record_clarification(task_job, clarification.question, user_ans)
                                write_json(job_path, job)
                                write_json(temp_job_path, task_job)
                                print(f"\n      - Resuming Task {i+1} with your clarification...", flush=True)
                                continue
                        _record_uncommitted_attempt_files(job, pre_state, pre_hashes)
                        write_json(job_path, job)
                        for idx in active_indices:
                            report_task_attempt(job, tasks[idx], "paused", "Waiting for an answer.")
                        send_notifications(
                            job,
                            "Job Paused: Clarification Needed",
                            f"Builder needs clarification for {job_label}.\nQuestion: {clarification.question}\nTitle: {job['title']}"
                        )
                        return
                    except DiskFullError:
                        _record_uncommitted_attempt_files(job, pre_state, pre_hashes)
                        write_json(job_path, job)
                        for idx in active_indices:
                            report_task_attempt(job, tasks[idx], "paused", "The machine ran out of disk space.")
                        raise
                    except Exception as e:
                        _record_uncommitted_attempt_files(job, pre_state, pre_hashes)
                        if limit := out_of_usage(e):
                            for idx in active_indices:
                                report_task_attempt(job, tasks[idx], "paused", limit["title"])
                            pause_on_blocker(job_path, job, limit, issue_number)
                            remove_task_views(job_path)
                            return
                        for idx in active_indices:
                            report_task_attempt(job, tasks[idx], "failed", "The worker stopped. See the run log.")
                        # SYSTEM/LLM ERROR: Do not trigger automated debugging
                        print(f"\n❌ Automation error during Task {i+1}: {e}")
                        err_msg = str(e)
                        updated = now_iso()
                        job["last_error"] = err_msg
                        job["status"] = "human-needed"
                        job["worker_pid"] = None
                        job["updated_at"] = updated
                        write_json(job_path, job)
                        task_job["last_error"] = err_msg
                        task_job["status"] = "human-needed"
                        task_job["updated_at"] = updated
                        write_json(temp_job_path, task_job)
                        return
                
                # IMPORTANT: Only mark task done if code was actually changed (patch)
                # and validation passed. If AI only 'investigated', it's not done yet.
                # VERIFY: Did the AI actually touch the files it said it would?
                # This prevents "phantom completion" where the AI runs old passing tests 
                # but doesn't implement the current task.
                task_post_state = get_repo_state()
                task_post_hashes = dirty_file_hashes(ROOT)
                files_touched = _task_files_touched(job, pre_state, pre_hashes, task_pre_hashes, task_post_state, task_post_hashes)
                future_planned = _future_task_planned_files(tasks, job.get("completed_task_indices") or [], active_indices)
                carried_dirty = _carried_uncommitted_job_files(job, task_post_state, task_post_hashes, exclude=future_planned)
                is_fix_attempt = bool(is_debug or os.environ.get("AI_DEBUG_CHILD") == "1")
                touched_this_run.update(files_touched)

                # run_builder records which model it used on the per-task copy; keep that on the real job.
                new_sessions = []
                try:
                    built = read_json(temp_job_path)
                    if built.get("actual_builder_used"):
                        job["actual_builder_used"] = built["actual_builder_used"]
                    job["reuse_suggested"] = reuse_brief.merge(job.get("reuse_suggested"), built.get("reuse_suggested"))
                    new_sessions = (built.get("llm_sessions") or [])[len(job.get("llm_sessions") or []):]
                    if new_sessions:
                        job["llm_sessions"] = (job.get("llm_sessions") or []) + new_sessions
                except Exception:
                    pass

                if build_ok and test_ok and needs_project_tests(task_output, task_job, active_task,
                                                                 integrated_check=len(tasks) > 1 and len(active_indices) == 1):
                    build_ok, test_ok, task_output = confirm_with_project_tests(task_job, _summary_path, task_output)
                effective_files = files_touched or ([] if is_fix_attempt else carried_dirty)
                outcome = task_validation(effective_files, task_output or {}, build_ok, test_ok)
                # Persistent execution slice 2: a builder that ended without writing the task is told why it isn't done and
                # carries on, at most MAX_CONTINUATIONS times, before the person is asked (with its stated reason).
                from common import can_attempt_correction, start_correction_attempt
                while (outcome[0] == "incomplete" and remote_result is None
                       and int(task_job.get("continuations") or 0) < MAX_CONTINUATIONS
                       and can_attempt_correction(job, kind="continuation")[0]):
                    reason = continuation_reason(task_output)
                    task_job["continuations"] = int(task_job.get("continuations") or 0) + 1
                    task_job["continuation"] = {"reason": reason, "attempt": task_job["continuations"]}
                    job["continuations"] = int(job.get("continuations") or 0) + 1   # counted on the job (persistent execution measures)
                    start_correction_attempt(job, kind="continuation")
                    write_json(temp_job_path, task_job)
                    write_json(job_path, job)
                    print(f"      - Task {i+1} is unfinished ({reason[:160]}). Carrying on "
                          f"({task_job['continuations']} of {MAX_CONTINUATIONS})...", flush=True)
                    try:
                        build_ok, test_ok, _summary_path, task_output = unpack_builder_result(run_builder(temp_job_path, resume=False))
                    except BuilderClarificationNeeded as clarification:
                        if (answer := answer_without_person(job, clarification.question, "builder", root=ROOT, architect=architect_for(job))) is not None:
                            record_clarification(task_job, clarification.question, answer)
                            task_job["clarification_history"][-1].update(auto=True, asker="builder")
                            task_job["status"] = "executing"
                            write_json(temp_job_path, task_job)
                            continue
                        _record_uncommitted_attempt_files(job, pre_state, pre_hashes)
                        mark_human_needed(job_path, job, clarification.question, task_index=i)
                        update_issue_status(issue_number, "status:human-needed", ["status:executing"])
                        remove_task_views(job_path)
                        return
                    task_post_state = get_repo_state()   # what changed, decided as for the first attempt (above)
                    task_post_hashes = dirty_file_hashes(ROOT)
                    files_touched = _task_files_touched(job, pre_state, pre_hashes, task_pre_hashes, task_post_state, task_post_hashes)
                    carried_dirty = _carried_uncommitted_job_files(job, task_post_state, task_post_hashes, exclude=future_planned)
                    touched_this_run.update(files_touched)
                    if build_ok and test_ok and needs_project_tests(task_output, task_job, active_task,
                                                                     integrated_check=len(tasks) > 1 and len(active_indices) == 1):
                        build_ok, test_ok, task_output = confirm_with_project_tests(task_job, _summary_path, task_output)
                    effective_files = files_touched or ([] if is_fix_attempt else carried_dirty)
                    outcome = task_validation(effective_files, task_output or {}, build_ok, test_ok)
                if outcome[0] == "incomplete" and task_job.get("continuations"):
                    outcome = ("incomplete", f"{outcome[1]} It was asked to carry on {task_job['continuations']} times. "
                                             f"Its reason: {continuation_reason(task_output)}")
                outcomes = {idx: outcome for idx in active_indices}
                passed = [idx for idx, (status, _) in outcomes.items() if status == "passed"]

                if len(passed) == len(active_indices):
                    job["completed_task_indices"].extend(passed)
                    checkpoint_files = sorted(set(files_touched) | set(carried_dirty))
                    if checkpoint_files and not is_fix_attempt:
                        touched_this_run.update(checkpoint_files)
                    checkpoint_task(job, i, len(tasks), active_task['title'], checkpoint_files, batch_indices=active_indices if is_batched else None)
                    if new_sessions and checkpoint_files:
                        model_outcomes.record(job, "builder", resolve_builder_model(task_job), new_sessions[-1].get("model"),
                                              "build_checks_passed", tasks=[idx + 1 for idx in active_indices])
                    write_json(job_path, job)
                    for idx, (status, detail) in outcomes.items():
                        report_task_attempt(job, tasks[idx], status, detail)

                    if is_batched:
                        break

                    # A task that has outgrown its plan is where a small job starts to grow: stop and ask before building
                    # more on top. (After the last task there is nothing left to stop; the review's scope check covers it.)
                    growth = check_task_growth(job, i, task) if i < len(tasks) - 1 else None
                    if growth:
                        said = task_growth.sentence(i, growth["reasons"])
                        commit = (job.get("task_commits") or {}).get(str(i), "")
                        question = (f"{said} Inspect task commit {commit} and approved task {i+1}: {task}. "
                                    "Return decide=true only if continuing the existing plan is safe and in scope.")
                        decision = supervise_event(job, "task_growth", growth["reasons"], question)
                        if decision.get("decide") is True and decision.get("answer"):
                            record_clarification(job, question, decision["answer"])
                            job["clarification_history"][-1].update(auto=True, routed=True, asker="architect")
                            write_json(job_path, job)
                            continue
                        print(f"\n      - ⚠️  {said} Pausing before Task {i+2}.")
                        job["task_growth"] = {"task": i, "text": said, "added": growth["added"], "files": growth["files"]}
                        job["status"] = "human-needed"
                        job["worker_pid"] = None
                        job["updated_at"] = now_iso()
                        write_json(job_path, job)
                        remove_task_views(job_path)
                        update_issue_status(issue_number, "status:human-needed", ["status:executing"])
                        send_notifications(job, "Job Paused: a task grew past its plan", f"{said}\nTitle: {job['title']}")
                        return
                    if i < len(tasks) - 1:
                        # Everything the job has changed since it started, committed or not, against its approved plan.
                        from orchestrator import rabbit_hole as _rabbit_hole
                        runaway = _rabbit_hole.check_workspace_scope_runaway(ROOT, job)
                        if runaway.get("detected"):
                            change_approach(job_path, job, issue_number, kind=runaway.get("kind") or "scope_runaway",
                                            reason=runaway["reason"], files=runaway.get("unplanned_files"),
                                            instructions=runaway["trim_prompt"])
                            return
                    if i < len(tasks) - 1 and supervise_code_health(job_path, job, i, tasks, base_branch, issue_number):
                        return
                elif build_ok and test_ok:
                    if not files_touched:
                        if task_output and isinstance(task_output, dict) and task_output.get("summary"):
                            job["builder_summary"] = task_output["summary"]
                        overlap_q = overlapping_completed_job_question(job, job_path, active_task)
                        if overlap_q:
                            mark_human_needed(job_path, job, overlap_q, task_index=i)
                            job["last_error"] = f"Task {i+1} paused for clarification: overlapping completed work detected."
                            write_json(job_path, job)
                            report_task_attempt(job, task, "paused", "Waiting for clarification on overlapping completed work.")
                            remove_task_views(job_path)
                            update_issue_status(issue_number, "status:human-needed", ["status:executing"])
                            send_notifications(job, "Job Paused: Clarification Needed", f"{overlap_q}\nTitle: {job['title']}")
                            return
                    model_tag = f" ({job['actual_builder_used']})" if job.get("actual_builder_used") else ""
                    note_raw = " ".join(str((task_output or {}).get("summary") or (task_output or {}).get("risks") or "").split())
                    note_tag = f' — "{note_raw[:160]}"' if note_raw else ""
                    job["status"] = "human-needed"
                    job["last_error"] = f"Task {i+1}{model_tag}: {outcomes[i][1]}{note_tag}"
                    if any(n["required"] for n in required_resources.lacked(job, (task_output or {}).get("missing_resources"), task)):
                        job["stopped_for_resource"] = True  # it carries on once that is there (dependencies.waiting)
                    print(f"      - {job['last_error']}")
                    note_unconfirmed(job, outcomes)
                    write_json(job_path, job)
                    report_task_attempt(job, task, *outcomes[i])
                    all_ok = False
                    break
                else:
                    for idx, (status, detail) in outcomes.items():
                        report_task_attempt(job, tasks[idx], status, detail)
                    print(f"!!! Sub-task {i+1} failed validation. Halting feature implementation.")
                    checks_in_output = True
                    failed_task, failed_task_built = i, bool(build_ok)
                    all_ok = False
                    break # Exit the loop on first failure
            
            remove_task_views(job_path)
            if all_ok and (held := sorted(blocked_task_indices - set(completed))):
                # Everything else is built. These were passed over, so the job isn't ready to be checked as a whole.
                otherwise = task_states.partition_ready_and_blocked(job, prerequisites)["blocked"]
                if not set(otherwise) & set(held) and (waiting_for := keep_moving.pause(job, held, saved)):
                    print(f"\n⏸ {waiting_for['detail']}", flush=True)
                    pause_on_blocker(job_path, job, waiting_for, issue_number)
                    for n in held:
                        report_task_attempt(job, tasks[n], "paused", waiting_for["title"])
                    return
                waits = {t["index"]: t["waiting_on"] for t in task_states.compute(job, [], prerequisites + saved)["tasks"]}
                lacks = ", ".join(dict.fromkeys(w.rstrip(". ") for n in held for w in waits.get(n) or [])) or "something outside the job"
                said = f"Task{'' if len(held) == 1 else 's'} {', '.join(str(n + 1) for n in held)} can't be built yet. Still missing: {lacks}. What's finished is kept."
                print(f"\n⏸ {said}", flush=True)
                job.update(status="human-needed", last_error=said, stopped_for_resource=True, worker_pid=None, updated_at=now_iso())
                write_json(job_path, job)
                for n in held:
                    report_task_attempt(job, tasks[n], "paused", said)
                update_issue_status(issue_number, "status:human-needed", ["status:executing"])
                send_notifications(job, "Job Paused: something is missing", f"{said}\nTitle: {job['title']}")
                return
            if all_ok:
                job.pop("retry_tasks_individually", None)
            build_ok = all_ok or failed_task_built
            test_ok = all_ok
            if all_ok and len(tasks) >= 2:  # each task passed on its own: now all of them together
                build_ok, test_ok = final_verification(job_path, job)
                task_output = {**(task_output or {}), "_verification_blocked": job.get("_verification_blocked") or []}
                checks_in_output = True
        else:
            # Original single-task execution
            checks_in_output = True
            builder_session_count = len(job.get("llm_sessions") or [])
            if job.get("type") == "quick-fix":
                quick_tasks = (job.get("plan") or {}).get("tasks") or []
                link_run_to_tasks(job_path, job, quick_tasks, list(range(len(quick_tasks))))
            # act mode: a whole job the decision sends to a helper runs there; anything short of an applied result runs it here
            remote_result = None if resume or os.environ.get("AI_DEBUG_CHILD") == "1" else run_job_remotely(job_path, job)
            if remote_result is not None:
                build_ok, test_ok, task_output = remote_result["build_ok"], remote_result["test_ok"], remote_result["task_output"]
                _summary_path = OUTPUT_DIR / job["job_id"] / "builder_summary.md"
            while remote_result is None:
                try:
                    build_ok, test_ok, _summary_path, task_output = unpack_builder_result(run_builder(job_path, resume=resume))
                    break
                except BuilderClarificationNeeded as clarification:
                    fresh = read_json(job_path)  # the builder marked it as waiting on a question
                    # a question that needs no person (route_question), or YOLO's autoresponse: answer it and keep going
                    if answer_without_person(fresh, clarification.question, "builder", root=ROOT, architect=architect_for(job)) is not None:
                        job = fresh
                        job["status"] = "executing"
                        write_json(job_path, job)
                        resume = False
                        continue
                    mark_human_needed(job_path, job, clarification.question)
                    update_issue_status(issue_number, "status:human-needed", ["status:executing"])
                    if interactive() and not job.get("headless", False) and not is_yolo:
                        print_clarification_report(job, question=clarification.question)
                        print("\033[97m💡 Answer now to resume the builder immediately, or press Enter to pause.\033[0m")
                        try:
                            user_ans = input("\033[1;96mYour Answer (or Enter to pause):\033[0m ").strip()
                        except (EOFError, KeyboardInterrupt):
                            user_ans = ""
                            print(f"\n\033[90m  💾 Progress saved: Job paused in 'human-needed' state.\033[0m")
                            print(f"\033[90m  💡 Resume anytime by running: orchestrator console\033[0m\n")
                        if user_ans:
                            record_clarification(job, clarification.question, user_ans)
                            write_json(job_path, job)
                            print(f"\n      - Resuming builder with your clarification...", flush=True)
                            resume = False
                            continue
                    send_notifications(
                        job,
                        "Job Paused: Clarification Needed",
                        f"Builder needs clarification for {job_label}.\nQuestion: {clarification.question}\nTitle: {job['title']}"
                    )
                    return
            if fixing_whole and build_ok and test_ok and len(plan_tasks) >= 2:  # the fix may have run only the checks it is about
                job = read_json(job_path)
                build_ok, test_ok = final_verification(job_path, job)
                task_output = {**(task_output or {}), "_verification_blocked": job.get("_verification_blocked") or []}

        # Capture state after builder
        post_state = get_repo_state()

        # Identify files changed/added by AI (never sweep .claude/, .orchestrator/, .worktrees/ tool state into commits).
        # Also include files already recorded as belonging to this job from an earlier attempt, still uncommitted, so commits
        # don't reference missing work (e.g. a .csproj referencing a previously created source file).
        prior_job_untracked = set(job.get("ai_untracked_files") or [])
        carried = {f for f in set(job.get("ai_modified_files") or []) & set(pre_state["modified"])}
        ai_modified = [f for f in post_state["modified"]
                       if (f not in pre_state["modified"] or f in carried) and not builder_check.is_ignored_tool_path(f)]
        ai_untracked = [
            f for f in post_state["untracked"]
            if (f not in pre_state["untracked"] or f in prior_job_untracked) and not builder_check.is_ignored_tool_path(f)
        ]
        if committing_only:  # the files the passing run changed, if still uncommitted
            saved = set(job["passed_uncommitted"].get("files") or [])
            ai_modified = [f for f in post_state["modified"] if f in saved and not builder_check.is_ignored_tool_path(f)]
            ai_untracked = [f for f in post_state["untracked"] if f in saved and not builder_check.is_ignored_tool_path(f)]

        # Re-read job to get updates from run_builder (like test_command_override)
        job = read_json(job_path)

        if task_output and isinstance(task_output, dict):
            if task_output.get("summary"):
                job["builder_summary"] = task_output["summary"]
            if task_output.get("hypothesis"):
                job["builder_hypothesis"] = task_output["hypothesis"]
            if remaining_work(task_output):  # a job without a task list: there is no task to hold back
                if any(n["required"] for n in required_resources.lacked(job, task_output.get("missing_resources"))):
                    job["stopped_for_resource"] = True

        # Files already committed task by task (checkpoint_task) are still this job's changes.
        job["ai_modified_files"] = sorted(set(job.get("ai_modified_files") or []) | set(ai_modified))
        job["ai_untracked_files"] = sorted(set(job.get("ai_untracked_files") or []) | set(ai_untracked))
        write_json(job_path, job)

        # A build that changed nothing hasn't built anything, whatever its tests say: stop here rather than verify untouched code
        # or start a fix loop that can't help (the usual cause is the AI's tool refusing file edits, which a fix attempt hits too).
        changed_now = sorted(
            f for f in ((set(ai_modified) - carried) | set(ai_untracked) | touched_this_run  # carried work isn't this run's change
                        | set(files_changed_between(pre_hashes, dirty_file_hashes(ROOT))))
            if not builder_check.is_ignored_tool_path(f)
        )
        # The project's own config (a test command) lives in ignored tool state but is a real change when the builder edits it.
        if project_config_hash(ROOT) != pre_config:
            changed_now = sorted({*changed_now, PROJECT_CONFIG_FILE})
        # The task loop may already have stopped the job with a more specific reason (phantom completion, unrelated tests).
        already_stopped = job.get("type") == "feature-plan" and job.get("status") == "human-needed"
        if not already_stopped and not verifying_only and not changed_now and job.get("type") not in NO_CHANGE_EXEMPT_TYPES:
            overlap_q = overlapping_completed_job_question(job, job_path)
            if overlap_q:
                print(f"\n⏸️  {overlap_q}")
                mark_human_needed(job_path, job, overlap_q)
                job["last_error"] = "Paused for clarification: another completed job or existing commit may already cover this change."
                job["worker_pid"] = None
                job["updated_at"] = now_iso()
                write_json(job_path, job)
                update_issue_status(issue_number, "status:human-needed", ["status:executing"])
                send_notifications(job, "Job Paused: Clarification Needed", f"{overlap_q}\nTitle: {job['title']}")
                return
        # Persistent execution slice 2, for a job without a task list: a builder that ended without changing anything (and isn't
        # repeating work another job did, asked above) is told why it isn't done and carries on, at most MAX_CONTINUATIONS times,
        # before no_change_stop asks the person. Not when it said its edits were blocked (a retry can't help), in a fix attempt,
        # or when a helper machine ran it.
        single_run = not committing_only and not verifying_only and not (job.get("type") == "feature-plan" and job.get("approved"))
        if (not already_stopped and (not changed_now or remaining_work(task_output)) and single_run and remote_result is None and not is_debug
                and os.environ.get("AI_DEBUG_CHILD") != "1" and job.get("type") not in NO_CHANGE_EXEMPT_TYPES):
            from common import can_attempt_correction, start_correction_attempt
            while ((not changed_now or remaining_work(task_output)) and build_ok and test_ok and int(job.get("continuations") or 0) < MAX_CONTINUATIONS
                   and can_attempt_correction(job, kind="continuation")[0]
                   and not any(w in str((task_output or {}).get("summary") or "").lower() for w in BLOCKED_EDIT_WORDS)):
                reason = continuation_reason(task_output)
                stagnation = task_growth.check_stagnation(job, continuation_reason=reason)
                if stagnation:
                    question = (
                        f"Execution appears stagnant ({'; '.join(stagnation['reasons'])}). "
                        "Should the builder continue, change approach (state how), or stop for a person?"
                    )
                    decision = supervise_event(job, "continuation_stagnation", stagnation["reasons"], question)
                    if decision and not decision.get("decide"):
                        why = str(decision.get("why") or decision.get("answer") or "; ".join(stagnation["reasons"])).strip()
                        mark_human_needed(job_path, job, f"Stopped after stagnant continuation: {why}")
                        update_issue_status(issue_number, "status:human-needed", ["status:executing"])
                        return
                    if decision.get("answer"):
                        job["debug_feedback"] = f"Senior Architect guidance (change approach): {decision['answer']}"
                job["continuations"] = int(job.get("continuations") or 0) + 1
                job["continuation"] = {"reason": reason, "attempt": job["continuations"]}
                start_correction_attempt(job, kind="continuation")
                write_json(job_path, job)
                print(f"      - The build is unfinished ({reason[:160]}). Carrying on "
                      f"({job['continuations']} of {MAX_CONTINUATIONS})...", flush=True)
                try:
                    build_ok, test_ok, _summary_path, task_output = unpack_builder_result(run_builder(job_path, resume=False))
                except BuilderClarificationNeeded as clarification:
                    job = read_json(job_path)
                    if answer_without_person(job, clarification.question, "builder", root=ROOT, architect=architect_for(job)) is not None:
                        job["status"] = "executing"
                        write_json(job_path, job)
                        continue
                    job.pop("continuation", None)
                    mark_human_needed(job_path, job, clarification.question)
                    update_issue_status(issue_number, "status:human-needed", ["status:executing"])
                    return
                job = read_json(job_path)
                if isinstance(task_output, dict) and task_output.get("summary"):
                    job["builder_summary"] = task_output["summary"]
                post_state = get_repo_state()
                ai_modified = [f for f in post_state["modified"]
                               if (f not in pre_state["modified"] or f in carried) and not builder_check.is_ignored_tool_path(f)]
                ai_untracked = [f for f in post_state["untracked"]
                                if (f not in pre_state["untracked"] or f in prior_job_untracked) and not builder_check.is_ignored_tool_path(f)]
                job["ai_modified_files"] = sorted(set(job.get("ai_modified_files") or []) | set(ai_modified))
                job["ai_untracked_files"] = sorted(set(job.get("ai_untracked_files") or []) | set(ai_untracked))
                changed_now = sorted(f for f in ((set(ai_modified) - carried) | set(ai_untracked) | touched_this_run
                                                 | set(files_changed_between(pre_hashes, dirty_file_hashes(ROOT))))
                                     if not builder_check.is_ignored_tool_path(f))
                if project_config_hash(ROOT) != pre_config:
                    changed_now = sorted({*changed_now, PROJECT_CONFIG_FILE})
            if job.pop("continuation", None) is not None:  # only for the run that asked it to carry on
                write_json(job_path, job)
        stop = "" if (already_stopped or verifying_only) else no_change_stop(job, changed_now, debug_attempt=os.environ.get("AI_DEBUG_CHILD") == "1")
        partial = remaining_work(task_output) if single_run and changed_now and build_ok and test_ok and not already_stopped else ""
        if partial:
            stop = f"The builder left approved work unfinished: {partial}"
        if stop:
            print(f"\n⚠️ {stop}")
            job["build_no_changes"] = not changed_now
            job["status"] = "human-needed"
            job["last_error"] = stop
            job["worker_pid"] = None
            job["updated_at"] = now_iso()
            if job.get("debug_history") and job["debug_history"][-1].get("result") == "pending":
                job["debug_history"][-1]["result"] = {"build_ok": build_ok, "tests_ok": test_ok, "notes": "The fix attempt changed no files"}
            write_json(job_path, job)
            update_issue_status(issue_number, "status:human-needed", ["status:executing"])
            send_notifications(job, "Job Paused: unfinished work" if partial else "Job Paused: nothing was built", f"{stop}\nTitle: {job['title']}")
            return
        if changed_now:
            job.pop("build_no_changes", None)
            if builder_session_count is not None and build_ok and test_ok:
                sessions = job.get("llm_sessions") or []
                if len(sessions) > builder_session_count:
                    model_outcomes.record(job, "builder", resolve_builder_model(job), sessions[-1].get("model"),
                                          "build_checks_passed")
            # A Quick change builds its whole fast-tracked plan in one pass, so a passing pass completes every task.
            quick_tasks = (job.get("plan") or {}).get("tasks") or [] if job.get("type") == "quick-fix" else []
            if not verifying_only and quick_tasks and build_ok and test_ok:
                job["completed_task_indices"] = list(range(len(quick_tasks)))
            write_json(job_path, job)

        if job.get("unverified_task"):
            pause_unconfirmed(job_path, job, issue_number)
            return

        # Commit changes if any
        if build_ok and test_ok and (ai_modified or ai_untracked):
            if (ROOT / ".git").exists():
                try:
                    import test_cases as tc
                    for tc_path in tc.sync_job_cases(ROOT, job):
                        try:
                            rel_tc = tc_path.relative_to(ROOT).as_posix()
                            if rel_tc not in ai_modified and rel_tc not in ai_untracked:
                                ai_untracked.append(rel_tc)
                        except ValueError:
                            pass
                except Exception:
                    pass
            # Say it passed before committing: if the commit fails, the job shows "Tests passed, not committed" and Resume
            # commits it, rather than "debug failing tests" from the previous attempt.
            job["passed_uncommitted"] = {"files": sorted(set(ai_modified) | set(ai_untracked)), "at": now_iso()}
            if job.get("debug_history") and job["debug_history"][-1].get("result") == "pending":
                job["debug_history"][-1]["result"] = {"build_ok": True, "tests_ok": True, "notes": "Tests passed"}
            write_json(job_path, job)
        if build_ok and test_ok and (ai_modified or ai_untracked):
            print(f"      - Committing {len(ai_modified)} modified and {len(ai_untracked)} untracked files...")
            commit_msg = f"feat: {job['title']} (AI generated)"
            if job.get("type") == "bug-fix":
                commit_msg = f"fix: {job['title']} (AI generated)"
            
            prior_head = run_shell("git rev-parse HEAD", cwd=ROOT, check=False).stdout.strip() if (ROOT / ".git").exists() else ""
            commit_job_files(ai_modified + ai_untracked, commit_msg)
            if prior_head:
                rebind_verified_commit(job["job_id"], ROOT, expected_prior_head=prior_head)
            backup_push(job)
        elif ai_modified or ai_untracked:
            print(f"      - Build or tests did not pass; keeping {len(ai_modified)} modified and {len(ai_untracked)} untracked file(s) uncommitted for the next fix attempt.")
        if job.pop("passed_uncommitted", None) is not None:
            write_json(job_path, job)

        tasks = job.get("plan", {}).get("tasks", [])
        completed = job.get("completed_task_indices", [])
        has_remaining_feature_tasks = (
            job.get("type") == "feature-plan"
            and bool(tasks)
            and len(completed) < len(tasks)
        )

        if not verifying_only and has_remaining_feature_tasks and build_ok and test_ok:
            job["status"] = "executing" if job.get("is_yolo") else "review-needed"
            job["updated_at"] = now_iso()
            write_json(job_path, job)
            if job.get("is_yolo"):
                print(
                    f"\n\033[1;93m🚀 YOLO MODE: {len(completed)}/{len(tasks)} tasks complete; continuing automatically...\033[0m"
                )
                time.sleep(2)
                return execute_job(job_path, resume=True)

        if checks_in_output:
            carry_setup_problem(job, task_output)
        write_json(job_path, job)

        blocked = [b for b in job.get("_verification_blocked") or [] if isinstance(b, dict)]
        # Only looked at once the build and the main tests have passed, though a failed task marks the whole build as not ok.
        wrong_plan = bool(blocked) and all(b.get("kind") == "setup" for b in blocked)
        if blocked and not test_ok and (build_ok or wrong_plan):
            # Required checks could not run: an AI fix cannot help. Keep the finished work and say what is needed.
            job["verification_blocked"] = blocked
            job["test_status"] = "blocked"  # neither passed nor failed: the checks could not run
            job["status"] = "human-needed"
            job["completion_summary"] = ("Verification blocked — the plan names a check this project can't use." if wrong_plan
                                         else "Verification blocked — a required check could not run.")
            job["last_error"] = (("The plan names checks this project can't use: " + "; ".join(f"{b.get('name')}: {b.get('reason')}" for b in blocked[:3])
                                  + " Your implementation is saved. Then verify again.") if wrong_plan else
                                 "Required checks could not run: " + "; ".join(f"{b.get('name')} ({b.get('reason')})" for b in blocked[:3])
                                 + ". Your implementation is saved. Resolve this, then retry verification.")
            if job.get("debug_history") and job["debug_history"][-1].get("result") == "pending":
                job["debug_history"][-1]["result"] = {"build_ok": True, "tests_ok": None, "notes": job["completion_summary"]}
            job["worker_pid"] = None
            job["updated_at"] = now_iso()
            write_json(job_path, job)
            update_issue_status(issue_number, "status:human-needed", ["status:review-needed", "status:executing"])
            print(f"\n⏸️  {job['last_error']}")
            return
        if not build_ok or not test_ok:
            blocker = blocker_in_logs(job)
            if blocker and blocker["kind"] == "license":
                from orchestrator import machine_fit
                machine_fit.learn(machine_fit.LICENSE, False)  # the files are here and it was refused: the next job isn't sent here
            if blocker:  # the machine, not the code: normal jobs pause; YOLO tries one fix attempt first, unless only a person can clear it
                yolo_fix_attempts = int(job.get("yolo_blocker_fix_attempts") or 0)
                ran = (task_output or {}).get("_test_execution") or job.get("_test_execution") or {}
                if not build_ok and ran and not ran.get("empty_tests"):
                    blocker["detail"] += " The tests chosen for this work passed; the build still has to run."
                if blocker["kind"] not in blockers.ONLY_A_PERSON and not can_run_elsewhere(job, blocker) and (job.get("yolo") or job.get("is_yolo")) and yolo_fix_attempts < 1 and os.environ.get("AI_DEBUG_CHILD") != "1":
                    job["yolo_blocker_fix_attempts"] = yolo_fix_attempts + 1
                    job["debug_feedback"] = f"Blocker reached during build/tests: {blocker.get('title', 'Blocker')} — {blocker.get('detail', '')}".strip()
                    print(f"\n🤖 YOLO MODE: Blocker detected ({blocker.get('title', blocker.get('kind'))}); attempting an automated fix before pausing...")
                else:
                    pause_on_blocker(job_path, job, blocker, issue_number)
                    return
            step_up.failed(job, failed_task, str(job.get("actual_builder_used") or job.get("builder") or ""))
            # Set job status to debugging to trigger an automatic iteration (debug_job owns incrementing `iteration`)
            job["status"] = "debugging"
            job["debug_phase"] = "propose"
            job.setdefault("iteration", 0)
            if "max_iterations" not in job:
                job["max_iterations"] = 8
            
            if (ROOT / "quality-defaults.json").is_file():
                job["app_failure"] = sorted(
                    item["name"] for item in job.get("_extra_test_results") or []
                    if str(item.get("name", "")).startswith("app-") and item.get("status") in ("failed", "timeout")
                )
            # Record failure in history if this was a debug iteration
            if job.get("debug_history"):
                last = job["debug_history"][-1]
                if last.get("result") == "pending":
                    last["result"] = {
                        "build_ok": build_ok,
                        "tests_ok": test_ok,
                        "notes": "Validation failed during worker run"
                    }
                
            job["updated_at"] = now_iso()
            write_json(job_path, job)

            if os.environ.get("AI_DEBUG_CHILD") == "1":
                print("\n⚠️ The tests still fail after this fix attempt. The job stays open on its branch and nothing is lost. "
                      "It does not retry by itself: press Fix issues (or open the job and describe what you saw) to try again.")
                return

            failure_sig = str(job.get("last_error") or "")
            if not failure_sig:
                for log_name in ("test.log", "build.log"):
                    lp = OUTPUT_DIR / str(job.get("job_id") or "") / log_name
                    if lp.exists():
                        failure_sig = "\n".join(lp.read_text(encoding="utf-8", errors="replace").splitlines()[-8:])
                        break
            stagnation = task_growth.check_stagnation(
                job, failure_signature=failure_sig, build_ok=build_ok, test_ok=test_ok
            )
            if stagnation:
                question = (
                    f"Verification appears stagnant ({'; '.join(stagnation['reasons'])}). "
                    "Should the builder continue, change approach (state how), or stop for a person?"
                )
                decision = supervise_event(job, "debug_stagnation", stagnation["reasons"], question)
                if decision and not decision.get("decide"):
                    why = str(decision.get("why") or decision.get("answer") or "; ".join(stagnation["reasons"])).strip()
                    mark_human_needed(job_path, job, f"Stopped after stagnant retries: {why}")
                    update_issue_status(issue_number, "status:human-needed", ["status:executing"])
                    return
                if decision.get("answer"):
                    job["debug_feedback"] = f"Senior Architect guidance (change approach): {decision['answer']}"
                    write_json(job_path, job)

            # Trigger debug_job.py automatically
            print("\n⚠️ Tests failed. Triggering automated debug iteration...")
            from debug_job import run_debug_iteration
            run_debug_iteration(job_path)
            if job.get("app_failure") and (ROOT / "quality-defaults.json").is_file():
                from orchestrator.app_quality import retry_changed
                if retry_changed(job, read_json(job_path)):
                    print("Fewer app checks failed. Trying one final automatic fix.")
                    run_debug_iteration(job_path)
            if stronger := step_up.one_more_try(read_json(job_path)):
                print(f"\n🪜 The fix didn't pass either. {stronger} takes over and builds it.", flush=True)
                run_debug_iteration(job_path)

            return

        # SUCCESS POINT
        job.pop("last_error", None)
        step_up.passed(job)
        job.pop("verification_blocked", None)  # the checks that could not run now have  # built and tested: an error from an earlier attempt no longer describes this job
        if is_debug and not gating_only:
            prop = job.get("debug_proposal", {})
            message = f"debug(iter {job['iteration']}): {prop.get('action', 'update')}"
            prior_head = run_shell("git rev-parse HEAD", cwd=ROOT, check=False).stdout.strip() if (ROOT / ".git").exists() else ""
            run_shell(f"git commit --allow-empty -m {shlex.quote(message)}", cwd=ROOT, check=False)
            if prior_head:
                rebind_verified_commit(job["job_id"], ROOT, expected_prior_head=prior_head)
        # Recovery backups can already exist. Gate delivery, pull requests and review, including in YOLO.
        if hold_for_quality(job_path, job, base_branch, issue_number):
            return
        likely_files = job.get("plan", {}).get("likely_files", [])
        is_ios = any(f.endswith(".swift") or f.endswith(".storyboard") or f.endswith(".plist") for f in likely_files)

        is_yolo = job.get("yolo", False)
        tasks = job.get("plan", {}).get("tasks", [])
        completed = job.get("completed_task_indices", [])
        all_tasks_done = len(completed) >= len(tasks)

        distributed_status = "Not Triggered"
        # iOS delivers only for jobs that touched iOS files; Android and web projects deliver every verified job.
        delivers_here = is_ios or getattr(PROJECT_CONFIG, "delivery_platform", "ios") in ("android", "web", "file")
        if PROJECT_CONFIG.firebase_distribution and delivers_here and (not is_yolo or all_tasks_done):
            print("\n🚀 Automated build delivery triggered after verification...")
            try:
                res = subprocess.run([sys.executable, str(SCRIPTS_DIR / "deliver_build.py"), str(job_path)], cwd=str(ROOT))
                if res.returncode == 0:
                    formatted_time = now_iso().replace("T", " ")[:19]
                    platform = getattr(PROJECT_CONFIG, "delivery_platform", "ios")
                    if platform in ("android", "web", "file"):
                        distributed_status = f"SUCCESS via Firebase ({platform}) at {formatted_time}"
                    else:
                        method = PROJECT_CONFIG.delivery_method or "ad-hoc"
                        distributed_status = f"SUCCESS via Firebase App Distribution ({method}) at {formatted_time}"
                else:
                    distributed_status = f"FAILED (exit code {res.returncode})"
            except Exception as e:
                print(f"\n⚠️ Build automated delivery failed: {e}")
                distributed_status = f"FAILED ({e})"
        else:
            if not PROJECT_CONFIG.firebase_distribution:
                distributed_status = "Skipped (Firebase distribution disabled)"
            elif not is_ios:
                distributed_status = "Skipped (Non-iOS task)"
            else:
                distributed_status = "Skipped (YOLO mode - awaiting final task)"

        print_phase("pull_request")
        status_bar.render()
        print(f"[4/5] Implementation successful. Opening/updating Pull Request...")
        emit_progress("progress", fraction=0.1, label="Pushing the branch")
        base = job.get("base_branch") or PROJECT_CONFIG.base_branch
        if job.get("branch") == base:
            # The job worked on the base branch itself ("Use the current branch"): there's no branch to review or merge,
            # and pushing would publish unreviewed work on the base branch.
            print(f"      - The changes are committed on {base} on this computer. Nothing was pushed: push {base} when you're ready.")
            pr_number, pr_url = None, None
        elif PROJECT_CONFIG.uses_github:
            pr_number, pr_url = open_or_update_pr(job_path, publish_result=job)
        else:
            print("      - Plain git (no GitHub): pushing the branch for review instead of opening a pull request.")
            pr_number, pr_url = None, None
            job["merge_request_url"] = push_branch_for_review(job)
        emit_progress("progress", fraction=0.9, label="Updating linked apps")
        if pr_url:
            try:
                from orchestrator.integrations_sync import notify_job_event
                notify_job_event(job, "pr_opened", CONFIG_DIR / "settings.json", job_path, pr_url=pr_url, pr_number=pr_number)
            except Exception as exc:  # linked-app updates are best effort
                print(f"      - Note: couldn't update linked apps: {exc}")

        if is_debug:
            # Update history with success
            history = job.get("debug_history")
            if history:
                history[-1]["result"] = {
                    "build_ok": True,
                    "tests_ok": True,
                    "notes": "Implementation succeeded and PR updated"
                }
            job["debug_phase"] = "propose" # Ready for next iteration or verification

            run_shell(f"git push origin {branch}", cwd=ROOT, check=False)

        job["pr_number"] = pr_number
        job["pr_url"] = pr_url
        if not is_debug:
            job["status"] = "review-needed"
        try:
            from orchestrator import experience_loop
            head_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=str(ROOT), text=True).strip()
        except Exception:
            head_sha = ""
        try:
            from orchestrator import experience_loop
            experience_loop.record_first_experience(job, commit_sha=head_sha, now_iso=now_iso())
            experience_loop.record_version_commit(job, ROOT, head_sha)
            print("[experience] " + json.dumps({
                "version": job.get("iteration_version", "0.1"),
                "stage": f"Preview ready (v{job.get('iteration_version', '0.1')})",
            }), flush=True)
        except Exception:
            pass

        if build_ok and test_ok:
            from orchestrator import already_failing, test_commands
            job["test_status"] = "passed"
            job["already_failing_tests"] = already_failing.recorded(OUTPUT_DIR / str(job.get("job_id") or ""))
            job["verification_setup"] = test_commands.setup_fingerprint(PROJECT_CONFIG)  # what completion compares
        job["updated_at"] = now_iso()
        write_json(job_path, job)

        if not is_debug:
            update_issue_status(
                issue_number,
                "status:review-needed",
                ["status:executing"]
            )
            
            # Post success comment
            success_msg = f"✅ **Implementation Complete**\n\n- **PR**: #{pr_number}\n- **Status**: Ready for review/merge."
            gh_comment(issue_number, success_msg)

        if packages := first_packages.question(ROOT, job):
            mark_human_needed(job_path, job, packages)
            update_issue_status(issue_number, "status:human-needed", ["status:review-needed", "status:executing"])
            return

        if not verifying_only and not committing_only:
            if expansion := _diff_scope_expansion(job):
                said = "; ".join(expansion["reasons"])
                question = (
                    f"Changes expanded beyond the planned files ({said}). "
                    "Return decide=true only if this scope expansion is necessary and aligned with the original objective."
                )
                decision = supervise_event(job, "scope_expansion", expansion["reasons"], question)
                # No architect to ask isn't a no: the review that follows still reads every change.
                if decision and decision.get("decide") is not True:
                    why = str(decision.get("why") or decision.get("answer") or said).strip()
                    print(f"\n⏸️  {SCOPE_PAUSE}: {why}", flush=True)
                    mark_human_needed(job_path, job, f"{SCOPE_PAUSE}: {why}")
                    update_issue_status(issue_number, "status:human-needed", ["status:executing"])
                    return

        print_phase("review")
        status_bar.render()
        # Capture before review so the completion check can verify configured screens.
        run_shell(f'{shlex.quote(sys.executable)} {shlex.quote(str(SCRIPTS_DIR / "ux_review_run.py"))} job {shlex.quote(str(job_path))}',
                  cwd=ROOT, check=False, capture=False)
        brief_file = OUTPUT_DIR / job["job_id"] / "brief.md"
        if pr_number:
            print(f"\n[5/5] Triggering local AI review for PR #{pr_number}...")
            review_target = str(pr_number)
        else:  # no pull request (plain git, or GitHub couldn't open one): review the branch's own diff
            print(f"\n[5/5] Triggering local AI review for branch {branch}...")
            review_target = f"--branch {shlex.quote(branch)} --base {shlex.quote(base_branch)}"
        from orchestrator import review_recovery
        job = read_json(job_path)  # with the screenshot check just made
        if (job.get("review_outcome") or {}).get("before_visual") and review_recovery.finish_visual(job, ROOT, run_shell("git rev-parse HEAD", cwd=ROOT, check=False).stdout.strip()):
            print("      - The code review already passed for this commit, and the screenshots are now checked too.", flush=True)
            write_json(job_path, job)
        else:
            run_review(job, job_path, review_target, brief_file)

        job = read_json(job_path)
        review_outcome = job.get("review_outcome") if isinstance(job.get("review_outcome"), dict) else {}
        for _review_pass in range(2):
            if review_outcome.get("architectural"):
                replan_attempts = int(job.get("architectural_replan_attempts") or 0)
                if job.get("yolo") and replan_attempts < 1:
                    job["architectural_findings"] = list(review_outcome["architectural"])
                    job["architectural_replan_attempts"] = replan_attempts + 1
                    job["updated_at"] = now_iso()
                    write_json(job_path, job)
                    print("🤖 YOLO MODE: auto-replanning to address architectural review findings...", flush=True)
                    from orchestrator.scripts import job_actions
                    if job_actions.replan_from_review(job_path) == 0:
                        job_actions._maybe_auto_schedule_yolo(job_path)
                        return
                    job = read_json(job_path)
                # The approach is wrong, not just this code (oversight slice 4): another fix of the same code won't help, so it goes
                # back to planning with the reviewer's findings, and the person decides.
                job["architectural_findings"] = list(review_outcome["architectural"])
                try:  # an approach the review rejected: the planner should not choose it again
                    from orchestrator import experience_loop
                    experience_loop.record_failure_lesson(ROOT, job, kind="approach_rejected", reason=str(review_outcome["architectural"][0]),
                                                          now_iso=now_iso())
                except Exception:
                    pass
                job["status"] = "human-needed"
                job["last_error"] = ("The review found the approach itself is wrong, so it wasn't patched: "
                                     + "; ".join(review_outcome["architectural"][:3]) + ". Re-plan it with these findings.")
                job["worker_pid"] = None
                job["updated_at"] = now_iso()
                write_json(job_path, job)
                update_issue_status(issue_number, "status:human-needed", ["status:review-needed", "status:executing"])
                send_notifications(job, "Job Paused: the approach needs re-planning",
                                   f"The review found the approach itself is wrong for {job_label}.\nTitle: {job['title']}")
                return
            unsupported_verdict = bool(
                review_outcome.get("needs_changes")
                and not (review_outcome.get("has_blockers") or review_outcome.get("unmet_criteria") or review_outcome.get("architectural"))
            )
            if limit := review_recovery.screenshots_wait(job):  # nothing to fix: it resumes when one of those models is back
                pause_on_blocker(job_path, job, limit, issue_number)
                return
            if review_outcome.get("unreadable_review") or review_outcome.get("missing_evidence") or unsupported_verdict:
                from common import can_attempt_correction, start_correction_attempt
                can_retry_ver, _why_v = can_attempt_correction(job, kind="verification")
                if can_retry_ver and not review_outcome.get("capture_needed"):
                    job["review_retry_attempts"] = int(job.get("review_retry_attempts") or 0) + 1
                    ov_list = [r for r in (job.get("outcome_verification") or []) if isinstance(r, dict)]
                    start_correction_attempt(
                        job,
                        kind="verification",
                        unmet_ids=[str(r.get("id")) for r in ov_list if r.get("status") != "met"],
                        verified_ids=[str(r.get("id")) for r in ov_list if r.get("status") == "met"],
                    )
                    write_json(job_path, job)
                    why_retry = (
                        "missing acceptance criteria evidence" if review_outcome.get("missing_evidence")
                        else "lacked material blocking evidence" if unsupported_verdict
                        else "verdict was unreadable"
                    )
                    print(f"\n⚠️  Reviewer {why_retry}. Retrying verification without changing code...", flush=True)
                    run_review(job, job_path, review_target, brief_file)
                    job = read_json(job_path)
                    review_outcome = job.get("review_outcome") if isinstance(job.get("review_outcome"), dict) else {}
                    continue
                if unsupported_verdict:
                    break
                job["status"] = "human-needed"
                job["verification_state"] = "unverified"
                job["completion_summary"] = "Verification incomplete — evidence still needed."
                job["last_error"] = (
                    review_outcome.get("verification_reason") or "Verification incomplete: acceptance criteria lack evidence; retry verification without changing code."
                    if review_outcome.get("missing_evidence")
                    else "Review unavailable: the AI review could not be read; retry review without changing code."
                )
                job["worker_pid"] = None
                job["updated_at"] = now_iso()
                write_json(job_path, job)
                update_issue_status(issue_number, "status:human-needed", ["status:review-needed", "status:executing"])
                print(f"\n⏸️  {job['last_error']}", flush=True)
                emit_progress(
                    "fail",
                    stage="review",
                    blocked=True,
                    reason="verification incomplete" if review_outcome.get("missing_evidence") else "review unreadable",
                )
                send_notifications(job, "Job Paused: verification incomplete",
                                   f"Verification for {job_label} could not be completed.\nTitle: {job['title']}")
                return
            break
        if isinstance((job.get("correction_budget") or {}).get("active_attempt"), dict) and not review_outcome.get("unreadable_review") and not review_outcome.get("missing_evidence"):
            from common import record_correction_iteration
            ov_list = [r for r in (job.get("outcome_verification") or []) if isinstance(r, dict)]
            stable_blockers = list(review_outcome.get("blocker_ids") or [str(x) for x in (review_outcome.get("unmet_criteria") or [])])
            record_correction_iteration(
                job,
                kind=str((job["correction_budget"]["active_attempt"] or {}).get("kind") or "implementation"),
                unmet_ids=[str(r.get("id")) for r in ov_list if r.get("status") != "met"],
                blocking_ids=stable_blockers,
                verified_ids=[str(r.get("id")) for r in ov_list if r.get("status") == "met"],
            )
            write_json(job_path, job)
        if review_outcome.get("needs_changes"):
            from common import can_attempt_correction, start_correction_attempt
            ov_list = [r for r in (job.get("outcome_verification") or []) if isinstance(r, dict)]
            unmet_ids = [str(r.get("id")) for r in ov_list if r.get("status") != "met"]
            verified_ids = [str(r.get("id")) for r in ov_list if r.get("status") == "met"]
            blocking_ids = list(review_outcome.get("blocker_ids") or [str(x) for x in (review_outcome.get("unmet_criteria") or [])])
            has_material_blocker = bool(
                review_outcome.get("has_blockers") or review_outcome.get("unmet_criteria") or review_outcome.get("architectural")
            )
            if not has_material_blocker:
                # Unsupported verdict or optional-only notes must not trigger implementation changes.
                job["status"] = "human-needed"
                job["verification_state"] = "unverified"
                job["completion_summary"] = "Verification incomplete — evidence still needed."
                job["last_error"] = "Review lacked material blocking evidence; retry verification without changing code."
                job["worker_pid"] = None
                job["updated_at"] = now_iso()
                write_json(job_path, job)
                update_issue_status(issue_number, "status:human-needed", ["status:review-needed", "status:executing"])
                return
            from orchestrator import rabbit_hole as _rabbit_hole
            scope_runaway = _rabbit_hole.check_workspace_scope_runaway(ROOT, job)
            if scope_runaway.get("detected"):
                change_approach(
                    job_path, job, issue_number, kind=scope_runaway.get("kind") or "scope_runaway",
                    reason=scope_runaway["reason"], files=scope_runaway.get("unplanned_files"),
                    instructions=f"{scope_runaway['trim_prompt']}\n\nReviewer feedback:\n{review_outcome.get('feedback') or ''}".strip(),
                    unmet_ids=unmet_ids, blocking_ids=blocking_ids, verified_ids=verified_ids,
                )
                return
            can_fix, fix_reason = can_attempt_correction(job, kind="implementation")
            if can_fix:
                job["review_fix_attempts"] = int(job.get("review_fix_attempts") or 0) + 1
                start_correction_attempt(
                    job, kind="implementation", unmet_ids=unmet_ids, blocking_ids=blocking_ids, verified_ids=verified_ids,
                )
                write_json(job_path, job)
                feedback = review_outcome.get("feedback") or "Address the blockers and unmet acceptance criteria in review.md."
                print(f"\n⚠️  Reviewer flagged blockers or unmet acceptance criteria ({fix_reason}). Triggering automated gap-closure fix...")
                trigger_followup_iteration(job_path, job, feedback, from_orchestrator=True)  # the reviewer's words, not the person's
                return
            can_pivot, _pivot_why = can_attempt_correction(job, kind="strategy_pivot")
            if can_pivot and review_outcome.get("feedback"):
                start_correction_attempt(
                    job, kind="strategy_pivot", unmet_ids=unmet_ids, blocking_ids=blocking_ids, verified_ids=verified_ids,
                )
                write_json(job_path, job)
                trigger_followup_iteration(
                    job_path, job,
                    "Previous patch stalled. Use a materially different approach within the same approved scope: "
                    + str(review_outcome["feedback"]),
                    from_orchestrator=True,
                )
                return
            job["status"] = "human-needed"
            job["completion_status"] = "unable_to_complete"
            job["completion_summary"] = "Unable to complete — material unresolved blockers."
            job["last_error"] = f"Unable to complete — material unresolved blockers ({fix_reason})."
            job["worker_pid"] = None
            job["updated_at"] = now_iso()
            try:
                from orchestrator import experience_loop
                experience_loop.record_failure_lesson(
                    ROOT, job, kind="correction_exhausted",
                    reason=str(review_outcome.get("feedback") or fix_reason)[:200],
                    now_iso=now_iso(),
                )
            except Exception:
                pass
            write_json(job_path, job)
            update_issue_status(issue_number, "status:human-needed", ["status:review-needed", "status:executing"])
            send_notifications(
                job,
                "Job Paused: Review Requested Changes",
                f"Review still found blockers or unmet criteria for {job_label}.\nTitle: {job['title']}",
            )
            return

        from orchestrator import acceptance, job_lineage
        cur_head = None
        try:
            head_res = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"], capture_output=True, text=True, timeout=5)
            if getattr(head_res, "returncode", 1) == 0:
                cur_head = str(getattr(head_res, "stdout", "") or "").strip() or None
        except Exception:
            cur_head = None
        finder = job_lineage.finder(getattr(PROJECT_CONFIG, "runtime_dir", None) or job_path.parent.parent)
        evidence_gaps = acceptance.missing_completion_evidence(job, root=ROOT, head=cur_head, config=PROJECT_CONFIG, find=finder)
        if (acceptance.outdated_setup(evidence_gaps)
                and int(job.get("verification_auto_retries") or 0) < acceptance.AUTO_VERIFICATION_RETRIES):
            # The checks changed since this job was verified: run them again by themselves before asking anyone. The
            # finished work is kept; only the build and checks run.
            from orchestrator import test_commands
            job["verification_auto_retries"] = int(job.get("verification_auto_retries") or 0) + 1
            print("      - The project's checks changed since this job was verified. Running them again before asking you...")
            summary_path = OUTPUT_DIR / job["job_id"] / "summary.md"
            summary_path.parent.mkdir(parents=True, exist_ok=True)
            again_build, again_tests = run_build_and_tests(job, summary_path)
            if again_build and again_tests:
                job["test_status"] = "passed"
                job["verification_setup"] = test_commands.setup_fingerprint(PROJECT_CONFIG)
                job.pop("verification_auto_retries", None)
            else:
                job["test_status"] = "failed"
            evidence_gaps = acceptance.missing_completion_evidence(job, root=ROOT, head=cur_head, config=PROJECT_CONFIG, find=finder)
        if evidence_gaps:
            job["status"] = "human-needed"
            job["completion_summary"] = "Verification incomplete — evidence still needed."
            job["last_error"] = "Cannot complete until all mandatory requirements are verified: " + "; ".join(evidence_gaps[:3])
            job["worker_pid"] = None
            job["updated_at"] = now_iso()
            write_json(job_path, job)
            update_issue_status(issue_number, "status:human-needed", ["status:review-needed", "status:executing"])
            return

        ro_final = job.get("review_outcome") if isinstance(job.get("review_outcome"), dict) else {}
        has_optional_notes = bool(ro_final.get("non_blocking_findings") or ro_final.get("optional_improvements"))
        job["completion_summary"] = (
            "Complete with optional improvements."
            if has_optional_notes
            else "Complete — all mandatory outcomes verified."
        )
        try:  # lessons this job recorded on the way are now known to have been recovered from
            from orchestrator import experience_loop
            experience_loop.confirm_recovery(ROOT, job, now_iso=now_iso())
            experience_loop.record_solution(ROOT, job, now_iso=now_iso())
        except Exception as exc:  # the finished job stands without it
            print(f"  What this job learned wasn't kept: {type(exc).__name__}: {exc}", flush=True)
        write_json(job_path, job)
        update_product_requirements(job_path)
        print_status_report(job, True, True, pr_number=pr_number, pr_url=pr_url, distributed_status=distributed_status)
        
        # Determine if we should distribute
        is_yolo = refresh_yolo(job, job_path)
        tasks = job.get("plan", {}).get("tasks", [])
        completed = job.get("completed_task_indices", [])
        all_tasks_done = len(completed) >= len(tasks)

        # Send completion notification
        job_summary = job.get("plan", {}).get("summary")
        # What this means for the outcome (job_parts.milestone): a part or a job's own Part 1 built isn't the job done
        try:
            from orchestrator import job_lineage, job_parts
            reached = job_parts.milestone(job, job_lineage.finder(PROJECT_CONFIG.runtime_dir))
        except Exception:
            reached = {"title": "Ready for review", "body": f"{job['title']} is built and its tests pass: review it."}
        send_notifications(
            job,
            reached["title"],
            reached["body"] + "\n" + (f"PR: #{pr_number}" if pr_number else f"Branch: {branch}") + f"\nTitle: {job['title']}",
            summary=job_summary
        )
        try:
            from orchestrator import analytics
            all_jobs_count = len(list(job_path.parent.glob("*.json")))
            duration_s = time.time() - start_epoch if "start_epoch" in locals() else None
            analytics.track_job_run(
                job_id=job.get("job_id", ""),
                job_type=job.get("type", "feature-plan"),
                status="succeeded",
                duration_s=duration_s,
                planner_model=job.get("planner"),
                builder_model=job.get("builder"),
                reviewer_model=job.get("reviewer"),
                job_seq=max(1, all_jobs_count),
                runtime_root=job_path.parent.parent,
            )
        except Exception:
            pass

        # YOLO MODE: Automatically continue to next task
        if not verifying_only and job.get("is_yolo", False):
            tasks = job.get("plan", {}).get("tasks", [])
            completed = job.get("completed_task_indices", [])
            if len(completed) < len(tasks):
                print("\n\033[1;93m🚀 YOLO MODE: Proceeding to next task automatically...\033[0m")
                time.sleep(2)
                # Re-run execute_job (recursive continuation)
                return execute_job(job_path, resume=True)
            else:
                print("\n\033[1;92m🏁 YOLO MODE: All tasks completed successfully!\033[0m")

        # Interactive Follow-up / Bug / Missing Functionality prompt
        if interactive() and not job.get("headless", False) and not job.get("is_yolo", False):
            job_type = job.get("type", "")
            is_feature = job_type in ["feature-plan", "feature", "feature-design"]

            print("\n" + "─" * 60)
            if is_feature:
                print("\033[1;97m💬 New Feature Verification (Optional):\033[0m")
                print("\033[90mIf you tested this feature and noticed any bug, missing functionality, or UI adjustments\n(e.g., 'Button added but tap handler doesn\\'t submit' or 'Add empty state message'),\nenter it below to immediately trigger an automated iteration with your latest runtime logs attached.\nPress Enter to finish and exit.\033[0m\n")
                prompt_label = "\033[1;96mBug / Missing Functionality (or Enter to finish):\033[0m "
            else:
                print("\033[1;97m💬 Follow-up / Bug Still Happening? (Optional):\033[0m")
                print("\033[90mIf you tested this build and noticed remaining issues or have follow-up feedback\n(e.g., 'Risk tab is visible now but not populated'), enter it below to immediately\ntrigger an automated fix iteration with your latest runtime logs automatically attached.\nPress Enter to finish and exit.\033[0m\n")
                prompt_label = "\033[1;96mFollow-up / Feedback (or Enter to finish):\033[0m "

            try:
                followup_ans = input(prompt_label).strip()
            except (EOFError, KeyboardInterrupt):
                followup_ans = ""
                print("")

            if followup_ans:
                trigger_followup_iteration(job_path, job, followup_ans)
                return

    except OwnershipTransferredError as e:
        print(f"\n⏹️  {e} Stopping without modifying the job or repository.", flush=True)
        run_events.emit("ownership_lost", job_id=job.get("job_id"), run_id=controller_lease.HELD.get("run_id"), reason=str(e))
        return

    except BuilderClarificationNeeded as e:
        print("\n" + "!"*60)
        print(f"⏸️  EXECUTION PAUSED: {e}")
        print("!"*60 + "\n")

        mark_human_needed(job_path, job, e.question)
        print_clarification_report(job)
        update_issue_status(issue_number, "status:human-needed", ["status:executing"])
        
        # Post pause comment
        pause_msg = f"⏸️ **Execution Paused**\n\nThe Builder requires human clarification to proceed:\n> {e.question}"
        gh_comment(issue_number, pause_msg)
        
        job_summary = job.get("plan", {}).get("summary")
        send_notifications(
            job,
            "Job Paused: Clarification Needed",
            f"Builder needs clarification for {job_label}.\nQuestion: {e.question}\nTitle: {job['title']}",
            summary=job_summary
        )
        return

    except Exception as e:
        waiting = waiting_for_ai(e)
        if waiting:
            print(f"\n⏸️  Waiting for an AI: {e}\n", flush=True)
        else:
            print(f"\n" + "!"*60)
            print(f"❌ CRITICAL ERROR during execution: {e}")
            print("!"*60 + "\n")

        # Every model stopped in a rabbit hole: the work isn't progressing, which is not a provider problem. Try a
        # materially different approach once; after that stop incomplete.
        from orchestrator import rabbit_hole as _rabbit_hole
        stagnation = None if blockers.detect(f"{e}\n{getattr(e, 'stderr', '') or ''}") else _rabbit_hole.stagnation_from_error(str(e))
        if stagnation:
            if change_approach(
                job_path, job, issue_number, kind="stagnation", reason=stagnation["reason"], attempted=stagnation["attempted"],
                instructions="The previous attempt kept repeating the same steps without anything changing.",
            ):
                return
            send_notifications(job, "Job Paused: not making progress", f"{job['last_error']}\nTitle: {job['title']}")
            return

        # Mark as human-needed so it's obvious in the console
        job["status"] = "human-needed"
        job["updated_at"] = now_iso()
        job["last_error"] = str(e)
        if blocker := blockers.detect(f"{e}\n{getattr(e, 'stderr', '') or ''}"):
            blockers.record(job, blocker)
            from common import record_correction_iteration
            record_correction_iteration(job, kind="implementation", resource_interrupted=True)
        job["worker_pid"] = None
        write_json(job_path, job)

        # Update GitHub too
        try:
            update_issue_status(issue_number, "status:human-needed", ["status:executing"])
            
            # Post error comment
            err_msg = (f"⏸️ **Waiting for an AI**\n\n{waiting['detail']} The work done so far is saved." if waiting else
                       f"❌ **Execution Failed**\n\nA critical error occurred during implementation:\n```\n{e}\n```")
            if not waiting or comeback_news(job.get("blocker")):
                gh_comment(issue_number, err_msg)
        except:
            pass

        # Send failure notification
        job_summary = job.get("plan", {}).get("summary")
        if waiting and comeback_news(job.get("blocker")):
            send_notifications(job, "Job Paused: waiting for an AI", f"{waiting['detail']}\nTitle: {job['title']}", summary=job_summary)
        elif not waiting:
            send_notifications(job, "Job Complete: FAILED",
                               f"Critical error during execution for {job_label}.\nError: {e}\nTitle: {job['title']}", summary=job_summary)
        try:
            from orchestrator import analytics
            all_jobs_count = len(list(job_path.parent.glob("*.json")))
            duration_s = time.time() - start_epoch if "start_epoch" in locals() else None
            analytics.track_job_run(
                job_id=job.get("job_id", ""),
                job_type=job.get("type", "feature-plan"),
                status="failed",
                duration_s=duration_s,
                failure_reason=str(e)[:200],
                planner_model=job.get("planner"),
                builder_model=job.get("builder"),
                reviewer_model=job.get("reviewer"),
                job_seq=max(1, all_jobs_count),
                runtime_root=job_path.parent.parent,
            )
        except Exception:
            pass

        # Re-raise so the user still gets the full traceback for debugging
        raise



def update_product_requirements(job_path: Path) -> None:
    """After a job finishes: see whether what it taught us changes the product requirements document, and keep it true.

    The document is the person's, so this edits only when something clearly changed, keeps their words, records a version they
    can restore, and tells them (see orchestrator/prd.py). It never stops a job: any failure is a printed note."""
    try:
        from orchestrator import prd
        from llm import run_llm
        from model_router import ModelRole
        from common import ORCHESTRATOR_RUNTIME_DIR
        job = read_json(job_path)
        doc = prd.Prd(ROOT, ORCHESTRATOR_RUNTIME_DIR)
        if not prd.should_check(job):
            return
        print("      - Checking whether the product requirements need updating...", flush=True)

        def ask(prompt: str) -> str:
            # An empty scratch folder, not the project: this is a question, and an agentic model must not be able to write the
            # document itself (that would skip the history) or touch anything else.
            with tempfile.TemporaryDirectory(prefix="orchestrator-model-") as scratch:
                reply, _model, _sid = run_llm(job.get("reviewer") or job.get("planner"), prompt, cwd=Path(scratch), timeout=300,
                                              allowed_models=job.get("allowed_models"), role=ModelRole.PLANNER)
            return reply

        result = prd.run_update(doc, job, ask)
        if result["status"] in {"updated", "nochange", "rejected", "error"}:
            fresh = read_json(job_path)  # the job may have changed while the model thought
            fresh["prd_checked"] = True
            write_json(job_path, fresh)
        note = {"updated": f"Updated the product requirements: {result.get('summary', '')}", "nochange": "No change needed.",
                "rejected": result.get("error", ""), "error": f"Couldn't check ({result.get('error', '')})."}.get(result["status"], "")
        if note:
            print(f"      - {note}")
    except Exception as exc:  # never let a convenience stop a finished job
        print(f"      - Note: couldn't check the product requirements: {exc}")


from orchestrator.wip_backup import SHARED_BRANCHES as PROTECTED_BRANCHES  # noqa: E402


def backup_push(job: dict) -> bool:
    """Pushes the job's branch to origin after work is committed, so a computer that dies mid-job loses at most the task in
    progress. Only the job's own branch, never the base branch; best effort (no remote, offline, or rejected: it's tried again
    after the next task, and the PR step pushes anyway)."""
    branch = str(job.get("branch") or "").strip()
    base = str(job.get("base_branch") or PROJECT_CONFIG.base_branch or "main").strip()
    if (not branch or branch.startswith("-") or branch in (base, "HEAD") or branch in PROTECTED_BRANCHES
            or normalize_branch_mode(job.get("branch_mode")) == "manual"):
        return False
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}
    try:
        if getattr(subprocess.run(["git", "remote", "get-url", "origin"], cwd=str(ROOT), capture_output=True, timeout=10), "returncode", 1) != 0:
            return False
        res = subprocess.run(["git", "push", "-u", "origin", "--", branch], cwd=str(ROOT), capture_output=True, text=True, timeout=120, env=env)
    except Exception as exc:  # a backup must never stop the job
        job["backup_error"] = str(exc)[:300]
        return False
    if getattr(res, "returncode", 1) != 0:
        job["backup_error"] = re.sub(r"(https?://)[^/@\s]+@", r"\1", str(getattr(res, "stderr", "") or getattr(res, "stdout", "") or "").strip())[-300:]
        print(f"      - Couldn't back up {branch} to origin yet ({job['backup_error'].splitlines()[-1] if job['backup_error'] else 'push failed'}).")
        return False
    job.pop("backup_error", None)
    job["backed_up_at"] = now_iso()
    print(f"      - Backed up {branch} to origin.")
    return True


def prepare_worktree_branch(job: dict, branch: str, base_branch: str) -> Tuple[str, str]:
    """The job's branch in its own worktree. The base branch is checked out in the project folder, and git won't check a
    branch out twice, so a new branch starts from origin's base (or the local one) without checking the base out here."""
    print(f"\n[1/5] Preparing git branch in this job's own checkout: {branch}...")
    if PROJECT_CONFIG.git_remote:
        subprocess.run(["git", "fetch", "origin"], cwd=str(ROOT), capture_output=True, check=False)
    exists = subprocess.run(["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], cwd=str(ROOT), capture_output=True).returncode == 0
    if exists:
        res = subprocess.run(["git", "checkout", "-f", branch], cwd=str(ROOT), capture_output=True, text=True)
        if res.returncode != 0:
            raise RuntimeError(f"Could not check out '{branch}' in this job's own checkout: {(res.stderr or res.stdout).strip()}\n\n"
                               "How to fix:\n- If the project folder has this branch checked out, switch the project folder to another branch, then Resume.")
        subprocess.run(["git", "pull", "--ff-only", "origin", branch], cwd=str(ROOT), capture_output=True, check=False)
    else:
        remote_base = subprocess.run(["git", "rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{base_branch}"], cwd=str(ROOT), capture_output=True).returncode == 0
        run(["git", "checkout", "-f", "-b", branch, f"origin/{base_branch}" if remote_base else base_branch], cwd=ROOT)
        print(f"      - Created {branch} from {'origin/' if remote_base else ''}{base_branch}.")
    job["branch"] = branch
    return branch, base_branch


def commit_pending_branch(job: dict) -> Tuple[str, str]:
    """The branch to commit finished work on without checking anything out: the one this checkout is on, which must be the
    job's own branch (else the work isn't where the job thinks, and nothing is touched)."""
    base_branch = job.get("base_branch") or os.environ.get("BASE_BRANCH", PROJECT_CONFIG.base_branch)
    current = current_git_branch()
    expected = str(job.get("branch") or "").strip()
    if expected and current != expected:
        raise RuntimeError(f"The finished work waits to be committed on '{expected}', but this project is on '{current}'. "
                           f"Switch back to '{expected}' (your uncommitted changes go with you), then press Commit the work.")
    print(f"\n[1/5] Committing finished work on {current} (no checkout, so the uncommitted work stays).")
    return current or expected, base_branch


def can_batch_cohesive_tasks(tasks: list[dict], completed: list[int]) -> list[int]:
    """Return contiguous uncompleted task indices (2-3 tasks) that can be executed in one combined builder call.

    Tasks are batched only when:
    - There are 2 to 3 remaining contiguous tasks,
    - Every task in the batch has small/low complexity and non-empty `likely_files`,
    - Every adjacent task shares at least one overlapping `likely_files` target (so disjoint tasks like code + docs
      still get separate per-task commits for independent revert), and
    - Total unique `likely_files` across the batch is at most 4.
    """
    if not isinstance(tasks, list) or len(tasks) < 2:
        return []
    done = set(completed or [])
    remaining = [i for i in range(len(tasks)) if i not in done]
    if not (2 <= len(remaining) <= 3):
        return []
    if remaining != list(range(remaining[0], remaining[0] + len(remaining))):
        return []
    all_files: set[str] = set()
    prev_files: set[str] = set()
    for pos, idx in enumerate(remaining):
        t = tasks[idx]
        if not isinstance(t, dict):
            return []
        comp = str(t.get("complexity") or "").strip().lower()
        if comp not in ("small", "low", "trivial"):
            return []
        t_files = {str(f).strip() for f in (t.get("likely_files") or []) if str(f).strip()}
        if not t_files:
            return []
        if pos > 0 and not (prev_files & t_files):
            return []
        prev_files = t_files
        all_files.update(t_files)
    if len(all_files) > 4:
        return []
    return remaining


def merge_batched_tasks(tasks: list[dict], indices: list[int]) -> dict:
    """Combine a cohesive batch of small tasks into a single builder task brief while preserving all deliverables."""
    titles: list[str] = []
    desc_lines: list[str] = []
    ac: list[str] = []
    likely_files: list[str] = []
    tests: list[str] = []
    for idx in indices:
        t = tasks[idx]
        title = str(t.get("title") or f"Task {idx + 1}").strip()
        titles.append(title)
        desc = str(t.get("description") or title).strip()
        criteria = "; ".join(t.get("acceptance_criteria") or [])
        task_tests = ", ".join(t.get("tests") or [])
        desc_lines.append(f"{idx + 1}. **{title}**: {desc}")
        if criteria:
            desc_lines.append(f"   Acceptance criteria: {criteria}")
        if task_tests:
            desc_lines.append(f"   Planned tests: {task_tests}")
        for item in t.get("acceptance_criteria") or []:
            s = str(item).strip()
            if s and s not in ac:
                ac.append(s)
        for lf in t.get("likely_files") or []:
            s = str(lf).strip()
            if s and s not in likely_files:
                likely_files.append(s)
        for tst in t.get("tests") or []:
            s = str(tst).strip()
            if s and s not in tests:
                tests.append(s)
    return {
        "title": " + ".join(titles),
        "description": "Implement these cohesive tasks together in a single pass:\n" + "\n".join(desc_lines),
        "acceptance_criteria": ac,
        "likely_files": likely_files,
        "tests": tests,
        "work_order": work_order.merged([tasks[idx] for idx in indices]),
        "references": list(dict.fromkeys(str(r) for idx in indices for r in tasks[idx].get("references") or [])),
        "complexity": "small",
    }


PLACEMENT_MODES = ("off", "explain", "act", "trial")  # act: tasks a decision sends to a helper run there (remote_tasks.py)


def placement_mode_for(job: dict) -> str:
    """This job's placement mode. In `trial`, half the jobs act and half only explain, chosen from the job's id so a job
    stays in its half across runs; the half is kept as `job["placement_arm"]`, so the Analytics page can compare their
    times to a result (placement_report.py)."""
    import hashlib
    settings = project_settings()
    mode = settings.get("placement_mode") if settings.get("placement_mode") in PLACEMENT_MODES else "act"
    if mode == "trial":
        digest = hashlib.sha256(str(job.get("job_id") or "").encode()).digest()
        mode = "act" if digest[0] % 2 == 0 else "explain"
        job["placement_arm"] = mode
    return mode


def ssh_machines() -> list[dict]:
    """The project's machines.json entries ([] when there is none or it can't be read)."""
    try:
        from orchestrator import ai_providers
        machines_file = CONFIG_DIR / "machines.json"
        raw = (read_json(machines_file) or {}).get("machines") if machines_file.exists() else None
        machines = ai_providers.effective_machines(ROOT, raw_machines=raw)
    except (OSError, ValueError):
        return []
    return [m for m in machines if isinstance(m, dict)] if isinstance(machines, list) else []


def project_settings() -> dict:
    """The project's config/settings.json, or {} when there is none or it can't be read (a new project has none)."""
    try:
        data = read_json(CONFIG_DIR / "settings.json")
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def placement_margin(history: list[dict]) -> float:
    """How much faster a helper must be, as a share of the time: placement's typical error on this project's recent
    jobs (calibration.py), never under 15%."""
    from orchestrator import calibration
    try:
        jobs = []
        for path in sorted((OUTPUT_DIR.parent / "jobs").glob("*/*.json"), key=lambda p: p.stat().st_mtime)[-200:]:
            try:
                jobs.append(read_json(path))
            except (OSError, ValueError):
                continue
        return calibration.margin_share(calibration.compared(jobs, history))
    except Exception:
        return calibration.BASE_SHARE


def record_placement(job: dict, only: set[int] | None = None) -> None:
    """For each task, where it would finish soonest and why the other computers were left out, saved as
    `job["placement"]` (explain mode; in act mode remote_tasks acts on it). Never fails a job. `placement_mode` in
    config/settings.json turns it off. With `only` (task numbers), just those tasks' decisions are worked out again with
    the computers' state now (a stage about to start), keeping the rest and where tasks already ran."""
    mode = placement_mode_for(job)
    if mode == "off" or not job.get("task_profiles"):
        return
    try:
        from orchestrator import fleet, inventory, local_references, placement, step_timings, workspace_readiness
        helpers = {str(m.get("name") or "").lower(): m for m in ssh_machines()
                   if m.get("execution_mode") == "ssh" and m.get("enabled") and m.get("name")}
        readiness = {name: workspace_readiness.best_level(workspace_readiness.remote(m)) for name, m in helpers.items()}
        found = placement.candidates(step_timings.computer(), inventory.summary(inventory.load()) or {},
                                     fleet.load()["computers"], readiness)
        history, now = step_timings.load(OUTPUT_DIR.parent), time.time()
        share = placement_margin(history)
        record = job.get("model_track_record") or {}

        def first_time(shape: dict) -> float | None:
            """The job's builder's first-time rate here at this task's level, once it has a record (model_stats)."""
            stats = (record.get(str(job.get("builder") or "")) or {}).get(shape.get("reasoning") or "") or {}
            return stats.get("first_time") if stats.get("tasks", 0) >= 3 else None

        def able(shape: dict) -> list[dict]:
            """The computers, with what each lacks for this task: a local reference, or an AI tool that can do it."""
            from orchestrator import capability_checks, task_profile
            listed = [t for t in (job.get("plan") or {}).get("tasks") or [] if isinstance(t, dict)]
            number = shape.get("task")
            asks = task_profile.needs(listed[number - 1], job) if isinstance(number, int) and 0 < number <= len(listed) else task_profile.job_needs(job)
            return [{**c, "lacks": local_references.missing(job, "" if c.get("here") else c["name"], shape.get("task"))
                     or ("" if c.get("here") else capability_checks.computer_lacks(job, c["name"], (c.get("inventory") or {}).get("tools"), asks))}
                    for c in found]
        fresh = {p.get("task"): placement.decide(p, able(p), history, now, job.get("job_id"), share, first_time(p))
                 for p in job["task_profiles"] if only is None or p.get("task") in only}
        kept = [d for d in (job.get("placement") or {}).get("decisions") or [] if d.get("task") not in fresh]
        job["placement"] = {"mode": mode, "at": now,
                            "decisions": sorted(kept + list(fresh.values()), key=lambda d: d.get("task") or 0)}
    except Exception as exc:
        print(f"      - Couldn't work out where tasks would run best ({exc}). Carrying on here.", flush=True)


def final_verification(job_path: Path, job: dict) -> tuple[bool, bool]:
    """Every task of the plan passed on its own, but tasks can still break each other (different files, one contract), and a
    later task can break an earlier one. So the plan's combined code gets the build and the project's own full tests once
    more, unless they already passed on exactly this code (compute placement design, "Final verification"). A failure goes
    to the usual fix loop, on the combined code."""
    owner = job["job_id"]
    if already_verified(owner, ROOT, job):
        print("      - Final check: the build and the project's tests already passed on exactly this code.", flush=True)
        ok, result = (True, True), "reused"
    else:
        print_phase("final verification", subtext="all tasks together")
        emit_progress("start", stage="verify")
        print("      - Final check: building and running the project's tests on all the tasks together...", flush=True)
        check = {**job, "test_command_override": None}
        ok = run_build_and_tests(check, OUTPUT_DIR / owner / "final_verification.md")
        if check.get("_test_execution"):
            job["_test_execution"] = check["_test_execution"]
        carry_setup_problem(job, check)
        result = "passed" if all(ok) else "failed"
        emit_progress("complete" if result == "passed" else "fail", stage="verify")
        if result == "failed":
            print("      - Final check FAILED: the tasks passed one by one but not together.", flush=True)
    job["final_verification"] = {"result": result, "at": now_iso()}
    write_json(job_path, job)
    return ok


def checkpoint_task(job: dict, index: int, total: int, title: str, files: list[str], *, batch_indices: list[int] | None = None) -> None:
    """Commits one finished task (or cohesive batch) by itself and records the commit, so the task can be undone later."""
    if not files:
        return
    indices = batch_indices or [index]
    label = f"{indices[0] + 1}-{indices[-1] + 1}/{total}" if len(indices) > 1 else f"{index + 1}/{total}"
    _try_clear_stale_index_lock(ROOT)  # a git command killed earlier in the run (an AI tool's) leaves one behind
    try:
        for f in files:
            subprocess.run(["git", "add", "--", f], cwd=str(ROOT), check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", f"feat: task {label}: {title} (AI generated)", "--", *files], cwd=str(ROOT), check=True, capture_output=True)
        sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(ROOT), check=True, capture_output=True, text=True).stdout.strip()
    except (subprocess.CalledProcessError, OSError) as exc:
        print(f"      - Could not checkpoint task {label} ({exc}); it will be committed with the rest.")
        return
    commits = job.setdefault("task_commits", {})
    for idx in indices:
        commits[str(idx)] = sha
    job["ai_modified_files"] = sorted(set(job.get("ai_modified_files") or []) | set(files))
    print(f"      - Task {label} committed ({sha[:7]}).")
    backup_push(job)


def check_task_growth(job: dict, index: int, task: dict) -> Optional[dict]:
    """What task `index` committed, against what its plan said it would touch. None when it stayed inside the plan,
    or when it can't be measured (no commit was recorded)."""
    sha = (job.get("task_commits") or {}).get(str(index))
    if not sha:
        return None

    def git(*args: str) -> Optional[str]:
        res = subprocess.run(["git", *args], cwd=str(ROOT), capture_output=True, text=True)
        return res.stdout if res.returncode == 0 else None

    numstat = git("diff", "--numstat", "--no-renames", f"{sha}~1", sha)
    names = git("diff", "--name-status", "--no-renames", f"{sha}~1", sha)
    if numstat is None or names is None:
        return None
    from orchestrator import rabbit_hole
    return task_growth.check(task, scope_check.parse_numstat(numstat, names), new_project=rabbit_hole.is_new_project(ROOT, job))


def remove_task_views(job_path: Path) -> None:
    """Deletes the per-task copies of a job (`<job>_task_N.json`) that execute_job writes for the builder.

    They are scratch files; left behind they look like extra jobs with the same id in the job lists."""
    for stale in job_path.parent.glob(f"{job_path.stem}_task_*.json"):
        try:
            stale.unlink()
        except OSError:
            pass


def ready_parallel_wave_indices(job: dict, tasks: list, completed: list[int], current_idx: int) -> list[int]:
    """Return >=2 task indices in the same parallel dependency wave when `current_idx` is the first ready task in that wave."""
    bd = job_runs.breakdown({**job, "completed_task_indices": list(completed)})
    if not bd.get("parallel"):
        return []
    groups = bd.get("groups") or []
    by_id = {g["group_id"]: g for g in groups if isinstance(g, dict) and g.get("group_id")}
    done_set = set(completed or [])
    target_group = next((g for g in groups if current_idx in (g.get("task_indices") or [])), None)
    if not target_group or not target_group.get("parallel"):
        return []
    target_wave = target_group.get("wave")
    ready_indices: list[int] = []
    for g in groups:
        if g.get("wave") != target_wave:
            continue
        g_indices = [idx for idx in (g.get("task_indices") or []) if idx not in done_set]
        if not g_indices:
            continue
        deps_done = all(
            all(d_idx in done_set for d_idx in (by_id.get(dep, {}).get("task_indices") or []))
            for dep in (g.get("depends_on") or [])
        )
        if deps_done:
            ready_indices.extend(g_indices)
    return ready_indices if len(ready_indices) >= 2 and ready_indices[0] == current_idx else []


def _record_parallel_subrun(
    job: dict,
    run_id: str,
    task: dict,
    idx: int,
    started: float,
    *,
    running: bool,
    exit_code: int | None = None,
    status: str = "running",
    detail: str = "",
    queued: bool = False,
    stopped: bool = False,
) -> None:
    """Write a sidecar run record for a parallel wave task so the job's Runs and Tasks tables show each parallel run."""
    try:
        runtime = PROJECT_CONFIG.runtime_dir
    except Exception:
        return
    if not isinstance(runtime, Path):
        return
    tid = task.get("run_history_id")
    refs = {job["job_id"]: [tid]} if isinstance(tid, str) else {}
    attempts = {job["job_id"]: {tid: {"status": "queued" if queued else status, "detail": detail[:500]}}} if isinstance(tid, str) else {}
    summary = {
        "id": run_id,
        "action": "execute",
        "title": f"Task {idx + 1}: {task.get('title') or f'Task {idx + 1}'}",
        "job": job["job_id"],
        "started": started,
        "ended": None if running else time.time(),
        "running": running,
        "pid": os.getpid() if running else None,
        "queued": bool(running and queued),
        "exit_code": None if running else exit_code,
        "stopped": bool(stopped and not running),
        "result": {"headline": detail or f"Task {idx + 1}: {task.get('title') or 'Parallel task'}",
                   "tone": "done" if exit_code == 0 else ("failed" if exit_code else "")},
        "task_refs": refs,
        "task_attempts": attempts,
        "run_type": "task",  # alongside the job's controlling run, which this one works for
        "parent_run_id": os.environ.get("ORCHESTRATOR_RUN_ID") or controller_lease.HELD.get("run_id"),
        "task_ids": [tid] if isinstance(tid, str) else [],
    }
    job_runs.record(runtime, summary)
    if running:
        OPEN_SUBRUNS[run_id] = (job, task, idx, started)
    else:
        OPEN_SUBRUNS.pop(run_id, None)


def settle_open_subruns(detail: str = "Stopped before it finished.") -> int:
    """End every task run of a wave that was started and not finished, as stopped: each ends in a recorded state, however the
    controlling run was stopped. Returns how many it settled."""
    settled = 0
    for run_id, (job, task, idx, started) in list(OPEN_SUBRUNS.items()):
        try:
            _record_parallel_subrun(job, run_id, task, idx, started, running=False, exit_code=None, status="paused", detail=detail, stopped=True)
            settled += 1
            report_task_attempt(job, task, "paused", detail)
            run_events.emit("task_stopped", job_id=job.get("job_id"), task_id=task.get("run_history_id"), task_number=idx + 1, reason=detail)
        except Exception:  # one record that can't be written must not keep the others from being settled
            OPEN_SUBRUNS.pop(run_id, None)
    return settled


@contextlib.contextmanager
def settle_on_stop():
    """While this runs, a stop (SIGTERM, as the page's Stop sends) first settles the wave's open task runs, then ends the worker
    the way it always ended: by the signal's own default."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def stop(signum, _frame):
        signal.signal(signum, signal.SIG_IGN)  # a stop arrives more than once (the group, each process, the lease's watcher): settle once
        try:
            settle_open_subruns()
        finally:
            signal.signal(signum, signal.SIG_DFL)
            os.kill(os.getpid(), signum)

    previous = signal.signal(signal.SIGTERM, stop)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def whole_job_profile(job: dict) -> dict:
    """A job that isn't a plan (a bug fix, a quick fix...) profiled as one task, from its title, summary, criteria and
    likely files, so placement can weigh it like a plan's task."""
    from orchestrator import task_profile
    plan = job.get("plan") if isinstance(job.get("plan"), dict) else {}
    pseudo = {"title": job.get("title") or "", "description": plan.get("summary") or "",
              "acceptance_criteria": plan.get("acceptance_criteria") or [], "likely_files": plan.get("likely_files") or []}
    return task_profile.profile(pseudo, 1, task_profile.unity_dir(ROOT))


def run_job_remotely(job_path: Path, job: dict) -> Optional[dict]:
    """Place a whole job that isn't a plan like a one-task plan: in explain mode record where it would run best; in `act`
    mode run it on the helper its decision sends it to and apply the result here. None to run it here: explain or off
    mode, a Design or Tests job (always here), no helper chosen or opted in, or anything short of a clean result."""
    mode = placement_mode_for(job)
    from orchestrator.job_scope import NONPRODUCTION_TYPES
    if mode == "off" or job.get("type") in NONPRODUCTION_TYPES:
        return None
    if not job.get("task_profiles"):
        job["task_profiles"] = [whole_job_profile(job)]
    if mode != "act":  # explain mode: say where it would run best, and run it here
        record_placement(job)
        write_json(job_path, job)
        return None
    res = run_task_remotely(job_path, job, read_json(job_path) | {"task_profiles": job["task_profiles"]}, 0)
    if res is not None:
        print(f"      - The job ran on {res.get('machine')}; its changes are here now.", flush=True)
    return res


def record_remote_loss(job: dict, task_number: int, machine: dict, reason: str, seconds: float) -> None:
    """A task a helper started whose work was thrown away and that runs here instead (a `remote_fallback` step): why,
    and the helper time lost. The Analytics page's guardrails."""
    from orchestrator import step_timings
    step_timings.record(OUTPUT_DIR.parent, {**job, "job_id": f"{job['job_id']}_task_{task_number}", "task_of": job["job_id"]},
                        "remote_fallback", float(seconds), ok=False, reason=reason, ran_on=str(machine.get("name") or ""))


def record_wait(job: dict, seconds: float, reason: str) -> None:
    """Time a job spent waiting before it could start (for the project folder, or for this computer to take it), as a
    `wait` step, for the Analytics page."""
    if seconds >= 1:
        from orchestrator import step_timings
        step_timings.record(OUTPUT_DIR.parent, job, "wait", seconds, reason=reason)


def record_remote_time(job: dict, task_number: int, res: dict) -> None:
    """The helper keeps its own step timings; this computer records the task's whole round trip there (a `remote` step,
    with which computer ran it), for the Analytics page."""
    from orchestrator import step_timings
    timing = res.get("timing") or {}
    step_timings.record(OUTPUT_DIR.parent, {**job, "job_id": f"{job['job_id']}_task_{task_number}", "task_of": job["job_id"]},
                        "remote", float(res.get("seconds") or 0), ok=bool(res.get("build_ok") and res.get("test_ok")),
                        ran_on=str(res.get("machine") or ""), remote_setup=timing.get("setup"),
                        remote_run=timing.get("run"), remote_hand_back=timing.get("hand_back"))


def run_task_remotely(job_path: Path, job: dict, task_job: dict, index: int) -> Optional[dict]:
    """In `act` mode, run one step-by-step task on the helper its decision (worked out again now) sends it to, and apply
    the result here. None to run it here: not act mode, no helper chosen or opted in, or anything short of a clean
    result (a question it asked is asked again here)."""
    if placement_mode_for(job) != "act" or not job.get("task_profiles"):
        return None
    try:
        from orchestrator import remote_tasks, step_timings
        record_placement(job, only={index + 1})
        write_json(job_path, job)
        machine = remote_tasks.helper_for(job, index + 1, ssh_machines(), step_timings.computer())
        res = run_on_helper(job_path, job, task_job, index, machine) if machine is not None else None
    except Exception as exc:
        print(f"      - Task {index + 1} stays here ({exc}).", flush=True)
        return None
    return None if res is None or res.get("clarification") else res  # a question it asked is asked again here


def run_on_helper(job_path: Path, job: dict, task_view: dict, index: int, machine: dict,
                  snapshot: Optional[object] = None, staging: Optional[Path] = None) -> Optional[dict]:
    """Run task `index` on `machine` and bring its result back (remote_tasks.run), for a parallel stage and a step-by-step
    task alike: a step-by-step task's changes are applied here; a stage's task (`staging`) comes back as a result kept apart, for
    the stage's integration to put in with the others'. Records the round trip, or the helper work thrown away and why, and where the task ran. The result
    (which may carry a question the task asked), or None to run it here."""
    from orchestrator import account, job_files, remote_tasks, step_timings
    number = index + 1
    report_dispatch(job, task_view, index, str(machine.get("name") or ""), "helper")
    shape = next((s for s in job.get("task_profiles") or [] if s.get("task") == number), {})
    files = job_files.manifest(OUTPUT_DIR.parent.parent, task_view)  # the helper brings in what it lacks
    res = remote_tasks.run(ROOT, machine, {**task_view, "attached_files": files} if files else task_view, job_id=job["job_id"], task_number=number,
                           compute=shape.get("compute", "medium"), snapshot=snapshot,
                           epoch=lambda: account.job_epoch(read_json(job_path)), asker=step_timings.computer(),
                           lost=lambda reason, seconds: record_remote_loss(job, number, machine, reason, seconds), staging=staging)
    if res is None or res.get("clarification"):
        return res
    if res.get("disk_full"):
        record_remote_loss(job, number, machine, "disk_full", float(res.get("seconds") or 0))
        return None
    for decision in (job.get("placement") or {}).get("decisions") or []:
        if decision.get("task") == number:
            decision["ran_on"] = res.get("machine")
    record_remote_time(job, number, res)
    return res


def remote_task_targets(job: dict, wave_indices: list[int]) -> tuple[dict[int, dict], Optional[object]]:
    """In `act` mode, the tasks of this stage that go to a helper ({index: machine}) and the stage's starting code, captured
    once before any task starts (remote_tasks.py). ({}, None) otherwise, and whenever anything is missing."""
    if placement_mode_for(job) != "act" or not job.get("placement"):
        return {}, None
    try:
        from orchestrator import remote_tasks, step_timings, verification_candidate
        machines, here = ssh_machines(), step_timings.computer()
        targets = {idx: m for idx in wave_indices if (m := remote_tasks.helper_for(job, idx + 1, machines, here)) is not None}
        if not targets:
            return {}, None
        return targets, verification_candidate.worktree_candidate(ROOT, job_owned=True)
    except Exception as exc:
        print(f"      - Couldn't prepare tasks for other computers ({exc}). Running them all here.", flush=True)
        return {}, None


def wave_slots(job: dict, wave_indices: list[int]) -> tuple[int, list[dict]]:
    """How many tasks of a parallel stage run at once, and the leases that pay for them. The first task runs under the
    job's own lease; each further one needs one this computer grants now (admission), up to four. Tasks without one wait
    for a free slot in the stage, so a busy Mac runs them one after another instead of overloading."""
    from orchestrator import admission
    shapes = {s.get("task"): s for s in job.get("task_profiles") or [] if isinstance(s, dict)}
    leases = []
    for idx in wave_indices[1:4]:
        shape = shapes.get(idx + 1) or {}
        try:
            lease, why = admission.reserve("task", admission.demand(shape.get("compute", "medium")),
                                           label=f"{job.get('title') or job.get('job_id')} (Task {idx + 1})")
        except Exception:
            lease, why = None, ""
        if lease is None:
            if why:
                print(f"      - {why} The rest of this stage's tasks run as slots free up.", flush=True)
            break
        leases.append(lease)
    return 1 + len(leases), leases


def execute_parallel_task_wave(*args: Any, **kwargs: Any) -> tuple[bool, set[str], bool]:
    """Execute independent tasks in a parallel wave concurrently, isolating their file lanes and checkpointing each task.
    Each task builds in a checkout of its own and its result is kept apart in a staging folder until the controlling run integrates
    it (orchestrator.wave_integration), so two tasks can never write over each other in the project folder."""
    staging = Path(tempfile.mkdtemp(prefix="orch-wave-"))
    try:
        return _execute_parallel_task_wave(*args, staging=staging, **kwargs)
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _git_head(root: Path) -> str:
    try:
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=str(root), stderr=subprocess.DEVNULL).decode().strip()
    except Exception:
        return ""


def _execute_parallel_task_wave(
    job_path: Path,
    job: dict,
    tasks: list[dict],
    wave_indices: list[int],
    issue_number: Optional[int],
    job_label: str,
    pre_state: dict,
    pre_hashes: dict,
    is_yolo: bool,
    *,
    staging: Path,
) -> tuple[bool, set[str], bool]:
    import concurrent.futures
    from orchestrator import task_profile, wave_integration

    titles = [str(tasks[idx].get("title") or f"Task {idx + 1}") for idx in wave_indices]
    print(
        f"      - ⚡ Parallel task wave: executing tasks {', '.join(str(idx + 1) for idx in wave_indices)} "
        f"concurrently ({' || '.join(titles)}).",
        flush=True,
    )
    print_phase(f"parallel wave ({', '.join(str(idx + 1) for idx in wave_indices)}/{len(tasks)})", subtext=" || ".join(titles))
    done_before = sum(1 for t in tasks if t.get("status") == "completed")
    emit_progress("start", stage="implement", tasks_done=done_before, tasks_total=len(tasks), parallel_active=len(wave_indices))
    link_run_to_tasks(job_path, job, tasks, wave_indices)

    temp_paths: dict[int, Path] = {}
    task_jobs: dict[int, dict] = {}
    subrun_ids: dict[int, str] = {}
    started_at: dict[int, float] = {}

    for idx in wave_indices:
        task = tasks[idx]
        sibling_files = sorted({
            str(f).strip()
            for other in wave_indices if other != idx
            for f in (tasks[other].get("likely_files") or []) if str(f).strip()
        })
        t_job = copy.deepcopy(job)
        t_job["job_id"] = f"{job['job_id']}_task_{idx + 1}"
        t_job["task_of"] = job["job_id"]
        t_job["title"] = f"{job['title']} (Task {idx + 1}: {task.get('title', f'Task {idx + 1}')})"
        t_job["task_needs"] = sorted(task_profile.needs(task, job))
        t_builder = builder_for_task(task, job, idx)
        if t_builder:
            t_job["builder"] = t_builder
        t_job["last_error"] = None
        t_job["debug_history"] = []
        t_job["ai_modified_files"] = []
        t_job["ai_untracked_files"] = []
        t_job["iteration"] = 0
        summary_desc = str(task.get("description") or task.get("title") or "")
        if sibling_files:
            summary_desc += f"\nParallel wave sibling files (hands-off — do not edit): {', '.join(sibling_files)}"
        t_job["plan"]["summary"] = summary_desc
        t_job["plan"]["acceptance_criteria"] = task.get("acceptance_criteria") or []
        t_job["plan"]["likely_files"] = task.get("likely_files") or []
        t_job["plan"]["work_order"] = work_order.clean(task.get("work_order"))
        due_task_nums = {idx + 1, None}
        t_job["plan"]["test_cases"] = [
            c for c in (job.get("plan", {}).get("test_cases") or [])
            if isinstance(c, dict) and c.get("task") in due_task_nums
        ]
        t_path = job_path.parent / f"{job_path.stem}_task_{idx + 1}.json"
        write_json(t_path, t_job)
        temp_paths[idx] = t_path
        task_jobs[idx] = t_job
        run_id = f"{int(time.time() * 1000)}-wave-t{idx + 1}"
        subrun_ids[idx] = run_id
        started_at[idx] = time.time()
        _record_parallel_subrun(job, run_id, task, idx, started_at[idx], running=True, queued=True)  # until a slot frees up and it starts

    task_pre_hashes = dirty_file_hashes(ROOT)
    integrator = wave_integration.Integrator(ROOT, head=lambda: _git_head(ROOT), dirty=lambda: dirty_file_hashes(ROOT), before=task_pre_hashes)
    staged: dict[int, dict] = {}  # task index -> its result (the files it changed, kept apart until integrated)
    ran_on: dict[int, str] = {}  # task index -> the helper computer it ran on (a task that ran here isn't listed)
    in_place = threading.Lock()  # tasks that can't have a checkout of their own take turns in the project folder
    use_worktree_subproc = (
        (ROOT / ".git").exists()
        and getattr(run_builder, "__module__", "") == "run_builder"
        and normalize_branch_mode(job.get("branch_mode")) == "new"
    )

    if wave_indices and job.get("placement"):
        record_placement(job, only={idx + 1 for idx in wave_indices})  # the computers' state now, not when the plan started
        write_json(job_path, job)
    remote_targets, stage_base = remote_task_targets(job, wave_indices)

    def _run_one(idx: int) -> tuple[int, bool, bool, dict, set[str], BaseException | None]:
        t_path = temp_paths[idx]
        staged.pop(idx, None)
        started_at[idx] = time.time()  # started now, not when it was queued
        report_task_attempt(job, tasks[idx], "running", "Building in parallel wave")
        _record_parallel_subrun(job, subrun_ids[idx], tasks[idx], idx, started_at[idx], running=True)
        if idx in remote_targets:  # act mode: this task goes to a helper; anything short of an applied result runs it here
            res = run_on_helper(job_path, job, read_json(t_path), idx, remote_targets[idx], stage_base, staging=staging / f"task-{idx + 1}")
            if res is not None and res.get("clarification"):
                return idx, False, False, {}, set(), BuilderClarificationNeeded(res["clarification"])
            if res is not None:  # its changes come back kept apart, and go in with the others' through the same integration
                staged[idx] = res["staged"]
                ran_on[idx] = str(res.get("machine") or remote_targets[idx].get("name") or "a helper")
                return idx, res["build_ok"], res["test_ok"], res["task_output"], set(res["staged"]), None
        report_dispatch(job, tasks[idx], idx, controller_lease.machine_name(), "wave")
        if use_worktree_subproc:
            from orchestrator import parallel_jobs, worktrees
            wt_path = parallel_jobs.worktree_for(ROOT, f"{job_path.stem}_task_{idx + 1}")
            wt = None
            try:
                # Every attempt starts from the job's branch as it is now. One left by a run that was stopped holds that run's
                # half-finished edits, cut from an older head: building on it would repeat or conflict with them.
                worktrees.remove(ROOT, wt_path, force=True)
                wt = worktrees.ensure(ROOT, wt_path)
                res_file = t_path.with_suffix(".result.json")
                argv = [
                    sys.executable, "-P", "-m", "orchestrator", "script", "worker_run.py",
                    str(job_path.resolve()), "--run-task-view", str(t_path.resolve()),
                ]
                proc = subprocess.run(
                    argv,
                    cwd=str(wt),
                    env=parallel_jobs.worker_env(ROOT, wt, PROJECT_CONFIG.runtime_dir),
                    capture_output=True,
                    text=True,
                )
                if proc.stdout:
                    print(proc.stdout, end="", flush=True)
                if proc.stderr:
                    print(proc.stderr, end="", file=sys.stderr, flush=True)
                if res_file.is_file():
                    payload = read_json(res_file)
                    res_file.unlink(missing_ok=True)
                    if payload.get("clarification"):
                        return idx, False, False, {}, set(), BuilderClarificationNeeded(payload["clarification"])
                    if payload.get("disk_full"):
                        return idx, False, False, {}, set(), DiskFullError(payload["disk_full"])
                    if payload.get("error"):
                        return idx, False, False, {}, set(), RuntimeError(payload["error"])
                    # What it changed (deletions too) is kept as this task's result; the controlling run puts it in the project.
                    staged[idx] = wave_integration.collect(wt, list(payload.get("files_touched") or []), staging / f"task-{idx + 1}")
                    return idx, bool(payload.get("build_ok")), bool(payload.get("test_ok")), payload.get("task_output") or {}, set(staged[idx]), None
                if proc.returncode != 0:
                    return idx, False, False, {}, set(), RuntimeError(f"Parallel task {idx + 1} exited with code {proc.returncode}")
            except BaseException as exc:
                return idx, False, False, {}, set(), exc
            finally:
                if wt is not None:
                    try:
                        worktrees.remove(ROOT, wt, force=True)
                    except Exception:
                        pass
        try:
            with contextlib.nullcontext() if use_worktree_subproc else in_place:  # no checkout of its own: one at a time here
                b_ok, t_ok, _summary, t_out = unpack_builder_result(run_builder(t_path, resume=False))
            return idx, b_ok, t_ok, t_out, set(), None
        except BaseException as exc:
            return idx, False, False, {}, set(), exc

    results_by_idx: dict[int, tuple[bool, bool, dict, set[str], BaseException | None]] = {}
    from orchestrator import admission, placement
    # When not every task can run at once, the ones others wait on (and the longest) start first.
    start_order = placement.critical_order(tasks, wave_indices, job.get("task_profiles"))
    max_workers, extra_leases = wave_slots(job, start_order)
    with contextlib.ExitStack() as held:
        for lease in extra_leases:
            held.enter_context(admission.holding(lease))  # renewed while the stage runs, released after
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = {pool.submit(_run_one, idx): idx for idx in start_order}
            for fut in concurrent.futures.as_completed(futures):
                idx, b_ok, t_ok, t_out, wt_files, err = fut.result()
                results_by_idx[idx] = (b_ok, t_ok, t_out, wt_files, err)

    post_state = get_repo_state()
    post_hashes = dirty_file_hashes(ROOT)
    shared_touched = _task_files_touched(job, pre_state, pre_hashes, task_pre_hashes, post_state, post_hashes)

    wave_touched: set[str] = set(shared_touched)
    wave_ok = True
    outcomes: dict[int, tuple[str, str]] = {}
    stop: tuple[str, Any] | None = None  # the first thing that stops the job: every task's result is still handled before it does

    def record_end(idx: int, status: str, detail: str, exit_code: int) -> None:
        report_task_attempt(job, tasks[idx], status, detail)
        _record_parallel_subrun(job, subrun_ids[idx], tasks[idx], idx, started_at[idx], running=False, exit_code=exit_code, status=status, detail=detail)

    for idx in wave_indices:
        task = tasks[idx]
        t_path = temp_paths[idx]
        t_job = task_jobs[idx]
        b_ok, t_ok, t_out, wt_files, err = results_by_idx[idx]
        if reason := controller_lease.lost(job_path):  # cut off while the tasks built (a disconnect, a takeover): nothing more goes in
            raise OwnershipTransferredError(f"This run no longer controls the job: {reason}. The results of its tasks were not integrated.")

        if err is not None:
            if isinstance(err, BuilderClarificationNeeded):
                if (answer := answer_without_person(job, err.question, "builder", root=ROOT, architect=architect_for(job))) is not None:
                    record_clarification(t_job, err.question, answer)
                    t_job["clarification_history"][-1].update(auto=True, asker="builder")
                    job["status"] = t_job["status"] = "executing"
                    write_json(job_path, job)
                    write_json(t_path, t_job)
                    _, b_ok, t_ok, t_out, wt_files, err = _run_one(idx)
                if err is not None and isinstance(err, BuilderClarificationNeeded):
                    mark_human_needed(job_path, job, err.question, task_index=idx)
                    update_issue_status(issue_number, "status:human-needed", ["status:executing"])
                    record_end(idx, "paused", "Waiting for an answer.", 1)
                    send_notifications(
                        job,
                        "Job Paused: Clarification Needed",
                        f"Builder needs clarification for {job_label}.\nQuestion: {err.question}\nTitle: {job['title']}",
                    )
                    stop = stop or ("paused", None)
                    continue
            if err is not None and isinstance(err, DiskFullError):
                record_end(idx, "paused", "The machine ran out of disk space.", 1)
                stop = stop or ("raise", err)
                continue
            if err is not None and (limit := out_of_usage(err)):
                record_end(idx, "paused", limit["title"], 1)
                if stop is None:
                    pause_on_blocker(job_path, job, limit, issue_number)
                stop = stop or ("paused", None)
                continue
            if err is not None:
                record_end(idx, "failed", str(err), 1)
                print(f"\n❌ Automation error during parallel Task {idx + 1}: {err}")
                err_msg = str(err)
                updated = now_iso()
                if stop is None:  # the first problem is the one the job records; the rest are in the run log
                    job["last_error"] = err_msg
                    job["status"] = "human-needed"
                    job["worker_pid"] = None
                    job["updated_at"] = updated
                    write_json(job_path, job)
                    t_job["last_error"] = err_msg
                    t_job["status"] = "human-needed"
                    t_job["updated_at"] = updated
                    write_json(t_path, t_job)
                stop = stop or ("paused", None)
                continue

        if idx in staged:  # built in its own checkout: now, and only now, its changes go into the project
            offer = integrator.offer(idx + 1, staged[idx])
            if not offer.accepted and offer.kind == wave_integration.OVERLAP:
                # Another task of the wave already changed the same file: nothing of this one is applied, and it runs again on top of that work.
                print(f"      - {offer.reason} It runs again once that task is in.", flush=True)
                run_events.emit("result_deferred", job_id=job.get("job_id"), task_id=task.get("run_history_id"), task_number=idx + 1,
                                reason=offer.reason, files=list(offer.paths))
                record_end(idx, "deferred", f"{offer.reason} It runs again after that task.", 1)
                continue
            if not offer.accepted:
                print(f"!!! Task {idx + 1}'s changes were not applied: {offer.reason}", flush=True)
                run_events.emit("integration_failed", job_id=job.get("job_id"), task_id=task.get("run_history_id"), task_number=idx + 1,
                                refusal=offer.kind, reason=offer.reason, files=list(offer.paths))
                record_end(idx, "failed", offer.reason, 1)
                wave_ok = False
                continue
            if staged[idx]:  # a result that changed nothing has nothing to say it was accepted
                run_events.emit("result_accepted", job_id=job.get("job_id"), task_id=task.get("run_history_id"), task_number=idx + 1,
                                computer=ran_on.get(idx) or controller_lease.machine_name(), files=sorted(staged[idx]))
        wave_touched.update(wt_files)

        new_sessions = []
        try:
            built = read_json(t_path)
            if built.get("actual_builder_used"):
                job["actual_builder_used"] = built["actual_builder_used"]
            job["reuse_suggested"] = reuse_brief.merge(job.get("reuse_suggested"), built.get("reuse_suggested"))
            new_sessions = (built.get("llm_sessions") or [])[len(job.get("llm_sessions") or []):]
            if new_sessions:
                job["llm_sessions"] = (job.get("llm_sessions") or []) + new_sessions
        except Exception:
            pass

        planned = [str(f).strip().removeprefix("./") for f in (task.get("likely_files") or []) if str(f).strip()]
        if wt_files:
            task_files = sorted(wt_files)
        else:
            matched_planned = [
                f for f in shared_touched
                if any(f == p or f.endswith("/" + p) for p in planned)
            ]
            task_files = matched_planned or list(shared_touched)

        status, detail = task_validation(task_files, t_out or {}, b_ok, t_ok)
        outcomes[idx] = (status, detail)
        if status == "passed":
            if idx not in job["completed_task_indices"]:
                job["completed_task_indices"].append(idx)
            checkpoint_task(job, idx, len(tasks), task.get("title", f"Task {idx + 1}"), task_files)
            integrator.committed()  # the branch moved by the wave's own commit
            if new_sessions and task_files:
                model_outcomes.record(job, "builder", resolve_builder_model(t_job), new_sessions[-1].get("model"),
                                      "build_checks_passed", tasks=[idx + 1])
            write_json(job_path, job)
            record_end(idx, status, detail, 0)
        elif b_ok and t_ok:
            if stop is None:
                job["status"] = "human-needed"
                job["last_error"] = f"Task {idx + 1}: {detail}"
                print(f"      - {job['last_error']}")
                write_json(job_path, job)
            record_end(idx, status, detail, 1)
            wave_ok = False
        else:
            record_end(idx, status, detail, 1)
            print(f"!!! Sub-task {idx + 1} failed validation in parallel wave.")
            wave_ok = False

    if stop is not None:  # every task's result was handled above; now the job stops
        if stop[0] == "raise":
            raise stop[1]
        return False, wave_touched, True

    note_unconfirmed(job, outcomes)  # only when no task in the wave really failed
    return wave_ok, wave_touched, False


def _execute_task_view(task_job_path: Path) -> int:
    """Run one task view inside an isolated task worktree and write `<task_job>.result.json`."""
    res_file = task_job_path.with_suffix(".result.json")
    pre_state = get_repo_state()
    pre_hashes = dirty_file_hashes(ROOT)
    try:
        b_ok, t_ok, _summary, t_out = unpack_builder_result(run_builder(task_job_path, resume=False))
        post_state = get_repo_state()
        post_hashes = dirty_file_hashes(ROOT)
        changed = files_changed_between(pre_hashes, post_hashes)
        mod = [f for f in post_state["modified"] if f not in pre_state["modified"] and not builder_check.is_ignored_tool_path(f)]
        untr = [f for f in post_state["untracked"] if f not in pre_state["untracked"] and not builder_check.is_ignored_tool_path(f)]
        files = sorted(
            {f for f in changed if f not in pre_hashes and not builder_check.is_ignored_tool_path(f)}
            if pre_hashes or post_hashes else set(mod + untr)
        )
        write_json(res_file, {"build_ok": b_ok, "test_ok": t_ok, "task_output": t_out, "files_touched": files})
        return 0 if (b_ok and t_ok) else 1
    except BuilderClarificationNeeded as clar:
        write_json(res_file, {"clarification": clar.question})
        return 2
    except DiskFullError as disk:
        write_json(res_file, {"disk_full": str(disk)})
        return 3
    except Exception as exc:
        write_json(res_file, {"error": str(exc)})
        return 1


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("job_file")
    parser.add_argument("--resume", action="store_true", help="Resume from existing artifacts")
    parser.add_argument("--verify-only", action="store_true",
                        help="With --resume: run the build and checks again and rejudge the job; build and plan nothing")
    parser.add_argument("--run-task-view", help="Internal: run a single task view in the current worktree")
    args = parser.parse_args()

    if args.run_task_view:
        controller_lease.end_with_parent()  # the run that started this task is the only one that can accept its result
        sys.exit(_execute_task_view(Path(args.run_task_view)))

    job_path = Path(args.job_file)
    if args.verify_only:
        os.environ[VERIFY_ONLY_ENV] = "1"  # reaches a run in its own worktree through its environment
    try:
        code = run_local(job_path, resume=args.resume)
    except Exception as exc:
        if not waiting_for_ai(exc):
            raise
        code = 1  # said in full where it stopped: a traceback would read like a fault
    if code:
        sys.exit(code)


def start_refusal(job: dict, resume: bool = False) -> str:
    """Why this computer won't start the job as it is now, or "": its plan needs an approval, or a reference isn't here."""
    from orchestrator import local_references, oversight
    return (oversight.dispatch_block(job, ROOT, resuming=resume)
            or local_references.start_block(job, helpers=local_references.helper_names(ssh_machines())) or "")


def run_local(job_path: Path, resume: bool = False) -> int:
    """Runs a job on this computer, the one way every local start goes (the worker itself, and schedule_job dispatching to
    this computer): in its own worktree when it builds alongside another job (parallel_jobs.py), otherwise in the project
    folder once no other job is using it (folder_lock)."""
    from orchestrator import admission, parallel_jobs
    try:
        approval_job = read_json(Path(job_path))
    except (OSError, ValueError):  # unreadable here: the worker itself says so
        approval_job = {}
    if holder := controller_lease.blocking_holder(approval_job, run_id=controller_lease.current_run_id()):
        # Another run already controls this job: turned away now, before it queues for the project folder (where it would
        # wait for the very run it duplicates, write over that run's worker record, and then do the job's work again).
        print("\n⛔ " + controller_lease.REFUSALS["running"].format(run=holder.get("run_id"), machine=holder.get("machine")), flush=True)
        run_events.emit("ownership_refused", job_id=Path(job_path).stem, reason="running",
                        holder_run_id=holder.get("run_id"), holder_machine=holder.get("machine"))
        return 2
    if why := start_refusal(approval_job, resume=resume):
        print(f"\n⛔ Not started: {why}", flush=True)
        return 2
    from orchestrator import job_files, state_ref
    project = OUTPUT_DIR.parent.parent  # uploads are in the project itself, also when this run is in the job's own worktree
    if job_files.missing(project, approval_job) and state_ref.sharing(project, "jobs"):
        with contextlib.suppress(state_ref.StateRefError):  # offline: what was fetched before may have it, and it's said below if not
            state_ref.fetch(project)
        job_files.bring(project, approval_job, state_ref.fetched(project))
    if why := job_files.missing(project, approval_job):
        print(f"\n⛔ Not started: {why}", flush=True)
        return 2
    warn_overlaps_elsewhere(Path(job_path))
    worktree, lease = own_worktree(Path(job_path).resolve())
    if worktree:
        # The worktree is the project folder for this run; the job's records stay in the project.
        argv = [sys.executable, "-P", "-m", "orchestrator", "script", "worker_run.py", str(Path(job_path).resolve()), *(["--resume"] if resume else [])]
        with admission.holding(lease):
            return subprocess.run(argv, cwd=str(worktree), env=parallel_jobs.worker_env(ROOT, worktree, PROJECT_CONFIG.runtime_dir)).returncode
    with hold_project_folder(job_path):
        # The project folder's one job always runs; its lease tells later work what it's using. A run inside a worktree
        # was already leased by the run that started it.
        lease = None if os.environ.get(parallel_jobs.ENV_MAIN) else job_lease(job_path, force=True)[0]
        with admission.holding(lease):
            execute_job(job_path, resume=resume)
    return 0


def warn_overlaps_elsewhere(job_path: Path) -> list[dict]:
    """Say in the log when a job building on another of the owner's computers changes the same files, so the merge
    conflict is no surprise. Advice only: the job carries on (the other computer may be busy for hours). Returns them."""
    from orchestrator import parallel_jobs
    if os.environ.get(parallel_jobs.ENV_MAIN):
        return []  # the run in the job's own worktree: its starter already said so
    try:
        from orchestrator import job_overlap, job_sync, product_sync
        shared = job_sync.shared_jobs(ROOT, product_sync.computer_name()).get("jobs") or []
        found = [o for o in job_overlap.elsewhere_overlaps(job_path.stem, read_json(job_path), shared) if o.get("running")]
    except Exception:
        return []
    for o in found:
        print(f"\n⚠️ “{o['title']}” is building on {o['computer']} and changes the same files "
              f"({', '.join(o['files'][:3])}{'…' if o['count'] > 3 else ''}). Merge one before the other.", flush=True)
    return found


def job_lease(job_path: Path, force: bool = False) -> tuple[Optional[dict], str]:
    """This computer's lease for a job, sized from its heaviest task (task_profile), with the exclusive resources its
    tasks hold. (lease, "") or (None, why not). Admission problems never stop a job: they count as granted-free."""
    from orchestrator import admission, task_profile
    try:
        job = read_json(job_path)
        shapes = job.get("task_profiles") or task_profile.profiles(job, ROOT)
        rank = lambda c: task_profile.LEVELS.index(c) if c in task_profile.LEVELS else 1
        compute = max((s.get("compute", "medium") for s in shapes), key=rank, default="medium")
        resources = sorted({r for s in shapes for r in s.get("resources") or []})
        return admission.reserve("job", admission.demand(compute, resources, str(ROOT)),
                                 label=str(job.get("title") or job_path.stem), force=force)
    except Exception:
        return None, ""


def own_worktree(job_path: Path) -> tuple[Optional[Path], Optional[dict]]:
    """The worktree this run should build in instead of the project folder (parallel_jobs.decide), made if needed, and
    this computer's lease for it; (None, None) to work in the project folder, waiting for it if another job has it. A job
    builds alongside another only when this computer can take it now (admission); otherwise it waits its turn."""
    from orchestrator import folder_lock, parallel_jobs
    if os.environ.get(parallel_jobs.ENV_MAIN):
        return None, None  # already running in one
    try:
        job = read_json(job_path)
        jobs = [(p.stem, read_json(p)) for p in sorted(job_path.parent.glob("*.json")) if p != job_path]
        from orchestrator import ai_providers
        machines = ai_providers.effective_machines(ROOT)
    except (OSError, ValueError):
        return None, None
    use, why = parallel_jobs.decide(ROOT, job_path.stem, job, jobs, folder_lock.holder(ROOT), parallel_jobs.limit(machines))
    if not use:
        if why:
            print(f"\n⏳ {why}")
        return None, None
    existing = job.get("worktree") and Path(job["worktree"]).is_dir()
    lease, refused = job_lease(job_path, force=bool(existing))  # work already in its worktree carries on there
    if lease is None and refused:
        print(f"\n⏳ {refused} This job waits for the project folder instead of building alongside.")
        return None, None
    try:
        worktree = parallel_jobs.create(ROOT, job_path.stem)
    except Exception as exc:  # no worktree: fall back to waiting for the project folder, as before
        print(f"\n⚠️ Couldn't make a separate checkout for this job ({exc}); it waits for the project folder instead.")
        if lease:
            from orchestrator import admission
            admission.release(lease["id"])
        return None, None
    if job.get("worktree") != str(worktree):
        job["worktree"] = str(worktree)
        write_json(job_path, job)
    print(f"\n⚡ Another job is using the project folder: this one builds alongside it, in its own checkout ({worktree}).")
    return worktree, lease


@contextlib.contextmanager
def hold_project_folder(job_path: Path):
    """Wait until no other job is working in this project folder, then keep it until this run ends (see folder_lock).
    While it waits, the job says which job it's waiting for, so the page can show it."""
    from orchestrator import folder_lock

    def note(change) -> bool:
        """Change the job file if it can be read (a missing or broken one is execute_job's to report)."""
        try:
            current = read_json(job_path)
        except (OSError, ValueError):
            return False
        if change(current) is False:
            return False
        write_json(job_path, current)
        return True

    try:
        job = read_json(job_path)
    except (OSError, ValueError):
        job = {}
    title = job.get("title") or job.get("job_id") or job_path.stem

    def waiting(ahead: dict) -> None:
        name = ahead.get("title") or "another job"
        print(f"\n⏳ Waiting for “{name}” to finish: one job works in the project folder at a time. This one starts on its own after that.")
        note(lambda j: j.update(waiting_for={"job": ahead.get("job") or "", "title": name, "since": time.time()},
                                worker_pid=os.getpid(), worker_host=socket.gethostname()))  # pid: a waiter that was stopped doesn't look queued

    stop_waiting = lambda j: j.pop("waiting_for", None) is not None
    from orchestrator import parallel_jobs
    if os.environ.get(parallel_jobs.ENV_MAIN):  # in the job's own worktree: nobody else works here
        yield
        return
    asked = time.time()
    try:
        with folder_lock.hold(ROOT, job=job.get("job_id") or job_path.stem, title=title, on_wait=waiting):
            if note(stop_waiting):
                print("      - The project folder is free. Starting.")
                record_wait(job or {"job_id": job_path.stem}, time.time() - asked, "folder")
            yield
    finally:
        note(stop_waiting)  # stopped while waiting: it isn't waiting any more


if __name__ == "__main__":
    main()
