from __future__ import annotations

import io
import json
import re
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from orchestrator import cli, test_setup  # noqa: E402
from orchestrator.stack_detection import detect_project_stack  # noqa: E402
from test_web_ui import UI_HEADERS, ServerTestCase  # noqa: E402

XUNIT = '<Project Sdk="Microsoft.NET.Sdk"><ItemGroup><PackageReference Include="xunit" Version="2" /></ItemGroup></Project>'
PLAIN = '<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup/></Project>'


def write(root: Path, rel: str, text: str = "x") -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def unity_with_extras(root: Path) -> None:
    write(root, "Client/ProjectSettings/ProjectVersion.txt", "m_EditorVersion: 6000.0.30f1\n")
    write(root, "Client/Assets/Scripts/A.cs", "class A {}")
    write(root, "Client/Packages/manifest.json", '{"dependencies":{}}')
    write(root, "tests/Proto.Tests/Proto.Tests.csproj", XUNIT)
    write(root, "tools/test-server.py", 'import subprocess\nsubprocess.run(["docker", "compose", "up"])\n')
    write(root, "tools/check_assets.py", "print('ok')\n")
    write(root, "tools/test-live.py", 'HOST = "127.0.0.1"\n')
    write(root, "server/docker-compose.yml", "services:\n  db:\n    container_name: game-db\n    image: x\n")


class DetectionTests(unittest.TestCase):
    def test_finds_dotnet_test_projects_and_skips_plain_projects_nested_repos_and_unity_assets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            unity_with_extras(root)
            write(root, "src/Lib/Lib.csproj", PLAIN)
            write(root, "vendor/Other/Tests/Other.Tests.csproj", XUNIT)
            write(root, "vendor/Other/.git", "gitdir: x")  # another repository cloned inside this one
            write(root, "Client/Assets/Fake/Fake.Tests.csproj", XUNIT)  # inside Unity's Assets
            self.assertEqual(test_setup.dotnet_test_projects(root), ["tests/Proto.Tests/Proto.Tests.csproj"])
            self.assertEqual(test_setup.dotnet_test_command(root), 'dotnet test "tests/Proto.Tests/Proto.Tests.csproj" --nologo')

    def test_stack_detection_uses_them_when_the_stack_has_no_tests_of_its_own(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            unity_with_extras(root)
            stack = detect_project_stack(root)
            self.assertEqual(stack.framework, "unity")
            self.assertIn("Proto.Tests.csproj", stack.test_command)

    def test_script_candidates_are_manual_flag_servers_and_require_docker_when_they_use_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            unity_with_extras(root)
            by_id = {c["id"]: c for c in test_setup.script_candidates(root, set())}
            self.assertEqual(set(by_id), {"test-server", "check-assets", "test-live"})
            self.assertEqual(by_id["test-server"]["requires"], ["docker"])
            self.assertFalse(by_id["check-assets"]["risky"])
            self.assertTrue(by_id["test-live"]["risky"])  # talks to 127.0.0.1
            self.assertTrue(all(c["tier"] == "manual" for c in by_id.values()))
            self.assertEqual(by_id["test-server"]["command"], "python3 tools/test-server.py")

    def test_nothing_already_configured_is_suggested_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            unity_with_extras(root)
            found = test_setup.suggest(root, {"test_command": "dotnet test x && python3 tools/check_assets.py",
                                              "test_commands": [{"name": "test-server", "command": "python3 tools/test-server.py"}]})
            self.assertIsNone(found["test_command"])
            self.assertEqual([c["id"] for c in found["commands"]], ["test-live"])

    def test_notes_say_what_is_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root, "Client/ProjectSettings/ProjectVersion.txt", "m_EditorVersion: 6000.0.30f1\n")
            write(root, "Client/Assets/A.cs", "x")
            write(root, "Client/Packages/manifest.json", "{}")
            write(root, "server/docker-compose.yml", "services:\n  db:\n    image: x\n")
            notes = " ".join(test_setup.suggest(root, {})["notes"])
            self.assertIn("Docker compose found (server/docker-compose.yml)", notes)
            self.assertIn("no Unity Test Framework", notes)


