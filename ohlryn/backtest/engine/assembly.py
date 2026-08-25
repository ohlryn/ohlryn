"""Assemble a runnable engine from a resolved specification.

This is the mirror of :mod:`ohlryn.backtest.engine.artifact`. That module takes
a finished run and says what produced it; this one takes a specification and
produces the run. Between them a caller holds a configuration file at one end
and a published artifact at the other, and states nothing twice.

The split is the same one the artifact layer settled on -- whoever knows a fact
says it -- read in the other direction:

- The **specification states what a run is**: its account, its costs, its
  instruments, its calendar, its strategies. All of it is already canonical, so
  nothing here reinterprets it.
- The **specification also states where its inputs live**, under ``data`` and
  ``workspace``. Those profiles are the config's own storage vocabulary, which
  is why a run is reproducible from the config alone rather than from a command
  line that has to be remembered alongside it.
- A **caller may override either location** without editing the config, because
  where a file sits is an operational fact and not a property of the run.

The account's margin permissions are carried through rather than assumed: a run
that explicitly bans naked shorts is refused one, and a position may not exceed
an explicit account leverage ceiling. Omitted restrictions leave strategy
intent in charge. What the account cannot state is a leverage it *applies* --
each strategy declares its own -- so a declared number is a ceiling and never a
setting.

What this layer will not do is fill in silence. A specification that declares
something the engine does not read is refused rather than assembled: a config
naming a stop loss the loop never applies would otherwise run to completion and
report numbers for a strategy nobody configured.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ohlryn.backtest.engine.data import get_data_end_date, get_data_start_date
from ohlryn.backtest.engine.loop import Backtester, StrategyRun
from ohlryn.backtest.engine.market import MarketType
from ohlryn.backtest.spec import BacktestSpec, MarginPolicy, MarginSpec, MarkPolicy
from ohlryn.calendar import get_calendar
from ohlryn.strategy import (
    DiagnosticStatus,
    IStrategy,
    StrategyLoader,
    WorkspaceStrategySource,
)

# What a `data` profile may say on this path. `dir` and the run window are
# optional because both have an honest answer without the caller: the config's
# own directory, and the extent of the files themselves.
_DATA_FIELDS = frozenset({"dir", "exchange", "market_type", "start", "end"})
_WORKSPACE_FIELDS = frozenset({"source", "path"})
# The one strategy source this runtime knows how to read: a directory the caller
# points at. A document naming another would be describing a load that does not
# happen here.
_EXTERNAL_WORKSPACE = "external"
# The strategy payload fields the engine actually reads. Everything else in the
# open payload vocabulary belongs to a different runtime and is refused, so a
# run cannot silently drop a field its author expected to matter.
_REQUIRED_STRATEGY_FIELDS = frozenset({"id", "class_name", "instrument_ids"})
_OPTIONAL_STRATEGY_FIELDS = frozenset(
    {
        "timeframe",
        "strategy_params",
        "pair_params",
        "capital_weight",
        "parameter_schedule",
        # Which sessions this strategy's instruments have candles in. Stated on
        # the strategy because choosing what to trade is the strategy's job, and
        # read here to build the per-pair session map the loop walks.
        "calendar",
        # Stated in the same document and read by a live run rather than here.
        # Accepted rather than refused because one document describes one bot:
        # a simulation that rejected the fields its own deployment needs would
        # send the author back to keeping two of them.
        "data_requirements",
        "margin",
        "safety_limits",
        "verified_run",
        # Timing and venue-side order behaviour, which a simulation has no
        # answer for: it fills at the candle it holds, and it places nothing on
        # a venue. Named here so the one document a bot is authored in still
        # loads for the mode that cannot act on them.
        "entry_lead_seconds",
        "stop_loss",
        "take_profit",
    }
)
# What one window of an inline schedule is. Nothing upstream declares this
# field -- no schema, no specification type -- so it is held here or nowhere.
_SCHEDULE_WINDOW_FIELDS = frozenset({"start", "end", "params"})


class EngineAssemblyError(ValueError):
    """Any reason a specification could not be turned into a runnable engine.

    One type because the caller's move is the same for all of them: nothing ran,
    and the configuration has to change before anything will.
    """


def build_engine(
    spec: BacktestSpec,
    *,
    config_root: Path,
    data_dir: Path | None = None,
    workspace_path: Path | None = None,
) -> Backtester:
    """Build the engine one specification describes, ready to ``run()``.

    Args:
        spec: the resolved specification. Its ``data`` and ``workspace``
            profiles say where this run's inputs live.
        config_root: the directory the specification was read from. Relative
            locations in those profiles resolve against it, so a config and its
            inputs move together.
        data_dir: overrides the declared candle directory.
        workspace_path: overrides the declared strategy source directory.

    Returns:
        A backtester configured from the specification and nothing else, so that
        publishing its run against the same specification cannot disagree.

    Raises:
        EngineAssemblyError: for every reason the specification could not be
            assembled, including one that declares what this runtime does not
            read.
    """

    if not isinstance(spec, BacktestSpec):
        raise EngineAssemblyError("an engine is built from an exact BacktestSpec")
    if not isinstance(config_root, Path):
        raise EngineAssemblyError("config_root must be a Path")

    data = _profile(spec.data, _DATA_FIELDS, "data")
    workspace = _profile(spec.workspace, _WORKSPACE_FIELDS, "workspace")
    market_type = _market_type(data)
    exchange = _required_text(data, "exchange", "data")

    resolved_data_dir = (
        Path(data_dir)
        if data_dir is not None
        else _located(config_root, data.get("dir", "."), "data dir")
    )
    if workspace.get("source", _EXTERNAL_WORKSPACE) != _EXTERNAL_WORKSPACE:
        raise EngineAssemblyError(
            f"this runtime reads strategies only from an {_EXTERNAL_WORKSPACE} workspace; "
            f"{workspace['source']!r} names a load it does not perform"
        )
    resolved_workspace = (
        Path(workspace_path)
        if workspace_path is not None
        else _located(config_root, workspace.get("path", "."), "workspace path")
    )

    account = spec.account
    if account.fx_conversion is not None:
        raise EngineAssemblyError(
            "this runtime converts nothing between currencies; remove the account's "
            "fx_conversion or settle every instrument in the account's currency"
        )
    margin = account.margin
    if margin.policy is MarginPolicy.CASH:
        raise EngineAssemblyError(
            "this runtime resolves no cash-account liquidation; state cross or isolated margin"
        )

    payloads = [_strategy_payload(strategy.payload) for strategy in spec.strategies]
    strategy_types = _load_strategy_types(
        resolved_workspace, {payload["class_name"] for payload in payloads}
    )
    strategy_runs = [_strategy_run(payload, strategy_types) for payload in payloads]
    _require_permitted_strategies(margin, payloads, strategy_types)

    start, end = _run_window(data, strategy_runs, resolved_data_dir, exchange, market_type)
    # Every instrument takes the calendar of the strategy that trades it. The
    # engine asks per pair, so reading each declaration here is what makes the
    # field the document states the field the loop walks -- resolving one
    # run-wide value instead would silently ignore what a strategy declared.
    #
    # Resolved from the whole declaration rather than from its name, because
    # only the whole declaration can disagree with itself: a document naming
    # `always_open` while describing a custom weekly calendar in Seoul would
    # otherwise run around the clock and attest the calendar it described.
    pair_session_map: dict[str, str] = {}
    for declaration, run in zip(payloads, strategy_runs, strict=True):
        try:
            calendar_id = get_calendar(declaration.get("calendar", spec.calendar)).id.value
        except (ValueError, LookupError) as exc:
            raise EngineAssemblyError(
                f"strategy {run.strategy_id!r} declares a calendar that cannot be resolved: {exc}"
            ) from exc
        for pair in run.pairs:
            pair_session_map[pair] = calendar_id

    cost_model = spec.cost_model
    try:
        return Backtester(
            start,
            end,
            strategy_runs,
            data_dir=resolved_data_dir,
            market_type=market_type,
            exchange=exchange,
            initial_capital=spec.account.initial_cash,
            commission_rate=_rate(cost_model.commission),
            slippage_rate=_rate(cost_model.slippage),
            margin_mode=margin.policy,
            account_margin=margin,
            maintenance_margin_rate=spec.liquidation_policy.maintenance_margin_rate,
            apply_funding_fee=bool(cost_model.funding.enabled),
            pair_session_map=pair_session_map,
            # The document's own instrument registry, rather than metadata the
            # engine would otherwise invent per pair on its first fill.
            instruments=spec.instruments,
            settlement_currency=account.settlement_currency,
            # Netting the marks of one underlying's positions against each other
            # is what the run's mark policy declares, and the only thing this
            # engine varies about marking. Left unpassed, a run declaring netted
            # collateral would mark every position against itself and publish a
            # manifest saying otherwise.
            portfolio_margin=spec.mark_policy.policy is MarkPolicy.UNDERLYING_NETTING,
        )
    except (ValueError, TypeError, LookupError) as exc:
        raise EngineAssemblyError(
            f"the specification does not describe a runnable engine: {exc}"
        ) from exc


def _profile(value: Mapping[str, Any], allowed: frozenset[str], label: str) -> dict[str, Any]:
    declared = dict(value)
    unknown = sorted(set(declared) - allowed)
    if unknown:
        raise EngineAssemblyError(
            f"this runtime does not read {label} field {unknown[0]!r}; "
            f"remove it rather than leave it unread"
        )
    return declared


def _market_type(data: Mapping[str, Any]) -> MarketType:
    declared = _required_text(data, "market_type", "data")
    try:
        return MarketType(declared)
    except ValueError as exc:
        raise EngineAssemblyError(f"data market_type is unknown: {declared}") from exc


def _required_text(profile: Mapping[str, Any], field: str, label: str) -> str:
    value = profile.get(field)
    if type(value) is not str or not value.strip():
        raise EngineAssemblyError(f"{label} {field} must be a non-blank string")
    return value


def _located(config_root: Path, declared: object, label: str) -> Path:
    """Resolve a declared location against the config that named it.

    An absolute location is taken as written: a shared candle store is a real
    deployment and forcing it under the config would only push the same path
    onto a command line. A relative one resolves beside the config, so a
    self-contained example stays self-contained wherever it is copied.
    """

    if type(declared) is not str or not declared.strip():
        raise EngineAssemblyError(f"{label} must be a non-blank string")
    path = Path(declared)
    return path if path.is_absolute() else (config_root / path).resolve()


def _declared_timeframe(declared: Mapping[str, Any]) -> Any:
    """The candle this strategy runs on, in whichever of the two spellings it used.

    ``timeframe`` is the short spelling and the only one a simulation ever
    needed: it holds the whole series, so a history depth is a number it can
    always satisfy. A strategy that will also be deployed states
    ``data_requirements``, because a live run cannot -- it waits for bars, and
    has to be told how many. Both name the same candle, and reading either here
    is what lets one document describe one bot.

    Stating both is refused rather than resolved. They are one fact, and the
    two modes read them in opposite order -- a simulation would run the short
    spelling while the deployment ran the other -- so a document that says both
    is a document whose two modes disagree.
    """

    stated = declared.get("timeframe")
    requirements = declared.get("data_requirements")
    if stated is not None and isinstance(requirements, Mapping):
        primary = requirements.get("primary_timeframe")
        if primary is not None and primary != stated:
            raise EngineAssemblyError(
                f"strategy states timeframe {stated!r} and data_requirements."
                f"primary_timeframe {primary!r}; they name one candle, so state it once"
            )
    if stated is not None:
        return stated
    if isinstance(requirements, Mapping):
        return requirements.get("primary_timeframe")
    return None


def _rate(component: Any) -> float:
    return float(component.rate) if component.enabled else 0.0


def _strategy_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    declared = dict(payload)
    declared.setdefault("timeframe", _declared_timeframe(declared))
    missing = sorted(_REQUIRED_STRATEGY_FIELDS - set(declared))
    if missing:
        raise EngineAssemblyError(f"strategy config requires field: {missing[0]}")
    unread = sorted(set(declared) - _REQUIRED_STRATEGY_FIELDS - _OPTIONAL_STRATEGY_FIELDS)
    if unread:
        raise EngineAssemblyError(
            f"this runtime does not read strategy field {unread[0]!r}; a declared "
            f"field it never applies would change nothing and say otherwise"
        )
    instruments = declared["instrument_ids"]
    if not isinstance(instruments, (list, tuple)) or not instruments:
        raise EngineAssemblyError("strategy instrument_ids must be a non-empty list")
    for field in ("id", "class_name", "timeframe"):
        _required_text(declared, field, "strategy")
    for field in ("strategy_params", "pair_params"):
        value = declared.get(field)
        if value is not None and not isinstance(value, Mapping):
            raise EngineAssemblyError(f"strategy {field} must be an object")
    # The outer field being an object says nothing about what is under each key.
    # An override that is not one reaches the parameter walk as-is and is then
    # refused for whatever that walk happens to make of it -- a string is
    # iterated character by character -- which answers a question nobody asked.
    for instrument_id, override in (declared.get("pair_params") or {}).items():
        if not isinstance(override, Mapping):
            raise EngineAssemblyError(f"strategy pair_params for {instrument_id} must be an object")
    _require_schedule_shape(declared.get("parameter_schedule"))
    weight = declared.get("capital_weight")
    if weight is not None and not _is_positive_number(weight):
        raise EngineAssemblyError("strategy capital_weight must be a number above zero")
    return declared


def _require_schedule_shape(schedule: object) -> None:
    """Refuse a schedule this layer cannot read, rather than stepping over it.

    Skipping a window that is not the expected shape is the worse half of the
    problem: the run assembles, reports nothing wrong, and fails inside the loop
    where the document that caused it is no longer in view. A mapping is the
    sharpest case -- iterating it walks its keys, so every window disappears
    while the configuration still says a schedule is in force.
    """

    if schedule is None:
        return
    if isinstance(schedule, Mapping) or not isinstance(schedule, (list, tuple)):
        raise EngineAssemblyError("strategy parameter_schedule must be a list of windows")
    for index, window in enumerate(schedule):
        label = f"strategy parameter_schedule window {index}"
        if not isinstance(window, Mapping):
            raise EngineAssemblyError(f"{label} must be an object")
        # An unread field is reported before a missing one: a window carrying
        # the canonical schedule document's own vocabulary is missing `params`
        # and naming `parameters`, and only the second says what went wrong.
        unread = sorted(set(window) - _SCHEDULE_WINDOW_FIELDS)
        if unread:
            raise EngineAssemblyError(
                f"{label} states {unread[0]!r}, which this runtime does not read; "
                f"the canonical schedule document spells a window differently"
            )
        missing = sorted(_SCHEDULE_WINDOW_FIELDS - set(window))
        if missing:
            raise EngineAssemblyError(f"{label} requires field: {missing[0]}")
        if not isinstance(window["params"], Mapping):
            raise EngineAssemblyError(f"{label} params must be an object")


def _is_positive_number(value: object) -> bool:
    """Whether a value is a number above zero. Booleans are not numbers here."""

    return not isinstance(value, bool) and isinstance(value, (int, float)) and value > 0


def _require_permitted_strategies(
    margin: MarginSpec,
    payloads: list[dict[str, Any]],
    strategy_types: Mapping[str, type[IStrategy]],
) -> None:
    """Refuse a run whose strategies are configured past what its account permits.

    Answered here because it is a contradiction between two things the
    configuration states, and one that only has to be stated once: left to the
    account it would be declined per candle while the run walked to the end and
    reported a strategy that never traded.

    What this reads is what the configuration declares -- the strategy's own
    default and the parameters put into effect over the run. A strategy that
    reassigns its leverage while running is beyond it, because by then there is
    no configuration to compare against.

    The account's short permission is deliberately not checked: `can_short`
    defaults to permitting them, so a strategy that never mentions it would be
    refused for an intent it does not have. Which runtimes apply that permission
    is stated in the capability manifest.
    """

    for payload in payloads:
        strategy_type = strategy_types[payload["class_name"]]
        identity = payload["id"]
        for instrument_id, parameters in _parameter_sets(payload):
            stated = parameters.get("custom_leverage")
            leverage = (
                stated
                if _is_positive_number(stated)
                else getattr(strategy_type, "custom_leverage", 1)
            )
            if margin.max_leverage is not None and leverage > margin.max_leverage:
                where = f" on {instrument_id}" if instrument_id else ""
                raise EngineAssemblyError(
                    f"strategy {identity}{where} runs at leverage {leverage}, above the "
                    f"{margin.max_leverage} this account permits"
                )


def _parameter_sets(payload: Mapping[str, Any]) -> list[tuple[str | None, Mapping[str, Any]]]:
    """Every parameter set one payload puts into effect over a run.

    Three ways a value reaches a strategy, and a permission has to hold for all
    of them: the payload's own parameters, an instrument's overrides, and each
    window of a schedule, which replaces parameters part-way through a run. A
    schedule window that lifted a value past what the account permits would
    otherwise pass a check that only ever read the opening one.
    """

    base = payload.get("strategy_params") or {}
    sets: list[tuple[str | None, Mapping[str, Any]]] = [(None, base)]
    for instrument_id, overrides in (payload.get("pair_params") or {}).items():
        sets.append((instrument_id, {**base, **overrides}))
    for entry in payload.get("parameter_schedule") or ():
        sets.append((None, {**base, **entry["params"]}))
    return sets


def _plain(value: Any) -> Any:
    """Rebuild a specification value as ordinary mutable Python containers.

    A resolved specification holds its payloads frozen, which is right for a
    document that must not change after it is read. The engine's parameter
    narrowing is not written against that: it asks ``isinstance(value, dict)``
    before deciding that a mapping the strategy keys by integers should have its
    text keys converted, and a read-only proxy is not a ``dict``. Handed one, the
    narrowing silently declines and a strategy declaring integer-keyed weights
    receives text keys, looks up integers, finds nothing, and reports a run where
    its weighting did nothing -- with no error anywhere. Thawing here keeps the
    document immutable and still hands the engine what it expects.
    """

    if isinstance(value, Mapping):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)) and not isinstance(value, (str, bytes)):
        return [_plain(item) for item in value]
    return value


def _declared_parameter_type(default: Any, value: Any) -> str | None:
    """Name the type a parameter must arrive as, or None when the value fits.

    The class default carries the type as well as the value. A default of
    ``None`` carries no type, so it constrains nothing.
    """

    if default is None:
        return None
    if isinstance(default, bool):
        return None if isinstance(value, bool) else "a boolean"
    # bool is an int in Python, so every numeric case excludes it explicitly.
    if isinstance(default, int):
        fits = isinstance(value, int) and not isinstance(value, bool)
        return None if fits else "an integer"
    if isinstance(default, float):
        fits = isinstance(value, (int, float)) and not isinstance(value, bool)
        return None if fits else "a number"
    if isinstance(default, str):
        return None if isinstance(value, str) else "a string"
    if isinstance(default, Mapping):
        return None if isinstance(value, Mapping) else "an object"
    if isinstance(default, (list, tuple)):
        return None if isinstance(value, (list, tuple)) else "an array"
    return None


def _require_declared_parameters(
    strategy_cls: type[IStrategy], params: Mapping[str, Any], label: str
) -> None:
    """Refuse parameters the strategy class does not declare, or declares otherwise.

    A parameter is configurable only where the class declares it, and the
    declaration is also the type it must arrive as. That makes the class the one
    source of a parameter's existence and shape. Without it the assignment still
    succeeds -- a typo attaches an attribute nothing reads, and a value of the
    wrong type reaches a comparison it can never satisfy -- and the run reports
    the class defaults as though they had been configured.

    Values reach a strategy three ways: the payload's own parameters, an
    instrument's overrides, and each window of a schedule. All three are held
    here, because a key is no more configurable for arriving later.
    """

    for key in sorted(params):
        if key.startswith("_"):
            raise EngineAssemblyError(f"{label} cannot set the private attribute {key}")
        if key == "param_schedule":
            # The contract declares it as an ordinary attribute, so it satisfies
            # every check below and lands on the instance like any other value:
            # past the window checks, and over whatever `parameter_schedule` had
            # already put there. A document stating a schedule twice then runs to
            # completion with one of them silently winning on assignment order.
            raise EngineAssemblyError(
                f"{label} sets param_schedule; state a schedule as parameter_schedule, "
                f"which is the field this runtime reads"
            )
        if not hasattr(strategy_cls, key):
            raise EngineAssemblyError(
                f"{label} sets {key}, which {strategy_cls.__name__} does not declare"
            )
        default = getattr(strategy_cls, key)
        if callable(default):
            raise EngineAssemblyError(f"{label} cannot replace the callable {key}")
        expected = _declared_parameter_type(default, params[key])
        if expected is not None:
            raise EngineAssemblyError(f"{label} sets {key} to a value that is not {expected}")


def _require_configurable_parameters(
    payload: Mapping[str, Any], strategy_cls: type[IStrategy]
) -> None:
    """Hold every way a document configures one strategy to its declarations."""

    strategy_id = payload["id"]
    label = f"strategy {strategy_id!r}"
    _require_declared_parameters(strategy_cls, payload.get("strategy_params") or {}, label)

    traded = set(payload["instrument_ids"])
    for instrument_id, overrides in (payload.get("pair_params") or {}).items():
        if instrument_id not in traded:
            raise EngineAssemblyError(f"{label} overrides {instrument_id}, which it does not trade")
        _require_declared_parameters(strategy_cls, overrides, f"{label} overriding {instrument_id}")

    # The shape was settled when the payload was read, so every window here is
    # one this layer can walk; nothing is skipped for failing to match.
    for index, window in enumerate(payload.get("parameter_schedule") or ()):
        window_label = f"{label} in schedule window {index}"
        _require_declared_parameters(strategy_cls, window["params"], window_label)
        _require_schedulable_parameters(strategy_cls, window["params"], window_label)


def _require_schedulable_parameters(
    strategy_cls: type[IStrategy], params: Mapping[str, Any], label: str
) -> None:
    """Hold a schedule to the scheduling contract the strategy class declares.

    ``parameter_contracts`` is the strategy's own statement of which parameters
    a schedule may move, and of what a move costs -- whether it only changes a
    runtime read or invalidates indicator state. A strategy that states
    ``schedulable: False`` and is scheduled anyway is being run outside the
    contract it published, and the run would report the swapped values as
    though the author had allowed them.

    Once a class declares contracts, the declaration is the whole statement:
    a parameter it does not name is not schedulable either, because a class
    that listed what a schedule may move did not leave the rest open. A class
    declaring no contracts constrains nothing here, and the legacy
    ``indicator_param_keys`` list still names the recompute effect for it.
    """

    contracts = strategy_cls.parameter_contracts
    if not contracts:
        return
    for key in sorted(params):
        contract = contracts.get(key)
        if contract is None:
            raise EngineAssemblyError(
                f"{label} schedules {key}, which {strategy_cls.__name__} does not "
                f"declare a scheduling contract for"
            )
        if not contract["schedulable"]:
            raise EngineAssemblyError(
                f"{label} schedules {key}, which {strategy_cls.__name__} declares "
                f"is not schedulable"
            )
        expected = "a boolean" if contract["kind"] == "boolean" else "a number"
        if _contract_kind_of(params[key]) != contract["kind"]:
            raise EngineAssemblyError(
                f"{label} sets {key} to a value that is not {expected}, "
                f"which is the kind {strategy_cls.__name__} declares for it"
            )


def _contract_kind_of(value: Any) -> str | None:
    """Name a value's scheduling kind, or None when it is neither."""

    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    return None


