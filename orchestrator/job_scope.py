"""Enforced output boundaries for mockup and test coverage jobs."""
from __future__ import annotations

import json
import os
import platform
import re
import shlex
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

DESIGN_TYPES = {"design", "feature-design"}
TEST_TYPES = {"coverage", "test-audit"}
NONPRODUCTION_TYPES = DESIGN_TYPES | TEST_TYPES
TEST_EXTENSIONS = {".py", ".swift", ".js", ".jsx", ".ts", ".tsx", ".go", ".rs", ".java", ".kt", ".kts", ".cs", ".rb", ".php", ".c", ".cpp", ".h"}


SANDBOX_HELP = "That takes sandbox-exec (part of macOS) or bubblewrap (on Linux, the `bubblewrap` package)."


def sandbox_tool() -> str | None:
    """The program that can hold a process and everything it starts to a set of rules here, or None."""
    return shutil.which({"Darwin": "sandbox-exec", "Linux": "bwrap"}.get(platform.system(), "")) or None


@dataclass
class Boundary:
    """Where a confined process may write. Everything is refused, then each list applies in this order, later ones winning:
    temporary folders, the home folder's hidden folders and `caches`; `deny`; `allow`; `deny_after`; `files`, single files
    (with the temporary names a tool saves them through). `unreadable` files can't be read either. `reserved` paths are among the
    refused ones and may not be there yet: they can't be created either."""
    home: Path
    caches: list[Path] = field(default_factory=list)
    deny: list[Path] = field(default_factory=list)
    allow: list[Path] = field(default_factory=list)
    deny_after: list[Path] = field(default_factory=list)
    files: list[Path] = field(default_factory=list)
    unreadable: list[Path] = field(default_factory=list)
    reserved: list[Path] = field(default_factory=list)


def _real(paths: list[Path]) -> list[str]:
    return list(dict.fromkeys(str(path.resolve()) for path in paths))


def _temporary() -> list[str]:
    return _real([Path(p) for p in ("/tmp", "/var/tmp", "/var/folders", tempfile.gettempdir())])


def _pinned(paths: list[str]) -> str:
    """The folders above protected paths can't be renamed or removed: moving one would take its contents out of the rules."""
    above = dict.fromkeys(str(parent) for path in paths for parent in Path(path).parents)
    return " ".join(f"(deny file-write-unlink (literal {json.dumps(p)}))" for p in above if p != "/")


def _deny(paths: list[str]) -> str:
    return " ".join(f"(deny file-write* (subpath {json.dumps(p)}))" for p in paths)


_EMPTY_FILES = {".json": "{}\n", ".toml": "", ".worktree": ""}  # what an absent settings file says; any other reserved path is a folder


def _reserve(paths: list[Path]) -> None:
    """bubblewrap mounts over a path, so one that isn't there could be created. Put an empty one there where its folder exists."""
    for path in paths:
        if path.parent.is_dir() and not os.path.lexists(path):
            try:
                if path.suffix in _EMPTY_FILES:
                    path.write_text(_EMPTY_FILES[path.suffix], encoding="utf-8")
                else:
                    path.mkdir(mode=0o700)
            except OSError as exc:
                if not path.exists():
                    raise RuntimeError(f"{path} can't be kept from being changed here: {exc}") from exc


def _mounted_parents(paths: list[str], within: list[str]) -> list[str]:
    """The folders between the writable folders `within` and `paths`, outermost first. Mounted on themselves they can't be renamed,
    which would take a protected path out of the rules (`_pinned`, for bubblewrap)."""
    found = {str(parent) for path in paths for parent in Path(path).parents
             if any(Path(root) in parent.parents for root in within) and parent.is_dir()}
    return sorted(found, key=lambda p: (len(Path(p).parts), p))


