"""python -m geosignals [--json] [--dry-run] [--news FILE]"""

import argparse
import csv
import json
import sys
import tomllib
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path

from . import sources
from .rules import (CALM, RISING, UNKNOWN, URGENT, Background, Check, Fall, Reading, Result, evaluate,
                    fall_from_high, measure, monthly_gap, percent_lower, with_checks)

ROOT = Path(__file__).resolve().parent.parent
HISTORY_FIELDS = ["date", "signal", "status", "value", "asof", "news"]
FEED_ERRORS = (OSError, ValueError, KeyError, IndexError, TypeError)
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


def read_check(check: dict, entry: dict, today: date, fetch) -> Check | None:
    """None when there is no usable number: a check never counts on old data."""
    if check["kind"] == "manual":
        if check["id"] not in entry:
            return None
        value = entry[check["id"]]
        return Check(check["id"], check["name"], check["labels"][value], entry["date"],
                     value >= check["rising"])
    since = today - timedelta(days=400)
    gap = monthly_gap(*(fetch(source, today, since) for source in check["sources"]))
    if len(gap) <= check["months"] or (today - gap[-1][0]).days > check["max_age_days"]:
        return None
    asof, latest = gap[-1]
    change = round(latest - gap[-1 - check["months"]][1], 6)
    text = f"{check['format'].format(change)} (gap now {check['latest_format'].format(latest)})"
    return Check(check["id"], check["name"], text, asof, change >= check["rising"])


def read_falls(stocks: dict, today: date, fetch=sources.fetch) -> tuple[dict[str, Fall], dict]:
    """Returns (falls, errors) by index. Old prices count as an error, not as a calm market."""
    steps = [step["fall"] for step in stocks["steps"]]
    since = today - timedelta(days=stocks["high_days"] + 30)
    falls, errors = {}, {}
    with ThreadPoolExecutor() as pool:
        jobs = {id: pool.submit(fetch, index["source"], today, since)
                for id, index in stocks["indexes"].items()}
    for id, job in jobs.items():
        try:
            fall = fall_from_high([p for p in job.result() if p[0] <= today], stocks["high_days"], steps)
            if (today - fall.asof).days > stocks["max_age_days"]:
                raise ValueError(f"latest price is from {fall.asof}")
            falls[id] = fall
        except FEED_ERRORS as error:
            errors[id] = f"{type(error).__name__}: {error}"
    return falls, errors


def read_background(background: dict, today: date, fetch=sources.fetch) -> tuple[dict[str, Background], dict]:
    """Returns (numbers, errors) by id. Kept apart from the signals' errors on purpose:
    a missing background number doesn't make the nine signals incomplete."""
    since = today - timedelta(days=round(365.25 * background["years"]))
    found, errors = {}, {}
    with ThreadPoolExecutor() as pool:
        jobs = {id: pool.submit(fetch, item["source"], today, since)
                for id, item in background["items"].items()}
    for id, job in jobs.items():
        try:
            series = [p for p in job.result() if p[0] <= today]
            asof, value = series[-1]
            stale = (today - asof).days > background["items"][id]["max_age_days"]
            found[id] = Background(value, asof, percent_lower(sorted(v for _, v in series), value), stale)
        except FEED_ERRORS as error:
            errors[id] = f"{type(error).__name__}: {error}"
    return found, errors


def background_lines(background: dict, found: dict[str, Background], errors: dict) -> list[str]:
    lines = ["", "Background, for information only (it changes no status):"]
    for id, item in background["items"].items():
        if id in found:
            b = found[id]
            lines.append(f"  {item['name']}: {item['format'].format(b.value)} "
                         f"({b.asof}{', OLD' if b.stale else ''}). Higher than {b.rank}% "
                         f"of the past {background['years']} years")
        elif id in errors:
            lines.append(f"  {item['name']}: could not fetch ({errors[id]})")
    return lines


def step_name(fall: Fall) -> str:
    return f"{fall.step}%" if fall.step else "None"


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
        checks = {(id, check["id"]): pool.submit(read_check, check, news.get(id, {}), today, fetch)
                  for id, signal in signals.items() for check in signal.get("checks", [])}
    for id, signal in signals.items():
        entry = news.get(id, {})
        level = news_level(entry, today, config["settings"]["news_valid_days"])
        try:
            reading = readings[id].result()
        except FEED_ERRORS as error:
            reading, errors[id] = None, f"{type(error).__name__}: {error}"
        found = []
        for check in signal.get("checks", []):
            try:
                found.append(checks[id, check["id"]].result())
            except FEED_ERRORS as error:
                errors[f"{id}.{check['id']}"] = f"{type(error).__name__}: {error}"
        result = evaluate(id, signal["rising"], signal["urgent"], reading, level)
        results.append(with_checks(result, [c for c in found if c]))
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


def save_history(path: Path, history: list[dict], results: list[Result], today: date,
                 falls: dict[str, Fall] | None = None) -> None:
    """Running twice in a day replaces that day's rows, but never a number with a gap."""
    rows = [row for row in history if row["date"] != today.isoformat()]
    recorded = {row["signal"]: row for row in history
                if row["date"] == today.isoformat() and row["value"] != ""}
    for r in results:
        rows.append(recorded[r.id] if r.reading is None and r.id in recorded else {
            "date": today.isoformat(), "signal": r.id, "status": r.status,
            "value": r.reading.value if r.reading else "",
            "asof": r.reading.asof.isoformat() if r.reading else "",
            "news": r.news_level,
        })
    for id, fall in (falls or {}).items():
        rows.append({"date": today.isoformat(), "signal": f"fall:{id}", "status": step_name(fall),
                     "value": fall.percent, "asof": fall.asof.isoformat(), "news": ""})
    written = {row["signal"] for row in rows if row["date"] == today.isoformat()}
    rows += [row for id, row in recorded.items() if id.startswith("fall:") and id not in written]
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, HISTORY_FIELDS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(sorted(rows, key=lambda row: row["date"]))


