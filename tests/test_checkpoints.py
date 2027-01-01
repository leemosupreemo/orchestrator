"""Architectural oversight, slice 3: parent-level checkpoints (docs/superpowers/specs/2026-12-01-architectural-oversight-
design.md). Between waves of a consequential job's parts the architect looks at what the finished parts built; a blocker
holds the parts it names until the person decides; a clean "proceed" changes nothing; small jobs never pay for it."""
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from orchestrator import job_lineage, job_parts, living_spec, oversight
from tests.test_parts_integrity import NOW, family

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "orchestrator" / "scripts"))


def answer(decision="proceed", **finding):
    return {"decision": decision, "summary": "Parts 2 and 4 duplicate the lobby state.",
            "findings": [{"id": "ARCH-001", "severity": "blocker", "affected_parts": ["p3", "elsewhere"], "evidence": ["lobby.py:12"],
                          "recommendation": "Reuse LobbyStore.", "requirement_ids": ["R-2"], **finding}]}


class WhenTests(unittest.TestCase):
    def test_due_when_a_consequential_job_has_new_finished_parts_and_more_to_plan(self):
        jobs = family()                                               # p2 and p4 done, p3 ready to plan
        self.assertTrue(oversight.checkpoint_due(jobs["mp"], jobs.get, now=NOW))
        jobs["mp"]["checkpoints"] = [{"completed": ["p2", "p4"], "decision": "proceed"}]
        self.assertFalse(oversight.checkpoint_due(jobs["mp"], jobs.get, now=NOW))      # nothing new since
        small = family(p4=None)
        small["mp"]["deferred_job_ids"] = ["p2", "p3"]
        self.assertFalse(oversight.checkpoint_due(small["mp"], small.get, now=NOW))   # under CHECKPOINT_MIN_PARTS: no call
        busy = family(mp={"checkpoint_running": NOW - 60})
        self.assertFalse(oversight.checkpoint_due(busy["mp"], busy.get, now=NOW))      # one is already looking

    def test_nothing_to_plan_means_nothing_to_check_before(self):
        jobs = family(p3={"status": "completed"})
        self.assertFalse(oversight.checkpoint_due(jobs["mp"], jobs.get, now=NOW))


class AnswerTests(unittest.TestCase):
    def test_the_answer_is_checked(self):
        got = oversight.parse_checkpoint(answer("revise_remaining_plan"), ["p2", "p3", "p4"])
        self.assertEqual(got["decision"], "revise_remaining_plan")
        self.assertEqual(got["findings"][0]["affected_parts"], ["p3"])              # only this job's parts
        with self.assertRaises(oversight.CheckpointError):
            oversight.parse_checkpoint({"decision": "rewrite everything"}, [])
        with self.assertRaises(oversight.CheckpointError):
            oversight.parse_checkpoint("not json", [])

    def test_proceed_cannot_also_block(self):
        got = oversight.parse_checkpoint(answer("proceed"), ["p3"])
        self.assertEqual(got["findings"][0]["severity"], "major")


