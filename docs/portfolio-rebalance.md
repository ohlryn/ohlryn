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
after the signal bar. The engine also includes capital allocation and the instrument
universe in the revision. Set optional `next_rebalance_at` to the next cycle boundary
when a cycle must remain fixed even if its schedule changes.

`portfolio.target.v1:{strategy_id}` stores the immutable target before any order.
The same request restores the saved weights without calling `portfolio_weights`.
A changed request for the same signal, or before the saved `next_rebalance_at`,
is rejected without replacing the target. Validate code, configuration, universe
and closed signal data again on restart. A later cycle can admit a new target.
The strategy's `portfolio_snapshot` exposes the bound target to its callbacks. Independent signal
entries/exits, `rank_candidates`, `custom_exit`, and `adjust_trade_position` do not
drive execution in this mode; the portfolio owns their diff. Stop loss, take
profit, liquidation, and account risk controls still apply, including when target
validation or universe analysis fails.

Override `portfolio_rebalance_due(current_time)` to restrict when a new transaction
may start; its default is `True` for existing strategies. A false result still
prepares the target for observation, but creates no new close/reduce/open/increase
transaction. An existing transaction for that target can resume, and completed or
halted targets remain protected from automatic refills. The schedule gate does
not authorize an operator order; manual entry uses the existing explicit controls.

Live snapshots `account.total_equity * capital_weight` once, then uniformly
scales all slots to available margin and the risk entry scale. Unrealized PnL is
already in total equity. Exchange quantity rounding and minimums are checked for
all targets and all known close/reduce deltas before the first rebalance order.
A protective exit can still interrupt an inadmissible rebalance. The backtest
uses its canonical account admission: retained unrealized gains are not spendable
cash; projected realized gains and released margin determine its uniform scale.
Fees/slippage can still leave a target incomplete; the final check is authoritative.

Portfolio quantities use `IExchange.round_amount_down`: whole venue lot steps
at or below each slot's allocated amount, never nearest rounding that can grow
exposure. Binance and Bybit also floor ordinary `round_amount` and actual order
submissions (entry, add, partial reduce, and protection); price tick rounding is
unchanged. Quantity overrides through order `params` are rejected. A zero floor or one below
minimum quantity/minimum notional is skipped or locally rejected, never
raised to the minimum. Full closes retain the held-quantity cap and the existing
reduce-only policy. For market orders without a price, notional validation still
depends on the caller's price/preflight or the venue's rejection. Minimum quantity
and notional checks apply after rounding down; an untradeable slot still aborts
the entire preflight. Unsupported downward normalization fails closed.
Slot arithmetic and resize differences use decimal quantities before normalization;
normalized slot costs and their total must fit the captured allocation and budget.
Live execution no longer uses the relative size deadband: every tradable increase
or reduction is attempted. Only residuals that cannot form a valid lot/minimum
quantity/minimum-notional order are dust. The same rule applies to final
reconciliation and completed-target restart. `dust` in the transaction checkpoint
records each residual's direction, quantity, notional and fraction of captured
account equity. A missing or wrong-side slot is never dust. Untradeable full
slots still fail preflight before any close.

Held quantities are reconstructed using decimal arithmetic only when replaying
persisted fill history with the original binary arithmetic exactly reproduces
the ledger's recorded quantity. Incomplete history (including a persisted partial
fill overwritten by another fill of the same order) fails closed. Positions
without opening-fill evidence retain their recorded quantity. The ledger and
shared trade model are not modified.

`ExchangePosition.releasable_margin` optionally supplies the current, linearly
attributable margin that a close releases. Binance publishes it for cross
positions from `positionInitialMargin`, separately from the entry-cost
`initial_margin`; isolated/unknown collateral is not claimed as linear credit.
Only this strategy's same-direction quantity share is credited. Opposing ledger
owners on one net position are refused. Existing unknown connectors keep the
conservative entry-cost estimate. Unrealized PnL already in equity/free is never
added again. Other positions and order reservations remain unavailable.
After CLOSE and REDUCE, SYNC rechecks fresh positions and balance and requires
funding for the entire remaining tradable target before the first OPEN. Every
subsequent order also checks fresh free margin. Unexpected fees, slippage, price
moves or another writer can still interrupt execution; these are sizing-price
quantity limits, not a future market-value guarantee.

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
