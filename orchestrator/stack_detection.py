from __future__ import annotations

import json
import re
import shlex
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class DetectedStack:
    language: str              # "swift", "python", "rust", "typescript", "javascript", "go", "csharp", "generic"
    framework: str | None      # "xcode", "spm", "pytest", "unittest", "cargo", "npm", "yarn", "pnpm", "bun", "go test", "unity"
    display_name: str          # e.g. "Swift (Xcode)", "Rust (Cargo)", "Python (pytest)", "TypeScript (npm)", "Go"
    build_command: str | None  # e.g. "cargo build", "npm run build", "go build ./..."
    test_command: str | None   # e.g. "cargo test", "npm test", "go test ./..."
    uses_xcode: bool           # True only if Xcode project/workspace or Apple tooling
    scheme: str | None = None
    schemes: list[str] = field(default_factory=list)
    test_target: str | None = None
    targets: list[str] = field(default_factory=list)
    xcode_project: str | None = None
    xcode_workspace: str | None = None
    manifest_file: str | None = None
    project_dir: str | None = None  # a stack that lives in a subfolder (Unity), relative to the repo root; None = the root itself


GRADLE_FILES = ("settings.gradle.kts", "settings.gradle", "build.gradle.kts", "build.gradle")


def _gradle_build_text(root: Path) -> str:
    """The Gradle build files at the root and one level down (an app/ module), enough to tell what kind of project it is."""
    texts: list[str] = []
    folders = [root]
    try:
        folders += sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith(".") and p.name not in ("node_modules", "build", "Pods"))[:12]
    except OSError:
        pass
    for folder in folders:
        for name in ("build.gradle.kts", "build.gradle"):
            try:
                if (folder / name).is_file():
                    texts.append((folder / name).read_text(encoding="utf-8", errors="ignore")[:200_000])
            except OSError:
                continue
    return "\n".join(texts)


def _gradle_stack(root: Path) -> DetectedStack | None:
    """An Android app (assemble the debug build, run its unit tests) or a plain Java / Kotlin Gradle project. Nothing is run."""
    present = [name for name in GRADLE_FILES if (root / name).is_file()]
    if not present:
        return None
    text = _gradle_build_text(root)
    wrapper = "./gradlew" if (root / "gradlew").is_file() else "gradle"
    kotlin = "kotlin" in text.lower() or any(True for _ in root.glob("**/src/main/kotlin"))
    language = "kotlin" if kotlin else "java"
    if "com.android." in text:
        return DetectedStack(language=language, framework="gradle", display_name="Android (Gradle)", build_command=f"{wrapper} assembleDebug",
                             test_command=f"{wrapper} testDebugUnitTest", uses_xcode=False, manifest_file=present[0])
    return DetectedStack(language=language, framework="gradle", display_name=f"{'Kotlin' if kotlin else 'Java'} (Gradle)", build_command=f"{wrapper} build -x test",
                         test_command=f"{wrapper} test", uses_xcode=False, manifest_file=present[0])


UNITY_VERSION_FILE = Path("ProjectSettings") / "ProjectVersion.txt"
UNITY_EDITOR_ROOT = "/Applications/Unity/Hub/Editor"


def unity_editor_version(root: Path) -> str | None:
    """The editor version a Unity project was last saved with, e.g. "2022.3.10f1"."""
    try:
        text = (root / UNITY_VERSION_FILE).read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    match = re.search(r"^m_EditorVersion:\s*(\S+)", text, re.MULTILINE)
    return match.group(1) if match else None


def unity_project_dir(root: Path) -> Path | None:
    """The Unity project in `root`: the folder itself, else one directly below it (a game repo that keeps the client
    next to its server and tools). Generated folders are skipped; the first match by name wins."""
    def is_unity(folder: Path) -> bool:
        return (folder / UNITY_VERSION_FILE).is_file() and (folder / "Assets").is_dir()
    if is_unity(root):
        return root
    try:
        for child in sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith(".") and p.name not in {"node_modules", "Library", "Temp"})[:64]:
            if is_unity(child):
                return child
    except OSError:
        pass
    return None


def unity_has_tests(unity: Path) -> bool:
    """False only when the project can't have Unity tests: a package manifest that doesn't list the Test Framework
    and no test assembly. Without a manifest to read, assume it can, as before."""
    try:
        manifest = (unity / "Packages" / "manifest.json").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return True
    if "com.unity.test-framework" in manifest:
        return True
    try:
        return any("UnityEngine.TestRunner" in asmdef.read_text(encoding="utf-8", errors="ignore")
                   for asmdef in (unity / "Assets").rglob("*.asmdef"))
    except OSError:
        return False


