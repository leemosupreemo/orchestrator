"""The shell command that runs an Orchestrator module on another computer over SSH.

An SSH shell is not the shell Orchestrator runs in there: its `python3` may be an old system one (macOS ships 3.9 at
/usr/bin/python3) and Orchestrator's code isn't on its path. So the command names the machine's own Python (`python`
in its machines.json entry, else `python3`) and puts Orchestrator's code first on PYTHONPATH (`orchestrator_package_path`,
else ~/.orchestrator/package, where `orchestrator worker-install` puts it).
"""
from __future__ import annotations

import shlex
from collections.abc import Mapping

DEFAULT_PACKAGE_PATH = "~/.orchestrator/package"


def _path(value: str) -> str:
    return "$HOME/" + shlex.quote(value[2:]) if value.startswith("~/") else shlex.quote(value)


def python_module(machine: Mapping[str, object], module: str, *args: str) -> str:
    package = str(machine.get("orchestrator_package_path") or DEFAULT_PACKAGE_PATH)
    python = shlex.quote(str(machine.get("python") or "python3"))
    return " ".join([f"PYTHONPATH={_path(package)}:$PYTHONPATH", python, "-m", shlex.quote(module), *map(shlex.quote, args)])
