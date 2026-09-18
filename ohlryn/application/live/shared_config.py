"""Reading one strategy out of the bot document both modes are driven from.

One document describes one bot: the market a backtest simulates, the venue a
live run reaches, and the strategies both drive. This module reads a strategy
entry out of it -- what class to run, on what instruments, needing what data,
and the handful of things only a live run acts on.

Why the strategy is stated inline rather than in a document of its own: a
driven strategy needs a timeframe and a history depth, and stating them
somewhere else would put one strategy's meaning in two documents that could
then disagree. That is the thing this contract exists to prevent, so there is
one document and the fields below are the whole of it.

The shape is closed by ``schemas/live/v1/bot-config.schema.json``. That schema
is a published artifact rather than a runtime dependency -- nothing here
imports a validator -- so the checks below are the executable half of the same
contract, and the test suite holds the two to each other.

The executable user workflow is described in ``docs/guide/live-trading.md``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from types import MappingProxyType
from typing import Any

from ohlryn.application.live.bot_config import EVENT_ORDER, LiveOrderPolicy
from ohlryn.application.live.errors import LiveConfigError
from ohlryn.backtest.spec import SpecValidationError, _coerce_instrument
from ohlryn.calendar import TradingCalendar, get_calendar

# Re-exported from the one place the shared document's schema_version is owned,
# so this module cannot drift from what ``load_backtest_spec`` and
# ``bot_config`` expect on the same field. See ``bot_config``'s import for why.
from ohlryn.config import SCHEMA_VERSION
from ohlryn.data import parse_timeframe
from ohlryn.live import InstrumentCatalogSnapshot

#: Where a stop loss or a take profit is enforced, which is a live-only
#: question because a backtest has no venue to leave an order resting at.
#:
#: ``local`` is the driver watching the price and closing at market when the
#: stop is breached. It is what a backtest does, so it is the default and the
#: two modes agree -- and it protects nothing while the process is down.
#:
#: ``venue`` leaves a reduce-only stop order at the exchange. It survives the
#: bot, and it triggers on the venue's own rule rather than on the price this
#: driver read, so it can fire at a moment a backtest would not.
#:
#: ``both`` is the arrangement a serious deployment wants: the venue order as
#: the net that outlives the process, and the local watch for the precise rule.
PROTECTIVE_PLACEMENTS = ("local", "venue", "both")

#: The one event timing this runtime runs. Stated rather than assumed, because a
#: requirement document naming another would be describing a different
#: relationship between a candle and a decision.
CLOSED_CANDLE_ONLY = "closed-candle-only"

_TIMEFRAME = re.compile(r"^[1-9][0-9]*[smhdw]$")
_DATA_FIELDS = frozenset(
    {"primary_timeframe", "informative_timeframes", "required_history_bars", "event_timing"}
)
#: What a document has to answer. The other two are still accepted -- a stated
#: ``event_timing`` is held to the one value there is -- but not demanded.
_REQUIRED_DATA_FIELDS = frozenset({"primary_timeframe", "required_history_bars"})
_SAFETY_FIELDS = frozenset({"max_notional", "max_open_positions"})
_UNIVERSE_FIELDS = frozenset({"source", "quote", "contract", "status", "refresh_interval_seconds"})
_UNIVERSE_SOURCES = ("exchange",)
_UNIVERSE_CONTRACTS = ("perpetual",)
_UNIVERSE_STATUSES = ("trading",)


@dataclass(frozen=True, slots=True)
class InstrumentUniverse:
    """A strategy-agnostic selector over an exchange-owned catalog."""

    source: str
    quote: str
    contract: str
    status: str
    refresh_interval_seconds: int

    def resolve(self, snapshot: InstrumentCatalogSnapshot) -> ResolvedInstrumentUniverse:
        """Select a stable, sorted set from one authoritative catalog snapshot."""

        instrument_ids = tuple(
            entry.instrument_id
            for entry in snapshot.entries
            if entry.quote == self.quote
            and entry.contract == self.contract
            and entry.status == self.status
        )
        if not instrument_ids:
            raise LiveConfigError(
                "instrument_universe matched no instruments in exchange catalog "
                f"{snapshot.identity}"
            )
        return ResolvedInstrumentUniverse(
            instrument_ids=instrument_ids,
            snapshot_identity=snapshot.identity,
            observed_at=snapshot.observed_at,
        )


@dataclass(frozen=True, slots=True)
class ResolvedInstrumentUniverse:
    """A selector result carrying the exact catalog identity it came from."""

    instrument_ids: tuple[str, ...]
    snapshot_identity: str
    observed_at: datetime


@dataclass(frozen=True, slots=True)
class StrategyDataRequirements:
    """What one strategy consumes, resolved from its shared config document.

    The same declaration a backtest loads its series from: the live side
    subscribes, prefetches and refreshes against it rather than restating the
    timeframe and the history depth in a second place.
    """

    primary_timeframe: str
    informative_timeframes: tuple[str, ...] = ()
    required_history_bars: Mapping[str, int] | int = 0
    event_timing: str = CLOSED_CANDLE_ONLY

    def __post_init__(self) -> None:
        parse_timeframe(self.primary_timeframe)
        for timeframe in self.informative_timeframes:
            parse_timeframe(timeframe)
        if self.primary_timeframe in self.informative_timeframes:
            raise LiveConfigError(
                "informative timeframes must not repeat the primary timeframe "
                f"{self.primary_timeframe!r}"
            )
        if len(set(self.informative_timeframes)) != len(self.informative_timeframes):
            raise LiveConfigError("informative timeframes must not repeat")
        spellings_by_duration: dict[timedelta, str] = {}
        for timeframe in self.timeframes:
            duration = parse_timeframe(timeframe)
            previous = spellings_by_duration.get(duration)
            if previous is not None:
                raise LiveConfigError(
                    f"timeframes {previous!r} and {timeframe!r} have the same duration"
                )
            spellings_by_duration[duration] = timeframe
        object.__setattr__(
            self,
            "required_history_bars",
            _history_bars(
                self.required_history_bars,
                self.timeframes,
                "required_history_bars",
            ),
        )
        if self.event_timing != CLOSED_CANDLE_ONLY:
            raise LiveConfigError(
                f"this driver runs {CLOSED_CANDLE_ONLY!r} strategies; "
                f"{self.event_timing!r} states a different relationship between a "
                "candle and a decision"
            )

    @property
    def timeframes(self) -> tuple[str, ...]:
        """Every timeframe a run of this strategy has to keep refreshed."""

        return (self.primary_timeframe, *self.informative_timeframes)

    def history_bars_for(self, timeframe: str) -> int:
        """The declared history depth for one of this strategy's timeframes."""

        return self.required_history_bars[timeframe]  # type: ignore[index]


