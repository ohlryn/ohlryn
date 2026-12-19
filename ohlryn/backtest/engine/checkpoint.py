"""Versioned Python backtest continuation, separate from end-of-data valuation.

Checkpoints contain closed value data, never pickled executable objects. JSON
interoperability remains available while native snapshots use private binary
files. Producer identity is supplied by the caller; constructing the composite
build fingerprint and publishing reference generations belongs to the host adapter.
"""

from __future__ import annotations

import copy
import datetime as dt
import gc
import hashlib
import json
import logging
import math
import time
from bisect import bisect_right
from collections.abc import Mapping
from dataclasses import FrozenInstanceError, dataclass, fields, is_dataclass
from datetime import datetime, timedelta
from enum import Enum
from typing import Any

import numpy as np
import pandas as pd

from ohlryn.backtest import accounting, ledger, spec
from ohlryn.backtest.engine import numbers
from ohlryn.backtest.engine.market import MarketType
from ohlryn.models import trade
from ohlryn.signal_inputs import signal_payload
from ohlryn.strategy.portfolio import _RUN_ATTESTS_INPUTS, PortfolioTarget, target_document_key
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


def _payload_digest(value: Any) -> str:
    """The existing checksum, without a second complete UTF-8 copy."""
    digest = hashlib.sha256()
    # Keep the C encoder's throughput; only the UTF-8 copy is bounded.
    contents = _json(value)
    for offset in range(0, len(contents), 65536):
        digest.update(contents[offset : offset + 65536].encode())
    return digest.hexdigest()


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


# Numpy scalars a strategy computing with pandas leaves in engine state, trades
# and the repository. Each is saved as its Python value, which holds it exactly,
# and restored as the same numpy type rather than as that Python value: the two
# can differ in what follows, as 1.0 / np.float64(0) is inf where 1.0 / 0.0
# raises. A non-finite float is refused as a Python float is. Matched by type,
# not layout: a long double may share float64's layout, yet it is not a float64.
_NUMPY_SCALARS = {
    cls.__name__: cls
    for cls in (
        np.bool_,
        np.int8,
        np.int16,
        np.int32,
        np.int64,
        np.uint8,
        np.uint16,
        np.uint32,
        np.uint64,
        np.float16,
        np.float32,
        np.float64,
    )
}
_NUMPY_TAG = frozenset({"numpy", "value"})


def _numpy(value: np.generic) -> dict[str, Any]:
    name = type(value).__name__
    if _NUMPY_SCALARS.get(name) is not type(value):
        raise CheckpointError(f"unsupported_engine_state:numpy.{name}")
    return {"numpy": name, "value": _durable(value.item())}


def _from_numpy(value: dict[str, Any]) -> np.generic:
    cls = _NUMPY_SCALARS.get(value["numpy"])
    if cls is None:
        raise CheckpointError("engine_state_type")
    return cls(value["value"])


def _durable(value: Any, *, restore: bool = False) -> Any:
    """The repository's JSON values, with numpy scalars tagged; ``restore`` reads them back."""
    if value is None or type(value) in (str, bool, int):
        return value
    if type(value) is float and math.isfinite(value):
        return value
    if isinstance(value, np.generic) and not restore:
        return _numpy(value)
    if type(value) is list:
        return [_durable(item, restore=restore) for item in value]
    if type(value) is dict and all(type(key) is str for key in value):
        if set(value) == _NUMPY_TAG:
            if restore:
                return _from_numpy(value)
            # A document of this shape would read back as a number.
            raise CheckpointError("repository_state_not_json")
        return {key: _durable(item, restore=restore) for key, item in value.items()}
    raise CheckpointError("repository_state_not_json")


# Attributes the engine sets on a strategy or reads from it, which are therefore
# not the strategy's own state. Services are injected into every run, grid
# ladders and the data view's clock travel in the checkpoint, and the parameter
# keys are fixed at construction. The portfolio attributes cache what the
# repository already holds: the admitted target is rebuilt from its document on
# restore, and the rest is per-call or re-derived by prepare_portfolio_target
# when absent, as in a restarted live process.
_FRAMEWORK_ATTRIBUTES = frozenset(
    {
        "executor",
        "dp",
        "repository",
        "_grid_cache_entries",
        "_configured_parameter_keys",
        "portfolio_snapshot",
        "_portfolio_kept",
        "_portfolio_keep_signal",
        "_candle_portfolio_cache",
        _RUN_ATTESTS_INPUTS,
    }
)


class _Opaque(Exception):
    """A value with no data form to compare by."""


