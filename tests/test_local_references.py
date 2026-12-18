"""Files and folders used where they are on a computer (orchestrator/local_references.py): only in allowed folders, never changed, and
work that needs one only where it is."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from orchestrator import local_references as local, placement, references
from orchestrator.job_scope import protect_command
from tests.test_web_ui import UI_HEADERS, ServerTestCase, ui

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "orchestrator" / "scripts"))


class Folders(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = home = Path(tmp.name).resolve() / "Users" / "me"
        self.game = self.home / "Games" / "DAoC"
        (self.game / "zones").mkdir(parents=True)
        (self.game / "zones" / "zone000.mpk").write_text("texture")
        (self.home / "private.txt").write_text("secret")
        (self.game / "leak").symlink_to(self.home)
        (self.game / "leak.txt").symlink_to(self.home / "private.txt")
        (self.game / ".hidden").write_text("x")
        self.project = self.home / "Projects" / "App"
        self.project.mkdir(parents=True)
        for p in (patch.object(local, "_file", lambda: home / ".state" / "reference_folders.json"),
                  patch.object(local, "this_computer", lambda: "Pro"), patch.object(Path, "home", lambda: home)):
            p.start()
            self.addCleanup(p.stop)

    def ref(self, computer="Pro", path=None):
        return local.record({"computer": computer, "path": path or str(self.game), "folder": True}, self.project)


class AllowedFolderTests(Folders):
    def test_nothing_can_be_used_until_its_folder_is_allowed(self):
        self.assertEqual(local.browse()["entries"], [])
        for use in (lambda: local.browse(str(self.game)), self.ref):
            with self.assertRaises(local.LocalReferenceError):
                use()
        local.allow(str(self.game))
        self.assertEqual(self.ref()["locations"], [{"computer": "Pro", "path": str(self.game)}])

    def test_links_that_lead_outside_and_hidden_files_are_neither_listed_nor_usable(self):
        local.allow(str(self.game))
        self.assertEqual([e["name"] for e in local.browse(str(self.game))["entries"]], ["zones"])
        for path in ("leak", "leak.txt", "leak/private.txt", "../../private.txt"):
            with self.assertRaises(local.LocalReferenceError, msg=path):
                local.usable(str(self.game / path))

    def test_whole_homes_disks_and_folders_with_keys_are_refused(self):
        for name in (".ssh", "Library/Keychains"):
            (self.home / name).mkdir(parents=True)
        for path in ("/", "/Users", str(self.home), str(self.home.parent), str(self.home / ".ssh"), str(self.home / "Library/Keychains"),
                     "Games", str(self.home / "gone")):
            with self.assertRaises(local.LocalReferenceError, msg=path):
                local.allow(path)
        self.assertEqual(local.folders(), [])

    @unittest.skipUnless(sys.platform == "darwin", "macOS ignores case in paths")
    def test_another_spelling_of_a_path_is_the_same_path(self):
        (self.home / ".ssh").mkdir()
        if not (self.home / ".SSH").exists():
            self.skipTest("this disk is case sensitive")
        with self.assertRaises(local.LocalReferenceError):
            local.allow(str(self.home / ".SSH"))
        self.assertEqual(local.allow(str(self.home / "games" / "daoc")), str(self.game))

    def test_hidden_files_and_folders_are_refused_wherever_they_are(self):
        for name in (".kube", ".local/share/keyrings"):
            (self.home / name).mkdir(parents=True)
            with self.assertRaises(local.LocalReferenceError, msg=name):
                local.allow(str(self.home / name))
        secrets = self.home / "Games" / "other" / ".orchestrator" / "config"
        secrets.mkdir(parents=True)
        (secrets / "settings.json").write_text("key")
        local.allow(str(self.home / "Games"))
        for path in (secrets / "settings.json", self.game / ".hidden"):
            with self.assertRaises(local.LocalReferenceError):
                local.record({"path": str(path)}, self.project)

    def test_private_folders_are_found_through_links(self):
        real = self.home / "dotfiles" / "settings"
        real.mkdir(parents=True)
        (self.home / ".config").symlink_to(real)
        with self.assertRaises(local.LocalReferenceError):
            local.allow(str(real))

    def test_a_folder_holding_the_project_is_refused(self):
        local.allow(str(self.home / "Projects"))
        for path in (self.home / "Projects", self.project):
            with self.assertRaises(local.LocalReferenceError):
                self.ref(path=str(path))

    def test_stopping_stops_what_was_already_added(self):
        local.allow(str(self.game))
        job = {"reference_artifacts": [self.ref()]}
        self.assertEqual(local.missing(job), "")
        local.disallow(str(self.game))
        self.assertIn("can't be read", local.missing(job))
        self.assertEqual(local.named_in(f"Folder on Pro, read-only: `{self.game}`", self.project), [])


class AiAccessTests(Folders):
    def test_a_tool_told_to_read_it_can_read_but_not_change_it(self):
        local.allow(str(self.game))
        paths = local.named_in(local.prompt_line(self.ref()), self.project)
        self.assertEqual(paths, [self.game])
        texture = self.game / "zones" / "zone000.mpk"
        try:
            command = protect_command(f"cat '{texture}'; echo changed > '{texture}'; rm -f '{texture}'; touch '{self.project}/built'", paths)
        except RuntimeError as exc:
            self.skipTest(str(exc))
        done = subprocess.run(command, shell=True, capture_output=True, text=True)
        self.assertIn("texture", done.stdout)
        self.assertEqual(texture.read_text(), "texture")
        self.assertTrue((self.project / "built").exists())  # its own work carries on

    def ran(self, command, sandbox="/usr/bin/sandbox", **options):
        """The command a call with a reference in its prompt would start."""
        import llm
        with patch.object(llm, "get_llm_command", return_value=command), \
                patch.object(llm.subprocess, "Popen", side_effect=RuntimeError("stop")) as popen, \
                patch("orchestrator.job_scope.sandbox_tool", return_value=sandbox), \
                patch("orchestrator.job_scope.confine", side_effect=lambda c, rules: f"SAFE{[str(x) for x in rules.deny_after]} {c}"):
            with self.assertRaises(Exception):
                llm._run_llm_single_unlimited("claude", local.prompt_line(self.ref()), cwd=self.project, **options)
        return popen.call_args.args[0][-1]

    def test_every_tool_gets_the_reference_read_only_in_the_same_way(self):
        local.allow(str(self.game))
        sent = self.ran('cat "p" | claude -p', role="builder")
        self.assertIn(f"--add-dir {self.game}", sent)
        for command in ('cat "p" | claude -p', 'cat "p" | codex exec --approve-for-me', 'cat "p" | agy --dangerously-skip-permissions'):
            sent = self.ran(command, role="builder")
            self.assertEqual(sent.count("SAFE"), 1, command)
            self.assertIn(f"'{self.game}'] ", sent)  # refused last, so nothing opens it again

    def test_without_a_sandbox_codex_is_held_by_its_own(self):
        local.allow(str(self.game))
        for flag in ("", " --approve-for-me", " --full-auto"):
            sent = self.ran(f'cat "p" | codex exec{flag}', sandbox=None, role="reviewer")
            self.assertIn("--sandbox read-only", sent)  # a planner or reviewer writes nothing
            self.assertNotIn(flag or "SAFE", sent)

    def test_codex_may_not_write_in_a_temporary_folder_that_is_a_reference(self):
        sent = local.confined_codex("codex exec --full-auto", [Path(tempfile.gettempdir()).resolve() / "refs"], builds=True)
        self.assertIn("exclude_slash_tmp=true", sent)
        self.assertIn("exclude_tmpdir_env_var=true", sent)
        self.assertNotIn("exclude", local.confined_codex("codex exec --full-auto", [Path("/Games/DAoC")], builds=True))  # builds need one

    def test_a_project_reference_doesnt_open_itself_to_every_job(self):
        local.allow(str(self.game))
        runtime = self.project / ".orchestrator"
        runtime.mkdir()
        references.update_project(runtime, lambda now: (references.add(now, [self.ref()], "Textures"), now)[1])
        said = references.project_index(runtime)
        self.assertIn("DAoC: Textures", said)
        self.assertEqual(local.named_in(said, self.project), [])
        self.assertFalse(local.mentioned(said))

    def test_a_file_opens_its_folder_read_only_but_never_the_project(self):
        local.allow(str(self.game))
        local.allow(str(self.home / "Projects"))
        (self.home / "Projects" / "notes.txt").write_text("n")
        for path, opened in ((self.game / "zones" / "zone000.mpk", self.game / "zones"), (self.home / "Projects" / "notes.txt",) * 2):
            line = local.prompt_line(local.record({"path": str(path)}, self.project))
            self.assertEqual(local.named_in(line, self.project), [opened])
        self.assertEqual(local.named_in(line.replace("on Pro", "on Air"), self.project), [])  # written by another computer

    def test_a_prompt_gives_its_place_not_its_contents(self):
        import reference_artifacts
        local.allow(str(self.game))
        with patch.object(reference_artifacts, "OUTPUT_DIR", self.home / "out" / "output"):
            here = reference_artifacts.reference_context({"job_id": "j", "reference_artifacts": [self.ref()]})
            away = reference_artifacts.reference_context({"job_id": "j", "reference_artifacts": [self.ref("Air")]})
        self.assertIn(f"read-only: `{self.game}`", here)
        self.assertNotIn("texture", here)
        self.assertIn("Folder on Air, readable only there", away)
        self.assertNotIn(str(self.game), away)


class WhereWorkRunsTests(Folders):
    def test_a_job_starts_only_where_its_folder_is(self):
        job = {"reference_artifacts": [self.ref("Air")]}
        self.assertIn("which is on Air", local.missing(job))
        self.assertEqual(local.missing(job, "Air"), "")
        self.assertIn("Mini doesn't have DAoC", local.missing(job, "Mini"))

    def test_only_the_tasks_that_name_it_are_held_to_it(self):
        job = {"reference_artifacts": [self.ref("Air")], "plan": {"tasks": [{"references": ["DAoC"]}, {"title": "Docs"}]}}
        self.assertTrue(local.missing(job, "Mini", 1))
        self.assertFalse(local.missing(job, "Mini", 2))
        job["plan"]["tasks"][0].pop("references")  # the plan doesn't say: every task may need it
        self.assertTrue(local.missing(job, "Mini", 2))
        self.assertEqual(placement.exclusion({"name": "Mini", "lacks": "Mini doesn't have DAoC."}, {}, 0), "Mini doesn't have DAoC.")

    def test_a_plan_starts_where_any_of_its_tasks_can_run(self):
        a, b = {**self.ref("Air"), "name": "A"}, {**self.ref("Mini"), "name": "B"}
        job = {"type": "feature-plan", "reference_artifacts": [a, b], "completed_task_indices": [],
               "plan": {"tasks": [{"title": "1", "references": ["A"], "likely_files": ["a"]}, {"title": "2", "references": ["B"], "likely_files": ["b"]}]}}
        self.assertEqual((local.start_block(job, "Air"), local.start_block(job, "Mini")), ("", ""))
        self.assertEqual((local.away_tasks(job, "Air"), local.away_tasks(job, "Mini")), ([1], [0]))
        self.assertIn("Third doesn't have A", local.start_block(job, "Third"))
        self.assertEqual(local.start_block(job, "Third", ["Air"]), "")  # a helper can take that one
        job["completed_task_indices"] = [0]
        self.assertIn("doesn't have B", local.start_block(job, "Air"))  # what is left belongs on the Mini
        job["completed_task_indices"] = [0, 1]
        self.assertEqual(local.start_block(job, "Third"), "")
        self.assertTrue(local.start_block({**job, "type": "bug", "completed_task_indices": []}, "Air"))  # not run task by task

    def test_a_task_waiting_on_one_for_another_computer_waits_too(self):
        job = {"type": "feature-plan", "reference_artifacts": [self.ref("Air")],
               "plan": {"tasks": [{"title": "1", "references": ["DAoC"], "likely_files": ["a"]},
                                  {"title": "2", "depends_on": [1], "likely_files": ["b"]}]}}
        self.assertEqual(local.away_tasks(job, "Mini"), [0, 1])
        self.assertTrue(local.start_block(job, "Mini"))

    def test_this_computer_isnt_chosen_for_a_task_it_cant_do(self):
        here = {"name": "Pro", "here": True, "online": True, "helper": True, "readiness": "ready", "inventory": {}, "lacks": "It's on the Air."}
        said = placement.decide({"task": 1}, [here], [], 0)
        self.assertIsNone(said["chosen"])
        self.assertEqual(said["excluded"], [{"name": "Pro", "why": "It's on the Air."}])

    def test_an_ssh_machine_is_known_by_what_it_calls_itself(self):
        import schedule_job
        job = {"reference_artifacts": [self.ref("Jane's Mac mini")]}
        with patch("orchestrator.workspace_readiness.remote", return_value={"computer": "Jane's Mac mini"}) as asked:
            self.assertEqual(schedule_job.computer_name(job, {"name": "mini"}), "Jane's Mac mini")
            self.assertEqual(schedule_job.computer_name({}, {"name": "mini"}), "mini")
        self.assertEqual(asked.call_count, 1)

    def test_saying_where_it_is_here_keeps_the_other_place(self):
        local.allow(str(self.game))
        job = {"reference_artifacts": []}
        references.add(job, [self.ref("Air")], "Textures")
        rid = references.ref_id(job["reference_artifacts"][0])
        self.assertTrue(references.locate(job, rid, self.ref()))
        self.assertEqual((local.missing(job), local.missing(job, "Air")), ("", ""))
        row = references.records(job, self.project, self.project / ".orchestrator")[0]
        self.assertEqual((row["id"], row["detail"], row["available"], row["description"]), (rid, "Folder on Air, Pro", True, "Textures"))

    def test_two_different_folders_are_two_references(self):
        self.assertEqual(references.add({}, [self.ref("Air"), self.ref("Air", "/Volumes/Art")]), 2)


class ApiTests(ServerTestCase):
    JOB = "20260101-000000-local"

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.game = Path(tmp.name).resolve() / "DAoC"
        (self.game / "zones").mkdir(parents=True)
        p = patch.object(local, "_file", lambda: Path(tmp.name) / "state" / "folders.json")
        p.start()
        self.addCleanup(p.stop)
        self.file = self.root / ".orchestrator" / "jobs" / f"{self.JOB}.json"
        self.file.parent.mkdir(parents=True, exist_ok=True)
        self.file.write_text(json.dumps({"job_id": self.JOB, "title": "T", "type": "feature", "status": "planned", "plan": {"tasks": [{"title": "One"}]}}))

    def post(self, path, body):
        return self.request("POST", path, body=body, headers=UI_HEADERS)

    def test_allow_browse_add_and_start_rules(self):
        self.assertEqual(self.request("GET", f"/api/local-files?path={self.game}")[0].status, 400)
        res, data = self.post("/api/local-files/allow", {"path": str(self.game)})
        self.assertEqual((res.status, [e["path"] for e in data["entries"]]), (200, [str(self.game)]))
        _, data = self.request("GET", f"/api/local-files?path={self.game}")
        self.assertEqual([e["name"] for e in data["entries"]], ["zones"])
        res, data = self.post(f"/api/jobs/{self.JOB}/references", {"local": [{"path": str(self.game), "computer": data["computer"], "folder": True}]})
        self.assertEqual((res.status, data["references"][0]["kind"], data["references"][0]["available"]), (200, "folder", True))
        self.post(f"/api/jobs/{self.JOB}/references/{data['references'][0]['id']}/remove", {})
        self.post(f"/api/jobs/{self.JOB}/references", {"local": [{"path": "/Games/DAoC", "computer": "Another Mac", "folder": True}]})
        _, page = self.request("GET", f"/api/jobs/{self.JOB}")
        self.assertIn("which is on Another Mac", next(b["text"] for b in page["blockers"] if b["id"] == "local-reference"))
        self.assertIn("locate", page["references"][0]["can"])

    def test_a_new_job_names_it_for_the_planner(self):
        self.post("/api/local-files/allow", {"path": str(self.game)})
        params = {"type": "feature", "summary": "Use the textures", "local": [{"path": str(self.game), "folder": True}],
                  "reference_notes": {str(self.game): "Zone textures"}}
        argv = ui.build_new_job(params, self.root)
        spec = Path(argv[argv.index("--spec-file") + 1]).read_text()
        self.assertIn(f"read-only: `{self.game}`", spec)
        self.assertIn("DAoC: Zone textures", spec)
        self.assertEqual(params["_attachments"]["refs"][0]["description"], "Zone textures")


if __name__ == "__main__":
    unittest.main()
