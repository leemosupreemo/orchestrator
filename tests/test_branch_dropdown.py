"""Branch grouping and downloads, using disposable local Git remotes."""
import json
import subprocess
import tempfile
import unittest
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import patch

from orchestrator.web import server as ui


class BranchDownloadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.root = self.base / 'repo'
        self.remote = self.base / 'origin.git'
        self.root.mkdir()
        self.git('init', '-q', '-b', 'main')
        self.git('config', 'user.name', 'Test')
        self.git('config', 'user.email', 'test@example.test')
        (self.root / 'file.txt').write_text('original\n')
        self.git('add', 'file.txt')
        self.git('commit', '-qm', 'initial')
        self.git('init', '--bare', '-q', str(self.remote))
        self.git('remote', 'add', 'origin', str(self.remote))
        self.git('push', '-qu', 'origin', 'main')
        self.git('remote', 'set-head', 'origin', 'main')
        self.add_remote_branch('feature/new')
        runtime = self.root / '.orchestrator'
        runtime.mkdir()
        (runtime / 'project.json').write_text(json.dumps({'project_name': 'Demo', 'code_host': 'git'}))
        (self.root / '.git/info/exclude').write_text('.orchestrator/\n')

    def git(self, *args, cwd=None):
        return subprocess.run(['git', *args], cwd=cwd or self.root, check=True,
                              capture_output=True, text=True).stdout.strip()

    def add_remote_branch(self, name):
        self.git('branch', name)
        self.git('push', '-q', 'origin', name)
        self.git('branch', '-D', name)

    def execute(self, argv):
        return subprocess.run(argv, cwd=self.root, check=True, capture_output=True, text=True)

    def test_both_state_payloads_offer_only_remote_branches_missing_locally(self):
        with patch.object(ui, 'auto_discover_local_projects'), \
             patch.object(ui, 'load_recent_projects', return_value={'projects': []}), \
             patch.object(ui, 'get_project_languages', return_value=[]), \
             patch.object(ui, 'github_repos', return_value={'repos': []}):
            states = [ui.git_state(self.root), ui.project_state(self.root)]
        for state in states:
            self.assertIn('download_branches', state)
            self.assertEqual(state['branches'], ['main'])
            self.assertEqual(state['download_branches'], [
                {'name': 'feature/new', 'ref': 'origin/feature/new', 'remote': 'origin'},
            ])

    def test_download_fetches_the_latest_commit_and_sets_tracking(self):
        writer = self.base / 'writer'
        self.git('clone', '-q', str(self.remote), str(writer))
        self.git('checkout', '-q', 'feature/new', cwd=writer)
        self.git('-c', 'user.name=Test', '-c', 'user.email=test@example.test', 'commit',
                 '--allow-empty', '-qm', 'new remote commit', cwd=writer)
        latest = self.git('rev-parse', 'HEAD', cwd=writer)
        self.git('push', '-q', 'origin', 'feature/new', cwd=writer)
        self.assertNotEqual(self.git('rev-parse', 'origin/feature/new'), latest)
        self.execute(ui.build_git_checkout({'branch': 'remote:origin/feature/new'}, self.root))
        self.assertEqual(self.git('branch', '--show-current'), 'feature/new')
        self.assertEqual(self.git('rev-parse', 'HEAD'), latest)
        self.assertEqual(self.git('rev-parse', '--abbrev-ref', '@{upstream}'), 'origin/feature/new')

    def test_download_can_stash_changes_before_switching(self):
        (self.root / 'file.txt').write_text('local work\n')
        self.execute(ui.build_stash_checkout({'branch': 'remote:origin/feature/new'}, self.root))
        self.assertEqual(self.git('branch', '--show-current'), 'feature/new')
        self.assertEqual((self.root / 'file.txt').read_text(), 'original\n')
        self.assertIn('local work', self.git('stash', 'show', '-p'))

    def test_download_rejects_unknown_refs_and_existing_local_branches(self):
        for branch in ('remote:origin/missing', 'remote:origin/main', 'remote:origin/feature/new;echo bad'):
            with self.subTest(branch=branch), self.assertRaises(ui.UIError):
                ui.build_git_checkout({'branch': branch}, self.root)

    def test_download_keeps_branch_names_out_of_shell_code(self):
        name = 'feature/$(touch${IFS}owned)'
        self.add_remote_branch(name)
        self.execute(ui.build_git_checkout({'branch': 'remote:origin/' + name}, self.root))
        self.assertEqual(self.git('branch', '--show-current'), name)
        self.assertFalse((self.root / 'owned').exists())

    def test_choices_keep_remote_identity_and_exclude_local_names(self):
        self.git('remote', 'add', 'team/fork', str(self.remote))
        self.git('fetch', '-q', 'team/fork')
        state = ui.git_state(self.root)
        self.assertIn('download_branches', state)
        self.assertEqual({b['ref'] for b in state['download_branches']},
                         {'origin/feature/new', 'team/fork/feature/new'})
        self.assertEqual({b['name'] for b in state['download_branches']}, {'feature/new'})
        self.git('branch', 'feature/new')
        self.assertEqual(ui.git_state(self.root)['download_branches'], [])

    def test_download_honors_custom_fetch_mapping_instead_of_fetching_a_different_branch(self):
        self.git('symbolic-ref', '--delete', 'refs/remotes/origin/HEAD')
        self.git('update-ref', '-d', 'refs/remotes/origin/main')
        self.git('update-ref', '-d', 'refs/remotes/origin/feature/new')
        self.git('config', '--replace-all', 'remote.origin.fetch', '+refs/heads/release/*:refs/remotes/origin/*')
        self.add_remote_branch('release/v1')
        expected = self.git('rev-parse', 'HEAD')
        different = self.git('commit-tree', 'HEAD^{tree}', '-p', 'HEAD', '-m', 'different branch')
        self.git('update-ref', 'refs/heads/v1', different)
        self.git('push', '-q', 'origin', 'v1')
        self.git('branch', '-D', 'v1')
        self.assertEqual(ui.git_state(self.root)['download_branches'], [
            {'name': 'release/v1', 'ref': 'origin/v1', 'remote': 'origin'},
        ])
        self.execute(ui.build_git_checkout({'branch': 'remote:origin/v1'}, self.root))
        self.assertEqual(self.git('branch', '--show-current'), 'release/v1')
        self.assertEqual(self.git('rev-parse', 'HEAD'), expected)
        self.assertEqual(self.git('config', 'branch.release/v1.merge'), 'refs/heads/release/v1')

    def test_download_does_not_offer_branches_excluded_by_fetch_configuration(self):
        self.git('config', '--add', 'remote.origin.fetch', '^refs/heads/feature/*')
        self.assertEqual(ui.git_state(self.root)['download_branches'], [])

    def test_choices_include_recent_branch_with_latest_commit(self):
        state = ui.git_state(self.root)
        self.assertEqual(state['recent_branch'], 'main')

        self.git('checkout', '-q', '-b', 'feature/recent')
        (self.root / 'file2.txt').write_text('recent\n')
        self.git('add', 'file2.txt')
        self.git('commit', '-qm', 'newer commit')

        state = ui.git_state(self.root)
        self.assertEqual(state['recent_branch'], 'feature/recent')


