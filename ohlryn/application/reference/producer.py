"""Reference refresh decision, execution and producer identity.

A materialized release attests the exact engine wheel and dependency graph
through ``ohlryn.backtest.artifacts.current_build_attestation()``. A refresh
uses the same attestation as the live order gate to identify its producer.
"""

from __future__ import annotations

import gc
import hashlib
import json
import os
import tempfile
import time
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from copy import deepcopy
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any, Literal

import pandas as pd

from ohlryn.acquisition.binance import (
    BinanceCandleBatch,
    BinanceFundingBatch,
    trading_binance_pairs,
)
from ohlryn.acquisition.bybit import trading_bybit_pairs
from ohlryn.acquisition.coverage import ensure_candle_coverage, ensure_funding_coverage
from ohlryn.acquisition.equity import resolve_daily_file, resolve_dividend_file
from ohlryn.acquisition.series import resolve_series_destination
from ohlryn.acquisition.store import read_stored_candles, resolve_candle_destination
from ohlryn.application.config_data import STOCK_MARKET, signal_input_sources
from ohlryn.application.live.candidate_data import UNIVERSE_MEMBERSHIP_DOCUMENT
from ohlryn.application.reference.broker import (
    UnledgeredActionError,
    kis_second_opinion,
    last_owed_session,
    main_boundary,
    refresh_broker_history,
    sessions_after,
)
from ohlryn.application.reference.checkpoint import (
    FlatRestart,
    ReferenceExecution,
    checkpoint_available,
    execute_reference,
    publish_generation,
    refresh_metadata,
)
from ohlryn.backtest.artifacts import current_build_attestation
from ohlryn.backtest.engine.artifact import strategy_source_fingerprint
from ohlryn.backtest.engine.data import DELISTED_AFTER, trim_settled_tail
from ohlryn.backtest.spec import CostModelSpec
from ohlryn.config import load_backtest_spec
from ohlryn.data import parse_timeframe
from ohlryn.data.equity_store import DataSources, layer_files, parse_data_sources
from ohlryn.reference import (
    HISTORICAL_COHORT_BASIS,
    REFERENCE_ARTIFACT_SCHEMA_VERSION,
    assess_reference,
    build_reference_identity,
    cohort_sha256,
    historical_selector,
)
from ohlryn.signal_inputs import SignalCandles
from ohlryn.strategy import IStrategy, StrategyLoader, WorkspaceStrategySource
from ohlryn.strategy_data import strategy_data_requirements

REFERENCE_REFRESH_GRACE = timedelta(minutes=5)
#: How old a flat point may be and still be restarted from. Past it a refresh
#: replays the whole history: a restart that would replay most of it saves
#: little.
FLAT_RESTART_MAX_AGE = timedelta(days=30)
#: Plans that replay because data moved on, which a flat point can shorten.
#: Every other full plan -- the first, or after identity, producer or metadata
#: changed -- replays from the start.
_FLAT_RESTART_REASONS = frozenset({"FULL_DUE", "FULL_INPUT_CHANGED"})
# Automatic host refresh is unattended. Only sources whose public, unauthenticated
# acquisition contract is implemented here may be contacted without a person
# approving cost and credentials first.
_AUTOMATIC_ACQUISITION_SOURCES = frozenset({"binance", "bybit"})
#: Brokers whose bot's own key keeps its history current: no public source
#: exists, so the refresh signs with the credentials the bot trades with. Each
#: keeps daily equity history and the dividends a strategy declares, in the
#: store its document's ``data.exchange`` names.
_BROKER_HISTORIES = {"kis": refresh_broker_history}
#: The broker's own adjusted closes, asked when EODHD's disagree with the rebuild.
_BROKER_OPINIONS = {"kis": kis_second_opinion}

__all__ = [
    "FLAT_RESTART_MAX_AGE",
    "REFERENCE_REFRESH_GRACE",
    "ReferenceRefreshContext",
    "ReferenceRefreshPlan",
    "ReferenceRefreshResult",
    "assess_reference_producer",
    "atomic_json",
    "build_reference_producers",
    "candidate_cohort",
    "plan_reference_refresh",
    "reference_cadence_slot",
    "refresh_bot",
]


@dataclass(frozen=True, slots=True)
class ReferenceRefreshContext:
    runtime_id: str
    strategy_id: str
    primary_timeframe: str
    as_of: datetime
    expected_identity: dict
    expected_producer: dict
    current_artifact: dict | None
    target_data_end: datetime | None = None
    input_fingerprint: str | None = None


@dataclass(frozen=True, slots=True)
class ReferenceRefreshPlan:
    mode: Literal["skip", "full", "resume"]
    reason: str
    runtime_id: str
    strategy_id: str
    target_data_end: datetime | None
    cadence_slot: datetime


@dataclass(frozen=True, slots=True)
class ReferenceRefreshResult:
    runtime_id: str
    strategy_id: str
    state: str
    reason: str
    success: bool
    duration_seconds: float
    data_end: str | None = None
    active_events: int = 0
    warmup_events: int = 0
    engine_seconds: float = 0.0
    warmup: tuple = ()
    #: What the refresh went on without, said so a published reference that
    #: read older vendor history is not mistaken for a fully current one.
    warnings: tuple[str, ...] = ()


def _timestamp(value: str) -> datetime:
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError("reference timestamp requires a timezone")
    return result.astimezone(UTC)


def reference_cadence_slot(
    as_of: datetime,
    primary_timeframe: str,
    *,
    grace: timedelta = REFERENCE_REFRESH_GRACE,
) -> datetime:
    """Return the latest refresh boundary whose publication grace has elapsed."""
    if as_of.tzinfo is None:
        raise ValueError("reference refresh as_of requires a timezone")
    cadence = max(parse_timeframe(primary_timeframe), timedelta(hours=1))
    eligible = as_of.astimezone(UTC) - grace
    seconds = int(eligible.timestamp())
    slot = seconds - seconds % int(cadence.total_seconds())
    return datetime.fromtimestamp(slot, UTC)


def plan_reference_refresh(context: ReferenceRefreshContext) -> ReferenceRefreshPlan:
    """Choose cadence, invalidation and execution mode from immutable inputs."""
    slot = reference_cadence_slot(context.as_of, context.primary_timeframe)
    artifact = context.current_artifact
    mode: Literal["skip", "full", "resume"] = "full"
    reason = "FULL_INITIAL"
    if artifact is not None:
        if (
            artifact.get("schema_version", REFERENCE_ARTIFACT_SCHEMA_VERSION)
            != REFERENCE_ARTIFACT_SCHEMA_VERSION
        ):
            reason = "FULL_SCHEMA_MISMATCH"
        elif artifact.get("identity") != context.expected_identity:
            reason = "FULL_IDENTITY_MISMATCH"
        elif artifact.get("producer") != context.expected_producer:
            reason = "FULL_PRODUCER_MISMATCH"
        else:
            try:
                previous_slot = _timestamp(artifact["refresh"]["cadence_slot"])
            except (KeyError, TypeError, ValueError, AttributeError):
                reason = "FULL_REFRESH_METADATA_INVALID"
            else:
                if previous_slot > slot:
                    reason = "FULL_REFRESH_METADATA_INVALID"
                elif previous_slot == slot:
                    mode, reason = "skip", "SKIP_NOT_DUE"
                elif context.target_data_end is not None:
                    try:
                        previous_end = _timestamp(artifact["data_end"])
                    except (KeyError, TypeError, ValueError, AttributeError):
                        reason = "FULL_REFRESH_METADATA_INVALID"
                    else:
                        if previous_end != context.target_data_end:
                            reason = "FULL_DUE"
                        elif (
                            artifact.get("refresh", {}).get("input_fingerprint")
                            == context.input_fingerprint
                        ):
                            mode, reason = "skip", "SKIP_UNCHANGED"
                        else:
                            reason = "FULL_INPUT_CHANGED"
                else:
                    reason = "FULL_DUE"
    if context.target_data_end is not None and reason in {"FULL_DUE", "FULL_INPUT_CHANGED"}:
        # Reachable only through the branches above that already required
        # `artifact is not None` to set one of these two reasons.
        assert artifact is not None  # noqa: S101
        if artifact["refresh"].get("checkpoint_available") is True:
            mode = "resume"
            reason = "RESUME_DUE" if reason == "FULL_DUE" else "RESUME_INPUT_CHANGED"
    return ReferenceRefreshPlan(
        mode=mode,
        reason=reason,
        runtime_id=context.runtime_id,
        strategy_id=context.strategy_id,
        target_data_end=context.target_data_end,
        cadence_slot=slot,
    )


