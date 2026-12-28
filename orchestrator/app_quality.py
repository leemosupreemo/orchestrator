"""Required verification for projects created by Orchestrator."""
from __future__ import annotations

import json
import re
from pathlib import Path

POLICY = "quality-defaults.json"
GROUPS = {
    "javascript": {
        "eslint": "node_modules/.bin/eslint .",
        "prettier": "node_modules/.bin/prettier --check .",
    },
    "web": {
        "playwright": "node_modules/.bin/playwright test",
    },
    "typescript": {"tsc": "node_modules/.bin/tsc --noEmit"},
    "python": {"ruff": "ruff check .", "ruff-format": "ruff format --check .",
               "pyright": "pyright", "pytest": "pytest"},
    "swift": {"swiftlint": "swiftlint lint --strict", "swiftformat": "swiftformat --lint ."},
    "package": {"swift-test": "swift test"},
    "xcode": {"xctest": "xcodebuild test"},
    "android": {name: f"./gradlew {task}" for name, task in
                (("detekt", "detekt"), ("ktlint", "ktlintCheck"), ("android-lint", "lint"), ("junit", "test"))},
    "rust": {"clippy": "cargo clippy --all-targets -- -D warnings", "rustfmt": "cargo fmt --check",
             "cargo-test": "cargo test"},
    "unity": {"analyzers": "dotnet build Assembly-CSharp.csproj -p:EnableNETAnalyzers=true -warnaserror",
              "editmode": "Unity -runTests -testPlatform EditMode"},
}
IDS = {name for group in GROUPS.values() for name in group}
ESLINT_SETTINGS = re.compile(r"(?:.*/)?(?:eslint\.config\.[a-z]+|\.eslintrc(?:\.[a-z]+)?|\.eslintignore)")
# What an ESLint settings file may leave out: installed packages and what the checks themselves write.
GENERATED = {"node_modules", "test-results", "playwright-report", "blob-report", "coverage", "dist", "build", ".orchestrator"}


def disabled(path: Path) -> set[str]:
    if path.is_symlink():
        raise ValueError(f"{POLICY} must be a regular file")
    data = json.loads(path.read_text(encoding="utf-8"))
    names = data.get("disabled") if isinstance(data, dict) else None
    if (not isinstance(names, list) or set(data) != {"disabled"}
            or any(not isinstance(name, str) or name not in IDS for name in names)):
        raise ValueError(f"{POLICY} must contain only a disabled list of known check names")
    return set(names)


def first_eslint_settings(policy: str | None, files: list[str], path: str, text: str | None) -> bool:
    """Whether `path` is the ESLint settings file this project's rules told the builder to create, with its checks on.

    `policy` and `files` are the project before the change: its quality-defaults.json and its file names. Anything the text
    can't show plainly (a rule off, code left out, settings kept in another file) answers no, and a person decides."""
    try:
        off = set(json.loads(policy or "")["disabled"])
    except (ValueError, KeyError, TypeError):
        return False  # no rules, so nothing asked for this file
    if "eslint" in off or path not in {"eslint.config.js", "eslint.config.mjs", "eslint.config.cjs"} or not text \
            or any(ESLINT_SETTINGS.fullmatch(f) for f in files):
        return False
    if re.search(r"""["'`]off["'`]|:\s*\[?\s*0\b|eslint-disable|["'`]\.{0,2}/[^"'`]*["'`]|\b(?:process|readFile\w*|eval)\b""", text):
        return False
    if not re.search(r"""["'`]error["'`]|:\s*\[?\s*2\b|\brecommended\b""", text):
        return False
    lists = re.findall(r"""(?:\bignores["']?\s*:|\bglobalIgnores\()\s*\[([^\]]*)\]""", text)
    if len(lists) != len(re.findall(r"""\bignores\b|\bglobalIgnores\(""", text)):
        return False
    return all(re.sub(r"^\*\*/|/(?:\*\*?(?:/\*)?)?$", "", name) in GENERATED
               for names in lists for name in re.findall(r"""["'`]([^"'`]*)["'`]""", names)) \
        and not any(re.sub(r"""["'`][^"'`]*["'`]|[\s,]""", "", names) for names in lists)


