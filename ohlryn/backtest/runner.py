"""Narrow causal bar-event backtest composition for the public toy tracer."""

from __future__ import annotations

import asyncio
import hashlib
import importlib.machinery
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pandas as pd
from pandas.api.types import is_bool

from ohlryn.backtest._validation import (
    SpecValidationError,
    _require_stable_key,
    require_utc_datetime,
)
from ohlryn.backtest.artifacts import (
    ArtifactDataset,
    LocalRunArtifactStore,
    RunArtifact,
    RunManifest,
    _freeze_root_mapping,
)
from ohlryn.backtest.execution import (
    ExecutionStage,
    resolve_execution_stage_order,
    resolve_grid_entry_fill_price,
    resolve_stop_loss_fill_price,
    resolve_take_profit_fill_price,
)
from ohlryn.backtest.ledger import AccountLedger, ExitReason
from ohlryn.backtest.local_data import (
    load_local_candle_frame,
    load_local_tabular_candle_frame,
    parse_timeframe,
)
from ohlryn.backtest.risk import InstrumentCandle, RiskPosition, evaluate_liquidation
from ohlryn.backtest.spec import BacktestSpec, MarginPolicy
from ohlryn.data import (
    STRATEGY_CANDLE_COLUMNS,
    CandleFrame,
    InMemoryCandleReader,
    empty_strategy_frame,
    filter_candles_by_calendar,
)
from ohlryn.models.trade import (
    Order,
    OrderType,
    PositionEffect,
    PositionSide,
    TakeProfitRequest,
    Trade,
)
from ohlryn.strategy import (
    DiagnosticStatus,
    IStrategy,
    StrategyDataView,
    StrategyLoader,
    WorkspaceStrategySource,
)
from ohlryn.strategy.capabilities import (
    ManifestValidationError,
    UnavailableCapabilityError,
    UnknownCapabilityError,
    capabilities_for_strategy,
    capabilities_for_strategy_type,
    preflight_strategy,
)

if TYPE_CHECKING:
    from ohlryn.calendar import TradingCalendar

_TOY_MAX_ABS_NUMBER = Decimal("1e50")
_TOY_MIN_POSITIVE_NUMBER = Decimal("1e-50")
_CANONICAL_CANDLE_FIELDS = STRATEGY_CANDLE_COLUMNS
_JSON_DATA_FORMAT = "ohlryn-candle-frame-json-v1"
# Declared candle storage format -> tabular reader key.
_TABULAR_DATA_FORMATS: Mapping[str, str] = {
    "ohlryn-candle-frame-feather-v1": "feather",
    "ohlryn-candle-frame-parquet-v1": "parquet",
}
_DATA_FORMATS = (_JSON_DATA_FORMAT, *_TABULAR_DATA_FORMATS)
_TOY_ALLOWED_STRATEGY_CAPABILITIES = frozenset(
    {
        "strategy.contract",
        "strategy.callback.signals",
        "strategy.callback.lifecycle",
    }
)


class BacktestRunError(ValueError):
    """An actionable input or unsupported-scope failure from the toy runner."""


@dataclass(frozen=True, slots=True)
class BacktestRunInputs:
    """Every filesystem, identity, time, build, and seed input for one run."""

    config_path: Path
    workspace_path: Path
    strategy_class_name: str
    data_path: Path
    output_root: Path
    run_id: str
    created_at: datetime
    build_version: str
    seed: int

    def __post_init__(self) -> None:
        for name in ("config_path", "workspace_path", "data_path", "output_root"):
            value = getattr(self, name)
            if not isinstance(value, Path) or not value.is_absolute():
                raise BacktestRunError(f"{name} must be an explicit absolute Path")
        for name in ("strategy_class_name", "run_id", "build_version"):
            value = getattr(self, name)
            if type(value) is not str or not value.strip():
                raise BacktestRunError(f"{name} must be an explicit non-empty string")
        try:
            created_at = require_utc_datetime(self.created_at, "created_at")
        except SpecValidationError as exc:
            raise BacktestRunError(str(exc)) from exc
        object.__setattr__(self, "created_at", created_at)
        if type(self.seed) is not int or not 0 <= self.seed < 2**64:
            raise BacktestRunError("seed must be an explicit unsigned 64-bit integer")


@dataclass(slots=True)
class _GridLevel:
    """One declared grid ladder price that fills at most once."""

    price: float
    filled: bool = False


@dataclass(frozen=True, slots=True)
class BacktestRunResult:
    """Published artifact plus the exact loader-selected strategy class.

    ``report`` is the tracer's in-memory run summary. It is a convenience for
    callers of this one run, never an artifact member, so it lives here rather
    than on the artifact it is derived from. It is still held to the same strict
    JSON and detachment rules the artifact applied, because callers print and
    serialize it.
    """

    artifact: RunArtifact
    artifact_path: Path
    strategy_type: type[IStrategy]
    report: Mapping[str, Any]

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "report",
            _freeze_root_mapping(self.report, "run report"),
        )


def run_backtest(inputs: BacktestRunInputs) -> BacktestRunResult:
    """Run the explicitly configured narrow tracer and atomically publish its artifact."""

    if type(inputs) is not BacktestRunInputs:
        raise BacktestRunError("run_backtest requires exact BacktestRunInputs")
    spec = _load_spec(inputs.config_path)
    payload, calendar = _validate_supported_scope(spec, inputs.strategy_class_name)
    try:
        frame, timeframe_text = _load_candle_frame(spec, payload["timeframe"], inputs.data_path)
    except SpecValidationError as exc:
        raise BacktestRunError(f"invalid local candle data: {exc}") from exc
    # Validate the loaded document before narrowing it, so the toy numeric
    # bounds still cover every supplied row and their row numbers still point
    # into the file the caller wrote.
    _validate_frame_numbers(frame)
    if frame.instrument_id != spec.instruments[0].id:
        raise BacktestRunError("local candle instrument_id must match the configured instrument")
    if timeframe_text != payload["timeframe"]:
        raise BacktestRunError(
            "local candle timeframe must match the configured strategy timeframe"
        )
    frame = _filter_frame_to_calendar(frame, calendar)
    strategy_fingerprint = _attest_workspace_strategy_sources(inputs.workspace_path)
    strategy_type = _load_strategy_type(inputs)
    try:
        manifest = _build_manifest(spec, frame, inputs, strategy_fingerprint)
    except SpecValidationError as exc:
        raise BacktestRunError(f"invalid explicit run provenance: {exc}") from exc
    try:
        artifact, report = asyncio.run(
            _execute(
                spec=spec,
                payload=payload,
                frame=frame,
                strategy_type=strategy_type,
                manifest=manifest,
            )
        )
    except BacktestRunError:
        raise
    except Exception as exc:
        raise BacktestRunError(f"strategy callback failed: {type(exc).__name__}: {exc}") from exc
    try:
        artifact_path = LocalRunArtifactStore(inputs.output_root).write(artifact)
    except (OSError, SpecValidationError, RuntimeError) as exc:
        raise BacktestRunError(f"could not publish run artifact: {exc}") from exc
    return BacktestRunResult(artifact, artifact_path, strategy_type, report)


