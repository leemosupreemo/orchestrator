from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT / "orchestrator" / "scripts"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from orchestrator.quality import (  # noqa: E402
    AnalyzerAvailability,
    AnalyzerExecutionOutcome,
    FindingClassification,
    QualityStatus,
    capture_baseline,
    discover_project_quality,
    evaluate_candidate,
    is_result_valid_for_repo,
    load_baseline,
    summarize_quality_result,
)
from orchestrator.web.contract import Operation  # noqa: E402
from orchestrator.web.jobs import run_job_action  # noqa: E402
from orchestrator.web.projection import project_job  # noqa: E402


def _git(repo: Path, *args: str) -> str:
    res = subprocess.run(["git", *args], cwd=str(repo), capture_output=True, text=True, check=True)
    return res.stdout.strip()


def _init_git_repo(repo: Path, files: dict[str, str]) -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    for rel, content in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial commit")
    return repo


def _complex_python_fn(name: str = "existing_complex", extra_branches: int = 12, padding_lines: int = 0) -> str:
    pad = "\n" * padding_lines
    branches = "\n".join(f"    if x == {i}:\n        return {i}" for i in range(extra_branches))
    return f"{pad}def {name}(x: int) -> int:\n{branches}\n    return -1\n"


@pytest.fixture
def evidence_env(tmp_path, monkeypatch):
    ev_dir = tmp_path / "trusted_evidence"
    monkeypatch.setenv("ORCHESTRATOR_EVIDENCE_DIR", str(ev_dir))
    return ev_dir


def test_01_new_violation_blocks_and_02_existing_debt_does_not_block(tmp_path, evidence_env):
    repo = _init_git_repo(tmp_path / "repo1", {
        "pyproject.toml": "[project]\nname='sample'\n",
        "legacy.py": _complex_python_fn("legacy_fn", extra_branches=18),
        "clean.py": "def ok() -> int:\n    return 1\n",
    })
    out_dir = repo / ".orchestrator" / "output" / "job-1"
    capture_baseline(repo, "job-1", output_dir=out_dir)

    # Case 2: Unrelated clean change leaves legacy debt unchanged -> passed
    (repo / "clean.py").write_text("def ok() -> int:\n    return 2\n", encoding="utf-8")
    res_clean = evaluate_candidate(repo, "job-1", output_dir=out_dir)
    assert res_clean.status == QualityStatus.PASSED.value
    assert not res_clean.new_findings

    # Case 1: New syntax error (blocking violation) -> blocked
    (repo / "clean.py").write_text("def broken(:\n    pass\n", encoding="utf-8")
    res_bad = evaluate_candidate(repo, "job-1", output_dir=out_dir)
    assert res_bad.status == QualityStatus.BLOCKED.value
    assert any(f.rule == "python_syntax_error" for f in res_bad.new_findings)


def test_03_improving_existing_code_records_improvement(tmp_path, evidence_env):
    repo = _init_git_repo(tmp_path / "repo3", {
        "pyproject.toml": "[project]\nname='sample'\n",
        "app.py": _complex_python_fn("heavy", extra_branches=18),
    })
    out_dir = repo / ".orchestrator" / "output" / "job-3"
    capture_baseline(repo, "job-3", output_dir=out_dir)

    (repo / "app.py").write_text("def heavy(x: int) -> int:\n    return x if 0 <= x < 18 else -1\n", encoding="utf-8")
    res = evaluate_candidate(repo, "job-3", output_dir=out_dir)
    assert res.status == QualityStatus.PASSED.value
    assert any(f.rule == "cyclomatic_complexity" and f.classification == FindingClassification.RESOLVED.value for f in res.resolved_findings)


