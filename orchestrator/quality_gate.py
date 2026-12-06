"""Did the job leave the code harder to maintain than it found it?

The engineering-quality regression gate (Continuous Engineering Quality, part 1). It compares the code at the job's
starting commit (the baseline) with the code it produced, using the same rules for both, and reports only what the job
made worse. Debt that was already there is counted but never blamed on the job.

Dimensions, each reported as `checked`, `partial` or `unchecked` (with the reason), or `error`. An unavailable analyzer is never a pass:

  complexity    branch count and length of each function. Python only, measured with the standard library's `ast`
                as the free built-in path; other languages are unchecked until a project tool is wired in.
  dependencies  import cycles between the project's own Python modules, at module level (an import inside a function
                is lazy and breaks no cycle).
  growth        an already oversized file that grew further. Advisory only: a smaller file is not better architecture.
  duplication   cruft_check: a definition the project already has, or the same block pasted twice in the change.
  dead_code     cruft_check: a new definition nothing uses.
  lint          the project's own lint and static-analysis commands (test_commands with `new_violations_only`), which the
                build-and-test step already runs and gates on. This only says whether any are configured.
  integrity     whether the change weakens the checks themselves: edits to quality configuration, exemptions, the
                known-failures list or other protected paths, and newly added suppression comments.

Protection: the gate's settings (`.quality-gate.json`: thresholds, exclusions, protected paths) and the generated or
vendored marks in `.gitattributes` are read from the baseline commit, never from the change, so a job cannot loosen
the rules it is judged by. It can change them for later jobs only through an `integrity` finding, which blocks until a
person accepts it.

Enforcement here is deliberately narrow: only a `high` finding blocks: a change to protected quality configuration, or
the gate being unable to tell (it fails closed). Everything else is recorded on the job and surfaced for review. Thresholds are starting points, to be
calibrated against evidence rather than treated as standards.

Findings extend cruft_check's shape (id, kind, severity, title, detail, files, line) with `dimension`, `status`
(new / worsened / preexisting), `evidence` and `remediation`. Ids name the file and symbol, never a line number, so an
acceptance survives unrelated edits. Identical inputs give identical output: no clocks, no ordering from sets.
"""
from __future__ import annotations

import ast
import fnmatch
import hashlib
import json
import os
import re
import subprocess
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterable

from orchestrator import architecture, boundaries, cruft_check
from orchestrator.import_graph import child_blocks, cycles, import_graph, module_name
from orchestrator.scope_check import _ignored

