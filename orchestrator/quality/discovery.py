from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from orchestrator.stack_detection import detect_project_stack
from .contracts import AnalyzerAvailability


DEFAULT_EXCLUDED_DIRS = frozenset({
    ".git",
    ".venv",
    "venv",
    "env",
    "node_modules",
    "dist",
    "build",
    ".build",
    "DerivedData",
    "Pods",
    "vendor",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".orchestrator",
    "ai",
    "orchestrator.egg-info",
})

DEFAULT_GENERATED_SUFFIXES = (
    ".min.js",
    ".min.css",
    ".generated.swift",
    ".generated.ts",
    ".generated.py",
    ".pb.swift",
    "_pb2.py",
)

POLICY_CONFIG_FILES = (
    ".orchestrator/architecture.json",
    ".orchestrator/quality.json",
    ".orchestrator/project.json",
    "pyproject.toml",
    "ruff.toml",
    ".ruff.toml",
    "pyrightconfig.json",
    ".eslintrc",
    ".eslintrc.json",
    ".eslintrc.js",
    ".eslintrc.cjs",
    "eslint.config.js",
    "eslint.config.mjs",
    "tsconfig.json",
    "web/tsconfig.json",
    "web/.eslintrc",
    "web/.eslintrc.json",
    "web/.eslintrc.js",
    "web/.eslintrc.cjs",
    "web/eslint.config.js",
    "web/eslint.config.mjs",
    ".swiftlint.yml",
)

DEFAULT_THRESHOLDS: dict[str, Any] = {
    "file_lines_advisory": 500,
    "file_lines_remediation": 1000,
    "function_lines_advisory": 60,
    "function_lines_remediation": 120,
    "cyclomatic_complexity_advisory": 10,
    "cyclomatic_complexity_remediation": 18,
    "nesting_depth_advisory": 4,
    "nesting_depth_remediation": 6,
    "duplication_pct_advisory": 3.0,
    "duplication_pct_remediation": 5.0,
    "duplication_min_lines": 6,
}


@dataclass(frozen=True)
class DiscoveredTool:
    name: str
    language: str
    availability: str
    required: bool = False
    executable: str | None = None
    config_source: str | None = None
    version: str | None = None


@dataclass
class ProjectQualityContext:
    repo_root: Path
    primary_language: str
    languages: list[str]
    thresholds: dict[str, Any]
    excluded_dirs: frozenset[str]
    excluded_globs: list[str] = field(default_factory=list)
    tools: list[DiscoveredTool] = field(default_factory=list)
    policy_config: dict[str, Any] = field(default_factory=dict)


def is_excluded_path(rel_path: str | Path, excluded_dirs: frozenset[str] = DEFAULT_EXCLUDED_DIRS, extra_globs: list[str] | None = None) -> bool:
    p = Path(rel_path)
    parts = p.parts
    if any(part in excluded_dirs for part in parts):
        return True
    name = p.name
    if any(name.endswith(suffix) for suffix in DEFAULT_GENERATED_SUFFIXES):
        return True
    if extra_globs:
        for pattern in extra_globs:
            if p.match(pattern):
                return True
    return False


