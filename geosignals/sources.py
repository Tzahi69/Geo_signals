"""Free data feeds. Each returns a dated series, oldest first."""

import csv
import io
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone

from .rules import Series

LOOKBACK_DAYS = 75  # enough for a one-month change across holidays
RATE_LIMIT_WAITS = (5, 15)  # seconds
GPR = "https://raw.githubusercontent.com/datasets/geopolitical-risk-index/main/data/"
_one_at_a_time = threading.Lock()


def _get(url: str, client: str | None = None) -> str:
    """client None sends Python's default name. FRED needs that; Yahoo refuses it."""
    request = urllib.request.Request(url, headers={"User-Agent": client} if client else {})
    with urllib.request.urlopen(request, timeout=20) as response:
        return response.read().decode("utf-8-sig")


def _get_patiently(url: str, waits=RATE_LIMIT_WAITS) -> str:
    """For Yahoo: one request at a time, waiting when it says 429 Too Many Requests."""
    with _one_at_a_time:
        for wait in waits:
            try:
                return _get(url, "geosignals/1.0")
            except urllib.error.HTTPError as error:
                if error.code != 429:
                    raise
                time.sleep(wait)
        return _get(url, "geosignals/1.0")


def parse_csv(text: str, date_column: str | None, value_column: str,
              only: tuple[str, str] | None = None) -> Series:
    """date_column None means the first column. Blank and '.' cells are gaps.

    A month like 2026-11 becomes its first day. only=(column, value) keeps matching rows.
    """
    reader = csv.DictReader(io.StringIO(text))
    fields = reader.fieldnames or []
    date_column = date_column or (fields[0] if fields else "")
    if date_column not in fields or value_column not in fields:
        raise ValueError(f"unexpected columns: {fields[:8]}")
    return sorted(
        (date.fromisoformat((row[date_column] + "-01")[:10]), float(row[value_column]))
        for row in reader
        if row[value_column] not in ("", ".", "NaN", None)
        and (only is None or row[only[0]] == only[1])
    )


def parse_yahoo(text: str) -> Series:
    result = json.loads(text)["chart"]["result"][0]
    offset = result["meta"].get("gmtoffset", 0)
    closes = result["indicators"]["quote"][0]["close"]
    by_day = {
        datetime.fromtimestamp(stamp + offset, timezone.utc).date(): float(close)
        for stamp, close in zip(result["timestamp"], closes)
        if close is not None
    }
    return sorted(by_day.items())


def fetch(source: str, today: date, since: date | None = None) -> Series:
    feed, _, code = source.partition(":")
    since = since or today - timedelta(days=LOOKBACK_DAYS)
    start = since.isoformat()
    quoted = urllib.parse.quote(code)
    if feed == "fred":
        url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={quoted}&cosd={start}"
        return parse_csv(_get(url), None, code)
    if feed == "yahoo":
        first, last = (int(datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp())
                       for d in (since, today + timedelta(days=1)))
        url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{quoted}"
               f"?period1={first}&period2={last}&interval=1d")
        return parse_yahoo(_get_patiently(url))
    if feed == "boi":
        url = ("https://edge.boi.gov.il/FusionEdgeServer/sdmx/v2/data/dataflow/"
               f"BOI.STATISTICS/EXR/1.0/{quoted}?startperiod={start}&format=csv")
        return parse_csv(_get(url), "TIME_PERIOD", "OBS_VALUE")
    if feed == "gpr":  # "world", or a country code such as ISR
        if code == "world":
            series = parse_csv(_get(GPR + "recent.csv"), "month", "index")
        else:
            series = parse_csv(_get(GPR + "countries.csv"), "month", "share_recent", ("country_code", code))
        return [point for point in series if point[0] >= since]
    raise ValueError(f"unknown feed: {source}")
