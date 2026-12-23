from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import runpy
import sys
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'orchestrator/scripts'))
import schedule_job as scheduler


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        self.output = io.StringIO()
        self.enterContext(contextlib.redirect_stdout(self.output))
        self.machine = {'name': 'local', 'models': ['fake'], 'execution_mode': 'local', 'priority': 0}
        self.probe = {'reachable': True, 'repo_exists': True, 'disk_free_gb': 100}

    def _start(self, job, error=None, status="planned"):
        """Run the scheduler on a real job file; the job as it is saved afterwards."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "jobs" / "a.json"
            path.parent.mkdir()
            path.write_text(json.dumps({"job_id": "a", "status": status, "title": "A", **job}))
            chosen = ({"group_id": "g"}, self.machine, self.probe, "fake", {"machine": "local", "model": "fake"})
            with patch.object(sys, "argv", ["schedule_job.py", str(path)]), patch.object(scheduler, "load_machines", return_value=[self.machine]), \
                    patch("orchestrator.free_ai.with_installed", side_effect=lambda job, root, machines: machines), \
                    patch("orchestrator.oversight.dispatch_block", return_value=""), patch.object(scheduler, "pause_for_machine", return_value=False), \
                    patch.object(scheduler, "schedule_ready_group", side_effect=error, return_value=chosen), patch.object(scheduler, "dispatch_job"):
                if error:
                    with self.assertRaises(type(error)):
                        scheduler.main()
                else:
                    scheduler.main()
            return json.loads(path.read_text())

    def test_a_job_no_computer_can_take_says_so_until_one_does(self):
        from orchestrator import dependencies
        none = scheduler.NoComputer("No eligible machines", [({"name": "Air"}, "Missing required CLIs: opencode"), ({"name": "Mini"}, "Ran out of disk space earlier on this job")])
        job = self._start({}, none)
        self.assertEqual(job["no_computer"]["reason"], "No computer could take this job. Air: it's missing opencode. Mini: it ran out of disk space.")
        found = [d for d in dependencies.collect_dependencies(job) if d["action"] == "choose_computer"]
        self.assertEqual([d["reason"] for d in found], [job["no_computer"]["reason"]])
        self.assertEqual([d for d in dependencies.collect_dependencies({**job, "status": "executing"}) if d["action"] == "choose_computer"], [])
        self.assertNotIn("no_computer", self._start(job))

    def test_a_start_that_fails_any_other_way_is_kept_until_one_works(self):
        from orchestrator import dependencies
        job = self._start({}, ValueError("settings.json is empty"))
        self.assertIn("start_failed", job)
        self.assertEqual([d["action"] for d in dependencies.collect_dependencies(job)], ["start_failed"])
        self.assertNotIn("start_failed", self._start(job))
        self.assertNotIn("start_failed", self._start({}, ValueError("x"), status="executing"))  # it was under way: its run says what happened

    def test_load_and_normalize_jobs(self):
        with patch.object(scheduler, 'read_json', return_value={'machines': [self.machine, {'enabled': False}]}):
            self.assertEqual(scheduler.load_machines(), [self.machine])
        with patch.object(scheduler, 'read_json', return_value={'job_id': 'a'}):
            self.assertEqual(scheduler.load_job(Path('a.json')), {'job_id': 'a'})
        for source, kind in (({'source': 'manual'}, 'bug-fix'), ({'plan': {'repro_steps': []}}, 'bug-fix'),
                             ({'source': 'quick'}, 'quick-fix'), ({'job_id': 'quick-a'}, 'quick-fix'), ({}, 'feature-plan')):
            with self.subTest(source=source):
                normalized = scheduler.normalize_job(source)
                self.assertEqual(normalized['type'], kind)
                self.assertNotIn('task_groups', source)
                self.assertEqual(len(normalized['task_groups']), 1)
        for job, expected in (({}, 'planning'), ({'type': 'feature-plan', 'approved': True}, 'implementation'),
                              ({'type': 'bug-investigate'}, 'investigation'), ({'type': 'quick-fix'}, 'implementation')):
            self.assertEqual(scheduler.synthetic_group_for_job(job)['kind'], expected)
        with self.assertRaisesRegex(ValueError, 'Unsupported'):
            scheduler.normalize_job({'task_groups': [{'resource_profile': 'invalid'}]})
        normalized = scheduler.normalize_job({'type': 'bug-fix', 'task_groups': [{'group_id': 'a'}]})
        self.assertEqual(normalized['task_groups'][0]['status'], 'pending')

    def test_dependencies_and_assignment(self):
        job = scheduler.normalize_job({'task_groups': [
            {'group_id': 'done', 'status': 'completed'}, {'group_id': 'a', 'depends_on': ['done']},
            {'group_id': 'b', 'depends_on': ['a']}, {'group_id': 'running', 'status': 'executing'}]})
        self.assertEqual([g['group_id'] for g in scheduler.ready_groups(job)], ['a'])
        job['task_groups'][1]['resource_profile'] = 'reasoning'
        assignment = scheduler.assign_group(job, 'a', self.machine, self.probe, 'fake')
        self.assertEqual(job['assigned_machine'], 'local')
        self.assertEqual(job['task_groups'][1]['status'], 'scheduled')
        self.assertEqual(job['dispatch_history'], [assignment])
        with self.assertRaises(KeyError):
            scheduler.assign_group(job, 'missing', self.machine, self.probe, 'fake')

    def test_model_preferences_fallback_and_restrictions(self):
        group = {'resource_profile': 'reasoning', 'preferred_models': ['missing', 'fake']}
        self.assertEqual(scheduler.choose_model(group, self.machine, {}), 'fake')
        group['preferred_models'] = []
        self.assertEqual(scheduler.choose_model(group, self.machine, {'planner': 'fake'}), 'fake')
        self.assertEqual(scheduler.choose_model(group, self.machine, {'planner': 'missing', 'builder': 'fake'}), 'fake')
        self.assertEqual(scheduler.choose_model(group, self.machine, {'allowed_models': ['missing', 'fake']}), 'fake')
        self.assertEqual(scheduler.choose_model(group, self.machine, {}), 'fake')
        self.assertFalse(scheduler.model_allowed('fake', ['missing']))
        for machine, allowed in (({'name': 'none', 'models': []}, None), (self.machine, ['missing'])):
            with self.assertRaisesRegex(RuntimeError, 'No compatible'):
                scheduler.choose_model(group, machine, {'allowed_models': allowed})

    def test_existing_job_can_schedule_with_detected_models_on_a_legacy_worker(self):
        machine = {**self.machine, 'models': ['gemini', 'codex', 'claude']}
        with patch.object(scheduler, 'read_json', return_value={'machines': [machine]}), \
             patch('orchestrator.project_setup.models_ready_here', return_value=['gpt-6.2-astra']):
            workers = scheduler.load_machines()
        job = {'allowed_models': ['gpt-6.2-astra']}
        group = {'resource_profile': 'implementation'}
        self.assertEqual(scheduler.choose_model(group, workers[0], job), 'gpt-6.2-astra')

    def test_machine_scoring_rewards_capacity_and_penalizes_load(self):
        group = {'resource_profile': 'implementation', 'preferred_roles': ['worker']}
        self.assertEqual(scheduler.score_machine(self.machine, {}, group)[0], -9999)
        self.assertEqual(scheduler.score_machine(self.machine, {'reachable': True}, group)[0], -9999)
        self.assertEqual(scheduler.score_machine(self.machine, {**self.probe, 'disk_free_gb': 0}, group)[0], -9999)
        machine = {**self.machine, 'priority': 10, 'supports_xcode': True, 'roles': ['worker'],
                   'tags': ['tailscale', 'interactive'], 'max_concurrent_jobs': 1, 'interactive_reserved': True}
        probe = {**self.probe, 'disk_free_gb': 20, 'hw': {'logical_cores': 8, 'cpu_model': 'Apple M3 Pro'},
                 'mem_free_mb': 30000, 'active_ai_jobs': 2, 'active_xcodebuild_count': 1,
                 'active_simulator_count': 1, 'cpu_load_1m': 2}
        score, components = scheduler.score_machine(machine, probe, group, previously_assigned='local')
        self.assertEqual(score, -50)
        self.assertTrue(any('stickiness' in c for c in components))
        for cpu in ('M1', 'M2', 'Intel'):
            score, components = scheduler.score_machine(self.machine, {**self.probe, 'hw': {'cpu_model': cpu}}, {'resource_profile': 'review'})
            self.assertEqual(score, 20 if cpu != 'Intel' else 0)
        score, components = scheduler.score_machine(machine, self.probe, {'resource_profile': 'reasoning'})
        self.assertEqual(score, 25)
        score, components = scheduler.score_machine(self.machine, self.probe, group, previously_assigned='other')
        self.assertEqual(score, -50)

    def test_selection_rejects_missing_models_binaries_and_unreachable_hosts(self):
        group = {'resource_profile': 'implementation'}
        machines = [{**self.machine, 'name': name} for name in ('denied', 'model', 'binary', 'offline', 'slow', 'winner')]
        job = {'allowed_machines': ['model', 'binary', 'offline', 'slow', 'winner']}
        def choose(group, machine, job):
            if machine['name'] == 'model':
                raise RuntimeError('No model')
            return 'fake'
        def probe(machine):
            return {**self.probe, 'binaries': {'cli': machine['name'] != 'binary'}}
        def score(machine, probe, group, previously_assigned=None):
            return {'offline': (-9999, []), 'slow': (-600, ['busy']), 'winner': (10, ['ready'])}[machine['name']]
        with patch.object(scheduler, 'choose_model', side_effect=choose), \
             patch.object(scheduler, 'probe_machine', side_effect=probe), \
             patch('model_registry.get_model', return_value=SimpleNamespace(required_clis=['cli'])), \
             patch.object(scheduler, 'score_machine', side_effect=score):
            machine, result, model = scheduler.choose_machine_and_model(job, group, machines)
        self.assertEqual(machine['name'], 'winner')
        self.assertEqual(model, 'fake')
        self.assertIn('#2', self.output.getvalue())
        self.assertIn('Reason: busy', self.output.getvalue())
        with patch.object(scheduler, 'probe_machine', return_value=self.probe), \
             patch('model_registry.get_model', return_value=None):
            self.assertEqual(scheduler.choose_machine_and_model({}, group, [self.machine])[0], self.machine)
        for machines in ([], [{'name': 'bad', 'models': []}]):
            with patch.object(scheduler, 'probe_machine', return_value=self.probe), self.assertRaisesRegex(RuntimeError, 'No eligible'):
                scheduler.choose_machine_and_model({}, group, machines)
        self.assertEqual(scheduler.format_ineligible_machines([]), '')
        self.assertIn('bad', scheduler.format_ineligible_machines([({'name': 'bad'}, 'offline')]))

    def test_a_helper_that_takes_no_jobs_is_never_given_a_whole_job(self):
        group = {'resource_profile': 'implementation'}
        helper = {**self.machine, 'name': 'air', 'execution_mode': 'ssh', 'takes_jobs': False}
        with patch.object(scheduler, 'probe_machine', return_value=self.probe) as probe, \
             patch('model_registry.get_model', return_value=None):
            machine, _, _ = scheduler.choose_machine_and_model({}, group, [helper, self.machine])
            self.assertEqual(machine['name'], self.machine['name'])
            self.assertEqual([c.args[0]['name'] for c in probe.call_args_list], [self.machine['name']])  # not even probed
            with self.assertRaisesRegex(RuntimeError, 'Helps with checks only'):
                scheduler.choose_machine_and_model({}, group, [helper])

    def test_scheduling_filters_scoped_jobs_and_rejects_invalid_groups(self):
        job = scheduler.normalize_job({'type': 'test-audit'})
        remote = {**self.machine, 'execution_mode': 'ssh'}
        with patch.object(scheduler, 'choose_machine_and_model', return_value=(self.machine, self.probe, 'fake')) as choose:
            scheduler.schedule_ready_group(job, [remote, self.machine])
        self.assertEqual(choose.call_args.args[2], [self.machine])
        with self.assertRaisesRegex(RuntimeError, 'local worker'):
            scheduler.schedule_ready_group(job, [remote])
        for groups, message in (([], 'No ready'), ([{'group_id': 'a', 'status': 'pending'}, {'group_id': 'b', 'status': 'pending'}], 'single-group')):
            with self.assertRaisesRegex(RuntimeError, message):
                scheduler.schedule_ready_group({'task_groups': groups}, [])
        job = scheduler.normalize_job({'assigned_machine': 'previous'})
        with patch.object(scheduler, 'choose_machine_and_model', return_value=(self.machine, self.probe, 'fake')) as choose:
            scheduler.schedule_ready_group(job, [self.machine])
        self.assertEqual(choose.call_args.kwargs['previously_assigned'], 'previous')

    def test_local_git_state_and_remote_sync_paths(self):
        with patch.object(scheduler.subprocess, 'check_output', side_effect=[' main\n', ' abc\n', ' M file\n']):
            self.assertEqual(scheduler.get_local_git_state(), {'branch': 'main', 'hash': 'abc', 'dirty': True})
        with patch.object(scheduler.subprocess, 'check_output', side_effect=OSError()):
            self.assertEqual(scheduler.get_local_git_state()['branch'], 'unknown')
        machine = {'name': 'remote', 'repo_path': '/repo', 'ssh_target': ['host', 'fallback']}
        state = {'branch': 'main', 'hash': 'abc', 'dirty': False}
        with patch.object(scheduler.subprocess, 'run') as run:
            self.assertTrue(scheduler.sync_code_to_remote(machine, state, {'git_branch': 'main', 'git_head_hash': 'abc'}))
            run.assert_not_called()
        with patch.object(scheduler, 'mirror_uncommitted') as mirror:
            self.assertTrue(scheduler.sync_code_to_remote(machine, {**state, 'dirty': True}, {'git_head_hash': 'old'}))
            mirror.assert_called_once_with('host', '/repo', 'old')
        with patch.object(scheduler, 'mirror_uncommitted', side_effect=OSError('rsync failed')), \
             patch.object(scheduler.subprocess, 'run', side_effect=[None, None]) as run:
            self.assertTrue(scheduler.sync_code_to_remote(machine, {**state, 'dirty': True}, {}))
            self.assertEqual(run.call_count, 2)
        with patch.object(scheduler, 'mirror_uncommitted', side_effect=RuntimeError('could not be set aside')), \
             patch.object(scheduler.subprocess, 'run') as run:
            self.assertFalse(scheduler.sync_code_to_remote(machine, {**state, 'dirty': True}, {}))
            run.assert_not_called()  # nothing else is tried on a computer whose work couldn't be kept
        with patch.object(scheduler.subprocess, 'run', side_effect=OSError('git failed')):
            self.assertFalse(scheduler.sync_code_to_remote({**machine, 'ssh_target': 'host'}, state, {}))

    def test_copying_uncommitted_work_never_destroys_the_other_computers_work(self):
        real = subprocess.run

        def over_ssh(command, *args, **kwargs):  # the "other computer" is a folder here
            if command[0] == 'ssh':
                command = ['bash', '-c', command[2]]
            elif command[0] == 'rsync':
                command = [part.replace('other:', '') for part in command]
            return real(command, *args, **kwargs)

        for ignored in (True, False):  # the project may or may not ignore .orchestrator
            with self.subTest(ignored=ignored), tempfile.TemporaryDirectory() as tmp:
                here, there = Path(tmp) / 'here', Path(tmp) / 'the other one'
                git = lambda repo, *a: real(['git', '-c', 'user.email=t@t', '-c', 'user.name=t', *a], cwd=repo, check=True,  # noqa: E731
                                            capture_output=True, text=True).stdout.strip()
                real(['git', 'init', '-q', '-b', 'main', str(here)], check=True)
                for name, text in (('app.py', 'one\n'), ('old.py', 'old\n'), ('.gitignore', 'secret.env\n' + ('.orchestrator/\n' if ignored else ''))):
                    (here / name).write_text(text)
                git(here, 'add', '.'); git(here, 'commit', '-qm', 'base')
                real(['git', 'clone', '-q', str(here), str(there)], check=True, capture_output=True)
                git(there, 'config', 'user.email', 't@t'); git(there, 'config', 'user.name', 't')
                (there / 'app.py').write_text('their unfinished edit\n')
                (there / 'their-notes.txt').write_text('only there\n')
                (there / 'secret.env').write_text('theirs\n')
                (there / '.orchestrator' / 'jobs').mkdir(parents=True)
                (there / '.orchestrator' / 'jobs' / 'job.json').write_text('{}')
                (here / 'app.py').write_text('my edit\n'); (here / 'new.py').write_text('new\n'); (here / 'old.py').unlink()
                (here / 'secret.env').write_text('mine\n')
                (here / '.orchestrator').mkdir(); (here / '.orchestrator' / 'project.json').write_text('{"a": 1}')
                with patch.object(scheduler, 'ROOT', here), patch.object(scheduler.subprocess, 'run', side_effect=over_ssh):
                    scheduler.mirror_uncommitted('other', str(there), git(there, 'rev-parse', 'HEAD'))
                self.assertEqual(((there / 'app.py').read_text(), (there / 'new.py').read_text()), ('my edit\n', 'new\n'))
                self.assertFalse((there / 'old.py').exists())  # deleted here, and still in git there
                self.assertEqual((there / 'secret.env').read_text(), 'theirs\n')  # ignored files aren't sent over theirs
                self.assertEqual((there / '.orchestrator' / 'jobs' / 'job.json').read_text(), '{}')
                self.assertEqual((there / '.orchestrator' / 'project.json').read_text(), '{"a": 1}')
                self.assertIn('orchestrator-kept-before-sync', git(there, 'stash', 'list'))
                self.assertEqual(git(there, 'show', 'stash@{0}:app.py'), 'their unfinished edit')
                self.assertEqual(git(there, 'show', 'stash@{0}^3:their-notes.txt'), 'only there')

    def test_remote_dispatch_and_failure_cleanup(self):
        machine = {'name': 'remote', 'repo_path': '/repo', 'ssh_target': ['host'], 'execution_mode': 'ssh'}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'job.json'
            path.write_text(json.dumps({'type': 'bug-fix'}))
            scheduler.dispatch_job(path, {}, {}, True)
            with patch('worker_run.execute_job') as execute:
                scheduler.dispatch_job(path, {'execution_mode': 'local'}, {}, False, True)
                execute.assert_called_once_with(path, resume=True)
            for valid, synced in ((False, True), (True, False)):
                with patch.object(scheduler, 'verify_remote_worker_package', return_value=valid), \
                     patch.object(scheduler, 'sync_code_to_remote', return_value=synced), \
                     patch.object(scheduler, 'get_local_git_state', return_value={}), self.assertRaises(SystemExit):
                    scheduler.dispatch_job(path, machine, {}, False)
            for resume, failure in ((True, False), (False, True)):
                with patch.object(scheduler, 'verify_remote_worker_package', return_value=True), \
                     patch.object(scheduler, 'sync_code_to_remote', return_value=True), \
                     patch.object(scheduler, 'get_local_git_state', return_value={}), \
                     patch.object(scheduler, 'run', return_value=SimpleNamespace(returncode=int(failure))) as run:
                    scheduler.dispatch_job(path, machine if resume else {**machine, 'ssh_target': 'host'}, {}, False, resume=resume)
                self.assertEqual(run.call_count, 4)
                self.assertEqual(' --resume' in run.call_args_list[2].args[0][-1], resume)
                self.assertEqual(run.call_args_list[-1].args[0][0], 'scp')
            path.write_text(json.dumps({'type': 'coverage'}))
            with self.assertRaisesRegex(RuntimeError, 'local worker'):
                scheduler.dispatch_job(path, machine, {}, False)
        self.assertEqual(scheduler.remote_runtime_dir({'orchestrator_runtime_dir': 'custom'}), 'custom')
        for code in (0, 1):
            with patch.object(scheduler, 'run', return_value=SimpleNamespace(returncode=code)):
                self.assertEqual(scheduler.verify_remote_worker_package(machine, 'host'), code == 0)

    def test_main_persists_only_real_dispatches(self):
        job = scheduler.normalize_job({'job_id': 'job-1'})
        assignment = {'machine': 'local', 'model': 'fake'}
        for dry in (False, True):
            with patch.object(sys, 'argv', ['schedule', 'job.json'] + (['--dry-run', '--resume'] if dry else [])), \
                 patch.object(scheduler, 'load_job', return_value=job), \
                 patch.object(scheduler, 'load_machines', return_value=[self.machine]), \
                 patch.object(scheduler, 'schedule_ready_group', return_value=(job['task_groups'][0], self.machine, {}, 'fake', assignment)), \
                 patch.object(scheduler, 'write_json') as write, patch.object(scheduler, 'dispatch_job') as dispatch:
                scheduler.main()
            self.assertEqual(write.call_count, int(not dry))
            self.assertEqual(dispatch.call_args.kwargs['dry_run'], dry)

    def test_a_machine_that_ran_out_of_disk_for_this_job_is_passed_over(self):
        group = {'resource_profile': 'implementation'}
        full, roomy = {**self.machine, 'name': 'full'}, {**self.machine, 'name': 'roomy'}
        job = {'machine_issues': [{'machine': 'full', 'reason': 'ran out of disk space'}]}
        with patch.object(scheduler, 'probe_machine', return_value=self.probe), \
             patch('model_registry.get_model', return_value=None):
            # even with the stickiness bonus for the machine it was on
            machine, _probe, _model = scheduler.choose_machine_and_model(job, group, [full, roomy], previously_assigned='full')
            self.assertEqual(machine['name'], 'roomy')
            with self.assertRaisesRegex(RuntimeError, 'Ran out of disk space earlier on this job'):
                scheduler.choose_machine_and_model(job, group, [full])

    def test_a_job_that_runs_out_of_disk_is_sent_to_the_next_machine_and_never_back(self):
        job = scheduler.normalize_job({'job_id': 'job-1'})
        first, second = {**self.machine, 'name': 'first'}, {**self.machine, 'name': 'second'}
        on_disk = {'value': dict(job)}
        def load(path):
            return json.loads(json.dumps(on_disk['value']))
        def write(path, data):
            on_disk['value'] = json.loads(json.dumps(data))
        def schedule(j, machines):
            names = {i['machine'] for i in j.get('machine_issues') or []}
            chosen = next((m for m in (first, second) if m['name'] not in names), None)
            if chosen is None:
                raise RuntimeError('No eligible machines available for scheduling.')
            return j['task_groups'][0], chosen, {}, 'fake', {'machine': chosen['name'], 'model': 'fake'}
        sent = []
        def dispatch(path, machine, probe, dry_run, resume):
            sent.append((machine['name'], resume))
            if machine['name'] == 'first':
                on_disk['value'].update(status='human-needed', last_error='No space left on device: first ran out of disk space while building')
            else:
                on_disk['value'].update(status='review-needed')
        with patch.object(sys, 'argv', ['schedule', 'job.json', '--resume']), \
             patch.object(scheduler, 'load_job', side_effect=load), patch.object(scheduler, 'write_json', side_effect=write), \
             patch.object(scheduler, 'load_machines', return_value=[first, second]), \
             patch.object(scheduler, 'schedule_ready_group', side_effect=schedule), patch.object(scheduler, 'dispatch_job', side_effect=dispatch):
            scheduler.main()
        self.assertEqual(sent, [('first', True), ('second', True)])
        self.assertEqual([i['machine'] for i in on_disk['value']['machine_issues']], ['first'])
        self.assertIn('Trying another machine', self.output.getvalue())

    def test_when_every_machine_is_full_the_job_says_so_and_the_error_is_raised(self):
        job = scheduler.normalize_job({'job_id': 'job-1'})
        on_disk = {'value': dict(job)}
        def dispatch(path, machine, probe, dry_run, resume):
            on_disk['value'].update(status='human-needed', last_error='No space left on device: local ran out of disk space')
        def schedule(j, machines):
            if j.get('machine_issues'):
                raise RuntimeError('No eligible machines available for scheduling.')
            return j['task_groups'][0], self.machine, {}, 'fake', {'machine': 'local', 'model': 'fake'}
        with patch.object(sys, 'argv', ['schedule', 'job.json']), \
             patch.object(scheduler, 'load_job', side_effect=lambda p: json.loads(json.dumps(on_disk['value']))), \
             patch.object(scheduler, 'write_json', side_effect=lambda p, d: on_disk.update(value=json.loads(json.dumps(d)))), \
             patch.object(scheduler, 'load_machines', return_value=[self.machine]), \
             patch.object(scheduler, 'schedule_ready_group', side_effect=schedule), patch.object(scheduler, 'dispatch_job', side_effect=dispatch):
            with self.assertRaisesRegex(RuntimeError, 'No eligible machines'):
                scheduler.main()
        self.assertIn('Machines that ran out of disk space: local', on_disk['value']['last_error'])

    def test_a_failure_that_is_not_about_disk_space_is_not_retried_elsewhere(self):
        job = scheduler.normalize_job({'job_id': 'job-1'})
        on_disk = {'value': {**job, 'status': 'human-needed', 'last_error': 'Tests failed'}}
        with patch.object(sys, 'argv', ['schedule', 'job.json']), \
             patch.object(scheduler, 'load_job', side_effect=lambda p: dict(on_disk['value'])), patch.object(scheduler, 'write_json'), \
             patch.object(scheduler, 'load_machines', return_value=[self.machine]), \
             patch.object(scheduler, 'schedule_ready_group', return_value=(job['task_groups'][0], self.machine, {}, 'fake', {'machine': 'local', 'model': 'fake'})), \
             patch.object(scheduler, 'dispatch_job', side_effect=RuntimeError('boom')) as dispatch:
            with self.assertRaisesRegex(RuntimeError, 'boom'):
                scheduler.main()
        self.assertEqual(dispatch.call_count, 1)

    def test_module_entrypoint_schedules_a_dry_run(self):
        import common
        def read(path):
            if path.name == 'machines.json':
                return {'machines': [self.machine]}
            return {'job_id': 'job-1', 'builder': 'fake'}
        with patch.object(sys, 'argv', ['schedule_job', 'job.json', '--dry-run']), \
             patch.object(common, 'read_json', side_effect=read), \
             patch('probe_machine.probe_machine', return_value=self.probe):
            runpy.run_module('schedule_job', run_name='__main__')
        self.assertIn('Would schedule job-1', self.output.getvalue())
