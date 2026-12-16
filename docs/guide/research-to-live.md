---
title: "Validate a strategy"
section: "Research"
purpose: "Evaluate the chosen parameters on data held out of the search."
---

# Parameter search and further validation

Use this optional chapter when you want to compare parameters, evaluate unseen
periods or rehearse on testnet. For the basic data → backtest → account → monitor
workflow, follow the [four-chapter guide](index.md). The examples below extend
that workflow with recorded research decisions and comparison tools.

## 1. Complete an offline research run

First follow [Install and first run](installation.md). From the repository root,
run this example into a new directory:

```bash
python examples/research-to-live/research.py --output /tmp/ohlryn-research
```

The example makes 73 days of synthetic hourly candles and uses the same
`MomentumStrategy` as the [live walkthrough](live-trading.md). It compares
`lookback` values 5, 10 and 20. Each window trains on 30 days and measures the
winner on the next 14 days. Each window's run loads the history the strategy's
`required_history_bars` setting asks for -- 200 hourly bars in the shipped bot
-- from before its start, as far as the data holds; the first window, at the
start of the data, reads less. It saves all candidate scores, including
unscorable reasons.

The selection rule is written before the search: take the training winner of
the last complete window. The following test period does not choose the winner.
The published backtest covers that winner's test period; it is **not** a stitched
performance report for all walk-forward windows. CAGR ranks candidates here;
a higher training score does not establish that a strategy is ready for investment.

| File in the output directory | What to inspect |
|---|---|
| `research-plan.json` | Data origin, windows, grid, scoring and selection rule |
| `candidates.json` | Every candidate's training score and each winner's test score |
| `selected-research.json` | Exact settings and test period used for the published backtest |
| `runs/run-…/` | Manifest, trades, orders, equity, costs and liquidation records |
| `decision.json` | Selected parameters, training/test scores, resampling results and next action |
| `bot.json` | Same strategy with `verified_run` set and orders disabled |

The example resamples the selected run's closed-trade net PnL 200 times with
seed 42. It records 95% intervals and the probability of falling below half of
initial capital. These are teaching settings, not universal acceptance limits.
Fewer than two trades, or missing net PnL, produces an unavailable result.
Synthetic prices and favorable resampling results provide no evidence of a real
market edge. See [validation tools](../validation-tools.md) for the calculations.

Inspect the published run with the existing report command:

```bash
python -c 'import json; print(json.load(open("/tmp/ohlryn-research/decision.json"))["verified_run"])'
ohlryn report /path/printed/by/the/previous/command
```

The output directory must be new. Pick another directory to repeat the example;
previous research records are never overwritten.

## 2. Repeat with market data and record a decision

For this example's one-hour `MomentumStrategy`, you can supply your own bot file:

```bash
python examples/research-to-live/research.py --config /path/to/research-bot.json --output /tmp/ohlryn-market-research
```

Use the shipped `examples/live-walkthrough/bot.jsonc` as the starting document.
Keep one `MomentumStrategy`, set the workspace to its strategy directory, and
put the local market data beside the config under `data/` and set `data.exchange`. State UTC
`data.start` and `data.end` ending in `Z`; this example treats the end as exclusive.
The chosen span must contain 30 training days and at least 14 test days. To give
the first window its full history as well, start `data.start` that much after
the first candle you hold.
This mode reads local files and does not fetch data or connect to the venue.
Set costs to match your assumptions before searching.
[Preparing data](data.md) explains downloads, file paths and missing data.

The grid in the script is specific to the shipped strategy; the history each
run loads is the strategy's `required_history_bars`.
For another strategy, adapt those and the selection rule together using the
[search API](../wfa-search.md). Record the hypothesis, grid and acceptance limits
before inspecting the test interval. Changing them after seeing its result makes
that interval part of your research; reserve a new unseen period for the next check.

Review the following before progressing:

- **Data and assumptions:** coverage, missing candles, trading calendar, costs,
  funding availability and position sizing match the intended experiment.
- **Selection:** enough trades to interpret the score, nearby parameter results,
  and performance on periods that did not select the parameters.