class ExplanationTests(unittest.TestCase):
    def test_a_word_in_a_comment_is_not_a_server_but_an_address_with_a_connection_is(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root, "tools/check_a.py", "# reads the baseline file; this is live data\nprint(1)\n")
            write(root, "tools/check_b.py", 'import socket\ns = socket.create_connection(("127.0.0.1", 10300))\n')
            write(root, "tools/check_live_thing.py", "print(1)\n")  # named live
            by_id = {c["id"]: c for c in test_setup.script_candidates(root, set())}
            self.assertFalse(by_id["check-a"]["risky"])
            self.assertTrue(by_id["check-b"]["risky"])
            self.assertTrue(by_id["check-live_thing"]["risky"])
            self.assertEqual(by_id["check-a"]["kind"], "data")
            self.assertEqual(by_id["check-b"]["kind"], "server")
            self.assertIn("integration test", by_id["check-b"]["what"])

    def test_a_scripts_own_description_is_used(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root, "tools/check_a.py", '"""Checks every zone file has a name.\n\nMore detail."""\nprint(1)\n')
            write(root, "tools/check_b.sh", "#!/bin/bash\n# Verifies the build output exists.\n# Second line.\necho hi\n")
            write(root, "tools/check_c.py", "print(1)\n")
            by_id = {c["id"]: c for c in test_setup.script_candidates(root, set())}
            self.assertEqual(by_id["check-a"]["description"], "Checks every zone file has a name.")  # first paragraph
            self.assertEqual(by_id["check-b"]["description"], "Verifies the build output exists. Second line.")
            self.assertEqual(by_id["check-c"]["description"], "")
            self.assertEqual(by_id["check-a"]["title"], "Check a")

    def test_the_main_suggestion_names_the_framework_and_counts_tests(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root, "tests/A.Tests/A.Tests.csproj", XUNIT)
            write(root, "tests/A.Tests/T.cs", "[Fact] void A(){}\n[Theory] void B(){}\n[Fact] void C(){}\n")
            main = test_setup.suggest(root, {})["test_command"]
            self.assertEqual((main["framework"], main["tests"], main["projects"]), ("xUnit", 3, ["tests/A.Tests/A.Tests.csproj"]))
            self.assertIn("unit tests", main["what"])