class HoldTests(unittest.TestCase):
    def jobs(self, decision="correct_implementation", **finding):
        jobs = family()
        jobs["mp"]["checkpoints"] = [{"completed": ["p2", "p4"], **oversight.parse_checkpoint(answer(decision, **finding), ["p2", "p3", "p4"])}]
        return jobs

    def test_a_blocker_holds_the_parts_it_names_until_the_person_decides(self):
        jobs = self.jobs()
        self.assertEqual(oversight.held_parts(jobs["mp"]), {"p3"})
        self.assertEqual(job_parts.ready_wave(jobs["mp"], jobs.get, now=NOW), [])
        rows = {r["id"]: r for r in job_parts.outcome(jobs["mp"], jobs.get, now=NOW)["parts"]}
        self.assertEqual(rows["p3"]["state"], "held")
        self.assertTrue(oversight.needs_person(jobs["mp"]))
        oversight.resolve_checkpoint(jobs["mp"], "Accepted: LobbyStore is split in Part 5", "2026-12-01T10:00:00")
        self.assertEqual((oversight.held_parts(jobs["mp"]), oversight.needs_person(jobs["mp"])), (set(), False))
        self.assertEqual(job_parts.ready_wave(jobs["mp"], jobs.get, now=NOW), ["p3"])
        with self.assertRaises(ValueError):
            oversight.resolve_checkpoint(jobs["mp"], "again")

    def test_a_blocker_naming_no_part_holds_them_all_and_a_reason_is_required(self):
        jobs = self.jobs(affected_parts=[])
        self.assertEqual(oversight.held_parts(jobs["mp"]), {"p2", "p3", "p4"})
        with self.assertRaises(ValueError):
            oversight.resolve_checkpoint(jobs["mp"], "  ")

    def test_proceed_needs_nobody(self):
        jobs = self.jobs("proceed")
        self.assertEqual((oversight.held_parts(jobs["mp"]), oversight.needs_person(jobs["mp"])), (set(), False))

    def test_the_job_says_it_needs_the_person(self):
        from orchestrator.web import server
        jobs = self.jobs()
        summary = server.with_parts({"id": "mp", "state": {"group": "working", "label": "Building"}}, jobs["mp"], Path("/nonexistent"), jobs.get)
        self.assertEqual((summary["state"]["group"], summary["state"]["label"]), ("needs_you", "Architect checkpoint"))
        self.assertIn("duplicate the lobby state", summary["state"]["reason"])


class ScriptTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.runtime = Path(tmp.name)
        (self.runtime / "jobs").mkdir()
        for jid, job in family().items():
            (self.runtime / "jobs" / f"{jid}.json").write_text(json.dumps(job))
        self.path = self.runtime / "jobs" / "mp.json"
        import checkpoint
        self.cp = checkpoint
        from types import SimpleNamespace
        patcher = mock.patch.object(checkpoint, "PROJECT_CONFIG", SimpleNamespace(runtime_dir=self.runtime))
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_with(self, replies, options=("gpt-5.5",)):
        replies = iter(replies)
        with mock.patch("model_router.get_prioritized_models", return_value=list(options)):
            return self.cp.run(self.path, llm=lambda prompt: (next(replies), "gpt-5.5"))

    def test_it_records_the_architects_answer_and_what_it_looked_at(self):
        entry = self.run_with([json.dumps(answer("correct_implementation"))])
        saved = json.loads(self.path.read_text())
        self.assertEqual((entry["decision"], entry["completed"], entry["model"]), ("correct_implementation", ["mp", "p2", "p4"], "gpt-5.5"))  # Part 1 is finished work too
        self.assertEqual(saved["checkpoints"][-1]["findings"][0]["affected_parts"], ["p3"])
        self.assertNotIn("checkpoint_running", saved)

    def test_no_architect_or_an_unreadable_answer_never_holds_the_job(self):
        self.assertTrue(self.run_with([], options=())["unavailable"])
        entry = self.run_with(["nonsense", "still nonsense"])
        self.assertEqual((entry["decision"], entry["unavailable"]), ("proceed", True))
        self.assertFalse(oversight.needs_person(json.loads(self.path.read_text())))

    def test_the_evidence_names_finished_and_remaining_parts(self):
        text = self.cp.evidence(json.loads(self.path.read_text()), job_lineage.finder(self.runtime))
        self.assertIn("## Finished work", text)
        self.assertIn("(id p2;", text)
        self.assertIn("## Remaining parts", text)
        self.assertIn("Waits for: p2", text)


