from __future__ import annotations

import ast
import hashlib
import json
import re
import subprocess
import time
from pathlib import Path
from typing import Any

from .contracts import (
    AnalyzerAvailability,
    AnalyzerExecutionOutcome,
    AnalyzerStatus,
    Finding,
    InterventionLevel,
    Provenance,
)
from .discovery import DiscoveredTool, ProjectQualityContext, is_excluded_path


DEFAULT_TIMEOUT_SECONDS = 30

SUPPRESSION_MARKERS = (
    "# noqa",
    "# type: ignore",
    "# pylint: disable=",
    "eslint-disable",
    "swiftlint:disable",
)


def _stable_finding_id(identity_key: str) -> str:
    return hashlib.sha256(identity_key.encode("utf-8")).hexdigest()[:16]


def _collect_source_files(root: Path, ctx: ProjectQualityContext, scope_files: list[str] | None = None) -> list[Path]:
    if scope_files is not None:
        result: list[Path] = []
        for rel in scope_files:
            if is_excluded_path(rel, ctx.excluded_dirs, ctx.excluded_globs):
                continue
            p = root / rel
            if p.is_file():
                result.append(p)
        return sorted(result)

    files: list[Path] = []
    for p in root.rglob("*"):
        if not p.is_file():
            continue
        rel = p.relative_to(root)
        if is_excluded_path(rel, ctx.excluded_dirs, ctx.excluded_globs):
            continue
        files.append(p)
    return sorted(files)


def _cyclomatic_complexity(node: ast.AST) -> int:
    complexity = 1
    for child in ast.walk(node):
        if isinstance(child, (ast.If, ast.While, ast.For, ast.AsyncFor, ast.ExceptHandler, ast.With, ast.AsyncWith, ast.Assert)):
            complexity += 1
        elif isinstance(child, ast.BoolOp):
            complexity += max(0, len(child.values) - 1)
        elif isinstance(child, ast.comprehension):
            complexity += 1 + len(child.ifs)
        elif isinstance(child, ast.IfExp):
            complexity += 1
    return complexity


def _max_nesting_depth(node: ast.AST, depth: int = 0) -> int:
    best = depth
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.If, ast.While, ast.For, ast.AsyncFor, ast.With, ast.AsyncWith, ast.Try)):
            best = max(best, _max_nesting_depth(child, depth + 1))
        else:
            best = max(best, _max_nesting_depth(child, depth))
    return best


def _iter_functions(tree: ast.AST, prefix: str = "") -> list[tuple[str, ast.FunctionDef | ast.AsyncFunctionDef]]:
    items: list[tuple[str, ast.FunctionDef | ast.AsyncFunctionDef]] = []
    for child in ast.iter_child_nodes(tree):
        if isinstance(child, ast.ClassDef):
            cls_prefix = f"{prefix}.{child.name}" if prefix else child.name
            items.extend(_iter_functions(child, cls_prefix))
        elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            qual = f"{prefix}.{child.name}" if prefix else child.name
            items.append((qual, child))
            items.extend(_iter_functions(child, qual))
    return items


