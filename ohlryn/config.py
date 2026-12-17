"""JSONC parsing and composition facade for backtest specifications."""

from __future__ import annotations

import hashlib
import json
import math
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from ohlryn.backtest._validation import _require_mapping, _require_sequence
from ohlryn.backtest.schedule_contract import EngineAssemblyError, _require_schedule_shape
from ohlryn.backtest.spec import (
    MAX_INTEGER_DIGITS,
    MAX_NESTING_DEPTH,
    AccountSpec,
    BacktestSpec,
    CalendarKind,
    CostComponentSpec,
    CostModelSpec,
    EventOrderPolicy,
    ExecutionPolicySpec,
    FixedFxRateSpec,
    FundingCostSpec,
    FxConversionSpec,
    FxRateSpec,
    InstrumentSpec,
    LiquidationPolicySpec,
    MarginPolicy,
    MarginSpec,
    MarkPolicy,
    MarkPolicySpec,
    SpecValidationError,
    StrategyConfig,
    TradingCalendarSpec,
    _coerce_instrument,
    _validate_container_nesting,
)
from ohlryn.strategy_data import (
    reject_legacy_data_declarations,
    strategy_data_requirements,
    strategy_historical_exchange,
)

__all__ = [
    "MAX_INTEGER_DIGITS",
    "MAX_NESTING_DEPTH",
    "ResolvedBacktestDocument",
    "AccountSpec",
    "BacktestSpec",
    "CalendarKind",
    "CostComponentSpec",
    "CostModelSpec",
    "EventOrderPolicy",
    "ExecutionPolicySpec",
    "FixedFxRateSpec",
    "FxConversionSpec",
    "FxRateSpec",
    "FundingCostSpec",
    "InstrumentSpec",
    "LiquidationPolicySpec",
    "MarkPolicy",
    "MarkPolicySpec",
    "MarginPolicy",
    "MarginSpec",
    "SpecValidationError",
    "StrategyConfig",
    "TradingCalendarSpec",
    "load_backtest_spec",
    "load_backtest_spec_file",
    "load_backtest_spec_files",
    "parse_jsonc",
    "resolve_backtest_document",
]


@dataclass(frozen=True, slots=True)
class ResolvedBacktestDocument:
    """A document with schedules inlined and each schedule's input receipt."""

    document: dict[str, Any]
    schedule_sources: dict[str, dict[str, str | None]]


