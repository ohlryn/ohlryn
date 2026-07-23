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
from typing import Any

import pandas as pd
from pandas.api.types import is_bool

from ohlryn.backtest._validation import (
    SpecValidationError,
    _require_stable_key,
    require_utc_datetime,
)
from ohlryn.backtest.accounting import calculate_fill_cost
from ohlryn.backtest.artifacts import LocalRunArtifactStore, RunArtifact, RunManifest
from ohlryn.backtest.candles import Candle, CandleFrame
from ohlryn.backtest.execution import ExecutionStage, resolve_execution_stage_order
from ohlryn.backtest.local_data import load_local_candle_frame, parse_timeframe
from ohlryn.backtest.risk import InstrumentCandle, RiskPosition, evaluate_liquidation
from ohlryn.backtest.spec import BacktestSpec, MarginPolicy
from ohlryn.models.trade import PositionEffect, PositionSide, Trade
from ohlryn.strategy import (
    DiagnosticStatus,
    IStrategy,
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

_TOY_MAX_ABS_NUMBER = Decimal("1e50")
_TOY_MIN_POSITIVE_NUMBER = Decimal("1e-50")
_CANONICAL_CANDLE_FIELDS = (
    "open_time",
    "open",
    "high",
    "low",
    "close",
    "volume",
)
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


@dataclass(frozen=True, slots=True)
class BacktestRunResult:
    """Published artifact plus the exact loader-selected strategy class."""

    artifact: RunArtifact
    artifact_path: Path
    strategy_type: type[IStrategy]


def run_backtest(inputs: BacktestRunInputs) -> BacktestRunResult:
    """Run the explicitly configured narrow tracer and atomically publish its artifact."""

    if type(inputs) is not BacktestRunInputs:
        raise BacktestRunError("run_backtest requires exact BacktestRunInputs")
    spec = _load_spec(inputs.config_path)
    payload = _validate_supported_scope(spec, inputs.strategy_class_name)
    try:
        frame, timeframe_text = load_local_candle_frame(inputs.data_path)
    except SpecValidationError as exc:
        raise BacktestRunError(f"invalid local candle data: {exc}") from exc
    _validate_frame_numbers(frame)
    if frame.instrument_id != spec.instruments[0].id:
        raise BacktestRunError("local candle instrument_id must match the configured instrument")
    if timeframe_text != payload["timeframe"]:
        raise BacktestRunError(
            "local candle timeframe must match the configured strategy timeframe"
        )
    strategy_fingerprint = _attest_workspace_strategy_sources(inputs.workspace_path)
    strategy_type = _load_strategy_type(inputs)
    try:
        manifest = _build_manifest(spec, frame, inputs, strategy_fingerprint)
    except SpecValidationError as exc:
        raise BacktestRunError(f"invalid explicit run provenance: {exc}") from exc
    try:
        artifact = asyncio.run(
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
    return BacktestRunResult(artifact, artifact_path, strategy_type)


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


def _validate_supported_scope(spec: BacktestSpec, strategy_class_name: str) -> dict[str, Any]:
    # Keep the runtime import below the public backtest package initialization so
    # ohlryn.calendar remains independently importable while reusing BacktestSpec.
    from ohlryn.calendar import CalendarId, get_calendar

    if len(spec.strategies) != 1:
        raise BacktestRunError("toy causal bar-event tracer supports exactly one strategy")
    if len(spec.instruments) != 1:
        raise BacktestRunError("toy causal bar-event tracer supports exactly one instrument")
    if spec.account.margin.policy is not MarginPolicy.CASH:
        raise BacktestRunError("toy causal bar-event tracer supports only cash margin")
    if spec.account.margin.leverage != 1:
        raise BacktestRunError("toy cash margin leverage must be exactly 1")
    if spec.account.fx_conversion is not None:
        raise BacktestRunError(
            "external FX conversion application is unsupported by the toy tracer"
        )
    try:
        calendar = get_calendar(spec.calendar)
    except ValueError as exc:
        raise BacktestRunError(str(exc)) from exc
    if calendar.id is not CalendarId.ALWAYS_OPEN:
        raise BacktestRunError("toy causal bar-event tracer supports only the always_open calendar")
    if spec.cost_model.funding.enabled:
        raise BacktestRunError(
            "funding application is unsupported by the toy causal bar-event tracer"
        )
    _validate_operational_numbers(spec)
    payload = dict(spec.strategies[0].payload)
    allowed_fields = {
        "id",
        "class_name",
        "instrument_ids",
        "timeframe",
        "direction",
        "stake_amount",
    }
    unknown = sorted(set(payload) - allowed_fields)
    if unknown:
        raise BacktestRunError(f"unsupported strategy field for toy tracer: {unknown[0]}")
    missing = sorted(allowed_fields - set(payload))
    if missing:
        raise BacktestRunError(f"toy strategy config requires field: {missing[0]}")
    try:
        _require_stable_key(payload["id"], "strategy payload id")
    except SpecValidationError as exc:
        raise BacktestRunError(f"invalid toy strategy id: {exc}") from exc
    if payload["class_name"] != strategy_class_name:
        raise BacktestRunError("explicit strategy class must match config class_name")
    if tuple(payload["instrument_ids"]) != (spec.instruments[0].id,):
        raise BacktestRunError("toy strategy must reference exactly the configured instrument")
    if payload["direction"] != "long_only":
        raise BacktestRunError("toy causal bar-event tracer supports only long_only direction")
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
    if dict(spec.data) != {"format": "ohlryn-candle-frame-json-v1"}:
        raise BacktestRunError("toy tracer data must declare format ohlryn-candle-frame-json-v1")
    if dict(spec.workspace) != {"source": "external"}:
        raise BacktestRunError("toy tracer workspace must declare source external")
    if dict(spec.report) != {"format": "run-artifact-v1"}:
        raise BacktestRunError("toy tracer report must declare format run-artifact-v1")
    return payload


def _validate_operational_numbers(spec: BacktestSpec) -> None:
    _require_toy_number(spec.account.initial_cash, "account initial_cash")
    instrument = spec.instruments[0]
    for field_name in ("multiplier", "tick_size", "quantity_step"):
        _require_toy_number(
            getattr(instrument, field_name),
            f"instrument {field_name}",
            positive=True,
        )
    for field_name in ("commission", "slippage"):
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
    def __init__(self, cash: int | float) -> None:
        self.current_capital = cash
        self.position: Trade | None = None

    def get_capital(self, strategy_id: str | None = None) -> float:
        return float(self.current_capital)

    def has_position(self, pair: str) -> bool:
        return self.position is not None and self.position.pair == pair


class _DataProvider:
    """Point-in-time toy view: empty at start, then advanced only by ``set_prefix``.

    The toy lifecycle calls ``bot_start`` before any prefix, does not call a
    ``bot_loop_start`` extension, leaves one prefix stable across the three
    signal callbacks, and lets ``bot_end`` observe only the last exposed prefix.
    """

    def __init__(self, frame: CandleFrame) -> None:
        self.start_date: datetime | None = None
        self.end_date: datetime | None = None
        self.dataframes: dict[tuple[str, str], pd.DataFrame] = {}
        self._raw = _empty_callback_frame()
        self._analyzed: dict[tuple[str, str], pd.DataFrame] = {}
        self._active_key: tuple[str, str] | None = None

    def set_prefix(self, frame: CandleFrame, end: int, timeframe: str) -> pd.DataFrame:
        self._raw = pd.DataFrame(
            [_candle_row(candle) for candle in frame.candles[:end]],
            columns=_CANONICAL_CANDLE_FIELDS,
        )
        self.start_date = self._raw.iloc[0]["open_time"]
        self.end_date = self._raw.iloc[-1]["open_time"]
        self._active_key = (frame.instrument_id, timeframe)
        self.dataframes[self._active_key] = self._raw.copy(deep=True)
        self._analyzed[self._active_key] = self._raw.copy(deep=True)
        return self._raw.copy(deep=True)

    def set_analyzed(self, value: pd.DataFrame) -> None:
        if self._active_key is None:
            raise BacktestRunError("analyzed data cannot be published before a candle prefix")
        self._analyzed[self._active_key] = value.copy(deep=True)

    def load_ohlcv_data(self, pair: str, timeframe: str) -> pd.DataFrame:
        if self._active_key != (pair, timeframe):
            return _empty_callback_frame()
        return self._raw.copy(deep=True)

    def load_oi_data(self, pair: str, timeframe: str) -> pd.DataFrame:
        raise BacktestRunError("open-interest data is unsupported by the toy tracer")

    def load_taker_volume_data(self, pair: str, timeframe: str) -> pd.DataFrame:
        raise BacktestRunError("taker-volume data is unsupported by the toy tracer")

    def get_analyzed_dataframe(
        self, pair: str, timeframe: str, current_time: datetime | None = None
    ) -> pd.DataFrame:
        frame = self._analyzed.get((pair, timeframe))
        if frame is None:
            return _empty_callback_frame()
        if current_time is not None:
            frame = frame.loc[frame["open_time"] <= current_time]
        return frame.copy(deep=True)

    def get_latest_bar(self, pair: str, timeframe: str, current_time: datetime) -> Any:
        if self._active_key != (pair, timeframe):
            return None
        matches = self._raw.loc[self._raw["open_time"] <= current_time]
        return matches.iloc[-1].to_dict() if not matches.empty else None


def _empty_callback_frame() -> pd.DataFrame:
    return pd.DataFrame(columns=_CANONICAL_CANDLE_FIELDS)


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
) -> RunArtifact:
    """Execute bot_start, three signal callbacks per prefix, then bot_end cleanup."""
    instrument = spec.instruments[0]
    executor = _Executor(spec.account.initial_cash)
    provider = _DataProvider(frame)
    repository = _Repository()
    strategy = strategy_type(payload["timeframe"], executor, provider, repository)
    _validate_toy_strategy(strategy)
    strategy.strategy_id = payload["id"]
    resolve_execution_stage_order(
        [ExecutionStage.ENTRY, ExecutionStage.EXIT], spec.execution_policy
    )
    equity: list[dict[str, Any]] = []
    trade_record: dict[str, Any] | None = None
    pending: tuple[str, datetime] | None = None
    position: Trade | None = None
    primary_error: BaseException | None = None
    try:
        await strategy.bot_start()
        for index, candle in enumerate(frame.candles, start=1):
            if pending is not None:
                action, signal_time = pending
                pending = None
                if action == "entry":
                    position, trade_record = _enter_position(
                        spec, payload, instrument, candle, signal_time, executor
                    )
                    executor.position = position
                    await repository.save_trade(position)
                else:
                    if position is None or trade_record is None:
                        raise BacktestRunError("exit fill has no open position")
                    _exit_position(
                        spec, instrument, candle, signal_time, executor, position, trade_record
                    )
                    executor.position = None
                    position = None
            _evaluate_cash_risk(spec, instrument, candle, executor, position)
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
            enter = _signal(latest, "enter_long")
            exit_ = _signal(latest, "exit_long")
            if position is None and enter:
                if trade_record is not None:
                    raise BacktestRunError("a second entry cycle is unsupported by the toy tracer")
                pending = ("entry", candle.open_time)
            elif position is not None and exit_:
                pending = ("exit", candle.open_time)
            equity.append(
                {
                    "timestamp": _timestamp(candle.open_time),
                    "equity": _equity(
                        executor.current_capital,
                        position,
                        candle.close,
                        instrument.multiplier,
                    ),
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
        executor.current_capital,
    )


def _enter_position(spec, payload, instrument, candle, signal_time, executor):
    quantity = _quantity_for_stake(
        payload["stake_amount"],
        candle.open,
        instrument.multiplier,
        instrument.quantity_step,
    )
    fill = calculate_fill_cost(
        spec.cost_model,
        reference_price=candle.open,
        quantity=quantity,
        multiplier=instrument.multiplier,
        side=PositionSide.LONG,
        effect=PositionEffect.OPEN,
    )
    debit = fill.execution_notional + fill.commission
    if debit > executor.current_capital:
        raise BacktestRunError(
            "cash risk rejected entry: execution notional plus commission exceeds available cash"
        )
    executor.current_capital -= debit
    trade = Trade(
        pair=instrument.id,
        entry_date=candle.open_time,
        entry_price=fill.execution_price,
        side=PositionSide.LONG,
        stake_amount=payload["stake_amount"],
        amount=quantity,
        leverage=1,
        strategy_id=payload["id"],
    )
    return trade, {
        "strategy_id": payload["id"],
        "instrument_id": instrument.id,
        "side": "long",
        "quantity": quantity,
        "entry_signal_time": _timestamp(signal_time),
        "entry_time": _timestamp(candle.open_time),
        "entry_reference_price": candle.open,
        "entry_execution_price": fill.execution_price,
        "entry_commission": fill.commission,
        "entry_slippage": fill.slippage,
    }


def _quantity_for_stake(stake_amount, price, multiplier, quantity_step):
    try:
        quantity = Decimal(str(stake_amount)) / (Decimal(str(price)) * Decimal(str(multiplier)))
        step_units = quantity / Decimal(str(quantity_step))
    except (InvalidOperation, ZeroDivisionError) as exc:
        raise BacktestRunError("cash entry quantity calculation failed") from exc
    if step_units != step_units.to_integral_value():
        raise BacktestRunError(
            "cash entry quantity derived from stake_amount must align with instrument quantity_step"
        )
    return float(quantity)


def _exit_position(spec, instrument, candle, signal_time, executor, position, record):
    fill = calculate_fill_cost(
        spec.cost_model,
        reference_price=candle.open,
        quantity=position.amount,
        multiplier=instrument.multiplier,
        side=PositionSide.LONG,
        effect=PositionEffect.CLOSE,
    )
    position.exit_date = candle.open_time
    position.exit_price = fill.execution_price
    position.is_open = False
    gross = (fill.execution_price - position.entry_price) * position.amount * instrument.multiplier
    pnl = gross - record["entry_commission"] - fill.commission
    executor.current_capital = spec.account.initial_cash + pnl
    position.pnl = pnl
    record.update(
        {
            "exit_signal_time": _timestamp(signal_time),
            "exit_time": _timestamp(candle.open_time),
            "exit_reference_price": candle.open,
            "exit_execution_price": fill.execution_price,
            "exit_commission": fill.commission,
            "exit_slippage": fill.slippage,
            "gross_pnl": gross,
            "net_pnl": pnl,
        }
    )


def _evaluate_cash_risk(spec, instrument, candle, executor, position):
    positions = ()
    candles = ()
    if position is not None:
        positions = (
            RiskPosition(
                "toy-position",
                instrument.id,
                PositionSide.LONG,
                position.amount,
                1,
                position.entry_price,
            ),
        )
        candles = (InstrumentCandle(instrument.id, candle),)
    decision = evaluate_liquidation(
        account=spec.account,
        instruments=spec.instruments,
        positions=positions,
        candles=candles,
        mark_policy=spec.mark_policy,
        liquidation_policy=spec.liquidation_policy,
        current_cash=executor.current_capital,
    )
    if decision.events or decision.run_stopped:
        raise BacktestRunError("cash risk kernel rejected the toy position")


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


def _artifact(manifest, trade, equity, final_cash):
    spec = manifest.spec
    report = {
        "run_id": manifest.run_id,
        "status": "completed",
        "tracer": "event-driven-toy-v1",
        "trade_count": 1,
        "initial_cash": spec.account.initial_cash,
        "final_cash": final_cash,
        "gross_profit": trade["gross_pnl"],
        "commission_total": trade["entry_commission"] + trade["exit_commission"],
        "slippage_total": trade["entry_slippage"] + trade["exit_slippage"],
        "net_profit": trade["net_pnl"],
    }
    return RunArtifact(manifest, report, [trade], equity)


def _candle_row(candle: Candle) -> dict[str, Any]:
    return {
        "open_time": candle.open_time,
        "open": candle.open,
        "high": candle.high,
        "low": candle.low,
        "close": candle.close,
        "volume": candle.volume,
    }


def _timestamp(value: datetime) -> str:
    return value.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _equity(cash, position, close, multiplier):
    return cash if position is None else cash + position.amount * close * multiplier


__all__ = ["BacktestRunError", "BacktestRunInputs", "BacktestRunResult", "run_backtest"]
