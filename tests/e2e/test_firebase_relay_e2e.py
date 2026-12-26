"""Hosted Firebase web-app & control-plane relay end-to-end test in real headless Chrome.

Runs the real static hosted web app (`index.html`, `account.js`, `app.js`) against:
  1. A local hosted/control-plane server serving static files plus `/cp/machines` and `/cp/machine/ticket`
     (issuing real HMAC-SHA256 tickets using the exact format `orchestrator.account.verify_ticket` expects), and
  2. A live `UIServer` backend on a separate origin (`127.0.0.1:<ui_port>`) verifying real cross-origin CORS,
     ticket auth (`/api/auth`), nonce replay protection, live state loading, online/offline computer listing,
     and disconnect/reconnect recovery.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import http.server
import json
import mimetypes
import os
import secrets
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "tests"), str(ROOT)]
import ui_gallery  # noqa: E402
from orchestrator import account, ux_review  # noqa: E402

STATIC_DIR = ROOT / "orchestrator" / "web" / "static"
CTYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".md": "text/markdown; charset=utf-8",
}
TEST_EMAIL = "owner@example.com"
MACHINE_ID = "mac-studio-e2e"
MACHINE_SECRET = "e2e-machine-secret-key-0123456789"


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _sign_ticket(machine_id: str, machine_secret: str, email: str, *, ttl: float = 120.0) -> str:
    claims = {
        "v": 1,
        "mid": machine_id,
        "email": email,
        "nonce": secrets.token_urlsafe(12),
        "exp": time.time() + ttl,
    }
    payload = _b64(json.dumps(claims, separators=(",", ":")).encode("utf-8"))
    sig = _b64(hmac.new(machine_secret.encode("utf-8"), payload.encode("ascii"), hashlib.sha256).digest())
    return f"{payload}.{sig}"


class _HostedControlPlaneServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = True
    request_queue_size = 128

    def __init__(self, addr: tuple[str, int], backend_url: str) -> None:
        self.backend_url = backend_url
        self.tickets_issued: list[str] = []
        self.machines_requests = 0
        self.online_reachable = True
        super().__init__(addr, _HostedHandler)


class _HostedHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: _HostedControlPlaneServer  # type: ignore[assignment]

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_json(self, code: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path == "/cp/machines":
            if not (self.headers.get("Authorization") or "").startswith("Bearer "):
                self._send_json(401, {"error": "Sign in first."})
                return
            self.server.machines_requests += 1
            now = time.time()
            self._send_json(200, {
                "machines": [
                    {
                        "id": MACHINE_ID,
                        "name": "Studio Mac",
                        "online": self.server.online_reachable,
                        "reachable": self.server.online_reachable,
                        "endpoint": self.server.backend_url,
                        "last_seen": now,
                        "api_version": 4,
                        "role": "dedicated",
                        "projects": [{"name": "Trips", "root": "/tmp/trips"}],
                    },
                    {
                        "id": "mac-mini-offline",
                        "name": "Closet Mac mini",
                        "online": False,
                        "reachable": False,
                        "endpoint": "",
                        "last_seen": now - 3600,
                        "api_version": 4,
                        "role": "background",
                        "projects": [],
                    },
                ],
                "invitations": [],
            })
            return

        rel = "index.html" if path in ("", "/") else path.lstrip("/")
        if rel.startswith("static/"):
            rel = rel[len("static/"):]
        target = (STATIC_DIR / rel).resolve()
        if not str(target).startswith(str(STATIC_DIR.resolve())) or not target.is_file():
            self.send_error(404)
            return
        data = target.read_bytes()
        ctype = CTYPES.get(target.suffix.lower()) or mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length).decode("utf-8") or "{}") if length else {}
        if path == "/cp/machine/ticket":
            if not (self.headers.get("Authorization") or "").startswith("Bearer "):
                self._send_json(401, {"error": "Sign in first."})
                return
            if body.get("machine_id") != MACHINE_ID:
                self._send_json(404, {"error": "Computer is offline."})
                return
            ticket = _sign_ticket(MACHINE_ID, MACHINE_SECRET, TEST_EMAIL)
            self.server.tickets_issued.append(ticket)
            self._send_json(200, {"endpoint": self.server.backend_url, "ticket": ticket})
            return
        self.send_error(404)


HOSTED_SHIM = f"""
window.__E2E_ERRORS__ = [];
window.addEventListener("error", (e) => window.__E2E_ERRORS__.push(`error: ${{e.message || e.error}}`));
window.addEventListener("unhandledrejection", (e) => window.__E2E_ERRORS__.push(`rejection: ${{e.reason?.message || String(e.reason || "rejection")}}`));

