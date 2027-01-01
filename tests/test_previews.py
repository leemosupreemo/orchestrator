"""Web project previews: the local live preview's dev server, and the job page's preview."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from unittest import mock  # noqa: E402

from orchestrator.scripts import dev_preview  # noqa: E402
from orchestrator.web import local_server  # noqa: E402
from orchestrator.web import server  # noqa: E402
from orchestrator.web.local_server import LocalHTTPServer  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


class DevServerTests(unittest.TestCase):
    def test_the_address_a_dev_server_prints_becomes_a_link(self):
        self.assertEqual(dev_preview.address("  ➜  Local:   \x1b[36mhttp://localhost:5173/\x1b[39m"), "http://localhost:5173/")
        self.assertEqual(dev_preview.address("ready - started server on 0.0.0.0:3000, url: http://0.0.0.0:3000"), "http://localhost:3000")
        self.assertEqual(dev_preview.address("Serving HTTP on 127.0.0.1 port 8123 (http://127.0.0.1:8123/) ..."), "http://127.0.0.1:8123/")
        self.assertEqual(dev_preview.address("compiled successfully"), "")

    def test_it_runs_the_projects_dev_script_installing_packages_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "package.json").write_text(json.dumps({"scripts": {"start": "x", "dev": "vite"}}))
            (folder / "package-lock.json").write_text("{}")
            setup, server = dev_preview.dev_commands(folder, {})
            self.assertEqual(setup, [["npm", "ci"]])
            self.assertEqual(server, ["npm", "run", "dev"])
            (folder / "node_modules").mkdir()
            self.assertEqual(dev_preview.dev_commands(folder, {})[0], [])
            self.assertEqual(dev_preview.dev_commands(folder, {"preview_dev_command": "make serve"}),
                             ([], ["/bin/sh", "-c", "make serve"]))

    def test_it_uses_the_projects_package_manager_and_never_writes_a_lockfile(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "package.json").write_text(json.dumps({"scripts": {"dev": "vite"}}))
            self.assertEqual(dev_preview.dev_commands(folder, {}), ([["npm", "install", "--no-package-lock"]], ["npm", "run", "dev"]))
            (folder / "yarn.lock").write_text("")
            self.assertEqual(dev_preview.dev_commands(folder, {}), ([["yarn", "install", "--frozen-lockfile"]], ["yarn", "run", "dev"]))
            (folder / "pnpm-lock.yaml").write_text("")
            self.assertEqual(dev_preview.dev_commands(folder, {})[1], ["pnpm", "run", "dev"])

    def test_a_branch_that_isnt_checked_out_runs_from_outside_the_project(self):
        root = Path("/Users/me/site")
        folder = dev_preview.copy_folder(root, "feature-x")
        self.assertNotIn(root, folder.parents)
        self.assertEqual(folder.name, "feature-x")
        self.assertNotEqual(folder, dev_preview.copy_folder(Path("/Users/me/other/site"), "feature-x"))

    def test_a_site_without_a_build_is_served_from_the_folder_with_its_pages(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "public").mkdir()
            (folder / "public" / "index.html").write_text("<h1>Hi</h1>")
            setup, server = dev_preview.dev_commands(folder, {})
            self.assertEqual(setup, [])
            self.assertEqual(server[-2:], [local_server.__file__, str(folder / "public")])

    def test_nothing_to_run_says_what_to_do_instead_of_listing_the_projects_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "app.py").write_text("print('hi')")
            with self.assertRaisesRegex(ValueError, "already running"):
                dev_preview.dev_commands(Path(tmp), {})

    def test_a_django_app_runs_its_own_server(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "manage.py").write_text("")
            server = dev_preview.dev_commands(Path(tmp), {})[1]
            self.assertEqual(server[2:4], ["manage.py", "runserver"])
            self.assertRegex(server[4], r"^127\.0\.0\.1:\d+$")

    def test_orchestrators_own_code_runs_orchestrator_with_a_project_and_state_of_its_own(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "web-ui"
            (folder / "orchestrator" / "web").mkdir(parents=True)
            (folder / "orchestrator" / "web" / "server.py").write_text("")
            (folder / "orchestrator" / "__main__.py").write_text("")
            with patch.dict("os.environ", {"ORCHESTRATOR_USER_STATE_DIR": str(Path(tmp) / "state")}):
                (Path(tmp) / "state").mkdir()
                (Path(tmp) / "state" / "ui_token").write_text("tok123")
                server = dev_preview.dev_commands(folder, {})[1]
                env = dev_preview.dev_env(folder)
            self.assertEqual(server[server.index("-m") + 1:server.index("-m") + 3], ["orchestrator", "ui"])
            project = Path(server[server.index("--project") + 1])
            self.assertTrue((project / ".orchestrator" / "project.json").is_file())  # a sample project, never a real one
            self.assertNotIn(folder, project.parents)
            self.assertEqual(server[server.index("--token") + 1], "tok123")  # the same sign-in cookie works for both
            self.assertEqual(env["PYTHONPATH"], str(folder))  # the branch's own code
            self.assertNotEqual(env["ORCHESTRATOR_USER_STATE_DIR"], str(Path(tmp) / "state"))

    def test_an_app_already_running_is_shown_instead_of_starting_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.object(dev_preview, "start_proxy", return_value="http://localhost:9/"), \
                 patch.object(dev_preview.threading.Event, "wait", return_value=True):
                self.assertEqual(dev_preview.show_running_app(root, "main", "main", "https://example.com"), 1)  # not this computer
                self.assertEqual(dev_preview.show_running_app(root, "main", "main", "http://localhost:3000"), 0)

    def test_a_package_without_a_dev_script_says_how_to_set_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "package.json").write_text(json.dumps({"scripts": {"build": "x"}}))
            with self.assertRaisesRegex(ValueError, "preview_dev_command"):
                dev_preview.dev_commands(Path(tmp), {})

    def test_static_app_with_a_test_script_uses_the_local_server(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "package.json").write_text(json.dumps({"scripts": {"test": "node --test"}}))
            (root / "index.html").touch()
            setup, server = dev_preview.dev_commands(root, {})
            self.assertEqual(setup, [])
            self.assertEqual(server[-2:], [local_server.__file__, str(root)])

    def test_it_finds_where_a_branch_is_checked_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            run = lambda *a, cwd=repo: subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True)  # noqa: E731
            run("init", "-q", "-b", "main")
            run("-c", "user.email=a@b", "-c", "user.name=a", "commit", "-q", "--allow-empty", "-m", "first")
            run("branch", "feature")
            self.assertEqual(dev_preview.checked_out_in(repo, "main").resolve(), repo.resolve())
            self.assertIsNone(dev_preview.checked_out_in(repo, "feature"))
            run("worktree", "add", "-q", str(Path(tmp) / "wt"), "feature")
            self.assertEqual(dev_preview.checked_out_in(repo, "feature").resolve(), (Path(tmp) / "wt").resolve())


def web_project(tmp: str) -> Path:
    """A web project with Firebase Hosting, a job on its own branch that's ready for review."""
    root = Path(tmp) / "site"
    root.mkdir()
    run = lambda *a: subprocess.run(["git", *a], cwd=root, check=True, capture_output=True)  # noqa: E731
    run("init", "-q", "-b", "main")
    (root / "index.html").write_text("<h1>hi</h1>")
    (root / "firebase.json").write_text(json.dumps({"hosting": {"public": "."}}))
    (root / ".firebaserc").write_text(json.dumps({"projects": {"default": "demo"}}))
    run("add", ".")
    run("-c", "user.email=a@b", "-c", "user.name=a", "commit", "-q", "-m", "first")
    run("branch", "job-1-branch")
    (root / ".orchestrator" / "jobs").mkdir(parents=True)
    (root / ".orchestrator" / "jobs" / "job-1.json").write_text(json.dumps({"id": "job-1", "title": "Header", "status": "review-needed",
                                                                         "branch": "job-1-branch"}))
    return root


class JobPreviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = web_project(self.tmp.name)
        self.firebase = mock.patch.object(server.shutil, "which", lambda name: f"/usr/bin/{name}")
        self.firebase.start()

    def tearDown(self):
        self.firebase.stop()
        self.tmp.cleanup()

    def publish(self, commit: str) -> None:
        out = self.root / ".orchestrator" / "output" / "previews"
        out.mkdir(parents=True, exist_ok=True)
        (out / "job-1-branch.json").write_text(json.dumps({"branch": "job-1-branch", "commit": commit, "url": "https://demo--job-1-branch-x.web.app", "at": 1}))

    def test_a_job_ready_for_review_publishes_only_when_automatic_previews_are_on(self):
        self.assertEqual(server.auto_preview_branch(self.root, "job-1"), "")
        server.write_settings(self.root, {"auto_preview": True})
        self.assertEqual(server.auto_preview_branch(self.root, "job-1"), "job-1-branch")

    def test_it_doesnt_publish_again_when_the_link_is_at_the_branchs_latest_commit(self):
        server.write_settings(self.root, {"auto_preview": True})
        self.publish(server.git(self.root, "rev-parse", "--short", "job-1-branch"))
        self.assertEqual(server.auto_preview_branch(self.root, "job-1"), "")
        self.publish("0000000")
        self.assertEqual(server.auto_preview_branch(self.root, "job-1"), "job-1-branch")

    def test_a_job_still_being_built_doesnt_publish(self):
        server.write_settings(self.root, {"auto_preview": True})
        path = self.root / ".orchestrator" / "jobs" / "job-1.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), "status": "executing"}))
        self.assertEqual(server.auto_preview_branch(self.root, "job-1"), "")

    def test_home_gets_the_published_link_and_a_running_live_preview_of_the_current_build(self):
        subprocess.run(["git", "checkout", "-q", "job-1-branch"], cwd=self.root, check=True)
        self.publish("0000000")
        live = self.root / ".orchestrator" / "output" / "dev-previews"
        live.mkdir(parents=True)
        (live / "job-1-branch.json").write_text(json.dumps({"branch": "job-1-branch", "url": "http://localhost:5173/", "pid": os.getpid()}))
        (live / "gone.json").write_text(json.dumps({"branch": "other", "url": "http://localhost:3000/", "pid": 999999}))
        p = server.project_preview(self.root)
        self.assertEqual(p["branch"], "job-1-branch")  # whatever is checked out in the project folder
        self.assertEqual(p["hosted"]["url"], "https://demo--job-1-branch-x.web.app")
        self.assertFalse(p["hosted_current"])
        self.assertEqual(p["live"]["url"], "http://localhost:5173/")
        self.assertEqual([x["branch"] for x in server.live_previews(self.root)], ["job-1-branch"])  # a stopped server isn't listed
        self.assertEqual(p["gaps"], [])
        self.assertTrue(p["branch_exists"])

    def test_the_current_build_is_the_checked_out_branch(self):
        self.assertEqual(server.project_preview(self.root)["branch"], "main")

    def test_only_web_projects_get_a_preview(self):
        (self.root / ".orchestrator").mkdir(exist_ok=True)
        (self.root / ".orchestrator" / "project.json").write_text(json.dumps({"project_kind": "mobile", "mobile_app": True}))
        with mock.patch.object(server, "is_mobile_app", lambda root, config: True):
            self.assertIsNone(server.project_preview(self.root))


