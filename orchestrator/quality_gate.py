"""Did the job leave the code harder to maintain than it found it?

The engineering-quality regression gate (Continuous Engineering Quality, part 1). It compares the code at the job's
starting commit (the baseline) with the code it produced, using the same rules for both, and reports only what the job
made worse. Debt that was already there is counted but never blamed on the job.

The shared production worker records complexity, Python import cycles, oversized-file growth, cruft heuristics,
configured analyzer diagnostics and integrity in one result. The evaluator enforces measured structural and analyzer
regressions and changes to protected quality inputs. Every dimension reports its coverage or why it was unavailable.
The supervisor keeps the baseline and approvals in private user state. The job record carries the result for display.

Findings extend cruft_check's shape (id, kind, severity, title, detail, files, line) with `dimension`, `status`
(new / worsened / preexisting), `evidence` and `remediation`. Ids name the file and symbol, never a line number, so an
acceptance survives unrelated edits. Identical inputs give identical output: no clocks, no ordering from sets.
"""
from __future__ import annotations

import ast
from collections import defaultdict
from dataclasses import asdict, replace
import fnmatch
import hashlib
import json
import os
import posixpath
import re
import shlex
import subprocess
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterable

from orchestrator import app_quality, architecture, boundaries, code_health, cruft_check, private_files, test_commands, worktrees
from orchestrator.import_graph import child_blocks, cycles, import_graph, module_name
from orchestrator.project_config import user_state_dir
from orchestrator.scope_check import _ignored

VERSION = 2
CONFIG_FILE = ".quality-gate.json"
DEFAULTS: dict[str, Any] = {
    "complexity_max": 15,         # a new function over this many decision points
    "complexity_worsened_by": 5,  # an existing function that gained this many, ending at complexity_warn or more
    "complexity_warn": 10,
    "function_lines_max": 100,    # a new function longer than this
    "function_grew_by": 40,       # an existing function that grew this much, ending over function_lines_max
    "oversized_file_lines": 1500, # a file this long at the baseline is already oversized ...
    "new_module_lines": 800,
    "oversized_file_grew_by": 50,  # ... and growing it by this much more is worth a look
    "max_python_files": 4000,     # past this, the built-in import graph says unchecked rather than taking minutes
    "exclude": [],                # extra globs that are generated, vendored or otherwise exempt
    "protected": [],              # extra paths whose change needs a person's approval
}
# Configuration that tells analyzers what to check. A job changing any of it changes the rules it is judged by.
QUALITY_CONFIG = (CONFIG_FILE, "quality-defaults.json", "tests/known_failures.txt", "ruff.toml", ".ruff.toml", ".flake8",
                  ".pylintrc", "pylintrc", "mypy.ini", "pyrightconfig.json", ".mypy.ini", ".swiftlint.yml", ".swiftlint.yaml", ".eslintrc",
                  ".eslintrc.*", "eslint.config.*", ".eslintignore", "biome.json", "biome.jsonc", ".jscpd.json",
                  ".dependency-cruiser.*", ".importlinter", ".golangci.yml", ".golangci.yaml", ".go-arch-lint.yml",
                  "detekt.yml", "checkstyle.xml", "pmd.xml")
# Sections of shared manifests that configure quality tools.
QUALITY_SECTIONS = re.compile(r"^\[(?:tool\.(?:ruff|flake8|pylint|mypy|pyright|coverage|importlinter|radon|bandit|vulture)"
                              r"|flake8|mypy|pylint|coverage|importlinter)\b")
SUPPRESSION = re.compile(r"#\s*noqa\b|#\s*type:\s*ignore\b|#\s*pragma:\s*no\s*cover\b|#\s*pylint:\s*disable\b|#\s*nosec\b"
                         r"|eslint-disable|@ts-ignore|@ts-nocheck|@ts-expect-error|swiftlint:disable|//\s*nolint\b"
                         r"|#\[allow\(|@SuppressWarnings\(|NOSONAR|#\s*radon:\s*ignore")
VENDORED = ("vendor/*", "*/vendor/*", "third_party/*", "*/third_party/*", "node_modules/*", "*/node_modules/*",
            "*.min.js", "*.min.css", "*_pb2.py", "*_pb2_grpc.py", "*.pb.go", "*.generated.*", "*.g.dart",
            "dist/*", "build/*", "*/dist/*", "*/build/*", "Pods/*", "*/Pods/*")
GENERATED_MARK = re.compile(r"@generated\b|DO NOT EDIT|auto-?generated", re.IGNORECASE)
SEVERITY_ORDER = {"high": 0, "medium": 1, "low": 2}
STATUS_ORDER = {"new": 0, "worsened": 1, "preexisting": 2}

Runner = Callable[..., "tuple[int, bytes]"]


# ---------------------------------------------------------------------------------------------------------- git plumbing

def _run_git(root: Path, args: list[str], stdin: bytes | None = None, timeout: float = 60.0) -> tuple[int, bytes]:
    env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0"}
    try:
        done = subprocess.run(["git", "--no-replace-objects", *args], cwd=root, input=stdin, capture_output=True, timeout=timeout, env=env)
    except (OSError, subprocess.SubprocessError):
        return 1, b""
    return done.returncode, done.stdout


class Repo:
    """The few git questions the gate asks, answered once each. `run` is replaceable for tests."""

    def __init__(self, root: Path, run: Runner | None = None) -> None:
        self.root = root
        self._run = run or _run_git

    def text(self, *args: str, timeout: float = 60.0) -> str | None:
        code, out = self._run(self.root, list(args), None, timeout)
        return out.decode("utf-8", errors="replace").strip() if code == 0 else None

    def resolve(self, ref: str) -> str | None:
        return self.text("rev-parse", "--verify", "--quiet", "--end-of-options", f"{ref}^{{commit}}") if ref else None

    def is_ancestor(self, ancestor: str, commit: str) -> bool:
        return self._run(self.root, ["merge-base", "--is-ancestor", ancestor, commit], None, 30.0)[0] == 0

    def merge_base(self, a: str, b: str) -> str | None:
        return self.text("merge-base", a, b)

    def diff(self, base: str, head: str, *args: str) -> str:
        out = self.text("diff", "--no-renames", "--no-ext-diff", "--no-textconv", "--text", *args, base, head, "--", timeout=120.0)
        if out is None:
            raise RuntimeError("Git could not compare the baseline and result.")
        return out

    def files(self, rev: str) -> list[str]:
        out = self.text("ls-tree", "-r", "-z", "--name-only", rev, timeout=60.0)
        if out is None:
            raise RuntimeError("Git could not list the committed source files.")
        return sorted(p for p in out.split("\0") if p)

    def blobs(self, rev: str, paths: Iterable[str]) -> dict[str, str | None]:
        """Each path's text at `rev`, None where it doesn't exist. One `git cat-file --batch` for all of them."""
        paths = list(dict.fromkeys(paths))
        if not paths:
            return {}
        code, out = self._run(self.root, ["cat-file", "--batch", "-Z"],
                              b"".join(os.fsencode(f"{rev}:{p}") + b"\0" for p in paths), 120.0)
        result: dict[str, str | None] = {p: None for p in paths}
        if code != 0:
            if any("\n" in path for path in paths):
                raise RuntimeError("This Git version could not read a path containing a newline.")
            code, out = self._run(self.root, ["cat-file", "--batch"],
                                  b"".join(os.fsencode(f"{rev}:{p}") + b"\n" for p in paths), 120.0)
            if code != 0:
                raise RuntimeError("git cat-file failed")
            delimiter = b"\n"
        else:
            delimiter = b"\0"
        pos = 0
        for p in paths:
            end = out.index(delimiter, pos)
            header = out[pos:end].split()
            pos = end + 1
            if len(header) == 3 and header[1] == b"blob":
                size = int(header[2])
                result[p] = out[pos:pos + size].decode("utf-8", errors="replace")
                pos += size + 1
        return result


# ----------------------------------------------------------------------------------------------------------- settings

