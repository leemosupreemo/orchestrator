import contextlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))
if str(ROOT_DIR / "orchestrator" / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT_DIR / "orchestrator" / "scripts"))

from orchestrator import experience_loop as EL  # noqa: E402

STAMP = "2026-12-09T10:00:00+00:00"


def stalled_job(job_id="j-1", *, attempts=2, failing=("test_login",), blocking=("topic:session",), unmet=("R-2",), **extra):
    """A job that stopped making progress, as the correction budget records it."""
    history = [{"kind": "baseline", "is_baseline": True, "unmet_ids": list(unmet), "blocking_ids": list(blocking),
                "failing_tests": list(failing), "verified_ids": [], "progressed": False, "resource_interrupted": False}]
    return {"job_id": job_id, "plan": {"likely_files": ["src/auth.py"]},
            "correction_budget": {"total_attempts": attempts, "history": history}, **extra}


class WorkingProject(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        for rel, text in {"src/auth.py": "def login():\n    return 1\n", "web/styles.css": "body { color: red }\n",
                          "src/label.py": "LABEL = 'Save'\n"}.items():
            (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.root / rel).write_text(text)

    def lessons(self):
        return EL.stored_lessons(self.root)

    def record(self, job=None, **kw):
        kw.setdefault("kind", "no_op_loop")
        kw.setdefault("reason", "Repeated edits to src/auth.py left test_login failing")
        kw.setdefault("files", ["src/auth.py"])
        kw.setdefault("now_iso", STAMP)
        return EL.record_failure_lesson(self.root, job or stalled_job(), **kw)


class ExperienceLoopLessonsTests(WorkingProject):
    def test_record_deduplicates_and_retrieves_relevant_lessons(self):
        e1 = self.record(stalled_job("j-1"))
        self.assertEqual(e1["count"], 1)
        e2 = self.record(stalled_job("j-2"), now_iso="2026-12-09T11:00:00+00:00")
        self.assertEqual(e2["count"], 2)                                   # the same problem from another job joins the lesson
        self.record({"job_id": "j-3"}, kind="scope_runaway", reason="Unrelated CSS tweak touched 8 files",
                    files=["web/styles.css"], now_iso="2026-12-09T11:05:00+00:00")
        stored = json.loads((self.root / ".orchestrator" / "lessons.json").read_text(encoding="utf-8"))
        self.assertEqual(len(stored["lessons"]), 2)
        block = EL.relevant_lessons_block(self.root, files=["src/auth.py"], query="Fix login token")
        self.assertIn("category=prior_lessons", block)
        self.assertIn("src/auth.py", block)
        self.assertIn("Seen 2x in 2 job(s)", block)
        self.assertNotIn("web/styles.css", block)

    def test_summarize_rework_patterns_and_convergence_metrics(self):
        jobs = [
            {"status": "human-needed", "rabbit_hole_kind": "scope_runaway", "last_error": "Stopped rabbit hole"},
            {"status": "human-needed", "rabbit_hole_kind": "scope_runaway", "last_error": "Unable to resolve remaining issues"},
            {"status": "completed", "experience_versions": [{"feedback_type": "undo", "regressed": True}]},
        ]
        metrics = EL.compute_convergence_metrics(jobs)
        causes = {c["kind"]: c["count"] for c in metrics["top_rework_causes"]}
        self.assertEqual(causes["scope_runaway"], 2)
        self.assertEqual(causes["correction_exhausted"], 1)
        self.assertEqual(causes["undo"], 1)

    def test_a_stall_is_recorded_as_what_happened_why_it_mattered_and_where(self):
        entry = self.record()
        self.assertEqual((entry["category"], entry["files"], entry["subsystem"]), ("ineffective_attempts", ["src/auth.py"], "src"))
        self.assertEqual(entry["symbols"], ["test_login"])
        self.assertEqual(sorted(entry["ids"]), ["R-2", "topic:session"])
        self.assertIn("2 correction attempt(s) were used", entry["why"])
        self.assertIsNone(entry["resolution"])                                # what happened is known; what fixes it is not
        self.assertEqual(entry["jobs"], ["j-1"])

    def test_the_category_comes_from_what_the_job_recorded_not_from_guessing(self):
        cases = {
            "unsupported_verification": {"review_outcome": {"missing_evidence": True}},
            "unnecessary_complexity": {"review_outcome": {"architectural": ["Duplicates the session manager"]}},
            "misunderstood_intent": {"review_outcome": {"unmet_criteria": ["R-2"]}},
            "ux_inconsistency": {"ux_review": {"findings": [{"item": "ux.say-once"}]}},
            "other": {},
        }
        for expected, extra in cases.items():
            job = stalled_job(f"j-{expected}", **extra)
            entry = EL.record_failure_lesson(self.root, job, kind="correction_exhausted", reason=f"Blockers remained: {expected}",
                                             files=[f"src/{expected}.py"], now_iso=STAMP)
            self.assertEqual(entry["category"], expected)
        history = [{"kind": "baseline", "is_baseline": True, "blocking_ids": ["a"], "unmet_ids": [], "failing_tests": []},
                   {"kind": "implementation", "is_baseline": False, "blocking_ids": ["a", "b"], "unmet_ids": [], "failing_tests": []}]
        regressed = {"job_id": "j-reg", "correction_budget": {"total_attempts": 1, "history": history}}
        entry = EL.record_failure_lesson(self.root, regressed, kind="correction_exhausted", reason="A fix broke a second thing",
                                         files=["src/reg.py"], now_iso=STAMP)
        self.assertEqual(entry["category"], "corrective_regression")
        self.assertEqual(EL.record_failure_lesson(self.root, {"job_id": "j-x"}, kind="scope_runaway", reason="Touched 9 unplanned files",
                                                  files=["src/x.py"], now_iso=STAMP)["category"], "unnecessary_complexity")

    def test_trouble_that_is_not_the_agents_mistake_teaches_nothing(self):
        for kind, reason in (("correction_exhausted", "You've hit your usage limit. Try again at 3:00 PM"),
                             ("stagnation", "503 Service Unavailable from the provider, no model could answer"),
                             ("stagnation", "bash: xcodebuild: command not found"),
                             ("stagnation", "Low disk space: no space left on device"),
                             ("behavior_change", "The person asked for a different layout"),
                             ("scope_change", "The person widened the request to include billing")):
            self.assertIsNone(self.record(kind=kind, reason=reason), reason)
        self.assertEqual(self.lessons(), [])
        self.assertFalse((self.root / ".orchestrator" / "lessons.json").exists())

    def test_nothing_secret_is_kept_in_a_lesson(self):
        entry = self.record(reason="Retry loop used api_key=sk-abcdefghijklmnopqrstuvwxyz123456 against src/auth.py")
        self.assertNotIn("sk-abcdefghij", json.dumps(self.lessons()))
        self.assertIn("<redacted>", entry["what"])


class RecordingTheSameThingTests(WorkingProject):
    def test_recording_the_same_attempt_again_does_not_inflate_the_count(self):
        for _ in range(3):
            self.record(stalled_job("j-1"))
        self.assertEqual([(e["count"], e["jobs"]) for e in self.lessons()], [(1, ["j-1"])])
        self.record(stalled_job("j-1", attempts=3))                               # a later attempt of the same job is a new attempt
        self.assertEqual(self.lessons()[0]["count"], 2)
        self.assertEqual(self.lessons()[0]["jobs"], ["j-1"])

    def test_the_same_problem_in_different_words_from_different_jobs_is_one_lesson(self):
        self.record(stalled_job("j-1"), reason="Repeated edits to src/auth.py left test_login failing")
        self.record(stalled_job("j-2"), reason="The login fix kept changing src/auth.py without effect")
        got = self.lessons()
        self.assertEqual(len(got), 1)
        self.assertEqual((got[0]["count"], sorted(got[0]["jobs"])), (2, ["j-1", "j-2"]))

    def test_different_problems_sharing_words_stay_separate(self):
        self.record(stalled_job("j-1"), reason="Repeated edits left the login test failing", files=["src/auth.py"])
        self.record(stalled_job("j-2", failing=("test_checkout",), blocking=("topic:cart",), unmet=("R-9",)),
                    reason="Repeated edits left the login test failing", files=["src/checkout.py"])
        self.assertEqual(len(self.lessons()), 2)
        self.record(stalled_job("j-3"), kind="correction_exhausted", reason="Repeated edits left the login test failing")
        self.assertEqual(len(self.lessons()), 3)                                  # another category is another problem

    def test_old_lessons_are_read_without_inflating_or_losing_them(self):
        path = self.root / ".orchestrator" / "lessons.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps([{"pattern_key": "no_op_loop:x", "kind": "no_op_loop", "reason": "Edits to src/auth.py did nothing",
                                     "files": ["src/auth.py"], "count": 3, "job_id": "old-1", "last_seen": "2026-11-01T00:00:00Z"}]))
        got = self.lessons()
        self.assertEqual((got[0]["count"], got[0]["category"], got[0]["resolution"]), (3, "ineffective_attempts", None))
        self.record(stalled_job("j-2"), reason="Edits to src/auth.py did nothing again")
        self.assertEqual(json.loads(path.read_text())["version"], EL.LESSON_VERSION)
        self.assertEqual(len(self.lessons()), 1)
        self.assertEqual(self.lessons()[0]["count"], 4)

    def test_two_writers_do_not_lose_each_others_lessons(self):
        import threading
        errors = []

        def writer(n):
            try:
                self.record(stalled_job(f"j-{n}", failing=(f"test_{n}",), blocking=(f"topic:{n}",), unmet=(f"R-{n}",)),
                            reason=f"Problem {n} in module{n}", files=[f"src/m{n}.py"])
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=writer, args=(n,)) for n in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(self.lessons()), 6)