def _engine_version() -> str:
    """The exact engine identity this process was launched with.

    A capsule digest, not a bare Git ref: it also pins the dependency graph a
    Git commit alone does not, so a strategy source fingerprint change is not
    the only thing that can force a rebuild here.
    """

    attestation = current_build_attestation()
    if attestation is None:
        raise ValueError(
            "reference producer requires a materialized release's build attestation; "
            "run it through a capsule launcher, not an ambient install"
        )
    return attestation.capsule_digest


def _producer_fingerprint(document: dict) -> str:
    encoded = json.dumps(document, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


def build_reference_producers(document: dict, *, config_root: Path) -> dict[str, dict]:
    """Attest the deployed engine, runner bytes and selected strategy sources."""
    workspace = document.get("workspace")
    if not isinstance(workspace, dict) or workspace.get("source") != "external":
        raise ValueError("reference producer requires an external strategy workspace")
    declared = workspace.get("path")
    if type(declared) is not str or not declared.strip():
        raise ValueError("reference producer workspace path must be non-blank")
    workspace_path = Path(declared)
    if not workspace_path.is_absolute():
        workspace_path = (config_root / workspace_path).resolve()
    catalog = StrategyLoader(IStrategy).load(  # type: ignore[type-abstract]
        WorkspaceStrategySource(workspace_path, direct=workspace.get("layout") == "direct"),
        attested_sources=True,
    )
    engine_version = _engine_version()
    runner_version = hashlib.sha256(
        Path(__file__).read_bytes()
        + Path(__file__).with_name("checkpoint.py").read_bytes()
        + Path(__file__).parents[2].joinpath("strategy_data.py").read_bytes()
    ).hexdigest()
    producers = {}
    for strategy in document["strategies"]:
        payload = {
            "ohlryn_engine_version": engine_version,
            "reference_runner_version": runner_version,
            "strategy_source_fingerprint": strategy_source_fingerprint(
                catalog.select(strategy["class_name"])
            ),
        }
        producers[strategy["id"]] = {**payload, "fingerprint": _producer_fingerprint(payload)}
    return producers


def assess_reference_producer(document: dict, expected_producer: dict) -> tuple[str, str | None]:
    """Reject absent, malformed or outdated producer evidence as a mismatch."""
    try:
        producer = document["producer"]
        fingerprint = producer["fingerprint"]
        payload = {key: value for key, value in producer.items() if key != "fingerprint"}
        valid = (
            producer == expected_producer
            and type(fingerprint) is str
            and fingerprint == _producer_fingerprint(payload)
        )
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        valid = False
    return ("available", None) if valid else ("mismatch", "reference-producer-mismatch")


def _read_reference(path: Path) -> dict | None:
    try:
        document = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError, UnicodeError):
        return None
    return document if isinstance(document, dict) else None


def _reference_input_fingerprint(coverage: dict, data_end: datetime) -> str:
    """Fingerprint Phase 1 boundary evidence without hashing full market history."""
    series_fields = ("pair", "timeframe", "first_open", "last_open", "last_close", "historical_end")
    funding_fields = ("pair", "first_observed", "observed_through", "last_settlement")
    universe = coverage.get("universe")
    payload = {
        "data_end": data_end.isoformat(),
        "series": sorted(
            (
                {key: row.get(key) for key in series_fields if key in row}
                for row in coverage["series"]
            ),
            key=lambda row: (row["pair"], row["timeframe"]),
        ),
        "funding": sorted(
            (
                {key: row.get(key) for key in funding_fields if key in row}
                for row in coverage["funding"]
            ),
            key=lambda row: row["pair"],
        ),
        "universe": None
        if universe is None
        else {
            "cohort_sha256": universe.get("cohort_sha256"),
            "source": universe.get("source"),
        },
    }
    if coverage.get("signals"):
        payload["signals"] = coverage["signals"]
    return _producer_fingerprint(payload)


def _history_fingerprint(
    pairs: list[str],
    timeframes: list[str],
    funded: list[str],
    *,
    data_dir: Path,
    venue: str,
    through: datetime,
    equity: bool = False,
    dividends: tuple[str, ...] = (),
    sources: DataSources | None = None,
    macro: tuple[str, ...] = (),
    signal_inputs: tuple[SignalCandles, ...] = (),
) -> str:
    """Fingerprint every stored candle and funding row opening at or before ``through``.

    A run restarted at a flat point keeps the history published before it and
    reads its warmup from the same span, so a correction anywhere in it voids
    both. Read from the store rather than from what this run loaded: a later
    refresh can then check it before deciding what to run.

    The files are hashed as stored, without the canonical validation a backtest
    read applies: the run that just succeeded already read them that way, and
    on a wide universe validating them again costs more than the hashing.
    """

    def digest(path: Path, column: str = "date") -> dict | None:
        if not path.exists():
            return None
        frame = pd.read_parquet(path) if path.suffix == ".parquet" else pd.read_feather(path)
        prefix = frame.loc[pd.to_datetime(frame[column], utc=True) <= through]
        prefix = prefix.reset_index(drop=True)
        return {
            "columns": list(prefix.columns),
            "rows": len(prefix),
            "sha256": hashlib.sha256(
                pd.util.hash_pandas_object(prefix, index=False).values.tobytes()
            ).hexdigest(),
        }

    def candle_file(pair: str, timeframe: str) -> Path:
        if equity:
            return resolve_daily_file(pair, data_dir=data_dir, exchange=venue)
        return resolve_candle_destination(pair, timeframe, data_dir=data_dir, venue=venue)

    candles = [
        [pair, timeframe, digest(candle_file(pair, timeframe))]
        for pair in pairs
        for timeframe in timeframes
    ]
    funding = [
        [
            pair,
            digest(
                resolve_series_destination(
                    pair, "8h", "funding_rate", data_dir=data_dir, venue=venue
                )
            ),
        ]
        for pair in funded
    ]
    document = {"candles": candles, "funding": funding}
    if macro:
        from ohlryn.backtest.engine.data import locate_macro_series_file
        from ohlryn.data.macro import MacroSeries

        document["macro"] = [
            [
                series_id,
                # Cut where the run read it: by publication, not observation date.
                digest(
                    locate_macro_series_file(MacroSeries(*series_id.split(":")), data_dir=data_dir),
                    "released_date",
                ),
            ]
            for series_id in macro
        ]
    if signal_inputs:
        # The signal sessions a decision reads, from every layer its view is
        # read from: a correction in any of them voids the flat point too.
        document["signals"] = [
            [symbol, segment, source, digest(path, column)]
            for declared in signal_inputs
            if declared.exchange == STOCK_MARKET
            for symbol in declared.symbols
            for segment, column in (("1d", "date"), ("splits", "ex_date"), ("dividends", "ex_date"))
            for source, path in layer_files(
                data_dir, declared.exchange, segment, symbol, main=declared.source
            )
        ]
        for signal in signal_inputs:
            if signal.market_type:
                path = resolve_candle_destination(
                    signal.symbols[0], signal.timeframe, data_dir=data_dir, venue=signal.exchange
                )
                document["signals"].append(
                    [signal.id, signal.exchange, signal.timeframe, digest(path)]
                )
    if sources is not None:
        # Every layer a view is read from: a correction in any of them voids it.
        layered = []
        for symbol in sorted({*pairs, *dividends}):
            for segment, column in (
                ("1d", "date"),
                ("splits", "ex_date"),
                ("dividends", "ex_date"),
            ):
                main = sources.main(symbol, "bars" if segment == "1d" else segment, "1d")
                for source, path in layer_files(data_dir, venue, segment, symbol, main=main):
                    layered.append([symbol, segment, source, digest(path, column)])
        return _producer_fingerprint({**document, "candles": [], "layers": layered})
    if dividends:
        document["dividends"] = [
            [
                symbol,
                digest(resolve_dividend_file(symbol, data_dir=data_dir, exchange=venue), "ex_date"),
            ]
            for symbol in dividends
        ]
    return _producer_fingerprint(document)


