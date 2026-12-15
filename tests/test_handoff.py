"""Handing a job to another computer from its job page ("Run on <computer>" / "Move to <computer>"): the job waiting on
the person is moved, never started past that decision; and this computer doesn't take it straight back while the other
computer's snapshot hasn't caught up (it did: a job bounced back to the Air 3 s after being handed to the Pro)."""
import json
import shutil
import subprocess
import unittest
from pathlib import Path

APP = (Path(__file__).resolve().parents[1] / "orchestrator/web/static/app.js").read_text()


@unittest.skipUnless(shutil.which("node"), "Node.js required")
class HandoffTests(unittest.TestCase):
    SCRIPT = r"""
const fs = require('fs'), vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');
const code = src.slice(src.indexOf('// Jobs this computer just handed to another'), src.indexOf('async function tryAutoFailoverAction('));
const calls = [], store = {};
const ctx = { calls, state: { project: { computer: { name: 'Mac' } } }, location: { hash: '#/jobs/j21' },
  localStorage: { getItem: (k) => store[k] ?? null, setItem: (k, v) => { store[k] = v; } },
  peerApi: async (peer, path, body) => { calls.push(['peer', path, body && body.action]); if (body?.job) ctx.sent = body.job; return path === 'jobs/import-remote' ? { id: 'j21' } : {}; },
  api: async (path) => { calls.push(['here', path]); return {}; },
  toast: (m) => calls.push(['toast', m]), refreshState: async () => {}, route: () => calls.push(['route']) };
vm.createContext(ctx);
vm.runInContext(code + '; this.handoffJobToMachine = handoffJobToMachine; this.recentHandoffs = recentHandoffs;', ctx);
const peer = { machine: { name: 'Leemos MacBook Pro' }, activeRoot: '/p', projectRoot: '/p' };
(async () => {
  await ctx.handoffJobToMachine(peer, { jobId: 'j21', job: { status: 'human-needed' }, summary: {}, action: '' });
  const moved = calls.splice(0);
  await ctx.handoffJobToMachine(peer, { jobId: 'j22', job: {}, summary: {}, action: 'resume' });
  const ran = calls.splice(0);
  console.log(JSON.stringify({ moved, ran, hash: ctx.location.hash, remembered: ctx.recentHandoffs.has('j21'), other: ctx.recentHandoffs.has('j99') }));
})();
"""

    def test_a_job_waiting_on_you_is_moved_not_started_and_isnt_taken_straight_back(self):
        out = json.loads(subprocess.run(["node", "-e", self.SCRIPT, str(Path(__file__).resolve().parents[1] / "orchestrator/web/static/app.js")],
                                        capture_output=True, text=True, check=True).stdout)
        self.assertIn(["peer", "jobs/import-remote", None], out["moved"])
        self.assertFalse(any(c[:2] == ["peer", "runs"] for c in out["moved"]))           # no run started past your decision
        self.assertIn("It's waiting for you there", next(c[1] for c in out["moved"] if c[0] == "toast"))
        self.assertIn(["peer", "runs", "resume"], out["ran"])                             # a resumable job is started there
        self.assertEqual(out["hash"], "#/")                                              # not back to this job's page
        self.assertTrue(out["remembered"])
        self.assertFalse(out["other"])

    def test_continue_on_takes_the_job_as_it_is_now_to_the_computer_that_has_its_folder(self):
        script = self.SCRIPT[:self.SCRIPT.index("(async () => {")] + r"""
const at = src.indexOf('async continue_on('), body = src.slice(at, src.indexOf('\n  },', at) + 4);
ctx.findReadyFailoverMachine = async (project, named) => { calls.push(['find', named]); return named === 'Air' ? peer : null; };
ctx.api = async (path) => ({ job: { status: 'human-needed', reference_artifacts: [{ name: 'DAoC' }] }, summary: {} });
vm.runInContext('this.go = ({' + body + '}).continue_on;', ctx);
(async () => {
  await ctx.go({ job: 'j21', computer: 'Nowhere', then: 'resume' });
  const unreachable = calls.splice(0);
  await ctx.go({ job: 'j21', computer: 'Air', then: 'resume' });
  console.log(JSON.stringify({ unreachable, calls, sent: ctx.sent }));
})();
"""
        out = json.loads(subprocess.run(["node", "-e", script, str(Path(__file__).resolve().parents[1] / "orchestrator/web/static/app.js")],
                                        capture_output=True, text=True, check=True).stdout)
        self.assertEqual([c[0] for c in out["unreachable"]], ["find", "toast"])  # nothing moved
        self.assertIn(["peer", "runs", "resume"], out["calls"])
        self.assertEqual(out["sent"]["authoritative_job"]["reference_artifacts"], [{"name": "DAoC"}])


class WiringTests(unittest.TestCase):
    def test_the_remote_job_page_doesnt_take_back_a_job_just_handed_off(self):
        self.assertIn("if ((machine?.online || machine?.reachable) && !rj.active_run && !recentHandoffs.has(jobId)) {", APP)

    def test_the_button_says_move_when_the_job_waits_on_you(self):
        self.assertIn('btn.textContent = failoverAction ? `Run on ${peer.machine.name}` : `Move to ${peer.machine.name}`;', APP)
        self.assertIn('["human-needed", "planned", "designing", "review-needed"].includes(s.status) ? "" : "resume";', APP)


if __name__ == "__main__":
    unittest.main()
