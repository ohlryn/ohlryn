# Research to live example

From an installed checkout, run:

```bash
python examples/research-to-live/research.py --output /tmp/ohlryn-research
```

This makes synthetic data, searches the shipped hourly MomentumStrategy, evaluates
training winners out of sample, resamples the selected test run's net trade PnL,
and publishes a backtest artifact plus an orders-disabled bot. Existing output
folders are refused. It makes no exchange connection and reads no credentials.

`--config /path/to/research-bot.json` instead reads caller-supplied local data for
that same strategy. State `data.start` and `data.end` in UTC (end exclusive here)
spanning 30 training days and 14 test days. Each window's run loads the strategy's
`required_history_bars` (200 hourly bars in the shipped bot) from before its start
as far as the data holds, so the first window reads less unless the data reaches
that far before `data.start`.
See the [English guide](../../docs/guide/research-to-live.md) or
[한국어 가이드](../../docs/guide/research-to-live.ko.md) for result interpretation,
real data preparation, testnet rehearsal and live review.

```bash
python examples/research-to-live/compare.py --bot /tmp/ohlryn-research/bot.json --runtime /tmp/ohlryn-research/runtime
```

Before a live run exists, this reports missing records rather than zero profit.
With records it shows research and live results side by side, preserving unknown
costs. The runtime-to-bot association is supplied by the operator; matching a
strategy ID does not prove account identity. This is a review aid, not automatic
signal/fill reconciliation or investment approval.
