"""python -m geosignals.backtest [--since YYYY-MM-DD]

Replays the numeric lines over past data. Past news is not available, so this
tests only the number half of each rule: "urgent" here means the number reached
its urgent line, which is necessary but not enough for a real Urgent.
"""

import argparse
import sys
from bisect import bisect_left, bisect_right, insort
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

from . import sources
from .cli import ROOT, load
from .rules import Series, crossed, percent_lower

QUIET_DAYS = 30       # a new episode starts only after this long below the line
BACKGROUND_QUIET_DAYS = 62  # so monthly numbers in a row count once
AHEAD = 126           # trading days, about six months
FALL = -10.0          # percent
HIGH_RANK = 90        # a background number is "unusually high" above this percent of its past
MIN_PAST_YEARS = 5
# Spot Brent goes back to 1987; the daily program uses futures, which start in 2007.
LONG_SOURCE = {"oil": "fred:DCOILBRENTEU"}


def measure_all(series: Series, kind: str, days: int = 0) -> Series:
    """rules.measure for every day, using only data known on that day."""
    if kind == "level":
        return list(series)
    dates = [d for d, _ in series]
    out = []
    for d, value in series:
        i = bisect_right(dates, d - timedelta(days=days)) - 1
        if i < 0:
            continue
        base = series[i][1]
        out.append((d, round(value - base if kind == "change" else (value / base - 1) * 100, 6)))
    return out


def episodes(hits: list[date], quiet_days: int = QUIET_DAYS) -> list[date]:
    """First day of each run of hits; short dips below the line don't restart it."""
    starts, last = [], None
    for d in hits:
        if last is None or (d - last).days > quiet_days:
            starts.append(d)
        last = d
    return starts


def rank_all(series: Series, years: int, published_after: int = 0) -> Series:
    """Per value: the percent of its own past `years` that was lower, using no later
    values, and dated to the day it became public."""
    window, past, start, out = timedelta(days=round(365.25 * years)), [], 0, []
    for d, value in series:
        insort(past, value)
        while series[start][0] < d - window:
            del past[bisect_left(past, series[start][1])]
            start += 1
        if (d - series[0][0]).days >= 365.25 * MIN_PAST_YEARS:
            out.append((d + timedelta(days=published_after), percent_lower(past, value)))
    return out


def worst_ahead(stocks: Series, ahead: int = AHEAD) -> Series:
    """Per day: the worst percent change to any close in the next `ahead` trading days."""
    values = [v for _, v in stocks]
    return [(stocks[i][0], (min(values[i + 1:i + 1 + ahead]) / values[i] - 1) * 100)
            for i in range(len(stocks) - ahead)]


def followed_by_fall(starts: list[date], worst: Series) -> tuple[int, int]:
    """(episodes followed by a fall, episodes with a full window to judge)."""
    dates = [d for d, _ in worst]
    found = [worst[i][1] for i in (bisect_left(dates, d) for d in starts) if i < len(worst)]
    return sum(w <= FALL for w in found), len(found)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="geosignals.backtest")
    parser.add_argument("--since", type=date.fromisoformat, default=date(2000, 1, 1))
    since = parser.parse_args(argv).since
    today = date.today()
    signals = {id: s for id, s in load(ROOT / "signals.toml")["signals"].items() if s["kind"] != "manual"}

    early = since - timedelta(days=60)
    with ThreadPoolExecutor() as pool:
        jobs = {id: pool.submit(sources.fetch, LONG_SOURCE.get(id, s["source"]), today, early)
                for id, s in signals.items()}
        stocks_job = pool.submit(sources.fetch, "fred:NASDAQCOM", today, early)
    stocks = [p for p in stocks_job.result() if p[0] >= since]
    worst = worst_ahead(stocks)
    falls = sum(w <= FALL for _, w in worst)

    print(f"Backtest from {since} to {today}. Numbers only: past news is not included.")
    print(f"Fall = Nasdaq closing {-FALL:.0f}% or more lower within about six months.")
    print(f"On any ordinary day since then, a fall followed {falls / len(worst):.0%} of the time.\n")
    failed = []
    urgent_days = Counter()
    for id, s in signals.items():
        try:
            series = jobs[id].result()
        except (OSError, ValueError, KeyError) as error:
            failed.append(id)
            print(f"{s['name']}: could not fetch ({error})\n")
            continue
        m = [(d, v) for d, v in measure_all(series, s["kind"], s.get("days", 0)) if d >= since]
        years = (m[-1][0] - m[0][0]).days / 365.25
        own = [w for d, w in worst if d >= m[0][0]]
        print(f"{s['name']} ({s['measure']}), from {m[0][0]}")
        for label in ("rising", "urgent"):
            hits = [d for d, v in m if crossed(v, s[label], s["urgent"] < s["rising"])]
            starts = episodes(hits)
            hit, judged = followed_by_fall(starts, worst)
            print(f"  {label:6} {s['format'].format(s[label]):>13}: {len(hits) / len(m):4.0%} of days, "
                  f"{len(starts)} episodes ({len(starts) / years:.1f} a year); "
                  f"fall followed {hit} of {judged}"
                  + (f", ordinary days {sum(w <= FALL for w in own) / len(own):.0%}" if own else ""))
            if label == "urgent":
                urgent_days.update(hits)
                print("         started: " + (", ".join(f"{d:%Y-%m}" for d in starts) or "never"))
        print()
    background = load(ROOT / "signals.toml")["background"]
    print(f"Background numbers, when above {HIGH_RANK}% of their own past {background['years']} years:")
    long_ago = early - timedelta(days=round(365.25 * background["years"]))
    with ThreadPoolExecutor() as pool:
        jobs = {id: pool.submit(sources.fetch, item["source"], today, long_ago)
                for id, item in background["items"].items()}
    for id, item in background["items"].items():
        try:
            series = jobs[id].result()
        except (OSError, ValueError, KeyError) as error:
            failed.append(id)
            print(f"  {item['name']}: could not fetch ({error})")
            continue
        ranks = [p for p in rank_all(series, background["years"], item["published_after"]) if p[0] >= since]
        starts = episodes([d for d, rank in ranks if rank >= HIGH_RANK], BACKGROUND_QUIET_DAYS)
        hit, judged = followed_by_fall(starts, worst)
        own = [w for d, w in worst if d >= ranks[0][0]]
        print(f"  {item['name']}, from {ranks[0][0]}: {len(starts)} episodes; fall followed {hit} of {judged}, "
              f"ordinary days {sum(w <= FALL for w in own) / len(own):.0%}")
        print("    started: " + (", ".join(f"{d:%Y-%m}" for d in starts) or "never"))
    print()
    for n in (2, 3):
        days = sorted(d for d, count in urgent_days.items() if count >= n)
        print(f"{n}+ numbers past urgent on the same day: {len(days)} days; started "
              + (", ".join(f"{d:%Y-%m}" for d in episodes(days)) or "never"))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