class VendorRefreshError(ValueError):
    """A vendor refresh that wrote nothing, with each refused symbol said apart.

    ``instruments`` holds one mapping per symbol: ``instrument_id``, ``source``
    and the ``reason``; a symbol refused for an adjusted close its own actions
    do not rebuild also carries the ``gap``, the ``allowed`` tolerance and the
    ``day`` -- what a person reads to adopt the read anyway.
    """

    def __init__(self, message: str, instruments: list[dict[str, Any]]) -> None:
        super().__init__(message)
        self.instruments = instruments


def _refresh_declared_data(
    what: dict,
    *,
    data_dir: Path,
    moment: datetime,
    adopted: Mapping[str, float] | None = None,
    second_opinion: Callable[..., str | None] | None = None,
) -> list[str]:
    """Refresh a bot's vendor layers (``document``) or declared macro series (``macro``).

    The same plan and rules ``ohlryn download --config`` runs, all or none, with
    the keys the bot's own environment holds under their fixed names. A failure
    keeps every stored file and fails the refresh, so the previous reference
    stands. ``adopted`` is a person's word on a read refused before: an EODHD
    symbol's adjusted close may differ from its rebuild by up to the gap they
    were shown, and no more. ``second_opinion`` is asked when EODHD's adjusted
    close disagrees with the rebuild from its own splits and dividends
    (:data:`ohlryn.acquisition.eodhd.SecondOpinion`); returned is each such
    disagreement another source settled for the rebuild, for an operator to
    see -- what is written is the rebuild either way.
    """

    from ohlryn.acquisition.eodhd import SOURCES_DISAGREE
    from ohlryn.acquisition.equity_sources import AdjustmentMismatch
    from ohlryn.application.config_data import (
        ConfigDataError,
        ConfigDataPlan,
        apply_config_data,
        plan_config_data,
    )

    try:
        if "document" in what:
            document = what["document"]
            plan = plan_config_data(
                [Path("<bot document>")], data_dir=data_dir, resolve_document=lambda _p: document
            )
            # Declared macro series are refreshed on their own, for every venue.
            plan.macro = []
        else:
            plan = ConfigDataPlan(data_dir, macro=list(what["macro"]))
        settled: list[str] = []

        def report(line: str) -> None:
            if SOURCES_DISAGREE in line:
                settled.append(line.strip().removeprefix("note: "))

        apply_config_data(
            plan,
            report=report,
            now=moment,
            preparers=_eodhd_preparers(adopted, second_opinion),
        )
        return settled
    except ConfigDataError as exc:
        failures = "; ".join(f"{name}: {reason}" for name, reason in exc.failed.items())
        instruments = []
        for name, reason in exc.failed.items():
            source, _, symbol = name.partition(" ")
            item: dict[str, Any] = {"instrument_id": symbol or name, "source": source}
            cause = exc.causes.get(name)
            if isinstance(cause, AdjustmentMismatch):
                item.update(gap=cause.gap, allowed=cause.allowed, day=cause.day)
            item["reason"] = reason
            instruments.append(item)
        raise VendorRefreshError(
            f"reference-unavailable: vendor refresh failed: {exc}"
            + (f" ({failures})" if failures else ""),
            instruments,
        ) from None
    except OSError as exc:
        raise ValueError(f"reference-unavailable: vendor refresh could not write: {exc}") from None


def _eodhd_preparers(
    adopted: Mapping[str, float] | None,
    second_opinion: Callable[..., str | None] | None,
) -> dict[str, Callable[..., Any]] | None:
    """EODHD's preparer, letting each adopted symbol through up to its adopted gap
    and asking ``second_opinion`` when an adjusted close disagrees with the rebuild."""

    if not adopted and second_opinion is None:
        return None

    from ohlryn.acquisition.eodhd import DEFAULT_TOLERANCE
    from ohlryn.application import config_data

    def prepare(symbol: str, **options: Any) -> Any:
        base = config_data._preparer("eodhd")
        if second_opinion is not None:
            options["second_opinion"] = second_opinion
        if adopted and symbol in adopted:
            options["tolerance"] = max(DEFAULT_TOLERANCE, float(adopted[symbol]))
        return base(symbol, **options)

    return {"eodhd": prepare}


#: How soon a vendor refresh that failed is asked again. The 15-minute timer
#: retries a failed reference; without a pause a vendor outage, an expired key
#: or a spent quota would be asked again on every tick.
VENDOR_RETRY_AFTER = timedelta(hours=1)
#: How many sessions the broker fills alone past the vendor history it adjusts
#: them by. Beyond it the refresh fails, so a vendor that stays down is an
#: alert rather than a warning nobody reads.
VENDOR_FALLBACK_SESSIONS = 5


def _ask_vendor(
    native: dict,
    *,
    data_dir: Path,
    moment: datetime,
    slot: datetime,
    state_path: Path,
    bot: str | None = None,
    second_opinion: Callable[..., str | None] | None = None,
) -> str | None:
    """Refresh a bot's vendor layers at most once a slot; why it went without, or None.

    A vendor that answered once this cadence slot is not asked again in it,
    and one that failed is not asked again for :data:`VENDOR_RETRY_AFTER`.
    A failure keeps every stored file, and from the first one an attention
    record beside the state says what was refused and lets a person adopt it
    (:mod:`ohlryn.application.attention`); an answer written removes it.
    ``bot`` names the runtime, by default the reference directory's name.
    A disagreement another source settled (``second_opinion``) is written and
    said, and kept in the state as ``disagreements`` for a reader.
    """

    from ohlryn.application.attention import (
        attention_path,
        read_attention,
        reference_attention,
        write_attention,
    )

    strategy_id = state_path.name.removesuffix(".vendor.json")
    attention = attention_path(state_path.parent, strategy_id)
    state = _read_vendor_state(state_path)
    if state.get("succeeded_slot") == slot.isoformat():
        awaited = state.get("ledger_awaited_at")
        if awaited is None or moment - _timestamp(awaited) < VENDOR_RETRY_AFTER:
            return None
    error = state.get("error")
    attempted = state.get("attempted_at")
    if error and attempted and moment - _timestamp(attempted) < VENDOR_RETRY_AFTER:
        retry = (_timestamp(attempted) + VENDOR_RETRY_AFTER).isoformat()
        reason = f"{error} (not asked again before {retry})"
    else:
        try:
            settled = _refresh_declared_data(
                {"document": native},
                data_dir=data_dir,
                moment=moment,
                adopted=state.get("adopted"),
                second_opinion=second_opinion,
            )
        except ValueError as exc:
            reason = str(exc)
            atomic_json(state_path, {**state, "attempted_at": moment.isoformat(), "error": reason})
            write_attention(
                attention,
                reference_attention(
                    bot=bot or state_path.parent.name,
                    strategy_id=strategy_id,
                    at=moment,
                    instruments=getattr(exc, "instruments", ()),
                    reason=reason,
                    previous=read_attention(attention),
                ),
            )
        else:
            settled = settled or []
            for line in settled:
                print(f"WARNING vendor refresh: {line}", flush=True)
            # The adoption is spent on the read it let in.
            atomic_json(
                state_path,
                {
                    "attempted_at": moment.isoformat(),
                    "succeeded_slot": slot.isoformat(),
                    **({"disagreements": settled} if settled else {}),
                },
            )
            attention.unlink(missing_ok=True)
            return None
    return reason


