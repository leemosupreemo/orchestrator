#!/usr/bin/env python3
"""Run a model command in this process group while its caller holds a pipe open."""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading


def main() -> int:
    parent_pipe = int(sys.argv[1])
    command = sys.argv[2]

    def watch_parent() -> None:
        try:
            while os.read(parent_pipe, 1):
                pass
        except OSError:
            pass  # the caller cannot be monitored, so stop the call
        # The caller died or abandoned the call. This supervisor is the
        # process-group leader, so the model and its ordinary children die too.
        os.killpg(os.getpgrp(), signal.SIGKILL)

    threading.Thread(target=watch_parent, daemon=True).start()
    child = subprocess.Popen(command, shell=True, executable="/bin/bash")
    return child.wait()


if __name__ == "__main__":
    sys.exit(main())
