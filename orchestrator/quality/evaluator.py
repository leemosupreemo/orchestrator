from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from orchestrator.project_config import user_state_dir
from .analyzers import (
    run_duplication_and_suppression_check,
    run_external_analyzer,
    run_python_ast_metrics,
)
from .architecture import run_architecture_fitness_checks
from .contracts import (
    AnalyzerAvailability,
    AnalyzerExecutionOutcome,
    AnalyzerStatus,
    Finding,
    FindingClassification,
    InterventionLevel,
    POLICY_VERSION,
    Provenance,
    QualityBaseline,
    QualityResult,
    QualityStatus,
)
from .discovery import (
    POLICY_CONFIG_FILES,
    ProjectQualityContext,
    discover_project_quality,
    is_excluded_path,
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _git_output(root: Path, *args: str) -> str:
    try:
        res = subprocess.run(["git", *args], cwd=str(root), capture_output=True, text=True, timeout=10, check=False)
        if res.returncode == 0:
            return res.stdout.strip()
    except Exception:
        pass
    return ""


def get_head_commit(root: Path) -> str:
    return _git_output(root, "rev-parse", "HEAD") or "NO_COMMIT"


def get_repo_tree_hash(root: Path) -> str:
    """Compute an immutable identity hash for HEAD + working tree + untracked file contents."""
    head = get_head_commit(root)
    status = _git_output(root, "status", "--porcelain")
    diff = _git_output(root, "diff", "HEAD")
    untracked_hashes: list[str] = []
    for line in status.splitlines():
        if line.startswith("?? "):
            rel = line[3:].strip()
            if not is_excluded_path(rel):
                p = root / rel
                if p.is_file():
                    try:
                        untracked_hashes.append(f"{rel}:{hashlib.sha256(p.read_bytes()).hexdigest()[:16]}")
                    except Exception:
                        pass
    payload = f"{head}\n{status}\n{diff}\n{','.join(sorted(untracked_hashes))}".encode("utf-8", errors="replace")
    return hashlib.sha256(payload).hexdigest()[:24]


def _architecture_version(root: Path) -> str:
    for rel in (".orchestrator/architecture.json", "docs/architecture.md"):
        p = root / rel
        if p.is_file():
            return hashlib.sha256(p.read_bytes()).hexdigest()[:16]
    return "none"


def _policy_snapshot(root: Path) -> dict[str, str]:
    snapshot: dict[str, str] = {}
    for rel in POLICY_CONFIG_FILES:
        p = root / rel
        if p.is_file():
            snapshot[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    return snapshot


def trusted_evidence_dir(repo_root: Path, job_id: str) -> Path:
    """Return an evidence directory outside the writable worktree.

    Security boundary: local automation running under the same OS user is not
    isolated from all local files, so storing evidence outside the worktree
    plus verifying SHA-256 integrity detects accidental/agent worktree edits
    but is not a kernel-level sandbox against the same OS user.
    """
    override = os.environ.get("ORCHESTRATOR_EVIDENCE_DIR")
    base = Path(override).expanduser() if override else (user_state_dir() / "quality_evidence")
    repo_hash = hashlib.sha256(str(repo_root.resolve()).encode("utf-8")).hexdigest()[:12]
    safe_job = "".join(c if c.isalnum() or c in "-_." else "_" for c in job_id)[:80]
    return base / repo_hash / safe_job


def _compute_baseline_integrity_hash(data: dict[str, Any]) -> str:
    clone = dict(data)
    clone.pop("integrity_hash", None)
    canonical = json.dumps(clone, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def _run_analyzers(ctx: ProjectQualityContext, scope_files: list[str] | None = None) -> tuple[list[AnalyzerStatus], list[Finding], dict[str, Any]]:
    statuses: list[AnalyzerStatus] = []
    findings: list[Finding] = []
    measurements: dict[str, Any] = {}

    if "python" in ctx.languages:
        st, f_list, meas = run_python_ast_metrics(ctx, scope_files=scope_files)
        statuses.append(st)
        findings.extend(f_list)
        measurements["python_ast_metrics"] = meas

    dup_st, dup_findings, dup_meas = run_duplication_and_suppression_check(ctx, scope_files=scope_files)
    statuses.append(dup_st)
    findings.extend(dup_findings)
    measurements["git_diff_duplication"] = dup_meas

    for tool in ctx.tools:
        if tool.name in {"python_ast_metrics", "git_diff_duplication"}:
            continue
        st, f_list = run_external_analyzer(tool, ctx, scope_files=scope_files)
        statuses.append(st)
        findings.extend(f_list)

    arch_st, arch_findings = run_architecture_fitness_checks(ctx.repo_root, scope_files=scope_files)
    statuses.append(arch_st)
    findings.extend(arch_findings)

    return statuses, findings, measurements


def load_baseline(repo_root: Path, job_id: str, output_dir: Path | None = None) -> tuple[QualityBaseline | None, str | None]:
    """Load and verify the baseline. Returns (baseline, error_reason)."""
    repo_root = repo_root.resolve()
    trusted_path = trusted_evidence_dir(repo_root, job_id) / "baseline.json"
    local_path = (output_dir / "quality_baseline.json") if output_dir else None

    candidates = [p for p in (trusted_path, local_path) if p and p.is_file()]
    if not candidates:
        return None, "Quality baseline evidence is missing and could not be reconstructed."

    loaded: list[tuple[Path, dict[str, Any]]] = []
    for p in candidates:
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return None, f"Quality baseline file {p.name} is corrupted or unreadable."
        expected_hash = raw.get("integrity_hash", "")
        actual_hash = _compute_baseline_integrity_hash(raw)
        if not expected_hash or expected_hash != actual_hash:
            return None, f"Quality baseline integrity check failed ({p.name} was modified)."
        loaded.append((p, raw))

    if len(loaded) == 2:
        if loaded[0][1].get("integrity_hash") != loaded[1][1].get("integrity_hash"):
            return None, "Local quality baseline diverges from trusted baseline evidence."

    return QualityBaseline.from_dict(loaded[0][1]), None


def capture_baseline(
    repo_root: Path,
    job_id: str,
    output_dir: Path | None = None,
    *,
    force: bool = False,
    which_fn=shutil.which,
) -> QualityBaseline:
    """Capture baseline against the job's actual starting worktree and commit."""
    repo_root = repo_root.resolve()
    if not force:
        existing, err = load_baseline(repo_root, job_id, output_dir=output_dir)
        if existing is not None and err is None:
            return existing
        trusted_path = trusted_evidence_dir(repo_root, job_id) / "baseline.json"
        local_path = (output_dir / "quality_baseline.json") if output_dir else None
        if err is not None and (trusted_path.exists() or (local_path is not None and local_path.exists())):
            raise ValueError(f"Refusing to overwrite tampered or unreadable baseline: {err}")

    ctx = discover_project_quality(repo_root, which_fn=which_fn)
    statuses, findings, measurements = _run_analyzers(ctx, scope_files=None)

    unavailable = [s.name for s in statuses if s.availability == AnalyzerAvailability.CONFIGURED_UNAVAILABLE.value]
    unsupported = [s.name for s in statuses if s.availability == AnalyzerAvailability.UNSUPPORTED.value]

    baseline = QualityBaseline(
        job_id=job_id,
        repo_root=str(repo_root),
        baseline_commit=get_head_commit(repo_root),
        baseline_tree_hash=get_repo_tree_hash(repo_root),
        policy_version=POLICY_VERSION,
        architecture_version=_architecture_version(repo_root),
        captured_at=_now_iso(),
        scope=[],
        analyzers=statuses,
        findings=findings,
        measurements=measurements,
        policy_snapshot=_policy_snapshot(repo_root),
        unavailable_checks=unavailable,
        unsupported_checks=unsupported,
    )
    payload = baseline.to_dict()
    payload["integrity_hash"] = _compute_baseline_integrity_hash(payload)
    baseline.integrity_hash = payload["integrity_hash"]

    _write_json_atomic(trusted_evidence_dir(repo_root, job_id) / "baseline.json", payload)
    if output_dir is not None:
        _write_json_atomic(output_dir / "quality_baseline.json", payload)
    return baseline


def _changed_files_since(root: Path, baseline_commit: str) -> list[str]:
    changed: set[str] = set()
    if baseline_commit and baseline_commit != "NO_COMMIT":
        out = _git_output(root, "diff", "--name-only", baseline_commit)
        for line in out.splitlines():
            if line.strip():
                changed.add(line.strip())
    porcelain = _git_output(root, "status", "--porcelain")
    for line in porcelain.splitlines():
        if len(line) >= 4:
            changed.add(line[3:].strip())
    return sorted(changed)


def _deleted_test_files(root: Path, baseline_commit: str) -> list[str]:
    if not baseline_commit or baseline_commit == "NO_COMMIT":
        return []
    out = _git_output(root, "diff", "--name-status", baseline_commit)
    deleted: list[str] = []
    for line in out.splitlines():
        parts = line.split("\t", 1)
        if len(parts) == 2 and parts[0].startswith("D"):
            path = parts[1].strip()
            name = Path(path).name.lower()
            if path.startswith("tests/") or "test_" in name or "_test." in name or "tests." in name:
                deleted.append(path)
    return deleted


def _is_authorized_approver(approved_by: Any) -> bool:
    val = str(approved_by or "").strip().lower()
    if not val:
        return False
    if val in {"human", "user", "operator", "admin", "architect_human"}:
        return True
    return val.startswith("human:") and len(val) > len("human:")


def _has_valid_exception(finding: Finding, exceptions: list[dict[str, Any]]) -> bool:
    if finding.non_waivable:
        return False
    for exc in exceptions:
        if not isinstance(exc, dict):
            continue
        # An LLM/builder cannot self-approve its own exception to a blocking rule.
        if not _is_authorized_approver(exc.get("approved_by")):
            continue
        if exc.get("finding_id") == finding.finding_id or exc.get("rule") == finding.rule:
            return True
    return False


def _detect_policy_tampering(
    root: Path,
    baseline: QualityBaseline,
    exceptions: list[dict[str, Any]],
) -> list[Finding]:
    tamper_findings: list[Finding] = []
    current_snapshot = _policy_snapshot(root)
    authorized_policy_change = any(
        isinstance(e, dict) and e.get("rule") == "unauthorized_policy_change"
        and _is_authorized_approver(e.get("approved_by"))
        for e in exceptions
    )
    if not authorized_policy_change:
        all_keys = sorted(set(baseline.policy_snapshot) | set(current_snapshot))
        for rel in all_keys:
            old_h = baseline.policy_snapshot.get(rel)
            new_h = current_snapshot.get(rel)
            if old_h != new_h:
                ident = f"policy_guard:modified:{rel}"
                tamper_findings.append(Finding(
                    finding_id=hashlib.sha256(ident.encode("utf-8")).hexdigest()[:16],
                    identity_key=ident,
                    rule="unauthorized_policy_change",
                    tool="policy_guard",
                    severity="critical",
                    level=InterventionLevel.BLOCKING.value,
                    file=rel,
                    line=1,
                    evidence=f"Policy/analyzer config {rel} changed relative to baseline.",
                    provenance=Provenance.DETERMINISTIC.value,
                    classification=FindingClassification.NEWLY_INTRODUCED.value,
                    explanation=f"Quality or analyzer configuration '{rel}' was modified without separate authorization.",
                    recommended_action="Revert unauthorized changes to quality/analyzer configuration or obtain authorized policy approval.",
                    non_waivable=True,
                ))

    deleted_tests = _deleted_test_files(root, baseline.baseline_commit)
    for rel in deleted_tests:
        ident = f"policy_guard:deleted_test:{rel}"
        tamper_findings.append(Finding(
            finding_id=hashlib.sha256(ident.encode("utf-8")).hexdigest()[:16],
            identity_key=ident,
            rule="required_test_removed",
            tool="policy_guard",
            severity="critical",
            level=InterventionLevel.BLOCKING.value,
            file=rel,
            line=1,
            evidence=f"Test file {rel} was deleted.",
            provenance=Provenance.DETERMINISTIC.value,
            classification=FindingClassification.NEWLY_INTRODUCED.value,
            explanation=f"Existing test file '{rel}' was removed.",
            recommended_action="Restore the deleted test file or obtain explicit authorization.",
            non_waivable=True,
        ))
    return tamper_findings


def evaluate_candidate(
    repo_root: Path,
    job_id: str,
    output_dir: Path | None = None,
    *,
    scope_files: list[str] | None = None,
    exceptions: list[dict[str, Any]] | None = None,
    which_fn=shutil.which,
    part_results: list[dict[str, Any]] | None = None,
) -> QualityResult:
    """Authoritative quality evaluation comparing candidate code against captured baseline."""
    repo_root = repo_root.resolve()
    exceptions = list(exceptions or [])
    evaluated_commit = get_head_commit(repo_root)
    evaluated_tree = get_repo_tree_hash(repo_root)

    baseline, baseline_err = load_baseline(repo_root, job_id, output_dir=output_dir)
    if baseline is None:
        is_tampered = bool(baseline_err and ("integrity" in baseline_err.lower() or "diverges" in baseline_err.lower()))
        status = QualityStatus.BLOCKED.value if is_tampered else QualityStatus.INCOMPLETE.value
        incomplete_finding = Finding(
            finding_id=hashlib.sha256(f"baseline_error:{job_id}".encode("utf-8")).hexdigest()[:16],
            identity_key=f"baseline_guard:{job_id}",
            rule="baseline_integrity_violation" if is_tampered else "missing_baseline",
            tool="policy_guard",
            severity="critical" if is_tampered else "error",
            level=InterventionLevel.BLOCKING.value,
            file=".orchestrator",
            evidence=baseline_err or "Missing baseline",
            provenance=Provenance.DETERMINISTIC.value,
            classification=FindingClassification.NEWLY_INTRODUCED.value,
            explanation=baseline_err or "Baseline evidence missing.",
            recommended_action="Re-establish an authorized baseline or investigate baseline tampering.",
            non_waivable=True,
        )
        res = QualityResult(
            status=status,
            headline="Engineering quality check blocked (baseline tampered)" if is_tampered else "Engineering quality check incomplete",
            baseline_commit="UNKNOWN",
            evaluated_commit=evaluated_commit,
            evaluated_tree_hash=evaluated_tree,
            policy_version=POLICY_VERSION,
            evaluated_at=_now_iso(),
            new_findings=[incomplete_finding] if is_tampered else [],
            incomplete_reasons=[baseline_err or "Baseline missing"],
            recommended_remediation=[incomplete_finding.recommended_action],
        )
        _persist_result(repo_root, job_id, res, output_dir)
        return res

    ctx = discover_project_quality(repo_root, which_fn=which_fn)
    changed = _changed_files_since(repo_root, baseline.baseline_commit)
    non_excluded_changed = [f for f in changed if not is_excluded_path(f, ctx.excluded_dirs, ctx.excluded_globs)]

    eval_scope = scope_files
    statuses, current_findings, _meas = _run_analyzers(ctx, scope_files=eval_scope)

    tamper_findings = _detect_policy_tampering(repo_root, baseline, exceptions)

    baseline_groups: dict[str, list[Finding]] = {}
    for f in baseline.findings:
        if f.identity_key:
            baseline_groups.setdefault(f.identity_key, []).append(f)

    current_groups: dict[str, list[Finding]] = {}
    for f in current_findings:
        if f.identity_key:
            current_groups.setdefault(f.identity_key, []).append(f)

    new_findings: list[Finding] = list(tamper_findings)
    worsened_findings: list[Finding] = []
    existing_relevant_debt: list[Finding] = []
    improved_findings: list[Finding] = []
    resolved_findings: list[Finding] = []

    changed_set = set(non_excluded_changed)
    level_rank = {
        InterventionLevel.ADVISORY.value: 1,
        InterventionLevel.REMEDIATION_REQUIRED.value: 2,
        InterventionLevel.BLOCKING.value: 3,
    }

    for key, cur_list in current_groups.items():
        prev_list = baseline_groups.get(key, [])
        for idx, cur in enumerate(cur_list):
            if idx >= len(prev_list):
                cur.classification = FindingClassification.NEWLY_INTRODUCED.value
                new_findings.append(cur)
                continue
            prev = prev_list[idx]
            if level_rank.get(cur.level, 0) > level_rank.get(prev.level, 0):
                cur.classification = FindingClassification.WORSENED.value
                worsened_findings.append(cur)
                continue
            if cur.metric_value is not None and prev.metric_value is not None:
                if cur.metric_value > prev.metric_value * 1.2 and (cur.metric_value - prev.metric_value) >= 2:
                    cur.classification = FindingClassification.WORSENED.value
                    worsened_findings.append(cur)
                    continue
                if cur.metric_value < prev.metric_value * 0.8 and (prev.metric_value - cur.metric_value) >= 2:
                    cur.classification = FindingClassification.IMPROVED.value
                    improved_findings.append(cur)
                    continue
            cur.classification = FindingClassification.EXISTING_UNCHANGED.value
            if not changed_set or cur.file in changed_set:
                existing_relevant_debt.append(cur)

    for key, prev_list in baseline_groups.items():
        cur_len = len(current_groups.get(key, []))
        for prev in prev_list[cur_len:]:
            if eval_scope is None or prev.file in eval_scope:
                prev_copy = Finding.from_dict(prev.to_dict())
                prev_copy.classification = FindingClassification.RESOLVED.value
                resolved_findings.append(prev_copy)

    incomplete_reasons: list[str] = []
    for st in statuses:
        if st.required and st.outcome not in {
            AnalyzerExecutionOutcome.OK.value,
            AnalyzerExecutionOutcome.VIOLATION.value,
        }:
            incomplete_reasons.append(f"Required analyzer '{st.name}' {st.outcome}: {st.message or 'unavailable or not configured'}")

    actionable = [f for f in new_findings + worsened_findings if not _has_valid_exception(f, exceptions)]
    has_blocking = any(f.level == InterventionLevel.BLOCKING.value for f in actionable)
    has_remediation = any(f.level == InterventionLevel.REMEDIATION_REQUIRED.value for f in actionable)
    has_advisory = any(f.level == InterventionLevel.ADVISORY.value for f in actionable)

    if has_blocking:
        status = QualityStatus.BLOCKED.value
        headline = "Engineering quality gate blocked"
    elif incomplete_reasons:
        status = QualityStatus.INCOMPLETE.value
        headline = "Engineering quality check incomplete"
    elif has_remediation:
        status = QualityStatus.REMEDIATION_REQUIRED.value
        headline = "Engineering quality remediation required"
    elif has_advisory:
        status = QualityStatus.ADVISORY.value
        headline = "Engineering quality passed with advisories"
    else:
        status = QualityStatus.PASSED.value
        headline = "Engineering quality passed"

    remediation = list(dict.fromkeys(f.recommended_action for f in actionable if f.recommended_action))
    result = QualityResult(
        status=status,
        headline=headline,
        baseline_commit=baseline.baseline_commit,
        evaluated_commit=evaluated_commit,
        evaluated_tree_hash=evaluated_tree,
        policy_version=POLICY_VERSION,
        evaluated_at=_now_iso(),
        analyzer_coverage=statuses,
        new_findings=new_findings,
        worsened_findings=worsened_findings,
        existing_relevant_debt=existing_relevant_debt,
        improved_findings=improved_findings,
        resolved_findings=resolved_findings,
        exceptions=exceptions,
        recommended_remediation=remediation,
        scope=non_excluded_changed,
        part_results=list(part_results or []),
        incomplete_reasons=incomplete_reasons,
    )
    _persist_result(repo_root, job_id, result, output_dir)
    return result


def _persist_result(repo_root: Path, job_id: str, result: QualityResult, output_dir: Path | None) -> None:
    payload = result.to_dict()
    _write_json_atomic(trusted_evidence_dir(repo_root, job_id) / "quality_result.json", payload)
    if output_dir is not None:
        _write_json_atomic(output_dir / "quality_result.json", payload)


def is_result_valid_for_repo(repo_root: Path, result_data: dict[str, Any] | None) -> bool:
    """Return True only if the quality result matches the exact current repository state."""
    if not result_data or not isinstance(result_data, dict):
        return False
    evaluated_commit = result_data.get("evaluated_commit")
    evaluated_tree = result_data.get("evaluated_tree_hash")
    if not evaluated_commit or not evaluated_tree:
        return False
    return (
        evaluated_commit == get_head_commit(repo_root)
        and evaluated_tree == get_repo_tree_hash(repo_root)
    )


def verify_quality_gate_for_completion(
    repo_root: Path,
    job: dict[str, Any],
    output_dir: Path | None = None,
) -> dict[str, Any] | None:
    """Authoritative completion/merge gate shared by web and CLI.

    Returns the verified quality_result dict (updating job['quality_result'] if
    re-evaluated), or None only for legacy jobs with no quality_result and no
    baseline evidence on disk. Raises ValueError if the gate blocks or is incomplete.
    """
    job_id = str(job.get("job_id", ""))
    out_dir = output_dir or (repo_root / ".orchestrator" / "output" / job_id)
    existing = job.get("quality_result")
    baseline, baseline_err = load_baseline(repo_root, job_id, output_dir=out_dir)

    missing_only = baseline_err == "Quality baseline evidence is missing and could not be reconstructed."
    if existing is None and baseline is None and (baseline_err is None or missing_only):
        return None

    if existing is None or not is_result_valid_for_repo(repo_root, existing):
        refreshed = evaluate_candidate(
            repo_root,
            job_id,
            output_dir=out_dir,
            exceptions=job.get("quality_exceptions"),
            part_results=job.get("quality_part_results"),
        )
        existing = refreshed.to_dict()
        job["quality_result"] = existing

    status = existing.get("status")
    if status in {
        QualityStatus.BLOCKED.value,
        QualityStatus.REMEDIATION_REQUIRED.value,
        QualityStatus.INCOMPLETE.value,
    }:
        raise ValueError(existing.get("headline") or f"Engineering quality gate status is {status}")
    return existing
