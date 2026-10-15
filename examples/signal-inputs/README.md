# Signal inputs example

These files are **synthetic fixtures**, not market history. One strategy trades
two perpetual contracts on the bot's venue (`binance`) and decides which to hold
on the daily closes of the US funds they track, read from the US store as
**signal inputs**. The funds are never traded; a weight given to one would be
refused.

From the repository root:

```sh
uv run ohlryn doctor --config examples/signal-inputs/binance-fund-signals.jsonc --data examples/signal-inputs/data
uv run ohlryn backtest --config examples/signal-inputs/binance-fund-signals.jsonc --data examples/signal-inputs/data --output /tmp/ohlryn-signal-runs
```

The funds' bars come from two source layers, stamped differently on purpose:
`eodhd/us/1d/` to 24 March 2026 at 00:00 UTC of each session date, and
`kis/us/1d/` from 25 March at 00:00 New York time. The declaration names
`eodhd` as the main source, so its layer is read first and the broker's rows
fill only the sessions it lacks. The strategy reads one frame per fund indexed
by session date either way.

Each week the cycle reads the sessions closed by its decision. The last one
the NYSE calendar closed must be stored: one that is not holds the cycle (the
backtest logs it as incomplete; a live run tells the operator and asks again
at its next decision) instead of deciding on an older session. The run
manifest records what each fund was read from under
`input_sources["signal:us:eodhd:SPY:1d"]`.

See [Signal inputs](../../docs/guide/data.md#signal-inputs-deciding-on-data-the-venue-does-not-quote).