// Simulate hosted Firebase Hosting origin + Firebase Auth compat SDK before app.js initializes.
(() => {{
  let currentUser = null;
  const listeners = [];
  const authObj = {{
    get currentUser() {{ return currentUser; }},
    onAuthStateChanged(cb) {{
      listeners.push(cb);
      setTimeout(() => cb(currentUser), 0);
      return () => {{}};
    }},
    getRedirectResult: async () => ({{ user: null }}),
    signOut: async () => {{
      currentUser = null;
      listeners.forEach((cb) => cb(null));
    }},
  }};
  window.__e2eSignIn = () => {{
    currentUser = {{
      uid: "e2e-owner-uid",
      email: {json.dumps(TEST_EMAIL)},
      displayName: "E2E Owner",
      getIdToken: async () => "e2e-firebase-id-token",
    }};
    listeners.forEach((cb) => cb(currentUser));
  }};
  window.firebase = {{
    apps: [],
    initializeApp() {{ this.apps.push({{ name: "[DEFAULT]" }}); return this.apps[0]; }},
    auth() {{ return authObj; }},
  }};
  Object.defineProperty(window, "__E2E_FORCE_HOSTED__", {{ value: true }});
  // Patch Account.active as soon as account.js defines window.Account.
  let _accountVal;
  Object.defineProperty(window, "Account", {{
    configurable: true,
    get() {{ return _accountVal; }},
    set(v) {{
      if (v && typeof v === "object") {{
        v.active = () => true;
        v.isHosted = () => true;
      }}
      _accountVal = v;
    }},
  }});
}})();
"""


class HostedFirebaseRelayBrowserE2ETests(unittest.TestCase):
    """Real-Chrome verification of the hosted Firebase app + control-plane ticket relay + reconnect loop."""

    @classmethod
    def setUpClass(cls) -> None:
        browser = ux_review.find_browser()
        if not browser:
            if os.environ.get("CI"):
                raise AssertionError("Hosted relay browser E2E requires a browser in CI.")
            raise unittest.SkipTest("no Chrome, Chromium or Edge available")

        from orchestrator.web import server as ui

        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.addClassCleanup(tmp.cleanup)
        cls.user_state = Path(tmp.name) / "home"
        cls.project_root = Path(tmp.name) / "project"
        cls.runtime = cls.project_root / ".orchestrator"
        (cls.runtime / "jobs").mkdir(parents=True)
        (cls.project_root / "README.md").write_text("# Trips\n\nHosted E2E project.\n", encoding="utf-8")
        (cls.runtime / "project.json").write_text(json.dumps({
            "project_name": "Trips",
            "build_command": "python3 -c 'print(\"ok\")'",
            "test_command": "python3 -c 'print(\"ok\")'",
        }), encoding="utf-8")

        git = ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com"]
        subprocess.run([*git, "init", "-q"], cwd=cls.project_root, check=True)
        subprocess.run([*git, "add", "README.md"], cwd=cls.project_root, check=True)
        subprocess.run([*git, "commit", "-q", "-m", "Initial commit"], cwd=cls.project_root, check=True)

        (cls.runtime / "jobs" / "approve.json").write_text(
            json.dumps({"job_id": "approve", **ui_gallery.STATES["approve"]["job"]}),
            encoding="utf-8",
        )

        env_patch = patch.dict(os.environ, {"ORCHESTRATOR_USER_STATE_DIR": str(cls.user_state)})
        env_patch.start()
        cls.addClassCleanup(env_patch.stop)

        # Register the paired machine + allowed owner email so UIServer verifies real HMAC tickets.
        account.save_machine({
            "machine_id": MACHINE_ID,
            "machine_secret": MACHINE_SECRET,
            "owner_email": TEST_EMAIL,
            "name": "Studio Mac",
        })
        (cls.runtime / "config").mkdir(parents=True, exist_ok=True)
        (cls.runtime / "config" / "access.json").write_text(
            json.dumps({"allowed_emails": [TEST_EMAIL]}),
            encoding="utf-8",
        )

        cls.ui_server = ui.UIServer(("127.0.0.1", 0), cls.project_root, token="backend-owner-token")
        threading.Thread(target=cls.ui_server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        cls.addClassCleanup(cls.ui_server.server_close)
        cls.addClassCleanup(cls.ui_server.shutdown)
        cls.addClassCleanup(cls.ui_server.sessions.stop_all)

        cls.backend_url = f"http://127.0.0.1:{cls.ui_server.server_address[1]}"
        cls.cp_server = _HostedControlPlaneServer(("127.0.0.1", 0), cls.backend_url)
        threading.Thread(target=cls.cp_server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        cls.addClassCleanup(cls.cp_server.server_close)
        cls.addClassCleanup(cls.cp_server.shutdown)

        cls.chrome = ux_review.Browser(browser, str(Path(tmp.name) / "profile"), settle=0)
        cls.chrome.__enter__()
        cls.addClassCleanup(cls.chrome.__exit__)
        cls.cdp("Network.enable")
        cls.cdp("Network.setBlockedURLs", urls=["https://*"])
        cls.cdp("Emulation.setDeviceMetricsOverride", width=390, height=900, deviceScaleFactor=1, mobile=True)
        cls.cdp("Page.addScriptToEvaluateOnNewDocument", source=HOSTED_SHIM)
        cls.cdp("Page.navigate", url=f"http://127.0.0.1:{cls.cp_server.server_address[1]}/")
        cls.wait("document.readyState === 'complete' && typeof Account === 'object' && typeof state === 'object'")

    @classmethod
    def cdp(cls, method: str, **params: Any) -> Any:
        return cls.chrome.call(method, params, session=True)

    @classmethod
    def js(cls, expression: str) -> Any:
        return ui_gallery.run_js(cls.chrome, expression)

    @classmethod
    def wait(cls, condition: str, timeout: float = 20.0) -> None:
        deadline = time.time() + timeout
        while not cls.js(f"Boolean({condition})"):
            if time.time() > deadline:
                diag = cls.js("({signin: document.body.classList.contains('signin-gate'), account: typeof Account, project: typeof state !== 'undefined' ? state.project?.name : null, jobs: typeof state !== 'undefined' ? (state.jobs||[]).length : -1, errors: window.__E2E_ERRORS__, text: document.body.innerText.slice(0, 300)})")
                raise AssertionError(f"Timed out waiting for: {condition}. Diag: {diag!r}")
            time.sleep(0.05)

    def test_01_hosted_sign_in_gate_ticket_exchange_computer_menu_and_reconnect(self) -> None:
        """Signed-out hosted app shows sign-in gate; signing in exchanges a real HMAC ticket and connects to UIServer."""
        # 1. Signed-out state renders the sign-in gate cleanly.
        self.wait("typeof Account === 'object' && Account.active() === true && document.body.classList.contains('signin-gate')")

        # 2. Sign in via Firebase auth -> /cp/machines -> /cp/machine/ticket -> cross-origin POST /api/auth -> live /api/state.
        self.js("window.__e2eSignIn()")
        self.wait("!document.body.classList.contains('signin-gate') && state.project?.name === 'Trips'", timeout=25.0)
        self.assertGreaterEqual(self.cp_server.machines_requests, 1)
        self.assertGreaterEqual(len(self.cp_server.tickets_issued), 1)
        self.assertEqual(self.js("window.__E2E_ERRORS__ || []"), [])
        has_job = self.js("api('jobs').then((d) => (d.jobs || []).some((j) => j.id === 'approve'))")
        self.assertTrue(has_job, "Authenticated cross-origin /api/jobs should return the Trips approve job")

        # 3. Hosted computer switcher lists both the online Mac and the offline Mac.
        self.js("refreshState().catch(() => {})")
        self.wait("Boolean(document.querySelector('#computer-select option'))")
        options = self.js("[...document.querySelectorAll('#computer-select option')].map((o) => o.textContent.trim())")
        self.assertTrue(any("Studio Mac" in o for o in options), options)
        self.assertTrue(any("Closet Mac mini" in o and "offline" in o.lower() for o in options), options)

        # 4. Replay protection: submitting the already-redeemed ticket again to UIServer must be rejected with 401.
        used_ticket = self.cp_server.tickets_issued[0]
        replay_status = self.js(f"""(async () => {{
          const r = await fetch({json.dumps(self.backend_url + '/api/auth')}, {{
            method: 'POST',
            headers: {{ 'Content-Type': 'application/json', 'X-Orchestrator-UI': '1' }},
            body: JSON.stringify({{ ticket: {json.dumps(used_ticket)} }}),
          }});
          return r.status;
        }})()""")
        self.assertEqual(replay_status, 401, "Used hosted control-plane ticket nonce must not be reusable")

        # 5. Simulate connection outage (2 failed /api/state polls) -> hosted offline notice -> recovery clears it.
        self.js("""(() => {
          window.__origFetch = window.fetch;
          window.__dropBackend = true;
          window.fetch = function(url, opts) {
            if (window.__dropBackend && String(url).includes('/api/state')) {
              return Promise.reject(new TypeError('Failed to fetch'));
            }
            return window.__origFetch.apply(this, arguments);
          };
        })()""")
        self.js("refreshState().catch(() => {})")
        self.js("refreshState().catch(() => {})")
        self.wait("document.documentElement.hasAttribute('data-activity-offline')")
        self.assertIn("Lost the connection", self.js("document.body.innerText"))

        # Restore connectivity and confirm hosted app clears offline state cleanly.
        self.js("window.__dropBackend = false; window.fetch = window.__origFetch; refreshState().catch(() => {});")
        self.wait("!document.documentElement.hasAttribute('data-activity-offline')")


if __name__ == "__main__":
    unittest.main()
