from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import time
from dataclasses import asdict, dataclass, field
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
from .discovery import DEFAULT_EXCLUDED_DIRS, is_excluded_path


@dataclass
class ModuleSpec:
    name: str
    paths: list[str] = field(default_factory=list)
    responsibilities: str = ""
    public_interfaces: list[str] = field(default_factory=list)
    allowed_dependencies: list[str] | None = None
    forbidden_dependencies: list[str] = field(default_factory=list)
    shared_services: list[str] = field(default_factory=list)
    validated: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ModuleSpec:
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})


@dataclass
class ArchitectureRecord:
    version: str = "1.0"
    modules: list[ModuleSpec] = field(default_factory=list)
    invariants: list[str] = field(default_factory=list)
    enforce_acyclic: bool = False
    approved_by: str = ""

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["modules"] = [m.to_dict() for m in self.modules]
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ArchitectureRecord:
        mods = [ModuleSpec.from_dict(m) for m in data.get("modules", []) if isinstance(m, dict)]
        kwargs = {k: v for k, v in data.items() if k in cls.__dataclass_fields__ and k != "modules"}
        return cls(**kwargs, modules=mods)


@dataclass
class ObservedSymbol:
    name: str
    kind: str  # "function", "class", "export"
    file: str
    line: int
    signature: str = ""
    doc: str = ""


@dataclass
class ObservedArchitecture:
    repo_root: str
    fingerprint: str
    files: list[str] = field(default_factory=list)
    symbols: list[ObservedSymbol] = field(default_factory=list)
    file_imports: dict[str, list[str]] = field(default_factory=dict)
    module_dependencies: dict[str, list[str]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo_root": self.repo_root,
            "fingerprint": self.fingerprint,
            "files": self.files,
            "symbols": [asdict(s) for s in self.symbols],
            "file_imports": self.file_imports,
            "module_dependencies": self.module_dependencies,
        }


def load_approved_architecture(root: Path) -> ArchitectureRecord | None:
    arch_path = root / ".orchestrator" / "architecture.json"
    if not arch_path.is_file():
        return None
    try:
        data = json.loads(arch_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return ArchitectureRecord.from_dict(data)
    except Exception:
        return None
    return None


def _iter_code_files(root: Path) -> list[Path]:
    exts = {".py", ".ts", ".tsx", ".js", ".jsx", ".swift"}
    files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in DEFAULT_EXCLUDED_DIRS and not d.startswith("."))
        for fname in sorted(filenames):
            p = Path(dirpath) / fname
            if p.suffix not in exts:
                continue
            rel = p.relative_to(root)
            if is_excluded_path(rel, DEFAULT_EXCLUDED_DIRS):
                continue
            files.append(p)
    return sorted(files)