def _load_spec(path: Path) -> BacktestSpec:
    from ohlryn.config import load_backtest_spec

    try:
        config_text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise BacktestRunError(f"cannot read explicit config_path {path}: {exc}") from exc
    try:
        return load_backtest_spec(config_text)
    except SpecValidationError as exc:
        raise BacktestRunError(f"invalid backtest config: {exc}") from exc


def _validate_supported_scope(
    spec: BacktestSpec, strategy_class_name: str
) -> tuple[dict[str, Any], TradingCalendar]:
    # Keep the runtime import below the public backtest package initialization so
    # ohlryn.calendar remains independently importable while reusing BacktestSpec.
    from ohlryn.calendar import get_calendar

    if len(spec.strategies) != 1:
        raise BacktestRunError("toy causal bar-event tracer supports exactly one strategy")
    if len(spec.instruments) != 1:
        raise BacktestRunError("toy causal bar-event tracer supports exactly one instrument")
    if spec.account.margin.policy is MarginPolicy.CASH and spec.account.margin.leverage != 1:
        raise BacktestRunError("toy cash margin leverage must be exactly 1")
    if spec.account.fx_conversion is not None:
        raise BacktestRunError(
            "external FX conversion application is unsupported by the toy tracer"
        )
    try:
        calendar = get_calendar(spec.calendar)
    except ValueError as exc:
        raise BacktestRunError(str(exc)) from exc
    if spec.cost_model.funding.enabled and spec.account.margin.policy is MarginPolicy.CASH:
        raise BacktestRunError(
            "funding application requires isolated or cross margin in the "
            "toy causal bar-event tracer"
        )
    _validate_operational_numbers(spec)
    payload = dict(spec.strategies[0].payload)
    required_fields = {
        "id",
        "class_name",
        "instrument_ids",
        "timeframe",
        "direction",
        "stake_amount",
    }
    adjustment_fields = {
        "adjustment_trigger_rate",
        "max_position_adjustments",
        "adjustment_stake_amount",
    }
    grid_fields = {"grid_step_rate", "grid_levels", "grid_stake_amount"}
    optional_fields = (
        {"stop_loss_rate", "take_profit_rate", "take_profit_percent"}
        | adjustment_fields
        | grid_fields
    )
    unknown = sorted(set(payload) - required_fields - optional_fields)
    if unknown:
        raise BacktestRunError(f"unsupported strategy field for toy tracer: {unknown[0]}")
    missing = sorted(required_fields - set(payload))
    if missing:
        raise BacktestRunError(f"toy strategy config requires field: {missing[0]}")
    if "stop_loss_rate" in payload:
        rate = payload["stop_loss_rate"]
        _require_toy_number(rate, "toy strategy stop_loss_rate", positive=True)
        if not rate < 1:
            raise BacktestRunError("toy strategy stop_loss_rate must be below 1")
    if "take_profit_rate" in payload:
        _require_toy_number(
            payload["take_profit_rate"], "toy strategy take_profit_rate", positive=True
        )
    # The declarative ladder lives in the config payload; the strategy
    # metadata attributes of the same names must keep their neutral values
    # (checked in _validate_toy_strategy) because the callback capability
    # group stays unsupported. Note the add quantity is derived from the
    # triggering candle's open, so quantity_step alignment of the declared
    # stake is checked per fill, not up front.
    declared_adjustment = adjustment_fields & set(payload)
    if declared_adjustment:
        absent = sorted(adjustment_fields - declared_adjustment)
        if absent:
            raise BacktestRunError(
                f"declarative position adjustment also requires field: {absent[0]}"
            )
        rate = payload["adjustment_trigger_rate"]
        _require_toy_number(rate, "toy strategy adjustment_trigger_rate", positive=True)
        if not rate < 1:
            raise BacktestRunError("toy strategy adjustment_trigger_rate must be below 1")
        maximum = payload["max_position_adjustments"]
        if type(maximum) is not int or maximum < 1:
            raise BacktestRunError(
                "toy strategy max_position_adjustments must be a positive integer"
            )
        _require_toy_number(
            payload["adjustment_stake_amount"],
            "toy strategy adjustment_stake_amount",
            positive=True,
        )
    declared_grid = grid_fields & set(payload)
    if declared_grid:
        absent = sorted(grid_fields - declared_grid)
        if absent:
            raise BacktestRunError(f"declarative grid also requires field: {absent[0]}")
        rate = payload["grid_step_rate"]
        _require_toy_number(rate, "toy strategy grid_step_rate", positive=True)
        if not rate < 1:
            raise BacktestRunError("toy strategy grid_step_rate must be below 1")
        levels = payload["grid_levels"]
        if type(levels) is not int or levels < 1:
            raise BacktestRunError("toy strategy grid_levels must be a positive integer")
        if not rate * levels < 1:
            raise BacktestRunError(
                "toy strategy grid_step_rate times grid_levels must stay below 1 "
                "so every ladder price stays positive"
            )
        _require_toy_number(
            payload["grid_stake_amount"], "toy strategy grid_stake_amount", positive=True
        )
    if "take_profit_percent" in payload:
        if "take_profit_rate" not in payload:
            raise BacktestRunError(
                "toy strategy take_profit_percent requires take_profit_rate"
            )
        percent = payload["take_profit_percent"]
        _require_toy_number(percent, "toy strategy take_profit_percent", positive=True)
        if not percent < 1:
            raise BacktestRunError("toy strategy take_profit_percent must be below 1")
    try:
        _require_stable_key(payload["id"], "strategy payload id")
    except SpecValidationError as exc:
        raise BacktestRunError(f"invalid toy strategy id: {exc}") from exc
    if payload["class_name"] != strategy_class_name:
        raise BacktestRunError("explicit strategy class must match config class_name")
    if tuple(payload["instrument_ids"]) != (spec.instruments[0].id,):
        raise BacktestRunError("toy strategy must reference exactly the configured instrument")
    if payload["direction"] not in ("long_only", "short_only"):
        raise BacktestRunError(
            "toy causal bar-event tracer supports only long_only or short_only direction"
        )
    if payload["direction"] == "short_only":
        if spec.account.margin.policy is MarginPolicy.CASH:
            raise BacktestRunError("short_only direction requires isolated or cross margin")
        if not spec.account.margin.naked_short_enabled:
            raise BacktestRunError("short_only direction requires naked_short_enabled margin")
        # A short's target mirrors below the entry, so the rate must keep
        # the target price positive; a long target has no such bound.
        if "take_profit_rate" in payload and not payload["take_profit_rate"] < 1:
            raise BacktestRunError(
                "toy strategy take_profit_rate must be below 1 for short_only"
            )
    if type(payload["timeframe"]) is not str or not payload["timeframe"]:
        raise BacktestRunError("toy strategy timeframe must be a non-empty string")
    try:
        parse_timeframe(payload["timeframe"])
    except SpecValidationError as exc:
        raise BacktestRunError(f"toy strategy timeframe is invalid: {exc}") from exc
    stake = payload["stake_amount"]
    _require_toy_number(stake, "toy strategy stake_amount", positive=True)
    if stake > spec.account.initial_cash:
        raise BacktestRunError("toy strategy stake_amount must not exceed account initial_cash")
    declared_data = dict(spec.data)
    if set(declared_data) != {"format"} or declared_data["format"] not in _DATA_FORMATS:
        formats = ", ".join(_DATA_FORMATS)
        raise BacktestRunError(f"toy tracer data must declare one format of: {formats}")
    if dict(spec.workspace) != {"source": "external"}:
        raise BacktestRunError("toy tracer workspace must declare source external")
    if dict(spec.report) != {"format": "run-artifact-v1"}:
        raise BacktestRunError("toy tracer report must declare format run-artifact-v1")
    return payload, calendar


