"""What an agent may change is decided by the work, not by which AI tool does it (orchestrator/permissions.py)."""
import os
import platform
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from orchestrator import job_scope, mcp_status, permissions, project_scan

TOOLS = {"claude": 'cat "p" | claude -p', "codex": 'cat "p" | codex exec --approve-for-me --skip-git-repo-check',
         "agy": 'cat "p" | agy --dangerously-skip-permissions', "opencode": 'cat "p" | opencode run --model x --auto',
         "pool": 'cat "p" | pool exec --unsafe-auto-allow -p -', "gemini": 'cat "p" | gemini --yolo'}


class Policy(unittest.TestCase):
    def test_only_building_roles_write_and_an_unknown_one_reads(self):
        self.assertEqual({r for r in ("planner", "builder", "reviewer", "debugger", "verifier", "architect", "intake", None, "new-role")
                          if permissions.operation(r) == permissions.BUILD}, {"builder", "debugger"})

    def test_every_provider_gets_the_same_boundary(self):
        for role in ("planner", "builder"):
            seen = []
            with patch.object(job_scope, "sandbox_tool", return_value="/sandbox"), \
                 patch.object(permissions, "_opencode_standalone", return_value=" --standalone"), \
                 patch.object(mcp_status, "configured", return_value={}), \
                 patch.object(job_scope, "confine", side_effect=lambda c, rules: seen.append(rules) or c):
                sent = {name: permissions.enforce(c, role, Path("/work/app")) for name, c in TOOLS.items()}
            self.assertTrue(all(rules == seen[0] for rules in seen), role)
            self.assertIn("opencode run --standalone", sent["opencode"])  # its background service would be outside

    def test_yolo_is_not_an_input(self):
        rules = permissions.boundary(permissions.READ, Path("/work/app"))
        with patch.dict(os.environ, {"ORCHESTRATOR_YOLO": "1"}), patch("orchestrator.ai_providers.yolo_on", return_value=True):
            self.assertEqual(permissions.boundary(permissions.READ, Path("/work/app")), rules)

    def test_without_a_sandbox_only_tools_with_controls_as_strict_run(self):
        with patch.object(job_scope, "sandbox_tool", return_value=None):
            self.assertIn("--sandbox read-only", permissions.enforce(TOOLS["codex"], "planner", Path("/work/app")))
            built = permissions.enforce(TOOLS["codex"], "builder", Path("/work/app"))
            self.assertIn("--sandbox workspace-write", built)
            self.assertNotIn("--approve-for-me", built)
            self.assertTrue(permissions.enforce(TOOLS["claude"], "reviewer", Path("/work/app")).startswith('cat "p" | claude -p'))
            for name in ("agy", "opencode", "pool", "gemini"):
                self.assertFalse(permissions.enforceable(name, "planner"))
                with self.assertRaisesRegex(permissions.Unenforceable, "bubblewrap"):
                    permissions.enforce(TOOLS[name], "planner", Path("/work/app"))
            with self.assertRaises(permissions.Unenforceable):  # its edit mode would reach an opened reference too
                permissions.enforce(TOOLS["claude"], "builder", Path("/work/app"), [Path("/refs")])

    def test_a_tool_that_works_through_its_own_service_is_never_started(self):
        with patch.object(job_scope, "sandbox_tool", return_value="/sandbox"):
            self.assertFalse(permissions.enforceable("hermes", "reviewer"))
            self.assertTrue(permissions.enforceable("copilot", "builder"))
            for role in ("builder", "reviewer"):
                with self.assertRaisesRegex(permissions.Unenforceable, "background service"):
                    permissions.enforce('cat "p" | hermes chat --query-file - -Q', role, Path("/app"))

    def test_a_text_only_model_needs_no_boundary(self):
        with patch.object(job_scope, "sandbox_tool", return_value=None):
            self.assertEqual(permissions.enforce('cat "p" | ollama run qwen', "reviewer", Path("/w")), 'cat "p" | ollama run qwen')

    def test_a_worktrees_shared_git_folder_is_found(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            shared = root / "app" / ".git"
            (shared / "worktrees" / "job").mkdir(parents=True)
            (shared / "worktrees" / "job" / "commondir").write_text("../..\n")
            (root / "wt").mkdir()
            (root / "wt" / ".git").write_text(f"gitdir: {shared / 'worktrees' / 'job'}\n")
            self.assertEqual(permissions._git_dirs(root / "wt"), [shared / "worktrees" / "job", shared])
            rules = permissions.boundary(permissions.BUILD, root / "wt")
            self.assertIn(root / "app" / ".orchestrator", rules.deny_after)  # the job's own record is the project's
            self.assertIn(shared / "hooks", rules.deny_after)

    def test_linux_builds_the_same_rules_in_the_same_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            for name in (".cache", ".ssh", "app/.orchestrator"):
                (home / name).mkdir(parents=True)
            rules = job_scope.Boundary(home=home, deny=[home / ".ssh"], allow=[home / "app"], deny_after=[home / "app/.orchestrator", home / "gone"])
            with patch.object(job_scope.platform, "system", return_value="Linux"), patch.object(job_scope.shutil, "which", return_value="/bin/bwrap"):
                args = shlex.split(job_scope.confine("echo hi", rules))
        self.assertEqual(args[:5], ["/bin/bwrap", "--die-with-parent", "--ro-bind", "/", "/"])
        at = lambda flag, path: next(i for i in range(len(args) - 1) if args[i] == flag and args[i + 1] == str(path))  # noqa: E731
        self.assertLess(at("--bind", home / ".cache"), at("--ro-bind", home / ".ssh"))
        self.assertLess(at("--bind", home / "app"), at("--ro-bind", home / "app/.orchestrator"))
        self.assertNotIn(str(home / "gone"), args)
        self.assertEqual(args[-3:], ["/bin/sh", "-c", "echo hi"])

    def test_only_builders_of_swift_projects_are_told_about_its_sandbox(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(permissions.platform, "system", return_value="Darwin"), \
             patch.object(job_scope, "sandbox_tool", return_value="/sandbox"):
            self.assertEqual(permissions.build_note("builder", Path(tmp)), "")
            (Path(tmp) / "Package.swift").touch()
            self.assertIn("--disable-sandbox", permissions.build_note("debugger", Path(tmp)))
            self.assertEqual(permissions.build_note("reviewer", Path(tmp)), "")
            with patch.object(job_scope, "sandbox_tool", return_value=None):
                self.assertEqual(permissions.build_note("builder", Path(tmp)), "")

    def test_an_agents_push_goes_nowhere_and_fetching_still_works(self):
        env = permissions.environment({**os.environ, "GIT_CONFIG_COUNT": "0"})
        with tempfile.TemporaryDirectory() as tmp:
            run = lambda *a: subprocess.run(["git", *a], cwd=tmp, env=env, capture_output=True, text=True)  # noqa: E731
            run("init", "-q")
            for url in ("https://example.invalid/a.git", "git@example.invalid:a.git", "ssh://example.invalid/a.git"):
                run("remote", "remove", "origin")
                run("remote", "add", "origin", url)
                self.assertTrue(run("remote", "get-url", "--push", "origin").stdout.startswith("orchestrator-publishes-for-agents://"), url)
                self.assertEqual(run("remote", "get-url", "origin").stdout.strip(), url)


@unittest.skipUnless(job_scope.sandbox_tool(), "needs this system's sandbox")
class Enforced(unittest.TestCase):
    """Real processes: what a tool tries, not what it was told."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=Path.home() / ".cache" if (Path.home() / ".cache").is_dir() else None)
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve() / "home"
        self.app, self.other, self.state = self.home / "Projects/app", self.home / "Projects/other", self.home / ".orchestrator"
        for folder in (self.app / ".orchestrator/config", self.app / ".orchestrator/output", self.other, self.state, self.home / ".ssh",
                       self.home / ".config/gh", self.home / ".cache"):
            folder.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(self.app)], check=True)
        (self.app / "code.py").write_text("old")
        (self.app / ".orchestrator/config/settings.json").write_text("key")
        (self.state / "ui_token").write_text("token")
        (self.home / ".config/gh/hosts.yml").write_text("login")
        for patched in (patch.object(Path, "home", return_value=self.home), patch.dict(os.environ, {"ORCHESTRATOR_USER_STATE_DIR": str(self.state)}),
                        patch.object(job_scope, "_temporary", return_value=[])):
            patched.start()
            self.addCleanup(patched.stop)

    def attempt(self, script: str, role: str, **options) -> subprocess.CompletedProcess:
        return subprocess.run(permissions.enforce(script, role, self.app, **options), shell=True, cwd=self.app, capture_output=True, text=True)

    def wrote(self, path: Path, role: str, **options) -> bool:
        before = path.read_text() if path.exists() else None
        self.attempt(f"echo changed > {shlex.quote(str(path))}", role, **options)
        return (path.read_text() if path.exists() else None) != before

    def test_a_reviewer_reads_the_project_and_changes_nothing(self):
        self.assertEqual(self.attempt("cat code.py", "reviewer").stdout, "old")
        for path in (self.app / "code.py", self.app / "new.py", self.app / ".git/HEAD", self.other / "x"):
            self.assertFalse(self.wrote(path, "reviewer"), path)

    def test_a_builder_changes_the_project_and_nothing_that_decides_or_holds_more(self):
        self.assertTrue(self.wrote(self.app / "code.py", "builder"))
        self.assertTrue(self.wrote(self.home / ".cache/tool", "builder"))
        for path in (self.other / "x", self.home / "Desktop.txt", self.state / "projects.json", self.home / ".ssh/authorized_keys",
                     self.home / ".zshrc", self.home / ".config/gh/hosts.yml", self.app / ".orchestrator/config/settings.json",
                     self.app / ".git/hooks/pre-commit", self.app / ".git/config"):
            self.assertFalse(self.wrote(path, "builder"), path)

    def test_a_builder_can_commit(self):
        done = self.attempt("git add code.py && git -c user.name=t -c user.email=t@example.com commit -qm done && git log --oneline", "builder")
        self.assertIn("done", done.stdout, done.stderr)

    def test_orchestrators_secrets_cannot_be_read(self):
        for path in (self.state / "ui_token", self.app / ".orchestrator/config/settings.json"):
            self.assertEqual(self.attempt(f"cat {shlex.quote(str(path))}", "builder").stdout, "", path)

    def test_only_building_can_open_the_projects_ignored_keys_and_new_code_can_be_reviewed(self):
        subprocess.run(["git", "init", "-q"], cwd=self.app, check=True)
        (self.app / ".gitignore").write_text("*.pem\n")
        for name in ("sign.pem", ".env.local", "token.py"):
            (self.app / name).write_text("value")
        for name, reviewer, builder in (("sign.pem", False, True), (".env.local", False, True), ("token.py", True, True)):
            self.assertEqual(self.attempt(f"cat {name}", "reviewer").stdout == "value", reviewer, name)
            self.assertEqual(self.attempt(f"cat {name}", "builder").stdout == "value", builder, name)

    def test_sign_ins_in_the_home_folder_cannot_be_read_by_any_work(self):
        for name in (".ssh/id_ed25519", ".ssh/id_ed25519.pub", ".ssh/config", ".aws/credentials", ".netrc", ".npmrc"):
            (self.home / name).parent.mkdir(parents=True, exist_ok=True)
            (self.home / name).write_text("value")
        with patch.object(permissions, "_cloud_model", return_value=False):
            for role in ("reviewer", "builder"):
                read = {n for n in (".ssh/id_ed25519", ".ssh/id_ed25519.pub", ".ssh/config", ".aws/credentials", ".netrc", ".npmrc")
                        if self.attempt(f"cat {shlex.quote(str(self.home / n))}", role).stdout == "value"}
                self.assertEqual(read, {".ssh/id_ed25519.pub", ".ssh/config", ".npmrc"}, role)

    def test_a_question_about_the_project_cannot_open_its_keys(self):
        (self.app / "server").mkdir()
        for name in (".env", "server/.env.local", "server/push.p8"):
            (self.app / name).write_text("key")
        private = project_scan.secret_files(self.app)
        for name in (".env", "server/.env.local", "server/push.p8"):
            self.assertEqual(self.attempt(f"cat {name}", "reviewer", private=private).stdout, "", name)
        self.assertEqual(self.attempt("cat code.py", "reviewer", private=private).stdout, "old")

    def test_moving_the_folder_above_a_protected_file_does_not_free_it(self):
        self.attempt(f"mv {self.home}/.config {self.home}/.moved && echo x > {self.home}/.moved/gh/hosts.yml", "builder")
        self.assertEqual((self.home / ".config/gh/hosts.yml").read_text(), "login")

    def test_what_is_protected_cannot_be_created_either(self):
        (self.home / ".claude").mkdir()
        shutil.rmtree(self.app / ".git/hooks", ignore_errors=True)
        for path in (".claude/settings.json", ".config/git/config", "Projects/app/.git/hooks/post-commit", "Projects/app/.git/config.worktree",
                     "Projects/app/.worktrees/x", ".zshrc"):
            self.attempt(f"mkdir -p {shlex.quote(str((self.home / path).parent))}; echo changed > {shlex.quote(str(self.home / path))}", "builder")
            target = self.home / path
            self.assertFalse(target.is_file() and "changed" in target.read_text(), path)

    def test_a_protected_folder_in_the_project_stays_so(self):
        (self.app / "refs").mkdir()
        self.assertFalse(self.wrote(self.app / "refs/a.png", "builder", protect=[self.app / "refs"]))

    def test_only_a_builder_gets_the_report_it_was_asked_for(self):
        report = self.app / ".orchestrator/output/ux-screens.json"
        self.assertFalse(self.wrote(report, "reviewer", reports=[report]))
        self.assertFalse(self.wrote(report, "builder"))
        self.assertTrue(self.wrote(report, "builder", reports=[report]))
        self.assertFalse(self.wrote(report.with_name("result.json"), "builder", reports=[report]))

    def test_a_worktree_under_orchestrators_own_folder_can_still_be_built_in(self):
        work = self.state / "worktrees/app/job"
        work.mkdir(parents=True)
        subprocess.run(permissions.enforce("echo hi > made", "builder", work), shell=True, cwd=work)
        self.assertTrue((work / "made").exists())
        self.assertFalse(self.wrote(self.state / "worktrees/other", "builder"))


if __name__ == "__main__":
    unittest.main()
