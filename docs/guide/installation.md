# Install and first run

By the end of this chapter, you will have run the example and checked its
saved result against the copy in the repository. Prepare Python 3.12 or newer
and install [uv](https://docs.astral.sh/uv/getting-started/installation/).
Ohlryn is not on a package index yet. Install it from the repository:

The last command checks the installation. Look for `status: ok`:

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

`doctor` tries the dependencies that a run loads. If one is missing, it prints
`status: error` and tells you what to install. `ok` confirms those imports work.
To check a particular config too, see [When a run is refused](troubleshooting.md).

On Windows, use `.venv\Scripts\activate` to activate the environment.
If you prefer pip to uv, create a virtual environment and install with:

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -e .
ohlryn doctor
```

To add Ohlryn to an existing project without cloning the repository, use its
SSH URL. You need access to the private repository:

```bash
uv pip install git+ssh://git@github.com/ohlryn/ohlryn
```

## Running the committed example

From the repository directory, run:

```bash
ohlryn backtest --config examples/guide-walkthrough/config.jsonc
```

Check that the output reports five trades and gives the artifact folder.
An **artifact** is the set of files saved by a run. The example prints:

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

The config contains the settings needed for this run. Paths *inside* the config
are relative to the config file. You can therefore run it from another directory
by passing the correct path to that config in `--config`.

Read the headline numbers first, then the costs and monthly returns.
To add a metric set below the summary, use `--report <name>`; you can repeat it.
Use `--no-report` to hide the report. The summary rounds numbers to two decimal
places. `ohlryn report` reads the saved values. See [Reading results](reading-results.md)
for the metric sets and what the numbers mean.

Use `--renderer` to choose the layout. This changes the display, not the
calculated values:

| `--renderer` | Display |
|---|---|
| `summary-grid` (default) | Headline metrics in two columns, followed by monthly returns |
| `plain` | Every metric in every set, one per line, with no derived or omitted metrics |

```bash
ohlryn backtest --config examples/guide-walkthrough/config.jsonc --renderer plain
```

Progress messages, such as a reduced order size or a forced close, go to
**stderr**, the diagnostic output. Results go to stdout. This keeps a command
such as `ohlryn backtest ... | grep artifact` separate from the diagnostics.

## Checking that it reproduces

Fix the run ID and creation time, then compare the saved files with the
repository's expected result. Success prints `IDENTICAL`:

```bash
ohlryn backtest --config examples/guide-walkthrough/config.jsonc \
  --run-id walkthrough --created-at 2026-07-01T00:00:00Z --output out

diff -r out/walkthrough examples/guide-walkthrough/expected && echo IDENTICAL
```

With those two values fixed, the files should match **byte for byte**.
If you omit them, each run gets a fresh `run_id` and the current time; only
those values change. If other bytes differ, check whether the config, strategy
source, or candles changed. The manifest described in
[Reading results](reading-results.md) records which inputs were used.

---
