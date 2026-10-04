"""The bundled Web UI's read DTOs over canonical Ohlryn runtime artifacts.

These shapes were written for one consumer -- the dashboard -- and named after
the process that used to host it. That process is gone: the engine serves this
beside its own `/api/v1` routes, so the translation that existed to cross a
process boundary now happens on one side of no boundary at all. The DTOs are
kept as they are because the screen reads them; what changed is who owns them.

Owning the screen is not the same as publishing it. Nothing here is exported
from `ohlryn.server`, and no external consumer is promised these paths or
fields: they move when the screen moves -- and one of them just did. These
answered on `/api/v1/vector` while the process that used to host them gave them
its name; the console that reads them lives here now, so the name does too.

One name, on both sides. The console that reads these ships from this repository,
so it is deployed with the bot rather than negotiated with it -- which is why
there is no compatibility prefix here and no discovery there.

Mounted only inside the authenticated observer app. This router owns no
exchange, strategy instance, writer, credentials or background tasks.
"""

from __future__ import annotations

import asyncio
import inspect
import re
import sqlite3
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query

from ohlryn.application.live.bot_config import load_bot_document, load_live_document
from ohlryn.application.live.capital import read_account_capital, read_capital_page
from ohlryn.application.live.config import load_live_run_config
from ohlryn.application.live.observation import Availability, ObservationValue, ProcessStatus
from ohlryn.application.live.performance import read_funding_availability
from ohlryn.application.live.runtime_logs import RUNTIME_LOG_NAME
from ohlryn.application.live.trade_store import read_live_trade_snapshot
from ohlryn.live import is_compact_grid_order_id
from ohlryn.reference import build_reference_identity
from ohlryn.server.console.capital import with_capital
from ohlryn.server.console.files import event_logs, runtime_logs, strategy_sources
from ohlryn.server.console.operator import (
    candles as operator_candles,
)
from ohlryn.server.console.operator import (
    charts_for,
    merge_risk,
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

#: What the screen rounds a price with when the venue has not said how. Two,
#: which is what the pre-Ohlryn path defaulted to. It is a display choice, not
#: a claim about the instrument -- the engine reports `None` and this decides
#: what to draw -- and every entry carrying it is marked `unavailable` so the
#: number is never mistaken for the venue's answer.
_DISPLAY_PRECISION = 2


def _unavailable(section: str, reason: str) -> HTTPException:
    return HTTPException(
        503, detail={"availability": "unavailable", "section": section, "reason": reason}
    )


def _value(section: str, value: ObservationValue):
    if value.availability is not Availability.AVAILABLE or value.value is None:
        raise _unavailable(section, str(value.reason or value.availability))
    return value.value


def _balance(account):
    return {
        name: getattr(account, name)
        for name in ("total_equity", "wallet_balance", "free", "used", "unrealized_pnl")
    }


def _matching(rows, *, pair=None, strategy_id=None, is_open=None, pairs=(), strategy_ids=()):
    return [
        (trade, cost)
        for trade, cost in rows
        if (pair is None or trade.pair == pair)
        and (strategy_id is None or trade.strategy_id == strategy_id)
        and (is_open is None or trade.is_open == is_open)
        and (not pairs or trade.pair in pairs)
        and (not strategy_ids or trade.strategy_id in strategy_ids)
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
        # Asked, not published. Absent, a chart falls back to the canonical
        # candles -- the same window without the indicator overlay -- which is
        # a narrower answer rather than an error.
        self._analyzed_rows = analyzed_rows

    async def operator(self, *, historical=False):
        """The run's operator document, or None before it has completed a tick.

        The run builds it when asked, so the source is awaited when it answers
        with something awaitable; a source handing over a document it already
        holds is read as it is.

        `historical` is accepted and ignored. It used to ask a stored copy to
        answer from a document whose writer had stopped; with the run itself
        answering there is no such state -- either a tick has completed or none
        has.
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

        # `historical` is how the stored path tolerated a snapshot whose writer
        # had stopped; the in-memory path ignores it, so passing it costs the
        # running case nothing and keeps the stored case answering as it did.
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
        them apart because they lead to different pictures: canonical candles
        for the first, an empty analysed chart for the second. Neither picture
        carries an indicator, which is the only thing being asked here.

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

    async def trades(self, *, pair=None, strategy_id=None, is_open=None, pairs=(), strategy_ids=()):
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
        return _matching(
            rows,
            pair=pair,
            strategy_id=strategy_id,
            is_open=is_open,
            pairs=pairs,
            strategy_ids=strategy_ids,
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
        for trade, cost in trades:
            instrument = instruments.get((trade.strategy_id, trade.pair))
            if instrument is None and trade.strategy_id not in declared:
                instrument = by_instrument.get(trade.pair)
            if instrument is None:
                raise _unavailable("current_price", "instrument-not-recorded")
            mark = _value("current_price", instrument.current_price)
            result.append(position(trade, mark, cost))
        return result

    async def selection(self, pair: str, strategy_id: str | None = None):
        def clean(value):
            return value.split(":", 1)[0].replace("/", "").replace("-", "").upper()

        snapshot = await self.operator(historical=True)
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
        # The tick interval is all this needs from the run, and the recorder
        # holds it. Asking the whole snapshot for it read the whole ledger.
        process = _value("process", self.observation.process())
        value = _value("market", await self.monitor.read())
        if (datetime.now(UTC) - value.captured_at).total_seconds() > max(
            60, process.tick_interval_seconds * 3
        ):
            raise _unavailable("market", "runtime-stale")
        return value

    async def instrument(self, pair, strategy_id=None):
        selected, symbol = await self.selection(pair, strategy_id)
        market = await self.market()
        for strategy in _value("market.strategies", market.strategies):
            if strategy.strategy_id == selected.strategy_id:
                for instrument in strategy.instruments:
                    if instrument.instrument_id == symbol:
                        return instrument
        raise _unavailable("market", "instrument-not-recorded")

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
        ).total_seconds() > max(60, process.tick_interval_seconds * 3):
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
                        "last_updated": process.last_tick_at,
                        "current_price": prices.get((strategy.strategy_id, pair)),
                        # The venue's own tick, when it named one. This used to
                        # be 8 for every instrument, which is why a chart axis
                        # and a stop line read `77038.55069843`. A venue that
                        # has not named one leaves `_DISPLAY_PRECISION` here so
                        # the screen still has a number to round with, and says
                        # so in `availability` -- a fallback that does not
                        # announce itself is the same mistake as a chart badge
                        # that claims indicators it does not have.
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
                        "reconcile_status": None,
                        "ensemble_residual": None,
                        "availability": {
                            "position": "unavailable" if strategies is None else "available",
                            "price_precision": (
                                "unavailable"
                                if precisions.get((strategy.strategy_id, pair)) is None
                                else "available"
                            ),
                        },
                    }
                )
        account = None
        if (
            market_snapshot is not None
            and market_snapshot.account.availability is Availability.AVAILABLE
        ):
            account = _balance(market_snapshot.account.value)
        end = process.stopped_at or datetime.now(UTC)
        return {
            "bots": bots,
            "streams": operator_streams(operator) if operator else [],
            "account_balance": account,
            "open_position_count": sum(len(s.positions) for s in strategies)
            if strategies is not None
            else None,
            "uptime_seconds": max(0, (end - process.started_at).total_seconds()),
            "rest_state_audit": {
                "health": "unknown",
                "last_success_age_seconds": None,
                "deferred_for_seconds": None,
                "rate_limit_headers": {},
            },
            "availability": {
                "streams": "available" if operator else "unavailable",
                "account_balance": "available" if account else "unavailable",
                "positions": "unavailable" if strategies is None else "available",
            },
            "control_enabled": bool(control and control["enabled"]),
            "control": control,
        }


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
    )
    router = APIRouter(prefix="/api/v1/console")

    @router.get("/bots")
    async def bots():
        return await runtime.dashboard()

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
        include_trades: Literal["step1", "step2", "both"] | None = None,
    ):
        selected = [
            s for s in runtime.config.strategies if config is None or s.strategy_id == config
        ]
        if config is not None and not selected:
            raise HTTPException(404, "No configured strategy matches config")
        snapshot = await runtime.operator()
        statuses = []
        for strategy in selected:
            try:
                status = await asyncio.to_thread(
                    read_reference_status,
                    strategy.strategy_id,
                    reference_directory,
                    pair=pair,
                    include_trades=include_trades,
                    expected_identity=build_reference_identity(
                        reference_document, registered.id, strategy.strategy_id
                    ),
                )
            except (OSError, ValueError, TypeError, KeyError, OverflowError):
                # The live policy may still use its last valid reference after rejecting an update.
                status = read_reference_status(strategy.strategy_id, None)
                status["reference_reason"] = "reference-artifact-unreadable-or-invalid"
            statuses.append(merge_risk(status, snapshot))
        return statuses[0] if config is not None else statuses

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
        since: int = Query(0, ge=0),
    ):
        strategy, symbol = await runtime.selection(pair, config)
        rows, charts = await runtime.history(
            strategy,
            symbol,
            since=datetime.fromtimestamp(since, UTC) if since else None,
            # `limit=0` is unbounded to the accessor, and the run retains more
            # than this route will serve. Bounded to the ceiling already in the
            # signature rather than left open.
            limit=limit or _MAX_ANALYSED_BARS,
        )
        if rows is not None:
            return operator_candles(rows, charts)
        instrument = await runtime.instrument(pair, config)
        rows = [
            {
                "time": int(c.open_time.timestamp()),
                "open": c.open,
                "high": c.high,
                "low": c.low,
                "close": c.close,
                "volume": c.volume,
                "indicators": {},
                "signals": {},
            }
            for c in instrument.candles
            if not since or int(c.open_time.timestamp()) >= since
        ]
        # Legacy limit=0 requests the whole available canonical window (at most 500 bars).
        return rows[-limit:] if limit else rows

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
        observed = runtime.operator_strategy(await runtime.operator(), strategy.strategy_id)
        return {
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
        pair: str, config: str | None = None, limit: int = Query(100, ge=0, le=10000)
    ):
        strategy, symbol = await runtime.selection(pair, config)
        rows = sorted(
            await runtime.trades(pair=symbol, strategy_id=strategy.strategy_id),
            key=lambda row: row[0].entry_date,
            reverse=True,
        )
        return [trade_history(*row) for row in (rows[:limit] if limit else rows)]

    return router
