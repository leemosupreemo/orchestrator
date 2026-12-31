"""UX and design review: a checklist pass over the product's screens.

Two scopes share one checklist (`prompts/ux_reviewer.md`):

- a **product pass** looks at every configured screen, at phone and desktop widths, light and dark;
- a **change review** runs after a job whose diff touches the interface, and looks only at what it changed.

Screens are captured with a headless Chrome for web projects (`ui_review` in `.orchestrator/project.json`), the
iOS simulator check, an Android emulator or a Mac app (ux_native.py); with none, the review works from the code alone and says so. The model's answer is
normalised here so the web UI can rely on its shape. Findings are prompts to look, not gates: a job is never blocked.
"""
from __future__ import annotations

import base64
import fnmatch
import hashlib
import json
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any

CHECKLIST = {
    "ux": ["ux.status", "ux.words", "ux.consistent-names", "ux.one-primary", "ux.no-duplicate-actions", "ux.disclosure",
           "ux.grouping", "ux.one-home", "ux.wayfinding", "ux.back", "ux.mobile-nav", "ux.empty-states", "ux.errors", "ux.decision-context", "ux.menus", "ux.no-terminal", "ux.destructive",
           "ux.forms", "ux.recognition", "ux.say-once", "ux.action-labels", "ux.long-content", "ux.counts", "ux.control-semantics"],
    "design": ["design.hierarchy", "design.tokens", "design.spacing", "design.alignment", "design.sizing",
               "design.consistency", "design.section-headers", "design.header-anatomy", "design.fields",
               "design.native-controls", "design.overlap", "design.responsive", "design.contrast", "design.dark-mode",
               "design.motion", "design.focus"],
}
CHECK_IDS = {i for ids in CHECKLIST.values() for i in ids}
# Behaviour and usability defects only; how something merely looks stays advice.
CORRECTABLE_UX_ITEMS = frozenset({
    "ux.control-semantics", "ux.say-once", "ux.action-labels", "ux.grouping",
    "ux.no-duplicate-actions", "ux.one-primary", "ux.errors", "ux.empty-states",
    "ux.forms", "ux.destructive", "ux.status", "ux.words", "ux.menus",
    "design.focus", "design.overlap", "design.spacing",
})
MIN_SEVERITY = {"design.spacing": 3}  # uneven spacing matters only when it gets in the way of reading


# The interaction states a capture plan can name. A change names only the ones it introduces or materially affects.
STATES = ("default", "loading", "empty", "error", "disabled", "success", "modal", "confirmation", "navigation")
STATE_ALIASES = {"in progress": "loading", "in-progress": "loading", "progress": "loading", "unavailable": "disabled",
                 "completion": "success", "complete": "success", "dialog": "modal", "transition": "navigation"}
_CAPTURE_PREFIX = re.compile(r"^\d{8}-\d{6}-\d{6}-")


def state_name(value: Any) -> str:
    """A capture or finding state in the shared vocabulary; "" when it names none of them."""
    text = str(value or "").strip().lower()
    text = STATE_ALIASES.get(text, text)
    return text if text in STATES else ""


def evidence_current(shot: dict[str, Any], revision: str) -> bool:
    """Does this capture show the revision under review? A capture of another revision, an unclean working tree or an
    app whose revision is unknown cannot verify the change; it is context at best."""
    seen = str(shot.get("revision") or "")
    return bool(revision) and seen == revision


def _shot_names(shot: dict[str, Any]) -> set[str]:
    name = str(shot.get("file") or "")
    return {n for n in (name, _CAPTURE_PREFIX.sub("", name)) if n}


# What a finding rests on depends on what it claims. How something looks needs a capture that shows it; how something behaves needs
# the changed code that does it, or a capture of the state where it happens. A test name proves nothing: its result is not here.
VISUAL_ITEMS = frozenset({"ux.grouping", "ux.one-primary", "design.overlap", "design.spacing"})


def finding_evidence(f: dict[str, Any], record: dict[str, Any], revision: str = "", root: Path | None = None) -> dict[str, list[str]]:
    """The parts of a finding's `evidence` that check out against this review's own artifacts, by kind: `screens` are captures of
    the reviewed revision showing the state the finding is about, `code` are lines in files this change touched. Whatever else is
    cited (another revision or state, untouched code, a test) is not evidence."""
    text, state = str(f.get("evidence") or ""), state_name(f.get("state"))
    if not text.strip() or not state:
        return {"screens": [], "code": []}
    screens = [name for shot in record.get("screen_list") or []
               if isinstance(shot, dict) and evidence_current(shot, revision) and (state_name(shot.get("state")) or "default") == state
               for name in sorted(_shot_names(shot)) if name in text][:3]
    changed = set(record.get("files") or [])
    code = []
    for ref, line in re.findall(r"([\w./@-]+\.[A-Za-z0-9]{1,6})(?::(\d+))?", text):
        if ref not in changed:
            continue
        if line and root is not None:  # a line that is not in the file points at nothing
            try:
                if int(line) > len((Path(root) / ref).read_text(encoding="utf-8", errors="replace").splitlines()):
                    continue
            except OSError:
                pass
        code.append(ref)
    return {"screens": screens, "code": list(dict.fromkeys(code))}


