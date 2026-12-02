# Install and first run

Use Python 3.12 or newer. Install the CLI from PyPI in a virtual environment and
run the bundled example. While only pre-releases are available, use
`python -m pip install --pre ohlryn` for the install step. On Windows PowerShell,
activate the environment with `.\.venv\Scripts\Activate.ps1`.

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install ohlryn
ohlryn doctor
ohlryn init my-project
cd my-project
ohlryn backtest --config configs/crossover-spot.json --output runs --no-report
```

`ohlryn doctor` checks the installation. Look for `status: ok`. If a dependency
is missing, it prints `status: error` and tells you what to install.
See [When a run is refused](troubleshooting.md) to check a specific config and
[Deploying a bot](deploying.md) to build a deployment candidate.

## Installing from source

To develop Ohlryn itself or use the checked-in examples, clone the repository
and install the checkout in a virtual environment.

```bash
git clone https://github.com/ohlryn/ohlryn.git
cd ohlryn
python -m venv .venv
source .venv/bin/activate
python -m pip install -e .
ohlryn doctor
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
