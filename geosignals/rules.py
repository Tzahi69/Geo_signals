"""The playbook's rules. Pure functions: no network, no files, no clock."""

from bisect import bisect_left
from dataclasses import dataclass, replace
from datetime import date, timedelta

CALM, RISING, URGENT, UNKNOWN = "Calm", "Rising", "Urgent", "Unknown"
NEWS_LEVELS = ("none", "important", "serious")

Series = list[tuple[date, float]]  # oldest first


@dataclass(frozen=True)
class Reading:
    value: float
    asof: date
    text: str
    stale: bool = False
    latest: str | None = None  # the underlying value, when `text` is a change


@dataclass(frozen=True)
class Check:
    """A slower, supporting number."""
    id: str
    name: str
    text: str
    asof: date
    past_line: bool


@dataclass(frozen=True)
class Fall:
    """How far an index is below its highest close of the past year."""
    percent: float
    high: float
    high_date: date
    asof: date
    step: int  # 0, or the playbook step reached: 10, 20 or 30


@dataclass(frozen=True)
class Background:
    """A number for context only. It has no line and never touches a status."""
    value: float
    asof: date
    rank: int  # percent of the past values that were lower
    stale: bool


@dataclass(frozen=True)
class Result:
    id: str
    status: str
    reading: Reading | None
    news_level: str
    why: str
    checks: tuple[Check, ...] = ()


def measure(series: Series, kind: str, days: int = 0) -> tuple[float, date] | None:
    """Latest level, or its change since the last observation at least `days` ago."""
    if not series:
        return None
    asof, latest = series[-1]
    if kind == "level":
        return latest, asof
    cutoff = asof - timedelta(days=days)
    earlier = [v for d, v in series if d <= cutoff]
    if not earlier:
        return None
    base = earlier[-1]
    if kind == "change":
        # Rounded so that 4.25 - 4.00 style float noise can't miss a line.
        return round(latest - base, 6), asof
    if kind == "pct":
        return round((latest / base - 1) * 100, 6), asof
    raise ValueError(f"unknown kind: {kind}")


def crossed(value: float, line: float, lower_is_worse: bool) -> bool:
    return value <= line if lower_is_worse else value >= line


def evaluate(id: str, rising: float, urgent: float, reading: Reading | None,
             news_level: str) -> Result:
    """Urgent needs serious news AND a fresh number past the urgent line."""
    if news_level not in NEWS_LEVELS:
        raise ValueError(f"{id}: news level must be one of {NEWS_LEVELS}, got {news_level!r}")
    has_news = news_level != "none"

    def result(status, why):
        return Result(id, status, reading, news_level, why)

    if reading is None:
        if has_news:
            return result(RISING, f"{news_level} news; no number to check it against")
        return result(UNKNOWN, "no number available")

    lower = urgent < rising
    past_rising = crossed(reading.value, rising, lower)
    past_urgent = crossed(reading.value, urgent, lower)

    if past_urgent and news_level == "serious" and not reading.stale:
        return result(URGENT, "serious news, confirmed by the number")
    if past_urgent:
        if reading.stale and news_level == "serious":
            return result(RISING, "serious news, but the number is too old to confirm it")
        return result(RISING, "number past its urgent line, without serious news")
    if past_rising:
        return result(RISING, "number past its rising line" + (f", and {news_level} news" if has_news else ""))
    if has_news:
        return result(RISING, f"{news_level} news; the number does not confirm it")
    if reading.stale:
        return result(UNKNOWN, "the last number is too old")
    return result(CALM, "no important news and a normal number")


def with_checks(result: Result, checks: list[Check]) -> Result:
    """A check past its line lifts Calm or Unknown to Rising, never to Urgent."""
    past = [c.name for c in checks if c.past_line]
    if past and result.status in (CALM, UNKNOWN):
        result = replace(result, status=RISING, why="slower check past its line: " + ", ".join(past))
    return replace(result, checks=tuple(checks))


def monthly_gap(first: Series, second: Series) -> Series:
    """First (monthly) minus the average of second over the same month."""
    months: dict[date, list[float]] = {}
    for d, v in second:
        months.setdefault(d.replace(day=1), []).append(v)
    return [(d, v - sum(months[m]) / len(months[m]))
            for d, v in first if (m := d.replace(day=1)) in months]


def percent_lower(past: list[float], value: float) -> int:
    """Percent of past values below this one. past must be sorted."""
    return round(100 * bisect_left(past, value) / len(past))


def fall_from_high(series: Series, high_days: int, steps: list[int]) -> Fall:
    asof, latest = series[-1]
    high_date, high = max((p for p in series if p[0] >= asof - timedelta(days=high_days)),
                          key=lambda p: p[1])
    percent = round((1 - latest / high) * 100, 6)
    return Fall(percent, high, high_date, asof, max((s for s in steps if percent >= s), default=0))
