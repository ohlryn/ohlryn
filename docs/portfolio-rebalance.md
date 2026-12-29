---
title: "Rebalancing"
section: "Engine behavior"
purpose: "Find the callbacks that adjust multiple instruments together."
---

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
the entire universe before computing this request.

Include every effective
strategy parameter and every ranking input in the identity; do not include data
after the signal bar. The engine also includes capital allocation and the instrument
universe in the revision. Set optional `next_rebalance_at` to the next cycle boundary
when a cycle must remain fixed even if its schedule changes.

Candle strategies can return `candle_portfolio_request(self, current_time,
instrument_ids, ...)` from their existing request callback. Declare `signal_at`,
`data_through`, `next_rebalance_at`, `history_bars`, `min_history_bars`, the slot
counts and deadband.

The helper owns source/public-parameter identity, numeric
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

The same predicate bounds how long a target is tried. On a venue quoted in limits
(below), a target left unfinished at a session's end is carried to the next
session only while the strategy would still start it; carried into a session
where it is no longer due, it stops.

A start window that passes with no cycle of
its target started -- no target could be prepared (missing candles or reference
data), the start failed, the run stopped partway -- sends one `리밸런싱 건너뜀`
notification with the last reason seen. So does a target first met outside its
window and never started: the run was down for the whole window, or was deployed
after it. Each is announced once, restarts included, and nothing is ordered for it.

Outside the strategy's `calendar` a portfolio decision is held rather than
answered, and asked again when the next session opens. A daily candle closes at
midnight UTC, when no US session is open, so a US-equity portfolio decides at the
open.

Both engines obtain portfolio budgets through the existing
`get_capital(strategy_id, include_unrealized=...)` path used by strategy callbacks.
`strategy_params.capital_basis` selects `account_equity` (wallet plus all owners'
unrealized PnL, weighted once) or `realized` (wallet, weighted once).

`PortfolioStrategy` keeps `account_equity` as its default; a strategy declaring
`realized` retains that default. Live refreshes the executor from the same fresh
wallet/PnL observation used for margin preflight. Budget and basis freeze for
the cycle; a new account reading does not cause a refill. A basis change on
the same frozen target is refused.

`capital_weight` caps the budget the quantities are sized from, and nothing after
that. While orders go out, two things are checked: that an instrument's holding,
its orders still in flight and the order about to be sent stay within the sized
quantity, and that the free balance pays for what is left. The current value of
the holdings is not compared with the budget again, so a price that rises
mid-round neither cuts an order nor keeps a filled target from completing.

Before each increase, saved orders that would carry a holding past its sized
quantity are released, for example after the same instrument was adopted to the
strategy. If a quantity is still missing, it is planned again from the holding.

When the free balance cannot pay for the remaining market orders, the round stops
as `INCOMPLETE` without cutting any quantity. `reason` states the amount needed
and the amount available, and one alert reports the shortage. Each retry compares
the remaining orders with the balance at that time. Between retries, orders of one
phase also stay within the balance the phase started from less what it has
already sent, so a venue balance that trails its own fills funds nothing twice.

Limit orders have one downward adjustment: before increases, after
pending orders settle, if fresh free funds cannot cover the remaining target
at the ladder ceiling, scale the remaining buys uniformly and round down to
venue lots. Preserve already filled holdings; never
sell holdings for this adjustment or grow the target again when funds recover.

If a scaled opening falls below its minimum, omit that opening. If fresh funds
cover none of the remaining orders, keep the plan `INCOMPLETE` for a retry. Market orders are never cut, and opposing-owner net-margin plans
retain their existing funding rules.

For example, with USD 672.36 free and RWM at 14.255, a saved 47-share target
costs 673.3314 at the 50 bps ceiling rounded to four decimals. It is reduced to
46 shares and execution continues, even though the first quote could fund 47.

The reduced quantities and `funding_adjustment` (time, free funds, previous
required cost and before/after quantities) are checkpointed before any new
order is returned. A restart keeps that target without repeating filled closes
or refilling the removed share. The same rule covers a settled OPEN/INCREASE
phase after a withdrawn quote, including targets saved by an older engine.

Same-direction ownership keeps uniform margin scaling. With opposing virtual
owners, preflight instead proves that the full target's CLOSE, REDUCE, OPEN and
INCREASE phases can be funded using the actual account net position. It never
credits a fraction of offset virtual holdings as released collateral.