def resolve_backtest_document(
    path: Path, *, text: str | None = None, strategy_ids: Sequence[str] | None = None
) -> ResolvedBacktestDocument:
    """Resolve schedule files relative to a backtest document's own path.

    ``text`` lets a caller resolve an in-memory edit of the document at that
    path, as a walk-forward search does for each candidate.
    """

    path = Path(path).resolve()
    if text is None:
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            raise EngineAssemblyError(f"cannot read config {path}: {exc}") from exc
    document = parse_jsonc(text)
    if not isinstance(document, dict):
        raise SpecValidationError("complete config must be an object")
    strategies = document.get("strategies")
    if not isinstance(strategies, list):
        raise SpecValidationError("strategies must be an array")
    original_count = len(strategies)
    if strategy_ids is not None:
        requested = tuple(strategy_ids)
        if not requested or any(
            not isinstance(strategy_id, str) or not strategy_id.strip() for strategy_id in requested
        ):
            raise SpecValidationError("strategy selection requires non-empty ids")
        if len(requested) != len(set(requested)):
            raise SpecValidationError("strategy selection contains a duplicate id")
        available = {
            entry.get("id")
            for entry in strategies
            if isinstance(entry, dict) and isinstance(entry.get("id"), str)
        }
        unknown = sorted(set(requested) - available)
        if unknown:
            raise SpecValidationError(f"unknown strategy id: {unknown[0]}")
        selected = set(requested)
        strategies = [
            entry
            for entry in strategies
            if isinstance(entry, dict)
            and isinstance(entry.get("id"), str)
            and entry["id"] in selected
        ]
        document["strategies"] = strategies
    default_path = path.with_name(f"{path.stem}.schedule.json")
    default_exists = default_path.exists()
    if default_exists and original_count != 1:
        raise EngineAssemblyError("a default parameter_schedule file requires one strategy")
    sources: dict[str, dict[str, str | None]] = {}
    resolved = []
    for entry in strategies:
        if not isinstance(entry, dict):
            resolved.append(entry)
            continue
        strategy = dict(entry)
        declared = strategy.get("parameter_schedule")
        if "parameter_schedule" in strategy and default_exists and not isinstance(declared, dict):
            raise EngineAssemblyError("inline parameter_schedule conflicts with default file")
        source = "inline"
        file_path: Path | None = None
        if isinstance(declared, dict):
            if (
                set(declared) != {"file"}
                or type(declared["file"]) is not str
                or not declared["file"].strip()
            ):
                raise EngineAssemblyError(
                    "parameter_schedule reference must be {'file': <relative path>}"
                )
            reference = Path(declared["file"])
            if reference.is_absolute():
                raise EngineAssemblyError(
                    "parameter_schedule file must be relative to the document"
                )
            file_path = (path.parent / reference).resolve()
            source = "file"
        elif "parameter_schedule" not in strategy and default_exists:
            file_path = default_path
            source = "default_file"
        if file_path is not None:
            try:
                raw = file_path.read_text(encoding="utf-8")
                json.loads(raw)  # A schedule file is JSON, not JSONC.
                declared = parse_jsonc(raw)  # Also reject duplicates and non-finite numbers.
            except (OSError, UnicodeError, json.JSONDecodeError, SpecValidationError) as exc:
                raise EngineAssemblyError(
                    f"cannot read parameter_schedule file {file_path}: {exc}"
                ) from exc
            if not isinstance(declared, list):
                raise EngineAssemblyError("parameter_schedule file must contain a JSON array")
            strategy["parameter_schedule"] = declared
        if "parameter_schedule" in strategy:
            if declared is None:
                raise EngineAssemblyError("parameter_schedule must be an array or file reference")
            _require_schedule_shape(declared)
            if declared:
                content = json.dumps(
                    declared, sort_keys=True, separators=(",", ":"), ensure_ascii=False
                )
                sources[str(strategy.get("id"))] = {
                    "source": source,
                    "path": str(file_path) if file_path is not None else None,
                    "content_hash": hashlib.sha256(content.encode("utf-8")).hexdigest(),
                }
        resolved.append(strategy)
    document["strategies"] = resolved
    workspace = document.get("workspace", {})
    if isinstance(workspace, dict):
        from ohlryn.project import find_project

        project = find_project(path)
        if project is not None:
            document["workspace"] = {
                **workspace,
                "path": workspace.get("path", os.path.relpath(project.strategies, path.parent)),
                "layout": workspace.get("layout", "direct"),
            }
    return ResolvedBacktestDocument(document, sources)


def load_backtest_spec_file(
    path: Path,
    *,
    strategy_ids: Sequence[str] | None = None,
    data_dir: Path | None = None,
    universe_membership: Mapping[str, Sequence[str]] | None = None,
) -> BacktestSpec:
    """Resolve schedules and historical selectors using the effective data root.

    Pass the same ``data_dir`` to execution when overriding the local root.
    An omitted location uses the config's project/Ohlryn local root.
    ``universe_membership`` names each selector-only strategy's members as
    already resolved elsewhere, such as where a candidate was built, and reads
    no local history.
    """

    resolved = resolve_backtest_document(path, strategy_ids=strategy_ids)
    if (
        data_dir is None
        and universe_membership is None
        and _needs_historical_discovery(resolved.document)
    ):
        from ohlryn.application.root import resolve_ohlryn_root

        data_dir = resolve_ohlryn_root("local", anchor=path).data
    return _load_backtest_document(
        resolved.document,
        resolved.schedule_sources,
        data_dir=data_dir,
        universe_membership=universe_membership,
    )