def _load_candle_frame(
    spec: BacktestSpec, timeframe_text: str, data_path: Path
) -> tuple[CandleFrame, str]:
    """Load the declared storage format into the source-neutral candle frame.

    The v1 JSON document declares its own instrument and timeframe. A tabular
    file carries rows only, so the configured instrument and strategy timeframe
    are its declaration and the caller's cross-check of the two passes by
    construction.
    """

    declared = spec.data["format"]
    if declared == _JSON_DATA_FORMAT:
        return load_local_candle_frame(data_path)
    frame = load_local_tabular_candle_frame(
        data_path,
        storage_format=_TABULAR_DATA_FORMATS[declared],
        instrument_id=spec.instruments[0].id,
        timeframe=parse_timeframe(timeframe_text),
    )
    return frame, timeframe_text


def _filter_frame_to_calendar(frame: CandleFrame, calendar: TradingCalendar) -> CandleFrame:
    """Narrow the loaded candles to the configured calendar.

    A candle survives when its half-open interval overlaps an order-eligible
    instant, which is the rule the vector-backtester historical path applies to
    the same profiles. Filtering here keeps session judgement out of the
    execution loop, so an excluded candle has no equity mark, no fill, and no
    liquidation evaluation. A per-instrument calendar would make the same call
    per frame.
    """

    from ohlryn.calendar import CalendarId

    # The filter itself already admits every candle under always_open; skipping
    # it leaves the identical frame object rather than rebuilding an equal one.
    if calendar.id is CalendarId.ALWAYS_OPEN:
        return frame
    try:
        filtered = filter_candles_by_calendar(frame, calendar)
    except ValueError as exc:
        raise BacktestRunError(f"calendar candle filtering failed: {exc}") from exc
    if filtered is None:
        raise BacktestRunError(
            f"no candle overlaps the {calendar.id.value} calendar; "
            "the local candle data is entirely outside the configured session"
        )
    return filtered


def _validate_operational_numbers(spec: BacktestSpec) -> None:
    _require_toy_number(spec.account.initial_cash, "account initial_cash")
    _require_toy_number(spec.account.margin.leverage, "account margin leverage", positive=True)
    instrument = spec.instruments[0]
    for field_name in ("multiplier", "tick_size", "quantity_step"):
        _require_toy_number(
            getattr(instrument, field_name),
            f"instrument {field_name}",
            positive=True,
        )
    for field_name in ("commission", "slippage", "funding"):
        rate = getattr(spec.cost_model, field_name).rate
        _require_toy_number(rate, f"cost_model {field_name} rate")
        if abs(rate) > 1:
            raise BacktestRunError(f"cost_model {field_name} rate absolute value must not exceed 1")
    _require_toy_number(
        spec.liquidation_policy.maintenance_margin_rate,
        "liquidation maintenance_margin_rate",
    )


def _require_toy_number(value: object, label: str, *, positive: bool = False) -> Decimal:
    if type(value) not in {int, float}:
        raise BacktestRunError(f"{label} must be a finite number")
    try:
        decimal_value = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise BacktestRunError(f"{label} must be a finite number") from exc
    if not decimal_value.is_finite():
        raise BacktestRunError(f"{label} must be a finite number")
    if abs(decimal_value) > _TOY_MAX_ABS_NUMBER:
        raise BacktestRunError(f"{label} absolute value must not exceed 1e50")
    if positive and decimal_value < _TOY_MIN_POSITIVE_NUMBER:
        raise BacktestRunError(f"{label} must be at least 1e-50")
    return decimal_value


def _validate_frame_numbers(frame: CandleFrame) -> None:
    for index, candle in enumerate(frame.candles):
        for field_name in ("open", "high", "low", "close"):
            _require_toy_number(
                getattr(candle, field_name),
                f"local candle row {index} {field_name}",
                positive=True,
            )
        _require_toy_number(candle.volume, f"local candle row {index} volume")


def _load_strategy_type(inputs: BacktestRunInputs) -> type[IStrategy]:
    try:
        catalog = StrategyLoader(IStrategy).load(
            WorkspaceStrategySource(inputs.workspace_path),
            attested_sources=True,
        )
    except (ValueError, LookupError, TypeError) as exc:
        raise BacktestRunError(f"external strategy load failed: {exc}") from exc
    allowed_statuses = {DiagnosticStatus.OK, DiagnosticStatus.NO_STRATEGY}
    bad = [item for item in catalog.diagnostics if item.status not in allowed_statuses]
    if bad:
        item = bad[0]
        raise BacktestRunError(
            f"external strategy preflight requires all files to load cleanly: "
            f"{item.status.value} {item.path}: {item.message}"
        )
    try:
        strategy_type = catalog.select(inputs.strategy_class_name)
    except (ValueError, LookupError, TypeError) as exc:
        raise BacktestRunError(f"external strategy load failed: {exc}") from exc
    _validate_toy_strategy(strategy_type)
    return strategy_type