@dataclass(frozen=True, slots=True)
class SharedStrategyConfig:
    """One strategy's meaning, plus the live inputs only a live run decides."""

    path: Path
    strategy_id: str
    #: The strategy class, found in the workspace the way a backtest finds it.
    #: One mechanism rather than two: a live run that resolved strategies
    #: differently would be a live run that can load a different class.
    class_name: str
    params: Mapping[str, Any]
    pair_params: Mapping[str, Mapping[str, Any]]
    parameter_schedule: tuple[Mapping[str, Any], ...] | None
    instrument_ids: tuple[str, ...]
    instrument_universe: InstrumentUniverse | None
    #: Which sessions this strategy may trade in. Resolved from the same public
    #: registry a backtest resolves its profile's calendar from, so the two
    #: modes cannot be looking at different definitions of the same name.
    calendar: TradingCalendar
    requirements: StrategyDataRequirements
    stop_loss_placement: str
    take_profit_placement: str
    #: How long before a candle closes a live run may treat it as closed, to be
    #: filled ahead of the boundary rather than into it. Live only, and stated
    #: beside the other live-only execution choices for that reason: a backtest
    #: has no clock inside a candle, and the decision this produces is the one
    #: that candle was going to produce anyway.
    entry_lead_seconds: float
    #: What this strategy multiplies the account's capital by. Outside the
    #: fingerprint: scaling a deployment up is not a different release, and
    #: requiring a re-verification to do it is how an operator learns to skip
    #: verification.
    capital_weight: float
    #: The backtest run this strategy was verified on. Orders open only when
    #: what is about to trade still resolves to what that run attested, so this
    #: is the whole of the verified-run gate -- and it is a path to something the
    #: operator already produced rather than a document they have to remember
    #: to generate.
    verified_run: Path | None
    safety_limits: Mapping[str, Any]
    #: Effective primary-order policy after strategy override and bot default
    #: resolution. ``None`` preserves the driver's existing OrderSpec behavior.
    execution_policy: LiveOrderPolicy | None = None

    def params_for(self, instrument_id: str) -> dict[str, Any]:
        """Base parameters overlaid by this instrument's declared overrides."""

        return {**self.params, **self.pair_params.get(instrument_id, {})}


