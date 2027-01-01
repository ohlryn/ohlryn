---
title: "Install Ohlryn and create a project"
section: "Get started"
open_sections: 3
---

# Install Ohlryn and create a project {#install-and-first-run}

Start with Git and [uv](https://docs.astral.sh/uv/getting-started/installation/)
installed. This walkthrough uses the current Ohlryn source, Python 3.13 and the
`live` extra for paper trading. Run this from the directory where you want to
create your project.

```bash
uv tool install --python 3.13 'ohlryn[live] @ git+https://github.com/ohlryn/ohlryn.git'
uv tool update-shell
```

Open a new terminal in the same directory so it can find `ohlryn`.

```bash
ohlryn doctor
ohlryn init my-project
cd my-project
```

Look for `status: ok` from `doctor`. The project contains
`configs/my-strategy.jsonc` and `strategies/my_strategy.py`.

**Next** · [Download market data](market-data.md) from inside `my-project`. The
rest of the walkthrough uses public prices without an account or API key.

## Try the repository’s synthetic example {#synthetic-walkthrough}

The following example reproduces five trades using files from the repository.
It also works with Ohlryn 0.1.0a1 from PyPI and Python 3.12 or 3.13.

## 1. Check the installation {#installing-from-source}

=== "macOS / Linux"

    ```bash
    python3 -m venv .venv
    source .venv/bin/activate
    python -m pip install ohlryn==0.1.0a1
    ohlryn doctor
    ```

=== "Windows PowerShell"

    ```powershell
    python -m venv .venv
    .\.venv\Scripts\Activate.ps1
    python -m pip install ohlryn==0.1.0a1
    ohlryn doctor
    ```

On Python 3.14 or newer, pip reports an incompatible Python version. With uv installed, create a fresh environment with `uv venv --python 3.13 --seed .venv` in place of the first command.

For a standalone CLI with uv, run `uv tool install --python 3.13 ohlryn==0.1.0a1`. Select Python 3.13 explicitly because uv ignores the upper Python limit of packages it installs.

When this alpha is the only compatible release on the index, `python -m pip install ohlryn` can install it without `--pre`. Use the version pin above to install exactly 0.1.0a1. Use `python -m pip install --pre ohlryn` to include pre-releases when letting pip choose a version.

**Installation check** · `status: ok`

[Installation help](troubleshooting.md) · [Deploy a bot](deploying.md)

## 2. Run the example {#running-the-committed-example}

The walkthrough needs the files under `examples/` in the repository. Clone it with Git and keep the virtual environment active. Use the CLI you installed from PyPI.

```bash
git clone https://github.com/ohlryn/ohlryn.git
cd ohlryn
ohlryn backtest --config examples/guide-walkthrough/config.jsonc --data examples/guide-walkthrough/data --run-id walkthrough --output runs
```

**Expected result** · `trades: 5` · saved to `runs/walkthrough`

<details class="opt" markdown="1">
<summary>Run the example again</summary>

Choose a fresh name for `--run-id walkthrough` and use that name when you open the report.

</details>

## 3. Open the report

```bash
ohlryn report runs/walkthrough --definition generic-summary
```

[Inspect the first trade and its costs →](reading-results.md)
{ .guide-next }

<details class="opt" markdown="1">
<summary>Full output and diagnostics</summary>

```
run_id: walkthrough
trades: 5
artifact: runs/walkthrough

Time Range: 2026-01-01 00:00:00+00:00 ~ 2026-06-29 00:00:00+00:00
  ROI                 13.84% │   MDD                 -1.07%
  CAGR                30.27% │   Trade MDD           -0.32%
  R Multiple         795.45R │   Calmar               28.33
  Win Rate             80.0% │   Underwater             21d
  Market In Time      77.65% │   Trades                   5
  Commission: -23.3 │ Slippage: -7.2 │ Funding: -121.1 │ P&L Impact: -151.7

Statistical checks
  Win Rate test: 80.0% vs H₀=50%  p=0.3750  [not significant] — too few trades or a weak edge
  CAGR 95% CI:   [12.2% ~ 55.2%]  point estimate: 32.0% — above zero, but only 5 trades

Yearly returns
+-------+----------+--------+---------+-------+---------+---------+-------+-------+---------+---------+---------+---------+
| Year  |Annual(%) |Long(%) |Short(%) |MDD(%) |L.MDD(%) |T.MDD(%) |Trades |Win(%) |L.Trades |L.Win(%) |S.Trades |S.Win(%) |
+-------+----------+--------+---------+-------+---------+---------+-------+-------+---------+---------+---------+---------+
| 2026  |     13.8%|   14.0%|     0.0%|  -1.1%|    -1.2%|    -0.3%|      5|  80.0%|        5|    80.0%|        0|     0.0%|
+-------+----------+--------+---------+-------+---------+---------+-------+-------+---------+---------+---------+---------+

By pair, after costs
+-------------------+---------+---------+---------+---------+---------+----------+---------+---------+
|       Pair        | Trades  | Win(%)  |   PnL   |   PF    |Long PnL |Short PnL |L.Trades |S.Trades |
+-------------------+---------+---------+---------+---------+---------+----------+---------+---------+
|DEMO/USDT          |        3|    66.7%| +1,419.9|   120.26| +1,419.9|      +0.0|        3|        0|
|DEMOPERP/USDT:USDT |        2|   100.0%| +1,347.5|  no loss| +1,347.5|      +0.0|        2|        0|
+-------------------+---------+---------+---------+---------+---------+----------+---------+---------+
|Total              |        5|    80.0%| +2,767.5|   233.44| +2,767.5|      +0.0|        5|        0|
+-------------------+---------+---------+---------+---------+---------+----------+---------+---------+

By strategy, after costs
+---------------+-----------+-----------+-----------+-----------+-----------+-----------+-----------+-----------+
|   Strategy    |  Trades   |  Win(%)   |    PnL    |    PF     | Long PnL  | Short PnL | L.Trades  | S.Trades  |
+---------------+-----------+-----------+-----------+-----------+-----------+-----------+-----------+-----------+
|crossover-perp |          2|     100.0%|   +1,347.5|    no loss|   +1,347.5|       +0.0|          2|          0|
|crossover-spot |          3|      66.7%|   +1,419.9|     120.26|   +1,419.9|       +0.0|          3|          0|
+---------------+-----------+-----------+-----------+-----------+-----------+-----------+-----------+-----------+
|Total          |          5|      80.0%|   +2,767.5|     233.44|   +2,767.5|       +0.0|          5|          0|
+---------------+-----------+-----------+-----------+-----------+-----------+-----------+-----------+-----------+

Monthly returns
-----------------------------------------------------------------------------------------------------------------------------
      | Total  |  Jan   |  Feb   |  Mar   |  Apr   |  May   |  Jun   |  Jul   |  Aug   |  Sep   |  Oct   |  Nov   |  Dec   |
-----------------------------------------------------------------------------------------------------------------------------
2026  | 13.84% |  0.0%  | 1.22%  | 1.87%  | 4.53%  | 1.77%  | 3.77%  |        |        |        |        |        |        |
-----------------------------------------------------------------------------------------------------------------------------
Open report: ohlryn report runs/walkthrough --open --data examples/guide-walkthrough/data
```

From another directory, pass the config path to `--config`. Relative paths inside it resolve from its directory.

Read the headline numbers first, then the costs and monthly returns.
Copy the printed `Open report` command to open the saved run in a browser.
Pass `--report` to open it as soon as the run finishes. Query a named metric set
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

Results go to stdout. Size reductions and liquidations go to **stderr**, so `ohlryn backtest ... | grep artifact` searches results only.

</details>

## Checking that it reproduces

Fix the run ID and creation time, then compare the saved files with the
repository's expected datasets. Success prints `IDENTICAL`:

```bash
ohlryn backtest --config examples/guide-walkthrough/config.jsonc \
  --data examples/guide-walkthrough/data \
  --run-id walkthrough --created-at 2026-07-01T00:00:00Z --output out

diff -r out/walkthrough/data examples/guide-walkthrough/expected/data && echo IDENTICAL
```

The data files should match byte for byte. The `manifest.json` described in
[Reading results](reading-results.md) also records the inputs and engine version.
A different engine version can change the manifest and its fingerprint.

---

## Create a separate project

For a project of your own, `ohlryn init` creates a new Git repository with
synthetic data and makes its first commit. Configure your Git name and email
first. Run this outside the checkout with the virtual environment active.

```bash
ohlryn init my-project
cd my-project
ohlryn backtest --config configs/crossover-spot.json --output runs --no-report
```

This example uses files bundled in the wheel and saves results at the printed `artifact` path.

Run `uv sync` in the new project to install the same Ohlryn release in its own environment.

## Tasks that need source

Use the checkout above to contribute or run the other repository examples. To install the Python package from source, run `python -m pip install -e .` in the checkout. Rust backtests need a Rust toolchain and a provider built from matching Ohlryn source. See [Rust providers](../rust-providers.md).
