"""Shared fixtures for the event-driven backtest engine's contract checks.

The strategies here are deliberately minimal: each one declares the smallest
behaviour a check needs and nothing else, so what a check is about is the
strategy it picks rather than a flag buried in a shared one.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pandas as pd

from ohlryn.backtest.engine import Backtester, StrategyRun
from ohlryn.backtest.engine.data import HistoricalDataSource
from ohlryn.data import parse_timeframe
from ohlryn.strategy import IStrategy

_EPOCH = datetime(2026, 1, 1, tzinfo=UTC)
_PAIR = "EXAMPLE/USDT"
_PERPETUAL = "EXAMPLE/USDT:USDT"
_TIMEFRAME = "1h"
_VENUE = "example-venue"
# Two instruments on one underlying: the case the netting rule is written for.
_LONG_LEG = "AAA/USDT"
_SHORT_LEG = "AAA/USDT:USDT"


class _EnterThenExitStrategy(IStrategy):
    """Enter on the second candle and exit on the fourth."""

    can_short = False
    custom_leverage = 1

    async def calculate_indicators(self, pair, dataframe):
        return dataframe.copy()

    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["enter_long"] = [int(position == 1) for position in range(len(rows))]
        return rows

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = [int(position == 3) for position in range(len(rows))]
        return rows

    async def custom_stake_amount(self, current_time, pair, current_rate, side):
        return 100.0


class _RankingStrategy(_EnterThenExitStrategy):
    async def rank_candidates(self, current_time, candidates):
        return candidates


class _BuyingStrategy(_EnterThenExitStrategy):
    """Buy into the second candle and hold, at a stake the run can set."""

    stake = 100.0

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = 0
        return rows

    async def custom_stake_amount(self, current_time, pair, current_rate, side):
        return self.stake


class _SellingStrategy(_BuyingStrategy):
    """Sell into the second candle and hold."""

    can_short = True

    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["enter_long"] = 0
        rows["enter_short"] = [int(position == 1) for position in range(len(rows))]
        return rows

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = 0
        rows["exit_short"] = 0
        return rows


def _frame(
    closes: list[float],
    start_offset: int = 0,
    opens: list[float] | None = None,
    band: float = 0.01,
    step_hours: int = 1,
    start: datetime = _EPOCH,
) -> pd.DataFrame:
    # Candles are spaced by the timeframe they claim to be, or the frame states
    # intervals that overlap.
    dates = pd.DatetimeIndex(
        [
            start + timedelta(hours=start_offset + offset * step_hours)
            for offset in range(len(closes))
        ]
    ).as_unit("ns")
    # Opening and closing at the same price keeps most cases simple; a case that
    # has to tell the two apart states its own opens, and the range then spans
    # both so the candle stays consistent.
    opens = list(opens) if opens is not None else list(closes)
    frame = pd.DataFrame(
        {
            "date": dates,
            "open": opens,
            "high": [max(pair) * (1 + band) for pair in zip(opens, closes, strict=True)],
            "low": [min(pair) * (1 - band) for pair in zip(opens, closes, strict=True)],
            "close": closes,
            "volume": [1_000.0] * len(closes),
        }
    )
    frame.index = pd.DatetimeIndex(frame["date"])
    frame.index.name = None
    return frame


class _FrameDataSource(HistoricalDataSource):
    """A data source serving one in-memory frame for every instrument.

    Every instrument therefore runs an identical price series. Tests that trade
    more than one rely on that: it makes them signal on the same candle, so what
    decides between them is the ranking and the open-position budget rather than
    a difference in their data.

    It also answers every funding enquiry with one flat rate, so nothing here
    reaches the settlement schedule a real source reads off a file. A case that
    wants that schedule under test needs a different source.
    """

    def __init__(
        self,
        frame: pd.DataFrame,
        funding_rate: float = 0.0,
        pair_frames: dict[str, pd.DataFrame] | None = None,
        **kwargs,
    ) -> None:
        super().__init__(**kwargs)
        self._frame = frame
        self._funding_rate = funding_rate
        # An instrument named here gets its own series instead of the shared one,
        # for cases that need two instruments to move differently.
        self._pair_frames = pair_frames or {}
        self.funding_enquiries: list[tuple[str, datetime, datetime]] = []

    def get_funding_rate(self, pair: str, prev_time: datetime, current_time: datetime) -> float:
        # A flat rate on every candle: the settlement schedule is the file
        # reader's business, and stating it here keeps the accrual itself in
        # view. The interval is recorded because a flat answer would otherwise
        # make the two timestamps unobservable, and they are the whole of what
        # the loop owes a real source.
        self.funding_enquiries.append((pair, prev_time, current_time))
        return self._funding_rate

    def load_funding_rate(self, pair: str) -> pd.DataFrame:
        """State that this in-memory source has a funding series capability."""

        return pd.DataFrame(
            {
                "date": pd.DatetimeIndex([], tz="UTC"),
                "funding_rate": pd.Series(dtype="float64"),
            }
        )

    def load_ohlcv_data(self, pair: str, timeframe: str) -> pd.DataFrame:
        # Each instrument gets its own copy so a stage that writes a column onto
        # one cannot reach the others through a frame they all share.
        key = (pair, timeframe)
        if key not in self.dataframes:
            frame = self._pair_frames.get(pair, self._frame)
            # A real source reads from the window it was given, so candles
            # before it are not served. Without that a warmup reaching further
            # back would have no consequence to observe.
            self.dataframes[key] = frame[frame.index >= self.start_date].copy()
        return super().load_ohlcv_data(pair, timeframe)


def _kwargs(
    strategy_cls,
    closes,
    session="always_open",
    pairs=None,
    opens=None,
    funding_rate=0.0,
    pair_frames=None,
    frame_start_offset=0,
    timeframe=_TIMEFRAME,
    start=_EPOCH,
    **overrides,
):
    from ohlryn.backtest.engine.market import MarketType

    # The instruments under test are whichever the runs trade, so a case that
    # supplies its own runs does not restate their pairs to get a session map.
    if pairs is None:
        runs = overrides.get("strategy_runs")
        pairs = [pair for run in runs for pair in run.pairs] if runs else [_PAIR]
    pairs = list(dict.fromkeys(pairs))
    step = parse_timeframe(timeframe)
    step_hours, remainder = divmod(int(step.total_seconds()), 3600)
    assert step_hours and not remainder, f"the frame steps in whole hours, not {timeframe}"
    end = start + timedelta(hours=len(closes) * step_hours)
    session_map = dict.fromkeys(pairs, session)
    provider = _FrameDataSource(
        _frame(
            closes,
            start_offset=frame_start_offset,
            opens=opens,
            step_hours=step_hours,
            start=start,
        ),
        funding_rate=funding_rate,
        pair_frames=pair_frames,
        start_date=start,
        end_date=end,
        data_dir="/nonexistent",
        market_type=MarketType.CRYPTO,
        exchange="example-venue",
        pair_session_map=session_map,
    )
    kwargs = {
        "start_date": start,
        "end_date": end,
        "strategy_runs": [
            StrategyRun(
                timeframe=timeframe,
                pairs=pairs,
                strategy_cls=strategy_cls,
                strategy_id="example",
            )
        ],
        "data_dir": "/nonexistent",
        "market_type": "crypto",
        "exchange": _VENUE,
        "initial_capital": 1_000.0,
        "commission_rate": 0.0,
        "slippage_rate": 0.0,
        "margin_mode": "cross",
        "maintenance_margin_rate": 0.01,
        "apply_funding_fee": False,
        "pair_session_map": session_map,
        "data_provider": provider,
    }
    kwargs.update(overrides)
    return kwargs


def _build(
    strategy_cls,
    closes,
    session="always_open",
    pairs=None,
    opens=None,
    funding_rate=0.0,
    pair_frames=None,
    frame_start_offset=0,
    timeframe=_TIMEFRAME,
    start=_EPOCH,
    **overrides,
):
    return Backtester(
        **_kwargs(
            strategy_cls,
            closes,
            session=session,
            pairs=pairs,
            opens=opens,
            funding_rate=funding_rate,
            pair_frames=pair_frames,
            frame_start_offset=frame_start_offset,
            timeframe=timeframe,
            start=start,
            **overrides,
        )
    )


def _build_on_disk(
    strategy_cls,
    frames: dict[str, pd.DataFrame],
    data_dir,
    *,
    session="always_open",
    timeframe=_TIMEFRAME,
    **overrides,
):
    """Build a run over candles written to the canonical file layout.

    The in-memory source above seeds the frame cache directly, which is what
    makes it cheap -- and what puts it past everything the loading path does.
    A check about load-time work, or about a calendar profile, has to come
    through here or it observes none of it.
    """

    from ohlryn.backtest.engine.data import resolve_data_file

    for pair, frame in frames.items():
        path = resolve_data_file(
            pair,
            timeframe,
            data_dir=data_dir,
            exchange=_VENUE,
            market_type="crypto",
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        columns = frame[["date", "open", "high", "low", "close", "volume"]]
        columns.reset_index(drop=True).to_feather(path)

    opens = [frame["date"] for frame in frames.values()]
    start = min(column.iloc[0] for column in opens).to_pydatetime()
    end = max(column.iloc[-1] for column in opens).to_pydatetime() + parse_timeframe(timeframe)
    pairs = list(frames)
    session_map = dict.fromkeys(pairs, session)
    kwargs = {
        "start_date": start,
        "end_date": end,
        "strategy_runs": [
            StrategyRun(
                timeframe=timeframe,
                pairs=pairs,
                strategy_cls=strategy_cls,
                strategy_id="example",
            )
        ],
        "data_dir": data_dir,
        "market_type": "crypto",
        "exchange": _VENUE,
        "initial_capital": 1_000.0,
        "commission_rate": 0.0,
        "slippage_rate": 0.0,
        "margin_mode": "cross",
        "maintenance_margin_rate": 0.01,
        "apply_funding_fee": False,
        "pair_session_map": session_map,
    }
    kwargs.update(overrides)
    return Backtester(**kwargs)


class _ScheduledStrategy(_EnterThenExitStrategy):
    """Switch an indicator parameter part-way through the run."""

    threshold = 1
    indicator_param_keys = ["threshold"]
    seen: set[int] = set()
    param_schedule = [
        {
            "start": "2026-01-01T02:00:00+00:00",
            "end": "2026-01-01T04:00:00+00:00",
            "params": {"threshold": 2},
        }
    ]

    async def calculate_indicators(self, pair, dataframe):
        type(self).seen = type(self).seen | {self.threshold}
        rows = dataframe.copy()
        rows["threshold_used"] = self.threshold
        return rows


class _WeightedStrategy(_EnterThenExitStrategy):
    """Size positions from a weighting the strategy keys by hour of day."""

    hour_weights: dict[int, float] = {}
    custom_risk: dict[str, float] = {}


class _redacted_22519de132dfa21e(_EnterThenExitStrategy):
    """Place one resting level below the market and never signal an entry."""

    level_price = 95.0

    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["enter_long"] = 0
        return rows

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = 0
        return rows

    async def grid_entries(self, current_time, pair):
        from ohlryn.models.trade import GridEntry, PositionSide

        return [
            GridEntry(
                level=1,
                price=type(self).level_price,
                position_side=PositionSide.LONG,
                stake_amount=100.0,
            )
        ]


class _AdjustingStrategy(_EnterThenExitStrategy):
    """Add to the position once, on the candle after the entry."""

    position_adjustment_enable = True
    max_position_adjustments: int | None = None

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = 0
        return rows

    async def adjust_trade_position(
        self,
        current_time,
        trade,
        current_rate,
        current_profit,
        min_stake=None,
        max_stake=None,
        **kwargs,
    ):
        if trade.nr_of_successful_entries > 1:
            return None
        return 100.0


class _ShortStrategy(_EnterThenExitStrategy):
    """Sell into the second candle and never buy."""

    can_short = True

    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["enter_long"] = 0
        rows["enter_short"] = [int(position == 1) for position in range(len(rows))]
        return rows

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = 0
        rows["exit_short"] = 0
        return rows


class _CappedStrategy(_EnterThenExitStrategy):
    """Hold at most one position and prefer the last-named instrument."""

    max_open_trades = 1

    async def rank_candidates(self, current_time, candidates):
        return sorted(candidates, key=lambda candidate: candidate.pair, reverse=True)


class _StubRiskService:
    """The smallest service the published risk contract describes."""

    def __init__(self, *, close_from=None, entry_scale=1.0):
        self._close_from = close_from
        self._entry_scale = entry_scale

    def is_defensive(self, strategy_id, current_time):
        # Strategy source asks this one; nothing in a run consults it.
        return False

    def should_close_positions(self, strategy_id, current_time):
        return self._close_from is not None and current_time >= self._close_from

    def get_entry_scale(self, strategy_id, current_time):
        return self._entry_scale


class _WeightedRunStrategy(_EnterThenExitStrategy):
    async def custom_stake_amount(self, current_time, pair, current_rate, side):
        # Size from the share of the account this strategy may draw on, which
        # is the only place a capital weight becomes visible.
        return self.executor.get_capital(self.strategy_id)


class _LeveredStrategy(_EnterThenExitStrategy):
    custom_leverage = 50

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = 0
        return rows

    async def custom_stake_amount(self, current_time, pair, current_rate, side):
        return 500.0


class _RecordingStrategy(_EnterThenExitStrategy):
    """Keep the first instant of every frame it is handed."""

    warmup_bars = 0

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.seen_first: list[datetime] = []

    async def calculate_indicators(self, pair, dataframe):
        if len(dataframe):
            self.seen_first.append(pd.Timestamp(dataframe["date"].iloc[0]).to_pydatetime())
        return dataframe.copy()


class _WarmedStrategy(_RecordingStrategy):
    warmup_bars = 5


class _LongerWarmedStrategy(_RecordingStrategy):
    warmup_bars = 12
