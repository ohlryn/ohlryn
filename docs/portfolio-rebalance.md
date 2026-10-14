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

Candle strategies can return `candle_portfolio_request(self, current_time,
instrument_ids, ...)` from their existing request callback. Declare `signal_at`,
`data_through`, `next_rebalance_at`, `history_bars`, `min_history_bars`, the slot
counts and deadband. The helper owns source/public-parameter identity, numeric
candle normalization and request caching; strategies still own their ranking and
must declare a window covering every ranking input. History lengths are positive
integers. Successful admission enables reuse until the next boundary; failed
admission retries the data, and a fresh strategy instance validates it on restart.
Automatic parameter identity covers class-declared `str`, `bool`, `int`, `float`,
`list` and `dict` defaults and their current instance values. Strategies with
instance-only settings or other default types must provide their own complete
revision through `PortfolioRequest`. Custom non-candle identities can also
continue returning `PortfolioRequest` directly.

`portfolio.target.v1:{strategy_id}` stores the immutable target before any order.
The same request restores the saved weights without calling `portfolio_weights`.
A changed request for the same signal, or before the saved `next_rebalance_at`,
is rejected without replacing the target. Validate code, configuration, universe
and closed signal data again on restart. A later cycle can admit a new target.
The strategy's `portfolio_snapshot` exposes the bound target to its callbacks. Independent signal
entries/exits, `rank_candidates`, `custom_exit`, and `adjust_trade_position` do not
drive execution in this mode; the portfolio owns their diff. Stop loss, take
profit, liquidation, and safety-control still apply, including when target
validation or universe analysis fails.

Override `portfolio_rebalance_due(current_time)` to restrict when a new transaction
may start; its default is `True` for existing strategies. A false result still
prepares the target for observation, but creates no new close/reduce/open/increase
transaction. An existing transaction for that target can resume, and completed or
halted targets remain protected from automatic refills. The schedule gate does
not authorize an operator order; manual entry uses the existing explicit controls.

Live snapshots `account.total_equity * capital_weight` once, then uniformly
scales all slots to available margin. Unrealized PnL is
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

Held quantities use decimal reconstruction when either the binary or decimal
fill total exactly matches the ledger. Legacy differences within four adjacent
float spacings (ULPs) retain the recorded current quantity; genuinely incomplete
fill history still fails closed. New partial-fill increments are stored separately,
including fills of the same order. Venue fill aggregation, net strategy quantities
and external residuals use decimal arithmetic. Positions without opening-fill
evidence retain their recorded quantity.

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

Execution proceeds through CLOSE, REDUCE, SYNC, OPEN, INCREASE, RECONCILE.
Every eligible order in one phase is planned and returned in the first dispatch
round. The runner submits them sequentially through the existing safety, risk,
ownership and leverage admission; it does not wait for each final fill or the
next scheduled decision before submitting the next order. A refusal, uncertain
submission or blocked admission holds the remaining unsent commands.

A phase advances only after all terminal fills, durable ledger projection and
fresh venue position/balance agreement. Close/reduce phases finish before any
new exposure, including a reversal of the same instrument. Reservations cover
all owners' pending exposure as well as the strategy's unsent plan. Venue-used
margin is compared with explicit current releasable position margin, never entry
cost. When current position margin is unknown, a saved phase observation credits
new used-margin growth only across unchanged position/price fingerprints. Confirmed
credits are retained per pending identity across other normal fills and reduced on
reservation release; a position/price change cannot create new credit. Unknown
older reservations remain reserved. Reflected reservations are not subtracted twice.

`portfolio.execution.v2:{strategy_id}` stores the entire phase plan, client IDs,
unsent/submitting/accepted/filled/failure evidence and per-order reserved margin
before transport. Partial dispatch resumes saved unsent identities only.
An ambiguous identity is retained and reconciled through the coordinator;
absence from its retired book requires durable fill evidence, never a new ID.
The old single-pending v1 state is migrated atomically with a `MIGRATED_V2` fence
in `portfolio.execution.v1:{strategy_id}`. Older engines reject that phase;
downgrading requires an explicit migration, not loading stale v1 state.
Split rebalance fills preserve their individual quantity/PnL history in the same
ledger transaction and retain one cumulative order total for cost reconciliation.