def _attest_workspace_strategy_sources(workspace_path: Path) -> str:
    if workspace_path.is_symlink():
        raise BacktestRunError(
            "workspace_path must be a canonical non-symlink directory for the toy tracer: "
            f"{workspace_path}"
        )
    try:
        canonical_workspace = workspace_path.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise BacktestRunError(
            f"cannot resolve explicit workspace_path {workspace_path}: {exc}"
        ) from exc
    if not canonical_workspace.is_dir():
        raise BacktestRunError(
            "workspace_path must be a canonical non-symlink directory for the toy tracer: "
            f"{workspace_path}"
        )
    strategy_root = workspace_path / "strategies"
    if strategy_root.is_symlink():
        raise BacktestRunError(
            "workspace strategies must be a canonical non-symlink directory for the toy tracer: "
            f"{strategy_root}"
        )
    try:
        canonical_strategy_root = strategy_root.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise BacktestRunError(
            f"cannot resolve strict attested strategy source {strategy_root}: {exc}"
        ) from exc
    if canonical_strategy_root.parent != canonical_workspace:
        raise BacktestRunError(
            "workspace strategies must be a canonical non-symlink directory for the toy tracer: "
            f"{strategy_root}"
        )
    sources: list[tuple[str, bytes]] = []

    def visit(directory: Path) -> bool:
        try:
            entries = sorted(directory.iterdir(), key=lambda candidate: candidate.name)
        except OSError as exc:
            raise BacktestRunError(
                f"cannot traverse strategy provenance source {directory}: {exc}"
            ) from exc
        contains_python = False
        for entry in entries:
            try:
                mode = entry.lstat().st_mode
            except OSError as exc:
                raise BacktestRunError(
                    f"cannot inspect strict attested strategy source {entry}: {exc}"
                ) from exc
            if stat.S_ISLNK(mode):
                raise BacktestRunError(
                    f"symlinked strategy source is unsupported by the toy tracer: {entry}"
                )
            if stat.S_ISDIR(mode):
                if entry.name == "__pycache__":
                    continue
                child_contains_python = visit(entry)
                contains_python = contains_python or child_contains_python
                if child_contains_python and not (entry / "__init__.py").is_file():
                    raise BacktestRunError(
                        f"namespace package is unsupported by the toy tracer: {entry}; "
                        "add a regular __init__.py package marker"
                    )
                continue
            if entry.suffix == ".py":
                if not stat.S_ISREG(mode):
                    raise BacktestRunError(
                        f"unsupported non-regular Python strategy source {entry}"
                    )
                try:
                    logical_path = entry.relative_to(canonical_strategy_root).as_posix()
                    logical_path.encode("utf-8")
                    source_bytes = entry.read_bytes()
                except (OSError, UnicodeError) as exc:
                    raise BacktestRunError(
                        f"cannot read strategy provenance source {entry}: {exc}"
                    ) from exc
                sources.append((logical_path, source_bytes))
                contains_python = True
                continue
            if _is_non_source_import_candidate(entry.name):
                raise BacktestRunError(
                    f"unsupported local strategy import candidate {entry}; "
                    "the toy tracer accepts only ordinary Python source"
                )
        return contains_python

    visit(canonical_strategy_root)
    digest = hashlib.sha256()
    digest.update(b"ohlryn-toy-workspace-python-v1\0")
    for logical_path, source_bytes in sorted(sources):
        path_bytes = logical_path.encode("utf-8")
        digest.update(len(path_bytes).to_bytes(8, "big"))
        digest.update(path_bytes)
        digest.update(len(source_bytes).to_bytes(8, "big"))
        digest.update(source_bytes)
    return digest.hexdigest()


def _is_non_source_import_candidate(filename: str) -> bool:
    for suffix in (
        *importlib.machinery.BYTECODE_SUFFIXES,
        *importlib.machinery.EXTENSION_SUFFIXES,
    ):
        if filename.endswith(suffix):
            module_name = filename[: -len(suffix)]
            return module_name == "__init__" or module_name.isidentifier()
    return False


def _validate_toy_strategy(strategy: type[IStrategy] | IStrategy) -> None:
    try:
        required = (
            capabilities_for_strategy_type(strategy)
            if isinstance(strategy, type)
            else capabilities_for_strategy(strategy)
        )
    except (ManifestValidationError, UnavailableCapabilityError, UnknownCapabilityError) as exc:
        raise BacktestRunError(f"strategy capability preflight failed: {exc}") from exc
    unsupported = sorted(required - _TOY_ALLOWED_STRATEGY_CAPABILITIES)
    if unsupported:
        raise BacktestRunError(f"strategy requires unsupported toy capability: {unsupported[0]}")
    try:
        preflight_strategy(strategy)
    except (ManifestValidationError, UnavailableCapabilityError, UnknownCapabilityError) as exc:
        raise BacktestRunError(f"strategy capability preflight failed: {exc}") from exc
    exact_neutral = {
        "can_short": (bool, False),
        "custom_leverage": (int, 1),
        "position_adjustment_enable": (bool, False),
        "max_position_adjustments": (type(None), None),
        "exit_profit_only": (bool, False),
        "max_open_trades": (type(None), None),
        "warmup_bars": (int, 0),
    }
    for name, (expected_type, expected_value) in exact_neutral.items():
        value = getattr(strategy, name)
        if type(value) is not expected_type or value != expected_value:
            raise BacktestRunError(
                f"toy tracer strategy metadata {name} must retain its neutral value"
            )
    empty_containers = {
        "param_schedule": list,
        "parameter_contracts": Mapping,
        "indicator_param_keys": list,
        "charts": dict,
    }
    for name, expected_type in empty_containers.items():
        value = getattr(strategy, name)
        if not isinstance(value, expected_type) or value:
            raise BacktestRunError(
                f"toy tracer strategy metadata {name} must retain its neutral empty value"
            )


class _Executor:
    def __init__(self, ledger: AccountLedger) -> None:
        self._ledger = ledger
        self.position: Trade | None = None

    def get_capital(self, strategy_id: str | None = None) -> float:
        return float(self._ledger.cash)

    def has_position(self, pair: str) -> bool:
        return self.position is not None and self.position.pair == pair


class _DataProvider:
    """Point-in-time toy view: empty at start, then advanced only by ``set_prefix``.

    The toy lifecycle calls ``bot_start`` before any prefix, does not call a
    ``bot_loop_start`` extension, leaves one prefix stable across the three
    signal callbacks, and lets ``bot_end`` observe only the last exposed prefix.
    """

    def __init__(self, frame: CandleFrame) -> None:
        # One view over the whole run: the prefix is advanced by moving the
        # clock, which is what bounds every point-in-time read, so no candle
        # is re-objectified or revalidated per step. The initial cutoff sits
        # one interval short of the first close, leaving the view empty until
        # the first prefix.
        self._cutoff = frame.candles[0].open_time
        self._view = StrategyDataView(
            InMemoryCandleReader([frame]),
            clock=lambda: self._cutoff,
        )
        self._active_key: tuple[str, str] | None = None

    def set_prefix(self, frame: CandleFrame, end: int, timeframe: str) -> pd.DataFrame:
        # ``frame`` is the frame this provider was built over; only the clock
        # moves, so the reader still answers from the constructor's candles.
        self._cutoff = frame.candles[end - 1].open_time + frame.timeframe
        self._active_key = (frame.instrument_id, timeframe)
        raw = self._view.load_ohlcv_data(frame.instrument_id, timeframe)
        self._view.publish_analyzed(frame.instrument_id, timeframe, raw)
        return raw

    def set_analyzed(self, value: pd.DataFrame) -> None:
        if self._active_key is None:
            raise BacktestRunError("analyzed data cannot be published before a candle prefix")
        self._view.publish_analyzed(*self._active_key, value)

    def load_ohlcv_data(self, pair: str, timeframe: str) -> pd.DataFrame:
        return self._view.load_ohlcv_data(pair, timeframe)

    def load_oi_data(self, pair: str, timeframe: str) -> pd.DataFrame:
        raise BacktestRunError("open-interest data is unsupported by the toy tracer")

    def load_taker_volume_data(self, pair: str, timeframe: str) -> pd.DataFrame:
        raise BacktestRunError("taker-volume data is unsupported by the toy tracer")

    def get_analyzed_dataframe(
        self, pair: str, timeframe: str, current_time: datetime | None = None
    ) -> pd.DataFrame:
        return self._view.get_analyzed_dataframe(pair, timeframe, current_time)

    def get_latest_bar(self, pair: str, timeframe: str, current_time: datetime) -> Any:
        return self._view.get_latest_bar(pair, timeframe, current_time)