def load_backtest_spec_files(
    paths: Sequence[Path],
    *,
    strategy_ids: Sequence[str] | None = None,
    workspace_path: Path | None = None,
    data_dir: Path | None = None,
) -> BacktestSpec:
    """Compose compatible candle documents in input order, before selection.

    File-local schedules and project defaults resolve before composition.
    Source and cost differences become existing strategy overrides; shared
    account/window/execution/workspace differences are errors.
    """
    if not paths:
        raise SpecValidationError("at least one config is required")
    if len(paths) == 1:
        try:
            return load_backtest_spec_file(paths[0], strategy_ids=strategy_ids, data_dir=data_dir)
        except (SpecValidationError, EngineAssemblyError) as exc:
            raise SpecValidationError(f"config {Path(paths[0]).resolve()}: {exc}") from exc
    merged: dict[str, Any] | None = None
    baseline: dict[str, Any] | None = None
    baseline_cost: CostModelSpec | None = None
    sources: dict[str, dict[str, str | None]] = {}
    ids: dict[str, Path] = {}
    registry: dict[str, Any] = {}
    universe_sources: dict[str, Any] = {}
    universe_membership: dict[str, Any] = {}
    for path in paths:
        path = Path(path).resolve()
        try:
            resolved = resolve_backtest_document(path)
            document = resolved.document
            from ohlryn.application.root import resolve_ohlryn_root

            effective_data = (
                data_dir
                if data_dir is not None or not _needs_historical_discovery(document)
                else resolve_ohlryn_root("local", anchor=path).data
            )
            spec = _load_backtest_document(
                document, resolved.schedule_sources, data_dir=effective_data
            )
            snapshot = json.loads(spec.canonical_json_bytes())
            workspace = dict(snapshot["workspace"])
            workspace.setdefault("source", "external")
            workspace.setdefault("layout", "nested")
            workspace["path"] = str(
                workspace_path.resolve()
                if workspace_path is not None
                else (path.parent / workspace.get("path", ".")).resolve()
            )
            common = {
                name: snapshot[name]
                for name in ("account", "execution_policy", "mark_policy", "liquidation_policy")
            }
            common["workspace"] = workspace
            common["data"] = {
                key: value
                for key, value in snapshot["data"].items()
                if key not in {"exchange", "market_type", "dir"}
            }
            if baseline is None:
                baseline = common
                baseline_cost = cast(CostModelSpec, spec.cost_model)
                merged = {
                    **document,
                    "workspace": {**snapshot["workspace"], "path": workspace["path"]},
                    "strategies": [],
                }
                merged.pop("instruments", None)
            else:
                for field, value in common.items():
                    if value != baseline[field]:
                        raise SpecValidationError(f"{field} conflicts with config {paths[0]}")
            assert merged is not None
            for instrument in snapshot["instruments"]:
                parsed = _coerce_instrument(instrument, "instruments item")
                if parsed.id in registry and parsed != _coerce_instrument(
                    registry[parsed.id], "instruments item"
                ):
                    raise SpecValidationError(
                        f"instruments.{parsed.id} conflicts with earlier config"
                    )
                registry[parsed.id] = instrument
            for entry in document["strategies"]:
                strategy = dict(entry)
                strategy_id = strategy["id"]
                if strategy_id in ids:
                    raise SpecValidationError(
                        f"duplicate strategy id {strategy_id!r}; "
                        f"first declared in {ids[strategy_id]}"
                    )
                ids[strategy_id] = path
                if spec.cost_model != baseline_cost:
                    strategy.setdefault("cost_model", snapshot["cost_model"])
                if document.get("data", {}).get("exchange") != merged.get("data", {}).get(
                    "exchange"
                ):
                    strategy.setdefault("data", {"exchange": document["data"]["exchange"]})
                merged["strategies"].append(strategy)
            sources.update(resolved.schedule_sources)
            universe_sources.update(spec.universe_sources)
            universe_membership.update(spec.universe_membership)
        except (SpecValidationError, EngineAssemblyError, KeyError) as exc:
            raise SpecValidationError(f"config {path}: {exc}") from exc
    assert merged is not None
    if registry:
        merged["instruments"] = list(registry.values())
    # Selection uses the complete ID set, and retains file/entry order.
    if strategy_ids is not None:
        requested = list(strategy_ids)
        if not requested or len(requested) != len(set(requested)):
            raise SpecValidationError("strategy selection requires non-empty, unique ids")
        unknown = set(requested) - ids.keys()
        if unknown:
            raise SpecValidationError(f"unknown strategy id: {sorted(unknown)[0]}")
        merged["strategies"] = [s for s in merged["strategies"] if s["id"] in requested]
        sources = {key: value for key, value in sources.items() if key in requested}
        universe_sources = {
            key: value for key, value in universe_sources.items() if key in requested
        }
        universe_membership = {
            key: value for key, value in universe_membership.items() if key in requested
        }
        retained: set[str] = set()
        for strategy in merged["strategies"]:
            if "instruments" in strategy:
                retained.update(
                    _coerce_instrument(item, "instruments item").id
                    for item in strategy["instruments"]
                )
            else:
                retained.update(universe_membership.get(strategy["id"], ()))
        merged["instruments"] = [item for key, item in registry.items() if key in retained]
    try:
        return _load_backtest_document(
            merged,
            sources,
            universe_sources=universe_sources,
            universe_membership=universe_membership,
        )
    except SpecValidationError as exc:
        raise SpecValidationError(f"configs {', '.join(map(str, paths))}: {exc}") from exc