def run_python_ast_metrics(ctx: ProjectQualityContext, scope_files: list[str] | None = None) -> tuple[AnalyzerStatus, list[Finding], dict[str, Any]]:
    t0 = time.monotonic()
    root = ctx.repo_root
    py_files = [p for p in _collect_source_files(root, ctx, scope_files) if p.suffix == ".py"]
    findings: list[Finding] = []
    measurements: dict[str, Any] = {"files_scanned": len(py_files), "file_lines": {}, "max_complexity": 0, "total_lines": 0}
    thresholds = ctx.thresholds

    for path in py_files:
        rel = str(path.relative_to(root))
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        lines = text.splitlines()
        line_count = len(lines)
        measurements["file_lines"][rel] = line_count
        measurements["total_lines"] += line_count

        if line_count >= thresholds["file_lines_advisory"]:
            level = InterventionLevel.ADVISORY.value
            ident = f"python_ast_metrics:file_size:{rel}"
            findings.append(Finding(
                finding_id=_stable_finding_id(ident),
                identity_key=ident,
                rule="file_size_signal",
                tool="python_ast_metrics",
                severity="info",
                level=level,
                file=rel,
                line=1,
                evidence=f"{line_count} lines (signal threshold {thresholds['file_lines_advisory']})",
                provenance=Provenance.HEURISTIC.value,
                explanation=f"File {rel} has {line_count} lines; inspect cohesion and responsibility separation.",
                recommended_action="Check whether new responsibilities belong in a dedicated cohesive module.",
                metric_value=float(line_count),
            ))

        try:
            tree = ast.parse(text, filename=rel)
        except SyntaxError as exc:
            ident = f"python_ast_metrics:syntax_error:{rel}"
            findings.append(Finding(
                finding_id=_stable_finding_id(ident),
                identity_key=ident,
                rule="python_syntax_error",
                tool="python_ast_metrics",
                severity="error",
                level=InterventionLevel.BLOCKING.value,
                file=rel,
                line=exc.lineno or 1,
                evidence=str(exc.msg),
                provenance=Provenance.DETERMINISTIC.value,
                explanation=f"Python syntax error in {rel}: {exc.msg}",
                recommended_action="Fix the syntax error so the module parses cleanly.",
            ))
            continue

        for qualname, fn in _iter_functions(tree):
            end_line = getattr(fn, "end_lineno", fn.lineno) or fn.lineno
            fn_lines = max(1, end_line - fn.lineno + 1)
            cc = _cyclomatic_complexity(fn)
            nesting = _max_nesting_depth(fn)
            measurements["max_complexity"] = max(measurements["max_complexity"], cc)

            if cc > thresholds["cyclomatic_complexity_advisory"]:
                level = (
                    InterventionLevel.REMEDIATION_REQUIRED.value
                    if cc >= thresholds["cyclomatic_complexity_remediation"]
                    else InterventionLevel.ADVISORY.value
                )
                ident = f"python_ast_metrics:complexity:{rel}:{qualname}"
                findings.append(Finding(
                    finding_id=_stable_finding_id(ident),
                    identity_key=ident,
                    rule="cyclomatic_complexity",
                    tool="python_ast_metrics",
                    severity="warning" if level == InterventionLevel.REMEDIATION_REQUIRED.value else "info",
                    level=level,
                    file=rel,
                    line=fn.lineno,
                    symbol=qualname,
                    evidence=f"Cyclomatic complexity {cc} (threshold {thresholds['cyclomatic_complexity_advisory']})",
                    provenance=Provenance.DETERMINISTIC.value,
                    explanation=f"Function {qualname} in {rel} has cyclomatic complexity {cc}.",
                    recommended_action="Simplify branching or extract cohesive helper functions.",
                    metric_value=float(cc),
                ))

            if fn_lines >= thresholds["function_lines_advisory"]:
                level = (
                    InterventionLevel.REMEDIATION_REQUIRED.value
                    if fn_lines >= thresholds["function_lines_remediation"]
                    else InterventionLevel.ADVISORY.value
                )
                ident = f"python_ast_metrics:function_length:{rel}:{qualname}"
                findings.append(Finding(
                    finding_id=_stable_finding_id(ident),
                    identity_key=ident,
                    rule="function_length",
                    tool="python_ast_metrics",
                    severity="warning" if level == InterventionLevel.REMEDIATION_REQUIRED.value else "info",
                    level=level,
                    file=rel,
                    line=fn.lineno,
                    symbol=qualname,
                    evidence=f"{fn_lines} lines",
                    provenance=Provenance.HEURISTIC.value,
                    explanation=f"Function {qualname} in {rel} spans {fn_lines} lines.",
                    recommended_action="Consider decomposing long function into focused helpers.",
                    metric_value=float(fn_lines),
                ))

            if nesting > thresholds["nesting_depth_advisory"]:
                level = (
                    InterventionLevel.REMEDIATION_REQUIRED.value
                    if nesting >= thresholds["nesting_depth_remediation"]
                    else InterventionLevel.ADVISORY.value
                )
                ident = f"python_ast_metrics:nesting:{rel}:{qualname}"
                findings.append(Finding(
                    finding_id=_stable_finding_id(ident),
                    identity_key=ident,
                    rule="nesting_depth",
                    tool="python_ast_metrics",
                    severity="warning" if level == InterventionLevel.REMEDIATION_REQUIRED.value else "info",
                    level=level,
                    file=rel,
                    line=fn.lineno,
                    symbol=qualname,
                    evidence=f"Nesting depth {nesting}",
                    provenance=Provenance.DETERMINISTIC.value,
                    explanation=f"Function {qualname} in {rel} reaches nesting depth {nesting}.",
                    recommended_action="Use early returns or extract nested blocks.",
                    metric_value=float(nesting),
                ))

    duration_ms = int((time.monotonic() - t0) * 1000)
    has_blocking = any(f.level == InterventionLevel.BLOCKING.value for f in findings)
    status = AnalyzerStatus(
        name="python_ast_metrics",
        availability=AnalyzerAvailability.CONFIGURED_AVAILABLE.value,
        outcome=AnalyzerExecutionOutcome.VIOLATION.value if has_blocking else AnalyzerExecutionOutcome.OK.value,
        required="python" in ctx.languages,
        version="stdlib-ast",
        config_source="built-in",
        duration_ms=duration_ms,
    )
    return status, findings, measurements