class GroupedBranchMarkupTests(unittest.TestCase):
    def render(self, branches, current, downloads, elsewhere=None, last=None, recent=None):
        static = Path(__file__).resolve().parents[1] / 'orchestrator/web/static'
        script = r"""
const fs = require('fs'), vm = require('vm');
const source = fs.readFileSync(process.argv[1], 'utf8');
const input = JSON.parse(process.argv[3]);
const context = {state: {project: {last_branch: input.last, recent_branch: input.recent}}};
vm.createContext(context);
vm.runInContext(fs.readFileSync(process.argv[2], 'utf8'), context);
context.esc = context.Html.escape;
vm.runInContext(source.slice(source.indexOf('function branchOptions('), source.indexOf('// The branch you last chose')), context);
process.stdout.write(context.branchOptions(input.branches, input.current, input.elsewhere, input.downloads));
"""
        values = {'branches': branches, 'current': current, 'downloads': downloads, 'elsewhere': elsewhere or {}, 'last': last, 'recent': recent}
        return subprocess.run(['node', '-e', script, str(static / 'app.js'), str(static / 'html.js'), json.dumps(values)],
                              check=True, capture_output=True, text=True).stdout

    def test_remote_only_repository_does_not_appear_to_have_already_selected_a_download(self):
        rendered = self.render([], 'main', [{'name': 'feature', 'ref': 'origin/feature', 'remote': 'origin'}])
        self.assertIn('<option value="" selected disabled>main</option>', rendered)
        self.assertNotIn('Installed locally', rendered)
        self.assertIn('<optgroup label="Download">', rendered)

    def test_local_group_is_first_and_remote_options_preserve_identity(self):
        rendered = self.render(['main', 'local&branch'], 'main', [
            {'name': 'feature<new>', 'ref': 'origin/feature<new>', 'remote': 'origin'},
            {'name': 'feature<new>', 'ref': 'fork/feature<new>', 'remote': 'fork'},
        ], {'local&branch': '/other'}, 'local&branch')

        class Options(HTMLParser):
            def __init__(self):
                super().__init__()
                self.groups, self.options, self.text = [], [], []
            def handle_starttag(self, tag, attrs):
                attrs = dict(attrs)
                if tag == 'optgroup': self.groups.append(attrs['label'])
                if tag == 'option': self.options.append((self.groups[-1], attrs))
            def handle_data(self, data): self.text.append(data)

        parsed = Options()
        parsed.feed(rendered)
        self.assertEqual(parsed.groups, ['Installed locally', 'Download'])
        self.assertEqual([attrs['value'] for _, attrs in parsed.options],
                         ['local&branch', 'main', 'remote:origin/feature<new>', 'remote:fork/feature<new>'])
        self.assertIn('selected', parsed.options[1][1])
        self.assertIn('local&branch (Last used) (Existing workspace)', parsed.text)
        self.assertNotIn('<new>', rendered)

    def test_branch_with_most_recent_commit_has_subtle_highlight_and_subtext(self):
        rendered = self.render(['main', 'feature/recent'], 'main', [], recent='feature/recent')
        self.assertIn('class="branch-recent"', rendered)
        self.assertIn('feature/recent (Recent commit)', rendered)
        self.assertNotIn('main (Recent commit)', rendered)

    def test_download_branch_with_most_recent_commit_has_subtle_highlight_and_subtext(self):
        rendered = self.render(['main'], 'main', [
            {'name': 'feature/download', 'ref': 'origin/feature/download', 'remote': 'origin'},
        ], recent='remote:origin/feature/download')
        self.assertIn('class="branch-recent"', rendered)
        self.assertIn('feature/download (origin) (Recent commit)', rendered)


