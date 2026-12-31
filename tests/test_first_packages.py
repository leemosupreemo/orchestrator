"""A new project's first package.json under YOLO, and decisions YOLO may take on their stated default (first_packages, risk_engine)."""
import json
import tempfile
import unittest
from pathlib import Path

from orchestrator import first_packages as F, job_lineage, risk_engine

APPROVED = {"status": "approved"}
STACK = {"question": "Which technology stack should the game use?", "impact": "high", "reversibility": "easy", "confidence": "low", "importance": "high_impact",
         "proposed_default": "Plain HTML/CSS/JavaScript", "resolvable_by": "default_assumption", "options": ["Plain HTML/CSS/JavaScript", "React"]}


def plan(packages=("eslint", "prettier", "eslint-plugin-html", "playwright"), files=("index.html", "package.json", "tests/snake.spec.js"), use="development", **more):
    listed = {} if packages is None else {"new_packages": [{"name": n, "for": use} for n in packages]}
    return {"summary": "Build the game.", "tasks": [{"title": "Ship the snake game", "description": "Build it with its checks.", "acceptance_criteria": ["The snake moves when an arrow key is pressed"],
                                                     "likely_files": list(files), "new_files": list(files), "tests": ["tests/snake.spec.js: moves"]}], **listed, **more}