_PROFILE_FIELDS = frozenset(
    {
        "account",
        "cost_model",
        "execution_policy",
        "mark_policy",
        "liquidation_policy",
        "data",
        "workspace",
    }
)
#: What a run cannot be resolved without. ``execution_policy`` is not among
#: them: it has one legal event order, so demanding it made an author type a
#: word they could not choose. Stated or not, the resolved spec records it.
_REQUIRED_PROFILE_FIELDS = frozenset(
    {
        "account",
        "cost_model",
        "mark_policy",
        "liquidation_policy",
    }
)
_OPAQUE_PROFILE_FIELDS = _PROFILE_FIELDS - _REQUIRED_PROFILE_FIELDS
# ``data`` is authored with only the source identity and an optional window.
# Its location belongs to the Ohlryn root, and the asset class is a deterministic
# property of the exchange, so neither is repeated in every strategy document.
_STRATEGY_LIVE_FIELDS = frozenset(
    {
        "instrument_universe",
        "safety_limits",
        "verified_run",
        "stop_loss",
        "take_profit",
        "entry_target",
        "entry_lead_seconds",
        "execution_policy",
    }
)
_OLD_FLAT_STRATEGY_LIVE_FIELDS = _STRATEGY_LIVE_FIELDS | frozenset({"data_requirements"})
#: What one bot document may state beside the fields a backtest reads. A live
#: process needs a venue to reach and a runtime to live in, and neither means
#: anything to a simulation -- but both belong in the same document, because a
#: strategy stated twice is a strategy that can be stated differently.
_LIVE_ONLY_FIELDS = frozenset({"venue", "runtime"})
#: An explicit run-level registry freezes the historical cohort for selector
#: strategies. Without it, selector-only strategies discover local candles;
#: fixed strategies continue to declare their instruments where they trade.
_TOP_LEVEL_INSTRUMENT_FIELDS = frozenset({"instruments"})
#: Earlier documents carried ``schema_version: 1``. It never changed and says
#: nothing a reader acts on, so it is accepted and ignored, and no longer
#: written. The bot and deploy documents read the same rule from here.
_IGNORED_ROOT_FIELDS = frozenset({"schema_version"})
#: ``calendar`` is recognised here and refused in :func:`_agreed_calendar`, so a
#: document written against the older contract is told where the field moved
#: instead of being handed an anonymous unknown-field refusal.
_COMPLETE_FIELDS = frozenset(
    {
        *_IGNORED_ROOT_FIELDS,
        "strategies",
        "calendar",
        *_PROFILE_FIELDS,
        *_LIVE_ONLY_FIELDS,
        *_TOP_LEVEL_INSTRUMENT_FIELDS,
    }
)


def parse_jsonc(text: str) -> object:
    """Parse JSONC text while preserving JSON's quoted-key requirement."""

    text = _require_text(text, "JSONC text")
    try:
        parsed = json.loads(
            _strip_trailing_commas(_strip_jsonc_comments(text)),
            parse_constant=_reject_non_finite_json_number,
            parse_float=_parse_finite_json_float,
            parse_int=_parse_bounded_json_integer,
            object_pairs_hook=_build_unique_json_object,
        )
    except json.JSONDecodeError as exc:
        raise SpecValidationError(f"invalid JSONC: {exc.msg}") from exc
    except RecursionError as exc:
        raise SpecValidationError(
            f"invalid JSONC: nesting exceeds maximum depth {MAX_NESTING_DEPTH}"
        ) from exc
    _validate_container_nesting(parsed)
    return parsed


