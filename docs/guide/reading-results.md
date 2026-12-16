---
title: "Read the results"
section: "Get started"
open_sections: 2
guide_step: reading-results
---

# Check the first trade’s costs {#reading-results}

Costs increase the first trade’s loss by about **4.80 USDT** in the synthetic example.

## The first trade {#follow-the-first-trade}

<figure class="loss"><figcaption>DEMO/USDT · Feb 10 → Mar 4 · USDT</figcaption><div><span>Before costs</span><i style="width:59.7%"></i><b>−7.11</b></div><div><span>After costs</span><i style="width:100%"></i><b>−11.91</b></div></figure>

The fill price already accounts for slippage. Deducting it again would count it twice.

<details class="opt" markdown="1">
<summary>Find the trade in the saved file</summary>

Compare `gross_pnl` and `net_pnl` for the first row in `runs/walkthrough/data/trades.parquet`.

</details>

## The whole account {#compare-with-the-full-run}

| Metric | Example | Meaning |
|---|---:|---|
| Trades | 5 | All trades, including the one above |
| Return | 13.84% | Change from starting to final equity |
| Maximum drawdown | −1.07% | Largest decline from a previous equity peak |

<details class="opt" markdown="1">
<summary>Reopen the report</summary>

```bash
ohlryn report runs/walkthrough --definition generic-summary
```

</details>

[Find the example data file →](data.md)
{ .guide-next }

[Metric definitions](../report-metrics.md) · [Download market data →](market-data.md)

<details class="opt" markdown="1">
<summary>Files and raw records</summary>

Open the artifact folder printed at the end of the run. It contains
`manifest.json` and five datasets under `data/`. Start with trades and costs
when checking what happened; use reports to calculate summary numbers.

```
runs/walkthrough/manifest.json
runs/walkthrough/data/trades.parquet
runs/walkthrough/data/orders.parquet
runs/walkthrough/data/equity.parquet
runs/walkthrough/data/costs.parquet
runs/walkthrough/data/liquidations.parquet
```

The artifact keeps the raw records unchanged. Every dataset is a Parquet table,
one column per record field; `pandas.read_parquet` opens any of them. A
computed report is not saved inside it: you can calculate a report from those
records whenever you need one.

</details>

## Trade and cost files {#the-five-datasets}

Use this list to choose which file to inspect:

```json
{
  "entry_execution_price": 116.113218,
  "entry_time": "2026-02-10T00:00:00.000000Z",
  "exit_reason": "signal",
  "exit_time": "2026-03-04T00:00:00.000000Z",
  "gross_pnl": -7.110439398897446,
  "initial_entry_price": 116.113218,
  "initial_quantity": 34.4491356703248,
  "initial_stop_loss": null,
  "instrument_id": "DEMO/USDT",
  "net_pnl": -11.906173135258108,
  "quantity": 34.4491356703248,
  "side": "long",
  "strategy_id": "crossover-spot",
  "trade_id": "walkthrough:trade:00000000"
}
```

**`trades` describes each round trip.** The three `initial_*` fields and
`entry_execution_price` keep their entry values even after exit. Use them to
measure the risk taken at entry. `quantity` and `gross_pnl` describe the round
trip; quantity increases when you add to a position and decreases on a partial close.

Check `exit_reason`: it can be `signal`, `stop_loss`, `take_profit`,
`liquidation`, or `end_of_data`. The last means Ohlryn closed the position
because it ran out of candles. Keep that separate from exits chosen by the strategy.

**`orders` lists actual fills in time order.** It lets you inspect the individual
fills behind a trade:

```json
{
  "effect": "open",
  "event_id": "walkthrough:order:00000000",
  "fill_price": 116.113218,
  "quantity": 34.4491356703248,
  "realized_pnl": 0.0,
  "requested_price": 116.09,
  "timestamp": "2026-02-10T00:00:00.000000Z",
  "trade_id": "walkthrough:trade:00000000"
}
```

Compare `requested_price` with `fill_price` to see slippage. Join `trade_id`
back to `trades` to inspect when and at what price a position was increased or
partly closed. Unfilled orders do not appear in this dataset.