def _empty_callback_frame() -> pd.DataFrame:
    return empty_strategy_frame()


class _Repository:
    def __init__(self) -> None:
        self.values: dict[str, Any] = {}
        self.trades: list[Trade] = []

    async def get_kv(self, key: str) -> Any | None:
        return self.values.get(key)

    async def set_kv(self, key: str, value: Any) -> None:
        self.values[key] = value

    async def delete_kv(self, key: str) -> None:
        self.values.pop(key, None)

    async def save_trade(self, trade: Trade) -> None:
        if trade not in self.trades:
            self.trades.append(trade)

    async def get_trades(
        self,
        pair: str | None = None,
        is_open: bool | None = None,
        strategy_id: str | None = None,
    ) -> list[Trade]:
        return [
            trade
            for trade in self.trades
            if (pair is None or trade.pair == pair)
            and (is_open is None or trade.is_open is is_open)
            and (strategy_id is None or trade.strategy_id == strategy_id)
        ]


async def _execute(
    *,
    spec: BacktestSpec,
    payload: dict[str, Any],
    frame: CandleFrame,
    strategy_type: type[IStrategy],
    manifest: RunManifest,
) -> tuple[RunArtifact, Mapping[str, Any]]:
    """Execute bot_start, three signal callbacks per prefix, then bot_end cleanup."""
    instrument = spec.instruments[0]
    try:
        ledger = AccountLedger(spec.account, spec.instruments, spec.cost_model)
    except SpecValidationError as exc:
        raise BacktestRunError(f"unsupported account ledger scope: {exc}") from exc
    executor = _Executor(ledger)
    provider = _DataProvider(frame)
    repository = _Repository()
    strategy = strategy_type(payload["timeframe"], executor, provider, repository)
    _validate_toy_strategy(strategy)
    strategy.strategy_id = payload["id"]
    equity: list[dict[str, Any]] = []
    trade_record: dict[str, Any] | None = None
    pending: tuple[str, datetime] | None = None
    position: Trade | None = None
    adjustments_done = 0
    grid_ladder: list[_GridLevel] | None = None
    account_stopped = False
    primary_error: BaseException | None = None
    try:
        await strategy.bot_start()
        for index, candle in enumerate(frame.candles, start=1):
            stages: list[ExecutionStage] = [ExecutionStage.LIQUIDATION]
            if position is not None and spec.cost_model.funding.enabled:
                stages.append(ExecutionStage.FUNDING)
            exposure_possible = position is not None or (
                pending is not None and pending[0] == "entry"
            )
            if exposure_possible and "stop_loss_rate" in payload:
                stages.append(ExecutionStage.STOP_LOSS)
            # The declarative add trigger measures drawdown from the average
            # entry, so it can never fire on the entry candle itself; only a
            # position carried into the candle requests the stage. A queued
            # signal exit fills at this same candle's open, so adding at that
            # open would buy zero-duration exposure for pure commission (or
            # abort the run on insufficient cash); the declared ladder never
            # adds into its own exit.
            if (
                position is not None
                and "adjustment_trigger_rate" in payload
                and adjustments_done < payload["max_position_adjustments"]
                and not (pending is not None and pending[0] == "exit")
            ):
                stages.append(ExecutionStage.POSITION_ADJUSTMENT)
            # Grid levels fill only while exposure exists; the ladder is
            # anchored at the entry fill, so a pending entry also requests
            # the stage for same-candle fills below the entry open.
            if (
                "grid_step_rate" in payload
                and (position is not None or (pending is not None and pending[0] == "entry"))
                and (grid_ladder is None or any(not level.filled for level in grid_ladder))
            ):
                stages.append(ExecutionStage.GRID)
            if pending is not None:
                action, signal_time = pending
                stages.append(ExecutionStage.ENTRY if action == "entry" else ExecutionStage.EXIT)
            if exposure_possible and "take_profit_rate" in payload:
                stages.append(ExecutionStage.TAKE_PROFIT)
            for stage in resolve_execution_stage_order(stages, spec.execution_policy):
                if stage is ExecutionStage.FUNDING:
                    if position is not None and trade_record is not None:
                        try:
                            ledger.apply_funding(
                                position_id=trade_record["trade_id"],
                                reference_price=candle.open,
                                timestamp=candle.open_time,
                            )
                        except SpecValidationError as exc:
                            raise BacktestRunError(f"funding application failed: {exc}") from exc
                    continue
                if stage is ExecutionStage.LIQUIDATION:
                    closed, account_stopped = _apply_liquidation(
                        spec, instrument, candle, ledger, position, trade_record
                    )
                    if closed:
                        executor.position = None
                        position = None
                    if account_stopped:
                        pending = None
                        break
                    continue
                if stage in (ExecutionStage.STOP_LOSS, ExecutionStage.TAKE_PROFIT):
                    if position is not None and _apply_risk_exit(
                        stage, instrument, candle, ledger, position, trade_record, payload
                    ):
                        executor.position = None
                        position = None
                    continue
                if stage is ExecutionStage.POSITION_ADJUSTMENT:
                    if position is None:
                        # A risk stage already closed the position this candle.
                        continue
                    if trade_record is None:
                        raise BacktestRunError("position adjustment has no open trade record")
                    # Averaging adds against the position: a long adds on a
                    # drawdown below average, a short on a rally above it.
                    trigger = position.current_average_price * (
                        1 - position.side.value * payload["adjustment_trigger_rate"]
                    )
                    adverse = (
                        candle.open <= trigger
                        if position.side is PositionSide.LONG
                        else candle.open >= trigger
                    )
                    if not adverse:
                        continue
                    _fill_position_increase(
                        payload["adjustment_stake_amount"],
                        candle.open,
                        instrument,
                        candle,
                        ledger,
                        position,
                        trade_record,
                        label="position adjustment",
                    )
                    adjustments_done += 1
                    # Added exposure re-applies the same candle's liquidation
                    # decision; the stop stage already ran against the same
                    # unchanged stop price, so it cannot newly trigger.
                    closed, account_stopped = _apply_liquidation(
                        spec, instrument, candle, ledger, position, trade_record
                    )
                    if closed:
                        executor.position = None
                        position = None
                    if account_stopped:
                        pending = None
                        break
                    continue
                if stage is ExecutionStage.GRID:
                    if position is None or grid_ladder is None:
                        # The exit or a risk stage already flattened the
                        # position, or the pending entry never filled.
                        continue
                    if trade_record is None:
                        raise BacktestRunError("grid fill has no open trade record")
                    for level in grid_ladder:
                        if position is None:
                            break
                        if level.filled:
                            continue
                        try:
                            fill_price = resolve_grid_entry_fill_price(
                                side=position.side,
                                level_price=level.price,
                                open_price=candle.open,
                                low_price=candle.low,
                                high_price=candle.high,
                            )
                        except SpecValidationError as exc:
                            raise BacktestRunError(
                                f"grid fill trigger resolution failed: {exc}"
                            ) from exc
                        if fill_price is None:
                            continue
                        _fill_position_increase(
                            payload["grid_stake_amount"],
                            fill_price,
                            instrument,
                            candle,
                            ledger,
                            position,
                            trade_record,
                            label="grid entry",
                            quantize=True,
                        )
                        level.filled = True
                        closed, account_stopped = _apply_liquidation(
                            spec, instrument, candle, ledger, position, trade_record
                        )
                        if closed:
                            executor.position = None
                            position = None
                        if account_stopped:
                            break
                    if account_stopped:
                        pending = None
                        break
                    continue
                if pending is None:
                    raise BacktestRunError("resolved fill stage has no pending signal")
                pending = None
                if stage is ExecutionStage.ENTRY:
                    position, trade_record = _enter_position(
                        payload,
                        instrument,
                        candle,
                        signal_time,
                        ledger,
                        trade_id=f"{manifest.run_id}:trade:00000001",
                        leverage=(
                            1
                            if spec.account.margin.policy is MarginPolicy.CASH
                            else spec.account.margin.leverage
                        ),
                    )
                    executor.position = position
                    await repository.save_trade(position)
                    if "grid_step_rate" in payload:
                        grid_ladder = [
                            _GridLevel(
                                candle.open
                                * (1 - position.side.value * k * payload["grid_step_rate"])
                            )
                            for k in range(1, payload["grid_levels"] + 1)
                        ]
                    # candle_event_order_v1: new exposure re-applies the same
                    # candle's liquidation -> stop_loss before later stages.
                    closed, account_stopped = _apply_liquidation(
                        spec, instrument, candle, ledger, position, trade_record
                    )
                    if closed or _apply_risk_exit(
                        ExecutionStage.STOP_LOSS,
                        instrument,
                        candle,
                        ledger,
                        position,
                        trade_record,
                        payload,
                    ):
                        executor.position = None
                        position = None
                    if account_stopped:
                        pending = None
                        break
                else:
                    if position is None:
                        # A risk exit already closed the position on this
                        # candle; the queued signal exit has nothing to fill.
                        continue
                    if trade_record is None:
                        raise BacktestRunError("exit fill has no open position")
                    _exit_position(
                        instrument,
                        candle.open,
                        fill_time=candle.open_time,
                        signal_time=signal_time,
                        ledger=ledger,
                        position=position,
                        record=trade_record,
                        exit_reason=ExitReason.SIGNAL,
                    )
                    executor.position = None
                    position = None
            if account_stopped:
                terminal = ledger.record_equity(timestamp=candle.open_time, marks={})
                equity.append(
                    {
                        "timestamp": _timestamp(terminal.timestamp),
                        "equity": terminal.equity,
                    }
                )
                break
            canonical_prefix = provider.set_prefix(frame, index, payload["timeframe"])
            callback_prefix = canonical_prefix.copy(deep=True)
            analyzed = await strategy.calculate_indicators(frame.instrument_id, callback_prefix)
            analyzed = _validate_callback_frame(analyzed, canonical_prefix, "calculate_indicators")
            provider.set_analyzed(analyzed)
            analyzed = await strategy.calculate_entry_trend(frame.instrument_id, analyzed)
            analyzed = _validate_callback_frame(analyzed, canonical_prefix, "calculate_entry_trend")
            provider.set_analyzed(analyzed)
            analyzed = await strategy.calculate_exit_trend(frame.instrument_id, analyzed)
            analyzed = _validate_callback_frame(analyzed, canonical_prefix, "calculate_exit_trend")
            provider.set_analyzed(analyzed)
            latest = analyzed.iloc[-1]
            if payload["direction"] == "long_only":
                enter = _signal(latest, "enter_long")
                exit_ = _signal(latest, "exit_long")
            else:
                enter = _signal(latest, "enter_short")
                exit_ = _signal(latest, "exit_short")
            if position is None and enter:
                if trade_record is not None:
                    raise BacktestRunError("a second entry cycle is unsupported by the toy tracer")
                pending = ("entry", candle.open_time)
            elif position is not None and exit_:
                pending = ("exit", candle.open_time)
            try:
                equity_event = ledger.record_equity(
                    timestamp=candle.open_time,
                    marks={instrument.id: candle.close} if position is not None else {},
                )
            except SpecValidationError as exc:
                raise BacktestRunError(f"equity observation failed: {exc}") from exc
            equity.append(
                {
                    "timestamp": _timestamp(equity_event.timestamp),
                    "equity": equity_event.equity,
                }
            )
        if pending is not None:
            raise BacktestRunError(
                f"{pending[0]} signal on the final candle has no next-open fill and is unsupported"
            )
        if position is not None or trade_record is None:
            raise BacktestRunError(
                "toy tracer requires one completed market entry then market exit"
            )
    except BaseException as exc:
        primary_error = exc
        raise
    finally:
        try:
            await strategy.bot_end()
        except BaseException:
            if primary_error is None:
                raise
    return _artifact(
        manifest,
        trade_record,
        equity,
        ledger.cash,
        ledger.snapshot().costs.funding_total,
        account_stopped,
    )


