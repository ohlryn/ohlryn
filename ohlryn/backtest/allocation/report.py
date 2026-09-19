"""Reading a finished allocation run as the report model every run is read as.

An allocation run and a candle run answer the same question -- what did this
strategy return, and what did it cost to get there -- so they are read through
the same model, the same metric definitions and the same renderers. A second
reporting surface for the second engine is how two runs of the same strategy end
up with two ROIs that nobody can reconcile.

**This writes nothing.** `project_engine_run` on the candle side exists for the
same reason: a report model is reachable without an artifact, because the model
is built from result ledgers and the artifact is what attests them. Publishing
an allocation run is a separate, still-open piece of work -- `RunManifest.spec`
is typed to the candle `BacktestSpec` -- and it is the *provenance* that is
blocked, not the reporting. So the run says plainly that it was not published,
and reports anyway.

What an allocation run does not have, it declines rather than reports as zero:

- **trades** are present. This said the opposite until 2026-09-19 -- "a
  rebalance moves weights; it opens and closes no round trip" -- and that was
  wrong. The engine prices every symbol it moves and now records the result, so
  a symbol carried from nothing back to nothing is exactly a round trip, and
  `ohlryn.backtest.allocation.trades` pairs them. A run can still report fewer
  trades than it holds: a symbol the target keeps is carried, not closed.
- **liquidations** are `NOT_APPLICABLE`. This is a cash portfolio with no
  leverage and nothing to force-close.
- **orders** are `NOT_APPLICABLE`. The engine fills a target weight at a
  session price; it never forms an order to be accepted or rejected.

Commissions are present, because the engine charges them per rebalance and an
operator comparing two frequencies is comparing exactly that.
"""

from __future__ import annotations

from ohlryn.backtest.allocation.models import AllocationRun
from ohlryn.backtest.allocation.trades import round_trips
from ohlryn.backtest.reporting import (
    CanonicalReportModel,
    CostRecord,
    DatasetAvailability,
    DatasetState,
    EquityPoint,
    ReportSourceIdentity,
    TradeResult,
)

_NO_LIQUIDATIONS_REASON = "an allocation run holds a cash portfolio that cannot be force-closed"
_NO_ORDERS_REASON = "an allocation run fills a target weight at a session price, forming no order"

#: The component name the cost ledger uses for commission, so an allocation run
#: and a candle run add up under the same label.
COMMISSION_COMPONENT = "commission"


def project_allocation_run(
    run: AllocationRun,
    *,
    run_id: str,
    reporting_currency: str,
) -> CanonicalReportModel:
    """Read a finished allocation run as a report model, writing nothing."""

    present = DatasetAvailability(DatasetState.PRESENT)
    trades = tuple(
        TradeResult(
            trade_id=f"{run_id}-trade-{index:06d}",
            identity_kind="canonical",
            strategy_id=None,
            instrument_id=trade.instrument_id,
            # Long only: this engine has no way to open a short, and the venue
            # declaration that says so is enforced on the live side.
            side="long",
            opened_at=trade.opened_at,
            closed_at=trade.closed_at,
            quantity=trade.quantity,
            gross_pnl=trade.gross_pnl,
            net_pnl=trade.net_pnl,
            initial_quantity=trade.initial_quantity,
            initial_entry_price=trade.initial_entry_price,
            # Omitted rather than zeroed: this engine declares no stop, and a
            # zero would read as one placed at zero.
            initial_stop_loss=None,
            entry_execution_price=trade.entry_execution_price,
        )
        for index, trade in enumerate(round_trips(run.rebalances))
    )
    equity = tuple(
        EquityPoint(timestamp=record.date.to_pydatetime(), equity=float(record.equity))
        for record in run.equity_curve.itertuples()
    )
    costs = tuple(
        CostRecord(
            event_id=f"{run_id}-{COMMISSION_COMPONENT}-{index:06d}",
            timestamp=rebalance.execution_at,
            component=COMMISSION_COMPONENT,
            amount=float(rebalance.commission),
        )
        for index, rebalance in enumerate(run.rebalances)
    )
    return CanonicalReportModel(
        source=ReportSourceIdentity.unpublished(run_id, reporting_currency=reporting_currency),
        equity=equity,
        equity_availability=present,
        trades=trades,
        trades_availability=present,
        costs=costs,
        costs_availability=present,
        liquidations=(),
        liquidations_availability=DatasetAvailability(
            DatasetState.NOT_APPLICABLE, _NO_LIQUIDATIONS_REASON
        ),
        orders=(),
        orders_availability=DatasetAvailability(DatasetState.NOT_APPLICABLE, _NO_ORDERS_REASON),
    )


__all__ = ["COMMISSION_COMPONENT", "project_allocation_run"]
