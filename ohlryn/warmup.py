"""History targets shared by full backtests, resume and live acquisition.

Targets are requests, never a minimum number of bars required for execution.
An instrument's leading history may legitimately be shorter.

The only place a run states how much history it wants is the strategy's
``required_history_bars`` setting. A strategy class once declared its own
``warmup_bars`` beside it, and the larger of the two won -- so the same budget
was spelled twice, once next to the parameters it follows from and once in code
that did not change when they did. The class attribute is retired: the engine
no longer reads it and refuses a strategy that still declares it.
"""

from collections.abc import Mapping

from ohlryn.data import parse_timeframe

DEFAULT_WARMUP_BARS = 1000


def resolve_warmup_budget(
    primary_timeframe: str,
    informative_timeframes: tuple[str, ...] = (),
    required_history_bars: Mapping[str, int] | int = 0,
) -> dict[str, int]:
    """Resolve per-timeframe targets: ``max(DEFAULT_WARMUP_BARS, required)``."""
    timeframes = (primary_timeframe, *informative_timeframes)
    values = (
        dict(required_history_bars)
        if isinstance(required_history_bars, Mapping)
        else dict.fromkeys(timeframes, required_history_bars)
    )
    if set(values) != set(timeframes):
        raise ValueError("required_history_bars must cover exactly the declared timeframes")
    for value in values.values():
        if type(value) is not int or value < 0:
            raise ValueError("warmup bars must be non-negative integers")
    for timeframe in timeframes:
        parse_timeframe(timeframe)
    return {timeframe: max(DEFAULT_WARMUP_BARS, values[timeframe]) for timeframe in timeframes}