def _enter_position(
    payload,
    instrument,
    candle,
    signal_time,
    ledger: AccountLedger,
    *,
    trade_id,
    leverage,
):
    side = PositionSide.LONG if payload["direction"] == "long_only" else PositionSide.SHORT
    quantity = _quantity_for_stake(
        payload["stake_amount"],
        candle.open,
        instrument.multiplier,
        instrument.quantity_step,
        leverage,
    )
    # Declared risk rates anchor on the entry reference open, mirrored by
    # side: a short's stop sits above the entry and its target below.
    stop_loss = (
        candle.open * (1 - side.value * payload["stop_loss_rate"])
        if "stop_loss_rate" in payload
        else None
    )
    take_profit = (
        candle.open * (1 + side.value * payload["take_profit_rate"])
        if "take_profit_rate" in payload
        else None
    )
    try:
        fill = ledger.open_position(
            position_id=trade_id,
            instrument_id=instrument.id,
            side=side,
            quantity=quantity,
            reference_price=candle.open,
            timestamp=candle.open_time,
            signal_time=signal_time,
            stop_loss=stop_loss,
            take_profit=take_profit,
            leverage=leverage,
        )
    except SpecValidationError as exc:
        raise BacktestRunError(f"entry rejected: {exc}") from exc
    trade = Trade(
        pair=instrument.id,
        entry_date=candle.open_time,
        entry_price=fill.execution_price,
        side=side,
        stake_amount=payload["stake_amount"],
        amount=quantity,
        leverage=leverage,
        strategy_id=payload["id"],
        stop_loss=stop_loss,
        take_profit_request=(
            TakeProfitRequest(price=take_profit) if take_profit is not None else None
        ),
    )
    # Mirror the entry fill so later add fills keep the callback-visible
    # entry count and per-fill costs consistent; the close stays summarized
    # on the trade fields.
    order_id = f"{trade_id}:open"
    trade.add_order(
        Order(
            order_id=order_id,
            client_order_id=order_id,
            timestamp=fill.timestamp,
            order_type=OrderType.MARKET,
            position_effect=PositionEffect.OPEN,
            symbol=instrument.id,
            side=side,
            price=fill.reference_price,
            avg_price=fill.execution_price,
            amount=quantity,
            stake_amount=payload["stake_amount"],
            fees=fill.commission,
            slippage=fill.slippage,
        )
    )
    return trade, {
        "trade_id": trade_id,
        "strategy_id": payload["id"],
        "instrument_id": instrument.id,
        "side": "long" if side is PositionSide.LONG else "short",
        "quantity": quantity,
        "entry_signal_time": _timestamp(fill.signal_time),
        "entry_time": _timestamp(fill.timestamp),
        "entry_reference_price": fill.reference_price,
        "entry_execution_price": fill.execution_price,
        "entry_commission": fill.commission,
        "entry_slippage": fill.slippage,
    }