A logical
close or reduction can create a new net short/long and require margin; an entry
can reduce net risk or cross zero and grow it again. Insufficient margin stops
the rebalance before its first order. Unknown/nonlinear current-margin evidence
fails explicitly rather than creating buying power.

Submission is serialized across the account, including operator orders and
resumed deferred closes. Fresh admission includes outstanding primary,
protective, cancel-requested and uncertain orders. Pending buys and sells are
considered independently, covering any partial-fill order; reflected reservations
are not subtracted twice. A later phase may spend a prior phase's observed
release, while orders in the same phase cannot depend on another slot filling
first.

Quantity precision and minimums are checked before the first rebalance
order, and every send rechecks current account/ownership evidence. Fees, price
moves or an uncertain outcome can still leave the frozen target incomplete.
A protective exit can interrupt an inadmissible rebalance. Backtests retain their
canonical cash/margin admission and final reconciliation.

Portfolio quantities use `IExchange.round_amount_down`: whole venue lot steps
at or below each slot's allocated amount, never nearest rounding that can grow
exposure. Binance and Bybit also floor ordinary `round_amount` and actual order
submissions (entry, add, partial reduce, and protection); price tick rounding is
unchanged.

Quantity overrides through order `params` are rejected. A zero floor or one below
minimum quantity/minimum notional is skipped or locally rejected, never
raised to the minimum. Full closes retain the held-quantity cap and the existing
reduce-only policy.

For market orders without a price, notional validation still
depends on the caller's price/preflight or the venue's rejection. Minimum quantity
and notional checks apply after rounding down. Unsupported downward normalization
and invalid inputs still fail preflight.

Market and limit orders share the same minimum-order rule. Skip an undersized
opening and leave its allocation in cash. Keep a same-side holding unchanged
when its whole target is below minimum. Execute valid exits even when no
openings are possible.

A full close of a holding the target drops or flips is not held to the minimum
order value when it can go reduce-only, which venues exempt from that minimum.
Live, the account's net position must hold at least that much on the same side;
decrease admission checks it again and sends the order reduce-only. The
backtests exempt futures pairs and hold spot sales to the minimum. The minimum
quantity and lot step always apply, and so does the minimum order value to
openings, increases and partial reductions.

If a holding cannot close, keep it and do not open
the opposite side. Its margin stays locked and its marked value still counts
toward the strategy budget. This also applies to a same-side holding retained
because the whole target is too small. Keep skipped weights in the cash
projection. Scale the remaining slots down together if needed
to fit available funds and the remaining budget.

No slot receives another
slot's unused allocation. This can leave
long and short exposure unequal. The checkpoint records `skipped_minimum` by
instrument with `null` for cash, `1` for a retained long or `-1` for a retained
short. Completion and restart use those frozen quantities. The next fresh
target rechecks the minimums.

The live driver, the Python backtest and the Rust backtest size a new target
with one calculation (`ohlryn.strategy.rebalance.size_target`, mirrored in
`crates/ohlryn-engine/src/rebalance.rs`): budget, slot quantities, lot floors,
minimums, kept holdings and the funding scale above.

Each path reads its own
account and passes free funds, released margin and cost rates as inputs, and
`tests/fixtures/portfolio-sizing.json` holds cases both languages must
reproduce exactly. The fee rate is one of those inputs: the backtests pass their
commission and slippage, live passes no fee and sizes at the price (at market)
or the ladder's ceiling limit.

A held slot counts toward its target at its
current mark, and a reduction releases its share of the holding's margin net of
costs. Openings and increases go out in target slot order. The budget covers
everything the round leaves held, a reduction too small to send included. Where
that leaves too little for every slot, sizing fills the earlier slot first and
cuts a later one to what is left, or skips it under its minimum
(`headroom_quantity`); no slot is sent more than its own target.

A backtest round that spans several candles, because an instrument has no candle
yet, follows the same rule as live: the sized quantities stand, and a candle at
which the free balance cannot admit every remaining opening and increase sends
none of them and leaves the round `INCOMPLETE` for the next candle. Backtest free
funds do not include unrealized PnL, as in the rest of the engine, and include the
modelled fees, so the two can stop at slightly different prices.