def _normalized_lines(text: str) -> list[tuple[int, str]]:
    out: list[tuple[int, str]] = []
    for idx, raw in enumerate(text.splitlines(), start=1):
        stripped = raw.strip()
        if not stripped or stripped.startswith(("#", "//", "/*", "*")):
            continue
        if len(stripped) < 8:
            continue
        out.append((idx, " ".join(stripped.split())))
    return out


def run_duplication_and_suppression_check(ctx: ProjectQualityContext, scope_files: list[str] | None = None) -> tuple[AnalyzerStatus, list[Finding], dict[str, Any]]:
    t0 = time.monotonic()
    root = ctx.repo_root
    min_lines = int(ctx.thresholds.get("duplication_min_lines", 6))
    code_exts = {".py", ".ts", ".tsx", ".js", ".jsx", ".swift", ".go", ".rs", ".java", ".cs"}
    files = [p for p in _collect_source_files(root, ctx, scope_files) if p.suffix in code_exts]

    shingle_map: dict[str, list[tuple[str, int]]] = {}
    findings: list[Finding] = []
    total_norm_lines = 0
    dup_lines = 0

    for path in files:
        rel = str(path.relative_to(root))
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue

        # Suppression check
        for lineno, line in enumerate(text.splitlines(), start=1):
            lower = line.lower()
            for marker in SUPPRESSION_MARKERS:
                if marker in lower:
                    ident = f"git_diff_duplication:suppression:{rel}:{marker}:{line.strip()[:60]}"
                    findings.append(Finding(
                        finding_id=_stable_finding_id(ident),
                        identity_key=ident,
                        rule="inline_analyzer_suppression",
                        tool="git_diff_duplication",
                        severity="warning",
                        level=InterventionLevel.ADVISORY.value,
                        file=rel,
                        line=lineno,
                        evidence=line.strip()[:120],
                        provenance=Provenance.DETERMINISTIC.value,
                        explanation=f"Inline suppression '{marker}' found in {rel}.",
                        recommended_action="Fix the underlying issue or document why the suppression is justified.",
                    ))
                    break

        norm = _normalized_lines(text)
        total_norm_lines += len(norm)
        if len(norm) < min_lines:
            continue
        for i in range(0, len(norm) - min_lines + 1):
            block = "\n".join(item[1] for item in norm[i:i + min_lines])
            digest = hashlib.sha256(block.encode("utf-8")).hexdigest()[:16]
            shingle_map.setdefault(digest, []).append((rel, norm[i][0]))

    seen_pairs: set[tuple[str, str, str]] = set()
    seen_file_lines: set[tuple[str, str, int]] = set()
    for digest, locs in shingle_map.items():
        if len(locs) < 2:
            continue
        # Only report cross-location duplication (different files or separated by > min_lines)
        first_file, first_line = locs[0]
        for other_file, other_line in locs[1:]:
            if other_file == first_file and abs(other_line - first_line) < min_lines:
                continue
            pair_key = (min(first_file, other_file), max(first_file, other_file), digest)
            if pair_key in seen_pairs:
                continue
            # Merge overlapping consecutive shingles between the same file pair
            if any(f1 == first_file and f2 == other_file and abs(ln - other_line) <= 2 for f1, f2, ln in seen_file_lines):
                continue
            seen_pairs.add(pair_key)
            seen_file_lines.add((first_file, other_file, other_line))
            dup_lines += min_lines
            ident = f"git_diff_duplication:duplicate_block:{other_file}:{first_file}:{digest}"
            findings.append(Finding(
                finding_id=_stable_finding_id(ident),
                identity_key=ident,
                rule="duplicate_code_block",
                tool="git_diff_duplication",
                severity="warning",
                level=InterventionLevel.REMEDIATION_REQUIRED.value if len(seen_pairs) >= 2 else InterventionLevel.ADVISORY.value,
                file=other_file,
                line=other_line,
                evidence=f"Matches {min_lines}+ normalized lines in {first_file}:{first_line}",
                provenance=Provenance.HEURISTIC.value,
                explanation=f"Potential duplicated implementation in {other_file} matching {first_file}.",
                recommended_action="Reuse or extract a shared helper if these represent the same domain logic.",
                metric_value=float(min_lines),
            ))
            break

    dup_pct = (dup_lines / total_norm_lines * 100.0) if total_norm_lines > 0 else 0.0
    duration_ms = int((time.monotonic() - t0) * 1000)
    status = AnalyzerStatus(
        name="git_diff_duplication",
        availability=AnalyzerAvailability.CONFIGURED_AVAILABLE.value,
        outcome=AnalyzerExecutionOutcome.OK.value,
        required=False,
        version="1.0",
        config_source="built-in",
        duration_ms=duration_ms,
    )
    return status, findings, {"duplicate_blocks": len(seen_pairs), "duplication_pct": round(dup_pct, 2)}