def confine(command: str, rules: Boundary) -> str:
    """`command`, with it and everything it starts held to `rules`. Raises when this computer can't enforce them."""
    tool, home = sandbox_tool(), str(rules.home)
    deny, allow, after = _real(rules.deny), _real(rules.allow), _real(rules.deny_after)
    if tool and platform.system() == "Darwin":
        for p in rules.files:
            Path(p).parent.mkdir(parents=True, exist_ok=True)
        open_to = [*_temporary(), "/dev", *_real(rules.caches), *allow]
        profile = " ".join([
            "(version 1) (allow default) (deny file-write*)",
            " ".join(f"(allow file-write* (subpath {json.dumps(p)}))" for p in open_to[:len(open_to) - len(allow)]),
            f'(allow file-write* (regex #"^{re.escape(home)}/[.]"))',
            _deny(deny),
            " ".join(f"(allow file-write* (subpath {json.dumps(p)}))" for p in allow),
            _deny(after), _pinned(deny + after),
            " ".join(f'(allow file-write* (regex #"^{re.escape(p)}[^/]*$"))' for p in _real(rules.files)),
            " ".join(f"(deny file-read-data (literal {json.dumps(p)}))" for p in _real(rules.unreadable)),
        ])
        return shlex.join([tool, "-p", profile, "/bin/sh", "-c", command])
    if tool:
        _reserve(rules.reserved)
        hidden = sorted(str(p) for p in rules.home.glob(".*") if p.is_dir() and not p.is_symlink())
        open_to = [*_temporary(), *_real(rules.caches), *hidden]
        inside = _mounted_parents(after, allow)  # mounted after `allow`, so only where `allow` already applies
        above = [p for p in _mounted_parents(deny + after, open_to) if p not in inside]
        args = [tool, "--die-with-parent", "--ro-bind", "/", "/", "--dev-bind", "/dev", "/dev", "--proc", "/proc"]
        for flag, paths in (("--bind", [*open_to, *above]), ("--ro-bind", deny),
                            ("--bind", [*allow, *inside]), ("--ro-bind", after)):
            for path in paths:
                if os.path.exists(path):  # nothing can be mounted over a path that isn't there
                    args += [flag, path, path]
        for path in _real(rules.files):
            if not os.path.exists(path):  # only a file that is there can be opened for writing
                Path(path).write_text("{}\n", encoding="utf-8")
            args += ["--bind", path, path]
        for path in _real(rules.unreadable):
            if os.path.exists(path):
                args += ["--ro-bind", "/dev/null", path]
        return shlex.join([*args, "--", "/bin/sh", "-c", command])
    raise RuntimeError(f"This job needs files kept read-only. {SANDBOX_HELP} No model or tests were started.")


def protect_command(command: str, roots: list[Path]) -> str:
    """Make project files read-only for a process and its descendants; fail closed. For the project's own builds and tests;
    an AI tool gets `permissions.enforce`, which also limits the rest of the computer."""
    paths, tool = _real(roots), sandbox_tool()
    if tool and platform.system() == "Darwin":
        return shlex.join([tool, "-p", f"(version 1) (allow default) {_deny(paths)} {_pinned(paths)}", "/bin/sh", "-c", command])
    if tool:
        args = [tool, "--die-with-parent", "--bind", "/", "/"]
        for path in _mounted_parents(paths, ["/"]):
            args += ["--bind", path, path]
        for path in paths:
            args += ["--ro-bind", path, path]
        return shlex.join([*args, "--", "/bin/sh", "-c", command])
    raise RuntimeError(f"This job needs files kept read-only. {SANDBOX_HELP} No model or tests were started.")


def _relative_path(raw: str) -> PurePosixPath:
    path = PurePosixPath(raw)
    if not raw or str(path) != raw or path.is_absolute() or "\\" in raw or any(part in {".", ".."} or part.startswith(".") for part in raw.split("/")):
        raise ValueError(f"Unsafe output path: {raw}")
    return path


def is_test_file(path: PurePosixPath) -> bool:
    if path.suffix.lower() not in TEST_EXTENSIONS:
        return False
    name = path.name
    test_directory = any(part.lower() in {"test", "tests", "__tests__", "spec", "specs"} or part.endswith(("Tests", "UITests")) for part in path.parts[:-1])
    test_name = bool(re.search(r"(?:^test_.+\.py$|_test\.go$|\.(?:test|spec)\.[cm]?[jt]sx?$|(?:Test|Tests|Spec)\.(?:swift|java|kt|cs)$|_spec\.rb$)", name))
    return test_directory or test_name


def write_files(root: Path, job_type: str, job_id: str, proposals: list[dict]) -> list[str]:
    """Validate the entire batch before writing any file. Models never write the project."""
    root = root.resolve()
    if job_type not in NONPRODUCTION_TYPES or not re.fullmatch(r"[A-Za-z0-9_-]+", job_id):
        raise ValueError("Invalid non-production job")
    if not isinstance(proposals, list) or not proposals:
        raise ValueError("The job must return visual mockups or test files")
    pending: dict[Path, str] = {}
    for proposal in proposals:
        if not isinstance(proposal, dict) or not isinstance(proposal.get("path"), str) or not isinstance(proposal.get("content"), str):
            raise ValueError("Each output needs a path and text content")
        relative = _relative_path(proposal["path"])
        if job_type in DESIGN_TYPES:
            if len(relative.parts) != 1 or relative.suffix.lower() not in {".html", ".svg"}:
                raise ValueError("Design jobs can only produce self-contained HTML or SVG visual mockups")
            relative = PurePosixPath("docs/product/designs", job_id, relative.name)
        elif not is_test_file(relative):
            raise ValueError(f"Tests jobs cannot change production files: {relative}")
        target = root / relative
        if any(part.is_symlink() for part in [target, *target.parents] if part != root.parent):
            raise ValueError(f"Output paths cannot contain symlinks: {relative}")
        if not target.resolve().is_relative_to(root) or target in pending:
            raise ValueError(f"Unsafe or duplicate output: {relative}")
        if target.exists() and not target.is_file():
            raise ValueError(f"Output is not a file: {relative}")
        if target.exists() and target.stat().st_nlink > 1:
            raise ValueError(f"Output cannot be a hardlink: {relative}")
        pending[target] = proposal["content"]
    for target, content in pending.items():
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    return [str(target.relative_to(root)) for target in pending]
