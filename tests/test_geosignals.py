import json
import tempfile
import unittest
import urllib.error
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

from geosignals import cli, sources
from geosignals.rules import (CALM, RISING, UNKNOWN, URGENT, Background, Fall, Reading, evaluate,
                               measure)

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
    def fetch(self, source, today, since=None):
        if source == "fred:DGS10":
            raise OSError("down")
        return [(today - timedelta(days=d), 50.0) for d in range(60, -1, -1)]

    def test_broken_feed_does_not_stop_the_rest(self):
        results, errors = cli.run(CONFIG, {}, TODAY, self.fetch)
        self.assertEqual(len(results), 9)
        self.assertEqual(set(errors), {"debt", "israel.bond_gap"})  # both use DGS10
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

    def test_gap_check_lifts_israel_to_rising_but_never_urgent(self):
        def fetch(source, today, since=None):
            if source == "fred:IRLTLT01ILM156N":
                return [(date(2026, m, 1), 4.0 if m < 11 else 4.6) for m in range(6, 12)]
            return self.fetch("x", today) if source != "fred:DGS10" else [
                (date(2026, m, d), 5.0) for m in range(6, 13) for d in (1, 15)]
        results, errors = cli.run(CONFIG, {}, TODAY, fetch)
        israel = {r.id: r for r in results}["israel"]
        self.assertEqual((errors, israel.status), ({}, RISING))
        self.assertEqual(israel.checks[0].text, "+0.60 points (gap now -0.40 points)")
        old, _ = cli.run(CONFIG, {}, TODAY + timedelta(days=120), fetch)
        self.assertEqual({r.id: r for r in old}["israel"].checks, ())

    def test_rating_check(self):
        for rating, expected in ((1, CALM), (2, RISING)):
            news = {"israel": {"level": "none", "date": TODAY, "rating": rating}}
            results, _ = cli.run(CONFIG, news, TODAY, self.fetch)
            self.assertEqual({r.id: r.status for r in results}["israel"], expected)

    def test_falls(self):
        def fetch(source, today, since=None):
            if source == "fred:SP500":
                raise OSError("down")
            last = 80.0 if source == "fred:NASDAQCOM" else 95.0
            return [(TODAY - timedelta(days=380), 500.0),  # older than a year: ignored
                    (TODAY - timedelta(days=90), 100.0), (TODAY, last)]
        falls, errors = cli.read_falls(CONFIG["stocks"], TODAY, fetch)
        self.assertEqual({k: f.step for k, f in falls.items()}, {"nasdaq": 20, "ta125": 0})
        self.assertEqual(list(errors), ["sp500"])
        text = cli.report(CONFIG, [], errors, {"fall:nasdaq": "10%"}, TODAY, falls)
        self.assertIn("Nasdaq fall step: 10% -> 20%", text)
        self.assertIn("The 20% rule applies", text)
        self.assertIn("incomplete", text)
        _, late = cli.read_falls(CONFIG["stocks"], TODAY + timedelta(days=6), fetch)
        self.assertEqual(len(late), 3)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "history.csv"
            cli.save_history(path, [], [], TODAY, falls)
            cli.save_history(path, cli.load_history(path), [], TODAY, {})
            self.assertEqual(cli.previous_statuses(cli.load_history(path), TODAY + timedelta(days=1)),
                             {"fall:nasdaq": "20%", "fall:ta125": "None"})

    def test_background_is_information_only(self):
        def fetch(source, today, since=None):
            if source == "fred:VIXCLS":
                raise OSError("down")
            return [(TODAY - timedelta(days=200 - i), float(i)) for i in range(100)]
        found, errors = cli.read_background(CONFIG["background"], TODAY, fetch)
        self.assertEqual(list(errors), ["vix"])
        self.assertEqual((found["stress"].rank, found["stress"].stale), (99, True))
        text = "\n".join(cli.background_lines(CONFIG["background"], found, errors))
        self.assertIn("could not fetch", text)
        self.assertIn("OLD", text)
        data = json.loads(cli.as_json(CONFIG, [], {}, {}, TODAY, {}, found, errors))
        self.assertEqual(data["errors"], {})
        self.assertEqual([b["id"] for b in data["background"] if b["error"]], ["vix"])

    def test_chart_points(self):
        results, _ = cli.run(CONFIG, {"ai": {"level": "none", "date": TODAY, "value": 0}}, TODAY, self.fetch)
        fall = Fall(11.25649, 100.0, TODAY, TODAY, 10)
        points = cli.chart_points(CONFIG["signals"], results, {"nasdaq": fall}, {"vix": Background(16.82, TODAY, 47, False)})
        numeric = {id for id, s in CONFIG["signals"].items() if s["kind"] != "manual"}
        self.assertEqual(set(points), numeric - {"debt"} | {"fall_nasdaq", "bg_vix"})  # debt's feed is down
        self.assertEqual(points["fall_nasdaq"], ["2027-01-01", -11.256])

    def test_gpr_feed(self):
        text = ("month,country,country_code,share_recent,share_historical\n"
                "1984-12,Israel,ISR,,1.0\n2026-10,Israel,ISR,1.3,1.2\n"
                "2026-11,Israel,ISR,0.9,0.8\n2026-11,Italy,ITA,5.0,5.0\n")
        with mock.patch.object(sources, "_get", return_value=text):
            self.assertEqual(sources.fetch("gpr:ISR", TODAY, date(2026, 11, 1)), [(date(2026, 11, 1), 0.9)])


if __name__ == "__main__":
    unittest.main()
