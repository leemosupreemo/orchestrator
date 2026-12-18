"""What the hosted app may ask of Orchestrator on the same Mac: whether it is here, and to connect it to the account
signed in there.

A web page can only ask. Any account of this Mac can reach the port, and any local program can claim to be the hosted
app, so nothing changes until someone answers a box on the screen of whoever runs Orchestrator."""
from __future__ import annotations

import subprocess
import threading
from typing import Any, Callable, Mapping

from orchestrator import account

LOOPBACK_NAMES = {"127.0.0.1", "localhost", "[::1]"}
FORWARDED = ("CF-Connecting-IP", "X-Forwarded-For", "X-Forwarded-Host", "Forwarded")
ANSWER_SECONDS = 120


def from_this_mac(headers: Mapping[str, str], client: str, allowed_origins: set[str]) -> bool:
    """A request from the hosted app's page in a browser on this computer. A tunnel or proxy also connects from here,
    but names its own host or says who it forwards for."""
    host = (headers.get("Host") or "").lower()
    name = host.rsplit(":", 1)[0] if host.rsplit(":", 1)[-1].isdigit() else host
    return (client in ("127.0.0.1", "::1") and name in LOOPBACK_NAMES
            and not any(headers.get(header) for header in FORWARDED)
            and (headers.get("Origin") or "").rstrip("/") in allowed_origins)


def ask_on_this_mac(message: str) -> bool:
    """A box on this Mac's screen; no, closing it, no answer or no screen all mean no."""
    script = ('on run argv\n'
              'set answer to display dialog (item 1 of argv) with title "Orchestrator" buttons {"Cancel", "Connect"} '
              f'default button "Cancel" cancel button "Cancel" with icon caution giving up after {ANSWER_SECONDS}\n'
              'return button returned of answer\n'
              'end run')
    try:
        result = subprocess.run(["/usr/bin/osascript", "-e", script, message], capture_output=True, text=True,
                                timeout=ANSWER_SECONDS + 30)
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0 and result.stdout.strip() == "Connect"


class LocalPairing:
    """One connection at a time, started by the page and approved on the Mac."""

    def __init__(self, on_connected: Callable[[], Any] = lambda: None, ask: Callable[[str], bool] = ask_on_this_mac,
                 poll_every: float = 3.0):
        self._on_connected, self._ask, self._poll_every = on_connected, ask, poll_every
        self._lock = threading.Lock()
        self._state, self._code, self._error = "", "", ""
        self._ready = threading.Event()
        self._thread: threading.Thread | None = None

    def status(self) -> dict[str, Any]:
        """No email or anything else about whose it is: the page compares the id with its own account's computers."""
        machine = account.load_machine() or {}
        return {"orchestrator": True, "name": machine.get("name") or account.default_name(),
                "machine_id": machine.get("machine_id"), "pairing": self._state, "error": self._error}

    def start(self, wait: float = 35) -> dict[str, str]:
        """Ask for a code for the page to confirm. Asking again while one waits returns the same code."""
        with self._lock:
            if self._state == "approving":
                raise account.AccountError("Answer the question on your Mac first.", 409)
            if self._state not in ("starting", "waiting"):
                self._state, self._code, self._error = "starting", "", ""
                self._ready = threading.Event()
                self._thread = threading.Thread(target=self._run, args=(self._ready,), daemon=True, name="local-pairing")
                self._thread.start()
            ready = self._ready
        ready.wait(wait)
        if not self._code:
            raise account.AccountError(self._error or "Couldn't start connecting. Try again.", 502)
        return {"code": self._code}

    def _run(self, ready: threading.Event) -> None:
        previous = account.load_machine()

        def waiting(code: str) -> None:
            self._code, self._state = code, "waiting"
            ready.set()

        def approve(email: str) -> bool:
            self._state = "approving"
            if previous:
                return self._ask(
                    f"Allow access to this computer?\n\n{email} would like to access this Mac's projects, "
                    f"view jobs and run work on it.\n\n{previous.get('owner_email')} remains connected."
                )
            return self._ask(
                f"Connect this Mac to {email}?\n\nThat account can open this Mac's projects, jobs and "
                f"logs, and run work on it."
            )

        options: dict[str, Any] = {"out": lambda _: None, "on_code": waiting, "approve": approve, "poll_every": self._poll_every}
        try:
            if previous:
                account.authorize_secondary_account(previous, **options)
            else:
                account.connect(**options)
            self._state = "connected"
            self._on_connected()
        except account.ConnectionDeclined as exc:
            self._state, self._error = "declined", str(exc)
        except Exception as exc:  # said on the page; the pairing that was here stays
            self._state, self._error = "failed", str(exc)
        finally:
            ready.set()
