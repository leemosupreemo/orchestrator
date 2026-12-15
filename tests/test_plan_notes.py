"""Plan notes: stored once, in full, and shown in plain words (orchestrator/plan_notes.py)."""
from __future__ import annotations

import copy
import json
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
for path in (ROOT_DIR, ROOT_DIR / "orchestrator" / "scripts"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from orchestrator import living_spec, plan_notes  # noqa: E402

CAMELOT = json.loads((ROOT_DIR / "tests/fixtures/plan_notes_camelot_hills.json").read_text(encoding="utf-8"))


def merged(*texts: str) -> list[str]:
    return [n["text"] for n in plan_notes.merge(plan_notes.read(list(texts)))]


class MergeTests(unittest.TestCase):
    def test_a_note_that_another_already_contains_is_dropped(self):
        long = "Cite the exact error text; do not hand-count. Do not weaken existing checks or revert the gate changes."
        short = "Cite the exact error text; do not hand-count. Do not weaken existing checks."
        self.assertEqual(merged(long, short), [long])
        self.assertEqual(merged(short, long), [long])

    def test_notes_that_open_alike_become_one_and_keep_what_each_adds(self):
        opening = "Do not fabricate texture bytes, spawn dumps, device evidence or report contents"
        self.assertEqual(merged(f"{opening}; cite only fresh evidence.", f"{opening}; attach the raw log."),
                         [f"{opening}; cite only fresh evidence. Also: attach the raw log."])

    def test_notes_that_differ_in_meaning_stay_apart(self):
        for a, b in (
            ("The exported report file format must support iOS 15 devices.", "The exported report file format must support iOS 16 devices."),
            ("Delete the old saved player records during the migration.", "Do not delete the old saved player records during the migration."),
            ("Keep the tests.", "Keep the tests only on Linux."),
            ("Revert the gate changes.", "Do not weaken the checks or revert the gate changes."),
            ("Deploy to staging.", "Deploy to production."),
        ):
            with self.subTest(a=a):
                self.assertEqual(merged(a, b), [a, b])

    def test_no_and_none_are_not_notes(self):
        self.assertEqual(plan_notes.read(["No", "None.", " n/a ", "", None, {"text": "No"}, "No network is available."]),
                         [{"text": "No network is available."}])

    def test_older_shapes_are_read(self):
        scope = {"text": "Focus on grass.", "reason": "The user delegated scope."}
        self.assertEqual([n["text"] for n in plan_notes.merge(plan_notes.read([repr(scope), "Focus on grass. (The user delegated scope.)"], [scope]))],
                         ["Focus on grass. (The user delegated scope.)"])


class NormalizeTests(unittest.TestCase):
    def test_summaries_and_severity_sit_beside_the_full_text(self):
        plan = plan_notes.normalize({"risks": [{"summary": "Old records may mislead.", "text": "Stale PASS rows in docs/a.md.", "severity": "High"}]})
        self.assertEqual(plan["risks"], ["Stale PASS rows in docs/a.md."])
        self.assertEqual(list(plan["note_labels"].values()), [{"summary": "Old records may mislead.", "severity": "high"}])
        self.assertEqual(plan_notes.for_page({"plan": plan}), [{"kind": "risks", "label": "Risks", "items": [
            {"summary": "Old records may mislead.", "detail": "Stale PASS rows in docs/a.md.", "severity": "high"}]}])
        self.assertEqual(plan_notes.normalize(copy.deepcopy(plan)), plan)

    def test_a_known_limitation_is_not_also_an_assumption(self):
        text = "No device evidence is available for the zone check."
        plan = plan_notes.normalize({"limitations": [text]}, {"assumptions": [{"text": text}]})
        self.assertEqual((plan["limitations"], plan.get("assumptions")), ([text], None))

    def test_the_planners_answer_keeps_its_source_for_the_spec(self):
        import new_job
        answer = {"title": "T", "tasks": [{"title": "x"}], "overview": {"objective": " Make it\n plain. ", "done_when": 3},
                  "constraints": [{"summary": "Plain.", "text": "Use the fixture harness.", "provenance": "explicit", "source": "user_prompt"}]}
        plan = new_job.normalize_plan_dict(answer)
        self.assertEqual(plan["constraints"], ["Use the fixture harness."])
        self.assertEqual(plan["overview"], {"objective": "Make it plain."})
        self.assertEqual(answer["constraints"][0]["provenance"], "explicit")


class CamelotHillsTests(unittest.TestCase):
    """The plan that had every note twice, a "High risk: No" and a test listed as a low risk."""

    def test_revising_it_again_and_again_does_not_grow_it_or_lose_anything(self):
        plan, spec = copy.deepcopy(CAMELOT["plan"]), CAMELOT["spec"]
        before = " ".join(t for f in ("assumptions", "constraints", "risks") for t in plan[f])
        living_spec.merge_spec_into_plan(plan, spec, {})
        once = copy.deepcopy(plan)
        for _ in range(5):
            living_spec.merge_spec_into_plan(plan, spec, {})
        self.assertEqual(plan, once)
        after = " ".join(t for f in ("assumptions", "constraints", "risks") for t in plan[f])
        self.assertLess(len(after), len(before))
        self.assertEqual((len(plan["assumptions"]), len(plan["constraints"])), (6, 6))
        technical = r"`[^`]+`|[\w.-]+/[\w./-]+|\b\w+_\w+\b|\d+"
        names = [{t.rstrip('.') for t in re.findall(technical, text)} for text in (before, after)]
        self.assertEqual(names[0] - names[1], set())

    def test_the_page_groups_it_by_what_each_note_is(self):
        groups = {g["kind"]: g["items"] for g in plan_notes.for_page(CAMELOT)}
        self.assertEqual(list(groups), ["risks", "limitations", "assumptions", "constraints", "technical"])
        self.assertEqual([r["severity"] for r in groups["risks"]], ["", "", ""], "a risk nobody rated is never shown as low")
        self.assertEqual(len(groups["limitations"]), 3)
        self.assertTrue(any("symlinked_texture_path" in i["summary"] for i in groups["technical"]), "an existing test is not a risk")
        everything = [i["summary"] for items in groups.values() for i in items]
        self.assertEqual(len(everything), len(set(everything)))
        self.assertFalse([s for s in everything if s.strip(".").lower() in ("no", "none")])

    @unittest.skipUnless(shutil.which("node"), "node is required")
    def test_only_notes_with_more_to_say_open(self):
        app = (ROOT_DIR / "orchestrator/web/static/app.js").read_text(encoding="utf-8")
        fn = app[app.index("function jobPlanNotes("):app.index("function jobStartBlockers(")]

        def page(groups: list) -> str:
            script = 'const esc = s => String(s).replaceAll("<", "&lt;");\n' + fn + f"console.log(jobPlanNotes({json.dumps(groups)}));"
            return subprocess.check_output(["node", "-e", script], text=True)

        html = page([{"kind": "risks", "label": "Risks", "items": [{"summary": "Short <one>.", "severity": "high"}, {"summary": "Open me.", "detail": "All of it.", "severity": ""}]}])
        self.assertIn("1 high risk<", html)
        self.assertIn('<li class="plan-note"><span>Short &lt;one>.</span>', html)
        self.assertIn("<summary><span>Open me.</span>", html)
        self.assertIn("Not rated", html)
        self.assertNotIn("linklike", html)
        rated = page([{"kind": "risks", "label": "Risks", "items": [{"summary": "Small.", "severity": "low"}]}])
        self.assertIn("No high risks identified", rated)
        self.assertEqual(page([]).strip(), "")


class BuilderBriefTests(unittest.TestCase):
    def test_the_builder_gets_the_full_wording(self):
        import run_builder
        plan = plan_notes.normalize({"summary": "S", "tasks": [], "constraints": [{"summary": "Plain.", "text": "Use tests/a.py fixtures."}],
                                     "limitations": ["No device is available."]})
        brief = run_builder.make_brief({"job_id": "j", "type": "feature-plan", "title": "T", "plan": plan}, for_model=True)
        self.assertIn("Use tests/a.py fixtures.", brief)
        self.assertIn("## Known limitations\n\n- No device is available.", brief)


if __name__ == "__main__":
    unittest.main()