def load_quality_policy(root: Path) -> dict[str, Any]:
    policy_path = root / ".orchestrator" / "quality.json"
    if policy_path.is_file():
        try:
            data = json.loads(policy_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            return {}
    return {}


def _detect_languages(root: Path) -> list[str]:
    stack = detect_project_stack(root)
    langs: list[str] = []
    if stack.language and stack.language != "generic":
        langs.append(stack.language)
    if (root / "pyproject.toml").is_file() or (root / "setup.py").is_file() or any(root.glob("orchestrator/**/*.py")):
        if "python" not in langs:
            langs.append("python")
    if (root / "package.json").is_file() or (root / "web" / "package.json").is_file():
        ts_present = (root / "tsconfig.json").is_file() or (root / "web" / "tsconfig.json").is_file()
        lang = "typescript" if ts_present else "javascript"
        if lang not in langs:
            langs.append(lang)
    if (root / "Package.swift").is_file() or list(root.glob("*.xcodeproj")) or list(root.glob("*.xcworkspace")):
        if "swift" not in langs:
            langs.append("swift")
    return langs or ["generic"]


def _tool_version(executable: str, args: list[str]) -> str | None:
    try:
        res = subprocess.run([executable, *args], capture_output=True, text=True, timeout=5, check=False)
        if res.returncode == 0:
            line = (res.stdout or res.stderr).strip().splitlines()[0]
            return line[:80]
    except Exception:
        pass
    return None


def _has_ruff_config(root: Path) -> str | None:
    for name in ("ruff.toml", ".ruff.toml"):
        if (root / name).is_file():
            return name
    pyproject = root / "pyproject.toml"
    if pyproject.is_file():
        text = pyproject.read_text(encoding="utf-8", errors="ignore")
        if "[tool.ruff" in text:
            return "pyproject.toml"
    return None


def _has_pyright_config(root: Path) -> str | None:
    if (root / "pyrightconfig.json").is_file():
        return "pyrightconfig.json"
    pyproject = root / "pyproject.toml"
    if pyproject.is_file():
        text = pyproject.read_text(encoding="utf-8", errors="ignore")
        if "[tool.pyright" in text:
            return "pyproject.toml"
    return None


def _has_eslint_config(root: Path) -> str | None:
    for base in (root, root / "web"):
        for name in (".eslintrc", ".eslintrc.json", ".eslintrc.js", ".eslintrc.cjs", "eslint.config.js", "eslint.config.mjs"):
            if (base / name).is_file():
                return str((base / name).relative_to(root))
    return None


def _has_tsconfig(root: Path) -> str | None:
    for base in (root, root / "web"):
        if (base / "tsconfig.json").is_file():
            return str((base / "tsconfig.json").relative_to(root))
    return None


def _has_swiftlint_config(root: Path) -> str | None:
    if (root / ".swiftlint.yml").is_file():
        return ".swiftlint.yml"
    return None


def discover_project_quality(root: Path, which_fn=shutil.which) -> ProjectQualityContext:
    """Discover language, configured analyzers, availability, and quality policy."""
    root = root.resolve()
    policy = load_quality_policy(root)
    thresholds = dict(DEFAULT_THRESHOLDS)
    if isinstance(policy.get("thresholds"), dict):
        for k, v in policy["thresholds"].items():
            if k in thresholds and isinstance(v, (int, float)):
                thresholds[k] = v

    excluded_dirs = set(DEFAULT_EXCLUDED_DIRS)
    if isinstance(policy.get("exclude_dirs"), list):
        excluded_dirs.update(str(d) for d in policy["exclude_dirs"] if isinstance(d, str))
    excluded_globs = [str(g) for g in policy.get("exclude_globs", []) if isinstance(g, str)]

    required_tools = set(policy.get("required_analyzers", [])) if isinstance(policy.get("required_analyzers"), list) else set()
    languages = _detect_languages(root)
    primary = languages[0]

    tools: list[DiscoveredTool] = [
        DiscoveredTool(
            name="python_ast_metrics",
            language="python",
            availability=AnalyzerAvailability.CONFIGURED_AVAILABLE.value if "python" in languages else AnalyzerAvailability.NOT_APPLICABLE.value,
            required="python" in languages,
            executable="python3",
            config_source="built-in",
            version="stdlib-ast",
        ),
        DiscoveredTool(
            name="git_diff_duplication",
            language="generic",
            availability=AnalyzerAvailability.CONFIGURED_AVAILABLE.value,
            required=False,
            executable="git",
            config_source="built-in",
            version="1.0",
        ),
    ]

    # External supported analyzers (never auto-installed, never run arbitrary repo commands)
    specs = [
        ("ruff", "python", _has_ruff_config(root), ["--version"]),
        ("pyright", "python", _has_pyright_config(root), ["--version"]),
        ("radon", "python", None, ["--version"]),
        ("eslint", "javascript", _has_eslint_config(root), ["--version"]),
        ("tsc", "typescript", _has_tsconfig(root), ["--version"]),
        ("swiftlint", "swift", _has_swiftlint_config(root), ["version"]),
    ]

    for name, lang, config_src, ver_args in specs:
        req = name in required_tools
        lang_present = (lang in languages) or (lang == "javascript" and "typescript" in languages)
        if not lang_present:
            tools.append(DiscoveredTool(name=name, language=lang, availability=AnalyzerAvailability.NOT_APPLICABLE.value, required=req))
            continue

        exe = which_fn(name)
        if config_src:
            if exe:
                tools.append(DiscoveredTool(
                    name=name,
                    language=lang,
                    availability=AnalyzerAvailability.CONFIGURED_AVAILABLE.value,
                    required=req,
                    executable=exe,
                    config_source=config_src,
                    version=_tool_version(exe, ver_args),
                ))
            else:
                tools.append(DiscoveredTool(
                    name=name,
                    language=lang,
                    availability=AnalyzerAvailability.CONFIGURED_UNAVAILABLE.value,
                    required=req,
                    config_source=config_src,
                ))
        else:
            tools.append(DiscoveredTool(
                name=name,
                language=lang,
                availability=AnalyzerAvailability.SUPPORTED_NOT_CONFIGURED.value,
                required=req,
                executable=exe,
                version=_tool_version(exe, ver_args) if exe else None,
            ))

    if any(lang not in {"python", "typescript", "javascript", "swift", "generic"} for lang in languages):
        for lang in languages:
            if lang not in {"python", "typescript", "javascript", "swift", "generic"}:
                tools.append(DiscoveredTool(
                    name=f"{lang}_analyzer",
                    language=lang,
                    availability=AnalyzerAvailability.UNSUPPORTED.value,
                    required=False,
                ))

    return ProjectQualityContext(
        repo_root=root,
        primary_language=primary,
        languages=languages,
        thresholds=thresholds,
        excluded_dirs=frozenset(excluded_dirs),
        excluded_globs=excluded_globs,
        tools=tools,
        policy_config=policy,
    )
