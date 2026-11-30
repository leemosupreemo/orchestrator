import tempfile
import unittest
from pathlib import Path

from orchestrator import task_profile


def task(**fields):
    return {"title": "Do it", "description": "", "acceptance_criteria": ["works"], "likely_files": ["app/main.py"], **fields}


class TaskProfileTests(unittest.TestCase):
    def test_the_planners_size_sets_reasoning(self):
        for size, level in (("small", "low"), ("medium", "medium"), ("large", "high")):
            with self.subTest(size=size):
                p = task_profile.profile(task(complexity=size), 1)
                self.assertEqual((p["reasoning"], p["size"]), (level, {"low": "small", "medium": "medium", "high": "large"}[level]))

    def test_without_a_size_files_and_criteria_decide(self):
        self.assertEqual(task_profile.profile(task(), 1)["reasoning"], "low")
        many = task(likely_files=[f"f{i}.py" for i in range(7)])
        self.assertEqual(task_profile.profile(many, 1)["reasoning"], "high")

    def test_risky_or_complex_work_needs_strong_reasoning_whatever_its_size(self):
        auth = task(complexity="small", title="Change the authentication token refresh")
        self.assertEqual((task_profile.profile(auth, 1)["risk"], task_profile.profile(auth, 1)["reasoning"]), ("high", "high"))
        schema = task(complexity="small", description="Add a database migration")
        self.assertEqual(task_profile.profile(schema, 1)["risk"], "high")
        race = task(complexity="small", description="Fix the race condition in sync")
        self.assertEqual(task_profile.profile(race, 1)["reasoning"], "high")
        self.assertEqual(task_profile.profile(task(title="Adjust button padding"), 1)["risk"], "low")
        self.assertEqual(task_profile.profile(task(), 1)["risk"], "medium")

    def test_unity_assets_are_heavy_and_hold_the_editor(self):
        p = task_profile.profile(task(likely_files=["Game/Assets/Scenes/Hills.unity"]), 1, unity_dir="Game")
        self.assertEqual((p["compute"], p["resources"]), ("high", ["unity_editor"]))
        script = task_profile.profile(task(likely_files=["Game/Assets/Scripts/Flora.cs"]), 1, unity_dir="Game")
        self.assertEqual(script["resources"], ["unity_editor"])
        server = task_profile.profile(task(likely_files=["Server/Core/World.cs"]), 1, unity_dir="Game")
        self.assertEqual((server["compute"], server["resources"]), ("medium", []))
        no_unity = task_profile.profile(task(likely_files=["Assets/x.png"]), 1, unity_dir=None)
        self.assertEqual(no_unity["resources"], [])

    def test_documentation_only_is_light_and_unknown_files_are_middling(self):
        self.assertEqual(task_profile.profile(task(likely_files=["docs/guide.md", "README.md"]), 1)["compute"], "low")
        self.assertEqual(task_profile.profile(task(likely_files=[]), 1)["compute"], "medium")

    def test_builders_need_to_edit_and_large_tasks_need_long_context(self):
        p = task_profile.profile(task(), 1)
        self.assertEqual(p["capabilities"], ["repo_read", "file_edit", "shell", "structured_output"])
        big = task_profile.profile(task(likely_files=[f"f{i}.py" for i in range(12)]), 1)
        self.assertIn("long_context", big["capabilities"])

    def test_a_jobs_profiles_follow_its_plan_and_find_the_unity_project(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Game/ProjectSettings").mkdir(parents=True)
            (root / "Game/ProjectSettings/ProjectVersion.txt").write_text("m_EditorVersion: 6000.6.6f1\n")
            (root / "Game/Assets").mkdir()
            job = {"plan": {"tasks": [task(likely_files=["Game/Assets/a.prefab"], depends_on=[]),
                                      task(likely_files=["docs/a.md"], depends_on=[1]), "not a task"]}}
            found = task_profile.profiles(job, root)
        self.assertEqual([(p["task"], p["compute"], p["depends_on"]) for p in found], [(1, "high", []), (2, "low", [1])])
        self.assertEqual(task_profile.profiles({}), [])


if __name__ == "__main__":
    unittest.main()
