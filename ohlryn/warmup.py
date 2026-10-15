"""History targets shared by full backtests, resume and live acquisition.

Targets are requests, never a minimum number of bars required for execution.
An instrument's leading history may legitimately be shorter.

The only place a run states how much history it wants is the strategy's
``required_history_bars`` setting. A strategy class once declared its own
``warmup_bars`` beside it, and the larger of the two won -- so the same budget
was spelled twice, once next to the parameters it follows from and once in code
that did not change when they did. The class attribute is retired: the engine
no longer reads it and refuses a strategy that still declares it.

A declared count is the target as stated. The engine once raised every target
to ``DEFAULT_WARMUP_BARS``, so a strategy declaring 80 daily bars still asked a
venue for 1000 and warned when it had published fewer -- the setting named a
number the engine did not use. ``DEFAULT_WARMUP_BARS`` now stands in only where
the setting is absent, and it does so where the setting is read
(``ohlryn.strategy_data``): every consumer then sees the same number. Supplying
it here instead -- reading 0 as "nothing declared" -- left each consumer to
remember the substitution, and the one that forgot (walk-forward planning)
compared a plan with 0 while the run loaded 1000. A stated 0 is a request for
no history before the start, the same as any other stated count.
"""

from collections.abc import Mapping

from ohlryn.timeframes import parse_timeframe

DEFAULT_WARMUP_BARS = 1000


def resolve_warmup_budget(
    primary_timeframe: str,
    informative_timeframes: tuple[str, ...] = (),
    required_history_bars: Mapping[str, int] | int = DEFAULT_WARMUP_BARS,
) -> dict[str, int]:
    """Resolve per-timeframe targets: each timeframe's count as stated.

    A scalar applies to every timeframe; a map must name exactly the ones read.
    """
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
    return {timeframe: values[timeframe] for timeframe in timeframes}