def load_settings(text: str | None) -> tuple[dict[str, Any], list[str]]:
    """The gate's settings from `.quality-gate.json` as it is at the baseline, over the defaults. Unknown keys and wrong
    types are reported and ignored, never half-applied."""
    config = {k: (list(v) if isinstance(v, list) else v) for k, v in DEFAULTS.items()}
    problems: list[str] = []
    if not text:
        return config, problems
    try:
        raw = json.loads(text)
    except ValueError as exc:
        return config, [f"{CONFIG_FILE} is not valid JSON ({exc}); using the defaults"]
    if not isinstance(raw, dict):
        return config, [f"{CONFIG_FILE} must be a JSON object; using the defaults"]
    for key, value in sorted(raw.items()):
        if key not in DEFAULTS:
            problems.append(f"{CONFIG_FILE}: unknown setting {key!r}")
        elif isinstance(DEFAULTS[key], list):
            if isinstance(value, list) and all(isinstance(v, str) for v in value):
                config[key] = sorted(set(value))
            else:
                problems.append(f"{CONFIG_FILE}: {key} must be a list of paths or globs")
        elif isinstance(value, int) and not isinstance(value, bool) and value > 0:
            config[key] = value
        else:
            problems.append(f"{CONFIG_FILE}: {key} must be a positive whole number")
    return config, problems


def attribute_exemptions(gitattributes: str | None) -> list[str]:
    """Patterns `.gitattributes` marks as generated or vendored (linguist-generated / linguist-vendored)."""
    out = []
    for line in (gitattributes or "").splitlines():
        parts = line.split()
        if len(parts) >= 2 and not parts[0].startswith("#") and any(
                a in ("linguist-generated", "linguist-generated=true", "linguist-vendored", "linguist-vendored=true")
                for a in parts[1:]):
            out.append(parts[0].lstrip("/"))
    return sorted(set(out))


def _glob(path: str, pattern: str) -> bool:
    pattern = pattern.strip().lstrip("/")
    if not pattern:
        return False
    if pattern.endswith("/"):
        pattern += "*"
    name = PurePosixPath(path).name
    return (fnmatch.fnmatch(path, pattern) or ("/" not in pattern and fnmatch.fnmatch(name, pattern))
            or path.startswith(pattern.rstrip("/*") + "/") and pattern.endswith(("/*", "/**")))


def exempt(path: str, exclusions: list[str]) -> bool:
    """Generated, vendored, an Orchestrator or lock file, or excluded by the baseline's settings."""
    return _ignored(path) or any(_glob(path, p) for p in (*VENDORED, *exclusions))


def generated_text(text: str | None) -> bool:
    return bool(text) and bool(GENERATED_MARK.search("\n".join(text.splitlines()[:5])))


def protected(path: str, extra: list[str]) -> bool:
    return any(_glob(path, p) for p in (*QUALITY_CONFIG, *extra))


# -------------------------------------------------------------------------------------------------------- measurement

class _Complexity(ast.NodeVisitor):
    """Decision points in one function body, not counting the functions and classes nested in it (they're measured on
    their own). The McCabe count: one, plus each branch, loop, handler, boolean operator and comprehension condition."""

    def __init__(self) -> None:
        self.count = 1

    def generic_visit(self, node: ast.AST) -> None:
        if isinstance(node, (ast.If, ast.IfExp, ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler, ast.Assert)):
            self.count += 1
        elif isinstance(node, ast.BoolOp):
            self.count += len(node.values) - 1
        elif isinstance(node, ast.comprehension):
            self.count += 1 + len(node.ifs)
        elif isinstance(node, getattr(ast, "match_case", ())):
            self.count += 1
        super().generic_visit(node)

    def visit_FunctionDef(self, node: ast.AST) -> None:  # nested: measured separately
        return

    visit_AsyncFunctionDef = visit_FunctionDef
    visit_ClassDef = visit_FunctionDef