def _python_module_name(rel: str) -> str:
    p = Path(rel)
    parts = list(p.with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _resolve_python_imports(rel: str, tree: ast.AST, known_modules: dict[str, str]) -> list[str]:
    cur_mod = _python_module_name(rel)
    cur_pkg_parts = cur_mod.split(".")[:-1] if "." in cur_mod else []
    imports: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                target = alias.name
                if target in known_modules:
                    imports.add(known_modules[target])
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if node.level > 0:
                up = node.level - 1
                base_parts = cur_pkg_parts[: len(cur_pkg_parts) - up] if up <= len(cur_pkg_parts) else []
                full = ".".join(base_parts + ([mod] if mod else []))
            else:
                full = mod
            if full in known_modules:
                imports.add(known_modules[full])
            for alias in node.names:
                sub = f"{full}.{alias.name}" if full else alias.name
                if sub in known_modules:
                    imports.add(known_modules[sub])
    imports.discard(rel)
    return sorted(imports)


_JS_IMPORT_RE = re.compile(r"""(?:import\s+.*?\s+from\s+|require\s*\(\s*)['"]([^'"]+)['"]""")


def _resolve_js_imports(rel: str, text: str, known_files: set[str]) -> list[str]:
    parent = Path(rel).parent
    imports: set[str] = set()
    for match in _JS_IMPORT_RE.finditer(text):
        spec = match.group(1)
        if not spec.startswith("."):
            continue
        candidate_base = (parent / spec).as_posix()
        # Normalize .. segments
        parts: list[str] = []
        for part in candidate_base.split("/"):
            if part in ("", "."):
                continue
            if part == ".." and parts:
                parts.pop()
            elif part != "..":
                parts.append(part)
        norm = "/".join(parts)
        for suffix in ("", ".ts", ".tsx", ".js", ".jsx", "/index.ts", "/index.tsx", "/index.js"):
            cand = norm + suffix
            if cand in known_files and cand != rel:
                imports.add(cand)
                break
    return sorted(imports)


def observe_repository_architecture(root: Path, approved: ArchitectureRecord | None = None) -> ObservedArchitecture:
    """Inspect repository files, symbols, and import dependencies."""
    root = root.resolve()
    code_files = _iter_code_files(root)
    rel_files = [str(p.relative_to(root)) for p in code_files]
    rel_set = set(rel_files)

    py_modules: dict[str, str] = {}
    for rel in rel_files:
        if rel.endswith(".py"):
            mod = _python_module_name(rel)
            if mod:
                py_modules[mod] = rel

    fp_hash = hashlib.sha256()
    symbols: list[ObservedSymbol] = []
    file_imports: dict[str, list[str]] = {}

    for path, rel in zip(code_files, rel_files):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        fp_hash.update(f"{rel}:{len(text)}\n".encode("utf-8"))

        if path.suffix == ".py":
            try:
                tree = ast.parse(text, filename=rel)
            except SyntaxError:
                continue
            file_imports[rel] = _resolve_python_imports(rel, tree, py_modules)
            for node in ast.iter_child_nodes(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    args = [a.arg for a in node.args.args]
                    doc = (ast.get_docstring(node) or "").splitlines()[0] if ast.get_docstring(node) else ""
                    symbols.append(ObservedSymbol(
                        name=node.name,
                        kind="function",
                        file=rel,
                        line=node.lineno,
                        signature=f"def {node.name}({', '.join(args)})",
                        doc=doc[:120],
                    ))
                elif isinstance(node, ast.ClassDef):
                    doc = (ast.get_docstring(node) or "").splitlines()[0] if ast.get_docstring(node) else ""
                    symbols.append(ObservedSymbol(
                        name=node.name,
                        kind="class",
                        file=rel,
                        line=node.lineno,
                        signature=f"class {node.name}",
                        doc=doc[:120],
                    ))
                    for item in node.body:
                        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                            m_args = [a.arg for a in item.args.args]
                            m_doc = (ast.get_docstring(item) or "").splitlines()[0] if ast.get_docstring(item) else ""
                            symbols.append(ObservedSymbol(
                                name=f"{node.name}.{item.name}",
                                kind="method",
                                file=rel,
                                line=item.lineno,
                                signature=f"def {node.name}.{item.name}({', '.join(m_args)})",
                                doc=m_doc[:120],
                            ))
        elif path.suffix == ".swift":
            file_imports[rel] = []
            for idx, line in enumerate(text.splitlines(), start=1):
                sm = re.match(r"^\s*(?:public\s+|internal\s+|private\s+|open\s+)?(class|struct|enum|protocol|actor|func)\s+([A-Za-z0-9_]+)", line)
                if sm:
                    symbols.append(ObservedSymbol(
                        name=sm.group(2),
                        kind=sm.group(1),
                        file=rel,
                        line=idx,
                        signature=line.strip()[:80],
                    ))
        elif path.suffix in {".ts", ".tsx", ".js", ".jsx"}:
            file_imports[rel] = _resolve_js_imports(rel, text, rel_set)
            for idx, line in enumerate(text.splitlines(), start=1):
                m = re.match(r"^\s*export\s+(?:async\s+)?(?:function|class|const)\s+([A-Za-z0-9_]+)", line)
                if m:
                    symbols.append(ObservedSymbol(name=m.group(1), kind="export", file=rel, line=idx, signature=line.strip()[:80]))

    module_deps: dict[str, set[str]] = {}
    if approved and approved.modules:
        for src_file, targets in file_imports.items():
            src_mod = _owning_module(src_file, approved)
            if not src_mod:
                continue
            for tgt_file in targets:
                tgt_mod = _owning_module(tgt_file, approved)
                if tgt_mod and tgt_mod.name != src_mod.name:
                    module_deps.setdefault(src_mod.name, set()).add(tgt_mod.name)

    return ObservedArchitecture(
        repo_root=str(root),
        fingerprint=fp_hash.hexdigest()[:16],
        files=rel_files,
        symbols=symbols,
        file_imports=file_imports,
        module_dependencies={k: sorted(v) for k, v in sorted(module_deps.items())},
    )


def _owning_module(rel_path: str, approved: ArchitectureRecord) -> ModuleSpec | None:
    best: ModuleSpec | None = None
    best_len = -1
    for mod in approved.modules:
        for prefix in mod.paths:
            norm = prefix.rstrip("/")
            if rel_path == norm or rel_path.startswith(norm + "/"):
                if len(norm) > best_len:
                    best = mod
                    best_len = len(norm)
    return best


def _find_cycles(graph: dict[str, list[str]]) -> list[list[str]]:
    cycles: list[list[str]] = []
    state: dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=done
    stack: list[str] = []

    def dfs(node: str) -> None:
        state[node] = 1
        stack.append(node)
        for nxt in graph.get(node, []):
            st = state.get(nxt, 0)
            if st == 1:
                idx = stack.index(nxt)
                cycles.append(stack[idx:] + [nxt])
            elif st == 0:
                dfs(nxt)
        stack.pop()
        state[node] = 2

    for n in sorted(graph):
        if state.get(n, 0) == 0:
            dfs(n)
    return cycles


def run_architecture_fitness_checks(
    root: Path,
    scope_files: list[str] | None = None,
) -> tuple[AnalyzerStatus, list[Finding]]:
    """Run executable architecture fitness checks from .orchestrator/architecture.json."""
    t0 = time.monotonic()
    root = root.resolve()
    approved = load_approved_architecture(root)
    if approved is None:
        return AnalyzerStatus(
            name="architecture_fitness",
            availability=AnalyzerAvailability.NOT_APPLICABLE.value,
            outcome=AnalyzerExecutionOutcome.NOT_APPLICABLE.value,
            required=False,
            config_source=None,
            message="No .orchestrator/architecture.json configured.",
            duration_ms=int((time.monotonic() - t0) * 1000),
        ), []

    observed = observe_repository_architecture(root, approved=approved)
    findings: list[Finding] = []
    scope_set = set(scope_files) if scope_files is not None else None

    for src_file, targets in observed.file_imports.items():
        if scope_set is not None and src_file not in scope_set:
            continue
        src_mod = _owning_module(src_file, approved)
        if not src_mod:
            continue
        for tgt_file in targets:
            tgt_mod = _owning_module(tgt_file, approved)
            if not tgt_mod or tgt_mod.name == src_mod.name:
                continue

            forbidden = tgt_mod.name in src_mod.forbidden_dependencies
            not_allowed = src_mod.allowed_dependencies is not None and tgt_mod.name not in src_mod.allowed_dependencies
            if forbidden or not_allowed:
                is_validated = src_mod.validated and tgt_mod.validated
                level = InterventionLevel.BLOCKING.value if is_validated else InterventionLevel.ADVISORY.value
                ident = f"architecture_fitness:forbidden_dependency:{src_file}:{src_mod.name}->{tgt_mod.name}"
                findings.append(Finding(
                    finding_id=hashlib.sha256(ident.encode("utf-8")).hexdigest()[:16],
                    identity_key=ident,
                    rule="forbidden_dependency_direction",
                    tool="architecture_fitness",
                    severity="error" if is_validated else "info",
                    level=level,
                    file=src_file,
                    line=1,
                    evidence=f"{src_mod.name} ({src_file}) imports {tgt_mod.name} ({tgt_file})",
                    provenance=Provenance.DETERMINISTIC.value,
                    explanation=f"Module '{src_mod.name}' is not permitted to depend on '{tgt_mod.name}'.",
                    recommended_action=f"Route through an approved public interface or invert the dependency out of '{src_mod.name}'.",
                ))

            # Public interface check if target module declares explicit public_interfaces
            if tgt_mod.public_interfaces:
                allowed_targets = {p.rstrip("/") for p in tgt_mod.public_interfaces}
                if tgt_file not in allowed_targets and not any(tgt_file.startswith(p + "/") for p in allowed_targets):
                    is_validated = src_mod.validated and tgt_mod.validated
                    level = InterventionLevel.BLOCKING.value if is_validated else InterventionLevel.ADVISORY.value
                    ident = f"architecture_fitness:private_import:{src_file}:{tgt_file}"
                    findings.append(Finding(
                        finding_id=hashlib.sha256(ident.encode("utf-8")).hexdigest()[:16],
                        identity_key=ident,
                        rule="private_module_bypass",
                        tool="architecture_fitness",
                        severity="error" if is_validated else "info",
                        level=level,
                        file=src_file,
                        line=1,
                        evidence=f"{src_file} imports internal file {tgt_file} instead of {tgt_mod.public_interfaces}",
                        provenance=Provenance.DETERMINISTIC.value,
                        explanation=f"Cross-module import from '{src_mod.name}' bypasses '{tgt_mod.name}' public interfaces.",
                        recommended_action=f"Import from {', '.join(tgt_mod.public_interfaces)} instead of {tgt_file}.",
                    ))

    if approved.enforce_acyclic:
        mod_by_name = {m.name: m for m in approved.modules}
        dep_graph = observed.module_dependencies if approved.modules else observed.file_imports
        for cycle in _find_cycles(dep_graph):
            cycle_str = " -> ".join(cycle)
            ident = f"architecture_fitness:cycle:{'->'.join(sorted(set(cycle)))}"
            all_validated = all(mod_by_name[m].validated for m in cycle if m in mod_by_name)
            level = InterventionLevel.BLOCKING.value if all_validated else InterventionLevel.ADVISORY.value
            first_node = cycle[0]
            first_file = (mod_by_name[first_node].paths[0] if first_node in mod_by_name and mod_by_name[first_node].paths else first_node)
            findings.append(Finding(
                finding_id=hashlib.sha256(ident.encode("utf-8")).hexdigest()[:16],
                identity_key=ident,
                rule="dependency_cycle",
                tool="architecture_fitness",
                severity="error" if all_validated else "info",
                level=level,
                file=first_file,
                line=1,
                evidence=f"Dependency cycle: {cycle_str}",
                provenance=Provenance.DETERMINISTIC.value,
                explanation=f"Circular dependency detected: {cycle_str}.",
                recommended_action="Break the cycle by extracting shared abstractions or inverting a dependency.",
            ))

    has_blocking = any(f.level == InterventionLevel.BLOCKING.value for f in findings)
    return AnalyzerStatus(
        name="architecture_fitness",
        availability=AnalyzerAvailability.CONFIGURED_AVAILABLE.value,
        outcome=AnalyzerExecutionOutcome.VIOLATION.value if has_blocking else AnalyzerExecutionOutcome.OK.value,
        required=True,
        version=approved.version,
        config_source=".orchestrator/architecture.json",
        duration_ms=int((time.monotonic() - t0) * 1000),
    ), findings


_STOPWORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "into", "when", "where",
    "have", "should", "must", "will", "add", "fix", "update", "make", "use", "using",
    "new", "file", "code", "test", "tests", "task", "feature", "bug", "job",
})