def load_backtest_spec(
    text: str,
    *,
    data_dir: Path | None = None,
    universe_membership: Mapping[str, Sequence[str]] | None = None,
) -> BacktestSpec:
    """Resolve one JSONC document; selector discovery uses data_dir or the local root.

    ``universe_membership`` replaces discovery, as in ``load_backtest_spec_file``.
    """

    config = _require_object(parse_jsonc(text), "complete config")
    return _load_backtest_document(
        config, {}, data_dir=data_dir, universe_membership=universe_membership
    )


#: The one member a selector-only strategy is checked against when a document
#: is validated without its history. It names no real market.
_VALIDATION_BASE = "OHLRYNVALIDATION"


def validate_backtest_document(text: str) -> None:
    """Check that the backtest half accepts a document, reading no local data.

    A selector-only strategy's members are resolved from local evidence where
    a backtest runs; a host that only starts the live half (a server reading
    its release) has neither that evidence nor a use for it. Each selector is
    therefore checked against one placeholder member of its own quote, so
    every other field is still validated as the backtest would read it.
    """

    config = _require_object(parse_jsonc(text), "complete config")
    if not _needs_historical_discovery(config):
        _load_backtest_document(config, {})
        return
    from ohlryn.backtest.universe import selector_quote

    membership: dict[str, list[str]] = {}
    strategies = config.get("strategies")
    for strategy in strategies if isinstance(strategies, list) else []:
        if not isinstance(strategy, Mapping) or "instruments" in strategy:
            continue
        live = strategy.get("live")
        if not isinstance(live, Mapping) or "instrument_universe" not in live:
            continue
        quote = selector_quote(live["instrument_universe"])
        membership[_require_text(strategy.get("id"), "strategies item id")] = [
            f"{_VALIDATION_BASE}/{quote}:{quote}"
        ]
    _load_backtest_document(config, {}, universe_membership=membership)


def _needs_historical_discovery(config: Mapping[str, Any]) -> bool:
    return "instruments" not in config and any(
        isinstance(strategy, Mapping)
        and "instruments" not in strategy
        and isinstance(strategy.get("live"), Mapping)
        and "instrument_universe" in strategy["live"]
        for strategy in config.get("strategies", [])
    )


def _load_backtest_document(
    config: dict[str, Any],
    schedule_sources: dict[str, dict[str, str | None]],
    *,
    data_dir: Path | None = None,
    universe_sources: dict[str, Any] | None = None,
    universe_membership: Mapping[str, Sequence[str]] | None = None,
) -> BacktestSpec:
    _validate_top_level_fields(config, _COMPLETE_FIELDS)
    if "strategies" not in config:
        raise SpecValidationError("complete config requires strategies")
    strategies = config["strategies"]
    if not isinstance(strategies, list):
        raise SpecValidationError("strategies must be an array")

    declared = config.get("instruments")
    if _needs_historical_discovery(config) and universe_membership is not None:
        # Resolved elsewhere (a built candidate); the members are the registry.
        declared = sorted(
            {member for members in universe_membership.values() for member in members}
        )
    elif _needs_historical_discovery(config) and universe_sources is None:
        from ohlryn.backtest.universe import discover_universes

        if data_dir is None:
            from ohlryn.application.root import resolve_ohlryn_root

            data_dir = resolve_ohlryn_root("local").data
        discovered, universe_sources = discover_universes(config, data_dir)
        declared = discovered or None
    resolved_strategies, instruments = _resolve_strategy_instruments(strategies, declared)
    payload = _profile_payload(config)
    payload["instruments"] = instruments
    payload["calendar"] = _agreed_calendar(resolved_strategies, config)
    strategy_configs = tuple(
        _load_strategy_payload(strategy, "strategies item") for strategy in resolved_strategies
    )
    _require_agreed_signal_sources(cast(Mapping[str, Any], payload["data"]), strategy_configs)
    memberships = dict(universe_membership or {})
    from ohlryn.backtest.universe import resolve_historical_universe

    for strategy in strategy_configs:
        declaration = strategy.payload
        if "instrument_universe" not in declaration:
            continue
        strategy_id = _require_text(declaration.get("id"), "strategies item id")
        if strategy_id in memberships:
            continue
        receipt = (universe_sources or {}).get(declaration["id"])
        candidates = tuple(
            item for item in instruments if receipt is None or item.id in receipt["files"]
        )
        memberships[declaration["id"]] = resolve_historical_universe(
            declaration["instrument_universe"],
            candidates,
        )
    return BacktestSpec(
        strategies=strategy_configs,
        universe_membership=memberships,
        schedule_sources=schedule_sources,
        universe_sources=universe_sources or {},
        **cast(Any, payload),
    )


