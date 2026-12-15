"""What each kind of job asks for, and how the answers become the planner's input.

The terminal flow asks different questions per job type (a bug: summary, repro
steps, expected behaviour; a design: vision and a look and feel; a test job: the
area and subsystems; a quick change: one instruction). The web form asks the same
and uses this module to turn the answers into the same text the planner reads in
the terminal, plus any attached logs and reference files.
"""
from __future__ import annotations

from pathlib import PurePosixPath
from typing import Any

VIBES = {
    "minimalist": "clean, focused, white space",
    "glassmorphism": "frosted glass, depth, vibrant colours",
    "brutalist": "bold, raw, high contrast",
    "high-energy": "animations, playful, dynamic",
    "gothic-noir": "dark, moody, elegant",
}
DEFAULT_VIBE = "minimalist"
# Where the planner has real choices to make, so it should pick sensible defaults and say what it assumed.
LATITUDE_TYPES = ("feature", "design")
LATITUDE_NOTE = (
    "\n\n## Anything left open\n"
    "Where the request doesn't say (approach, UX details, naming, libraries), pick the most conventional option "
    "for this codebase and record each choice in `assumptions` with a one-line reason so it can be reviewed. "
    "Only stop to ask when a wrong guess would be costly to undo or the goal itself is unclear."
)

# Freestyle: the request in the person's own words, with no job type chosen. It's planned as a feature, and the planner
# may ask a question or two first, then follow up once they answer, for at most this many rounds.
FREESTYLE_MAX_ROUNDS = 3


def freestyle_note(asked: int) -> str:
    """The planner's instructions for a freestyle request, given how many rounds of questions it has already asked."""
    note = (
        "\n\n## Freestyle request\n"
        "The person wrote this in their own words, without choosing a kind of job. Work out what they want (something new, "
        "a fix, a design change, tests, or a small edit) and plan it as that.\n"
    )
    if asked >= FREESTYLE_MAX_ROUNDS:
        return note + (
            f"You've asked {asked} times already. Don't ask again: plan it now, and record each thing you had to decide in "
            "`assumptions` with a one-line reason.\n"
        )
    return note + (
        "If something that matters is unclear (what done looks like, which part of the product, or a choice only they can "
        "make), ask before planning: put one or two short questions in `clarification_needed`, numbered, in plain words, "
        "each answerable in a sentence. Don't ask what the code or the product documents already answer, and don't ask "
        "for permission. When their answers are above, use them, and ask a follow-up only if an answer raised something "
        f"new that matters: up to {FREESTYLE_MAX_ROUNDS} rounds in all (you've asked {asked} times so far). When it's clear "
        "enough, plan it and record anything you assumed in `assumptions`.\n"
    )


UPLOAD_LIMIT = 25 * 1024 * 1024
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
LOG_EXTS = {".log", ".txt", ".json", ".md", ".crash", ".ips"}
DESIGN_EXTS = {".pdf", ".fig", ".html", ".htm"}
# Files attached for context: documents, data and code the planner opens for the real picture.
# (Not .svg, which can carry script when shown back, nor shell scripts, which are run rather than read.)
TEXT_DOC_EXTS = {".csv", ".tsv", ".yaml", ".yml", ".xml", ".toml", ".ini", ".sql", ".diff", ".patch", ".rtf",
                 ".py", ".js", ".ts", ".tsx", ".jsx", ".swift", ".kt", ".java", ".cs", ".go", ".rs", ".c", ".cpp", ".h", ".rb",
                 ".php", ".css", ".scss"}
OFFICE_EXTS = {".docx", ".xlsx", ".pptx", ".pages", ".numbers", ".key"}
DOCUMENT_EXTS = TEXT_DOC_EXTS | OFFICE_EXTS
UPLOAD_EXTS = IMAGE_EXTS | LOG_EXTS | DESIGN_EXTS | DOCUMENT_EXTS
LOG_EXCERPT_CHARS = 8000
MAX_LOG_BLOCKS = 3


class FormError(ValueError):
    pass


def upload_kind(name: str) -> str:
    """image | log | design | document, or raises FormError for a file type we don't take."""
    ext = PurePosixPath(name.lower()).suffix
    if ext in IMAGE_EXTS:
        return "image"
    if ext in LOG_EXTS:
        return "log"
    if ext in DESIGN_EXTS:
        return "design"
    if ext in DOCUMENT_EXTS:
        return "document"
    raise FormError("That file type isn't supported. Use an image, a PDF, a document or spreadsheet, a text, data or code "
                    "file, a Figma (.fig) or HTML file, or a log.")


