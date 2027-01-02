"""Project a finished engine run into the canonical run artifact and publish it.

The engine answers a run with the trades it closed and the equity it marked,
both held in memory. The canonical artifact is a different thing: an immutable
directory that attests what produced those numbers, so that reading it later
answers "what was run" and not only "what came out". This module is the seam
between the two, and it owns no simulation of its own.

What the caller states and what this layer derives is the whole design:

- The **specification** is stated. It carries instrument metadata -- settlement
  currency, tick size, quantity step -- that the loop never sees, because the
  loop trades instruments named by string. Deriving a specification here would
  invent those values and the manifest would attest a fiction.
- **The results and their provenance** are taken from the finished run and never
  from the caller. Trades, equity, data digests and strategy digests all come off
  the engine that was handed in, so there is no way to hand this layer one run's
  provenance and another run's numbers.
- **Run identity** -- the run's name, when the artifact was made -- may be left
  unstated, because neither names anything the run consumed. Anything the run
  did consume is either derived or stated in the specification.

Everything the caller does state is then held against the run that actually
happened, on names and on numbers both: a specification that disagrees with the
run about its instruments, its strategies, its capital or its costs is refused
rather than published, because an artifact whose manifest and datasets describe
different runs is worse than no artifact.
"""

from __future__ import annotations

import ast
import hashlib
import inspect
import json
import math
import secrets
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import numpy as np
import numpy.typing as npt
import pandas as pd

from ohlryn.backtest._validation import SpecValidationError
from ohlryn.backtest.accounting import CostComponent
from ohlryn.backtest.artifact_equity import utc_microsecond_column
from ohlryn.backtest.artifacts import (
    ArtifactDataset,
    ArtifactEquityColumns,
    LocalRunArtifactStore,
    RunArtifact,
    RunManifest,
    current_build_attestation,
)
from ohlryn.backtest.engine.loop import Backtester
from ohlryn.backtest.reporting import (
    CanonicalReportModel,
    EquityColumns,
    ReportSourceIdentity,
    build_report_model,
)
from ohlryn.backtest.spec import AccountSpec, BacktestSpec
from ohlryn.data import CandleFrame, format_timeframe, parse_timeframe
from ohlryn.data.series import MarketSeriesFrame
from ohlryn.models.trade import Order, PositionEffect, PositionSide, Trade
from ohlryn.strategy import IStrategy
from ohlryn.strategy.loader import SOURCE_PATH_ATTRIBUTE

_LIQUIDATION_TAG = "liquidation"
# The non-price series this layer knows how to attest, keyed by the suffix the
# run's data source files them under. A suffix absent from this map is refused
# rather than skipped: a series that decided the result and went unattested is
# the failure an artifact exists to rule out, so a new one has to be taught here
# before a run carrying it can publish.
_SERIES_KIND_BY_SUFFIX = {
    "funding_rate": "funding",
    "oi": "open_interest",
    "taker_volume": "taker_volume",
}
_DATA_FINGERPRINT_DOMAIN = b"ohlryn.engine-run.data-fingerprint.v1\0"
_STRATEGY_FINGERPRINT_DOMAIN = b"ohlryn.engine-run.strategy-fingerprint.v1\0"


class EngineArtifactError(ValueError):
    """Any reason a finished engine run could not be published as an artifact.

    Covers a specification that disagrees with the run, provenance that cannot
    be attested, a result the canonical record vocabulary refuses, and a store
    that could not be written. They are one type because the caller's move is
    the same for all of them: nothing was published, and the run has to be
    described or stored differently before it can be.
    """


@dataclass(frozen=True, slots=True)
class EngineRunPublication:
    """The published artifact, where it landed, and this run's summary.

    ``report`` is a convenience for the caller of this one run and never an
    artifact member, which is why it lives here rather than on the artifact it
    was derived from.
    """

    artifact: RunArtifact
    artifact_path: Path
    report: Mapping[str, Any]


def publish_engine_run(
    engine: Backtester,
    *,
    spec: BacktestSpec,
    output_root: Path,
    run_id: str | None = None,
    created_at: datetime | None = None,
) -> EngineRunPublication:
    """Publish one finished engine run as an immutable canonical artifact.

    Call this after ``engine.run()`` has returned. The results are read back off
    the engine rather than passed in, so the artifact's datasets and its
    provenance cannot come from two different runs.

    Args:
        engine: the backtester that has already run.
        spec: the resolved specification this run was configured from. Held
            against the engine before anything is written.
        output_root: the store root a new run directory is created under.
        run_id: this run's name. Generated when unstated; either way the
            manifest records it. A name is not an input the run could have
            consumed, so inventing one attests nothing false.
        created_at: when this artifact was made. Defaults to now. This is the
            artifact's own timestamp, not a measurement of when the simulated
            run began -- the run's window lives in the specification.

    Returns:
        The published artifact, its path, and this run's summary.

    Raises:
        EngineArtifactError: for every reason the run could not be published.
    """

    artifact = build_engine_artifact(
        engine,
        spec=spec,
        run_id=run_id,
        created_at=created_at,
    )
    report = _report(artifact.manifest, engine, engine.repository.trades)
    try:
        artifact_path = LocalRunArtifactStore(output_root).write(artifact)
    except (OSError, SpecValidationError, RuntimeError) as exc:
        raise EngineArtifactError(f"could not publish run artifact: {exc}") from exc
    return EngineRunPublication(artifact, artifact_path, report)


def build_engine_artifact(
    engine: Backtester,
    *,
    spec: BacktestSpec,
    run_id: str | None = None,
    created_at: datetime | None = None,
) -> RunArtifact:
    """Project a finished Python run without writing; publication owns the sink."""
    if not isinstance(engine, Backtester):
        raise EngineArtifactError("a run artifact is published from a Backtester")
    if not isinstance(spec, BacktestSpec):
        raise EngineArtifactError("a run artifact is published against a BacktestSpec")

    resolved_run_id = run_id if run_id is not None else _generate_run_id()
    moment = created_at if created_at is not None else datetime.now(UTC)

    manifest = _build_manifest(
        engine,
        spec=spec,
        run_id=resolved_run_id,
        created_at=moment,
    )
    trades = engine.repository.trades
    try:
        artifact = RunArtifact(
            manifest,
            trades=ArtifactDataset.present(_trade_records(resolved_run_id, trades, engine)),
            equity=_equity_columns(engine.executor.equity_curve),
            costs=ArtifactDataset.present(_cost_records(resolved_run_id, engine, trades)),
            liquidations=ArtifactDataset.present(_liquidation_records(resolved_run_id, trades)),
            orders=ArtifactDataset.present(_order_records(resolved_run_id, trades, engine)),
            report_charts=tuple(getattr(engine, "report_charts", ())),
        )
    except SpecValidationError as exc:
        # The canonical record vocabulary is narrower than what the engine holds
        # -- it closes the equity keys and floors a close mark at zero -- so a
        # run can produce observations it refuses. That is a publishing failure
        # rather than a foreign error escaping this call.
        raise EngineArtifactError(f"the run cannot be recorded canonically: {exc}") from exc
    if engine.fx_book is not None:
        _report(manifest, engine, trades)
    return artifact