def _extract_keywords(text: str) -> list[str]:
    tokens = re.findall(r"[A-Za-z_][A-Za-z0-9_]{2,}", text)
    seen: list[str] = []
    for tok in tokens:
        camel_split = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", tok).lower()
        for sub in re.split(r"_+", camel_split):
            if len(sub) >= 3 and sub not in _STOPWORDS and sub not in seen:
                seen.append(sub)
    return seen[:40]


def build_reuse_context(
    root: Path,
    query_text: str,
    likely_files: list[str] | None = None,
    max_matches: int = 8,
) -> dict[str, Any]:
    """Build targeted architectural & reuse context before planning/building/reviewing."""
    root = root.resolve()
    approved = load_approved_architecture(root)
    observed = observe_repository_architecture(root, approved=approved)
    keywords = _extract_keywords(query_text)

    # 1. Rank relevant existing symbols by keyword overlap in name, signature, doc, and path
    scored_symbols: list[tuple[int, ObservedSymbol]] = []
    for sym in observed.symbols:
        hay = f"{sym.name} {sym.signature} {sym.doc} {sym.file}".lower()
        score = sum(2 if kw in sym.name.lower() else 1 for kw in keywords if kw in hay)
        if likely_files and sym.file in likely_files:
            score += 2
        if score > 0:
            scored_symbols.append((score, sym))
    scored_symbols.sort(key=lambda item: (-item[0], item[1].file, item[1].line))
    relevant_impls = [
        {
            "symbol": sym.name,
            "kind": sym.kind,
            "file": sym.file,
            "line": sym.line,
            "signature": sym.signature,
            "doc": sym.doc,
        }
        for _score, sym in scored_symbols[:max_matches]
    ]

    # 2. Identify owning modules & invariants
    candidate_files = list(dict.fromkeys([*(likely_files or []), *(item["file"] for item in relevant_impls)]))
    owning_modules: list[dict[str, Any]] = []
    if approved and approved.modules:
        seen_mods: set[str] = set()
        for cf in candidate_files:
            mod = _owning_module(cf, approved)
            if mod and mod.name not in seen_mods:
                seen_mods.add(mod.name)
                owning_modules.append({
                    "name": mod.name,
                    "responsibilities": mod.responsibilities,
                    "public_interfaces": mod.public_interfaces,
                    "forbidden_dependencies": mod.forbidden_dependencies,
                    "shared_services": mod.shared_services,
                })

    # 3. Existing callers and tests for candidate files
    callers: list[str] = []
    related_tests: list[str] = []
    candidate_set = set(candidate_files)
    for src_file, targets in observed.file_imports.items():
        if any(t in candidate_set for t in targets):
            if src_file.startswith("tests/") or Path(src_file).name.startswith("test_"):
                related_tests.append(src_file)
            else:
                callers.append(src_file)

    return {
        "has_approved_architecture": approved is not None,
        "owning_modules": owning_modules,
        "invariants": approved.invariants if approved else [],
        "relevant_implementations": relevant_impls,
        "existing_callers": sorted(set(callers))[:10],
        "existing_tests": sorted(set(related_tests))[:10],
        "guidance": (
            "Reuse existing implementations listed above where applicable instead of creating duplicates. "
            "Respect module ownership, public interfaces, and dependency rules."
        ),
    }


