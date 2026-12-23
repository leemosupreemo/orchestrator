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

from orchestrator import design_catalog, ux_review

CANONICAL_PATH = "docs/design-system.md"
MAX_CONTEXT_CHARS = 5000
UX_DEFAULTS_PATH = Path(__file__).resolve().parent / "prompts" / "ux_defaults.md"
DESIGN_APPS = frozenset({"figma"})  # a ticket-style link from one of these is a design

_UI_HINT_RE = re.compile(
    r"\b(?:ui|ux|screen|page|view|button|card|modal|dialog|form|input|layout|header|sidebar|"
    r"tab|menu|badge|pill|table|chart|theme|dark\s*mode|light\s*mode|responsive|css|style|"
    r"swiftui|uikit|react|html|component|mockup|wireframe|design|redesign|icon|font|color|"
    r"dropdown|popup|popover|overlay|tooltip|toast|banner|drawer|navbar|navigation|toggle|checkbox|picker|"
    r"onboarding|spacing|alignment|viewport|tap|swipe)\b",
    re.IGNORECASE,
)
_REDESIGN_RE = re.compile(
    r"\b(?:redesign|re-design|retheme|re-theme|visual\s+overhaul|overhaul\s+the\s+(?:ui|design)|"
    r"new\s+design\s+system)\b",
    re.IGNORECASE,
)
# Words that make supplied material the specification, as opposed to a screenshot of a problem or a loose reference.
_FOLLOW_DESIGN_RE = re.compile(
    # "match the attached mockup", "per the design spec"; not "Figma sign-in" or "the design system".
    r"\b(?:match|follow|implement|build|recreate|per|according\s+to|as\s+shown\s+in|from)\s+"
    r"(?:(?:the|this|these|my|our)\s+)?(?:(?:attached|provided|supplied|approved|new)\s+)?"
    r"(?:mockups?\b|wireframes?\b|figma\s+(?:file|design|frames?)\b|"
    r"(?<=the\s)design\b(?!\s+(?:system|standard|doc))|design\s+(?:file|spec)\b)"
    r"|\b(?:attached|provided|supplied|approved)\s+(?:mockups?\b|wireframes?\b|designs?\b(?!\s+(?:system|standard|doc)))",
    re.IGNORECASE,
)
_INSPIRATION_RE = re.compile(r"\b(?:inspired\s+by|for\s+inspiration|as\s+(?:a\s+)?(?:loose\s+)?reference)\b", re.IGNORECASE)
_DESIGN_SOURCE_RE = re.compile(r"figma\.com/(?:file|design|proto)/|[\w-]+\.(?:fig|sketch|xd)\b", re.IGNORECASE)
_PICTURES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".pdf"}
_DESIGN_WORD_RE = re.compile(r"\b(?:designs?|mock ?ups?|wire ?frames?)\b", re.IGNORECASE)
_VIBE_LINE_RE = re.compile(r"^PREFERRED (?:VIBE|LOOK AND FEEL):[ \t]*(.+)$", re.MULTILINE)
_NO_VIBE = ("match this project", "minimalist")  # what intake fills in when the person chose nothing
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
        # Attached logs are evidence, not the request: their words must not turn a backend job into a UI one.
        str(job.get("raw_input") or "").split("\n## Attachments", 1)[0],
    ]
    raw = "\n".join(p for p in parts if p)
    # Strip orchestrator's own "Anything left open" boilerplate (which mentions "UX details")
    # so non-UI requests are not misclassified as UI jobs.
    return re.sub(r"\n*##\s+Anything left open\b.*?(?=\n+###\s|\Z)", "", raw, flags=re.DOTALL)


def _vibe(job: dict[str, Any] | None) -> str:
    """The look the person asked for; "" when they chose none."""
    if not isinstance(job, dict):
        return ""
    found = _VIBE_LINE_RE.search(str(job.get("raw_input") or ""))
    vibe = str(job.get("vibe") or (found.group(1) if found else "")).strip()
    return "" if vibe.lower().startswith(_NO_VIBE) else vibe


def _design_supplied(job: dict[str, Any] | None) -> bool:
    """True when something was handed over *as a design*: attached as one, or from a design tool. A screenshot or a
    link on its own says nothing about what it is for."""
    if not isinstance(job, dict):
        return False
    if any(isinstance(r, dict) and r.get("role") == "design" for r in job.get("reference_artifacts") or []):
        return True
    for r in job.get("reference_artifacts") or []:  # a picture or PDF that says it is one, by its name or what it is for
        if isinstance(r, dict) and Path(str(r.get("path") or "")).suffix.lower() in _PICTURES:
            said = " ".join(str(r.get(k) or "") for k in ("name", "path", "description"))
            if _DESIGN_WORD_RE.search(re.sub(r"[_\W]+", " ", said)):
                return True
    if any(isinstance(l, dict) and l.get("provider") in DESIGN_APPS and not l.get("reference_removed") for l in job.get("external_links") or []):
        return True
    named = [str(job.get("raw_input") or ""), *map(str, job.get("urls") or []), *map(str, job.get("files") or []),
             *(str(r.get(k) or "") for r in job.get("reference_artifacts") or [] if isinstance(r, dict) for k in ("url", "path", "description"))]
    return bool(_DESIGN_SOURCE_RE.search("\n".join(named)))


def ux_defaults() -> str:
    """Orchestrator's general UX practice, shared by planning, building and review. It only fills gaps."""
    return UX_DEFAULTS_PATH.read_text(encoding="utf-8").strip()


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
    if str(job.get("type") or "") == "design" or _design_supplied(job) or _vibe(job):
        return True
    return bool(_UI_HINT_RE.search(_job_text(job)))