def project_engine_run(
    engine: Backtester,
    *,
    spec: BacktestSpec,
    run_id: str,
) -> CanonicalReportModel:
    """Read a finished run's results as a report model, writing nothing.

    Call this after ``engine.run()`` has returned, in place of publishing, when
    the run is a means rather than a result. A walk-forward search runs one
    backtest per candidate per window -- tens of thousands of them -- and needs
    each one only long enough to score it. Publishing every one would write an
    artifact, a manifest and a fingerprint for a number that is discarded as
    soon as the window has a winner.

    The datasets are the same records ``publish_engine_run`` writes, read
    through the same mappers the artifact reader uses, so a score computed here
    and a report published from the same run cannot disagree.

    What this does not produce is provenance. Nothing was written, so there is
    no content to fingerprint and nothing to attest; the model says so rather
    than carrying a digest of something that does not exist. A run whose result
    has to be defensible is published, not projected.
    """

    trades = engine.repository.trades
    return build_report_model(
        ReportSourceIdentity.unpublished(
            run_id,
            reporting_currency=cast(AccountSpec, spec.account).settlement_currency,
            account_trade_mdd=spec.account.fx_conversion is not None,
        ),
        trades=cast("list[Any]", _trade_records(run_id, trades, engine)),
        equity=_report_equity(engine.executor.equity_curve),
        costs=cast("list[Any]", _cost_records(run_id, engine, trades)),
        liquidations=cast("list[Any]", _liquidation_records(run_id, trades)),
        orders=cast("list[Any]", _order_records(run_id, trades, engine)),
    )


def _build_manifest(
    engine: Backtester,
    *,
    spec: BacktestSpec,
    run_id: str,
    created_at: datetime,
) -> RunManifest:
    _require_same_membership(
        "strategy",
        stated=_stated_strategy_ids(spec),
        executed=set(_engine_strategy_ids(engine)),
    )
    instrument_ids = {instrument.id for instrument in spec.instruments}
    _require_same_membership(
        "instrument",
        stated=instrument_ids,
        executed=set(engine.pairs),
    )
    _require_same_configuration(spec, engine)
    try:
        return RunManifest(
            run_id=run_id,
            created_at=created_at,
            spec=spec,
            strategy_fingerprints=_strategy_fingerprints(engine),
            data_fingerprints=_data_fingerprints(engine, instrument_ids),
            schedule_fingerprints=_schedule_fingerprints(engine),
            schedule_sources=_schedule_sources(spec),
            series_fingerprints=_series_fingerprints(engine),
            input_sources=dict(getattr(engine.data_provider, "input_receipts", {})),
            missing_sessions=missing_sessions(engine),
            build_attestation=current_build_attestation(),
        )
    except SpecValidationError as exc:
        raise EngineArtifactError(f"invalid run provenance: {exc}") from exc


def missing_sessions(engine: Backtester) -> dict[str, list[str]]:
    """Each instrument's sessions its session candles were not built for, as ISO dates."""

    found: dict[str, set[str]] = {}
    for strategy in engine.strategy_map.values():
        for pair, dates in getattr(strategy.dp, "missing_sessions", {}).items():
            found.setdefault(pair, set()).update(day.isoformat() for day in dates)
    return {pair: sorted(dates) for pair, dates in sorted(found.items()) if dates}


def _require_same_membership(label: str, *, stated: set[str], executed: set[str]) -> None:
    """Refuse a specification that describes a different run than the one executed.

    Both directions matter and they fail differently. Something stated but not
    executed makes the manifest attest work that never happened; something
    executed but not stated leaves real trades outside the provenance the
    artifact claims to cover.
    """

    if stated == executed:
        return
    unexecuted = sorted(stated - executed)
    unstated = sorted(executed - stated)
    detail = []
    if unexecuted:
        detail.append(f"stated but not executed: {unexecuted}")
    if unstated:
        detail.append(f"executed but not stated: {unstated}")
    raise EngineArtifactError(f"{label} membership differs from the run; {'; '.join(detail)}")


def _require_same_configuration(spec: BacktestSpec, engine: Backtester) -> None:
    """Refuse a specification whose numbers are not the ones the run used.

    Matching instrument and strategy names is not enough. Every value below was
    handed to the engine as well as written down in the specification, and a
    report reading the manifest computes returns, leverage and cost ratios from
    the written-down copy. A specification claiming capital the run never had
    would publish a run whose own summary contradicts its manifest, with nothing
    anywhere reporting an error.

    Only values that exist on both sides are checked. What does not, and so
    remains the caller's uncorroborated word: the calendar, the execution and
    mark policies, the settlement currency and any FX conversion, and the
    funding *rate* (the run reads funding from data rather than from the
    specification). The account's margin permissions now do exist on both
    sides: strategy leverage remains position-level, while the engine carries
    the optional account ceiling and naked-short permission it enforced at
    fills.

    Instrument metadata is a narrower gap than it was. A run assembled from a
    specification is handed that specification's registry, so its multipliers
    and currencies cannot disagree with what is written down. An engine built
    by hand and published against a specification still can, because nothing
    below compares the two registries.

    The engine's portfolio-margin setting is the mirror image -- an input the
    run used that the specification has no field for, so the manifest cannot say
    whether collateral was netted across instruments.
    """

    for instrument in spec.instruments:
        actual = engine.executor.instrument(instrument.id)
        for field in ("quantity_step", "min_quantity", "min_notional", "rule_history"):
            if getattr(instrument, field) != getattr(actual, field):
                raise EngineArtifactError(
                    f"instrument {instrument.id} {field} differs from the run"
                )

    if spec.account.fx_conversion is not None or engine.executor._fx_conversion is not None:
        if spec.account.settlement_currency != engine.executor.settlement_currency:
            raise EngineArtifactError("stated account settlement currency differs from the run")
        if spec.account.fx_conversion != engine.executor._fx_conversion:
            raise EngineArtifactError("stated account FX conversion differs from the run")

    for label, stated, executed in (
        ("account initial_cash", spec.account.initial_cash, engine.executor.initial_capital),
        (
            "liquidation_policy maintenance_margin_rate",
            spec.liquidation_policy.maintenance_margin_rate,
            engine.maintenance_margin_rate,
        ),
    ):
        if float(stated) != float(executed):
            raise EngineArtifactError(
                f"stated {label} {stated!r} is not the {executed!r} the run used"
            )
    for strategy_id in _stated_strategy_ids(spec):
        stated_cost = spec.cost_model_for(strategy_id)
        executed_cost = engine.executor.cost_model_for(strategy_id)
        for component in ("commission", "slippage", "effective_maker_commission"):
            stated_rate = getattr(stated_cost, component).rate
            executed_rate = getattr(executed_cost, component).rate
            if float(stated_rate) != float(executed_rate):
                raise EngineArtifactError(
                    f"stated strategy {strategy_id!r} {component} rate {stated_rate!r} "
                    f"is not the {executed_rate!r} the run used"
                )
        if stated_cost.funding.enabled != engine.funding_enabled_for(strategy_id):
            raise EngineArtifactError(
                f"stated strategy {strategy_id!r} funding enabled "
                f"{stated_cost.funding.enabled!r} is not the "
                f"{engine.funding_enabled_for(strategy_id)!r} the run used"
            )
    if spec.account.margin.policy is not engine.margin_mode:
        raise EngineArtifactError(
            f"stated account margin policy {spec.account.margin.policy.value!r} is not the "
            f"{engine.margin_mode.value!r} the run used"
        )
    if spec.account.margin.max_leverage != engine.account_margin.max_leverage:
        raise EngineArtifactError(
            "stated account margin max_leverage "
            f"{spec.account.margin.max_leverage!r} is not the "
            f"{engine.account_margin.max_leverage!r} the run used"
        )
    if spec.account.margin.short_enabled is not engine.account_margin.short_enabled:
        raise EngineArtifactError(
            "stated account margin short_enabled "
            f"{spec.account.margin.short_enabled!r} is not the "
            f"{engine.account_margin.short_enabled!r} the run used"
        )


