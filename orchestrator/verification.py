"""Local baseline measurements for independent verification checks."""
from __future__ import annotations

import hashlib
import json
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any
from uuid import uuid4

from orchestrator import test_commands


def command_digest(command: test_commands.ExtraTestCommand) -> str:
    definition = json.dumps(asdict(command), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(definition.encode()).hexdigest()


def observe(
    commands: list[test_commands.ExtraTestCommand], root: Path, out_dir: Path, job_id: str,
) -> list[dict[str, Any]]:
    """Run the normal local sequence and time the opted-in pair separately."""
    invocation_id = uuid4().hex
    checks: list[dict[str, Any]] = []
    pair_started = 0.0
    elapsed = 0.0

    def run(command: test_commands.ExtraTestCommand, root: Path) -> dict[str, Any]:
        nonlocal pair_started, elapsed
        if command.parallel_verify and not checks:
            pair_started = time.monotonic()
        result = test_commands.run_one(command, root)
        if command.parallel_verify:
            checks.append({
                "name": command.name,
                "digest": command_digest(command),
                **{key: result[key] for key in ("status", "seconds", "attempts", "flaky", "reason") if key in result},
            })
            elapsed = time.monotonic() - pair_started
        return result

    results = test_commands.run_all(commands, root, out_dir, run_command=run)
    directory = out_dir / "verification"
    try:
        directory.mkdir(exist_ok=True)
        record = {"job_id": job_id, "invocation_id": invocation_id, "mode": "observe",
                  "checks": checks, "elapsed_seconds": round(elapsed, 3)}
        temporary = directory / f"{invocation_id}.tmp"
        temporary.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
        temporary.replace(directory / f"{invocation_id}.json")
    except OSError as exc:
        print(f"      - Warning: unable to save verification measurements: {exc}")
    return results


MAX_TIMINGS = 20  # recent samples kept per machine and check


def calibrate(runtime: Path, machine: str, commands: list[test_commands.ExtraTestCommand], results: list[dict[str, Any]],
              setup_seconds: list[float] | None = None) -> None:
    """Add what just ran to `config/verification-timings.json`, so placement estimates come from measurements instead of
    numbers entered by hand: each check's seconds under `machine` and its definition's digest, and, for a helper, how
    long preparing its copy and the round trip took (`setup`). Blocked or skipped checks teach nothing. Never raises."""
    import fcntl
    import os
    import tempfile
    try:
        by_name = {c.name: command_digest(c) for c in commands if c.parallel_verify}
        samples = [(by_name[r["name"]], float(r["seconds"])) for r in results
                   if r.get("name") in by_name and r.get("status") in ("passed", "failed") and isinstance(r.get("seconds"), (int, float))]
        if not samples and not setup_seconds:
            return
        path = runtime / "config" / "verification-timings.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path.with_suffix(".lock"), "a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                data = {}
            data = data if isinstance(data, dict) else {}
            row = data.get(machine) if isinstance(data.get(machine), dict) else {}
            for key, value in samples + [("setup", s) for s in setup_seconds or [] if s >= 0]:
                row[key] = ([v for v in row.get(key) or [] if isinstance(v, (int, float))] + [round(value, 3)])[-MAX_TIMINGS:]
            data[machine] = row
            fd, temporary = tempfile.mkstemp(prefix="timings-", dir=path.parent)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(data, stream, indent=2)
            os.replace(temporary, path)
    except Exception:
        pass