def design_precedence(job: dict[str, Any] | None = None) -> tuple[str, str]:
    """Return ``(mode, rule)`` from what the person asked and what their material is for, not its file type."""
    text = _job_text(job)
    if _REDESIGN_RE.search(text):
        return (
            "redesign",
            "Redesign requested: intentional deviations are allowed within the requested scope. "
            "Update the design standard where project-wide conventions intentionally change.",
        )
    follows = bool(_FOLLOW_DESIGN_RE.search(text))
    if follows or (_design_supplied(job) and not _INSPIRATION_RE.search(text)):
        return (
            "explicit",
            "Explicit design provided: follow it within the requested scope while reusing compatible project tokens "
            "and components. Fill only the behaviour and states it leaves open. Do not unintentionally alter unrelated UI.",
        )
    vibe = _vibe(job)
    if vibe or _INSPIRATION_RE.search(text):
        return (
            "inspiration",
            f"Design inspiration provided{f' ({vibe})' if vibe else ''}: adapt the defaults and the project's design "
            "standard and tokens to that direction.",
        )
    return (
        "default",
        "No design provided: follow the project's existing design standard, tokens, components, and patterns, and "
        "apply the UX defaults wherever requirements are silent.",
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
        "## Project Decisions\n\n"
        "- Record what is specific to this product as it is decided: page headers, dialogs and navigation, status labels "
        "and colors, icon set, terminology, supported devices.\n"
        "- Orchestrator already applies general UX practice; don't copy it here.\n"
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
    import tempfile
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=str(target.parent), delete=False) as fh:
            tmp_path = fh.name
            fh.write(content)
        os.chmod(tmp_path, 0o644)
        os.link(tmp_path, str(target))
    except FileExistsError:
        return discover(root, configured)
    except OSError:
        return "", ""
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    return CANONICAL_PATH, content[:MAX_CONTEXT_CHARS]


_GAPS_ONLY = (" Defaults only fill gaps: never fault a choice made by the request, a supplied design or the project, "
              "and a preference is not a blocker.")
_ROLE_RULES = {
    "planner": ("Identify relevant design conventions and reusable components for UI tasks. Make the behaviour that "
                "matters for this feature into acceptance criteria, not every default."),
    "designer": "Produce designs consistent with this project standard and user intent.",
    "builder": ("Reuse existing components, tokens, and patterns. Introduce new ones only when justified, and give a "
                "new menu, dialog, form or button its expected behaviour from the start."),
    "reviewer": "Flag unjustified deviations, duplicated components, and inconsistent patterns." + _GAPS_ONLY,
    "ux_reviewer": "Evaluate changes against this project-specific standard using code and screenshot evidence." + _GAPS_ONLY,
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


def _has_interface(root: Path) -> bool:
    """True once the project has any interface code of its own to follow."""
    for current, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in _IGNORE_DIRS]
        if ux_review.frontend_files([Path(current, name).relative_to(root).as_posix() for name in files]):
            return True
    return False


def foundation_block(root: Path, audience: str, job: dict[str, Any] | None = None) -> str:
    """The ready-made design system this project is built with (design_catalog.py): decided with the architecture, or already in use. A
    project with no interface yet gets a suggestion that suits the request."""
    from orchestrator import architecture  # here: architecture is only needed for UI work
    record = architecture.load_decision(root) or {}
    decided = record.get("design_system")
    if not decided and not design_catalog.detect(root) and _has_interface(root):
        return ""  # it has a look of its own: the project's standard describes it
    stack = record.get("stack") or {}
    if not stack or stack.get("language") == "generic":
        from orchestrator.stack_detection import detect_project_stack
        found = detect_project_stack(root)
        stack = {"language": found.language if found.language != "generic" else "", "framework": found.framework or ""}
    return design_catalog.block(root, audience, decided=decided, approved=architecture.is_approved(record), request=_job_text(job),
                                language=stack.get("language") or "", framework=stack.get("framework") or "")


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
    trimmed = text[:MAX_CONTEXT_CHARS].rstrip()
    if len(text) > MAX_CONTEXT_CHARS:
        trimmed += "\n...(trimmed)"
    trimmed = re.sub(r"<!--\s*(ctx:(?:begin|end)\b)", r"<!-- literal-\1", trimmed)
    _, precedence_rule = design_precedence(job)
    role_rule = _ROLE_RULES.get(audience, _ROLE_RULES["planner"])
    foundation = foundation_block(root, audience, job)
    standard = f"## Design system (source of truth, `{rel}`)\n" if rel and trimmed else "## Design\n"
    return (
        f"\n\n<!-- ctx:begin priority=relevant category=design_system source=design_system -->\n"
        f"{standard}"
        f"{role_rule}\n"
        f"{_CONCISE_COPY_RULES}\n"
        f"{_CONTEXT_RULES + chr(10) if audience in _CONTEXT_AUDIENCES else ''}"
        f"Precedence: {precedence_rule}\n"
        f"Order of authority: the request and supplied designs, then the project's standard, then the design system it is built with, then the UX defaults.\n\n"
        f"{foundation + chr(10) if foundation else ''}"
        f"{around + chr(10) + chr(10) if around else ''}"
        f"{trimmed + chr(10) + chr(10) if trimmed else ''}"
        f"### UX defaults\n{ux_defaults()}\n"
        f"<!-- ctx:end -->\n"
    )