**`equity` records account value.** Each row includes `equity`, `min_equity`
(using the worst supplied mark), and `realized_equity` (excluding all open
position marks).

**`costs` records commission, slippage, and funding events.** Slippage is already
included in the execution price. Do not subtract it from cash again; the
slippage entries here are for reporting.

**`liquidations` records forced closes.** The dataset exists even when it has
zero rows. An empty recorded list confirms there were no liquidations;
a missing list cannot confirm that.

## Inputs recorded in the manifest {#what-the-manifest-records}

Use the manifest to find out which inputs produced the result:

```json
{
  "artifact_content_fingerprint": "...",
  "created_at": "2026-07-01T00:00:00.000000Z",
  "data_fingerprints": {"DEMO/USDT": "...", "DEMOPERP/USDT:USDT": "..."},
  "schedule_fingerprints": {"crossover-spot": "..."},
  "series_fingerprints": {"DEMOPERP/USDT:USDT:funding:8h": "...", "DEMOPERP/USDT:USDT:open_interest:1d": "..."},
  "strategy_fingerprints": {"crossover-spot": "...", "crossover-perp": "..."},
  "spec": { ... },
  "spec_fingerprint": "...",
  "engine_version": "0.0.1a0",
  "run_id": "walkthrough"
}
```

A **fingerprint** is a digest that changes when the recorded input changes.
`spec_fingerprint` tracks config changes. `strategy_fingerprints` tracks strategy
source changes. `data_fingerprints` tracks candle changes. The `funding:8h`
series fingerprint tracks changes to recorded funding settlements.

Strategy fingerprints cover the source text. Even a docstring edit changes
them, though the strategy may behave exactly the same.
The manifest records neither a seed nor a build version: the loop uses no
randomness, and this layer does not record release identity. See the
[run artifact reporting contract](../run-artifact-reporting.md) for the full rules.

## Report definitions {#reports--registered-metric-sets}

Run the report commands below against the saved artifact. The
[report metric reference](../report-metrics.md) explains summary labels, cost
signs, drawdown calculations, and all registered metric sets.

```bash
ohlryn report --list
```

```
annual-drawdown-profile
cost-breakdown
drawdown-profile
generic-summary
gross-annual-attribution
gross-attribution
gross-r-multiple
gross-running-capital-quality
gross-trade-quality
growth-profile
statistical-validation
trade-quality
```

```bash
ohlryn report runs/walkthrough --definition generic-summary
```

```json
[
  {
    "definition_id": "generic-summary",
    "definition_version": 1,
    "metrics": {
      "roi": {"reason": null, "state": "present", "unit": "percent", "value": 13.8374143677},
      "mtm_mdd": {"reason": null, "state": "present", "unit": "percent", "value": -1.0684561287},
      "trade_count": {"reason": null, "state": "present", "unit": "count", "value": 5},
      "cost_total": {"reason": null, "state": "present", "unit": "amount", "value": 151.6900356163}
    },
    "reporting_currency": "USDT",
    "run_id": "walkthrough"
  }
]
```

The displayed examples above show only a few metrics to save space.

Check the metric set's name before comparing results. `trade-quality` uses
profit **after costs** (`net_pnl`). Names beginning with `gross-` use profit
**before costs** (`gross_pnl`). Fees can turn a winning trade into a losing one,
so the two answers can differ. See
[Accounting basis](advanced.md#accounting-basis--gross-and-net).

Report output keeps ten digits rather than rounding values for display.
Round them yourself if needed.

## Missing values {#what-unavailable-means}

Read the metric's `state` as well as its value. The states are `present`,
`not_applicable`, and `unavailable`:

```json
"annualized_r_multiple": {
  "reason": "observation-window-spans-no-whole-day",
  "state": "unavailable",
  "unit": null,
  "value": null
}
```

For `unavailable`, read `reason`. It may mean a dataset is missing, or the
number cannot be defined. Examples include profit factor with no losing trades
and annualized results over a window shorter than a day.

Do not replace `unavailable` with `0`. A zero drawdown would say there was no
loss, which missing evidence cannot tell you. Ratios with an empty denominator
are unavailable. Counts and sums can still be `present` with value `0`:
zero recorded trades is a valid result.

---