#: What one strategy entry in a bot document may state. Everything a backtest
#: reads of a strategy plus everything a live run reads, because they are the
#: same strategy and stating it twice is how the two modes come to disagree.
_ENTRY_FIELDS = frozenset(
    {
        "id",
        "class_name",
        "instruments",
        "instrument_universe",
        "timeframe",
        "data_requirements",
        "strategy_params",
        "pair_params",
        "capital_weight",
        "parameter_schedule",
        "calendar",
        "safety_limits",
        "verified_run",
        "stop_loss",
        "take_profit",
        "entry_lead_seconds",
        "execution_policy",
    }
)

#: The same entry shape, read back out of a published run artifact. The
#: artifact writer resolves ``instruments`` into plain ``instrument_ids``
#: rather than keeping the authoring field, so a manifest entry states that
#: instead.
_MANIFEST_ENTRY_FIELDS = (_ENTRY_FIELDS - {"instruments"}) | {"instrument_ids"}


def strategy_settings(
    document: Mapping[str, Any],
    entry: Mapping[str, Any],
    *,
    root: Path,
    config_path: Path,
    execution_policy: LiveOrderPolicy | None = None,
    manifest: bool = False,
) -> SharedStrategyConfig:
    """Read one strategy out of a bot document, defaults and all.

    A field a strategy does not state is taken from the document, which is what
    keeps a one-strategy bot short: the calendar, the class and the execution
    placements are written once and a strategy says only where it differs. An
    ensemble that genuinely differs states its own, and reads as the exception
    it is.

    ``manifest=True`` reads a resolved run artifact's ``spec.strategies[]``
    entry instead of an authored bot document. A resolved entry already
    carries plain instrument ids under ``instrument_ids`` -- the same
    substitution ``ohlryn.config`` makes when it publishes the run -- rather
    than the authoring ``instruments`` field a bare or full declaration is
    still derived from.
    """

    strategy_id = _text(entry.get("id"), "bot config strategy id")
    label = f"strategy {strategy_id!r}"
    if not manifest and "instrument_ids" in entry:
        raise LiveConfigError(
            f"{label} instrument_ids is no longer supported; declare this strategy's "
            "instruments directly under its own instruments field"
        )
    _closed(entry, _MANIFEST_ENTRY_FIELDS if manifest else _ENTRY_FIELDS, label)
    execution = _object(document.get("execution_policy", {}), "bot config execution_policy")

    def stated(name: str, fallback: object = None) -> object:
        """This strategy's own value, or the document's, or nothing."""

        if name in entry:
            return entry[name]
        if name in execution:
            return execution[name]
        return document.get(name, fallback)

    # Stated by the strategy and nowhere else. Which sessions a strategy trades
    # in is the strategy's answer, and a document that also carried a run-wide
    # one would be two places to write it.
    calendar = _calendar(entry.get("calendar"), label)

    requirements = _entry_requirements(entry, label)
    instrument_ids = (
        _manifest_instrument_ids(entry.get("instrument_ids"), label)
        if manifest
        else _instruments(entry.get("instruments"), label, required=False)
    )
    instrument_universe = _instrument_universe(entry.get("instrument_universe"), label)
    if bool(instrument_ids) == (instrument_universe is not None):
        raise LiveConfigError(
            f"{label} must state exactly one of instrument_ids or instrument_universe"
        )
    return SharedStrategyConfig(
        path=config_path,
        strategy_id=strategy_id,
        class_name=_text(stated("class_name"), f"{label} class_name"),
        params=MappingProxyType(
            dict(_object(entry.get("strategy_params", {}), f"{label} strategy_params"))
        ),
        pair_params=_pair_params(entry.get("pair_params"), label),
        parameter_schedule=_parameter_schedule(entry.get("parameter_schedule"), label),
        instrument_ids=instrument_ids,
        instrument_universe=instrument_universe,
        calendar=calendar,
        requirements=requirements,
        stop_loss_placement=_placement(stated("stop_loss"), label, "stop_loss"),
        take_profit_placement=_placement(stated("take_profit"), label, "take_profit"),
        entry_lead_seconds=_entry_lead(
            stated("entry_lead_seconds"), label, requirements.primary_timeframe
        ),
        capital_weight=_capital_weight(entry.get("capital_weight"), label),
        safety_limits=_safety_limits(entry.get("safety_limits"), label),
        verified_run=_verified_run(entry.get("verified_run"), label, root),
        execution_policy=execution_policy,
    )


