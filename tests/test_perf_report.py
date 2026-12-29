import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from orchestrator import connection_log, perf_report

STATIC = Path(__file__).resolve().parents[1] / 'orchestrator/web/static'
NOW = 1_800_000_000.0


def req(path, ms, method='GET', at=NOW - 60, event='request'):
    return {'at': at, 'event': event, 'method': method, 'path': path, 'status': '200', 'ms': str(ms)}


class EndpointTests(unittest.TestCase):
    def test_ids_and_queries_are_folded_so_calls_to_one_endpoint_add_up(self):
        self.assertEqual(perf_report.endpoint('/api/jobs/20261226-090728-feature-1?x=1'), '/api/jobs/:id')
        self.assertEqual(perf_report.endpoint('/api/jobs/abc/runs'), '/api/jobs/:id/runs')
        self.assertEqual(perf_report.endpoint('/api/state'), '/api/state')


class EndpointReportTests(unittest.TestCase):
    def test_slowest_95th_percentile_first_with_median_and_max(self):
        rows = [req('/api/fast', 10)] * 6 + [req('/api/slow', ms) for ms in (100, 200, 300, 400, 5000, 6000)]
        out = perf_report.endpoints(rows)
        self.assertEqual([r['path'] for r in out], ['/api/slow', '/api/fast'])
        slow = out[0]
        self.assertEqual((slow['n'], slow['max_ms']), (6, 6000))
        self.assertEqual(slow['p50_ms'], 400)

    def test_polling_preflights_and_writes_do_not_make_everything_look_fast(self):
        rows = ([req('/api/runs/abc/output', 0)] * 50 + [req('/api/client-log', 0, method='POST')] * 50
                + [req('/api/state', 0, method='OPTIONS')] * 50 + [req('/api/state', 900)] * 6)
        out = perf_report.endpoints(rows)
        self.assertEqual([r['path'] for r in out], ['/api/state'])
        self.assertEqual(out[0]['p50_ms'], 900)

    def test_an_endpoint_seen_only_a_few_times_is_not_ranked(self):
        self.assertEqual(perf_report.endpoints([req('/api/rare', 9000)] * (perf_report.MIN_SAMPLES - 1)), [])

    def test_bad_values_are_skipped_not_fatal(self):
        rows = [req('/api/state', 'oops')] * 3 + [req('/api/state', -5)] * 3 + [req('/api/state', 40)] * 6
        self.assertEqual(perf_report.endpoints(rows)[0]['n'], 6)


class PageReportTests(unittest.TestCase):
    def test_pages_say_what_they_usually_waited_on(self):
        entries = [{'event': 'page_switch', 'page': 'inbox', 'ms': ms, 'slow_path': 'inbox'} for ms in (900, 1100, 1300, 4000, 5000)]
        entries += [{'event': 'page_switch', 'page': 'home', 'ms': 80}] * 5
        out = perf_report.pages(entries)
        self.assertEqual([r['page'] for r in out], ['inbox', 'home'])
        self.assertEqual(out[0]['usually_waiting_on'], 'inbox')
        self.assertEqual(out[1]['usually_waiting_on'], '')

    def test_opening_the_app_is_reported_apart_from_switching_pages(self):
        entries = [{'event': 'page_load', 'page': 'home', 'ms': 3000}] * 5 + [{'event': 'page_switch', 'page': 'home', 'ms': 90}] * 5
        self.assertEqual({r['page'] for r in perf_report.pages(entries)}, {'home (opening the app)', 'home'})