def adopt_vendor_read(reference_dir: Path, strategy_id: str, *, at: datetime) -> dict[str, float]:
    """A person's word to write the vendor read the refresh refused, as they were shown it.

    Each refused symbol may then differ from its rebuild by up to the gap the
    attention record states -- not by more, so a read that got worse since is
    refused again -- and the vendor is asked on the next refresh rather than
    after the retry pause. Only an adjusted-close refusal of an EODHD read can
    be adopted. Returns the gaps adopted.
    """

    from ohlryn.application.attention import (
        REFERENCE_DATA_REJECTED,
        attention_path,
        read_attention,
    )

    record = read_attention(attention_path(reference_dir, strategy_id))
    if record is None:
        raise ValueError(f"{strategy_id}: no refused vendor read is waiting")
    if record.get("kind") != REFERENCE_DATA_REJECTED:
        raise ValueError(f"{strategy_id}: the vendor read failed for a reason adopting cannot end")
    instruments = record.get("instruments") or []
    if any(item.get("source") != "eodhd" for item in instruments):
        raise ValueError(f"{strategy_id}: only an EODHD read can be adopted")
    adopted = {str(item["instrument_id"]): float(item["gap"]) for item in instruments}
    state_path = Path(reference_dir) / f"{strategy_id}.vendor.json"
    state = _read_vendor_state(state_path)
    state.pop("error", None)
    state.pop("attempted_at", None)
    atomic_json(state_path, {**state, "adopted": adopted, "adopted_at": at.isoformat()})
    return adopted


def _refresh_vendor_layers(
    native: dict,
    *,
    data_dir: Path,
    moment: datetime,
    slot: datetime,
    state_path: Path,
    symbols: list[str],
    exchange: str,
    sources: DataSources,
    bot: str | None = None,
    second_opinion: Callable[..., str | None] | None = None,
) -> str | None:
    """Refresh a broker bot's vendor layers (:func:`_ask_vendor`); a warning when it went without.

    Without a fresh answer the broker still fills the sessions after the
    vendor history already stored, adjusted by its ledger -- and refused, as
    always, where the broker priced an action that ledger lacks. A symbol the
    vendor has never written fails the refresh: the broker would otherwise lay
    its whole history down as traded, with nothing to adjust it.
    """

    reason = _ask_vendor(
        native,
        data_dir=data_dir,
        moment=moment,
        slot=slot,
        state_path=state_path,
        bot=bot,
        second_opinion=second_opinion,
    )
    if reason is None:
        return None
    owed = last_owed_session(moment)
    behind: dict[str, int | None] = {}
    for symbol in symbols:
        boundary = main_boundary(data_dir, exchange, symbol, sources)
        behind[symbol] = None if boundary is None else sessions_after(boundary, owed)
    never = [symbol for symbol, sessions in behind.items() if sessions is None]
    if never:
        raise ValueError(f"{reason}; no vendor history is stored for {', '.join(never)} yet")
    stale = [
        f"{symbol} ({sessions})"
        for symbol, sessions in behind.items()
        if sessions is not None and sessions > VENDOR_FALLBACK_SESSIONS
    ]
    if stale:
        raise ValueError(
            f"{reason}; the vendor history ends more than {VENDOR_FALLBACK_SESSIONS} sessions "
            f"before {owed} for {', '.join(stale)}, past what the broker fills alone"
        )
    return f"{reason}; the broker filled from the vendor history already stored"


def _await_vendor_ledger(state_path: Path, moment: datetime) -> None:
    """Let a refresh ask the vendor again in this slot, once its retry pause has passed.

    Only the vendor can state the action the broker priced; a vendor that
    never does is still asked no more often than a failed one.
    """

    state = _read_vendor_state(state_path)
    # Since the vendor's last answer: a refusal while the pause runs keeps it.
    if "ledger_awaited_at" not in state:
        atomic_json(state_path, {**state, "ledger_awaited_at": moment.isoformat()})


def _read_vendor_state(path: Path) -> dict:
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def _flat_restart(
    current: dict,
    native: dict,
    *,
    producer: dict,
    identity: dict,
    moment: datetime,
    history: Callable[..., str],
) -> tuple[FlatRestart | None, str | None]:
    """The restart the previous refresh's flat point allows, or why there is none."""

    refresh = current.get("refresh")
    if not isinstance(refresh, dict) or "flat_point" not in refresh:
        return None, "flat_point_missing"
    recorded = refresh["flat_point"]
    if recorded is None:
        return None, "flat_point_none"
    try:
        at = _timestamp(recorded["timestamp"])
        equity = recorded["equity"]
        if type(equity) is not float or not 0 < equity < float("inf"):
            raise ValueError("flat_point_equity")
        if (
            recorded["producer_fingerprint"] != producer["fingerprint"]
            or recorded["identity_fingerprint"] != identity["fingerprint"]
        ):
            return None, "flat_point_fingerprint_mismatch"
        if moment - at > FLAT_RESTART_MAX_AGE:
            return None, "flat_point_stale"
        if history(through=at) != recorded["history_fingerprint"]:
            return None, "flat_point_history_changed"
        trades = [trade for trade in current["trades"] if _timestamp(trade["entry_date"]) <= at]
        if any(_timestamp(trade["exit_date"]) > at for trade in trades):
            raise ValueError("flat_point_trade_open")
        points = [
            point for point in current["equity_curve"] if _timestamp(point["timestamp"]) <= at
        ]
        if (
            not points
            or _timestamp(points[-1]["timestamp"]) != at
            or points[-1]["equity"] != equity
        ):
            raise ValueError("flat_point_equity_curve")
        offset = max(
            (int(order["order_id"]) for trade in trades for order in trade["orders"]), default=0
        )
    except (KeyError, TypeError, ValueError, AttributeError):
        return None, "flat_point_invalid"
    document = deepcopy(native)
    document["data"]["start"] = at.isoformat().replace("+00:00", "Z")
    document["account"]["initial_cash"] = equity
    restart = FlatRestart(
        spec=load_backtest_spec(json.dumps(document)),
        at=at,
        point={"timestamp": recorded["timestamp"], "equity": equity},
        trades=trades,
        equity=points,
        order_offset=offset,
    )
    return restart, None


def atomic_json(path: Path, document: dict) -> None:
    """Readers see either the previous complete document or the new one."""
    _atomic_write(path, lambda stream: json.dump(document, stream, default=str, allow_nan=False))


def _atomic_checkpoint(path: Path, checkpoint) -> None:
    _atomic_write(path, checkpoint._write, binary=True)


