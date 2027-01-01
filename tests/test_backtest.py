import unittest
from datetime import date, timedelta

from geosignals.backtest import episodes, followed_by_fall, measure_all, rank_all, worst_ahead
from geosignals.rules import measure

D = date(2020, 1, 1)


class Backtest(unittest.TestCase):
    def test_measure_all_matches_the_daily_rule(self):
        series = [(D + timedelta(days=i), 100 + (i * 37) % 11) for i in range(0, 90) if i % 7 < 5]
        for kind, days in (("level", 0), ("change", 30), ("pct", 7)):
            expected = [(r[1], r[0]) for i in range(len(series))
                        if (r := measure(series[:i + 1], kind, days))]
            self.assertEqual(measure_all(series, kind, days), expected)

    def test_episodes(self):
        hits = [D, D + timedelta(days=30), D + timedelta(days=61)]
        self.assertEqual(episodes(hits), [D, D + timedelta(days=61)])

    def test_falls_use_only_later_days_and_full_windows(self):
        stocks = [(D + timedelta(days=i), v) for i, v in enumerate([50, 100, 95, 89, 120, 121])]
        worst = worst_ahead(stocks, 2)
        self.assertEqual([round(w) for _, w in worst], [90, -11, -6, 35])
        self.assertEqual(followed_by_fall([d for d, _ in stocks], worst), (1, 4))

    def test_rank_uses_only_the_past_window_and_the_publication_date(self):
        series = [(D + timedelta(days=30 * i), float((i * 37) % 101)) for i in range(200)]
        ranks = rank_all(series, 10, 35)
        window = timedelta(days=round(3652.5))
        expected = []
        for i, (d, v) in enumerate(series):
            past = [x for e, x in series[:i + 1] if e >= d - window]
            if (d - D).days >= 365.25 * 5:
                expected.append((d + timedelta(days=35), round(100 * sum(x < v for x in past) / len(past))))
        self.assertEqual(ranks, expected)


if __name__ == "__main__":
    unittest.main()