def python_functions(source: str) -> dict[str, dict[str, int]] | None:
    """Every function and method by qualified name (`Class.method`, `outer.inner`): its first line, length and
    complexity. None when the file doesn't parse."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None
    out: dict[str, dict[str, int]] = {}

    def walk(nodes: list[ast.stmt], prefix: str) -> None:
        for node in nodes:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                name = f"{prefix}{node.name}"
                counter = _Complexity()
                for stmt in node.body:
                    counter.visit(stmt)
                out.setdefault(name, {"line": node.lineno, "lines": (node.end_lineno or node.lineno) - node.lineno + 1,
                                      "complexity": counter.count})
                walk(node.body, f"{name}.")
            elif isinstance(node, ast.ClassDef):
                walk(node.body, f"{prefix}{node.name}.")
            elif isinstance(node, (ast.If, ast.Try, ast.With)):  # definitions under `if ...:` or `try:` at module level
                for block in child_blocks(node):
                    walk(block, prefix)
    try:
        walk(tree.body, "")
    except RecursionError:  # pathologically deep code: unmeasurable, which the caller reports as an error
        return None
    return out


# -------------------------------------------------------------------------------------------------------------- rules

def _gate_finding(dimension: str, kind: str, severity: str, status: str, path: str, symbol: str, line: int, title: str,
             detail: str, evidence: dict[str, Any], remediation: str) -> dict[str, Any]:
    return {"id": f"{kind}:{path}:{symbol}", "dimension": dimension, "kind": kind, "severity": severity, "status": status,
            "title": title, "detail": detail, "files": [path], "line": line, "evidence": evidence,
            "remediation": remediation}


def complexity_findings(path: str, before: dict[str, dict[str, int]] | None, after: dict[str, dict[str, int]],
                        added_lines: set[int], cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """Functions the change made too complex or too long, plus touched ones that already were (preexisting)."""
    before = before or {}
    out = []
    for name, now in sorted(after.items()):
        span = set(range(now["line"], now["line"] + now["lines"]))
        if not span & added_lines:
            continue  # the change didn't touch it: whatever it is, it was that before
        was = before.get(name)
        c, n = now["complexity"], now["lines"]
        ev = {"complexity": c, "lines": n, **({"complexity_before": was["complexity"], "lines_before": was["lines"]} if was else {})}
        if was is None:
            if c > cfg["complexity_max"]:
                out.append(_gate_finding("complexity", "complex_function", "medium", "new", path, name, now["line"],
                                    f"`{name}` is new and has {c} decision points",
                                    f"More than {cfg['complexity_max']} branches, loops and conditions in one new function.",
                                    ev, "Split it into steps with one job each, or replace branching with a lookup table."))
            if n > cfg["function_lines_max"]:
                out.append(_gate_finding("complexity", "long_function", "low", "new", path, name, now["line"],
                                    f"`{name}` is new and {n} lines long",
                                    f"Longer than {cfg['function_lines_max']} lines.", ev,
                                    "Extract the distinct steps into named helpers, if they are separable."))
            continue
        grew = c - was["complexity"]
        if grew >= cfg["complexity_worsened_by"] and c >= cfg["complexity_warn"] or (
                c > cfg["complexity_max"] >= was["complexity"]):
            out.append(_gate_finding("complexity", "complex_function", "medium", "worsened", path, name, now["line"],
                                f"`{name}` got more complex ({was['complexity']} → {c})",
                                "The change added branching to a function that was already doing a lot.", ev,
                                "Put the new behavior in its own function and call it, instead of adding branches here."))
        elif c > cfg["complexity_max"]:
            out.append(_gate_finding("complexity", "complex_function", "low", "preexisting", path, name, now["line"],
                                f"`{name}` was already complex ({c})", "Touched by the change, not made worse by it.", ev,
                                "Not required for this job. A candidate for a later refactoring."))
        if n - was["lines"] >= cfg["function_grew_by"] and n > cfg["function_lines_max"]:
            out.append(_gate_finding("complexity", "long_function", "low", "worsened", path, name, now["line"],
                                f"`{name}` grew by {n - was['lines']} lines (now {n})",
                                "A long function got longer.", ev,
                                "Extract the added behavior into a helper with a name that says what it does."))
    return out


def growth_finding(path: str, before: int, after: int, cfg: dict[str, Any]) -> dict[str, Any] | None:
    if before == 0 and after > cfg["new_module_lines"]:
        return _gate_finding("growth", "large_new_module", "high", "new", path, "file", 1,
                             f"{path} starts at {after} lines", "New module exceeds the configured review limit.",
                             {"lines_before": before, "lines_after": after},
                             "Separate independent responsibilities or explain why this belongs together.")
    if before >= cfg["oversized_file_lines"] and after - before >= cfg["oversized_file_grew_by"]:
        return _gate_finding("growth", "oversized_file_grew", "low", "worsened", path, "file", 1,
                        f"{path} was already {before} lines and grew by {after - before}",
                        "This change grew an already large module beyond the configured allowance.",
                        {"lines_before": before, "lines_after": after},
                        "Check whether the addition belongs to this module's responsibility; if not, place it where it does.")
    return None


def cycle_findings(before: list[list[str]], after: list[list[str]], module_paths: dict[str, str]) -> list[dict[str, Any]]:
    old = [set(c) for c in before]
    out = []
    for group in after:
        members = set(group)
        if any(members <= o for o in old):
            continue
        status = "worsened" if any(members & o for o in old) else "new"
        path = module_paths.get(group[0], group[0])
        out.append(_gate_finding("dependencies", "import_cycle", "medium", status, path, "+".join(group), 1,
                            f"Import cycle between {len(group)} modules" + (" grew" if status == "worsened" else ""),
                            f"{', '.join(group[:6])}{' …' if len(group) > 6 else ''} import each other at module level.",
                            {"modules": group}, "Move the shared piece into a module both can import, or invert one dependency."))
    return out


def quality_sections(text: str | None) -> dict[str, str]:
    """The quality-tool sections of a TOML or INI manifest (`[tool.ruff]`, `[flake8]` ...), header to body."""
    out: dict[str, list[str]] = {}
    current = ""
    for line in (text or "").splitlines():
        stripped = line.strip()
        if stripped.startswith("["):
            current = stripped if QUALITY_SECTIONS.match(stripped) else ""
            if current:
                out.setdefault(current, [])
        elif current and stripped and not stripped.startswith(("#", ";")):
            out[current].append(stripped)
    return {k: "\n".join(v) for k, v in out.items()}


def _in_string(line: str, pos: int) -> bool:
    quote = None
    for ch in line[:pos]:
        if quote and ch == quote:
            quote = None
        elif not quote and ch in "'\"`":
            quote = ch
    return quote is not None


def suppresses(line: str) -> bool:
    """A suppression comment on this line of code, not one quoted inside a string literal."""
    return any(not _in_string(line, m.start()) for m in SUPPRESSION.finditer(line))


def integrity_findings(diff: str, changed_paths: list[str], manifests: dict[str, tuple[str | None, str | None]],
                       extra_protected: list[str], exclusions: list[str], first_settings: frozenset[str] = frozenset()) -> list[dict[str, Any]]:
    """Changes that weaken the checks: protected configuration edited, quality sections of shared manifests edited
    (`manifests`: path to its text before and after), and suppression comments added to code. `first_settings` are the
    settings files the project's own rules asked for (`_first_settings`); the owner's `extra_protected` still covers them."""
    out = []
    for path in changed_paths:
        if path in first_settings and not any(_glob(path, p) for p in extra_protected):
            continue
        if protected(path, extra_protected):
            out.append(_gate_finding("integrity", "quality_config_changed", "high", "new", path, "config", 1,
                                f"Quality configuration changed: {path}",
                                "The change edits what the quality checks look at. It applies to later jobs only after a person accepts it.",
                                {"path": path}, "Revert it, or ask a person to accept it with the reason it is needed."))
    for path, (old, new) in sorted(manifests.items()):
        if path == architecture.RECORD_PATH:  # the module boundaries, not the rest of the record (stack, notes, history)
            old_record, new_record = _record(old), _record(new)
            old_bounds, new_bounds = boundaries.of_record(old_record), boundaries.of_record(new_record)
            if boundaries.fingerprint(old_bounds) != boundaries.fingerprint(new_bounds):
                out.append(_gate_finding("integrity", "boundaries_changed", "high", "new", path, "boundaries", 1,
                                         "The architecture's module boundaries changed",
                                         "The change redefines which module owns what or which may depend on which. "
                                         "Boundary changes need a person's approval.",
                                         {"path": path}, "Restore the approved boundaries or ask the owner to review the change."))
            was_approved = old_record.get("status") == "approved"
            is_approved = new_record.get("status") == "approved"
            if was_approved != is_approved and (old_bounds["rules"] or new_bounds["rules"]):
                out.append(_gate_finding("integrity", "boundaries_changed", "high", "new", path, "approval", 1,
                                         "Approval of the architecture rules changed",
                                         "Approval controls whether boundary violations hold later jobs.",
                                         {"path": path}, "Restore the previous approval status or ask the owner to review it."))
            continue
        if path == ".gitattributes":  # only what it marks generated or vendored matters here, not LFS or line endings
            gone, came = set(attribute_exemptions(old)), set(attribute_exemptions(new))
            if gone != came:
                out.append(_gate_finding("integrity", "quality_config_changed", "high", "new", path, "exemptions", 1,
                                         "Generated or vendored marks changed in .gitattributes",
                                         f"Now exempt: {', '.join(sorted(came - gone)) or 'nothing new'}; no longer: "
                                         f"{', '.join(sorted(gone - came)) or 'nothing'}.", {"added": sorted(came - gone),
                                         "removed": sorted(gone - came)}, "Revert it, or ask a person to accept it."))
            continue
        was, now = quality_sections(old), quality_sections(new)
        edited = sorted(k for k in set(was) | set(now) if was.get(k) != now.get(k))
        if edited:
            out.append(_gate_finding("integrity", "quality_config_changed", "high", "new", path, "sections", 1,
                                f"Quality tool settings changed in {path}", f"Edited: {', '.join(edited)}.",
                                {"sections": edited}, "Revert it, or ask a person to accept it with the reason it is needed."))
    for path, lines in sorted(cruft_check.parse_added(diff).items()):
        if exempt(path, exclusions) or not path.endswith(cruft_check.SOURCE):
            continue
        hits = [(n, t.strip()) for n, t in lines if suppresses(t)]
        if hits:
            out.append(_gate_finding("integrity", "suppression_added", "medium", "new", path, "suppressions", hits[0][0],
                                f"{len(hits)} check suppression{'s' if len(hits) > 1 else ''} added",
                                f"Line {hits[0][0]}: {hits[0][1][:160]}", {"lines": [n for n, _ in hits][:20]},
                                "Fix what the check reports instead of silencing it, or explain why it is a false positive."))
    return out


def cruft_findings(cruft: dict[str, Any]) -> list[dict[str, Any]]:
    """cruft_check's findings in the gate's shape. Its checks read only added lines, so everything it says is new."""
    mapping = {"duplicate": ("duplication", "Call the existing definition instead of adding a second."),
               "pasted_block": ("duplication", "Move the repeated code into one function and call it from both places."),
               "parallel_helper": ("duplication", "Compare what the two do. If they do the same job, reuse or extend the existing one; "
                                                  "if the new one replaces it, remove the old one and update its callers."),
               "unused": ("dead_code", "Remove it, or wire it in if it was meant to be called."),
               "leftover": ("lint", "Remove it before merging.")}
    out = []
    for f in cruft.get("findings") or []:
        dimension, remediation = mapping.get(f["kind"], ("lint", ""))
        out.append({**f, "dimension": dimension, "status": "new", "evidence": {"detail": f["detail"]},
                    "remediation": remediation})
    return out


def cruft_result(repo: Repo, base: str, head: str, accepted: list[str] | None = None,
                 added: cruft_check.Added | None = None) -> dict[str, Any]:
    """cruft_check over the change from `base` to `head`, with the repository lookups it needs. The one place those
    lookups live: the job page and the gate both call this."""
    if added is None:
        added = cruft_check.parse_added(
            repo.text("diff", "-U0", "--no-renames", "--no-ext-diff", "--no-textconv", "--text", f"{base}...{head}",
                      timeout=120.0) or "")

    def defined_at(rev: str, name: str) -> set[str]:
        out = repo.text("grep", "-l", "-w", "-E", cruft_check.definition_pattern(name), rev, "--",
                        *cruft_check.SOURCE_GLOBS) or ""
        return {line.split(":", 1)[1] for line in out.splitlines() if ":" in line}

    def defined_elsewhere(name: str) -> list[str]:
        """In the project's source before the change, tests not counted, and still there after it: a definition the
        change moved (removed from where it was) is not a duplicate of itself."""
        before = sorted(p for p in defined_at(base, name) if cruft_check.existing_source(p))
        return [p for p in before if p in defined_at(head, name)] if before else []

    def mentions(name: str) -> int:  # in the project with the change; what matters is whether it is more than one
        def count(*paths: str) -> int:
            out = repo.text("grep", "-c", "-w", "-F", name, head, "--", *paths) or ""
            return sum(int(line.rsplit(":", 1)[1]) for line in out.splitlines() if line.rsplit(":", 1)[-1].isdigit())

        found = count(*cruft_check.SOURCE_GLOBS)  # searching every file is slow: only a name that looks unused needs it
        return found if found > 1 else count()

    base_defs_cache: list[tuple[str, str, set[str]]] | None = None

    def similar_elsewhere(name: str, path: str) -> list[tuple[str, str]]:
        nonlocal base_defs_cache
        from orchestrator import reuse_brief
        toks = reuse_brief.tokens(name)
        if len(toks) < 2:
            return []
        if base_defs_cache is None:
            base_defs_cache = []
            raw = repo.text("grep", "-n", "-I", "-E", cruft_check.definition_pattern(), base, "--", *cruft_check.SOURCE_GLOBS) or ""
            for ln in raw.splitlines():
                parts = ln.split(":", 3)
                if len(parts) == 4:
                    p, text = parts[1], parts[3]
                    ex_name = cruft_check.definition_name(text)
                    if ex_name and cruft_check.existing_source(p):
                        ex_toks = reuse_brief.tokens(ex_name)
                        if len(ex_toks) >= 2:
                            base_defs_cache.append((ex_name, p, ex_toks))
        matches: list[tuple[str, str]] = []
        for ex_name, ex_path, ex_toks in base_defs_cache:
            if ex_path == path or ex_name == name:
                continue
            shared = toks & ex_toks
            if len(shared) >= 2 and (len(shared) / min(len(toks), len(ex_toks))) >= 0.75:
                # A helper the change removed or renamed was replaced, not paralleled: only one still defined after it counts.
                if ex_path not in defined_at(head, ex_name):
                    continue
                matches.append((ex_name, ex_path))
                if len(matches) >= 3:
                    break
        return matches

    return cruft_check.evaluate(added, defined_elsewhere, mentions, list(accepted or []), similar_elsewhere=similar_elsewhere)


# ---------------------------------------------------------------------------------------------------------- the gate

def _dimension(status: str, tool: str = "", reason: str = "") -> dict[str, str]:
    return {"status": status, **({"tool": tool} if tool else {}), **({"reason": reason} if reason else {})}


def evaluate(root: Path, base: str, head: str, *, accepted: list[str] | None = None, analyzers: list[test_commands.ExtraTestCommand] | None = None,
             run: Runner | None = None, runtime_policy_digest: str = "", scope: set[str] | None = None, policy_change: str = "") -> dict[str, Any]:
    """The gate's verdict on the change from `base` (a commit, the job's starting point) to `head`. Never raises. A
    dimension that fails is recorded as `error`; when the gate can't tell whether the change weakens the checks at all
    (the integrity dimension or the whole gate failed), it fails closed: a blocking finding a person can accept."""
    repo = Repo(root, run)
    base_sha, head_sha = repo.resolve(base), repo.resolve(head)
    record: dict[str, Any] = {"version": VERSION, "base": base_sha or base, "head": head_sha or head}
    accepted = list(accepted or [])
    if not base_sha or not head_sha:
        return _failed(record, f"Couldn't find the commits to compare ({base}..{head}).", accepted)
    try:
        record["tree"] = repo.text("rev-parse", "--verify", f"{head_sha}^{{tree}}") or ""
        return {**record, **_evaluate(repo, base_sha, head_sha, accepted, list(analyzers or []), runtime_policy_digest, scope, policy_change)}
    except Exception as exc:  # the gate reports its own failure rather than taking the job down with it
        return _failed(record, f"The quality gate failed: {exc}", accepted)


def _unverified(head: str, reason: str) -> dict[str, Any]:
    return _gate_finding("integrity", "integrity_unverified", "high", "new", "(quality gate)", head[:12], 1,
                         "The quality gate couldn't check this change", reason, {"error": reason},
                         "Run the job again. If it keeps failing, look into the error, then accept this to continue.")


def _failed(record: dict[str, Any], error: str, accepted: list[str]) -> dict[str, Any]:
    verdict = _verdict([_unverified(str(record["head"]), error)], accepted)
    return {**record, **verdict, "result": "error" if verdict["blocking"] else verdict["result"], "error": error,
            "dimensions": {}}


def _complexity(before: dict[str, str | None], after: dict[str, str | None], python: list[str], other: list[str],
                added: cruft_check.Added, cfg: dict[str, Any]) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """Python functions through the standard library; other source languages unchecked."""
    findings: list[dict[str, Any]] = []
    unparsable = []
    for path in python:
        now = python_functions(after[path] or "")
        if now is None:
            unparsable.append(path)
            continue
        was = python_functions(before[path] or "") if before.get(path) else None
        findings += complexity_findings(path, was, now, {n for n, _ in added.get(path, [])}, cfg)
    if unparsable:
        return _dimension("error", "python-ast", f"couldn't parse {', '.join(unparsable[:3])}"), findings
    if python and other:
        return _dimension("partial", "python-ast", f"no analyzer for {', '.join(other)}"), findings
    if python:
        return _dimension("checked", "python-ast"), findings
    return _dimension("unchecked", reason=f"no analyzer for {', '.join(other)}" if other else "no source files changed"), []


def _quality_manifests(repo: Repo, base: str, head: str, changed: list[str]) -> dict[str, tuple[str | None, str | None]]:
    """Changed shared manifests that can hold quality-tool settings, with their text before and after."""
    shared = [p for p in changed if PurePosixPath(p).name in ("pyproject.toml", "setup.cfg", "tox.ini")
              or p in (".gitattributes", architecture.RECORD_PATH)]
    old, new = repo.blobs(base, shared), repo.blobs(head, shared)
    return {p: (old[p], new[p]) for p in shared}


def _first_settings(repo: Repo, base: str, head: str, changed: list[str]) -> frozenset[str]:
    """The ESLint settings a new project's rules told the builder to create (app_quality.first_eslint_settings)."""
    made = [p for p in changed if app_quality.ESLINT_SETTINGS.fullmatch(p)]
    if len(made) != 1:  # one settings file; a second could undo the first
        return frozenset()
    manifests = [p for p in repo.files(base) if PurePosixPath(p).name == "package.json"]
    if any("eslintConfig" in (text or "") for text in repo.blobs(base, manifests).values()):
        return frozenset()
    policy = repo.blobs(base, [app_quality.POLICY])[app_quality.POLICY]
    ok = app_quality.first_eslint_settings(policy, repo.files(base), made[0], repo.blobs(head, made)[made[0]])
    return frozenset(made if ok else ())