def _strategy_run(
    payload: Mapping[str, Any], strategy_types: Mapping[str, type[IStrategy]]
) -> StrategyRun:
    _require_configurable_parameters(payload, strategy_types[payload["class_name"]])
    parameters = _plain(payload.get("strategy_params") or {})
    schedule = payload.get("parameter_schedule")
    if schedule is not None:
        # The loop reads a schedule off the strategy instance, so it travels
        # with the rest of the injected parameters rather than through a
        # separate channel.
        parameters["param_schedule"] = _plain(schedule)
    return StrategyRun(
        timeframe=payload["timeframe"],
        pairs=list(payload["instrument_ids"]),
        strategy_cls=strategy_types[payload["class_name"]],
        strategy_params=parameters or None,
        pair_params=_plain(payload.get("pair_params") or {}) or None,
        capital_weight=float(payload.get("capital_weight", 1.0)),
        strategy_id=payload["id"],
    )


def _load_strategy_types(workspace_path: Path, class_names: set[str]) -> dict[str, type[IStrategy]]:
    try:
        catalog = StrategyLoader(IStrategy).load(
            WorkspaceStrategySource(workspace_path), attested_sources=True
        )
    except (ValueError, LookupError, TypeError, OSError) as exc:
        raise EngineAssemblyError(f"strategy load failed: {exc}") from exc
    allowed = {DiagnosticStatus.OK, DiagnosticStatus.NO_STRATEGY}
    bad = [item for item in catalog.diagnostics if item.status not in allowed]
    if bad:
        item = bad[0]
        raise EngineAssemblyError(
            f"every strategy source must load cleanly: {item.status.value} "
            f"{item.path}: {item.message}"
        )
    selected: dict[str, type[IStrategy]] = {}
    for class_name in sorted(class_names):
        try:
            selected[class_name] = catalog.select(class_name)
        except (ValueError, LookupError, TypeError) as exc:
            raise EngineAssemblyError(f"strategy load failed: {exc}") from exc
    return selected