class MergingLessonsTests(WorkingProject):
    def entries(self):
        a = EL.record_failure_lesson(self.root, stalled_job("j-1"), kind="no_op_loop", reason="Repeated edits to src/auth.py left test_login failing",
                                     files=["src/auth.py"], now_iso="2026-12-09T10:00:00+00:00")
        EL.confirm_recovery(self.root, {"job_id": "j-1", "touched_files": ["src/auth.py"]}, now_iso="2026-12-10T09:00:00+00:00")
        mine = EL.stored_lessons(self.root)
        other = [dict(a, attempts=["j-2:no_op_loop:2"], jobs=["j-2"], resolution=None, last_seen="2026-12-09T12:00:00+00:00", why="other words"),
                 {"kind": "scope_runaway", "reason": "Touched nine unplanned files", "files": ["web/app.css"], "count": 1, "job_id": "j-5",
                  "last_seen": "2026-12-01T00:00:00Z"}]
        return mine, other

    def test_merging_gives_the_same_result_in_any_order_and_repeats_change_nothing(self):
        mine, other = self.entries()
        ab, ba = EL.merge_lessons(mine, other), EL.merge_lessons(other, mine)
        self.assertEqual(json.dumps(ab, sort_keys=True), json.dumps(ba, sort_keys=True))
        self.assertEqual(EL.merge_lessons(ab, ab, mine), ab)
        auth = next(e for e in ab if e["category"] == "ineffective_attempts")
        self.assertEqual((auth["count"], auth["jobs"], auth["resolution"]["status"]), (2, ["j-1", "j-2"], "verified"))   # evidence and the resolution are both kept
        self.assertEqual(len(ab), 2)

    def test_the_newest_resolution_wins_and_a_recurrence_is_not_hidden_by_an_older_verification(self):
        mine, other = self.entries()
        other[0]["resolution"] = {"status": "recurred", "job": "j-1", "at": "2026-12-11T00:00:00+00:00", "files": []}
        merged = EL.merge_lessons(other, mine)
        self.assertEqual(next(e for e in merged if e["category"] == "ineffective_attempts")["resolution"]["status"], "recurred")