Slot arithmetic and resize differences use decimal quantities before normalization;
normalized slot costs and their total must fit the captured allocation and budget.
Live execution no longer uses the relative size deadband: every tradable increase
or reduction is attempted. Only residuals that cannot form a valid lot/minimum
quantity/minimum-notional order are dust.

The same rule applies to final
reconciliation and completed-target restart. `dust` in the transaction checkpoint
records each residual's direction, quantity, notional and fraction of captured
account equity. A missing or wrong-side slot is never dust. A completed
rebalance can include instruments left in cash and same-side holdings kept
under the minimum.

A live round that kept a dropped or flipped holding because it could not close
ends `INCOMPLETE`, not `COMPLETE`: `reason` and `progress.unfinished_symbols`
name the holding, and one alert reports it. `completed_at` is set, so the round
sends nothing more and is watched for drift like a completed one. The next fresh
target tries the close again.

Held quantities use decimal reconstruction when either the binary or decimal
fill total exactly matches the ledger. Legacy differences within four adjacent
float spacings (ULPs) retain the recorded current quantity; genuinely incomplete
fill history still fails closed.

New partial-fill increments are stored separately,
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
cost.

When current position margin is unknown, a saved phase observation credits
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

A round -- one target identity -- keeps its start in its checkpoint and in
`portfolio.result:{strategy_id}:{target_id}`. `slots` holds, for every
instrument the target names or the strategy held, the signed holding at the
start (`held`), the sizing price (`price`), `leverage`, and the first sized
quantity (`sized`, `0` for a slot left in cash).

It is written once, before
the first order, and is not changed by fills, restarts or later resizes.
`adjustments` names why a frozen target quantity differs from `sized`:
`below_minimum` (left in cash at the start), `kept_below_minimum` (a holding
kept because its trade is under the minimum), `below_minimum_at_open` (a price
move put an unopened slot under its minimum) and `funding_shortfall` (cut or
dropped to fresh funds).

Orders, fills and recovery are unchanged; together
with the existing `orders`, `amounts` and ledger fills these let a round be
reconciled from target to holding outside the engine. A split restates the
instrument's `slots` row into the new units and marks it `restated`; the
round's earlier orders stay in the old units. Rounds stored by an older engine
have neither key and restore as before.

Successful fill/terminal projection queues a coalesced portfolio-only wakeup.
The owning runner consumes it after coordinator locks release, rechecks admission
and advances only while state changes. It neither reenters event delivery nor
reevaluates ordinary/ranking strategies ahead of their candle close.

Signals queued
while storage/transport is awaited belong to the next resume pass, even when the
current progress token is unchanged; an empty queue clears its wake event. The
stream reconnection audit and the restart recovery remain the path for missed
events; the periodic account audit only observes.

Normal ACK/partial-fill waits remain RUNNING and send no Telegram progress alert.
Confirmed rejections, terminal partial cancellation/expiry, missing slots,
side/size disagreement and failed reads are INCOMPLETE; diagnosed failures wait
at least 60 seconds before retry, and the run takes the target up again at that
moment rather than at the next candle.

A venue whose position read has not yet
caught up with a fill the ledger already holds is read again every 5 seconds
while the target is under way, with no alert; a difference still there a minute
after it was first seen is INCOMPLETE. One found as a new target starts, or on a
target already complete, is reported at once.

Accepted orders keep their identities and
reservations. Confirmed failures release only their remaining reservation; the
next diff uses actual holdings. Final completion compares instruments, direction,
normalized quantity and permitted dust, not ACK/submission counts.