def _canonical(value: Any) -> Any:
    """A JSON form two values share exactly when they hold the same data.

    Strict on purpose: 1, 1.0 and True differ, as do a list and a tuple and two
    orders of one dict, since a strategy may act on any of those differences.
    Anything that is not plain data -- a callable, a client, an arbitrary
    object -- has no such form and raises ``_Opaque``.
    """
    kind = type(value)
    if value is None or kind in (str, bool, int):
        return value
    if kind is float:
        return ["float", value.hex()]
    if isinstance(value, Enum):
        return ["enum", f"{kind.__module__}.{kind.__qualname__}", _canonical(value.value)]
    if isinstance(value, (dt.date, dt.time)):
        return ["time", kind.__qualname__, value.isoformat()]
    if isinstance(value, timedelta):
        return ["timedelta", value.days, value.seconds, value.microseconds]
    if isinstance(value, Mapping):
        return ["mapping", [[_canonical(k), _canonical(v)] for k, v in value.items()]]
    if isinstance(value, (list, tuple)):
        return ["list" if isinstance(value, list) else "tuple", [_canonical(v) for v in value]]
    if isinstance(value, (set, frozenset)):
        return ["set", sorted(_json(_canonical(v)) for v in value)]
    if isinstance(value, (np.ndarray, np.generic)):
        if value.dtype.hasobject:
            return ["array", list(value.shape), [_canonical(v) for v in np.ravel(value)]]
        data = np.ascontiguousarray(value).tobytes()
        return ["array", value.dtype.str, list(np.shape(value)), hashlib.sha256(data).hexdigest()]
    if isinstance(value, (pd.DataFrame, pd.Series, pd.Index)):
        try:
            hashed = pd.util.hash_pandas_object(value, index=not isinstance(value, pd.Index))
        except TypeError as exc:
            raise _Opaque from exc
        return [
            "pandas",
            kind.__qualname__,
            str(value.dtypes if isinstance(value, pd.DataFrame) else value.dtype),
            _canonical(list(getattr(value, "columns", ()))),
            hashlib.sha256(hashed.to_numpy().tobytes()).hexdigest(),
        ]
    if is_dataclass(value) and not isinstance(value, type):
        return [
            "dataclass",
            f"{kind.__module__}.{kind.__qualname__}",
            [[f.name, _canonical(getattr(value, f.name))] for f in fields(value)],
        ]
    raise _Opaque


def _strategy_state(strategy, skip=frozenset()) -> dict[str, str | None]:
    """Digest each piece of state a strategy owns; ``None`` where none can be made.

    Its own instance attributes, and the plain-data attributes of its classes,
    since a list declared on the class and appended to through ``self`` is state
    as well. A class attribute without a data form -- a logger, a client -- is
    left out rather than refusing the strategy. State held outside the object,
    in a module global, is not seen here; a reference's weekly full audit is
    what catches a continuation that it changed.
    """
    attributes: dict[str, Any] = {}
    for cls in reversed(type(strategy).__mro__[:-1]):
        for name, value in vars(cls).items():
            if name.startswith("__") or callable(value) or hasattr(type(value), "__get__"):
                continue
            attributes[name] = (value, False)
    for name, value in vars(strategy).items():
        attributes[name] = (value, True)
    digests: dict[str, str | None] = {}
    for name in sorted(attributes):
        if name in _FRAMEWORK_ATTRIBUTES or name in skip:
            continue
        value, own = attributes[name]
        try:
            digests[name] = _digest(_canonical(value))
        except Exception:  # no data form, or one that fails to read: never the run's failure
            if own:
                digests[name] = None
    return digests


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
    if isinstance(value, np.generic):
        return _numpy(value)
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
                        or isinstance(value, spec.CostModelSpec)
                        and f.name == "maker_commission"
                    )
                    and getattr(value, f.name) is None
                )
                and not (
                    isinstance(value, spec.InstrumentSpec)
                    and f.name == "rule_history"
                    and not value.rule_history
                )
                and not (
                    isinstance(value, trade.Order)
                    and f.name == "provenance"
                    and not value.provenance
                )
                and not (
                    isinstance(value, trade.TakeProfitRequest)
                    and f.name == "order_type"
                    and value.order_type is trade.OrderType.MARKET
                )
            },
        }
    raise CheckpointError(f"unsupported_engine_state:{name}")


def _decode(value: Any) -> Any:
    if not isinstance(value, dict):
        return _durable(value, restore=True)
    if set(value) == _NUMPY_TAG:
        return _from_numpy(value)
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
            saved_fields.setdefault("rule_history", {"tuple": []})
        if cls is trade.Order:
            saved_fields.setdefault("reference_price", None)
            saved_fields.setdefault("provenance", {"mapping": []})
        if cls is spec.CostModelSpec:
            saved_fields.setdefault("maker_commission", None)
        if cls is trade.TakeProfitRequest:
            saved_fields.setdefault("order_type", trade.OrderType.MARKET.value)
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


def _write_encoded(writer, value):
    """Keep the existing tagged value schema without materializing its whole tree."""
    if isinstance(value, Mapping):
        writer.map_header(1)
        writer.pack("mapping")
        writer.array_header(len(value))
        for key, item in value.items():
            writer.array_header(2)
            _write_encoded(writer, key)
            _write_encoded(writer, item)
    elif isinstance(value, (list, tuple)):
        writer.map_header(1)
        writer.pack("tuple" if isinstance(value, tuple) else "list")
        writer.array_header(len(value))
        for item in value:
            _write_encoded(writer, item)
    else:
        # A single trade/order/value record is small. Let the C packer handle
        # it as a unit rather than emitting every scalar through Python.
        writer.pack(_encode(value))


def _write_durable(writer, value):
    if type(value) is dict:
        if not all(type(key) is str for key in value) or set(value) == _NUMPY_TAG:
            raise CheckpointError("repository_state_not_json")
        writer.map_header(len(value))
        for key, item in value.items():
            writer.pack(key)
            _write_durable(writer, item)
    elif type(value) is list:
        writer.array_header(len(value))
        for item in value:
            _write_durable(writer, item)
    else:
        writer.pack(_durable(value))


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


