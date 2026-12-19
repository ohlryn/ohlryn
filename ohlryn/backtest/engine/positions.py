"""Fill execution, position book-keeping and the equity curve of a run.

Cash, position fills and funding settle in a canonical
:class:`~ohlryn.backtest.ledger.AccountLedger`, and fill prices come from the
canonical cost primitives. What lives here is the policy layer above them: the
capital checks that silently clamp a stake instead of failing the run, the
conversion of an over-sized reduce into a full close, per-strategy capital
weights, stake-denominated slippage and commission statistics, and the marking
policy behind the equity curve.
"""

import logging
import math
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime

from ohlryn.backtest.accounting import (
    CostEvent,
    FillStyle,
    calculate_fill_cost,
    calculate_funding_cost,
)
from ohlryn.backtest.engine.market import MarketType
from ohlryn.backtest.engine.numbers import EventSequence, exact_number
from ohlryn.backtest.fx import FxRateBook
from ohlryn.backtest.ledger import AccountLedger, FillEvent
from ohlryn.backtest.spec import (
    AccountSpec,
    CostComponentSpec,
    CostModelSpec,
    FundingCostSpec,
    FxConversionSpec,
    InstrumentSpec,
    InstrumentType,
    MarginPolicy,
    MarginSpec,
    SpecValidationError,
)
from ohlryn.models.trade import (
    Order,
    OrderType,
    PositionEffect,
    PositionSide,
    TakeProfitRequest,
    Trade,
)
from ohlryn.strategy.services import Repository

logger = logging.getLogger(__name__)

# The settlement currency a direct engine caller gets when it states no
# account. A caller that builds from a specification always states one, so
# this stands in only where there is no document to read it from.
_LEDGER_SETTLEMENT = "QUOTE"