def _python_sources(repo: Repo, rev: str, exclusions: list[str], limit: int) -> dict[str, str] | None:
    """Every non-exempt Python file at `rev` with its text; None past `limit` files."""
    paths = [p for p in repo.files(rev) if p.endswith(".py") and not exempt(p, exclusions)]
    if len(paths) > limit:
        return None
    return {p: t for p, t in repo.blobs(rev, paths).items() if t is not None}


class _Python:
    """The whole project's Python import graphs before and after, read once and only if a dimension asks."""

    def __init__(self, repo: Repo, base: str, head: str, exclusions: list[str], limit: int) -> None:
        self._args, self._value, self.limit = (repo, base, head, exclusions), None, limit

    def graphs(self) -> dict[str, Any] | None:
        if self._value is None:
            repo, base, head, exclusions = self._args
            old, new = _python_sources(repo, base, exclusions, self.limit), _python_sources(repo, head, exclusions, self.limit)
            self._value = {} if old is None or new is None else {
                "old": import_graph(old), "new": import_graph(new),
                "old_paths": boundaries.python_paths(list(old)), "new_paths": boundaries.python_paths(list(new))}
        return self._value or None


def _dependencies(python_graphs: _Python, python: list[str], other: list[str]) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """Python import cycles across the whole project, before and after. Only a Python change can make a new one."""
    if not python:
        return _dimension("unchecked", reason="no analyzer for this change's languages" if other
                          else "no source files changed"), []
    g = python_graphs.graphs()
    if g is None:
        return _dimension("unchecked", reason=f"more than {python_graphs.limit} Python files"), []
    return _dimension("checked", "python-imports"), cycle_findings(cycles(g["old"]), cycles(g["new"]), g["new_paths"])


