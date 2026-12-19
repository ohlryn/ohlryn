"""The bundled Web UI's read DTOs over canonical Ohlryn runtime artifacts.

These shapes were written for one consumer -- the dashboard -- and named after
the process that used to host it. That process is gone: the engine serves this
beside its own `/api/v1` routes, so the translation that existed to cross a
process boundary now happens on one side of no boundary at all. The DTOs are
kept as they are because the screen reads them; what changed is who owns them.

Owning the screen is not the same as publishing it. Nothing here is exported
from `ohlryn.server`, and no external consumer is promised these paths or
fields. The console and these routes ship together under the same prefix.

Mounted only inside the authenticated observer app. This router owns no
exchange, strategy instance, writer, credentials or background tasks.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
import sqlite3
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request

from ohlryn.application.attention import (
    ATTENTION_VERSION,
    attention_path,
    position_mismatches,
    read_attention,
)
from ohlryn.application.live.bot_config import load_bot_document, load_live_document
from ohlryn.application.live.capital import read_account_capital, read_capital_page
from ohlryn.application.live.config import MANUAL_OWNER, load_live_run_config
from ohlryn.application.live.observation import Availability, ObservationValue, ProcessStatus
from ohlryn.application.live.performance import read_funding_availability
from ohlryn.application.live.position_ledger import disagreeing_instruments
from ohlryn.application.live.runtime_logs import RUNTIME_LOG_NAME
from ohlryn.application.live.trade_store import (
    read_attention_records,
    read_live_trade_snapshot,
    read_manual_risk_events,
    read_position_disagreements,
)
from ohlryn.data import parse_timeframe
from ohlryn.live import is_compact_grid_order_id
from ohlryn.live.trace import TraceStage, trace_current, traced
from ohlryn.reference import build_reference_identity
from ohlryn.server.console.capital import with_capital
from ohlryn.server.console.files import event_logs, runtime_logs, strategy_sources
from ohlryn.server.console.manual_fills import read_manual_fills
from ohlryn.server.console.operator import (
    candles as operator_candles,
)
from ohlryn.server.console.operator import (
    charts_for,
    selected_instruments,
)
from ohlryn.server.console.operator import (
    streams as operator_streams,
)
from ohlryn.server.console.operator import (
    universe as operator_universe,
)
from ohlryn.server.console.risk import read_reference_status
from ohlryn.server.console.stats import ObservedCosts, performance, position, trade_history
from ohlryn.server.runtime import OperatorDocumentSource, ServedRuntime

#: How a request reaches one instrument's analysed candles. The run answers it
#: on demand rather than publishing the rows: they used to ride along in the
#: observation document, where every strategy's whole retained frame was copied
#: on every tick, and a chart wants one instrument's window at the moment
#: someone opens it. `None` is a strategy this run is not composed of, or an
#: instrument it is not trading.
AnalyzedRows = Callable[..., list[dict[str, Any]] | None]

#: The most analysed bars one request may convert. `limit=0` means "the whole
#: window" to this route's existing callers, and the screen sends exactly that
#: on every chart it opens. That used to be free: the run converted every
#: instrument's whole retained frame once per tick and cached it, and a request
#: sliced the cache. #144 removed that -- it was the cost being paid, per tick,
#: for work no request had asked for -- so the conversion now happens per
#: request instead. Converting rows is pure Python and holds the GIL, and the
#: loop it would hold is the one running the trading tick, so "the whole
#: window" is bounded by the maximum this route already declares it will serve.
_MAX_ANALYSED_BARS = 5000

logger = logging.getLogger(__name__)

#: What the screen rounds a price with when the venue has not said how. Two,
#: which is what the pre-Ohlryn path defaulted to. It is a display choice, not
#: a claim about the instrument -- the engine reports `None` and this decides
#: what to draw.
_DISPLAY_PRECISION = 2


def _unavailable(section: str, reason: str, *, trace_reason: str | None = None) -> HTTPException:
    attributes = trace_current(TraceStage.HTTP_REQUEST, include_ancestors=True)
    if attributes is not None:
        attributes["ohlryn.api.unavailable_reason"] = trace_reason or reason
    return HTTPException(
        503, detail={"availability": "unavailable", "section": section, "reason": reason}
    )


async def _asked_of_the_venue(section: str, answer: Awaitable[Any]) -> Any:
    """A venue read for the operator screen; its failure is the venue's, said as such.

    An instrument the venue does not list, a timeframe it does not serve or a
    network failure is no fault of this server, and a bare 500 would not let
    the screen tell "no data" from "broken".
    """

    try:
        return await _venue_answer(answer)
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning("%s: the venue could not answer", section, exc_info=True)
        # The venue's own message can carry its request or response; it stays in the log.
        raise _unavailable(
            section, f"venue-error:{type(exc).__name__}", trace_reason="venue-error"
        ) from None


@traced(TraceStage.API_VENUE_READ)
async def _venue_answer(answer: Awaitable[Any]) -> Any:
    return await answer


def _epoch_to_utc(value: int, *, field: str) -> datetime:
    """`value` as a UTC instant, refused as 422 rather than overflowing to 500.

    `datetime.fromtimestamp` raises `OverflowError`/`OSError`/`ValueError` for
    an epoch second outside what a `datetime` can hold; a caller-supplied
    period bound is exactly the kind of value nothing upstream already
    bounded, so the refusal belongs to the request, not to the handler.
    """

    try:
        return datetime.fromtimestamp(value, UTC)
    except (OverflowError, OSError, ValueError) as exc:
        raise HTTPException(422, f"{field}: not a valid epoch second") from exc


def _read_stored_file_rows(store, instrument_id, label, start, end, limit):
    """The stored file's OHLCV rows in ``[start, end)``, bounded to the most
    recent ``limit`` of them -- the side nearer memory, which is what a
    truncated period keeps everywhere else in this route.

    Runs entirely off the loop (`asyncio.to_thread` wraps this whole
    function, not just the read): the frame this slices can hold hundreds of
    thousands of rows, and converting even a bounded slice of it to dicts is
    synchronous work the trading tick must not wait on.
    """

    frame = store.read_range(instrument_id, label, parse_timeframe(label), start=start, end=end)
    if frame is None:
        return [], False
    truncated = len(frame) > limit
    lo = len(frame) - limit if truncated else 0
    rows = [
        {
            "date": frame.open_time_at(i).isoformat(),
            "open": float(frame.open[i]),
            "high": float(frame.high[i]),
            "low": float(frame.low[i]),
            "close": float(frame.close[i]),
            "volume": float(frame.volume[i]),
        }
        for i in range(lo, len(frame))
    ]
    return rows, truncated


def _value(section: str, value: ObservationValue):
    if value.availability is not Availability.AVAILABLE or value.value is None:
        raise _unavailable(section, str(value.reason or value.availability))
    return value.value


def _balance(account):
    return {
        name: getattr(account, name)
        for name in ("currency", "total_equity", "wallet_balance", "free", "used", "unrealized_pnl")
    }


def _overlaps_period(trade, start, end) -> bool:
    """Whether a trade's lifetime touches ``[start, end)``: entered before
    `end`, and either still open or exited no earlier than `start`."""

    if end is not None and trade.entry_date >= end:
        return False
    if start is not None and trade.exit_date is not None and trade.exit_date < start:
        return False
    return True


def _matching(
    rows,
    *,
    pair=None,
    strategy_id=None,
    is_open=None,
    pairs=(),
    strategy_ids=(),
    start=None,
    end=None,
):
    return [
        (trade, cost)
        for trade, cost in rows
        if (pair is None or trade.pair == pair)
        and (strategy_id is None or trade.strategy_id == strategy_id)
        and (is_open is None or trade.is_open == is_open)
        and (not pairs or trade.pair in pairs)
        and (not strategy_ids or trade.strategy_id in strategy_ids)
        and (start is None and end is None or _overlaps_period(trade, start, end))
    ]


class _Runtime:
    def __init__(
        self,
        config_path: Path,
        runtime_directory: Path | None,
        workspace: Path | None,
        current: OperatorDocumentSource | None = None,
        observations: Any = None,
        market: Any = None,
        analyzed_rows: AnalyzedRows | None = None,
        live_path: Path | None = None,
        manual_market: Any = None,
    ):
        # Both halves, when the run was given both. Reading only the strategy
        # document would refuse here for a bot whose venue and runtime live in a
        # live config -- the screen would be unreachable for exactly the split
        # the deployment chose.
        self.config = load_live_run_config(
            config_path,
            live=live_path,
            runtime_directory=runtime_directory,
            workspace=workspace,
        )
        self.directory = self.config.runtime.directory
        # The run answers for itself, here as well as on the engine's own v1
        # routes. These used to be readers over the runtime directory, and the
        # engine has since removed them: an observation written while a tick was
        # in flight could be read half-written, so the honest answer for the
        # sections a tick touches was "the run is updating" -- which is what a
        # third of these requests got back while the run underneath was fine.
        self.observation = observations
        self.monitor = market
        # Where the current state comes from. The run hands this in, and the
        # handler asks it for the document it builds on request: no serialising
        # to a file and parsing it back, and no window in which one process is
        # part-way through writing what another is part-way through reading.
        self._current = current
        # Asked, not published. The app refuses to serve this screen without it.
        self._analyzed_rows = analyzed_rows
        self._manual_market = manual_market

    async def operator(self):
        """The run's operator document, or None before it has completed a tick.

        The run builds it when asked, so the source is awaited when it answers
        with something awaitable; a source handing over a document it already
        holds is read as it is.
        """

        if self._current is None:
            return None
        document = self._current()
        if inspect.isawaitable(document):
            document = await document
        return document

    async def history(self, strategy, symbol, *, since, limit):
        """The analysed candles for one instrument, and the charts they are drawn with.

        The run's own state already holds every row the provider retains, so a
        request slices that rather than asking a stored copy to re-read what the
        process is already holding.
        """

        snapshot = await self.operator()
        if snapshot is None:
            return None, {}
        observed = self.operator_strategy(snapshot, strategy.strategy_id)
        charts = charts_for(observed, symbol) if observed else {}
        if self._analyzed_rows is None:
            return None, charts
        # Off the loop: converting a frame to rows is synchronous and costs
        # roughly 42ms at the default window and 150-200ms for the whole
        # retained one. That loop is also running the trading tick, and a chart
        # someone opened is not a reason to hold it. The run replaces its
        # analysis rather than editing it, so a worker cannot read half of one.
        rows = await asyncio.to_thread(
            self._analyzed_rows, strategy.strategy_id, symbol, since=since, limit=limit
        )
        return rows, charts

    @traced(TraceStage.API_CHART_READ)
    async def history_window(self, strategy, symbol, *, start, end):
        """Candles in ``[start, end)``: memory with indicators where retained,
        the run's stored seed file (OHLCV only, no indicators) before that.

        The run always retains a *suffix* of history -- its newest bars -- so
        asking memory for what it holds inside the period already answers
        where memory's coverage of this window begins: at the first row it
        hands back, or not at all if it hands back nothing. Anything earlier
        than that, down to `start`, is the gap the stored file is asked to
        fill -- without a second accessor for "how far back does memory go".

        Returns ``(rows, charts, truncated)``. `truncated` says the memory
        slice alone reached the request ceiling, so the period's oldest bars
        were not reached from memory (the caller still asks the file for the
        file-side gap it can compute from what did come back).
        """

        snapshot = await self.operator()
        observed = self.operator_strategy(snapshot, strategy.strategy_id) if snapshot else None
        charts = charts_for(observed, symbol) if observed else {}
        memory_rows: list[dict[str, Any]] = []
        truncated = False
        if self._analyzed_rows is not None:
            # Bounded on both sides before anything is converted. Asking from
            # `start` with no upper bound converted every retained row from
            # there to now and then threw away what was at or after `end` -- a
            # page of history ten thousand bars back paid for ten thousand
            # rows to answer with none. One past the ceiling, taken from the
            # period's own newest end, is enough to say it overflows; the
            # recent end is the side the stored-file gap below keeps too, so a
            # period too wide for either source is truncated the same way.
            fetched = await asyncio.to_thread(
                self._analyzed_rows,
                strategy.strategy_id,
                symbol,
                since=start,
                until=end,
                limit=_MAX_ANALYSED_BARS + 1,
            )
            if fetched:
                truncated = len(fetched) > _MAX_ANALYSED_BARS
                memory_rows = fetched[-_MAX_ANALYSED_BARS:] if truncated else fetched
        gap_end = datetime.fromisoformat(memory_rows[0]["date"]) if memory_rows else end
        file_rows: list[dict[str, Any]] = []
        store = self.config.candle_store
        remaining = _MAX_ANALYSED_BARS - len(memory_rows)
        if store is not None and gap_end > start:
            if remaining <= 0:
                # The memory side alone already reached the ceiling; the file
                # read is skipped rather than paid for and then discarded.
                truncated = True
            else:
                label = strategy.requirements.primary_timeframe
                file_rows, file_truncated = await asyncio.to_thread(
                    _read_stored_file_rows, store, symbol, label, start, gap_end, remaining
                )
                truncated = truncated or file_truncated
        return [*file_rows, *memory_rows], charts, truncated

    async def has_analysis(self, strategy_id, instrument_id):
        """Whether this run holds at least one analysed row for this instrument.

        Asked of the same accessor the chart reads, because the data is what
        decides. What this replaced answered from the chart *settings* in the
        observation document, and settings survive a run holding no analysis:
        the answer was `available` for a chart that would draw no overlay at
        all. Saying so plainly is easier to act on than an `available` that is
        contradicted by the picture.

        The question is "is there a row", not "did the accessor answer", so an
        empty window is `False` as surely as `None` is. The two say different
        things -- `None` is an instrument this run is not trading, `[]` is one
        it is trading and has not analysed yet -- and the candle route keeps
        them apart: an unavailable answer for the first, an empty analysed
        chart for the second. Neither carries an indicator, which is the only
        thing being asked here.

        One row is enough to answer, and is all that is converted.
        """

        if self._analyzed_rows is None:
            return False
        rows = await asyncio.to_thread(
            self._analyzed_rows, strategy_id, instrument_id, since=None, limit=1
        )
        return bool(rows)

    def instruments_for(self, strategy, observed):
        """What this strategy is drawing right now: what it selected, else its configured list."""

        return selected_instruments(observed) if observed else strategy.instrument_ids

    @staticmethod
    def operator_strategy(snapshot, strategy_id):
        if snapshot is None:
            return None
        for strategy in snapshot["strategies"]:
            if strategy["strategy_id"] == strategy_id:
                return strategy
        raise _unavailable("operator", "strategy-not-recorded")

    async def control_status(self):
        """Whether trading is paused, read from the ledger that records it.

        `None` is a run that never opened its ledger, which is not the same
        answer as "running and not paused".
        """

        from ohlryn.application.live.control import read_control_status

        try:
            return await asyncio.to_thread(read_control_status, self.directory)
        except (OSError, ValueError):
            raise _unavailable("control", "control-state-unreadable") from None

    @traced(TraceStage.API_TRADE_READ)
    async def trades(
        self,
        *,
        pair=None,
        strategy_id=None,
        is_open=None,
        pairs=(),
        strategy_ids=(),
        start=None,
        end=None,
    ):
        """Closed and open trades, read straight from the ledger that records them.

        Nothing here asks the process what it is doing first. Three checks used
        to: that the run was not mid-update, that its strategy observation was
        available, and that the observation revision had not moved while the
        ledger was being read. All three answered "another process is writing
        what you are reading", and there is no other process now.

        Keeping them cost real answers. A tick holds `updating` for about half
        of every interval, so a quarter of requests for open positions failed
        while the ledger sitting on disk was perfectly readable -- and a run
        that had stopped could not show its trades at all, which is exactly
        when someone wants to see them.
        """

        try:
            snapshots = await read_live_trade_snapshot(self.directory / "trades.db")
            funding = await asyncio.to_thread(
                read_funding_availability, self.directory / "trades.db"
            )
            rows = [
                (
                    trade,
                    ObservedCosts(
                        cost.confirmed_commission if cost.commission is not None else None,
                        cost.confirmed_funding
                        if funding.availability is Availability.AVAILABLE
                        else None,
                        cost.confirmed_commission,
                        cost.confirmed_funding,
                        cost.confirmed_commission
                        if cost.commission is not None and not cost.matched_commission
                        else float(trade.fees),
                        cost.confirmed_funding
                        if funding.availability is Availability.AVAILABLE
                        and not cost.matched_funding
                        else float(cost.funding),
                        cost.commission is None or cost.matched_commission,
                        funding.availability is not Availability.AVAILABLE or cost.matched_funding,
                    ),
                )
                for trade, cost in snapshots
            ]
        except (OSError, sqlite3.DatabaseError, ValueError):
            raise _unavailable("trades", "artifact-unreadable") from None
        # The operator's own holdings are not a strategy's trades: they stay
        # out of every position, history and performance figure here and are
        # shown on their own (`manual`).
        rows = [row for row in rows if row[0].strategy_id != MANUAL_OWNER]
        return _matching(
            rows,
            pair=pair,
            strategy_id=strategy_id,
            is_open=is_open,
            pairs=pairs,
            strategy_ids=strategy_ids,
            start=start,
            end=end,
        )

    async def positions(
        self, pair=None, strategy_id=None, *, pairs=(), strategy_ids=(), ledger=None
    ):
        """Open positions, priced at the last recorded mark.

        `ledger` is rows a caller has already read from `trades()`; passing them
        spares a second read of the whole ledger in the same request.
        """

        result = []
        selection = {
            "pair": pair,
            "strategy_id": strategy_id,
            "pairs": pairs,
            "strategy_ids": strategy_ids,
        }
        trades = (
            await self.trades(is_open=True, **selection)
            if ledger is None
            else _matching(ledger, is_open=True, **selection)
        )
        if not trades:
            return result
        market = await self.market()
        instruments = {
            (strategy.strategy_id, instrument.instrument_id): instrument
            for strategy in _value("market.strategies", market.strategies)
            for instrument in strategy.instruments
        }
        # A position whose owner this config no longer declares has no row of
        # its own. Any declared strategy quoting the same instrument prices it,
        # so it is listed under its real owner -- the ID a close has to name.
        by_instrument = {}
        for (_strategy_id, instrument_id), instrument in instruments.items():
            if instrument.current_price.availability is Availability.AVAILABLE:
                by_instrument.setdefault(instrument_id, instrument)
        declared = {strategy.strategy_id for strategy in self.config.strategies}
        apart = disagreeing_instruments(
            await read_position_disagreements(self.directory / "trades.db"),
            (trade for trade, _cost in trades),
        )
        for trade, cost in trades:
            instrument = instruments.get((trade.strategy_id, trade.pair))
            if instrument is None and trade.strategy_id not in declared:
                instrument = by_instrument.get(trade.pair)
            if instrument is None:
                raise _unavailable("current_price", "instrument-not-recorded")
            mark = _value("current_price", instrument.current_price)
            result.append(position(trade, mark, cost, mismatched=trade.pair in apart))
        return result

    async def selection(self, pair: str, strategy_id: str | None = None):
        def clean(value):
            return value.split(":", 1)[0].replace("/", "").replace("-", "").upper()

        snapshot = await self.operator()
        instruments: dict[str, Sequence[str]] = {}
        for strategy in self.config.strategies:
            observed = self.operator_strategy(snapshot, strategy.strategy_id)
            if observed:
                selection = observed["selection"]
                instruments[strategy.strategy_id] = list(
                    dict.fromkeys(
                        selection["instruments"]
                        + [row["instrument_id"] for row in selection["held"]]
                    )
                )
            else:
                instruments[strategy.strategy_id] = strategy.instrument_ids
        selected = [
            (strategy, symbol)
            for strategy in self.config.strategies
            for symbol in instruments[strategy.strategy_id]
            if (strategy_id is None or strategy.strategy_id == strategy_id)
            and (symbol == pair or clean(symbol) == clean(pair))
        ]
        if not selected:
            raise HTTPException(404, "No configured strategy owns this instrument")
        if len(selected) > 1:
            raise HTTPException(409, "Select config to distinguish strategies for this instrument")
        return selected[0]

    async def market(self):
        # The heartbeat interval is all this needs from the run, and the
        # recorder holds it. Asking the whole snapshot for it read the whole
        # ledger.
        process = _value("process", self.observation.process())
        value = _value("market", await self.monitor.read())
        if (datetime.now(UTC) - value.captured_at).total_seconds() > max(
            60, process.heartbeat_interval_seconds * 3
        ):
            raise _unavailable("market", "runtime-stale")
        return value

    async def venue(self):
        """What every amount on the screen is counted in, and what the account can hold.

        Asked before any amount is drawn, so it answers even while the market
        reading is stale: the currency an account settles in does not change
        with the age of the last balance, and a cash account is the document's
        to say. ``currency`` is ``None`` only until a balance has been read.
        """

        snapshot = await self.monitor.read()
        account = (
            snapshot.value.account
            if snapshot.availability is Availability.AVAILABLE and snapshot.value is not None
            else None
        )
        currency = (
            account.value.currency
            if account is not None
            and account.availability is Availability.AVAILABLE
            and account.value is not None
            else None
        )
        return {
            "currency": currency,
            # No margin, so no leverage, no funding and nothing sold short.
            "cash_account": self.config.account.margin_policy == "cash",
        }

    async def active_orders(self, pair=None, strategy_id=None):
        _value("process", self.observation.process())
        terminal = {"filled", "canceled", "cancelled", "rejected", "expired"}
        return [
            o
            for o in _value("orders", self.observation.orders())
            if o.status.lower() not in terminal
            and (pair is None or o.instrument_id == pair)
            and (strategy_id is None or o.strategy_id == strategy_id)
        ]

    async def grids(self, pair=None, strategy_id=None):
        result = []
        for order in await self.active_orders(pair, strategy_id):
            # Canonical driver grid tags preserve the actual level and side.
            tag = re.fullmatch(r"([0-9]+):([LS]):(.+)", order.tag or "")
            symbol_key = order.instrument_id.replace("/", "_").replace(":", "_")
            grid_identity = is_compact_grid_order_id(
                order.client_order_id
            ) or order.client_order_id.startswith(f"{order.strategy_id}:{symbol_key}:g:")
            if order.order_type.lower() != "limit" or order.reduce_only or not grid_identity:
                continue
            if tag is None:
                raise _unavailable("grid_orders", "grid-level-not-recorded")
            if order.price is None or order.venue_order_id is None:
                raise _unavailable("grid_orders", "order-details-not-recorded")
            result.append(
                {
                    "level": int(tag[1]),
                    "price": order.price,
                    "side": "LONG" if tag[2] == "L" else "SHORT",
                    "amount": order.amount - order.filled_quantity,
                    "amount_unit": "base",
                    "order_id": order.venue_order_id,
                    "is_active": True,
                    "pair": order.instrument_id,
                }
            )
        return sorted(result, key=lambda item: (item["pair"], item["price"], item["order_id"]))

    async def dashboard(self):
        process = _value("process", self.observation.process())
        # Open positions only: the screen marks which instruments are held and
        # counts them, and the closed trades the snapshot would also read are
        # most of a long-running ledger.
        held, market, control, operator = await asyncio.gather(
            self.observation.positions(),
            self.monitor.read(),
            self.control_status(),
            self.operator(),
        )
        positions_updating = (
            process.status is ProcessStatus.UPDATING
            and held.availability is not Availability.AVAILABLE
            and held.reason == "runtime-updating"
        )
        strategies = None if positions_updating else _value("positions", held)
        market_snapshot = market.value if market.availability is Availability.AVAILABLE else None
        if market_snapshot and (
            datetime.now(UTC) - market_snapshot.captured_at
        ).total_seconds() > max(60, process.heartbeat_interval_seconds * 3):
            market_snapshot = None
        prices = {}
        precisions: dict[tuple[str, str], int | None] = {}
        if (
            market_snapshot is not None
            and market_snapshot.strategies.availability is Availability.AVAILABLE
        ):
            for strategy in market_snapshot.strategies.value or ():
                for instrument in strategy.instruments:
                    precisions[(strategy.strategy_id, instrument.instrument_id)] = (
                        instrument.price_precision
                    )
                    if instrument.current_price.availability is Availability.AVAILABLE:
                        prices[(strategy.strategy_id, instrument.instrument_id)] = (
                            instrument.current_price.value
                        )
        # The operator's own holdings are counted on their own (`manual`).
        strategies = (
            None if strategies is None else [s for s in strategies if s.strategy_id != MANUAL_OWNER]
        )
        positions = {
            (s.strategy_id, p.instrument_id): p for s in strategies or () for p in s.positions
        }
        bots = []
        for strategy in self.config.strategies:
            observed = self.operator_strategy(operator, strategy.strategy_id)
            if observed is None and strategy.instrument_universe is not None:
                raise _unavailable("bots", "dynamic-universe-not-recorded")
            pairs = selected_instruments(observed) if observed else strategy.instrument_ids
            for pair in pairs:
                held = positions.get((strategy.strategy_id, pair))
                bots.append(
                    {
                        "pair": pair,
                        "timeframe": strategy.requirements.primary_timeframe,
                        "strategy_name": strategy.class_name,
                        "config_name": strategy.strategy_id,
                        "is_running": process.status
                        in (ProcessStatus.RUNNING, ProcessStatus.UPDATING)
                        and not (control and control["paused"]),
                        "exchange": self.config.venue.exchange,
                        # What the run actually does with orders, read from the
                        # process rather than the document: `paper` is the one
                        # a reader must never mistake for the account.
                        "order_mode": process.order_mode,
                        "last_updated": process.last_heartbeat_at,
                        "current_price": prices.get((strategy.strategy_id, pair)),
                        # The venue's own tick, when it named one. This used to
                        # be 8 for every instrument, which is why a chart axis
                        # and a stop line read `77038.55069843`. A venue that
                        # has not named one leaves `_DISPLAY_PRECISION` here so
                        # the screen still has a number to round with.
                        "price_precision": (
                            precision
                            if (precision := precisions.get((strategy.strategy_id, pair)))
                            is not None
                            else _DISPLAY_PRECISION
                        ),
                        "is_cross_sectional": bool(
                            observed and observed["selection"]["capability"] == "cross_sectional"
                        ),
                        "position_side": held.side.upper() if held else None,
                    }
                )
        account = None
        if (
            market_snapshot is not None
            and market_snapshot.account.availability is Availability.AVAILABLE
        ):
            account = _balance(market_snapshot.account.value)
        end = process.stopped_at or datetime.now(UTC)
        manual = None if operator is None else operator.get("manual")
        return {
            "manual": None
            if manual is None
            else {
                "positions": len(manual.get("holdings", [])),
                "orders": len(manual.get("orders", [])),
                "review": len(manual.get("residuals", [])),
                "sl_risk": sum(
                    max(holding["risk"]["amount"] or 0.0, 0.0)
                    for holding in manual.get("holdings", [])
                    if holding.get("risk")
                ),
            },
            "entry_blocks": []
            if operator is None
            else [
                block
                for block in operator.get("entry_blocks", [])
                if block.get("status") in ("active", "scheduled")
            ],
            "bots": bots,
            "streams": operator_streams(operator) if operator else [],
            "account_balance": account,
            "open_position_count": sum(len(s.positions) for s in strategies)
            if strategies is not None
            else None,
            "uptime_seconds": max(0, (end - process.started_at).total_seconds()),
        }

    def manual_market(self):
        market = self._manual_market
        if market is None:
            raise _unavailable("manual", "manual-market-unavailable")
        return market

    def leverage_binding(self, symbol):
        """The leverage ``symbol`` is bound at and who fixes it, or ``None`` if the run cannot say.

        From the run's own state: the pair detail shows this, and asking the
        venue for a quote to read it cost a venue request -- out of a rate
        limit bots on one address share -- every time a pair was opened.
        """

        leverage = getattr(self._manual_market, "leverage", None)
        if leverage is None:
            return None
        # A binding that cannot be read empties one figure; it does not take
        # the rest of the detail with it, as the quote this replaced did not.
        try:
            return leverage(symbol)
        except Exception:
            logger.warning("leverage binding: unreadable for %s", symbol, exc_info=True)
            return None

    async def entry_blocks(self):
        document = await self.operator()
        if document is None:
            raise _unavailable("entry_blocks", "runtime-not-observed")
        return document.get("entry_blocks", [])

    async def manual(self):
        """The operator's own holdings and the unexplained differences, as the run saw them.

        Read from the run's operator document. Before the run first writes it
        there is nothing to show, and that is said rather than shown as empty.
        """

        document = await self.operator()
        section = None if document is None else document.get("manual")
        if section is None:
            raise _unavailable("manual", "runtime-not-observed")
        return section


def create_router(
    config_path: Path,
    *,
    registered: ServedRuntime,
    workspace: Path | None = None,
    reference_directory: Path | None = None,
    live_path: Path | None = None,
) -> APIRouter:
    """Attach to an authenticated observer; no standalone app/auth bypass is supplied.

    `registered` is the run this server answers for, whole. It used to arrive as
    four separate arguments beside a type that already held two of them, which
    let a caller hand over some of a run and none of the layers notice.
    """
    runtime = _Runtime(
        Path(config_path),
        registered.path,
        workspace,
        registered.current,
        registered.reader,
        registered.market,
        registered.analyzed_rows,
        live_path=live_path,
        manual_market=registered.manual_market,
    )
    router = APIRouter(prefix="/api/v1/console")

    @router.get("/bots")
    async def bots():
        return await runtime.dashboard()

    @router.get("/manual")
    async def manual():
        return await runtime.manual()

    @router.get("/manual/account-orders")
    async def account_order_history(
        limit: int = Query(100, ge=1, le=200), cursor: str | None = Query(None, max_length=2048)
    ):
        from ohlryn.server.console.account_orders import read_account_orders

        try:
            return await read_account_orders(
                runtime.directory / "trades.db", limit=limit, cursor=cursor
            )
        except ValueError:
            raise HTTPException(422, "Invalid account order cursor") from None

    @router.get("/manual/instruments")
    async def manual_instruments(
        q: str = Query("", max_length=64), limit: int = Query(30, ge=1, le=200)
    ):
        return await runtime.manual_market().search(q, limit)

    @router.get("/manual/quote")
    async def manual_quote(instrument: str = Query(..., min_length=1, max_length=64)):
        market = runtime.manual_market()
        return await _asked_of_the_venue("manual_quote", market.quote(instrument))

    @router.get("/manual/candles")
    async def manual_candles(
        instrument: str = Query(..., min_length=1, max_length=64),
        timeframe: str = Query("1h", pattern=r"^[1-9][0-9]*[mhdw]$"),
        limit: int = Query(300, ge=1, le=1000),
    ):
        market = runtime.manual_market()
        return await _asked_of_the_venue(
            "manual_candles", market.candles(instrument, timeframe, limit)
        )

    def chart_read():
        chart = getattr(runtime.manual_market(), "chart", None)
        if chart is None:
            raise HTTPException(404, detail={"code": "manual_chart_unavailable"})
        return chart

    async def chart_answer(answer, request: Request | None = None):
        from ohlryn.application.live.chart_catalog import ChartQueryError

        task = asyncio.create_task(answer)

        async def disconnect():
            while request is not None and not await request.is_disconnected():
                await asyncio.sleep(0.1)

        watcher = asyncio.create_task(disconnect()) if request is not None else None
        try:
            if watcher is not None:
                done, _ = await asyncio.wait((task, watcher), return_when=asyncio.FIRST_COMPLETED)
                if task not in done:
                    task.cancel()
                    raise HTTPException(499, detail={"code": "chart_request_cancelled"})
            return await task
        except ChartQueryError as exc:
            raise HTTPException(
                429 if exc.code == "chart_busy_retry" else 422, detail={"code": exc.code}
            ) from None

        finally:
            if watcher is not None:
                watcher.cancel()
                with suppress(asyncio.CancelledError):
                    await watcher
            if not task.done():
                task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await task

    @router.get("/manual/chart/capabilities")
    async def manual_chart_capabilities(instrument: str = Query(..., min_length=1, max_length=64)):
        return await chart_answer(chart_read().capabilities(instrument))

    @router.get("/manual/chart/candles")
    async def manual_chart_candles(
        request: Request,
        instrument: str = Query(..., min_length=1, max_length=64),
        timeframe: str = Query("1h", min_length=1, max_length=8),
        limit: int = Query(300, ge=1, le=1000),
        before: int | None = Query(None, gt=0, le=4102444800),
    ):
        return await _asked_of_the_venue(
            "manual_chart",
            chart_answer(chart_read().candles(instrument, timeframe, limit, before), request),
        )

    @router.get("/manual/chart/indicators")
    async def manual_chart_indicators(
        request: Request,
        instrument: str = Query(..., min_length=1, max_length=64),
        timeframe: str = Query("1h", min_length=1, max_length=8),
        start: int = Query(..., gt=0, le=4102444800),
        end: int = Query(..., gt=0, le=4102444800),
        specs: str = Query(..., max_length=8192),
    ):
        return await _asked_of_the_venue(
            "manual_chart",
            chart_answer(chart_read().calculate(instrument, timeframe, start, end, specs), request),
        )

    @router.get("/manual/chart/fills")
    async def manual_chart_fills(
        instrument: str = Query(..., min_length=1, max_length=64),
        start: int = Query(..., gt=0, le=4102444800),
        end: int = Query(..., gt=0, le=4102444800),
        limit: int = Query(1000, ge=1, le=1000),
    ):
        if start >= end:
            raise HTTPException(status_code=422, detail="start must be before end")
        try:
            return await read_manual_fills(
                runtime.directory / "trades.db", instrument, start, end, limit
            )
        except (OSError, sqlite3.DatabaseError, ValueError):
            raise _unavailable("manual_fills", "artifact-unreadable") from None

    @router.get("/manual/risk")
    async def manual_risk(position_id: int = Query(..., ge=1)):
        """One manual holding's risk at every change, open or closed."""

        return await read_manual_risk_events(
            runtime.directory / "trades.db", position_id=position_id
        )

    @router.get("/manual/history")
    async def manual_history():
        """Every manual holding that has closed, summarised from its risk events."""

        events = await read_manual_risk_events(runtime.directory / "trades.db")
        by_position: dict[int, list[dict[str, Any]]] = {}
        for event in events:
            by_position.setdefault(event["position_id"], []).append(event)
        closed = []
        for position_id, history in by_position.items():
            last = history[-1]
            if last["kind"] != "closed":
                continue
            risks = [e["risk_pct_capital"] for e in history if e["risk_pct_capital"] is not None]
            closed.append(
                {
                    "position_id": position_id,
                    "instrument_id": last["symbol"],
                    "side": last["side"],
                    "opened_at": history[0]["at"],
                    "closed_at": last["at"],
                    "closed_by": last["cause"],
                    "max_risk_pct_capital": max(risks, default=None),
                    "events": len(history),
                }
            )
        ledger_path = runtime.directory / "trades.db"
        if ledger_path.exists():
            from ohlryn.application.live.manual_risk import cause_of

            by_id = {row["position_id"]: row for row in closed}
            for trade, costs in await read_live_trade_snapshot(ledger_path):
                if trade.strategy_id != "manual" or trade.is_open or trade.exit_date is None:
                    continue
                history = by_position.get(trade.id, [])
                row = by_id.get(
                    trade.id,
                    {
                        "position_id": trade.id,
                        "instrument_id": trade.pair,
                        "side": trade.side.name.lower(),
                        "opened_at": trade.entry_date.isoformat(),
                        "closed_at": trade.exit_date.isoformat(),
                        "closed_by": cause_of(trade.orders[-1].tag) if trade.orders else "unknown",
                        "max_risk_pct_capital": None,
                        "events": len(history),
                    },
                )
                actual = [
                    o for o in trade.orders if o.tag not in {"manual_adopt", "manual_release"}
                ]
                row.update(
                    {
                        "origins": sorted(
                            {o.provenance.get("origin", "unknown") for o in trade.orders}
                        ),
                        "fills": [
                            {
                                **o.to_dict(),
                                "fees": o.fees
                                if o.provenance.get("fee_status") == "confirmed"
                                else None,
                            }
                            for o in actual
                        ],
                        "realized_pnl": trade.pnl,
                        "fees": costs.commission
                        if costs.commission is not None
                        else sum(o.fees for o in actual)
                        if actual
                        and all(o.provenance.get("fee_status") == "confirmed" for o in trade.orders)
                        else None,
                    }
                )
                by_id[trade.id] = row
            closed = list(by_id.values())
        return sorted(closed, key=lambda row: row["closed_at"], reverse=True)

    @router.get("/entry_blocks")
    async def entry_blocks():
        return await runtime.entry_blocks()

    @router.get("/venue")
    async def venue():
        return await runtime.venue()

    @router.get("/balance")
    async def balance():
        return _balance(_value("balance", (await runtime.market()).account))

    @router.get("/grid_orders")
    async def grid_orders():
        return await runtime.grids()

    @router.get("/strategy/info")
    async def strategy_info():
        try:
            sources = await asyncio.to_thread(strategy_sources, runtime.config)
        except (OSError, ValueError):
            raise _unavailable("strategy_source", "source-not-readable-or-ambiguous") from None
        snapshot = await runtime.operator()
        if snapshot is not None:
            configured = {s.strategy_id: s for s in runtime.config.strategies}
            for source in sources:
                observed = runtime.operator_strategy(snapshot, source["strategy_id"])
                source["chart_config"] = observed["charts"]
                # The settings are one question and the data another. This
                # answers the second, on an instrument the strategy is actually
                # drawing -- the run either holds analysis for its own
                # instruments or holds none.
                # One answer per strategy, so one instrument is asked -- the
                # first this strategy is drawing. A strategy holding analysis
                # for some of its instruments and not others gets that first
                # one's answer; `/{pair}/detail` is where a per-instrument
                # answer lives, and this field has always been strategy-wide.
                drawn = runtime.instruments_for(configured[source["strategy_id"]], observed)
                source["availability"]["chart_indicators"] = (
                    "available"
                    if drawn and await runtime.has_analysis(source["strategy_id"], drawn[0])
                    else "unavailable"
                )
        return sources

    @router.get("/logs")
    async def logs(
        limit: int = Query(500, ge=1, le=5000),
        cursor: int = Query(0, ge=0),
        level: str | None = None,
    ):
        # The run's own log file first. It carries what the process actually
        # said -- including the lines no execution event has a shape for --
        # and it is the same text the service manager's journal collects.
        # The name is imported from the module that writes the file, so the
        # reader and the writer cannot disagree about it. A run whose log went
        # somewhere else is still not an error here: `/logs` falls back to the
        # execution events, which is a narrower answer rather than no answer.
        log_file = runtime.directory / RUNTIME_LOG_NAME
        if log_file.exists():
            try:
                return await asyncio.to_thread(
                    runtime_logs, log_file, limit=limit, cursor=cursor, level=level
                )
            except (OSError, ValueError, KeyError):
                raise _unavailable("logs", "runtime-log-not-readable") from None
        # A run whose logs go somewhere this process cannot read still has its
        # execution events, which is a narrower answer rather than no answer.
        try:
            return await asyncio.to_thread(
                event_logs,
                runtime.directory / "events.jsonl",
                limit=limit,
                cursor=cursor,
                level=level,
            )
        except (OSError, ValueError, KeyError):
            raise _unavailable("logs", "event-log-not-readable-or-cursor-expired") from None

    @router.get("/streams/status")
    async def streams():
        snapshot = await runtime.operator()
        if snapshot is None:
            raise _unavailable("streams", "stream-state-not-recorded")
        return operator_streams(snapshot)

    reference_document = load_bot_document(Path(config_path))
    if live_path is not None:
        reference_document = {**reference_document, **load_live_document(Path(live_path))}

    @router.get("/risk_status")
    async def risk(
        config: str | None = None,
        pair: str | None = None,
        include_trades: Literal["step1"] | None = None,
        start: int | None = Query(None, ge=0),
        end: int | None = Query(None, ge=0),
    ):
        if (start is None) != (end is None):
            raise HTTPException(422, "risk_status: start and end must both be given")
        if start is not None and end is not None and end <= start:
            raise HTTPException(422, "risk_status: end must be after start")
        # Validated before the per-strategy loop below, whose own try/except
        # exists for an unreadable reference file -- not for a bad request
        # param, which it would otherwise swallow into a misleading
        # "reference-artifact-unreadable" answer instead of a 422.
        start_at = _epoch_to_utc(start, field="start") if start is not None else None
        end_at = _epoch_to_utc(end, field="end") if end is not None else None
        selected = [
            s for s in runtime.config.strategies if config is None or s.strategy_id == config
        ]
        if config is not None and not selected:
            raise HTTPException(404, "No configured strategy matches config")
        statuses = []
        for strategy in selected:
            try:
                status = await asyncio.to_thread(
                    read_reference_status,
                    strategy.strategy_id,
                    reference_directory,
                    pair=pair,
                    include_trades=include_trades,
                    start=start_at,
                    end=end_at,
                    expected_identity=build_reference_identity(
                        reference_document, registered.id, strategy.strategy_id
                    ),
                )
            except (OSError, ValueError, TypeError, KeyError, OverflowError):
                # An unreadable reference answers for its own strategy alone.
                status = read_reference_status(strategy.strategy_id, None)
                status["reference_reason"] = "reference-artifact-unreadable-or-invalid"
            statuses.append(status)
        return statuses[0] if config is not None else statuses

    @router.get("/attention")
    async def attention():
        """What this bot waits on a person for, as records (`ohlryn.application.attention`).

        The ledger/account differences holding entries back, from the run's
        operator document; the ones it ended by taking the account's count,
        from its ledger; and each strategy's refused reference data, from the
        files its refresh keeps. Read only; a choice is made elsewhere.
        """

        snapshot = await runtime.operator()
        manual = (snapshot or {}).get("manual") or {}
        items = position_mismatches(registered.id, manual.get("residuals", []))
        for record in await read_attention_records(runtime.directory / "trades.db"):
            items.append({**record, "bot": registered.id})
        if reference_directory is not None:
            for strategy in runtime.config.strategies:
                record = await asyncio.to_thread(
                    read_attention, attention_path(reference_directory, strategy.strategy_id)
                )
                if record is not None:
                    items.append(record)
        return {"version": ATTENTION_VERSION, "bot": registered.id, "items": items}

    @router.get("/universe")
    async def universe(config: str | None = None):
        snapshot = await runtime.operator()
        if snapshot is None:
            raise _unavailable("universe", "selection-not-recorded")
        strategies = sorted(
            [
                s
                for s in snapshot["strategies"]
                if s["selection"]["capability"] == "cross_sectional"
            ],
            key=lambda strategy: strategy["strategy_id"],
        )
        selected = [s for s in strategies if config is None or s["strategy_id"] == config]
        if not selected:
            raise HTTPException(404, "No cross-sectional strategy matches config")
        return {
            **operator_universe(selected[0]),
            "strategies": [s["strategy_id"] for s in strategies],
        }

    @router.get("/cost_reconcile/status")
    async def cost_reconcile():
        snapshot = await runtime.observation.snapshot()
        evidence = _value("evidence", snapshot.evidence)
        costs = _value("costs", evidence.costs)
        return {
            "last_success": costs.last_success_at,
            "failure_count": costs.failed,
            "last_error": None,
            "orphan_funding_events": costs.orphan,
            "pending_reconciles": costs.pending,
            "unavailable_reconciles": costs.unavailable,
            "unmatched_events": costs.unmatched,
        }

    @router.get("/capital")
    async def capital_page():
        return await read_capital_page(runtime.directory / "trades.db")

    @router.get("/positions")
    async def positions():
        return await runtime.positions()

    @router.get("/trades")
    @traced(TraceStage.API_TRADE_READ)
    async def trades(limit: int = Query(100, ge=0, le=10000)):
        rows = sorted(await runtime.trades(), key=lambda row: row[0].entry_date, reverse=True)
        return [trade_history(*row) for row in (rows[:limit] if limit else rows)]

    @router.get("/performance")
    async def performance_report(
        pair: list[str] = Query(default=[]), strategy_id: list[str] = Query(default=[])
    ):
        all_rows = await runtime.trades()
        rows = [(trade, cost) for trade, cost in all_rows if not trade.is_open]
        selected = [
            (trade, cost)
            for trade, cost in rows
            if (not pair or trade.pair in pair)
            and (not strategy_id or trade.strategy_id in strategy_id)
        ]
        selected.sort(key=lambda row: row[0].exit_date or row[0].entry_date)
        opened = await runtime.positions(pairs=pair, strategy_ids=strategy_id, ledger=all_rows)
        account = _balance(_value("balance", (await runtime.market()).account))
        capital = await read_account_capital(runtime.directory / "trades.db")

        def report():
            return with_capital(
                performance(selected, rows, opened, account, pair, strategy_id),
                capital,
                [trade for trade, _ in all_rows],
                pairs=pair,
                strategy_ids=strategy_id,
            )

        # Pure arithmetic over the whole ledger, and the loop it would hold is
        # the one running the trading tick.
        return await asyncio.to_thread(report)

    @router.get("/{pair:path}/candles")
    async def candles(
        pair: str,
        config: str | None = None,
        limit: int = Query(1000, ge=0, le=5000),
        since: int | None = Query(None, ge=0),
        start: int | None = Query(None, ge=0),
        end: int | None = Query(None, ge=0),
    ):
        if (start is not None or end is not None) and since is not None:
            raise HTTPException(422, "candles: start/end cannot combine with since")
        if (start is None) != (end is None):
            raise HTTPException(422, "candles: start and end must both be given")
        if start is not None and end is not None and end <= start:
            raise HTTPException(422, "candles: end must be after start")
        strategy, symbol = await runtime.selection(pair, config)
        if start is not None and end is not None:
            # A period request is a different mode from the legacy `since`
            # window: it reaches past memory into the run's stored seed file,
            # which `since` never did, and says so when the 5,000-bar ceiling
            # cut the period short. The legacy shape (a bare array) is left
            # alone below for callers that never ask for a period.
            rows, charts, truncated = await runtime.history_window(
                strategy,
                symbol,
                start=_epoch_to_utc(start, field="start"),
                end=_epoch_to_utc(end, field="end"),
            )
            return {"candles": operator_candles(rows, charts), "truncated": truncated}
        rows, charts = await runtime.history(
            strategy,
            symbol,
            since=_epoch_to_utc(since, field="since") if since else None,
            # `limit=0` is unbounded to the accessor, and the run retains more
            # than this route will serve. Bounded to the ceiling already in the
            # signature rather than left open.
            limit=limit or _MAX_ANALYSED_BARS,
        )
        if rows is None:
            # Before the run's first tick, or an instrument it is not trading.
            # This used to draw the monitor's copy of the canonical candles
            # instead, but that copy covered the same instruments the analysis
            # does, so it had nothing to draw that the analysis did not.
            raise _unavailable("candles", "instrument-not-analysed")
        return operator_candles(rows, charts)

    @router.get("/{pair:path}/detail")
    async def detail(pair: str, config: str | None = None):
        strategy, symbol = await runtime.selection(pair, config)
        dashboard = await runtime.dashboard()
        # selection은 동적 유니버스 전체를 해석하지만 대시보드는 선정·보유만 싣는다.
        # 그 사이의 종목은 "지금 다루고 있지 않다"이지 서버 오류가 아니다.
        status = next(
            (
                b
                for b in dashboard["bots"]
                if b["pair"] == symbol and b["config_name"] == strategy.strategy_id
            ),
            None,
        )
        if status is None:
            raise _unavailable("bots", "instrument-not-selected")
        owned = await runtime.positions(symbol, strategy.strategy_id)
        if len(owned) > 1:
            raise _unavailable("position", "ambiguous-strategy-positions")
        orders = await runtime.active_orders(symbol, strategy.strategy_id)
        document = await runtime.operator()
        observed = runtime.operator_strategy(document, strategy.strategy_id)
        signal = next(
            (
                instrument.get("signal")
                for instrument in (observed or {}).get("instruments", [])
                if instrument.get("instrument_id") == symbol
            ),
            None,
        )
        manual = (document or {}).get("manual") or {}
        return {
            "signal": signal,
            "manual_position": next(
                (h for h in manual.get("holdings", []) if h.get("instrument_id") == symbol), None
            ),
            "entry_blocks": [
                block
                for block in (document or {}).get("entry_blocks", [])
                if block.get("status") in ("active", "scheduled")
                and (
                    block["scope"] == "bot"
                    or (block["scope"] == "instrument" and block["target"] == symbol)
                    or (block["scope"] == "strategy" and block["target"] == strategy.strategy_id)
                )
            ],
            "status": status,
            "position": owned[0] if owned else None,
            "active_orders": [
                {
                    "order_id": o.venue_order_id,
                    "client_order_id": o.client_order_id,
                    "pair": o.instrument_id,
                    "side": o.side.upper(),
                    "type": o.order_type.upper(),
                    "price": o.price,
                    "amount": o.amount - o.filled_quantity,
                    "status": o.status.upper(),
                    "timestamp": o.created_at,
                    "position_effect": None,
                    "tag": o.tag,
                    "fees": None,
                    "slippage": None,
                }
                for o in orders
            ],
            "grid_orders": await runtime.grids(symbol, strategy.strategy_id),
            "chart_config": charts_for(observed, symbol) if observed else None,
            "leverage_binding": runtime.leverage_binding(symbol),
            "availability": {
                # Settings say what would be drawn; this says whether there is
                # anything to draw it from.
                "chart_indicators": (
                    "available"
                    if await runtime.has_analysis(strategy.strategy_id, symbol)
                    else "unavailable"
                ),
                "order_costs": "unavailable",
            },
        }

    @router.get("/{pair:path}/trades")
    async def pair_trades(
        pair: str,
        config: str | None = None,
        limit: int = Query(100, ge=0, le=10000),
        start: int | None = Query(None, ge=0),
        end: int | None = Query(None, ge=0),
    ):
        if (start is None) != (end is None):
            raise HTTPException(422, "trades: start and end must both be given")
        if start is not None and end is not None and end <= start:
            raise HTTPException(422, "trades: end must be after start")
        strategy, symbol = await runtime.selection(pair, config)
        rows = sorted(
            await runtime.trades(
                pair=symbol,
                strategy_id=strategy.strategy_id,
                start=_epoch_to_utc(start, field="start") if start is not None else None,
                end=_epoch_to_utc(end, field="end") if end is not None else None,
            ),
            key=lambda row: row[0].entry_date,
            reverse=True,
        )
        return [trade_history(*row) for row in (rows[:limit] if limit else rows)]

    return router