def _numeric_or_zero(value: object) -> float:
    """Normalize initial capital, treating a non-finite or non-number as zero."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        number = float(value)
        if math.isfinite(number):
            return number
    return 0.0


def _as_utc(timestamp: datetime) -> datetime:
    """Read a naive instant as UTC and convert an aware one."""
    if timestamp.tzinfo is None:
        return timestamp.replace(tzinfo=UTC)
    return timestamp.astimezone(UTC)


def _proportional_component(rate: object) -> CostComponentSpec:
    """Normalize a rate onto the canonical cost spec.

    Only real scalars are accepted. Anything else is demoted to a disabled
    zero-rate component rather than coerced: a coercing ``float()`` would turn a
    stand-in object answering ``__float__`` into a silent 100% rate.
    """
    if not isinstance(rate, (int, float)) or isinstance(rate, bool):
        return CostComponentSpec(enabled=False, model="none", rate=0)
    number = float(rate)
    if not math.isfinite(number) or number == 0:
        return CostComponentSpec(enabled=False, model="none", rate=0)
    return CostComponentSpec(enabled=True, model="proportional", rate=number)


def _canonical_funding_fee(notional: float, funding_rate: float, side: PositionSide) -> float:
    """Canonical funding sign: long pays a positive rate, short receives it."""
    return calculate_funding_cost(funding_rate, notional=notional, side=side)


def _net_worst_best_marks(
    positions: list[tuple[str, Trade]],
    prices: dict[str, float],
    low_prices: dict[str, float] | None,
    high_prices: dict[str, float] | None,
    underlying_of: Callable[[str], str],
) -> dict[str, tuple[float, float]]:
    """Mark every position on one underlying by that underlying's net direction.

    Separate accounts mark each position at its own worst price (long at the
    low, short at the high). Under portfolio margin that double-counts the
    candle range for a delta-neutral hedge, because the long leg and the short
    leg of the same underlying get marked at two different prices of the same
    candle, which reports an unrealistically deep intra-candle drawdown. Marking
    by net notional direction makes the hedge cancel, matching how liquidation
    is checked under the same policy.

    - net long  -> worst is the low, best is the high
    - net short -> worst is the high, best is the low
    - net flat  -> no intra-candle shock in either direction

    Args:
        positions: [(pair, position)] where each position carries a side and
            a current amount.
        underlying_of: the asset a pair's exposure nets against.

    Returns:
        {pair: (worst_price, best_price)}
    """
    net_by_underlying: dict[str, float] = {}
    pairs_by_underlying: dict[str, list[str]] = {}
    for pair, position in positions:
        underlying = underlying_of(pair)
        notional = abs(position.current_amount) * position.multiplier * prices.get(pair, 0.0)
        signed = notional if position.side == PositionSide.LONG else -notional
        net_by_underlying[underlying] = net_by_underlying.get(underlying, 0.0) + signed
        pairs_by_underlying.setdefault(underlying, []).append(pair)

    marks: dict[str, tuple[float, float]] = {}
    for underlying, net in net_by_underlying.items():
        for pair in pairs_by_underlying[underlying]:
            cur = prices.get(pair, 0.0)
            lo = (low_prices or {}).get(pair, cur)
            hi = (high_prices or {}).get(pair, cur)
            if net > 0:
                marks[pair] = (lo, hi)
            elif net < 0:
                marks[pair] = (hi, lo)
            else:
                marks[pair] = (cur, cur)
    return marks


class PositionManager:
    """Execute fills for one account and mirror them as trades."""

    def __init__(
        self,
        initial_capital: float,
        commission_rate: float,
        slippage_rate: float,
        market_type: MarketType,
        repository: Repository,
        account_margin: MarginSpec | None = None,
        instruments: Sequence[InstrumentSpec] | None = None,
        settlement_currency: str | None = None,
        fx_conversion: FxConversionSpec | None = None,
        fx_book: FxRateBook | None = None,
    ):
        self.initial_capital = initial_capital
        self.commission_rate = commission_rate
        self.slippage_rate = slippage_rate
        # Only the surface this manager actually consumes is configured here:
        # the execution price. Commission is a single multiplication owned by
        # `_calculate_fees`, and funding arrives as an observed per-call rate.
        self._ohlryn_cost_model = CostModelSpec(
            commission=_proportional_component(commission_rate),
            slippage=_proportional_component(slippage_rate),
            funding=FundingCostSpec(enabled=False),
        )
        # Public account permissions are fill policy, distinct from the cross
        # accounting mode used by the internal ledger below. Direct engine
        # callers that have no public AccountSpec retain the historical
        # permissive boundary; assembly always supplies the resolved margin.
        self._account_margin = account_margin or MarginSpec(
            policy=MarginPolicy.CROSS,
        )
        # Cash and the position book are owned by the canonical ledger. The
        # cross policy permits margin-style accounting, account stop and
        # funding together, which matches this manager's single convention, and
        # is deliberately not the account's declared policy: what the ledger
        # needs here is an accounting mode, while liquidation semantics are
        # decided by the loop from the declared policy.
        # The permissions below stay deliberately permissive because the ledger
        # describes accounting, not the public account contract. `_ledger_open`
        # enforces that contract before asking this ledger to mutate.
        # The declared registry is the instrument metadata this manager trades
        # on. Without one -- a direct engine caller with no document behind it --
        # instruments are still derived per pair on first fill, but only from
        # what the pair itself already says.
        self._settlement_currency = settlement_currency or _LEDGER_SETTLEMENT
        self._fx_conversion = fx_conversion
        self._current_time = datetime(1970, 1, 1, tzinfo=UTC)
        self._registry: dict[str, InstrumentSpec] | None = (
            {instrument.id: instrument for instrument in instruments}
            if instruments is not None
            else None
        )
        self._ledger = AccountLedger(
            AccountSpec(
                settlement_currency=self._settlement_currency,
                initial_cash=_numeric_or_zero(initial_capital),
                margin=MarginSpec(
                    policy=MarginPolicy.CROSS,
                ),
                fx_conversion=fx_conversion,
            ),
            (),
            self._ohlryn_cost_model,
            fx_book=fx_book,
        )
        self._ledger_ids: dict[object, str] = {}
        # The instrument metadata every registered pair trades on, declared
        # or derived. Doubles as the record of what the ledger already knows.
        self._instrument_specs: dict[str, InstrumentSpec] = {}
        self._ledger_seq = EventSequence()
        self._position_strategy: dict[str, str] = {}
        self._strategy_realized: dict[str, int | float] = {}
        self._strategy_costs: dict[str, int | float] = {}
        # Cash movement settled outside the ledger. Only a position the ledger
        # does not hold reaches this path.
        self._external_cash_delta = 0.0
        self.current_trades: dict[str, Trade | None] = {}
        # Refreshed once a candle, by `mark`, before any strategy is asked
        # anything -- so every callback this candle reads the same moment's
        # prices rather than whichever pairs had been visited so far.
        self._current_prices: dict[str, float] = {}
        self.repository = repository
        self.equity_curve: list[dict] = []
        self.market_type = market_type
        self._order_id_counter = EventSequence()
        # A declared instrument registers up front rather than on its first
        # fill: settling in a currency the account does not hold is a property
        # of the document, and it should be refused before a run walks candles
        # rather than midway through one.
        for instrument in (self._registry or {}).values():
            self._register(instrument)

    @property
    def settlement_currency(self) -> str:
        """The single currency this manager's account and instruments settle in."""
        return self._settlement_currency

    def instrument(self, pair: str) -> InstrumentSpec:
        """The instrument metadata this manager trades ``pair`` on.

        Answers the declared registry entry when a specification supplied one,
        and otherwise the entry derived from the pair itself.
        """
        self._ensure_instrument(pair)
        return self._instrument_specs[pair]

    def _account_rate(self, pair: str, timestamp: datetime | None = None) -> float:
        self._ensure_instrument(pair)
        return float(self._ledger.fx_rate_for(pair, timestamp or self._current_time))

    def _cash_spot(self, pair: str) -> bool:
        instrument = self.instrument(pair)
        return instrument.instrument_type is InstrumentType.SPOT and (
            self._fx_conversion is not None
            or instrument.settlement_currency != self._settlement_currency
        )

    def _account_marks(self, prices: Mapping[str, float]) -> dict[str, float]:
        return {
            position.instrument_id: prices[position.instrument_id]
            for position in self._ledger._open_positions()
            if position.instrument_id in prices
        }

    @property
    def account_margin(self) -> MarginSpec:
        """Public permissions enforced before this manager mutates its ledger."""
        return self._account_margin

    def _active_positions(self) -> list[tuple[str, Trade]]:
        """Every open position as ``(pair, position)``, however the book is keyed."""
        return [(pair, position) for pair, position in self.current_trades.items() if position]

    def net_worst_best_marks(
        self,
        prices: dict[str, float],
        low_prices: dict[str, float] | None = None,
        high_prices: dict[str, float] | None = None,
    ) -> dict[str, tuple[float, float]]:
        """Worst and best mark per pair under underlying netting.

        Published because the equity curve and the liquidation check mark the
        same book and have to mark it the same way. Held apart they drifted:
        one grouped by the declared underlying and the other by a prefix read
        off the pair id, so one run could net a hedge for its equity and not
        for its liquidation.
        """
        active = [
            (pair, position)
            for pair, position in self._active_positions()
            if prices.get(pair) is not None
        ]
        return _net_worst_best_marks(active, prices, low_prices, high_prices, self._underlying)

    def _underlying(self, pair: str) -> str:
        """The asset a pair's exposure nets against under portfolio margin.

        The declared registry names it as the instrument's currency. Netting
        reads it from there rather than splitting the pair's id, so a document
        that states an underlying its id does not spell -- an inverse contract,
        a venue with its own symbol grammar -- still nets its hedge.
        """
        return self.instrument(pair).currency

    def recorded_cost_events(self) -> tuple[CostEvent, ...]:
        """Every cost application the account ledger recorded during this run.

        Published so a run's costs can be read back without reaching into the
        ledger this manager owns. Commission and slippage also appear on the
        orders attached to each trade; funding does not, because it settles
        against an open position rather than against a fill.

        A method rather than a property because it rebuilds the ledger's whole
        snapshot -- every fill, trade and equity mark of the run -- to reach the
        cost stream. It is meant to be asked once, after the run.
        """
        return self._ledger.snapshot().costs.events

    @property
    def current_capital(self) -> float:
        """Ledger cash plus any balance settled outside it."""
        return self._ledger.cash + self._external_cash_delta

    @current_capital.setter
    def current_capital(self, value: float) -> None:
        """Translate a forced capital assignment so both books agree.

        A wipe to zero after every position has closed is expressed as the
        ledger's own account stop. Any other forced value describes a state the
        ledger cannot reach on its own, so it is carried as an external delta
        and later ledger settlements accumulate on top of it.
        """
        if value == 0 and not self._ledger._open_positions():
            self._ledger.apply_account_stop()
            self._external_cash_delta = 0.0
            return
        self._external_cash_delta = value - self._ledger.cash

    def _trade_key(self, trade: Trade) -> object:
        return trade.pair

    def _register(self, instrument: InstrumentSpec) -> None:
        self._ledger.register_instrument(instrument)
        self._instrument_specs[instrument.id] = instrument

    def _ensure_instrument(self, pair: str) -> None:
        if pair in self._instrument_specs:
            return
        if self._registry is not None:
            # Every declared instrument was registered at construction, so a
            # pair still missing here is one the document never declared.
            raise SpecValidationError(f"{pair} is not in the declared instrument registry")
        self._register(self._derived_instrument(pair))

    def _derived_instrument(self, pair: str) -> InstrumentSpec:
        """Instrument metadata for a pair no document declared.

        Nothing is invented that the pair does not already say. The base
        currency is the pair's own base, and the instrument type follows the
        `:` convention that already decides funding elsewhere in the loop --
        the type is recorded rather than read, so deriving it from the same
        convention keeps it from ever contradicting what the run does.
        """

        return InstrumentSpec(
            id=pair,
            currency=pair.split("/")[0] or pair,
            settlement_currency=self._settlement_currency,
            instrument_type=(InstrumentType.PERPETUAL if ":" in pair else InstrumentType.SPOT),
            multiplier=1,
        )

    # The stake-to-quantity round trip leaves a float residue of about 1e-13,
    # which can push an exactly-full entry or increase past the ledger's free
    # margin check. Shave the size once and retry before giving up.
    _MARGIN_SHAVE = 1e-9

    def _ledger_open(
        self,
        key: object,
        pair: str,
        side: PositionSide,
        amount: float,
        price: float,
        timestamp: datetime,
        leverage: int | float,
    ) -> float | None:
        """Open in the ledger, answering the filled quantity or None if refused."""
        if side is PositionSide.SHORT and not self._account_margin.short_enabled:
            raise SpecValidationError("short entry requires short_enabled account permission")
        if (
            self._account_margin.max_leverage is not None
            and leverage > self._account_margin.max_leverage
        ):
            raise SpecValidationError("fill leverage exceeds the account max_leverage limit")
        self._ensure_instrument(pair)
        self._current_time = _as_utc(timestamp)
        position_id = f"{key}#{next(self._ledger_seq)}"
        moment = _as_utc(timestamp)
        for attempt_amount in (amount, amount * (1 - self._MARGIN_SHAVE)):
            try:
                fill = self._ledger.open_position(
                    position_id=position_id,
                    instrument_id=pair,
                    side=side,
                    quantity=exact_number(attempt_amount),
                    reference_price=exact_number(price),
                    timestamp=moment,
                    signal_time=moment,
                    leverage=exact_number(leverage),
                    cost_model=self.cost_model_for(
                        key[1] if isinstance(key, tuple) and len(key) == 2 else None
                    ),
                )
            except SpecValidationError as exc:
                if "free margin" in str(exc):
                    continue
                logger.info("%s: %s ledger rejected entry: %s", timestamp, pair, exc)
                return None
            self._ledger_ids[key] = position_id
            if isinstance(key, tuple):
                self._position_strategy[position_id] = key[1]
            self._record_strategy_fill(fill)
            return attempt_amount
        logger.info("%s: %s ledger rejected entry: insufficient free margin", timestamp, pair)
        return None

    def _ledger_close(
        self, key: object, price: float, timestamp: datetime, fill_style: FillStyle
    ) -> None:
        position_id = self._ledger_ids.pop(key, None)
        if position_id is None:
            logger.info(
                "%s: no ledger position for %s; close skipped in the ledger", timestamp, key
            )
            return
        moment = _as_utc(timestamp)
        fill, _trade = self._ledger.close_position(
            fill_style=fill_style,
            position_id=position_id,
            reference_price=exact_number(price),
            timestamp=moment,
            signal_time=moment,
        )
        self._record_strategy_fill(fill)

    def _ledger_increase(
        self, key: object, amount: float, price: float, timestamp: datetime
    ) -> float | None:
        """Increase in the ledger, answering the filled quantity or None if refused."""
        moment = _as_utc(timestamp)
        for attempt_amount in (amount, amount * (1 - self._MARGIN_SHAVE)):
            try:
                fill = self._ledger.increase_position(
                    position_id=self._ledger_ids[key],
                    quantity=exact_number(attempt_amount),
                    reference_price=exact_number(price),
                    timestamp=moment,
                    signal_time=moment,
                )
            except SpecValidationError as exc:
                if "free margin" in str(exc):
                    continue
                logger.info("%s: %s ledger rejected increase: %s", timestamp, key, exc)
                return None
            self._record_strategy_fill(fill)
            return attempt_amount
        logger.info("%s: %s ledger rejected increase: insufficient free margin", timestamp, key)
        return None

    def _ledger_reduce(
        self, key: object, amount: float, price: float, timestamp: datetime, fill_style: FillStyle
    ) -> float | None:
        """Reduce in the ledger, answering the quantity or None if refused."""
        moment = _as_utc(timestamp)
        try:
            self._ledger_reduce_call(key, amount, price, moment, fill_style)
        except SpecValidationError as exc:
            logger.info("%s: %s ledger rejected reduce: %s", timestamp, key, exc)
            return None
        return amount

    def _ledger_reduce_call(
        self, key: object, amount: float, price: float, moment: datetime, fill_style: FillStyle
    ) -> None:
        fill = self._ledger.reduce_position(
            fill_style=fill_style,
            position_id=self._ledger_ids[key],
            quantity=exact_number(amount),
            reference_price=exact_number(price),
            timestamp=moment,
            signal_time=moment,
        )
        self._record_strategy_fill(fill)

    def _record_strategy_fill(self, fill: FillEvent) -> None:
        """Keep strategy totals at fill time so candle equity reads stay bounded."""

        if self._fx_conversion is None:
            return
        strategy_id = self._position_strategy.get(fill.position_id)
        if strategy_id is None:
            return
        self._strategy_realized[strategy_id] = (
            self._strategy_realized.get(strategy_id, 0) + fill.realized_pnl
        )
        self._strategy_costs[strategy_id] = (
            self._strategy_costs.get(strategy_id, 0) + fill.commission + fill.slippage
        )

    def _record_strategy_cost(self, position_id: str, amount: int | float) -> None:
        if self._fx_conversion is None:
            return
        strategy_id = self._position_strategy.get(position_id)
        if strategy_id is not None:
            self._strategy_costs[strategy_id] = self._strategy_costs.get(strategy_id, 0) + amount

    def _restore_strategy_totals(self) -> None:
        """Rebuild the FX read cache from checkpointed canonical events."""

        self._strategy_realized.clear()
        self._strategy_costs.clear()
        if self._fx_conversion is None:
            return
        for fill in self._ledger._fills:
            strategy_id = self._position_strategy.get(fill.position_id)
            if strategy_id is not None:
                self._strategy_realized[strategy_id] = (
                    self._strategy_realized.get(strategy_id, 0) + fill.realized_pnl
                )
        for event in self._ledger._cost_ledger._events_by_application_id.values():
            application_id = event.application_id
            start = 0
            while (end := application_id.find(":", start)) != -1:
                strategy_id = self._position_strategy.get(application_id[:end])
                if strategy_id is not None:
                    self._strategy_costs[strategy_id] = (
                        self._strategy_costs.get(strategy_id, 0) + event.amount
                    )
                    break
                start = end + 1

    def cost_model_for(self, strategy_id: str | None = None) -> CostModelSpec:
        """The fill-cost policy for one strategy, or the run default."""

        return self._ohlryn_cost_model

    def _apply_slippage(
        self,
        price: float,
        side: PositionSide,
        strategy_id: str | None = None,
        fill_style: FillStyle = FillStyle.MARKET,
    ) -> float:
        """Resolve the execution price through the canonical fill arithmetic.

        ``side`` carries the fill direction (long buys, short sells), which is
        exactly the mapping the canonical OPEN effect applies.
        """
        return calculate_fill_cost(
            self.cost_model_for(strategy_id),
            reference_price=exact_number(price),
            quantity=1,
            multiplier=1,
            side=side,
            effect=PositionEffect.OPEN,
            fill_style=fill_style,
        ).execution_price

    def _calculate_fees(
        self,
        position_value: float,
        strategy_id: str | None = None,
        fill_style: FillStyle = FillStyle.MARKET,
    ) -> float:
        model = self.cost_model_for(strategy_id)
        return position_value * fill_style.commission_rate(model)

    def get_capital(
        self, strategy_id: str | None = None, *, include_unrealized: bool = False
    ) -> float:
        """Available capital. A single-account manager applies no weight."""
        return self._marked_account_equity() if include_unrealized else self.current_capital

    def get_position(self, pair: str) -> Trade | None:
        return self.current_trades.get(pair, None)

    def has_position(self, pair: str) -> bool:
        return self.get_position(pair) is not None

    async def open_position(
        self,
        pair: str,
        side: PositionSide,
        price: float,
        timestamp: datetime,
        stake_amount: float,
        leverage: int = 1,
        stop_loss: float | None = None,
        take_profit: float | None = None,
        tag: str | None = None,
    ) -> Trade | None:
        """Open a position for a pair that does not already hold one."""
        self.current_trades.setdefault(pair, None)
        if self.current_trades[pair] is not None:
            logger.info("pair %s already has a position", pair)
            return None

        execution_price = self._apply_slippage(price, side)
        entry_slippage = abs(execution_price - price) / price * stake_amount * leverage
        if stake_amount <= 0:
            return None

        used_margin = self.get_used_margin()
        available_capital = self.current_capital - used_margin
        if stake_amount > available_capital:
            logger.info(
                "%s: %s stake reduced to available capital. Requested: %.2f, Placed: %.2f",
                timestamp,
                pair,
                stake_amount,
                available_capital,
            )
            stake_amount = available_capital

        multiplier = self.instrument(pair).contract_size
        amount = (
            (stake_amount / (execution_price * self._account_rate(pair, timestamp)))
            * leverage
            / multiplier
        )

        # The ledger fills first: if it refuses, no trade mirror is created.
        final_amount = self._ledger_open(pair, pair, side, amount, price, timestamp, leverage)
        if final_amount is None:
            return None
        amount = final_amount
        position_value = execution_price * amount * multiplier
        fees = self._calculate_fees(position_value)

        tp_req = None
        if take_profit is not None:
            tp_req = TakeProfitRequest.from_result(take_profit)

        trade = Trade(
            pair=pair,
            entry_date=timestamp,
            entry_price=execution_price,
            side=side,
            amount=amount,
            multiplier=multiplier,
            leverage=leverage,
            stake_amount=stake_amount,
            fees=fees,
            slippage=entry_slippage,
            stop_loss=stop_loss,
            take_profit_request=tp_req,
        )
        order_id = str(next(self._order_id_counter))
        entry_order = Order(
            order_id=order_id,
            client_order_id=order_id,
            timestamp=timestamp,
            symbol=pair,
            order_type=OrderType.MARKET,
            position_effect=PositionEffect.OPEN,
            side=side,
            price=price,
            avg_price=execution_price,
            amount=amount,
            stake_amount=stake_amount,
            fees=fees,
            slippage=entry_slippage,
            tag=tag,
        )

        # Routing through add_order keeps averaging and state in one place.
        trade.add_order(entry_order)
        if self._fx_conversion is not None:
            trade.set_custom_data("_account_position_id", self._ledger_ids[pair])

        self.current_trades[pair] = trade
        return trade

    async def close_position(
        self,
        pair: str,
        price: float,
        current_time: datetime,
        tag: str | None = None,
        strategy_id: str | None = None,
        fill_style: FillStyle = FillStyle.MARKET,
    ) -> Trade | None:
        """Close the open position on a pair.

        This manager keys the book by pair alone and so does not read
        ``strategy_id``. The parameter is here to hold the place: a subclass that
        widens the key to ``(pair, strategy_id)`` needs parent logic -- the full
        close a reduce is promoted to, above all -- to keep carrying the key.
        """
        self.current_trades.setdefault(pair, None)
        trade = self.current_trades[pair]
        if trade is None:
            return None

        await self._fill_close(trade, price, current_time, tag, fill_style)
        del self.current_trades[pair]
        return trade

    async def _fill_close(
        self,
        trade: Trade,
        price: float,
        current_time: datetime,
        tag: str | None,
        fill_style: FillStyle,
    ) -> None:
        execution_price = self._apply_slippage(
            price,
            PositionSide.SHORT if trade.side == PositionSide.LONG else PositionSide.LONG,
            trade.strategy_id,
            fill_style=fill_style,
        )

        # Fees are charged on what remains of the position.
        position_value = execution_price * trade.current_amount * trade.multiplier
        exit_fees = self._calculate_fees(position_value, trade.strategy_id, fill_style)
        exit_slippage = (
            abs(execution_price - price) / price * trade.current_stake_amount * trade.leverage
        )

        order_id = str(next(self._order_id_counter))
        exit_order = Order(
            order_id=order_id,
            client_order_id=order_id,
            timestamp=current_time,
            order_type=fill_style.order_type,
            position_effect=PositionEffect.CLOSE,
            symbol=trade.pair,
            side=PositionSide.SHORT if trade.side == PositionSide.LONG else PositionSide.LONG,
            price=price,
            avg_price=execution_price,
            amount=trade.current_amount,
            stake_amount=trade.current_stake_amount,
            fees=exit_fees,
            slippage=exit_slippage,
            tag=tag,
        )
        trade.add_order(exit_order)

        # Realized profit and fees settle in the ledger.
        self._ledger_close(self._trade_key(trade), price, current_time, fill_style)

        await self.repository.save_trade(trade)

    def add_initial_equity(self, timestamp: datetime) -> float:
        """Seed the equity curve with the opening balance."""
        self.equity_curve.append(
            {
                "timestamp": timestamp,
                "equity": self.current_capital,
                "unrealized_pnl": 0,
                "realized_pnl": 0,
                "capital": self.current_capital,
                # Without these the first row is NaN and every intra-candle
                # low measured against it is NaN too.
                "min_equity": self.current_capital,
                "max_equity": self.current_capital,
            }
        )
        return self.current_capital

    def update_equity(
        self,
        current_time: datetime,
        prices: dict[str, float],
        low_prices: dict[str, float] | None = None,
        high_prices: dict[str, float] | None = None,
        portfolio_margin: bool = False,
    ) -> float:
        """Append one equity-curve record for the candle just resolved."""
        unrealized_pnl = 0.0
        min_unrealized_pnl = 0.0
        max_unrealized_pnl = 0.0
        current_equity = self.current_capital

        marks = None
        if portfolio_margin:
            marks = self.net_worst_best_marks(prices, low_prices, high_prices)

        for pair, position in self.current_trades.items():
            if position is None:
                continue

            price = prices.get(pair)
            if price is None:
                continue

            position_unrealized_pnl = position.calculate_unrealized_pnl(price)
            unrealized_pnl += position_unrealized_pnl

            if marks is not None:
                worst_price, best_price = marks[pair]
            elif position.side == PositionSide.LONG:
                worst_price = low_prices.get(pair, price) if low_prices else price
                best_price = high_prices.get(pair, price) if high_prices else price
            else:
                worst_price = high_prices.get(pair, price) if high_prices else price
                best_price = low_prices.get(pair, price) if low_prices else price

            min_unrealized_pnl += position.calculate_unrealized_pnl(worst_price)
            max_unrealized_pnl += position.calculate_unrealized_pnl(best_price)

        current_equity += unrealized_pnl
        min_equity = self.current_capital + min_unrealized_pnl
        max_equity = self.current_capital + max_unrealized_pnl

        self.equity_curve.append(
            {
                "timestamp": current_time,
                "capital": self.current_capital,
                "equity": current_equity,
                "min_equity": min_equity,
                "max_equity": max_equity,
                "unrealized_pnl": unrealized_pnl,
                "realized_pnl": self.current_capital - self.initial_capital,
            }
        )

        return current_equity

    async def adjust_position(
        self,
        pair: str,
        stake_amount: float,
        price: float,
        timestamp: datetime,
        tag: str | None = None,
        fill_style: FillStyle = FillStyle.MARKET,
    ) -> Order | None:
        """Increase or reduce an open position by a stake amount.

        Args:
            pair: the instrument to adjust.
            stake_amount: positive to increase, negative to reduce.
            price: the reference price of the adjustment.
            timestamp: when the adjustment happens.
            tag: order tag.

        Returns:
            The order that was filled, or None when nothing was.
        """
        trade = self.get_position(pair)
        if trade is None or not trade.is_open:
            return None

        if stake_amount > 0:
            used_margin = self.get_used_margin()
            available_capital = self.current_capital - used_margin
            if stake_amount > available_capital:
                logger.info(
                    "%s: %s adjustment skipped, capital short. Required: %.2f, Available: %.2f",
                    timestamp,
                    pair,
                    stake_amount,
                    available_capital,
                )
                return None

            return await self._increase_position(trade, stake_amount, price, timestamp, tag)
        elif stake_amount < 0:
            return await self._decrease_position(
                trade, abs(stake_amount), price, timestamp, tag, fill_style=fill_style
            )
        else:
            return None

    def _apply_capital_delta(self, delta: float) -> None:
        """Adjust the balance settled outside the ledger."""
        self._external_cash_delta += delta

    async def _increase_position(
        self,
        trade: Trade,
        stake_amount: float,
        price: float,
        timestamp: datetime,
        tag: str | None = None,
        quantity: float | None = None,
    ) -> Order | None:
        execution_price = self._apply_slippage(price, trade.side, trade.strategy_id)
        amount = (
            quantity
            if quantity is not None
            else (stake_amount / (execution_price * self._account_rate(trade.pair, timestamp)))
            * trade.leverage
            / trade.multiplier
        )
        if quantity is not None:
            stake_amount = (
                amount
                * execution_price
                * trade.multiplier
                * self._account_rate(trade.pair, timestamp)
                / trade.leverage
            )
        position_value = execution_price * amount * trade.multiplier
        fees = self._calculate_fees(position_value, trade.strategy_id)
        slippage = abs(execution_price - price) / price * stake_amount * trade.leverage

        order_id = str(next(self._order_id_counter))
        order = Order(
            order_id=order_id,
            client_order_id=order_id,
            timestamp=timestamp,
            order_type=OrderType.MARKET,
            position_effect=PositionEffect.ADD,
            symbol=trade.pair,
            side=trade.side,
            price=price,
            avg_price=execution_price,
            amount=amount,
            stake_amount=stake_amount,
            fees=fees,
            slippage=slippage,
            tag=tag,
        )

        # The ledger fills first: if it refuses, the mirror is left untouched.
        final_amount = self._ledger_increase(self._trade_key(trade), order.amount, price, timestamp)
        if final_amount is None:
            return None
        order.amount = final_amount
        order.stake_amount = (
            (final_amount / trade.leverage)
            * order.avg_price
            * trade.multiplier
            * self._account_rate(trade.pair, timestamp)
        )

        previous = trade.current_amount
        trade.add_order(order)
        if quantity is not None:
            from ohlryn.strategy.quantity import quantity_delta

            trade.current_amount = quantity_delta(previous, -order.amount)

        return order

    async def _decrease_position(
        self,
        trade: Trade,
        stake_amount: float,
        price: float,
        timestamp: datetime,
        tag: str | None = None,
        quantity: float | None = None,
        fill_style: FillStyle = FillStyle.MARKET,
    ) -> Order | None:
        """Reduce an open position, promoting an oversized reduce to a full close.

        ``strategy_id`` is derived from ``trade`` rather than taken as a
        parameter. A subclass keying the book by ``(pair, strategy_id)`` keeps
        its key through the promotion, and no caller can hand over an id that
        disagrees with the trade being reduced.
        """
        execution_price = self._apply_slippage(
            price,
            PositionSide.SHORT if trade.side == PositionSide.LONG else PositionSide.LONG,
            trade.strategy_id,
            fill_style=fill_style,
        )

        requested_amount = (
            quantity
            if quantity is not None
            else (stake_amount / (execution_price * self._account_rate(trade.pair, timestamp)))
            * trade.leverage
            / trade.multiplier
        )
        if quantity is not None:
            stake_amount = (
                requested_amount
                * execution_price
                * trade.multiplier
                * self._account_rate(trade.pair, timestamp)
                / trade.leverage
            )

        # Requested stake is valued at the exit price; remaining cost is valued
        # at the entry average. Only quantity determines whether this is a close.
        if requested_amount >= trade.current_amount:
            closed_trade = await self.close_position(
                trade.pair, price, timestamp, strategy_id=trade.strategy_id, fill_style=fill_style
            )
            if closed_trade is None:
                raise ValueError("Failed to close position")

            closed_trade.orders[-1].tag = tag
            return closed_trade.orders[-1]

        amount = requested_amount
        position_value = execution_price * amount * trade.multiplier
        fees = self._calculate_fees(position_value, trade.strategy_id, fill_style=fill_style)
        slippage = abs(execution_price - price) / price * stake_amount * trade.leverage

        order_id = str(next(self._order_id_counter))
        order = Order(
            order_id=order_id,
            client_order_id=order_id,
            timestamp=timestamp,
            order_type=fill_style.order_type,
            position_effect=PositionEffect.REDUCE,
            symbol=trade.pair,
            side=PositionSide.SHORT if trade.side == PositionSide.LONG else PositionSide.LONG,
            price=price,
            avg_price=execution_price,
            amount=amount,
            stake_amount=stake_amount,
            fees=fees,
            slippage=slippage,
            tag=tag,
        )

        # The ledger fills first: if it refuses, the mirror is left untouched.
        if (
            self._ledger_reduce(self._trade_key(trade), order.amount, price, timestamp, fill_style)
            is None
        ):
            return None

        previous = trade.current_amount
        trade.add_order(order)
        if quantity is not None:
            from ohlryn.strategy.quantity import quantity_delta

            trade.current_amount = quantity_delta(previous, order.amount)

        return order

    def apply_funding_fee(
        self,
        pair: str,
        funding_rate: float,
        current_price: float,
        timestamp: datetime,
    ) -> float:
        """Settle funding on an open position and adjust capital.

        The charge is ``current_amount * current_price * funding_rate``. A long
        pays a positive rate and receives a negative one; a short is the mirror.

        Args:
            pair: the instrument being charged.
            funding_rate: the 8h rate, or the sum of the rates a candle spans.
            current_price: the price the notional is measured at.
            timestamp: when the settlement happens.

        Returns:
            The settled amount, positive when a long pays.
        """
        trade = self.get_position(pair)
        if trade is None or not trade.is_open:
            return 0.0
        if funding_rate == 0.0:
            return 0.0

        return self._settle_funding(trade, funding_rate, current_price, timestamp)

    def _settle_funding(
        self, trade: Trade, funding_rate: float, current_price: float, timestamp: datetime
    ) -> float:
        """Settle funding in the ledger with an explicit rate.

        A position the ledger does not hold is charged with the canonical
        arithmetic and settled as an external delta instead.
        """
        key = self._trade_key(trade)
        position_id = self._ledger_ids.get(key)
        if position_id is None:
            notional = trade.current_amount * current_price * trade.multiplier
            fee = _canonical_funding_fee(notional, funding_rate, trade.side)
            self._apply_capital_delta(-fee)
        else:
            event = self._ledger.apply_funding(
                position_id=position_id,
                reference_price=exact_number(current_price),
                timestamp=_as_utc(timestamp),
                rate=float(funding_rate),
            )
            fee = event.amount
            self._record_strategy_cost(position_id, event.amount)
        native_fee = (
            event.native_amount
            if position_id is not None and event.native_amount is not None
            else fee
        )
        trade.funding_fee += native_fee
        return fee

    def get_used_margin(self) -> float:
        """Stake committed across every open position."""
        if self._fx_conversion is not None:
            return float(sum(position.margin for position in self._ledger._open_positions()))
        used_margin = 0.0
        for trade in self.current_trades.values():
            if trade is not None and trade.is_open:
                if not self._cash_spot(trade.pair):
                    used_margin += trade.current_stake_amount * self._account_rate(trade.pair)
        return used_margin

    def get_total_maintenance_margin(
        self, current_prices: dict[str, float], maintenance_margin_rate: float
    ) -> float:
        """Maintenance margin required by every open position."""
        total_maintenance_margin = 0.0
        for pair, trade in self.current_trades.items():
            if trade is not None and trade.is_open:
                if self._fx_conversion is not None and self._cash_spot(pair):
                    continue
                price = current_prices.get(pair)
                if price is None:
                    continue
                position_value = price * trade.current_amount * trade.multiplier
                total_maintenance_margin += (
                    position_value * self._account_rate(pair) * maintenance_margin_rate
                )
        return total_maintenance_margin

    def get_total_equity(self, current_prices: dict[str, float]) -> float:
        """Realized capital plus unrealized profit at the given prices."""
        if self._fx_conversion is not None:
            marks = self._account_marks(current_prices)
            if set(marks) != {
                position.instrument_id for position in self._ledger._open_positions()
            }:
                raise SpecValidationError(
                    "FX account valuation requires the last known mark for every open instrument"
                )
            return float(
                self._ledger.values(marks, self._current_time)[0] + self._external_cash_delta
            )
        unrealized_pnl = 0.0
        for pair, trade in self.current_trades.items():
            if trade is not None and trade.is_open:
                price = current_prices.get(pair)
                if price is None:
                    continue
                unrealized_pnl += trade.calculate_unrealized_pnl(price)

        return self.current_capital + unrealized_pnl

    def mark(self, prices: dict[str, float], timestamp: datetime | None = None) -> None:
        """Snapshot this candle's prices for `get_equity` to read.

        A strategy asks for its equity from inside a callback, not from the
        loop, so it has no candle-wide prices dict to pass in the way
        `get_total_equity` takes one. This is that dict, kept until the next
        candle marks over it.
        """
        self._current_prices = prices
        if timestamp is not None:
            self._current_time = _as_utc(timestamp)

    def get_equity(self, strategy_id: str | None = None) -> float:
        """Realized capital plus unrealized profit at the last marked prices."""
        return self.get_total_equity(self._current_prices)

    def _marked_account_equity(self) -> float:
        """Whole-account equity; missing marks cannot silently omit a loss."""
        for pair, _position in self._active_positions():
            price = self._current_prices.get(pair)
            if price is None or not math.isfinite(price) or price <= 0:
                raise SpecValidationError(
                    "account equity requires a finite mark for every position"
                )
        equity = self.get_total_equity(self._current_prices)
        if not math.isfinite(equity):
            raise SpecValidationError("account equity valuation is not finite")
        return equity