Strategy `execution` sets the [order method](#order-execution). Market is the default. Venues such as KIS with `MARKET_ORDERS_SUPPORTED = False` require `execution = LimitLadder(...)` to pass `live doctor` and startup.

**Limit ladder**

| Setting | Behavior |
| --- | --- |
| Price | `offset_steps_bps` defaults to 10, 30 and 50 bps. Buy above and sell below the current quote. There is no bound relative to the session open. |
| Tick size | Round buys down and sells up. Cross by one tick if the offset is smaller. |
| Cash account | Size targets, SYNC and increases at the last step’s limit. |
| Timeout | `requote_seconds` defaults to 60 seconds. If less time remains, quote the final limit until close. |

**Unfilled orders**

1. Discard stale quotes held for another order. Once the phase settles, replan with current balances and prices, placing recently rejected or blocked symbols last.
2. After cancellation or expiry, requote only the remainder one step wider. Early operator cancellation counts as a step. Rejections get no requote. There is no market fallback.
3. At the cap, report outstanding instruments, sides, quantities and prices as `INCOMPLETE`. Retry the same target from step one next session (00:00 UTC for `always_open`). Restarts resume the checkpointed step.
4. If `portfolio_rebalance_due` allows no further session, halt with a final `INCOMPLETE` instead of carrying forward. A late fill leaving no work completes the target.

A matching completed target issues no orders on restart. Protective exits,
risk interruptions and completed-target drift halt the target. Pending owned
rebalance entries are canceled on a halt; protection/cleanup continues without
automatic refills. Halt/retry state applies to that target only. A later validated
cycle can start a different target after existing pending orders finish and fresh
account admission succeeds, including after restart.

Recovery of the halted target
itself requires explicit operator investigation; changing checkpoint data by hand is not an automatic recovery procedure.
Once the cause is understood, the `resume_portfolio` operator command resumes a
stopped target -- halted, or waiting for the next session -- with no order of its
own still working.

It is planned again from what the strategy holds, its ladder
from the first step, and from then on it is carried from session to session until
it completes, past its start window: the operator asked for it. Pausing the bot
stops it again, and the next cycle's target replaces it.

To enter by hand instead, buy in the venue's own app and book
the difference to the strategy with `adopt_residual` naming its `strategy_id`;
the next resume or cycle then plans from that holding rather than buying it again
(see the operator controls guide).
`selection.last_rebalance` exposes phase, order states, `progress` counts and
unfinished symbols. No fixed slot count or investment fraction is engine-wide.

This initial contract requires one strategy configuration (no pair overrides).
Live requires the declared execution above and local stop/take-profit placement; resting
protective orders are refused. Orders still pass through the runner's admission
and coordinator.

A dry run prepares/validates the target but cannot prove fill
completion. Validate the exact production universe, configuration and closed
data prefix before a separately authorized canary; synthetic parity tests do not
establish production parity.

## Target-oriented strategy interface

`PortfolioStrategy` adds declarations (`data: PortfolioData`, `schedule`,
`execution`) and one `async compute_target(PortfolioContext) -> TargetDecision`
investment callback.
Existing `IStrategy` and the long-only allocation `compute_weights` protocol remain
compatible. `PortfolioContext` extends `AllocationContext`; ranking, selection,
dynamic investment and unequal instrument weights remain ordinary strategy code.

Weights are positive fractions of **allocated strategy capital**, with direction
specified separately and leverage retained in execution configuration. Weights plus
cash sum to one. An 80% investment of a 95% account allocation targets 76% of equity.

`allocate`, `keep`, `cash` and `unavailable(reason)` distinguish replacement,
preservation, liquidation and failure. Cash-only liquidation does not require an
entry risk allowance. Optional long/short counts constrain strategies such as the ranking example;
they are not global constants.

Schedules include anchored `IntervalSchedule`, calendar `MonthEndSchedule` (with
timezone) and `DateSchedule`. Scheduling boundaries are distinct from the last
completed UTC candle boundary. Exchange calendar admission remains separate; month
end does not silently mean business month end.

Off-cycle startup previews the last
decision without opening a new transaction; existing transactions can resume.
Completed or risk-halted targets are not automatically refilled. This version uses
cycle preservation, not continuous target tracking.

Frames are detached point-in-time copies. Nested params, holdings and business state
are read-only. `PortfolioData(include_holdings=True)` exposes side, amount, entry
price and stake, frozen as decision inputs before execution. Subsequent fills do not
invalidate the original decision. `additional_data=((instrument, timeframe), ...)`
exposes declared auxiliary candles in `context.additional_data` and fingerprints
them too.

The runtime provider must supply these inputs; missing auxiliary data fails
admission. The interface does not silently acquire undeclared external sources.
Declared signal inputs -- closed candles of symbols the strategy reads and does
not trade, from another market's store -- arrive as `context.signal_data`, read as
of `data_through`.

The engine checks every declared symbol before
`compute_target` and decides nothing while one lacks its expected session; a
weight given to a signal input is refused. See
[Signal inputs](guide/data.md#signal-inputs-deciding-on-data-the-venue-does-not-quote).
Return optional diagnostics and business state as finite JSON values; the engine
owns hashing, caching, persistence and recovery.

`ohlryn.strategy.target_stages` (mirrored in
`crates/ohlryn-engine/src/target_stages.rs`) splits a decision into three
replaceable steps: `rank(scores, long_count=, short_count=)` picks the slots
(longs from the highest score, shorts from the lowest, equal scores in input
order), `equal_weights` or `inverse_volatility_weights` allocates them, and
`volatility_scale(realized, target)` sets the exposure; `staged_target` joins
them and keeps the rest in cash.

Scores, volatility estimates, counts and targets
stay the strategy's parameters. A strategy can replace any one step with its own
function; `staged_target` records each step's output in `diagnostics["stages"]`,
so two decisions show the first step where they part.

`tests/fixtures/portfolio-target-stages.json` holds a long/short and a long-only
cash example that both languages must reproduce exactly, with one step replaced
at a time. `tests/fixtures/portfolio-decision-replay.json` runs the same kinds of
example through the Python backtest, the Rust backtest and the live driver, which
must send the same orders.

### Order execution

`execution` says how the rebalance's difference orders are sent. It is a
declaration rather than a run setting because the backtest reads it too, and a
target's identity includes it: change a ladder and the same decision is another
target, so a verified candidate no longer matches.

- `MarketOrders()` -- the default when nothing is declared: every order at market.
  A venue without market orders (KIS) refuses it rather than turning the orders
  into limits nobody chose.
- `LimitLadder(offset_steps_bps=(10, 30, 50), requote_seconds=60)` -- every order
  as a limit priced through the current price, widened step by step, as described
  under the live phases above. The steps must widen and stay under 10000 bps;
  `requote_seconds` is a positive whole number. On an `always_open` calendar each
  UTC date is a session.

Like `data` and `schedule`, `execution` may be a property computed from the
strategy's parameters, so one class can go at market in one bot document and on a
ladder in another; it is read from the configured instance everywhere. A
parameter schedule may not move it: a live run quotes every cycle on the
execution it started with, so a schedule window that would change it is refused
at start, by the backtest and by the Rust provider alike.

```python
from ohlryn.strategy import LimitLadder, MarketOrders, PortfolioStrategy

class Rotation(PortfolioStrategy):
    execution = LimitLadder(offset_steps_bps=(10, 30, 50), requote_seconds=60)
    ...

class Chosen(PortfolioStrategy):
    limit_ladder = False  # set per bot in strategy_params

    @property
    def execution(self):
        return LimitLadder() if self.limit_ladder else MarketOrders()
```

The event-driven backtest fills a ladder the way it fills market orders, because a
candle has no book: a limit priced through the price takes it at the candle's
price and the modelled slippage. What the ladder adds is its ceiling.

A limit
never fills past it, so where the modelled slippage is wider than the last step
none of the cycle's orders fill: the target stays INCOMPLETE, as a live ladder
unfilled at its ceiling does, and is tried again on the next candle while the
strategy would still start it.

Inside the ceiling the run is the market run. The
Rust provider runs market orders only and refuses a strategy that declares a
ladder. The runtime block `runtime.portfolio_limit_orders` that used to set the
ladder per bot is gone; a bot document that still states it is refused with a
pointer here.

Native pending orders wait for the instrument's current candle at the owning
strategy's timeframe and an open market/strategy session. Another owner's shorter
candle, a daily close mark, or a funding-only event cannot execute that slot.
Funding still settles; the frozen target and budget resume at the next eligible
candle without dropping waiting instruments.

For example, a variable-count,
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

Those fields are the fixed rule. An instrument may also carry `rule_history`:
entries of `effective_from`, `observed_at` and the same three constraints, in
increasing `effective_from` order. Both backtests then size each order by the entry
in force at its candle.

`observed_at` (when the rule was seen) is recorded, but only
`effective_from` decides which entry applies. Before the first entry the rule of the
time is unknown: the fixed rule stands in, or continuous units when there is none.
In the run artifact, each portfolio order on such an instrument carries a
`quantity_rule` with the rule it was sized by.

The field is the same from the Python
and Rust backtests. It holds `source` (`history`, `fixed` or `continuous`), `missing`
(the history had no entry in force, so another rule stood in), `effective_from`,
`observed_at` and the three values applied. Without a history, the behaviour and
the published records are the same as before.