def correctable_ux_findings(job: dict[str, Any] | None, revision: str = "", root: Path | None = None) -> list[dict[str, Any]]:
    """The UX findings that may start a bounded correction. A finding is material when it names the screen, element and state,
    shows a concrete problem with a user-facing consequence and a smallest fix, and its evidence fits its claim (a look needs a
    capture of that state in the revision under review; behavior needs the changed code or such a capture). A severity alone never
    qualifies. Findings recorded for another revision are stale and never correct anything."""
    ux = (job or {}).get("ux_review")
    if not isinstance(ux, dict):
        return []
    if revision and ux.get("revision") != revision:
        return []
    out: list[dict[str, Any]] = []
    for f in ux.get("findings") or []:
        if not isinstance(f, dict) or f.get("item") not in CORRECTABLE_UX_ITEMS:
            continue
        try:
            if int(f.get("severity") or 0) < MIN_SEVERITY.get(f["item"], 2):
                continue
        except (TypeError, ValueError):
            continue
        if not all(str(f.get(k) or "").strip() for k in ("screen", "element", "problem", "consequence", "fix")):
            continue
        proof = finding_evidence(f, ux, revision, root)
        if not (proof["screens"] if f["item"] in VISUAL_ITEMS else proof["screens"] or proof["code"]):
            continue
        out.append(f)
    return out


STATUSES = ("pass", "fail", "partial", "n/a")
DEFAULT_WIDTHS = (390, 1440)
VIEWPORT_HEIGHT = {True: 844, False: 900}  # phone, wider
MAX_DIFF_CHARS = 60_000
MAX_CONVENTIONS_CHARS = 12_000

# What counts as interface code. Script files only count inside folders that usually hold UI.
UI_EXTS = {".html", ".htm", ".css", ".scss", ".sass", ".less", ".jsx", ".tsx", ".vue", ".svelte", ".astro",
           ".xib", ".storyboard", ".xaml"}
SCRIPT_EXTS = {".js", ".ts", ".mjs", ".dart", ".kt"}
IMAGE_EXTS = {".svg", ".png", ".jpg", ".jpeg", ".webp", ".gif"}
UI_DIRS = {"static", "public", "components", "pages", "views", "screens", "ui", "web", "frontend", "app", "routes",
           "layouts", "styles", "templates", "widgets"}
SWIFT_UI = re.compile(r"(View|Screen|Cell|Controller|Sheet|Modal|App)\.swift$")


def frontend_files(paths: list[str], extra_globs: list[str] | None = None) -> list[str]:
    """The changed files that render the interface. `extra_globs` (from `ui_review.paths`) always count."""
    out = []
    for path in paths:
        p = PurePosixPath(path)
        parts = {part.lower() for part in p.parts[:-1]}
        if (p.suffix.lower() in UI_EXTS
                or (p.suffix.lower() in SCRIPT_EXTS and parts & UI_DIRS)
                or (p.suffix.lower() in IMAGE_EXTS and parts & (UI_DIRS | {"assets", "images"}))
                or (p.suffix == ".swift" and (SWIFT_UI.search(p.name) or parts & {"views", "ui", "screens"}))
                or any(fnmatch.fnmatch(path, g) for g in extra_globs or [])):
            out.append(path)
    return out


URL_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://\S*$")


class ConfigError(ValueError):
    pass


def settings(project: dict[str, Any]) -> dict[str, Any]:
    """`ui_review` from project.json with defaults filled in. Raises ConfigError for values that can't work."""
    raw = project.get("ui_review") or {}
    if not isinstance(raw, dict):
        raise ConfigError("ui_review must be an object.")
    url = str(raw.get("url") or "").strip()
    if url and not re.match(r"^https?://", url):
        raise ConfigError("ui_review.url must start with http:// or https://.")
    routes = raw.get("routes") or ["/"]
    if not isinstance(routes, list) or not all(isinstance(r, str) and r.strip() for r in routes):
        raise ConfigError("ui_review.routes must be a list of paths, like [\"/\", \"/settings\"].")
    widths = raw.get("widths") or list(DEFAULT_WIDTHS)
    if not isinstance(widths, list) or not all(isinstance(w, int) and 320 <= w <= 2560 for w in widths):
        raise ConfigError("ui_review.widths must be a list of pixel widths between 320 and 2560.")
    paths = raw.get("paths") or []
    if not isinstance(paths, list) or not all(isinstance(g, str) for g in paths):
        raise ConfigError("ui_review.paths must be a list of file patterns.")
    return {"url": url, "start_command": str(raw.get("start_command") or "").strip(), "routes": [r.strip() for r in routes][:40],
            "widths": widths[:4], "dark_mode": raw.get("dark_mode", True) is not False, "simulator": bool(raw.get("simulator")),
            "simulator_screens": _deep_links(raw.get("simulator_screens"), "ui_review.simulator_screens"),
            "android": _android(raw.get("android")), "macos": _macos(raw.get("macos")), "capture": _capture(raw.get("capture")),
            "paths": paths, "conventions": str(raw.get("conventions") or "").strip(),
            "review_changes": raw.get("review_changes", True) is not False}


def has_screens(cfg: dict[str, Any]) -> bool:
    """Is anything set up to screenshot: a web address, the iOS simulator, an Android app, a Mac app or the project's own command?"""
    return bool(cfg["url"] or cfg["simulator"] or cfg["android"] or cfg["macos"] or cfg.get("capture"))


def _deep_links(value: Any, name: str) -> list[str]:
    value = value or []
    if not isinstance(value, list) or not all(isinstance(v, str) and URL_SCHEME.match(v.strip()) for v in value):
        raise ConfigError(f"{name} must be a list of links that open screens in the app, like myapp://settings.")
    return [v.strip() for v in value][:20]


def _text(raw: dict[str, Any], key: str, name: str) -> str:
    value = raw.get(key) or ""
    if not isinstance(value, str):
        raise ConfigError(f"{name}.{key} must be text.")
    return value.strip()