class WiringTests(unittest.TestCase):
    def test_the_parts_loop_checks_before_planning_and_reviews_see_the_architecture(self):
        import inspect
        from orchestrator.web import server
        tick = inspect.getsource(server.UIServer.parts_tick)
        self.assertLess(tick.index("oversight.checkpoint_due(parent, find, root=root)"), tick.index("job_parts.ready_wave(parent or {}, find"))
        self.assertIn('"checkpoint.py"', tick)
        self.assertIn('architecture.context_block(ROOT, "reviewer")', (ROOT / "orchestrator" / "scripts" / "review_ready.py").read_text())
        self.assertIn("Judge architectural coherence too", (ROOT / "orchestrator" / "scripts" / "final_check.py").read_text())
        self.assertIn('elif op == "checkpoint":', inspect.getsource(server))

    def test_a_replan_cant_drop_an_approved_requirement(self):
        original = {"functional_requirements": [{"id": "R-1", "text": "Join"}, {"id": "R-2", "text": "Invite"}]}
        revised = {"functional_requirements": [{"id": "R-1", "text": "Join"}]}
        self.assertIn("Approved requirement R-2 was dropped during replanning: 'Invite'",
                      living_spec.validate_replan_invariants(original, {"tasks": []}, revised))
        self.assertEqual(living_spec.validate_replan_invariants(original, {"tasks": []}, original), [])