def _agreed_calendar(strategies: Sequence[Any], config: Mapping[str, Any]) -> str:
    """Which sessions this run trades in, taken from the strategies that trade.

    Stated once, on the strategy, because that is where the choice is made -- a
    document that also carried a run-wide calendar would be two places to write
    one thing, and the two would eventually differ.

    A calendar says when this strategy acts, not when the market has candles.
    Those are different questions, and one strategy working a market's regular
    hours while another works what is left of the same instrument's day is a
    statement about the two strategies rather than a disagreement about the
    market. Each reads only the candles its own calendar keeps.
    """

    if "calendar" in config:
        raise SpecValidationError(
            "calendar is stated by each strategy, not by the run; a run-wide calendar and a "
            "strategy's own would be two places to write one thing"
        )
    declared: set[str] = set()
    for index, entry in enumerate(strategies):
        if not isinstance(entry, Mapping):
            continue
        calendar = entry.get("calendar", "always_open")
        if not isinstance(calendar, str) or not calendar.strip():
            raise SpecValidationError(f"strategies[{index}] calendar must be a non-empty string")
        declared.add(calendar)
    # Strategies on different instruments may state different sessions. The run
    # walks one timeline -- the union of the instants that actually have data --
    # and an instrument without a candle at one of them is skipped for that step,
    # so holding a second timeline was never what this needed. Two strategies
    # sharing an instrument still may not disagree; that is refused above.
    #
    # What is returned is the fallback for a strategy that states no calendar of
    # its own, and that default is already always-open, so a mixed run answers
    # the same thing an unstated strategy would get on its own.
    return declared.pop() if len(declared) == 1 else "always_open"


def _strip_jsonc_comments(text: str) -> str:
    output: list[str] = []
    index = 0
    in_string = False
    escaped = False

    while index < len(text):
        char = text[index]
        next_char = text[index + 1] if index + 1 < len(text) else ""

        if in_string:
            output.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            index += 1
            continue

        if char == '"':
            in_string = True
            output.append(char)
            index += 1
            continue

        if char == "/" and next_char == "/":
            index += 2
            while index < len(text) and text[index] not in "\r\n":
                index += 1
            continue

        if char == "/" and next_char == "*":
            output.append(" ")
            index += 2
            while index + 1 < len(text) and not (text[index] == "*" and text[index + 1] == "/"):
                index += 1
            if index + 1 >= len(text):
                raise SpecValidationError("unterminated block comment")
            index += 2
            continue

        output.append(char)
        index += 1

    return "".join(output)


def _strip_trailing_commas(text: str) -> str:
    output: list[str] = []
    index = 0
    in_string = False
    escaped = False

    while index < len(text):
        char = text[index]

        if in_string:
            output.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            index += 1
            continue

        if char == '"':
            in_string = True
            output.append(char)
            index += 1
            continue

        if char == ",":
            lookahead = index + 1
            while lookahead < len(text) and text[lookahead].isspace():
                lookahead += 1
            if lookahead < len(text) and text[lookahead] in "]}":
                index += 1
                continue

        output.append(char)
        index += 1

    return "".join(output)


def _reject_non_finite_json_number(value: str) -> None:
    raise SpecValidationError(f"invalid JSONC: non-finite number {value} is not allowed")


def _parse_bounded_json_integer(value: str) -> int:
    digits = value[1:] if value.startswith("-") else value
    if len(digits) > MAX_INTEGER_DIGITS:
        raise SpecValidationError(
            f"invalid JSONC: integers are limited to {MAX_INTEGER_DIGITS} decimal digits"
        )
    return int(value)


def _parse_finite_json_float(value: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed):
        raise SpecValidationError("invalid JSONC: floating-point number must be finite")
    return parsed


def _build_unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise SpecValidationError(f"invalid JSONC: duplicate object key: {key}")
        result[key] = value
    return result


