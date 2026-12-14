"""Stand-ins for command-line tools, for tests that must not depend on what this computer has installed or signed in."""
from __future__ import annotations

import os
import tempfile
from pathlib import Path
from unittest import mock


def install(testcase, *names: str) -> None:
    """Put a stand-in for each tool first on PATH. It is found like the real one, and fails if anything runs it.
    Call before the test changes the environment itself: PATH and everything else are put back afterwards."""
    folder = tempfile.TemporaryDirectory(prefix="orchestrator-tools-")
    testcase.addCleanup(folder.cleanup)
    for name in names:
        tool = Path(folder.name) / name
        tool.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        tool.chmod(0o755)
    patcher = mock.patch.dict(os.environ, {"PATH": folder.name + os.pathsep + os.environ.get("PATH", "")})
    patcher.start()
    testcase.addCleanup(patcher.stop)