def rule_for(stocks: dict, falls: dict[str, Fall]) -> dict | None:
    deepest = max((f.step for f in falls.values()), default=0)
    return next((step for step in stocks["steps"] if step["fall"] == deepest), None)


def stock_lines(stocks: dict, falls: dict[str, Fall]) -> list[str]:
    lines = ["", "Stocks, below their highest close of the past year:"]
    lines += [f"  {stocks['indexes'][id]['name']}: {f.percent:.1f}% below {f.high_date} (close of {f.asof})"
              for id, f in falls.items()]
    rule = rule_for(stocks, falls)
    if rule:
        lines.append(f"  The {rule['fall']}% rule applies. 1-2 year pot: {rule['short']} "
                     f"3-7 year pot: {rule['long']}")
    else:
        lines.append(f"  No rule applies below {stocks['steps'][0]['fall']}%.")
    return lines


def report(config: dict, results: list[Result], errors: dict, before: dict, today: date,
           falls: dict[str, Fall] | None = None, background: list[str] | None = None) -> str:
    falls = falls or {}
    signals = config["signals"]
    urgent = [r for r in results if r.status == URGENT]
    changed = [r for r in results if r.id in before and before[r.id] != r.status]
    unknown = [r for r in results if r.status == UNKNOWN]
    moved = [id for id, f in falls.items() if before.get(f"fall:{id}", step_name(f)) != step_name(f)]

    if urgent:
        verdict = "URGENT: " + ", ".join(signals[r.id]["name"] for r in urgent)
    elif not before:
        verdict = "First run: nothing to compare with yet. No signal is urgent."
    elif changed or moved:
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
    if changed or moved:
        lines += ["", "Changed since the last run:"]
        lines += [f"  {config['stocks']['indexes'][id]['name']} fall step: "
                  f"{before[f'fall:{id}']} -> {step_name(falls[id])}" for id in moved]
        lines += [f"  {signals[r.id]['name']}: {before[r.id]} -> {r.status}" for r in changed]

    lines += stock_lines(config["stocks"], falls) if falls else []
    lines.append("")
    for r in sorted(results, key=lambda r: ORDER[r.status]):
        number = "no number"
        if r.reading:
            number = f"{r.reading.text} ({r.reading.asof}{', OLD' if r.reading.stale else ''})"
        lines.append(f"{r.status:8} {signals[r.id]['name']}: {number}")
        lines.append(f"{'':8} {signals[r.id]['measure']}. Why: {r.why}.")
        lines += [f"{'':8} {c.name}: {c.text}{' PAST ITS LINE' if c.past_line else ''}" for c in r.checks]
        if r.id in errors:
            lines.append(f"{'':8} Could not fetch: {errors[r.id]}")

    lines += background or []
    counts = Counter(r.status for r in results)
    lines += ["", ", ".join(f"{counts[s]} {s.lower()}" for s in ORDER if counts[s] or s != UNKNOWN),
              "General information, not investment advice."]
    return "\n".join(lines)


def chart_points(signals: dict, results: list[Result], falls: dict[str, Fall],
                 found: dict[str, Background]) -> dict:
    """Today's number for each chart on the dashboard: {id: [date, value]}. Falls are negative.
    Manual signals have no chart."""
    points = {r.id: [r.reading.asof, r.reading.value] for r in results
              if r.reading and signals[r.id]["kind"] != "manual"}
    points |= {f"fall_{id}": [f.asof, -f.percent] for id, f in falls.items()}
    points |= {f"bg_{id}": [b.asof, b.value] for id, b in found.items()}
    return {id: [asof.isoformat(), round(value, 3)] for id, (asof, value) in points.items()}


def as_json(config: dict, results: list[Result], errors: dict, before: dict, today: date,
            falls: dict[str, Fall], found: dict[str, Background], missing: dict) -> str:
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
            "checks": [{"id": c.id, "name": c.name, "text": c.text, "asof": c.asof.isoformat(),
                        "past_line": c.past_line} for c in r.checks],
        } for r in results],
        "stocks": [{
            "id": id, "name": config["stocks"]["indexes"][id]["name"],
            "fall": f"{f.percent:.1f}%", "step": f.step, "high": f.high,
            "high_date": f.high_date.isoformat(), "asof": f.asof.isoformat(),
        } for id, f in falls.items()],
        "stock_rule": rule_for(config["stocks"], falls),
        "background": [{
            "id": id, "name": item["name"], "about": item["about"],
            "reading": item["format"].format(found[id].value) if id in found else None,
            "higher_than_percent": found[id].rank if id in found else None,
            "years": config["background"]["years"],
            "asof": found[id].asof.isoformat() if id in found else None,
            "stale": found[id].stale if id in found else None,
            "error": missing.get(id),
        } for id, item in config["background"]["items"].items()],
        "points": chart_points(config["signals"], results, falls, found),
        "errors": errors,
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
    falls, fall_errors = read_falls(config["stocks"], today)
    errors |= fall_errors
    found, missing = read_background(config["background"], today)
    if args.json:
        print(as_json(config, results, errors, before, today, falls, found, missing))
    else:
        print(report(config, results, errors, before, today, falls,
                     background_lines(config["background"], found, missing)))
    if not args.dry_run:
        save_history(history_path, history, results, today, falls)
    if errors:
        print(f"{len(errors)} feed(s) failed: {', '.join(errors)}", file=sys.stderr)
    return 1 if errors else 0