def _pair_params(value: object, label: str) -> Mapping[str, Mapping[str, Any]]:
    if value is None:
        return MappingProxyType({})
    declared = _object(value, f"{label} pair_params")
    resolved: dict[str, Mapping[str, Any]] = {}
    for instrument_id, overrides in declared.items():
        _text(instrument_id, f"{label} pair_params instrument")
        resolved[instrument_id] = MappingProxyType(
            dict(_object(overrides, f"{label} pair_params for {instrument_id}"))
        )
    return MappingProxyType(resolved)


def _parameter_schedule(value: object, label: str) -> tuple[Mapping[str, Any], ...] | None:
    if value is None:
        return None
    if not isinstance(value, list):
        raise LiveConfigError(f"{label} parameter_schedule must be an array of windows")
    windows: list[Mapping[str, Any]] = []
    for index, window in enumerate(value):
        stated = _object(window, f"{label} parameter_schedule window {index}")
        _closed(
            stated,
            frozenset({"start", "end", "params"}),
            f"{label} parameter_schedule window {index}",
        )
        missing = [name for name in ("start", "end", "params") if name not in stated]
        if missing:
            raise LiveConfigError(
                f"{label} parameter_schedule window {index} requires {missing[0]}"
            )
        _text(stated["start"], f"{label} parameter_schedule window {index} start")
        _text(stated["end"], f"{label} parameter_schedule window {index} end")
        params = _object(stated["params"], f"{label} parameter_schedule window {index} params")
        windows.append(
            MappingProxyType(
                {"start": stated["start"], "end": stated["end"], "params": dict(params)}
            )
        )
    return tuple(windows)