def test_04_line_number_shift_is_not_classified_as_new(tmp_path, evidence_env):
    repo = _init_git_repo(tmp_path / "repo4", {
        "pyproject.toml": "[project]\nname='sample'\n",
        "mod.py": _complex_python_fn("shifted_fn", extra_branches=18, padding_lines=0),
    })
    out_dir = repo / ".orchestrator" / "output" / "job-4"
    capture_baseline(repo, "job-4", output_dir=out_dir)

    # Shift line numbers by 15 lines without changing complexity
    (repo / "mod.py").write_text(_complex_python_fn("shifted_fn", extra_branches=18, padding_lines=15), encoding="utf-8")
    res = evaluate_candidate(repo, "job-4", output_dir=out_dir)
    assert res.status == QualityStatus.PASSED.value
    assert not any(f.rule == "cyclomatic_complexity" for f in res.new_findings)
    assert any(f.rule == "cyclomatic_complexity" for f in res.existing_relevant_debt)


def test_05_newly_introduced_duplication_detected(tmp_path, evidence_env):
    block = "\n".join([
        "def compute_total(items):",
        "    total = 0",
        "    for item in items:",
        "        if item > 0:",
        "            total += item * 2",
        "        else:",
        "            total += 1",
        "    return total",
    ]) + "\n"
    repo = _init_git_repo(tmp_path / "repo5", {
        "pyproject.toml": "[project]\nname='sample'\n",
        "a.py": block,
    })
    out_dir = repo / ".orchestrator" / "output" / "job-5"
    capture_baseline(repo, "job-5", output_dir=out_dir)

    (repo / "b.py").write_text(block.replace("compute_total", "compute_other"), encoding="utf-8")
    res = evaluate_candidate(repo, "job-5", output_dir=out_dir)
    assert any(f.rule == "duplicate_code_block" for f in res.new_findings)


def test_06_unavailable_analyzer_required_vs_optional(tmp_path, evidence_env):
    repo = _init_git_repo(tmp_path / "repo6", {
        "pyproject.toml": "[project]\nname='sample'\n[tool.ruff]\nline-length = 100\n",
        ".orchestrator/quality.json": json.dumps({"required_analyzers": ["ruff"]}),
        "app.py": "def ok() -> int:\n    return 1\n",
    })
    out_dir = repo / ".orchestrator" / "output" / "job-6"
    fake_which = lambda name: None if name == "ruff" else f"/usr/bin/{name}"
    capture_baseline(repo, "job-6", output_dir=out_dir, which_fn=fake_which)
    res = evaluate_candidate(repo, "job-6", output_dir=out_dir, which_fn=fake_which)
    assert res.status == QualityStatus.INCOMPLETE.value
    assert any("ruff" in r for r in res.incomplete_reasons)

    # Optional unavailable analyzer does not block
    (repo / ".orchestrator" / "quality.json").write_text(json.dumps({"required_analyzers": []}), encoding="utf-8")
    capture_baseline(repo, "job-6b", output_dir=out_dir, force=True, which_fn=fake_which)
    res_opt = evaluate_candidate(repo, "job-6b", output_dir=out_dir, which_fn=fake_which)
    assert res_opt.status == QualityStatus.PASSED.value
    ruff_st = next(a for a in res_opt.analyzer_coverage if a.name == "ruff")
    assert ruff_st.availability == AnalyzerAvailability.CONFIGURED_UNAVAILABLE.value


