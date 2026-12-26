"""One way to write a file's path in the project, and to find it named in text."""
from __future__ import annotations

import re


def clean(path: str | None) -> str:
    """`path` relative to the project: no leading "./" or "/". A dot that belongs to the name stays (".gitignore", ".github/ci.yml"):
    `lstrip("./")` takes it off, and then the file looks missing."""
    return re.sub(r"^(?:\./)+", "", str(path or "").strip()).lstrip("/")


def pattern(path: str) -> str:
    """A regex for `path` named whole in text: not part of a longer path or name ("gitignore" isn't in ".gitignore")."""
    return rf"(?<![\w./-])(?:\./|/)?{re.escape(clean(path))}(?![\w/-]|\.\w)"
