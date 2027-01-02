"""The live "Risks and gaps" list (open_gaps.py): what a review found stays until the code it was about changes and a review stops finding it."""
import json
import shutil
import subprocess
import unittest
from pathlib import Path

from orchestrator import open_gaps, plan_notes

ROOT = Path(__file__).resolve().parents[1]
LIVES = "`src/game.ts:118-126` can remove more than one life in a single frame if the player overlaps two active enemies at once (formation seams). Edge case, acceptable for Part 1."
DEAD = "`Player.active` (`src/entities.ts:19`) is initialized but never read — dead field."
DEAD_FIX = "Remove the unused `Player.active` field, or use it."
NOT_RUN = "Quality gate not re-executed here:** `npx tsc --noEmit` results were not directly observed (no shell tool)."
FAST = "Discrete per-frame checks can miss fast bullets between frames; mitigated by bullet speed."


def outcome(fix=(), minor=(), **more):
    return {"verdict": "approve", "reviewed_commit": "a", "non_blocking_findings": list(fix), "optional_improvements": list(minor), **more}


def shown(job):
    return [(i["level"], i["text"]) for i in (open_gaps.for_page(job) or {"items": []})["items"]]


class ListTests(unittest.TestCase):
    def test_one_problem_said_twice_is_one_row_and_loses_nothing(self):
        group = open_gaps.for_page({"review_outcome": outcome([LIVES, DEAD], [DEAD_FIX])})
        self.assertEqual([(i["level"], i["text"]) for i in group["items"]], [
            ("fix", "`src/game.ts:118-126` can remove more than one life in a single frame if the player overlaps two active enemies at once (formation seams)."),
            ("minor", "`Player.active` is initialized but never read — dead field.")])
        self.assertIn(DEAD_FIX, group["items"][1]["detail"])

    def test_two_problems_in_one_file_stay_two(self):
        other = "`src/game.ts:40` never clears the bullets on restart, so old ones stay on screen."
        self.assertEqual(len(shown({"review_outcome": outcome([LIVES, other])})), 2)
        self.assertEqual(len(shown({"review_outcome": outcome(["`Game.start()` ignores the level.", "`Game.start()` leaves music playing."])})), 2)

    def test_what_the_reviewer_couldnt_run_isnt_a_gap_once_the_job_ran_it(self):
        ran = {"test_status": "passed", "quality_gate": {"result": "passed", "head": "a"}}
        self.assertEqual(shown({**ran, "review_outcome": outcome([NOT_RUN])}), [])
        self.assertEqual(len(shown({**ran, "quality_gate": {"result": "passed", "head": "b"}, "review_outcome": outcome([NOT_RUN])})), 1)

    def test_what_holds_the_job_back_comes_from_every_check(self):
        job = {"test_status": "failed", "ux_review": {"error": "No model could answer (tried: x).", "capture_status": "captured"},
               "review_outcome": outcome(blocker_findings=["src/game.ts:3 crashes when hit."], unmet_criteria=["AC-2 Not met: nothing fires."])}
        self.assertEqual([level for level, _ in shown(job)], ["before"] * 4)
        self.assertIsNone(open_gaps.for_page({"review_outcome": outcome(), "ux_review": {"skipped": True, "error": "x"}}))

    def test_a_costly_choice_made_for_the_person_is_listed_until_it_is_confirmed(self):
        choice = {"question": "Which platform should it target?", "proposed_default": "Web (Canvas)", "impact": "high", "reversibility": "costly"}
        job = {"risk_assessment": {"auto_assumed": [choice]}, "plan": {"assumptions": ["Saves are local."]}}
        self.assertEqual(shown(job), [("before", "Not confirmed: Which platform should it target? Web (Canvas).")])
        self.assertEqual(shown({**job, "plan": {"assumptions": ["Platform is confirmed as Web."]}}), [])
        self.assertEqual(shown({**job, "clarification_history": [{"question": choice["question"], "answer": "Web"}]}), [])
        self.assertEqual(shown({"risk_assessment": {"auto_assumed": [{**choice, "reversibility": "easy"}]}}), [])


