"""What the live driver runs of a strategy, and what it refuses by name.

Two lists and the check that applies them. They live apart from the driver
because they are read by more than it: ``live doctor`` prints them where an
operator decides whether to open orders, and the capability manifest states the
same inventory for a reader who only has the installed package. A matrix in
three places that could disagree would be worse than no matrix.

Every refusal here has one of three causes: a callback the backtest resolves
against a candle that has not happened yet, a protective order this driver does
not place, or a ledger it does not keep. The refusal says which, so it is clear
whether the answer is to change the strategy or to wait for a release that runs
it.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

from ohlryn.application.live.errors import LiveConfigError
from ohlryn.strategy import IStrategy

#: This runtime's own capability, required before a strategy is built.
DRIVER_CAPABILITY = "live.strategy_driver"

#: The class attributes this driver reads, beside the callbacks below. Named
#: separately because they are declarations rather than calls: a strategy does
#: not answer them, it is them.
DRIVEN_ATTRIBUTES: tuple[str, ...] = (
    "can_short",
    "exit_profit_only",
    "custom_leverage",
    "warmup_bars",
    "position_adjustment_enable",
    "max_position_adjustments",
    "max_open_trades",
    "param_schedule",
    "portfolio_rebalance_enable",
)

#: Everything this driver asks a strategy, in the order one tick asks it. Held
#: here so the report an operator reads and the manifest a reader has cannot
#: drift from what the code does.
DRIVEN_CALLBACKS: tuple[str, ...] = (
    "calculate_indicators",
    "calculate_entry_trend",
    "calculate_exit_trend",
    "bot_start",
    "bot_end",
    "confirm_trade_entry",
    "custom_stake_amount",
    "custom_exit",
    "custom_stop_loss",
    "custom_take_profit",
    "after_close_position",
    "adjust_trade_position",
    "long_entry_target",
    "short_entry_target",
    "grid_entries",
    "rank_candidates",
    "portfolio_request",
    "portfolio_weights",
    "portfolio_rebalance_due",
    "get_entry_order",
    "get_exit_order",
    "get_adjust_order",
)

#: Callbacks this driver does not ask, and why. Each one is refused before the
#: run rather than ignored during it: a strategy whose stop loss never runs is
#: not the strategy that was backtested, and a run that reported success would
#: be reporting it about something else.
#: Empty, and left in place rather than removed: it is the half of the matrix
#: that says which *calls* are refused, and it having no members is the fact
#: worth reading rather than a section worth deleting.
UNDRIVEN_CALLBACKS: Mapping[str, str] = MappingProxyType({})

#: Class attributes that turn on behaviour with the same problem as the
#: callbacks above, and are refused the same way.
#: Empty, and kept for the same reason ``UNDRIVEN_CALLBACKS`` is: the half of
#: the matrix that says which *declarations* are refused, whose having no
#: members is the fact worth reading rather than a section worth deleting.
_UNDRIVEN_ATTRIBUTES: Mapping[str, str] = MappingProxyType({})


#: Every declaration this driver refuses, callbacks and attributes together,
#: for the report that has to show an operator one list rather than two
#: categories they would have to know the difference between.
UNDRIVEN_DECLARATIONS: Mapping[str, str] = MappingProxyType(
    {**UNDRIVEN_CALLBACKS, **_UNDRIVEN_ATTRIBUTES}
)


class UndrivenCapabilityError(LiveConfigError):
    """A strategy declares behaviour this driver does not run.

    A refusal rather than a warning: the alternative is a live run that reports
    success while a part of the strategy it was given never executed.
    """


def undriven_callbacks(strategy: type[IStrategy] | IStrategy) -> tuple[str, ...]:
    """Which of this driver's unsupported callbacks a strategy actually declares.

    Accepts a class or a built instance, the way ``preflight_strategy`` does and
    for the same reason: a strategy that assigns a callback onto ``self`` in its
    constructor declares it just as much as one that writes ``def``, and only
    the instance carries that. Compared against the contract's own default
    rather than against a list of known base classes, so a strategy deriving
    from an intermediate base is read correctly.
    """

    strategy_type = strategy if isinstance(strategy, type) else type(strategy)
    assigned = {} if isinstance(strategy, type) else vars(strategy)
    declared = [
        name
        for name in UNDRIVEN_CALLBACKS
        if name in assigned or getattr(strategy_type, name, None) is not getattr(IStrategy, name)
    ]
    for name in _UNDRIVEN_ATTRIBUTES:
        current = assigned[name] if name in assigned else getattr(strategy_type, name, None)
        if current != getattr(IStrategy, name):
            declared.append(name)
    return tuple(sorted(declared))


def preflight_driven_strategy(strategy: type[IStrategy] | IStrategy) -> None:
    """Refuse, by name, a strategy this driver cannot run whole."""

    undriven = undriven_callbacks(strategy)
    if not undriven:
        return
    strategy_type = strategy if isinstance(strategy, type) else type(strategy)
    reasons = "; ".join(f"{name} ({UNDRIVEN_DECLARATIONS[name]})" for name in undriven)
    raise UndrivenCapabilityError(
        f"strategy {strategy_type.__name__} declares behaviour the live driver does not "
        f"run: {reasons}. Run it in a backtest rather than live with that behaviour "
        "dropped"
    )


__all__ = [
    "DRIVEN_ATTRIBUTES",
    "DRIVEN_CALLBACKS",
    "DRIVER_CAPABILITY",
    "UNDRIVEN_CALLBACKS",
    "UNDRIVEN_DECLARATIONS",
    "UndrivenCapabilityError",
    "preflight_driven_strategy",
    "undriven_callbacks",
]