class ReportFromLogsTests(unittest.TestCase):
    def write(self, folder: Path, name: str, rows):
        (folder / name).write_text('\n'.join(json.dumps(r) for r in rows) + '\n')

    def test_only_the_window_counts_and_the_summary_ignores_polling(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            self.write(folder, 'requests.jsonl',
                       [req('/api/state', 5000, at=NOW - 3 * 86400)] * 10          # too old
                       + [req('/api/runs/x/output', 0)] * 500                      # polling
                       + [req('/api/state', 200)] * 6)
            self.write(folder, 'client.jsonl', [])
            with mock.patch.object(connection_log, 'logs_dir', return_value=folder):
                data = perf_report.report(hours=24, now=NOW)
        self.assertEqual(data['api_samples'], 6)
        self.assertEqual(data['api_p50_ms'], 200)
        self.assertEqual(len(data['endpoints']), 1)

    def test_missing_logs_give_an_empty_report_and_readable_text(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(connection_log, 'logs_dir', return_value=Path(tmp)):
            data = perf_report.report(now=NOW)
        self.assertEqual((data['api_samples'], data['endpoints'], data['pages']), (0, [], []))
        self.assertIn('No API calls logged', perf_report.render(data))

    def test_a_huge_log_is_read_from_its_end_and_its_cut_first_line_is_dropped(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'requests.jsonl'
            path.write_text('\n'.join(json.dumps(req('/api/state', 1, at=NOW - i)) for i in range(2000)) + '\n')
            entries = perf_report.read_entries(path, since=0, max_bytes=20_000)
        self.assertTrue(0 < len(entries) < 2000)
        self.assertTrue(all(e['path'] == '/api/state' for e in entries))

    def test_text_report_ranks_what_is_slow(self):
        data = {'hours': 24, 'api_samples': 6, 'api_p50_ms': 5, 'api_p95_ms': 900,
                'endpoints': [{'path': '/api/inbox', 'n': 9, 'p50_ms': 1400, 'p95_ms': 3900, 'max_ms': 5000}],
                'pages': [{'page': 'inbox', 'n': 7, 'p50_ms': 1500, 'p95_ms': 4000, 'max_ms': 5000, 'usually_waiting_on': 'inbox'}]}
        text = perf_report.render(data)
        self.assertIn('/api/inbox', text)
        self.assertIn('usually waiting on', text)
        self.assertIn('3900', text)


class ClientTimingsKeptSafelyTests(unittest.TestCase):
    def keep(self, event):
        with tempfile.TemporaryDirectory() as tmp:
            log = connection_log.AuditLog(Path(tmp) / 'client.jsonl')
            connection_log.record_client_events(log, [event], 'someone', '1.2.3.4')
            return json.loads((Path(tmp) / 'client.jsonl').read_text().splitlines()[0])

    def test_a_page_timing_keeps_numbers_and_short_names_only(self):
        kept = self.keep({'kind': 'page_switch', 'page': 'inbox' * 50, 'ms': '1234.7', 'calls': 5, 'slow_path': 'inbox',
                          'slow_ms': 900, 'error': 'secret token abc', 'ua': 'x', 'path': '/api/state?token=abc'})
        self.assertEqual(kept['event'], 'page_switch')
        self.assertEqual((kept['ms'], kept['calls'], kept['slow_ms']), ('1234', '5', '900'))  # the log stores values as text
        self.assertEqual(len(kept['page']), 80)
        for dropped in ('error', 'ua', 'path'):
            self.assertNotIn(dropped, kept)

    def test_nonsense_numbers_are_dropped(self):
        kept = self.keep({'kind': 'page_load', 'page': 'home', 'ms': 'fast', 'ttfb_ms': -1, 'kb': 10 ** 12, 'calls': None})
        for key in ('ms', 'ttfb_ms', 'kb', 'calls'):
            self.assertNotIn(key, kept)

    def test_other_events_are_kept_as_before(self):
        kept = self.keep({'kind': 'fetch_failed', 'path': '/api/state', 'ms': 'x', 'error': 'boom'})
        self.assertEqual((kept['path'], kept['error'], kept['ms']), ('/api/state', 'boom', 'x'))


@unittest.skipUnless(shutil.which('node'), 'Node.js required')
class BrowserTimerTests(unittest.TestCase):
    def run_node(self, body: str):
        script = """
const assert = require('node:assert/strict');
globalThis.window = globalThis;
require(process.argv[1] + '/perf-log.js');
const P = globalThis.PerfLog;
let t = 0; const clock = () => t;
""" + body
        subprocess.run(['node', '-e', script, str(STATIC)], check=True, timeout=10)

    def test_a_switch_reports_the_wait_and_the_call_it_waited_on(self):
        self.run_node("""
const timer = P.create(clock);
t = 1000; timer.begin('inbox');
t = 1100; timer.call('jobs/abc?x=1', 40);
t = 1900; timer.call('inbox', 760);
t = 2000;
assert.deepEqual(timer.end(), { page: 'inbox', ms: 1000, calls: 2, slow_path: 'inbox', slow_ms: 760 });
assert.equal(timer.end(), null, 'reported once');
""")

    def test_ids_never_reach_the_report_and_calls_outside_a_switch_are_ignored(self):
        self.run_node("""
const timer = P.create(clock);
timer.call('jobs/x', 5);
timer.begin('job'); t = 10; timer.call('/api/jobs/20261226-feature-1/runs?token=abc', 8);
assert.equal(timer.end().slow_path, 'jobs/:id/runs');
assert.equal(P.endpoint('runs/abc/output'), 'runs/:id/output');
assert.equal(P.endpoint('state'), 'state');
""")

    def test_a_newer_switch_replaces_one_that_never_finished_and_a_failed_one_is_dropped(self):
        self.run_node("""
const timer = P.create(clock);
t = 0; timer.begin('a'); t = 500; timer.begin('b'); t = 600;
assert.deepEqual([timer.end().page, timer.end()], ['b', null]);
timer.begin('c'); timer.cancel();
assert.equal(timer.end(), null);
""")

    def test_load_timings_use_what_the_browser_has_and_survive_what_it_lacks(self):
        self.run_node("""
const perf = { getEntriesByType: (k) => ({
  navigation: [{ responseStart: 120.4, transferSize: 2048 }],
  paint: [{ name: 'first-paint', startTime: 300 }, { name: 'first-contentful-paint', startTime: 410.6 }],
  resource: [{ transferSize: 1024 * 100 }, { transferSize: 0 }],
}[k]) };
assert.deepEqual(P.loadTimings(perf), { ttfb_ms: 120, first_paint_ms: 411, kb: 102 });
assert.deepEqual(P.loadTimings({ getEntriesByType: () => { throw new Error('no'); } }), {});
assert.deepEqual(P.loadTimings({ getEntriesByType: () => [] }), {});
""")


class AppWiringTests(unittest.TestCase):
    def test_the_page_loads_the_timer_before_the_app_and_the_app_reports_both_kinds_of_wait(self):
        html = (STATIC / 'index.html').read_text()
        self.assertLess(html.index('perf-log.js'), html.index('src="app.js"'))
        app = (STATIC / 'app.js').read_text()
        for needle in ('pageTimer.begin(r.page)', 'pageTimer.end()', 'pageTimer.call(path,', '"page_load"', '"page_switch"', 'pageTimer.cancel()'):
            self.assertIn(needle, app)

    def test_the_server_summary_no_longer_reads_only_the_last_200_lines(self):
        server = (Path(__file__).resolve().parents[1] / 'orchestrator/web/server.py').read_text()
        self.assertNotIn('splitlines()[-200:]', server[server.index('def performance_metrics'):server.index('def analytics_overview')])
        self.assertIn('perf_report.report()', server)


class CommandTests(unittest.TestCase):
    def test_perf_command_prints_the_report(self):
        import io
        from contextlib import redirect_stdout
        from orchestrator import cli
        buf = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(connection_log, 'logs_dir', return_value=Path(tmp)), redirect_stdout(buf):
            code = cli.main(['perf', '--hours', '1'])
        self.assertEqual(code, 0)
        self.assertIn('Performance over the last 1 hours', buf.getvalue())


if __name__ == '__main__':
    unittest.main()