def _record(text: str | None) -> dict[str, Any]:
    try:
        data = json.loads(text) if text else {}
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _architecture(record: dict[str, Any], python_graphs: _Python, python_changed: bool,
                  other: list[str]) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """The approved architecture's dependency rules (boundaries.py), as they are at the baseline: a dependency between
    modules that a rule forbids and that wasn't there before. High when the architecture is approved, medium while it
    is only a working assumption."""
    bounds, problems = boundaries.normalize(record)
    limitations = list(problems)
    if other:
        limitations.append(f"no dependency analyzer for {', '.join(other)}")
    if not bounds["modules"] or not bounds["rules"]:
        reason = "; ".join(problems) or "the architecture record defines no modules and dependency rules"
        return _dimension("unchecked", reason=reason), []
    dimension = _dimension("partial" if limitations else "checked", "boundaries", "; ".join(limitations))
    if not python_changed:
        return dimension, []
    g = python_graphs.graphs()
    if g is None:
        return _dimension("unchecked", reason=f"more than {python_graphs.limit} Python files"), []
    def violations_by_source(graph: dict[str, list[str]], paths: dict[str, str]) -> dict[tuple[str, str, str], set[str]]:
        edges = boundaries.module_edges(graph, paths, bounds["modules"])
        violations = boundaries.violating_imports(edges, bounds["rules"])
        grouped: dict[tuple[str, str, str], set[str]] = {}
        for (source, target), (from_module, to_module) in violations.items():
            grouped.setdefault((source, from_module, to_module), set()).add(target)
        return grouped

    before = violations_by_source(g["old"], g["old_paths"])
    after = violations_by_source(g["new"], g["new_paths"])
    severity = "high" if record.get("status") == "approved" else "medium"
    out = []
    for (source, from_module, to_module), targets in sorted(after.items()):
        existing = before.get((source, from_module, to_module), set())
        introduced = targets - existing
        status = "worsened" if introduced and existing else "new" if introduced else "preexisting"
        reported = sorted(introduced or targets)
        rule = boundaries.describe(boundaries.violation(from_module, to_module, bounds["rules"]) or {})
        out.append(_gate_finding("architecture", "boundary_violation", severity, status, source, f"{from_module}->{to_module}", 1,
                                 f"{from_module} depends on {to_module}",
                                 f"Breaks the rule: {rule}. {source} imports {', '.join(reported[:3])}.",
                                 {"from": from_module, "to": to_module, "rule": rule, "imports": reported[:10],
                                  "baseline": len(existing), "result": len(targets)},
                                 f"Use an allowed interface to {to_module}, or place the code in the module that owns it."))
    return dimension, out


def _production(in_scope: list[str], generated: set[str],
                after: dict[str, str | None]) -> tuple[list[str], list[str], list[str]]:
    """The changed production source that still exists: all of it, the Python part, and the other languages' suffixes.
    Tests are not scored for complexity or size."""
    production = [p for p in in_scope if p not in generated and after.get(p) is not None and cruft_check.reviewable(p)]
    python = [p for p in production if p.endswith(".py")]
    return production, python, sorted({PurePosixPath(p).suffix for p in production} - {".py"})


def _analyzer_inputs(repo: Repo, base: str, tools: list[test_commands.ExtraTestCommand]) -> set[str]:
    """Protect direct script inputs and package-manager scripts from candidate edits."""
    if not tools:
        return set()
    paths = set(repo.files(base))
    protected_inputs = set()
    for tool in tools:
        try:
            words = shlex.split(tool.command)
        except ValueError:
            continue
        for word in words:
            path = posixpath.normpath((PurePosixPath(tool.cwd) / word).as_posix())
            if path in paths and (word.startswith("./") or PurePosixPath(word).suffix in {".py", ".sh", ".js", ".mjs", ".ts"}):
                protected_inputs.add(path)
        if any(PurePosixPath(word).name in {"npm", "pnpm", "yarn", "bun"} for word in words):
            protected_inputs.add((PurePosixPath(tool.cwd) / "package.json").as_posix())
    return protected_inputs


def _analyzer_findings(tool: str, before: list[code_health.Diagnostic], after: list[code_health.Diagnostic]) -> tuple[list[dict], int]:
    previous: dict[tuple[str, str, str], list[code_health.Diagnostic]] = defaultdict(list)
    current: dict[tuple[str, str, str], list[code_health.Diagnostic]] = defaultdict(list)
    for item in before:
        previous[item.identity].append(item)
    for item in after:
        current[item.identity].append(item)
    findings = []
    resolved = sum(max(0, len(items) - len(current.get(identity, []))) for identity, items in previous.items())
    for (path, rule, message), items in sorted(current.items()):
        old = previous.get((path, rule, message), [])
        old_errors = sum(item.severity == "error" for item in old)
        errors = sum(item.severity == "error" for item in items)
        if not old:
            status = "new"
        else:
            status = "worsened" if len(items) > len(old) or errors > old_errors else "preexisting"
        example = min(items, key=lambda item: (item.severity != "error", item.line or float("inf"),
                                               item.column or float("inf")))
        identity = f"{rule}\0{message}" if rule else message
        key = hashlib.sha256(identity.encode()).hexdigest()[:12]
        evidence = {"tool": tool, "rule": rule, "line": example.line, "column": example.column,
                    "analyzer_severity": example.severity,
                    "baseline": len(old), "result": len(items), "baseline_errors": old_errors, "result_errors": errors}
        detail = f"Diagnostics at baseline: {len(old)}. Diagnostics at result: {len(items)}."
        if errors > old_errors and old:
            detail += f" Errors increased from {old_errors} to {errors}."
        title = f"{tool}: {rule} {message}" if rule else f"{tool}: {message}"
        findings.append(_gate_finding("lint", "analyzer_regression", "medium", status, path,
                                     f"{tool}:{key}", example.line or 1, title[:200], detail, evidence,
                                     "Resolve the new analyzer diagnostics."))
    return findings, resolved


