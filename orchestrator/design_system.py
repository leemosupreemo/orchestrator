"""Lightweight project design standard discovery, grounding, and precedence rules.

Reuses existing UI conventions docs (via ``ux_review.conventions_text``) when present,
otherwise establishes a concise ``docs/design-system.md`` from actual codebase tokens and
components during the first UI job without extra LLM calls or parallel-job races.
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

from orchestrator import ux_review

CANONICAL_PATH = "docs/design-system.md"
MAX_CONTEXT_CHARS = 5000

_UI_HINT_RE = re.compile(
    r"\b(?:ui|ux|screen|page|view|button|card|modal|dialog|form|input|layout|header|sidebar|"
    r"tab|menu|badge|pill|table|chart|theme|dark\s*mode|light\s*mode|responsive|css|style|"
    r"swiftui|uikit|react|html|component|mockup|wireframe|design|redesign|icon|font|color)\b",
    re.IGNORECASE,
)
_REDESIGN_RE = re.compile(
    r"\b(?:redesign|re-design|retheme|re-theme|visual\s+overhaul|overhaul\s+the\s+(?:ui|design)|"
    r"new\s+design\s+system)\b",
    re.IGNORECASE,
)
_CSS_TOKEN_RE = re.compile(r"(--[a-zA-Z0-9_-]+)\s*:\s*([^;{}\n]+)")
_IGNORE_DIRS = {".git", ".orchestrator", "node_modules", ".venv", "venv", "dist", "build", "__pycache__"}


def discover(root: Path, configured: str = "") -> tuple[str, str]:
    """Return ``(rel_path, text)`` for an existing design/UI conventions doc, or ``("", "")``."""
    return ux_review.conventions_text(root, configured)


def _job_text(job: dict[str, Any] | None) -> str:
    if not isinstance(job, dict):
        return ""
    parts = [
        str(job.get("title") or ""),
        str(job.get("summary") or ""),
        str(job.get("spec") or ""),
        str(job.get("vibe") or ""),
    ]
    raw = "\n".join(p for p in parts if p)
    # Strip orchestrator's own "Anything left open" boilerplate (which mentions "UX details")
    # so non-UI requests are not misclassified as UI jobs.
    return re.sub(r"\n*##\s+Anything left open\b.*?(?=\n+###\s|\Z)", "", raw, flags=re.DOTALL)


def is_ui_job(
    root: Path,
    job: dict[str, Any] | None = None,
    changed_files: list[str] | None = None,
) -> bool:
    """True when the job or changed files touch UI; keeps non-UI jobs unaffected."""
    if changed_files and ux_review.frontend_files(changed_files):
        return True
    if not isinstance(job, dict):
        return False
    if str(job.get("type") or "") == "design":
        return True
    if job.get("urls"):
        return True
    vibe = str(job.get("vibe") or "").strip()
    if vibe and not vibe.lower().startswith("match this project"):
        return True
    return bool(_UI_HINT_RE.search(_job_text(job)))


def design_precedence(job: dict[str, Any] | None = None) -> tuple[str, str]:
    """Return ``(mode, rule)`` using existing job fields without a separate classifier."""
    text = _job_text(job)
    if _REDESIGN_RE.search(text):
        return (
            "redesign",
            "Redesign requested: intentional deviations are allowed within the requested scope. "
            "Update the design standard where project-wide conventions intentionally change.",
        )
    has_explicit = bool(
        isinstance(job, dict)
        and (
            str(job.get("type") or "") == "design"
            or job.get("urls")
            or any(
                str(f).lower().endswith((".png", ".jpg", ".jpeg", ".webp", ".pdf", ".fig", ".html", ".htm", ".svg"))
                for f in (job.get("files") or [])
            )
        )
    )
    if has_explicit:
        return (
            "explicit",
            "Explicit design provided: follow it within the requested scope while reusing compatible "
            "project tokens and components. Do not unintentionally alter unrelated UI.",
        )
    vibe = str((job or {}).get("vibe") or "").strip()
    if vibe and not vibe.lower().startswith("match this project"):
        return (
            "inspiration",
            f"Design inspiration provided ({vibe}): adapt it to the project's existing design standard and tokens.",
        )
    return (
        "default",
        "No design provided: follow the project's existing design standard, tokens, components, and patterns.",
    )


def _scan_codebase_facts(root: Path) -> dict[str, list[str]]:
    """Collect actual token definitions and UI component file paths without inventing conventions."""
    tokens: list[str] = []
    seen_tokens: set[str] = set()
    ui_files: list[str] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root)
        if any(part in _IGNORE_DIRS for part in rel.parts):
            continue
        rel_str = rel.as_posix()
        if ux_review.frontend_files([rel_str]):
            ui_files.append(rel_str)
        if path.suffix.lower() in {".css", ".scss"} and len(tokens) < 24:
            try:
                content = path.read_text(encoding="utf-8", errors="replace")[:40000]
            except OSError:
                continue
            for name, val in _CSS_TOKEN_RE.findall(content):
                if name in seen_tokens:
                    continue
                seen_tokens.add(name)
                tokens.append(f"`{name}` ({val.strip()[:40]}) in `{rel_str}`")
                if len(tokens) >= 24:
                    break
        if len(ui_files) >= 20 and len(tokens) >= 24:
            break
    return {"tokens": tokens, "ui_files": ui_files[:20]}


def _render_standard(root: Path) -> str:
    facts = _scan_codebase_facts(root)
    tokens_block = (
        "\n".join(f"- {t}" for t in facts["tokens"])
        if facts["tokens"]
        else "- Define and reference CSS/theme tokens (colors, typography, spacing, radii) in the primary stylesheet or theme file as UI is built."
    )
    files_block = (
        "\n".join(f"- `{p}`" for p in facts["ui_files"])
        if facts["ui_files"]
        else "- New project: record reusable UI components and their file paths here as the first UI screens are implemented."
    )
    return (
        "# Project Design System\n\n"
        "Concise design standard for UI work. Reference actual token and component definitions rather than duplicating them.\n\n"
        "## Design Tokens\n\n"
        f"{tokens_block}\n\n"
        "## Reusable Components & Locations\n\n"
        f"{files_block}\n\n"
        "## Layout, Navigation & Interaction Patterns\n\n"
        "- Reuse existing page headers, cards, forms, dialogs, and navigation patterns.\n"
        "- Keep primary actions clear and avoid introducing duplicate component variants.\n\n"
        "## Status Semantics, Terminology & Iconography\n\n"
        "- Use consistent status labels and semantic colors (success, warning, error, neutral) across screens.\n"
        "- Reuse the project's existing icon set and plain-language labels.\n\n"
        "## Responsive Behavior & Accessibility\n\n"
        "- Support narrow mobile viewports without horizontal overflow and keep interactive targets accessible.\n"
        "- Preserve keyboard focus visibility, semantic headings/landmarks, and reduced-motion preferences.\n"
    )


def ensure_standard(root: Path, configured: str = "", *, write: bool = True) -> tuple[str, str]:
    """Return existing design standard or atomically create ``docs/design-system.md`` if missing.

    Uses ``O_CREAT | O_EXCL`` so parallel jobs never overwrite or produce conflicting standards.
    When ``write`` is False, renders the standard in-memory without modifying the working tree.
    """
    rel, text = discover(root, configured)
    if rel:
        return rel, text
    content = _render_standard(root)
    if not write:
        return CANONICAL_PATH, content[:MAX_CONTEXT_CHARS]
    target = (root / CANONICAL_PATH).resolve()
    if not target.is_relative_to(root.resolve()):
        return "", ""
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        return discover(root, configured)
    except OSError:
        return "", ""
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
    except OSError:
        return "", ""
    return CANONICAL_PATH, content[:MAX_CONTEXT_CHARS]


_ROLE_RULES = {
    "planner": "Identify relevant design conventions and reusable components for UI tasks.",
    "designer": "Produce designs consistent with this project standard and user intent.",
    "builder": "Reuse existing components, tokens, and patterns. Introduce new ones only when justified.",
    "reviewer": "Flag unjustified deviations, duplicated components, and inconsistent patterns.",
    "ux_reviewer": "Evaluate changes against this project-specific standard using code and screenshot evidence.",
}


_CONTEXT_AUDIENCES = ("builder", "reviewer", "ux_reviewer")

_CONCISE_COPY_RULES = (
    "Concise copy: use the fewest words that communicate the meaning; don't explain what placement, "
    "icons, or surrounding UI already communicate; use established product terminology; default to "
    "progressive disclosure; remove unnecessary headings, descriptions, badges, and helper text."
)


_CONTEXT_RULES = (
    "In context: judge a UI change against the surrounding experience, using only the levels that bear on it: the product's purpose, the "
    "user's journey, the screen's hierarchy, the region that groups it, and how the control behaves. Choose a control for its behavior "
    "(a switch for an immediately applied reversible setting, a selection control for exclusive choices, a button for a discrete or "
    "confirmed action), and keep a toggle out of anything that needs confirmation or explicit submission."
)


def context_block(
    root: Path,
    audience: str = "planner",
    *,
    job: dict[str, Any] | None = None,
    changed_files: list[str] | None = None,
    configured: str = "",
) -> str:
    """Return prompt grounding for UI work; empty for non-UI jobs or when unavailable."""
    if job is not None or changed_files is not None:
        if not is_ui_job(root, job=job, changed_files=changed_files):
            return ""
    around = ux_review.surrounding_block(root, changed_files or []) if changed_files and audience in _CONTEXT_AUDIENCES else ""
    rel, text = ensure_standard(root, configured, write=(audience == "builder"))
    if not rel or not text:
        return f"\n\n<!-- ctx:begin priority=relevant category=design_system source=design_system -->\n{around}\n<!-- ctx:end -->\n" if around else ""
    trimmed = text[:MAX_CONTEXT_CHARS].rstrip()
    if len(text) > MAX_CONTEXT_CHARS:
        trimmed += "\n...(trimmed)"
    trimmed = re.sub(r"<!--\s*(ctx:(?:begin|end)\b)", r"<!-- literal-\1", trimmed)
    _, precedence_rule = design_precedence(job)
    role_rule = _ROLE_RULES.get(audience, _ROLE_RULES["planner"])
    return (
        f"\n\n<!-- ctx:begin priority=relevant category=design_system source=design_system -->\n"
        f"## Design system (source of truth, `{rel}`)\n"
        f"{role_rule}\n"
        f"{_CONCISE_COPY_RULES}\n"
        f"{_CONTEXT_RULES + chr(10) if audience in _CONTEXT_AUDIENCES else ''}"
        f"Precedence: {precedence_rule}\n\n"
        f"{around + chr(10) + chr(10) if around else ''}"
        f"{trimmed}\n"
        f"<!-- ctx:end -->\n"
    )
