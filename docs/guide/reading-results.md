# Reading results

A run publishes one `manifest.json` and five datasets under `data/`.

```
runs/walkthrough/manifest.json
runs/walkthrough/data/trades.jsonl
runs/walkthrough/data/orders.jsonl
runs/walkthrough/data/equity.jsonl
runs/walkthrough/data/costs.jsonl
runs/walkthrough/data/liquidations.jsonl
```

**A computed report is not part of the artifact.** The artifact is immutable raw
record; a report is a query over it. It can be rebuilt at any time, so there is
no reason to store it.

## The five datasets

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

The three `initial_*` fields and `entry_execution_price` are **anchored at
entry** and no exit overwrites them. `quantity` and `gross_pnl`, by contrast,
describe the whole round trip — `quantity` grows when a position is added to and
shrinks when it is partly closed. Use `initial_*` when you are valuing the risk
taken at entry.

`exit_reason` says why a position closed: `signal`, `stop_loss`, `take_profit`,
`liquidation`, and **`end_of_data`** — the last one is not a signal the strategy
gave but **the run flattening a position because the candles ran out**. Counting
those together attributes to the strategy a close it never decided.

`orders` is the **fills that actually happened**. Where `trades` summarises one
round trip as a row, `orders` unfolds the fills that made it, in time order.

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

The gap between `requested_price` and `fill_price` is **where slippage was
actually paid**. `trade_id` joins back to `trades`, so on a position that scaled
in and partly closed you can read "when, and at what price" per fill rather than
from the round-trip summary. An order that never filled is not published —
nothing moved.

An `equity` row carries `equity` plus `min_equity` (against the worst mark
supplied) and `realized_equity` (the account with every open mark removed).

`costs` is per-component events: `commission`, `slippage`, `funding`. **Slippage
is already in the execution price, so it must not be debited again** — the
slippage entries in `costs` are for reporting.

`liquidations` is forced closes. It is **present even with zero rows**, because
a run that liquidated nothing and a run that kept no liquidation ledger are
different facts.

## What the manifest records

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

**These fingerprints answer "why did the numbers change?"** Edit the config and
`spec_fingerprint` moves; edit the strategy source and `strategy_fingerprints`
moves; change the candles and `data_fingerprints` moves; change the observed
funding settlements and the `funding:8h` series fingerprint moves.

`strategy_fingerprints` attests the strategy's **source** — changing one line of
a docstring moves it. The behaviour can be identical and the attestation still
differs, which is the intent.

The manifest records **no** seed and no build version. The loop consumes no
randomness, and release identity is not something this layer knows.

The full rules are owned by the
[run artifact reporting contract](../run-artifact-reporting.md).

## Reports — registered metric sets

For the meaning of every summary-grid label, cost signs, drawdown basis, and a
map of all registered definitions, see the
[report metric reference](../report-metrics.md).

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

(Trimmed to a few metrics for space.)

**A definition's name states its accounting basis.** `trade-quality` scores on
net of costs (`net_pnl`); the `gross-` prefixed definitions score before costs
(`gross_pnl`). The two diverge on any trade where fees flip the outcome, so
check the name for which one you are reading. Why both exist is in
[Accounting basis](advanced.md#accounting-basis--gross-and-net).

Values are not rounded for display; ten digits are kept. Rounding is the
reader's job.

## What `unavailable` means

Every metric answers with a `state` as well: `present`, `not_applicable`, or
`unavailable`.

```json
"annualized_r_multiple": {
  "reason": "observation-window-spans-no-whole-day",
  "state": "unavailable",
  "unit": null,
  "value": null
}
```

**`unavailable` means two different things, and it is `reason` rather than
`state` that says which.** One is "that dataset is absent"; the other is "the
value is undefined" — profit factor with no losing trades, an annualisation over
a window shorter than a day.

**Do not narrow this to zero.** In a drawdown metric, zero reads as "there was no
loss", so a missing measurement arrives disguised as a healthy number. A ratio
with an empty denominator is `unavailable`, not `0`. Counts and sums, on the
other hand, stay a `present` `0` — **zero trades is a fact, not a missing
measurement.**

---
