"""History targets shared by full backtests, resume and live acquisition.

Targets are requests, never a minimum number of bars required for execution.
An instrument's leading history may legitimately be shorter.
"""

from collections.abc import Mapping

from ohlryn.data import parse_timeframe

DEFAULT_WARMUP_BARS = 1000


def resolve_warmup_budget(
    primary_timeframe: str,
    informative_timeframes: tuple[str, ...] = (),
    required_history_bars: Mapping[str, int] | int = 0,
    strategy_warmup_bars: int = DEFAULT_WARMUP_BARS,
) -> dict[str, int]:
    """Resolve per-timeframe targets; the strategy lookback applies to primary only."""
    timeframes = (primary_timeframe, *informative_timeframes)
    values = (
        dict(required_history_bars)
        if isinstance(required_history_bars, Mapping)
        else dict.fromkeys(timeframes, required_history_bars)
    )
    if set(values) != set(timeframes):
        raise ValueError("required_history_bars must cover exactly the declared timeframes")
    for value in (*values.values(), strategy_warmup_bars):
        if type(value) is not int or value < 0:
            raise ValueError("warmup bars must be non-negative integers")
    for timeframe in timeframes:
        parse_timeframe(timeframe)
    return {
        timeframe: max(
            DEFAULT_WARMUP_BARS,
            values[timeframe],
            strategy_warmup_bars if timeframe == primary_timeframe else 0,
        )
        for timeframe in timeframes
    }
