"""Success metrics read back from Mixpanel (orchestrator/metric_readings.py). Only Mixpanel's answers are faked: the login goes
through the real connection, the numbers through the real store and the real metrics endpoint."""
import base64
import json
import tempfile
import threading
import time
import unittest
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from orchestrator import analytics, features, integrations, metric_readings as M

LOGIN = {"username": "orc.mp-service-account", "secret": "S3CRET", "project": "123", "region": "eu"}
INCOMPLETE = "2099-01-01T23:59:59+00:00"


class Mixpanel:
    """Answers the three questions asked of Mixpanel, and keeps what was asked."""

    def __init__(self, series=None, counts=None, fails=None):
        self.series, self.counts, self.fails, self.asked = series, counts or {}, fails or {}, []

    def __call__(self, url, headers=None, secrets=None, method="GET", body=None):
        parsed = urllib.parse.urlparse(url)
        path, query = parsed.path.removeprefix("/api/query/"), dict(urllib.parse.parse_qsl(parsed.query))
        self.asked.append((parsed.hostname, path, query, headers, method))
        if path in self.fails:
            raise self.fails[path]
        if path == "events/names":
            return ["app_open"]
        if path == "events":
            return {"data": {"series": [], "values": {e: n for e, n in self.counts.items() if e in json.loads(query["event"])}}}
        return {"series": self.series, "date_range": {"to_date": INCOMPLETE}}

    def paths(self):
        return [a[1] for a in self.asked]