def _run_window(
    data: Mapping[str, Any],
    strategy_runs: list[StrategyRun],
    data_dir: Path,
    exchange: str,
    market_type: MarketType,
) -> tuple[datetime, datetime]:
    """Decide the window this run walks.

    A stated window governs. An unstated one is read off the files themselves,
    which is the one answer that is always true of the run: it cannot walk a
    candle nobody stored. Deriving it also keeps a config portable, since the
    same specification over a longer store simply runs longer.
    """

    stated_start = _moment(data.get("start"), "data start")
    stated_end = _moment(data.get("end"), "data end")
    if stated_start is not None and stated_end is not None:
        if stated_start >= stated_end:
            raise EngineAssemblyError("data start must be before data end")
        return stated_start, stated_end

    pairs = sorted({pair for run in strategy_runs for pair in run.pairs})
    timeframes = sorted({run.timeframe for run in strategy_runs})
    starts, ends = [], []
    for timeframe in timeframes:
        located = {
            "data_dir": data_dir,
            "exchange": exchange,
            "market_type": market_type,
        }
        first = get_data_start_date(pairs, timeframe, **located)
        last = get_data_end_date(pairs, timeframe, **located)
        if first is not None:
            starts.append(first)
        if last is not None:
            ends.append(last)
    if not starts or not ends:
        raise EngineAssemblyError(
            "no candle file was found for this run, so its window cannot be read "
            "from the data; state data start and end, or point data dir elsewhere"
        )
    # Both ends narrow across timeframes, but the two helpers do not narrow the
    # same way across pairs, and this cannot make them. `get_data_end_date` is
    # already the earliest end any pair has, for the reason it documents: past
    # it some pair has run out and a run reaching further would trade a
    # shrinking universe. `get_data_start_date` is the opposite -- the earliest
    # start *any* pair has -- so a derived window can still begin before some
    # pair has data. State the window to close that.
    start = stated_start if stated_start is not None else max(starts)
    end = stated_end if stated_end is not None else min(ends)
    if start >= end:
        raise EngineAssemblyError("data start must be before data end")
    return start, end


def _moment(value: object, label: str) -> datetime | None:
    if value is None:
        return None
    if type(value) is not str or not value.endswith("Z"):
        raise EngineAssemblyError(f"{label} must be an ISO-8601 UTC timestamp ending in Z")
    try:
        return datetime.fromisoformat(value[:-1]).replace(tzinfo=UTC)
    except ValueError as exc:
        raise EngineAssemblyError(f"{label} must be a valid ISO-8601 UTC timestamp") from exc


__all__ = ["EngineAssemblyError", "build_engine"]