Successful fill/terminal projection queues a coalesced portfolio-only wakeup.
The owning runner consumes it after coordinator locks release, rechecks admission
and advances only while state changes. It neither reenters event delivery nor
reevaluates ordinary/ranking strategies ahead of their candle close. Signals queued
while storage/transport is awaited belong to the next resume pass, even when the
current progress token is unchanged; an empty queue clears its wake event. The
stream reconnection audit and the restart recovery remain the path for missed
events; the periodic account audit only observes.

Normal ACK/partial-fill waits remain RUNNING and send no Telegram progress alert.
Confirmed rejections, terminal partial cancellation/expiry, missing slots,
side/size disagreement and failed reads are INCOMPLETE; diagnosed failures wait
at least 60 seconds before retry. Accepted orders keep their identities and
reservations. Confirmed failures release only their remaining reservation; the
next diff uses actual holdings. Final completion compares instruments, direction,
normalized quantity and permitted dust, not ACK/submission counts.

On a venue that takes no market order (`MARKET_ORDERS_SUPPORTED = False`, for
example KIS) every phase order is a limit priced through the current price: a buy
`runtime.portfolio_limit_orders.offset_bps` (30 bps by default) above it, a sell
the same below it, with the price tick rounded on the side that never carries a
fill past that offset (down to buy, up to sell) — except on a low price where the
offset is less than a tick and would round away, which is quoted one tick through
the price instead. A cash account checks buying
power at the order's price, so target, SYNC and increase quantities are sized at
that limit rather than at the current price. An order held while an earlier one
was answered has a stale price and a size funded at that price, so it is never
sent: it is let go, and once the rest has settled the phase is planned again from
the account and the price then, with whatever was refused or blocked most recently
last, so an instrument the venue keeps refusing (a halted ticker) cannot hold the
rest of its phase, a close included. An order's deadline is
`requote_seconds` (60 by default); one cancelled or expired unfilled at it is
retired rather than INCOMPLETE, and once the phase's other orders have finished
what the ledger still lacks is planned again from the price then. A partial fill
stays in the ledger and only the remainder is quoted again. An instrument and side
still unfilled after `max_quotes` quotes (5 by default) halts the rebalance and
sends the reason as an INCOMPLETE alert. The count is read off the checkpoint, so
it carries across a restart. A rejection is never quoted again and follows the
confirmed-failure rule above. There is no fallback to a market order. An order an
operator cancels before its deadline also counts as one quote.

A matching completed target issues no orders on restart. Protective exits,
risk interruptions and completed-target drift halt the target. Pending owned
rebalance entries are canceled on a halt; protection/cleanup continues without
automatic refills. Halt/retry state applies to that target only. A later validated
cycle can start a different target after existing pending orders finish and fresh
account admission succeeds, including after restart. Recovery of the halted target
itself requires explicit operator investigation; changing checkpoint data by hand is not an automatic recovery procedure.
`selection.last_rebalance` exposes phase, order states, `progress` counts and
unfinished symbols. No fixed slot count or investment fraction is engine-wide.

This initial contract requires one strategy configuration (no pair overrides).
Live requires market execution (or, on a venue that takes no market order, the
limit quoting above) and local stop/take-profit placement; resting
protective orders are refused. Orders still pass through the runner's admission
and coordinator. A dry run prepares/validates the target but cannot prove fill
completion. Validate the exact production universe, configuration and closed
data prefix before a separately authorized canary; synthetic parity tests do not
establish production parity.

## Target-oriented strategy interface