def reference_type(path: str) -> str:
    ext = PurePosixPath(path.lower()).suffix
    if ext in IMAGE_EXTS:
        return "image_reference"
    if ext in (".html", ".htm"):
        return "html_mockup"
    if ext == ".pdf":
        return "pdf_reference"
    if ext in (".md", ".txt") or ext in TEXT_DOC_EXTS or ext == ".json":
        return "text_reference"
    return "file_reference"


def _clean(value: Any) -> str:
    return str(value or "").strip()


def compose(job_type: str, f: dict[str, Any]) -> tuple[str, str]:
    """(the CLI's --summary, the spec text). For a quick change the summary is the whole instruction."""
    summary = _clean(f.get("summary"))
    if not summary:
        raise FormError("Say what this is about.")
    details = _clean(f.get("details"))
    extra = _other_context(job_type, f)
    if job_type == "quick":
        return summary, extra
    short = summary.splitlines()[0][:500]
    if job_type == "freestyle":
        spec = f"REQUEST (in their own words, no job type chosen):\n{summary}"
        return short, spec + (f"\n\nADDITIONAL DETAILS:\n{details}" if details else "") + (f"\n\n{extra}" if extra else "")
    if job_type == "bug":
        spec = f"SUMMARY: {summary}\n\nREPRO STEPS:\n{_clean(f.get('repro'))}\n\nEXPECTED BEHAVIOR:\n{_clean(f.get('expected'))}"
    elif job_type == "coverage":
        spec = f"COVERAGE FOCUS: {summary}\n\nSUBSYSTEMS: {_clean(f.get('subsystems')) or summary}"
        test_cases = _clean(f.get("test_cases"))
        if test_cases:
            spec += f"\n\nSPECIFIC TEST CASES:\n{test_cases}"
    elif job_type == "design":
        vibe = _clean(f.get("vibe")) or DEFAULT_VIBE
        spec = f"DESIGN VISION: {summary}\nPREFERRED VIBE: {vibe}"
    else:
        spec = f"VISION: {summary}"
    if details:
        spec += f"\n\nADDITIONAL DETAILS:\n{details}"
    return short, spec + (f"\n\n{extra}" if extra else "")


def _other_context(job_type: str, f: dict[str, Any]) -> str:
    """Context the New job form lets any job carry (repro steps, a look and feel, an area and test cases), for a job
    whose own spec doesn't already have a place for it."""
    sections = []
    if job_type != "bug":
        for key, label in (("repro", "REPRO STEPS"), ("expected", "EXPECTED BEHAVIOR")):
            if text := _clean(f.get(key)):
                sections.append(f"{label}:\n{text}")
    if job_type != "design" and (vibe := _clean(f.get("vibe"))):
        sections.append(f"PREFERRED LOOK AND FEEL: {vibe}")
    if job_type != "coverage":
        if area := _clean(f.get("subsystems")):
            sections.append(f"AREA TO TEST: {area}")
        if cases := _clean(f.get("test_cases")):
            sections.append(f"SPECIFIC TEST CASES:\n{cases}")
    return "\n\n".join(sections)


def attachments_block(logs: list[tuple[str, str]], files: list[tuple[str, str, str]], notes: list[tuple[str, str]] = ()) -> str:
    """Markdown for the planner. logs: (name, text); files: (name, kind, path); notes: (name, what the person said it's for)."""
    parts = []
    for name, text in logs[:MAX_LOG_BLOCKS]:
        excerpt = text[-LOG_EXCERPT_CHARS:]
        cut = "(showing the end of the log)\n" if len(text) > LOG_EXCERPT_CHARS else ""
        parts.append(f"### Log: {name}\n{cut}```\n{excerpt}\n```")
    if len(logs) > MAX_LOG_BLOCKS:
        parts.append(f"(+{len(logs) - MAX_LOG_BLOCKS} more logs are attached to the job)")
    if files:
        lines = ["### Reference files (open them for the real picture)"]
        lines += [f"- {name} ({kind}): `{path}`" for name, kind, path in files]
        parts.append("\n".join(lines))
    if notes:
        parts.append("\n".join(["### What the person added these for", *(f"- {name}: {note}" for name, note in notes)]))
    return ("\n\n## Attachments\n\n" + "\n\n".join(parts)) if parts else ""