@unittest.skipUnless(shutil.which("node"), "Node.js required")
class PageTests(unittest.TestCase):
    HARNESS = r"""
const fs = require('fs'), vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');
require(require('path').join(require('path').dirname(process.argv[1]), 'html.js'));
const ctx = { Html: globalThis.Html, esc: (s) => String(s), act: (a) => `data-action="${a}"` }; vm.createContext(ctx);
vm.runInContext(src.slice(src.indexOf('const OUTCOME_REASONS ='), src.indexOf('function unplacedPartsHtml(')), ctx);
console.log(JSON.stringify(vm.runInContext(process.argv[2], ctx)));"""

    def test_the_checkpoint_card_shows_only_while_a_decision_is_needed(self):
        c = json.dumps({**oversight.parse_checkpoint(answer("correct_implementation"), ["p3"]), "needs_person": True})
        body = (f"[checkpointDecisionHtml({c}, 'mp'), checkpointDecisionHtml({{ running: true }}, 'mp'), "
                f"checkpointDecisionHtml({{ ...{c}, needs_person: false, resolved: {{ reason: 'Fine' }} }}, 'mp')]")
        out = subprocess.run(["node", "-e", self.HARNESS, str(ROOT / "orchestrator" / "web" / "static" / "app.js"), body], capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        waiting, running, resolved = json.loads(out.stdout)
        self.assertIn("Fix a finished part first: Parts 2 and 4 duplicate the lobby state.", waiting)
        self.assertIn('data-action="fix_part"', waiting)
        self.assertIn('data-outcome-op="checkpoint"', waiting)
        self.assertIn('data-action="revise"', waiting)
        self.assertIn("Reuse LobbyStore.", waiting)
        self.assertEqual((running, resolved), ("", ""))

    def test_findings_say_what_they_mean_for_the_person(self):
        def render(*findings):
            c = json.dumps({"decision": "revise_remaining_plan", "summary": "Overlap.", "needs_person": True, "findings": list(findings)})
            body = f"checkpointDecisionHtml({c}, 'mp', [{{ id: 'p3', number: 3 }}])"
            out = subprocess.run(["node", "-e", self.HARNESS, str(ROOT / "orchestrator" / "web" / "static" / "app.js"), body], capture_output=True, text=True)
            self.assertEqual(out.returncode, 0, out.stderr)
            return json.loads(out.stdout)
        major = {"id": "A", "severity": "major", "affected_parts": ["p3"], "recommendation": "Drop it.", "evidence": ["ui.ts:10"]}
        one = render(major)
        self.assertIn("<summary>Why?</summary>", one)
        self.assertIn("ui.ts:10", one)
        self.assertNotIn("Worth fixing", one)
        two = render(major, {**major, "id": "B", "severity": "blocker", "state": "open"})
        for said in ("Findings (2)", "Worth fixing", "Blocks Part 3"):
            self.assertIn(said, two)
        self.assertIn("Blocks the next parts", render({**major, "severity": "blocker", "affected_parts": []}))

    def test_going_ahead_is_one_tap_and_other_decisions_still_ask_why(self):
        script = r"""
const fs = require('fs'), vm = require('vm'), assert = require('node:assert/strict');
const src = fs.readFileSync(process.argv[1], 'utf8');
let click, asked = 0, fail = false; const sent = [], said = [];
const ctx = { Html: {}, esc: String, act: () => '', route: async () => {}, toast: (m) => said.push(m), encodeURIComponent,
  formDialog: async () => { asked++; return { reason: 'Not needed' }; },
  api: async (path, o) => { sent.push([path, o.body]); if (fail) throw Error('Offline'); },
  document: { addEventListener: (_, f) => { click = f; } } };
vm.createContext(ctx);
vm.runInContext(src.slice(src.indexOf('const OUTCOME_REASONS ='), src.indexOf('// The Parts section: a job')), ctx);
const tap = async (dataset) => { const el = { tagName: 'BUTTON', dataset }; await click({ target: { closest: () => el }, preventDefault() {} }); return el; };
(async () => {
  let el = await tap({ outcomeOp: 'checkpoint', job: 'mp', target: 'latest' });
  assert.equal(asked, 0);
  assert.equal(sent[0][0], 'jobs/mp/outcome');
  assert.match(sent[0][1].reason, /chose to go ahead/);                       // the server keeps a reason on record
  assert(el.disabled);                                                        // a second tap can't decide twice
  assert.deepEqual(said, ['Going ahead with the plan']);
  await tap({ outcomeOp: 'waive', job: 'mp', target: 'R-1' });
  assert.equal(asked, 1);
  assert.equal(sent[1][1].reason, 'Not needed');
  fail = true;
  el = await tap({ outcomeOp: 'checkpoint', job: 'mp', target: 'latest' });
  assert(!el.disabled && said.at(-1) === 'Offline');                          // it didn't go through: try again
})().catch((e) => { console.error(e); process.exit(1); });
"""
        out = subprocess.run(["node", "-e", script, str(ROOT / "orchestrator" / "web" / "static" / "app.js")], capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)


if __name__ == "__main__":
    unittest.main()


class PartsLoopTests(unittest.TestCase):
    """The real background loop (UIServer.parts_tick), with its sessions faked."""
    def setUp(self):
        from orchestrator.web import server
        self.server = server
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.jobs = server.jobs_dir(self.root)
        self.jobs.mkdir(parents=True)
        for jid, job in family().items():                                 # p2 and p4 done, p3 ready to plan
            (self.jobs / f"{jid}.json").write_text(json.dumps(job))
        self.fake = __import__("types").SimpleNamespace(root=self.root, sessions=mock.MagicMock(), child_env=lambda: {})

    def tick(self):
        with mock.patch.object(self.server, "build_plan_epic", side_effect=lambda params, root: ["plan", params["job"]]):
            return self.server.UIServer.parts_tick(self.fake)

    def test_a_checkpoint_runs_before_the_next_wave_and_nothing_is_planned_while_it_runs(self):
        self.assertEqual(self.tick(), ["mp:checkpoint"])
        argv = self.fake.sessions.start.call_args.args[2]
        self.assertTrue(argv[-2].endswith("checkpoint.py") or "checkpoint.py" in " ".join(argv))
        self.assertTrue(json.loads((self.jobs / "mp.json").read_text())["checkpoint_running"])
        self.assertEqual(self.tick(), [])                                 # still looking: p3 isn't planned on top yet
        self.assertEqual(self.fake.sessions.start.call_count, 1)
        # the architect said proceed: the wave is planned
        mp = json.loads((self.jobs / "mp.json").read_text())
        mp.pop("checkpoint_running")
        mp["checkpoints"] = [{"completed": ["p2", "p4"], "decision": "proceed", "findings": []}]
        (self.jobs / "mp.json").write_text(json.dumps(mp))
        self.assertEqual(self.tick(), ["p3"])

    def test_a_blocker_keeps_the_named_part_unplanned(self):
        mp = json.loads((self.jobs / "mp.json").read_text())
        mp["checkpoints"] = [{"completed": ["p2", "p4"], **oversight.parse_checkpoint(answer("correct_implementation"), ["p2", "p3", "p4"])}]
        (self.jobs / "mp.json").write_text(json.dumps(mp))
        self.assertEqual(self.tick(), [])
        self.fake.sessions.start.assert_not_called()