def unity_command(root: Path, *arguments: str, project_dir: str = ".") -> str:
    """A batchmode Unity command for this project. `UNITY_PATH` names the editor binary; without it, the Hub's
    default location for the project's own editor version is used. `project_dir` is the Unity folder relative to
    where the command runs (the repo root)."""
    version = unity_editor_version(root / project_dir) or "<version>"
    default = f"{UNITY_EDITOR_ROOT}/{version}/Unity.app/Contents/MacOS/Unity"
    return " ".join([f'"${{UNITY_PATH:-{default}}}"', "-batchmode", "-nographics", "-projectPath", shlex.quote(project_dir), *arguments, "-logFile", "-"])


def _unity_stack(root: Path, unity: Path) -> DetectedStack:
    rel = "." if unity == root else unity.relative_to(root).as_posix()
    version = unity_editor_version(unity)
    return DetectedStack(
        language="csharp",
        framework="unity",
        display_name=f"Unity {version}" if version else "Unity",
        # batchmode has no compile-only switch; importing and quitting fails on script compile errors
        build_command=unity_command(root, "-quit", project_dir=rel),
        # -runTests on a project with no Unity tests runs nothing, so leave the command to be set (its tests may be elsewhere)
        test_command=unity_command(root, "-runTests", "-testPlatform", "EditMode",
                                   "-testResults", f"{rel}/Temp/unity-editmode-results.xml".removeprefix("./"), project_dir=rel)
        if unity_has_tests(unity) else None,
        uses_xcode=False,
        manifest_file=(Path(rel) / UNITY_VERSION_FILE).as_posix() if rel != "." else str(UNITY_VERSION_FILE),
        project_dir=None if rel == "." else rel,
    )


def detect_project_stack(root: Path) -> DetectedStack:
    """The stack, with a `dotnet test` command filled in when the stack has none but the repository has .NET test projects
    (a Unity client with its protocol tests next to it)."""
    from dataclasses import replace
    stack = _detect_project_stack(root)
    if stack.test_command is None and not stack.uses_xcode:
        from orchestrator import test_setup
        command = test_setup.dotnet_test_command(root)
        if command:
            return replace(stack, test_command=command)
    return stack