class WorkspaceBranchSwitchingTests(unittest.TestCase):
    def test_workspaces_elsewhere_and_switch_branch_logic(self):
        import tempfile
        from orchestrator.web import server as ui

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            subprocess.run(["git", "init", "-b", "main"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=root, check=True, capture_output=True)
            (root / "a.txt").write_text("hi")
            subprocess.run(["git", "add", "a.txt"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=root, check=True, capture_output=True)
            wt = Path(tmp) / "repo-wt"
            subprocess.run(["git", "worktree", "add", "-b", "feature/wt", str(wt)], cwd=root, check=True, capture_output=True)

            ws = ui.workspaces_elsewhere(root)
            self.assertIn("feature/wt", ws)
            self.assertTrue(ws["feature/wt"]["accessible"])
            self.assertIsNone(ws["feature/wt"]["active_job"])
            self.assertTrue(ws["feature/wt"]["machine"])

        app = (Path(__file__).resolve().parents[1] / "orchestrator/web/static/app.js").read_text()
        fn = app[app.index("async function switchBranch("):app.index("document.addEventListener(\"change\"", app.index("async function switchBranch("))]
        self.assertIn('api("workspace/open"', fn)
        self.assertIn("Job in progress", fn)
        self.assertIn("Branch unavailable", fn)
        self.assertIn('"Retry"', fn)
        self.assertNotIn("is open in another folder", fn)


class WorkspaceIntegrationTests(unittest.TestCase):
    """End-to-end HTTP tests for project_root vs workspace_root separation and branch switching."""

    def setUp(self):
        import tempfile, threading, urllib.request, urllib.error
        from orchestrator.web import server as ui
        from orchestrator import folder_lock

        self.ui = ui
        self.folder_lock = folder_lock
        self.urllib_request = urllib.request
        self.urllib_error = urllib.error
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.root = base / "repo"
        self.root.mkdir()
        subprocess.run(["git", "init", "-b", "main"], cwd=self.root, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=self.root, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=self.root, check=True, capture_output=True)
        (self.root / "app.txt").write_text("main\n")
        subprocess.run(["git", "add", "app.txt"], cwd=self.root, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=self.root, check=True, capture_output=True)

        # Create .orchestrator project config and a job in project_root
        orch = self.root / ".orchestrator"
        (orch / "jobs").mkdir(parents=True)
        (orch / "project.json").write_text(json.dumps({"scheme": "DemoScheme"}))
        (orch / "jobs" / "20261201-job-1.json").write_text(json.dumps({
            "id": "20261201-job-1",
            "title": "Main project job",
            "status": "planned",
        }))

        self.wt = base / "repo-wt"
        subprocess.run(["git", "worktree", "add", "-b", "feature/wt", str(self.wt)], cwd=self.root, check=True, capture_output=True)

        # Uncommitted changes in both workspaces
        (self.root / "dirty-main.txt").write_text("main dirty\n")
        (self.wt / "dirty-wt.txt").write_text("wt dirty\n")

        self.server = ui.UIServer(("127.0.0.1", 0), self.root)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        try:
            with self.server.sessions._lock:
                active = list(self.server.sessions._sessions.values())
            for sess in active:
                try:
                    sess.stop(reason="test")
                except Exception:
                    pass
        except Exception:
            pass
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def _req(self, path: str, method: str = "GET", body: dict | None = None, workspace: Path | None = None):
        headers = {"Authorization": f"Bearer {self.server.token}"}
        if workspace is not None:
            headers["X-Orchestrator-Workspace"] = str(workspace)
        data = None
        if method == "POST":
            headers["Content-Type"] = "application/json"
            headers["X-Orchestrator-UI"] = "1"
            data = json.dumps(body or {}).encode()
        req = self.urllib_request.Request(f"{self.base_url}/api/{path}", data=data, headers=headers, method=method)
        try:
            with self.urllib_request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode())
        except self.urllib_error.HTTPError as err:
            return err.code, json.loads(err.read().decode())

    def test_open_worktree_preserves_project_root_jobs_settings_and_dirty_files(self):
        status, res = self._req("workspace/open", method="POST", body={"branch": "feature/wt"})
        self.assertEqual(status, 200)
        self.assertEqual(Path(res["project_root"]).resolve(), self.root.resolve())
        self.assertEqual(Path(res["workspace_root"]).resolve(), self.wt.resolve())
        # Shared server.root MUST NOT mutate
        self.assertEqual(self.server.root.resolve(), self.root.resolve())
        self.assertEqual(res["project"]["branch"], "feature/wt")
        self.assertEqual(res["project"]["scheme"], "DemoScheme")
        self.assertTrue(res["project"]["configured"])

        # Session 1 with X-Orchestrator-Workspace sees feature/wt + dirty-wt.txt, but still sees project jobs
        s1, st1 = self._req("state", workspace=self.wt)
        self.assertEqual(s1, 200)
        self.assertEqual(st1["project"]["branch"], "feature/wt")
        self.assertEqual(Path(st1["project"]["root"]).resolve(), self.root.resolve())
        s_jobs, jobs_res = self._req("jobs", workspace=self.wt)
        self.assertEqual(s_jobs, 200)
        self.assertTrue(any(j["id"] == "20261201-job-1" for j in jobs_res.get("jobs", [])))
        _, git1 = self._req("git", workspace=self.wt)
        self.assertEqual(git1["branch"], "feature/wt")
        self.assertTrue(any(c["path"] == "dirty-wt.txt" for c in git1["changes"]))

        # Session 2 without workspace header independently stays on main
        s2, st2 = self._req("state")
        self.assertEqual(s2, 200)
        self.assertEqual(st2["project"]["branch"], "main")
        _, git2 = self._req("git")
        self.assertEqual(git2["branch"], "main")
        self.assertTrue(any(c["path"] == "dirty-main.txt" for c in git2["changes"]))

        # Switch back from worktree to main
        status_back, res_back = self._req("workspace/open", method="POST", body={"branch": "main"}, workspace=self.wt)
        self.assertEqual(status_back, 200)
        self.assertEqual(Path(res_back["workspace_root"]).resolve(), self.root.resolve())
        self.assertEqual(res_back["project"]["branch"], "main")
        self.assertTrue((self.root / "dirty-main.txt").exists())
        self.assertTrue((self.wt / "dirty-wt.txt").exists())

    def test_active_job_workspace_viewable_but_write_protected(self):
        with self.folder_lock.hold(self.wt, job="20261201-job-1", title="Active WT Job"):
            _, st = self._req("state")
            ws_info = st["project"]["workspaces"]["feature/wt"]
            self.assertEqual(ws_info["active_job"]["id"], "20261201-job-1")
            # Viewing the active job's workspace still works
            s_open, _ = self._req("workspace/open", method="POST", body={"branch": "feature/wt"})
            self.assertEqual(s_open, 200)
            s_git, git_wt = self._req("git", workspace=self.wt)
            self.assertEqual(s_git, 200)
            self.assertEqual(git_wt["branch"], "feature/wt")
            # Conflicting git checkout on that active workspace is rejected with 409
            s_run, err = self._req("runs", method="POST", body={"action": "git_checkout", "params": {"branch": "main"}}, workspace=self.wt)
            self.assertEqual(s_run, 409)
            self.assertIn("Active WT Job", err["error"])

    def test_failed_workspace_switch_leaves_context_unchanged(self):
        status, err = self._req("workspace/open", method="POST", body={"branch": "nonexistent-branch"})
        self.assertEqual(status, 404)
        self.assertEqual(self.server.root.resolve(), self.root.resolve())
        _, st = self._req("state")
        self.assertEqual(st["project"]["branch"], "main")

    def test_push_and_tracking_target_selected_workspace_branch(self):
        remote = Path(self.tmp.name) / "origin.git"
        subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
        subprocess.run(["git", "remote", "add", "origin", str(remote)], cwd=self.root, check=True, capture_output=True)
        subprocess.run(["git", "push", "-u", "origin", "main"], cwd=self.root, check=True, capture_output=True)
        subprocess.run(["git", "push", "-u", "origin", "feature/wt"], cwd=self.wt, check=True, capture_output=True)
        # Add a commit on feature/wt only
        (self.wt / "wt-only.txt").write_text("wt commit\n")
        subprocess.run(["git", "add", "wt-only.txt"], cwd=self.wt, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "wt commit"], cwd=self.wt, check=True, capture_output=True)

        # Change tracking branch on feature/wt via POST /api/git/tracking
        s_trk, res_trk = self._req("git/tracking", method="POST", body={"upstream": "origin/feature/wt"}, workspace=self.wt)
        self.assertEqual(s_trk, 200)
        self.assertTrue(res_trk["ok"])
        wt_upstream = subprocess.run(["git", "rev-parse", "--abbrev-ref", "@{upstream}"], cwd=self.wt, capture_output=True, text=True).stdout.strip()
        main_upstream = subprocess.run(["git", "rev-parse", "--abbrev-ref", "@{upstream}"], cwd=self.root, capture_output=True, text=True).stdout.strip()
        self.assertEqual(wt_upstream, "origin/feature/wt")
        self.assertEqual(main_upstream, "origin/main")

        # Push from selected workspace pushes feature/wt, not main
        s_push, res_push = self._req("runs", method="POST", body={"action": "git_push"}, workspace=self.wt)
        self.assertEqual(s_push, 201)
        run_id = (res_push.get("run") or res_push)["id"]
        sess = self.server.sessions.get(run_id)
        for _ in range(50):
            if not sess.running:
                break
            import time
            time.sleep(0.05)
        self.assertEqual(Path(sess.cwd).resolve(), self.wt.resolve())
        self.assertEqual(sess.exit_code, 0)
        wt_head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.wt, capture_output=True, text=True).stdout.strip()
        remote_wt_head = subprocess.run(["git", "--git-dir", str(remote), "rev-parse", "refs/heads/feature/wt"], capture_output=True, text=True).stdout.strip()
        self.assertEqual(remote_wt_head, wt_head)

    def test_builds_tests_and_new_jobs_respect_selected_workspace(self):
        from unittest import mock
        from types import SimpleNamespace
        fake_sess = SimpleNamespace(
            id="run-test", running=False, exit_code=0, stopped=False,
            summary=lambda: {"id": "run-test", "running": False},
        )
        with mock.patch.object(self.server.sessions, "start", return_value=fake_sess) as start_spy:
            for action_name, params in [
                ("build", {}),
                ("test", {}),
                ("new_job", {"type": "bug", "summary": "Fix crash in worktree"}),
            ]:
                s, _ = self._req("runs", method="POST", body={"action": action_name, "params": params}, workspace=self.wt)
                self.assertEqual(s, 201, f"{action_name} failed")
                args, _kwargs = start_spy.call_args
                # args: (key, title, argv, cwd, env, log_dir)
                self.assertEqual(Path(args[3]).resolve(), self.wt.resolve(), f"{action_name} cwd was not wt")
                self.assertEqual(Path(args[4]["ORCHESTRATOR_PROJECT_ROOT"]).resolve(), self.wt.resolve())
                self.assertEqual(Path(args[4]["ORCHESTRATOR_RUNTIME_DIR"]).resolve(), (self.root / ".orchestrator").resolve())

    def test_invalid_or_deleted_workspace_never_redirects_writes(self):
        missing = Path(self.tmp.name) / "deleted-wt"
        for method, path, body in [
            ("GET", "state", None),
            ("POST", "git/tracking", {"upstream": "origin/main"}),
            ("POST", "runs", {"action": "git_push"}),
            ("POST", "runs", {"action": "build"}),
            ("POST", "runs", {"action": "git_checkout", "params": {"branch": "main"}}),
        ]:
            status, err = self._req(path, method=method, body=body, workspace=missing)
            self.assertEqual(status, 409, f"{method} {path} did not reject missing workspace")
            self.assertEqual(err.get("code"), "workspace_unavailable")
        self.assertEqual(self.server.root.resolve(), self.root.resolve())

    def test_authoritative_job_records_detect_ownership_and_branch_switch_preserves_jobs(self):
        job_path = self.root / ".orchestrator" / "jobs" / "20261201-job-1.json"
        job_path.write_text(json.dumps({
            "id": "20261201-job-1",
            "title": "Authoritative WT Job",
            "status": "running",
            "active_run": "run-abc",
            "worktree": str(self.wt),
        }))
        _, st = self._req("state")
        ws_info = st["project"]["workspaces"]["feature/wt"]
        self.assertIsNotNone(ws_info["active_job"])
        self.assertEqual(ws_info["active_job"]["id"], "20261201-job-1")
        self.assertEqual(ws_info["active_job"]["title"], "Authoritative WT Job")

        # Switching branches preserves existing job assignments
        s_open, _ = self._req("workspace/open", method="POST", body={"branch": "feature/wt"})
        self.assertEqual(s_open, 200)
        saved_job = json.loads(job_path.read_text())
        self.assertEqual(Path(saved_job["worktree"]).resolve(), self.wt.resolve())
        self.assertEqual(saved_job["id"], "20261201-job-1")

        # Conflicting mutating operations on that job-owned workspace are blocked
        for method, path, body in [
            ("POST", "git/tracking", {"upstream": "origin/main"}),
            ("POST", "runs", {"action": "git_checkout", "params": {"branch": "main"}}),
            ("POST", "runs", {"action": "git_push"}),
            ("POST", "runs", {"action": "build"}),
            ("POST", "runs", {"action": "test"}),
            ("POST", "runs", {"action": "new_job", "params": {"type": "bug", "summary": "Conflicting job"}}),
        ]:
            s_run, err = self._req(path, method=method, body=body, workspace=self.wt)
            self.assertEqual(s_run, 409, f"{path} was not blocked on occupied workspace")
            self.assertIn("Authoritative WT Job", err["error"])

        # Independent work in the unoccupied main checkout still works
        from unittest import mock
        with mock.patch.object(self.server.sessions, "start", wraps=self.server.sessions.start) as start_spy:
            s_main, _ = self._req("runs", method="POST", body={"action": "build"})
            self.assertEqual(s_main, 201)
            self.assertEqual(Path(start_spy.call_args[0][3]).resolve(), self.root.resolve())

    def test_job_lifecycle_preserves_workspace_across_pause_branch_switch_and_resume(self):
        from unittest import mock
        from orchestrator import parallel_jobs

        # 1. Open existing worktree
        s_open, _ = self._req("workspace/open", method="POST", body={"branch": "feature/wt"})
        self.assertEqual(s_open, 200)

        # 2. Create a job on feature/wt and verify workspace/branch fields are persisted
        created_job_id = "20261218-job-2"
        job_file = self.root / ".orchestrator" / "jobs" / f"{created_job_id}.json"
        captured_fields: list[dict] = []
        orig_watch = self.ui.UIHandler._watch_for_created_job

        def fake_watch(handler_self, session, root, linked=None, attachments=None, tag=None, defect_of=None, fields=None):
            captured_fields.append(dict(fields or {}))
            job_file.write_text(json.dumps({
                "id": created_job_id,
                "title": "Lifecycle WT Job",
                "status": "paused",
                "branch": "feature/wt",
                "branch_mode": "current",
                **(fields or {}),
            }))

        with mock.patch.object(self.ui.UIHandler, "_watch_for_created_job", fake_watch), \
             mock.patch.object(self.server.sessions, "start", wraps=self.server.sessions.start):
            s_new, _ = self._req(
                "runs", method="POST",
                body={"action": "new_job", "params": {"type": "bug", "summary": "Fix bug in wt", "branch_mode": "current"}},
                workspace=self.wt,
            )
            self.assertEqual(s_new, 201)

        self.assertTrue(captured_fields)
        self.assertEqual(Path(captured_fields[0]["workspace_root"]).resolve(), self.wt.resolve())
        self.assertTrue(captured_fields[0]["user_workspace"])
        self.assertEqual(captured_fields[0]["branch_override"], "feature/wt")

        # 3. Switch the UI back to main
        s_back, _ = self._req("workspace/open", method="POST", body={"branch": "main"}, workspace=self.wt)
        self.assertEqual(s_back, 200)

        # 4. Resume the original job while UI is on main; verify it executes in self.wt
        with mock.patch.object(self.server.sessions, "start", wraps=self.server.sessions.start) as start_spy:
            s_res, _ = self._req("runs", method="POST", body={"action": "resume", "params": {"job": created_job_id}})
            self.assertEqual(s_res, 201)
            args, _ = start_spy.call_args
            self.assertEqual(Path(args[3]).resolve(), self.wt.resolve())
            self.assertEqual(Path(args[4]["ORCHESTRATOR_PROJECT_ROOT"]).resolve(), self.wt.resolve())
            self.assertEqual(Path(args[4]["ORCHESTRATOR_RUNTIME_DIR"]).resolve(), (self.root / ".orchestrator").resolve())

        # 5. Cleanup never removes a user-managed workspace
        saved = json.loads(job_file.read_text())
        saved["worktree"] = str(self.wt)
        self.assertFalse(parallel_jobs.remove(self.root, saved, force=True))
        self.assertTrue(self.wt.is_dir())
