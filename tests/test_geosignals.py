import json
import tempfile
import unittest
import urllib.error
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

from geosignals import cli, sources
from geosignals.rules import CALM, RISING, UNKNOWN, URGENT, Reading, evaluate, measure

TODAY = date(2027, 1, 1)
CONFIG = cli.load(cli.ROOT / "signals.toml")


def status(value, news, rising=80, urgent=100, stale=False):
    reading = None if value is None else Reading(value, TODAY, str(value), stale)
    return evaluate("x", rising, urgent, reading, news).status


class Rules(unittest.TestCase):
    def test_status_table(self):
        for value, news, expected in [
            (70, "none", CALM), (70, "important", RISING), (70, "serious", RISING),
            (80, "none", RISING), (90, "serious", RISING),
            (100, "none", RISING), (100, "important", RISING), (100, "serious", URGENT),
        ]:
            with self.subTest(value=value, news=news):
                self.assertEqual(status(value, news), expected)

    def test_lower_is_worse(self):
        for value, expected in [(5, RISING), (-2.9, RISING), (-7, URGENT), (-9, URGENT)]:
            self.assertEqual(status(value, "serious", -3, -7), expected)
        self.assertEqual(status(-2.9, "none", -3, -7), CALM)
        self.assertEqual(status(-3, "none", -3, -7), RISING)

    def test_missing_or_old_number_is_never_calm_or_urgent(self):
        self.assertEqual(status(None, "none"), UNKNOWN)
        self.assertEqual(status(None, "serious"), RISING)
        self.assertEqual(status(70, "none", stale=True), UNKNOWN)
        self.assertEqual(status(120, "serious", stale=True), RISING)

    def test_bad_news_level(self):
        with self.assertRaises(ValueError):
            status(70, "Serious")

    def test_measure(self):
        series = [(date(2026, 11, 28), 4.0), (date(2026, 12, 2), 9.0), (date(2026, 12, 31), 4.25)]
        self.assertEqual(measure(series, "level"), (4.25, date(2026, 12, 31)))
        self.assertEqual(measure(series, "change", 30)[0], 0.25)  # 30 days back is Dec 1
        self.assertEqual(measure(series, "pct", 30)[0], 6.25)
        self.assertIsNone(measure(series[1:], "change", 30))
        self.assertIsNone(measure([], "level"))


class Sources(unittest.TestCase):
    def test_fred(self):
        text = "observation_date,DGS2\n2026-12-24,4.9\n2026-12-25,\n2026-12-28,.\n2026-12-29,4.95\n"
        self.assertEqual(sources.parse_csv(text, None, "DGS2"),
                         [(date(2026, 12, 24), 4.9), (date(2026, 12, 29), 4.95)])

    def test_error_page_is_rejected(self):
        with self.assertRaises(ValueError):
            sources.parse_csv("<html>blocked</html>", None, "DGS2")

    def test_yahoo(self):
        text = json.dumps({"chart": {"result": [{
            "meta": {"gmtoffset": -18000}, "timestamp": [1798693200, 1798779600],
            "indicators": {"quote": [{"close": [90.33, None]}]}}]}})
        self.assertEqual(sources.parse_yahoo(text), [(date(2026, 12, 31), 90.33)])

    def test_rate_limit_is_retried_but_other_errors_are_not(self):
        def error(code):
            return urllib.error.HTTPError("u", code, "", {}, None)
        with mock.patch.object(sources, "_get", side_effect=[error(429), "ok"]):
            self.assertEqual(sources._get_patiently("u", (0, 0)), "ok")
        with mock.patch.object(sources, "_get", side_effect=[error(404), "ok"]):
            with self.assertRaises(urllib.error.HTTPError):
                sources._get_patiently("u", (0, 0))


class Runs(unittest.TestCase):
    def fetch(self, source, today):
        if source == "fred:DGS10":
            raise OSError("down")
        return [(today - timedelta(days=d), 50.0) for d in range(60, -1, -1)]

    def test_broken_feed_does_not_stop_the_rest(self):
        results, errors = cli.run(CONFIG, {}, TODAY, self.fetch)
        self.assertEqual(len(results), 9)
        self.assertEqual(list(errors), ["debt"])
        self.assertIn("incomplete", cli.report(CONFIG, results, errors, {}, TODAY))

    def test_latest_value_is_reported_beside_a_change(self):
        results, _ = cli.run(CONFIG, {}, TODAY, self.fetch)
        readings = {r.id: r.reading for r in results}
        self.assertEqual((readings["israel"].text, readings["israel"].latest), ("+0.0%", "50.000"))
        self.assertIsNone(readings["oil"].latest)

    def test_manual_signal(self):
        for value, level, expected in [(0, "none", CALM), (1, "none", RISING),
                                       (2, "important", RISING), (2, "serious", URGENT)]:
            news = {"minerals": {"level": level, "date": TODAY, "value": value}}
            results, _ = cli.run(CONFIG, news, TODAY, self.fetch)
            self.assertEqual({r.id: r.status for r in results}["minerals"], expected)

    def test_news_expires(self):
        entry = {"level": "serious", "date": TODAY - timedelta(days=7)}
        self.assertEqual(cli.news_level(entry, TODAY, 7), "serious")
        self.assertEqual(cli.news_level(entry, TODAY + timedelta(days=1), 7), "none")

    def test_misspelled_news_signal(self):
        with self.assertRaises(ValueError):
            cli.run(CONFIG, {"oill": {}}, TODAY, self.fetch)

    def test_history_rerun_replaces_today_and_compares_with_earlier_day(self):
        results, _ = cli.run(CONFIG, {}, TODAY, self.fetch)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "history.csv"
            cli.save_history(path, [], results, TODAY - timedelta(days=3))
            cli.save_history(path, cli.load_history(path), results, TODAY)
            cli.save_history(path, cli.load_history(path), results, TODAY)
            history = cli.load_history(path)
        self.assertEqual(len(history), 18)
        before = cli.previous_statuses(history, TODAY)
        self.assertEqual(before, {r.id: r.status for r in results})
        before["oil"] = URGENT
        self.assertIn("Urgent -> Calm", cli.report(CONFIG, results, {}, before, TODAY))

    def test_failed_rerun_keeps_the_number_recorded_earlier_today(self):
        good = evaluate("oil", 80, 100, Reading(90, TODAY, "90"), "none")
        failed = evaluate("oil", 80, 100, None, "none")
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "history.csv"
            cli.save_history(path, [], [good], TODAY)
            cli.save_history(path, cli.load_history(path), [failed], TODAY)
            self.assertEqual(cli.load_history(path)[0]["value"], "90")

    def test_three_urgent_together(self):
        results = [evaluate(i, 1, 2, Reading(3, TODAY, "3"), "serious") for i in ("oil", "chips", "debt")]
        text = cli.report(CONFIG, results, {}, {}, TODAY)
        self.assertIn("pattern to fear most", text)
        self.assertIn("48 hours", text)


if __name__ == "__main__":
    unittest.main()