class VerifiedRecoveryTests(WorkingProject):
    def test_a_verified_completion_turns_an_observation_into_guidance(self):
        self.record(stalled_job("j-1", touched_files=["src/auth.py"]))
        before = EL.relevant_lessons_block(self.root, files=["src/auth.py"], query="")
        self.assertIn("Cause and remedy not established: a warning, not a rule", before)
        self.assertEqual(EL.confirm_recovery(self.root, {"job_id": "j-1", "touched_files": ["src/auth.py"]}, now_iso="2026-12-10T09:00:00+00:00"), 1)
        resolution = self.lessons()[0]["resolution"]
        self.assertEqual((resolution["status"], resolution["job"], resolution["files"]), ("verified", "j-1", ["src/auth.py"]))
        after = EL.relevant_lessons_block(self.root, files=["src/auth.py"], query="")
        self.assertIn("Recovered and verified in job j-1: the fix touched src/auth.py", after)
        self.assertNotIn("not established", after)

    def test_a_job_that_never_verified_resolves_nothing_and_neither_does_another_job(self):
        self.record(stalled_job("j-1"))
        self.assertEqual(EL.confirm_recovery(self.root, {"job_id": "j-other"}), 0)
        self.assertEqual(EL.confirm_recovery(self.root, {}), 0)
        self.assertIsNone(self.lessons()[0]["resolution"])
        EL.confirm_recovery(self.root, {"job_id": "j-1"})
        self.assertEqual(EL.confirm_recovery(self.root, {"job_id": "j-1"}), 0)    # idempotent

    def test_a_fix_that_did_not_hold_is_no_longer_presented_as_guidance(self):
        self.record(stalled_job("j-1"))
        EL.confirm_recovery(self.root, {"job_id": "j-1", "touched_files": ["src/auth.py"]}, now_iso="2026-12-10T09:00:00+00:00")
        self.record(stalled_job("j-2"), now_iso="2026-12-11T09:00:00+00:00")
        self.assertEqual(self.lessons()[0]["resolution"]["status"], "recurred")
        block = EL.relevant_lessons_block(self.root, files=["src/auth.py"])
        self.assertIn("An earlier fix did not prevent it from happening again", block)
        self.assertNotIn("Recovered and verified", block)

    def test_recurrence_in_the_same_job_after_its_own_recovery_is_the_same_attempt_not_a_failure(self):
        self.record(stalled_job("j-1"))
        EL.confirm_recovery(self.root, {"job_id": "j-1"})
        self.record(stalled_job("j-1"))                                           # the same attempt replayed
        self.assertEqual(self.lessons()[0]["resolution"]["status"], "verified")


