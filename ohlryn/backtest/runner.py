"""Narrow causal bar-event backtest composition for the public toy tracer."""

from __future__ import annotations

import asyncio
import hashlib
import importlib.machinery
import stat
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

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
from ohlryn.backtest.ledger import AccountLedger, EquityEvent, ExitReason
from ohlryn.backtest.local_data import (
    load_local_candle_frame,
    load_local_tabular_candle_frame,
    parse_timeframe,
)
from ohlryn.backtest.risk import InstrumentCandle, RiskPosition, evaluate_liquidation
from ohlryn.backtest.schedule import (
    BASE_PARAMETERS,
    REJECTED_AFTER_END,
    REJECTED_GAP,
    ParameterSchedule,
    ParameterScheduleCursor,
    load_parameter_schedule,
)
from ohlryn.backtest.spec import BacktestSpec, InstrumentSpec, MarginPolicy
from ohlryn.data import (
    MARKET_SERIES_KINDS,
    STRATEGY_CANDLE_COLUMNS,
    Candle,
    CandleFrame,
    InMemoryCandleReader,
    InMemoryMarketSeriesReader,
    MarketSeriesFrame,
    MarketSeriesReader,
    empty_strategy_frame,
    filter_candles_by_calendar,
    load_local_tabular_market_series,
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
# Filename suffix each declared format uses inside a multi-instrument directory.
_DATA_FORMAT_SUFFIXES: Mapping[str, str] = {
    _JSON_DATA_FORMAT: ".json",
    "ohlryn-candle-frame-feather-v1": ".feather",
    "ohlryn-candle-frame-parquet-v1": ".parquet",
}
# Open interest is the one series whose files are conventionally named `-oi`
# rather than after its kind, so a workspace storing it that way is read as-is.
# Every other kind uses its own name, making this the exception map rather than
# a restatement of the registry that `ohlryn.data` owns.
_MARKET_SERIES_FILE_SUFFIXES: Mapping[str, str] = {"open_interest": "oi"}


def _declared_instrument_ids(spec: BacktestSpec) -> list[str]:
    """Return the instrument ids a validated spec declares, in declaration order.

    ``BacktestSpec.instruments`` is typed as the union it *accepts*; its
    construction coerces every entry to ``InstrumentSpec``, so a spec that
    exists only ever holds those. Reading the id off the union is correct at
    every call site but says so at none of them, which is what this names.
    """

    return [
        instrument.id
        for instrument in cast("tuple[InstrumentSpec, ...]", spec.instruments)
    ]


def _market_series_file_suffix(kind: str) -> str:
    return _MARKET_SERIES_FILE_SUFFIXES.get(kind, kind)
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
    payloads, calendar = _validate_supported_scope(spec, inputs.strategy_class_name)
    try:
        frames = _load_candle_frames(spec, payloads[0]["timeframe"], inputs.data_path)
    except SpecValidationError as exc:
        raise BacktestRunError(f"invalid local candle data: {exc}") from exc
    series_reader = _load_market_series(spec, inputs.data_path)
    declared_ids = set(_declared_instrument_ids(spec))
    for instrument_id, frame in frames.items():
        if instrument_id not in declared_ids:
            raise BacktestRunError(
                "local candle instrument_id must match a configured instrument"
            )
        # Validate the loaded document before narrowing it, so the toy numeric
        # bounds still cover every supplied row and their row numbers still point
        # into the file the caller wrote.
        _validate_frame_numbers(frame)
    # The configured calendar is spec-level, so every instrument's frame is
    # narrowed by the same session judgement before the loop sees a candle.
    frames = {
        instrument_id: _filter_frame_to_calendar(frame, calendar)
        for instrument_id, frame in frames.items()
    }
    strategy_fingerprint = _attest_workspace_strategy_sources(inputs.workspace_path)
    strategy_types = _load_strategy_types(
        inputs, [payload["class_name"] for payload in payloads]
    )
    # Loaded before the manifest is built: a schedule is an input this run
    # reproduces from, so its digest belongs to the provenance rather than to
    # the execution that follows it.
    schedules, schedule_fingerprints = _load_parameter_schedules(
        inputs, payloads, strategy_types
    )
    try:
        manifest = _build_manifest(
            spec, frames, inputs, strategy_fingerprint, schedule_fingerprints, series_reader
        )
    except SpecValidationError as exc:
        raise BacktestRunError(f"invalid explicit run provenance: {exc}") from exc
    try:
        artifact, report = asyncio.run(
            _execute(
                spec=spec,
                payloads=payloads,
                frames=frames,
                strategy_types=strategy_types,
                manifest=manifest,
                schedules=schedules,
                series_reader=series_reader,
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
    # The result still names one class: the explicitly attested one, which is
    # the caller's own declaration rather than a runner choice.
    return BacktestRunResult(
        artifact, artifact_path, strategy_types[inputs.strategy_class_name], report
    )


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
) -> tuple[list[dict[str, Any]], TradingCalendar]:
    # Keep the runtime import below the public backtest package initialization so
    # ohlryn.calendar remains independently importable while reusing BacktestSpec.
    from ohlryn.calendar import get_calendar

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
    payloads = [
        _validate_strategy_payload(spec, dict(strategy.payload))
        for strategy in spec.strategies
    ]
    _validate_strategy_instrument_references(spec, payloads)
    # Candle storage holds one document per instrument, so a second timeframe on
    # the same instrument has nowhere to come from.
    if len({payload["timeframe"] for payload in payloads}) != 1:
        raise BacktestRunError(
            "toy causal bar-event tracer supports one timeframe across all strategies"
        )
    declared_classes = {payload["class_name"] for payload in payloads}
    if strategy_class_name not in declared_classes:
        raise BacktestRunError("explicit strategy class must match config class_name")
    if dict(spec.workspace) != {"source": "external"}:
        raise BacktestRunError("toy tracer workspace must declare source external")
    if dict(spec.report) != {"format": "run-artifact-v1"}:
        raise BacktestRunError("toy tracer report must declare format run-artifact-v1")
    declared_data = dict(spec.data)
    unknown = set(declared_data) - {"format", *MARKET_SERIES_KINDS}
    if unknown:
        raise BacktestRunError(f"toy tracer data does not accept: {sorted(unknown)[0]}")
    if declared_data.get("format") not in _DATA_FORMATS:
        formats = ", ".join(_DATA_FORMATS)
        raise BacktestRunError(f"toy tracer data must declare one format of: {formats}")
    # Declaring an axis is what opens it. A workspace that merely happens to
    # store the files keeps behaving exactly as it did before the axis existed,
    # which is what keeps an undeclared run byte-identical.
    for kind in MARKET_SERIES_KINDS:
        if kind not in declared_data:
            continue
        if type(declared_data[kind]) is not bool:
            raise BacktestRunError(f"data {kind} must be declared as a boolean")
        if declared_data[kind] and declared_data["format"] == _JSON_DATA_FORMAT:
            raise BacktestRunError(
                f"data {kind} needs a tabular storage format; the v1 JSON document "
                "declares candles only"
            )
    return payloads, calendar


def _validate_strategy_payload(spec: BacktestSpec, payload: dict[str, Any]) -> dict[str, Any]:
    """Check one strategy payload against the toy tracer's declared surface."""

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
        {
            "stop_loss_rate",
            "take_profit_rate",
            "take_profit_percent",
            "capital_weight",
            "strategy_params",
            "pair_params",
            "parameter_schedule",
        }
        | adjustment_fields
        | grid_fields
    )
    unknown = sorted(set(payload) - required_fields - optional_fields)
    if unknown:
        raise BacktestRunError(f"unsupported strategy field for toy tracer: {unknown[0]}")
    missing = sorted(required_fields - set(payload))
    if missing:
        raise BacktestRunError(f"toy strategy config requires field: {missing[0]}")
    if "parameter_schedule" in payload:
        # The config references the schedule; it does not restate it. What the
        # windows contain is the caller's WFA output, read from its own
        # versioned document rather than inlined into a strategy payload.
        reference = payload["parameter_schedule"]
        if not isinstance(reference, Mapping) or set(reference) != {"source"}:
            raise BacktestRunError(
                "toy strategy parameter_schedule must declare exactly a source"
            )
        source = reference["source"]
        if type(source) is not str or not source.strip():
            raise BacktestRunError(
                "toy strategy parameter_schedule source must be a non-blank string"
            )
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
    if "capital_weight" in payload:
        weight = payload["capital_weight"]
        _require_toy_number(weight, "toy strategy capital_weight", positive=True)
        if weight > 1:
            raise BacktestRunError("toy strategy capital_weight must not exceed 1")
    if "strategy_params" in payload and not isinstance(payload["strategy_params"], Mapping):
        raise BacktestRunError("toy strategy strategy_params must be an object")
    if "pair_params" in payload:
        pair_params = payload["pair_params"]
        if not isinstance(pair_params, Mapping):
            raise BacktestRunError("toy strategy pair_params must be an object")
        traded = set(payload["instrument_ids"])
        for instrument_id, overrides in pair_params.items():
            if instrument_id not in traded:
                raise BacktestRunError(
                    f"toy strategy pair_params names untraded instrument {instrument_id}"
                )
            if not isinstance(overrides, Mapping):
                raise BacktestRunError(
                    f"toy strategy pair_params for {instrument_id} must be an object"
                )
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
    return payload


def _validate_strategy_instrument_references(
    spec: BacktestSpec, payloads: Sequence[Mapping[str, Any]]
) -> None:
    """Require the declared instruments and the traded ones to be the same set.

    The spec layer already rejects a duplicate or unknown reference within one
    strategy, so what is left is the other direction: a declared instrument no
    strategy trades would make the run demand candle data it never reads.
    """

    referenced: set[str] = set()
    for payload in payloads:
        if not payload["instrument_ids"]:
            raise BacktestRunError("toy strategy must reference at least one instrument")
        referenced |= set(payload["instrument_ids"])
    untraded = sorted(set(_declared_instrument_ids(spec)) - referenced)
    if untraded:
        raise BacktestRunError(
            f"declared instrument {untraded[0]} is referenced by no strategy"
        )


def _load_candle_frames(
    spec: BacktestSpec, timeframe_text: str, data_path: Path
) -> dict[str, CandleFrame]:
    """Load one candle frame per declared instrument, keyed by instrument id.

    A single-instrument run keeps naming its one candle document directly. A
    multi-instrument run points at a directory instead, because the storage
    formats carry at most one instrument per document. The v1 JSON document
    declares its own instrument, so the directory needs no filename convention;
    a tabular file carries rows only, so its stem is that declaration.
    """

    declared_ids = _declared_instrument_ids(spec)
    if not data_path.is_dir():
        if len(declared_ids) != 1:
            raise BacktestRunError(
                "a multi-instrument run needs a candle data directory, "
                f"not the single document {data_path}"
            )
        frame, loaded_timeframe = _load_candle_document(
            spec, timeframe_text, data_path, instrument_id=declared_ids[0]
        )
        _require_declared_timeframe(loaded_timeframe, timeframe_text)
        return {frame.instrument_id: frame}

    frames: dict[str, CandleFrame] = {}
    for document in _candle_documents(spec, data_path):
        frame, loaded_timeframe = _load_candle_document(
            spec, timeframe_text, document, instrument_id=document.stem
        )
        _require_declared_timeframe(loaded_timeframe, timeframe_text)
        if frame.instrument_id in frames:
            raise BacktestRunError(
                f"candle data directory declares instrument {frame.instrument_id} twice"
            )
        frames[frame.instrument_id] = frame
    missing = [instrument_id for instrument_id in declared_ids if instrument_id not in frames]
    if missing:
        raise BacktestRunError(f"candle data directory has no document for {missing[0]}")
    return frames


def _is_market_series_document(path: Path) -> bool:
    return any(
        path.stem.endswith(f"-{_market_series_file_suffix(kind)}")
        for kind in MARKET_SERIES_KINDS
    )


def _market_series_owner(
    stem: str, suffix: str, declared_ids: Sequence[str]
) -> tuple[str, str] | None:
    """Split a series filename stem into the instrument and timeframe it names.

    Instrument ids contain hyphens, so the separator alone cannot say where the
    id ends: ``TOY-USDT-PERP-4h-oi`` is also a valid ``TOY-USDT`` prefix. The
    longest declared id that fits wins, and the remainder must be one segment,
    which is what stops one instrument from claiming a longer sibling's file.
    Anything no declared instrument owns is not this run's data.
    """

    body = stem.removesuffix(f"-{suffix}")
    for instrument_id in sorted(declared_ids, key=len, reverse=True):
        prefix = f"{instrument_id}-"
        if not body.startswith(prefix):
            continue
        timeframe_text = body[len(prefix) :]
        if timeframe_text and "-" not in timeframe_text:
            return instrument_id, timeframe_text
    return None


def _load_market_series(
    spec: BacktestSpec, data_path: Path
) -> InMemoryMarketSeriesReader | None:
    """Load every declared non-price series sitting beside the candle documents.

    Which timeframe a strategy wants is the strategy's business -- one reads 4h
    open interest while trading 15m candles -- so the declaration opens the axis
    and the filenames supply the timeframes, rather than the configuration
    mirroring a constant that lives in strategy source.

    Loading here rather than during the event loop keeps a malformed file a
    startup failure and keeps file I/O out of the run.
    """

    declared = [kind for kind in MARKET_SERIES_KINDS if spec.data.get(kind)]
    if not declared:
        return None
    if not data_path.is_dir():
        raise BacktestRunError(
            "a run declaring market series needs a candle data directory, "
            f"not the single document {data_path}"
        )
    declared_ids = _declared_instrument_ids(spec)
    extension = _DATA_FORMAT_SUFFIXES[spec.data["format"]]
    storage_format = _TABULAR_DATA_FORMATS[spec.data["format"]]
    series: list[MarketSeriesFrame] = []
    for kind in declared:
        suffix = _market_series_file_suffix(kind)
        for document in sorted(data_path.glob(f"*-{suffix}{extension}")):
            owner = _market_series_owner(document.stem, suffix, declared_ids)
            if owner is None:
                continue
            series.append(
                _load_market_series_document(
                    document, storage_format=storage_format, kind=kind, owner=owner
                )
            )
    return InMemoryMarketSeriesReader(series)


def _load_market_series_document(
    document: Path, *, storage_format: str, kind: str, owner: tuple[str, str]
) -> MarketSeriesFrame:
    instrument_id, timeframe_text = owner
    try:
        return load_local_tabular_market_series(
            document,
            storage_format=storage_format,
            instrument_id=instrument_id,
            kind=kind,
            timeframe=parse_timeframe(timeframe_text),
        )
    except SpecValidationError as exc:
        raise BacktestRunError(f"invalid local market series: {exc}") from exc


def _candle_documents(spec: BacktestSpec, data_path: Path) -> list[Path]:
    suffix = _DATA_FORMAT_SUFFIXES[spec.data["format"]]
    try:
        documents = sorted(
            entry
            for entry in data_path.iterdir()
            if entry.is_file()
            and entry.suffix == suffix
            and not _is_market_series_document(entry)
        )
    except OSError as exc:
        raise BacktestRunError(f"cannot read candle data directory {data_path}: {exc}") from exc
    if not documents:
        raise BacktestRunError(f"candle data directory {data_path} has no {suffix} document")
    return documents


def _load_candle_document(
    spec: BacktestSpec, timeframe_text: str, document: Path, *, instrument_id: str
) -> tuple[CandleFrame, str]:
    """Load the declared storage format into the source-neutral candle frame.

    The v1 JSON document declares its own instrument and timeframe. A tabular
    file carries rows only, so the caller-supplied instrument and the strategy
    timeframe are its declaration.
    """

    declared = spec.data["format"]
    if declared == _JSON_DATA_FORMAT:
        return load_local_candle_frame(document)
    frame = load_local_tabular_candle_frame(
        document,
        storage_format=_TABULAR_DATA_FORMATS[declared],
        instrument_id=instrument_id,
        timeframe=parse_timeframe(timeframe_text),
    )
    return frame, timeframe_text


def _require_declared_timeframe(loaded: str, declared: str) -> None:
    if loaded != declared:
        raise BacktestRunError(
            "local candle timeframe must match the configured strategy timeframe"
        )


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


def _load_strategy_types(
    inputs: BacktestRunInputs, class_names: Sequence[str]
) -> dict[str, type[IStrategy]]:
    """Select every declared strategy class out of one attested workspace load."""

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
    selected: dict[str, type[IStrategy]] = {}
    for class_name in class_names:
        if class_name in selected:
            continue
        try:
            strategy_type = catalog.select(class_name)
        except (ValueError, LookupError, TypeError) as exc:
            raise BacktestRunError(f"external strategy load failed: {exc}") from exc
        _validate_toy_strategy(strategy_type)
        selected[class_name] = strategy_type
    return selected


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


def _inject_strategy_parameters(
    strategy: IStrategy, params: Mapping[str, Any], label: str
) -> None:
    """Apply one strategy's declared configuration parameters to its instance.

    A parameter is injectable only where the strategy class declares it, and the
    class declaration is also the type it must arrive as. That makes the class
    the single source of a parameter's existence and shape: a typo or a stale
    key from an older revision fails the run instead of silently attaching an
    attribute nothing reads. Where a class declares a ``ParameterContract`` it
    describes the same parameter in more detail, but nothing here consults it
    yet -- the contract's ``effect`` only becomes load-bearing once scheduled
    parameters can swap recomputed indicators.
    """

    declared = type(strategy)
    for key in sorted(params):
        value = params[key]
        if key.startswith("_"):
            raise BacktestRunError(f"{label} cannot set the private attribute {key}")
        if not hasattr(declared, key):
            raise BacktestRunError(
                f"{label} sets {key}, which {declared.__name__} does not declare"
            )
        default = getattr(declared, key)
        if callable(default):
            raise BacktestRunError(f"{label} cannot replace the callable {key}")
        expected = _declared_parameter_type(default, value)
        if expected is not None:
            raise BacktestRunError(
                f"{label} sets {key} to a value that is not a {expected}"
            )
        setattr(strategy, key, value)


def _declared_parameter_type(default: Any, value: Any) -> str | None:
    """Name the type a parameter must arrive as, or None when the value fits.

    The class default carries the type. A default of ``None`` carries no type,
    so it constrains nothing.
    """

    if default is None:
        return None
    if isinstance(default, bool):
        return None if isinstance(value, bool) else "boolean"
    # bool is an int in Python, so every numeric case excludes it explicitly.
    if isinstance(default, int):
        return None if isinstance(value, int) and not isinstance(value, bool) else "integer"
    if isinstance(default, float):
        fits = isinstance(value, (int, float)) and not isinstance(value, bool)
        return None if fits else "number"
    if isinstance(default, str):
        return None if isinstance(value, str) else "string"
    if isinstance(default, Mapping):
        return None if isinstance(value, Mapping) else "object"
    if isinstance(default, (list, tuple)):
        return None if isinstance(value, (list, tuple)) else "array"
    return None


def _contained_schedule_path(config_root: Path, source: object, label: str) -> Path:
    """Resolve a schedule source beside the config that named it, and nowhere else.

    This is the one path a run takes from configuration *content* rather than
    from an explicit run input, so it is held to what the workspace attestation
    already requires of the other content-adjacent path: inside the directory
    that referenced it, and a real regular file rather than a link to one.
    ``Path`` joining silently discards the left side of an absolute right side,
    so an absolute source has to be refused before it is joined, not after.
    """

    if Path(source).is_absolute():
        raise BacktestRunError(f"{label} source must be relative to its config")
    declared = config_root / source
    resolved = declared.resolve()
    # Containment is decided before the file is looked at, so a source that
    # points outside is refused for pointing outside rather than for whatever
    # happens to be there.
    if config_root.resolve() not in resolved.parents:
        raise BacktestRunError(f"{label} source must stay beside its config")
    # The link check reads the declared path, not the resolved one: resolution
    # follows links, so checking the resolved path would inspect the target and
    # never see the link that reached it.
    try:
        status = declared.lstat()
    except OSError as exc:
        raise BacktestRunError(f"cannot read {label} source {declared}: {exc}") from exc
    if stat.S_ISLNK(status.st_mode) or not stat.S_ISREG(status.st_mode):
        raise BacktestRunError(f"{label} source must be a regular file")
    return resolved


def _load_parameter_schedules(
    inputs: BacktestRunInputs,
    payloads: Sequence[Mapping[str, Any]],
    strategy_types: Mapping[str, type[IStrategy]],
) -> tuple[dict[str, ParameterSchedule], dict[str, str]]:
    """Read every referenced schedule and hold it to the strategy that owns it.

    A schedule source is resolved against the config that references it, so a
    run carries its windows the same way it carries its strategies: by explicit
    declaration next to the file that named them. The document's bytes are
    digested here rather than at the reference, because what a run reproduces is
    the windows it executed, not the filename it read them from.
    """

    schedules: dict[str, ParameterSchedule] = {}
    fingerprints: dict[str, str] = {}
    for payload in payloads:
        reference = payload.get("parameter_schedule")
        if reference is None:
            continue
        label = f"strategy {payload['id']} parameter_schedule"
        path = _contained_schedule_path(inputs.config_path.parent, reference["source"], label)
        try:
            source_bytes = path.read_bytes()
            text = source_bytes.decode("utf-8")
        except (OSError, UnicodeError) as exc:
            raise BacktestRunError(f"cannot read {label} source {path}: {exc}") from exc
        try:
            schedule = load_parameter_schedule(text)
        except SpecValidationError as exc:
            raise BacktestRunError(f"invalid {label}: {exc}") from exc
        if schedule.strategy_id != payload["id"]:
            raise BacktestRunError(
                f"{label} names strategy {schedule.strategy_id}, not {payload['id']}"
            )
        _validate_schedule_against_contracts(
            strategy_types[payload["class_name"]], schedule, label
        )
        schedules[payload["id"]] = schedule
        fingerprints[payload["id"]] = hashlib.sha256(source_bytes).hexdigest()
    return schedules, fingerprints


def _validate_schedule_against_contracts(
    strategy: type[IStrategy], schedule: ParameterSchedule, label: str
) -> None:
    """Hold every scheduled key to the contract the strategy class declares.

    The strategy is the authority on what may be scheduled and on what changing
    it costs; the schedule records the same effect so a run can be audited from
    its own document, but a disagreement is a mistake rather than an override.
    That is what makes ``schedulable`` mean something: a parameter the class did
    not offer for scheduling cannot be scheduled by the caller who writes the
    windows.
    """

    contracts = strategy.parameter_contracts
    for index, entry in enumerate(schedule.entries):
        for name in sorted(entry.parameters):
            where = f"{label} entry {index} parameter {name}"
            if not hasattr(strategy, name):
                raise BacktestRunError(
                    f"{where} is not declared by {strategy.__name__}"
                )
            contract = contracts.get(name)
            if contract is None:
                raise BacktestRunError(f"{where} has no declared parameter contract")
            if not contract["schedulable"]:
                raise BacktestRunError(f"{where} is declared as not schedulable")
            value = entry.parameters[name]
            kind = "boolean" if type(value) is bool else "number"
            if contract["kind"] != kind:
                raise BacktestRunError(
                    f"{where} is a {kind}, which its contract declares as "
                    f"{contract['kind']}"
                )
            if entry.effects[name] != contract["effect"]:
                raise BacktestRunError(
                    f"{where} declares effect {entry.effects[name]}, which its "
                    f"contract declares as {contract['effect']}"
                )
            expected = _declared_parameter_type(getattr(strategy, name), value)
            if expected is not None:
                raise BacktestRunError(f"{where} is not a {expected}")


def _validate_parameter_contracts(strategy: type[IStrategy] | IStrategy) -> None:
    """Require a declared parameter contract to describe a declared parameter.

    A contract is read where a schedule names the parameter it describes. A
    malformed or orphaned declaration is rejected whether or not this run has a
    schedule, so a contract cannot drift away from the class it describes.
    """

    contracts = strategy.parameter_contracts
    if not isinstance(contracts, Mapping):
        raise BacktestRunError("toy tracer strategy parameter_contracts must be a mapping")
    declared = strategy if isinstance(strategy, type) else type(strategy)
    for name in sorted(contracts):
        contract = contracts[name]
        if not isinstance(contract, Mapping) or set(contract) != {
            "kind",
            "schedulable",
            "effect",
        }:
            raise BacktestRunError(
                f"parameter contract {name} must declare exactly kind, schedulable, and effect"
            )
        if contract["kind"] not in ("number", "boolean"):
            raise BacktestRunError(f"parameter contract {name} kind must be number or boolean")
        if type(contract["schedulable"]) is not bool:
            raise BacktestRunError(f"parameter contract {name} schedulable must be a boolean")
        if contract["effect"] not in ("runtime-only", "recompute-indicators"):
            raise BacktestRunError(
                f"parameter contract {name} effect must be runtime-only or recompute-indicators"
            )
        if not hasattr(declared, name):
            raise BacktestRunError(
                f"parameter contract {name} describes a parameter {declared.__name__} "
                "does not declare"
            )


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
    # A declared parameter_contracts is allowed and describes the same
    # parameters the class already declares as attributes, so it is checked for
    # coherence rather than for emptiness. The rest still gate axes the runner
    # does not implement, which is what keeps a declaration the runner would
    # silently ignore from passing for a working one.
    #
    # Both scheduling attributes stay in that list even though scheduling now
    # works, because neither is what the runner reads. A schedule arrives as a
    # referenced ``ParameterScheduleSpec`` document rather than as a class
    # attribute, and which parameters rebuild indicator state is the
    # ``effect`` of their contract rather than a second, weaker list of names.
    # Accepting either would accept a declaration nothing consults.
    _validate_parameter_contracts(strategy)
    empty_containers = {
        "param_schedule": list,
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
    """One strategy's view of the account it shares with the other strategies.

    Cash is a single pool; ``capital_weight`` is the share of that pool this
    strategy may size against, applied to the current balance rather than to a
    slice of the opening balance, so several strategies compound together on one
    account. Positions are keyed by strategy and instrument, so a strategy sees
    only its own exposure even where two strategies trade the same instrument.
    """

    def __init__(
        self,
        ledger: AccountLedger,
        positions: dict[tuple[str, str], Trade],
        weights: Mapping[str, float],
        strategy_id: str,
    ) -> None:
        self._ledger = ledger
        self.positions = positions
        self._weights = weights
        self._strategy_id = strategy_id

    def get_capital(self, strategy_id: str | None = None) -> float:
        owner = self._strategy_id if strategy_id is None else strategy_id
        return float(self._ledger.cash) * self._weights.get(owner, 1.0)

    def has_position(self, pair: str) -> bool:
        return (self._strategy_id, pair) in self.positions


@dataclass(slots=True)
class _SimulationClock:
    """The one moment every instrument's point-in-time reads are bounded by."""

    moment: datetime


class _DataProvider:
    """Point-in-time view over a frame-wide analyzed publish.

    Indicators and signals are computed once over an instrument's whole
    timeline rather than once per candle, because rebuilding and revalidating
    the frame every step made the run quadratic in its own length. What keeps
    the run causal is not the shape of the frame the callbacks receive but the
    clock: every read a strategy makes during the event loop -- and the row the
    loop itself reads -- is bounded by the candle the simulation has reached,
    and the callbacks' agreement with a per-candle recomputation is pinned by
    test rather than by construction.

    One provider per strategy instance, all sharing the one simulation clock.
    The analyzed frame is strategy-owned state, so two strategies trading the
    same instrument and timeframe must not publish over each other; the shared
    clock is what still lets either read another instrument at the same bound as
    its own. That bound is the loop's. During a callback pass the clock sits at
    the end of the frame being computed, so a strategy that reads a *second*
    instrument from inside a callback receives that instrument's whole frame
    too, not a prefix of it -- which is the same trade-off axis A made for the
    instrument the pass is about.

    The toy lifecycle calls ``bot_start`` before any publish, does not call a
    ``bot_loop_start`` extension, and lets ``bot_end`` observe the whole
    timeline it has by then reached.
    """

    def __init__(
        self,
        reader: InMemoryCandleReader,
        clock: _SimulationClock,
        series_reader: MarketSeriesReader | None = None,
    ) -> None:
        self._clock = clock
        self._view = StrategyDataView(
            reader,
            clock=lambda: self._clock.moment,
            series_reader=series_reader,
        )
        self._active_key: tuple[str, str] | None = None

    def advance_to(self, moment: datetime) -> None:
        """Bound every later read at ``moment``, the reached candle's close."""

        self._clock.moment = moment

    @contextmanager
    def whole_timeline(self, frame: CandleFrame, timeframe: str) -> Iterator[pd.DataFrame]:
        """Expose one instrument's whole timeline for a frame-wide callback pass.

        The clock is what bounds a read, so it moves to the end of the frame for
        the duration of the pass and is restored on the way out, leaving the
        loop's own bound untouched however the pass ends.
        """

        resumed_at = self._clock.moment
        self._clock.moment = frame.candles[-1].open_time + frame.timeframe
        self._active_key = (frame.instrument_id, timeframe)
        try:
            raw = self._view.load_ohlcv_data(frame.instrument_id, timeframe)
            # The analyzed frame starts as the raw frame, so the first callback
            # of a pass reads a published frame rather than an empty one.
            self._view.publish_analyzed(frame.instrument_id, timeframe, raw)
            yield raw
        finally:
            self._clock.moment = resumed_at
            self._active_key = None

    def set_analyzed(self, value: pd.DataFrame) -> None:
        if self._active_key is None:
            raise BacktestRunError("analyzed data cannot be published outside a callback pass")
        self._view.publish_analyzed(*self._active_key, value)

    def load_ohlcv_data(self, pair: str, timeframe: str) -> pd.DataFrame:
        return self._view.load_ohlcv_data(pair, timeframe)

    def load_oi_data(self, pair: str, timeframe: str) -> pd.DataFrame:
        return self._as_run_error(self._view.load_oi_data, pair, timeframe)

    def load_taker_volume_data(self, pair: str, timeframe: str) -> pd.DataFrame:
        return self._as_run_error(self._view.load_taker_volume_data, pair, timeframe)

    @staticmethod
    def _as_run_error(
        read: Callable[[str, str], pd.DataFrame], pair: str, timeframe: str
    ) -> pd.DataFrame:
        # An undeclared axis and a declared axis with no such file are both run
        # configuration mistakes, so they surface as run errors rather than as
        # whatever the strategy does with an unexpected exception.
        try:
            return read(pair, timeframe)
        except (SpecValidationError, ValueError) as exc:
            raise BacktestRunError(str(exc)) from exc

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


@dataclass(slots=True)
class _InstrumentRun:
    """One strategy's execution state on one instrument."""

    strategy: Any
    payload: Mapping[str, Any]
    instrument: Any
    frame: CandleFrame
    # Candle lookup by open time: instruments share a timeline but need not
    # share every timestamp on it (a session gap, a shorter history).
    candles_by_time: dict[datetime, tuple[int, Any]]
    position: Trade | None = None
    trade_record: dict[str, Any] | None = None
    pending: tuple[str, datetime] | None = None
    adjustments_done: int = 0
    grid_ladder: list[_GridLevel] | None = None
    last_close: float | None = None
    # The published frame has not been computed yet, and a scheduled parameter
    # change that rebuilds indicator state sets this again.
    stale: bool = True

    @property
    def key(self) -> tuple[str, str]:
        return self.payload["id"], self.instrument.id


def _instrument_runs(
    spec: BacktestSpec,
    payloads: Sequence[Mapping[str, Any]],
    strategies: Mapping[str, Any],
    frames: Mapping[str, CandleFrame],
) -> list[_InstrumentRun]:
    """Order every strategy-instrument pair deterministically.

    Pairs sharing a timestamp are resolved in this order, and the order changes
    results whenever they compete for the same capital. Sorting by instrument
    then strategy keeps a run reproducible no matter how the configuration
    happened to list either, and keeps one instrument's strategies adjacent the
    way the historical vector-backtester loop resolved them.
    """

    instruments = {instrument.id: instrument for instrument in spec.instruments}
    runs = [
        _InstrumentRun(
            strategy=strategies[payload["id"], instrument_id],
            payload=payload,
            instrument=instruments[instrument_id],
            frame=frames[instrument_id],
            candles_by_time={
                candle.open_time: (index, candle)
                for index, candle in enumerate(frames[instrument_id].candles, start=1)
            },
        )
        for payload in payloads
        for instrument_id in payload["instrument_ids"]
    ]
    return sorted(runs, key=lambda run: (run.instrument.id, run.payload["id"]))


class _ScheduleApplier:
    """Keeps every scheduled strategy on the interval that owns the current moment.

    A run reaches this once per candle, so resolution is constant time and a
    strategy is only touched where its interval actually changed: the swap costs
    the run once per boundary rather than once per candle. Where a changed
    parameter is declared to rebuild indicator state, the instrument's published
    frame is marked stale, and the loop recomputes it before reading another row.

    A run with no scheduled strategy builds an applier that holds nothing and
    resolves nothing, so the mechanism stays out of it entirely.
    """

    __slots__ = (
        "_base_values",
        "_cursors",
        "_moments",
        "_resolved",
        "_runs_by_strategy",
        "_schedules",
    )

    def __init__(
        self,
        runs: Sequence[_InstrumentRun],
        schedules: Mapping[str, ParameterSchedule],
    ) -> None:
        self._schedules = schedules
        self._cursors = {
            strategy_id: ParameterScheduleCursor(schedule)
            for strategy_id, schedule in schedules.items()
        }
        self._resolved: dict[str, int | None] = dict.fromkeys(schedules)
        self._runs_by_strategy: dict[str, list[_InstrumentRun]] = {}
        for run in runs:
            if run.payload["id"] in schedules:
                self._runs_by_strategy.setdefault(run.payload["id"], []).append(run)
        # A run's timeline is the union of every instrument's candles, but a
        # schedule only has to cover the moments its own strategy reaches. Asking
        # its cursor about another instrument's candle would let a schedule that
        # exactly covers its strategy be rejected for a gap it never runs in.
        self._moments = {
            strategy_id: {
                moment
                for run in runs_for_strategy
                for moment in run.candles_by_time
            }
            for strategy_id, runs_for_strategy in self._runs_by_strategy.items()
        }
        # What a strategy falls back to outside every interval is the value it
        # was configured with, per instrument, so a per-instrument override
        # survives a schedule that does not mention it.
        self._base_values = {
            run.key: {
                name: getattr(run.strategy, name)
                for name in sorted(schedules[run.payload["id"]].scheduled_keys)
            }
            for runs_for_strategy in self._runs_by_strategy.values()
            for run in runs_for_strategy
        }

    def apply(self, moment: datetime) -> None:
        for strategy_id, cursor in self._cursors.items():
            if moment not in self._moments[strategy_id]:
                continue
            index = cursor.index_for(moment)
            if index == self._resolved[strategy_id]:
                continue
            self._reject_uncovered(strategy_id, index, moment)
            self._resolved[strategy_id] = index
            self._swap(strategy_id, index)

    def _reject_uncovered(self, strategy_id: str, index: int, moment: datetime) -> None:
        if index == REJECTED_GAP:
            raise BacktestRunError(
                f"strategy {strategy_id} has no scheduled parameters at "
                f"{_timestamp(moment)} and its schedule rejects a gap"
            )
        if index == REJECTED_AFTER_END:
            raise BacktestRunError(
                f"strategy {strategy_id} reaches {_timestamp(moment)} past the end "
                "of its schedule, which its schedule rejects"
            )

    def _swap(self, strategy_id: str, index: int) -> None:
        schedule = self._schedules[strategy_id]
        scheduled: Mapping[str, Any] = (
            {} if index == BASE_PARAMETERS else schedule.entries[index].parameters
        )
        for run in self._runs_by_strategy[strategy_id]:
            target = {**self._base_values[run.key], **scheduled}
            changed = sorted(
                name for name, value in target.items() if getattr(run.strategy, name) != value
            )
            for name in changed:
                setattr(run.strategy, name, target[name])
            if not set(changed).isdisjoint(schedule.recomputed_keys):
                run.stale = True


async def _execute(
    *,
    spec: BacktestSpec,
    payloads: Sequence[dict[str, Any]],
    frames: Mapping[str, CandleFrame],
    strategy_types: Mapping[str, type[IStrategy]],
    manifest: RunManifest,
    schedules: Mapping[str, ParameterSchedule],
    series_reader: MarketSeriesReader | None = None,
) -> tuple[RunArtifact, Mapping[str, Any]]:
    """Execute bot_start, three signal callbacks per prefix, then bot_end cleanup."""
    try:
        ledger = AccountLedger(spec.account, spec.instruments, spec.cost_model)
    except SpecValidationError as exc:
        raise BacktestRunError(f"unsupported account ledger scope: {exc}") from exc
    # The initial moment sits one interval short of the first close, leaving
    # every view empty until the first publish.
    clock = _SimulationClock(min(frame.candles[0].open_time for frame in frames.values()))
    reader = InMemoryCandleReader(frames.values())
    repository = _Repository()
    positions: dict[tuple[str, str], Trade] = {}
    weights = {payload["id"]: payload.get("capital_weight", 1.0) for payload in payloads}
    # One instance per strategy-instrument pair. Parameters live on the
    # instance, so an instrument with its own overrides could not share one; the
    # rest get their own too, rather than making isolation depend on whether an
    # override happens to exist.
    strategies: dict[tuple[str, str], Any] = {}
    for payload in payloads:
        executor = _Executor(ledger, positions, weights, payload["id"])
        base_params = payload.get("strategy_params") or {}
        pair_params = payload.get("pair_params") or {}
        for instrument_id in payload["instrument_ids"]:
            overrides = pair_params.get(instrument_id)
            strategy = strategy_types[payload["class_name"]](
                payload["timeframe"],
                executor,
                _DataProvider(reader, clock, series_reader),
                repository,
            )
            label = f"strategy {payload['id']} strategy_params"
            if overrides:
                label = f"strategy {payload['id']} pair_params for {instrument_id}"
            _inject_strategy_parameters(
                strategy, {**base_params, **(overrides or {})}, label
            )
            # After injection, so an injected parameter cannot quietly enable an
            # axis the runner does not implement.
            _validate_toy_strategy(strategy)
            strategy.strategy_id = payload["id"]
            strategies[payload["id"], instrument_id] = strategy
    runs = _instrument_runs(spec, payloads, strategies, frames)
    applier = _ScheduleApplier(runs, schedules)
    timeline = sorted({moment for run in runs for moment in run.candles_by_time})
    equity: list[dict[str, Any]] = []
    trades: list[dict[str, Any]] = []
    # The risk kernel's own record of every forced close, in the order the run
    # applied them. A run that liquidates nothing still produced this stream.
    liquidations: list[Any] = []
    entries_filled = 0
    account_stopped = False
    primary_error: BaseException | None = None

    def _close_out(run: _InstrumentRun) -> None:
        """Retire one instrument's finished position into the trade stream.

        The completed record stays on the run so a later entry signal still
        fails the one-cycle-per-instrument rule.
        """

        positions.pop(run.key, None)
        if run.trade_record is not None:
            trades.append(run.trade_record)
        run.position = None

    def _require_capital_share(run: _InstrumentRun, stake_amount: float) -> None:
        """Hold one strategy's added exposure inside its share of the account.

        The share applies to added exposure, not to the entry itself, which
        mirrors the historical vector-backtester: an entry stake is already
        sized against weighted capital by whoever declared it, so re-applying
        the weight there would charge it twice.
        """

        weight = weights[run.payload["id"]]
        if weight >= 1:
            return
        used = sum(
            position.current_stake_amount
            for (strategy_id, _instrument_id), position in positions.items()
            if strategy_id == run.payload["id"]
        )
        available = float(ledger.cash) * weight - used
        if stake_amount > available:
            raise BacktestRunError(
                f"strategy {run.payload['id']} capital_weight share allows "
                f"{available} of added exposure, not {stake_amount}"
            )

    def _liquidate(timestamp: datetime) -> bool:
        """Apply the account-wide risk decision and retire whatever it closed."""

        closed, stopped, events = _apply_liquidation(spec, runs, ledger, timestamp)
        liquidations.extend(events)
        for closed_run in closed:
            _close_out(closed_run)
        return stopped

    def accrue_funding(moment: datetime) -> None:
        """Accrue every open position's funding before any of it is resolved.

        Funding is the first stage of the candle event order, and it is an
        account-wide accrual: under cross margin one leg's debit and another's
        credit are the same account's balance at the same instant. Resolving one
        instrument's funding and liquidation to completion before the next
        instrument has funded would let a hedged account stop on a balance that
        never existed.

        It still accrues once per carried candle, never at a timestamp its own
        instrument does not trade into: how often a position funds is a property
        of its own data, not of whichever other instrument happens to share the
        run's timeline.
        """

        if not spec.cost_model.funding.enabled:
            return
        for run in runs:
            if run.position is None or run.trade_record is None:
                continue
            current = run.candles_by_time.get(moment)
            if current is None:
                continue
            try:
                ledger.apply_funding(
                    position_id=run.trade_record["trade_id"],
                    reference_price=current[1].open,
                    timestamp=moment,
                )
            except SpecValidationError as exc:
                raise BacktestRunError(f"funding application failed: {exc}") from exc

    async def advance(run: _InstrumentRun, candle: Any) -> None:
        """Resolve one instrument's declared stages on one of its candles."""

        nonlocal account_stopped, entries_filled
        instrument = run.instrument
        stages: list[ExecutionStage] = [ExecutionStage.LIQUIDATION]
        exposure_possible = run.position is not None or (
            run.pending is not None and run.pending[0] == "entry"
        )
        if exposure_possible and "stop_loss_rate" in run.payload:
            stages.append(ExecutionStage.STOP_LOSS)
        # The declarative add trigger measures drawdown from the average
        # entry, so it can never fire on the entry candle itself; only a
        # position carried into the candle requests the stage. A queued
        # signal exit fills at this same candle's open, so adding at that
        # open would buy zero-duration exposure for pure commission (or
        # abort the run on insufficient cash); the declared ladder never
        # adds into its own exit.
        if (
            run.position is not None
            and "adjustment_trigger_rate" in run.payload
            and run.adjustments_done < run.payload["max_position_adjustments"]
            and not (run.pending is not None and run.pending[0] == "exit")
        ):
            stages.append(ExecutionStage.POSITION_ADJUSTMENT)
        # Grid levels fill only while exposure exists; the ladder is
        # anchored at the entry fill, so a pending entry also requests
        # the stage for same-candle fills below the entry open.
        if (
            "grid_step_rate" in run.payload
            and (
                run.position is not None
                or (run.pending is not None and run.pending[0] == "entry")
            )
            and (run.grid_ladder is None or any(not level.filled for level in run.grid_ladder))
        ):
            stages.append(ExecutionStage.GRID)
        if run.pending is not None:
            action, signal_time = run.pending
            stages.append(ExecutionStage.ENTRY if action == "entry" else ExecutionStage.EXIT)
        if exposure_possible and "take_profit_rate" in run.payload:
            stages.append(ExecutionStage.TAKE_PROFIT)
        for stage in resolve_execution_stage_order(stages, spec.execution_policy):
            if stage is ExecutionStage.LIQUIDATION:
                account_stopped = _liquidate(candle.open_time)
                if account_stopped:
                    run.pending = None
                    break
                continue
            if stage in (ExecutionStage.STOP_LOSS, ExecutionStage.TAKE_PROFIT):
                if run.position is not None and _apply_risk_exit(
                    stage, instrument, candle, ledger, run.position, run.trade_record, run.payload
                ):
                    _close_out(run)
                continue
            if stage is ExecutionStage.POSITION_ADJUSTMENT:
                if run.position is None:
                    # A risk stage already closed the position this candle.
                    continue
                if run.trade_record is None:
                    raise BacktestRunError("position adjustment has no open trade record")
                # Averaging adds against the position: a long adds on a
                # drawdown below average, a short on a rally above it.
                trigger = run.position.current_average_price * (
                    1 - run.position.side.value * run.payload["adjustment_trigger_rate"]
                )
                adverse = (
                    candle.open <= trigger
                    if run.position.side is PositionSide.LONG
                    else candle.open >= trigger
                )
                if not adverse:
                    continue
                _require_capital_share(run, run.payload["adjustment_stake_amount"])
                _fill_position_increase(
                    run.payload["adjustment_stake_amount"],
                    candle.open,
                    instrument,
                    candle,
                    ledger,
                    run.position,
                    run.trade_record,
                    label="position adjustment",
                )
                run.adjustments_done += 1
                # Added exposure re-applies the same candle's liquidation
                # decision; the stop stage already ran against the same
                # unchanged stop price, so it cannot newly trigger.
                account_stopped = _liquidate(candle.open_time)
                if account_stopped:
                    run.pending = None
                    break
                continue
            if stage is ExecutionStage.GRID:
                if run.position is None or run.grid_ladder is None:
                    # The exit or a risk stage already flattened the
                    # position, or the pending entry never filled.
                    continue
                if run.trade_record is None:
                    raise BacktestRunError("grid fill has no open trade record")
                for level in run.grid_ladder:
                    if run.position is None:
                        break
                    if level.filled:
                        continue
                    try:
                        fill_price = resolve_grid_entry_fill_price(
                            side=run.position.side,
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
                    _require_capital_share(run, run.payload["grid_stake_amount"])
                    _fill_position_increase(
                        run.payload["grid_stake_amount"],
                        fill_price,
                        instrument,
                        candle,
                        ledger,
                        run.position,
                        run.trade_record,
                        label="grid entry",
                        quantize=True,
                    )
                    level.filled = True
                    account_stopped = _liquidate(candle.open_time)
                    if account_stopped:
                        break
                if account_stopped:
                    run.pending = None
                    break
                continue
            if run.pending is None:
                raise BacktestRunError("resolved fill stage has no pending signal")
            run.pending = None
            if stage is ExecutionStage.ENTRY:
                entries_filled += 1
                run.position, run.trade_record = _enter_position(
                    run.payload,
                    instrument,
                    candle,
                    signal_time,
                    ledger,
                    trade_id=f"{manifest.run_id}:trade:{entries_filled:08d}",
                    leverage=(
                        1
                        if spec.account.margin.policy is MarginPolicy.CASH
                        else spec.account.margin.leverage
                    ),
                )
                positions[run.key] = run.position
                await repository.save_trade(run.position)
                if "grid_step_rate" in run.payload:
                    run.grid_ladder = [
                        _GridLevel(
                            candle.open
                            * (1 - run.position.side.value * k * run.payload["grid_step_rate"])
                        )
                        for k in range(1, run.payload["grid_levels"] + 1)
                    ]
                # candle_event_order_v1: new exposure re-applies the same
                # candle's liquidation -> stop_loss before later stages.
                account_stopped = _liquidate(candle.open_time)
                if run.position is not None and _apply_risk_exit(
                    ExecutionStage.STOP_LOSS,
                    instrument,
                    candle,
                    ledger,
                    run.position,
                    run.trade_record,
                    run.payload,
                ):
                    _close_out(run)
                if account_stopped:
                    run.pending = None
                    break
            else:
                if run.position is None:
                    # A risk exit already closed the position on this
                    # candle; the queued signal exit has nothing to fill.
                    continue
                if run.trade_record is None:
                    raise BacktestRunError("exit fill has no open position")
                _exit_position(
                    instrument,
                    candle.open,
                    fill_time=candle.open_time,
                    signal_time=signal_time,
                    ledger=ledger,
                    position=run.position,
                    record=run.trade_record,
                    exit_reason=ExitReason.SIGNAL,
                )
                _close_out(run)

    async def prepare(run: _InstrumentRun) -> None:
        """Compute one run's indicators and signals over its whole timeline.

        Called once before the loop, and again only where a scheduled parameter
        change makes the published frame stale, so the cost is proportional to
        the frame rather than to the frame times its own length.
        """

        provider = run.strategy.dp
        pair = run.frame.instrument_id
        with provider.whole_timeline(run.frame, run.payload["timeframe"]) as canonical:
            analyzed = await run.strategy.calculate_indicators(pair, canonical.copy(deep=True))
            analyzed = _validate_callback_frame(analyzed, canonical, "calculate_indicators")
            provider.set_analyzed(analyzed)
            analyzed = await run.strategy.calculate_entry_trend(pair, analyzed)
            analyzed = _validate_callback_frame(analyzed, canonical, "calculate_entry_trend")
            provider.set_analyzed(analyzed)
            analyzed = await run.strategy.calculate_exit_trend(pair, analyzed)
            analyzed = _validate_callback_frame(analyzed, canonical, "calculate_exit_trend")
            provider.set_analyzed(analyzed)
        run.stale = False

    async def observe(run: _InstrumentRun, candle: Any) -> None:
        """Read this instrument's reached row and queue its next fill."""

        provider = run.strategy.dp
        moment = candle.open_time + run.frame.timeframe
        provider.advance_to(moment)
        latest = provider.get_latest_bar(run.frame.instrument_id, run.payload["timeframe"], moment)
        if latest is None:
            raise BacktestRunError("the analyzed frame does not reach the current candle")
        if run.payload["direction"] == "long_only":
            enter = _signal(latest, "enter_long")
            exit_ = _signal(latest, "exit_long")
        else:
            enter = _signal(latest, "enter_short")
            exit_ = _signal(latest, "exit_short")
        if run.position is None and enter:
            if run.trade_record is not None:
                raise BacktestRunError("a second entry cycle is unsupported by the toy tracer")
            run.pending = ("entry", candle.open_time)
        elif run.position is not None and exit_:
            run.pending = ("exit", candle.open_time)

    try:
        for strategy in strategies.values():
            await strategy.bot_start()
        for moment in timeline:
            applier.apply(moment)
            for run in runs:
                if run.stale:
                    await prepare(run)
            active = [run for run in runs if moment in run.candles_by_time]
            accrue_funding(moment)
            for run in active:
                await advance(run, run.candles_by_time[moment][1])
                if account_stopped:
                    break
            if account_stopped:
                # The account, not any one strategy, ended the run: every queued
                # signal is abandoned wherever it sits, including on instruments
                # this timestamp never reached.
                for run in runs:
                    run.pending = None
                terminal = ledger.record_equity(timestamp=moment, marks={})
                equity.append(_equity_record(terminal))
                break
            for run in active:
                candle = run.candles_by_time[moment][1]
                run.last_close = candle.close
                await observe(run, candle)
            # One account-wide equity observation per timestamp, marked at
            # every open position's last observed close.
            try:
                equity_event = ledger.record_equity(
                    timestamp=moment,
                    marks={
                        run.instrument.id: run.last_close
                        for run in runs
                        if run.position is not None and run.last_close is not None
                    },
                )
            except SpecValidationError as exc:
                raise BacktestRunError(f"equity observation failed: {exc}") from exc
            equity.append(_equity_record(equity_event))
        # A stopped account is a complete run with its own terminal state, so
        # the per-instrument completion rules describe only a run that reached
        # its last candle on its own.
        if not account_stopped:
            for run in runs:
                if run.pending is not None:
                    raise BacktestRunError(
                        f"{run.pending[0]} signal on the final candle has no next-open fill "
                        "and is unsupported"
                    )
                if run.position is not None:
                    raise BacktestRunError(
                        "toy tracer requires one completed market entry then market exit"
                    )
        if not trades:
            raise BacktestRunError(
                "toy tracer requires one completed market entry then market exit"
            )
    except BaseException as exc:
        primary_error = exc
        raise
    finally:
        try:
            for strategy in strategies.values():
                await strategy.bot_end()
        except BaseException:
            if primary_error is None:
                raise
    return _artifact(
        manifest,
        trades=trades,
        equity=equity,
        final_cash=ledger.cash,
        costs=ledger.snapshot().costs,
        liquidations=liquidations,
        account_stopped=account_stopped,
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
        # What the position risked when it opened, as one coherent triple. The
        # exit overwrites `quantity` and `entry_execution_price` with the round
        # trip's aggregates, which a scaling or partly closing position leaves
        # different from what it opened with; these three are never overwritten,
        # so pricing the opening stop against them measures the risk actually
        # taken. The stop is written even when null: "this position had no stated
        # risk" is an answer, and an omitted key would be indistinguishable from
        # a producer that never recorded stops at all.
        "initial_quantity": quantity,
        "initial_entry_price": fill.execution_price,
        "initial_stop_loss": stop_loss,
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


def _mark_candle(run, timestamp: datetime):
    """The candle the risk kernel marks this instrument against right now.

    An instrument that has no candle at this timestamp is not trading into it,
    so it contributes no new intrabar range: it marks flat at its last observed
    close, which is what carrying the last price forward means.
    """

    current = run.candles_by_time.get(timestamp)
    if current is not None:
        return current[1]
    if run.last_close is None:
        raise BacktestRunError(
            f"instrument {run.instrument.id} holds a position before its first candle"
        )
    close = run.last_close
    return Candle(
        open_time=timestamp,
        open=close,
        high=close,
        low=close,
        close=close,
        volume=0,
    )


def _apply_liquidation(
    spec, runs, ledger: AccountLedger, timestamp: datetime
) -> tuple[list[Any], bool, tuple[Any, ...]]:
    """Evaluate the risk kernel over every open position and execute its decision.

    The decision is account-wide, so it sees all exposure at once rather than
    one instrument at a time; under cross margin that is the difference between
    a correct and a meaningless answer. Returns the runs whose position the
    decision force-closed, whether the account-stopping breach ended the run, and
    the kernel's own record of each forced close for the run artifact.
    """

    exposed = [run for run in runs if run.position is not None]
    positions = tuple(
        RiskPosition(
            run.trade_record["trade_id"] if run.trade_record is not None else "toy-position",
            run.instrument.id,
            run.position.side,
            run.position.current_amount,
            run.position.leverage,
            run.position.current_average_price,
        )
        for run in exposed
    )
    # Two strategies may hold the same instrument, but the kernel marks an
    # instrument once, so the candle registry is keyed by instrument.
    marks: dict[str, Any] = {}
    for run in exposed:
        marks.setdefault(run.instrument.id, _mark_candle(run, timestamp))
    candles = tuple(
        InstrumentCandle(instrument_id, candle) for instrument_id, candle in marks.items()
    )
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
    # Keyed by position, not instrument: two strategies on one instrument hold
    # two independently liquidatable positions.
    exposed_by_position = {
        run.trade_record["trade_id"]: run for run in exposed if run.trade_record is not None
    }
    closed: list[Any] = []
    for event in decision.events:
        run = exposed_by_position.get(event.position_id)
        if run is None or run.trade_record is None:
            raise BacktestRunError("liquidation decision has no open trade record")
        _exit_position(
            run.instrument,
            event.liquidation_price,
            fill_time=timestamp,
            signal_time=timestamp,
            ledger=ledger,
            position=run.position,
            record=run.trade_record,
            exit_reason=ExitReason.LIQUIDATION,
        )
        closed.append(run)
    if decision.run_stopped:
        try:
            ledger.apply_account_stop()
        except SpecValidationError as exc:
            raise BacktestRunError(f"account stop failed: {exc}") from exc
    return closed, decision.run_stopped, decision.events


def _validate_callback_frame(
    value: Any,
    canonical: pd.DataFrame,
    callback: str,
) -> pd.DataFrame:
    if not isinstance(value, pd.DataFrame):
        raise BacktestRunError(f"{callback} must return a pandas DataFrame")
    if len(value) != len(canonical):
        raise BacktestRunError(f"{callback} must return exactly the published frame length")
    if not value.index.equals(canonical.index):
        raise BacktestRunError(f"{callback} must preserve the canonical DataFrame index")
    for field in _CANONICAL_CANDLE_FIELDS:
        if field not in value.columns or not value[field].equals(canonical[field]):
            raise BacktestRunError(f"{callback} must preserve canonical candle field {field}")
    return value.copy(deep=True)


def _signal(row: Mapping[str, Any], name: str) -> bool:
    value = row.get(name, False)
    if not is_bool(value):
        raise BacktestRunError(f"toy signal {name} must be a boolean when present")
    return bool(value)


def _build_manifest(
    spec, frames, inputs, strategy_fingerprint, schedule_fingerprints, series_reader=None
):
    return RunManifest(
        run_id=inputs.run_id,
        created_at=inputs.created_at,
        build_version=inputs.build_version,
        spec=spec,
        strategy_fingerprints={
            strategy.payload["id"]: strategy_fingerprint
            for strategy in sorted(spec.strategies, key=lambda declared: declared.payload["id"])
        },
        data_fingerprints={
            instrument_id: frame.fingerprint()
            for instrument_id, frame in sorted(frames.items())
        },
        funding_fingerprints={},
        schedule_fingerprints=schedule_fingerprints,
        series_fingerprints=(
            {} if series_reader is None else series_reader.fingerprints()
        ),
        seed=inputs.seed,
    )


def _cost_records(run_id: str, events: Sequence[Any]) -> list[dict[str, Any]]:
    """Project the run's cost ledger into the canonical cost dataset.

    The ledger identifies an application by what produced it, which is what
    keeps it from recording the same cost twice; the dataset needs an ordering
    key instead, so the events are read in the order the run applied them and
    numbered within the run that owns them.
    """

    ordered = sorted(events, key=lambda event: (event.timestamp, event.application_id))
    return [
        {
            "event_id": f"{run_id}:cost:{index:08d}",
            "timestamp": _timestamp(event.timestamp),
            "component": event.component.value,
            "amount": event.amount,
        }
        for index, event in enumerate(ordered)
    ]


def _liquidation_records(run_id: str, events: Sequence[Any]) -> list[dict[str, Any]]:
    """Project each forced close the risk kernel decided into its dataset."""

    return [
        {
            "event_id": f"{run_id}:liquidation:{index:08d}",
            "timestamp": _timestamp(event.timestamp),
            "position_id": event.position_id,
            "instrument_id": event.instrument_id,
        }
        for index, event in enumerate(events)
    ]


def _artifact(
    manifest,
    *,
    trades,
    equity,
    final_cash,
    costs,
    liquidations,
    account_stopped,
):
    spec = manifest.spec
    report: dict[str, Any] = {
        "run_id": manifest.run_id,
        "status": "account_stopped" if account_stopped else "completed",
        "tracer": "event-driven-toy-v1",
        "trade_count": len(trades),
        "initial_cash": spec.account.initial_cash,
        "final_cash": final_cash,
        "gross_profit": sum(trade["gross_pnl"] for trade in trades),
        "commission_total": sum(
            trade["entry_commission"] + trade["exit_commission"] for trade in trades
        ),
        "slippage_total": sum(
            trade["entry_slippage"] + trade["exit_slippage"] for trade in trades
        ),
        "funding_total": costs.funding_total,
        "net_profit": sum(trade["net_pnl"] for trade in trades),
    }
    # Every one of these streams was produced by this run, so each is present
    # even where it is empty: a run that paid no funding and liquidated nothing
    # is a different fact from a run whose ledger was never written down.
    artifact = RunArtifact(
        manifest,
        ArtifactDataset.present(trades),
        ArtifactDataset.present(equity),
        ArtifactDataset.present(_cost_records(manifest.run_id, costs.events)),
        ArtifactDataset.present(_liquidation_records(manifest.run_id, liquidations)),
    )
    return artifact, report


def _equity_record(event: EquityEvent) -> dict[str, Any]:
    """Persist one ledger equity observation as a canonical equity record.

    The close mark alone is not enough for a report: ``realized_equity`` is
    banked capital, which lets a report measure the decline the account actually
    took rather than the one its open marks implied.

    ``min_equity`` is recorded but currently uninformative on this path. The
    observation loop marks at closes only, so the ledger's worst-mark bound
    defaults to the close-marked equity and the two are always equal. That is the
    account's worst value under close-only marking, but it means a report reading
    it finds the intrabar drawdown equal to the mark-to-market one until this
    runner supplies candle extremes as worst marks — which changes what the
    account is worth at every observation, and is a decision about equity marking
    rather than about persisting a field.

    The ledger's upper bound, ``max_equity``, is deliberately left out: no
    registered report definition reads an upside excursion, and the equity record
    keys are closed, so a field nothing consumes would be a contract kept for
    nothing.
    """

    return {
        "timestamp": _timestamp(event.timestamp),
        "equity": event.equity,
        "min_equity": event.min_equity,
        "realized_equity": event.realized_equity,
    }


def _timestamp(value: datetime) -> str:
    return value.isoformat(timespec="microseconds").replace("+00:00", "Z")


__all__ = ["BacktestRunError", "BacktestRunInputs", "BacktestRunResult", "run_backtest"]
