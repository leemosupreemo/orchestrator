"""Curate the Tests page from project evidence, without executing project code."""
from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

from orchestrator import platforms, test_groups

NODE_TOOLS = {
    "vitest": ("Vitest", "Run JavaScript and TypeScript tests with Vite."),
    "jest": ("Jest", "Run JavaScript tests with mocks and assertions."),
    "@playwright/test": ("Playwright", "Test user flows in a browser."),
    "cypress": ("Cypress", "Test browser interactions and components."),
    "mocha": ("Mocha", "Run JavaScript tests in Node or a browser."),
    "node:test": ("Node.js test runner", "Run tests with Node’s built-in runner."),
}


def _read(root: Path, path: Path) -> str:
    try:
        if not path.resolve().is_relative_to(root) or not path.is_file() or path.stat().st_size > 1_000_000:
            return ""
        return path.read_text(encoding="utf-8", errors="replace")
    except (OSError, RuntimeError):
        return ""


def _manifest(root: Path, path: Path) -> dict:
    try:
        data = json.loads(_read(root, path))
        return data if isinstance(data, dict) else {}
    except (ValueError, RecursionError):
        return {}


def inventory(root: Path, suites: list, groups: list, components: list, command: str, target: str) -> dict:
    root = root.resolve()
    result = {}
    usage = {
        "coverage_py": "Calculate coverage on the Tests page after you add tests.",
        "xcbeautify": "Orchestrator formats Xcode build output automatically when this tool is available.",
        "pytest": "Write test functions starting with test_ in files named test_*.py.",
        "unittest": "Group test methods in a unittest.TestCase class.",
        "swift_testing": "Import Testing and mark each test function with @Test.",
        "xctest": "Add test methods to an XCTestCase subclass in the test target.",
        "vitest": "Add a .test.ts or .test.js file and import test and expect from vitest.",
        "jest": "Add a .test.js file and check results with expect.",
        "@playwright/test": "Add browser scenarios to a .spec.ts file using @playwright/test.",
        "node:test": "Import test from node:test and run node --test.",
    }

    reasons = {
        "vitest": "Suggested because this project uses Vite.",
        "@playwright/test": "Suggested for browser testing in this web app.",
        "pytest": "Suggested for the Python code in this project.",
        "swift_testing": "Suggested for this Swift or Xcode project.",
        "junit": "Suggested for Java, Kotlin or Gradle projects.",
        "go-testing": "Suggested for the Go code in this project.",
        "rust-tests": "Suggested for the Rust code in this project.",
        "unity-test-framework": "Suggested because this project contains Unity project settings.",
    }

    def add(key, name, desc, evidence="", auto=None):
        if key not in result or (evidence and not result[key]["installed"]):
            result[key] = dict(name=name, desc=desc, installed=bool(evidence),
                               evidence=evidence or reasons.get(key, ""), usage=usage.get(key),
                               **({"auto": auto} if auto and not evidence else {}))

    def node_tools(script, evidence, deps=()):
        for key, (name, desc) in NODE_TOOLS.items():
            token = {"@playwright/test": "playwright", "node:test": "node --test"}.get(key, key)
            if key in deps or re.search(rf"(?<![\w-]){token}(?![\w-])", script):
                add(key, name, desc, evidence)

    # Reuse the existing component analysis and suite discovery. Include root-only projects.
    folders = {root}
    languages = set()
    for component in components:
        if component.get("kind") in ("separate", "tooling"):
            continue
        for rel in component.get("paths", []):
            path = root / rel
            if (path.resolve().is_relative_to(root) and (path == root or not (path / ".git").exists())
                    and path.name.lower() not in platforms.THIRD_PARTY):
                folders.add(path)
                languages.update(item["name"] for item in component.get("languages", []))
    for item in root.iterdir():
        if item.is_symlink() or item.name.startswith(".") or item.name in platforms.SKIP_DIRS:
            continue
        if item.is_dir() and item.name.lower() not in platforms.THIRD_PARTY and not (item / ".git").exists():
            if any((item / marker).is_file() for marker in ("package.json", "pyproject.toml", "Package.swift",
                                                           "ProjectSettings/ProjectVersion.txt", "go.mod", "Cargo.toml")):
                folders.add(item)
        if item.is_file() and item.suffix in platforms.SOURCE_LANGUAGES and not platforms.CONFIG_FILE.match(item.name):
            languages.add(platforms.SOURCE_LANGUAGES[item.suffix])
    for group in groups:
        name = group["framework"]
        if group.get("runner") == "node":
            folders.add(root / group["folder"])
        if name == "Unity Test Framework" and not any((f / "ProjectSettings/ProjectVersion.txt").is_file() for f in folders):
            continue
        if name in test_groups.FRAMEWORK_INFO and name not in ("JavaScript tests", "XCTest / Swift Testing", "pytest", "unittest"):
            add(test_groups.slug(name), name, test_groups.FRAMEWORK_INFO[name], "Found in the project’s test suites.")

    swift = {"swift_testing": ("Swift Testing", "Test Swift behavior with @Test and #expect.", r"import\s+Testing\b|@Test\b"),
             "xctest": ("XCTest", "Run Apple platform unit and UI tests.", r"import\s+XCTest\b|XCTestCase"),
             "snapshot_testing": ("SnapshotTesting", "Compare rendered views with saved snapshots.", r"import\s+SnapshotTesting\b|assertSnapshot"),
             "quick_nimble": ("Quick & Nimble", "Describe Swift behavior with specifications and matchers.", r"import\s+(Quick|Nimble)\b")}
    for suite in suites:
        lang = suite.get("language")
        if lang not in ("swift", "python", "javascript", "typescript"):
            continue
        path = root / (suite.get("rel_path") or suite.get("path") or "")
        text = _read(root, path)
        if lang == "swift":
            languages.add("Swift")
            for key, (name, desc, pattern) in swift.items():
                if re.search(pattern, text):
                    add(key, name, desc, f"Found in {path.name}.")
        elif lang == "python":
            languages.add("Python")
            for tool in ("pytest", "unittest"):
                if re.search(rf"^\s*(from|import)\s+{tool}\b", text, re.M):
                    add(tool, tool, test_groups.FRAMEWORK_INFO[tool], f"Imported by {path.name}.")
        else:
            for key in NODE_TOOLS:
                if re.search(rf"""(?:from\s+|require\(\s*|import\s+)['"]{re.escape(key)}['"]""", text):
                    add(key, *NODE_TOOLS[key], f"Imported by {path.name}.")

    has_web_app = (root / "index.html").is_file() and bool(languages & {"JavaScript", "TypeScript"})
    for folder in sorted(folders):
        if not folder.resolve().is_relative_to(root):
            continue
        package = _manifest(root, folder / "package.json")
        deps = {key for section in ("dependencies", "devDependencies") if isinstance(package.get(section), dict)
                for key in package[section]}
        has_web_app |= bool(deps & {"react", "vue", "svelte", "next", "@angular/core"})
        scripts = package.get("scripts")
        test = str(scripts.get("test", "")) if isinstance(scripts, dict) else ""
        node_tools(test, "Declared in package.json.", deps)
        if "vite" in deps and not (deps.intersection(NODE_TOOLS) or (test and not test_groups.NO_TEST_SCRIPT.search(test))):
            add("vitest", *NODE_TOOLS["vitest"])
        if any((folder / f).is_file() for f in ("pyproject.toml", "requirements.txt", "setup.py")):
            languages.add("Python")
        if "Python" in languages:
            requirements = _read(root, folder / "requirements.txt")
            if re.search(r"(?im)^\s*pytest(?:[<>=!~;\s]|$)", requirements) or (folder / "pytest.ini").is_file():
                add("pytest", "pytest", test_groups.FRAMEWORK_INFO["pytest"], "Declared in Python project files.")
        if (folder / "Package.swift").is_file() or any(folder.glob("*.xcodeproj")):
            languages.add("Swift")
        if any((folder / name).is_file() for name in test_groups.BUILD_FILES):
            languages.add("Java")
        if (folder / "go.mod").is_file():
            languages.add("Go")
        if (folder / "Cargo.toml").is_file():
            languages.add("Rust")
        if (folder / "ProjectSettings/ProjectVersion.txt").is_file():
            name = "Unity Test Framework"
            deps = _manifest(root, folder / "Packages/manifest.json").get("dependencies")
            found = isinstance(deps, dict) and "com.unity.test-framework" in deps
            add(test_groups.slug(name), name, test_groups.FRAMEWORK_INFO[name], "Declared in Packages/manifest.json." if found else "")

    node_tools(command, "Configured in the default test command.")
    if has_web_app and not result.keys() & NODE_TOOLS.keys():
        add("@playwright/test", *NODE_TOOLS["@playwright/test"])
    if "vitest" in result and not result["vitest"]["installed"] and any(
            result.get(k, {}).get("installed") for k in ("jest", "mocha", "node:test")):
        del result["vitest"]
    for tool in ("pytest", "unittest"):
        if re.search(rf"\b{tool}\b", command):
            languages.add("Python")
            add(tool, tool, test_groups.FRAMEWORK_INFO[tool], "Configured in the default test command.")
    if "Python" in languages:
        if not result.keys() & {"pytest", "unittest"}:
            add("pytest", "pytest", test_groups.FRAMEWORK_INFO["pytest"])
        if re.search(r"\bcoverage\s+run\b", command) or (root / ".coveragerc").is_file():
            add("coverage_py", "coverage.py", "Measure Python line and branch coverage.", "Python coverage is configured.")
    if "Swift" in languages:
        if not result.keys() & swift.keys():
            directory = root / target
            can_seed = (target and directory.is_dir() and directory.resolve().is_relative_to(root)
                        and not (directory / "SampleSwiftTestingTests.swift").exists())
            add("swift_testing", *swift["swift_testing"][:2], auto="scaffold" if can_seed else None)
        if (any(root.glob("*.xcodeproj")) or "xcodebuild" in command) and shutil.which("xcbeautify"):
            add("xcbeautify", "xcbeautify", "Format Xcode build logs.", "Available on this computer.")
    for language, name in (("Go", "Go testing"), ("Rust", "Rust tests"), ("Kotlin", "JUnit"), ("Java", "JUnit")):
        if language in languages and not (name == "JUnit" and any(k.startswith("android-") for k in result)):
            add(test_groups.slug(name), name, test_groups.FRAMEWORK_INFO[name])
    return dict(sorted(result.items(), key=lambda pair: (not pair[1]["installed"], pair[1]["name"])))