class RelevanceAndCurrencyTests(WorkingProject):
    def test_an_unrelated_lesson_that_keeps_recurring_never_enters_the_prompt(self):
        for n in range(6):
            self.record(stalled_job(f"j-{n}"), kind="scope_runaway", reason="CSS tweak touched unrelated files",
                        files=["web/styles.css"], now_iso=f"2026-12-0{n + 1}T10:00:00+00:00")
        self.assertEqual(self.lessons()[0]["count"], 6)
        self.assertEqual(EL.relevant_lessons_block(self.root, files=["src/label.py"], query="Rename the label"), "")

    def test_where_it_happened_or_what_it_names_makes_a_lesson_relevant(self):
        self.record(stalled_job("j-1"))
        for kwargs in ({"files": ["src/auth.py"]},                                 # the file
                       {"files": ["src/other.py"], "query": "tests failing: test_login"},   # a failing test it names
                       {"query": "Fix the login edits in the auth failing tests"}):        # two words of the task
            self.assertIn("src/auth.py", EL.relevant_lessons_block(self.root, **kwargs), kwargs)
        self.assertEqual(EL.relevant_lessons_block(self.root, query="login"), "")  # one shared word is a coincidence

    def test_lessons_about_changed_code_are_history_and_about_gone_code_are_left_out(self):
        self.record(stalled_job("j-1", touched_files=["src/auth.py"]))
        EL.confirm_recovery(self.root, {"job_id": "j-1", "touched_files": ["src/auth.py"]})
        self.assertIn("Recovered and verified", EL.relevant_lessons_block(self.root, files=["src/auth.py"]))
        (self.root / "src" / "auth.py").write_text("def login():\n    return 2  # rewritten\n")
        changed = EL.relevant_lessons_block(self.root, files=["src/auth.py"])
        self.assertIn("Historical: the code has changed since", changed)
        self.assertNotIn("Recovered and verified", changed)                        # the old fix no longer instructs anything
        (self.root / "src" / "auth.py").unlink()
        self.assertEqual(EL.relevant_lessons_block(self.root, files=["src/auth.py"]), "")

    def test_a_lesson_from_before_files_were_fingerprinted_is_a_warning_not_guidance(self):
        path = self.root / ".orchestrator" / "lessons.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps([{"pattern_key": "k", "kind": "no_op_loop", "reason": "Edits to src/auth.py did nothing",
                                     "files": ["src/auth.py"], "count": 1, "job_id": "old", "last_seen": STAMP}]))
        self.assertIn("a warning, not a rule", EL.relevant_lessons_block(self.root, files=["src/auth.py"]))

    def test_a_verified_recent_lesson_outranks_an_unconfirmed_one_and_the_limit_holds(self):
        for n, kind in enumerate(("no_op_loop", "scope_runaway", "correction_exhausted", "approach_rejected", "stagnation", "debug_stall")):
            EL.record_failure_lesson(self.root, {"job_id": f"k-{n}"}, kind=kind, reason=f"Problem {kind}", files=["src/label.py"], now_iso=STAMP)
        EL.confirm_recovery(self.root, {"job_id": "k-1"})
        block = EL.relevant_lessons_block(self.root, files=["src/label.py"], limit=3)
        lines = [line for line in block.splitlines() if line.startswith("- ")]
        self.assertEqual(len(lines), 3)
        self.assertIn("Recovered and verified in job k-1", lines[0])
        self.assertLessEqual(len(block), EL.MAX_BLOCK_CHARS + 200)

    def test_the_block_stays_within_its_budget_by_dropping_whole_lessons(self):
        for n in range(6):
            EL.record_failure_lesson(self.root, {"job_id": f"k-{n}"}, kind="scope_runaway", files=["src/label.py"], now_iso=STAMP,
                                     reason=f"Problem {n}: " + "a very long description of what went wrong in the module " * 6,
                                     category=("misunderstood_intent", "other", "ux_inconsistency", "unnecessary_complexity",
                                               "unsupported_verification", "corrective_regression")[n])
        block = EL.relevant_lessons_block(self.root, files=["src/label.py"], limit=6)
        body = block.split("-->\n", 1)[1].rsplit("\n<!--", 1)[0]
        lines = [line for line in body.splitlines() if line.startswith("- ")]
        self.assertLessEqual(len(body), EL.MAX_BLOCK_CHARS)
        self.assertTrue(0 < len(lines) < 6)
        self.assertTrue(all(line.endswith(("warning, not a rule.", "job(s).")) for line in lines), lines)   # none cut off mid-sentence

    def test_lessons_that_say_nothing_about_where_merge_only_when_they_are_about_the_same_thing(self):
        job = {"job_id": "k-1"}
        for n, reason in enumerate(("The plan built a parallel score store", "The plan built a parallel score store", "The plan invented a billing queue")):
            EL.record_failure_lesson(self.root, {"job_id": f"k-{n}"}, kind="approach_rejected", reason=reason, category="unnecessary_complexity",
                                     files=[], now_iso=STAMP)
        got = self.lessons()
        self.assertEqual(sorted(e["count"] for e in got), [1, 2])

    def test_each_role_is_told_what_to_do_with_the_lesson(self):
        self.record(stalled_job("j-1"))
        intros = {}
        for role in ("planner", "builder", "debugger", "reviewer"):
            block = EL.relevant_lessons_block(self.root, files=["src/auth.py"], role=role)
            intros[role] = next(line for line in block.splitlines() if line in EL.ROLE_INTRO.values())
        self.assertEqual(len(set(intros.values())), 4)
        self.assertIn("do not repeat a failed hypothesis", intros["debugger"])
        self.assertIn("check it", intros["reviewer"])

    def test_the_block_is_a_budgetable_context_section(self):
        import llm
        self.record(stalled_job("j-1"))
        block = EL.relevant_lessons_block(self.root, files=["src/auth.py"])
        header = block.splitlines()[0]
        self.assertEqual(llm._parse_ctx_attrs(header[header.index("priority"):header.index("-->")]),
                         ("relevant", "prior_lessons", "experience_loop"))
        self.assertIn("take precedence over these", block)                         # lessons never outrank the request or the code


