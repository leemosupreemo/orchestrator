"""One pre-test whitespace pass for fresh Python files in Ruff projects."""
from pathlib import Path

from orchestrator.builder_check import is_ignored_tool_path
import os
import tempfile
import shutil
import subprocess


def snapshot(root: Path):
    if not shutil.which("ruff"):
        return None
    try:
        config = root / "pyproject.toml"
        policy = root / "quality-defaults.json"
        if policy.is_file():
            from orchestrator.app_quality import disabled
            if "ruff" in disabled(policy):
                return None
        elif not (any((root / name).is_file() for name in ("ruff.toml", ".ruff.toml")) or
                (config.is_file() and "[tool.ruff]" in config.read_text(encoding="utf-8"))):
            return None
        return dirty(root)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"Ruff cleanup skipped: {exc}")
        return None


def dirty(root):
    out = subprocess.check_output(["git", "ls-files", "-z", "--modified", "--others", "--exclude-standard"],
                                  cwd=root, timeout=15)
    staged = subprocess.check_output(["git", "diff", "--cached", "--name-only", "-z", "--no-renames"],
                                     cwd=root, timeout=15)
    return set(out.decode().split("\0")) | set(staged.decode().split("\0"))


def clean(root: Path, before):
    if before is None:
        return
    try:
        for name in sorted(dirty(root) - before):
            path = root / name
            if (is_ignored_tool_path(name) or path.suffix != ".py" or not path.is_file() or path.resolve() != path.absolute()
                    or path.stat().st_nlink != 1 or path.stat().st_size > 1024**2):
                continue
            source = path.read_bytes()
            result = subprocess.run(["ruff", "check", "--isolated", "--no-cache", "--fix", "--no-unsafe-fixes",
                                     "--select", "W291,W292,W293", "--stdin-filename", name, "-"],
                                    input=source, capture_output=True, timeout=10, cwd=root)
            if result.returncode:
                print(f"Ruff skipped {name}: {result.stderr[:200]!r}")
            elif result.stdout and result.stdout != source and path.read_bytes() == source:
                with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
                    temp = Path(stream.name)
                    stream.write(result.stdout)
                try:
                    temp.chmod(path.stat().st_mode & 0o777)
                    if path.read_bytes() != source:
                        continue
                    os.replace(temp, path)
                finally:
                    temp.unlink(missing_ok=True)
                print(f"Ruff cleaned whitespace in {name}")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"Ruff cleanup incomplete: {exc}")
