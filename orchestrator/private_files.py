"""Write a file so a reader never sees half of it, readable by this user only: a temporary file (0600, as
tempfile.mkstemp makes it) in the same folder, then an atomic rename over the old one."""
from __future__ import annotations

import fcntl
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Callable


def write_text(path: Path, text: str) -> None:
    write_bytes(path, text.encode("utf-8"))


def write_bytes(path: Path, content: bytes) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def write_json(path: Path, data: Any, indent: int | None = None, *, ensure_ascii: bool = True, trailing_newline: bool = False) -> None:
    payload = json.dumps(data, indent=indent, ensure_ascii=ensure_ascii)
    if trailing_newline:
        payload += "\n"
    write_text(path, payload)


UNCHANGED: Any = object()  # what `mutate` returns to say "leave the file exactly as it is": nothing is written, nothing is created


def update_json(
    path: Path,
    mutate: Callable[[dict[str, Any]], dict[str, Any] | None],
    *,
    indent: int | None = 2,
    ensure_ascii: bool = False,
    lock_path: Path | None = None,
    move_to: Path | None = None,
) -> dict[str, Any]:
    """Read, mutate, and atomically write a JSON dict under an exclusive advisory file lock.

    When relocating a record, use the same lock for both paths and keep it held through the rename. A `mutate` that returns None
    still has the file written back (re-indented); returning UNCHANGED writes nothing, for a caller that only looked.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = lock_path if lock_path is not None else path.parent / f".{path.name}.lock"
    with lock_path.open("a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            current: dict[str, Any] = {}
            if path.is_file():
                parsed = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(parsed, dict):
                    current = parsed
            result = mutate(current)
            if result is UNCHANGED:
                return current
            updated = result if isinstance(result, dict) else current
            if move_to is not None:
                move_to.parent.mkdir(parents=True, exist_ok=True)
            write_json(path, updated, indent=indent, ensure_ascii=ensure_ascii, trailing_newline=True)
            if move_to is not None:
                os.replace(path, move_to)
            return updated
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