class LessonsReachRealPromptsTests(WorkingProject):
    """The prompts as the real code paths assemble them."""

    def setUp(self):
        super().setUp()
        self.record(stalled_job("j-1"), kind="scope_runaway", reason="Replaced the label with a parallel label store instead of extending LABEL",
                    files=["src/label.py"])
        EL.record_failure_lesson(self.root, {"job_id": "j-9"}, kind="scope_runaway", reason="Unrelated CSS rewrite touched many files",
                                 files=["web/styles.css"], now_iso=STAMP)

    def check(self, prompt):
        self.assertIn("### PRIOR PROJECT LESSONS", prompt)
        self.assertIn("parallel label store", prompt)
        self.assertNotIn("Unrelated CSS rewrite", prompt)

    def test_the_builder_prompt(self):
        import run_builder
        captured = {}

        def fake(model, prompt, **_kw):
            captured["prompt"] = prompt
            raise RuntimeError("stop after the prompt is built")

        job = {"job_id": "j-b", "type": "feature-plan", "title": "Rename the label",
               "plan": {"summary": "Rename the label", "likely_files": ["src/label.py"], "acceptance_criteria": ["Reads Save"]}}
        path = self.root / "j.json"
        path.write_text(json.dumps(job))
        with patch.object(run_builder, "run_llm", side_effect=fake), patch.object(run_builder, "OUTPUT_DIR", self.root / "out"), \
             patch.object(run_builder, "ROOT", self.root), patch.object(run_builder, "require_build_space"), \
             patch.object(run_builder, "resolve_builder_model", return_value="claude-opus-4-8"):
            with self.assertRaises(RuntimeError):
                run_builder.run_builder(path)
        self.check(captured["prompt"])
        self.assertIn(EL.ROLE_INTRO["builder"], captured["prompt"])

    def test_the_debug_prompt(self):
        import debug_job
        job = {"job_id": "j-d", "type": "bug-fix", "status": "debugging", "debug_phase": "propose", "reviewer": "claude-sonnet-4-6",
               "iteration": 0, "plan": {"likely_files": ["src/label.py"]}, "title": "Label is wrong"}
        path = self.root / "job.json"
        path.write_text(json.dumps(job))
        out_dir = self.root / "output"
        proposal = json.dumps({"evidence": "e", "hypothesis": "h", "confidence": 0.9, "action": "patch", "files_changed": [],
                               "targeted_tests": [], "implementation_plan": "p", "expected_signal": "s", "stop_condition": "c", "summary": "s"})
        with patch.object(debug_job, "OUTPUT_DIR", out_dir), patch.object(debug_job, "ROOT", self.root), patch.object(debug_job, "run_implement"), \
             patch.object(debug_job, "run_llm", return_value=(proposal, "claude-sonnet-4-6", "sess")):
            debug_job.run_debug_iteration(path)
        saved = json.loads(path.read_text())
        prompt = (out_dir / "j-d" / f"iter_{saved['iteration']}" / "prompt.md").read_text(encoding="utf-8")
        self.check(prompt)
        self.assertIn(EL.ROLE_INTRO["debugger"], prompt)

    def test_the_corrective_review_prompt(self):
        import review_ready as rr
        brief = self.root / "brief.md"
        brief.write_text("Rename the label")
        diff = ("diff --git a/src/label.py b/src/label.py\n--- a/src/label.py\n+++ b/src/label.py\n@@ -1 +1 @@\n-LABEL = 'Save'\n+LABEL = 'Store'\n")
        prompts = []

        def fake(model, prompt, **_kw):
            prompts.append(prompt)
            return ("## Blockers\nNone\n", "m", "sid")

        argv = ["review_ready.py", "7", "--brief-file", str(brief), "--reviewer", "x"]
        with patch.object(sys, "argv", argv), patch.object(rr, "ROOT", self.root), patch.object(rr, "OUTPUT_DIR", self.root / "out"), \
             patch.object(rr, "gh_text", return_value="{}"), patch.object(rr, "load_pr_diff", return_value=diff), \
             patch.object(rr, "run_llm", side_effect=fake), open(os.devnull, "w") as sink, contextlib.redirect_stdout(sink):
            rr.main()
        self.check(prompts[0])
        self.assertIn(EL.ROLE_INTRO["reviewer"], prompts[0])

    def test_the_planner_prompt(self):
        from tests.test_adaptive_planning import SimplicityInPlanningTests

        def seed(root):
            EL.record_failure_lesson(root, {"job_id": "j-p"}, kind="approach_rejected", category="unnecessary_complexity",
                                     reason="The photo leaderboard plan built a parallel score store instead of extending the scoring module",
                                     files=[], now_iso=STAMP)
            EL.record_failure_lesson(root, {"job_id": "j-q"}, kind="scope_runaway",
                                     reason="Payment webhook retries touched the invoice templates", files=[], now_iso=STAMP)

        planner_prompts, _ = SimplicityInPlanningTests("plan_a_leaderboard").plan_a_leaderboard(["src/scoring.py"], setup=seed)
        spec_prompt = next(p for p in planner_prompts if "### PASS A: LIVING FEATURE SPEC" in p)
        self.assertIn("### PRIOR PROJECT LESSONS", spec_prompt)
        self.assertIn(EL.ROLE_INTRO["planner"], spec_prompt)
        self.assertIn("parallel score store", spec_prompt)
        self.assertNotIn("Payment webhook", spec_prompt)


if __name__ == "__main__":
    unittest.main()
