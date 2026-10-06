# Install and first run

By the end of this chapter, you will have run the example and checked its
saved result against the copy in the repository. Prepare Python 3.12 or newer
and install [uv](https://docs.astral.sh/uv/getting-started/installation/).
Ohlryn is not on a package index yet. To create a strategy project without a
repository checkout, install its CLI and initialize a project:

```bash
uv tool install "ohlryn @ git+https://github.com/ohlryn/ohlryn.git"
ohlryn init my-project
cd my-project
ohlryn backtest --config configs/crossover-spot.json --output runs --no-report
```

See [Deploying a bot](deploying.md) for candidate building and the complete
walkthrough. To work on Ohlryn itself, clone the repository:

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
ohlryn backtest --config examples/guide-walkthrough/config.jsonc \
  --data examples/guide-walkthrough/data
```

Check that the output reports five trades and gives the artifact folder.
An **artifact** is the set of files saved by a run. The example prints:

```
run_id: walkthrough
trades: 5
artifact: runs/walkthrough

Time Range: 2026-01-01 00:00:00+00:00 ~ 2026-06-29 00:00:00+00:00
  ROI                 13.84% │   MDD                 -1.07%
  CAGR                30.27% │   Trade MDD           -0.32%
  R Multiple         795.45R │   Calmar               94.59
  Win Rate             80.0% │   Underwater             21d
  Market In Time      77.65% │   Trades                   5
  Commission: -30.6 │ Funding: -121.1 │ P&L Impact: -151.7

통계적 검증
  Win Rate 검정: 80.0% vs H₀=50%  p=0.3750  [비유의] — 거래 수 부족 또는 엣지 미약
  CAGR 95% CI:   [12.2% ~ 55.2%]  점추정: 32.0% — 순서 무관 양의 수익

연간 수익률
+-------+----------+--------+---------+-------+---------+---------+-------+-------+---------+---------+---------+---------+
| Year  |Annual(%) |Long(%) |Short(%) |MDD(%) |L.MDD(%) |T.MDD(%) |Trades |Win(%) |L.Trades |L.Win(%) |S.Trades |S.Win(%) |
+-------+----------+--------+---------+-------+---------+---------+-------+-------+---------+---------+---------+---------+
| 2026  |     13.8%|   14.0%|     0.0%|  -1.1%|    -1.2%|    -0.3%|      5|  80.0%|        5|    80.0%|        0|     0.0%|
+-------+----------+--------+---------+-------+---------+---------+-------+-------+---------+---------+---------+---------+

종목별 성적
+-------------------+---------+---------+---------+---------+---------+----------+---------+---------+
|       Pair        | Trades  | Win(%)  |   PnL   |   PF    |Long PnL |Short PnL |L.Trades |S.Trades |
+-------------------+---------+---------+---------+---------+---------+----------+---------+---------+
|DEMO/USDT          |        3|    66.7%| +1,435.2|   202.84| +1,435.2|      +0.0|        3|        0|
|DEMOPERP/USDT:USDT |        2|   100.0%| +1,476.8|     0.00| +1,476.8|      +0.0|        2|        0|
+-------------------+---------+---------+---------+---------+---------+----------+---------+---------+
|Total              |        5|    80.0%| +2,912.0|   410.53| +2,912.0|      +0.0|        5|        0|
+-------------------+---------+---------+---------+---------+---------+----------+---------+---------+

전략별 성적
+---------------+-----------+-----------+-----------+-----------+-----------+-----------+-----------+-----------+
|   Strategy    |  Trades   |  Win(%)   |    PnL    |    PF     | Long PnL  | Short PnL | L.Trades  | S.Trades  |
+---------------+-----------+-----------+-----------+-----------+-----------+-----------+-----------+-----------+
|crossover-perp |          2|     100.0%|   +1,476.8|       0.00|   +1,476.8|       +0.0|          2|          0|
|crossover-spot |          3|      66.7%|   +1,435.2|     202.84|   +1,435.2|       +0.0|          3|          0|
+---------------+-----------+-----------+-----------+-----------+-----------+-----------+-----------+-----------+
|Total          |          5|      80.0%|   +2,912.0|     410.53|   +2,912.0|       +0.0|          5|          0|
+---------------+-----------+-----------+-----------+-----------+-----------+-----------+-----------+-----------+

월간 수익률
-----------------------------------------------------------------------------------------------------------------------------
      |  총합  |  01월  |  02월  |  03월  |  04월  |  05월  |  06월  |  07월  |  08월  |  09월  |  10월  |  11월  |  12월  |
-----------------------------------------------------------------------------------------------------------------------------
2026년| 13.84% |  0.0%  | 1.22%  | 1.87%  | 4.53%  | 1.77%  | 3.77%  |        |        |        |        |        |        |
-----------------------------------------------------------------------------------------------------------------------------
```

The config contains the settings needed for this run. Paths *inside* the config
are relative to the config file. You can therefore run it from another directory
by passing the correct path to that config in `--config`.

Read the headline numbers first, then the costs and monthly returns.
Use bare `--report` to open the local interactive browser viewer. Query a named metric set
with `ohlryn report <artifact> --definition <name>`; backtest `--report <name>` was removed.
Use `--no-report` to hide the report. The summary rounds numbers to two decimal
places. `ohlryn report` reads the saved values. See [Reading results](reading-results.md)
for the metric sets and what the numbers mean.

Use `--renderer` to choose the layout. This changes the display, not the
calculated values. Colors are used only at a terminal; `--plain` turns them off:

| `--renderer` | Display |
|---|---|
| `backtest-report` (default for a candle backtest) | The full report: headline metrics and cost line, statistical checks, the year table, per-instrument and per-strategy tables when there are two or more, and the month grid |
| `summary-grid` (default for an allocation run) | Headline metrics in two columns, followed by monthly returns |
| `plain` | Every metric in every set, one per line, with no derived or omitted metrics |

```bash
ohlryn backtest --config examples/guide-walkthrough/config.jsonc \
  --data examples/guide-walkthrough/data --renderer plain
```

Progress messages, such as a reduced order size or a forced close, go to
**stderr**, the diagnostic output. Results go to stdout. This keeps a command
such as `ohlryn backtest ... | grep artifact` separate from the diagnostics.

## Checking that it reproduces

Fix the run ID and creation time, then compare the saved files with the
repository's expected result. Success prints `IDENTICAL`:

```bash
ohlryn backtest --config examples/guide-walkthrough/config.jsonc \
  --data examples/guide-walkthrough/data \
  --run-id walkthrough --created-at 2026-07-01T00:00:00Z --output out

diff -r out/walkthrough examples/guide-walkthrough/expected && echo IDENTICAL
```

With those two values fixed, the files should match **byte for byte**.
If you omit them, each run gets a fresh `run_id` and the current time; only
those values change. If other bytes differ, check whether the config, strategy
source, or candles changed. The manifest described in
[Reading results](reading-results.md) records which inputs were used.

---
