# Install and first run

Python 3.12 or newer is required.

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) first. Ohlryn is not
published to a package index yet, so it installs from a checkout.

```bash
git clone git@github.com:ohlryn/ohlryn.git
cd ohlryn
uv sync
source .venv/bin/activate

ohlryn doctor
```

```
Ohlryn 0.0.1a0
Python 3.12.6
  pandas 3.0.5
  numpy 2.5.2
  pandas_market_calendars 5.4.0
  pyarrow 21.0.0
status: ok
```

`doctor` does more than import the package: it opens **everything a run opens**,
one by one. If any of them is missing it answers `status: error` and names what
to install. An `ok` here means the next command will not die on an import.

Given a config it also answers whether **that run can start** — see
[When a run is refused](troubleshooting.md).

On Windows, activate the environment with `.venv\Scripts\activate` instead. If you do not
want to install uv, use the standard-library environment and pip:

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -e .
ohlryn doctor
```

To install Ohlryn into an existing project environment without cloning the repository, use
the SSH URL (the repository is private):

```bash
uv pip install git+ssh://git@github.com/ohlryn/ohlryn
```

## Running the committed example

```bash
ohlryn backtest --config examples/guide-walkthrough/config.jsonc
```

```
run_id: walkthrough
trades: 5
artifact: runs/walkthrough

Time Range: 2026-01-01T00:00:00.000000Z ~ 2026-06-29T00:00:00.000000Z
  ROI                 13.84% │   MDD                 -1.07%
  CAGR                30.27% │   Trade MDD           -0.32%
  Win Rate             80.0% │   Calmar               95.27
  Market In Time      77.65% │   Underwater             21d
                             │   Trades                   5
  Commission: -23.3 │ Funding: -121.1 │ Slippage: -7.2 │ P&L Impact: -151.7

Monthly Returns
----------------------------------------------------------------------------------------------------------------------------
      | Total  |   01   |   02   |   03   |   04   |   05   |   06   |   07   |   08   |   09   |   10   |   11   |   12   |
----------------------------------------------------------------------------------------------------------------------------
2026  | 13.84% |  0.0%  | 1.22%  | 1.87%  | 4.53%  | 1.77%  | 3.77%  |        |        |        |        |        |        |
----------------------------------------------------------------------------------------------------------------------------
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