class _PackedBacktestCheckpoint(BacktestCheckpoint):
    """Internal immutable snapshot; legacy JSON projection is requested lazily."""

    def __init__(self, payload_json: str):
        object.__setattr__(self, "_legacy_json", payload_json)
        object.__setattr__(self, "_packed", None)
        object.__setattr__(self, "_generation", None)
        object.__setattr__(self, "_snapshot", None)

    def __setattr__(self, name, value):
        raise FrozenInstanceError(f"cannot assign to field {name!r}")

    def __delattr__(self, name):
        raise FrozenInstanceError(f"cannot delete field {name!r}")

    @property
    def payload_json(self) -> str:
        return self._legacy_json if self._legacy_json is not None else _json(self.to_dict())

    def to_dict(self) -> dict[str, Any]:
        document = self._document()
        if self._snapshot is not None:
            document["checksum"] = _payload_digest(document)
        return document

    def _document(self) -> dict[str, Any]:
        from ohlryn.backtest.engine.checkpoint_storage import unpack_document

        if self._snapshot is not None:
            return self._snapshot.document()
        return (
            unpack_document(self._packed)
            if self._packed is not None
            else json.loads(self._legacy_json)
        )

    def __eq__(self, other):
        if type(other) not in {BacktestCheckpoint, _PackedBacktestCheckpoint}:
            return NotImplemented
        return self.payload_json == other.payload_json

    __hash__ = BacktestCheckpoint.__hash__

    def __deepcopy__(self, memo):
        checkpoint = type(self)(self._legacy_json)
        object.__setattr__(checkpoint, "_packed", self._packed)
        object.__setattr__(checkpoint, "_generation", self._generation)
        object.__setattr__(checkpoint, "_snapshot", self._snapshot)
        memo[id(self)] = checkpoint
        return checkpoint

    @classmethod
    def _from_snapshot(cls, snapshot):
        checkpoint = cls("")
        object.__setattr__(checkpoint, "_legacy_json", None)
        object.__setattr__(checkpoint, "_snapshot", snapshot)
        object.__setattr__(checkpoint, "_generation", snapshot.generation)
        return checkpoint

    @classmethod
    def _from_bytes(cls, contents):
        import io

        return cls._from_stream(io.BytesIO(contents))

    @classmethod
    def _from_stream(cls, stream):
        from ohlryn.backtest.engine.checkpoint_storage import FileSnapshot, read_document

        magic = stream.read(9)
        stream.seek(0)
        if magic == b"OHLRYNCP\x02":
            return cls._from_snapshot(FileSnapshot.read(stream))
        payload, generation = read_document(stream.read())
        checkpoint = cls("")
        object.__setattr__(checkpoint, "_legacy_json", None)
        object.__setattr__(checkpoint, "_packed", payload)
        object.__setattr__(checkpoint, "_generation", generation)
        return checkpoint

    def _write(self, stream):
        from ohlryn.backtest.engine.checkpoint_storage import write_document

        if self._snapshot is not None:
            self._snapshot.write(stream)
        else:
            write_document(stream, self._packed, self._generation)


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
    # A full run's checkpoint at its last event ``intermediate_checkpoint_lead``
    # before its end; see run_checkpointed_async.
    intermediate_checkpoint: BacktestCheckpoint | None = None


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
        if key not in {"end_date", "data_dir", "data_provider", "strategy_runs"}
        # ``None`` and an empty mapping both mean "use the run-level cost
        # model".  Keep that existing execution identity stable while still
        # fingerprinting real per-strategy overrides.
        and not (key == "strategy_cost_models" and not value)
        # Unset sources read each stock from its one file, as every run did
        # before sources could be named; that identity stays what it was.
        and key != "data_sources"
    }
    if arguments.get("data_sources") is not None:
        values["data_sources"] = arguments["data_sources"].to_payload()
    values["runs"] = [
        {
            **{
                f.name: getattr(run, f.name)
                for f in fields(run)
                if f.name not in {"strategy_cls", "signal_inputs"}
                and not (f.name in {"dividends", "macro"} and not getattr(run, f.name))
            },
            # Absent when none are declared, so runs without them keep the
            # identity they had.
            **({"signal_inputs": signal_payload(run.signal_inputs)} if run.signal_inputs else {}),
            "class": run.strategy_cls.__module__ + "." + run.strategy_cls.__qualname__,
        }
        for run in engine.strategy_runs
    ]
    values["schedules"] = [s.param_schedule for s in engine.strategies]
    return _digest(_encode(values))


def _utc(dates: pd.Series) -> pd.Series:
    # Without ``cache=False`` pandas first boxes up to 10,000 elements into
    # Timestamps to decide whether caching pays, even for a column that is
    # already datetime64. Over every series of a wide universe that check,
    # not the hashing, was most of a resume. The result is the same either way.
    return pd.to_datetime(dates, utc=True, cache=False)


def _frame_digest(frame: pd.DataFrame, through: pd.Timestamp) -> dict[str, Any]:
    return _frame_digest_with_hasher(frame, through)[0]


