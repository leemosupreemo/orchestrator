"""Run the same pinned analyzers on both revisions. Only extra diagnostics fail."""
import argparse
from collections import Counter
import json
from pathlib import Path
import subprocess
import tarfile
import tempfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
BIN = HERE / "node_modules/.bin"


def report(root, command):
    result = subprocess.run(command, cwd=root, capture_output=True, text=True, timeout=300)
    if result.returncode not in (0, 1):
        raise RuntimeError(result.stderr or result.stdout[:800])
    data = json.loads(result.stdout)
    if result.returncode and not data:
        raise RuntimeError(f"{command[0]} failed without diagnostics")
    return data


def analyze(root, paths):
    findings = Counter()

    def add(tool, filename, rule, message):
        path = Path(filename).resolve().relative_to(root).as_posix()
        findings[tool, path, rule, message.replace(str(root), ".")] += 1

    files = [p for p in paths if (root / p).is_file() and not (root / p).is_symlink()]
    py = [p for p in files if p.endswith(".py")]
    js = [p for p in files if p.endswith((".js", ".mjs"))]
    if py:
        for row in report(root, ["ruff", "check", "--isolated", "--select", "F821,F823,F811,F401,E9",
                                 "--output-format=json", "--", *py]):
            add("Ruff", row["filename"], row["code"], row["message"])
        result = report(root, [BIN / "pyright", "--outputjson", "--pythonversion", "3.11", *py])
        for row in result["generalDiagnostics"]:
            if row["severity"] == "error":
                add("Pyright", row["file"], row.get("rule", "error"), row["message"])
    if js:
        for row in report(root, [BIN / "eslint", "--config", HERE / "eslint.config.mjs", "--format", "json", "--", *js]):
            for msg in row["messages"]:
                if msg["severity"] == 2:
                    add("ESLint", row["filePath"], msg["ruleId"] or "parse", msg["message"])
    return findings


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("base")
    base = parser.parse_args().base
    raw = subprocess.check_output(["git", "diff", "--name-only", "--no-renames", "-z", base, "--",
                                   "orchestrator", "tests", "scripts"], cwd=ROOT)
    paths = [p for p in raw.decode().split("\0") if p.endswith((".py", ".js", ".mjs"))]
    with tempfile.TemporaryDirectory() as folder:
        old = Path(folder).resolve()
        with tempfile.TemporaryFile() as stream:
            subprocess.run(["git", "archive", base], cwd=ROOT, stdout=stream, check=True)
            stream.seek(0)
            with tarfile.open(fileobj=stream) as archive:
                archive.extractall(old, filter="data")
        previous = analyze(old, paths)
        current = analyze(ROOT, paths)
    new = current - previous
    for (tool, path, rule, message), count in new.items():
        print(f"{path} {tool} {rule} ({count}): {message}")
    print(f"{len(paths)} source files, {new.total()} new diagnostics, {(current & previous).total()} existing")
    return int(bool(new))


if __name__ == "__main__":
    raise SystemExit(main())