def _stated_strategy_ids(spec: BacktestSpec) -> set[str]:
    ids: set[str] = set()
    for strategy in spec.strategies:
        identifier = strategy.payload.get("id")
        if type(identifier) is not str or not identifier:
            raise EngineArtifactError("every stated strategy needs a string id")
        ids.add(identifier)
    return ids


def _engine_strategy_ids(engine: Backtester) -> list[str]:
    return sorted({strategy_id for _pair, strategy_id in engine.strategy_map})


def _strategy_classes(engine: Backtester, strategy_id: str) -> set[type]:
    return {
        type(strategy)
        for (_pair, sid), strategy in engine.strategy_map.items()
        if sid == strategy_id
    }


def _strategy_fingerprints(engine: Backtester) -> dict[str, str]:
    """Attest every strategy this run assembled, by the one shared definition."""

    fingerprints: dict[str, str] = {}
    for strategy_id in _engine_strategy_ids(engine):
        classes = _strategy_classes(engine, strategy_id)
        if len(classes) != 1:
            # One name over two definitions cannot be attested by either: the
            # artifact would name a source that decided only some of the trades.
            named = sorted(strategy_class.__name__ for strategy_class in classes)
            raise EngineArtifactError(f"strategy {strategy_id} ran as more than one class: {named}")
        try:
            fingerprints[strategy_id] = strategy_source_fingerprint(classes.pop())
        except ValueError as exc:
            raise EngineArtifactError(f"cannot attest strategy {strategy_id}: {exc}") from exc
    return fingerprints


def strategy_source_fingerprint(strategy_class: type) -> str:
    """Attest one strategy by the source of every class it was assembled from.

    The whole inheritance chain is covered, not only the class that was named:
    signal logic put on a base class would otherwise be free to change while the
    fingerprint stood still. What is still not covered, and cannot be from here,
    is anything the class merely calls -- module-level helpers, indicator
    libraries, imported utilities. The digest attests the strategy's own
    definition, not the closure of everything it can reach.

    Public because a release lock attests the same strategy the run did, and two
    definitions of "the same" would let a lock bind a source the backtest never
    read. There is one definition and both modes call it.
    """

    digest = hashlib.sha256()
    digest.update(_STRATEGY_FINGERPRINT_DOMAIN)
    for ancestor in reversed(_attested_ancestors(strategy_class)):
        source = _defining_source(ancestor)
        if source is None:
            raise ValueError(
                f"{ancestor.__name__} has no source file that defines it, and a name "
                "attests nothing"
            )
        # Named by qualname and not by module: a class loaded from a caller's
        # workspace takes a synthetic module name derived from the directory it
        # was read from, so including it would make the same strategy attest
        # differently after being moved or copied. The file itself already
        # separates two classes that share a name.
        digest.update(f"{ancestor.__qualname__}\0".encode())
        digest.update(source)
    return digest.hexdigest()


def native_strategy_fingerprint(
    implementation_digest: str, class_name: str, source_fingerprint: str
) -> str:
    """What a native (Rust) backend run attests for one strategy.

    The backend ran a port, so its run binds the Python source digest to the
    implementation that executed it. Generation, live verification and report
    restoration all derive the value here so they cannot drift apart. The format
    is persisted in published runs and must not change.
    """

    return hashlib.sha256(
        f"ohlryn.native.strategy.v1\0{implementation_digest}\0{class_name}\0"
        f"{source_fingerprint}".encode()
    ).hexdigest()


def native_implementation_digest(backend: object) -> str | None:
    """The implementation digest a manifest `backend` records, or None if not native.

    A native backend is named `<name>.rust` and versioned `<version>+<digest>`.
    """

    if not isinstance(backend, dict):
        return None
    name, version = backend.get("name"), backend.get("version")
    if not isinstance(name, str) or not name.endswith(".rust") or not isinstance(version, str):
        return None
    digest = version.partition("+")[2]
    return digest or None


def _attested_ancestors(cls: type) -> list[type]:
    """The classes a strategy was assembled from, down to the contract it implements.

    Everything the strategy contract itself is built on is left out, because it
    is the language's rather than anyone's strategy: digesting `abc` would make
    a run's provenance a function of the interpreter's patch release, so an
    upgrade that touched a comment there would change every artifact ever
    published while no strategy had changed at all.

    They are excluded by identity rather than by a guess about which files look
    like the interpreter's. A guess would have to be wrong quietly -- a class it
    misjudged would be skipped rather than refused -- and a class assembled at
    runtime is not distinguishable from the interpreter's own by module or by
    file. The contract itself is kept: it is ours, and a change to it changes
    what every strategy is.
    """

    # Everything the contract itself stands on is excluded by identity rather
    # than by position: `IStrategy` is not last in the ancestry once a mixin is
    # present, so truncating there would drop the mixin -- skipping a class that
    # someone wrote, which is the outcome this is meant to rule out. The
    # contract is kept, because it is ours and a change to it changes what every
    # strategy is.
    beneath_the_contract = set(IStrategy.__mro__) - {IStrategy}
    return [
        ancestor
        for ancestor in cls.__mro__
        if ancestor is not object and ancestor not in beneath_the_contract
    ]


def _defining_source(cls: type) -> bytes | None:
    """Read the file a class was written in, or refuse if it was not written.

    Two things have to be true and they are checked separately. A file has to be
    locatable, which ``inspect`` alone cannot always do here: the canonical
    strategy loader unregisters a workspace module once it has run, precisely so
    a caller's directory cannot shadow later imports, and after that the import
    system can no longer name the file. The class objects outlive that, and the
    functions they define still carry the file they were compiled from.

    The class also has to be *defined* in that file. A class assembled at
    runtime inherits its ``__module__`` from wherever ``type()`` was called, so
    locating a file for it succeeds and attests a file that never mentions it.
    Parsing settles that question directly rather than trusting the name.

    The whole file is digested rather than the class's own lines. A strategy is
    not separable from the module-level constants and helpers it was written
    against, so hashing the file is the stricter answer as well as the simpler
    one.
    """

    filename = _defining_file(cls)
    if filename is None:
        return None
    try:
        source = Path(filename).read_bytes()
    except OSError:
        return None
    if not _defines_class(source, cls.__name__):
        return None
    return source