class CarriedTests(unittest.TestCase):
    def after(self, changed, new=None, previous=None, **more):
        new = new or outcome(reviewed_commit="b")
        open_gaps.after_review(new, previous or outcome([LIVES]), changed, **more)
        return new

    def test_silence_alone_never_clears_a_finding(self):
        for changed in ([], None, ["src/ui.ts"]):
            with self.subTest(changed=changed):
                new = self.after(changed)
                self.assertEqual([n["text"] for n in new["kept_findings"]], [LIVES])
                self.assertEqual(len(shown({"review_outcome": new})), 1)

    def test_it_clears_when_its_file_changed_and_it_is_no_longer_found(self):
        new = self.after(["src/game.ts"])
        self.assertNotIn("kept_findings", new)
        self.assertEqual([r["text"] for r in open_gaps.for_page({"review_outcome": new})["resolved"]][0][:20], LIVES[:20])
        again = self.after(["src/game.ts"], outcome([LIVES]), new)   # back again: open, not resolved
        self.assertNotIn("resolved_findings", again)

    def test_a_finding_the_review_repeats_isnt_listed_twice(self):
        new = self.after([], outcome([LIVES.replace("118-126", "120-128")]))
        self.assertNotIn("kept_findings", new)

    def test_kept_findings_survive_further_reviews_and_never_look_like_new_ones(self):
        new = self.after([], previous=self.after([]))
        self.assertEqual(len(new["kept_findings"]), 1)
        self.assertEqual(new["non_blocking_findings"], [])   # worker_run reads these to word the job's completion

    def test_an_unreadable_review_settles_nothing(self):
        new = self.after(["src/game.ts"], outcome(unreadable_review=True), outcome(blocker_findings=["src/game.ts:3 crashes when hit."]))
        self.assertEqual([n["level"] for n in new["kept_findings"]], ["before"])


class RiskTests(unittest.TestCase):
    JOB = {"plan": {"risks": [FAST, "Sound may not start before the first tap."]}}

    def test_a_risk_is_handled_only_when_a_review_shows_where(self):
        self.assertIn(f"1. {FAST}", open_gaps.risk_question(self.JOB))
        self.assertEqual(open_gaps.risk_question({}), "")
        for line in ("RISK 1 HANDLED | other.ts | bullets move less than an enemy", "RISK 9 HANDLED | src/game.ts | bullets move less than it", "RISK 1 HANDLED | src/game.ts | yes"):
            self.assertEqual(open_gaps.handled(self.JOB, line, ["src/game.ts"]), {}, line)
        done = open_gaps.handled(self.JOB, "RISK 1 HANDLED | src/game.ts | bullets move less than an enemy's height", ["src/game.ts"])
        first = outcome()
        open_gaps.after_review(first, {}, None, done)
        groups = {g["kind"]: g for g in plan_notes.for_page({**self.JOB, "review_outcome": first})}
        self.assertEqual([bool(r.get("handled")) for r in groups["risks"]["items"]], [True, False])
        self.assertEqual(len(groups["gaps"]["resolved"]), 1)
        for changed, still in (([], True), (["src/game.ts"], False), (None, False)):
            second = outcome()
            open_gaps.after_review(second, first, changed)
            self.assertEqual("risks_handled" in second, still)


@unittest.skipUnless(shutil.which("node"), "node is required")
class PageTests(unittest.TestCase):
    def page(self, groups, parts=None, verification=None, opened=()):
        app = (ROOT / "orchestrator/web/static/app.js").read_text(encoding="utf-8")
        code = app[app.index("const GAP_LEVELS"):app.index("function checkpointDecisionHtml(")]
        script = (f"require({json.dumps(str(ROOT / 'orchestrator/web/static/html.js'))});\n"
                  "const esc = s => String(s).replaceAll('<', '&lt;'), plural = (n, w) => `${n} ${w}${n === 1 ? '' : 's'}`;\n" + code
                  + f"console.log(jobGapsHtml(jobGaps({json.dumps(groups)}, {json.dumps(parts)}, {json.dumps(verification)}), new Set({json.dumps(list(opened))})));")
        return subprocess.check_output(["node", "-e", script], text=True).strip()

    def test_the_most_important_come_first_and_the_rest_wait_behind_a_tap(self):
        gaps = {"kind": "gaps", "items": [{"level": "minor", "text": f"small {n}"} for n in range(4)] + [{"level": "before", "text": "<unmet>"}], "resolved": [{"text": "gone"}]}
        risks = {"kind": "risks", "items": [{"summary": "high one", "severity": "high"}, {"summary": "done one", "severity": "high", "handled": True}]}
        parts = {"checkpoint": {"decision": "revise_remaining_plan", "needs_person": True, "summary": "Overlap."},
                 "requirements": [{"state": "pending", "built": True}, {"state": "pending"}, {"state": "fulfilled"}]}
        html = self.page([risks, gaps], parts)
        order = [html.index(t) for t in ("needs your decision", "&lt;unmet>", "1 requirement is built but not verified", "high one", "small 0", "small 1", "Resolved (1)", "gone", "Show 3 more")]
        self.assertEqual(order, sorted(order))
        self.assertIn("8 open", html)
        self.assertNotIn("done one", html)
        self.assertNotIn(" open>", html)
        self.assertEqual(self.page([risks, gaps], parts, opened=["gap: high one"]).count(" open>"), 1)

    def test_nothing_to_say_shows_nothing(self):
        self.assertEqual(self.page([]), "")
        self.assertIn("2 requirements are built but not verified", self.page([], None, {"outcomes": [{"status": "unverified"}, {"status": "unverified"}, {"status": "verified"}]}))


if __name__ == "__main__":
    unittest.main()