class UnityChecksTests(unittest.TestCase):
    def project(self, root: Path) -> None:
        write(root, "Client/ProjectSettings/ProjectVersion.txt", "m_EditorVersion: 6000.0.30f1\n")
        write(root, "Client/Packages/manifest.json", "{}")
        write(root, "Client/Assets/Editor/PostureVerification.cs", """namespace Game.EditorTools
{
    public class PostureVerification
    {
        /// <summary>Checks every posture's timing against the spec.</summary>
        public static void RunBatch()
        {
            var ok = Verify();
            UnityEditor.EditorApplication.Exit(ok ? 0 : 1);
        }
        public static void Validate() { /* a menu item: it doesn't exit the editor */ }
    }
}
""")
        write(root, "Client/Assets/Editor/CityImport.cs", """public class CityImportMenu
{
    public static void BuildCityOfCamelot() { Build(); UnityEditor.EditorApplication.Exit(0); }
    public static void ImportAll() { UnityEditor.EditorApplication.Exit(0); }
}
""")
        write(root, "Client/Assets/Scripts/Runtime.cs", "public class RuntimeCheck { public static void Run() { UnityEditor.EditorApplication.Exit(0); } }")  # not an Editor folder

    def test_batch_checks_are_found_builders_and_menu_items_are_not(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.project(root)
            found = test_setup.unity_checks(root)
            self.assertEqual([c["qualified"] for c in found], ["Game.EditorTools.PostureVerification.RunBatch"])
            self.assertEqual(found[0]["description"], "Checks every posture's timing against the spec.")
            self.assertIn("-executeMethod Game.EditorTools.PostureVerification.RunBatch", found[0]["command"])
            self.assertIn("-projectPath Client", found[0]["command"])
            self.assertIn("6000.0.30f1", found[0]["command"])

    def test_they_are_suggested_by_hand_flagged_as_needing_care_and_left_out_of_accept_all(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.project(root)
            commands = {c["id"]: c for c in test_setup.suggest(root, {})["commands"]}
            unity = next(c for k, c in commands.items() if k.startswith("unity-"))
            self.assertEqual((unity["tier"], unity["risky"], unity["kind"], unity["kind_label"]), ("manual", True, "unity", "Unity batch check"))
            self.assertIn("project must not be open", unity["warning"])
            changes, problems = test_setup.apply(root, {}, ["all"])
            self.assertEqual(problems, [])
            self.assertFalse(any("executeMethod" in c["command"] for c in changes.get("test_commands", [])))
            named, _ = test_setup.apply(root, {}, [unity["id"]])
            self.assertTrue(named["test_commands"][0]["command"].startswith('"${UNITY_PATH:-'))

    def test_a_check_already_configured_is_not_offered_again_and_other_projects_have_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.project(root)
            configured = {"test_commands": [{"name": "posture", "command": "unity -executeMethod Game.EditorTools.PostureVerification.RunBatch"}]}
            self.assertEqual([c for c in test_setup.suggest(root, configured)["commands"] if c["kind"] == "unity"], [])
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(test_setup.unity_checks(Path(tmp)), [])


class ApplyTests(unittest.TestCase):
    def test_all_takes_the_main_command_and_safe_commands_but_never_a_risky_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            unity_with_extras(root)
            changes, problems = test_setup.apply(root, {"project_name": "G"}, ["all"])
            self.assertEqual(problems, [])
            self.assertIn("Proto.Tests.csproj", changes["test_command"])
            self.assertEqual({c["name"] for c in changes["test_commands"]}, {"test-server", "check-assets"})
            self.assertTrue(all(c["tier"] == "manual" for c in changes["test_commands"]))

    def test_a_risky_command_has_to_be_named_and_unknown_names_are_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            unity_with_extras(root)
            changes, problems = test_setup.apply(root, {}, ["test-live"])
            self.assertEqual([c["name"] for c in changes["test_commands"]], ["test-live"])
            self.assertEqual(test_setup.apply(root, {}, ["nope"])[1], ["Nothing is suggested under the name nope."])

    def test_existing_commands_are_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            unity_with_extras(root)
            existing = {"name": "mine", "command": "make"}
            changes, _ = test_setup.apply(root, {"test_commands": [existing]}, ["check-assets"])
            self.assertEqual([c["name"] for c in changes["test_commands"]], ["mine", "check-assets"])


class CliTests(unittest.TestCase):
    def run_cli(self, root: Path, argv: list[str]):
        from orchestrator.project_config import load_project_config
        out = io.StringIO()
        with patch("orchestrator.cli.load_project_config", return_value=load_project_config(root)), redirect_stdout(out):
            code = cli.main(argv)
        return code, out.getvalue()

    def project(self, tmp: str) -> Path:
        root = Path(tmp)
        unity_with_extras(root)
        write(root, ".orchestrator/project.json", json.dumps({"project_name": "G", "build_command": "echo b"}))
        return root

    def test_check_config_points_at_the_tests_it_found_and_accepting_fixes_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self.project(tmp)
            code, out = self.run_cli(root, ["check-config"])
            self.assertEqual(code, 1)
            self.assertIn("Found tests: dotnet test", out)
            self.assertIn("suggest-tests --accept test_command", out)
            code, out = self.run_cli(root, ["suggest-tests", "--accept", "test_command"])
            self.assertEqual(code, 0)
            saved = json.loads((root / ".orchestrator/project.json").read_text())
            self.assertIn("Proto.Tests.csproj", saved["test_command"])
            self.assertEqual(saved["project_name"], "G")  # nothing else changed
            self.assertNotIn("Found tests", self.run_cli(root, ["check-config"])[1])

    def test_listing_marks_risky_scripts_and_accept_validates_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self.project(tmp)
            code, out = self.run_cli(root, ["suggest-tests"])
            self.assertEqual(code, 0)
            self.assertIn("test-server  [Docker server test, needs Docker; recommended]", out)
            self.assertIn("NEEDS CARE", out.split("test-live", 1)[1])
            self.assertIn("! it looks like it connects to a server", out.split("test-live", 1)[1])
            self.assertIn("xUnit", out)
            self.assertEqual(self.run_cli(root, ["suggest-tests", "--accept", "nope"])[0], 1)

    def test_a_project_with_nothing_to_suggest_says_so(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root, ".orchestrator/project.json", json.dumps({"project_name": "G", "build_command": "b", "test_command": "t"}))
            self.assertIn("Nothing to suggest", self.run_cli(root, ["suggest-tests"])[1])


class EndpointTests(ServerTestCase):
    def setUp(self):
        super().setUp()
        unity_with_extras(self.root)

    def post(self, path, body):
        return self.request("POST", path, body, headers=UI_HEADERS)

    def test_the_page_gets_suggestions_and_accepting_saves_only_those(self):
        _, found = self.request("GET", "/api/test-setup")
        self.assertIn("Proto.Tests.csproj", found["test_command"]["command"])
        self.assertEqual({c["id"] for c in found["commands"]}, {"test-server", "check-assets", "test-live"})
        res, data = self.post("/api/test-setup/apply", {"accept": ["test_command", "check-assets"]})
        self.assertEqual((res.status, data["changed"]), (200, ["test_command", "test_commands"]))
        saved = json.loads((self.root / ".orchestrator/project.json").read_text())
        self.assertEqual((saved["project_name"], [c["name"] for c in saved["test_commands"]]), ("Demo", ["check-assets"]))
        _, again = self.request("GET", "/api/test-setup")
        self.assertIsNone(again["test_command"])
        self.assertNotIn("check-assets", [c["id"] for c in again["commands"]])

    def test_unknown_names_are_refused_and_members_cannot_apply(self):
        self.assertEqual(self.post("/api/test-setup/apply", {"accept": ["nope"]})[0].status, 400)
        with patch.object(__import__("orchestrator.web.server", fromlist=["x"]).UIHandler, "_is_owner", return_value=False):
            self.assertEqual(self.post("/api/test-setup/apply", {"accept": ["all"]})[0].status, 403)


class RecommendedChecksPageTests(unittest.TestCase):
    """The Tests page separates default settings, additional checks and suggestions."""
    FOUND = {"test_command": {"id": "test_command", "command": "dotnet test a", "framework": "xUnit", "tests": 12, "what": "Automated tests."},
             "commands": [{"id": "check-a", "title": "Check assets", "command": "python3 tools/check-a.py", "tier": "manual", "requires": [], "risky": False, "what": "Looks for mistakes."},
                          {"id": "live", "title": "Test live server", "command": "python3 tools/live.py", "tier": "manual", "requires": ["docker", "command:node"],
                           "risky": True, "what": "Connects.", "warning": "it can change its data"}], "notes": []}

    def page(self, expression, role="owner"):
        app = (Path(__file__).resolve().parents[1] / "orchestrator" / "web" / "static" / "app.js").read_text()
        start = app.index("// The checks Orchestrator found in the project")
        source = app[start:app.index("// One suite: its name, size", start)]
        script = f"""require({json.dumps(str(Path(__file__).resolve().parents[1] / 'orchestrator/web/static/html.js'))});
            const esc=v=>String(v??''),plural=(n,w)=>n+' '+w+(n===1?'':'s'),state={{you:{{role:'{role}'}}}},localStorage={{getItem:()=>null}};
            const infoPopover=(i,l,h)=>'<i>'+h+'</i>'; const found={json.dumps(self.FOUND)};
            const ok={{}},count={{}},boxes=[true,false,false]; let onChange,finish;
            const list={{querySelectorAll:()=>boxes.filter(Boolean),addEventListener:(_,f)=>onChange=f}};
            const $=s=>s==='#dialog-ok'?ok:s==='#setup-check-count'?count:list; const formDialog=(...a)=>{{formDialog.args=a;return new Promise(r=>finish=r)}};
            {source}; (async()=>console.log(JSON.stringify(await ({expression}))))()"""
        return json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)

    CHECKS = """{main_command:'dotnet test a',main_last:null,commands:[{name:'protocol-tests',title:'Protocol tests',tier:'per-job',command:'dotnet test a',in_main:true,editable:true},
        {name:'server',title:'Server',tier:'manual',command:'python3 s.py',unmet:['Docker is not running'],editable:true}]}"""

    def section(self, data, found="found", role="owner"):
        return self.page(f"(()=>{{globalThis.act=(a,p)=>`data-act=\"${{a}}\"`;globalThis.suiteLastRun=()=>'Not run yet';globalThis.ago=()=>'now';globalThis.moreMenu=(i)=>'<menu>'+i.map(x=>x[0])+'</menu>';return automatedChecksHtml({data},{found})}})()", role)

    def test_default_command_is_a_setting_and_included_checks_do_not_run_twice(self):
        html = self.section(self.CHECKS)
        self.assertNotIn("Main tests", html)
        self.assertIn("Default test command", html)
        self.assertIn("Additional checks", html)
        self.assertIn("Protocol tests", html)
        self.assertIn("Included in the default test command", html)
        self.assertIn("3 suggested checks", html)
        visible = re.sub(r"<details.*?</details>", "", html, flags=re.S)
        self.assertNotIn("dotnet", visible)
        self.assertIn("Edit,-,Remove", visible)

    def test_run_and_menu_stay_together_before_expandable_command(self):
        html = self.section("{commands:[{name:'lint',title:'App eslint',tier:'per-job',command:'eslint .',editable:true}]}")
        actions = html.split('<div class="side">', 1)[1].split('</div>', 1)[0]
        self.assertIn('aria-label="Run App eslint"', actions)
        self.assertIn('Edit,-,Remove', actions)
        self.assertLess(html.index('<menu>'), html.index('<summary>Command</summary>'))

    def test_requirements_are_only_offered_for_a_blocked_check_in_place_of_run(self):
        html = self.section(self.CHECKS)
        self.assertEqual(html.count("Check requirements"), 1)
        self.assertNotIn('data-act="test_command"', html)

    def test_the_recommendation_goes_away_when_nothing_is_left_to_add_and_for_members(self):
        self.assertNotIn("suggested check", self.section(self.CHECKS, "{test_command:null,commands:[],notes:['x']}"))
        member = self.section(self.CHECKS, role="member")
        for absent in ("suggested check", "Add check", "<menu>"):
            self.assertNotIn(absent, member)
        self.assertIn("Set up additional checks", self.section("{}", "null"))
        self.assertEqual(self.section("{}", "null", role="member"), "")

    def test_every_check_is_shown_with_when_it_runs_what_it_needs_and_what_it_could_do(self):
        tests, assets, live = self.page("suggestedChecks(found).map(suggestedCheckHtml)")
        self.assertIn("After every job · 12 tests", tests)
        self.assertIn(" checked", tests)
        self.assertNotIn(" checked", assets + live)
        self.assertIn("Manually · Requires Docker, node", live)
        self.assertIn("Be careful: it can change its data.", live)
        self.assertNotIn("Be careful", assets)
        self.assertIn("Technical details", live)

    def test_the_count_follows_the_ticks_and_nothing_selected_cannot_be_added(self):
        seen = self.page("""(async()=>{const p=chooseChecks(found);const a=[count.textContent,ok.disabled];boxes[0]=false;onChange();
            const b=[count.textContent,ok.disabled];finish({check_1:'on'});return [a,b,await p,formDialog.args[2]]})()""")
        self.assertEqual(seen, [["1 selected", False], ["0 selected", True], ["check-a"], "Add selected checks"])

    def test_names_are_plain_words(self):
        self.assertEqual([test_setup.humanize(n) for n in ("check-assets", "TerrainReview", "NPCAudit")], ["Check assets", "Terrain review", "Npc audit"])


if __name__ == "__main__":
    unittest.main()
