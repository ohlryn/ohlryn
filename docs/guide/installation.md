# Install and first run

Python 3.12 or newer is required.

Ohlryn is not published to a package index yet, so it installs from a checkout.

```bash
git clone https://github.com/ohlryn/ohlryn
cd ohlryn
pip install .

ohlryn doctor
```

```
Ohlryn 0.0.1a0
Python 3.12.6
  pandas 3.0.5
  numpy 2.5.1
  pandas_market_calendars 5.4.0
  pyarrow 19.0.1
status: ok
```

`doctor` does more than import the package: it opens **everything a run opens**,
one by one. If any of them is missing it answers `status: error` and names what
to install. An `ok` here means the next command will not die on an import.

Given a config it also answers whether **that run can start** — see
[When a run is refused](troubleshooting.md).

## Running the committed example

```bash
ohlryn backtest --config examples/guide-walkthrough/config.jsonc
```

```
run_id: walkthrough
trades: 5
artifact: runs/walkthrough

Time Range: 2026-01-01T00:00:00.000000Z ~ 2026-06-29T00:00:00.000000Z
  ROI                 14.24% │   MDD                 -1.03%
  CAGR                31.22% │   Trade MDD           -0.16%
  Win Rate             80.0% │   Calmar              195.58
  Market In Time      77.65% │   Underwater             21d
                             │   Trades                   5
  Commission: -23.3 │ Funding: -40.4 │ Slippage: -7.2 │ P&L Impact: -70.9

월간 수익률
-----------------------------------------------------------------------------------------------------------------------------
      |  총합  |  01월  |  02월  |  03월  |  04월  |  05월  |  06월  |  07월  |  08월  |  09월  |  10월  |  11월  |  12월  |
-----------------------------------------------------------------------------------------------------------------------------
2026년| 14.24% |  0.0%  | 1.26%  | 1.98%  | 4.56%  | 1.86%  | 3.86%  |        |        |        |        |        |        |
-----------------------------------------------------------------------------------------------------------------------------
```

That is the whole command. One config states the entire run, so nothing has to
be restated on the command line. The example runs **from any working
directory**, because the locations it declares resolve against the config file's
own position.

When the run finishes it answers how it did: the headline numbers, what
trading them cost, and a year-by-month grid of returns. That is the whole
summary — the registered metric sets carry dozens of numbers each, and printing
all of them is how the few that matter get lost. Add one below the summary with
`--report <name>` (repeatable), or print nothing with `--no-report`. These
numbers are rounded to two decimals to fit a terminal column; the value the
artifact holds is what `ohlryn report` answers with. Every registered set, and
what each number means, is in [Reading results](reading-results.md).

**How** it is drawn is a separate choice from **what** is drawn. `--renderer`
picks the layout, and swapping it cannot change a measured number — only which
of them you see and in what shape.

| `--renderer` | Draws |
| --- | --- |
| `summary-grid` (default) | The summary above: headline metrics in two columns, then the year-by-month grid |
| `plain` | Every metric of every set, one per line, nothing derived or left out |

```bash
ohlryn backtest --config examples/guide-walkthrough/config.jsonc --renderer plain
```

Whatever the run has to say while it works — a stake reduced to available
capital, a forced close — goes to **stderr**, which is what makes
`ohlryn backtest ... | grep artifact` safe.

## Checking that it reproduces

State the run id and the timestamp and the output is **byte-identical** to the
golden committed beside the example.

```bash
ohlryn backtest --config examples/guide-walkthrough/config.jsonc \
  --run-id walkthrough --created-at 2026-07-01T00:00:00Z --output out

diff -r out/walkthrough examples/guide-walkthrough/expected && echo IDENTICAL
```

Leave both out and each run gets a fresh `run_id` and the current time. Only
those two differ; everything else is the same bytes. If it does not reproduce,
something about the config, the strategy source or the candles has changed, and
the manifest in [Reading results](reading-results.md) says which.

---