def test_07_analyzer_failure_and_timeout(tmp_path, evidence_env):
    repo = _init_git_repo(tmp_path / "repo7", {
        "pyproject.toml": "[project]\nname='sample'\n[tool.ruff]\nline-length = 100\n",
        ".orchestrator/quality.json": json.dumps({"required_analyzers": ["ruff"]}),
        "app.py": "def ok() -> int:\n    return 1\n",
    })
    out_dir = repo / ".orchestrator" / "output" / "job-7"
    fake_which = lambda name: f"/usr/bin/{name}"
    with patch("orchestrator.quality.discovery._tool_version", return_value="0.1.0"):
        capture_baseline(repo, "job-7", output_dir=out_dir, which_fn=fake_which)
        with patch("orchestrator.quality.analyzers.subprocess.run", side_effect=subprocess.TimeoutExpired("ruff", 30)):
            res_to = evaluate_candidate(repo, "job-7", output_dir=out_dir, which_fn=fake_which)
        assert res_to.status == QualityStatus.INCOMPLETE.value
        assert any(a.name == "ruff" and a.outcome == AnalyzerExecutionOutcome.TIMED_OUT.value for a in res_to.analyzer_coverage)

        with patch("orchestrator.quality.analyzers.subprocess.run", return_value=subprocess.CompletedProcess(["ruff"], 2, "", "crash")):
            res_fail = evaluate_candidate(repo, "job-7", output_dir=out_dir, which_fn=fake_which)
        assert res_fail.status == QualityStatus.INCOMPLETE.value
        assert any(a.name == "ruff" and a.outcome == AnalyzerExecutionOutcome.FAILED.value for a in res_fail.analyzer_coverage)


def test_08_unauthorized_quality_config_change_and_self_approval_rejected(tmp_path, evidence_env):
    repo = _init_git_repo(tmp_path / "repo8", {
        "pyproject.toml": "[project]\nname='sample'\n",
        "ruff.toml": "line-length = 100\n",
        "tests/test_core.py": "def test_ok():\n    assert True\n",
    })
    out_dir = repo / ".orchestrator" / "output" / "job-8"
    capture_baseline(repo, "job-8", output_dir=out_dir)

    (repo / "ruff.toml").write_text("line-length = 999\n", encoding="utf-8")
    (repo / "tests" / "test_core.py").unlink()

    # Builder/LLM cannot approve its own exception
    res = evaluate_candidate(
        repo, "job-8", output_dir=out_dir,
        exceptions=[{"rule": "unauthorized_policy_change", "approved_by": "builder"}],
    )
    assert res.status == QualityStatus.BLOCKED.value
    rules = {f.rule for f in res.new_findings}
    assert "unauthorized_policy_change" in rules
    assert "required_test_removed" in rules


def test_09_baseline_manipulation_detected(tmp_path, evidence_env):
    repo = _init_git_repo(tmp_path / "repo9", {
        "pyproject.toml": "[project]\nname='sample'\n",
        "app.py": "def ok() -> int:\n    return 1\n",
    })
    out_dir = repo / ".orchestrator" / "output" / "job-9"
    capture_baseline(repo, "job-9", output_dir=out_dir)

    local_baseline = out_dir / "quality_baseline.json"
    data = json.loads(local_baseline.read_text(encoding="utf-8"))
    data["baseline_commit"] = "deadbeef"
    local_baseline.write_text(json.dumps(data), encoding="utf-8")

    loaded, err = load_baseline(repo, "job-9", output_dir=out_dir)
    assert loaded is None
    assert err is not None
    res = evaluate_candidate(repo, "job-9", output_dir=out_dir)
    assert res.status == QualityStatus.BLOCKED.value


def test_10_generated_and_vendored_code_excluded(tmp_path, evidence_env):
    repo = _init_git_repo(tmp_path / "repo10", {
        "pyproject.toml": "[project]\nname='sample'\n",
        "app.py": "def ok() -> int:\n    return 1\n",
    })
    out_dir = repo / ".orchestrator" / "output" / "job-10"
    capture_baseline(repo, "job-10", output_dir=out_dir)

    (repo / "node_modules" / "pkg").mkdir(parents=True)
    (repo / "node_modules" / "pkg" / "bad.py").write_text("def broken(:\n", encoding="utf-8")
    (repo / "schema.generated.py").write_text("def broken(:\n", encoding="utf-8")
    res = evaluate_candidate(repo, "job-10", output_dir=out_dir)
    assert res.status == QualityStatus.PASSED.value