def _frame_digest_with_hasher(frame, through):
    dates = _utc(frame["date"])
    if dates.is_monotonic_increasing:
        stop = dates.searchsorted(through, side="right")
        prefix = frame.iloc[:stop].copy(deep=False)
        stamps = dates.iloc[:stop]
    else:
        within = dates <= through
        prefix = frame.loc[within].copy(deep=False)
        stamps = dates[within]
    # Index labels from source readers have no simulation meaning.
    prefix.index = pd.RangeIndex(len(prefix))
    digest = hashlib.sha256(pd.util.hash_pandas_object(prefix, index=False).values.tobytes())
    return {
        "columns": list(prefix.columns),
        "hash": digest.hexdigest(),
        "rows": len(prefix),
        "first": None if prefix.empty else stamps.iloc[0].isoformat(),
        "last": None if prefix.empty else stamps.iloc[-1].isoformat(),
    }, digest


def _covered_through(through, primary, timeframe, primary_dates):
    """The last open time of ``timeframe`` a run had read by the cursor ``through``.

    A candle of the primary timeframe or a smaller one is covered once it has
    opened by the cursor, as it always was. A candle of a larger informative
    timeframe is read only once it has closed, at the primary row that closes
    with it, so it is covered when it closed by the close of the last primary
    candle at the cursor. Counting it from its open instead would cover a 4h
    candle that had not closed when the checkpoint was made, and every read
    after it closed would see history revised that no run had used.
    """

    from ohlryn.data import parse_timeframe

    step = pd.Timedelta(parse_timeframe(primary))
    span = pd.Timedelta(parse_timeframe(timeframe))
    if span <= step:
        return through
    opened = primary_dates[primary_dates <= through]
    return (opened.iloc[-1] if len(opened) else through) + step - span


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
        self,
        engine,
        producer,
        generation,
        checkpoint,
        expected_generation,
        source_gaps=None,
        capture_checkpoint=True,
        intermediate_lead=None,
    ):
        self.engine = engine
        self.capture_checkpoint = capture_checkpoint
        self.intermediate_lead = intermediate_lead
        self.intermediate = None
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
        self.reason = "fresh"
        self.windowed = False
        self.window_start = None
        self.timeline_offset = 0
        # The cursor as each series was covered at it; see `_covered_through`.
        self._resume_through_by_key = {}
        self._prefix_evidence = {}
        self._prefix_hashers = {}
        # Each strategy's own state as bot_start() left it; see started().
        self.started_state: list[dict[str, str | None]] = []
        if checkpoint is not None:
            native = (
                isinstance(checkpoint, _PackedBacktestCheckpoint)
                and checkpoint._snapshot is not None
            )
            saved = (
                checkpoint._document()
                if native
                else checkpoint.to_dict()
                if isinstance(checkpoint, BacktestCheckpoint)
                else dict(checkpoint)
            )
            if saved.get("producer_fingerprint") != producer:
                raise CheckpointError("producer_mismatch")
            if saved.get("identity") != self.identity:
                raise CheckpointError("identity_mismatch")
            if not expected_generation or saved.get("generation_id") != expected_generation:
                raise CheckpointError("generation_mismatch")
            if not native:
                unsigned = {k: v for k, v in saved.items() if k != "checksum"}
                if saved.get("checksum") != _payload_digest(unsigned):
                    raise CheckpointError("checkpoint_corrupt")
            if "analyzed" in saved["evidence"]:
                # Earlier checkpoints also digested the analyzed frames at the
                # cursor. That digest is no longer evidence; see restore().
                raise CheckpointError("analyzed_evidence_retired")
            self.saved = saved
            self.reason = "compatible_checkpoint"
            self.windowed = True

    def _prepare_resume_window(self):
        """Validate old raw inputs one series at a time, then retain only warmup."""
        from ohlryn.backtest.engine.data import StrategyDataProxy, load_canonical_ohlcv

        engine = self.engine
        through = pd.Timestamp(self.saved["processed_event_cursor"]["timestamp"])
        starts = {}
        runtime_frames = {}
        for i, run in enumerate(engine.strategy_runs):
            sid = run.strategy_id or f"strategy_{i}"
            budget = resolve_warmup_budget(
                run.timeframe, run.informative_timeframes, run.required_history_bars
            )
            for pair in run.pairs:
                strategy = engine.strategy_map[(pair, sid)]
                # This short-lived view never publishes full history into a
                # strategy's runtime view. Release each source cache entry too.
                reader = StrategyDataProxy(
                    engine.data_provider,
                    engine.strategy_session_map[(pair, sid)],
                    strategy.dp._source,
                    timeframes=(run.timeframe, *run.informative_timeframes),
                    dividends=run.dividends,
                    macro=run.macro,
                    signal_inputs=run.signal_inputs,
                    session_bars_from=run.session_bars_from,
                )
                primary_dates = None
                for timeframe, target in budget.items():
                    frame = reader.load_ohlcv_data(pair, timeframe)
                    key = _json([pair, sid, timeframe])
                    dates = _utc(frame["date"])
                    if dates.empty or not dates.is_monotonic_increasing or dates.duplicated().any():
                        raise CheckpointDataError(f"invalid_candle_series:{key}")
                    if primary_dates is None:
                        # The budget names the primary timeframe first.
                        primary_dates = dates
                    covered = _covered_through(through, run.timeframe, timeframe, primary_dates)
                    self._resume_through_by_key[key] = covered
                    evidence, hasher = _frame_digest_with_hasher(frame, covered)
                    if evidence != self.saved["evidence"]["candles"].get(key):
                        raise CheckpointError("restore_failed:data_or_indicator_revision")
                    # No calendar or hole scan here: the digest just matched the
                    # prefix the run that made the checkpoint had validated, and
                    # prepare_frames scans the window this run reads, which opens
                    # at or before the prefix's last candle and so covers the join.
                    self._prefix_evidence[key] = evidence
                    self._prefix_hashers[key] = hasher
                    history = dates[dates <= covered]
                    # A resume finds its cursor on the last candle it processed,
                    # so even a strategy asking for no history keeps that one.
                    offset = max(0, len(history) - max(target, 1))
                    start = history.iloc[offset] if len(history) else covered
                    strategy.dp._resume_windows[(pair, timeframe)] = (start, offset)
                    source_key = (pair, timeframe)
                    starts[source_key] = min(starts.get(source_key, start), start)
                    shared = engine.data_provider.dataframes.get(source_key)
                    if shared is not None:
                        previous = runtime_frames.get(source_key)
                        if previous is None or starts[source_key] < previous["date"].iloc[0]:
                            runtime_frames[source_key] = shared.loc[
                                shared["date"] >= starts[source_key]
                            ].copy()
                    shared = None
                    reader._view._pending_raw.clear()
                    engine.data_provider.dataframes.pop(source_key, None)
                    del frame
                if run.session_bars_from is not None:
                    # The finer candles its session candles were built from,
                    # which price the instrument too: pinned to the cursor, and
                    # read again from the first warmup session's open.
                    timeframe = run.session_bars_from
                    source_key = (pair, timeframe)
                    frame, _trusted = load_canonical_ohlcv(engine.data_provider, pair, timeframe)
                    key = _json([pair, sid, timeframe])
                    self._resume_through_by_key[key] = through
                    evidence, hasher = _frame_digest_with_hasher(frame, through)
                    if evidence != self.saved["evidence"]["candles"].get(key):
                        raise CheckpointError("restore_failed:data_or_indicator_revision")
                    self._prefix_evidence[key] = evidence
                    self._prefix_hashers[key] = hasher
                    start = strategy.dp._resume_windows[(pair, run.timeframe)][0]
                    starts[source_key] = min(starts.get(source_key, start), start)
                    shared = engine.data_provider.dataframes.get(source_key)
                    if shared is not None:
                        previous = runtime_frames.get(source_key)
                        if previous is None or starts[source_key] < previous["date"].iloc[0]:
                            runtime_frames[source_key] = shared.loc[
                                shared["date"] >= starts[source_key]
                            ].copy()
                    shared = None
                    engine.data_provider.dataframes.pop(source_key, None)
                    del frame
        if starts:
            engine.data_provider._resume_starts = starts
            engine.data_provider.dataframes.update(runtime_frames)
            self.window_start = min(starts.values())

    def started(self):
        """Record what each strategy owns once bot_start() has run.

        A checkpoint carries no strategy state of its own. A resume calls
        bot_start() as the full run did and needs the strategies to stand where
        the full run's stood at the cursor, so one is made only when nothing a
        strategy owns has changed since this point (see capture), and a resume
        goes ahead only when bot_start() leaves the same state again.
        """
        self.started_state = [_strategy_state(s) for s in self.engine.strategies]
        opaque = sorted(
            f"{s.strategy_id}.{name}"
            for s, state in zip(self.engine.strategies, self.started_state, strict=True)
            for name, digest in state.items()
            if digest is None
        )
        if opaque:
            raise CheckpointError(f"strategy_state_undigestible:{','.join(opaque)}")
        if self.saved:
            try:
                saved = [entry["started"] for entry in self.saved["state"]["strategies"]]
            except (KeyError, TypeError) as exc:
                raise CheckpointError("strategy_state_fields") from exc
            changed = _changed(self.engine.strategies, saved, self.started_state)
            if len(saved) != len(self.started_state) or changed:
                raise CheckpointError(f"strategy_start_revision:{','.join(changed)}")

    def decline(self, reason):
        """This fresh run goes ahead without producing a checkpoint."""
        logger.warning("backtest checkpoint declined reason=%s", reason)
        self.reason = f"checkpoint_declined:{reason}"
        self.warmup_events = 0
        self.warmup = []
        self.raw_frames = {}

    @staticmethod
    def _validate_sessions(frame, key):
        """One candle per session, at its open, built here from finer candles.

        A session missing one is a hole in those, which are checked as a series
        of their own.
        """

        dates = _utc(frame["date"])
        if dates.empty or not dates.is_monotonic_increasing or dates.duplicated().any():
            raise CheckpointDataError(f"invalid_candle_series:{key}")
        return dates

    def _validate_frame(self, frame, key, pair, timeframe, calendar):
        from ohlryn.backtest.engine.data import filter_calendar_overlaps
        from ohlryn.calendar import get_calendar
        from ohlryn.data import parse_timeframe

        dates = _utc(frame["date"])
        if dates.empty or not dates.is_monotonic_increasing or dates.duplicated().any():
            raise CheckpointDataError(f"invalid_candle_series:{key}")
        expected = pd.DataFrame(
            {"date": pd.date_range(dates.iloc[0], dates.iloc[-1], freq=parse_timeframe(timeframe))}
        )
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
            not any(start <= moment <= end for start, end in attested) for moment in grid - present
        ):
            raise CheckpointDataError(f"internal_candle_gap:{key}")
        return dates

    def prepare_frames(self):
        from ohlryn.backtest.engine.data import load_canonical_ohlcv

        engine = self.engine
        if self.windowed:
            self._prepare_resume_window()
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
                primary_dates = None
                for timeframe, target in budget.items():
                    frame = strategy.dp.load_ohlcv_data(pair, timeframe)
                    key = _json([pair, sid, timeframe])
                    self.raw_frames[key] = frame.copy()
                    dates = (
                        self._validate_sessions(frame, key)
                        if run.session_bars_from is not None and timeframe == run.timeframe
                        else self._validate_frame(
                            frame, key, pair, timeframe, engine.strategy_session_map[(pair, sid)]
                        )
                    )
                    if primary_dates is None:
                        primary_dates = dates
                    boundary = through if through is not None else pd.Timestamp(engine.start_date)
                    if boundary.tzinfo is None:
                        boundary = boundary.tz_localize("UTC")
                    if through is not None:
                        boundary = _covered_through(
                            boundary, run.timeframe, timeframe, primary_dates
                        )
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
                if run.session_bars_from is not None:
                    # The finer candles its session candles are built from
                    # price the instrument around the clock: evidence too, and
                    # where a session candle's holes are judged.
                    timeframe = run.session_bars_from
                    frame, _trusted = load_canonical_ohlcv(engine.data_provider, pair, timeframe)
                    key = _json([pair, sid, timeframe])
                    self.raw_frames[key] = frame.copy()
                    self._validate_frame(frame, key, pair, timeframe, engine.pair_session_map[pair])

    async def analyze(self, strategy, pair, frame):
        from ohlryn.strategy import analyze_signals

        if not self.saved:
            return await analyze_signals(strategy, pair, frame)
        executor, repository = strategy.executor, strategy.repository
        strategy.executor = strategy.repository = _WarmupOnly()
        try:
            return await analyze_signals(strategy, pair, frame)
        except Exception as exc:
            raise CheckpointError(f"warmup_restore_failed:{exc}") from exc
        finally:
            strategy.executor, strategy.repository = executor, repository

    def evidence(self, through):
        through = pd.Timestamp(through)
        if through.tzinfo is None:
            through = through.tz_localize("UTC")
        raw = {}
        for key, frame in self.raw_frames.items():
            covered = self._covered(key, through)
            if not self.windowed:
                raw[key] = _frame_digest(frame, covered)
                continue
            previous = self._prefix_evidence[key]
            appended = frame.loc[
                (_utc(frame["date"]) > self._resume_through_by_key[key])
                & (_utc(frame["date"]) <= covered)
            ]
            digest = self._prefix_hashers[key].copy()
            digest.update(pd.util.hash_pandas_object(appended, index=False).values.tobytes())
            raw[key] = {
                **previous,
                "hash": digest.hexdigest(),
                "rows": previous["rows"] + len(appended),
                "first": previous["first"]
                or (appended["date"].iloc[0].isoformat() if len(appended) else None),
                "last": appended["date"].iloc[-1].isoformat()
                if len(appended)
                else previous["last"],
            }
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
        return {"candles": raw, "funding": funding}

    def _covered(self, key, through):
        pair, sid, timeframe = json.loads(key)
        primary = self.engine.strategy_map[(pair, sid)].timeframe
        if timeframe == primary:
            return through
        primary_dates = _utc(self.raw_frames[_json([pair, sid, primary])]["date"])
        return _covered_through(through, primary, timeframe, primary_dates)

    def _larger_informative(self, key):
        from ohlryn.data import parse_timeframe

        pair, sid, timeframe = json.loads(key)
        primary = self.engine.strategy_map[(pair, sid)].timeframe
        return parse_timeframe(timeframe) > parse_timeframe(primary)

    def cursor(self, timestamps, index):
        timestamp = pd.Timestamp(timestamps[index])
        if timestamp.tzinfo is None:
            timestamp = timestamp.tz_localize("UTC")
        participants = sorted(
            (pair, sid, strategy.timeframe)
            for (pair, sid), strategy in self.engine.strategy_map.items()
            if (
                _utc(self.raw_frames[_json([pair, sid, strategy.timeframe])]["date"]) == timestamp
            ).any()
        )
        return {
            "timestamp": timestamp.isoformat(),
            "ordinal": index + self.timeline_offset,
            "participants": participants,
            "phase": "after_equity_before_terminal_valuation",
        }

    def restore(self, timestamps, select_schedule=None):
        if not self.saved:
            return None
        saved = self.saved
        cursor = saved["processed_event_cursor"]
        index = cursor["ordinal"]
        local = next(
            (
                i
                for i, moment in enumerate(timestamps)
                if pd.Timestamp(moment)
                == pd.Timestamp(cursor["timestamp"]).tz_convert(pd.Timestamp(moment).tz)
            ),
            None,
        )
        if local is None or type(index) is not int or index < local:
            raise CheckpointError("cursor_mismatch")
        self.timeline_offset = index - local
        index = local
        if type(index) is not int or not 0 <= index < len(timestamps):
            raise CheckpointError("cursor_mismatch")
        if _json(self.cursor(timestamps, index)) != _json(cursor):
            raise CheckpointError("cursor_mismatch")
        # What the strategies computed from those inputs is not compared. An
        # indicator that carries where it started -- a rolling sum's rounding,
        # an exponential average seeded within the warmup -- differs from the
        # full run's in its last bits at the cursor, and that alone would send
        # every resume full. Whether such a difference reaches a trade is what
        # the caller's audits establish by comparing a resume with a full run.
        evidence = self.evidence(cursor["timestamp"])
        if evidence != saved["evidence"]:
            raise CheckpointError("data_or_indicator_revision")
        # A source considered ended before the old cursor may become active in
        # appended data. Its prior pair_inactive liquidation is then invalid.
        # A run that closes no ended pair has none to invalidate, and its
        # timeline holds instants between a pair's candles -- a stock's session
        # close, a funding settlement -- where a series whose next candle has
        # not opened yet would read as ended.
        candles = saved["evidence"]["candles"] if self.engine.closes_ended_pairs else {}
        for key, old in candles.items():
            if self._larger_informative(key):
                # Its covered prefix closes before the cursor by design, and a
                # candle closing after it was never read; the digest above
                # already holds every one that was. Only the primary series
                # decides whether a pair had ended.
                continue
            dates = _utc(self.raw_frames[key]["date"])
            if (
                old["last"]
                and pd.Timestamp(old["last"]) < pd.Timestamp(cursor["timestamp"]) < dates.iloc[-1]
            ):
                raise CheckpointError("cohort_revision")
        if select_schedule is not None and cursor["ordinal"] > 0:
            select_schedule(timestamps[index])
        self._restore_state(saved["state"])
        # Active simulation owns the restored state now. Keep only funding
        # evidence for the next capture and a truthy resume marker; the old
        # decoded ledger/trade history is no longer a consumer of that state.
        self.saved = {"evidence": {"funding": saved["evidence"]["funding"]}}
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
            "executor": executor,
            "ledger": book,
            "costs": engine.executor._ledger._cost_ledger._events_by_application_id,
            "trades": engine.repository.trades,
            "repository": engine.repository._kv_store,
            "portfolio_undecided_until": engine.portfolio_undecided_until,
            "strategies": [
                {
                    "started": started,
                    "grid": _encode(s._grid_cache_entries),
                    "market_time": _encode(s.dp._market_time),
                    # The sessions its source left without a candle, which a
                    # resume reading only its warmup window cannot see again.
                    **(
                        {
                            "missing_sessions": {
                                pair: [day.isoformat() for day in days]
                                for pair, days in sorted(s.dp.missing_sessions.items())
                            }
                        }
                        if s.dp.missing_sessions
                        else {}
                    ),
                }
                for s, started in zip(engine.strategies, self.started_state, strict=True)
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
        engine.repository._kv_store = _durable(state["repository"], restore=True)
        engine.portfolio_undecided_until = _decode(state["portfolio_undecided_until"])
        for strategy, saved in zip(engine.strategies, state["strategies"], strict=True):
            strategy._grid_cache_entries = _decode(saved["grid"])
            strategy.dp._market_time = _decode(saved["market_time"])
            for pair, days in saved.get("missing_sessions", {}).items():
                # Before its window from the run that made the checkpoint;
                # inside it, as this run built them.
                window = strategy.dp._resume_windows.get((pair, strategy.timeframe))
                opens = None if window is None else pd.Timestamp(window[0]).date()
                earlier = {
                    dt.date.fromisoformat(day)
                    for day in days
                    if opens is None or dt.date.fromisoformat(day) < opens
                }
                strategy.dp.missing_sessions[pair] = sorted(
                    earlier | set(strategy.dp.missing_sessions.get(pair, ()))
                )
            # The full run holds its admitted target from admission on, and a
            # cycle the strategy decides to keep is followed from that copy.
            document = engine.repository._kv_store.get(target_document_key(strategy.strategy_id))
            strategy.portfolio_snapshot = (
                None if document is None else PortfolioTarget.parse(document)
            )

    def capture(self, timestamps, scheduled=None):
        """Make the checkpoint, unless a strategy's own state moved during the run.

        ``scheduled`` maps ``id(strategy)`` to the parameter values the run's
        schedule last installed on it. Those keys are the engine's to change,
        and a resume installs them again, so they are held to what the schedule
        says rather than to what bot_start() left.
        """
        if not self.capture_checkpoint:
            return
        created, reason = self._checkpoint(timestamps, len(timestamps) - 1, scheduled)
        if created is None:
            self.reason = reason
            logger.warning("backtest checkpoint declined reason=%s", reason)
        self.created = created

    def intermediate_index(self, timestamps):
        """The event a full run also checkpoints at, or None.

        It is the last event at or before ``intermediate_lead`` ahead of the
        run's last, provided the run processes it and it is not the last. A
        resume from there to the end can then be compared with this run.
        """
        if self.intermediate_lead is None or self.saved or not self.capture_checkpoint:
            return None
        index = bisect_right(timestamps, timestamps[-1] - self.intermediate_lead) - 1
        return index if 0 < index < len(timestamps) - 1 else None

    def capture_intermediate(self, timestamps, index, scheduled=None):
        """Checkpoint the event at ``index`` as capture() would at the end."""
        self.intermediate, reason = self._checkpoint(timestamps, index, scheduled)
        if self.intermediate is None:
            logger.warning("backtest intermediate checkpoint declined reason=%s", reason)

    def _checkpoint(self, timestamps, index, scheduled):
        """The checkpoint at ``index``, or None and the reason there is none."""
        mutated = []
        for strategy, started in zip(self.engine.strategies, self.started_state, strict=True):
            installed = (scheduled or {}).get(id(strategy), {})
            now = _strategy_state(strategy, skip=frozenset(installed))
            before = {k: v for k, v in started.items() if k not in installed}
            mutated += _changed([strategy], [before], [now])
            mutated += [
                f"{strategy.strategy_id}.{key}"
                for key, value in installed.items()
                if not _same(getattr(strategy, key), value)
            ]
        if mutated:
            return None, f"strategy_state_mutated:{','.join(sorted(set(mutated)))}"
        try:
            state = self._state()
        except Exception as exc:
            return None, ":".join(
                filter(None, ("checkpoint_unavailable", type(exc).__name__, str(exc)))
            )
        cursor = self.cursor(timestamps, index)
        payload = {
            "producer_fingerprint": self.producer,
            "identity": self.identity,
            "generation_id": self.generation,
            "processed_event_cursor": cursor,
            "processed_through": cursor["timestamp"],
            "evidence": self.evidence(cursor["timestamp"]),
            "state": state,
        }
        from ohlryn.backtest.engine.checkpoint_storage import FileSnapshot

        def write_payload(writer):
            writer.map_header(len(payload))
            for key, value in payload.items():
                writer.pack(key)
                if key != "state":
                    writer.pack(value)
                    continue
                writer.map_header(len(state))
                for name, values in state.items():
                    writer.pack(name)
                    if name == "repository":
                        _write_durable(writer, values)
                    elif name == "strategies":
                        writer.pack(values)
                    else:
                        _write_encoded(writer, values)

        try:
            snapshot = FileSnapshot.capture(self.generation, write_payload)
        except OSError:
            # Storage failures must preserve the caller's prior publication.
            raise
        except Exception as exc:
            # Unsupported state still permits a full result without continuation.
            return None, f"checkpoint_unavailable:{type(exc).__name__}:{exc}"
        return _PackedBacktestCheckpoint._from_snapshot(snapshot), None


def _same(left: Any, right: Any) -> bool:
    try:
        return _digest(_canonical(left)) == _digest(_canonical(right))
    except Exception:
        return False


def _changed(strategies, before, after) -> list[str]:
    """``strategy_id.attribute`` for each attribute whose digest differs."""
    return sorted(
        f"{strategy.strategy_id}.{name}"
        for strategy, old, new in zip(strategies, before, after, strict=False)
        for name in old.keys() | new.keys()
        if new.get(name) is None or old.get(name) != new.get(name)
    )


async def run_checkpointed_async(
    engine,
    *,
    producer_fingerprint,
    generation_id,
    checkpoint=None,
    expected_generation_id=None,
    source_gaps=None,
    capture_checkpoint=True,
    intermediate_checkpoint_lead=None,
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

    ``intermediate_checkpoint_lead``, a positive ``timedelta``, has a full run
    (a fallback included) also checkpoint its last event at or before that
    long ahead of its end, returned as ``intermediate_checkpoint``. A resume
    from it over the same inputs should end exactly where the full run did;
    comparing the two is the caller's audit. A resume makes none, nor does a
    run too short to have such an event or one that declines to checkpoint.

    Exceptions during active simulation propagate; callers must preserve their
    previous successful publication. No file or external write occurs here.
    """
    for value in (producer_fingerprint, generation_id):
        if type(value) is not str or not value.strip():
            raise ValueError("producer_fingerprint and generation_id must be non-empty strings")
    if intermediate_checkpoint_lead is not None and (
        not isinstance(intermediate_checkpoint_lead, timedelta)
        or intermediate_checkpoint_lead <= timedelta(0)
    ):
        raise ValueError("intermediate_checkpoint_lead must be a positive timedelta")
    if getattr(engine, "_has_run", False):
        raise ValueError("checkpoint execution requires a fresh engine")
    started = time.monotonic()
    fresh = None
    session = None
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
                capture_checkpoint,
                intermediate_checkpoint_lead,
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
    if fallback_reason is not None:
        # Leave the exception handler first: its traceback owns run_async's
        # frames, indicators, candle cache and timeline. Drop the failed
        # session too, then reclaim cycles before allocating the new run.
        session = None
        flat_points = None
        if getattr(engine, "_has_run", False):
            engine.__init__(**fresh)
        fresh = None
        gc.collect()
        session = CheckpointSession(
            engine,
            producer_fingerprint,
            generation_id,
            None,
            None,
            source_gaps,
            capture_checkpoint,
            intermediate_checkpoint_lead,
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
        session.intermediate,
    )