def _reduce_position(
    percent,
    reference_price,
    instrument,
    candle,
    ledger: AccountLedger,
    position,
    record,
):
    """Fill one declared partial exit and mirror it on the trade."""

    # The reducible quantity depends on which adds actually filled, so a
    # declared percent cannot be pre-aligned by the user; quantize down to
    # the instrument quantity_step like an exchange order size and fail
    # fast only when nothing reducible remains.
    try:
        step = Decimal(str(instrument.quantity_step))
        quantity = float(
            (Decimal(str(position.current_amount)) * Decimal(str(percent))) // step * step
        )
    except (InvalidOperation, ZeroDivisionError) as exc:
        raise BacktestRunError("partial take profit quantity calculation failed") from exc
    if quantity <= 0:
        raise BacktestRunError(
            "partial take profit quantity floors to zero at instrument quantity_step"
        )
    try:
        fill = ledger.reduce_position(
            position_id=record["trade_id"],
            quantity=quantity,
            reference_price=reference_price,
            timestamp=candle.open_time,
            signal_time=candle.open_time,
        )
    except SpecValidationError as exc:
        raise BacktestRunError(f"partial take profit rejected: {exc}") from exc
    order_id = (
        f"{record['trade_id']}:reduce:"
        f"{len(position.get_filled_orders(PositionEffect.REDUCE)) + 1}"
    )
    position.add_order(
        Order(
            order_id=order_id,
            client_order_id=order_id,
            timestamp=fill.timestamp,
            order_type=OrderType.MARKET,
            position_effect=PositionEffect.REDUCE,
            symbol=instrument.id,
            side=(
                PositionSide.SHORT
                if position.side is PositionSide.LONG
                else PositionSide.LONG
            ),
            price=fill.reference_price,
            avg_price=fill.execution_price,
            amount=quantity,
            stake_amount=fill.execution_notional / position.leverage,
            fees=fill.commission,
            slippage=fill.slippage,
            tag="take_profit",
        )
    )


def _quantity_for_stake(stake_amount, price, multiplier, quantity_step, leverage, label="entry"):
    try:
        quantity = (Decimal(str(stake_amount)) * Decimal(str(leverage))) / (
            Decimal(str(price)) * Decimal(str(multiplier))
        )
    except (InvalidOperation, ZeroDivisionError) as exc:
        raise BacktestRunError(f"{label} quantity calculation failed") from exc
    _require_step_aligned(quantity, quantity_step, label)
    return float(quantity)


def _require_step_aligned(quantity, quantity_step, label):
    try:
        step_units = Decimal(str(quantity)) / Decimal(str(quantity_step))
    except (InvalidOperation, ZeroDivisionError) as exc:
        raise BacktestRunError(f"{label} quantity calculation failed") from exc
    if step_units != step_units.to_integral_value():
        raise BacktestRunError(
            f"{label} quantity must align with instrument quantity_step"
        )


