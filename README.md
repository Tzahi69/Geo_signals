# Geo_signals

## Geopolitical signals

Checks nine geopolitical signals against the market numbers that confirm them,
using the rules in "My geopolitical investing playbook". Needs Python 3.11 or
newer and nothing else.

```bash
python3 -m geosignals
```

It prints the verdict first, then each signal and why it has its status, and
records the day in `data/history.csv`. A second run on the same day replaces
that day's record, except that a failed feed never erases a number already
recorded. `--dry-run` records nothing; `--json` prints data for other
programs; `--news FILE` uses another news file. The exit code is 1 if any feed failed.

### The rules

| Status | When |
| --- | --- |
| Calm | No important news, and the number is normal |
| Rising | Important news, or the number reached its rising line |
| Urgent | Serious news **and** a fresh number at its urgent line |
| Unknown | No usable number and no news. Never shown as Calm |

Two slower checks support Israel's signal: the gap between Israeli and US
10-year yields (monthly) and the credit rating outlook. Past its line, a check
lifts Calm to Rising, never to Urgent.

The program also shows how far the Nasdaq, S&P 500 and Tel Aviv 125 are below
their highest close of the past year, and the playbook's rule at 10%, 20% and 30%.

It also shows four background numbers: market fear (VIX), US financial stress,
and how much newspapers write about war and terrorism, for the world and for
Israel. Each is compared with its own past ten years. They are for information
only: they have no lines, never change a status, and a missing one doesn't
count as a failed feed.

### The files you edit

- `news.toml`: your judgement of the news for each signal. The code never
  guesses it. An entry stops counting after 7 days, so old news can't keep a
  signal Rising. The `value` for minerals and AI spending stays until changed,
  as does `rating` for Israel.
- `signals.toml`: the lines, feeds and settings. Review every three months.

### Where the numbers come from

- FRED: Nasdaq, US 2-year and 10-year yields, high-yield spread, S&P 500 (about a day late)
  and the Israeli 10-year yield (monthly, weeks late)
- Yahoo Finance: Brent and Dutch TTF gas futures, Tel Aviv 125. An unofficial feed that limits
  how often you ask; the code waits and retries
- FRED also: VIX and the St. Louis Fed Financial Stress Index
- Geopolitical Risk Index by Dario Caldara and Matteo Iacoviello
  ([site](https://www.matteoiacoviello.com/gpr.htm), [paper](https://www.matteoiacoviello.com/gpr_files/GPR_PAPER.pdf)),
  CC BY 4.0, through [DataHub's copy](https://github.com/datasets/geopolitical-risk-index).
  Monthly, weeks late; it measures newspaper coverage, mostly American
- Bank of Israel: official shekel-dollar rate

### The daily briefing

A scheduled Claude task runs at 07:37 Israel time. It judges the news, runs this
program with `--json --dry-run --news`, and writes the result to the dashboard.
It downloads the code fresh each day, so a pushed change to the lines in
`signals.toml` takes effect the next morning. It doesn't use `news.toml` or
write to `data/history.csv`; the dashboard keeps its own daily log, with each
signal's status and the `points` from the JSON output, which extend its charts.

### Testing the lines on past data

```bash
python3 -m geosignals.backtest --since 2003-01-01
```

For each line it shows how often the number reached it, when, and how often the
Nasdaq then closed 10% or more lower within about six months, next to the same
figure for ordinary days. Limits: past news is not included, so a real Urgent
would be rarer; there are few episodes and some overlap; credit spreads only go
back about three years; and it uses spot Brent, not futures. The two manual
signals are left out.

It also tests the background numbers, counting a start each time one rises above
90% of its own past ten years. The stress and newspaper indexes have been revised
since, so this uses slightly better numbers than people had at the time.

### Tests

```bash
python3 -m unittest discover -s tests
```

This is general information, not investment advice. It places no trades.