def _run_external_tool(tool: DiscoveredTool, args: list[str], cwd: Path, timeout: int = DEFAULT_TIMEOUT_SECONDS) -> tuple[int | None, str, str, str | None]:
    """Run an approved external analyzer command with bounded timeout.

    Returns (returncode, stdout, stderr, outcome_override).
    """
    if not tool.executable:
        return None, "", "", AnalyzerExecutionOutcome.UNAVAILABLE.value
    try:
        res = subprocess.run(
            [tool.executable, *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return res.returncode, res.stdout or "", res.stderr or "", None
    except subprocess.TimeoutExpired:
        return None, "", f"{tool.name} timed out after {timeout}s", AnalyzerExecutionOutcome.TIMED_OUT.value
    except Exception as exc:
        return None, "", str(exc), AnalyzerExecutionOutcome.FAILED.value


def run_external_analyzer(tool: DiscoveredTool, ctx: ProjectQualityContext, scope_files: list[str] | None = None) -> tuple[AnalyzerStatus, list[Finding]]:
    t0 = time.monotonic()
    if tool.availability in {AnalyzerAvailability.NOT_APPLICABLE.value, AnalyzerAvailability.SUPPORTED_NOT_CONFIGURED.value, AnalyzerAvailability.UNSUPPORTED.value}:
        return AnalyzerStatus(
            name=tool.name,
            availability=tool.availability,
            outcome=AnalyzerExecutionOutcome.NOT_APPLICABLE.value,
            required=tool.required,
            version=tool.version,
            config_source=tool.config_source,
        ), []

    if tool.availability == AnalyzerAvailability.CONFIGURED_UNAVAILABLE.value:
        return AnalyzerStatus(
            name=tool.name,
            availability=tool.availability,
            outcome=AnalyzerExecutionOutcome.UNAVAILABLE.value,
            required=tool.required,
            config_source=tool.config_source,
            message=f"{tool.name} is configured ({tool.config_source}) but executable was not found.",
        ), []

    root = ctx.repo_root
    findings: list[Finding] = []
    outcome = AnalyzerExecutionOutcome.OK.value
    message = ""

    if tool.name == "ruff":
        targets = [f for f in (scope_files or ["."]) if f == "." or f.endswith(".py")]
        if not targets:
            return AnalyzerStatus(name="ruff", availability=tool.availability, outcome=AnalyzerExecutionOutcome.NOT_APPLICABLE.value, required=tool.required, version=tool.version, config_source=tool.config_source), []
        rc, out, err, err_outcome = _run_external_tool(tool, ["check", "--output-format", "json", *targets], root)
        if err_outcome:
            outcome = err_outcome
            message = err
        elif rc not in (0, 1):
            outcome = AnalyzerExecutionOutcome.FAILED.value
            message = err or out
        else:
            try:
                items = json.loads(out or "[]")
                for item in items:
                    rel = str(item.get("filename", ""))
                    if rel.startswith(str(root)):
                        rel = str(Path(rel).relative_to(root))
                    code = str(item.get("code", "RUFF"))
                    msg = str(item.get("message", ""))
                    line = (item.get("location") or {}).get("row")
                    ident = f"ruff:{code}:{rel}:{msg[:60]}"
                    findings.append(Finding(
                        finding_id=_stable_finding_id(ident),
                        identity_key=ident,
                        rule=code,
                        tool="ruff",
                        severity="error",
                        level=InterventionLevel.BLOCKING.value,
                        file=rel,
                        line=line,
                        evidence=msg,
                        provenance=Provenance.DETERMINISTIC.value,
                        explanation=f"Ruff {code}: {msg}",
                        recommended_action=f"Resolve Ruff rule {code} in {rel}.",
                    ))
                if findings:
                    outcome = AnalyzerExecutionOutcome.VIOLATION.value
            except json.JSONDecodeError:
                outcome = AnalyzerExecutionOutcome.UNREADABLE.value
                message = "Ruff produced unreadable JSON output."

    elif tool.name == "pyright":
        targets = [f for f in (scope_files or []) if f.endswith(".py")]
        args = ["--outputjson", *targets] if targets else ["--outputjson"]
        rc, out, err, err_outcome = _run_external_tool(tool, args, root)
        if err_outcome:
            outcome = err_outcome
            message = err
        elif rc not in (0, 1):
            outcome = AnalyzerExecutionOutcome.FAILED.value
            message = err or out
        else:
            try:
                payload = json.loads(out or "{}")
                for diag in payload.get("generalDiagnostics", []):
                    sev = diag.get("severity", "error")
                    if sev not in {"error", "warning"}:
                        continue
                    rel = str(diag.get("file", ""))
                    if rel.startswith(str(root)):
                        rel = str(Path(rel).relative_to(root))
                    rule = str(diag.get("rule") or "type_error")
                    msg = str(diag.get("message", ""))
                    line = ((diag.get("range") or {}).get("start") or {}).get("line", 0) + 1
                    ident = f"pyright:{rule}:{rel}:{msg[:60]}"
                    findings.append(Finding(
                        finding_id=_stable_finding_id(ident),
                        identity_key=ident,
                        rule=rule,
                        tool="pyright",
                        severity=sev,
                        level=InterventionLevel.BLOCKING.value if sev == "error" else InterventionLevel.ADVISORY.value,
                        file=rel,
                        line=line,
                        evidence=msg,
                        provenance=Provenance.DETERMINISTIC.value,
                        explanation=f"Pyright ({rule}): {msg}",
                        recommended_action=f"Fix type issue in {rel}.",
                    ))
                if any(f.level == InterventionLevel.BLOCKING.value for f in findings):
                    outcome = AnalyzerExecutionOutcome.VIOLATION.value
            except json.JSONDecodeError:
                outcome = AnalyzerExecutionOutcome.UNREADABLE.value
                message = "Pyright produced unreadable JSON output."

    elif tool.name == "eslint":
        targets = [f for f in (scope_files or ["."]) if f == "." or Path(f).suffix in {".js", ".jsx", ".ts", ".tsx", ".mjs"}]
        if not targets:
            return AnalyzerStatus(name="eslint", availability=tool.availability, outcome=AnalyzerExecutionOutcome.NOT_APPLICABLE.value, required=tool.required, version=tool.version, config_source=tool.config_source), []
        rc, out, err, err_outcome = _run_external_tool(tool, ["--format", "json", *targets], root)
        if err_outcome:
            outcome = err_outcome
            message = err
        elif rc not in (0, 1):
            outcome = AnalyzerExecutionOutcome.FAILED.value
            message = err or out
        else:
            try:
                files_out = json.loads(out or "[]")
                for f_entry in files_out:
                    rel = str(f_entry.get("filePath", ""))
                    if rel.startswith(str(root)):
                        rel = str(Path(rel).relative_to(root))
                    for m in f_entry.get("messages", []):
                        sev_num = m.get("severity", 1)
                        rule = str(m.get("ruleId") or "eslint")
                        msg = str(m.get("message", ""))
                        ident = f"eslint:{rule}:{rel}:{msg[:60]}"
                        findings.append(Finding(
                            finding_id=_stable_finding_id(ident),
                            identity_key=ident,
                            rule=rule,
                            tool="eslint",
                            severity="error" if sev_num == 2 else "warning",
                            level=InterventionLevel.BLOCKING.value if sev_num == 2 else InterventionLevel.ADVISORY.value,
                            file=rel,
                            line=m.get("line"),
                            evidence=msg,
                            provenance=Provenance.DETERMINISTIC.value,
                            explanation=f"ESLint ({rule}): {msg}",
                            recommended_action=f"Resolve ESLint rule {rule} in {rel}.",
                        ))
                if any(f.level == InterventionLevel.BLOCKING.value for f in findings):
                    outcome = AnalyzerExecutionOutcome.VIOLATION.value
            except json.JSONDecodeError:
                outcome = AnalyzerExecutionOutcome.UNREADABLE.value
                message = "ESLint produced unreadable JSON output."

    elif tool.name == "tsc":
        cfg = root / (tool.config_source or "tsconfig.json")
        rc, out, err, err_outcome = _run_external_tool(tool, ["--noEmit", "-p", str(cfg)], root)
        if err_outcome:
            outcome = err_outcome
            message = err
        elif rc not in (0, 1, 2):
            outcome = AnalyzerExecutionOutcome.FAILED.value
            message = err or out
        elif rc != 0:
            ts_re = re.compile(r"^(.+?)\((\d+),\d+\):\s*error\s+(TS\d+):\s*(.+)$")
            for line in (out + "\n" + err).splitlines():
                if "error TS" in line:
                    m = ts_re.match(line.strip())
                    if m:
                        rel_file, line_no, ts_code, msg = m.group(1), int(m.group(2)), m.group(3), m.group(4)
                        ident = f"tsc:{ts_code}:{rel_file}:{msg[:60]}"
                    else:
                        rel_file = tool.config_source or "tsconfig.json"
                        line_no = None
                        ts_code = "tsc_error"
                        msg = line.strip()
                        ident = f"tsc:{msg[:80]}"
                    findings.append(Finding(
                        finding_id=_stable_finding_id(ident),
                        identity_key=ident,
                        rule=ts_code,
                        tool="tsc",
                        severity="error",
                        level=InterventionLevel.BLOCKING.value,
                        file=rel_file,
                        line=line_no,
                        evidence=msg,
                        provenance=Provenance.DETERMINISTIC.value,
                        explanation=line.strip(),
                        recommended_action="Fix TypeScript compilation error.",
                    ))
            outcome = AnalyzerExecutionOutcome.VIOLATION.value if findings else AnalyzerExecutionOutcome.FAILED.value
            if not findings:
                message = (out or err).strip()[:300]

    elif tool.name == "swiftlint":
        rc, out, err, err_outcome = _run_external_tool(tool, ["lint", "--reporter", "json"], root)
        if err_outcome:
            outcome = err_outcome
            message = err
        elif rc not in (0, 2):
            outcome = AnalyzerExecutionOutcome.FAILED.value
            message = err or out
        else:
            try:
                items = json.loads(out or "[]")
                for item in items:
                    rel = str(item.get("file", ""))
                    if rel.startswith(str(root)):
                        rel = str(Path(rel).relative_to(root))
                    rule = str(item.get("rule_id") or "swiftlint")
                    sev = str(item.get("severity", "warning")).lower()
                    msg = str(item.get("reason", ""))
                    ident = f"swiftlint:{rule}:{rel}:{msg[:60]}"
                    findings.append(Finding(
                        finding_id=_stable_finding_id(ident),
                        identity_key=ident,
                        rule=rule,
                        tool="swiftlint",
                        severity="error" if sev == "error" else "warning",
                        level=InterventionLevel.BLOCKING.value if sev == "error" else InterventionLevel.ADVISORY.value,
                        file=rel,
                        line=item.get("line"),
                        evidence=msg,
                        provenance=Provenance.DETERMINISTIC.value,
                        explanation=f"SwiftLint ({rule}): {msg}",
                        recommended_action=f"Resolve SwiftLint rule {rule} in {rel}.",
                    ))
                if any(f.level == InterventionLevel.BLOCKING.value for f in findings):
                    outcome = AnalyzerExecutionOutcome.VIOLATION.value
            except json.JSONDecodeError:
                outcome = AnalyzerExecutionOutcome.UNREADABLE.value
                message = "SwiftLint produced unreadable JSON output."

    duration_ms = int((time.monotonic() - t0) * 1000)
    return AnalyzerStatus(
        name=tool.name,
        availability=tool.availability,
        outcome=outcome,
        required=tool.required,
        version=tool.version,
        config_source=tool.config_source,
        message=message,
        duration_ms=duration_ms,
    ), findings