def _fill_position_increase(
    stake_amount,
    reference_price,
    instrument,
    candle,
    ledger: AccountLedger,
    position,
    record,
    *,
    label,
    quantize=False,
):
    """Fill one exposure-increasing add at the given price and mirror it.

    With ``quantize`` the declared stake is a budget cap and the quantity
    floors to the instrument quantity_step — used where the fill price is
    path-dependent (a gap-improved grid level) and cannot be pre-aligned.
    """

    if quantize:
        try:
            step = Decimal(str(instrument.quantity_step))
            raw = (Decimal(str(stake_amount)) * Decimal(str(position.leverage))) / (
                Decimal(str(reference_price)) * Decimal(str(instrument.multiplier))
            )
            quantity = float(raw // step * step)
        except (InvalidOperation, ZeroDivisionError) as exc:
            raise BacktestRunError(f"{label} quantity calculation failed") from exc
        if quantity <= 0:
            raise BacktestRunError(
                f"{label} quantity floors to zero at instrument quantity_step"
            )
    else:
        quantity = _quantity_for_stake(
            stake_amount,
            reference_price,
            instrument.multiplier,
            instrument.quantity_step,
            position.leverage,
            label=label,
        )
    try:
        fill = ledger.increase_position(
            position_id=record["trade_id"],
            quantity=quantity,
            reference_price=reference_price,
            timestamp=candle.open_time,
            signal_time=candle.open_time,
        )
    except SpecValidationError as exc:
        raise BacktestRunError(f"{label} rejected: {exc}") from exc
    order_id = (
        f"{record['trade_id']}:add:"
        f"{len(position.get_filled_orders(PositionEffect.ADD)) + 1}"
    )
    position.add_order(
        Order(
            order_id=order_id,
            client_order_id=order_id,
            timestamp=fill.timestamp,
            order_type=OrderType.MARKET,
            position_effect=PositionEffect.ADD,
            symbol=instrument.id,
            side=position.side,
            price=fill.reference_price,
            avg_price=fill.execution_price,
            amount=quantity,
            # The deployed stake, not the declared budget: on a quantized
            # gap fill the two differ by the floored remainder.
            stake_amount=fill.execution_notional / position.leverage,
            fees=fill.commission,
            slippage=fill.slippage,
        )
    )


def _apply_risk_exit(
    stage: ExecutionStage,
    instrument,
    candle,
    ledger: AccountLedger,
    position,
    record,
    payload,
) -> bool:
    if stage is ExecutionStage.STOP_LOSS:
        trigger_price = position.stop_loss
        resolver = resolve_stop_loss_fill_price
        exit_reason = ExitReason.STOP_LOSS
    else:
        trigger_price = position.take_profit
        resolver = resolve_take_profit_fill_price
        exit_reason = ExitReason.TAKE_PROFIT
    if trigger_price is None:
        return False
    try:
        fill_price = resolver(
            side=position.side,
            trigger_price=trigger_price,
            open_price=candle.open,
            low_price=candle.low,
            high_price=candle.high,
        )
    except SpecValidationError as exc:
        raise BacktestRunError(f"risk exit trigger resolution failed: {exc}") from exc
    if fill_price is None:
        return False
    if record is None:
        raise BacktestRunError("risk exit has no open trade record")
    if stage is ExecutionStage.TAKE_PROFIT and "take_profit_percent" in payload:
        # Declared partial take profit: reduce once at the resolved price,
        # then disarm the target so it never re-fires (the historical
        # simulator stops when the callback returns no further request).
        _reduce_position(
            payload["take_profit_percent"],
            fill_price,
            instrument,
            candle,
            ledger,
            position,
            record,
        )
        position.take_profit_request = None
        return False
    _exit_position(
        instrument,
        fill_price,
        fill_time=candle.open_time,
        signal_time=candle.open_time,
        ledger=ledger,
        position=position,
        record=record,
        exit_reason=exit_reason,
    )
    return True


def _exit_position(
    instrument,
    reference_price,
    *,
    fill_time,
    signal_time,
    ledger: AccountLedger,
    position,
    record,
    exit_reason: ExitReason,
):
    try:
        fill, trade_event = ledger.close_position(
            position_id=record["trade_id"],
            reference_price=reference_price,
            timestamp=fill_time,
            signal_time=signal_time,
            exit_reason=exit_reason,
        )
    except SpecValidationError as exc:
        raise BacktestRunError(f"cash exit fill failed: {exc}") from exc
    position.exit_date = fill.timestamp
    position.exit_price = fill.execution_price
    position.is_open = False
    position.pnl = trade_event.net_pnl
    record.update(
        {
            # Adds accumulate on the ledger position, so the round trip's
            # aggregated entry values overwrite the first-fill snapshot.
            "quantity": trade_event.quantity,
            "entry_reference_price": trade_event.entry_reference_price,
            "entry_execution_price": trade_event.entry_execution_price,
            "entry_commission": trade_event.entry_commission,
            "entry_slippage": trade_event.entry_slippage,
            "adjustment_count": trade_event.adjustment_count,
            "reduce_count": trade_event.reduce_count,
            "reduced_quantity": trade_event.reduced_quantity,
            "reduce_commission": trade_event.reduce_commission,
            "exit_signal_time": _timestamp(trade_event.exit_signal_time),
            "exit_time": _timestamp(trade_event.exit_time),
            "exit_reference_price": trade_event.exit_reference_price,
            "exit_execution_price": trade_event.exit_execution_price,
            "exit_commission": trade_event.exit_commission,
            "exit_slippage": trade_event.exit_slippage,
            "exit_reason": trade_event.exit_reason.value,
            "gross_pnl": trade_event.gross_pnl,
            "net_pnl": trade_event.net_pnl,
        }
    )


def _apply_liquidation(
    spec, instrument, candle, ledger: AccountLedger, position, record
) -> tuple[bool, bool]:
    """Evaluate the risk kernel and execute its decision.

    Returns ``(closed, stopped)``: whether the open position was force-closed,
    and whether the account-stopping cross breach ended the run.
    """

    positions = ()
    candles = ()
    if position is not None:
        positions = (
            RiskPosition(
                record["trade_id"] if record is not None else "toy-position",
                instrument.id,
                position.side,
                position.current_amount,
                position.leverage,
                position.current_average_price,
            ),
        )
        candles = (InstrumentCandle(instrument.id, candle),)
    try:
        decision = evaluate_liquidation(
            account=spec.account,
            instruments=spec.instruments,
            positions=positions,
            candles=candles,
            mark_policy=spec.mark_policy,
            liquidation_policy=spec.liquidation_policy,
            current_cash=ledger.cash,
        )
    except SpecValidationError as exc:
        raise BacktestRunError(f"liquidation evaluation failed: {exc}") from exc
    closed = False
    if decision.events:
        if position is None or record is None:
            raise BacktestRunError("liquidation decision has no open trade record")
        event = decision.events[0]
        _exit_position(
            instrument,
            event.liquidation_price,
            fill_time=candle.open_time,
            signal_time=candle.open_time,
            ledger=ledger,
            position=position,
            record=record,
            exit_reason=ExitReason.LIQUIDATION,
        )
        closed = True
    if decision.run_stopped:
        try:
            ledger.apply_account_stop()
        except SpecValidationError as exc:
            raise BacktestRunError(f"account stop failed: {exc}") from exc
    return closed, decision.run_stopped


def _validate_callback_frame(
    value: Any,
    canonical_prefix: pd.DataFrame,
    callback: str,
) -> pd.DataFrame:
    if not isinstance(value, pd.DataFrame):
        raise BacktestRunError(f"{callback} must return a pandas DataFrame")
    if len(value) != len(canonical_prefix):
        raise BacktestRunError(f"{callback} must return exactly the current prefix length")
    if not value.index.equals(canonical_prefix.index):
        raise BacktestRunError(f"{callback} must preserve the canonical DataFrame index")
    for field in _CANONICAL_CANDLE_FIELDS:
        if field not in value.columns or not value[field].equals(canonical_prefix[field]):
            raise BacktestRunError(f"{callback} must preserve canonical candle field {field}")
    return value.copy(deep=True)


def _signal(row: Mapping[str, Any], name: str) -> bool:
    value = row.get(name, False)
    if not is_bool(value):
        raise BacktestRunError(f"toy signal {name} must be a boolean when present")
    return bool(value)


def _build_manifest(spec, frame, inputs, strategy_fingerprint):
    return RunManifest(
        run_id=inputs.run_id,
        created_at=inputs.created_at,
        build_version=inputs.build_version,
        spec=spec,
        strategy_fingerprints={spec.strategies[0].payload["id"]: strategy_fingerprint},
        data_fingerprints={frame.instrument_id: frame.fingerprint()},
        funding_fingerprints={},
        seed=inputs.seed,
    )


def _artifact(manifest, trade, equity, final_cash, funding_total, account_stopped):
    spec = manifest.spec
    report: dict[str, Any] = {
        "run_id": manifest.run_id,
        "status": "account_stopped" if account_stopped else "completed",
        "tracer": "event-driven-toy-v1",
        "trade_count": 1,
        "initial_cash": spec.account.initial_cash,
        "final_cash": final_cash,
        "gross_profit": trade["gross_pnl"],
        "commission_total": trade["entry_commission"] + trade["exit_commission"],
        "slippage_total": trade["entry_slippage"] + trade["exit_slippage"],
        "funding_total": funding_total,
        "net_profit": trade["net_pnl"],
    }
    artifact = RunArtifact(
        manifest,
        ArtifactDataset.present([trade]),
        ArtifactDataset.present(equity),
    )
    return artifact, report


def _timestamp(value: datetime) -> str:
    return value.isoformat(timespec="microseconds").replace("+00:00", "Z")


__all__ = ["BacktestRunError", "BacktestRunInputs", "BacktestRunResult", "run_backtest"]