def _atomic_write(path: Path, emit, *, binary=False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb" if binary else "w", dir=path.parent, delete=False
        ) as stream:
            temporary = Path(stream.name)
            emit(stream)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
        # Persist the rename and a newly-created generation directory before the
        # reference commit marker can point at it.
        for directory in (path.parent, path.parent.parent):
            descriptor = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def candidate_cohort(config_root: Path, strategy_id: str) -> dict:
    """The members a selector-only strategy's release was verified on.

    Its candidate resolved them from the build host's history and the release
    carries them beside the bot document, so a host whose data holds no listing
    or classification evidence -- every server -- references the same members.
    Which of them have since delisted is the venue's answer at refresh time,
    by the same rule a fixed list is held to; the cohort itself changes only
    with a new release. It is identified by its members alone, not by the
    file's bytes: the file also names every other selector-only strategy.
    """

    path = config_root / UNIVERSE_MEMBERSHIP_DOCUMENT
    try:
        memberships = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ValueError(
            f"selector-only strategy {strategy_id!r} needs its candidate membership; "
            f"{path} does not exist (deploy the bot from a candidate build)"
        ) from None
    members = memberships.get(strategy_id) if isinstance(memberships, dict) else None
    if members is None:
        raise ValueError(f"{path} names no members for strategy {strategy_id!r}")
    if not isinstance(members, list) or not members or not all(type(m) is str for m in members):
        raise ValueError(f"{path} members of strategy {strategy_id!r} must be instrument ids")
    cohort = sorted(set(members))
    return {
        "basis": HISTORICAL_COHORT_BASIS,
        "members": cohort,
        "source": {"document": UNIVERSE_MEMBERSHIP_DOCUMENT, "strategy": strategy_id},
        "cohort_sha256": cohort_sha256(cohort),
    }


def _delisted(pairs: list[str], timeframe: str, *, data_dir: Path, venue: str) -> set[str]:
    """The pairs to reference only through their last stored candle.

    Two facts, both required. The candles on disk say the pair stopped: its last
    one trails the newest pair's by more than ``DELISTED_AFTER``, the rule the
    backtest's own window reads. The venue says it is gone: its current listing
    does not trade it. A pair that is only behind -- a refresh that kept failing
    for it -- is still listed, so it is asked for through now and its failure
    fails the refresh rather than quietly closing it at an old price.

    Measured from the newest pair rather than from now, so a store that sat
    idle across an outage trails as a whole and reads as behind. The listing is
    one request per market, and only made when some pair trails at all.
    """

    trailing = _trailing_pairs(pairs, timeframe, data_dir=data_dir, venue=venue)
    if not trailing:
        return set()
    return trailing - _trading_pairs(venue, sorted(trailing))


def _source_gaps(result) -> tuple[tuple[datetime, datetime], ...] | None:
    """The holes the venue itself never filled, or None when a hole may be ours.

    Every source answered -- no segment it could not retrieve -- and what is
    still missing lies between two candles it did publish. BNX has no candle for
    2022-04-17 in the archive or from the REST endpoint, and asking again every
    refresh gets the same answer; the backtest steps over such a candle, and the
    reference records it and does the same. A missing tail is not one of these:
    it is either not yet published or not yet fetched, and stays a failure, as
    does any hole while some source failed to answer.
    """

    if result.frame.empty or result.unavailable_segments:
        return None
    first = result.frame["date"].min().to_pydatetime()
    last = result.frame["date"].max().to_pydatetime()
    gaps = tuple(result.remaining_gaps)
    if not all(first < start and end < last for start, end in gaps):
        return None
    return gaps


def _trading_pairs(venue: str, pairs: list[str]) -> frozenset[str]:
    if venue == "binance":
        return trading_binance_pairs(pairs)
    if venue == "bybit":
        return trading_bybit_pairs(pairs)
    raise ValueError(f"no public listing to tell {venue!r} delistings from gaps")


def _trailing_pairs(pairs: list[str], timeframe: str, *, data_dir: Path, venue: str) -> set[str]:
    ends = {}
    for pair in pairs:
        stored = trim_settled_tail(
            read_stored_candles(
                resolve_candle_destination(pair, timeframe, data_dir=data_dir, venue=venue)
            )
        )
        if not stored.empty:
            ends[pair] = stored["date"].max().to_pydatetime()
    if not ends:
        return set()
    listed_since = max(ends.values()) - DELISTED_AFTER
    return {pair for pair, end in ends.items() if end < listed_since}


#: How many perpetuals a refresh needs funding for before one bulk read of every
#: symbol is cheaper than a read per pair. The bulk read of a month costs about
#: 170 requests whatever the universe (measured 2026-09-29); a pair costs one.
_BULK_FUNDING_MIN_PAIRS = 100


def _wants_bulk_funding(document: dict) -> bool:
    """A selector draws on the venue's whole perpetual cohort; a list is counted."""

    strategies = document.get("strategies", [])
    if any(historical_selector(strategy) is not None for strategy in strategies):
        return True
    return len(_perpetual_instruments(document)) >= _BULK_FUNDING_MIN_PAIRS


def _perpetual_instruments(document: dict) -> set[str]:
    return {
        item if isinstance(item, str) else item["id"]
        for strategy in document.get("strategies", [])
        for item in strategy.get("instruments", [])
        if ":" in (item if isinstance(item, str) else item["id"])
    }


def _acquire_funding(pair, *, venue, start, end, data_dir, as_of, download=None):
    return ensure_funding_coverage(
        pair,
        start=start,
        end=end,
        data_dir=data_dir,
        venue=venue,
        as_of=as_of,
        download=download,
    )


def _refuse_automatic_acquisition(source: str):
    allowed = ", ".join(sorted(_AUTOMATIC_ACQUISITION_SOURCES))

    def refuse(*_args, **_kwargs):
        raise ValueError(
            f"automatic acquisition refuses source {source!r}; "
            f"only approved public sources are automatic ({allowed})"
        )

    return refuse


def refresh_bot(
    document: dict,
    runtime_id: str,
    reference_dir: Path,
    *,
    config_root: Path,
    data_directory: Path | None = None,
    as_of: datetime | None = None,
    run=None,
    funding=None,
    clock=None,
    producers: dict[str, dict] | None = None,
    result_sink: Callable[[ReferenceRefreshResult], None] | None = None,
) -> dict[str, bool]:
    """Refresh each strategy independently; preserve last success on any failure.

    A single as-of instant bounds every source. Native account/cost/parameter
    settings are retained. The native engine applies capital_weight to account cash itself.

    On Binance, a wide universe's funding in one refresh shares a single bulk
    read of the current month (``BinanceFundingBatch``): asking pair by pair
    spent the endpoint's five-minute allowance several times over. The bulk read
    costs the same whatever the universe -- about six requests a day of history
    for every symbol -- so a narrow one still asks pair by pair, which is fewer.
    Candles always share one client and one ``exchangeInfo`` through
    ``BinanceCandleBatch``, whatever the width: that read is a megabyte a pair
    otherwise.
    """

    arguments = {
        "config_root": config_root,
        "data_directory": data_directory,
        "as_of": as_of,
        "run": run,
        "clock": clock,
        "producers": producers,
        "result_sink": result_sink,
    }
    if document.get("venue", {}).get("exchange") != "binance":
        return _refresh_bot(document, runtime_id, reference_dir, funding=funding, **arguments)
    with ExitStack() as stack:
        candles = stack.enter_context(BinanceCandleBatch()).download
        if funding is None and _wants_bulk_funding(document):
            funding = partial(
                _acquire_funding, download=stack.enter_context(BinanceFundingBatch()).download
            )
        return _refresh_bot(
            document, runtime_id, reference_dir, funding=funding, candles=candles, **arguments
        )


