"""The import structure of a project's own Python modules, read with the standard library's `ast`.

Shared by the quality gate (new import cycles) and the architecture boundaries (which module depends on which). Only
imports that run when a module is imported count: module level and class bodies, not function bodies (a lazy import
breaks no cycle) and not `if TYPE_CHECKING:` blocks. Pure over {path: source}.
"""
from __future__ import annotations

import ast
from pathlib import PurePosixPath


def module_name(path: str) -> str | None:
    if not path.endswith(".py"):
        return None
    parts = list(PurePosixPath(path[:-3]).parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts) if parts and all(p.isidentifier() for p in parts) else None


def child_blocks(node: ast.stmt) -> list[list[ast.stmt]]:
    """The statement lists directly under an `if`, `try` or `with`: what still runs at import time."""
    blocks = [getattr(node, b, None) or [] for b in ("body", "orelse", "finalbody")]
    return blocks + [h.body for h in getattr(node, "handlers", None) or []]


def _import_targets(node: ast.Import | ast.ImportFrom, package: str) -> list[str]:
    """The modules an import statement may load, relative imports resolved against `package`."""
    if isinstance(node, ast.Import):
        return [a.name for a in node.names]
    origin = node.module or ""
    if node.level:
        base = package.split(".") if package else []
        base = base[:len(base) - (node.level - 1)] if node.level > 1 else base
        origin = ".".join([*base, *([node.module] if node.module else [])])
    return [origin, *(f"{origin}.{a.name}" for a in node.names if a.name != "*")] if origin else []


def _module_imports(source: str, module: str, is_package: bool) -> list[str]:
    """Modules imported when `module` is imported: module-level statements and class bodies, not function bodies, and
    not `if TYPE_CHECKING:` blocks."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return []
    package = module if is_package else module.rpartition(".")[0]
    found: list[str] = []

    def walk(nodes: list[ast.stmt]) -> None:
        for node in nodes:
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                found.extend(_import_targets(node, package))
            elif isinstance(node, ast.ClassDef):
                walk(node.body)
            elif isinstance(node, ast.If) and "TYPE_CHECKING" in ast.unparse(node.test):
                walk(node.orelse)
            elif isinstance(node, (ast.If, ast.Try, ast.With)):
                for block in child_blocks(node):
                    walk(block)
    walk(tree.body)
    return found


def import_graph(sources: dict[str, str]) -> dict[str, list[str]]:
    """Edges between the project's own modules, by module name, from {path: source}."""
    names = {module_name(p): p for p in sources if module_name(p)}
    graph: dict[str, list[str]] = {}
    for name, path in sorted(names.items()):
        edges = set()
        for target in _module_imports(sources[path], name, path.endswith("__init__.py")):
            while target and target not in names:  # `from pkg import name` where name isn't a module: the package
                target = target.rpartition(".")[0]
            if target and target != name:
                edges.add(target)
        graph[name] = sorted(edges)
    return graph


def cycles(graph: dict[str, list[str]]) -> list[list[str]]:
    """Strongly connected groups of two or more modules (Tarjan, iterative), each sorted, the list sorted."""
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    out: list[list[str]] = []
    counter = 0
    for start in sorted(graph):
        if start in index:
            continue
        work = [(start, iter(graph.get(start, [])))]
        index[start] = low[start] = counter
        counter += 1
        stack.append(start)
        on_stack.add(start)
        while work:
            node, edges = work[-1]
            advanced = False
            for nxt in edges:
                if nxt not in graph:
                    continue
                if nxt not in index:
                    index[nxt] = low[nxt] = counter
                    counter += 1
                    stack.append(nxt)
                    on_stack.add(nxt)
                    work.append((nxt, iter(graph.get(nxt, []))))
                    advanced = True
                    break
                if nxt in on_stack:
                    low[node] = min(low[node], index[nxt])
            if advanced:
                continue
            work.pop()
            if work:
                low[work[-1][0]] = min(low[work[-1][0]], low[node])
            if low[node] == index[node]:
                group = []
                while True:
                    member = stack.pop()
                    on_stack.discard(member)
                    group.append(member)
                    if member == node:
                        break
                if len(group) > 1:
                    out.append(sorted(group))
    return sorted(out)