def _instrument_universe(value: object, label: str) -> InstrumentUniverse | None:
    if value is None:
        return None
    universe = _object(value, f"{label} instrument_universe")
    _closed(universe, _UNIVERSE_FIELDS, f"{label} instrument_universe")
    source = universe.get("source")
    if source not in _UNIVERSE_SOURCES:
        raise LiveConfigError(
            f"{label} instrument_universe source must be one of {list(_UNIVERSE_SOURCES)}"
        )
    contract = universe.get("contract")
    if contract not in _UNIVERSE_CONTRACTS:
        raise LiveConfigError(
            f"{label} instrument_universe contract must be one of {list(_UNIVERSE_CONTRACTS)}"
        )
    status = universe.get("status")
    if status not in _UNIVERSE_STATUSES:
        raise LiveConfigError(
            f"{label} instrument_universe status must be one of {list(_UNIVERSE_STATUSES)}"
        )
    refresh = universe.get("refresh_interval_seconds")
    if type(refresh) is not int or refresh < 1:
        raise LiveConfigError(
            f"{label} instrument_universe refresh_interval_seconds must be a positive integer"
        )
    return InstrumentUniverse(
        source=source,
        quote=_text(universe.get("quote"), f"{label} instrument_universe quote"),
        contract=contract,
        status=status,
        refresh_interval_seconds=refresh,
    )


def _entry_requirements(entry: Mapping[str, Any], label: str) -> StrategyDataRequirements:
    """What candles this strategy needs, however the entry chose to say it.

    ``timeframe`` alone is what a backtest has always written and is enough for
    one: a simulation holds the whole series, so a history depth is a number it
    can always satisfy. A live run cannot, so a strategy that will be deployed
    states ``data_requirements`` and gets told how many bars it is waiting for.
    """

    declared = entry.get("data_requirements")
    stated = entry.get("timeframe")
    if declared is not None and stated is not None:
        primary = declared.get("primary_timeframe") if isinstance(declared, Mapping) else None
        if primary is not None and primary != stated:
            # One fact, two spellings, and the two modes read them in opposite
            # order. Refused rather than resolved, because whichever this run
            # picked, the run that verified it may have picked the other.
            raise LiveConfigError(
                f"{label} states timeframe {stated!r} and data_requirements."
                f"primary_timeframe {primary!r}; they name one candle, so state it once"
            )
    if declared is not None:
        return _requirements(declared, label)
    timeframe = _text(stated, f"{label} timeframe")
    return StrategyDataRequirements(primary_timeframe=timeframe)


def _capital_weight(value: object, label: str) -> float:
    """What this strategy multiplies the account's capital by.

    One dial rather than two. A weight and a separate "fraction of it to use"
    would multiply to the same number, and nothing distinguishes them once
    weights are not normalised -- turning one strategy down changes nothing
    about any other, so there is no portfolio to preserve by keeping them apart.
    """

    if value is None:
        return 1.0
    if type(value) is bool or not isinstance(value, (int, float)) or value <= 0:
        raise LiveConfigError(f"{label} capital_weight must be a number above zero")
    return float(value)


def _calendar(value: object, label: str) -> TradingCalendar:
    """Which sessions this strategy trades, defaulting to around the clock.

    A perpetual is ``always_open`` and states nothing; an instrument with a
    session says so once, here, and both modes read it. Resolved rather than
    kept as a name so a document naming a profile this engine does not ship is
    refused while it is being read.
    """

    declared = "always_open" if value is None else _text(value, f"{label} calendar")
    try:
        return get_calendar(declared)
    except (ValueError, LookupError) as exc:
        raise LiveConfigError(f"{label} calendar cannot be resolved: {exc}") from exc