def test_11_resume_preserves_baseline_and_12_post_verification_edit_invalidates(tmp_path, evidence_env):
    repo = _init_git_repo(tmp_path / "repo11", {
        "pyproject.toml": "[project]\nname='sample'\n",
        "app.py": "def ok() -> int:\n    return 1\n",
    })
    start_commit = _git(repo, "rev-parse", "HEAD")
    out_dir = repo / ".orchestrator" / "output" / "job-11"
    b1 = capture_baseline(repo, "job-11", output_dir=out_dir)

    # Simulate failed attempt committed on branch, then resume
    (repo / "app.py").write_text("def broken(:\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "failed attempt")

    b2 = capture_baseline(repo, "job-11", output_dir=out_dir)
    assert b2.baseline_commit == start_commit == b1.baseline_commit

    # Fix and verify
    (repo / "app.py").write_text("def ok() -> int:\n    return 2\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "clean fix")
    res_ok = evaluate_candidate(repo, "job-11", output_dir=out_dir)
    assert res_ok.status == QualityStatus.PASSED.value
    assert is_result_valid_for_repo(repo, res_ok.to_dict())

    # Code changed after verification -> invalidated
    (repo / "app.py").write_text("def broken(:\n", encoding="utf-8")
    assert not is_result_valid_for_repo(repo, res_ok.to_dict())

    # Web merge action re-evaluates and blocks!
    jobs_dir = repo / ".orchestrator" / "jobs"
    jobs_dir.mkdir(parents=True, exist_ok=True)
    job_path = jobs_dir / "job-11.json"
    job_data = {
        "job_id": "job-11",
        "status": "review-needed",
        "type": "feature",
        "pr_number": 42,
        "quality_result": res_ok.to_dict(),
    }
    job_path.write_text(json.dumps(job_data), encoding="utf-8")
    from orchestrator.web.jobs import get_job
    loaded_job = get_job(repo, "job-11")
    with pytest.raises(ValueError, match="blocked"):
        run_job_action(repo, "job-11", Operation.JOB_MERGE, {}, loaded_job["revision"])


def test_13_yolo_cannot_complete_with_blocking_finding_and_14_cli_web_parity(tmp_path, evidence_env):
    import worker_run

    repo = _init_git_repo(tmp_path / "repo13", {
        "pyproject.toml": "[project]\nname='sample'\n",
        "app.py": "def ok() -> int:\n    return 1\n",
    })
    jobs_dir = repo / ".orchestrator" / "jobs" / "inbox"
    out_root = repo / ".orchestrator" / "output"
    jobs_dir.mkdir(parents=True, exist_ok=True)
    job_path = jobs_dir / "job-13.json"
    job_path.write_text(json.dumps({
        "job_id": "job-13",
        "title": "YOLO blocking test",
        "type": "feature",
        "status": "scheduled",
        "issue_number": 99,
        "builder": "codex",
        "reviewer": "gemini",
        "yolo": True,
        "is_yolo": True,
        "plan": {"summary": "Test", "likely_files": ["app.py"]},
    }), encoding="utf-8")

    def fake_builder(_jp, resume=False):
        (repo / "app.py").write_text("def broken(:\n", encoding="utf-8")
        return True, True, out_root / "job-13" / "builder_summary.md", {"action": "patch", "summary": "Broken"}

    with patch.object(worker_run, "ROOT", repo), \
         patch.object(worker_run, "OUTPUT_DIR", out_root), \
         patch.object(worker_run, "prepare_git_branch", return_value=("ai/issue-99", "main")), \
         patch.object(worker_run, "update_issue_status"), \
         patch.object(worker_run, "gh_comment"), \
         patch.object(worker_run, "send_notifications"), \
         patch.object(worker_run, "run_builder", side_effect=fake_builder), \
         patch.object(worker_run, "open_or_update_pr") as mock_pr, \
         patch.object(worker_run, "get_repo_state", side_effect=[
             {"modified": [], "untracked": []},
             {"modified": ["app.py"], "untracked": []},
         ]), \
         patch.object(worker_run, "run_shell"):
        worker_run.execute_job(job_path)

    mock_pr.assert_not_called()
    saved = json.loads(job_path.read_text(encoding="utf-8"))
    assert saved["status"] == "human-needed"
    assert saved["quality_result"]["status"] == QualityStatus.BLOCKED.value

    # Web projection exposes the exact same authoritative evaluation
    projected = project_job(saved)
    assert projected["quality"]["banner"] == "Engineering quality needs attention"
    assert projected["quality"]["counts"]["blocking"] >= 1


def test_15_remote_dispatch_transfers_quality_evidence(tmp_path):
    import schedule_job

    job_dir = tmp_path / ".orchestrator" / "jobs" / "inbox"
    out_dir = tmp_path / ".orchestrator" / "output" / "job-15"
    job_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    job_path = job_dir / "job-15.json"
    job_path.write_text(json.dumps({"job_id": "job-15"}), encoding="utf-8")
    (out_dir / "quality_baseline.json").write_text("{}", encoding="utf-8")

    commands: list[list[str]] = []

    def fake_run(cmd, cwd=None, check=True, capture=True):
        commands.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    machine = {"name": "mac-mini", "execution_mode": "ssh", "repo_path": "/remote/repo", "ssh_target": "mini.local"}
    with patch.object(schedule_job, "verify_remote_worker_package", return_value=True), \
         patch.object(schedule_job, "get_local_git_state", return_value={"branch": "main"}), \
         patch.object(schedule_job, "sync_code_to_remote", return_value=True), \
         patch.object(schedule_job, "run", side_effect=fake_run):
        schedule_job.dispatch_job(job_path, machine, {}, dry_run=False)

    flat = [" ".join(c) for c in commands]
    assert any("quality_baseline.json" in s for s in flat)
    assert any("quality_result.json" in s for s in flat)


def test_16_multipart_job_evaluates_parts_and_integrated_result(tmp_path, evidence_env):
    import worker_run

    repo = _init_git_repo(tmp_path / "repo16", {
        "pyproject.toml": "[project]\nname='sample'\n",
        "a.py": "def a() -> int:\n    return 1\n",
        "b.py": "def b() -> int:\n    return 2\n",
    })
    jobs_dir = repo / ".orchestrator" / "jobs" / "inbox"
    out_root = repo / ".orchestrator" / "output"
    jobs_dir.mkdir(parents=True, exist_ok=True)
    job_path = jobs_dir / "job-16.json"
    job_path.write_text(json.dumps({
        "job_id": "job-16",
        "title": "Multipart feature",
        "type": "feature-plan",
        "approved": True,
        "status": "scheduled",
        "issue_number": 100,
        "builder": "codex",
        "reviewer": "gemini",
        "plan": {
            "summary": "Two tasks",
            "likely_files": ["a.py", "b.py"],
            "tasks": [
                {"title": "Task 1", "description": "Update a", "acceptance_criteria": [], "likely_files": ["a.py"]},
                {"title": "Task 2", "description": "Update b", "acceptance_criteria": [], "likely_files": ["b.py"]},
            ],
        },
    }), encoding="utf-8")

    call_idx = {"n": 0}

    def fake_builder(_jp, resume=False):
        call_idx["n"] += 1
        if call_idx["n"] == 1:
            (repo / "a.py").write_text("def a() -> int:\n    return 10\n", encoding="utf-8")
        else:
            (repo / "b.py").write_text("def b() -> int:\n    return 20\n", encoding="utf-8")
        return True, True, out_root / "job-16" / "builder_summary.md", {"action": "patch", "summary": "Done"}

    with patch.object(worker_run, "ROOT", repo), \
         patch.object(worker_run, "OUTPUT_DIR", out_root), \
         patch.object(worker_run, "prepare_git_branch", return_value=("ai/issue-100", "main")), \
         patch.object(worker_run, "update_issue_status"), \
         patch.object(worker_run, "gh_comment"), \
         patch.object(worker_run, "send_notifications"), \
         patch.object(worker_run, "run_builder", side_effect=fake_builder), \
         patch.object(worker_run, "open_or_update_pr", return_value=(77, "https://example/pr/77")), \
         patch.object(worker_run, "get_repo_state", side_effect=[
             {"modified": [], "untracked": []},
             {"modified": ["a.py"], "untracked": []},
             {"modified": ["a.py", "b.py"], "untracked": []},
             {"modified": ["a.py", "b.py"], "untracked": []},
         ]), \
         patch.object(worker_run, "run_shell"):
        worker_run.execute_job(job_path)

    saved = json.loads(job_path.read_text(encoding="utf-8"))
    assert saved["status"] == "review-needed"
    assert len(saved["quality_part_results"]) == 2
    assert len(saved["quality_result"]["part_results"]) == 2
    assert saved["quality_result"]["status"] in {QualityStatus.PASSED.value, QualityStatus.ADVISORY.value}


def test_orchestrator_self_exercises_quality_gate(tmp_path, evidence_env):
    out_dir = tmp_path / "self_eval"
    baseline = capture_baseline(ROOT, "self-check", output_dir=out_dir)
    assert baseline.baseline_commit != "NO_COMMIT"
    result = evaluate_candidate(ROOT, "self-check", output_dir=out_dir)
    assert result.status in {QualityStatus.PASSED.value, QualityStatus.ADVISORY.value}
    summary = summarize_quality_result(result)
    assert summary is not None
    expected_banner = "Engineering quality passed" if result.status == QualityStatus.PASSED.value else "Engineering quality needs attention"
    assert summary["banner"] == expected_banner


def test_reviewer_edge_cases_tamper_untracked_collision_and_approver(tmp_path, evidence_env):
    repo = _init_git_repo(tmp_path / "repo_edge", {
        "pyproject.toml": "[project]\nname='sample'\n",
        "app.py": "x = 1  # noqa: E501\n",
    })
    out_dir = repo / ".orchestrator" / "output" / "job-edge"
    capture_baseline(repo, "job-edge", output_dir=out_dir)

    # 1. Duplicate identical suppression in same file is detected as newly_introduced
    (repo / "app.py").write_text("x = 1  # noqa: E501\ny = 2  # noqa: E501\n", encoding="utf-8")
    res_dup = evaluate_candidate(repo, "job-edge", output_dir=out_dir)
    assert any(f.rule == "inline_analyzer_suppression" for f in res_dup.new_findings)

    # 2. Untracked file edit invalidates result
    untracked = repo / "extra.py"
    untracked.write_text("def ok() -> int:\n    return 1\n", encoding="utf-8")
    res_ut = evaluate_candidate(repo, "job-edge", output_dir=out_dir)
    assert is_result_valid_for_repo(repo, res_ut.to_dict())
    untracked.write_text("def ok() -> int:\n    return 2\n", encoding="utf-8")
    assert not is_result_valid_for_repo(repo, res_ut.to_dict())

    # 3. Model name cannot approve an exception; human can
    (repo / "ruff.toml").write_text("line-length = 120\n", encoding="utf-8")
    res_codex = evaluate_candidate(
        repo, "job-edge", output_dir=out_dir,
        exceptions=[{"rule": "unauthorized_policy_change", "approved_by": "codex"}],
    )
    assert res_codex.status == QualityStatus.BLOCKED.value
    res_human = evaluate_candidate(
        repo, "job-edge", output_dir=out_dir,
        exceptions=[{"rule": "unauthorized_policy_change", "approved_by": "human"}],
    )
    assert not any(f.rule == "unauthorized_policy_change" for f in res_human.new_findings)

    # 4. capture_baseline refuses to overwrite tampered baseline
    local_bl = out_dir / "quality_baseline.json"
    bl_data = json.loads(local_bl.read_text(encoding="utf-8"))
    bl_data["baseline_commit"] = "tampered"
    local_bl.write_text(json.dumps(bl_data), encoding="utf-8")
    with pytest.raises(ValueError, match="Refusing to overwrite"):
        capture_baseline(repo, "job-edge", output_dir=out_dir)