def _detect_project_stack(root: Path) -> DetectedStack:
    """
    Inspects a repository root to determine its primary language, toolchain,
    default build/test commands, and whether it relies on Xcode.
    """
    # 0. Unity project at the root (checked first: a Unity repo can carry generated Xcode or SPM files)
    if (root / UNITY_VERSION_FILE).is_file() and (root / "Assets").is_dir():
        return _unity_stack(root, root)

    # 1. Xcode Project or Workspace
    xcode_proj = next(iter(sorted(root.glob("*.xcodeproj"))), None)
    xcode_ws = next(iter(sorted(root.glob("*.xcworkspace"))), None)
    if xcode_proj or xcode_ws:
        schemes, targets = _inspect_xcode_container(root, xcode_proj, xcode_ws)
        fallback_scheme = (xcode_proj or xcode_ws).stem if (xcode_proj or xcode_ws) else root.name
        scheme = schemes[0] if schemes else fallback_scheme
        test_target = next((t for t in targets if t.endswith("Tests")), f"{scheme}Tests")
        return DetectedStack(
            language="swift",
            framework="xcode",
            display_name="Swift (Xcode)",
            build_command=None,  # Handled by xcodebuild logic
            test_command=None,
            uses_xcode=True,
            scheme=scheme,
            schemes=schemes,
            test_target=test_target,
            targets=targets,
            xcode_project=xcode_proj.name if xcode_proj else None,
            xcode_workspace=xcode_ws.name if xcode_ws else None,
            manifest_file=(xcode_ws or xcode_proj).name if (xcode_ws or xcode_proj) else None,
        )

    # 2. Swift Package Manager (standalone, non-Xcode)
    if (root / "Package.swift").exists():
        return DetectedStack(
            language="swift",
            framework="spm",
            display_name="Swift (SPM)",
            build_command="swift build",
            test_command="swift test",
            uses_xcode=False,
            manifest_file="Package.swift",
        )

    # 3. Rust (Cargo)
    if (root / "Cargo.toml").exists():
        return DetectedStack(
            language="rust",
            framework="cargo",
            display_name="Rust (Cargo)",
            build_command="cargo build",
            test_command="cargo test",
            uses_xcode=False,
            manifest_file="Cargo.toml",
        )

    # 3b. Gradle: an Android app, or a Java / Kotlin project
    gradle_stack = _gradle_stack(root)
    if gradle_stack is not None:
        return gradle_stack

    # 4. Python
    pyproject = root / "pyproject.toml"
    setup_py = root / "setup.py"
    setup_cfg = root / "setup.cfg"
    reqs_txt = root / "requirements.txt"
    pipfile = root / "Pipfile"
    has_python = any(f.exists() for f in (pyproject, setup_py, setup_cfg, reqs_txt, pipfile))
    if not has_python:
        # Check if root has .py files or src/*.py
        has_python = bool(list(root.glob("*.py"))) or bool(list((root / "src").glob("*.py"))) if (root / "src").is_dir() else False

    if has_python:
        # Determine test runner (pytest vs unittest)
        uses_pytest = False
        for path in (pyproject, setup_cfg, reqs_txt):
            if path.exists():
                try:
                    if "pytest" in path.read_text(encoding="utf-8", errors="ignore").lower():
                        uses_pytest = True
                        break
                except Exception:
                    pass

        build_cmd = "python3 -m compileall -q src" if (root / "src").is_dir() else "python3 -m compileall -q ."
        test_cmd = "pytest" if uses_pytest else "python3 -m unittest discover tests"
        framework = "pytest" if uses_pytest else "unittest"
        manifest = "pyproject.toml" if pyproject.exists() else ("setup.py" if setup_py.exists() else ("requirements.txt" if reqs_txt.exists() else "Python"))

        return DetectedStack(
            language="python",
            framework=framework,
            display_name=f"Python ({framework})",
            build_command=build_cmd,
            test_command=test_cmd,
            uses_xcode=False,
            manifest_file=manifest,
        )

    # 4b. A Unity client one folder down. It outranks a package.json (game repos keep tooling there) and the
    # fallbacks below, but not a native stack at the root.
    nested_unity = unity_project_dir(root)
    if nested_unity is not None:
        return _unity_stack(root, nested_unity)

    # 5. Node / TypeScript
    package_json = root / "package.json"
    if package_json.exists():
        pkg_data: dict[str, Any] = {}
        try:
            pkg_data = json.loads(package_json.read_text(encoding="utf-8"))
        except Exception:
            pass

        raw_scripts = pkg_data.get("scripts", {}) if isinstance(pkg_data, dict) else {}
        scripts = raw_scripts if isinstance(raw_scripts, dict) else {}
        is_ts = (root / "tsconfig.json").exists() or any(root.glob("src/**/*.ts"))
        lang = "typescript" if is_ts else "javascript"

        # Determine package manager
        pm = "npm"
        if (root / "bun.lockb").exists() or (root / "bun.lock").exists():
            pm = "bun"
        elif (root / "pnpm-lock.yaml").exists():
            pm = "pnpm"
        elif (root / "yarn.lock").exists():
            pm = "yarn"

        def _has_script(name: str) -> bool:
            val = scripts.get(name)
            return isinstance(val, str) and bool(val.strip())

        build_cmd: str | None = None
        if _has_script("build"):
            build_cmd = f"{pm} run build"
        else:
            for alt in ("typecheck", "tsc", "compile", "check"):
                if _has_script(alt):
                    build_cmd = f"{pm} run {alt}"
                    break
            if build_cmd is None and is_ts:
                exec_prefix = {"npm": "npx", "bun": "bunx", "pnpm": "pnpm exec", "yarn": "yarn"}[pm]
                build_cmd = f"{exec_prefix} tsc --noEmit"
            elif build_cmd is None and _has_script("lint"):
                build_cmd = f"{pm} run lint"
        test_cmd = f"{pm} test" if _has_script("test") else f"{pm} test"
        display = f"TypeScript ({pm})" if is_ts else f"Node.js ({pm})"

        return DetectedStack(
            language=lang,
            framework=pm,
            display_name=display,
            build_command=build_cmd,
            test_command=test_cmd,
            uses_xcode=False,
            manifest_file="package.json",
        )

    # 6. Go
    if (root / "go.mod").exists():
        return DetectedStack(
            language="go",
            framework="go test",
            display_name="Go",
            build_command="go build ./...",
            test_command="go test ./...",
            uses_xcode=False,
            manifest_file="go.mod",
        )

    # 7. Documented commands in docs/build-test-commands.md
    doc_cmds = root / "docs" / "build-test-commands.md"
    if doc_cmds.exists():
        try:
            content = doc_cmds.read_text(encoding="utf-8", errors="ignore")
            def _extract_cmd(heading: str) -> str | None:
                pat = rf"^## (?:iOS app )?{heading}\s*$((?:(?!^## ).)*?)^```bash\s*\n(.*?)^```"
                m = re.search(pat, content, re.MULTILINE | re.DOTALL | re.IGNORECASE)
                return m.group(2).strip() if m else None
            b_cmd = _extract_cmd("build")
            t_cmd = _extract_cmd("tests?")
            if b_cmd or t_cmd:
                return DetectedStack(
                    language="generic",
                    framework="docs",
                    display_name="Documented",
                    build_command=b_cmd,
                    test_command=t_cmd,
                    uses_xcode=False,
                    manifest_file="docs/build-test-commands.md",
                )
        except Exception:
            pass

    # 8. The approved architecture decision (a new project before its first slice is scaffolded)
    try:
        from orchestrator import architecture
        fields = architecture.detected_stack_fields(root)
        if fields:
            return DetectedStack(uses_xcode=False, **fields)
    except Exception:
        pass

    # 9. Inferred from Product Requirements (new project created from idea, no architecture approved yet)
    from orchestrator import prd
    for prd_path in (prd.document_path(root), root / "docs" / "product" / "prd.md", root / "docs" / "prd.md"):
        if prd_path.exists():
            try:
                prd_text = prd_path.read_text(encoding="utf-8", errors="ignore").lower()
                if any(k in prd_text for k in ("ios app", "macos app", "swift", "apple")):
                    return DetectedStack(
                        language="swift",
                        framework="spm",
                        display_name="Swift (from PRD)",
                        build_command="swift build",
                        test_command="swift test",
                        uses_xcode=False,
                        manifest_file=prd.PATH if prd_path == prd.document_path(root) else str(prd_path.relative_to(root)),
                    )
                if any(k in prd_text for k in ("python", "fastapi", "django", "flask")):
                    return DetectedStack(
                        language="python",
                        framework="unittest",
                        display_name="Python (from PRD)",
                        build_command="python3 -m compileall -q .",
                        test_command="python3 -m unittest discover tests",
                        uses_xcode=False,
                        manifest_file=prd.PATH if prd_path == prd.document_path(root) else str(prd_path.relative_to(root)),
                    )
                if any(k in prd_text for k in ("web app", "node", "typescript", "javascript", "react", "vue", "svelte")):
                    return DetectedStack(
                        language="typescript",
                        framework="npm",
                        display_name="Web / Node.js (from PRD)",
                        build_command="npm run build",
                        test_command="npm test",
                        uses_xcode=False,
                        manifest_file=prd.PATH if prd_path == prd.document_path(root) else str(prd_path.relative_to(root)),
                    )
            except Exception:
                pass

    # 10. Generic / Unknown Stack
    return DetectedStack(
        language="generic",
        framework=None,
        display_name="Generic / Other",
        build_command=None,
        test_command=None,
        uses_xcode=False,
        manifest_file=None,
    )


def _inspect_xcode_container(
    root: Path, xcode_proj: Path | None, xcode_ws: Path | None
) -> tuple[list[str], list[str]]:
    """Runs xcodebuild -list -json if available to extract schemes and targets."""
    if not shutil.which("xcodebuild"):
        return [], []

    import subprocess
    args = ["xcodebuild", "-list", "-json"]
    if xcode_ws:
        args.extend(["-workspace", xcode_ws.name])
    elif xcode_proj:
        args.extend(["-project", xcode_proj.name])
    else:
        return [], []

    try:
        res = subprocess.run(
            args,
            cwd=str(root),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=15,
        )
        if res.returncode == 0 and res.stdout.strip():
            data = json.loads(res.stdout)
            container = data.get("workspace") or data.get("project") or {}
            schemes = sorted(container.get("schemes") or [])
            targets = sorted(container.get("targets") or [])
            return schemes, targets
    except Exception:
        pass
    return [], []
