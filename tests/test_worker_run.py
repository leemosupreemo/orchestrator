from __future__ import annotations

import contextlib
import io
import json
import os
import time
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'orchestrator/scripts'))
import worker_run as worker

_ADMISSION_HOME = tempfile.TemporaryDirectory()  # leases taken by the code under test stay out of the real ~/.orchestrator
_ADMISSION_PATCH = patch("orchestrator.admission.home", return_value=Path(_ADMISSION_HOME.name))


def setUpModule():
    _ADMISSION_PATCH.start()


def tearDownModule():
    _ADMISSION_PATCH.stop()
    _ADMISSION_HOME.cleanup()
from run_builder import BuilderClarificationNeeded


class WorkerRunTests(unittest.TestCase):
    def setUp(self):
        self.output = io.StringIO()
        self.enterContext(contextlib.redirect_stdout(self.output))

    @contextlib.contextmanager
    def pipeline(self, extra=None, results=None, states=None, interactive=False, config=None):
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            root = Path(tmp)
            path = root / 'jobs/job.json'
            path.parent.mkdir()
            job = {'job_id': 'job-1', 'title': 'Fix demo', 'type': 'bug-fix', 'builder': 'fake', 'reviewer': 'fake',
                   'plan': {'summary': 'Plan', 'likely_files': []}, **(extra or {})}
            worker.write_json(path, job)
            settings = SimpleNamespace(code_host_mode='git', uses_github=False, firebase_distribution=False,
                                       delivery_method=None, test_command='all tests', base_branch='main', git_remote=None)
            for key, value in (config or {}).items():
                setattr(settings, key, value)
            stack.enter_context(patch.multiple(worker, ROOT=root, OUTPUT_DIR=root / 'output', LOGS_DIR=root / 'logs', PROJECT_CONFIG=settings))
            # This fixture has no Git history. Real gate execution is covered by the offline worker jobs.
            stack.enter_context(patch.object(worker.quality_gate.Repo, 'resolve', return_value=None))
            mocks = {}
            for name, kwargs in {
                'StatusBar': {}, 'print_phase': {}, 'prepare_git_branch': {'return_value': ('work', 'main')},
                'update_issue_status': {}, 'gh_comment': {}, 'run_shell': {}, 'send_notifications': {},
                'open_or_update_pr': {'return_value': (12, 'https://example.com/pr/12')},
                'push_branch_for_review': {'return_value': 'https://example.com/merge'},
                'update_product_requirements': {}, 'print_status_report': {}, 'print_clarification_report': {},
                'interactive': {'return_value': interactive},
                'get_repo_state': {'side_effect': states or [{'modified': [], 'untracked': []}, {'modified': ['app.py'], 'untracked': []}] * 10},  # the builder changed a file
                'run_builder': {'side_effect': results or [(True, True, Path('summary'), {'summary': 'Done', 'hypothesis': 'Cause'})]},
                'run_build_and_tests': {'return_value': (True, True)},  # the project's own tests, run to confirm a task
            }.items():
                mocks[name] = stack.enter_context(patch.object(worker, name, **kwargs))
            mocks['analytics'] = stack.enter_context(patch('orchestrator.analytics.track_job_run'))
            mocks['event'] = stack.enter_context(patch('orchestrator.integrations_sync.notify_job_event'))
            mocks['debug'] = stack.enter_context(patch('debug_job.run_debug_iteration'))
            stack.enter_context(patch('orchestrator.run_check.runs_from', return_value=False))
            stack.enter_context(patch('orchestrator.rabbit_hole.job_changes', return_value=None))  # no repository here
            yield path, mocks

    def test_success_tracks_only_new_changes_and_uses_plain_git_review(self):
        states = [{'modified': ['user.py'], 'untracked': ['user.txt']},
                  {'modified': ['user.py', 'app.py'], 'untracked': ['user.txt', 'new.py']}]
        with self.pipeline(states=states) as (path, calls):
            worker.execute_job(path)
            job = worker.read_json(path)
            self.assertEqual(job['status'], 'review-needed')
            self.assertEqual(job['ai_modified_files'], ['app.py'])
            self.assertEqual(job['ai_untracked_files'], ['new.py'])
            self.assertEqual(job['builder_summary'], 'Done')
            self.assertEqual(job['builder_hypothesis'], 'Cause')
            self.assertEqual(job['merge_request_url'], 'https://example.com/merge')
            shell = [c.args[0] for c in calls['run_shell'].call_args_list]
            self.assertTrue(any('fix: Fix demo' in command for command in shell))
            self.assertTrue(any('--branch work --base main' in command for command in shell))
            self.assertEqual(calls['analytics'].call_args.kwargs['status'], 'succeeded')

    def test_interactive_clarification_answers_and_resumes(self):
        with self.pipeline(results=[BuilderClarificationNeeded('Which color?'), (True, True, Path('summary'), {})], interactive=True) as (path, calls):
            with patch('builtins.input', side_effect=['blue', '']):
                worker.execute_job(path)
            self.assertEqual(worker.read_json(path)['status'], 'review-needed')
            self.assertEqual(calls['run_builder'].call_count, 2)
            self.assertFalse(calls['run_builder'].call_args.kwargs['resume'])

    def test_an_earlier_attempts_uncommitted_work_is_committed_with_the_fix(self):
        states = [{'modified': ['earlier.py', 'user.py'], 'untracked': []},
                  {'modified': ['earlier.py', 'user.py', 'app.py'], 'untracked': []}]
        with self.pipeline({'ai_modified_files': ['earlier.py']}, states=states) as (path, calls):
            worker.execute_job(path)
            staged = [c.args[0] for c in calls['run_shell'].call_args_list if c.args[0].startswith('git add')]
            self.assertEqual(sorted(staged), ['git add -- app.py', 'git add -- earlier.py'])  # never user.py: not the job's

    def test_a_task_commit_clears_a_lock_a_killed_git_command_left(self):
        import subprocess as sp
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            git = lambda *a: sp.run(['git', '-c', 'user.email=t@t', '-c', 'user.name=t', *a], cwd=root, check=True, capture_output=True, text=True)  # noqa: E731
            git('init', '-q'); (root / 'a.txt').write_text('a'); git('add', '.'); git('commit', '-qm', 'base')
            (root / 'a.txt').write_text('changed')
            lock = root / '.git' / 'index.lock'
            lock.write_text('')
            os.utime(lock, (time.time() - 3600, time.time() - 3600))  # an hour old, and nothing holds it
            job = {}
            with patch.object(worker, 'ROOT', root), patch.dict(os.environ, {'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@t',
                                                                            'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@t'}):
                worker.checkpoint_task(job, 0, 1, 'Task', ['a.txt'])
            self.assertFalse(lock.exists())
            self.assertIn('0', job['task_commits'])

    def test_the_web_apps_git_status_checks_never_leave_a_lock(self):
        from orchestrator.web import server as ui
        with patch.object(ui.subprocess, 'run') as run:
            ui.git(Path('/tmp'), 'status', '--porcelain', timeout=0.3)
        self.assertEqual(run.call_args.kwargs['env']['GIT_OPTIONAL_LOCKS'], '0')  # a killed status can't strand index.lock

    def test_tasks_for_another_computer_come_last_and_stop_the_run_keeping_the_rest(self):
        task = lambda n, **k: {'title': f'T{n}', 'description': 'd', 'acceptance_criteria': [], 'likely_files': [f'{n}.py'], **k}
        away = {'type': 'local_folder', 'name': 'Game', 'locations': [{'computer': 'Another Mac', 'path': '/Games/DAoC'}]}
        job = {'type': 'feature-plan', 'approved': True, 'plan': {'tasks': [task(1, references=['Game']), task(2)]}, 'reference_artifacts': [away]}
        with self.pipeline(job) as (path, calls), patch.object(worker, 'placement_mode_for', return_value='off'), \
                patch.object(worker, 'task_validation', return_value=('passed', '')), patch.object(worker, 'needs_project_tests', return_value=False), \
                patch.object(worker, 'checkpoint_task'), patch.object(worker, 'supervise_code_health', return_value=False), \
                patch.object(worker, 'check_task_growth', return_value=None), \
                patch('orchestrator.rabbit_hole.check_workspace_scope_runaway', return_value={}):
            worker.execute_job(path)
            saved = worker.read_json(path)
            self.assertEqual(calls['run_builder'].call_count, 1)  # never the one whose folder isn't here
        self.assertEqual((saved['completed_task_indices'], saved['status']), ([1], 'human-needed'))
        self.assertIn('which is on Another Mac', saved['last_error'])

    def test_a_task_waiting_for_something_missing_is_left_and_the_job_is_not_called_finished(self):
        def task(n, **more):
            return {'title': f'Task {n}', 'description': 'd', 'acceptance_criteria': ['x'], 'likely_files': ['one.py'], 'complexity': 'small', **more}
        job = {'type': 'feature-plan', 'approved': True, 'required_resources': [{'id': 'N-1', 'name': 'Game folder', 'kind': 'folder'}],
               'plan': {'tasks': [task(1), task(2, resources=['N-1'])]}}
        with self.pipeline(job) as (path, calls), patch.object(worker, 'task_validation', return_value=('passed', '')), patch.object(worker, 'placement_mode_for', return_value='off'), \
                patch.object(worker, 'needs_project_tests', return_value=False), patch.object(worker, 'checkpoint_task'), \
                patch.object(worker, 'supervise_code_health', return_value=False), patch.object(worker, 'check_task_growth', return_value=None), \
                patch('orchestrator.rabbit_hole.check_workspace_scope_runaway', return_value={}):
            worker.execute_job(path)
            saved = worker.read_json(path)
            self.assertEqual(calls['run_builder'].call_count, 1)  # the two small tasks share a file, and still aren't built together
            self.assertEqual((saved['status'], saved['completed_task_indices'], saved['stopped_for_resource']), ('human-needed', [0], True))
            self.assertIn('Task 2 can\'t be built yet. Still missing: Game folder', saved['last_error'])

    def test_what_a_builder_lacked_is_recorded_and_its_task_waits_for_it(self):
        task = {'title': 'Task', 'description': 'd', 'acceptance_criteria': ['x'], 'likely_files': ['one.py']}
        said = {'summary': 's', 'stopped_because': 'No spawn data', 'missing_resources': [{'name': 'NPC spawn data', 'why': 'Places NPCs', 'kind': 'file'}]}
        with self.pipeline({'type': 'feature-plan', 'approved': True, 'plan': {'tasks': [task]}}, results=[(True, True, Path('summary'), said)] * 9) as (path, _calls), \
                patch.object(worker, 'placement_mode_for', return_value='off'), \
                patch.object(worker, 'needs_project_tests', return_value=False), patch.object(worker, 'checkpoint_task'), \
                patch.object(worker, 'supervise_code_health', return_value=False), patch.object(worker, 'check_task_growth', return_value=None), \
                patch('orchestrator.rabbit_hole.check_workspace_scope_runaway', return_value={}):
            worker.execute_job(path)
            saved = worker.read_json(path)
            self.assertEqual([(n['name'], n['found_by']) for n in saved['required_resources']], [('NPC spawn data', 'build')])
            self.assertEqual(saved['plan']['tasks'][0]['resources'], [saved['required_resources'][0]['id']])

    def test_completed_feature_tasks_do_not_require_a_builder_result(self):
        task = {'title': 'Finished', 'description': 'done', 'acceptance_criteria': [], 'likely_files': []}
        with self.pipeline({'type': 'feature-plan', 'approved': True, 'plan': {'tasks': [task]}, 'completed_task_indices': [0]}) as (path, calls):
            worker.execute_job(path)
            self.assertEqual(worker.read_json(path)['status'], 'review-needed')
            calls['run_builder'].assert_not_called()

    def test_branch_modes_and_existing_new_branch_checkout(self):
        config = SimpleNamespace(base_branch='main', git_remote='https://example.com/repo')
        with patch.object(worker, 'PROJECT_CONFIG', config), patch.object(worker, 'run') as run, \
             patch.object(worker, 'current_git_branch', return_value='existing'), \
             patch.object(worker.subprocess, 'run', return_value=SimpleNamespace(returncode=0)) as proc:
            self.assertEqual(worker.prepare_git_branch({'title': 'Demo', 'job_id': 'id-a', 'branch_mode': 'manual'}, None), ('existing', 'main'))
            run.assert_not_called()
            self.assertEqual(worker.prepare_git_branch({'title': 'Demo', 'job_id': 'id-a', 'branch_mode': 'current'}, None), ('existing', 'main'))
            self.assertEqual(run.call_args.args[0], ['git', 'pull', '--ff-only', 'origin', 'existing'])
            self.assertEqual(worker.prepare_git_branch({'title': 'Demo', 'job_id': 'id-a'}, 12)[0], 'ai/issue-12-demo')
            self.assertEqual(proc.call_args.args[0], ['git', 'pull', 'origin', 'ai/issue-12-demo'])
        config.git_remote = None
        with patch.object(worker, 'PROJECT_CONFIG', config), patch.object(worker, 'run') as run, \
             patch.object(worker.subprocess, 'run', return_value=SimpleNamespace(returncode=1)):
            worker.prepare_git_branch({'title': 'Demo', 'job_id': 'id-a', 'branch': 'explicit'}, None)
            self.assertEqual(run.call_args.args[0], ['git', 'checkout', '-f', '-b', 'explicit'])
            worker.prepare_git_branch({'title': 'Demo', 'job_id': 'id-a', 'branch': 'explicit', 'branch_mode': 'current'}, None)
        with patch.object(worker.subprocess, 'check_output', return_value=b' branch\n'):
            self.assertEqual(worker.current_git_branch(), 'branch')
        self.assertEqual(worker.normalize_branch_mode('manual (no git actions)'), 'manual')
        self.assertEqual(worker.normalize_branch_mode('current-branch (git pull)'), 'current')
        for active in (True, False):
            with patch.object(worker.os, 'kill', side_effect=None if active else OSError()):
                self.assertEqual(worker.is_process_running(123), active)

    def test_reports_use_builder_file_summary(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(worker, 'OUTPUT_DIR', Path(tmp)):
            directory = Path(tmp) / 'job-1'
            directory.mkdir()
            (directory / 'builder_summary.md').write_text('{"summary": "File accomplishment"}')
            worker.print_status_report({'job_id': 'job-1'}, True, True)
        self.assertIn('File accomplishment', self.output.getvalue())

    def test_reports_cover_success_failure_and_clarification_details(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(worker, 'OUTPUT_DIR', Path(tmp)), \
             patch.object(worker.os, 'get_terminal_size', return_value=(100, 30)):
            job = {'job_id': 'job-1', 'type': 'feature-plan', 'builder_summary': 'Built the feature'}
            worker.print_status_report(job, True, True, 12, 'https://example.com/pr', 'SUCCESS today')
            worker.print_status_report({'job_id': 'job-1', 'debug_history': [{'action': 'Fixed issue'}]}, True, True, 12)
            worker.print_status_report({'job_id': 'job-1', 'merge_request_url': 'https://example.com/merge'}, True, True)
            worker.print_status_report({'job_id': 'job-1', 'plan': {'summary': 'Planned fix'}}, True, True)
            directory = Path(tmp) / 'job-1'
            directory.mkdir()
            (directory / 'builder_summary.md').write_text('not json')
            worker.print_status_report({'job_id': 'job-1'}, True, True)
            worker.print_status_report({'job_id': 'job-1'}, False, True, distributed_status='FAILED')
            worker.print_status_report({'job_id': 'job-1'}, True, False)
            worker.print_clarification_report({'job_id': 'job-1'}, 'Need a decision')
        with patch.object(worker.os, 'get_terminal_size', side_effect=OSError()):
            worker.print_clarification_report({'job_id': 'job-1', 'human_clarification_question': 'Which screen?'})
        for text in (None, 'SUCCESS details', 'FAILED details', 'Skipped task', 'Not Triggered', 'custom'):
            result = worker.format_distributed_status(text)
            self.assertIn(text or '', __import__('re').sub(r'\x1b\[[0-9;]*m', '', result))
        self.assertIn('Need a decision', self.output.getvalue())
        self.assertIn('Planned fix', self.output.getvalue())

    def test_followups_notifications_checkpoint_and_stale_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / 'job.json'
            for kind, logs, recent in (('feature-plan', 'invalid', 'log.txt'), ('bug-fix', ['log.txt'], 'log.txt'), ('bug-fix', [], None)):
                job = {'job_id': 'job-1', 'type': kind, 'last_manual_log_paths': logs}
                with patch.object(worker, 'find_latest_runtime_log', return_value=recent), patch('debug_job.run_debug_iteration') as debug:
                    worker.trigger_followup_iteration(path, job, 'Feedback')
                self.assertEqual(job['iteration'], 1)
                debug.assert_called_once_with(path)
            with patch.object(worker.subprocess, 'run') as process:
                worker.send_notifications({}, 'Title', 'Message')
                worker.send_notifications({'job_id': 'job-1'}, 'Title', 'Message', 'Summary')
                self.assertEqual(process.call_args.args[0][-1], 'Summary')
            with patch.object(worker.subprocess, 'run', side_effect=OSError()):
                worker.send_notifications({}, 'Title', 'Message')
            job = {}
            worker.checkpoint_task(job, 0, 1, 'Demo', [])
            self.assertEqual(job, {})
            with patch.object(worker.subprocess, 'run', return_value=SimpleNamespace(stdout='abc123\n')) as process:
                worker.checkpoint_task(job, 0, 1, 'Demo', ['app.py'])
                self.assertEqual(process.call_count, 3)
                self.assertEqual(job['task_commits'], {'0': 'abc123'})
            with patch.object(worker.subprocess, 'run', side_effect=OSError()):
                worker.checkpoint_task({}, 0, 1, 'Demo', ['app.py'])
            stale = root / 'job_task_1.json'
            stale.write_text('scratch')
            keep = root / 'other_task_1.json'
            keep.write_text('other')
            worker.remove_task_views(path)
            self.assertFalse(stale.exists())
            self.assertTrue(keep.exists())
            stale.mkdir()
            worker.remove_task_views(path)
            self.assertTrue(stale.is_dir())
        self.assertEqual(worker.unpack_builder_result((True, False, Path('summary')))[-1], {})

    def test_resume_existing_worker_and_scoped_routing(self):
        with self.pipeline({'worker_pid': os.getpid() + 1}) as (path, calls):
            with patch.object(worker, 'is_process_running', return_value=True), \
                 patch.object(worker.subprocess, 'run', side_effect=KeyboardInterrupt):
                worker.execute_job(path, resume=True)
            calls['run_builder'].assert_not_called()
        with self.pipeline({'type': 'design', 'worker_pid': os.getpid()}) as (path, calls):
            with patch('nonproduction_job.execute_nonproduction_job') as scoped:
                worker.execute_job(path, resume=True)
            scoped.assert_called_once_with(path)
            calls['run_builder'].assert_not_called()
        with self.pipeline({'worker_pid': os.getpid() + 1}) as (path, calls):
            with patch.object(worker, 'is_process_running', return_value=False):
                worker.execute_job(path, resume=True)
            self.assertEqual(calls['run_builder'].call_count, 1)

    def test_self_checkout_guard_stops_before_branch_changes(self):
        with self.pipeline() as (path, calls):
            with patch('orchestrator.run_check.runs_from', return_value=True), \
                 patch('orchestrator.run_check.switches_branches', return_value=True):
                worker.execute_job(path)
            self.assertEqual(worker.read_json(path)['status'], 'human-needed')
            calls['prepare_git_branch'].assert_not_called()

    def feature_job(self, **extra):
        return {'type': 'feature-plan', 'approved': True, 'plan': {'tasks': [
            {'title': 'Add screen', 'description': 'Screen', 'acceptance_criteria': ['Works'],
             'likely_files': ['app.py'], 'tests': ['test_screen']}],
            'test_cases': [{'task': 1}, {'task': 2}, {}, 'invalid']}, **extra}

    def test_feature_task_success_records_builder_sessions_and_commit(self):
        states = [{'modified': [], 'untracked': []}, {'modified': ['app.py'], 'untracked': ['test.py']},
                  {'modified': [], 'untracked': []}]
        with self.pipeline(self.feature_job(), states=states) as (path, calls):
            def builder(task_path, resume=False):
                task = worker.read_json(task_path)
                self.assertEqual(task['plan']['test_cases'], [{'task': 1}, {}])
                task['actual_builder_used'] = 'selected'
                task['llm_sessions'] = [{'id': 'session'}]
                worker.write_json(task_path, task)
                return True, True, Path('summary'), {'action': 'patch', 'test_command': 'all tests'}
            calls['run_builder'].side_effect = builder
            with patch.object(worker.subprocess, 'run', return_value=SimpleNamespace(stdout='abc123')):
                worker.execute_job(path)
            job = worker.read_json(path)
            self.assertEqual(job['completed_task_indices'], [0])
            self.assertEqual(job['actual_builder_used'], 'selected')
            self.assertEqual(job['llm_sessions'], [{'id': 'session'}])
            self.assertEqual(job['task_commits'], {'0': 'abc123'})
            self.assertFalse(list(path.parent.glob('*_task_*.json')))

    def two_task_job(self, **extra):
        task = lambda n: {'title': f'Task {n}', 'description': 'd', 'acceptance_criteria': ['ok'], 'likely_files': ['app.py'], 'tests': ['test_screen']}  # noqa: E731
        return {'type': 'feature-plan', 'approved': True, 'plan': {'tasks': [task(1), task(2)], 'test_cases': []}, **extra}

    GROWN = {'reasons': ['added 950 lines (about 400 is typical)'], 'added': 950, 'files': ['a.py', 'b.py', 'c.py', 'd.py']}
    EDITED = [{'modified': [], 'untracked': []}] + [{'modified': ['app.py'], 'untracked': []}] * 10
    PATCHED = (True, True, Path('summary'), {'action': 'patch'})

    def test_a_task_that_outgrew_its_plan_pauses_the_job_before_the_next_task(self):
        with self.pipeline(self.two_task_job(), results=[self.PATCHED] * 2, states=self.EDITED) as (path, calls), \
             patch.object(worker, 'checkpoint_task'), patch.object(worker, 'check_task_growth', return_value=self.GROWN), \
             patch.object(worker, 'architect_for', return_value=lambda question: None):
            worker.execute_job(path)
            job = worker.read_json(path)
            self.assertEqual(calls['run_builder'].call_count, 1)  # Task 2 was not started
            self.assertEqual((job['status'], job['completed_task_indices'], job['worker_pid']), ('human-needed', [0], None))
            self.assertEqual(job['task_growth']['task'], 0)
            self.assertEqual(job['task_growth']['text'], 'Task 1 added 950 lines (about 400 is typical).')
            self.assertFalse(job.get('last_error'))  # a pause to decide, not a failure
            calls['send_notifications'].assert_called_once()
            calls['debug'].assert_not_called()

    RUNAWAY = {'detected': True, 'kind': 'scope_runaway', 'reason': '7 files changed outside the approved plan',
               'unplanned_files': ['x.py'], 'trim_prompt': 'Trim the change back to its plan.'}

    def test_scope_runaway_at_a_task_boundary_changes_approach_before_the_next_task(self):
        with self.pipeline(self.two_task_job(), results=[self.PATCHED] * 2, states=self.EDITED) as (path, calls), \
             patch.object(worker, 'checkpoint_task'), patch.object(worker, 'check_task_growth', return_value=None), \
             patch('orchestrator.rabbit_hole.check_workspace_scope_runaway', return_value=self.RUNAWAY), \
             patch.object(worker, 'trigger_followup_iteration') as followup:
            worker.execute_job(path)
            job = worker.read_json(path)
            self.assertEqual(calls['run_builder'].call_count, 1)  # Task 2 was not started on top of the sprawl
            followup.assert_called_once()
            self.assertIn("Changing approach", followup.call_args.args[2])
            self.assertIn('Trim the change back to its plan.', followup.call_args.args[2])
            self.assertEqual(job['correction_budget']['stagnations'][0]['kind'], 'scope_runaway')

    def test_scope_runaway_after_the_one_change_of_approach_stops_incomplete(self):
        job = self.two_task_job(correction_budget={'strategy_pivot_used': True, 'total_attempts': 1, 'correction_attempts': 1})
        with self.pipeline(job, results=[self.PATCHED] * 2, states=self.EDITED) as (path, calls), \
             patch.object(worker, 'checkpoint_task'), patch.object(worker, 'check_task_growth', return_value=None), \
             patch('orchestrator.rabbit_hole.check_workspace_scope_runaway', return_value=self.RUNAWAY), \
             patch('orchestrator.experience_loop.record_failure_lesson'), \
             patch.object(worker, 'trigger_followup_iteration') as followup:
            worker.execute_job(path)
            job = worker.read_json(path)
            followup.assert_not_called()
            self.assertEqual((job['status'], job['verification_state']), ('human-needed', 'unverified'))
            self.assertIn('Nothing was marked complete', job['last_error'])
            self.assertEqual(calls['run_builder'].call_count, 1)

    EXHAUSTED = RuntimeError("No model could answer (tried: m1 (rabbit hole: repeated identical tool target 'a.py'; kept repeating: "
                             "read a.py), m2 (rabbit hole: loop)). Last error: m2 stopped in rabbit hole: repeated identical tool target 'a.py'")

    def test_every_model_stopping_in_a_rabbit_hole_changes_approach_once_then_stops(self):
        with self.pipeline(results=[self.EXHAUSTED]) as (path, calls), \
             patch.object(worker, 'trigger_followup_iteration') as followup:
            worker.execute_job(path)
            followup.assert_called_once()
            self.assertIn("Changing approach", followup.call_args.args[2])
            job = worker.read_json(path)
            self.assertEqual(job['correction_budget']['stagnations'][0]['reason'], "repeated identical tool target 'a.py'")
            self.assertEqual(job['rabbit_hole_kind'], 'stagnation')
        stopped = {'correction_budget': {'strategy_pivot_used': True, 'total_attempts': 1, 'correction_attempts': 1}}
        with self.pipeline(stopped, results=[self.EXHAUSTED]) as (path, calls), \
             patch('orchestrator.experience_loop.record_failure_lesson'), \
             patch.object(worker, 'trigger_followup_iteration') as followup:
            worker.execute_job(path)           # stops without raising: an expected outcome, not a crash
            job = worker.read_json(path)
            followup.assert_not_called()
            self.assertEqual((job['status'], job['verification_state']), ('human-needed', 'unverified'))
            self.assertIn('Nothing was marked complete', job['last_error'])
            self.assertNotIn('succeeded', [c.kwargs.get('status') for c in calls['analytics'].call_args_list])

    def test_provider_failures_are_not_treated_as_a_rabbit_hole(self):
        outage = RuntimeError("No model could answer (tried: m1 (repeated upstream API error)). Last error: m1 failed: repeated upstream API error (502, 5x)")
        with self.pipeline(results=[outage]) as (path, calls), patch.object(worker, 'trigger_followup_iteration') as followup:
            with self.assertRaises(RuntimeError):
                worker.execute_job(path)
            followup.assert_not_called()
            job = worker.read_json(path)
            self.assertEqual(job['status'], 'human-needed')
            self.assertNotIn('stagnations', job.get('correction_budget') or {})
            self.assertEqual(job['last_error'], str(outage))

    def test_single_job_with_unmet_criterion_pauses_after_bounded_retries(self):
        partial = (True, True, Path("summary"), {"action": "patch", "unmet_criteria": ["Handle reconnect"]})
        with self.pipeline(results=[partial] * 3, states=self.EDITED) as (path, calls), \
             patch.object(worker.task_growth, "check_stagnation", return_value=None):
            worker.execute_job(path)
            job = worker.read_json(path)
            self.assertEqual(job["status"], "human-needed")
            self.assertIn("Handle reconnect", job["last_error"])
            self.assertFalse(job["build_no_changes"])
            self.assertEqual(calls["run_builder"].call_count, 3)
            calls["push_branch_for_review"].assert_not_called()

    def test_partial_task_retries_before_next_task(self):
        partial = (True, True, Path("summary"), {"action": "patch", "unmet_criteria": ["Handle reconnect"]})
        with self.pipeline(self.two_task_job(), results=[partial, self.PATCHED, self.PATCHED], states=self.EDITED) as (path, calls), \
             patch.object(worker, 'checkpoint_task'), patch.object(worker, 'check_task_growth', return_value=None):
            worker.execute_job(path)
            job = worker.read_json(path)
            self.assertEqual(job["continuations"], 1)
            self.assertEqual(job["completed_task_indices"], [0, 1])
            self.assertEqual(calls["run_builder"].call_count, 3)

    def test_growth_within_approved_scope_continues_after_architect_check(self):
        def decide(question):
            self.assertIn("950 lines", question)
            return {"decide": True, "answer": "The larger diff implements the approved task."}
        with self.pipeline(self.two_task_job(), results=[self.PATCHED] * 2, states=self.EDITED) as (path, calls), \
             patch.object(worker, 'checkpoint_task'), patch.object(worker, 'check_task_growth', return_value=self.GROWN), \
             patch.object(worker, 'architect_for', return_value=decide):
            worker.execute_job(path)
            self.assertEqual(worker.read_json(path)['completed_task_indices'], [0, 1])

    def test_a_plan_of_several_tasks_is_checked_once_more_with_all_of_them_together(self):
        with self.pipeline(self.two_task_job(), results=[self.PATCHED] * 2, states=self.EDITED) as (path, calls), \
             patch.object(worker, 'checkpoint_task'), patch.object(worker, 'check_task_growth', return_value=None):
            def project_tests(job, summary_file):
                self.assertIsNone(job['test_command_override'])  # the project's own full tests, not a task's narrower ones
                self.assertEqual(summary_file.name, 'final_verification.md')
                return True, True
            calls['run_build_and_tests'].side_effect = project_tests
            worker.execute_job(path)
            job = worker.read_json(path)
            calls['run_build_and_tests'].assert_called_once()
            self.assertEqual(job['completed_task_indices'], [0, 1])
            self.assertEqual(job['final_verification']['result'], 'passed')
            calls['debug'].assert_not_called()

    def test_clean_multi_task_job_makes_no_architect_calls(self):
        with self.pipeline(self.two_task_job(), results=[self.PATCHED] * 2, states=self.EDITED) as (path, calls), \
             patch.object(worker, 'checkpoint_task'), patch.object(worker, 'check_task_growth', return_value=None), \
             patch.object(worker, 'run_quality_gate', return_value={'result': 'passed', 'blocking': [], 'findings': []}), \
             patch.object(worker, 'architect_for') as arch:
            worker.execute_job(path)
            job = worker.read_json(path)
            self.assertEqual(job['completed_task_indices'], [0, 1])
            arch.assert_not_called()

    def test_code_health_supervision_routes_simplify_and_caps_at_two(self):
        job = self.two_task_job(job_id='ch1', title='Code health test')
        finding1 = {'id': 'f1', 'status': 'new', 'severity': 'medium', 'dimension': 'complexity', 'kind': 'complex_function', 'files': ['app.py'], 'line': 10, 'title': 'complex fn'}
        finding2 = {'id': 'f2', 'status': 'new', 'severity': 'medium', 'dimension': 'duplication', 'kind': 'duplication', 'files': ['app.py'], 'line': 40, 'title': 'dup'}
        finding3 = {'id': 'f3', 'status': 'new', 'severity': 'medium', 'dimension': 'complexity', 'kind': 'complex_function', 'files': ['app.py'], 'line': 70, 'title': 'complex fn 2'}
        gate1 = {'result': 'blocked', 'base': 'b0', 'head': 'h1', 'blocking': ['f1'], 'findings': [finding1]}
        gate2 = {'result': 'blocked', 'base': 'b0', 'head': 'h2', 'blocking': ['f1'], 'findings': [finding1, finding2]}
        gate3 = {'result': 'blocked', 'base': 'b0', 'head': 'h3', 'blocking': ['f1', 'f3'], 'findings': [finding1, finding2, finding3]}
        alt = 'Extract the repeated state checks into a single helper table before Task 2.'
        with tempfile.TemporaryDirectory() as tmp:
            job_path = Path(tmp) / 'job.json'
            worker.write_json(job_path, job)
            with patch.object(worker, 'run_quality_gate', side_effect=[gate1, gate1, gate2, gate3]), \
                 patch.object(worker, '_ask_architect', return_value={'decision': 'simplify', 'why': 'grew complex', 'alternative': alt}) as ask:
                # 1st call: triggers architect, routes simplify guidance
                self.assertFalse(worker.supervise_code_health(job_path, job, 0, job['plan']['tasks'], 'main', None))
                self.assertEqual(ask.call_count, 1)
                self.assertEqual(job['clarification_history'][-1]['asker'], 'architect')
                self.assertIn(alt, job['clarification_history'][-1]['answer'])
                # 2nd call with same finding: no architect call
                self.assertFalse(worker.supervise_code_health(job_path, job, 0, job['plan']['tasks'], 'main', None))
                self.assertEqual(ask.call_count, 1)
                # 3rd call with new finding: 2nd architect call
                self.assertFalse(worker.supervise_code_health(job_path, job, 0, job['plan']['tasks'], 'main', None))
                self.assertEqual(ask.call_count, 2)
                # 4th call with 3rd new finding: capped at 2, no architect call
                self.assertFalse(worker.supervise_code_health(job_path, job, 0, job['plan']['tasks'], 'main', None))
                self.assertEqual(ask.call_count, 2)

    def test_tasks_that_pass_alone_but_not_together_go_to_the_fix_loop(self):
        with self.pipeline(self.two_task_job(), results=[self.PATCHED] * 2, states=self.EDITED) as (path, calls), \
             patch.object(worker, 'checkpoint_task'), patch.object(worker, 'check_task_growth', return_value=None):
            calls['run_build_and_tests'].return_value = (True, False)
            worker.execute_job(path)
            job = worker.read_json(path)
            self.assertEqual(job['completed_task_indices'], [0, 1])  # each task's own work stands
            self.assertEqual(job['final_verification']['result'], 'failed')
            calls['debug'].assert_called_once_with(path)
            self.assertIn('passed one by one but not together', self.output.getvalue())

    def test_code_already_verified_exactly_is_not_built_and_tested_again(self):
        with self.pipeline(self.two_task_job(), results=[self.PATCHED] * 2, states=self.EDITED) as (path, calls), \
             patch.object(worker, 'checkpoint_task'), patch.object(worker, 'check_task_growth', return_value=None), \
             patch.object(worker, 'already_verified', return_value=True) as verified:
            worker.execute_job(path)
            job = worker.read_json(path)
            self.assertEqual(verified.call_args.args[:2], ('job-1', worker.ROOT))
            self.assertEqual(verified.call_args.args[2]['job_id'], 'job-1')
            calls['run_build_and_tests'].assert_not_called()
            self.assertEqual(job['final_verification']['result'], 'reused')

    def test_saved_uncommitted_work_is_not_committed_when_current_checks_fail(self):
        saved = {'type': 'quick', 'status': 'human-needed', 'branch': 'work',
                 'passed_uncommitted': {'files': ['app.py']}, 'ai_modified_files': ['app.py']}
        with self.pipeline(saved, states=[{'modified': ['app.py'], 'untracked': []}] * 10) as (path, calls), \
             patch.object(worker, 'commit_pending_branch', return_value=('work', 'main')), \
             patch.object(worker, 'already_verified', return_value=False), \
             patch.object(worker, 'commit_job_files') as commit:
            calls['run_build_and_tests'].return_value = (True, False)
            worker.execute_job(path, resume=True)
            calls['run_builder'].assert_not_called()
            calls['run_build_and_tests'].assert_called_once()
            commit.assert_not_called()
            self.assertNotEqual(worker.read_json(path).get('status'), 'review-needed')

    def test_a_single_task_plan_needs_no_extra_check(self):
        with self.pipeline(self.feature_job(), results=[self.PATCHED], states=self.EDITED) as (path, calls), \
             patch.object(worker, 'checkpoint_task'):
            worker.execute_job(path)
            calls['run_build_and_tests'].assert_not_called()
            self.assertNotIn('final_verification', worker.read_json(path))

    def test_a_task_inside_its_plan_goes_straight_on_to_the_next(self):
        with self.pipeline(self.two_task_job(), results=[self.PATCHED] * 2, states=self.EDITED) as (path, calls), \
             patch.object(worker, 'checkpoint_task'), patch.object(worker, 'check_task_growth', return_value=None) as check:
            worker.execute_job(path)
            job = worker.read_json(path)
            self.assertEqual(calls['run_builder'].call_count, 2)
            self.assertEqual(job['completed_task_indices'], [0, 1])
            self.assertNotIn('task_growth', job)
            check.assert_called_once()  # not after the last task: review's scope check covers it

    def test_disjoint_tasks_execute_concurrently_in_parallel_wave(self):
        disjoint_job = {
            'type': 'feature-plan',
            'approved': True,
            'plan': {
                'tasks': [
                    {'title': 'Add iOS screen', 'description': 'iOS view', 'acceptance_criteria': ['ok'], 'likely_files': ['ios/Screen.swift'], 'tests': ['test_ios']},
                    {'title': 'Add CLI command', 'description': 'CLI tool', 'acceptance_criteria': ['ok'], 'likely_files': ['cli/tool.py'], 'tests': ['test_cli']},
                ],
                'test_cases': [],
            },
        }
        states = [
            {'modified': [], 'untracked': []},
            {'modified': ['ios/Screen.swift', 'cli/tool.py'], 'untracked': []},
            {'modified': ['ios/Screen.swift', 'cli/tool.py'], 'untracked': []},
        ]
        seen_summaries = []

        def fake_builder(task_path, resume=False):
            t_data = worker.read_json(task_path)
            seen_summaries.append(t_data['plan']['summary'])
            return True, True, Path('summary'), {'action': 'patch'}

        with self.pipeline(disjoint_job, states=states) as (path, calls), \
             patch.object(worker, 'checkpoint_task') as checkpoint:
            calls['run_builder'].side_effect = fake_builder
            worker.execute_job(path)
            job = worker.read_json(path)
            self.assertEqual(calls['run_builder'].call_count, 2)
            self.assertEqual(sorted(job['completed_task_indices']), [0, 1])
            self.assertEqual(job['run_breakdown']['mode'], 'parallel_runs')
            self.assertTrue(job['run_breakdown']['parallel'])
            self.assertEqual(checkpoint.call_count, 2)
            self.assertTrue(any('hands-off' in s for s in seen_summaries))
            self.assertIn('Parallel task wave', self.output.getvalue())

    def test_resuming_a_paused_job_is_the_person_saying_keep_going(self):
        paused = self.two_task_job(status='human-needed', completed_task_indices=[0], task_growth={'task': 0, 'text': 'Task 1 grew.'})
        with self.pipeline(paused, results=[self.PATCHED], states=self.EDITED) as (path, calls), \
             patch.object(worker, 'checkpoint_task'), patch.object(worker, 'check_task_growth') as check:
            worker.execute_job(path, resume=True)
            job = worker.read_json(path)
            self.assertEqual(calls['run_builder'].call_count, 1)  # only Task 2
            self.assertEqual(job['completed_task_indices'], [0, 1])
            self.assertNotIn('task_growth', job)
            check.assert_not_called()  # Task 1 is not measured again, and Task 2 is the last

    def test_growth_is_measured_from_the_commit_the_task_made(self):
        import subprocess as sp
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            git = lambda *a: sp.run(['git', *a], cwd=root, check=True, capture_output=True, text=True).stdout.strip()  # noqa: E731
            git('init', '-q'); git('config', 'user.email', 't@t'); git('config', 'user.name', 't')
            (root / 'README').write_text('x\n'); git('add', '.'); git('commit', '-qm', 'base')
            (root / 'app.py').write_text('x = 1\n' * 900)
            for n in range(5):
                (root / f'extra{n}.py').write_text('y = 1\n')
            git('add', '.'); git('commit', '-qm', 'task')
            job = {'task_commits': {'0': git('rev-parse', 'HEAD')}}
            task = {'title': 't', 'likely_files': ['app.py']}
            with patch.object(worker, 'ROOT', root):
                grown = worker.check_task_growth(job, 0, task)
                self.assertEqual(len(grown['reasons']), 2)  # 905 lines, and 5 files nobody planned
                self.assertIsNone(worker.check_task_growth(job, 1, task))  # no commit recorded: nothing to measure
                self.assertIsNone(worker.check_task_growth({'task_commits': {'0': 'deadbeef'}}, 0, task))  # not in this repository

    def test_a_task_is_done_when_the_projects_tests_pass_and_code_was_written(self):
        # The plan's file and test lists guide the builder; they no longer decide whether passing work counts.
        cases = [
            ({'action': 'patch'}, ['other.py'], True, 'passed'),
            ({'action': 'patch', 'test_command': 'unrelated'}, ['app.py'], True, 'passed'),
            ({'action': 'investigate'}, [], True, 'not implemented'),
            ({'action': 'patch'}, ['app.py'], False, 'failed'),
        ]
        for output, files, success, outcome in cases:
            with self.subTest(output=output, success=success), \
                 self.pipeline(self.feature_job(), results=[(success, success, Path('summary'), output)] * 3,  # it carries on twice first
                               states=[{'modified': [], 'untracked': []}, {'modified': files, 'untracked': []},
                                       {'modified': [], 'untracked': []}] + [{'modified': [], 'untracked': []}] * 6) as (path, calls), \
                 patch.object(worker, 'checkpoint_task'):
                worker.execute_job(path)
                job = worker.read_json(path)
                if outcome == 'passed':
                    self.assertEqual(job['completed_task_indices'], [0])
                    calls['debug'].assert_not_called()
                elif outcome == 'not implemented':  # nothing failed: say so and wait, rather than "fixing" passing code
                    self.assertEqual((job['completed_task_indices'], job['status']), ([], 'human-needed'))
                    self.assertIn(outcome, job['last_error'])
                    self.assertIn('asked to carry on 2 times', job['last_error'])  # persistent execution slice 2
                    self.assertEqual(job['unverified_task']['label'], 'Task 1')
                    calls['debug'].assert_not_called()
                    self.assertIn('Nothing failed, so no fix attempt is started', self.output.getvalue())
                else:
                    self.assertEqual(job['completed_task_indices'], [])
                    calls['debug'].assert_called_once_with(path)
                    self.assertNotIn('unverified_task', job)
                calls['run_build_and_tests'].assert_not_called()  # the AI's run had no narrower test command to make up for

    def test_when_the_ai_ran_fewer_tests_the_projects_own_tests_decide(self):
        for passing in (True, False):
            command = 'pytest test_other'
            output = {'action': 'patch', 'test_command': command, '_test_execution': {'command': command, 'full_suite': False}}

            def project_tests(job, summary_file, passing=passing):
                self.assertIsNone(job['test_command_override'])  # the project's command, not the AI's
                job['_test_execution'] = {'command': 'all tests', 'full_suite': True}
                return True, passing

            with self.subTest(passing=passing), \
                 self.pipeline(self.feature_job(), results=[(True, True, Path('summary'), output)], states=self.EDITED) as (path, calls), \
                 patch.object(worker, 'checkpoint_task'):
                calls['run_build_and_tests'].side_effect = project_tests
                worker.execute_job(path)
                job = worker.read_json(path)
                calls['run_build_and_tests'].assert_called_once()
                self.assertNotIn('unverified_task', job)
                if passing:
                    self.assertEqual(job['completed_task_indices'], [0])
                    calls['debug'].assert_not_called()
                else:  # a real failure: that is what a fix attempt is for
                    self.assertEqual((job['completed_task_indices'], job['status']), ([], 'debugging'))
                    calls['debug'].assert_called_once_with(path)

    def test_report_backed_task_can_defer_full_suite_only_until_integrated_check(self):
        task = {"title": "Update display label", "description": "Change visible text", "likely_files": ["view.py"]}
        case = {"id": "TC-1-01", "type": "functionality", "checks": ["ui"], "tests": ["ViewTests/test_label"]}
        task_job = {"plan": {"test_cases": [case]}}
        output = {"_test_execution": {"command": "pytest tests/test_view.py", "full_suite": False},
                  "_verified_case_ids": ["TC-1-01"]}
        with patch.object(worker, "PROJECT_CONFIG", SimpleNamespace(test_command="pytest")):
            self.assertFalse(worker.needs_project_tests(output, task_job, task, integrated_check=True))
            self.assertTrue(worker.needs_project_tests(output, task_job, task, integrated_check=False))
            self.assertTrue(worker.needs_project_tests({**output, "_verified_case_ids": []}, task_job, task, integrated_check=True))
            self.assertTrue(worker.needs_project_tests(output, task_job, {"title": "Change authentication permissions"}, integrated_check=True))
            self.assertTrue(worker.needs_project_tests(output, {"plan": {"test_cases": []}}, task, integrated_check=True))

    def test_a_fix_attempt_that_passes_the_projects_tests_is_recorded_as_passing(self):
        feature = {**self.feature_job(), 'status': 'debugging', 'iteration': 1, 'debug_history': [{'result': 'pending'}]}
        output = {'action': 'patch', '_test_execution': {'command': 'pytest test_other', 'full_suite': False}}
        with self.pipeline(feature, results=[(True, True, Path('summary'), output)], states=self.EDITED) as (path, calls), \
             patch.object(worker, 'checkpoint_task'), patch.dict(os.environ, {'AI_DEBUG_CHILD': '1'}):
            worker.execute_job(path)
            result = worker.read_json(path)['debug_history'][-1]['result']
            self.assertEqual((result['build_ok'], result['tests_ok']), (True, True))
            self.assertNotIn('tests still fail', self.output.getvalue())

    def test_task_validation_needs_only_passing_tests_and_written_code(self):
        ran = {'action': 'patch', '_test_execution': {'command': 'pytest', 'full_suite': True}}
        self.assertEqual(worker.task_validation(['app.py'], ran, True, True), ('passed', 'Project tests passed · Changed app.py'))
        self.assertEqual(worker.task_validation(['app.py'], ran, True, False)[0], 'failed')
        self.assertEqual(worker.task_validation([], {'action': 'investigate'}, True, True)[0], 'incomplete')

    def test_partial_patch_with_green_tests_still_needs_continuation(self):
        output = {"action": "patch", "unmet_criteria": ["Reconnect restores the lobby"]}
        self.assertEqual(worker.task_validation(["app.py"], output, True, True),
                         ("incomplete", "Reconnect restores the lobby"))

    def test_a_batch_of_small_tasks_passes_or_fails_as_one(self):
        feature = self.two_task_job()
        for task in feature['plan']['tasks']:
            task.update(complexity='small', tests=['test_only_this_one'])
        with self.pipeline(feature, results=[self.PATCHED], states=self.EDITED) as (path, calls), \
             patch.object(worker, 'checkpoint_task'):
            worker.execute_job(path)
            job = worker.read_json(path)
            self.assertEqual(calls['run_builder'].call_count, 1)
            self.assertEqual(job['completed_task_indices'], [0, 1])
            self.assertNotIn('unverified_task', job)

    def test_feature_builder_infers_changes_accepts_named_tests_and_handles_missing_metadata(self):
        for output in ({'test_command': 'pytest test_screen'}, {'action': 'add_logging'}, {}):
            with self.subTest(output=output), \
                 self.pipeline(self.feature_job(), results=[(True, True, Path('summary'), output)],
                               states=[{'modified': [], 'untracked': []}, {'modified': ['app.py'], 'untracked': []},
                                       {'modified': [], 'untracked': []}]) as (path, calls):
                if output:
                    def builder(task_path, resume=False):
                        task_path.unlink()
                        return True, True, Path('summary'), output
                    calls['run_builder'].side_effect = builder
                with patch.object(worker, 'checkpoint_task'):
                    worker.execute_job(path)
                self.assertEqual(worker.read_json(path)['completed_task_indices'], [0])

    def test_feature_clarification_and_automation_errors_pause_without_debugging(self):
        for failure, active, answer in ((RuntimeError('offline'), False, None),
                                       (BuilderClarificationNeeded('Which?'), False, None),
                                       (BuilderClarificationNeeded('Which?'), True, ''),
                                       (BuilderClarificationNeeded('Which?'), True, EOFError())):
            with self.subTest(failure=failure, active=active), \
                 self.pipeline(self.feature_job(), results=[failure], interactive=active) as (path, calls):
                with patch('builtins.input', side_effect=answer if isinstance(answer, Exception) else [answer]):
                    worker.execute_job(path)
                self.assertEqual(worker.read_json(path)['status'], 'human-needed')
                calls['debug'].assert_not_called()
        with self.pipeline(self.feature_job(), results=[BuilderClarificationNeeded('Which?'),
                           (True, True, Path('summary'), {'action': 'patch'})], interactive=True,
                           states=[{'modified': [], 'untracked': []}, {'modified': ['app.py'], 'untracked': []},
                                   {'modified': [], 'untracked': []}]) as (path, calls):
            with patch('builtins.input', side_effect=['blue', '']), patch.object(worker, 'checkpoint_task'):
                worker.execute_job(path)
            self.assertEqual(worker.read_json(path)['completed_task_indices'], [0])
            self.assertEqual(calls['run_builder'].call_count, 2)

    def test_single_builder_clarification_pause_headless_yolo_and_input_errors(self):
        for active, extra, answer in ((False, {}, None), (True, {'headless': True}, None),
                                     (True, {'is_yolo': True, 'clarification_history': [{'auto': True}] * 3}, None), (True, {}, ''), (True, {}, KeyboardInterrupt())):
            with self.subTest(extra=extra, active=active), \
                 self.pipeline(extra, results=[BuilderClarificationNeeded('Which?')], interactive=active) as (path, calls):
                with patch('builtins.input', side_effect=answer if isinstance(answer, BaseException) else [answer]):
                    worker.execute_job(path)
                self.assertEqual(worker.read_json(path)['status'], 'human-needed')
                calls['debug'].assert_not_called()

    def test_yolo_answers_the_builders_question_and_carries_on(self):
        with self.pipeline({'is_yolo': True}, results=[BuilderClarificationNeeded('Which?'),
                           (True, True, Path('summary'), {})]) as (path, calls):
            worker.execute_job(path)
            self.assertEqual(calls['run_builder'].call_count, 2)
            answered = worker.read_json(path)['clarification_history'][-1]
            self.assertEqual((answered['question'], answered['auto'], answered['asker']), ('Which?', True, 'builder'))

    def test_validation_failure_debug_child_and_history_updates(self):
        for child, history in ((True, []), (False, [{'result': 'pending'}]), (False, [{'result': 'done'}])):
            with self.subTest(child=child, history=history), \
                 self.pipeline({'debug_history': history}, results=[(False, True, Path('summary'))]) as (path, calls):
                with patch.dict(os.environ, {'AI_DEBUG_CHILD': '1' if child else '0'}):
                    worker.execute_job(path)
                job = worker.read_json(path)
                self.assertEqual(job['status'], 'debugging')
                self.assertEqual(job['max_iterations'], 8)
                self.assertEqual(calls['debug'].call_count, int(not child))
                if history and history[-1]['result'] == 'pending':
                    self.assertFalse(job['debug_history'][-1]['result']['build_ok'])

    def test_review_export_keeps_pr_failure_without_command_arguments(self):
        import review_ready
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "job.json"
            path.write_text('{"job_id":"abc"}')
            brief = Path(tmp) / "brief.md"
            brief.write_text("Review")
            failure = subprocess.CalledProcessError(1, ["gh", "pr", "private-body"], stderr="Access denied token=secretValue123")
            with patch.object(sys, "argv", ["review_ready.py", "3", "--brief-file", str(brief), "--job-file", str(path)]), \
                    patch.object(review_ready, "gh_text", side_effect=failure), contextlib.redirect_stderr(io.StringIO()) as log, \
                    self.assertRaises(SystemExit) as stopped:
                review_ready.main()
            self.assertEqual(stopped.exception.code, 1)
            saved = json.loads(path.read_text())
            self.assertEqual(saved["job_id"], "abc")
            self.assertIn("Loading PR #3", saved["review_error"])
            self.assertIn("Access denied", saved["review_error"])
            self.assertIn(saved["review_error"], log.getvalue())
            self.assertNotRegex(log.getvalue(), "private-body|secretValue123")

    def test_a_review_without_an_ai_waits_for_one_and_says_so(self):
        why = "No model could answer (tried: pool). Last error: x is deactivated Not asked: OpenCode is out of usage (8 models); its limit resets at 11:59 PM."
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "job.json"
            path.write_text(json.dumps({"review_error": why}))
            failed = subprocess.CalledProcessError(1, "python3 review_ready.py")
            with patch.object(worker, "run_shell", side_effect=failed), self.assertRaises(RuntimeError) as said:
                worker.run_review({"reviewer": "pool"}, path, "3", Path("brief.md"))
            self.assertEqual(str(said.exception), f"The review couldn't run. {why}")
            path.write_text("{}")
            with patch.object(worker, "run_shell", side_effect=failed), self.assertRaises(subprocess.CalledProcessError):
                worker.run_review({"reviewer": "pool"}, path, "3", Path("brief.md"))
        waiting = worker.waiting_for_ai(said.exception)
        self.assertEqual((waiting or {}).get("title"), "AI usage limit reached")
        self.assertIsNone(worker.waiting_for_ai(RuntimeError("KeyError: 'plan'")))
        with patch.object(sys, "argv", ["worker_run.py", "job.json"]):
            with patch.object(worker, "run_local", side_effect=RuntimeError(why)), self.assertRaises(SystemExit) as ended:
                worker.main()
            self.assertEqual(ended.exception.code, 1, "still a run that didn't finish, without a traceback")
            with patch.object(worker, "run_local", side_effect=KeyError("plan")), self.assertRaises(KeyError):
                worker.main()

    def test_success_github_delivery_and_best_effort_linked_apps(self):
        for delivery, error in ((0, None), (2, None), (None, OSError('delivery failed'))):
            with self.subTest(delivery=delivery), \
                 self.pipeline({'issue_number': 7, 'plan': {'likely_files': ['App.swift']}},
                               config={'uses_github': True, 'firebase_distribution': True, 'delivery_method': 'enterprise'}) as (path, calls):
                with patch.object(worker.subprocess, 'run', side_effect=error, return_value=SimpleNamespace(returncode=delivery)), \
                     patch('orchestrator.integrations_sync.notify_job_event', side_effect=RuntimeError('offline')):
                    worker.execute_job(path)
                job = worker.read_json(path)
                self.assertEqual(job['pr_number'], 12)
                self.assertEqual(job['status'], 'review-needed')
                distribution = calls['print_status_report'].call_args.kwargs['distributed_status']
                self.assertIn('SUCCESS' if delivery == 0 else 'FAILED', distribution)
        with self.pipeline(config={'firebase_distribution': True}) as (path, calls):
            worker.execute_job(path)
            self.assertIn('Non-iOS', calls['print_status_report'].call_args.kwargs['distributed_status'])

    def test_debug_success_preserves_debugging_and_records_iteration(self):
        for history in ([], [{'result': 'pending'}]):
            with self.subTest(history=history), self.pipeline({'status': 'debugging', 'iteration': 2, 'debug_history': history},
                                                           config={'uses_github': True}) as (path, calls):
                worker.execute_job(path)
                job = worker.read_json(path)
                self.assertEqual(job['status'], 'debugging')
                self.assertEqual(job['debug_phase'], 'propose')
                if history:
                    self.assertTrue(job['debug_history'][-1]['result']['build_ok'])
                self.assertTrue(any('debug(iter 2)' in c.args[0] for c in calls['run_shell'].call_args_list))

    def test_followup_prompts_features_bugs_and_interrupted_input(self):
        for kind, answer in (('feature', 'Needs button'), ('bug-fix', 'Still broken'), ('bug-fix', EOFError())):
            with self.subTest(kind=kind), self.pipeline({'type': kind}, interactive=True) as (path, calls):
                with patch('builtins.input', side_effect=answer if isinstance(answer, BaseException) else [answer]), \
                     patch.object(worker, 'trigger_followup_iteration') as follow:
                    worker.execute_job(path)
                self.assertEqual(follow.call_count, int(not isinstance(answer, BaseException)))
        with self.pipeline({'is_yolo': True}) as (path, calls):
            worker.execute_job(path)
            self.assertIn('All tasks completed', self.output.getvalue())

    def test_critical_failure_persists_human_needed_even_when_reporting_fails(self):
        for reporting_failure in (False, True):
            with self.subTest(reporting_failure=reporting_failure), self.pipeline(results=[RuntimeError('offline')]) as (path, calls):
                if reporting_failure:
                    calls['update_issue_status'].side_effect = [None, RuntimeError('report failed')]
                    calls['analytics'].side_effect = RuntimeError('analytics failed')
                with self.assertRaisesRegex(RuntimeError, 'offline'):
                    worker.execute_job(path)
                job = worker.read_json(path)
                self.assertEqual(job['status'], 'human-needed')
                self.assertEqual(job['last_error'], 'offline')
                self.assertIsNone(job['worker_pid'])
                self.assertEqual(calls['send_notifications'].call_args.args[1], 'Job Complete: FAILED')

    def test_task_automation_error_marks_both_parent_and_task_job_human_needed(self):
        plan = {'tasks': [{'title': 'Task 1', 'description': 'Do it', 'likely_files': ['App.swift'], 'acceptance_criteria': ['Done']}]}
        with self.pipeline({'type': 'feature-plan', 'approved': True, 'plan': plan}, results=[RuntimeError('No model could answer')]) as (path, _calls):
            worker.execute_job(path)
            job = worker.read_json(path)
            task_job = worker.read_json(path.parent / f'{path.stem}_task_1.json')
            self.assertEqual(job['status'], 'human-needed')
            self.assertEqual(task_job['status'], 'human-needed')
            self.assertIn('No model could answer', task_job['last_error'])

    def test_review_gate_triggers_autofix_once_then_pauses_human_needed(self):
        outcome = {
            'verdict': 'request_changes',
            'needs_changes': True,
            'has_blockers': True,
            'unmet_criteria': ['- Missing X: **Not met**'],
            'feedback': 'Review blockers:\n- Missing X',
        }
        with self.pipeline({'review_outcome': outcome}) as (path, calls):
            with patch.object(worker, 'trigger_followup_iteration') as follow:
                worker.execute_job(path)
            follow.assert_called_once()
            self.assertIn('Missing X', follow.call_args.args[2])
            self.assertEqual(worker.read_json(path)['review_fix_attempts'], 1)
            self.assertEqual(calls['send_notifications'].call_count, 0)

        with self.pipeline({'review_outcome': outcome, 'review_fix_attempts': 1}) as (path, calls):
            with patch.object(worker, 'trigger_followup_iteration') as follow:
                worker.execute_job(path)
            follow.assert_not_called()
            job = worker.read_json(path)
            self.assertEqual(job['status'], 'human-needed')
            self.assertEqual(job.get('completion_summary'), 'Unable to complete — material unresolved blockers.')
            self.assertEqual(calls['send_notifications'].call_args.args[1], 'Job Paused: Review Requested Changes')

    def test_review_gate_unsupported_blocker_retries_verification_then_marks_incomplete(self):
        unsupported = {
            'verdict': 'request_changes',
            'needs_changes': True,
            'has_blockers': False,
            'missing_evidence': True,
            'unsupported_blockers': ['Ghost issue in nonexistent.py:9'],
            'completion_status': 'verification_incomplete',
            'feedback': 'Review listed blockers without concrete supporting evidence; re-verify without changing code.',
        }
        with self.pipeline({'review_outcome': unsupported}) as (path, calls):
            with patch.object(worker, 'trigger_followup_iteration') as follow:
                worker.execute_job(path)
            follow.assert_not_called()
            review_calls = [c for c in calls['run_shell'].call_args_list if 'review_ready.py' in str(c.args[0])]
            self.assertEqual(len(review_calls), 2)
            job = worker.read_json(path)
            self.assertEqual(job['status'], 'human-needed')
            self.assertEqual(job.get('verification_state'), 'unverified')
            self.assertEqual(job.get('review_retry_attempts'), 1)
            self.assertEqual(job.get('completion_summary'), 'Verification incomplete — evidence still needed.')

    def verified_job_fields(self):
        """The fields of a job whose review and outcome verification are complete, with optional improvements only."""
        from orchestrator import living_spec, oversight

        base_job = {
            'raw_input': 'Add dark mode toggle.',
            'spec': {'functional_requirements': [{'id': 'FR-1', 'text': 'Toggle dark mode', 'provenance': 'explicit'}]},
        }
        living_spec.ensure_intent_baseline(base_job)
        fp = oversight.criteria_fingerprint(base_job)
        outcome = {
            'verdict': 'approve_with_changes',
            'needs_changes': False,
            'has_blockers': False,
            'missing_evidence': False,
            'non_blocking_findings': ['Consider memoizing theme selector'],
            'optional_improvements': ['Extract color token helper'],
            'completion_status': 'complete_with_optional_improvements',
            'criteria': fp,
            'reviewed_commit': 'abc123',
        }
        ov = [{
            'id': 'FR-1',
            'text': 'Toggle dark mode',
            'status': 'met',
            'evidence': 'verified by test_dark_mode in tests/test_theme.py:10',
            'evidence_kind': 'observed',
            'reviewed_commit': 'abc123',
        }]
        return {**base_job, 'review_outcome': outcome, 'outcome_verification': ov}

    def test_review_gate_optional_improvements_completes_without_extra_fix(self):
        extra = self.verified_job_fields()
        with self.pipeline(extra) as (path, calls):
            with patch.object(worker, 'trigger_followup_iteration') as follow, \
                 patch('subprocess.run', return_value=SimpleNamespace(returncode=0, stdout='abc123\n')):
                worker.execute_job(path)
            follow.assert_not_called()
            job = worker.read_json(path)
            self.assertEqual(job['status'], 'review-needed')
            self.assertEqual(job.get('completion_summary'), 'Complete with optional improvements.')
            calls['print_status_report'].assert_called_once()

    def finishes_verified(self, extra, seed=None):
        """Run a job that completes verified; returns what the project learned from failures. What worked is kept beside it. `seed(root)` records lessons first."""
        from orchestrator import experience_loop
        with self.pipeline(extra) as (path, calls):
            if seed:
                seed(worker.ROOT)
            with patch.object(worker, 'trigger_followup_iteration'), \
                 patch('subprocess.run', return_value=SimpleNamespace(returncode=0, stdout='abc123\n')):
                worker.execute_job(path)
            self.assertEqual(worker.read_json(path).get('completion_summary'), 'Complete with optional improvements.')
            lessons = experience_loop.stored_lessons(worker.ROOT)
            worked = [e for e in lessons if e['kind'] == experience_loop.SOLUTION]
            self.assertEqual([e['jobs'] for e in worked], [['job-1']])
            return [e for e in lessons if e not in worked]

    def test_a_task_finished_in_an_earlier_run_is_not_built_again(self):
        fields = {**self.verified_job_fields(), 'type': 'feature-plan', 'approved': True, 'completed_task_indices': [], 'task_commits': {'0': 'abc123'},
                  'plan': {'tasks': [{'title': 'Toggle', 'requirement_ids': ['FR-1'], 'likely_files': ['app.py']}]}}
        with self.pipeline(fields) as (path, calls), patch.object(worker, 'trigger_followup_iteration'), \
             patch('subprocess.run', return_value=SimpleNamespace(returncode=0, stdout='abc123\n', stderr='')):
            worker.execute_job(path)
            calls['run_builder'].assert_not_called()
            self.assertEqual(worker.read_json(path)['completed_task_indices'], [0])

    def test_completing_verified_marks_the_lessons_the_job_recorded_as_recovered_and_no_others(self):
        from orchestrator import experience_loop

        def seed(root):
            for job_id, test in (('job-1', 'test_theme'), ('job-other', 'test_cart')):
                experience_loop.record_failure_lesson(
                    root, {'job_id': job_id, 'correction_budget': {'history': [
                        {'kind': 'baseline', 'is_baseline': True, 'failing_tests': [test]}]}},
                    kind='no_op_loop', reason=f'Edits left {test} failing', files=[f'src/{test}.py'], now_iso='2026-12-09T10:00:00+00:00')

        lessons = {e['jobs'][0]: e for e in self.finishes_verified(self.verified_job_fields(), seed)}
        self.assertEqual(lessons['job-1']['resolution']['status'], 'recovered')       # it finished verified; no correction showed a remedy
        self.assertEqual(lessons['job-1']['resolution']['job'], 'job-1')
        self.assertIsNone(lessons['job-other']['resolution'])

    def test_completing_verified_records_the_remedy_the_correction_history_supports(self):
        from orchestrator import experience_loop

        def step(kind, tests, baseline=False):
            return {'kind': kind, 'is_baseline': baseline, 'failing_tests': tests, 'progressed': True}

        def seed(root):
            experience_loop.record_failure_lesson(
                root, {'job_id': 'job-1', 'correction_budget': {'history': [step('baseline', ['test_theme'], True)]}}, kind='no_op_loop',
                reason='Edits left test_theme failing', files=['src/theme.py'], now_iso='2026-12-09T10:00:00+00:00')

        extra = {**self.verified_job_fields(), 'correction_budget': {'total_attempts': 1, 'history': [
            step('baseline', ['test_theme'], True), step('implementation', [])]}}
        (lesson,) = self.finishes_verified(extra, seed)
        self.assertEqual(lesson['resolution']['status'], 'remedied')
        self.assertEqual((lesson['resolution']['remedy']['action'], lesson['resolution']['remedy']['resolved']), ('implementation', ['test_theme']))

    def test_review_gate_tracks_stable_blocker_ids_across_reworded_rounds(self):
        reworded_outcome = {
            'verdict': 'request_changes',
            'needs_changes': True,
            'has_blockers': True,
            'blocker_ids': ['B-1'],
            'unmet_criteria': ['- FR-1: Reworded prose describing the exact same missing validation'],
            'feedback': 'Review blockers:\n- [B-1] Validation still missing in auth.py',
        }
        prior_budget = {
            'verification_retries': 0,
            'correction_attempts': 1,
            'total_attempts': 1,
            'active_attempt': {'attempt_number': 1, 'kind': 'implementation', 'stages': ['implementation'], 'resumed_count': 0},
            'history': [
                {'kind': 'baseline', 'is_baseline': True, 'unmet_ids': ['FR-1'], 'blocking_ids': ['B-1'], 'failing_tests': [], 'verified_ids': []},
            ],
        }
        extra = {
            'review_outcome': reworded_outcome,
            'review_fix_attempts': 1,
            'correction_budget': prior_budget,
            'outcome_verification': [{'id': 'FR-1', 'text': 'Validate token', 'status': 'unmet'}],
        }
        with self.pipeline(extra) as (path, calls):
            with patch.object(worker, 'trigger_followup_iteration') as follow:
                worker.execute_job(path)
            saved = worker.read_json(path)
            non_base = [h for h in saved['correction_budget']['history'] if not h.get('is_baseline')]
            self.assertTrue(non_base, (saved.get('status'), saved.get('correction_budget')))
            self.assertEqual(non_base[0]['blocking_ids'], ['B-1'])
            self.assertFalse(non_base[0]['progressed'])
            self.assertTrue(saved['correction_budget'].get('strategy_pivot_used'))
            self.assertEqual((saved['correction_budget'].get('active_attempt') or {}).get('kind'), 'strategy_pivot')
            follow.assert_called_once()
            self.assertIn('materially different approach', follow.call_args.args[2])

    def test_review_gate_unsupported_architectural_finding_retries_verification_without_replanning(self):
        from orchestrator.scripts import review_ready

        review_md = """## Blockers
None

## Architectural problems
- [A-1] Look at `AppHandler` in app.py:10

## Acceptance criteria
- App handles request — MET (verified by test_app_ok in app.py:12)

## Verdict
Request changes
"""
        outcome = review_ready.parse_review_outcome(
            review_md,
            expected_criteria=[{'id': 'FR-1', 'text': 'App handles request'}],
            observed_artifacts={'app.py'},
            verified_tests={'test_app_ok'},
            test_passed=True,
        )
        self.assertEqual(outcome['architectural'], [])
        self.assertTrue(outcome['missing_evidence'])
        with self.pipeline({'yolo': True, 'review_outcome': outcome}) as (path, calls):
            with patch.object(worker, 'trigger_followup_iteration') as follow:
                worker.execute_job(path)
            follow.assert_not_called()
            job = worker.read_json(path)
            self.assertNotIn('architectural_findings', job)
            self.assertEqual(job.get('review_retry_attempts'), 1)
            self.assertEqual(job.get('completion_summary'), 'Verification incomplete — evidence still needed.')

    def test_yolo_mode_attempts_fix_on_first_blocker_then_pauses_on_repeat(self):
        blocker = {'kind': 'tool', 'scope': 'machine', 'key': 'swiftlint', 'title': "swiftlint isn't installed", 'detail': 'Missing tool'}
        with self.pipeline({'is_yolo': True}, results=[(False, False, Path('summary'))]) as (path, calls):
            with patch.object(worker, 'require_build_space'), \
                 patch.object(worker, 'blocker_in_logs', return_value=blocker), \
                 patch.object(worker, 'pause_on_blocker') as pause:
                worker.execute_job(path)
            pause.assert_not_called()
            self.assertEqual(calls['debug'].call_count, 1)
            job = worker.read_json(path)
            self.assertEqual(job['status'], 'debugging')
            self.assertEqual(job['yolo_blocker_fix_attempts'], 1)
            self.assertIn("swiftlint isn't installed", job['debug_feedback'])

        with self.pipeline({'is_yolo': True, 'yolo_blocker_fix_attempts': 1}, results=[(False, False, Path('summary'))]) as (path, calls):
            with patch.object(worker, 'require_build_space'), \
                 patch.object(worker, 'blocker_in_logs', return_value=blocker), \
                 patch.object(worker, 'pause_on_blocker') as pause:
                worker.execute_job(path)
            pause.assert_called_once()
            self.assertEqual(calls['debug'].call_count, 0)

    def test_yolo_spends_no_fix_attempt_on_what_only_a_person_can_clear(self):
        blocker = {'kind': 'license', 'scope': 'machine', 'key': 'unity', 'title': 'Unity needs a license', 'detail': 'No license.'}
        with self.pipeline({'is_yolo': True}, results=[(False, True, Path('summary'))]) as (path, calls):
            with patch.object(worker, 'require_build_space'), \
                 patch.object(worker, 'blocker_in_logs', return_value=blocker), \
                 patch.object(worker, 'pause_on_blocker') as pause:
                worker.execute_job(path)
            pause.assert_called_once()
            self.assertEqual(calls['debug'].call_count, 0)

    def test_remaining_tasks_continue_automatically_in_both_worker_modes(self):
        for kind, automatic in (('feature-plan', True), ('feature-plan', False), ('feature', True)):
            with self.subTest(kind=kind, automatic=automatic), \
                 self.pipeline({'type': kind, 'is_yolo': automatic, 'plan': {'tasks': [{'title': 'Pending'}]}},
                               states=[{'modified': [], 'untracked': []}, {'modified': ['new.py'], 'untracked': []}]) as (path, calls):
                execute = worker.execute_job
                with patch.object(worker, 'execute_job') as continuation, patch.object(worker.time, 'sleep'):
                    execute(path)
                self.assertEqual(continuation.call_count, int(automatic))
                if automatic:
                    continuation.assert_called_once_with(path, resume=True)
                self.assertTrue(any('feat: Fix demo' in c.args[0] for c in calls['run_shell'].call_args_list))

    def test_existing_iteration_limit_and_delivery_awaiting_final_yolo_task(self):
        with self.pipeline({'max_iterations': 3}, results=[(True, False, Path('summary'), {})]) as (path, calls):
            worker.execute_job(path)
            self.assertEqual(worker.read_json(path)['max_iterations'], 3)
        with self.pipeline({'yolo': True, 'plan': {'likely_files': ['App.swift'], 'tasks': [{}]}},
                           config={'firebase_distribution': True}) as (path, calls):
            worker.execute_job(path)
            self.assertIn('awaiting final task', calls['print_status_report'].call_args.kwargs['distributed_status'])
        with self.pipeline() as (path, calls):
            calls['analytics'].side_effect = RuntimeError('offline')
            worker.execute_job(path)
            self.assertEqual(worker.read_json(path)['status'], 'review-needed')

    def test_outer_clarification_handler_preserves_pause_details(self):
        with self.pipeline() as (path, calls):
            calls['prepare_git_branch'].side_effect = BuilderClarificationNeeded('Choose base branch')
            worker.execute_job(path)
            self.assertEqual(worker.read_json(path)['human_clarification_question'], 'Choose base branch')
            calls['print_clarification_report'].assert_called_once()
            self.assertEqual(calls['send_notifications'].call_args.args[1], 'Job Paused: Clarification Needed')

    def test_followup_keeps_existing_history(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(worker, 'find_latest_runtime_log', return_value=None), \
             patch('debug_job.run_debug_iteration'):
            job = {'job_id': 'job-1', 'debug_history': [{'iteration': 1}], 'iteration': 1}
            worker.trigger_followup_iteration(Path(tmp) / 'job.json', job, 'More feedback')
            self.assertEqual(len(job['debug_history']), 2)
            self.assertEqual(job['iteration'], 2)

    def test_product_requirement_update_is_best_effort_and_asks_in_scratch_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'job.json'
            worker.write_json(path, {'reviewer': 'review', 'allowed_models': ['review']})
            with patch('orchestrator.prd.Prd'), patch('orchestrator.prd.should_check', return_value=False), \
                 patch('orchestrator.prd.run_update') as update:
                worker.update_product_requirements(path)
            update.assert_not_called()
            for status in ('updated', 'nochange', 'rejected', 'error', 'skipped'):
                worker.write_json(path, {'reviewer': 'review', 'allowed_models': ['review']})
                def answer(model, prompt, **kwargs):
                    self.assertEqual(model, 'review')
                    self.assertTrue(kwargs['cwd'].is_dir())
                    self.assertNotEqual(kwargs['cwd'], worker.ROOT)
                    return 'model reply', 'review', 'session'
                def update(doc, job, ask):
                    self.assertEqual(ask('Check requirements'), 'model reply')
                    return {'status': status, 'summary': 'New requirement'}
                with self.subTest(status=status), patch('orchestrator.prd.Prd'), \
                     patch('orchestrator.prd.should_check', return_value=True), \
                     patch('orchestrator.prd.run_update', side_effect=update), patch('llm.run_llm', side_effect=answer):
                    worker.update_product_requirements(path)
                self.assertEqual(worker.read_json(path).get('prd_checked', False), status != 'skipped')
            with patch('orchestrator.prd.Prd', side_effect=OSError('document unavailable')):
                worker.update_product_requirements(path)
            self.assertIn('document unavailable', self.output.getvalue())

    def test_main_and_module_entrypoint_handle_stream_capabilities(self):
        with patch.object(sys, 'argv', ['worker', 'job.json', '--resume']), patch.object(worker, 'execute_job') as execute:
            worker.main()
            execute.assert_called_once_with(Path('job.json'), resume=True)
        class BrokenStream(io.StringIO):
            def reconfigure(self, **kwargs):
                raise OSError('unsupported stream')
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'job.json'
            path.write_text('{"type": "design"}')
            for stdout in (io.StringIO(), BrokenStream()):
                with patch.object(sys, 'argv', ['worker', str(path)]), \
                     patch.object(sys, 'stdout', stdout), patch.object(sys, 'stderr', io.StringIO()), \
                     patch('nonproduction_job.execute_nonproduction_job') as scoped:
                    runpy.run_module('worker_run', run_name='__main__')
                scoped.assert_called_once_with(path)

    def test_committing_finished_work_clears_a_leftover_git_lock_and_retries(self):
        # a status check that timed out left .git/index.lock: the job's tests passed, so the commit retries instead of failing
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / '.git').mkdir()
            lock = root / '.git' / 'index.lock'
            lock.write_text('')
            calls = []

            def fake_shell(cmd, cwd=None, check=True, **kwargs):
                calls.append(cmd)
                if lock.exists():
                    raise worker.subprocess.CalledProcessError(128, cmd, '', f"fatal: Unable to create '{lock}': File exists.")
                return SimpleNamespace(returncode=0, stdout='', stderr='')

            with patch.object(worker, 'ROOT', root), patch.object(worker, 'run_shell', side_effect=fake_shell), \
                 patch.object(worker, '_try_clear_stale_index_lock', side_effect=lambda r: lock.unlink() or True):
                worker._git_commit_step("git add a.txt")
            self.assertEqual(calls, ["git add a.txt", "git add a.txt"])

            lock.write_text('')  # held by a live git command throughout: a plain-words error, not "exit status 128"
            with patch.object(worker, 'ROOT', root), patch.object(worker, 'run_shell', side_effect=fake_shell), \
                 patch.object(worker, '_try_clear_stale_index_lock', return_value=False), patch.object(worker.time, 'sleep'):
                with self.assertRaises(RuntimeError) as err:
                    worker._git_commit_step("git add a.txt")
            self.assertIn("its tests passed, but committing it failed", str(err.exception))

    def test_preparing_the_branch_never_discards_unfinished_work(self):
        import subprocess as sp
        config = SimpleNamespace(base_branch='main', git_remote=None)
        with tempfile.TemporaryDirectory() as tmp:
            origin, root = Path(tmp) / 'origin.git', Path(tmp) / 'project'
            sp.run(['git', 'init', '-q', '--bare', '-b', 'main', str(origin)], check=True)
            sp.run(['git', 'clone', '-q', str(origin), str(root)], check=True, capture_output=True)
            git = lambda *a: sp.run(['git', *a], cwd=root, check=True, capture_output=True, text=True).stdout.strip()  # noqa: E731
            git('config', 'user.email', 't@t'); git('config', 'user.name', 't')
            work = root / 'app.py'
            work.write_text('done\n'); git('add', '.'); git('commit', '-qm', 'base'); git('push', '-q', 'origin', 'HEAD:main')
            git('checkout', '-qb', 'feature'); git('push', '-q', 'origin', 'feature')
            with patch.object(worker, 'ROOT', root), patch.object(worker, 'PROJECT_CONFIG', config), \
                 patch('orchestrator.setup_checklist.ensure_gh_git_credentials'):
                for mode in ('current', 'new'):  # the next attempt on the same branch keeps what the last one wrote
                    with self.subTest(mode=mode):
                        work.write_text('unfinished\n')
                        job = {'job_id': 'id-1', 'title': 'Demo', 'branch': 'feature', 'branch_mode': mode}
                        self.assertEqual(worker.prepare_git_branch(job, None), ('feature', 'main'))
                        self.assertEqual(work.read_text(), 'unfinished\n')
                        self.assertEqual(git('stash', 'list'), '')
                # Switching away: the changes are set aside, not thrown away
                job = {'job_id': 'id-2', 'title': 'Demo', 'branch': 'main', 'branch_mode': 'current'}
                self.assertEqual(worker.prepare_git_branch(job, None), ('main', 'main'))
                self.assertEqual((git('branch', '--show-current'), work.read_text()), ('main', 'done\n'))
                self.assertIn('orchestrator-kept-id-2', git('stash', 'list'))
                self.assertEqual(git('show', 'stash@{0}:app.py'), 'unfinished')
        self.assertIn('Set aside 1 uncommitted file', self.output.getvalue())

    def test_prepare_git_branch_autocorrects_checkout_failures(self):
        config = SimpleNamespace(base_branch='main', git_remote=None)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            git_dir = root / '.git'
            git_dir.mkdir()
            lock = git_dir / 'index.lock'
            lock.write_text('stale')

            def fake_run(cmd, cwd=None, **kwargs):
                if cmd[:3] == ['git', 'checkout', '-f'] and lock.exists():
                    raise worker.subprocess.CalledProcessError(128, cmd)
                return SimpleNamespace(returncode=0)

            def fake_subproc(cmd, cwd=None, **kwargs):
                if cmd[:3] == ['git', 'checkout', '-f']:
                    return SimpleNamespace(returncode=1 if lock.exists() else 0)
                return SimpleNamespace(returncode=0)

            with patch.object(worker, 'ROOT', root), patch.object(worker, 'PROJECT_CONFIG', config), \
                 patch.object(worker, 'run', side_effect=fake_run), \
                 patch.object(worker.subprocess, 'run', side_effect=fake_subproc):
                branch, base = worker.prepare_git_branch(
                    {'title': 'Quick', 'job_id': 'id-1', 'branch': 'codex/two-faction-foundation', 'branch_mode': 'current'},
                    None,
                )
            self.assertFalse(lock.exists())
            self.assertEqual((branch, base), ('codex/two-faction-foundation', 'main'))

            # Unrecoverable checkout in 'current' mode raises an error instead of silently falling back to another branch
            job = {'title': 'Quick', 'job_id': 'id-2', 'branch': 'codex/two-faction-foundation', 'branch_mode': 'current'}
            def fail_checkout_and_pull(cmd, cwd=None, **kwargs):
                if cmd[:3] == ['git', 'checkout', '-f'] and cmd[3] == 'codex/two-faction-foundation':
                    raise worker.subprocess.CalledProcessError(128, cmd)
                if cmd[:3] == ['git', 'pull', '--ff-only']:
                    raise worker.subprocess.CalledProcessError(128, cmd)
                return SimpleNamespace(returncode=0)

            with patch.object(worker, 'ROOT', root), patch.object(worker, 'PROJECT_CONFIG', config), \
                 patch.object(worker, 'current_git_branch', return_value='main'), \
                 patch.object(worker, 'run', side_effect=fail_checkout_and_pull), \
                 patch.object(worker.subprocess, 'run', return_value=SimpleNamespace(returncode=1)):
                with self.assertRaisesRegex(RuntimeError, r"Could not check out branch 'codex/two-faction-foundation'"):
                    worker.prepare_git_branch(job, None)
            self.assertEqual(job['branch'], 'codex/two-faction-foundation')

            # Unrecoverable checkout in 'new' mode raises an actionable error with remediation steps
            def fail_checkout_only(cmd, cwd=None, **kwargs):
                if cmd[:3] == ['git', 'checkout', '-f']:
                    raise worker.subprocess.CalledProcessError(128, cmd)
                return SimpleNamespace(returncode=0)

            with patch.object(worker, 'ROOT', root), patch.object(worker, 'PROJECT_CONFIG', config), \
                 patch.object(worker, 'run', side_effect=fail_checkout_only), \
                 patch.object(worker.subprocess, 'run', return_value=SimpleNamespace(returncode=128, stderr="fatal: 'main' is already used by worktree at '/tmp/wt'", stdout='')):
                with self.assertRaisesRegex(RuntimeError, r"already checked out in another git worktree[\s\S]*How to fix:"):
                    worker.prepare_git_branch({'title': 'Feat', 'job_id': 'id-3', 'branch_mode': 'new'}, None)

            # Diverged pull autocorrects via rebase, and aborts + gives remediation steps on conflict
            def fail_ff_pull(cmd, cwd=None, **kwargs):
                if cmd[:3] == ['git', 'pull', '--ff-only']:
                    raise worker.subprocess.CalledProcessError(1, cmd)
                return SimpleNamespace(returncode=0)

            with patch.object(worker, 'ROOT', root), patch.object(worker, 'PROJECT_CONFIG', config), \
                 patch.object(worker, 'run', side_effect=fail_ff_pull), \
                 patch.object(worker.subprocess, 'run', return_value=SimpleNamespace(returncode=0, stderr='', stdout='')):
                self.assertEqual(
                    worker.prepare_git_branch({'title': 'Quick', 'job_id': 'id-4', 'branch': 'codex/two-faction-foundation', 'branch_mode': 'current'}, None),
                    ('codex/two-faction-foundation', 'main'),
                )

            seen_cmds = []
            def conflict_subproc(cmd, cwd=None, **kwargs):
                seen_cmds.append(cmd)
                if cmd[:3] == ['git', 'pull', '--rebase']:
                    return SimpleNamespace(returncode=1, stderr='CONFLICT (content): Merge conflict in foo.py', stdout='')
                return SimpleNamespace(returncode=0, stderr='', stdout='')

            with patch.object(worker, 'ROOT', root), patch.object(worker, 'PROJECT_CONFIG', config), \
                 patch.object(worker, 'run', side_effect=fail_ff_pull), \
                 patch.object(worker.subprocess, 'run', side_effect=conflict_subproc):
                with self.assertRaisesRegex(RuntimeError, r"have diverged[\s\S]*How to fix:"):
                    worker.prepare_git_branch({'title': 'Quick', 'job_id': 'id-5', 'branch': 'codex/two-faction-foundation', 'branch_mode': 'current'}, None)
            self.assertIn(['git', 'rebase', '--abort'], seen_cmds)

            # Untracked working tree files blocking --ff-only should report untracked files without claiming branch divergence or rebasing
            untracked_cmds = []
            def fail_ff_untracked(cmd, cwd=None, **kwargs):
                if cmd[:3] == ['git', 'pull', '--ff-only']:
                    raise worker.subprocess.CalledProcessError(
                        1,
                        cmd,
                        output='',
                        stderr='error: The following untracked working tree files would be overwritten by merge:\n\tdocs/plan.md',
                    )
                return SimpleNamespace(returncode=0)

            def track_subproc(cmd, cwd=None, **kwargs):
                untracked_cmds.append(cmd)
                return SimpleNamespace(returncode=0, stderr='', stdout='')

            with patch.object(worker, 'ROOT', root), patch.object(worker, 'PROJECT_CONFIG', config), \
                 patch.object(worker, 'run', side_effect=fail_ff_untracked), \
                 patch.object(worker.subprocess, 'run', side_effect=track_subproc):
                with self.assertRaises(RuntimeError) as ctx:
                    worker._pull_branch_with_recovery('codex/two-faction-foundation', allow_missing_remote=True)
            self.assertIn('untracked local files would be overwritten', str(ctx.exception))
            self.assertNotIn('have diverged', str(ctx.exception))
            self.assertFalse(any(cmd[:3] == ['git', 'pull', '--rebase'] for cmd in untracked_cmds))

            # index.lock blocking rebase should report index.lock instead of claiming branch divergence
            def lock_subproc(cmd, cwd=None, **kwargs):
                if cmd[:3] == ['git', 'pull', '--rebase']:
                    return SimpleNamespace(returncode=128, stderr="error: Unable to create '/repo/.git/index.lock': File exists.", stdout='')
                return SimpleNamespace(returncode=0, stderr='', stdout='')

            with patch.object(worker, 'ROOT', root), patch.object(worker, 'PROJECT_CONFIG', config), \
                 patch.object(worker, 'run', side_effect=fail_ff_pull), \
                 patch.object(worker.subprocess, 'run', side_effect=lock_subproc):
                with self.assertRaises(RuntimeError) as ctx:
                    worker._pull_branch_with_recovery('codex/two-faction-foundation', allow_missing_remote=True)
            self.assertIn('index.lock', str(ctx.exception))
            self.assertNotIn('have diverged', str(ctx.exception))

            # Identical colliding untracked file is removed automatically and pull retries
            identical_doc = root / 'docs' / 'identical.md'
            identical_doc.parent.mkdir(parents=True, exist_ok=True)
            identical_doc.write_text('same content')
            ff_calls = 0

            def fail_once_identical_untracked(cmd, cwd=None, **kwargs):
                nonlocal ff_calls
                if cmd[:3] == ['git', 'pull', '--ff-only']:
                    ff_calls += 1
                    if ff_calls == 1:
                        raise worker.subprocess.CalledProcessError(
                            1,
                            cmd,
                            output='',
                            stderr='error: The following untracked working tree files would be overwritten by merge:\n\tdocs/identical.md\nPlease move or remove them before you merge.',
                        )
                return SimpleNamespace(returncode=0)

            def identical_hash_subproc(cmd, cwd=None, **kwargs):
                if cmd[:2] == ['git', 'hash-object'] or cmd[:2] == ['git', 'rev-parse']:
                    return SimpleNamespace(returncode=0, stdout='abc123def456\n', stderr='')
                return SimpleNamespace(returncode=0, stdout='', stderr='')

            with patch.object(worker, 'ROOT', root), patch.object(worker, 'PROJECT_CONFIG', config), \
                 patch.object(worker, 'run', side_effect=fail_once_identical_untracked), \
                 patch.object(worker.subprocess, 'run', side_effect=identical_hash_subproc):
                worker._pull_branch_with_recovery('codex/two-faction-foundation', allow_missing_remote=True)
            self.assertFalse(identical_doc.exists())
            self.assertEqual(ff_calls, 2)

            # Stale index.lock (>10s old, lsof reports unused) is auto-cleared and pull retries; fresh lock is preserved
            lock.write_text('stale-lock')
            old_ts = worker.time.time() - 30
            worker.os.utime(lock, (old_ts, old_ts))
            lock_ff_calls = 0

            def fail_once_lock(cmd, cwd=None, **kwargs):
                nonlocal lock_ff_calls
                if cmd[:3] == ['git', 'pull', '--ff-only']:
                    lock_ff_calls += 1
                    if lock_ff_calls == 1 or lock.exists():
                        raise worker.subprocess.CalledProcessError(
                            128,
                            cmd,
                            output='',
                            stderr="error: Unable to create '/repo/.git/index.lock': File exists.",
                        )
                return SimpleNamespace(returncode=0)

            def lsof_unused_subproc(cmd, cwd=None, **kwargs):
                if Path(cmd[0]).name == 'lsof':
                    return SimpleNamespace(returncode=1, stdout='', stderr='')
                return SimpleNamespace(returncode=0, stdout='', stderr='')

            with patch.object(worker, 'ROOT', root), patch.object(worker, 'PROJECT_CONFIG', config), \
                 patch.object(worker.shutil, 'which', return_value='/usr/sbin/lsof'), \
                 patch.object(worker, 'run', side_effect=fail_once_lock), \
                 patch.object(worker.subprocess, 'run', side_effect=lsof_unused_subproc):
                worker._pull_branch_with_recovery('codex/two-faction-foundation', allow_missing_remote=True)
            self.assertFalse(lock.exists())
            self.assertEqual(lock_ff_calls, 2)

            lock.write_text('fresh-lock')
            with patch.object(worker, 'ROOT', root), patch.object(worker, 'PROJECT_CONFIG', config), \
                 patch.object(worker.shutil, 'which', return_value='/usr/sbin/lsof'), \
                 patch.object(worker, 'run', side_effect=fail_once_lock), \
                 patch.object(worker.subprocess, 'run', side_effect=lsof_unused_subproc):
                with self.assertRaises(RuntimeError) as ctx:
                    worker._pull_branch_with_recovery('codex/two-faction-foundation', allow_missing_remote=True)
            self.assertIn('index.lock', str(ctx.exception))
            self.assertTrue(lock.exists())
            lock.unlink(missing_ok=True)


class ResolveBuilderModelTests(unittest.TestCase):
    def setUp(self):  # the builder records each AI turn (step_timings): never into the real project's records
        recording = patch("orchestrator.step_timings.record")
        recording.start()
        self.addCleanup(recording.stop)

    def test_falls_back_when_builder_missing(self):
        import model_router
        self.assertEqual(model_router.resolve_builder_model({'builder': 'codex'}), 'codex')
        self.assertEqual(model_router.resolve_builder_model({'planner': 'claude-sonnet-4-6'}), 'claude-sonnet-4-6')
        with patch.object(model_router, 'get_prioritized_models', return_value=['gpt-5.4']):
            self.assertEqual(model_router.resolve_builder_model({}), 'gpt-5.4')

    def test_codex_builder_command_has_full_auto_write_access(self):
        import llm
        from model_router import ModelRole
        flag = llm._codex_exec_auto_flag()
        self.assertIn(flag, ('--approve-for-me', '--full-auto'))
        cmd = llm.get_llm_command('codex', '/tmp/prompt.txt', role=ModelRole.BUILDER)
        self.assertIn(flag, cmd)
        cmd_plan = llm.get_llm_command('codex', '/tmp/prompt.txt', role=ModelRole.PLANNER)
        self.assertNotIn('--approve-for-me', cmd_plan)
        self.assertNotIn('--full-auto', cmd_plan)

        llm._codex_exec_auto_flag.cache_clear()
        with patch.object(llm.subprocess, 'run', return_value=SimpleNamespace(stdout='  --full-auto  ', stderr='')):
            self.assertEqual(llm._codex_exec_auto_flag(), '--full-auto')
        llm._codex_exec_auto_flag.cache_clear()
        with patch.object(llm.subprocess, 'run', return_value=SimpleNamespace(stdout='  --approve-for-me  ', stderr='')):
            self.assertEqual(llm._codex_exec_auto_flag(), '--approve-for-me')
        llm._codex_exec_auto_flag.cache_clear()

    def test_run_builder_blocks_on_write_error_and_ignores_non_question_clarification(self):
        import run_builder
        with tempfile.TemporaryDirectory() as tmp:
            job_path = Path(tmp) / 'job.json'
            base_job = {'job_id': 'j1', 'title': 'T', 'builder': 'codex', 'plan': {'summary': 's', 'tasks': []}}
            job_path.write_text(json.dumps(base_job))

            blocking_out = json.dumps({'clarification_needed': 'Rerun this task with workspace write access.'})
            with patch.object(run_builder, 'make_brief', return_value='brief'), \
                 patch.object(run_builder, 'run_llm', return_value=(blocking_out, 'codex', 's1')), \
                 patch.object(run_builder, 'run_build_and_tests', return_value=(True, True)):
                with self.assertRaises(RuntimeError) as ctx:
                    run_builder.run_builder(job_path)
            self.assertNotIsInstance(ctx.exception, run_builder.BuilderClarificationNeeded)
            self.assertIn('Builder blocked', str(ctx.exception))

            advisory_out = json.dumps({'clarification_needed': 'Proceeding with existing layout.', 'summary': 'done'})
            job_path.write_text(json.dumps(base_job))
            with patch.object(run_builder, 'make_brief', return_value='brief'), \
                 patch.object(run_builder, 'run_llm', return_value=(advisory_out, 'codex', 's2')), \
                 patch.object(run_builder, 'run_build_and_tests', return_value=(True, True)):
                build_ok, test_ok, _, _ = run_builder.run_builder(job_path)
            self.assertTrue(build_ok and test_ok)
            saved = json.loads(job_path.read_text())
            self.assertNotIn('human_clarification_question', saved)


class AdmissionWiringTests(unittest.TestCase):
    """Local work takes leases (orchestrator/admission.py) so jobs at once and parallel tasks don't overload one Mac."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.path = self.root / "jobs" / "job-1.json"
        self.path.parent.mkdir()
        worker.write_json(self.path, {"job_id": "job-1", "title": "Flora", "task_profiles": [
            {"task": 1, "compute": "low", "resources": []},
            {"task": 2, "compute": "high", "resources": ["unity_editor"]},
            {"task": 3, "compute": "medium", "resources": []}]})

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_jobs_lease_is_sized_from_its_heaviest_task(self):
        with patch.object(worker, "ROOT", self.root), patch("orchestrator.admission.reserve", return_value=({"id": "x"}, "")) as reserve:
            self.assertEqual(worker.job_lease(self.path, force=True), ({"id": "x"}, ""))
        kind, request = reserve.call_args.args
        self.assertEqual((kind, request["cores"], request["exclusive"]), ("job", 4, [f"unity_editor:{self.root}"]))
        self.assertEqual(reserve.call_args.kwargs, {"label": "Flora", "force": True})

    def test_a_stage_runs_as_many_tasks_at_once_as_the_computer_grants(self):
        job = worker.read_json(self.path)
        answers = iter([({"id": "a"}, ""), (None, "All 8 cores are taken by work already running.")])
        out = io.StringIO()
        with patch("orchestrator.admission.reserve", side_effect=lambda *a, **k: next(answers)), contextlib.redirect_stdout(out):
            slots, leases = worker.wave_slots(job, [0, 1, 2])
        self.assertEqual((slots, [l["id"] for l in leases]), (2, ["a"]))
        self.assertIn("All 8 cores are taken", out.getvalue())
        with patch("orchestrator.admission.reserve", return_value=({"id": "b"}, "")) as reserve:
            self.assertEqual(worker.wave_slots(job, [0, 1, 2, 3, 4, 5])[0], 4)  # never more than four at once
            self.assertEqual(reserve.call_count, 3)

    def test_a_second_job_waits_for_the_folder_when_this_computer_cant_take_it(self):
        out = io.StringIO()
        settings = SimpleNamespace(runtime_dir=self.root)
        with patch.multiple(worker, ROOT=self.root, PROJECT_CONFIG=settings), \
             patch("orchestrator.parallel_jobs.decide", return_value=(True, "")), \
             patch.object(worker, "job_lease", return_value=(None, "Memory is under pressure on this computer, so heavy work waits.")), \
             patch("orchestrator.parallel_jobs.create") as create, contextlib.redirect_stdout(out):
            self.assertEqual(worker.own_worktree(self.path), (None, None))
        create.assert_not_called()
        self.assertIn("waits for the project folder instead of building alongside", out.getvalue())

    def test_a_job_already_in_its_worktree_always_carries_on_there(self):
        checkout = self.root / "wt"
        checkout.mkdir()
        job = worker.read_json(self.path)
        worker.write_json(self.path, {**job, "worktree": str(checkout)})
        settings = SimpleNamespace(runtime_dir=self.root)
        with patch.multiple(worker, ROOT=self.root, PROJECT_CONFIG=settings), \
             patch("orchestrator.parallel_jobs.decide", return_value=(True, "")), \
             patch.object(worker, "job_lease", return_value=({"id": "w"}, "")) as lease, \
             patch("orchestrator.parallel_jobs.create", return_value=checkout), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(worker.own_worktree(self.path), (checkout, {"id": "w"}))
        self.assertEqual(lease.call_args.kwargs, {"force": True})


class ExplainPlacementTests(unittest.TestCase):
    """Explain mode records where each task would run best, without moving anything."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "config").mkdir()
        self.job = {"job_id": "j", "task_profiles": [{"task": 1, "compute": "high"}, {"task": 2, "compute": "low"}]}

    def tearDown(self):
        self.tmp.cleanup()

    def record(self, settings=None, fleet=None):
        (self.root / "config" / "settings.json").write_text(json.dumps(settings or {}))
        with patch.multiple(worker, CONFIG_DIR=self.root / "config", OUTPUT_DIR=self.root / "output"), \
             patch("orchestrator.step_timings.computer", return_value="Pro"), \
             patch("orchestrator.inventory.load", return_value={}), \
             patch("orchestrator.fleet.load", return_value={"at": 1, "computers": fleet or []}):
            worker.record_placement(self.job)
        return self.job.get("placement")

    def test_each_task_gets_a_decision_and_a_reason(self):
        found = self.record(fleet=[{"name": "Air", "online": True, "inventory": {}}])
        self.assertEqual(found["mode"], "act")
        self.assertEqual([d["task"] for d in found["decisions"]], [1, 2])
        self.assertEqual(found["decisions"][0]["chosen"], "Pro")
        self.assertIn("Air", found["decisions"][0]["excluded"][0]["why"])

    def test_a_project_without_settings_still_explains(self):
        with patch.multiple(worker, CONFIG_DIR=self.root / "nothing-here", OUTPUT_DIR=self.root / "output"), \
             patch("orchestrator.step_timings.computer", return_value="Pro"), \
             patch("orchestrator.inventory.load", return_value={}), \
             patch("orchestrator.fleet.load", return_value={"at": 1, "computers": []}):
            self.assertEqual(worker.project_settings(), {})
            worker.record_placement(self.job)
        self.assertEqual(self.job["placement"]["decisions"][0]["chosen"], "Pro")

    def test_it_can_be_turned_off(self):
        self.assertIsNone(self.record({"placement_mode": "off"}))

    def test_a_problem_working_it_out_never_stops_the_job(self):
        out = io.StringIO()
        with patch("orchestrator.placement.decide", side_effect=RuntimeError("boom")), contextlib.redirect_stdout(out):
            self.assertIsNone(self.record())
        self.assertIn("Carrying on here", out.getvalue())


class RemoteTaskWiringTests(unittest.TestCase):
    """In act mode, a stage's tasks that a decision sends to an opted-in helper are run there (remote_tasks.py)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "config").mkdir()
        (self.root / "config" / "machines.json").write_text(json.dumps({"machines": [
            {"name": "local", "execution_mode": "local", "enabled": True},
            {"name": "Mac", "execution_mode": "ssh", "enabled": True, "task_helper": True}]}))
        self.job = {"job_id": "j", "placement": {"decisions": [{"task": 1, "chosen": "Mac"}, {"task": 2, "chosen": "Pro"}]}}

    def tearDown(self):
        self.tmp.cleanup()

    def targets(self, mode):
        (self.root / "config" / "settings.json").write_text(json.dumps({"placement_mode": mode}))
        with patch.multiple(worker, CONFIG_DIR=self.root / "config", ROOT=self.root), \
             patch("orchestrator.step_timings.computer", return_value="Pro"), \
             patch("orchestrator.verification_candidate.worktree_candidate", return_value="base"):
            return worker.remote_task_targets(self.job, [0, 1])

    def test_only_act_mode_sends_the_chosen_task_to_the_helper_with_one_shared_starting_point(self):
        targets, base = self.targets("act")
        self.assertEqual((list(targets), targets[0]["name"], base), ([0], "Mac", "base"))
        self.assertEqual(self.targets("explain"), ({}, None))
        self.assertEqual(self.targets("off"), ({}, None))


class ElsewhereWarningTests(unittest.TestCase):
    def test_the_log_warns_about_a_job_building_on_another_computer_with_the_same_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "j-pro.json"
            worker.write_json(path, ElsewhereJobs.JOB)
            out = io.StringIO()
            with patch("orchestrator.job_sync.shared_jobs", return_value={"jobs": [ElsewhereJobs.running()]}), \
                 patch("orchestrator.product_sync.computer_name", return_value="Pro"), contextlib.redirect_stdout(out):
                found = worker.warn_overlaps_elsewhere(path)
        self.assertEqual(len(found), 1)
        self.assertIn("“Rework grass density” is building on Mac and changes the same files (Flora.cs)", out.getvalue())

    def test_an_idle_one_or_no_shared_state_says_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "j-pro.json"
            worker.write_json(path, ElsewhereJobs.JOB)
            with patch("orchestrator.job_sync.shared_jobs", return_value={"jobs": [{**ElsewhereJobs.running(), "active_run": None}]}), \
                 patch("orchestrator.product_sync.computer_name", return_value="Pro"):
                self.assertEqual(worker.warn_overlaps_elsewhere(path), [])
            with patch("orchestrator.job_sync.shared_jobs", side_effect=OSError("no state")):
                self.assertEqual(worker.warn_overlaps_elsewhere(path), [])


class ElsewhereJobs:
    JOB = {"job_id": "j-pro", "title": "Tune the flora", "status": "planned", "plan": {"tasks": [{"likely_files": ["Flora.cs"]}]}}

    @staticmethod
    def running():
        return {"job_id": "j-air", "machine": "Mac", "title": "Rework grass density", "status": "executing",
                "tasks": [{"likely_files": ["Flora.cs"]}], "record": {}, "active_run": {"step": "build"}}


class ReplacementTests(unittest.TestCase):
    """A stage's decisions are worked out again just before it starts, keeping the others and where tasks ran."""

    def test_only_the_stages_tasks_are_decided_again(self):
        job = {"job_id": "j", "task_profiles": [{"task": 1, "compute": "low"}, {"task": 2, "compute": "high"}],
               "placement": {"mode": "explain", "decisions": [{"task": 1, "chosen": "Mac", "ran_on": "Mac"},
                                                              {"task": 2, "chosen": "Old"}]}}
        with tempfile.TemporaryDirectory() as tmp, \
             patch.multiple(worker, CONFIG_DIR=Path(tmp), OUTPUT_DIR=Path(tmp) / "output"), \
             patch("orchestrator.step_timings.computer", return_value="Pro"), \
             patch("orchestrator.inventory.load", return_value={}), \
             patch("orchestrator.fleet.load", return_value={"at": 1, "computers": []}):
            worker.record_placement(job, only={2})
        decisions = {d["task"]: d for d in job["placement"]["decisions"]}
        self.assertEqual(decisions[1], {"task": 1, "chosen": "Mac", "ran_on": "Mac"})   # untouched
        self.assertEqual(decisions[2]["chosen"], "Pro")                                # decided again, now
        self.assertEqual([d["task"] for d in job["placement"]["decisions"]], [1, 2])


class SequentialRemoteTaskTests(unittest.TestCase):
    """In act mode a step-by-step task can run on a helper too; anything short of a clean result runs it here."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "config").mkdir()
        (self.root / "config" / "machines.json").write_text(json.dumps({"machines": [
            {"name": "Mac", "execution_mode": "ssh", "enabled": True, "task_helper": True}]}))
        self.job_path = self.root / "j.json"
        self.job = {"job_id": "j", "task_profiles": [{"task": 1, "compute": "medium"}],
                    "placement": {"decisions": [{"task": 1, "chosen": "Mac"}]}}
        worker.write_json(self.job_path, self.job)

    def tearDown(self):
        self.tmp.cleanup()

    def run_it(self, mode, result):
        (self.root / "config" / "settings.json").write_text(json.dumps({"placement_mode": mode}))
        with patch.multiple(worker, CONFIG_DIR=self.root / "config", ROOT=self.root, OUTPUT_DIR=self.root / "output"), \
             patch.object(worker, "record_placement"), \
             patch("orchestrator.step_timings.computer", return_value="Pro"), \
             patch("orchestrator.remote_tasks.run", side_effect=result if callable(result) else None,
                   return_value=None if callable(result) else result) as run:
            return worker.run_task_remotely(self.job_path, self.job, {"job_id": "j_task_1"}, 0), run

    def timings(self):
        from orchestrator import step_timings
        return step_timings.load(self.root)          # OUTPUT_DIR.parent: kept in the test's folder, never the project's

    def test_act_mode_runs_it_on_the_chosen_helper_and_records_where(self):
        res, run = self.run_it("act", {"build_ok": True, "test_ok": True, "task_output": {}, "files": ["a"], "machine": "Mac"})
        self.assertEqual(res["machine"], "Mac")
        self.assertEqual(run.call_args.kwargs["task_number"], 1)
        self.assertEqual(self.job["placement"]["decisions"][0]["ran_on"], "Mac")
        self.assertEqual([(r["step"], r["ran_on"]) for r in self.timings()], [("remote", "Mac")])

    def test_helper_work_thrown_away_is_recorded_as_in_a_parallel_stage(self):
        def timed_out(*args, **kwargs):
            kwargs["lost"]("timed_out", 12.0)
            return None
        self.assertIsNone(self.run_it("act", timed_out)[0])
        self.assertIsNone(self.run_it("act", {"disk_full": True, "seconds": 3, "machine": "Mac"})[0])
        self.assertEqual([(r["step"], r["reason"], r["seconds"]) for r in self.timings()],
                         [("remote_fallback", "timed_out", 12.0), ("remote_fallback", "disk_full", 3.0)])
        self.assertNotIn("ran_on", self.job["placement"]["decisions"][0])

    def test_otherwise_it_runs_here(self):
        self.assertEqual(self.run_it("explain", {"build_ok": True})[0], None)
        self.assertIsNone(self.run_it("act", None)[0])                                   # the helper fell through
        self.assertIsNone(self.run_it("act", {"clarification": "Which colour?"})[0])     # asked again here


class WholeJobPlacementTests(unittest.TestCase):
    """A job that isn't a plan (a bug fix, a quick fix) is placed like a one-task plan."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "config").mkdir()
        self.job_path = self.root / "fix.json"
        self.job = {"job_id": "fix", "type": "bug-fix", "title": "Fix the payment retry",
                    "plan": {"summary": "Retry once", "likely_files": ["app/pay.py"], "acceptance_criteria": ["retries"]}}
        worker.write_json(self.job_path, self.job)

    def tearDown(self):
        self.tmp.cleanup()

    def run_it(self, mode, job=None, remote=None):
        (self.root / "config" / "settings.json").write_text(json.dumps({"placement_mode": mode} if mode else {}))
        job = job or dict(self.job)
        with patch.multiple(worker, CONFIG_DIR=self.root / "config", ROOT=self.root), \
             patch.object(worker, "record_placement") as record, \
             patch.object(worker, "run_task_remotely", return_value=remote) as run, contextlib.redirect_stdout(io.StringIO()):
            return worker.run_job_remotely(self.job_path, job), job, record, run

    def test_its_profile_comes_from_its_description(self):
        with patch.object(worker, "ROOT", self.root):
            shape = worker.whole_job_profile(self.job)
        self.assertEqual((shape["task"], shape["risk"], shape["reasoning"]), (1, "high", "high"))

    def test_explain_mode_records_where_it_would_run_and_runs_it_here(self):
        result, job, record, run = self.run_it("explain")
        self.assertIsNone(result)
        record.assert_called_once()
        run.assert_not_called()
        self.assertEqual(job["task_profiles"][0]["task"], 1)

    def test_act_mode_runs_it_on_the_chosen_helper(self):
        remote = {"build_ok": True, "test_ok": True, "task_output": {}, "files": ["app/pay.py"], "machine": "Mac"}
        result, job, record, run = self.run_it("act", remote=remote)
        self.assertEqual(result["machine"], "Mac")
        self.assertEqual(run.call_args.args[3], 0)

    def test_off_and_design_or_test_jobs_always_stay_here(self):
        self.assertIsNone(self.run_it("off")[0])
        for kind in ("design", "test-audit"):
            result, _, record, run = self.run_it("act", job={**self.job, "type": kind})
            with self.subTest(kind):
                self.assertIsNone(result)
                run.assert_not_called()


class TrialModeTests(unittest.TestCase):
    def mode(self, setting, job_id):
        job = {"job_id": job_id}
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "settings.json").write_text(json.dumps({"placement_mode": setting}))
            with patch.object(worker, "CONFIG_DIR", Path(tmp)):
                return worker.placement_mode_for(job), job

    def test_trial_splits_jobs_by_id_and_keeps_each_in_its_half(self):
        arms = {job_id: self.mode("trial", job_id)[0] for job_id in (f"job-{n}" for n in range(40))}
        self.assertEqual(set(arms.values()), {"act", "explain"})
        self.assertTrue(10 < sum(a == "act" for a in arms.values()) < 30)
        self.assertEqual(self.mode("trial", "job-7"), self.mode("trial", "job-7"))            # the same half every run
        mode, job = self.mode("trial", "job-7")
        self.assertEqual(job["placement_arm"], mode)

    def test_other_modes_are_as_set(self):
        for setting in ("off", "explain", "act"):
            mode, job = self.mode(setting, "job-1")
            self.assertEqual((mode, "placement_arm" in job), (setting, False))
        self.assertEqual(self.mode("turbo", "job-1")[0], "act")


class WaitRecordTests(unittest.TestCase):
    def test_a_wait_of_a_second_or_more_is_recorded(self):
        with patch("orchestrator.step_timings.record") as record:
            worker.record_wait({"job_id": "j"}, 0.4, "folder")
            worker.record_wait({"job_id": "j"}, 42.0, "folder")
        self.assertEqual(record.call_count, 1)
        self.assertEqual((record.call_args.args[2], record.call_args.args[3], record.call_args.kwargs), ("wait", 42.0, {"reason": "folder"}))



class RemoteLossRecordTests(unittest.TestCase):
    def test_lost_helper_work_is_recorded_against_the_task_with_its_reason(self):
        with patch("orchestrator.step_timings.record") as record:
            worker.record_remote_loss({"job_id": "j"}, 2, {"name": "Mac"}, "not_applied", 42.0)
        job, step, seconds = record.call_args.args[1:4]
        self.assertEqual((job["job_id"], job["task_of"], step, seconds), ("j_task_2", "j", "remote_fallback", 42.0))
        self.assertEqual(record.call_args.kwargs, {"ok": False, "reason": "not_applied", "ran_on": "Mac"})

    def test_a_remote_round_trip_keeps_the_helpers_timing(self):
        with patch("orchestrator.step_timings.record") as record:
            worker.record_remote_time({"job_id": "j"}, 1, {"machine": "Mac", "seconds": 90, "build_ok": True, "test_ok": True,
                                                         "timing": {"setup": 10, "run": 70, "hand_back": 4}})
        self.assertEqual(record.call_args.kwargs, {"ok": True, "ran_on": "Mac", "remote_setup": 10, "remote_run": 70, "remote_hand_back": 4})
