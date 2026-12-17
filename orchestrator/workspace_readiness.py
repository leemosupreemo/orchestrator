"""How ready a computer's copy of a project is to take work (compute placement design, "Workspaces").

A repository often holds several toolchains (DAoC-Mobile: a Unity client, a .NET server, Python tools), so each one found
is checked on its own: is its tool installed at the version the project needs, and are its build caches present?
Recognised: Unity, .NET, Node, Python, Swift packages, Xcode, Cargo, Go, Gradle (a JDK) and, for an Android app, the
Android SDK. A project with none of these is never called warm: there is no telling whether a computer can build it.

| Level    | Means                                                                          |
|----------|--------------------------------------------------------------------------------|
| cold     | No usable git checkout of the project, or a tool it needs is missing            |
| prepared | Checkout and tools present, but a build cache is missing (a first build is slow), or no toolchain recognised |
| warm     | Every build cache present (Unity Library, obj, node_modules, .venv, .build ...) |
| ready    | Warm, clean, and at the commit the work starts from (`level_for`)              |

Only the toolchains the project's configured build and test commands use decide the level (a server folder nobody builds
here doesn't make the copy cold); with no commands configured, all of them do. The rest are still listed.

The fingerprint covers lockfiles and tool versions: two copies with the same fingerprint can share timing history, and a
changed one means caches may need rebuilding. Read-only: nothing is fetched, built or installed.

Runs locally (`readiness`) or on another computer over SSH (`python3 -m orchestrator.workspace_readiness <path>`, which
prints the same JSON; `remote`).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

VERSION = 1
Runner = Callable[..., subprocess.CompletedProcess]
SKIP_DIRS = {".git", "node_modules", "Library", "Temp", "obj", "bin", "build", ".build", "target", "venv", ".venv",
             "Packages", "Assets", "DerivedData"}
TOOL_VERSIONS = {
    "dotnet": ["dotnet", "--version"],
    "node": ["node", "--version"],
    "python": ["python3", "--version"],
    "swiftpm": ["swift", "--version"],
    "xcode": ["xcodebuild", "-version"],
    "cargo": ["cargo", "--version"],
    "go": ["go", "version"],
    "gradle": ["java", "-version"],   # the Gradle wrapper brings Gradle itself; it needs a JDK
}
ANDROID_SDK_PLACES = ("ANDROID_HOME", "ANDROID_SDK_ROOT")


def _tool_env() -> dict[str, str]:
    """PATH with the folders installers use (Homebrew and the like): an SSH shell's PATH often has only the system's."""
    import os
    from orchestrator.ai_providers import tool_path
    return {**os.environ, "PATH": tool_path()}


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")[:200_000]
    except OSError:
        return ""


def _first_line(run: Runner, argv: list[str], cwd: Path) -> str | None:
    try:
        done = run(argv, cwd=cwd, capture_output=True, text=True, timeout=15, env=_tool_env())
    except (OSError, subprocess.SubprocessError):
        return None
    text = (done.stdout or done.stderr or "").strip().splitlines()
    return text[0][:120] if done.returncode == 0 and text else None


def _git(run: Runner, root: Path, *args: str) -> str | None:
    try:
        done = run(["git", *args], cwd=root, capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.strip() if done.returncode == 0 else None


def _dirs(root: Path, depth: int = 2) -> list[Path]:
    """The root and the folders up to `depth` below it where a toolchain might live, skipping generated ones."""
    found, frontier = [root], [root]
    for _ in range(depth):
        nxt = []
        for folder in frontier:
            try:
                nxt += sorted(p for p in folder.iterdir()
                              if p.is_dir() and not p.name.startswith(".") and p.name not in SKIP_DIRS)[:64]
            except OSError:
                pass
        found += nxt
        frontier = nxt
    return found


def _lock_digest(files: list[Path]) -> str:
    digest = hashlib.sha256()
    for file in sorted(files):
        try:
            if file.is_file() and file.stat().st_size <= 8 * 1024 * 1024:
                digest.update(file.name.encode() + b"\0" + file.read_bytes())
        except OSError:
            continue
    return digest.hexdigest()


def ecosystems(root: Path, home: Path | None = None) -> list[dict[str, Any]]:
    """Each toolchain in the repository: {name, dir, cache (present?), locks (files), needs (a tool version or None)}."""
    from orchestrator.stack_detection import UNITY_EDITOR_ROOT, unity_editor_version, unity_project_dir
    home = home or Path.home()
    found: list[dict[str, Any]] = []
    unity = unity_project_dir(root)
    if unity is not None:
        version = unity_editor_version(unity)
        found.append({"name": "unity", "dir": unity, "needs": version,
                      "tool": version if version and (Path(UNITY_EDITOR_ROOT) / version).is_dir() else None,
                      "cache": (unity / "Library" / "ArtifactDB").exists() or (unity / "Library" / "SourceAssetDB").exists(),
                      "locks": [unity / "Packages" / "packages-lock.json", unity / "Packages" / "manifest.json",
                                unity / "ProjectSettings" / "ProjectVersion.txt"]})
    for folder in _dirs(root):
        if unity is not None and (folder == unity or unity in folder.parents):
            continue  # Unity generates its own .csproj files; they aren't a .NET project to restore
        projects = list(folder.glob("*.csproj")) + list(folder.glob("*.fsproj"))
        if projects:
            found.append({"name": "dotnet", "dir": folder, "needs": None,
                          "cache": all((p.parent / "obj" / "project.assets.json").is_file() for p in projects),
                          "locks": projects + [folder / "packages.lock.json"]})
        if folder == root or (folder / "package.json").is_file() and folder.parent == root:
            if (folder / "package.json").is_file():
                found.append({"name": "node", "dir": folder, "needs": None, "cache": (folder / "node_modules").is_dir(),
                              "locks": [folder / n for n in ("package-lock.json", "yarn.lock", "pnpm-lock.yaml", "bun.lockb")]})
    checks = [  # (name, marker files, cache folders, lockfiles), at the root only
        ("python", ("pyproject.toml", "requirements.txt", "setup.py"), None,  # a venv is optional: only checked if present
         ("poetry.lock", "uv.lock", "requirements.txt", "requirements-dev.txt", "pyproject.toml")),
        ("swiftpm", ("Package.swift",), (".build",), ("Package.resolved",)),
        ("cargo", ("Cargo.toml",), ("target",), ("Cargo.lock",)),
        ("go", ("go.mod",), (), ("go.sum",)),
    ]
    for name, markers, caches, locks in checks:
        if any((root / m).is_file() for m in markers):
            found.append({"name": name, "dir": root, "needs": None,
                          "cache": None if not caches else any((root / c).is_dir() for c in caches),
                          "locks": [root / lock for lock in locks]})
    gradle = [root / f for f in ("build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts") if (root / f).is_file()]
    if gradle:  # Android and other JVM projects
        found.append({"name": "gradle", "dir": root, "needs": None, "cache": (root / ".gradle").is_dir(),
                      "locks": [root / "gradle" / "wrapper" / "gradle-wrapper.properties", root / "gradle" / "libs.versions.toml",
                                *gradle]})
        scripts = list(root.glob("*.gradle*")) + list(root.glob("*/build.gradle*"))
        if any("com.android" in _read(f) for f in scripts):
            sdk = next((Path(os.environ[v]) for v in ANDROID_SDK_PLACES if os.environ.get(v)), home / "Library" / "Android" / "sdk")
            found.append({"name": "android", "dir": root, "needs": "Android SDK", "cache": None, "locks": [],
                          "tool": str(sdk) if (sdk / "platforms").is_dir() else None})
    xcode = sorted(root.glob("*.xcworkspace")) + sorted(root.glob("*.xcodeproj"))
    if xcode:
        derived = home / "Library" / "Developer" / "Xcode" / "DerivedData"
        found.append({"name": "xcode", "dir": root, "needs": None,
                      "cache": any(derived.glob(f"{xcode[0].stem}-*")) if derived.is_dir() else False,
                      "locks": [p / "project.xcworkspace" / "xcshareddata" / "swiftpm" / "Package.resolved" for p in xcode]})
    return found


ROOT_TOOL_WORDS = {"node": ("npm", "yarn", "pnpm", "bun", "node"), "python": ("python", "pytest"), "swiftpm": ("swift",),
                   "cargo": ("cargo",), "go": ("go ",), "xcode": ("xcodebuild", "xcrun"), "dotnet": ("dotnet",),
                   "unity": ("unity",), "gradle": ("gradle",), "android": ("gradle",)}


def configured_commands(root: Path) -> str:
    """The text of the project's build and test commands (with their folders), to see which toolchains work uses."""
    try:
        config = json.loads((root / ".orchestrator" / "project.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    parts = [str(config.get(k) or "") for k in ("build_command", "test_command", "backend_test_command")]
    for entry in config.get("test_commands") or []:
        if isinstance(entry, dict):
            parts += [str(entry.get("command") or ""), str(entry.get("cwd") or "")]
    return "\n".join(p for p in parts if p)


def used(row: dict[str, Any], commands: str) -> bool:
    if row["dir"] != ".":  # the folder named as itself, not as part of a longer path ("Core" in "tests/Core.Tests")
        return re.search(rf"(?<![\w./-]){re.escape(row['dir'])}(?![\w.-])", commands) is not None
    return any(word in commands.lower() for word in ROOT_TOOL_WORDS.get(row["name"], ()))


def readiness(root: Path, run: Runner = subprocess.run, home: Path | None = None,
              commands: str | None = None, kept: bool = True) -> dict[str, Any]:
    root = root.expanduser()
    top = _git(run, root, "rev-parse", "--show-toplevel") if root.is_dir() else None
    if not top:
        return {"version": VERSION, "path": str(root), "level": "cold", "reason": "No git checkout of the project here.",
                "head": None, "dirty": None, "repository": "", "ecosystems": [], "fingerprint": None}
    from orchestrator.verification_transport import repository_identity
    found = ecosystems(root, home)
    versions: dict[str, str | None] = {}
    rows, locks = [], []
    for eco in found:
        name = eco["name"]
        if "tool" not in eco and name not in versions:
            versions[name] = _first_line(run, TOOL_VERSIONS[name], root) if name in TOOL_VERSIONS else None
        tool = eco.get("tool") if "tool" in eco else versions.get(name)  # Unity and the Android SDK: found on disk
        rows.append({"name": name, "dir": str(eco["dir"].relative_to(root)) or ".", "tool": tool,
                     "needs": eco.get("needs"), "cache": None if eco["cache"] is None else bool(eco["cache"])})
        locks += eco["locks"]
    commands = configured_commands(root) if commands is None else commands
    for row in rows:
        row["used"] = used(row, commands) if commands else True
    if commands and not any(r["used"] for r in rows):
        for row in rows:
            row["used"] = True  # commands we can't map to a folder: judge by everything
    counted = [r for r in rows if r["used"]]
    missing = [r for r in counted if not r["tool"]]
    cold_caches = [r for r in counted if r["cache"] is False]
    if missing:
        level, reason = "cold", "Missing: " + ", ".join(r["name"] + (f" {r['needs']}" if r["needs"] else "") for r in missing)
    elif not counted:  # nothing recognised: can't tell whether this computer can build it, so not "warm"
        level, reason = "prepared", "No toolchain Orchestrator recognises here, so it can't tell whether this computer has what the build needs."
    elif cold_caches:
        level, reason = "prepared", "No build cache yet: " + ", ".join(f"{r['name']} ({r['dir']})" for r in cold_caches)
    else:
        level, reason = "warm", ""
    fingerprint = hashlib.sha256((_lock_digest(locks) + json.dumps(
        sorted((r["name"], r["dir"], r["tool"] or "") for r in rows))).encode()).hexdigest()[:16]
    repository = repository_identity(root)
    from orchestrator.step_timings import computer
    state = {"version": VERSION, "path": str(root), "computer": computer(), "level": level, "reason": reason,
             "head": _git(run, root, "rev-parse", "HEAD"), "dirty": bool(_git(run, root, "status", "--porcelain")),
             "repository": repository, "ecosystems": rows, "fingerprint": fingerprint}
    if kept:
        from orchestrator import machine_fit
        state["facts"] = machine_fit.facts_here(root)  # for placing a whole job over SSH (schedule_job)
    if kept and repository:
        # A check on this computer runs in a kept copy (workspaces.py) when one is free: how warm that copy is matters most.
        from orchestrator import workspaces
        copies = [Path(c["path"]) for c in workspaces.state(repository) if Path(c["path"], ".git").exists()]
        if copies:
            inner = readiness(copies[0], run, home, commands=commands, kept=False)
            state["kept"] = {"level": inner["level"], "reason": inner["reason"], "in_use": workspaces.state(repository)[0]["in_use"]}
    return state


def best_level(state: dict[str, Any]) -> str:
    """How ready this computer is to take a check: its kept copy's level when it has one, else its own checkout's."""
    return str((state.get("kept") or {}).get("level") or state.get("level") or "cold")


def level_for(state: dict[str, Any], commit: str | None) -> str:
    """The level for work that starts at `commit`: a warm, clean copy already at it is ready."""
    if state.get("level") == "warm" and commit and state.get("head") == commit and not state.get("dirty"):
        return "ready"
    return str(state.get("level") or "cold")


def remote(machine: dict[str, Any], timeout: int = 60, run: Runner = subprocess.run) -> dict[str, Any]:
    """The readiness of an SSH worker's copy (its `repo_path`), or a cold result saying why it couldn't be read."""
    target = machine.get("ssh_target")
    target = target[0] if isinstance(target, list) else target
    cold = {"version": VERSION, "path": str(machine.get("repo_path") or ""), "level": "cold", "head": None, "dirty": None,
            "repository": "", "ecosystems": [], "fingerprint": None}
    if not target or not machine.get("repo_path"):
        return {**cold, "reason": "No SSH address or project folder set for this computer."}
    from orchestrator.remote_command import python_module
    repo = str(machine["repo_path"])
    command = f"cd {shlex.quote(repo)} && " + python_module(machine, "orchestrator.workspace_readiness", repo)
    try:
        done = run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", str(target), command],
                   capture_output=True, text=True, timeout=timeout)
        state = json.loads(done.stdout) if done.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError):
        state = None
    if not isinstance(state, dict) or state.get("version") != VERSION:
        return {**cold, "reason": "Couldn't read the project's state over SSH (is Orchestrator installed there?)."}
    return state


if __name__ == "__main__":
    print(json.dumps(readiness(Path(sys.argv[1] if len(sys.argv) > 1 else "."))))
