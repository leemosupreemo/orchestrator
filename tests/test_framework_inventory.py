import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from orchestrator import platforms, test_frameworks, test_groups


class FrameworkInventoryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def write(self, name, text=""):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def tools(self, suites=(), command="", target=""):
        groups, _ = test_groups.build(self.root, suites, {"test_command": command})
        parts = platforms.analyze(self.root, {}, suites)["platforms"]
        return test_frameworks.inventory(self.root, suites, groups, parts, command, target)

    def suite(self, rel, lang, text):
        return {"language": lang, "rel_path": rel, "test_count": 1, "path": self.write(rel, text)}

    def test_no_fallback_from_empty_unknown_broken_or_dependency_files(self):
        self.assertEqual(self.tools(), {})
        self.write("README.md", "Swift Testing")
        self.write("package.json", "{")
        self.write("node_modules/package/package.json", '{"dependencies":{"jest":"1"}}')
        self.write("vendor/Package.swift")
        self.write("example/.git/config")
        self.write("example/package.json", '{"devDependencies":{"vitest":"1"}}')
        self.assertEqual(self.tools(command="npm test"), {})

    def test_vite_suggestion_replaced_by_project_runner(self):
        self.write("package.json", '{"devDependencies":{"vite":"1"}}')
        self.assertFalse(self.tools()["vitest"]["installed"])
        self.write("package.json", '{"devDependencies":{"vite":"1","jest":"1","@playwright/test":"1"}}')
        tools = self.tools()
        self.assertEqual(set(tools), {"jest", "@playwright/test"})
        self.assertTrue(all(t["installed"] for t in tools.values()))

    def test_mixed_modules_keep_both_and_rank_evidence_first(self):
        self.write("client/package.json", '{"scripts":{"test":"vitest run"}}')
        self.write("server/pyproject.toml")
        tools = self.tools()
        self.assertEqual(list(tools), ["vitest", "pytest"])
        self.assertFalse(tools["pytest"]["installed"])
        self.assertIn("package.json", tools["vitest"]["evidence"])

    def test_web_suggestion_gives_way_to_an_imported_runner(self):
        self.write("index.html")
        self.write("game.js", "export const start = () => 0")
        self.assertFalse(self.tools()["@playwright/test"]["installed"])
        suite = self.suite("game.test.js", "javascript", "import test from 'node:test'")
        self.assertEqual(list(self.tools([suite])), ["node:test"])

    def test_suite_imports_are_language_specific(self):
        suites = [self.suite("tests/test_api.py", "python", "import unittest\n# @Test"),
                  self.suite("Tests/LogicTests.swift", "swift", "import XCTest\nimport SnapshotTesting")]
        self.assertEqual(set(self.tools(suites)), {"unittest", "xctest", "snapshot_testing"})

    def test_swift_starter_only_for_real_target_without_sample(self):
        self.write("Package.swift")
        self.assertNotIn("auto", self.tools(target="AppTests")["swift_testing"])
        self.write("AppTests/.placeholder")
        self.assertEqual(self.tools(target="AppTests")["swift_testing"]["auto"], "scaffold")
        self.write("AppTests/SampleSwiftTestingTests.swift")
        self.assertNotIn("auto", self.tools(target="AppTests")["swift_testing"])

    def test_unity_and_gradle_are_distinct_from_apple_projects(self):
        self.write("ProjectSettings/ProjectVersion.txt")
        self.write("Packages/manifest.json", json.dumps({"dependencies": {"com.unity.test-framework": "1"}}))
        self.write("Assets/Player.cs", "class Player {}")
        self.assertTrue(self.tools()["unity-test-framework"]["installed"])
        self.write("build.gradle.kts")
        self.assertEqual(set(self.tools()), {"unity-test-framework", "junit"})

    def test_javascript_test_runner_and_native_languages(self):
        self.write("go.mod")
        self.write("Cargo.toml")
        self.write("package.json", '{"scripts":{"test":"node --test"}}')
        tools = self.tools()
        self.assertEqual(set(tools), {"go-testing", "rust-tests", "node:test"})
        self.assertTrue(tools["node:test"]["installed"])

    @patch("orchestrator.test_frameworks.shutil.which", return_value="/usr/bin/xcbeautify")
    def test_machine_tool_requires_matching_project(self, _which):
        self.assertEqual(self.tools(), {})
        self.write("Game.xcodeproj/project.pbxproj")
        self.assertIn("xcbeautify", self.tools())