def _defining_file(cls: type) -> str | None:
    """Name the file a class was written in, by three lookups in order.

    A class the canonical loader read from a workspace carries the path it was
    read from, because after that load the import system can no longer name the
    file. Otherwise the import system answers, which is right even for a class
    that defines nothing of its own. Only when both are silent are the class's
    own functions asked, and then only functions it declared itself: a class
    body carries machinery the metaclass put there, and that machinery's file
    is not the class's.
    """

    recorded = cls.__dict__.get(SOURCE_PATH_ATTRIBUTE)
    if isinstance(recorded, str):
        return recorded
    try:
        return inspect.getfile(cls)
    except (OSError, TypeError):
        pass
    for name, attribute in vars(cls).items():
        function = getattr(attribute, "__func__", attribute)
        code = getattr(function, "__code__", None)
        if code is not None and getattr(function, "__qualname__", "").endswith(f".{name}"):
            return code.co_filename
    return None


def _defines_class(source: bytes, name: str) -> bool:
    """Whether this source actually contains a class statement of that name."""

    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return False
    return any(isinstance(node, ast.ClassDef) and node.name == name for node in ast.walk(tree))


def _data_fingerprints(engine: Backtester, instrument_ids: set[str]) -> dict[str, str]:
    """Attest each instrument by the candles the run actually read for it.

    An instrument may be read at more than one timeframe, because a strategy
    can ask for an informative series alongside the one it trades. All of them
    decided the result, so all of them are covered, combined under a domain
    separator so the digest cannot be confused with a single frame's own.
    """

    fingerprints: dict[str, str] = {}
    for instrument_id in sorted(instrument_ids):
        frames = _candle_fingerprints(engine, instrument_id)
        if not frames:
            raise EngineArtifactError(
                f"cannot attest instrument {instrument_id}: the run read no candles for it"
            )
        if len(frames) == 1:
            fingerprints[instrument_id] = frames[0][1]
            continue
        digest = hashlib.sha256()
        digest.update(_DATA_FINGERPRINT_DOMAIN)
        for timeframe, fingerprint in frames:
            digest.update(f"{timeframe}:{fingerprint}\n".encode())
        fingerprints[instrument_id] = digest.hexdigest()
    return fingerprints


def _candle_fingerprints(engine: Backtester, instrument_id: str) -> list[tuple[str, str]]:
    """Fingerprint one instrument's price frames, keyed by the duration each covers.

    The duration rather than the spelling identifies a frame, because the reader
    the values are read back through is duration-keyed: two spellings of one
    duration name one frame, and covering both would attest the same candles
    twice under different names.
    """

    found: dict[str, str] = {}
    for key, frame in sorted(engine.data_provider.dataframes.items(), key=_sortable_key):
        # The run's data source files price frames under (instrument, timeframe)
        # and everything else under a third element naming the series.
        if len(key) != 2:
            continue
        pair, timeframe = key
        if pair != instrument_id:
            continue
        if frame.empty and not engine.data_provider.has_loaded_candle_file(pair, timeframe):
            continue
        duration = format_timeframe(parse_timeframe(timeframe))
        if duration in found:
            # The reader these are read back through is duration-keyed, so one
            # of two spellings of one duration would answer every read and the
            # other would vanish. Publishing either as though it were the frame
            # the run used would attest a choice nothing recorded.
            raise EngineArtifactError(
                f"the run read {instrument_id} at {duration} under more than one spelling; "
                "only one of them is readable back"
            )
        found[duration] = _frame_fingerprint(engine, instrument_id, timeframe, frame)
    return sorted(found.items())


