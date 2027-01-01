"""python -m geosignals [--json] [--dry-run] [--news FILE]"""

import argparse
import csv
import json
import sys
import tomllib
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path

from . import sources
from .rules import CALM, RISING, UNKNOWN, URGENT, Reading, Result, evaluate, measure

ROOT = Path(__file__).resolve().parent.parent
HISTORY_FIELDS = ["date", "signal", "status", "value", "asof", "news"]
ORDER = {URGENT: 0, RISING: 1, UNKNOWN: 2, CALM: 3}
POTS = {"both": "both pots", "short": "the 1-2 year pot", "long": "the 3-7 year pot"}


def load(path: Path) -> dict:
    with path.open("rb") as handle:
        return tomllib.load(handle)


def news_level(entry: dict, today: date, valid_days: int) -> str:
    level = entry.get("level", "none")
    if level == "none":
        return level
    if "date" not in entry:
        raise ValueError("a news entry with a level needs a date")
    return level if 0 <= (today - entry["date"]).days <= valid_days else "none"


def read_signal(signal: dict, entry: dict, today: date, fetch) -> Reading | None:
    if signal["kind"] == "manual":
        if "value" not in entry:
            return None
        value = entry["value"]
        return Reading(value, entry["date"], signal["labels"][value])
    series = [point for point in fetch(signal["source"], today) if point[0] <= today]
    found = measure(series, signal["kind"], signal.get("days", 0))
    if found is None:
        return None
    value, asof = found
    stale = (today - asof).days > signal["max_age_days"]
    latest = signal["latest_format"].format(series[-1][1]) if "latest_format" in signal else None
    return Reading(value, asof, signal["format"].format(value), stale, latest)


def run(config: dict, news: dict, today: date, fetch=sources.fetch):
    """Returns (results, errors). One broken feed never stops the others."""
    unknown = set(news) - set(config["signals"])
    if unknown:
        raise ValueError(f"news.toml names unknown signals: {sorted(unknown)}")
    signals = config["signals"]
    results, errors = [], {}
    with ThreadPoolExecutor() as pool:
        readings = {id: pool.submit(read_signal, signal, news.get(id, {}), today, fetch)
                    for id, signal in signals.items()}
    for id, signal in signals.items():
        entry = news.get(id, {})
        level = news_level(entry, today, config["settings"]["news_valid_days"])
        try:
            reading = readings[id].result()
        except (OSError, ValueError, KeyError, IndexError, TypeError) as error:
            reading, errors[id] = None, f"{type(error).__name__}: {error}"
        results.append(evaluate(id, signal["rising"], signal["urgent"], reading, level))
    return results, errors


def load_history(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def previous_statuses(history: list[dict], today: date) -> dict[str, str]:
    """Statuses from the last day recorded before today."""
    days = {row["date"] for row in history if row["date"] < today.isoformat()}
    return {r["signal"]: r["status"] for r in history if days and r["date"] == max(days)}


def save_history(path: Path, history: list[dict], results: list[Result], today: date) -> None:
    """Running twice in a day replaces that day's rows, but never a number with a gap."""
    rows = [row for row in history if row["date"] != today.isoformat()]
    recorded = {row["signal"]: row for row in history
                if row["date"] == today.isoformat() and row["value"] != ""}
    for r in results:
        if r.reading is None and r.id in recorded:
            rows.append(recorded[r.id])
            continue
        rows.append({
            "date": today.isoformat(), "signal": r.id, "status": r.status,
            "value": r.reading.value if r.reading else "",
            "latest": r.reading.latest if r.reading else None,
            "asof": r.reading.asof.isoformat() if r.reading else "",
            "news": r.news_level,
        })
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, HISTORY_FIELDS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(sorted(rows, key=lambda row: row["date"]))


def report(config: dict, results: list[Result], errors: dict, before: dict, today: date) -> str:
    signals = config["signals"]
    urgent = [r for r in results if r.status == URGENT]
    changed = [r for r in results if r.id in before and before[r.id] != r.status]
    unknown = [r for r in results if r.status == UNKNOWN]

    if urgent:
        verdict = "URGENT: " + ", ".join(signals[r.id]["name"] for r in urgent)
    elif not before:
        verdict = "First run: nothing to compare with yet. No signal is urgent."
    elif changed:
        verdict = "Something changed. No signal is urgent."
    else:
        verdict = "Nothing changed. You are done for today."
    if not urgent and (unknown or errors):
        verdict += " But some numbers are missing, so this is incomplete."

    lines = [f"Geopolitical signals, {today}", verdict]
    if len(urgent) >= config["settings"]["together_alarm"]:
        lines.append(f"{len(urgent)} signals are urgent together: the pattern to fear most. "
                     "Israeli, US and tech holdings can fall at once.")
    if urgent:
        lines.append("Write down what you plan to do, then wait at least 48 hours.")
        lines += [f"  {signals[r.id]['name']} affects {POTS[signals[r.id]['pots']]}." for r in urgent]
    if changed:
        lines += ["", "Changed since the last run:"]
        lines += [f"  {signals[r.id]['name']}: {before[r.id]} -> {r.status}" for r in changed]

    lines.append("")
    for r in sorted(results, key=lambda r: ORDER[r.status]):
        number = "no number"
        if r.reading:
            number = f"{r.reading.text} ({r.reading.asof}{', OLD' if r.reading.stale else ''})"
        lines.append(f"{r.status:8} {signals[r.id]['name']}: {number}")
        lines.append(f"{'':8} {signals[r.id]['measure']}. Why: {r.why}.")
        if r.id in errors:
            lines.append(f"{'':8} Could not fetch: {errors[r.id]}")

    counts = Counter(r.status for r in results)
    lines += ["", ", ".join(f"{counts[s]} {s.lower()}" for s in ORDER if counts[s] or s != UNKNOWN),
              "General information, not investment advice."]
    return "\n".join(lines)


def as_json(results: list[Result], errors: dict, before: dict, today: date) -> str:
    return json.dumps({
        "date": today.isoformat(),
        "signals": [{
            "id": r.id, "status": r.status, "previous": before.get(r.id),
            "value": r.reading.value if r.reading else None,
            "reading": r.reading.text if r.reading else None,
            "latest": r.reading.latest if r.reading else None,
            "asof": r.reading.asof.isoformat() if r.reading else None,
            "stale": r.reading.stale if r.reading else None,
            "news": r.news_level, "why": r.why, "error": errors.get(r.id),
        } for r in results],
    }, indent=2, ensure_ascii=False)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="geosignals", description="Check the nine geopolitical signals.")
    parser.add_argument("--json", action="store_true", help="print machine-readable output")
    parser.add_argument("--dry-run", action="store_true", help="do not record today in the history")
    parser.add_argument("--news", type=Path, default=ROOT / "news.toml", help="news file to use")
    args = parser.parse_args(argv)

    today = date.today()
    config, news = load(ROOT / "signals.toml"), load(args.news)
    history_path = ROOT / "data" / "history.csv"
    history = load_history(history_path)
    before = previous_statuses(history, today)
    results, errors = run(config, news, today)
    print(as_json(results, errors, before, today) if args.json
          else report(config, results, errors, before, today))
    if not args.dry_run:
        save_history(history_path, history, results, today)
    if errors:
        print(f"{len(errors)} feed(s) failed: {', '.join(errors)}", file=sys.stderr)
    return 1 if errors else 0