def seed(root: Path, state: Path) -> None:
    source = state / POLICY
    names = sorted(disabled(source)) if source.exists() else []
    (root / POLICY).write_text(json.dumps({"disabled": names}, indent=2) + "\n", encoding="utf-8")


def groups(root: Path) -> list[str]:
    def has(*patterns: str) -> bool:
        return any(next(root.glob(pattern), None) is not None for pattern in patterns)

    found = []
    browser = has("index.html", "src/index.html", "public/index.html", "src/*.tsx", "src/*.jsx",
                  "next.config.*", "vite.config.*", "playwright.config.*", "angular.json", "app/page.*")
    typed = has("tsconfig*.json", "*.ts", "*.tsx", "src/*.ts", "src/*.tsx")
    if browser or typed or has("package.json"):
        found.append("javascript")
    if browser:
        found.append("web")
    if typed:
        found.append("typescript")
    if has("pyproject.toml", "requirements.txt", "setup.py", "*.py", "src/*.py"):
        found.append("python")
    if has("Cargo.toml"):
        found.append("rust")
    if has("ProjectSettings/ProjectVersion.txt"):
        found.append("unity")
    elif has("*.xcodeproj", "*.xcworkspace"):
        found.extend(("swift", "xcode"))
    elif has("Package.swift"):
        found.extend(("swift", "package"))
    if has("app/src/main/AndroidManifest.xml", "src/main/AndroidManifest.xml", "app/build.gradle*"):
        found.append("android")
    return found


def checks(root: Path, main: str = "", *, requested: set[str] | None = None) -> list[dict]:
    from orchestrator.stack_detection import unity_command, unity_editor_version
    import re

    skip = disabled(root / POLICY) if requested is None else IDS - requested
    entries = []
    for group in groups(root):
        for name, command in GROUPS[group].items():
            if name in skip:
                continue
            if name == "xctest" and "xcodebuild" in main.split() and "test" in main.split():
                command = main
            tool = command.split()[0]
            requirement = ("path:" if "/" in tool else "command:") + tool
            if name == "editmode":
                version = unity_editor_version(root)
                if version and not re.fullmatch(r"[a-zA-Z0-9.]+", version):
                    raise ValueError("Invalid Unity editor version")
                command = unity_command(root, "-runTests", "-testPlatform", "EditMode")
                requirement = "path:Packages/manifest.json"
            entry = dict(name="app-" + name, command=command, required=True, requires=[requirement])
            if name in ("playwright", "pytest"):
                report = f".orchestrator/output/app-{name}.xml"
                entry["results"] = report
                entry["command"] = (f"PLAYWRIGHT_JUNIT_OUTPUT_FILE={report} {command} --reporter=junit"
                                    if name == "playwright" else f"{command} --junitxml={report}")
            entries.append(entry)
    return entries


def guidance() -> str:
    return ("\n## Required checks for new apps\n\n"
            "Set up the applicable tools and configs with the first working slice. Add real behavior tests, "
            "including a browser smoke test for web apps. Configure the Xcode scheme and destination for XCTest, "
            "JUnit and lint plugins for Android, and the Unity Test Framework and analyzer project for Unity. "
            "Use project dependencies and lockfiles. Keep generated output out of formatting checks. "
            "Respect disabled checks in quality-defaults.json. Leave policy changes to the owner.\n\n"
            + "".join(f"- {group} — {', '.join(commands)}\n" for group, commands in GROUPS.items()))


def retry_changed(before: dict, after: dict) -> bool:
    """Only a newly completed, still failing attempt can trigger the second automatic fix."""
    history = after.get("debug_history") or []
    if after.get("status") != "debugging" or len(history) <= len(before.get("debug_history") or []):
        return False
    result = history[-1].get("result")
    old, new = before.get("app_failure"), after.get("app_failure")
    return bool(old and new and set(new) < set(old) and isinstance(result, dict)
                and (result.get("build_ok") is False or result.get("tests_ok") is False)
                and not result.get("aborted") and not after.get("_verification_blocked"))
