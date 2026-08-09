# Mark and liquidation risk kernel

How an open position is marked, and how a breach is decided under cash, cross and isolated margin.

Every run declares both `mark_policy` and `liquidation_policy`; neither has an
implicit default. The exact mark identifiers are `position_worst` and
`underlying_netting`. `maintenance_margin_rate` is a finite decimal fraction in
`[0, 1)`. Cash requires `position_worst` and rate `0`. Cross and isolated require
a rate strictly between `0` and `1`; only cross may use `underlying_netting`,
while isolated requires `position_worst`.

`ohlryn.backtest.evaluate_liquidation` is a pure, storage-agnostic risk kernel.
It accepts exact immutable `RiskPosition` values, a unique instrument registry,
and exactly one keyed `Candle` for every active instrument. Position IDs and
registry instrument IDs must be unique, position leverage cannot exceed the
account limit, and missing or excess candle keys fail before evaluation. All
active candles must have exactly the same `open_time`, so one decision never
mixes evaluation timestamps. `InstrumentCandle` does not carry a timeframe, so
the caller must also supply every active candle from the same timeframe and
evaluation interval; equal `open_time` alone does not prove that condition.
Active instruments must settle in the account settlement currency: an FX-series
declaration alone is insufficient because this kernel receives no FX rate
values. Unused registry instruments do not participate in this preflight. It
returns an immutable
`LiquidationDecision` containing the resolved marks, detailed forced-close
events, affected position IDs, and cross-account summary fields. The decision
is not an execution receipt and does not mutate cash or positions.

With `position_worst`, longs mark at candle low and shorts at candle high.
`underlying_netting` first groups signed absolute close notional by the exact
`InstrumentSpec.currency`: a net-long group marks every member at its low, a
net-short group at its high, and a flat group at close. Currency aliases and
cross-currency netting are not inferred. Each raw numeric exposure operand is
normalized to an exact rational before multiplication and aggregation, avoiding
binary-float drift and underflow in this sign-only decision. If close-notional is
zero, signed base exposure determines the direction; only a group flat on both
measures marks at close.

Cash resolves marks and never liquidates. Cross computes
`equity = current_cash + sum(unrealized_pnl)` and
`maintenance = sum(abs(mark * quantity * multiplier) * rate)`. Equity from one
position therefore offsets another under shared collateral. A breach occurs at
`equity <= maintenance`; every open position receives a forced-close event at
its resolved mark, the decision sets the terminal equity override to `0`, and
the run is marked stopped. With no open positions, maintenance is zero: zero or
positive cash continues, while negative cash is terminal insolvency and stops
with the same zero-equity override but no forced-close events.

Isolated evaluates each position independently. Its liquidation prices are
`entry * (1 - 1 / leverage + rate)` for a long and
`entry * (1 + 1 / leverage - rate)` for a short. Equality at the candle low or
high is a breach. Only breached positions receive events; unaffected positions
remain active and the run does not stop. Isolated evaluation requires a
strictly positive entry price. To preserve this conservative price formula,
isolated event maintenance uses entry notional,
`abs(entry * quantity * multiplier) * rate`; cross maintenance instead uses
current marked notional as described above.

`ohlryn.backtest.calculate_maintenance_margin` exposes that per-position
requirement on its own, so a caller holding its own position book computes the
same number without restating the arithmetic. It takes a keyword-only
`mark_price`, `quantity`, `multiplier`, and `rate`, returns
`abs(mark_price * quantity * multiplier) * rate` unrounded, and rejects a
non-finite mark, a non-positive quantity or multiplier, and a rate outside
`[0, 1)`. Notional is absolute, so a negative mark never yields a negative
requirement. The caller owns which price counts as the mark and how the
per-position requirements aggregate; `evaluate_liquidation` computes both its
cross sum and its isolated event maintenance from the same single arithmetic
definition. Validation belongs to the public boundary, not to the kernel's
per-candle evaluation loop, so the kernel reaches that shared arithmetic
directly from values its own specs already validated.

`margin.cash` covers one long cash position, the entry sufficiency check, and
per-event cash risk evaluation; the event-driven runtime refuses a cash account
outright, because it resolves no cash-account liquidation. `margin.cross` and
`margin.isolated` are applied by that runtime, long and short alike, at the
leverage each strategy declares. This kernel does not implement partial
liquidation or ADL, and the capability manifest states what each runtime applies
of what it offers.