def compare_analyzers(repo: Repo, base: str, head: str, tools: list[test_commands.ExtraTestCommand]):
    if not tools:
        return _dimension("unchecked", reason="no per-job analyzer is configured with new_violations_only"), []
    findings = []
    details = []
    with (worktrees.scratch(repo.root, base, prefix="orchestrator-quality-", disable_hooks=True) as old,
          worktrees.scratch(repo.root, head, prefix="orchestrator-quality-", disable_hooks=True) as new):
        old, new = old.resolve(), new.resolve()
        old_paths, new_paths = set(repo.files(base)), set(repo.files(head))
        for tool in tools:
            # The existing runner still owns requirements, retries, timeouts and command execution.
            check = replace(tool, new_violations_only=False, results="")
            # A helper's existing workspace does not contain these two pinned snapshots.
            previous = test_commands.run_one(check, old, remote_finder=lambda *_: None)
            current = test_commands.run_one(check, new, remote_finder=lambda *_: None)
            before = code_health.diagnostics(previous, old, tool.cwd, old_paths)
            after = code_health.diagnostics(current, new, tool.cwd, new_paths)
            if before is None or after is None:
                details.append({"tool": tool.name, "status": "unchecked",
                                "reason": f"baseline {previous['status']}, result {current['status']}; "
                                          "missing requirements, timeout or unsupported diagnostic output"})
                continue
            tool_findings, resolved = _analyzer_findings(tool.name, before, after)
            findings.extend(tool_findings)
            details.append({"tool": tool.name, "status": "checked", "baseline": len(before),
                            "result": len(after), "resolved": resolved})
    checked = sum(item["status"] == "checked" for item in details)
    status = "checked" if checked == len(details) else "partial" if checked else "unchecked"
    return {"status": status, "tool": ", ".join(item["tool"] for item in details), "checks": details}, findings


def _verdict(findings: list[dict[str, Any]], accepted: list[str]) -> dict[str, Any]:
    """Keep the remaining evidence and block enforced regressions and integrity violations."""
    open_findings = [f for f in findings if f["id"] not in set(accepted)]
    open_findings.sort(key=lambda f: (SEVERITY_ORDER[f["severity"]], STATUS_ORDER[f["status"]], f["files"][0], f["id"]))
    enforced = {"complex_function", "oversized_file_grew", "import_cycle", "analyzer_regression"}
    blocking = [f["id"] for f in open_findings
                if f["status"] != "preexisting" and (f["severity"] == "high" or f["kind"] in enforced)]
    counts = {s: sum(1 for f in open_findings if f["status"] == s) for s in STATUS_ORDER}
    counts["accepted"] = len(findings) - len(open_findings)
    made_worse = any(f["status"] != "preexisting" for f in open_findings)
    return {"result": "blocked" if blocking else "advisory" if made_worse else "passed", "counts": counts,
            "blocking": blocking, "findings": open_findings}


def _guarded(dims: dict[str, dict[str, str]], name: str,
             step: Callable[[], tuple[dict[str, str], list[dict[str, Any]]]]) -> list[dict[str, Any]]:
    """One dimension's findings, its status recorded in `dims`. A failure is that dimension's `error`, not a pass."""
    try:
        dims[name], found = step()
        return found
    except Exception as exc:  # recorded, never a pass
        dims[name] = _dimension("error", reason=f"{type(exc).__name__}: {exc}"[:300])
        return []


def _evaluate(repo: Repo, base: str, head: str, accepted: list[str], analyzers: list[test_commands.ExtraTestCommand],
              runtime_policy_digest: str = "", scope: set[str] | None = None, policy_change: str = "") -> dict[str, Any]:
    settings = repo.blobs(base, [CONFIG_FILE, ".gitattributes", architecture.RECORD_PATH])
    cfg, problems = load_settings(settings[CONFIG_FILE])
    exclusions = sorted(set(cfg["exclude"]) | set(attribute_exemptions(settings[".gitattributes"])))
    diff = repo.diff(base, head, "-U0")
    changed = [path for path in repo.diff(base, head, "--name-only", "-z").split("\0") if path]

    dims: dict[str, dict[str, str]] = {}
    findings = _guarded(dims, "integrity", lambda: (_dimension("checked", "quality_gate"), integrity_findings(
        diff, changed, _quality_manifests(repo, base, head, changed),
        cfg["protected"] + sorted(_analyzer_inputs(repo, base, analyzers)), exclusions, _first_settings(repo, base, head, changed))))
    if dims["integrity"]["status"] == "error":  # fail closed: a weakened check must not slip through a crash
        findings.append(_unverified(head, dims["integrity"]["reason"]))

    if runtime_policy_digest:
        findings.append(_gate_finding("integrity", "quality_config_changed", "high", "new",
                                     ".orchestrator/project.json", f"checks:{runtime_policy_digest}", 1, f"The test settings changed during the job: {policy_change or 'they differ'}",
                                     "The active test or analyzer policy differs from the policy recorded before the builder ran.",
                                     {}, "Restore the original checks or ask the owner to approve the change."))
    in_scope = [p for p in changed if not exempt(p, exclusions)]
    before, after = repo.blobs(base, in_scope), repo.blobs(head, in_scope)
    generated = {p for p in in_scope if generated_text(before.get(p))}
    for path in in_scope:
        if path not in generated and generated_text(after.get(path)):
            findings.append(_gate_finding("integrity", "generated_marker_added", "high", "new", path, "generated", 1,
                                         "Generated-code marker added", "A new marker cannot exempt a file from its current check.",
                                         {}, "Remove the marker or ask the owner to approve the change."))
    added = {p: rows for p, rows in cruft_check.parse_added(diff).items() if p in in_scope and p not in generated}
    production, python, other = _production(in_scope, generated, after)

    findings += _guarded(dims, "complexity", lambda: _complexity(before, after, python, other, added, cfg))
    python_graphs = _Python(repo, base, head, exclusions, cfg["max_python_files"])
    findings += _guarded(dims, "dependencies", lambda: _dependencies(python_graphs, python, other))
    python_changed = any(path.endswith(".py") for path in in_scope)
    findings += _guarded(dims, "architecture", lambda: _architecture(_record(settings[architecture.RECORD_PATH]),
                                                                     python_graphs, python_changed, other))
    findings += _guarded(dims, "growth", lambda: (_dimension("checked", "line-count"), [
        hit for p in production
        if (hit := growth_finding(p, len((before.get(p) or "").splitlines()), len(after[p].splitlines()), cfg))]))
    findings += _guarded(dims, "duplication", lambda: (_dimension("checked", "cruft_check"),
                                                       cruft_findings(cruft_result(repo, base, head, added=added))))
    dims["dead_code"] = dims["duplication"]  # one cruft_check pass answers both
    if any(f["dimension"] == "integrity" and f["severity"] == "high" and f["id"] not in accepted for f in findings):
        dims["lint"] = _dimension("unchecked", reason="resolve the quality policy hold before running configured analyzers")
    else:
        findings += _guarded(dims, "lint", lambda: compare_analyzers(repo, base, head, analyzers))
    improved = []
    for path in python:
        old, new = python_functions(before.get(path) or ""), python_functions(after.get(path) or "")
        if old is not None and new is not None:
            for name in sorted(old.keys() & new.keys()):
                if new[name]["complexity"] < old[name]["complexity"]:
                    improved.append({"path": path, "symbol": name, "complexity_before": old[name]["complexity"],
                                     "complexity_after": new[name]["complexity"]})
    if scope is not None:
        modules = {module_name(path) for path in scope}
        findings = [finding for finding in findings
                    if finding["dimension"] == "integrity" or scope.intersection(finding["files"])
                    or modules.intersection(finding.get("evidence", {}).get("modules", []))]
        improved = [item for item in improved if item["path"] in scope]
    return {**_verdict(findings, accepted), "improvements": improved, "config_hash": hashlib.sha256(json.dumps(cfg, sort_keys=True).encode()).hexdigest()[:16],
            "config_problems": problems, "exempt": sorted(set(changed) - set(in_scope) | generated), "dimensions": dims}


# ------------------------------------------------------------------------------------------------------------ for jobs

def _state_path(root: Path, job_id: str) -> Path:
    common = Repo(root).text("rev-parse", "--path-format=absolute", "--git-common-dir")
    identity = f"{Path(common).resolve() if common else root.resolve()}\0{job_id}"
    return user_state_dir() / "quality-gates" / (hashlib.sha256(identity.encode()).hexdigest() + ".json")