def _requirements(value: object, label: str) -> StrategyDataRequirements:
    requirements = _object(value, f"{label} data_requirements")
    _closed(requirements, _DATA_FIELDS, f"{label} data_requirements")
    # Only what a document can actually answer differently. ``event_timing`` has
    # one legal value and no second reading, and a strategy that reads no other
    # timeframe has nothing to list -- requiring either made an author type a
    # value that could not vary.
    missing = sorted(_REQUIRED_DATA_FIELDS - set(requirements))
    if missing:
        raise LiveConfigError(f"{label} data_requirements requires {missing[0]}")
    informative = requirements.get("informative_timeframes", [])
    if not isinstance(informative, list):
        raise LiveConfigError(f"{label} data_requirements informative_timeframes must be an array")
    primary = _timeframe(
        requirements["primary_timeframe"], f"{label} data_requirements primary_timeframe"
    )
    informative_timeframes = tuple(
        _timeframe(entry, f"{label} data_requirements informative_timeframes")
        for entry in informative
    )
    bars = _history_bars(
        requirements["required_history_bars"],
        (primary, *informative_timeframes),
        f"{label} data_requirements required_history_bars",
    )
    if requirements.get("event_timing", CLOSED_CANDLE_ONLY) != CLOSED_CANDLE_ONLY:
        raise LiveConfigError(
            f"{label} data_requirements event_timing must be {CLOSED_CANDLE_ONLY!r}"
        )
    return StrategyDataRequirements(
        primary_timeframe=primary,
        informative_timeframes=informative_timeframes,
        required_history_bars=bars,
        event_timing=CLOSED_CANDLE_ONLY,
    )


def _history_bars(
    value: object,
    timeframes: tuple[str, ...],
    label: str,
) -> Mapping[str, int]:
    """Normalize scalar compatibility and hold a map to its declared series."""

    if type(value) is int:
        if value < 0:
            raise LiveConfigError(f"{label} must be a non-negative integer or timeframe map")
        return MappingProxyType(dict.fromkeys(timeframes, value))
    if not isinstance(value, Mapping):
        raise LiveConfigError(f"{label} must be a non-negative integer or timeframe map")
    unknown = sorted(set(value) - set(timeframes))
    if unknown:
        raise LiveConfigError(f"{label} has undeclared timeframe {unknown[0]!r}")
    missing = sorted(set(timeframes) - set(value))
    if missing:
        raise LiveConfigError(f"{label} requires timeframe {missing[0]!r}")
    normalized: dict[str, int] = {}
    for timeframe in timeframes:
        bars = value[timeframe]
        if type(bars) is not int or bars < 0:
            raise LiveConfigError(f"{label} for {timeframe!r} must be a non-negative integer")
        normalized[timeframe] = bars
    return MappingProxyType(normalized)


def _verified_run(value: object, label: str, config_path: Path) -> Path | None:
    """Where the backtest that verified this strategy left its artifact.

    Resolved against the config that names it, so a checkout is the same
    deployment wherever it sits. Absent is allowed and means this strategy
    cannot open orders -- a run that has not been verified is not one this
    package will let trade, and saying so by omission is clearer than a flag
    that says it twice.
    """

    if value is None:
        return None
    text = _text(value, f"{label} live verified_run")
    candidate = Path(text)
    if candidate.is_absolute():
        return candidate.resolve()
    return (config_path.parent / candidate).resolve()


def _entry_lead(value: object, label: str, timeframe: str) -> float:
    """How early a candle may be decided on, refusing what cannot mean anything.

    Bounded by the timeframe below it, because a lead as long as the candle is
    a run deciding on a candle that has barely started -- which is not an early
    decision, it is a different strategy. Absent means zero, which is the
    behaviour of every run that does not ask for this.
    """

    if value is None:
        return 0.0
    if type(value) is bool or not isinstance(value, (int, float)):
        raise LiveConfigError(f"{label} live entry_lead_seconds must be a number")
    lead = float(value)
    if lead < 0:
        raise LiveConfigError(f"{label} live entry_lead_seconds must not be negative")
    candle = parse_timeframe(timeframe).total_seconds()
    if lead >= candle:
        raise LiveConfigError(
            f"{label} live entry_lead_seconds is {lead:g}s on a {candle:g}s candle; a lead as "
            "long as the candle decides on one that has barely started, which is a different "
            "strategy rather than an early fill"
        )
    return lead


def _placement(value: object, label: str, field: str) -> str:
    """Where one kind of protection is enforced, defaulting to what a backtest does."""

    if value is None:
        return "local"
    if value not in PROTECTIVE_PLACEMENTS:
        raise LiveConfigError(f"{label} {field} must be one of {list(PROTECTIVE_PLACEMENTS)}")
    return value