VERSION = 1
CONFIG_FILE = ".quality-gate.json"
DEFAULTS: dict[str, Any] = {
    "complexity_max": 15,         # a new function over this many decision points
    "complexity_worsened_by": 5,  # an existing function that gained this many, ending at complexity_warn or more
    "complexity_warn": 10,
    "function_lines_max": 100,    # a new function longer than this
    "function_grew_by": 40,       # an existing function that grew this much, ending over function_lines_max
    "oversized_file_lines": 1500, # a file this long at the baseline is already oversized ...
    "oversized_file_grew_by": 100,  # ... and growing it by this much more is worth a look
    "max_python_files": 4000,     # past this, the built-in import graph says unchecked rather than taking minutes
    "exclude": [],                # extra globs that are generated, vendored or otherwise exempt
    "protected": [],              # extra paths whose change needs a person's approval
}
# Configuration that tells analyzers what to check. A job changing any of it changes the rules it is judged by.
QUALITY_CONFIG = (CONFIG_FILE, "tests/known_failures.txt", "ruff.toml", ".ruff.toml", ".flake8",
                  ".pylintrc", "pylintrc", "mypy.ini", ".mypy.ini", ".swiftlint.yml", ".swiftlint.yaml", ".eslintrc",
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
MAX_FINDINGS = 40
SEVERITY_ORDER = {"high": 0, "medium": 1, "low": 2}
STATUS_ORDER = {"new": 0, "worsened": 1, "preexisting": 2}
# Significant deterioration a person must justify (or the builder remedy) before the job goes on: measured, not guessed.
# Heuristic findings (duplication, dead code, size) stay advisory; verified violations (`high`) block outright.
JUSTIFY_KINDS = ("complex_function", "import_cycle")

Runner = Callable[..., "tuple[int, bytes]"]


# ---------------------------------------------------------------------------------------------------------- git plumbing

def _run_git(root: Path, args: list[str], stdin: bytes | None = None, timeout: float = 60.0) -> tuple[int, bytes]:
    env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0"}
    try:
        done = subprocess.run(["git", *args], cwd=root, input=stdin, capture_output=True, timeout=timeout, env=env)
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
        return self.text("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}") if ref else None

    def is_ancestor(self, ancestor: str, commit: str) -> bool:
        return self._run(self.root, ["merge-base", "--is-ancestor", ancestor, commit], None, 30.0)[0] == 0

    def merge_base(self, a: str, b: str) -> str | None:
        return self.text("merge-base", a, b)

    def diff(self, base: str, head: str, *args: str) -> str:
        return self.text("diff", "--no-renames", *args, base, head, timeout=120.0) or ""

    def files(self, rev: str) -> list[str]:
        out = self.text("ls-tree", "-r", "--name-only", rev, timeout=60.0)
        return sorted(out.splitlines()) if out else []

    def blobs(self, rev: str, paths: Iterable[str]) -> dict[str, str | None]:
        """Each path's text at `rev`, None where it doesn't exist. One `git cat-file --batch` for all of them."""
        paths = list(dict.fromkeys(paths))
        if not paths:
            return {}
        code, out = self._run(self.root, ["cat-file", "--batch"], "".join(f"{rev}:{p}\n" for p in paths).encode(), 120.0)
        result: dict[str, str | None] = {p: None for p in paths}
        if code != 0:
            raise RuntimeError("git cat-file failed")
        pos = 0
        for p in paths:
            end = out.index(b"\n", pos)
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
    if before >= cfg["oversized_file_lines"] and after - before >= cfg["oversized_file_grew_by"]:
        return _gate_finding("growth", "oversized_file_grew", "low", "worsened", path, "file", 1,
                        f"{path} was already {before} lines and grew by {after - before}",
                        "New responsibility added to an already large module. Advisory: size alone is not a defect.",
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
                       extra_protected: list[str], exclusions: list[str]) -> list[dict[str, Any]]:
    """Changes that weaken the checks: protected configuration edited, quality sections of shared manifests edited
    (`manifests`: path to its text before and after), and suppression comments added to code."""
    out = []
    for path in changed_paths:
        if protected(path, extra_protected):
            out.append(_gate_finding("integrity", "quality_config_changed", "high", "new", path, "config", 1,
                                f"Quality configuration changed: {path}",
                                "The change edits what the quality checks look at. It applies to later jobs only after a person accepts it.",
                                {"path": path}, "Revert it, or ask a person to accept it with the reason it is needed."))
    for path, (old, new) in sorted(manifests.items()):
        if path == architecture.RECORD_PATH:  # the module boundaries, not the rest of the record (stack, notes, history)
            if boundaries.fingerprint(boundaries.of_record(_record(old))) != boundaries.fingerprint(boundaries.of_record(_record(new))):
                out.append(_gate_finding("integrity", "boundaries_changed", "high", "new", path, "boundaries", 1,
                                         "The architecture's module boundaries changed",
                                         "The change redefines which module owns what or which may depend on which. "
                                         "Boundary changes need a person's approval, separate from the code.",
                                         {"path": path}, "Revert it and fit the code to the boundaries, or ask a person to approve the new ones."))
            if _record(old).get("status") == "approved" and _record(new).get("status") != "approved":
                out.append(_gate_finding("integrity", "boundaries_changed", "high", "new", path, "approval", 1,
                                         "The architecture is no longer marked approved",
                                         "Without approval, boundary violations stop blocking later jobs. Only a person "
                                         "withdraws an approval.", {"path": path},
                                         "Revert the status, or ask a person to withdraw the approval."))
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
        added = cruft_check.parse_added(repo.text("diff", "-U0", "--no-renames", f"{base}...{head}", timeout=120.0) or "")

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

    return cruft_check.evaluate(added, defined_elsewhere, mentions, list(accepted or []))


# ---------------------------------------------------------------------------------------------------------- the gate

def _dimension(status: str, tool: str = "", reason: str = "") -> dict[str, str]:
    return {"status": status, **({"tool": tool} if tool else {}), **({"reason": reason} if reason else {})}


def evaluate(root: Path, base: str, head: str, *, accepted: list[str] | None = None, lint_tools: list[str] | None = None,
             run: Runner | None = None, scope: set[str] | None = None) -> dict[str, Any]:
    """The gate's verdict on the change from `base` (a commit, the job's starting point) to `head`. Never raises. A
    dimension that fails is recorded as `error`; when the gate can't tell whether the change weakens the checks at all
    (the integrity dimension or the whole gate failed), it fails closed: a blocking finding a person can accept.
    `scope`: judge only findings in these files (the integrated result of a job's parts, whose range also holds other
    jobs merged meanwhile); measuring still covers the whole range, so a cycle closed by two parts is found."""
    repo = Repo(root, run)
    base_sha, head_sha = repo.resolve(base), repo.resolve(head)
    record: dict[str, Any] = {"version": VERSION, "base": base_sha or base, "head": head_sha or head}
    accepted = list(accepted or [])
    if not base_sha or not head_sha:
        return _failed(record, f"Couldn't find the commits to compare ({base}..{head}).", accepted)
    record["tree"] = repo.text("rev-parse", "--verify", "--quiet", f"{head_sha}^{{tree}}") or ""  # the code itself (reviews bind to it)
    try:
        return {**record, **_evaluate(repo, base_sha, head_sha, accepted, list(lint_tools or []), scope)}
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


def _architecture(record: dict[str, Any], python_graphs: _Python, python: list[str],
                  other: list[str]) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """The approved architecture's dependency rules (boundaries.py), as they are at the baseline: a dependency between
    modules that a rule forbids and that wasn't there before. High when the architecture is approved, medium while it
    is only a working assumption."""
    bounds = boundaries.of_record(record)
    if not bounds["modules"] or not bounds["rules"]:
        return _dimension("unchecked", reason="the architecture record defines no modules and dependency rules"), []
    if not python:
        return (_dimension("partial", "boundaries", f"no dependency analyzer for {', '.join(other)}") if other
                else _dimension("checked", "boundaries")), []
    g = python_graphs.graphs()
    if g is None:
        return _dimension("unchecked", reason=f"more than {python_graphs.limit} Python files"), []
    before = set(boundaries.violating_imports(boundaries.module_edges(g["old"], g["old_paths"], bounds["modules"]), bounds["rules"]))
    after = boundaries.violating_imports(boundaries.module_edges(g["new"], g["new_paths"], bounds["modules"]), bounds["rules"])
    severity = "high" if record.get("status") == "approved" else "medium"
    grouped: dict[tuple[str, str, str], list[str]] = {}  # (file, from module, to module) -> files it newly imports
    for (src, dst), (a, b_) in sorted(after.items()):
        if (src, dst) not in before:  # an import that already broke the rule is existing debt, however many there are
            grouped.setdefault((src, a, b_), []).append(dst)
    out = []
    for (src, a, b_), targets in sorted(grouped.items()):
        rule = boundaries.describe(boundaries.violation(a, b_, bounds["rules"]) or {})
        out.append(_gate_finding("architecture", "boundary_violation", severity, "new", src, f"{a}->{b_}", 1,
                                 f"{a} now depends on {b_}", f"Breaks the rule: {rule}. {src} imports {', '.join(targets[:3])}.",
                                 {"from": a, "to": b_, "rule": rule, "imports": targets[:10]},
                                 f"Reach {b_} through a module allowed to use it, or move the code to the module that "
                                 "owns the behavior. Changing the boundary itself needs a person's approval."))
    dim = _dimension("partial", "boundaries", f"no dependency analyzer for {', '.join(other)}") if other \
        else _dimension("checked", "boundaries")
    return dim, out


def _production(in_scope: list[str], generated: set[str],
                after: dict[str, str | None]) -> tuple[list[str], list[str], list[str]]:
    """The changed production source that still exists: all of it, the Python part, and the other languages' suffixes.
    Tests are not scored for complexity or size."""
    production = [p for p in in_scope if p not in generated and after.get(p) is not None and cruft_check.reviewable(p)]
    python = [p for p in production if p.endswith(".py")]
    return production, python, sorted({PurePosixPath(p).suffix for p in production} - {".py"})


def _lint(tools: list[str]) -> dict[str, str]:
    if not tools:
        return _dimension("unchecked", reason="no lint or static analysis command is configured")
    return _dimension("checked", ", ".join(sorted(tools)), "runs in the build-and-test step")


def _verdict(findings: list[dict[str, Any]], accepted: list[str]) -> dict[str, Any]:
    """Accepted findings dropped, the rest ordered, counted and judged. A `high` finding blocks; significant
    deterioration (JUSTIFY_KINDS, made by this change) needs a justification; anything else is advisory."""
    open_findings = [f for f in findings if f["id"] not in set(accepted)]
    open_findings.sort(key=lambda f: (SEVERITY_ORDER[f["severity"]], STATUS_ORDER[f["status"]], f["files"][0], f["id"]))
    blocking = [f["id"] for f in open_findings if f["severity"] == "high"]
    justify = [f["id"] for f in open_findings
               if f["severity"] == "medium" and f["status"] != "preexisting" and f["kind"] in JUSTIFY_KINDS]
    counts = {s: sum(1 for f in open_findings if f["status"] == s) for s in STATUS_ORDER}
    counts["accepted"] = len(findings) - len(open_findings)
    made_worse = any(f["status"] != "preexisting" for f in open_findings)
    result = "blocked" if blocking else "justify" if justify else "advisory" if made_worse else "passed"
    return {"result": result, "counts": counts, "blocking": blocking, "justify": justify,
            "findings": open_findings[:MAX_FINDINGS],
            "truncated": max(0, len(open_findings) - MAX_FINDINGS)}


def _guarded(dims: dict[str, dict[str, str]], name: str,
             step: Callable[[], tuple[dict[str, str], list[dict[str, Any]]]]) -> list[dict[str, Any]]:
    """One dimension's findings, its status recorded in `dims`. A failure is that dimension's `error`, not a pass."""
    try:
        dims[name], found = step()
        return found
    except Exception as exc:  # recorded, never a pass
        dims[name] = _dimension("error", reason=f"{type(exc).__name__}: {exc}"[:300])
        return []


def _in_scope(finding: dict[str, Any], scope: set[str]) -> bool:
    """Whether a finding concerns these files: a cycle when any of its modules is one of them."""
    if finding["kind"] == "integrity_unverified" or set(finding.get("files") or []) & scope:
        return True
    modules = set((finding.get("evidence") or {}).get("modules") or [])
    return bool(modules and modules & {module_name(p) for p in scope})


def _evaluate(repo: Repo, base: str, head: str, accepted: list[str], lint_tools: list[str],
              scope: set[str] | None = None) -> dict[str, Any]:
    settings = repo.blobs(base, [CONFIG_FILE, ".gitattributes", architecture.RECORD_PATH])  # the baseline's rules, whatever the change says
    cfg, problems = load_settings(settings[CONFIG_FILE])
    exclusions = sorted(set(cfg["exclude"]) | set(attribute_exemptions(settings[".gitattributes"])))
    diff = repo.diff(base, head, "-U0")
    changed = [line.split("\t", 1)[1] for line in repo.diff(base, head, "--name-status").splitlines() if "\t" in line]

    dims: dict[str, dict[str, str]] = {}
    findings = _guarded(dims, "integrity", lambda: (_dimension("checked", "quality_gate"), integrity_findings(
        diff, changed, _quality_manifests(repo, base, head, changed), cfg["protected"], exclusions)))
    if dims["integrity"]["status"] == "error":  # fail closed: a weakened check must not slip through a crash
        findings.append(_unverified(head, dims["integrity"]["reason"]))

    in_scope = [p for p in changed if not exempt(p, exclusions)]
    before, after = repo.blobs(base, in_scope), repo.blobs(head, in_scope)
    generated = {p for p in in_scope if generated_text(after.get(p))}
    added = {p: rows for p, rows in cruft_check.parse_added(diff).items() if p in in_scope and p not in generated}
    production, python, other = _production(in_scope, generated, after)

    findings += _guarded(dims, "complexity", lambda: _complexity(before, after, python, other, added, cfg))
    python_graphs = _Python(repo, base, head, exclusions, cfg["max_python_files"])
    findings += _guarded(dims, "dependencies", lambda: _dependencies(python_graphs, python, other))
    findings += _guarded(dims, "architecture", lambda: _architecture(_record(settings[architecture.RECORD_PATH]),
                                                                     python_graphs, python, other))
    findings += _guarded(dims, "growth", lambda: (_dimension("checked", "line-count"), [
        hit for p in production if before.get(p) is not None
        and (hit := growth_finding(p, len(before[p].splitlines()), len(after[p].splitlines()), cfg))]))
    findings += _guarded(dims, "duplication", lambda: (_dimension("checked", "cruft_check"),
                                                       cruft_findings(cruft_result(repo, base, head, added=added))))
    dims["dead_code"] = dims["duplication"]  # one cruft_check pass answers both
    dims["lint"] = _lint(lint_tools)
    if scope is not None:
        findings = [f for f in findings if _in_scope(f, scope)]
    return {**_verdict(findings, accepted), "config_hash": hashlib.sha256(json.dumps(cfg, sort_keys=True).encode()).hexdigest()[:16],
            "config_problems": problems, "exempt": sorted(set(changed) - set(in_scope) | generated), "dimensions": dims}


# ------------------------------------------------------------------------------------------------------------ for jobs

def job_base(repo_root: Path, job: dict[str, Any], base_branch: str, head: str = "HEAD") -> str | None:
    """The job's starting commit: `quality_base` (recorded when it started executing), else `outcome_base`, else where its
    branch left the base branch. A recorded commit counts only while it is still in the branch's history (a rebase
    leaves it behind)."""
    repo = Repo(repo_root)
    for recorded in (str(job.get("quality_base") or ""), str(job.get("outcome_base") or "")):
        if recorded and repo.resolve(recorded) and repo.is_ancestor(recorded, head):
            return recorded
    return repo.merge_base(base_branch, head) if base_branch else None


def current(record: Any, head: str, accepted: list[str]) -> bool:
    """Whether a saved verdict still describes `head` with these acceptances: a verdict is bound to the exact code."""
    return (isinstance(record, dict) and record.get("version") == VERSION and record.get("head") == head
            and record.get("accepted_ids") == sorted(set(accepted)) and record.get("result") != "error")


HOLD_ASKER = "quality_gate"  # clarification_asker of a job the gate stopped: job_actions.answer accepts or reverts


def held(record: Any) -> list[str]:
    """The findings a job waits on: those that block, then those that need a justification."""
    record = record if isinstance(record, dict) else {}
    return list(dict.fromkeys([*(record.get("blocking") or []), *(record.get("justify") or [])]))


def hold_question(record: dict[str, Any]) -> str:
    """What a person is asked when the gate holds a job. Their answer is the justification kept with the acceptance."""
    ids = set(held(record))
    waiting = [f for f in record.get("findings") or [] if f["id"] in ids]
    lines = "; ".join(f"{f['title']} ({f['files'][0]})" for f in waiting[:5])
    what = "stopped this job" if record.get("blocking") else "found significant deterioration that needs a reason"
    return (f"The quality gate {what}: {lines}. Reply with why this is needed to accept it and continue, or reply "
            "starting with \"revert\" to have the builder undo it.")


def accept(job: dict[str, Any], reason: str, when: str, ids: list[str] | None = None) -> list[str]:
    """A person accepts findings: by default the ones blocking the job. The ids join `quality_accepted`, the reason is
    kept as the justification (`quality_justifications`), and once nothing blocking is left the hold is marked answered,
    so the job's next run carries on from the gate instead of building again. The one implementation behind the job
    page, `job_actions.py quality-accept` and an answer to the hold's question. Returns the ids accepted."""
    gate = job.get("quality_gate") if isinstance(job.get("quality_gate"), dict) else {}
    chosen = sorted({str(i)[:400] for i in ids} if ids else set(held(gate)))
    if not chosen:
        return []
    job["quality_accepted"] = sorted(set(job.get("quality_accepted") or []) | set(chosen))
    job["quality_justifications"] = [*(job.get("quality_justifications") or []),
                                     {"ids": chosen, "reason": reason[:2000], "head": gate.get("head"), "at": when}][-20:]
    hold = job.get("quality_hold")
    if isinstance(hold, dict) and set(hold.get("blocking") or []) <= set(job["quality_accepted"]):
        hold["answered"] = when
    return chosen


def rejects(answer: str) -> bool:
    return answer.strip().lower().startswith(("revert", "undo", "no"))


def summary(record: dict[str, Any]) -> str:
    """One line for logs and the review brief."""
    if record.get("result") == "error":
        return f"Quality gate: error ({record.get('error')})"
    c = record.get("counts") or {}
    unchecked = sorted(k for k, d in (record.get("dimensions") or {}).items() if d.get("status") != "checked")
    return (f"Quality gate: {record.get('result')} — {c.get('new', 0)} new, {c.get('worsened', 0)} worsened, "
            f"{c.get('preexisting', 0)} pre-existing, {c.get('accepted', 0)} accepted"
            + (f"; not checked: {', '.join(unchecked)}" if unchecked else ""))