def _validate_top_level_fields(config: Mapping[str, object], allowed: frozenset[str]) -> None:
    unknown = sorted(set(config) - allowed)
    if unknown:
        raise SpecValidationError(f"unknown top-level field: {unknown[0]}")


def _profile_payload(config: Mapping[str, object]) -> dict[str, object]:
    for name in sorted(_REQUIRED_PROFILE_FIELDS):
        if name not in config:
            raise SpecValidationError(f"profile requires {name}")
    payload = {name: config[name] for name in _REQUIRED_PROFILE_FIELDS}
    payload["execution_policy"] = _require_mapping(
        config.get("execution_policy", {}), "execution_policy"
    )
    payload["data"] = _data_payload(config.get("data", {}))
    payload["workspace"] = _require_mapping(config.get("workspace", {}), "workspace")
    return payload


def _data_payload(value: object) -> dict[str, object]:
    declared = dict(_require_mapping(value, "data"))
    forbidden = sorted(set(declared) & {"dir", "market_type"})
    if forbidden:
        raise SpecValidationError(f"unknown data field: {forbidden[0]}")
    if "sources" in declared:
        from ohlryn.data.equity_store import parse_data_sources

        try:
            parse_data_sources(declared["sources"], label="data sources")
        except ValueError as exc:
            raise SpecValidationError(str(exc)) from exc
    exchange = declared.get("exchange")
    if exchange is None:
        return declared
    if type(exchange) is not str or not exchange.strip():
        raise SpecValidationError("data exchange must be a non-empty string")
    exchange = exchange.strip()
    return {
        "dir": "data",
        "market_type": "stock" if exchange == "us" else "crypto",
        **declared,
        "exchange": exchange,
    }


def _require_agreed_signal_sources(data: Mapping[str, Any], strategies: Sequence[Any]) -> None:
    """Refuse a symbol ``data.sources`` and a signal input would read from two sources.

    A signal input is read from its own ``source``, while the run downloads and
    reads the symbols it trades or declares dividends of, and those
    ``data.sources`` names, from ``data.sources``. Where one symbol is both,
    the two declarations have to name the same source, or the download fills
    one layer and the decision reads another.
    """

    if "sources" not in data:
        return
    from ohlryn.data.equity_store import BARS, DIVIDENDS, SPLITS, parse_data_sources
    from ohlryn.signal_inputs import SignalCandles, parse_signal_inputs

    sources = parse_data_sources(data["sources"], label="data sources")
    for strategy in strategies:
        payload = strategy.payload
        market = (payload.get("data") or {}).get("exchange", data.get("exchange"))
        read = {*payload.get("instrument_ids", ()), *payload.get("dividends", ()), *sources.symbols}
        label = f"strategy {payload.get('id')!r}"
        for declared in parse_signal_inputs(payload.get("signal_inputs", []), label=label):
            if not isinstance(declared, SignalCandles) or declared.exchange != market:
                continue
            for symbol in sorted(set(declared.symbols) & read):
                for kind in (BARS, SPLITS, DIVIDENDS):
                    main = sources.main(symbol, kind, declared.timeframe)
                    if main is not None and main != declared.source:
                        raise SpecValidationError(
                            f"{label} reads {symbol} as a signal input from {declared.source}, "
                            f"and data.sources reads its {kind} from {main}; name one source "
                            "for both"
                        )