def _safety_limits(value: object, label: str) -> Mapping[str, Any]:
    """Operational ceilings, read and reported rather than applied.

    They are kept because a reader of ``live doctor`` should see what the
    document declares; nothing here enforces them, and the report says so.
    """

    if value is None:
        return MappingProxyType({})
    limits = _object(value, f"{label} live safety_limits")
    _closed(limits, _SAFETY_FIELDS, f"{label} live safety_limits")
    if not limits:
        raise LiveConfigError(f"{label} live safety_limits must state at least one limit")
    notional = limits.get("max_notional")
    if notional is not None and (
        type(notional) is bool or not isinstance(notional, (int, float)) or notional < 0
    ):
        raise LiveConfigError(f"{label} live safety_limits max_notional must be a number")
    positions = limits.get("max_open_positions")
    if positions is not None and (type(positions) is not int or positions < 1):
        raise LiveConfigError(
            f"{label} live safety_limits max_open_positions must be a positive integer"
        )
    return MappingProxyType(dict(limits))


def _instruments(value: object, label: str, *, required: bool = True) -> tuple[str, ...]:
    """This strategy's traded instrument ids, from its own ``instruments``.

    Resolution reuses the backtest side's coercion so a bare id (freqtrade-style
    ``BASE/QUOTE`` or ``BASE/QUOTE:QUOTE``) or a full instrument object is
    accepted identically here and in ``load_backtest_spec`` -- one grammar, read
    by both modes, rather than two that could drift apart. Only the id survives:
    a live run keys everything else it needs by id, and currency/type/multiplier
    are the backtest engine's concern.
    """

    if value is None and not required:
        return ()
    if not isinstance(value, list) or not value:
        raise LiveConfigError(f"{label} requires a non-empty instruments list")
    ids: list[str] = []
    for entry in value:
        try:
            instrument = _coerce_instrument(entry, f"{label} instruments item")
        except SpecValidationError as exc:
            raise LiveConfigError(str(exc)) from exc
        ids.append(instrument.id)
    if len(set(ids)) != len(ids):
        raise LiveConfigError(f"{label} repeats an instrument")
    return tuple(ids)


def _manifest_instrument_ids(value: object, label: str) -> tuple[str, ...]:
    """A manifest entry's already-resolved ``instrument_ids``, ids only.

    Unlike ``_instruments``, there is nothing left to derive: the artifact
    writer already reduced each declaration to its id.
    """

    if value is None:
        return ()
    if not isinstance(value, list) or not value:
        raise LiveConfigError(f"{label} requires a non-empty instrument_ids list")
    ids = tuple(_text(item, f"{label} instrument_ids item") for item in value)
    if len(set(ids)) != len(ids):
        raise LiveConfigError(f"{label} repeats an instrument")
    return ids


def _timeframe(value: object, label: str) -> str:
    timeframe = _text(value, label)
    if not _TIMEFRAME.match(timeframe):
        raise LiveConfigError(f"{label} must be spelled like '15m' or '4h', not {timeframe!r}")
    return timeframe


def _closed(document: Mapping[str, object], allowed: frozenset[str], label: str) -> None:
    unknown = sorted(set(document) - allowed)
    if unknown:
        raise LiveConfigError(f"unknown {label} field: {unknown[0]}")


def _object(value: object, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise LiveConfigError(f"{label} must be an object")
    return value


def _text(value: object, label: str) -> str:
    if type(value) is not str or not value.strip():
        raise LiveConfigError(f"{label} must be a non-empty string")
    return value


__all__ = [
    "EVENT_ORDER",
    "SCHEMA_VERSION",
    "CLOSED_CANDLE_ONLY",
    "PROTECTIVE_PLACEMENTS",
    "InstrumentUniverse",
    "ResolvedInstrumentUniverse",
    "SharedStrategyConfig",
    "strategy_settings",
    "StrategyDataRequirements",
]