def _frame_fingerprint(
    engine: Backtester, instrument_id: str, timeframe: str, frame: pd.DataFrame
) -> str:
    """One loaded frame's fingerprint, asked of the source when it can answer by columns."""

    if frame.empty:
        # CandleFrame deliberately requires observations. A stored candidate
        # outside this historical window has none, so attest that bounded
        # absence separately rather than inventing a candle or dropping its id.
        snapshot = {
            "state": "no-visible-candles",
            "instrument_id": instrument_id,
            "timeframe": timeframe,
            "start": engine.data_provider.start_date.isoformat(),
            "end": engine.data_provider.end_date.isoformat(),
        }
        return hashlib.sha256(
            b"ohlryn.empty-historical-candles.v1\0"
            + json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
    by_columns = getattr(engine.data_provider, "candle_fingerprint", None)
    if by_columns is not None:
        return str(by_columns(instrument_id, timeframe, frame))
    candles = _read_whole_frame(engine, instrument_id, timeframe, frame)
    if candles is None:
        raise EngineArtifactError(
            f"cannot attest instrument {instrument_id} at {timeframe}: the run's "
            "candles are not readable through the point-in-time contract"
        )
    return candles.fingerprint()


def _read_whole_frame(
    engine: Backtester,
    instrument_id: str,
    timeframe: str,
    frame: pd.DataFrame,
) -> CandleFrame | None:
    """Read back every candle of one loaded frame through the canonical reader.

    The reader answers point in time, so it is asked as of the close of the last
    candle the frame holds; anything earlier would attest a prefix of what the
    run read. It answers nothing at all for a frame it never published, which is
    why the return is optional.
    """

    duration = parse_timeframe(timeframe)
    last_open = _as_utc(frame["date"].iloc[-1])
    return engine.data_provider.read_candles(
        instrument_id,
        duration,
        as_of=last_open + duration,
    )


def _series_fingerprints(engine: Backtester) -> dict[str, str]:
    """Attest every non-price series the run read, keyed as its canonical kind."""

    fingerprints: dict[str, str] = {}
    for key, frame in sorted(engine.data_provider.dataframes.items(), key=_sortable_key):
        if len(key) != 2 or key[0] in engine.pairs or frame.empty:
            continue
        pair, timeframe = key
        market_type, exchange = engine.data_provider.pair_market_map[pair]
        fingerprints[
            f"aux:{market_type.value}:{exchange}:{pair}:{format_timeframe(parse_timeframe(timeframe))}"
        ] = _frame_fingerprint(engine, pair, timeframe, frame)
    for key, frame in sorted(engine.data_provider.dataframes.items(), key=_sortable_key):
        if len(key) != 3:
            continue
        pair, timeframe, suffix = key
        kind = _SERIES_KIND_BY_SUFFIX.get(suffix)
        if kind is None:
            raise EngineArtifactError(
                f"cannot attest the {suffix!r} series the run read for {pair}: this layer "
                "has no canonical series kind for it"
            )
        # Funding preflight distinguishes a present zero-row file from a
        # missing input before publication, so its empty canonical frame is an
        # input receipt. Legacy strategy-loaded interval series still use an
        # empty cache value for "not found" and therefore cannot attest it.
        if frame.empty and kind != "funding":
            continue
        duration = parse_timeframe(timeframe)
        try:
            series = MarketSeriesFrame(pair, kind, duration, frame)
        except SpecValidationError as exc:
            raise EngineArtifactError(
                f"cannot attest the {kind} series the run read for {pair}: {exc}"
            ) from exc
        fingerprints[f"{pair}:{kind}:{format_timeframe(duration)}"] = series.fingerprint()
    if engine.fx_book is not None:
        fingerprints.update(engine.fx_book.fingerprints)
    return fingerprints


def _schedule_fingerprints(engine: Backtester) -> dict[str, str]:
    """Attest the parameter schedule of every strategy that runs on one.

    A schedule takes its values from a document the configuration only names, so
    the name alone would attest a run whose parameters it cannot rebuild. Only
    scheduled strategies appear; the rest carry nothing.

    One strategy can run on more than one schedule, because a per-instrument
    parameter override gives that instrument its own instance. All of them are
    digested together, which attests every schedule the run used without
    recording which instrument took which. That is lossless for the question the
    fingerprint answers -- whether the scheduled inputs changed -- so it is
    covered here rather than refused. It is deliberately unlike the strategy
    digest, which refuses one name over two classes: there the sources are what
    is being attested, and neither could stand for the run.
    """

    fingerprints: dict[str, str] = {}
    for strategy_id in _engine_strategy_ids(engine):
        schedules = {
            _canonical_schedule_text(strategy.param_schedule)
            for (_pair, sid), strategy in engine.strategy_map.items()
            if sid == strategy_id and getattr(strategy, "param_schedule", None)
        }
        if not schedules:
            continue
        digest = hashlib.sha256()
        for text in sorted(schedules):
            digest.update(text.encode("utf-8"))
        fingerprints[strategy_id] = digest.hexdigest()
    return fingerprints


def _schedule_sources(spec: BacktestSpec) -> dict[str, dict[str, str | None]]:
    """Record where each resolved schedule came from, including inline ones."""

    from ohlryn.backtest.engine.assembly import _plain

    sources = {key: dict(value) for key, value in spec.schedule_sources.items()}
    for strategy in spec.strategies:
        payload = strategy.payload
        schedule = payload.get("parameter_schedule")
        if not schedule or payload["id"] in sources:
            continue
        content = json.dumps(
            _plain(schedule), sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        sources[payload["id"]] = {
            "source": "inline",
            "path": None,
            "content_hash": hashlib.sha256(content.encode("utf-8")).hexdigest(),
        }
    return sources


def _canonical_schedule_text(schedule: Sequence[Mapping[str, Any]]) -> str:
    try:
        return json.dumps(
            [dict(entry) for entry in schedule],
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            default=str,
        )
    except (TypeError, ValueError) as exc:
        raise EngineArtifactError(f"cannot attest a parameter schedule: {exc}") from exc


def _trade_id(run_id: str, index: int) -> str:
    return _event_id(run_id, "trade", index)


def _event_id(run_id: str, kind: str, index: int) -> str:
    """Number one stream's records within a run, in one shape for every stream."""

    return f"{run_id}:{kind}:{index:08d}"


def _ordered_trades(trades: Sequence[Trade]) -> list[Trade]:
    """Number the run's positions the way it opened them.

    The engine identifies a position by the instrument and strategy holding it,
    which repeats across a run that re-enters, so the datasets need an order of
    their own. Opening time gives one that is the same on every read.
    """

    return sorted(trades, key=lambda held: held.entry_date)


def _account_position_id(trade: Trade) -> str:
    position_id = trade.custom_data.get("_account_position_id")
    if type(position_id) is not str:
        raise EngineArtifactError(f"FX trade {trade.pair} has no account position receipt")
    return position_id


def _allocated_net_pnl(
    fills: Sequence[Any], position_id: str, funding: float
) -> tuple[float, float]:
    """Allocate entry fees to closed and still-open units of one position."""
    quantity = 0.0
    remaining_entry_fee = 0.0
    realized_net = -funding
    for fill in fills:
        if fill.position_id != position_id:
            continue
        if fill.effect in {PositionEffect.OPEN, PositionEffect.ADD}:
            quantity += float(fill.quantity)
            remaining_entry_fee += float(fill.commission)
            continue
        if quantity <= 0 or fill.quantity > quantity + 1e-9:
            raise EngineArtifactError(f"FX trade {position_id} has inconsistent fill quantity")
        fee_share = remaining_entry_fee * min(1.0, float(fill.quantity) / quantity)
        remaining_entry_fee -= fee_share
        quantity -= float(fill.quantity)
        realized_net += float(fill.realized_pnl) - fee_share - float(fill.commission)
    return realized_net, remaining_entry_fee


def _trade_records(
    run_id: str, trades: Sequence[Trade], engine: Backtester | None = None
) -> list[dict[str, Any]]:
    """Project the run's positions into the canonical trade dataset."""

    fx = engine is not None and engine.fx_book is not None
    snapshot = engine.executor._ledger.snapshot() if fx else None
    closed = {item.position_id: item for item in snapshot.trades} if snapshot else {}
    open_positions = (
        {item.position_id: item for item in snapshot.open_positions} if snapshot else {}
    )
    funding = {}
    if snapshot:
        for event in snapshot.costs.events:
            if event.component is CostComponent.FUNDING:
                position_id = event.application_id.split(":funding:", 1)[0]
                funding[position_id] = funding.get(position_id, 0) + event.amount
    open_unrealized = (
        engine.executor._ledger.unrealized_by_position(
            engine.executor._account_marks(engine.executor._current_prices),
            engine.executor._current_time,
        )
        if fx and engine is not None
        else {}
    )
    records: list[dict[str, Any]] = []
    for index, trade in enumerate(_ordered_trades(trades)):
        entered = sum(
            order.amount
            for order in trade.orders
            if order.is_filled
            and order.position_effect in {PositionEffect.OPEN, PositionEffect.ADD}
        )
        record: dict[str, Any] = {
            "trade_id": _trade_id(run_id, index),
            "strategy_id": trade.strategy_id,
            "instrument_id": trade.pair,
            "side": "long" if trade.side is PositionSide.LONG else "short",
            # The round trip's aggregate: a position that scaled in entered more
            # than it opened with, and a report measuring exposure has to see
            # everything that was filled.
            "quantity": _number(entered),
            # The average cost the position was carrying when it closed, which
            # is the basis its results were priced against. A scale-in moves it;
            # a partial exit leaves it alone, so it is not the entry notional
            # divided by `quantity` once a trade did both. The sibling producer
            # publishes the same quantity under this name.
            "entry_execution_price": _number(trade.current_average_price),
            "entry_time": _timestamp(trade.entry_date),
            # What the position risked when it opened, never overwritten by a
            # later scale-in, so pricing the opening stop against them measures
            # the risk actually taken. The stop is written even when null: "this
            # position stated no risk" is an answer, and an omitted key could not
            # be told from a producer that records no stops at all.
            "initial_quantity": _number(trade.amount),
            "initial_entry_price": _number(trade.entry_price),
            "initial_stop_loss": _optional_number(trade.initial_stop_loss),
            # Price profit before costs. Slippage is already inside the fill
            # prices this is measured from, so only commission and funding are
            # subtracted for the net.
            "gross_pnl": _number(trade.pnl),
            "net_pnl": _number(trade.pnl - trade.fees - trade.funding_fee),
            "funding": _number(trade.funding_fee),
        }
        if fx:
            assert engine is not None
            position_id = _account_position_id(trade)
            closed_receipt = closed.get(position_id)
            open_receipt = open_positions.get(position_id)
            if closed_receipt is None and open_receipt is None:
                raise EngineArtifactError(f"FX trade {trade.pair} has no ledger receipt")
            native_gross = record["gross_pnl"]
            native_net = record["net_pnl"]
            if closed_receipt is not None:
                gross = closed_receipt.gross_pnl
                net = closed_receipt.net_pnl - funding.get(position_id, 0)
            else:
                assert open_receipt is not None
                gross = open_receipt.realized_pnl
                net = (
                    gross
                    - open_receipt.entry_commission
                    - open_receipt.reduce_commission
                    - funding.get(position_id, 0)
                )
            assert snapshot is not None
            realized_net, remaining_entry_fee = _allocated_net_pnl(
                snapshot.fills, position_id, funding.get(position_id, 0)
            )
            record.update(
                {
                    "gross_pnl": _number(gross),
                    "net_pnl": _number(net),
                    "funding": _number(funding.get(position_id, 0)),
                    "realized_net_pnl": _number(realized_net),
                    "unrealized_net_pnl": _number(
                        open_unrealized.get(position_id, 0) - remaining_entry_fee
                    ),
                    "native_gross_pnl": native_gross,
                    "native_net_pnl": native_net,
                    "native_currency": engine.executor.instrument(trade.pair).settlement_currency,
                    "reporting_currency": engine.executor.settlement_currency,
                }
            )
        if trade.exit_date is not None:
            record["exit_time"] = _timestamp(trade.exit_date)
        if not trade.is_open:
            record["exit_reason"] = trade.custom_data.get("exit_tag") or "signal"
        records.append(record)
    return records


# The published effect vocabulary, pinned rather than read off the enum. The
# values happen to match today, and writing `position_effect.value` would emit
# the same bytes -- but then renaming an enum member would silently rewrite
# every artifact's order stream.
_ORDER_EFFECTS = {
    PositionEffect.OPEN: "open",
    PositionEffect.ADD: "add",
    PositionEffect.REDUCE: "reduce",
    PositionEffect.CLOSE: "close",
}


def _order_records(
    run_id: str, trades: Sequence[Trade], engine: Backtester | None = None
) -> list[dict[str, Any]]:
    """Project every fill the run executed into the canonical order dataset.

    The trade dataset states a round trip, which is enough to say what a
    position ended up doing but not how it got there. A strategy that scales in
    or unwinds in pieces has its whole behavior inside a trade, and without the
    fills a report can only see the aggregate.

    Only filled orders are published: an order that never filled moved no
    position and banked nothing, and admitting it would put rows in the stream
    that no other dataset can be joined against.

    Each record names the trade it belongs to with the same id the trade dataset
    gives it, so the two streams join. `realized_pnl` is the amount this fill
    banked against the average the position held at that moment -- summed over a
    trade's fills it is exactly that trade's `gross_pnl`, which is what lets a
    report attribute a result to when it was taken rather than to when the
    position happened to close.
    """

    fx = engine is not None and engine.fx_book is not None
    account_fills: dict[int, Any] = {}
    if fx:
        assert engine is not None
        by_position: dict[str, list[Any]] = {}
        for fill in engine.executor._ledger.snapshot().fills:
            by_position.setdefault(fill.position_id, []).append(fill)
        for trade in trades:
            orders = [order for order in trade.orders if order.is_filled]
            receipts = by_position.get(_account_position_id(trade), [])
            if len(orders) != len(receipts):
                raise EngineArtifactError(f"FX order receipts do not match {trade.pair}")
            for order, receipt in zip(orders, receipts, strict=True):
                if order.position_effect is not receipt.effect:
                    raise EngineArtifactError(
                        f"FX order effect differs from ledger for {trade.pair}"
                    )
                account_fills[id(order)] = receipt
    fills: list[tuple[datetime, str, str, Order]] = []
    for index, trade in enumerate(_ordered_trades(trades)):
        trade_id = _trade_id(run_id, index)
        for order in trade.orders:
            if not order.is_filled:
                continue
            fills.append((_as_utc(order.timestamp), _order_ordering_key(order), trade_id, order))

    fills.sort(key=lambda fill: (fill[0], fill[1]))
    return [
        {
            "event_id": _event_id(run_id, "order", index),
            "trade_id": trade_id,
            "timestamp": _timestamp(moment),
            "effect": _ORDER_EFFECTS[order.position_effect],
            # What was asked for and what it got. The pair is the run's own
            # record of slippage on this fill; either alone loses it.
            "requested_price": _number(order.price),
            "fill_price": _number(order.avg_price),
            "quantity": _number(order.amount),
            "realized_pnl": _number(
                account_fills[id(order)].realized_pnl if fx else order.realized_pnl
            ),
            "commission": _number(account_fills[id(order)].commission if fx else order.fees),
            "slippage": _number(account_fills[id(order)].slippage if fx else order.slippage),
            **(
                {
                    "native_realized_pnl": _number(order.realized_pnl),
                    "native_notional": _number(account_fills[id(order)].native_execution_notional),
                    "account_notional": _number(account_fills[id(order)].execution_notional),
                    "native_commission": _number(account_fills[id(order)].native_commission),
                    "account_commission": _number(account_fills[id(order)].commission),
                    "fx_rate": _number(account_fills[id(order)].fx_rate),
                    "fx_available_at": (
                        _timestamp(account_fills[id(order)].fx_available_at)
                        if account_fills[id(order)].fx_available_at is not None
                        else None
                    ),
                    "fx_observed_at": (
                        _timestamp(account_fills[id(order)].fx_observed_at)
                        if account_fills[id(order)].fx_observed_at is not None
                        else None
                    ),
                    "native_currency": engine.executor.instrument(order.symbol).settlement_currency,
                    "reporting_currency": engine.executor.settlement_currency,
                }
                if fx and engine is not None
                else {}
            ),
        }
        | _quantity_rule_field(engine, order.symbol, order.tag, moment)
        for index, (moment, _key, trade_id, order) in enumerate(fills)
    ]


def _quantity_rule_field(engine, symbol, tag, moment) -> dict[str, Any]:
    if engine is None:
        return {}
    from ohlryn.backtest.engine.portfolio import order_quantity_rule

    rule = order_quantity_rule(engine.executor.instrument(symbol), tag, moment)
    return {} if rule is None else {"quantity_rule": rule}


def _order_ordering_key(order: Order) -> str:
    """Break ties between fills executed at the same instant, reproducibly.

    Padding and the per-format prefix carry the same reasoning as
    `_cost_ordering_key`, which states it in full.
    """

    identifier = order.order_id
    if identifier.isdecimal():
        return f"fill:{int(identifier):020d}"
    return f"fill-unnumbered:{identifier}"


@dataclass(frozen=True, slots=True)
class _Curve:
    """The engine's equity observations laid out as columns, before any contract.

    An optional mark is a column only when every observation carried it;
    ``partial`` names the marks some observations carried and others did not.
    """

    timestamps: npt.NDArray[np.datetime64]
    equity: npt.NDArray[np.float64]
    min_equity: npt.NDArray[np.float64] | None
    realized_equity: npt.NDArray[np.float64] | None
    partial: tuple[str, ...]


def _curve(equity_curve: Sequence[Mapping[str, Any]]) -> _Curve:
    """Lay the engine's equity observations out as the canonical columns.

    The canonical columns are closed, so the curve's other fields are dropped
    rather than carried: ``max_equity`` has no report definition that reads an
    upside excursion, and ``unrealized_pnl`` and ``realized_pnl`` are both
    differences between columns already recorded. What survives is the close
    mark, the worst mark inside the candle, and the capital actually banked,
    which is what lets a report tell a decline the account took from one its
    open marks only implied.
    """

    if not equity_curve:
        raise EngineArtifactError("an engine run publishes at least one equity observation")
    count = len(equity_curve)

    def column(key: str) -> npt.NDArray[np.float64]:
        values = np.fromiter(
            (float(observation[key]) for observation in equity_curve),
            dtype=np.float64,
            count=count,
        )
        # A non-finite mark is the shape a division by an emptied account
        # leaves; it is refused, not a number to report on.
        if not np.isfinite(values).all():
            raise EngineArtifactError("run artifact numbers must be finite")
        return values

    marks: dict[str, npt.NDArray[np.float64] | None] = {}
    partial: list[str] = []
    for name, key in (("min_equity", "min_equity"), ("realized_equity", "capital")):
        recorded = sum(key in observation for observation in equity_curve)
        marks[name] = column(key) if recorded == count else None
        if 0 < recorded < count:
            partial.append(name)
    return _Curve(
        timestamps=utc_microsecond_column(
            [observation["timestamp"] for observation in equity_curve]
        ),
        equity=column("equity"),
        min_equity=marks["min_equity"],
        realized_equity=marks["realized_equity"],
        partial=tuple(partial),
    )


def _equity_columns(equity_curve: Sequence[Mapping[str, Any]]) -> ArtifactEquityColumns:
    """The run's equity as the stored columns, held to the record contract."""

    curve = _curve(equity_curve)
    if curve.partial:
        raise EngineArtifactError(f"the run marked {curve.partial[0]} on some observations only")
    return ArtifactEquityColumns(
        timestamps=curve.timestamps,
        equity=curve.equity,
        min_equity=curve.min_equity,
        realized_equity=curve.realized_equity,
    )


def _report_equity(equity_curve: Sequence[Mapping[str, Any]]) -> EquityColumns:
    """The run's equity as a report reads it, without the record contract.

    A projection is compared, never published, and has always been read
    without the ordering and sign checks publishing applies: a candidate whose
    account ran below zero is scored, not refused. A mark missing from some
    observations is absent from the whole stream, as a report reads it either
    way.
    """

    curve = _curve(equity_curve)
    return EquityColumns(
        timestamps=curve.timestamps,
        equity=curve.equity,
        min_equity=curve.min_equity,
        realized_equity=curve.realized_equity,
    )


def _cost_records(
    run_id: str,
    engine: Backtester,
    trades: Sequence[Trade],
) -> list[dict[str, Any]]:
    """Project every cost the run charged into the canonical cost dataset.

    Commission and slippage are read from the orders that were filled, because
    those are the same numbers the trade dataset reports; the account ledger
    keeps its own cost stream, but it prices slippage from the already-slipped
    fill price it is handed, so publishing it would put two disagreeing totals
    for one run inside one artifact.

    Funding has no order to be read from -- it settles against an open position
    rather than a fill -- so it comes from the ledger, whose funding amounts are
    exactly the ones the positions accumulated.
    """

    if engine.fx_book is not None:
        events = sorted(
            engine.executor.recorded_cost_events(),
            key=lambda event: (event.timestamp, event.application_id),
        )
        return [
            {
                "event_id": _event_id(run_id, "cost", index),
                "timestamp": _timestamp(event.timestamp),
                "component": event.component.value,
                "amount": _number(event.amount),
                "native_amount": _number(
                    event.native_amount if event.native_amount is not None else event.amount
                ),
                "native_currency": event.native_currency or engine.executor.settlement_currency,
                "reporting_currency": engine.executor.settlement_currency,
                "fx_rate": _number(event.fx_rate if event.fx_rate is not None else 1),
                "fx_available_at": (
                    _timestamp(event.fx_available_at) if event.fx_available_at is not None else None
                ),
                "account_application_id": event.application_id,
            }
            for index, event in enumerate(events)
        ]

    applications: list[tuple[datetime, str, str, float]] = []
    for trade in trades:
        for order in trade.orders:
            if not order.is_filled:
                continue
            moment = _as_utc(order.timestamp)
            for component, amount in (
                (CostComponent.COMMISSION, order.fees),
                (CostComponent.SLIPPAGE, order.slippage),
            ):
                applications.append(
                    (moment, _cost_ordering_key(order, component), component.value, amount)
                )
    for event in engine.executor.recorded_cost_events():
        if event.component is not CostComponent.FUNDING:
            continue
        applications.append(
            (
                _as_utc(event.timestamp),
                f"funding:{event.application_id}",
                event.component.value,
                event.amount,
            )
        )

    applications.sort(key=lambda application: (application[0], application[1]))
    return [
        {
            "event_id": _event_id(run_id, "cost", index),
            "timestamp": _timestamp(moment),
            "component": component,
            "amount": _number(amount),
        }
        for index, (moment, _key, component, amount) in enumerate(applications)
    ]


def _cost_ordering_key(order: Order, component: CostComponent) -> str:
    """Break ties between costs charged at the same instant, reproducibly.

    Order ids are unique within a run and are issued in charging order, so they
    settle every fill-borne charge. The run numbers them, and a numeric id is
    zero-padded here because comparing those as text would put order 10 before
    order 9 and publish a row order that is not the order the run charged in.

    Every format gets its own prefix rather than sharing one namespace: an id
    that is not a number still orders reproducibly, but not by when it was
    charged, and comparing it against a padded number would decide the published
    numbering by an accident of string shape. Funding is separated for the same
    reason -- it is identified by the ledger application that recorded it, not by
    an order.
    """

    identifier = order.order_id
    if identifier.isdecimal():
        return f"fill:{int(identifier):020d}:{component.value}"
    return f"fill-unnumbered:{identifier}:{component.value}"


def _liquidation_records(run_id: str, trades: Sequence[Trade]) -> list[dict[str, Any]]:
    """Project every forced close into the canonical liquidation dataset.

    A position closed because its margin ran out is tagged by the stage that
    closed it, which is what tells a forced close apart from an exit the strategy
    asked for. Each record names the position by the same id the trade dataset
    gives it, so the two streams join; naming it by instrument and strategy would
    repeat across every re-entry and join to nothing.
    """

    forced = [
        (_trade_id(run_id, index), trade)
        for index, trade in enumerate(_ordered_trades(trades))
        if trade.custom_data.get("exit_tag") == _LIQUIDATION_TAG and trade.exit_date is not None
    ]
    forced.sort(key=lambda entry: (entry[1].exit_date, entry[0]))
    return [
        {
            "event_id": _event_id(run_id, "liquidation", index),
            "timestamp": _timestamp(trade.exit_date),
            "position_id": trade_id,
            "instrument_id": trade.pair,
        }
        for index, (trade_id, trade) in enumerate(forced)
    ]


def _report(
    manifest: RunManifest,
    engine: Backtester,
    trades: Sequence[Trade],
) -> dict[str, Any]:
    """Summarize this run for the caller that asked for it.

    The summary names no runtime. Which engine ran is a fact about the
    installation rather than about the run, and the manifest already records the
    engine version that produced the artifact.
    """

    final_cash = _number(engine.executor.current_capital)
    if engine.fx_book is not None:
        trade_records = _trade_records(manifest.run_id, trades, engine)
        last_row = engine.executor.equity_curve[-1] if engine.executor.equity_curve else None
        final_equity = (
            _number(last_row["equity"])
            if last_row is not None
            else _number(manifest.spec.account.initial_cash)
        )
        strategy_contributions: dict[str, float] = {}
        for trade, record in zip(_ordered_trades(trades), trade_records, strict=True):
            strategy_id = trade.strategy_id or "unassigned"
            contribution = record["realized_net_pnl"] + record["unrealized_net_pnl"]
            strategy_contributions[strategy_id] = (
                strategy_contributions.get(strategy_id, 0) + contribution
            )
        account_delta = final_equity - manifest.spec.account.initial_cash
        owned_position_ids = {_account_position_id(trade) for trade in trades}
        direct_costs = sum(
            event.amount
            for event in engine.executor.recorded_cost_events()
            if not any(
                event.application_id.startswith(f"{position_id}:")
                for position_id in owned_position_ids
            )
        )
        account_direct_adjustments = engine.executor._external_cash_delta - direct_costs
        reconciliation_delta = (
            account_delta - sum(strategy_contributions.values()) - account_direct_adjustments
        )
        # Sequential float cash updates and independently summed trade receipts
        # can differ by a few ulps at large account sizes. Keep an absolute
        # floor for small runs and cap the scale allowance below one cent, so a
        # genuinely missing trade or cost still refuses publication.
        reconciliation_tolerance = min(
            1e-5,
            max(
                1e-7,
                64 * math.ulp(max(abs(final_equity), abs(manifest.spec.account.initial_cash))),
            ),
        )
        if abs(reconciliation_delta) > reconciliation_tolerance:
            raise EngineArtifactError(
                f"FX account change does not reconcile with strategy trades and "
                f"direct adjustments: {reconciliation_delta:g} "
                f"{manifest.spec.account.settlement_currency}"
            )
        equity_path = [_number(row["equity"]) for row in engine.executor.equity_curve]
        running_peak = float("-inf")
        trade_mdd = 0.0
        for value in equity_path:
            running_peak = max(running_peak, value)
            if running_peak > 0:
                trade_mdd = min(trade_mdd, (value / running_peak - 1) * 100)
        costs = engine.executor.recorded_cost_events()
        commission = sum(
            event.amount for event in costs if event.component is CostComponent.COMMISSION
        )
        slippage = sum(event.amount for event in costs if event.component is CostComponent.SLIPPAGE)
        funding = sum(event.amount for event in costs if event.component is CostComponent.FUNDING)
        gross = sum(record["gross_pnl"] for record in trade_records)
        return {
            "run_id": manifest.run_id,
            "status": "account_stopped" if final_cash == 0 else "completed",
            "trade_count": len(trades),
            "initial_cash": _number(manifest.spec.account.initial_cash),
            "final_cash": final_cash,
            "final_equity": final_equity,
            "return_pct": _number(
                (final_equity / manifest.spec.account.initial_cash - 1) * 100
                if manifest.spec.account.initial_cash > 0
                else 0
            ),
            "trade_mdd": _number(trade_mdd),
            "strategy_contributions": {
                key: _number(value) for key, value in sorted(strategy_contributions.items())
            },
            "account_direct_adjustments": _number(account_direct_adjustments),
            "reconciliation_delta": _number(reconciliation_delta),
            "gross_profit": _number(gross),
            "commission_total": _number(commission),
            "slippage_total": _number(slippage),
            "funding_total": _number(funding),
            "net_profit": _number(account_delta),
            "realized_net_profit": _number(gross - commission - funding),
        }
    return {
        "run_id": manifest.run_id,
        # The loop wipes a cross-margined account by assigning exactly zero when
        # it runs through its maintenance margin, and that is the only assignment
        # that puts it there; an account that merely lost keeps a residue. The
        # test is exact equality because the value it looks for is a literal.
        "status": "account_stopped" if final_cash == 0 else "completed",
        "trade_count": len(trades),
        "initial_cash": _number(manifest.spec.account.initial_cash),
        "final_cash": final_cash,
        "gross_profit": _number(sum(trade.pnl for trade in trades)),
        "commission_total": _number(sum(trade.fees for trade in trades)),
        "slippage_total": _number(sum(trade.slippage for trade in trades)),
        "funding_total": _number(sum(trade.funding_fee for trade in trades)),
        "net_profit": _number(sum(trade.pnl - trade.fees - trade.funding_fee for trade in trades)),
    }


def _generate_run_id() -> str:
    return f"run-{secrets.token_hex(16)}"


def _sortable_key(item: tuple[tuple, pd.DataFrame]) -> tuple[str, ...]:
    return tuple(str(part) for part in item[0])


def _as_utc(value: Any) -> datetime:
    moment = pd.Timestamp(value).to_pydatetime()
    if moment.tzinfo is None:
        return moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC)


def _timestamp(value: Any) -> str:
    return _as_utc(value).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _number(value: Any) -> float:
    """Narrow one observation to an exact finite Python float.

    Values arrive from pandas as its own numeric types, which strict JSON
    serialization refuses. Converting here rather than at the boundary keeps a
    non-finite value -- the shape a division by an emptied account leaves --
    from reaching the artifact as a literal the reader cannot parse.
    """

    number = float(value)
    if not math.isfinite(number):
        raise EngineArtifactError("run artifact numbers must be finite")
    return number


def _optional_number(value: Any) -> float | None:
    return None if value is None else _number(value)


__all__ = [
    "EngineArtifactError",
    "EngineRunPublication",
    "publish_engine_run",
    "strategy_source_fingerprint",
]