def _android(raw: Any) -> dict[str, Any] | None:
    if not raw:
        return None
    if not isinstance(raw, dict):
        raise ConfigError("ui_review.android must be an object.")
    package = _text(raw, "package", "ui_review.android")
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_]*)+", package):
        raise ConfigError("ui_review.android.package is the app's id, like com.example.app.")
    return {"package": package, "apk": _text(raw, "apk", "ui_review.android"), "avd": _text(raw, "avd", "ui_review.android"),
            "build_command": _text(raw, "build_command", "ui_review.android"),
            "screens": _deep_links(raw.get("screens"), "ui_review.android.screens")}


CAPTURE_TIMEOUT = (10, 3600)   # seconds a project's capture command may run: the least that can work, the most worth waiting
CAPTURE_DEFAULT_TIMEOUT = 900


def _capture(raw: Any) -> dict[str, Any] | None:
    """`ui_review.capture`: a command the project supplies for screens Orchestrator can't take itself (a game engine, a desktop
    toolkit, a hardware rig). It runs in the project folder and writes images into $ORCHESTRATOR_CAPTURE_DIR."""
    if not raw:
        return None
    if not isinstance(raw, dict):
        raise ConfigError("ui_review.capture must be an object with a command.")
    command = _text(raw, "command", "ui_review.capture")
    if not command or len(command) > 2000:
        raise ConfigError("ui_review.capture.command is the command that writes the screenshots, up to 2000 characters.")
    timeout = raw.get("timeout", CAPTURE_DEFAULT_TIMEOUT)
    low, high = CAPTURE_TIMEOUT
    if isinstance(timeout, bool) or not isinstance(timeout, int) or not low <= timeout <= high:
        raise ConfigError(f"ui_review.capture.timeout is the seconds it may run, between {low} and {high}.")
    return {"command": command, "timeout": timeout}


def _macos(raw: Any) -> dict[str, Any] | None:
    if not raw:
        return None
    if not isinstance(raw, dict):
        raise ConfigError("ui_review.macos must be an object.")
    app = _text(raw, "app", "ui_review.macos")
    if not app.endswith(".app"):
        raise ConfigError("ui_review.macos.app is the path to the built app, ending in .app.")
    return {"app": app, "build_command": _text(raw, "build_command", "ui_review.macos")}


def conventions_text(root: Path, configured: str = "") -> tuple[str, str]:
    """(path, text) of the project's own UI rules: the configured file, else a likely-named doc. ("", "") if none."""
    candidates = [configured] if configured else []
    candidates += sorted(str(p.relative_to(root)) for pattern in ("docs/*ui*convention*.md", "docs/*design-system*.md",
                                                                   "docs/*style-guide*.md", "DESIGN.md")
                         for p in root.glob(pattern))
    for rel in candidates:
        path = (root / rel).resolve()
        if path.is_file() and path.is_relative_to(root.resolve()):
            return rel, path.read_text(encoding="utf-8", errors="replace")[:MAX_CONVENTIONS_CHARS]
    return "", ""


def screen_url(base: str, route: str) -> str:
    route = route.strip()
    if route.startswith(("http://", "https://")):
        return route
    return base.rstrip("/") + ("" if route.startswith(("/", "#", "?")) else "/") + route


def shot_name(route: str, width: int, dark: bool) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", route.lower()).strip("-") or "home"
    return f"{slug[:50]}-{width}-{'dark' if dark else 'light'}.png"


def capture_plan(cfg: dict[str, Any], manifest: dict[str, Any]) -> dict[str, Any]:
    """Merge a builder's changed-screen inventory with configured baseline pages."""
    if not isinstance(manifest, dict):
        raise ConfigError("ux-screens.json must be an object.")
    routes, screens = manifest.get("routes", []), manifest.get("screens", [])
    relative = lambda route: isinstance(route, str) and route.startswith(("/", "#", "?")) and not route.startswith("//")
    if not isinstance(routes, list) or len(routes) > 40 or not all(relative(r) for r in routes):
        raise ConfigError("Capture routes must be paths in the configured app, such as /settings or #/settings.")
    if not isinstance(screens, list) or len(screens) > 40:
        raise ConfigError("A capture plan can contain up to 40 screen states.")
    if not isinstance(manifest.get("notes", []), list) or not all(isinstance(note, str) for note in manifest.get("notes", [])):
        raise ConfigError("Capture notes must be a list of explanations for states that need manual review.")
    clean = []
    for screen in screens:
        if not isinstance(screen, dict) or not relative(screen.get("route")):
            raise ConfigError("Each capture screen needs a route in the configured app.")
        actions = screen.get("actions", [])
        if not isinstance(actions, list) or len(actions) > 10:
            raise ConfigError("Each screen can contain up to 10 click or fill steps.")
        for action in actions:
            if not isinstance(action, dict) or not (set(action) == {"click"} or set(action) == {"fill", "value"}):
                raise ConfigError("Capture actions support click selectors or fill selectors with a value.")
            if not all(isinstance(v, str) and len(v) <= 2000 for v in action.values()):
                raise ConfigError("Capture selectors and values must be short strings.")
        if screen.get("state") not in (None, "") and not state_name(screen.get("state")):
            raise ConfigError(f"A capture state must be one of: {', '.join(STATES)}.")
        clean.append({"route": screen["route"], "name": str(screen.get("name") or screen["route"])[:150], "actions": actions,
                      "state": state_name(screen.get("state"))})
    combined = list(dict.fromkeys([*cfg["routes"], *routes]))
    if len(combined) > 40:
        raise ConfigError("Configured pages and capture routes exceed the 40-page limit.")
    return {**cfg, "routes": combined, "scenarios": clean}