class EnsemblePositionManager(PositionManager):
    """Hold an independent position per strategy on the same pair."""

    def __init__(
        self,
        initial_capital: float,
        commission_rate: float,
        slippage_rate: float,
        market_type: MarketType,
        repository: Repository,
        strategy_weights: dict[str, float],
        strategy_cost_models: Mapping[str, CostModelSpec] | None = None,
        account_margin: MarginSpec | None = None,
        instruments: Sequence[InstrumentSpec] | None = None,
        settlement_currency: str | None = None,
        fx_conversion: FxConversionSpec | None = None,
        fx_book: FxRateBook | None = None,
    ):
        super().__init__(
            initial_capital,
            commission_rate,
            slippage_rate,
            market_type,
            repository,
            account_margin,
            instruments,
            settlement_currency,
            fx_conversion,
            fx_book,
        )
        self.strategy_weights = strategy_weights
        self._strategy_cost_models = dict(strategy_cost_models or {})
        # The book is keyed by (pair, strategy_id) instead of by pair. Capital
        # stays on the single shared ledger; a strategy's share is a weight
        # applied on read.
        self.current_trades: dict[tuple[str, str], Trade | None] = {}  # type: ignore[assignment]

    def _trade_key(self, trade: Trade) -> object:
        return (trade.pair, trade.strategy_id)

    def cost_model_for(self, strategy_id: str | None = None) -> CostModelSpec:
        if strategy_id is None:
            return super().cost_model_for()
        return self._strategy_cost_models.get(strategy_id, super().cost_model_for())

    def _active_positions(self) -> list[tuple[str, Trade]]:
        return [
            (pair, position) for (pair, _sid), position in self.current_trades.items() if position
        ]

    def get_capital(
        self, strategy_id: str | None = None, *, include_unrealized: bool = False
    ) -> float:
        """Weight realized wallet or the entire account's marked equity."""
        capital = self._marked_account_equity() if include_unrealized else self.current_capital
        weight = self.strategy_weights.get(strategy_id, 1.0) if strategy_id is not None else 1.0
        return capital * weight

    def get_equity(self, strategy_id: str | None = None) -> float:
        """A strategy's weighted capital plus unrealized profit on its own positions.

        Unrealized profit is not weighted the way capital is: it is real
        money sitting in this strategy's own open positions, keyed by
        `(pair, strategy_id)`, not a share of a pool every strategy draws on.
        """
        if strategy_id is None:
            return self.get_total_equity(self._current_prices)
        if self._fx_conversion is not None:
            marks = self._account_marks(self._current_prices)
            if set(marks) != {
                position.instrument_id for position in self._ledger._open_positions()
            }:
                raise SpecValidationError(
                    "FX account valuation requires the last known mark for every open instrument"
                )
            unrealized = self._ledger.unrealized_by_position(marks, self._current_time)
            return float(
                self.initial_capital * self.strategy_weights.get(strategy_id, 1.0)
                + self._strategy_realized.get(strategy_id, 0)
                - self._strategy_costs.get(strategy_id, 0)
                + sum(
                    value
                    for position_id, value in unrealized.items()
                    if self._position_strategy.get(position_id) == strategy_id
                )
            )
        weight = self.strategy_weights.get(strategy_id, 1.0)
        unrealized_pnl = 0.0
        for (pair, sid), trade in self.current_trades.items():
            if sid != strategy_id or trade is None or not trade.is_open:
                continue
            price = self._current_prices.get(pair)
            if price is None:
                continue
            unrealized_pnl += trade.calculate_unrealized_pnl(price)
        return self.current_capital * weight + unrealized_pnl

    def get_position(self, pair: str, strategy_id: str | None = None) -> Trade | None:
        assert strategy_id is not None, "strategy_id must be provided"
        return self.current_trades.get((pair, strategy_id), None)

    def has_position(self, pair: str, strategy_id: str | None = None) -> bool:
        return self.get_position(pair, strategy_id=strategy_id) is not None

    async def open_position(
        self,
        pair: str,
        side: PositionSide,
        price: float,
        timestamp: datetime,
        stake_amount: float,
        leverage: int = 1,
        stop_loss: float | None = None,
        take_profit: float | None = None,
        tag: str | None = None,
        strategy_id: str | None = None,
        quantity: float | None = None,
    ) -> Trade | None:
        """Open a position on behalf of one strategy, within its weighted share."""
        sid = strategy_id
        assert sid is not None, "strategy_id must be provided"
        key = (pair, sid)
        self.current_trades.setdefault(key, None)
        if self.current_trades[key] is not None:
            logger.info("pair %s (strategy %s) already has a position", pair, sid)
            return None

        if quantity is not None:
            stake_amount = (
                quantity
                * self._apply_slippage(price, side, sid)
                * self.instrument(pair).contract_size
                * self._account_rate(pair, timestamp)
                / leverage
            )
            if stake_amount > self.current_capital - self.get_used_margin():
                return None

        # The stake already comes from weighted capital, so the strategy's own
        # headroom is measured unweighted here; that absorbs the shortfall a
        # commission introduces.
        strategy_margin = self._get_strategy_used_margin(sid)
        strategy_available = self.current_capital - strategy_margin
        if stake_amount > strategy_available:
            if strategy_available <= 0:
                logger.info(
                    "%s: %s [%s] entry skipped, strategy capital exhausted. "
                    "Margin used: %.2f, Capital: %.2f",
                    timestamp,
                    pair,
                    sid,
                    strategy_margin,
                    self.current_capital,
                )
                return None
            logger.info(
                "%s: %s [%s] stake reduced to the strategy's capital. "
                "Requested: %.2f, Placed: %.2f",
                timestamp,
                pair,
                sid,
                stake_amount,
                strategy_available,
            )
            stake_amount = strategy_available

        # Capital is shared, so the account-wide headroom bounds it too.
        used_margin = self.get_used_margin()
        overall_available = self.current_capital - used_margin
        if stake_amount > overall_available:
            if overall_available <= 0:
                logger.info(
                    "%s: %s [%s] entry skipped, account capital exhausted. "
                    "Total margin: %.2f, Capital: %.2f",
                    timestamp,
                    pair,
                    sid,
                    used_margin,
                    self.current_capital,
                )
                return None
            logger.info(
                "%s: %s [%s] stake reduced to the account's capital. Requested: %.2f, Placed: %.2f",
                timestamp,
                pair,
                sid,
                stake_amount,
                overall_available,
            )
            stake_amount = overall_available

        if stake_amount <= 0:
            return None

        execution_price = self._apply_slippage(price, side, sid)
        entry_slippage = abs(execution_price - price) / price * stake_amount * leverage

        multiplier = self.instrument(pair).contract_size
        amount = (
            quantity
            if quantity is not None
            else (stake_amount / (execution_price * self._account_rate(pair, timestamp)))
            * leverage
            / multiplier
        )
        final_amount = self._ledger_open(key, pair, side, amount, price, timestamp, leverage)
        if final_amount is None:
            return None
        amount = final_amount
        position_value = execution_price * amount * multiplier
        fees = self._calculate_fees(position_value, sid)

        tp_req = None
        if take_profit is not None:
            tp_req = TakeProfitRequest.from_result(take_profit)

        trade = Trade(
            pair=pair,
            entry_date=timestamp,
            entry_price=execution_price,
            side=side,
            amount=amount,
            multiplier=multiplier,
            leverage=leverage,
            stake_amount=stake_amount,
            fees=fees,
            slippage=entry_slippage,
            stop_loss=stop_loss,
            take_profit_request=tp_req,
            strategy_id=sid,
        )

        order_id = str(next(self._order_id_counter))
        entry_order = Order(
            order_id=order_id,
            client_order_id=order_id,
            timestamp=timestamp,
            symbol=pair,
            order_type=OrderType.MARKET,
            position_effect=PositionEffect.OPEN,
            side=side,
            price=price,
            avg_price=execution_price,
            amount=amount,
            stake_amount=stake_amount,
            fees=fees,
            slippage=entry_slippage,
            tag=tag,
        )
        trade.add_order(entry_order)
        if self._fx_conversion is not None:
            trade.set_custom_data("_account_position_id", self._ledger_ids[key])
        self.current_trades[key] = trade
        return trade

    async def close_position(
        self,
        pair: str,
        price: float,
        current_time: datetime,
        tag: str | None = None,
        strategy_id: str | None = None,
        fill_style: FillStyle = FillStyle.MARKET,
    ) -> Trade | None:
        """Close one strategy's position on a pair."""
        sid = strategy_id
        assert sid is not None, "strategy_id must be provided"
        key = (pair, sid)
        self.current_trades.setdefault(key, None)
        trade = self.current_trades[key]
        if trade is None:
            return None

        await self._fill_close(trade, price, current_time, tag, fill_style)
        del self.current_trades[key]
        return trade

    async def adjust_position(
        self,
        pair: str,
        stake_amount: float,
        price: float,
        timestamp: datetime,
        tag: str | None = None,
        strategy_id: str | None = None,
        target_budget: float | None = None,
        quantity: float | None = None,
        fill_style: FillStyle = FillStyle.MARKET,
    ) -> Order | None:
        """Increase or reduce one strategy's position on a pair."""
        sid = strategy_id
        trade = self.get_position(pair, strategy_id=sid)
        if trade is None or not trade.is_open:
            return None

        if quantity is not None:
            order_side = (
                trade.side
                if stake_amount > 0
                else (PositionSide.SHORT if trade.side is PositionSide.LONG else PositionSide.LONG)
            )
            value = (
                quantity
                * self._apply_slippage(price, order_side, sid, fill_style)
                * trade.multiplier
                * self._account_rate(pair, timestamp)
                / trade.leverage
            )
            stake_amount = value if stake_amount > 0 else -value
        if stake_amount > 0:
            used_margin = self.get_used_margin()
            available = self.current_capital - used_margin
            if stake_amount > available:
                return None
            assert sid is not None, "strategy_id must be provided"
            weight = self.strategy_weights[sid]
            strategy_margin = self._get_strategy_used_margin(sid)
            strategy_available = self.current_capital * weight - strategy_margin
            if target_budget is not None:
                # A portfolio transaction already fixes its equity budget. Mark
                # retained slots instead of applying the realized-capital cap twice.
                marked_margin = sum(
                    p.current_amount
                    * self._current_prices.get(p.pair, p.entry_price)
                    * p.multiplier
                    * self._account_rate(p.pair, timestamp)
                    / p.leverage
                    for _, owner, p in self.get_all_positions()
                    if owner == sid and not self._cash_spot(p.pair)
                )
                strategy_available = target_budget - marked_margin
            if stake_amount > strategy_available + 1e-10:
                return None
            return await self._increase_position(
                trade, stake_amount, price, timestamp, tag, quantity=quantity
            )
        elif stake_amount < 0:
            return await self._decrease_position(
                trade,
                abs(stake_amount),
                price,
                timestamp,
                tag,
                fill_style=fill_style,
                quantity=quantity,
            )
        return None

    def get_used_margin(self) -> float:
        """Stake committed across every strategy."""
        if self._fx_conversion is not None:
            return float(sum(position.margin for position in self._ledger._open_positions()))
        used_margin = 0.0
        for trade in self.current_trades.values():
            if trade is not None and trade.is_open:
                if not self._cash_spot(trade.pair):
                    used_margin += trade.current_stake_amount * self._account_rate(trade.pair)
        return used_margin

    def _get_strategy_used_margin(self, strategy_id: str) -> float:
        """Stake committed by one strategy."""
        if self._fx_conversion is not None:
            positions = {
                position.position_id: position for position in self._ledger._open_positions()
            }
            return float(
                sum(
                    positions[position_id].margin
                    for key, position_id in self._ledger_ids.items()
                    if isinstance(key, tuple) and key[1] == strategy_id and position_id in positions
                )
            )
        used = 0.0
        for (_pair, sid), trade in self.current_trades.items():
            if sid == strategy_id and trade is not None and trade.is_open:
                if not self._cash_spot(_pair):
                    used += trade.current_stake_amount * self._account_rate(_pair)
        return used

    def update_equity(
        self,
        current_time: datetime,
        prices: dict[str, float],
        low_prices: dict[str, float] | None = None,
        high_prices: dict[str, float] | None = None,
        portfolio_margin: bool = False,
    ) -> float:
        """Append one equity-curve record summing every strategy's positions."""
        if self._fx_conversion is not None:
            selected_marks = self._account_marks(prices)
            open_instruments = {
                position.instrument_id for position in self._ledger._open_positions()
            }
            if set(selected_marks) != open_instruments:
                raise SpecValidationError(
                    "FX account valuation requires the last known mark for every open instrument"
                )
            worst_marks = dict(selected_marks)
            best_marks = dict(selected_marks)
            netted = (
                self.net_worst_best_marks(prices, low_prices, high_prices)
                if portfolio_margin
                else None
            )
            for pair, position in self._active_positions():
                if netted is not None:
                    worst, best = netted[pair]
                elif position.side is PositionSide.LONG:
                    worst = low_prices.get(pair, prices[pair]) if low_prices else prices[pair]
                    best = high_prices.get(pair, prices[pair]) if high_prices else prices[pair]
                else:
                    worst = high_prices.get(pair, prices[pair]) if high_prices else prices[pair]
                    best = low_prices.get(pair, prices[pair]) if low_prices else prices[pair]
                worst_marks[pair] = worst
                best_marks[pair] = best
            event = self._ledger.record_equity(
                timestamp=_as_utc(current_time),
                marks=selected_marks,
                worst_marks=worst_marks,
                best_marks=best_marks,
                replace_last=(self._ledger._last_equity_timestamp() == _as_utc(current_time)),
            )
            current_equity = float(event.equity + self._external_cash_delta)
            realized = float(event.realized_equity + self._external_cash_delta)
            self.equity_curve.append(
                {
                    "timestamp": current_time,
                    "capital": realized,
                    "equity": current_equity,
                    "min_equity": float(event.min_equity + self._external_cash_delta),
                    "max_equity": float(event.max_equity + self._external_cash_delta),
                    "unrealized_pnl": event.unrealized_pnl,
                    "realized_pnl": realized - self.initial_capital,
                }
            )
            return current_equity
        unrealized_pnl = 0.0
        min_unrealized_pnl = 0.0
        max_unrealized_pnl = 0.0

        marks = None
        if portfolio_margin:
            marks = self.net_worst_best_marks(prices, low_prices, high_prices)

        for (pair, _sid), position in self.current_trades.items():
            if position is None:
                continue
            price = prices.get(pair)
            if price is None:
                continue

            position_unrealized_pnl = position.calculate_unrealized_pnl(price)
            unrealized_pnl += position_unrealized_pnl

            if marks is not None:
                worst_price, best_price = marks[pair]
            elif position.side == PositionSide.LONG:
                worst_price = low_prices.get(pair, price) if low_prices else price
                best_price = high_prices.get(pair, price) if high_prices else price
            else:
                worst_price = high_prices.get(pair, price) if high_prices else price
                best_price = low_prices.get(pair, price) if low_prices else price

            min_unrealized_pnl += position.calculate_unrealized_pnl(worst_price)
            max_unrealized_pnl += position.calculate_unrealized_pnl(best_price)

        current_equity = self.current_capital + unrealized_pnl
        min_equity = self.current_capital + min_unrealized_pnl
        max_equity = self.current_capital + max_unrealized_pnl

        self.equity_curve.append(
            {
                "timestamp": current_time,
                "capital": self.current_capital,
                "equity": current_equity,
                "min_equity": min_equity,
                "max_equity": max_equity,
                "unrealized_pnl": unrealized_pnl,
                "realized_pnl": self.current_capital - self.initial_capital,
            }
        )
        return current_equity

    def get_total_equity(self, current_prices: dict[str, float]) -> float:
        """Realized capital plus unrealized profit across every strategy."""
        if self._fx_conversion is not None:
            marks = self._account_marks(current_prices)
            if set(marks) != {
                position.instrument_id for position in self._ledger._open_positions()
            }:
                raise SpecValidationError(
                    "FX account valuation requires the last known mark for every open instrument"
                )
            return float(
                self._ledger.values(marks, self._current_time)[0] + self._external_cash_delta
            )
        unrealized_pnl = 0.0
        for (pair, _sid), trade in self.current_trades.items():
            if trade is not None and trade.is_open:
                price = current_prices.get(pair)
                if price is None:
                    continue
                unrealized_pnl += trade.calculate_unrealized_pnl(price)
        return self.current_capital + unrealized_pnl

    def get_total_maintenance_margin(
        self, current_prices: dict[str, float], maintenance_margin_rate: float
    ) -> float:
        """Maintenance margin required across every strategy."""
        total = 0.0
        for (pair, _sid), trade in self.current_trades.items():
            if trade is not None and trade.is_open:
                if self._fx_conversion is not None and self._cash_spot(pair):
                    continue
                price = current_prices.get(pair)
                if price is None:
                    continue
                total += (
                    price
                    * trade.current_amount
                    * trade.multiplier
                    * self._account_rate(pair)
                    * maintenance_margin_rate
                )
        return total

    def apply_funding_fee(
        self,
        pair: str,
        funding_rate: float,
        current_price: float,
        timestamp: datetime,
        strategy_id: str | None = None,
    ) -> float:
        """Settle funding on one strategy's position."""
        sid = strategy_id
        assert sid is not None, "strategy_id must be provided"
        trade = self.get_position(pair, strategy_id=sid)
        if trade is None or not trade.is_open:
            return 0.0
        if funding_rate == 0.0:
            return 0.0

        return self._settle_funding(trade, funding_rate, current_price, timestamp)

    def get_all_positions(self) -> list[tuple[str, str, Trade]]:
        """Every open position as ``(pair, strategy_id, trade)``."""
        result = []
        for (pair, sid), trade in self.current_trades.items():
            if trade is not None and trade.is_open:
                result.append((pair, sid, trade))
        return result


__all__ = ["EnsemblePositionManager", "PositionManager"]