class PreviewProxyTests(unittest.TestCase):
    """The live preview goes through a proxy that adds the element-picking helper to pages and passes the rest through."""

    def setUp(self):
        import socket
        import threading
        from http.server import BaseHTTPRequestHandler

        class DevServer(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                if self.headers.get("Upgrade") == "websocket":  # a live-reload socket: answer, then echo what comes
                    self.wfile.write(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n")
                    self.wfile.flush()
                    data = self.connection.recv(100)
                    self.connection.sendall(b"echo:" + data)
                    return
                if self.path == "/host":  # what the app was reached as
                    body = (self.headers.get("Host") or "").encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                html = self.path == "/"
                body = b"<html><head><title>t</title></head><body>hi</body></html>" if html else b"console.log(1)"
                self.send_response(200)
                self.send_header("Content-Type", "text/html" if html else "text/javascript")
                self.send_header("Content-Security-Policy", "default-src 'none'")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.upstream = LocalHTTPServer(("127.0.0.1", 0), DevServer)
        threading.Thread(target=self.upstream.serve_forever, daemon=True).start()
        self.proxy = dev_preview.start_proxy(f"http://localhost:{self.upstream.server_address[1]}/")
        self.port = int(self.proxy.rsplit(":", 1)[1].strip("/"))
        self.socket = socket

    def tearDown(self):
        self.upstream.shutdown()

    def get(self, path):
        import urllib.request
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=5) as reply:
            return reply.read(), dict(reply.headers)

    def test_pages_get_the_helper_and_lose_a_policy_that_would_block_it(self):
        body, headers = self.get("/")
        self.assertIn(b'<head><script src="/__orchestrator/preview-helper.js"></script><title>', body)
        self.assertNotIn("Content-Security-Policy", headers)
        self.assertNotIn("X-Frame-Options", headers)  # it would leave the job page's frame blank
        self.assertEqual(headers.get("Referrer-Policy"), "same-origin")
        self.assertGreaterEqual(dev_preview.ProxyServer.request_queue_size, 128)
        helper, _ = self.get("/__orchestrator/preview-helper.js")
        self.assertIn(b"orchestrator-preview", helper)

    def test_everything_else_passes_through_unchanged(self):
        body, headers = self.get("/app.js")
        self.assertEqual(body, b"console.log(1)")
        self.assertEqual(headers.get("Content-Security-Policy"), "default-src 'none'")
        self.assertEqual(headers.get("X-Frame-Options"), "DENY")

    def test_live_reload_sockets_are_passed_through(self):
        conn = self.socket.create_connection(("127.0.0.1", self.port), timeout=5)
        conn.sendall(b"GET /hmr HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n")
        reply = conn.recv(200)
        self.assertTrue(reply.startswith(b"HTTP/1.1 101"))
        conn.sendall(b"ping")
        echoed = b""
        while not echoed.endswith(b"ping"):
            echoed += conn.recv(100)
        self.assertIn(b"echo:ping", reply + echoed)
        conn.close()

    def test_the_app_sees_its_own_address_and_the_link_keeps_its_query(self):
        body, _ = self.get("/host")
        self.assertEqual(body.decode(), f"127.0.0.1:{self.upstream.server_address[1]}")  # apps that check their Host accept it
        shown = dev_preview.start_proxy(f"http://127.0.0.1:{self.upstream.server_address[1]}/?token=abc")
        self.assertTrue(shown.endswith("/?token=abc"))  # a sign-in link still signs in

    def test_a_page_without_a_head_still_gets_the_helper(self):
        self.assertTrue(dev_preview.add_helper(b"<p>x</p>").startswith(b"<script src="))


class PreviewShotTests(unittest.TestCase):
    def test_a_screenshot_is_saved_with_the_jobs_output(self):
        import base64
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = server.save_preview_shot(root, "job-1", "data:image/jpeg;base64," + base64.b64encode(b"\xff\xd8jpeg").decode())
            self.assertTrue(path.startswith(".orchestrator/output/job-1/preview-feedback/") and path.endswith(".jpg"))
            self.assertEqual((root / path).read_bytes(), b"\xff\xd8jpeg")
            path = server.save_preview_shot(root, "", "data:image/png;base64," + base64.b64encode(b"png").decode())
            self.assertTrue(path.startswith(".orchestrator/output/preview-feedback/") and path.endswith(".png"))  # from Home
            for bad in ("data:text/html;base64,PGI+", "https://example.com/x.png", "data:image/png;base64,***"):
                with self.assertRaises(server.UIError):
                    server.save_preview_shot(root, "job-1", bad)


class AutoPreviewWatchTests(unittest.TestCase):
    def test_when_the_jobs_run_ends_ready_for_review_its_link_is_published(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(server.shutil, "which", lambda name: f"/usr/bin/{name}"):
            root = web_project(tmp)
            server.write_settings(root, {"auto_preview": True})
            session = mock.Mock(running=False)
            handler = mock.Mock()
            launched = []
            handler._launch_run = lambda key, params, r: launched.append((key, params["branch"], params["job"]))
            with mock.patch.object(server.threading, "Thread", lambda target, **kw: mock.Mock(start=target)):
                server.UIHandler._preview_when_ready(handler, session, root, "job-1")
            self.assertEqual(launched, [("web_preview", "job-1-branch", "job-1")])
            handler._audit.assert_not_called()


class PreviewWiringTests(unittest.TestCase):
    def test_previews_are_errands_that_dont_make_the_job_busy(self):
        self.assertIn("web_preview", server.SIDE_ACTIONS)
        self.assertIn("dev_preview", server.SIDE_ACTIONS)
        self.assertEqual(server.AUTO_PREVIEW_AFTER, {"execute", "resume", "debug", "refine"})
        self.assertIn("dev_preview.py", " ".join(server.build_dev_preview({"branch": "feature/x"}, Path("/tmp"))))
        with self.assertRaises(server.UIError):
            server.build_dev_preview({"branch": "--help"}, Path("/tmp"))

    def test_the_app_may_frame_hosted_and_local_previews(self):
        source = (ROOT / "orchestrator" / "web" / "server.py").read_text()
        csp = source[source.index('"frame-src'):source.index("frame-ancestors")]
        for origin in ("https://*.web.app", "https://*.firebaseapp.com", "http://localhost:*", "http://127.0.0.1:*"):
            self.assertIn(origin, csp)

    def test_preview_has_its_own_page_with_a_way_to_point_out_problems(self):
        app = (ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        home = app[app.index("pages.home = async"):app.index("function jobHeaderActions(")]
        self.assertNotIn("${previewCard(", home)
        self.assertIn('href="#/preview"', app)
        self.assertIn("pages.preview = async", app)
        self.assertEqual(app.count("previewCard("), 2)  # defined once, shown only on its own page
        for text in ("UI Select", 'action: "dev_preview"', "Add to message", "Hold ⌘ or Shift to pick more",
                     '"previews/shot"', "Screenshot of them: "):
            self.assertIn(text, app)
        self.assertIn('action: "new_job", params: { type: "quick", summary, branch_mode: "current" }', app)  # a new job, made without leaving Home
        self.assertIn("const SIDE_RUNS = new Set([\"export_job\", \"web_preview\", \"dev_preview\"]);", app)

    def test_preview_header_tracks_branch_role_and_availability(self):
        static = ROOT / "orchestrator/web/static"
        script = r"""
const assert = require("node:assert/strict"), fs = require("fs");
require(process.argv[1] + "/html.js");
const src = fs.readFileSync(process.argv[1] + "/app.js", "utf8");
const pages = {}, state = {project: {root: "root"}, runs: [], you: {role: "owner"}};
const location = {hostname: "localhost"}, getBackendUrl = () => "", esc = Html.escape;
const view = {}, Account = {active: () => false}, wirePreview = () => {};
const button = {}, $ = () => button, opened = [], openPublishDialog = b => opened.push(b);
let preview = {branch: "a<b", live: {url:"http://localhost:1234"}};
const api = async () => ({preview});
eval(src.slice(src.indexOf("pages.preview = async"), src.indexOf("async function openPublishDialog(")));
(async () => {
  const first = await pages.preview();
  assert.equal(first.title, "Preview");
  assert.match(first.html, /data-branch="a&lt;b"/);
  assert.match(first.html, /<iframe/);
  assert.doesNotMatch(first.html, /job-preview-point/);
  assert.match(first.actions, /^<(button|a)[^>]*class="btn[^"]*primary[^"]*"[^>]*id="job-preview-point"[^>]*>UI Select</); // first, blue
  assert.match(first.actions, />UX review</);
  assert.ok(src.includes('point.textContent = "UI Select"'));
  assert.match(first.actions, /#\/ux-review/);
  assert.match(first.actions, />Public link</);
  first.after();
  preview.branch = "next";
  preview.hosted = {url: "https://example.org"};
  const updated = await pages.preview();
  assert.match(updated.actions, /Manage public link/);
  updated.after();
  button.onclick();
  assert.deepEqual(opened, ["next"]);
  state.you.role = "member";
  assert.match((await pages.preview()).actions, /UX review/);
  assert.doesNotMatch((await pages.preview()).actions, /job-preview-publish/);
  preview = null;
  assert.equal((await pages.preview()).actions, "");
})().catch(e => {console.error(e); process.exitCode = 1;});
"""
        result = subprocess.run(["node", "-e", script, str(static)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_the_card_is_just_your_app_with_publishing_in_the_header(self):
        app = (ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        card = app[app.index("function previewCard("):app.index("async function openPublishDialog(")]
        for gone in ("data-preview-tab", 'id="preview-path"', "data-preview-device", "Stop live preview", "job-preview-autostart",
                     "job-preview-caption", "Copy link"):
            self.assertNotIn(gone, card)  # the old toolbar, tabs, toggles and buttons
        self.assertNotIn("job-preview-publish", card)
        self.assertNotIn("<h2>Preview</h2>", card)
        css = (ROOT / "orchestrator/web/static/style.css").read_text()
        self.assertNotIn('body[data-page="preview"]', css)
        self.assertIn('if (r.page === "preview") return "#/";', app)
        self.assertIn("const autostart = !live && !liveRun && !failedRun && p.branch_exists;", card)  # it starts by itself, anywhere
        dialog = app[app.index("async function openPublishDialog("):][:3500]
        for text in ("Uncommitted work isn't included", "Publish automatically when a job is ready for review", 'runAction("web_preview"',
                     "Before you can publish:", "expires"):
            self.assertIn(text, dialog)
        self.assertIn('publish.onclick = () => openPublishDialog(preview.branch)', app)
        self.assertIn('<symbol id="i-globe"', (ROOT / "orchestrator" / "web" / "static" / "index.html").read_text())

    def test_the_page_follows_the_app_in_the_preview(self):
        helper = (ROOT / "orchestrator" / "web" / "static" / "preview-helper.js").read_text()
        for text in ('type: "location"', '"pushState", "replaceState"', '"popstate"'):
            self.assertIn(text, helper)


    def test_errors_on_the_live_preview_reach_the_job_page_and_can_be_sent_as_a_fix(self):
        helper = (ROOT / "orchestrator" / "web" / "static" / "preview-helper.js").read_text()
        for text in ('addEventListener("error"', '"unhandledrejection"', "console.error", 'type: "problem"', 'type: "problems"'):
            self.assertIn(text, helper)
        app = (ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        for text in ('type === "problem"', "Fix with AI", "errors on the live preview of", "job-preview-problems"):
            self.assertIn(text, app)

    def test_preview_helper_ignores_vite_hmr_websocket_console_noise(self):
        import json
        import shutil
        import subprocess
        if not shutil.which("node"):
            self.skipTest("node is required")
        helper = (ROOT / "orchestrator" / "web" / "static" / "preview-helper.js").read_text()
        script = f"""
const posted = [];
global.window = {{
  parent: {{ postMessage: (msg) => posted.push(msg) }},
  addEventListener: () => {{}},
  location: {{ pathname: "/", search: "", hash: "" }},
}};
global.location = global.window.location;
global.history = {{ pushState: () => {{}}, replaceState: () => {{}} }};
global.document = {{
  documentElement: {{ appendChild: () => {{}} }},
  createElement: () => ({{ setAttribute: () => {{}}, style: {{}} }}),
  addEventListener: () => {{}},
}};
const realErr = console.error;
console.error = () => {{}};
{helper}
console.error("[vite] failed to connect to websocket. your current setup: ...");
console.error("[vite] server connection lost. Polling for restart...");
console.error("TypeError: real game bug");
console.error = realErr;
process.stdout.write(JSON.stringify(posted));
"""
        posted = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)
        messages = [p["problem"]["message"] for p in posted if p.get("type") == "problem"]
        self.assertEqual(messages, ["TypeError: real game bug"])

    def test_the_live_preview_is_not_counted_as_work(self):
        app = (ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        self.assertIn('const isPreviewRun = (r) => r.action === "dev_preview";', app)
        badge = app[app.index('const badge = $("#running-badge");') - 300:app.index('const badge = $("#running-badge");')]
        self.assertIn("!isBackgroundRun(r)", badge)  # the sidebar's running count (a live preview and a tool sign-in aren't work)
        activity = app[app.index("pages.activity = async"):app.index("pages.file = async")]
        self.assertEqual(activity.count("!isBackgroundRun(r)"), 3)  # running, finished and earlier runs

    def test_what_you_point_at_is_attached_to_the_message_as_chips(self):
        app = (ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        for text in ('id="preview-chips"', "attached.push({", "What they pointed at:", "data-chip-remove"):
            self.assertIn(text, app)
        self.assertNotIn('formDialog("What should change?"', app)  # no dialog in the way

    def test_the_frame_says_what_state_the_live_preview_is_in(self):
        app = (ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        for text in ("Starting live preview…", "Live preview couldn't start", "Live preview stopped responding",
                     "The preview isn't running", 'data-preview-do="restart"', "PREVIEW_FAILED"):
            self.assertIn(text, app)

    def test_a_change_can_be_described_under_the_preview(self):
        app = (ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        card = app[app.index("function previewCard("):app.index("async function openPublishDialog(")]
        for text in ('id="job-preview-ask"', 'class="nj-entry"', "nj-submit-arrow", "#i-arrow-up", "Describe a change", "Shift+Enter"):
            self.assertIn(text, card)
        self.assertNotIn("clarify-reply-actions", card)

    def test_preview_can_expand_fullscreen_and_expand_collapse_icons_point_outward_and_inward(self):
        import json
        import shutil
        import subprocess
        html = (ROOT / "orchestrator" / "web" / "static" / "index.html").read_text()
        app = (ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        css = (ROOT / "orchestrator" / "web" / "static" / "style.css").read_text()
        # Outward corner arrows (15,3->21,3->21,9 and 9,21->3,21->3,15) for expand; inward (21,9->15,9->15,3 and 3,15->9,15->9,21) for collapse.
        self.assertIn('<symbol id="i-expand" viewBox="0 0 24 24"><path d="M15 3h6v6M9 21H3v-6M21 3l-7 7M3 21l7-7"/></symbol>', html)
        self.assertIn('<symbol id="i-collapse" viewBox="0 0 24 24"><path d="M21 9h-6V3M3 15h6v6M15 9l6-6M9 15l-6 6"/></symbol>', html)
        self.assertIn('id="job-preview-fullscreen"', app)
        self.assertIn(".job-preview-frame.preview-fullscreen", css)
        self.assertIn(".preview-fullscreen-btn", css)
        if not shutil.which("node"):
            self.skipTest("node is required")
        fn = app[app.index("function wirePreviewFullscreen("):app.index("function wirePreview(")]
        script = f"""
const listeners = new Map();
const makeClasses = () => {{
  const s = new Set();
  return {{ add: (c) => s.add(c), remove: (c) => s.delete(c), contains: (c) => s.has(c) }};
}};
const bodyClasses = makeClasses();
const panelClasses = makeClasses();
let placed = null;
const useEl = {{ href: "#i-expand", setAttribute: (k, v) => {{ if (k === "href") useEl.href = v; }} }};
const attrs = {{}};
const button = {{
  setAttribute: (k, v) => {{ attrs[k] = v; }},
  querySelector: (q) => (q === "use" ? useEl : null),
  addEventListener: (k, fn) => listeners.set("btn:" + k, fn),
  removeEventListener: (k) => listeners.delete("btn:" + k),
}};
const panel = {{
  classList: panelClasses,
  getBoundingClientRect: () => (panelClasses.contains("preview-fullscreen") ? {{ left: 0, top: 0, width: 1200, height: 800 }} : {{ left: 20, top: 80, width: 800, height: 500 }}),
  before: (el) => {{ placed = el; }},
}};
const document = {{
  body: {{ classList: bodyClasses }},
  createElement: () => ({{ style: {{}}, setAttribute: () => {{}}, remove: () => {{ placed = null; }}, getBoundingClientRect: () => ({{ left: 20, top: 80, width: 800, height: 500 }}) }}),
  addEventListener: (k, fn) => listeners.set("doc:" + k, fn),
  removeEventListener: (k) => listeners.delete("doc:" + k),
}};
const matchMedia = () => ({{ matches: true }});
const cssToken = () => "0.2s";
const cleanup = [];
{fn}
wirePreviewFullscreen(panel, button);
listeners.get("btn:click")();
const afterExpand = {{
  full: panelClasses.contains("preview-fullscreen"),
  bodyLock: bodyClasses.contains("preview-fullscreen-active"),
  icon: useEl.href,
  expanded: attrs["aria-expanded"],
  label: attrs["aria-label"],
  hasPlaceholder: Boolean(placed),
}};
listeners.get("doc:keydown")({{ key: "Escape", preventDefault: () => {{}} }});
const afterEsc = {{
  full: panelClasses.contains("preview-fullscreen"),
  bodyLock: bodyClasses.contains("preview-fullscreen-active"),
  icon: useEl.href,
  expanded: attrs["aria-expanded"],
  label: attrs["aria-label"],
  hasPlaceholder: Boolean(placed),
}};
listeners.get("btn:click")();
for (const c of cleanup) c();
const afterCleanup = {{
  full: panelClasses.contains("preview-fullscreen"),
  bodyLock: bodyClasses.contains("preview-fullscreen-active"),
}};
process.stdout.write(JSON.stringify({{ afterExpand, afterEsc, afterCleanup }}));
"""
        out = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)
        self.assertEqual(out["afterExpand"], {"full": True, "bodyLock": True, "icon": "#i-collapse", "expanded": "true", "label": "Collapse preview", "hasPlaceholder": True})
        self.assertEqual(out["afterEsc"], {"full": False, "bodyLock": False, "icon": "#i-expand", "expanded": "false", "label": "Expand preview", "hasPlaceholder": False})
        self.assertEqual(out["afterCleanup"], {"full": False, "bodyLock": False})


if __name__ == "__main__":
    unittest.main()


class RemotePreviewTests(unittest.TestCase):
    """The live preview away from this computer: a tunnel of its own, and a proxy that asks for its key."""

    def setUp(self):
        import threading
        from http.server import BaseHTTPRequestHandler

        class App(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                body = f"<html><head></head><body>{self.path}</body></html>".encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.app = LocalHTTPServer(("127.0.0.1", 0), App)
        threading.Thread(target=self.app.serve_forever, daemon=True).start()
        self.key = "secret-key-123"
        self.proxy = dev_preview.start_proxy(f"http://localhost:{self.app.server_address[1]}/", lambda: self.key)
        self.port = int(self.proxy.rsplit(":", 1)[1].strip("/"))

    def tearDown(self):
        self.app.shutdown()

    def get(self, path, host, **headers):
        import http.client
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("GET", path, headers={"Host": host, **headers})
        reply = conn.getresponse()
        return reply.status, reply.read().decode(), dict(reply.getheaders())

    def test_this_computer_needs_no_key(self):
        self.assertEqual(self.get("/", f"localhost:{self.port}")[0], 200)

    def test_from_elsewhere_only_the_key_its_cookie_or_the_page_itself_get_in(self):
        tunnel = "rough-words-here.trycloudflare.com"
        self.assertEqual(self.get("/", tunnel)[0], 403)
        self.assertEqual(self.get("/?__pt=wrong", tunnel)[0], 403)
        status, body, headers = self.get("/page?__pt=secret-key-123&x=1", tunnel)
        self.assertEqual(status, 200)
        self.assertIn("/page?x=1", body)  # the app never sees the key
        self.assertIn("__pt=secret-key-123; Path=/; Secure; HttpOnly; SameSite=None; Partitioned", headers.get("Set-Cookie", ""))
        self.assertEqual(self.get("/app.js", tunnel, Cookie="__pt=secret-key-123")[0], 200)
        self.assertEqual(self.get("/app.js", tunnel, Referer=f"https://{tunnel}/page")[0], 200)  # the preview's own page
        self.assertEqual(self.get("/app.js", tunnel, Referer="https://evil.example/")[0], 403)
        self.key = ""  # the tunnel was closed: nobody from outside
        self.assertEqual(self.get("/?__pt=secret-key-123", tunnel)[0], 403)

    def test_remote_websocket_upgrade_allows_matching_origin_and_rewrites_host_for_vite(self):
        import socket
        import threading
        received = {}

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(2)
        ws_port = srv.getsockname()[1]

        def accept_one():
            conn, _ = srv.accept()
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                data += chunk
            received["raw"] = data.decode("latin-1")
            conn.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n")
            conn.close()
            srv.close()

        t = threading.Thread(target=accept_one, daemon=True)
        t.start()
        proxy_url = dev_preview.start_proxy(f"http://localhost:{ws_port}/", lambda: "secret-key-123")
        proxy_port = int(proxy_url.rsplit(":", 1)[1].strip("/"))
        tunnel = "macbook-air-2.tail50c55a.ts.net:8443"

        # Mismatched Origin on Upgrade must still be rejected with 403
        with socket.create_connection(("127.0.0.1", proxy_port), timeout=5) as bad:
            bad.sendall((
                f"GET / HTTP/1.1\r\nHost: {tunnel}\r\nOrigin: https://evil.example\r\n"
                "Upgrade: websocket\r\nConnection: Upgrade\r\n\r\n"
            ).encode("latin-1"))
            self.assertIn(b"403", bad.recv(1024))

        # Matching Origin on Upgrade passes through with rewritten Host & Origin for Vite 6
        with socket.create_connection(("127.0.0.1", proxy_port), timeout=5) as ok:
            ok.sendall((
                f"GET /?token=abc HTTP/1.1\r\nHost: {tunnel}\r\nOrigin: https://{tunnel}\r\n"
                "Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n"
            ).encode("latin-1"))
            reply = ok.recv(1024)
            self.assertIn(b"101 Switching Protocols", reply)

        t.join(timeout=3)
        self.assertIn(f"Host: 127.0.0.1:{ws_port}\r\n", received["raw"])
        self.assertIn(f"Origin: http://127.0.0.1:{ws_port}\r\n", received["raw"])
        self.assertNotIn(tunnel, received["raw"])

    def test_the_server_opens_one_tunnel_per_preview_and_closes_it_when_the_preview_stops(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            started = []

            class Proc:
                pid = 4242
                ended = False
                def poll(self): return 0 if self.ended else None
                def terminate(self): self.ended = True
                def wait(self, timeout=None): return 0
                def kill(self): self.ended = True

            def starter(port):
                started.append(port)
                return Proc(), "https://rough-words-here.trycloudflare.com"
            previews = server.RemotePreviews()
            live = {"branch": "main", "url": "http://localhost:51234/"}
            with mock.patch.object(server.RemotePreviews, "wait_until_reachable", return_value=True):
                link = previews.open(root, live, starter)
                self.assertEqual(previews.open(root, live, starter), link)  # the same one while the preview runs
            self.assertEqual(started, [51234])
            self.assertTrue(link.startswith("https://rough-words-here.trycloudflare.com/?__pt="))
            saved = json.loads((root / ".orchestrator" / "output" / "dev-previews" / "main.remote.json").read_text())
            self.assertIn(saved["secret"], link)  # the proxy reads the key from here
            self.assertEqual(server.live_previews(root), [])  # the key file is never mistaken for a preview
            previews.reap(root, [])  # the preview stopped
            self.assertFalse((root / ".orchestrator" / "output" / "dev-previews" / "main.remote.json").exists())

    def test_remote_preview_retries_with_http2_when_first_tunnel_dies_and_cleans_up_dead_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote_file = root / ".orchestrator" / "output" / "dev-previews" / "main.remote.json"
            calls = []
            procs = []

            class Proc:
                def __init__(self, pid, exit_code=None):
                    self.pid = pid
                    self.exit_code = exit_code
                    self.ended = False
                def poll(self): return 1 if self.ended else self.exit_code
                def terminate(self): self.ended = True
                def wait(self, timeout=None): return 0
                def kill(self): self.ended = True

            def fake_start_tunnel(port, protocol=None):
                calls.append((port, protocol))
                p = Proc(100 + len(calls), exit_code=1 if protocol is None else None)
                procs.append(p)
                url = "https://dead-quic.trycloudflare.com" if protocol is None else "https://live-http2.trycloudflare.com"
                return p, url

            previews = server.RemotePreviews()
            live = {"branch": "main", "url": "http://localhost:51234/"}
            with mock.patch.object(server, "start_tunnel", side_effect=fake_start_tunnel):
                with mock.patch.object(server.RemotePreviews, "wait_until_reachable", return_value=False):
                    with self.assertRaises(server.UIError):
                        previews.open(root, live)
                self.assertEqual(calls, [(51234, None), (51234, "http2")])
                self.assertFalse(remote_file.exists())  # dead remote.json removed when all attempts fail

                calls.clear()
                def fake_wait(link, seconds=30.0, proc=None):
                    return proc is not None and proc.poll() is None

                with mock.patch.object(server.RemotePreviews, "wait_until_reachable", side_effect=fake_wait):
                    link = previews.open(root, live)
                self.assertEqual(calls, [(51234, None), (51234, "http2")])
                self.assertTrue(link.startswith("https://live-http2.trycloudflare.com/?__pt="))
                saved = json.loads(remote_file.read_text())
                self.assertEqual(saved["url"], "https://live-http2.trycloudflare.com")
                previews.close_all()

    def test_the_wait_checks_the_tunnel_with_the_certificate_aware_context(self):
        """On a Python with no certificate authorities (python.org's, until its installer step is run) the bare default context
        refuses Cloudflare's certificate, so the wait timed out and "cloudflared couldn't connect a tunnel" was shown."""
        used = []

        class Tls:
            def __enter__(self): return self
            def __exit__(self, *exc): return False
            def sendall(self, data): used.append(("sent", data.split(b"\r\n")[0]))
            def recv(self, n): return b"HTTP/1.1 200 OK\r\n"

        class Raw:
            def __enter__(self): return self
            def __exit__(self, *exc): return False

        class Context:
            def wrap_socket(self, raw, server_hostname=None):
                used.append(("context", server_hostname))
                return Tls()

        with mock.patch.object(server, "verified_context", return_value=Context()), \
             mock.patch("socket.gethostbyname", return_value="104.16.0.1"), \
             mock.patch("socket.create_connection", return_value=Raw()), \
             mock.patch("orchestrator.connection_manager.public_addresses", return_value=["104.16.0.1"]):
            ok = server.RemotePreviews.wait_until_reachable("https://live.trycloudflare.com/?__pt=x", seconds=5.0)
        self.assertTrue(ok)
        self.assertEqual(used[0], ("context", "live.trycloudflare.com"))

    def test_requests_sent_from_the_preview_page_show_while_they_run(self):
        app = (ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        source = app[app.index("function previewRequestRuns("):app.index("// Painted apart from the page")]
        runs = [{"id": "plan", "job": None, "result_job": "j1", "running": False}, {"id": "build", "job": "j1", "running": True},
                {"id": "sent", "running": True}, {"id": "other", "job": "j2", "running": True}]
        script = source + f"console.log(JSON.stringify(previewRequestRuns({json.dumps(runs)}, ['plan', 'sent']).map((r) => r.id)));"
        output = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout
        self.assertEqual(json.loads(output), ["build", "sent"])

    def test_wait_until_reachable_holds_the_link_until_its_name_is_in_public_dns(self):
        """A phone that looks a new name up too early is told it doesn't exist, and the preview never loads on it."""
        class Tls:
            def __enter__(self): return self
            def __exit__(self, *exc): return False
            def sendall(self, data): pass
            def recv(self, n): return b"HTTP/1.1 200 OK\r\n"

        class Raw:
            def __enter__(self): return self
            def __exit__(self, *exc): return False

        class Context:
            def wrap_socket(self, raw, server_hostname=None): return Tls()

        for answers, asked in (([[], [], ["104.16.0.1"]], 3), ([OSError("no lookup service")], 1)):
            with self.subTest(answers=answers), \
                 mock.patch.object(server, "verified_context", return_value=Context()), \
                 mock.patch("socket.gethostbyname", return_value="104.16.0.1"), \
                 mock.patch("socket.create_connection", return_value=Raw()), \
                 mock.patch.object(server.time, "sleep"), \
                 mock.patch("orchestrator.connection_manager.public_addresses", side_effect=answers) as lookup:
                self.assertTrue(server.RemotePreviews.wait_until_reachable("https://new.trycloudflare.com/?__pt=x", seconds=5.0))
                self.assertEqual(lookup.call_count, asked)
                lookup.assert_called_with("new.trycloudflare.com", public_dns=True)

    def test_wait_until_reachable_exits_immediately_when_process_died(self):
        class DeadProc:
            def poll(self): return 1
        with mock.patch("socket.gethostbyname") as lookup:
            ok = server.RemotePreviews.wait_until_reachable("https://dead.trycloudflare.com/?__pt=x", seconds=30.0, proc=DeadProc())
        self.assertFalse(ok)
        lookup.assert_not_called()

    def test_active_tailscale_funnel_opens_preview_on_free_funnel_port_and_preserves_other_services(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            commands = []
            serve_status = {
                "AllowFunnel": {"mac.tail123.ts.net:443": True},
                "Web": {
                    "mac.tail123.ts.net:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:8765"}}},
                    "mac.tail123.ts.net:8443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:9999"}}},
                },
                "TCP": {"443": {"HTTPS": True}, "8443": {"HTTPS": True}},
            }

            def fake_runner(argv, **kwargs):
                commands.append(argv)
                out = json.dumps(serve_status) if argv[1:3] == ["serve", "status"] else ""
                return subprocess.CompletedProcess(argv, 0, out, "")

            previews = server.RemotePreviews(funnel_runner=fake_runner)
            live = {"branch": "main", "url": "http://localhost:51234/"}
            with mock.patch.object(server.RemotePreviews, "_port_listening", side_effect=lambda p: p == 9999), \
                 mock.patch.object(server.RemotePreviews, "wait_until_reachable", return_value=True):
                link = previews.open(root, live, funnel_url="https://mac.tail123.ts.net")
                self.assertEqual(previews.open(root, live, funnel_url="https://mac.tail123.ts.net"), link)
            self.assertTrue(link.startswith("https://mac.tail123.ts.net:10000/?__pt="))
            self.assertIn(["tailscale", "funnel", "--bg", "--https=10000", "http://127.0.0.1:51234"], commands)
            previews.reap(root, [])
            self.assertIn(["tailscale", "funnel", "--https=10000", "off"], commands)
            self.assertFalse((root / ".orchestrator" / "output" / "dev-previews" / "main.remote.json").exists())