def pinned_base(root: Path, job_id: str) -> str:
    """The commit a job started from, from the record kept outside the project; "" when none was pinned."""
    return str(_state(root, {"job_id": job_id}).get("base") or "")


def _state(root: Path, job: dict) -> dict:
    if not job.get("job_id"):
        return {}
    try:
        return json.loads(_state_path(root, job["job_id"]).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def _runtime_policy(path: Path) -> dict:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    return {key: value for key, value in raw.items()
            if key in {"test_command", "test_commands", "backend_test_command", "verification_mode"}}


POLICY_NAMES = {"test_command": "test command", "test_commands": "extra checks", "backend_test_command": "backend test command",
                "verification_mode": "verification mode"}


def _policy_change(root: Path, before: dict, after: dict) -> str:
    """What differs between two test policies, old and new, in words; "" when nothing a person needs to approve does. A value
    left empty is the same as one left out. The test command Orchestrator would pick for the project itself, where there was
    none, only writes down what it runs; any other new command could stand in for the real tests, so a person is asked."""
    from orchestrator.stack_detection import detect_project_stack

    def value(policy: dict, key: str) -> Any:
        return "" if policy.get(key) in (None, "", []) or (key, policy.get(key)) == ("verification_mode", "off") else policy[key]

    def said(v: Any) -> str:
        return "none" if v == "" else v if isinstance(v, str) else ", ".join(
            f"{x.get('name')} ({x.get('command')})" if isinstance(x, dict) else str(x) for x in v) if isinstance(v, list) else str(v)

    changed = {key: (value(before, key), value(after, key)) for key in POLICY_NAMES if value(before, key) != value(after, key)}
    old, new = changed.get("test_command", ("", ""))
    if new and not old and new == detect_project_stack(root).test_command:
        del changed["test_command"]
    return "; ".join(f"{POLICY_NAMES[key]} was {said(a)}, now {said(b)}" for key, (a, b) in changed.items())


def pin(root: Path, job: dict, base_branch: str, config: Any, *, resume: bool = False) -> None:
    if not job.get("job_id"):
        return
    repo = Repo(root)
    head = repo.resolve("HEAD")
    if not head:
        return
    base = repo.merge_base(base_branch, head) if base_branch else None
    no_checkpoint = not (job.get("completed_task_indices") or job.get("task_commits"))
    recovering_uncommitted = isinstance(job.get("passed_uncommitted"), dict) and no_checkpoint
    if no_checkpoint and (not resume or recovering_uncommitted):
        base = head
    # A legacy resume on the base branch cannot recover its original starting point from mutable job data.
    if resume and not recovering_uncommitted and base == head and repo.text("symbolic-ref", "--short", "HEAD") == base_branch:
        base = None
    tools = [asdict(tool) for tool in test_commands.from_config(config)[0]
             if tool.tier == "per-job" and tool.new_violations_only]
    project_file = Path(getattr(config, "runtime_dir", root / ".orchestrator")) / "project.json"

    def save(record):
        if "base" not in record:
            record.update(base=base, analyzers=tools, runtime_policy=_runtime_policy(project_file), policy_path=str(project_file))

    state = private_files.update_json(_state_path(root, job["job_id"]), save)
    job["quality_base"] = state["base"]
    job["quality_analyzers_managed"] = True


def remediation_findings(repo: Repo, head: str, target: dict[str, Any] | list[dict[str, Any]], cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """Verify a remediation job's resulting commit meets all structured targets."""
    targets = target if isinstance(target, list) else [target]
    findings: list[dict[str, Any]] = []
    for item in targets:
        if not isinstance(item, dict) or not item.get("path"):
            continue
        path = str(item["path"])
        category = str(item.get("category") or "")
        if category == "complexity":
            symbol = str(item.get("symbol") or "")
            max_c = int(item.get("target_value") or cfg["complexity_max"])
            text = repo.blobs(head, [path]).get(path)
            funcs = python_functions(text) if text is not None else None
            if text is None or funcs is None or symbol not in funcs:
                findings.append(_gate_finding("remediation", "remediation_unverified", "high", "new", path, symbol or path, 1,
                                              "Refactor target could not be verified",
                                              f"Could not measure {symbol or path} at {head[:8]}.",
                                              {"category": category, "target": max_c},
                                              "Ensure the target function is present and parseable."))
            elif funcs[symbol]["complexity"] > max_c:
                actual = funcs[symbol]["complexity"]
                findings.append(_gate_finding("remediation", "remediation_unmet", "high", "new", path, symbol,
                                              funcs[symbol]["line"], "Refactor complexity target not met",
                                              f"{symbol} has {actual} decision points (target <= {max_c}).",
                                              {"category": category, "actual": actual, "target": max_c},
                                              f"Reduce {symbol} to {max_c} decision points or fewer."))
        elif category == "size":
            max_l = int(item.get("target_value") or cfg["oversized_file_lines"])
            text = repo.blobs(head, [path]).get(path)
            if text is None:
                findings.append(_gate_finding("remediation", "remediation_unverified", "high", "new", path, path, 1,
                                              "Refactor target could not be verified",
                                              f"Could not read {path} at {head[:8]}.",
                                              {"category": category, "target": max_l},
                                              "Ensure the target file is present in the resulting commit."))
            elif len(text.splitlines()) >= max_l:
                actual = len(text.splitlines())
                findings.append(_gate_finding("remediation", "remediation_unmet", "high", "new", path, path, 1,
                                              "Refactor file size target not met",
                                              f"{path} has {actual} lines (target < {max_l}).",
                                              {"category": category, "actual": actual, "target": max_l},
                                              f"Reduce {path} below {max_l} lines."))
        elif category == "dependencies":
            exclusions = sorted(set(cfg["exclude"]))
            g = _Python(repo, head, head, exclusions, cfg["max_python_files"]).graphs()
            mod = module_name(path)
            if g is None:
                findings.append(_gate_finding("remediation", "remediation_unverified", "high", "new", path, mod, 1,
                                              "Circular dependency check could not be verified",
                                              f"Python import graph exceeded {cfg['max_python_files']} files at {head[:8]}.",
                                              {"category": category, "module": mod},
                                              "Reduce Python file scope or verify import cycles manually."))
            elif any(mod in group for group in cycles(g["new"])):
                findings.append(_gate_finding("remediation", "remediation_unmet", "high", "new", path, mod, 1,
                                              "Circular dependency remains",
                                              f"{mod} is still part of an import cycle.",
                                              {"category": category, "module": mod},
                                              "Break the circular dependency between the participating modules."))
    return findings


def runtime_result(root: Path, job: dict, base_branch: str, config: Any, *, final: bool = True) -> dict:
    repo = Repo(root)
    head = repo.resolve("HEAD")
    if not head and not (root / ".git").exists():
        return {"version": VERSION, "result": "unsupported", "blocking": [], "findings": [],
                "dimensions": {"baseline": _dimension("unchecked", reason="no Git history is available")}}
    state = _state(root, job)
    base = state.get("base") if "base" in state else (repo.merge_base(base_branch, head) if head and base_branch else None)
    if not head or not base or not repo.is_ancestor(base, head):
        failed = _failed({"version": VERSION, "base": base, "head": head},
                         "The original baseline is missing or is outside the result's history.", [])
        return _record_verdict(root, job, failed) if final else failed
    approvals = state.get("approval", {})
    accepted = approvals.get("ids", []) if (approvals.get("base"), approvals.get("head")) == (base, head) else []
    tools = [test_commands.ExtraTestCommand(**tool) for tool in state.get("analyzers", [])]
    project_file = Path(getattr(config, "runtime_dir", root / ".orchestrator")) / "project.json"
    digest = change = ""
    try:
        policy = _runtime_policy(project_file)
        fingerprint = hashlib.sha256(json.dumps(policy, sort_keys=True).encode()).hexdigest()
        if "runtime_policy" in state and (change := _policy_change(root, state["runtime_policy"], policy)):
            digest = fingerprint
    except (ValueError, TypeError, OSError, AttributeError):
        fingerprint, digest, change = "unreadable", "unreadable", "they can't be read"
    record = evaluate(root, base, head, analyzers=tools, accepted=accepted, runtime_policy_digest=digest, policy_change=change)
    if isinstance(job.get("remediation_target"), (dict, list)):
        cfg, _ = load_settings(repo.blobs(base, [CONFIG_FILE]).get(CONFIG_FILE))
        rem = remediation_findings(repo, head, job["remediation_target"], cfg)
        if rem:
            all_findings = list(record.get("findings") or []) + rem
            record.update(_verdict(all_findings, accepted))
    record.update(runtime_policy_fingerprint=fingerprint, accepted_ids=accepted)
    return _record_verdict(root, job, record) if final else record


def _record_verdict(root: Path, job: dict, record: dict) -> dict:
    if job.get("job_id"):
        verdict = {
            "base": record.get("base"), "head": record.get("head"), "blocking": record.get("blocking", []),
            "ids": [finding["id"] for finding in record.get("findings", [])],
            "accepted_ids": record.get("accepted_ids", []),
            "runtime_policy_fingerprint": record.get("runtime_policy_fingerprint"),
        }
        private_files.update_json(_state_path(root, job["job_id"]), lambda state: {**state, "verdict": verdict})
    return record


def completion_blocked(root: Path, job: dict) -> bool:
    return bool(hold_reason(root, job))


def hold_reason(root: Path, job: dict) -> str:
    """Why the gate doesn't let the job finish, for a person, or "". Honors the held verdict even if a job record changed since
    the worker evaluated it. A check that hasn't run is said to be that, never a failure."""
    state = _state(root, job)
    verdict = state.get("verdict")
    if not verdict:
        return "The engineering quality check hasn't run on this work yet." if ("base" in state or job.get("quality_hold") or job.get("remediation_target")) else ""
    approval = state.get("approval", {})
    if verdict["blocking"]:
        record = job.get("quality_gate") if isinstance(job.get("quality_gate"), dict) else {}
        titles = list(dict.fromkeys(f"{f.get('title')} ({f['files'][0]})" if f.get("files") else str(f.get("title"))
                                    for f in record.get("findings") or [] if f.get("id") in set(verdict["blocking"]) and f.get("title")))
        found = "; ".join(titles[:3]) + (f"; and {len(titles) - 3} more" if len(titles) > 3 else "")
        return f"The engineering quality check found something to settle{f': {found}' if found else ''}."
    if not set(verdict.get("accepted_ids", [])) <= set(approval.get("ids", [])):
        return "The engineering quality check has findings nobody has accepted yet."
    if state.get("policy_path"):
        try:
            policy = _runtime_policy(Path(state["policy_path"]))
            current = hashlib.sha256(json.dumps(policy, sort_keys=True).encode()).hexdigest()
        except (ValueError, TypeError, OSError, AttributeError):
            return "The engineering quality check's settings can't be read."
        if current != verdict.get("runtime_policy_fingerprint"):
            return "The engineering quality check's settings changed after it ran, so it has to run again."
    branch = job.get("branch")
    if branch and verdict["head"] != Repo(root).resolve(branch):
        return "The code changed after the engineering quality check ran, so it has to run again."
    return ""


def approval_current(root: Path, job: dict) -> bool:
    hold = job.get("quality_hold") or {}
    approved = _state(root, job).get("approval", {})
    return (bool(hold.get("blocking")) and hold.get("head") == approved.get("head") == Repo(root).resolve("HEAD")
            and hold.get("base") == approved.get("base") and set(hold["blocking"]) <= set(approved.get("ids", [])))


def reset_approval(root: Path, job: dict) -> None:
    if job.get("job_id"):
        private_files.update_json(_state_path(root, job["job_id"]),
                                  lambda state: {key: value for key, value in state.items() if key != "approval"})
    job.pop("quality_accepted", None)
    if isinstance(job.get("quality_hold"), dict):
        job["quality_hold"].pop("answered", None)


HOLD_ASKER = "quality_gate"  # clarification_asker of a job the gate stopped: job_actions.answer accepts or reverts


def hold_question(record: dict[str, Any]) -> str:
    """What a person is asked when the gate blocks a job. Their answer is the justification kept with the acceptance."""
    blocking = [f for f in record.get("findings") or [] if f["id"] in set(record.get("blocking") or [])]
    lines = "; ".join(f"{f['title']} ({f['files'][0]})" for f in blocking[:5])
    return (f"The quality gate stopped this job: {lines}. Reply with why this is needed to accept it and continue, or reply "
            "starting with \"revert\" to have the builder undo it.")


def accept(job: dict[str, Any], reason: str, when: str, ids: list[str] | None = None, *, root: Path | None = None) -> list[str]:
    """A person accepts findings: by default the ones blocking the job. The ids join `quality_accepted`, the reason is
    kept as the justification (`quality_justifications`), and once nothing blocking is left the hold is marked answered,
    so the job's next run carries on from the gate instead of building again. The one implementation behind the job
    page, `job_actions.py quality-accept` and an answer to the hold's question. Returns the ids accepted."""
    if root is not None:
        gate = _state(root, job).get("verdict", {})
        available = set(gate.get("ids", [])) | set(gate.get("blocking", []))
    else:
        gate = job.get("quality_gate") if isinstance(job.get("quality_gate"), dict) else {}
        available = set(gate.get("blocking") or []) | {finding["id"] for finding in gate.get("findings", [])}
    non_waivable = {f["id"] for f in (job.get("quality_gate") or {}).get("findings") or [] if f.get("dimension") == "remediation"}
    available -= non_waivable
    chosen = sorted(({str(i) for i in ids} & available) if ids else (set(gate.get("blocking") or []) - non_waivable))
    if not chosen or not reason.strip():
        return []
    if root is not None:
        if not job.get("job_id") or not gate.get("base") or not gate.get("head"):
            return []

        def approve(state):
            if state.get("verdict") != gate:
                return
            prior = state.get("approval", {})
            pair = (gate["base"], gate["head"])
            earlier = set(prior.get("ids", [])) if (prior.get("base"), prior.get("head")) == pair else set()
            state["approval"] = {"base": pair[0], "head": pair[1], "ids": sorted(earlier | set(chosen)), "reason": reason[:2000]}

        state = private_files.update_json(_state_path(root, job["job_id"]), approve)
        if state.get("verdict") != gate:
            return []
        job["quality_accepted"] = state["approval"]["ids"]
    else:
        job["quality_accepted"] = sorted(set(job.get("quality_accepted") or []) | set(chosen))
    job["quality_justifications"] = [*(job.get("quality_justifications") or []),
                                     {"ids": chosen, "reason": reason[:2000], "head": gate.get("head"), "at": when}][-20:]
    hold = job.get("quality_hold")
    if isinstance(hold, dict) and set(hold.get("blocking") or []) <= set(job["quality_accepted"]):
        hold["answered"] = when
    return chosen


def rejects(answer: str) -> bool:
    return bool(re.match(r"(?:revert|undo|no)\b", answer.strip(), re.I))


def summary(record: dict[str, Any]) -> str:
    """One line for logs and the review brief."""
    if record.get("result") == "error":
        return f"Quality gate: error ({record.get('error')})"
    if record.get("result") == "unsupported":
        return "Quality gate: unsupported (no Git history is available)"
    c = record.get("counts") or {}
    unchecked = sorted(k for k, d in (record.get("dimensions") or {}).items() if d.get("status") != "checked")
    return (f"Quality gate: {record.get('result')} — {c.get('new', 0)} new, {c.get('worsened', 0)} worsened, "
            f"{c.get('preexisting', 0)} pre-existing, {c.get('accepted', 0)} accepted"
            + (f"; not checked: {', '.join(unchecked)}" if unchecked else ""))