def _resolve_strategy_instruments(
    strategies: Sequence[Any],
    declared_instruments: object,
) -> tuple[list[Any], list[InstrumentSpec]]:
    """Fold the document's own ``instruments`` and each strategy's into one registry.

    An instrument traded by a fixed strategy is declared where it is traded, not
    in a run-wide section that strategy references by id. Two strategies may
    declare the same id -- that is sharing, not duplication -- but only when
    every declaration resolves to the same metadata; a mismatch is a document
    contradicting itself, refused before either declaration is trusted.

    The document-level ``instruments`` seeds the same registry for the opposite
    reason: a strategy declaring ``instrument_universe`` states no instrument of
    its own, so a document whose strategies are all dynamic would otherwise
    build an empty registry to resolve those selectors against. It is seeded
    first and checked against the same conflict rule, so a fixed strategy and
    the document cannot declare the same id differently either.

    ``instrument_ids`` is no longer an authoring key: it was a reference into the
    registry this function replaces, so a document that still writes it is
    refused with the field to move rather than left to fail confusingly once the
    registry it pointed at no longer exists.
    """

    registry: dict[str, InstrumentSpec] = {}
    if declared_instruments is not None:
        declared_seen: set[str] = set()
        for item in _require_sequence(declared_instruments, "instruments"):
            instrument = _coerce_instrument(item, "instruments item")
            if instrument.id in declared_seen:
                raise SpecValidationError(f"duplicate instrument id: {instrument.id}")
            declared_seen.add(instrument.id)
            registry[instrument.id] = instrument
    resolved: list[Any] = []
    for index, strategy in enumerate(strategies):
        if not isinstance(strategy, Mapping):
            resolved.append(strategy)
            continue
        if "instrument_ids" in strategy:
            raise SpecValidationError(
                f"strategies[{index}] instrument_ids is no longer supported; declare this "
                "strategy's instruments directly under its own instruments field"
            )
        if "instruments" not in strategy:
            resolved.append(strategy)
            continue
        declared = _require_sequence(strategy["instruments"], f"strategies[{index}] instruments")
        ids: list[str] = []
        seen: set[str] = set()
        for item in declared:
            instrument = _coerce_instrument(item, f"strategies[{index}] instruments item")
            if instrument.id in seen:
                raise SpecValidationError(f"duplicate instrument id: {instrument.id}")
            seen.add(instrument.id)
            existing = registry.get(instrument.id)
            if existing is not None and existing != instrument:
                raise SpecValidationError(
                    f"strategies[{index}] instrument {instrument.id!r} conflicts with "
                    "an earlier strategy's declaration of the same id"
                )
            registry[instrument.id] = instrument
            ids.append(instrument.id)
        strategy = dict(strategy)
        del strategy["instruments"]
        strategy["instrument_ids"] = ids
        resolved.append(strategy)
    return resolved, list(registry.values())


def _load_strategy_payload(value: object, label: str) -> StrategyConfig:
    payload = dict(_require_mapping(value, label))
    try:
        exchange = strategy_historical_exchange(payload, label=label)
        if exchange is not None:
            payload["data"] = {"exchange": exchange}
        reject_legacy_data_declarations(payload, label=label)
        # The spec layer also carries opaque payloads for alternate backends.
        # Runnable canonical strategies state timeframe; assembly requires it.
        if "timeframe" in payload:
            strategy_data_requirements(payload, label=label)
    except ValueError as exc:
        raise SpecValidationError(str(exc)) from exc
    old_flat = sorted(set(payload) & _OLD_FLAT_STRATEGY_LIVE_FIELDS)
    if old_flat:
        raise SpecValidationError(f"unknown {label} field: {old_flat[0]}")
    live = payload.pop("live", None)
    if live is not None:
        live = _require_mapping(live, f"{label} live")
        if "required_history_bars" in live:
            raise SpecValidationError(
                f"{label} live required_history_bars is now a strategy setting: "
                "state required_history_bars beside timeframe"
            )
        unknown = sorted(set(live) - _STRATEGY_LIVE_FIELDS)
        if unknown:
            raise SpecValidationError(f"unknown {label} live field: {unknown[0]}")
        if "instrument_ids" not in payload and "instrument_universe" in live:
            payload["instrument_universe"] = live["instrument_universe"]
        # Where a protection is enforced decides when it can fire: a venue
        # holds a resting order around the clock, while a locally watched one
        # acts only inside the strategy's calendar. A simulation reads it for
        # that reason alone.
        for field in ("stop_loss", "take_profit"):
            if field in live:
                payload[field] = live[field]
        # Read for its value alone: a simulation places no entry on a venue,
        # but a document the live run would refuse must not be verified.
        placement = live.get("entry_target")
        if placement is not None and placement not in ("venue", "local"):
            raise SpecValidationError(
                f"{label} live entry_target must be 'venue' or 'local', not {placement!r}"
            )
    return StrategyConfig(payload)


def _require_object(value: object, label: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise SpecValidationError(f"{label} must be an object")
    return value


def _require_text(value: object, label: str) -> str:
    if not isinstance(value, str):
        raise SpecValidationError(f"{label} must be a string")
    return value
