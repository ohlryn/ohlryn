# Portfolio targets

`IStrategy.portfolio_rebalance_enable = True` opts into a portfolio transaction
in the event-driven backtest and live driver. The default remains disabled.
Implement `portfolio_request(current_time, instrument_ids)` and asynchronous
`portfolio_weights(request, instrument_ids)`. Import `PortfolioRequest`,
`PortfolioTarget`, and `PortfolioWeight` from `ohlryn.strategy`.

The request identifies a closed signal bar, code/config revision, data fingerprint
and data-through time, required long/short counts, and a relative size deadband.
Return `None` before the first eligible signal. Weights must be positive, sum to
one, cover exactly those counts, and name distinct analyzed instruments. Publish
the entire universe before computing this request. Include every effective
strategy parameter and every ranking input in the identity; do not include data
after the signal bar. The engine also includes capital allocation in the revision.

`portfolio.target.v1:{strategy_id}` stores the immutable target before any order.
The same request restores the saved weights without calling `portfolio_weights`.
A new signal, revision, or data fingerprint creates a new target. The strategy's
`portfolio_snapshot` exposes the bound target to its callbacks. Independent signal
entries/exits, `rank_candidates`, `custom_exit`, and `adjust_trade_position` do not
drive execution in this mode; the portfolio owns their diff. Stop loss, take
profit, liquidation, and account risk controls still apply.

Live snapshots `account.total_equity * capital_weight` once, then uniformly
scales all slots to available margin and the risk entry scale. Unrealized PnL is
already in total equity. Exchange quantity rounding and minimums are checked for
all targets and all known close/reduce deltas before the first rebalance order.
A protective exit can still interrupt an inadmissible rebalance. The backtest
uses its canonical account admission: retained unrealized gains are not spendable
cash; projected realized gains and released margin determine its uniform scale.
Fees/slippage can still leave a target incomplete; the final check is authoritative.

Execution proceeds through CLOSE, REDUCE, SYNC, OPEN, INCREASE, RECONCILE. A live
phase advances only after terminal fills, durable fill projection and fresh venue
position/balance agreement. Opens are sequential. Each command identity is saved
before submission in `portfolio.execution.v1:{strategy_id}`. Retired orders
require durable fill evidence; an unresolved identity blocks further orders.
The operator observation exposes the checkpoint in `selection.last_rebalance`.

Rejections, partial fills, missing slots, side/size disagreement and failed reads
remain `INCOMPLETE`; retries wait at least 60 seconds after a diagnosed failure.
A matching completed target issues no orders on restart. Protective exits, risk
interruptions, or drift after completion halt that target rather than reopening
it. Recovery requires a new target or explicit operator investigation; changing
checkpoint data by hand is not an automatic recovery procedure.

This initial contract requires one strategy configuration (no pair overrides).
Live requires market execution and local stop/take-profit placement; resting
protective orders are refused. Orders still pass through the runner's admission
and coordinator. A dry run prepares/validates the target but cannot prove fill
completion. Validate the exact production universe, configuration and closed
data prefix before a separately authorized canary; synthetic parity tests do not
establish production parity.