def format_reuse_context_markdown(context: dict[str, Any]) -> str:
    """Render a compact prompt-ready architectural & reuse brief."""
    lines = ["### Architectural & Reuse Context"]
    if context.get("owning_modules"):
        lines.append("**Owning Modules:**")
        for mod in context["owning_modules"]:
            resp = f" — {mod['responsibilities']}" if mod.get("responsibilities") else ""
            lines.append(f"- `{mod['name']}`{resp}")
            if mod.get("public_interfaces"):
                lines.append(f"  - Public interfaces: {', '.join(mod['public_interfaces'])}")
            if mod.get("forbidden_dependencies"):
                lines.append(f"  - Forbidden dependencies: {', '.join(mod['forbidden_dependencies'])}")
    if context.get("invariants"):
        lines.append("**Architectural Invariants:**")
        for inv in context["invariants"]:
            lines.append(f"- {inv}")
    if context.get("relevant_implementations"):
        lines.append("**Relevant Existing Implementations (prefer reuse):**")
        for impl in context["relevant_implementations"]:
            doc = f" — {impl['doc']}" if impl.get("doc") else ""
            lines.append(f"- `{impl['file']}:{impl['line']}` `{impl['signature']}`{doc}")
    if context.get("existing_callers"):
        lines.append(f"**Existing Callers:** {', '.join(context['existing_callers'])}")
    if context.get("existing_tests"):
        lines.append(f"**Relevant Tests:** {', '.join(context['existing_tests'])}")
    lines.append(f"**Guidance:** {context.get('guidance', '')}")
    return "\n".join(lines)