def find_browser() -> str | None:
    """A Chrome-family browser for headless screenshots: ORCHESTRATOR_BROWSER, then the usual places."""
    configured = os.environ.get("ORCHESTRATOR_BROWSER")
    if configured and Path(configured).exists():
        return configured
    for app in ("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                "/Applications/Chromium.app/Contents/MacOS/Chromium",
                "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"):
        if Path(app).exists():
            return app
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "microsoft-edge"):
        found = shutil.which(name)
        if found:
            return found
    return None


def reachable(url: str, timeout: float = 3.0) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout):  # noqa: S310 (a local dev URL from project.json)
            return True
    except urllib.error.HTTPError:
        return True  # it answered; a 401 or 404 still means the app is up
    except (urllib.error.URLError, OSError, ValueError):
        return False


def capture_web(root: Path, cfg: dict[str, Any], out_dir: Path, *, widths: list[int] | None = None,
                dark: bool | None = None, routes: list[str] | None = None, log=print) -> tuple[list[dict[str, Any]], str]:
    """Screenshot each route at each width (and in dark mode). Returns (shots, problem); problem is "" when it worked.
    Starts `start_command` if the URL isn't answering, and stops it afterwards."""
    base = os.path.expandvars(cfg["url"])  # so a token can come from the environment, not project.json
    browser = find_browser()
    if not browser:
        return [], "No Chrome, Chromium or Edge found for screenshots. Install one, or set ORCHESTRATOR_BROWSER."
    started = None
    if not reachable(base):
        if not cfg["start_command"]:
            return [], f"{cfg['url']} isn't answering. Start the app, or set ui_review.start_command."
        log(f"Starting the app: {cfg['start_command']}")
        started = subprocess.Popen(cfg["start_command"], cwd=root, shell=True, start_new_session=True,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.time() + 90
        while time.time() < deadline and not reachable(base):
            time.sleep(2)
        if not reachable(base):
            _stop(started)
            return [], f"Started the app, but {cfg['url']} still isn't answering after 90 seconds."
    shots, failures = [], []
    out_dir.mkdir(parents=True, exist_ok=True)
    schemes = [False, True] if (cfg["dark_mode"] if dark is None else dark) else [False]
    try:
        with tempfile.TemporaryDirectory(prefix="ux-review-browser-") as profile, Browser(browser, profile) as page:
            targets = [{"route": r} for r in routes or cfg["routes"]] + cfg.get("scenarios", [])
            targets = {json.dumps(screen, sort_keys=True): screen for screen in targets}.values()
            for screen in targets:
                route = screen["route"]
                for width in dict.fromkeys(widths or cfg["widths"]):
                    for is_dark in schemes:
                        suffix = "--" + hashlib.sha256(json.dumps(screen, sort_keys=True).encode()).hexdigest()[:12]
                        target = out_dir / (shot_name(route, width, is_dark).removesuffix(".png") + suffix + ".png")
                        try:
                            target.write_bytes(page.screenshot(screen_url(base, route), width, is_dark, actions=screen.get("actions")))
                            shots.append({"file": target.name, "route": route, "name": screen.get("name", ""), "state": screen.get("state", ""),
                                          "width": width, "dark": is_dark})
                            log(f"  captured {route} at {width}px{' dark' if is_dark else ''}")
                        except BrowserError as exc:
                            failures.append(f"{screen.get('name') or route} at {width}px{' dark' if is_dark else ''}")
                            log(f"  couldn't capture {route} at {width}px: {exc}")
    except BrowserError as exc:
        return shots, f"The browser couldn't be driven: {exc}"
    finally:
        if started:
            _stop(started)
    return shots, ("Missing screenshots: " + ", ".join(failures)) if failures else "" if shots else "The browser ran but saved no screenshots."


def _stop(process: subprocess.Popen) -> None:
    try:
        os.killpg(process.pid, signal.SIGTERM)
        process.wait(timeout=10)
    except (ProcessLookupError, subprocess.TimeoutExpired, PermissionError):
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


class BrowserError(RuntimeError):
    pass


# A real tap presses before it clicks, and some controls act on the press alone.
PRESS = ("for (const type of ['pointerdown', 'mousedown', 'pointerup', 'mouseup']) element.dispatchEvent(new (type.startsWith('pointer') "
         "? PointerEvent : MouseEvent)(type, {bubbles: true, cancelable: true, composed: true, button: 0, "
         "buttons: type.endsWith('down') ? 1 : 0, ...(type.startsWith('pointer') ? {pointerId: 1, isPrimary: true, pointerType: 'mouse'} : {})})); "
         "element.click();")


class Browser:
    """Headless Chrome driven over the DevTools protocol on a pipe (fds 3 and 4): real phone viewports through
    device emulation (a desktop window can't be narrower than about 500 px), and dark mode through the
    `prefers-color-scheme` media feature. Standard library only; one browser for every screenshot."""

    def __init__(self, executable: str, profile: str, settle: float = 2.5) -> None:
        self.executable, self.profile, self.settle = executable, profile, settle
        self._id, self._buffer = 0, b""

    def __enter__(self) -> "Browser":
        to_chrome_r, self._to_chrome = os.pipe()
        self._from_chrome, from_chrome_w = os.pipe()

        args = ["--headless=new", "--remote-debugging-pipe", "--disable-gpu", "--hide-scrollbars", "--no-first-run",
                "--no-default-browser-check", f"--user-data-dir={self.profile}", "about:blank"]
        # Chrome reads commands on fd 3 and writes replies on fd 4, so our pipe ends move onto those numbers first. Not with a shell: Linux's
        # sh can't name a file descriptor above 9, which ours are once this process has a few files open.
        move = ("import fcntl, os, sys; r, w = (fcntl.fcntl(int(n), fcntl.F_DUPFD_CLOEXEC, 10) for n in sys.argv[1:3]); "
                "os.dup2(r, 3); os.dup2(w, 4); os.execvp(sys.argv[3], sys.argv[3:])")
        self.process = subprocess.Popen(
            [sys.executable, "-I", "-c", move, str(to_chrome_r), str(from_chrome_w), self.executable, *args],
            pass_fds=(to_chrome_r, from_chrome_w), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        os.close(to_chrome_r)
        os.close(from_chrome_w)
        target = self.call("Target.createTarget", {"url": "about:blank"})["targetId"]
        self.session = self.call("Target.attachToTarget", {"targetId": target, "flatten": True})["sessionId"]
        self.call("Page.enable", session=True)
        return self

    def __exit__(self, *exc: object) -> None:
        try:
            self.call("Browser.close", timeout=5)
        except BrowserError:
            pass
        for fd in (self._to_chrome, self._from_chrome):
            try:
                os.close(fd)
            except OSError:
                pass
        if self.process.poll() is None:
            _stop(self.process)

    def call(self, method: str, params: dict[str, Any] | None = None, *, session: bool = False, timeout: float = 30) -> dict[str, Any]:
        self._id += 1
        message = {"id": self._id, "method": method, "params": params or {}}
        if session:
            message["sessionId"] = self.session
        try:
            os.write(self._to_chrome, json.dumps(message).encode() + b"\0")
        except OSError as exc:
            raise BrowserError(f"{method}: {exc}") from exc
        deadline = time.time() + timeout
        while True:
            while b"\0" not in self._buffer:
                remaining = deadline - time.time()
                if remaining <= 0 or not select.select([self._from_chrome], [], [], remaining)[0]:
                    raise BrowserError(f"{method} timed out")
                chunk = os.read(self._from_chrome, 1 << 20)
                if not chunk:
                    raise BrowserError("the browser closed")
                self._buffer += chunk
            raw, self._buffer = self._buffer.split(b"\0", 1)
            reply = json.loads(raw)
            if reply.get("id") == self._id:
                if "error" in reply:
                    raise BrowserError(f"{method}: {reply['error'].get('message')}")
                return reply.get("result") or {}

    def screenshot(self, url: str, width: int, dark: bool, *, actions: list[dict] | None = None) -> bytes:
        phone = width < 700
        self.call("Emulation.setDeviceMetricsOverride", {"width": width, "height": VIEWPORT_HEIGHT[phone],
                                                         "deviceScaleFactor": 2 if phone else 1, "mobile": phone}, session=True)
        self.call("Emulation.setEmulatedMedia", {"features": [{"name": "prefers-color-scheme", "value": "dark" if dark else "light"}]}, session=True)
        navigation = self.call("Page.navigate", {"url": url}, session=True)
        if navigation.get("errorText"):
            raise BrowserError(f"Navigation failed: {navigation['errorText']}")
        time.sleep(self.settle)  # single-page apps render after load; give them a moment
        for action in actions or []:
            selector = action.get("click") or action.get("fill")
            operation = PRESS if "click" in action else f"Object.getOwnPropertyDescriptor(element instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype, 'value').set.call(element, {json.dumps(action['value'])}); element.dispatchEvent(new Event('input', {{bubbles:true}})); element.dispatchEvent(new Event('change', {{bubbles:true}}));"
            expression = f"(() => {{ const element = document.querySelector({json.dumps(selector)}); if (!element) throw new Error('Capture element not found'); {operation} return true; }})()"
            response = self.call("Runtime.evaluate", {"expression": expression, "returnByValue": True}, session=True)
            if response.get("exceptionDetails"):
                raise BrowserError("A capture interaction failed; check the screen's click/fill selectors.")
            time.sleep(self.settle)
        data = self.call("Page.captureScreenshot", {"format": "png"}, session=True, timeout=60).get("data")
        if not data:
            raise BrowserError("no image came back")
        return base64.b64decode(data)


def shot_label(shot: dict[str, Any]) -> str:
    """What a capture shows, for the reviewer: route, width, theme, the state it was driven into, and before or after."""
    parts = [str(shot.get("route") or ""), f"{shot['width']} px" if shot.get("width") else ""]
    if shot.get("dark"):
        parts.append("dark")
    if shot.get("state"):
        parts.append(f"{shot['state']} state")
    if shot.get("phase") == "before":
        parts.append("BEFORE the change" + (f", revision {str(shot['revision'])[:7]}" if shot.get("revision") else ""))
    elif shot.get("revision"):
        parts.append(f"revision {str(shot['revision'])[:7]}")
    return ", ".join(p for p in parts if p)


def build_prompt(checklist: str, *, scope: str, ask: str, conventions: tuple[str, str], shots: list[dict[str, Any]],
                 shot_dir: Path | None, code: str, limits: list[str]) -> str:
    shot_lines = "\n".join(f"- {shot_dir / s['file']} ({shot_label(s)})" for s in shots) if shots and shot_dir else "None."
    from orchestrator import design_system  # here: design_system builds on this module
    conv_path, conv_text = conventions
    return f"""{checklist}

## UX defaults

The shared practice behind planning and building. It fills gaps only; the request, supplied designs and the project's
own conventions win.

{design_system.ux_defaults()}

## Scope

{scope}

## What was asked for

{ask or "Not stated."}

## Screenshots (open each file)

{shot_lines}

## The project's own UI conventions{f" ({conv_path})" if conv_path else ""}

{conv_text or "None written down; use the checklist."}

## Interface code

{code or "Not included; read the interface files in this repository as needed."}

## Known limits of this run

{chr(10).join(f"- {line}" for line in limits) or "- None."}
"""


def _json_block(text: str) -> Any:
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    candidate = fenced.group(1) if fenced else text[text.find("{"):text.rfind("}") + 1]
    return json.loads(candidate)


def parse_result(text: str) -> dict[str, Any]:
    """The model's answer in a fixed shape. Unknown checklist ids and malformed findings are dropped; every
    checklist item appears once (missing ones as n/a, "not reported")."""
    try:
        raw = _json_block(text)
    except (ValueError, json.JSONDecodeError):
        raw = None
    if not isinstance(raw, dict):
        return {"summary": "", "checklist": [{"id": i, "status": "n/a", "note": "not reported"} for ids in CHECKLIST.values() for i in ids],
                "findings": [], "limits": "The reviewer's answer couldn't be read; see the raw answer.", "unreadable": True}
    seen = {}
    for item in raw.get("checklist") or []:
        if isinstance(item, dict) and item.get("id") in CHECK_IDS:
            status = str(item.get("status") or "").lower()
            seen[item["id"]] = {"id": item["id"], "status": status if status in STATUSES else "n/a", "note": str(item.get("note") or "")[:300]}
    checklist = [seen.get(i, {"id": i, "status": "n/a", "note": "not reported"}) for ids in CHECKLIST.values() for i in ids]
    findings = []
    for f in raw.get("findings") or []:
        if not isinstance(f, dict) or not str(f.get("problem") or "").strip():
            continue
        try:
            severity = max(0, min(4, int(f.get("severity", 2))))
        except (TypeError, ValueError):
            severity = 2
        item = f.get("item") if f.get("item") in CHECK_IDS else ""
        area = "design" if (item or str(f.get("area"))).startswith("design") else "ux"
        findings.append({"area": area, "item": item, "severity": severity, "state": state_name(f.get("state")),
                         **{k: str(f.get(k) or "").strip()[:600] for k in ("screen", "element", "problem", "consequence", "evidence", "fix")}})
    findings.sort(key=lambda f: -f["severity"])
    return {"summary": str(raw.get("summary") or "").strip()[:1200], "checklist": checklist, "findings": findings[:60],
            "limits": str(raw.get("limits") or "").strip()[:600]}


def counts(result: dict[str, Any]) -> dict[str, Any]:
    findings = result.get("findings") or []
    checks = result.get("checklist") or []
    return {"findings": len(findings), "major": sum(1 for f in findings if f["severity"] >= 3),
            "ux": sum(1 for f in findings if f["area"] == "ux"), "design": sum(1 for f in findings if f["area"] == "design"),
            "failed": sum(1 for c in checks if c["status"] == "fail"), "partial": sum(1 for c in checks if c["status"] == "partial"),
            "passed": sum(1 for c in checks if c["status"] == "pass")}


SEVERITY = {0: "cosmetic", 1: "minor", 2: "moderate", 3: "major", 4: "blocker"}


def finding_line(f: dict[str, Any]) -> str:
    where = " · ".join(part for part in (f["screen"] or "all screens", f["element"]) if part)
    item = f" (`{f['item']}`)" if f["item"] else ""
    fix = f" Fix: {f['fix']}" if f["fix"] else ""
    why = f" Why it matters: {f['consequence']}" if f.get("consequence") else ""
    return f"- [ ] **{SEVERITY[f['severity']]}** · {where}{item}: {f['problem']}{why}{fix}"


def report_markdown(result: dict[str, Any], *, title: str, scope: str, shots: list[dict[str, Any]], when: str) -> str:
    c = counts(result)
    lines = [f"# {title}", "", f"{scope} · {when}", "",
             f"{c['findings']} findings ({c['major']} major or worse) · checklist: {c['passed']} pass, {c['partial']} partly, {c['failed']} fail", ""]
    if result.get("summary"):
        lines += [result["summary"], ""]
    for area, heading in (("ux", "UX"), ("design", "Design")):
        rows = [f for f in result["findings"] if f["area"] == area]
        lines += [f"## {heading} findings", ""]
        lines += [finding_line(f) for f in rows] or ["None."]
        lines.append("")
    lines += ["## Checklist", "", "| Item | Result | Note |", "|---|---|---|"]
    lines += [f"| `{c_['id']}` | {c_['status']} | {c_['note'].replace('|', '/')} |" for c_ in result["checklist"]]
    if shots:
        lines += ["", "## Screens", ""] + [f"- [{s['route']} · {s['width']} px{' · dark' if s['dark'] else ''}](screens/{s['file']})" for s in shots]
    if result.get("limits"):
        lines += ["", "## Limits", "", result["limits"]]
    return "\n".join(lines) + "\n"


def fix_job_text(findings: list[dict[str, Any]], min_severity: int = 2) -> str:
    """A job description that asks for the worthwhile findings to be fixed, most severe first."""
    picked = [f for f in findings if f["severity"] >= min_severity] or findings
    return "Fix these UX and design findings:\n" + "\n".join(
        f"- [{SEVERITY[f['severity']]}] {f['screen'] or 'All screens'}: {f['problem']}" + (f" Fix: {f['fix']}" if f["fix"] else "")
        for f in picked[:20])


def from_project(root: Path) -> dict[str, Any]:
    """`ui_review` settings of the project at `root`. Raises ConfigError for values that can't work."""
    project_file = Path(root) / ".orchestrator" / "project.json"
    data = json.loads(project_file.read_text(encoding="utf-8")) if project_file.is_file() else {}
    return settings(data if isinstance(data, dict) else {})


# ---- the experience around a change: what contains it, what it contains, and what it should match

MAX_SURROUNDING = 4
MAX_CHANGED_LOOKED_AT = 3
SMALL_CHANGE_LINES = 20  # a change this size (and no new screen) is copy or styling: it gets no baseline capture, only its parents
_IMPORT_SPEC = re.compile(r"""(?:from\s+|import\s+|require\(\s*|import\(\s*)['"](\.{1,2}/[^'"]+)['"]""")
_COMPONENT_NAME = re.compile(r"^[A-Z][a-z0-9]+(?:[A-Z][A-Za-z0-9]*)+$")  # SettingsPanel: how components are named and used
MAX_CANDIDATES = 12  # files read per changed file to confirm a relationship; the search, not the reading, does the narrowing
GENERIC_STEMS = {"index", "main", "app", "mod", "__init__"}
_MAX_READ = 200_000


def _read_text(root: Path, rel: str) -> str:
    try:
        return (Path(root) / rel).read_text(encoding="utf-8", errors="replace")[:_MAX_READ]
    except OSError:
        return ""


def _resolve_import(spec: str, importer: str, known: set[str]) -> str:
    base = PurePosixPath(os.path.normpath(str(PurePosixPath(importer).parent / spec)))
    for candidate in [str(base), *(f"{base}{ext}" for ext in (".tsx", ".ts", ".jsx", ".js", ".vue", ".svelte", ".css", ".html")),
                      *(f"{base}/index{ext}" for ext in (".tsx", ".ts", ".jsx", ".js", ".vue"))]:
        if candidate in known:
            return candidate
    return ""


def _files_mentioning(root: Path, word: str) -> set[str]:
    """Tracked files that contain `word` as a whole word: the repository's own search, so no file is read to find out."""
    done = subprocess.run(["git", "grep", "-l", "-w", "-I", "-F", "-e", word], cwd=root, capture_output=True, text=True, check=False)
    return set(done.stdout.splitlines()) if done.returncode in (0, 1) else set()


def surrounding_ui(root: Path, tracked: list[str], files: list[str], *, small: bool = False,
                   extra_globs: list[str] | None = None) -> dict[str, list[str]]:
    """The interface around changed interface files, from how files actually relate rather than what they are called:
    `parents` use the changed file (its containing screen), `children` are what it imports, `siblings` live beside it and
    are the nearest comparable controls and screens. Candidates are narrowed by repository search on the file's name and
    symbols before anything is read, and only a few are read; a small change only looks for its parents."""
    from orchestrator import gap_brief
    known, changed = set(frontend_files(tracked, extra_globs)), set(files)
    parents: dict[str, int] = {}
    children: list[str] = []
    siblings: list[str] = []
    for rel in [f for f in files if f in known or (Path(root) / f).is_file()][:MAX_CHANGED_LOOKED_AT]:
        text = _read_text(root, rel)
        names = set(gap_brief.describe_file(root, rel)["types"]) if PurePosixPath(rel).suffix in gap_brief.SOURCE_LANGUAGES else set()
        stem = PurePosixPath(rel).stem
        if _COMPONENT_NAME.match(stem):
            names.add(stem)
        names = {n for n in names if len(n) >= 4}
        # The name in an import path finds importers; a generic file name ("index") is searched by its folder instead.
        path_word = PurePosixPath(rel).parent.name if stem.lower() in GENERIC_STEMS else stem
        found = {w: _files_mentioning(root, w) & known - changed for w in names | ({path_word} if len(path_word) >= 3 else set())}
        names = {n for n in names if len(found[n]) <= 8}  # a name half the app mentions says nothing about this file
        candidates = sorted(set().union(*found.values()) if found else set())[:MAX_CANDIDATES]
        for other in candidates:
            other_text = _read_text(root, other)
            imports_it = any(_resolve_import(spec, other, known) == rel for spec in _IMPORT_SPEC.findall(other_text))
            used = sum(len(re.findall(rf"\b{re.escape(n)}\b", other_text)) for n in names if other in found[n])
            if imports_it or used:
                parents[other] = parents.get(other, 0) + used + (5 if imports_it else 0)
        if small:
            continue
        children += [t for t in (_resolve_import(spec, rel, known) for spec in _IMPORT_SPEC.findall(text)) if t and t not in changed]
        folder = PurePosixPath(rel).parent
        siblings += [o for o in sorted(known) if o not in changed and PurePosixPath(o).parent == folder]
    ranked = sorted(parents, key=lambda p: (-parents[p], p))[:MAX_SURROUNDING]
    taken = set(ranked)
    kids = [c for c in dict.fromkeys(children) if c not in taken][:MAX_SURROUNDING]
    taken |= set(kids)
    return {"parents": ranked, "children": kids, "siblings": [x for x in dict.fromkeys(siblings) if x not in taken][:MAX_SURROUNDING]}


def surrounding_block(root: Path, files: list[str], *, small: bool = False, tracked: list[str] | None = None,
                      extra_globs: list[str] | None = None) -> str:
    """Prompt text pointing at the screens and components around the changed interface files; "" when there are none."""
    ui_files = frontend_files(files, extra_globs)
    if not ui_files:
        return ""
    if tracked is None:
        done = subprocess.run(["git", "ls-files"], cwd=root, capture_output=True, text=True, check=False)
        tracked = done.stdout.splitlines() if done.returncode == 0 else []
    if not tracked:
        return ""
    found = surrounding_ui(root, tracked, ui_files, small=small, extra_globs=extra_globs)
    labels = (("parents", "Contains or uses the changed UI (the screen and region it sits in)"),
              ("children", "Components it is built from"), ("siblings", "Comparable controls and screens beside it"))
    lines = [f"- {label}: {', '.join(found[key])}" for key, label in labels if found[key]]
    if not lines:
        return ""
    return ("Surrounding interface (found from imports and usage; open the ones that bear on this change, and match their wording, "
            "controls and patterns; a copy tweak needs only the containing screen):\n" + "\n".join(lines))


def change_is_small(diff: str) -> bool:
    """A change of a few lines to existing interface files: copy, styling, a label. Anything that adds a file is not small."""
    if re.search(r"^new file mode", diff, re.M):
        return False
    changed = sum(1 for line in diff.splitlines() if line[:1] in "+-" and not line.startswith(("+++", "---")))
    return changed <= SMALL_CHANGE_LINES


def flagged_screens(record: dict[str, Any] | None) -> set[str]:
    """The screens a previous review corrected, so a re-review looks only at those."""
    return {str(f.get("screen") or "").strip().lower() for f in (record or {}).get("findings") or []
            if isinstance(f, dict) and f.get("item") in CORRECTABLE_UX_ITEMS and str(f.get("screen") or "").strip()}


def narrow_plan(manifest: dict[str, Any], screens: set[str]) -> dict[str, Any]:
    """The capture plan reduced to the states whose name or route a previous finding mentions (the finding's screen reads like
    "Alerts, phone"); unchanged when none match, so a vague finding never hides the change."""
    def hit(name: str) -> bool:
        low = name.lower()
        return bool(low) and any(low in screen or screen.split(",")[0].strip() in low for screen in screens if screen)
    keep = [x for x in manifest.get("screens") or [] if isinstance(x, dict) and (hit(str(x.get("name") or "")) or hit(str(x.get("route") or "")))]
    if not keep:
        return manifest
    return {**manifest, "screens": keep, "routes": [r for r in manifest.get("routes") or [] if hit(str(r))]}


def stamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


# ---- what the app runs on, worked out from the project, so the Screens form starts filled in rather than blank

_WEB_PORTS = (("vite", "http://localhost:5173"), ("next", "http://localhost:3000"), ("react-scripts", "http://localhost:3000"),
              ("@angular/core", "http://localhost:4200"), ("nuxt", "http://localhost:3000"), ("astro", "http://localhost:4321"))


def inferred_targets(root: Path, files: list[str], prd_text: str = "", config: dict[str, Any] | None = None) -> dict[str, Any]:
    """{platform: {fields..., "why": "..."}} for "web", "ios", "android" and "mac", from Preview settings, the product
    requirements' "Built for" line, and the project's own files. Only suggestions: the Screens form shows them ticked and
    filled, to check and save."""
    import json as _json
    built_for = ""
    for line in prd_text.splitlines():
        if line.strip().lower().startswith("built for:"):
            built_for = line.split(":", 1)[1].lower()
            break
    names = {Path(f).name for f in files}
    out: dict[str, Any] = {}
    pkg = Path(root) / "package.json"
    if "package.json" in names and pkg.is_file():
        try:
            data = _json.loads(pkg.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        deps = {**(data.get("dependencies") or {}), **(data.get("devDependencies") or {})}
        scripts = data.get("scripts") or {}
        url = next((u for dep, u in _WEB_PORTS if dep in deps), "")
        if url or "web" in built_for:
            start = "npm run dev" if "dev" in scripts else "npm start" if "start" in scripts else ""
            out["web"] = {"url": url or "http://localhost:3000", "start_command": start, "why": "package.json" + (f" ({start})" if start else "")}
    if not out.get("web") and ("web" in built_for or "browser" in built_for):
        out["web"] = {"url": "", "why": "the product requirements (Built for)"}
    preview_url = str((config or {}).get("preview_url") or "").strip()
    preview_cmd = str((config or {}).get("preview_dev_command") or "").strip()
    if preview_url or preview_cmd:
        web = dict(out.get("web") or {})
        if preview_url:
            web["url"] = preview_url
        elif not web.get("url"):
            web["url"] = "http://localhost:3000"
        if preview_cmd:
            web["start_command"] = preview_cmd
        web["why"] = "Preview settings"
        out["web"] = web
    xcode = any(f.endswith((".xcodeproj/project.pbxproj", "Package.swift")) for f in files)
    unity = any(f.startswith("ProjectSettings/") or "/ProjectSettings/ProjectSettings.asset" in f for f in files)
    if re_search(r"\bios\b|iphone|ipad", built_for) or (xcode and not built_for):
        out["ios"] = {"why": "the product requirements (Built for)" if built_for else "the Xcode project"}
    if re_search(r"\bmacos\b|\bmac\b", built_for):
        out["mac"] = {"why": "the product requirements (Built for)" + (" · a Unity project: build the Mac player first" if unity else "")}
    gradle = next((f for f in files if f.endswith(("build.gradle", "build.gradle.kts")) and "/app/" in f"/{f}"), "")
    if gradle or "android" in built_for:
        package = ""
        if gradle:
            try:
                match = re_search(r"applicationId\s*[=\s]\s*[\"']([\w.]+)[\"']", (Path(root) / gradle).read_text(encoding="utf-8", errors="replace"))
                package = match.group(1) if match else ""
            except OSError:
                pass
        out["android"] = {"package": package, "build_command": "./gradlew assembleDebug" if gradle else "",
                          "why": gradle or "the product requirements (Built for)"}
    return out


def re_search(pattern: str, text: str):
    import re as _re
    return _re.search(pattern, text or "")