def _refresh_bot(
    document: dict,
    runtime_id: str,
    reference_dir: Path,
    *,
    config_root: Path,
    data_directory: Path | None = None,
    as_of: datetime | None = None,
    run=None,
    funding=None,
    candles=None,
    clock=None,
    producers: dict[str, dict] | None = None,
    result_sink: Callable[[ReferenceRefreshResult], None] | None = None,
) -> dict[str, bool]:
    current_time = (lambda: datetime.now(UTC)) if clock is None else clock
    moment = current_time() if as_of is None else as_of.astimezone(UTC)
    funding_download = _acquire_funding if funding is None else funding
    outcomes = {}
    funding_cache: dict[tuple, dict] = {}
    signal_cache: dict[tuple, tuple[int, str]] = {}
    producer_error = None
    if producers is None:
        try:
            producers = build_reference_producers(document, config_root=config_root)
        except Exception as error:  # per-strategy failure artifacts preserve the previous success
            producers = {}
            producer_error = str(error)
    for strategy in document["strategies"]:
        try:
            outcomes[strategy["id"]] = _refresh_strategy(
                document,
                strategy,
                runtime_id,
                reference_dir,
                config_root=config_root,
                data_directory=data_directory,
                moment=moment,
                current_time=current_time,
                run=run,
                funding_download=funding_download,
                candles=candles,
                producers=producers,
                producer_error=producer_error,
                funding_cache=funding_cache,
                signal_cache=signal_cache,
                result_sink=result_sink,
            )
        finally:
            # The per-strategy frame has returned; collect engine/provider cycles
            # before the next strategy starts allocating its working set.
            gc.collect()
    return outcomes