class Project(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.rules()

    def rules(self, disabled=()):
        (self.root / "quality-defaults.json").write_text(json.dumps({"disabled": list(disabled)}))

    def gate(self, a_plan, decisions=(), review=APPROVED, yolo=True, root=True):
        risk = risk_engine.evaluate({"decisions": [dict(d) for d in decisions]})
        return risk_engine.evaluate_plan_gate({}, risk, a_plan, review, yolo=yolo, root=self.root if root else None)


class GateTests(Project):
    def test_the_reported_plan_starts_by_itself(self):
        gate = self.gate(plan(), [STACK])
        self.assertEqual((gate["auto_pass"], gate["stop_reason"]), (True, ""))
        self.assertTrue(gate["plan_checks"]["first_packages"])

    def test_a_test_runner_starts_by_itself_too(self):
        gate = self.gate(plan(["typescript", "eslint", "@eslint/js", "typescript-eslint", "prettier", "vitest"]))
        self.assertEqual((gate["auto_pass"], gate["stop_reason"]), (True, ""), "the Galaga plan")
        self.assertFalse(self.gate(plan(["vitest-runner"]))["auto_pass"], "the one name, not whatever looks like it")
        self.assertFalse(self.gate(plan(["vitest"], use="app"))["auto_pass"])

    def test_what_the_project_does_not_call_for_still_asks_and_is_named(self):
        gate = self.gate(plan(["eslint", "phaser"]))
        self.assertEqual((gate["auto_pass"], gate["stop_reason"]), (False, "Approve the packages this plan adds: eslint, phaser."))
        self.assertNotIn("first_packages", gate["plan_checks"])
        for name, held in {"a lookalike": plan(["eslint-plugin-htm1"]), "ships with the app": plan(use="app"), "doesn't say": plan(None),
                           "a second manifest": plan(files=("package.json", "web/package.json")), "another kind": plan(files=("package.json", "Podfile")),
                           "only a nested one": plan(files=("web/package.json",)), "npm settings": plan(files=("package.json", ".npmrc")),
                           "a malformed list": plan(None, new_packages=["eslint"])}.items():
            with self.subTest(name):
                self.assertFalse(self.gate(held)["auto_pass"])

    def test_only_with_yolo_an_approving_review_and_a_project_without_one(self):
        for name, gate in {"no yolo": self.gate(plan(), yolo=False), "no review": self.gate(plan(), review=None), "concerns": self.gate(plan(), review={"status": "concerns"}),
                           "project not known": self.gate(plan(), root=False)}.items():
            with self.subTest(name):
                self.assertFalse(gate["auto_pass"])
        self.rules(disabled=["eslint"])
        self.assertFalse(self.gate(plan())["auto_pass"], "a check the owner turned off calls for nothing")
        self.assertTrue(self.gate(plan(["prettier"]))["auto_pass"])
        (self.root / "quality-defaults.json").unlink()
        self.assertFalse(self.gate(plan(["prettier"]))["auto_pass"], "a project without the rules")
        self.rules()
        (self.root / "package.json").write_text("{}")
        self.assertFalse(self.gate(plan())["auto_pass"], "an existing manifest is the project's own")


class DecisionTests(Project):
    def held(self, decision, **how):
        gate = self.gate(plan(files=("index.html",)), [decision], **how)
        return "" if gate["auto_pass"] else gate["stop_reason"]

    def test_a_settled_decision_does_not_stop_yolo_and_is_named_when_it_stops_anyone_else(self):
        self.assertEqual(self.held(STACK), "")
        said = "Approve this decision: Which technology stack should the game use? The plan uses: Plain HTML/CSS/JavaScript."
        self.assertEqual(self.held(STACK, yolo=False), said)
        self.assertEqual(self.held(STACK, review=None), said)

    def test_these_always_wait_for_the_person(self):
        for question, default in (("How do people log in?", "Email link"), ("Should there be sign-ups?", "Yes"), ("Which payments do we take?", "Cards"), ("What does checkout show?", "A total"),
                                  ("Are scores deleted after a month?", "Yes"), ("Clear old games by wiping them?", "Yes"), ("Where are scores kept?", "A database"),
                                  ("Which data migration runs first?", "Scores"), ("Who sees personal scores?", "Everyone"), ("Which library draws the board?", "A third-party dependency")):
            with self.subTest(question):
                self.assertIn(question, self.held({**STACK, "question": question, "proposed_default": default, "confidence": "high"}))
        unanswered = {**STACK, "proposed_default": "", "importance": ""}
        self.assertTrue(self.held(unanswered))


class BuiltTests(Project):
    JOB = {"job_id": "snake", "plan": plan(), "risk_assessment": {"plan_checks": {"first_packages": True}}}

    def built(self, job=None, **manifest):
        (self.root / "package.json").write_text(json.dumps({"name": "snake", **manifest}))
        return F.unexpected(self.root, job or self.JOB)

    def test_what_was_allowed_is_all_there_is(self):
        self.assertEqual(self.built(devDependencies={"eslint": "^9.1.0", "prettier": "3.4.2", "@playwright/test": ">=1.50 <2"}, scripts={"test": "playwright test"}), [])
        for said, manifest in {"left-pad": {"devDependencies": {"left-pad": "1.0.0"}}, "prettier (^3.0.0)": {"dependencies": {"prettier": "^3.0.0"}},
                               "eslint (npm:evil@1.0.0)": {"devDependencies": {"eslint": "npm:evil@1.0.0"}}, "eslint (git+https://example.com/x.git)": {"devDependencies": {"eslint": "git+https://example.com/x.git"}},
                               "a script that runs on install (postinstall)": {"scripts": {"postinstall": "node x.js"}}, "“overrides”": {"overrides": {"eslint": "1.0.0"}}}.items():
            with self.subTest(said):
                self.assertEqual(self.built(**manifest), [said])
        (self.root / ".npmrc").write_text("registry=https://example.com")
        self.assertEqual(self.built(), ["an .npmrc file"])
        self.assertEqual(self.built({"plan": plan()}, dependencies={"phaser": "1"}), [], "a plan the person approved isn't checked here")

    def test_the_person_is_asked_once_and_yolo_never_answers_for_them(self):
        job = json.loads(json.dumps(self.JOB))
        self.built(job, devDependencies={"left-pad": "1.0.0"})
        said = F.question(self.root, job)
        self.assertIn("left-pad", said)
        self.assertTrue(risk_engine.COSTLY_REVERSIBILITY_PATTERNS.search(said))
        self.assertEqual(F.question(self.root, job), "", "they were asked about this one")
        self.built(job, devDependencies={"left-pad": "1.0.0", "right-pad": "1.0.0"})
        self.assertIn("right-pad", F.question(self.root, job))

    def test_the_builder_is_told_the_list(self):
        said = job_lineage.delegation_block(self.root / ".orchestrator", self.JOB)
        self.assertIn("eslint, prettier, eslint-plugin-html, playwright", said)
        self.assertNotIn("### PACKAGES", job_lineage.delegation_block(self.root / ".orchestrator", {"job_id": "snake", "plan": plan()}))


if __name__ == "__main__":
    unittest.main()
