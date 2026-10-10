"""Versioned Python backtest continuation, separate from end-of-data valuation.

Checkpoints are JSON data, never pickled executable objects. Producer identity is
supplied by the caller; constructing the composite build fingerprint and publishing
reference generations belongs to the host adapter.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import math
import time
from collections.abc import Mapping
from dataclasses import dataclass, fields, is_dataclass
from datetime import datetime, timedelta
from enum import Enum
from typing import Any

import pandas as pd

from ohlryn.backtest import accounting, ledger, spec
from ohlryn.backtest.engine import numbers
from ohlryn.backtest.engine.market import MarketType
from ohlryn.models import trade
from ohlryn.warmup import resolve_warmup_budget

logger = logging.getLogger(__name__)


# Only engine-owned value types may be decoded. No imports or callable names
# supplied by a checkpoint are executed.
_TYPES = {
    f"{cls.__module__}.{cls.__name__}": cls
    for module in (accounting, ledger, spec, trade, numbers)
    for cls in vars(module).values()
    if isinstance(cls, type) and (is_dataclass(cls) or issubclass(cls, Enum))
}
_TYPES[f"{MarketType.__module__}.{MarketType.__name__}"] = MarketType


class CheckpointError(ValueError):
    """A checkpoint cannot be used; a fresh full run may still succeed."""


class CheckpointDataError(ValueError):
    """Input completeness failed even for full execution; publish nothing."""


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(value: Any) -> str:
    return hashlib.sha256(_json(value).encode()).hexdigest()


# Ledger attributes a checkpoint does not carry: the cost ledger is saved on its
# own, and the rest is configuration the ledger is rebuilt with -- cost models,
# the FX rate book and the routes it declares -- rather than state.
_LEDGER_NOT_STATE = frozenset(
    {"_cost_ledger", "_position_cost_models", "_fx_book", "_declared_fx_routes"}
)

# Strategy totals are derived from the canonical fills and costs after restore.
# Keeping them out of the wire state preserves existing checkpoint identity.
_EXECUTOR_NOT_STATE = frozenset(
    {"repository", "_ledger", "_strategy_cost_models", "_strategy_realized", "_strategy_costs"}
)


def _durable(value: Any) -> Any:
    if value is None or type(value) in (str, bool, int):
        return value
    if type(value) is float and math.isfinite(value):
        return value
    if type(value) is list:
        return [_durable(item) for item in value]
    if type(value) is dict and all(type(key) is str for key in value):
        return {key: _durable(item) for key, item in value.items()}
    raise CheckpointError("strategy_state_not_json")


def _encode(value: Any) -> Any:
    if isinstance(value, Enum):
        return {"type": type(value).__module__ + "." + type(value).__name__, "enum": value.value}
    if value is None or type(value) in (str, int, bool, float):
        return _durable(value)
    if isinstance(value, datetime):
        return {"datetime": value.isoformat()}
    if isinstance(value, timedelta):
        return {"timedelta": value.total_seconds()}
    if isinstance(value, Mapping):
        return {"mapping": [[_encode(k), _encode(v)] for k, v in value.items()]}
    if isinstance(value, (tuple, list)):
        return {"tuple" if isinstance(value, tuple) else "list": [_encode(v) for v in value]}
    name = type(value).__module__ + "." + type(value).__name__
    if name in _TYPES and is_dataclass(value):
        return {
            "type": name,
            "fields": {
                f.name: _encode(getattr(value, f.name))
                for f in fields(value)
                if not (
                    (
                        isinstance(value, spec.InstrumentSpec)
                        and f.name in {"quantity_step", "min_quantity", "min_notional"}
                        or isinstance(value, trade.Order)
                        and f.name == "reference_price"
                    )
                    and getattr(value, f.name) is None
                )
            },
        }
    raise CheckpointError(f"unsupported_engine_state:{name}")


def _decode(value: Any) -> Any:
    if not isinstance(value, dict):
        return _durable(value)
    if set(value) == {"datetime"}:
        return datetime.fromisoformat(value["datetime"])
    if set(value) == {"timedelta"}:
        return timedelta(seconds=value["timedelta"])
    if set(value) == {"mapping"}:
        return {_decode(k): _decode(v) for k, v in value["mapping"]}
    if set(value) == {"tuple"}:
        return tuple(_decode(v) for v in value["tuple"])
    if set(value) == {"list"}:
        return [_decode(v) for v in value["list"]]
    cls = _TYPES.get(value.get("type", ""))
    if cls is not None and set(value) == {"type", "enum"} and issubclass(cls, Enum):
        return cls(value["enum"])
    if cls is not None and set(value) == {"type", "fields"} and is_dataclass(cls):
        saved_fields = dict(value["fields"])
        if cls is spec.InstrumentSpec:
            for key in ("quantity_step", "min_quantity", "min_notional"):
                saved_fields.setdefault(key, None)
        if cls is trade.Order:
            saved_fields.setdefault("reference_price", None)
        if set(saved_fields) != {f.name for f in fields(cls)}:
            raise CheckpointError("engine_state_fields")
        decoded = {key: _decode(item) for key, item in saved_fields.items()}
        result = cls(**{f.name: decoded[f.name] for f in fields(cls) if f.init})
        if cls is trade.Trade:
            # Trade's fresh-position initializer resets fields when id is None.
            for key, item in decoded.items():
                setattr(result, key, item)
        return result
    raise CheckpointError("engine_state_type")


@dataclass(frozen=True)
class ProcessedEventCursor:
    """All stages/pairs of one union-timeline candle have completed.

    The ordinal and ordered participant list disambiguate a timestamp; partial
    funding/pair/stage checkpoints are deliberately not legal in schema v1.
    """

    timestamp: str
    ordinal: int
    participants: tuple[tuple[str, str, str], ...]
    phase: str = "after_equity_before_terminal_valuation"


@dataclass(frozen=True)
class BacktestCheckpoint:
    """Opaque continuation payload; persist via to_dict/from_dict only."""

    payload_json: str

    def to_dict(self) -> dict[str, Any]:
        return json.loads(self.payload_json)

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> BacktestCheckpoint:
        # Compatibility and integrity are checked by the runner, so even an old
        # schema can be handed back and cause safe full fallback.
        return cls(_json(dict(value)))

    @property
    def processed_event_cursor(self) -> ProcessedEventCursor:
        cursor = self.to_dict()["processed_event_cursor"]
        return ProcessedEventCursor(
            cursor["timestamp"],
            cursor["ordinal"],
            tuple(tuple(v) for v in cursor["participants"]),
            cursor["phase"],
        )


@dataclass(frozen=True)
class CheckpointRunResult:
    trades: list[trade.Trade]
    equity: pd.DataFrame
    checkpoint: BacktestCheckpoint | None
    mode: str
    reason: str
    active_events: int
    warmup_events: int
    warmup: tuple[dict[str, Any], ...]
    elapsed_seconds: float
    flat_point: dict[str, Any] | None = None


class FlatPointObserver:
    """The last bar a run could be restarted from and replay the rest unchanged.

    A restart from bar T opens with T as its first instant, which it does not
    process, and its next bar reads no signal from T: the loop never treats a
    run's first instant as a previous candle. So T qualifies only when the run
    held no position after T and after the next bar every strategy acts on,
    with nothing filled between them -- the bar the restart treats differently
    is then one where nothing happened. Its equity, all realized, is the
    restart's cash. Whether the strategy objects themselves carry nothing a
    fresh one lacks is not knowable here; the reference's own audit checks that.

    Resting orders are not part of the test. With no position the loop asks a
    grid strategy for its ladder again on the pair's next candle rather than
    carrying the one it last computed.
    """

    def __init__(self, engine):
        self._runs = [
            [(pair, run.strategy_id or f"strategy_{index}") for pair in run.pairs]
            for index, run in enumerate(engine.strategy_runs)
        ]
        # (bar, equity, closed trades) of the last bar that ended flat.
        self._candidate: tuple[pd.Timestamp, float, int] | None = None
        self.timestamp: pd.Timestamp | None = None
        self.equity: float | None = None

    def observe(self, engine, current_time, index, valid) -> None:
        """Called once the event at ``current_time`` has marked equity."""
        if engine.executor.get_all_positions():
            return
        # A funding settlement or another timeframe's candle is not a boundary
        # of the bars every strategy acts on.
        if not all(any(key in valid and valid[key][index] for key in keys) for keys in self._runs):
            return
        # Any position opened since the candidate has closed by now, and left a
        # trade behind.
        closed = len(engine.repository.trades)
        if self._candidate is not None and self._candidate[2] == closed:
            self.timestamp, self.equity = self._candidate[:2]
        moment = pd.Timestamp(current_time)
        # With nothing open the mark is the realized balance.
        self._candidate = (
            moment.tz_localize("UTC") if moment.tzinfo is None else moment,
            float(engine.executor.equity_curve[-1]["equity"]),
            closed,
        )

    def point(self) -> dict[str, Any] | None:
        if self.timestamp is None:
            return None
        return {"timestamp": self.timestamp.isoformat(), "equity": self.equity}


def _identity(engine) -> str:
    arguments = engine._constructor_arguments
    values = {
        key: value
        for key, value in arguments.items()
        if key not in {"end_date", "data_dir", "data_provider", "risk_manager", "strategy_runs"}
        # ``None`` and an empty mapping both mean "use the run-level cost
        # model".  Keep that existing execution identity stable while still
        # fingerprinting real per-strategy overrides.
        and not (key == "strategy_cost_models" and not value)
    }
    values["runs"] = [
        {
            **{f.name: getattr(run, f.name) for f in fields(run) if f.name != "strategy_cls"},
            "class": run.strategy_cls.__module__ + "." + run.strategy_cls.__qualname__,
            "state_version": run.strategy_cls.checkpoint_state_version,
        }
        for run in engine.strategy_runs
    ]
    values["schedules"] = [s.param_schedule for s in engine.strategies]
    return _digest(_encode(values))


def _frame_digest(frame: pd.DataFrame, through: pd.Timestamp) -> dict[str, Any]:
    dates = pd.to_datetime(frame["date"], utc=True)
    prefix = frame.loc[dates <= through].copy()
    # Index labels from source readers have no simulation meaning.
    prefix.index = pd.RangeIndex(len(prefix))
    return {
        "columns": list(prefix.columns),
        "hash": hashlib.sha256(
            pd.util.hash_pandas_object(prefix, index=False).values.tobytes()
        ).hexdigest(),
        "rows": len(prefix),
        "first": None
        if prefix.empty
        else pd.to_datetime(prefix["date"], utc=True).iloc[0].isoformat(),
        "last": None
        if prefix.empty
        else pd.to_datetime(prefix["date"], utc=True).iloc[-1].isoformat(),
    }


class _WarmupOnly:
    def __getattr__(self, name):
        raise CheckpointError(f"warmup_side_effect:{name}")


def _attested_gaps(
    source_gaps,
) -> dict[tuple[str, str], tuple[tuple[pd.Timestamp, pd.Timestamp], ...]]:
    def instant(value) -> pd.Timestamp:
        moment = pd.Timestamp(value)
        return moment.tz_localize("UTC") if moment.tzinfo is None else moment.tz_convert("UTC")

    return {
        (pair, timeframe): tuple((instant(start), instant(end)) for start, end in spans)
        for (pair, timeframe), spans in (source_gaps or {}).items()
    }


class CheckpointSession:
    def __init__(
        self, engine, producer, generation, checkpoint, expected_generation, source_gaps=None
    ):
        self.engine = engine
        # (pair, timeframe) -> inclusive open-time spans the venue itself never
        # published. Only these may be missing from a series a checkpoint covers.
        self.source_gaps = _attested_gaps(source_gaps)
        self.producer = producer
        self.generation = generation
        self.identity = _identity(engine)
        self.saved = None
        self.created = None
        self.active_events = 0
        self.warmup_events = 0
        self.warmup = []
        self.raw_frames = {}
        self.analyzed_frames = {}
        self.reason = "fresh"
        self.supported = engine.risk_manager is None and all(
            type(s.checkpoint_state_version) is int and s.checkpoint_state_version > 0
            for s in engine.strategies
        )
        if checkpoint is not None:
            if not self.supported:
                raise CheckpointError("strategy_or_risk_state_unsupported")
            saved = (
                checkpoint.to_dict()
                if isinstance(checkpoint, BacktestCheckpoint)
                else dict(checkpoint)
            )
            if saved.get("producer_fingerprint") != producer:
                raise CheckpointError("producer_mismatch")
            if saved.get("identity") != self.identity:
                raise CheckpointError("identity_mismatch")
            if not expected_generation or saved.get("generation_id") != expected_generation:
                raise CheckpointError("generation_mismatch")
            unsigned = {k: v for k, v in saved.items() if k != "checksum"}
            if saved.get("checksum") != _digest(unsigned):
                raise CheckpointError("checkpoint_corrupt")
            self.saved = saved
            self.reason = "compatible_checkpoint"

    def decline(self, reason):
        """This fresh run goes ahead without producing a checkpoint."""
        logger.warning("backtest checkpoint declined reason=%s", reason)
        self.reason = f"checkpoint_declined:{reason}"
        self.warmup_events = 0
        self.warmup = []
        self.raw_frames = {}

    def prepare_frames(self):
        from ohlryn.backtest.engine.data import filter_calendar_overlaps
        from ohlryn.calendar import get_calendar
        from ohlryn.data import parse_timeframe

        engine = self.engine
        through = (
            pd.Timestamp(self.saved["processed_event_cursor"]["timestamp"]) if self.saved else None
        )
        for i, run in enumerate(engine.strategy_runs):
            sid = run.strategy_id or f"strategy_{i}"
            budget = resolve_warmup_budget(
                run.timeframe, run.informative_timeframes, run.required_history_bars
            )
            for pair in run.pairs:
                strategy = engine.strategy_map[(pair, sid)]
                for timeframe, target in budget.items():
                    frame = strategy.dp.load_ohlcv_data(pair, timeframe)
                    key = _json([pair, sid, timeframe])
                    self.raw_frames[key] = frame.copy()
                    dates = pd.to_datetime(frame["date"], utc=True)
                    if dates.empty or not dates.is_monotonic_increasing or dates.duplicated().any():
                        raise CheckpointDataError(f"invalid_candle_series:{key}")
                    expected = pd.DataFrame(
                        {
                            "date": pd.date_range(
                                dates.iloc[0], dates.iloc[-1], freq=parse_timeframe(timeframe)
                            )
                        }
                    )
                    calendar = engine.strategy_session_map[(pair, sid)]
                    if calendar != "always_open":
                        expected = filter_calendar_overlaps(
                            expected,
                            get_calendar(calendar),
                            parse_timeframe(timeframe),
                            open_time_column="date",
                        )
                    # A hole the venue attested is the same hole on every run
                    # over this data, and the evidence digests pin the data, so
                    # a resume steps over it as the full run does. Any other
                    # hole may be ours, and a checkpoint would carry it forward.
                    attested = self.source_gaps.get((pair, timeframe), ())
                    grid, present = set(expected["date"]), set(dates)
                    if present - grid or any(
                        not any(start <= moment <= end for start, end in attested)
                        for moment in grid - present
                    ):
                        raise CheckpointDataError(f"internal_candle_gap:{key}")
                    boundary = through if through is not None else pd.Timestamp(engine.start_date)
                    if boundary.tzinfo is None:
                        boundary = boundary.tz_localize("UTC")
                    history = dates[dates <= boundary] if self.saved else dates[dates < boundary]
                    self.warmup_events += len(history)
                    history = history.tail(target)
                    self.warmup.append(
                        {
                            "pair": pair,
                            "strategy_id": sid,
                            "timeframe": timeframe,
                            "target_bars": target,
                            "available_bars": len(history),
                            "first": history.iloc[0].isoformat() if len(history) else None,
                            "last": history.iloc[-1].isoformat() if len(history) else None,
                            "shortfall_reason": "leading_shortfall"
                            if len(history) < target
                            else None,
                        }
                    )

    async def analyze(self, strategy, pair, frame):
        from ohlryn.strategy import analyze_signals

        if not self.saved:
            return await analyze_signals(strategy, pair, frame)
        executor, repository, risk = strategy.executor, strategy.repository, strategy.risk_manager
        strategy.executor = strategy.repository = strategy.risk_manager = _WarmupOnly()
        try:
            return await analyze_signals(strategy, pair, frame)
        except Exception as exc:
            raise CheckpointError(f"warmup_restore_failed:{exc}") from exc
        finally:
            strategy.executor, strategy.repository, strategy.risk_manager = (
                executor,
                repository,
                risk,
            )

    def evidence(self, through):
        through = pd.Timestamp(through)
        if through.tzinfo is None:
            through = through.tz_localize("UTC")
        raw = {k: _frame_digest(v, through) for k, v in self.raw_frames.items()}
        analyzed = {k: _frame_digest(v, through) for k, v in self.analyzed_frames.items()}
        funding = {}
        funded_pairs = {
            pair for pair in self.engine.pairs if self.engine.applies_funding_fee and ":" in pair
        }
        funded_pairs.update(
            key[0]
            for key in self.engine.data_provider.dataframes
            if len(key) == 3 and key[2] == "funding_rate"
        )
        if self.saved:
            funded_pairs.update(self.saved["evidence"]["funding"])
        for pair in sorted(funded_pairs):
            frame = self.engine.data_provider.load_funding_rate(pair)
            funding[pair] = _frame_digest(frame, through)
        return {"candles": raw, "funding": funding, "analyzed": analyzed}

    def cursor(self, timestamps, index):
        timestamp = pd.Timestamp(timestamps[index])
        if timestamp.tzinfo is None:
            timestamp = timestamp.tz_localize("UTC")
        participants = sorted(
            (pair, sid, strategy.timeframe)
            for (pair, sid), strategy in self.engine.strategy_map.items()
            if timestamp
            in set(
                pd.to_datetime(
                    self.raw_frames[_json([pair, sid, strategy.timeframe])]["date"], utc=True
                )
            )
        )
        return {
            "timestamp": timestamp.isoformat(),
            "ordinal": index,
            "participants": participants,
            "phase": "after_equity_before_terminal_valuation",
        }

    def restore(self, timestamps, select_schedule=None):
        if not self.saved:
            return None
        saved = self.saved
        cursor = saved["processed_event_cursor"]
        index = cursor["ordinal"]
        if type(index) is not int or not 0 <= index < len(timestamps):
            raise CheckpointError("cursor_mismatch")
        if _json(self.cursor(timestamps, index)) != _json(cursor):
            raise CheckpointError("cursor_mismatch")
        evidence = self.evidence(cursor["timestamp"])
        if evidence != saved["evidence"]:
            raise CheckpointError("data_or_indicator_revision")
        # A source considered ended before the old cursor may become active in
        # appended data. Its prior pair_inactive liquidation is then invalid.
        for key, old in saved["evidence"]["candles"].items():
            dates = pd.to_datetime(self.raw_frames[key]["date"], utc=True)
            if (
                old["last"]
                and pd.Timestamp(old["last"]) < pd.Timestamp(cursor["timestamp"]) < dates.iloc[-1]
            ):
                raise CheckpointError("cohort_revision")
        if select_schedule is not None and index > 0:
            # Select caches first; declared durable state may itself contain a
            # scheduled parameter mutated by an active strategy callback.
            select_schedule(timestamps[index])
        self._restore_state(saved["state"])
        return index

    def _state(self):
        engine = self.engine
        declared = {(pair, tf) for pair, _, tf in map(json.loads, self.raw_frames)}
        for strategy in engine.strategies:
            if not strategy.dp._raw_keys <= declared:
                raise CheckpointError("undeclared_candle_input")
        if any(
            len(key) == 3 and key[2] != "funding_rate" for key in engine.data_provider.dataframes
        ):
            raise CheckpointError("auxiliary_series_not_checkpointed")
        executor = {k: v for k, v in vars(engine.executor).items() if k not in _EXECUTOR_NOT_STATE}
        book = {
            k: v for k, v in vars(engine.executor._ledger).items() if k not in _LEDGER_NOT_STATE
        }
        return {
            "executor": _encode(executor),
            "ledger": _encode(book),
            "costs": _encode(engine.executor._ledger._cost_ledger._events_by_application_id),
            "trades": _encode(engine.repository.trades),
            "repository": _durable(engine.repository._kv_store),
            "strategies": [
                {
                    "version": s.checkpoint_state_version,
                    "durable": _durable(s.export_backtest_state()),
                    "grid": _encode(s._grid_cache_entries),
                    "market_time": _encode(s.dp._market_time),
                }
                for s in engine.strategies
            ],
        }

    def _restore_state(self, state):
        engine = self.engine
        decoded = _decode(state["executor"])
        current = set(vars(engine.executor)) - _EXECUTOR_NOT_STATE
        if set(decoded) != current:
            raise CheckpointError("executor_state_fields")
        book = _decode(state["ledger"])
        if set(book) != set(vars(engine.executor._ledger)) - _LEDGER_NOT_STATE:
            raise CheckpointError("ledger_state_fields")
        vars(engine.executor).update(decoded)
        vars(engine.executor._ledger).update(book)
        engine.executor._ledger._position_cost_models = {
            position_id: engine.executor.cost_model_for(
                key[1] if isinstance(key, tuple) and len(key) == 2 else None
            )
            for key, position_id in engine.executor._ledger_ids.items()
        }
        engine.executor._ledger._cost_ledger._events_by_application_id = _decode(state["costs"])
        engine.executor._restore_strategy_totals()
        engine.repository.trades = _decode(state["trades"])
        engine.repository._kv_store = _durable(state["repository"])
        for strategy, saved in zip(engine.strategies, state["strategies"], strict=True):
            if saved["version"] != strategy.checkpoint_state_version:
                raise CheckpointError("strategy_state_version")
            strategy.restore_backtest_state(_durable(saved["durable"]))
            strategy._grid_cache_entries = _decode(saved["grid"])
            strategy.dp._market_time = _decode(saved["market_time"])

    def capture(self, timestamps):
        if not self.supported or not timestamps:
            self.reason = "strategy_or_risk_state_unsupported"
            return
        try:
            state = self._state()
        except Exception as exc:
            self.reason = f"checkpoint_unavailable:{type(exc).__name__}"
            return
        cursor = self.cursor(timestamps, len(timestamps) - 1)
        payload = {
            "producer_fingerprint": self.producer,
            "identity": self.identity,
            "generation_id": self.generation,
            "processed_event_cursor": cursor,
            "processed_through": cursor["timestamp"],
            "evidence": self.evidence(cursor["timestamp"]),
            "state": state,
        }
        payload["checksum"] = _digest(payload)
        self.created = BacktestCheckpoint.from_dict(payload)


async def run_checkpointed_async(
    engine,
    *,
    producer_fingerprint,
    generation_id,
    checkpoint=None,
    expected_generation_id=None,
    source_gaps=None,
):
    """Attempt resume, rebuilding a fresh engine on validation/restore failure.

    ``producer_fingerprint`` is the only thing that says whether a checkpoint
    was made by this code, so it must name the engine and strategy code that
    ran -- both reference producers put the engine version into it. A
    checkpoint from any other producer falls back to a full run.

    ``source_gaps`` maps ``(pair, timeframe)`` to the inclusive open-time spans
    a caller has confirmed the venue never published. A series missing any
    other candle between its first and last still runs, but without a
    checkpoint. The spans are not part of the checkpoint or its identity: they
    decide only whether one may be made, and what the run did with the data is
    pinned by the evidence digests, which a filled or revised hole changes.

    Exceptions during active simulation propagate; callers must preserve their
    previous successful publication. No file or external write occurs here.
    """
    for value in (producer_fingerprint, generation_id):
        if type(value) is not str or not value.strip():
            raise ValueError("producer_fingerprint and generation_id must be non-empty strings")
    if getattr(engine, "_has_run", False):
        raise ValueError("checkpoint execution requires a fresh engine")
    started = time.monotonic()
    fresh = None
    fallback_reason = None
    try:
        try:
            session = CheckpointSession(
                engine,
                producer_fingerprint,
                generation_id,
                checkpoint,
                expected_generation_id,
                source_gaps,
            )
        except Exception as exc:
            if checkpoint is None:
                raise
            raise CheckpointError(str(exc)) from exc
        if session.saved:
            try:
                fresh = copy.deepcopy(engine._constructor_arguments)
            except Exception as exc:
                raise CheckpointError("source_cannot_prepare_fresh_fallback") from exc
        flat_points = FlatPointObserver(engine)
        trades, equity = await engine.run_async(
            _checkpoint_session=session, _flat_points=flat_points
        )
    except (CheckpointError, CheckpointDataError) as exc:
        if checkpoint is None:
            raise
        fallback_reason = str(exc)
        logger.warning("backtest fallback_full reason=%s", fallback_reason)
        if getattr(engine, "_has_run", False):
            engine.__init__(**fresh)
        session = CheckpointSession(
            engine, producer_fingerprint, generation_id, None, None, source_gaps
        )
        flat_points = FlatPointObserver(engine)
        trades, equity = await engine.run_async(
            _checkpoint_session=session, _flat_points=flat_points
        )
    logger.info(
        "backtest mode=%s reason=%s active_events=%s warmup_events=%s elapsed_seconds=%.3f",
        "fallback_full" if fallback_reason else ("resume" if session.saved else "full"),
        fallback_reason or session.reason,
        session.active_events,
        session.warmup_events,
        time.monotonic() - started,
    )
    return CheckpointRunResult(
        trades,
        equity,
        session.created,
        "fallback_full" if fallback_reason else ("resume" if session.saved else "full"),
        fallback_reason or session.reason,
        session.active_events,
        session.warmup_events,
        tuple(session.warmup),
        time.monotonic() - started,
        flat_points.point(),
    )