`PortfolioStrategy` adds declarations (`data: PortfolioData`, `schedule`) and one
`async compute_target(PortfolioContext) -> TargetDecision` investment callback.
Existing `IStrategy` and the long-only allocation `compute_weights` protocol remain
compatible. `PortfolioContext` extends `AllocationContext`; ranking, selection,
dynamic investment and unequal instrument weights remain ordinary strategy code.

Weights are positive fractions of **allocated strategy capital**, with direction
specified separately and leverage retained in execution configuration. Weights plus
cash sum to one. An 80% investment of a 95% account allocation targets 76% of equity.
`allocate`, `keep`, `cash` and `unavailable(reason)` distinguish replacement,
preservation, liquidation and failure. Cash-only liquidation does not require an
entry risk allowance. Optional long/short counts constrain strategies such as sampletrend;
they are not global constants.

Schedules include anchored `IntervalSchedule`, calendar `MonthEndSchedule` (with
timezone) and `DateSchedule`. Scheduling boundaries are distinct from the last
completed UTC candle boundary. Exchange calendar admission remains separate; month
end does not silently mean business month end. Off-cycle startup previews the last
decision without opening a new transaction; existing transactions can resume.
Completed or risk-halted targets are not automatically refilled. This version uses
cycle preservation, not continuous target tracking.

Frames are detached point-in-time copies. Nested params, holdings and business state
are read-only. `PortfolioData(include_holdings=True)` exposes side, amount, entry
price and stake, frozen as decision inputs before execution. Subsequent fills do not
invalidate the original decision. `additional_data=((instrument, timeframe), ...)`
exposes declared auxiliary candles in `context.additional_data` and fingerprints
them too. The runtime provider must supply these inputs; missing auxiliary data fails
admission. The interface does not silently acquire undeclared external sources.
Return optional diagnostics and business state as finite JSON values; the engine
owns hashing, caching, persistence and recovery. For example, a variable-count,
unequal-weight momentum strategy can be written as follows:

```python
from datetime import UTC, datetime, timedelta
from ohlryn.models.trade import PositionSide
from ohlryn.strategy import (
    PortfolioStrategy, PortfolioData, IntervalSchedule,
    PortfolioWeight, TargetDecision,
)

class MomentumPortfolio(PortfolioStrategy):
    investment = 0.8
    data = PortfolioData(history_bars=61, min_history_bars=61)
    schedule = IntervalSchedule(datetime(2026, 1, 6, tzinfo=UTC), timedelta(days=14))

    async def compute_target(self, context):
        scores = {
            pair: float(frame.close.iloc[-1] / frame.close.iloc[0] - 1)
            for pair, frame in context.price_data.items()
            if len(frame) >= 61
        }
        positive = sorted((p for p in scores if scores[p] > 0),
                          key=scores.get, reverse=True)[:5]
        if not positive:
            return TargetDecision.cash()
        total = sum(scores[p] for p in positive)
        invested = context.params['investment']
        return TargetDecision.allocate(
            tuple(PortfolioWeight(p, PositionSide.LONG, invested * scores[p] / total)
                  for p in positive),
            cash_weight=1 - invested,
            diagnostics={'scores': scores},
        )
```

Extended targets use document v2; v1 targets remain readable. A rollback must not
assume old binaries understand newly persisted target/transaction metadata.
Portfolio simulation no longer treats percentage deadbands as completion. Normalized
quantities survive the slippage execution seam; prices and costs change expenditure,
not lot quantities. Completion and restart share minimum-order dust policy, recording
residual notional and equity fraction.

Simulation lot constraints are optional `InstrumentSpec.quantity_step`,
`min_quantity` and `min_notional` fields (also accepted in instrument JSON). They
are enforced by portfolio execution and included in canonical spec/artifact and
checkpoint identity. Omission preserves continuous-unit simulation; it is not proof
of exchange-minimum parity. The live adapter uses venue metadata. Price tick
rounding and existing stake-driven signal strategies are unchanged.