- **Robustness:** sensitivity to costs, parameter choices and trade samples.
  Resampling historical trades does not simulate a new market regime.
- **Decision:** record why you continue, revise or reject the candidate, together
  with the artifact path and the limits you will use in rehearsal.

`decision.json` records measurements and the example's rule. Add your review in
a separate note; it is not an approval receipt consumed by the order gate.

## 3. Rehearse on Binance testnet

Start with the generated `bot.json` from research on real local data. Copy it to
`testnet.json` beside it. Keep strategy parameters, timeframes, history, calendar
and `verified_run` unchanged. Replace the entire `venue` object with this one so
the demo connector is removed:

```json
{
  "exchange": "binance",
  "market": "futures",
  "position_mode": "one-way",
  "testnet": true,
  "credentials": {
    "api_key_env": "BINANCE_TESTNET_API_KEY",
    "secret_key_env": "BINANCE_TESTNET_SECRET_KEY"
  }
}
```

Install the live extra with `pip install '.[live]'`. Provide testnet credentials
through the named environment variables. Choose a dedicated testnet runtime
folder, review account margin and sizing, and keep `runtime.orders` disabled.

```bash
ohlryn live doctor --config /path/to/testnet.json
ohlryn live run --config /path/to/testnet.json --rounds 1
```

`doctor` checks configuration without connecting. Confirm that it reports a
confirmed testnet request. The short run then checks actual account observations
without submitting orders. It does not test fills or cancellation.

For an order rehearsal, explicitly set `runtime.orders` to `enabled`, repeat
`live doctor`, and follow the [order and safety controls](live-trading.md) to
initialize safety. Run on testnet long enough to observe a strategy signal.
Record order submission, fills, cancellation or timeout, and a controlled restart
using the **same runtime directory**. A period with no signals proves none of the
order path. A market fill alone does not test cancellation; exercise a supported
limit-order policy separately, backtesting it again if you change the order policy.

To watch the same order path against the live market instead of a rehearsal
venue, without an account, state `venue.paper` in place of `venue.credentials`
and keep `runtime.orders` `enabled`: orders fill in the run's own paper account
at the venue's real prices, paying the commission and slippage its backtest
assumed unless you state your own. See
[Paper trading](live-trading.md#paper-trading) for what it models and what it
does not.

Before restarting, confirm the prior process exited and the runtime lock was
released. Follow the recovery instructions in the live chapter for stale locks.
Safety halt prevents new exposure; it is not an instruction to flatten every
position. Check remaining orders and positions before ending a rehearsal.

## 4. Begin a bounded live run and observe it

Record the research artifact, testnet evidence, code revision, account settings,
capital limit, stop conditions and recovery procedure. Set up a separate mainnet
bot/runtime and mainnet credentials. Review the venue endpoint, margin and sizing
again; testnet balances and fills do not establish mainnet execution quality.

Repeat the orders-disabled account check, then use the
[mainnet canary guide](mainnet-canary.md) for the bounded order-enabled trial.
It explains observation evidence and stop conditions. Shipping, rollback and
receipts are covered by [Deploying a bot](deploying.md); preparing the server
itself remains yours.

## 5. Feed live results back into research

Once a runtime has records, read them beside the research run linked by the bot:

```bash
python examples/research-to-live/compare.py --bot /path/to/live-bot.json --runtime /path/to/runtime > comparison.json
```

You can try the same command with the offline output's `bot.json` and its missing
`runtime` directory. It reports `artifact-not-recorded`, without creating a runtime
or substituting zero PnL. With live records it includes gross/net results, actual
cost availability, trading dates, open trades and strategy breakdowns.

Confirm the runtime belongs to that bot and uses the same settlement currency.
A matching strategy ID does not prove account or build identity. Different or
empty strategy IDs are marked explicitly. Compare periods, position sizes and
open exposure before interpreting totals; the tool does not subtract unlike
periods or produce an investment verdict. It also does not align individual
historical signals with live fills automatically.

Use the orders and event log to investigate signal timing, fills and fees.
Record an explanation and a new hypothesis when the behavior differs from your
assumptions. Preserve the old artifact, change the research inputs, and repeat
research and rehearsal before applying changed strategy settings live.