class Folder(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.runtime = Path(tmp.name)
        (self.runtime / "config").mkdir()
        self.connect(LOGIN)
        features.create(self.runtime, "Snake")

    def connect(self, login):
        (self.runtime / "config" / "settings.json").write_text(json.dumps({"integrations": {"mixpanel": login} if login else {}}))

    def add(self, **kpi):
        return features.kpi_add(self.runtime, "snake", {"name": "Games finished", "event": "game_over", "target": 50, **kpi})

    def refresh(self, answers, now=None):
        with mock.patch.object(integrations, "http_json", answers):
            return M.refresh(self.runtime, now=now)

    def shown(self):
        with mock.patch.object(M, "refresh_soon"):
            return features.rollup(features.load(self.runtime), [])[0]["kpis"][0]


class ReadingTests(Folder):
    def test_a_metric_shows_its_reports_number_and_that_its_event_arrives(self):
        self.add(report="https://eu.mixpanel.com/project/123/view/9/app/insights#report-456")
        mix = Mixpanel(series={"Games finished": {"all": 42}}, counts={"game_over": {"2026-12-26": 5, "2026-12-27": 7}})
        self.assertEqual(self.shown()["reading"], {"source": "mixpanel", "state": "reading"})
        self.assertEqual(self.refresh(mix), 1)
        shown = self.shown()
        self.assertEqual((shown["status"]["state"], shown["status"]["latest"]["value"], shown["status"]["latest"]["source"]), ("behind", 42.0, "mixpanel"))
        self.assertEqual((shown["reading"]["state"], shown["reading"]["events"], shown["reading"]["days"]), ("receiving", 12, 7))
        host, _, query, headers, _ = mix.asked[-1]
        self.assertEqual((host, query["bookmark_id"], query["project_id"]), ("eu.mixpanel.com", "456", "123"))
        self.assertEqual(headers["Authorization"], "Basic " + base64.b64encode(b"orc.mp-service-account:S3CRET").decode())
        self.assertEqual({a[4] for a in mix.asked}, {"GET"}, "nothing is ever written to Mixpanel")
        self.assertNotIn("S3CRET", (self.runtime / "features.json").read_text())

    def test_an_event_that_never_arrives_is_said_and_no_number_is_made_up(self):
        self.add()
        mix = Mixpanel(counts={"other_event": {"2026-12-27": 9}})
        self.refresh(mix)
        self.assertEqual((self.shown()["reading"]["state"], self.shown()["status"]["state"]), ("no-events", "no-data"))
        self.assertEqual(mix.paths(), ["events"], "no report was chosen, so none is asked for")

    def test_it_is_read_every_few_hours_and_soon_after_a_failure_or_a_change(self):
        self.add(report="456")
        ok, now = Mixpanel(series={"a": {"all": 1}}), 1_798_000_000.0
        self.assertEqual(self.refresh(ok, now), 1)
        self.assertEqual(self.refresh(ok, now + M.STALE_SECONDS - 1), 0)
        self.assertEqual(self.refresh(ok, now + M.STALE_SECONDS), 1)
        down = Mixpanel(fails={"events": integrations.IntegrationError("Rate limited. Try again shortly.")})
        self.assertEqual(self.refresh(down, now + 2 * M.STALE_SECONDS), 1)
        self.assertEqual((self.shown()["reading"]["error"], self.shown()["status"]["latest"]["value"]), ("Rate limited. Try again shortly.", 1.0))
        self.assertEqual(down.paths(), ["events"], "a refusal isn't followed by more questions")
        self.assertEqual(self.refresh(ok, now + 2 * M.STALE_SECONDS + M.RETRY_SECONDS), 1)
        features.kpi_update(self.runtime, "snake", "games-finished", {"event": "game_finished"})
        self.assertEqual(self.refresh(ok, now + 2 * M.STALE_SECONDS + M.RETRY_SECONDS + 1), 1)
        self.connect({**LOGIN, "project": "999"})
        self.assertEqual(self.shown()["reading"]["state"], "reading", "another project's numbers aren't these")

    def test_one_reports_trouble_does_not_hide_the_others_events(self):
        self.add(report="456")
        self.refresh(Mixpanel(series={"a": {"all": 1}, "b": {"all": 2}}, counts={"game_over": {"2026-12-27": 3}}))
        self.assertEqual((self.shown()["reading"]["state"], self.shown()["reading"]["events"], self.shown()["status"]["state"]), ("error", 3, "no-data"))

    def test_a_day_keeps_one_reading_and_another_report_starts_again_but_typed_results_stay(self):
        self.add(report="456")
        features.kpi_measure(self.runtime, "snake", "games-finished", 30, "by hand", "keep")
        noon = datetime(2026, 12, 27, 12).timestamp()
        for value, at in ((40, noon), (44, noon + M.STALE_SECONDS), (60, noon + 86400)):
            self.refresh(Mixpanel(series={"a": {"all": value}}), at)
        self.assertEqual([m["value"] for m in features.load(self.runtime)[0]["kpis"][0]["measurements"]], [30, 44, 60])
        self.assertEqual((self.shown()["status"]["state"], self.shown()["status"]["trend"]), ("on-track", "better"))
        features.kpi_update(self.runtime, "snake", "games-finished", {"target": 70})
        self.assertEqual(len(features.load(self.runtime)[0]["kpis"][0]["measurements"]), 3)
        features.kpi_update(self.runtime, "snake", "games-finished", {"report": "789"})
        self.assertEqual([m["value"] for m in features.load(self.runtime)[0]["kpis"][0]["measurements"]], [30])
        features.kpi_update(self.runtime, "snake", "games-finished", {"report": ""})
        self.assertNotIn("report", features.load(self.runtime)[0]["kpis"][0])

    def test_an_edit_made_while_mixpanel_answers_is_kept(self):
        self.add(report="456")
        mix = Mixpanel(series={"a": {"all": 1}})
        def slow(url, *a, **k):
            features.kpi_update(self.runtime, "snake", "games-finished", {"report": "789", "target": 5})
            return mix(url, *a, **k)
        self.refresh(slow)
        kpi = features.load(self.runtime)[0]["kpis"][0]
        self.assertEqual((kpi["report"], kpi["target"], kpi["measurements"]), ("789", 5.0, []))

    def test_looking_at_the_metrics_starts_one_reading_in_the_background(self):
        self.add(report="456")
        go, mix = threading.Event(), Mixpanel(series={"a": {"all": 8}})
        def waits(url, *a, **k):
            go.wait(5)
            return mix(url, *a, **k)
        with mock.patch.object(integrations, "http_json", waits):
            for _ in range(3):
                features.rollup(features.load(self.runtime), [])   # never waits for Mixpanel
            self.assertEqual(mix.asked, [])
            go.set()
            for _ in range(100):
                if self.shown()["status"]["latest"]:
                    break
                time.sleep(0.05)
        self.assertEqual((self.shown()["status"]["latest"]["value"], mix.paths()), (8.0, ["events", "insights"]))

    def test_without_the_login_nothing_is_asked_and_nothing_is_claimed(self):
        self.connect(None)
        self.add(report="456")
        mix = Mixpanel()
        self.assertEqual((self.refresh(mix), mix.asked, self.shown()["reading"]), (0, [], {}))


class ReportTests(unittest.TestCase):
    def value(self, series, end=INCOMPLETE, now=None):
        with mock.patch.object(integrations, "http_json", return_value={"series": series, "date_range": {"to_date": end}}):
            return integrations.Mixpanel(LOGIN).report_value("1", now)

    def test_the_one_number_a_report_shows(self):
        weeks = {"2026-12-07T00:00:00-08:00": 10, "2026-12-14T00:00:00-08:00": 20, "2026-12-21T00:00:00-08:00": 3}
        self.assertEqual(self.value({"Games": {"all": 7}}), 7)
        self.assertEqual(self.value({"Games": {"$overall": {"all": 9}, "iPhone": {"all": 4}}}), 9)
        self.assertEqual(self.value({"Games": weeks}), 20, "this week is still counting")
        self.assertEqual(self.value({"Games": weeks}, "2026-12-27T23:59:59-08:00", datetime(2026, 12, 29, tzinfo=timezone.utc)), 3)
        self.assertEqual(self.value({"Games": {"2026-12-27": 3}}), 3)

    def test_a_report_without_one_number_is_refused(self):
        for series, says in (({"A": {"all": 1}, "B": {"all": 2}}, "more than one"), ({}, "no number"), (None, "no number"), ({"A": {}}, "no number"), ({"A": {"all": None}}, "no number")):
            with self.subTest(series), self.assertRaisesRegex(integrations.IntegrationError, says):
                self.value(series)

    def test_a_report_is_given_by_its_link_or_number(self):
        for given in ("456", "https://mixpanel.com/project/1/view/2/app/insights/?report-456", "https://mixpanel.com/s#report/456", "https://mixpanel.com/project/1/app/boards#id=3&report=456"):
            self.assertEqual(analytics.report_id(given), "456", given)
        self.assertEqual(analytics.report_id(""), "")
        with self.assertRaisesRegex(analytics.AnalyticsError, "saved Mixpanel report"):
            analytics.report_id("https://mixpanel.com/project/1")


class LoginTests(unittest.TestCase):
    def test_connecting_asks_mixpanel_first_and_explains_a_refusal(self):
        mix = Mixpanel()
        with mock.patch.object(integrations, "http_json", mix):
            saved, who = integrations.connect("mixpanel", {**LOGIN, "region": ""})
        self.assertEqual((who, mix.asked[0][0], mix.paths()), ("Project 123 (US)", "mixpanel.com", ["events/names"]))
        self.assertEqual(saved["secret"], "S3CRET")
        refused = Mixpanel(fails={"events/names": integrations.IntegrationError("The service answered 402.")})
        with mock.patch.object(integrations, "http_json", refused), self.assertRaisesRegex(integrations.IntegrationError, "your plan includes the Query API"):
            integrations.connect("mixpanel", LOGIN)
        for wrong, says in (({"project": "abc"}, "must be a number"), ({"region": "mars"}, "us, eu or in")):
            with self.assertRaisesRegex(integrations.IntegrationError, says):
                integrations.connect("mixpanel", {**LOGIN, **wrong})

    def test_the_catalog_never_holds_the_secret_and_does_not_offer_it_for_jobs(self):
        row = next(p for p in integrations.public_catalog({"mixpanel": LOGIN}) if p["id"] == "mixpanel")
        self.assertNotIn("S3CRET", json.dumps(row))
        self.assertEqual((row["connected"], row["summary"], row["importable"], row["searchable"]), (True, "Project 123 (EU)", False, False))


if __name__ == "__main__":
    unittest.main()