def _refresh_strategy(
    document,
    strategy,
    runtime_id,
    reference_dir,
    *,
    config_root,
    data_directory,
    moment,
    current_time,
    run,
    funding_download,
    candles,
    producers,
    producer_error,
    funding_cache,
    signal_cache,
    result_sink,
) -> bool:
    """Own the complete planning, execution and publication of one strategy."""
    sid = strategy["id"]
    identity = build_reference_identity(document, runtime_id, sid)  # validates safe paths
    started = time.perf_counter()
    failure_path = reference_dir / f"{sid}.failure.json"
    reference_path = reference_dir / f"{sid}.ref.json"
    plan = None
    execution = None
    warnings: list[str] = []
    try:
        if producer_error is not None:
            raise ValueError(producer_error)
        producer = producers[sid]
        requirements = strategy_data_requirements(strategy)
        primary = requirements.primary_timeframe
        current_artifact = _read_reference(reference_path)
        plan = plan_reference_refresh(
            ReferenceRefreshContext(
                runtime_id=runtime_id,
                strategy_id=sid,
                primary_timeframe=primary,
                as_of=moment,
                expected_identity=identity,
                expected_producer=producer,
                current_artifact=current_artifact,
            )
        )
        if plan.mode == "skip":
            duration = time.perf_counter() - started
            print(f"{runtime_id}/{sid}: {plan.reason} duration={duration:.3f}s", flush=True)
            if result_sink is not None:
                result_sink(
                    ReferenceRefreshResult(
                        runtime_id, sid, plan.reason, plan.reason, True, duration
                    )
                )
            return True
        native = deepcopy(document)
        native["strategies"] = [deepcopy(strategy)]
        venue = document["venue"]["exchange"]
        broker = _BROKER_HISTORIES.get(venue)
        if native["data"]["exchange"] != venue and broker is None:
            if venue not in _AUTOMATIC_ACQUISITION_SOURCES:
                # A broker reads another source's history (KIS: the ``us``
                # store). Nothing here acquires it unattended yet, and a
                # refresh that went on would publish whatever stale history
                # the host happens to hold.
                raise ValueError(
                    f"reference-unavailable: venue {venue!r} reads history from "
                    f"{native['data']['exchange']!r}, which has no unattended "
                    "acquisition"
                )
            raise ValueError("bot-data-venue-mismatch")
        candle_download = (
            candles
            if venue in _AUTOMATIC_ACQUISITION_SOURCES
            else _refuse_automatic_acquisition(venue)
        )
        strategy_funding_download = (
            funding_download
            if venue in _AUTOMATIC_ACQUISITION_SOURCES
            else _refuse_automatic_acquisition(venue)
        )
        resolved_data_dir = (
            Path(data_directory)
            if data_directory is not None
            else Path(native["data"].get("dir", "data"))
        )
        if not resolved_data_dir.is_absolute():
            resolved_data_dir = config_root / resolved_data_dir
        if requirements.macro:
            # Whatever the venue: the reference reads them from the store, and
            # one left behind would be read stale without anything failing.
            _refresh_declared_data(
                {"macro": list(requirements.macro)}, data_dir=resolved_data_dir, moment=moment
            )
        universe = None
        if historical_selector(strategy) is not None:
            universe = candidate_cohort(config_root, sid)
            pairs = universe["members"]
            registry = {
                item if isinstance(item, str) else item["id"]: item
                for item in native.get("instruments", [])
            }
            native["instruments"] = [registry.get(pair, pair) for pair in pairs]
        else:
            pairs = sorted(
                item if isinstance(item, str) else item["id"] for item in strategy["instruments"]
            )
        timeframes = sorted(requirements.stored_timeframes)
        rows, starts, closes, funding_rows = [], {}, [], []
        pair_ends = {}
        # (pair, timeframe) -> the holes the venue answered for, which the
        # backtest may checkpoint across.
        venue_gaps = {}
        dividend_rows: list[dict] = []
        store = native["data"]["exchange"]
        sources = (
            parse_data_sources(native["data"]["sources"], label="data sources")
            if "sources" in native["data"]
            else None
        )
        public_signals = []
        for signal in requirements.candle_inputs:
            if not signal.market_type:
                continue
            pair = signal.symbols[0]
            signal_key = (resolved_data_dir, signal.exchange, pair, signal.timeframe)
            if signal_key not in signal_cache:
                observed = ensure_candle_coverage(
                    pair,
                    signal.timeframe,
                    data_dir=resolved_data_dir,
                    venue=signal.exchange,
                    as_of=moment,
                    download=candles if signal.exchange == venue else None,
                )
                gaps = _source_gaps(observed) if observed.source_answered_gaps else None
                step = parse_timeframe(signal.timeframe)
                last_open = pd.Timestamp(moment).floor(step) - step
                dates = observed.frame["date"]
                if (
                    (not observed.complete and gaps is None)
                    or dates.empty
                    or dates.iloc[-1] != last_open
                ):
                    raise ValueError(f"signal input incomplete: {signal.id} {signal_key[1:]}")
                first_consecutive = max(end for _, end in gaps) + step if gaps else dates.iloc[0]
                signal_cache[signal_key] = (
                    (last_open - first_consecutive) // step + 1,
                    last_open.isoformat(),
                )
                del observed
            count, last_open = signal_cache[signal_key]
            if count < signal.required_history_bars:
                raise ValueError(f"signal input too short: {signal.id} {signal_key[1:]}")
            public_signals.append({"id": signal.id, "last_open": last_open})
        # Stock symbols the decision reads as signal inputs, each from its own source.
        signal_symbols = sorted(
            {
                symbol
                for declared in requirements.candle_inputs
                if declared.exchange == STOCK_MARKET
                for symbol in declared.symbols
            }
        )
        signal_sources = signal_input_sources(requirements.candle_inputs)
        if broker is None and signal_symbols:
            # No broker fills them here: a vendor that went without leaves the
            # stored sessions, and a decision that needs a later one waits for
            # it (the engine's freshness gate) rather than reading it stale.
            state_path = reference_dir / f"{sid}.vendor.json"
            warning = _ask_vendor(
                native,
                data_dir=resolved_data_dir,
                moment=moment,
                slot=plan.cadence_slot,
                state_path=state_path,
                bot=runtime_id,
            )
            if warning is None:
                assert signal_sources is not None
                owed = last_owed_session(moment)
                lacking = [
                    symbol
                    for symbol in signal_symbols
                    if (
                        boundary := main_boundary(
                            resolved_data_dir, STOCK_MARKET, symbol, signal_sources
                        )
                    )
                    is None
                    or boundary < owed
                ]
                if lacking:
                    # An answer is not the session: with nothing to fill it, the
                    # vendor is asked again once the retry pause has passed
                    # rather than only in the next slot.
                    _await_vendor_ledger(state_path, moment)
                    warning = (
                        f"the vendor answered without the {owed} session for "
                        f"{', '.join(lacking)}; asked again after {VENDOR_RETRY_AFTER}"
                    )
            if warning is not None:
                warning = f"{warning}; signal inputs keep the sessions already stored"
                warnings.append(f"vendor refresh: {warning}")
                print(f"{runtime_id}/{sid}: WARNING vendor refresh: {warning}", flush=True)
        if broker is not None:
            if timeframes != ["1d"]:
                raise ValueError(
                    f"reference-unavailable: venue {venue!r} keeps daily history only, "
                    f"and this strategy reads {timeframes}"
                )
            # A signal symbol of the bot's own market is kept like a traded one:
            # its vendor layers refreshed, the broker filling what they lack.
            broker_signals = signal_symbols if sources is not None and store == STOCK_MARKET else []
            # A signal symbol it trades or reads dividends of is kept with them;
            # one it only reads as a signal is kept only through data.sources.
            unkept = (
                []
                if broker_signals
                else sorted(set(signal_symbols) - {*pairs, *requirements.dividends})
            )
            if unkept:
                # Nothing else would keep them: refused where an operator sees
                # it rather than read ever staler behind the freshness gate.
                raise ValueError(
                    "reference-unavailable: this broker bot reads signal inputs "
                    f"({', '.join(unkept)}) it neither trades nor reads dividends of, and "
                    f"keeps those only through data.sources over its {STOCK_MARKET!r} store; "
                    "name data.sources for them"
                )
            read_sources = (
                signal_input_sources(requirements.candle_inputs, sources)
                if broker_signals
                else sources
            )
            if read_sources is not None:
                # The main sources first: the broker fills only what they lack.
                warning = _refresh_vendor_layers(
                    native,
                    data_dir=resolved_data_dir,
                    moment=moment,
                    slot=plan.cadence_slot,
                    state_path=reference_dir / f"{sid}.vendor.json",
                    symbols=sorted({*pairs, *requirements.dividends, *broker_signals}),
                    exchange=store,
                    sources=read_sources,
                    bot=runtime_id,
                    second_opinion=_BROKER_OPINIONS[venue](document, config_root=config_root)
                    if venue in _BROKER_OPINIONS
                    else None,
                )
                if warning is not None:
                    warnings.append(f"vendor refresh: {warning}")
                    print(f"{runtime_id}/{sid}: WARNING vendor refresh: {warning}", flush=True)
            try:
                daily, paid = broker(
                    document,
                    config_root=config_root,
                    data_dir=resolved_data_dir,
                    exchange=store,
                    daily=sorted({*pairs, *requirements.dividends, *broker_signals}),
                    dividends=list(requirements.dividends),
                    moment=moment,
                    sources=read_sources,
                )
            except UnledgeredActionError:
                # Only the vendor can state the action, so the retry asks it.
                if sources is not None:
                    _await_vendor_ledger(reference_dir / f"{sid}.vendor.json", moment)
                raise
            step = parse_timeframe("1d")
            for pair in pairs:
                coverage_of = daily[pair]
                rows.append(
                    {
                        "pair": pair,
                        "venue": store,
                        "timeframe": "1d",
                        "complete": True,
                        "first_open": coverage_of.first_open.isoformat(),
                        "last_open": coverage_of.last_open.isoformat(),
                        "last_close": (coverage_of.last_open + step).isoformat(),
                    }
                )
                starts[pair] = coverage_of.first_open
                pair_ends[pair] = coverage_of.last_open + step
                closes.append(coverage_of.last_open + step)
            dividend_rows = [asdict(paid[symbol]) for symbol in requirements.dividends]
        delisted = (
            set()
            if broker is not None
            else _delisted(pairs, primary, data_dir=resolved_data_dir, venue=venue)
        )
        for pair in pairs if broker is None else ():
            for timeframe in timeframes:
                step = parse_timeframe(timeframe)
                retired = pair in delisted
                end = moment
                if retired:
                    path = resolve_candle_destination(
                        pair, timeframe, data_dir=resolved_data_dir, venue=venue
                    )
                    stored = trim_settled_tail(read_stored_candles(path))
                    if stored.empty:
                        raise ValueError(f"historical candle evidence missing: {pair} {timeframe}")
                    end = stored["date"].max().to_pydatetime() + step
                    if end > moment:
                        raise ValueError("historical candle boundary is in future")
                    del stored
                result = ensure_candle_coverage(
                    pair,
                    timeframe,
                    data_dir=resolved_data_dir,
                    venue=venue,
                    as_of=end,
                    download=candle_download,
                )
                source_gaps = _source_gaps(result)
                if not result.complete and source_gaps is None:
                    raise ValueError(
                        f"candle acquisition incomplete: {pair} {timeframe}: "
                        f"{result.unavailable_segments} {result.remaining_gaps}"
                    )
                first = result.frame["date"].min().to_pydatetime()
                last = result.frame["date"].max().to_pydatetime()
                row = {
                    "pair": pair,
                    "venue": venue,
                    "timeframe": timeframe,
                    "complete": True,
                    "first_open": first.isoformat(),
                    "last_open": last.isoformat(),
                    "last_close": (last + step).isoformat(),
                }
                if result.availability is not None:
                    row["availability"] = asdict(result.availability)
                if result.leading_shortfall is not None:
                    row["leading_shortfall"] = [
                        value.isoformat() for value in result.leading_shortfall
                    ]
                if source_gaps:
                    row["source_gaps"] = [
                        [start.isoformat(), end.isoformat()] for start, end in source_gaps
                    ]
                    venue_gaps[(pair, timeframe)] = source_gaps
                if retired:
                    row["historical_end"] = (last + step).isoformat()
                rows.append(row)
                if timeframe == primary:
                    starts[pair] = first
                    pair_ends[pair] = last + step
                    if not retired:
                        closes.append(last + step)
                del result
        start, end = min(starts.values()), min(closes)
        native["data"].update(
            start=start.isoformat().replace("+00:00", "Z"),
            end=(end - timedelta(microseconds=1)).isoformat().replace("+00:00", "Z"),
        )
        spec = load_backtest_spec(json.dumps(native))
        # load_backtest_spec always resolves cost_model to CostModelSpec; the
        # Mapping half of the field's declared type belongs to a different,
        # partially-resolved construction path this function never takes.
        assert isinstance(spec.cost_model, CostModelSpec)  # noqa: S101
        if spec.cost_model.funding.enabled:
            for pair in pairs:
                if ":" not in pair:
                    continue
                observed_through = min(moment, pair_ends[pair])
                key = (venue, pair, starts[pair], observed_through, resolved_data_dir)
                if key not in funding_cache:
                    funding_cache[key] = _funding_coverage(
                        strategy_funding_download,
                        pair,
                        venue=venue,
                        start=starts[pair],
                        end=observed_through,
                        data_dir=resolved_data_dir,
                        as_of=moment,
                    )
                observation = funding_cache[key]
                if "error" in observation:
                    raise ValueError(observation["error"])
                funding_rows.append(observation)
        coverage = {
            "complete": True,
            "as_of": moment.isoformat(),
            "series": rows,
            "funding": funding_rows,
        }
        if dividend_rows:
            coverage["dividends"] = dividend_rows
        if universe:
            coverage["universe"] = universe
        if signal_symbols:
            assert signal_sources is not None
            # The newest session each signal input holds: a session landing
            # later in a slot is new input for the reference, as a candle is.
            coverage["signals"] = [
                {
                    "symbol": symbol,
                    "last_session": None
                    if (
                        boundary := main_boundary(
                            resolved_data_dir, STOCK_MARKET, symbol, signal_sources
                        )
                    )
                    is None
                    else boundary.isoformat(),
                }
                for symbol in signal_symbols
            ]
        if public_signals:
            coverage.setdefault("signals", []).extend(public_signals)
        input_fingerprint = _reference_input_fingerprint(coverage, end)
        plan = plan_reference_refresh(
            ReferenceRefreshContext(
                runtime_id=runtime_id,
                strategy_id=sid,
                primary_timeframe=primary,
                as_of=moment,
                expected_identity=identity,
                expected_producer=producer,
                current_artifact=current_artifact,
                target_data_end=end,
                input_fingerprint=input_fingerprint,
            )
        )
        if plan.mode == "skip":
            failure_path.unlink(missing_ok=True)
            duration = time.perf_counter() - started
            print(
                f"{runtime_id}/{sid}: {plan.reason} data_end={end.isoformat()} "
                f"duration={duration:.3f}s",
                flush=True,
            )
            if result_sink is not None:
                result_sink(
                    ReferenceRefreshResult(
                        runtime_id,
                        sid,
                        plan.reason,
                        plan.reason,
                        True,
                        duration,
                        end.isoformat(),
                    )
                )
            return True
        cohort_changed = current_artifact is not None and current_artifact.get("coverage", {}).get(
            "universe"
        ) != coverage.get("universe")
        funded = [pair for pair in pairs if ":" in pair] if spec.cost_model.funding.enabled else []
        history = partial(
            _history_fingerprint,
            pairs,
            timeframes,
            funded,
            data_dir=resolved_data_dir,
            venue=store if broker is not None else venue,
            equity=broker is not None,
            dividends=requirements.dividends,
            sources=sources,
            macro=requirements.macro,
            signal_inputs=requirements.candle_inputs,
        )
        flat_options: dict = {"flat_restart": None, "flat_fallback": None}
        if (
            run is None
            and current_artifact is not None
            and not cohort_changed
            and plan.reason in _FLAT_RESTART_REASONS
            and current_artifact.get("refresh", {}).get("checkpoint_available") is not True
        ):
            flat_options["flat_restart"], flat_options["flat_fallback"] = _flat_restart(
                current_artifact,
                native,
                producer=producer,
                identity=identity,
                moment=moment,
                history=history,
            )
        if run is None:
            # Planning and flat-restart selection have finished reading
            # the old performance history. Only publication metadata
            # is needed now; execution consumes any flat prefix it must preserve.
            current_artifact = (
                {"refresh": refresh_metadata(current_artifact)}
                if current_artifact is not None
                else None
            )
            execution = execute_reference(
                spec,
                config_root=config_root,
                data_dir=resolved_data_dir,
                producer=producer,
                current=current_artifact,
                reference_path=reference_path,
                reason="FALLBACK_COHORT_REVISION" if cohort_changed else plan.reason,
                flat_restart=flat_options.pop("flat_restart"),
                flat_fallback=flat_options.pop("flat_fallback"),
                source_gaps=venue_gaps,
            )
        else:
            trades, equity, mdd = run(spec, config_root=config_root, data_dir=resolved_data_dir)
            execution = ReferenceExecution(trades, equity, mdd, reason=plan.reason)
        trades, equity, mdd = execution.trades, execution.equity, execution.mdd
        # Where a later refresh could restart instead of replaying everything;
        # None when the run had no such bar (see FlatPointObserver).
        flat_point = None
        if execution.flat_point is not None:
            flat_point = {
                **execution.flat_point,
                "producer_fingerprint": producer["fingerprint"],
                "identity_fingerprint": identity["fingerprint"],
                "history_fingerprint": history(
                    through=_timestamp(execution.flat_point["timestamp"])
                ),
            }
        published_at = current_time()
        artifact = {
            "schema_version": REFERENCE_ARTIFACT_SCHEMA_VERSION,
            "identity": identity,
            "producer": producer,
            "generated_at": published_at.isoformat(),
            "data_start": start.isoformat(),
            "data_end": end.isoformat(),
            "refresh": {
                "cadence_slot": plan.cadence_slot.isoformat(),
                "input_fingerprint": input_fingerprint,
                "mode": execution.state,
                "reason": execution.reason,
                "generation_id": execution.generation,
                "checkpoint_available": checkpoint_available(execution),
                "active_events": execution.active_events,
                "warmup_events": execution.warmup_events,
                "warmup": execution.warmup,
                "engine_seconds": execution.engine_seconds,
                "flat_point": flat_point,
                **({"warnings": list(warnings)} if warnings else {}),
            },
            "coverage": coverage,
            "trades": trades,
            "equity_curve": equity,
            "trade_mdd": mdd,
            "vanilla_trade_count": len(trades),
        }
        status, reason = assess_reference(artifact, identity, now=published_at)
        if status != "available":
            raise ValueError(f"{status}: {reason}")
        producer_status, producer_reason = assess_reference_producer(artifact, producer)
        if producer_status != "available":
            raise ValueError(f"{producer_status}: {producer_reason}")
        publish_generation(
            reference_path,
            artifact,
            execution,
            current_artifact,
            write=atomic_json,
            write_checkpoint=_atomic_checkpoint,
        )
        failure_path.unlink(missing_ok=True)
        duration = time.perf_counter() - started
        print(
            f"{runtime_id}/{sid}: {execution.state} reason={execution.reason} "
            f"data_end={end.isoformat()} "
            f"active_events={execution.active_events} warmup_events={execution.warmup_events} "
            f"duration={duration:.3f}s engine={execution.engine_seconds:.3f}s "
            f"warmup={json.dumps(execution.warmup)}",
            flush=True,
        )
        if result_sink is not None:
            result_sink(
                ReferenceRefreshResult(
                    runtime_id,
                    sid,
                    execution.state,
                    execution.reason,
                    True,
                    duration,
                    end.isoformat(),
                    execution.active_events,
                    execution.warmup_events,
                    execution.engine_seconds,
                    execution.warmup,
                    tuple(warnings),
                )
            )
        return True
    except Exception as error:
        atomic_json(
            failure_path,
            {
                "attempted_at": moment.isoformat(),
                "identity": identity,
                "reason": str(error),
                "complete": False,
            },
        )
        attempted = plan.reason if plan is not None else "FULL_PRODUCER_UNAVAILABLE"
        duration = time.perf_counter() - started
        print(
            f"{runtime_id}/{sid}: FAILURE reason={attempted} error={error} "
            f"duration={duration:.3f}s",
            flush=True,
        )
        if result_sink is not None:
            result_sink(
                ReferenceRefreshResult(
                    runtime_id,
                    sid,
                    "FAILURE",
                    f"{attempted}:{error}",
                    False,
                    duration,
                    active_events=execution.active_events if execution else 0,
                    warmup_events=execution.warmup_events if execution else 0,
                    engine_seconds=execution.engine_seconds if execution else 0.0,
                    warmup=execution.warmup if execution else (),
                )
            )
        return False


def _funding_coverage(download, pair, *, venue, start, end, data_dir, as_of) -> dict:
    """Cache observation/failure evidence, while the stored series remains on disk."""
    result = download(pair, venue=venue, start=start, end=end, data_dir=data_dir, as_of=as_of)
    if not result.complete:
        return {"error": f"funding acquisition incomplete: {pair}: {result.unavailable_segments}"}
    return {
        "pair": pair,
        "complete": True,
        "first_observed": start.isoformat(),
        "observed_through": end.isoformat(),
        "last_settlement": None if result.frame.empty else result.frame["date"].max().isoformat(),
    }
