"""The playbook's rules. Pure functions: no network, no files, no clock."""

from dataclasses import dataclass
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
class Result:
    id: str
    status: str
    reading: Reading | None
    news_level: str
    why: str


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
