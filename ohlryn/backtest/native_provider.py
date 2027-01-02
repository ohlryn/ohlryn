"""Run a resolved Ohlryn request on a strategy crate's compiled Rust strategies.

The general half of a native ``rust`` provider. ``ohlryn provider build``
compiles a strategy crate together with ``crates/ohlryn-provider`` into an
extension module and installs a provider whose factory is ``NativeBackend``
over that module. Ohlryn owns spec and strategy validation; only construction
happens here, and indicators, signals and the whole simulation run natively.
Unsupported semantics are refused before native execution, never defaulted
away. See docs/rust-providers.md.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any, NoReturn, cast

import numpy as np
from pandas import DataFrame, DatetimeIndex

from ohlryn.backtest.artifacts import (
    ArtifactDataset,
    ArtifactEquityColumns,
    BackendIdentity,
    RunArtifact,
    RunManifest,
)
from ohlryn.backtest.backends import (
    BackendError,
    BacktestRequest,
    CandidateRun,
    CandidateTrade,
    candidate_run_id,
)
from ohlryn.backtest.engine.artifact import (
    missing_sessions,
    native_strategy_fingerprint,
    strategy_source_fingerprint,
)
from ohlryn.backtest.engine.assembly import (
    EngineAssemblyError,
    WorkspaceCatalog,
    build_engine,
    load_workspace_catalog,
)
from ohlryn.backtest.engine.candle_cache import AFTER_CLOSE
from ohlryn.backtest.engine.data import strategy_calendar_frame
from ohlryn.backtest.engine.loop import _after_close_fills, _runtime_candle_frame
from ohlryn.backtest.engine.portfolio import order_quantity_rule
from ohlryn.backtest.engine.schedule_params import ScheduleContractError, build_parameter_schedule
from ohlryn.backtest.engine.sessions import instant_runs, order_windows, strategy_history_start
from ohlryn.backtest.spec import (
    AccountSpec,
    CostModelSpec,
    ExecutionPolicySpec,
    InstrumentRuleEntry,
    InstrumentSpec,
    LiquidationPolicySpec,
    MarginSpec,
    MarkPolicySpec,
    plain_spec_mapping,
)
from ohlryn.calendar import get_calendar
from ohlryn.data import format_timeframe, parse_timeframe
from ohlryn.data.series import MarketSeriesFrame
from ohlryn.strategy import DiagnosticStatus
from ohlryn.strategy_data import IMMEDIATE

# Attest the adapter loaded into this interpreter as well as the compiled code.
_ADAPTER_DIGEST = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


@dataclass(frozen=True)
class NativeRun:
    """One native execution: the bridge's raw result and the canonical assembly it ran.

    `raw` holds the trades as decoded records (each with its fills: effect, requested
    and fill price, fees, slippage, realized PnL), the equity curve as columns
    (`_EQUITY_COLUMNS`, one array each), the per-instrument input digests and every
    funding settlement.
    """

    raw: dict[str, Any]
    assembled: Any
    series_fingerprints: dict[str, str]
    price_inputs: list[dict[str, Any]] = field(default_factory=list)
    report_charts: tuple[Any, ...] = field(default_factory=tuple, kw_only=True)


@dataclass(frozen=True)
class _NativeInput:
    """What the bridge receives: small run settings as JSON, bulk numbers as columns.

    `candles` rows are `(entry index, instrument, informative timeframe or None,
    open-time ms, open, high, low, close, volume)`; `funding` rows are
    `(instrument, settlement ms, rate)`; `series` rows are `(entry index,
    instrument, series name, ms, value)`, one per series a strategy declares
    (`native_auxiliary_series`). Every column is a one-dimensional contiguous
    int64/float64 array the native side copies once.
    """

    run: dict[str, Any]
    candles: list[tuple[Any, ...]]
    funding: list[tuple[Any, ...]]
    series: list[tuple[Any, ...]]
    price_inputs: list[dict[str, Any]] = field(default_factory=list)


# Column order of the bridge's packed equity (`pack_equity` in crates/ohlryn-provider).
_EQUITY_COLUMNS = ("timestamp", "equity", "min_equity", "max_equity", "capital", "unrealized_pnl")


def _unpack_equity(packed: bytes, lengths: list[int]) -> list[dict[str, np.ndarray]]:
    """The bridge's packed little-endian f64 equity, per run one block of `_EQUITY_COLUMNS`."""
    values = np.frombuffer(packed, dtype="<f8")
    if len(values) != len(_EQUITY_COLUMNS) * sum(lengths):
        raise BackendError(
            "invalid_result", "native equity columns do not match the reported lengths"
        )
    runs = []
    offset = 0
    for length in lengths:
        block = values[offset : offset + len(_EQUITY_COLUMNS) * length].reshape(
            len(_EQUITY_COLUMNS), length
        )
        offset += len(_EQUITY_COLUMNS) * length
        columns = dict(zip(_EQUITY_COLUMNS, block, strict=True))
        # Milliseconds travel as f64 (exact below 2**53).
        columns["timestamp"] = block[0].astype(np.int64)
        runs.append(columns)
    return runs


_CATALOGS: dict[Path, tuple[tuple[tuple[str, int, int], ...], WorkspaceCatalog]] = {}


def workspace_catalog(workspace: Path) -> WorkspaceCatalog:
    """Load one catalog per source stamp, including edits in a long running process."""
    root = Path(workspace).resolve()
    sources = sorted((root / "strategies").rglob("*.py"))
    stamp = tuple((str(path), path.stat().st_mtime_ns, path.stat().st_size) for path in sources)
    cached = _CATALOGS.get(root)
    if cached is not None and cached[0] == stamp:
        return cached[1]
    loaded = load_workspace_catalog(root)
    # Avoid caching import diagnostics that may clear after an external repair.
    if all(
        item.status in {DiagnosticStatus.OK, DiagnosticStatus.NO_STRATEGY}
        for item in loaded.catalog.diagnostics
    ):
        _CATALOGS[root] = (stamp, loaded)
    return loaded


def _require_built_sources(built: str, sources: Mapping[str, Any]) -> None:
    """Refuse a provider whose strategy workspace changed after it was compiled.

    ``uv`` rebuilds the project's provider when its cache keys change, but a
    provider built by hand, or installed beside a global CLI, is rebuilt by
    nobody: once the workspace's local crates and Cargo settings no longer
    hash to what was compiled, a run would execute the old strategies and look
    like the new ones. Where the workspace is not present -- a candidate
    capsule materialized on another host, or a checkout since moved or
    removed -- there is nothing to compare, and the compiled sources stand as
    built; the Ohlryn check still applies.
    """

    from ohlryn.provider_build import source_digest

    workspace = Path(sources["workspace"])
    if not (workspace / "Cargo.toml").is_file():
        return
    packages = [Path(package) for package in sources["packages"]]
    if source_digest(packages, workspace) != built:
        raise RuntimeError(
            f"the Rust strategies in {workspace} changed after this provider was built; "
            "rebuild it (`uv sync`, or `ohlryn provider build` for a global CLI)"
        )


def _require_built_ohlryn(built: str | None) -> None:
    """Refuse a provider compiled against another Ohlryn than the one running.

    The compiled candle loop and bridge, and this adapter and the run's
    contracts, must come from one Ohlryn: a loop from another revision is a
    different engine even when every later check passes, and nothing short of
    the same build says they agree. uv rebuilds the provider when the
    project's Ohlryn pin moves; this catches every path that does not.
    """

    from ohlryn.provider_build import describe_build, running_ohlryn_build

    running = running_ohlryn_build()
    if running is None:
        raise RuntimeError(
            "cannot tell which Ohlryn is running (no source commit or editable crate sources), "
            "so a provider compiled against Ohlryn cannot be checked against it"
        )
    if built != running:
        raise RuntimeError(
            f"this provider was compiled against Ohlryn {describe_build(built)} but Ohlryn "
            f"{describe_build(running)} is running; rebuild it (`uv sync --reinstall-package "
            "<provider package>`, or `ohlryn provider build` for a global CLI)"
        )


class NativeBackend:
    """The ``rust`` provider over one compiled strategy catalog.

    ``native`` is the extension module ``ohlryn provider build`` compiled; it
    names the Ohlryn its crates came from (``OHLRYN_BUILD``), which must be the
    one running. ``name`` and ``version`` are the strategy project's, from its
    build settings, and ``sources`` locates the strategy crate it compiled.
    """

    def __init__(
        self,
        native: ModuleType,
        *,
        name: str,
        version: str,
        sources: Mapping[str, Any] | None = None,
    ) -> None:
        self._native = native
        _require_built_ohlryn(getattr(native, "OHLRYN_BUILD", None))
        source_digest = native.SOURCE_SHA256
        if sources is not None:
            _require_built_sources(source_digest, sources)
        binary_digest = hashlib.sha256(Path(cast(str, native.__file__)).read_bytes()).hexdigest()
        self._implementation_digest = hashlib.sha256(
            f"{source_digest}\0{binary_digest}\0{_ADAPTER_DIGEST}".encode()
        ).hexdigest()
        self.identity = BackendIdentity(f"{name}.rust", f"{version}+{self._implementation_digest}")
        self._parameters: dict[str, dict[str, tuple[str, tuple[str, ...]]]] = {
            strategy: {
                key: (kind, tuple(choices))
                for key, kind, choices in native.native_parameters(strategy)
            }
            for strategy in native.native_catalog()
        }

    def run(self, request: BacktestRequest) -> RunArtifact:
        return self.artifact(request, self.execute(request, capture_report_charts=True))

    def artifact(self, request: BacktestRequest, native: NativeRun) -> RunArtifact:
        """Project one native execution of `request` into the canonical run artifact."""
        spec, raw = request.spec, native.raw
        declarations = {
            run.strategy_id: strategy_source_fingerprint(run.strategy_cls)
            for run in native.assembled.strategy_runs
        }
        fingerprints = {
            strategy.payload["id"]: native_strategy_fingerprint(
                self._implementation_digest,
                strategy.payload["class_name"],
                declarations[strategy.payload["id"]],
            )
            for strategy in spec.strategies
        }
        # The canonical publisher numbers positions by opening time (a stable sort of the
        # engine's closing order); every stream that names a trade uses that numbering.
        trades = sorted(raw["trades"], key=lambda trade: trade["entry_date"])
        missing = {item.id for item in cast(tuple[InstrumentSpec, ...], spec.instruments)} - raw[
            "data_fingerprints"
        ].keys()
        if missing:
            # Rust skips zero-visible-candle candidates. Retain their canonical
            # empty input fingerprint without masking an omitted nonempty input.
            from ohlryn.backtest.engine.artifact import _data_fingerprints

            for key, frame in native.assembled.data_provider.dataframes.items():
                if len(key) == 2 and key[0] in missing and not frame.empty:
                    raise BackendError("invalid_result", f"missing candle fingerprint: {key[0]}")
            raw["data_fingerprints"].update(_data_fingerprints(native.assembled, missing))
        return RunArtifact(
            RunManifest(
                run_id=request.run_id,
                created_at=request.created_at,
                spec=spec,
                backend=self.identity,
                strategy_fingerprints=fingerprints,
                data_fingerprints=raw["data_fingerprints"],
                schedule_fingerprints=_schedule_fingerprints(native.assembled),
                series_fingerprints=native.series_fingerprints,
                price_inputs=native.price_inputs,
                input_sources=dict(getattr(native.assembled.data_provider, "input_receipts", {})),
                missing_sessions=missing_sessions(native.assembled),
            ),
            trades=ArtifactDataset.present(_trades(request.run_id, trades)),
            equity=_artifact_equity(raw["equity"]),
            costs=ArtifactDataset.present(
                _cost_records(request.run_id, trades, raw["funding_events"])
            ),
            orders=ArtifactDataset.present(
                _order_records(
                    request.run_id,
                    trades,
                    {
                        instrument.id: instrument
                        for instrument in cast(tuple[InstrumentSpec, ...], spec.instruments)
                    },
                )
            ),
            liquidations=ArtifactDataset.present(_liquidation_records(request.run_id, trades)),
            report_charts=native.report_charts,
        )

    def execute(
        self,
        request: BacktestRequest,
        *,
        strategy_catalog: WorkspaceCatalog | None = None,
        capture_report_charts: bool = False,
    ) -> NativeRun:
        """Validate, resolve and run natively without projecting an artifact.

        `run` projects this into the canonical artifact. Callers that need the
        native trade records the artifact does not carry (fees, slippage and
        stake per fill) use this same input path.
        `strategy_catalog` is the workspace's strategies already loaded, for a
        caller that assembles many runs from one workspace.
        """
        native_input, assembled, series_fingerprints = self._resolve(request, strategy_catalog)
        from ohlryn.backtest.report_chart_data import (
            chart_names,
            producer_chart_declarations,
            unpack_native_charts,
        )

        declarations = producer_chart_declarations(assembled) if capture_report_charts else {}
        report_charts: tuple[Any, ...] = ()
        args = (
            json.dumps(native_input.run, allow_nan=False),
            native_input.candles,
            native_input.funding,
            native_input.series,
        )
        if declarations:
            if not hasattr(self._native, "run_resolved_with_charts"):
                raise BackendError(
                    "invalid_result",
                    "Native provider needs rebuilding to publish analyzed chart values",
                )
            requested: dict[str, list[str]] = {}
            for (_, sid), charts in declarations.items():
                requested[sid] = list(
                    dict.fromkeys([*requested.get(sid, []), *chart_names(charts)])
                )
            trades, equity, data_fingerprints, funding_events, metadata, packed = (
                self._native.run_resolved_with_charts(*args, json.dumps(requested, allow_nan=False))
            )
            report_charts = unpack_native_charts(metadata, packed, declarations, data_fingerprints)
        else:
            trades, equity, data_fingerprints, funding_events = self._native.run_resolved(*args)
        if len(equity) % (8 * len(_EQUITY_COLUMNS)):
            raise BackendError(
                "invalid_result", "native equity is not a whole number of column rows"
            )
        (columns,) = _unpack_equity(equity, [len(equity) // (8 * len(_EQUITY_COLUMNS))])
        raw = {
            "trades": json.loads(trades),
            "equity": columns,
            "data_fingerprints": dict(data_fingerprints),
            "funding_events": json.loads(funding_events),
        }
        return NativeRun(
            raw=raw,
            assembled=assembled,
            series_fingerprints=series_fingerprints,
            price_inputs=native_input.price_inputs,
            report_charts=report_charts,
        )

    def schedulable_keys(self, class_name: str, fixed_params: Mapping[str, Any]) -> tuple[str, ...]:
        """Expose the compiled strategy's schedule contract for WFA preflight."""
        try:
            return tuple(
                self._native.native_schedulable_keys(
                    class_name, json.dumps(dict(fixed_params), allow_nan=False)
                )
            )
        except ValueError as error:
            raise BackendError(
                "unsupported_spec", f"Rust WFA cannot schedule {class_name}: {error}"
            ) from error

    def run_batch(
        self, base_request: BacktestRequest, variants: tuple[Mapping[str, Any], ...]
    ) -> tuple[CandidateRun, ...]:
        """Return ordered WFA score inputs from one shared native variant run."""
        if not variants:
            _unsupported("native research batch requires candidates")
        # Candidate values may contain nested mappings. The strategy parameter
        # converter expects ordinary dicts (notably integer-keyed weights).
        try:
            catalog = workspace_catalog(base_request.workspace_path)
        except EngineAssemblyError as error:
            raise BackendError("unsupported_spec", str(error)) from error
        raws = self.execute_variants(
            base_request,
            [plain_spec_mapping(variant) for variant in variants],
            strategy_catalog=catalog,
        )
        if len(raws) != len(variants):
            raise BackendError(
                "invalid_result", "native research batch returned a different candidate count"
            )
        fingerprint = base_request.spec.fingerprint()
        return tuple(
            CandidateRun(
                spec_fingerprint=fingerprint,
                run_id=candidate_run_id(fingerprint, base_request.run_id, index, variant),
                backend=self.identity,
                trades=tuple(
                    CandidateTrade(
                        pair=trade["pair"],
                        opened_at=datetime.fromtimestamp(trade["entry_date"] / 1000, tz=UTC),
                        pnl=trade["pnl"],
                        pnl_pct=trade["pnl_pct"],
                    )
                    for trade in json.loads(raw["trades_json"])
                ),
                equity=raw["equity"]["equity"],
                equity_timestamps=raw["equity"]["timestamp"].astype("datetime64[ms]"),
                min_equity=raw["equity"]["min_equity"],
            )
            for index, (variant, raw) in enumerate(zip(variants, raws, strict=True))
        )

    def execute_variants(
        self,
        request: BacktestRequest,
        variants: list[dict[str, Any]],
        *,
        strategy_catalog: WorkspaceCatalog | None = None,
    ) -> list[dict[str, Any]]:
        """Run parameter variants of the request's one strategy on one resolved input.

        Research grids and WFA windows run the same document many times with only
        the strategy parameters changed. Resolving candles and funding once and
        letting the native side share analyzed frames between variants whose
        indicator-relevant parameters agree is what makes that affordable. Each
        returned raw result equals `execute` on the request with that strategy's
        parameters replaced by the variant, in a different shape: the trades as JSON
        text (`trades_json`) and the equity curve as columns.

        The request must run exactly one strategy without a parameter schedule or
        pair parameters (a research variant). Every variant must need the same
        inputs as the request — the same warm-up lookback and informative
        timeframes; otherwise the shared input would silently be the wrong one and
        this refuses with `unsupported_spec` so the caller runs that variant alone.
        """
        from ohlryn.backtest.engine.parameters import (
            StrategyParameterError,
            auto_convert_strategy_params,
            validate_strategy_parameters,
        )

        native_input, assembled, _ = self._resolve(request, strategy_catalog)
        resolved = native_input.run
        if len(resolved["entries"]) != 1 or len(assembled.strategy_runs) != 1:
            _unsupported("research variants vary exactly one strategy")
        (entry,) = resolved["entries"]
        (run,) = assembled.strategy_runs
        if entry.get("resolved_portfolio") is not None:
            _unsupported("research variants require separately resolved portfolio inputs")
        if entry["schedule"] or run.pair_params:
            _unsupported("research variants run without a parameter schedule or pair parameters")
        class_name = run.strategy_cls.__name__
        base = assembled.strategy_map[(run.pairs[0], cast(str, run.strategy_id))]
        informative = self._native.native_informative_timeframes(
            class_name, json.dumps(entry["parameters"])
        )
        narrowed: list[dict[str, Any]] = []
        for index, params in enumerate(variants):
            try:
                validate_strategy_parameters(run.strategy_cls, params, label=f"variant {index}")
            except StrategyParameterError as error:
                raise BackendError("unsupported_spec", str(error)) from error
            self._require_declared(class_name, params)
            # The same narrowing the canonical loop applies to a configured instance.
            probe = copy.copy(base)
            for key, value in auto_convert_strategy_params(probe, dict(params)).items():
                setattr(probe, key, value)
            values = {key: getattr(probe, key) for key in params}
            self._require_parameters(class_name, values)
            # Every refusal a separate run would make, made per variant — not only for the variant
            # the shared input was resolved from.
            self._require_native_instance(class_name, probe)
            self._require_same_portfolio_mode(class_name, values, probe)
            if _portfolio_execution(probe) != entry["portfolio_execution"]:
                _unsupported("research variants need identical capital basis and execution policy")
            # History comes from the document's required_history_bars, the same for every
            # variant; only the informative timeframes a variant reads can differ.
            if (
                self._native.native_informative_timeframes(class_name, json.dumps(values))
                != informative
            ):
                _unsupported(f"variant {index} needs different inputs (informative timeframes)")
            narrowed.append(values)
        payload = json.dumps({"run": resolved, "variants": narrowed}, allow_nan=False)
        trades_json, equity, lengths = self._native.run_resolved_variants(
            payload, native_input.candles, native_input.funding, native_input.series
        )
        return [
            # Trades stay JSON text, parsed where the result is converted: a caller
            # spreading conversion over processes then spreads the parsing with it.
            {"trades_json": trades, "equity": columns}
            for trades, columns in zip(trades_json, _unpack_equity(equity, lengths), strict=True)
        ]

    def _resolve(
        self, request: BacktestRequest, strategy_catalog: WorkspaceCatalog | None = None
    ) -> tuple[_NativeInput, Any, dict[str, str]]:
        """Validate and resolve the request: native input, canonical assembly, series digests."""
        spec = request.spec
        # Canonical dataclass post-init has already normalized constructor mappings.
        account = cast(AccountSpec, spec.account)
        margin = cast(MarginSpec, account.margin)
        costs = cast(CostModelSpec, spec.cost_model)
        for strategy in spec.strategies:
            name = strategy.payload["class_name"]
            if name not in self._parameters:
                _unsupported(f"unknown Rust strategy {name!r}")
        if spec.data.get("market_type") not in {"crypto", "stock"}:
            _unsupported("Rust provider requires crypto or stock candle storage")
        if cast(MarkPolicySpec, spec.mark_policy).policy.value != "position_worst":
            _unsupported("Rust provider requires position_worst marks")
        if cast(ExecutionPolicySpec, spec.execution_policy).orders is not None:
            _unsupported("Rust provider cannot simulate venue order policies")
        for instrument in cast(tuple[InstrumentSpec, ...], spec.instruments):
            if (
                instrument.contract_size != 1
                or instrument.settlement_currency != account.settlement_currency
            ):
                _unsupported(
                    "Rust provider requires unit contracts in the account settlement currency"
                )
        try:
            assembled = build_engine(
                spec,
                config_root=Path.cwd(),
                data_dir=request.data_dir,
                workspace_path=request.workspace_path,
                strategy_catalog=strategy_catalog,
            )
        except (EngineAssemblyError, ValueError, TypeError) as error:
            raise BackendError("unsupported_spec", str(error)) from error
        history_start = assembled.start_date
        for run in assembled.strategy_runs:
            _validate_timeframe(run.timeframe)
            for timeframe in run.informative_timeframes:
                _validate_timeframe(timeframe)
            # The canonical loop's history start, from the same function.
            history_start = min(
                history_start,
                strategy_history_start(
                    assembled.start_date,
                    run.timeframe,
                    run.informative_timeframes,
                    run.required_history_bars,
                    {cast(str, run.calendar)},
                ),
            )
        assembled.data_provider.start_date = history_start
        entries: list[dict[str, Any]] = []
        fill_after_close = {
            run.strategy_id for run in assembled.strategy_runs if run.after_close_fill == IMMEDIATE
        }
        for run in assembled.strategy_runs:
            # Match canonical pair-parameter expansion without parsing a config
            # dialect. The assembled instances carry validated/narrowed values.
            grouped: dict[int, dict[str, Any]] = {}
            for pair in run.pairs:
                instance = assembled.strategy_map[(pair, cast(str, run.strategy_id))]
                self._require_native_instance(run.strategy_cls.__name__, instance)
                params = dict(run.strategy_params or {})
                # The schedule travels as resolved windows, never as a parameter.
                params.pop("param_schedule", None)
                params.update((run.pair_params or {}).get(pair, {}))
                self._require_declared(run.strategy_cls.__name__, params)
                params = {key: getattr(instance, key) for key in params}
                self._require_parameters(run.strategy_cls.__name__, params)
                self._require_same_portfolio_mode(run.strategy_cls.__name__, params, instance)
                entry = grouped.setdefault(
                    id(instance),
                    {
                        "class_name": run.strategy_cls.__name__,
                        "id": run.strategy_id,
                        "instrument_ids": [],
                        "timeframe": run.timeframe,
                        "informative_timeframes": list(run.informative_timeframes),
                        "parameters": params,
                        "capital_weight": run.capital_weight,
                        "schedule": self._schedule(run.strategy_cls.__name__, params, instance),
                        "portfolio_execution": _portfolio_execution(instance),
                        # The strategy's own cost model, as the canonical loop
                        # prices its fills and funding with it.
                        "costs": _entry_costs(spec.cost_model_for(cast(str, run.strategy_id))),
                        # The loop gates the strategy by these, at the instants
                        # `sessions` below answers for.
                        "calendar": run.calendar,
                        "watched_stop": run.stop_loss_placement == "local",
                        "watched_target": run.take_profit_placement == "local",
                        "session_bars": {},
                        # Candles built per session from these finer ones, which
                        # travel beside them and price the instrument.
                        "session_bars_from": run.session_bars_from,
                        # Per pair, the fill rows after the calendar's close.
                        "after_close_fills": {},
                    },
                )
                entry["instrument_ids"].append(pair)
            entries.extend(grouped.values())
        loaded: list[list[tuple[str, str | None, DataFrame]]] = []
        # Per entry, the base candles the strategy itself reads: those its
        # calendar keeps of the market candles `loaded` carries.
        read: list[dict[str, DataFrame]] = []
        daily_candles: dict[str, list[dict[str, Any]]] = {}
        price_inputs: list[dict[str, Any]] = []
        for entry in entries:
            parameters = json.dumps(entry["parameters"])
            informative = self._native.native_informative_timeframes(
                entry["class_name"], parameters
            )
            for timeframe in informative:
                _validate_timeframe(timeframe)
            # Timeframes the strategy builds from its own base frame (grid levels),
            # exactly as the Python strategy resamples; never read from storage.
            resampled = set(
                self._native.native_resampled_timeframes(entry["class_name"], parameters)
            )
            price_inputs.append(
                {
                    "strategy_id": entry["id"],
                    "instrument_ids": list(entry["instrument_ids"]),
                    "window": {
                        "start": _timestamp(_millis(assembled.start_date)),
                        "end": _timestamp(_millis(assembled.end_date)),
                        "history_start": _timestamp(_millis(history_start)),
                    },
                    "resampled_timeframes": list(
                        self._native.native_resampled_timeframes(entry["class_name"], parameters)
                    ),
                    "auxiliary_series": list(
                        self._native.native_auxiliary_series(entry["class_name"])
                    ),
                }
            )
            configured = entry["informative_timeframes"]
            missing = set(informative) - resampled - set(configured) - {entry["timeframe"]}
            if missing:
                _unsupported(
                    f"native strategy requires undeclared informative timeframes: {sorted(missing)}"
                )
            # A declared series is always a stored input, including one the
            # strategy also computes internally from its base frame.
            stored = configured
            frames: list[tuple[str, str | None, DataFrame]] = []
            reads: dict[str, DataFrame] = {}
            for pair in list(entry["instrument_ids"]):
                # The instrument's market candles: they price it, and the
                # strategy reads those its calendar keeps. Session candles are
                # built by the strategy's own view, from finer market candles.
                session = entry["session_bars_from"]
                base = (
                    assembled.strategy_map[(pair, entry["id"])].dp.load_ohlcv_data(
                        pair, entry["timeframe"]
                    )
                    if session
                    else assembled.data_provider.load_ohlcv_data(pair, entry["timeframe"])
                )
                market_calendar = assembled.pair_session_map[pair]
                if (
                    session
                    and base.empty
                    and not (assembled.data_provider.load_ohlcv_data(pair, session).empty)
                ):
                    _unsupported(
                        f"{entry['id']} builds no {entry['calendar']} session candle of {pair} "
                        "in the run window"
                    )
                kept = (
                    None
                    if base.empty or session
                    else strategy_calendar_frame(
                        base, entry["calendar"], market_calendar, entry["timeframe"]
                    )
                )
                if kept is not None and kept.empty:
                    # Python still prices the instrument on its market candles
                    # then; the Rust loop takes those only beside a strategy's.
                    _unsupported(
                        f"{entry['id']}'s {entry['calendar']} calendar keeps none of {pair}'s "
                        f"{entry['timeframe']} candles in the run window"
                    )
                if base.empty:
                    # The canonical loop skips a pair with no candles in the run ("No data
                    # for pair, skipping"): it is never analyzed, priced or traded. A
                    # universe snapshot lists pairs listed after the window. It then has no
                    # visible candles; the adapter attests its empty stored input.
                    entry["instrument_ids"].remove(pair)
                    continue
                from ohlryn.backtest.engine.market import MarketType

                if assembled.pair_market_map[pair][0] is MarketType.STOCK:
                    if entry["timeframe"] != "1d" or entry["schedule"]:
                        _unsupported("Rust stock candles require 1d without a parameter schedule")
                    runtime = _runtime_candle_frame(
                        base, pair, entry["timeframe"], assembled.pair_market_map
                    )
                    rows = [
                        {
                            "source_ms": _millis(row.source_timestamp),
                            "open_ms": _millis(row.date),
                            "close_ms": _millis(row.available_at),
                            "close": row.close,
                            "low": row.session_low,
                            "high": row.session_high,
                        }
                        for row in runtime.itertuples()
                    ]
                    if pair in daily_candles and daily_candles[pair] != rows:
                        _unsupported(f"conflicting daily stock candles for {pair}")
                    daily_candles[pair] = rows
                if kept is not None:
                    opens = _millis_column(base["date"])
                    entry["session_bars"][pair] = instant_runs(
                        opens.tolist(), np.isin(opens, _millis_column(kept["date"])).tolist()
                    )
                frames.append((pair, None, base))
                reads[pair] = base if kept is None else kept
                if session:
                    frames.append(
                        (pair, session, assembled.data_provider.load_ohlcv_data(pair, session))
                    )
                for tf in stored:
                    frame = assembled.data_provider.load_ohlcv_data(pair, tf)
                    narrowed = (
                        None
                        if frame.empty
                        else strategy_calendar_frame(frame, entry["calendar"], market_calendar, tf)
                    )
                    if narrowed is not None:
                        frame = narrowed
                    if frame.empty:
                        _unsupported(f"missing informative candles for {pair} {tf}")
                    frames.append((pair, tf, frame))
            loaded.append(frames)
            read.append(reads)
        kept = [
            (entry, frames, reads)
            for entry, frames, reads in zip(entries, loaded, read, strict=True)
            if entry["instrument_ids"]
        ]
        if not kept:
            raise BackendError("execution_failed", "no instrument has candles in the run window")
        entries = [entry for entry, _, _ in kept]
        # Fill rows after the close, from the same function and frames as the
        # canonical loop: its runtime candles and the pair's finest market ones.
        market_timeframes: dict[str, set[str]] = {}
        for entry in entries:
            for pair in entry["instrument_ids"]:
                market_timeframes.setdefault(pair, set()).add(
                    entry["session_bars_from"] or entry["timeframe"]
                )
        for entry, _frames, reads in kept:
            if entry["id"] not in fill_after_close:
                continue
            for pair in entry["instrument_ids"]:
                finest = min(market_timeframes[pair], key=parse_timeframe)
                filled = _after_close_fills(
                    _runtime_candle_frame(
                        reads[pair],
                        pair,
                        entry["timeframe"],
                        assembled.pair_market_map,
                        session_bars=entry["session_bars_from"] is not None,
                    ),
                    market=assembled.data_provider.load_ohlcv_data(pair, finest),
                    calendar=get_calendar(entry["calendar"]),
                    timeframe=entry["timeframe"],
                )
                if AFTER_CLOSE in filled.columns:
                    rows = filled[filled[AFTER_CLOSE]]
                    entry["after_close_fills"][pair] = [
                        [int(at), float(price)]
                        for at, price in zip(
                            _millis_column(rows["date"]), rows["open"], strict=True
                        )
                    ]
        resolved_input_fingerprints: dict[str, str] = {}
        for entry, frames, reads in kept:
            instance = assembled.strategy_map[(entry["instrument_ids"][0], entry["id"])]
            prepare = getattr(instance, "native_portfolio_inputs", None)
            if prepare is None:
                continue
            if not instance.portfolio_rebalance_enable or entry["schedule"]:
                _unsupported(
                    "resolved portfolio inputs require a portfolio without parameter schedules"
                )
            # A data adapter reads canonical source rows, never Python targets
            # or analyzed indicators. The Rust strategy makes every decision.
            for pair, tf, frame in frames:
                cast(Any, instance.dp).dataframes[(pair, tf or entry["timeframe"])] = (
                    frame if tf is not None else reads[pair]
                )
            try:
                resolved = prepare(
                    assembled.start_date, assembled.end_date, tuple(entry["instrument_ids"])
                )
                encoded = json.dumps(resolved, allow_nan=False, sort_keys=True)
            except (ValueError, TypeError) as error:
                raise BackendError(
                    "unsupported_spec", f"native portfolio inputs: {error}"
                ) from error
            entry["resolved_portfolio"] = resolved
            resolved_input_fingerprints[f"{entry['id']}:native_portfolio_inputs"] = hashlib.sha256(
                encoded.encode()
            ).hexdigest()
        candles = [
            (index, pair, tf, *_candles(frame, pair, tf or entry["timeframe"]))
            for index, (entry, frames, _reads) in enumerate(kept)
            for pair, tf, frame in frames
        ]
        funding: list[tuple] = []
        series: list[tuple] = []
        series_fingerprints: dict[str, str] = resolved_input_fingerprints
        for index, entry in enumerate(entries):
            for name in self._native.native_auxiliary_series(entry["class_name"]):
                if name not in _AUXILIARY_SERIES:
                    _unsupported(
                        f"{entry['class_name']} reads a {name!r} series, which Ohlryn cannot load "
                        f"for a native run; supported: {sorted(_AUXILIARY_SERIES)}"
                    )
                loader, kind = _AUXILIARY_SERIES[name]
                for pair in entry["instrument_ids"]:
                    # The strategy's own read: its timeframe, the run's window.
                    frame = getattr(assembled.data_provider, loader)(pair, entry["timeframe"])
                    series.append((index, pair, name, *_series(frame, name)))
                    if not frame.empty:
                        duration = parse_timeframe(entry["timeframe"])
                        series_fingerprints[f"{pair}:{kind}:{format_timeframe(duration)}"] = (
                            MarketSeriesFrame(pair, kind, duration, frame).fingerprint()
                        )
        # Funding is read when any strategy accrues it, as the canonical loop does.
        funding_enabled = any(entry["costs"]["funding_enabled"] for entry in entries)
        if funding_enabled:
            # Same reader and same pairs as the canonical loop: a missing series
            # fails here instead of settling as zero.
            for pair in sorted({pair for run in assembled.strategy_runs for pair in run.pairs}):
                if ":" not in pair:
                    continue
                frame = assembled.data_provider.load_funding_rate(pair)
                funding.append((pair, *_funding(pair, frame)))
                duration = parse_timeframe("8h")
                series_fingerprints[f"{pair}:funding:{format_timeframe(duration)}"] = (
                    MarketSeriesFrame(pair, "funding", duration, frame).fingerprint()
                )
        # Every instant the Rust loop can step on, so each calendar is answered
        # at each of them exactly as the canonical loop asks it.
        reached = [
            opens
            for _index, pair, tf, opens, *_ in candles
            if tf is None and pair not in daily_candles
        ]
        reached.extend(
            np.array([row[key] for row in rows for key in ("open_ms", "close_ms")], dtype=np.int64)
            for rows in daily_candles.values()
        )
        reached.extend(settlements for _pair, settlements, _rates in funding)
        instants = np.unique(np.concatenate(reached)).tolist() if reached else []
        pair_calendars = {
            pair: assembled.pair_session_map[pair]
            for entry in entries
            for pair in entry["instrument_ids"]
        }
        sessions = {
            "pairs": pair_calendars,
            "windows": order_windows(
                {*pair_calendars.values(), *(entry["calendar"] for entry in entries)}, instants
            ),
        }
        resolved = {
            "entries": entries,
            "sessions": sessions,
            "start_ms": _millis(assembled.start_date),
            "end_ms": _millis(assembled.end_date),
            "initial_cash": account.initial_cash,
            "commission_rate": _rate(costs.commission),
            "slippage_rate": _rate(costs.slippage),
            "margin_policy": margin.policy.value,
            "max_leverage": margin.max_leverage,
            "short_enabled": margin.short_enabled,
            "daily_candles": daily_candles,
            "strict_market_orders": assembled._strict_market_orders,
            "maintenance_margin_rate": cast(
                LiquidationPolicySpec, spec.liquidation_policy
            ).maintenance_margin_rate,
            "funding_enabled": funding_enabled,
            # The lot rules a portfolio transaction sizes by (canonical `portfolio.py`).
            "quantity_rules": {
                instrument.id: [
                    instrument.quantity_step,
                    instrument.min_quantity,
                    instrument.min_notional,
                ]
                for instrument in cast(tuple[InstrumentSpec, ...], spec.instruments)
                if (instrument.quantity_step, instrument.min_quantity, instrument.min_notional)
                != (None, None, None)
            },
            # `[effective_from_ms, quantity_step, min_quantity, min_notional]`
            # entries; an order uses the one in force at its candle.
            "quantity_rule_history": {
                instrument.id: [
                    [
                        _millis(entry.effective_from),
                        entry.quantity_step,
                        entry.min_quantity,
                        entry.min_notional,
                    ]
                    for entry in cast(tuple[InstrumentRuleEntry, ...], instrument.rule_history)
                ]
                for instrument in cast(tuple[InstrumentSpec, ...], spec.instruments)
                if instrument.rule_history
            },
        }
        return (
            _NativeInput(resolved, candles, funding, series, price_inputs),
            assembled,
            series_fingerprints,
        )

    def _require_declared(self, class_name: str, params: Mapping[str, Any]) -> None:
        unknown = set(params) - self._parameters[class_name].keys()
        if unknown:
            _unsupported(f"{class_name} has unsupported native parameters: {sorted(unknown)}")

    def _require_parameters(self, class_name: str, params: Mapping[str, Any]) -> None:
        for key, value in params.items():
            kind, choices = self._parameters[class_name][key]
            _validate_parameter(key, value, kind, choices)

    def _require_native_instance(self, class_name: str, instance: Any) -> None:
        """Refuse a configured instance on a timeframe the port does not run on."""
        timeframes = self._native.native_timeframes(class_name)
        if timeframes is not None and instance.timeframe not in timeframes:
            _unsupported(f"{class_name} runs natively only on {sorted(timeframes)} candles")

    def _require_same_portfolio_mode(
        self, class_name: str, params: Mapping[str, Any], instance: Any
    ) -> None:
        """The port must hold a portfolio target exactly when the Python instance does.

        The Rust loop runs the portfolio stage for a port that declares it; a
        Python portfolio strategy whose port trades its own signals would be a
        different run.
        """
        native = self._native.native_portfolio_rebalance_enable(
            class_name, json.dumps(dict(params))
        )
        if bool(instance.portfolio_rebalance_enable) != native:
            _unsupported(f"{class_name}'s Rust port does not run this portfolio configuration")
        if native:
            from ohlryn.strategy.portfolio import PortfolioTargetError
            from ohlryn.strategy.portfolio_execution import (
                require_one_execution,
            )

            try:
                schedule = getattr(instance, "param_schedule", None) or ()
                require_one_execution(instance, (entry.get("params", {}) for entry in schedule))
                basis = getattr(instance, "capital_basis", "account_equity")
                if any(
                    entry.get("params", {}).get("capital_basis", basis) != basis
                    for entry in schedule
                ):
                    _unsupported(
                        "Rust provider cannot change a portfolio's capital_basis during a run"
                    )
            except PortfolioTargetError as exc:
                _unsupported(f"{class_name}: {exc}")

    def _schedule(
        self, class_name: str, params: dict[str, Any], instance: Any
    ) -> list[dict[str, Any]]:
        """Resolve the instance's schedule through Ohlryn's interval contract into windows."""
        declared = getattr(instance, "param_schedule", None)
        if not declared:
            return []
        try:
            schedule = build_parameter_schedule(
                declared, strategy_id=cast(str, instance.strategy_id)
            )
        except (ScheduleContractError, KeyError, TypeError) as error:
            raise BackendError("unsupported_spec", f"parameter_schedule: {error}") from error
        schedulable = set(self._native.native_schedulable_keys(class_name, json.dumps(params)))
        windows = []
        for entry in schedule.entries:
            unknown = set(entry.parameters) - schedulable
            if unknown:
                _unsupported(f"{class_name} cannot schedule native parameters: {sorted(unknown)}")
            for key in entry.parameters:
                if key not in self._parameters[class_name]:
                    _unsupported(f"{class_name} has no native decoder for scheduled {key}")
            self._require_parameters(class_name, entry.parameters)
            for moment in (entry.start, entry.end):
                if moment.tzinfo is None:
                    _unsupported("parameter_schedule instants must be timezone-aware")
            windows.append(
                {
                    "start_ms": _millis(entry.start),
                    "end_ms": _millis(entry.end),
                    "params": dict(entry.parameters),
                }
            )
        return windows


def _portfolio_execution(instance: Any) -> dict[str, Any]:
    from ohlryn.strategy.portfolio import PortfolioTargetError, _include_unrealized
    from ohlryn.strategy.portfolio_execution import LimitLadder, portfolio_execution

    if not instance.portfolio_rebalance_enable:
        return {"include_unrealized": True, "limit_ceiling_bps": None}
    try:
        execution = portfolio_execution(instance)
        return {
            "include_unrealized": _include_unrealized(
                getattr(instance, "capital_basis", "account_equity")
            ),
            "limit_ceiling_bps": execution.ceiling_bps
            if isinstance(execution, LimitLadder)
            else None,
        }
    except PortfolioTargetError as exc:
        _unsupported(str(exc))


def _schedule_fingerprints(assembled: Any) -> dict[str, str]:
    """Attest schedules exactly as the canonical Python publisher does.

    Mirrors `ohlryn.backtest.engine.artifact._schedule_fingerprints`: every
    distinct schedule a strategy id ran on, as sorted canonical JSON text.
    `tests/backends` pins equality with the Python backend's manifest.
    """
    texts: dict[str, set[str]] = {}
    for (_pair, sid), strategy in assembled.strategy_map.items():
        schedule = getattr(strategy, "param_schedule", None)
        if schedule:
            texts.setdefault(sid, set()).add(
                json.dumps(
                    [dict(entry) for entry in schedule],
                    sort_keys=True,
                    separators=(",", ":"),
                    ensure_ascii=False,
                    default=str,
                )
            )
    fingerprints = {}
    for sid, schedules in texts.items():
        digest = hashlib.sha256()
        for text in sorted(schedules):
            digest.update(text.encode("utf-8"))
        fingerprints[sid] = digest.hexdigest()
    return fingerprints


# Series name a strategy declares -> (data provider reader, canonical series kind it attests as).
_AUXILIARY_SERIES = {"open_interest": ("load_oi_data", "open_interest")}


def _series(frame: DataFrame, name: str) -> tuple[np.ndarray, np.ndarray]:
    """A series' dates as candle-instant milliseconds and its values; empty without rows."""
    if frame.empty:
        return np.empty(0, dtype=np.int64), np.empty(0, dtype=np.float64)
    return _millis_column(frame["date"]), np.ascontiguousarray(
        frame[name].to_numpy(dtype=np.float64)
    )


def _funding(pair: str, frame: DataFrame) -> tuple[np.ndarray, np.ndarray]:
    """Native funding input. Settlement instants are rounded *up* to milliseconds.

    Candle instants are whole milliseconds (`_millis` enforces it), so for any
    settlement instant t: prev < t <= current in nanoseconds exactly when
    prev < ceil_ms(t) <= current in milliseconds. Rounding down would move a
    settlement at current + 0.5ms into the earlier candle.
    """
    if frame.empty:
        return np.empty(0, dtype=np.int64), np.empty(0, dtype=np.float64)
    nanos = frame["date"].dt.as_unit("ns").astype("int64").to_numpy()
    rates = np.ascontiguousarray(frame["funding_rate"].to_numpy(dtype=np.float64))
    if not np.isfinite(rates).all():
        raise BackendError(
            "execution_failed", f"funding series for {pair} contains non-finite rates"
        )
    return np.ascontiguousarray(-(-nanos // 1_000_000)), rates


def _rate(component: Any) -> float:
    """A cost component's rate as the canonical assembly applies it: zero when disabled."""
    return float(component.rate) if component.enabled else 0.0


def _entry_costs(model: CostModelSpec) -> dict[str, Any]:
    if model.maker_commission is not None:
        _unsupported("maker_commission for resting take-profit limits requires the Python engine")
    return {
        "commission_rate": _rate(model.commission),
        "slippage_rate": _rate(model.slippage),
        "funding_enabled": bool(model.funding.enabled),
    }


def _unsupported(message: str) -> NoReturn:
    raise BackendError("unsupported_spec", message)


def _validate_parameter(key: str, value: Any, kind: str, choices: Sequence[str]) -> None:
    """Refuse a value the port would not read as the configuration it is.

    Ports decode parameters permissively, so a value outside the declared shape
    would silently run as a default. Support checks only: nothing is defaulted
    or repaired here.
    """

    def number(item: Any) -> bool:
        return type(item) in (int, float) and math.isfinite(item)

    if kind in ("positive_int", "non_negative_int"):
        minimum = 1 if kind == "positive_int" else 0
        valid = type(value) is int and minimum <= value <= 2**63 - 1
    elif kind == "int32":
        valid = type(value) is int and -(2**31) <= value < 2**31
    elif kind == "number":
        valid = number(value)
    elif kind == "optional_number":
        valid = value is None or number(value)
    elif kind == "number_list":
        valid = isinstance(value, list) and all(number(item) for item in value)
    elif kind == "execution_map":
        valid = isinstance(value, dict) and all(
            isinstance(key, str)
            and (
                item is None
                or (
                    isinstance(item, dict)
                    and set(item) == {"instrument", "exposure"}
                    and isinstance(item["instrument"], str)
                    and bool(item["instrument"])
                    and number(item["exposure"])
                    and item["exposure"] != 0
                )
            )
            for key, item in value.items()
        )
    elif kind == "bool":
        valid = type(value) is bool
    elif kind == "text":
        valid = isinstance(value, str)
    elif kind == "choice":
        valid = isinstance(value, str) and value in choices
    elif kind == "choice_ignoring_case":
        # The port lower-cases the value before reading it, as Python does.
        valid = isinstance(value, str) and value.lower() in choices
    elif kind == "timeframe":
        valid = isinstance(value, str)
        if valid:
            _validate_timeframe(value)
    elif kind == "int_list":
        valid = isinstance(value, str) and all(
            part.strip().isdigit() and 0 < int(part) <= 2**63 - 1 for part in value.split(",")
        )
    elif kind == "text_list":
        valid = isinstance(value, list) and all(isinstance(item, str) for item in value)
    elif kind == "indexed_numbers":
        valid = (
            isinstance(value, dict)
            and all(number(item) for item in value.values())
            and all(str(item).isdigit() and 0 <= int(item) < 2**32 for item in value)
        )
    elif kind == "named_numbers":
        valid = (
            isinstance(value, dict)
            and all(number(item) for item in value.values())
            and all(isinstance(item, str) for item in value)
        )
    else:
        valid = False
    if not valid:
        _unsupported(f"{key} cannot be represented by the native {kind} parameter")


def _validate_timeframe(value: str) -> None:
    if not re.fullmatch(r"[1-9][0-9]*[mhdw]", value) or int(value[:-1]) > (2**63 - 1) // 604800000:
        _unsupported(f"unsupported native timeframe {value!r}; fixed m/h/d/w intervals required")


def _millis(moment: datetime) -> int:
    if moment.microsecond % 1000:
        _unsupported("Rust timestamps require millisecond precision")
    return int(moment.timestamp() * 1000)


def _timestamp(millis: int) -> str:
    return (
        datetime.fromtimestamp(millis / 1000, UTC)
        .isoformat(timespec="microseconds")
        .replace("+00:00", "Z")
    )


def _artifact_equity(columns: Mapping[str, np.ndarray]) -> ArtifactEquityColumns:
    """The native equity columns as the artifact's equity stream (realized equity = capital).

    The columns go over as they are — no record per observation. The artifact
    holds them to the record contract once for the whole column.
    """
    return ArtifactEquityColumns(
        timestamps=columns["timestamp"].astype("datetime64[ms]"),
        equity=columns["equity"],
        min_equity=columns["min_equity"],
        realized_equity=columns["capital"],
    )


def _trades(run_id: str, trades: list[dict]) -> list[dict]:
    records = []
    for index, trade in enumerate(trades):
        record = {
            "trade_id": f"{run_id}:trade:{index:08d}",
            "strategy_id": trade["strategy_id"],
            "instrument_id": trade["pair"],
            "side": trade["side"].lower(),
            # Native order side denotes exposure increase/decrease, even for shorts.
            "quantity": sum(order["amount"] for order in trade["orders"] if order["side"] == "buy"),
            "entry_execution_price": trade["current_average_price"],
            "entry_time": _timestamp(trade["entry_date"]),
            "initial_quantity": trade["amount"],
            "initial_entry_price": trade["entry_price"],
            "initial_stop_loss": trade["initial_stop_loss"],
            "gross_pnl": trade["pnl"],
            "net_pnl": trade["pnl"] - trade["commission"] - trade["funding_fee"],
            "funding": trade["funding_fee"],
        }
        if trade["exit_date"] is not None:
            record["exit_time"] = _timestamp(trade["exit_date"])
        if not trade["is_open"]:
            record["exit_reason"] = trade["exit_tag"] or "signal"
        records.append(record)
    return records


def _order_records(
    run_id: str, trades: list[dict], instruments: Mapping[str, InstrumentSpec] | None = None
) -> list[dict]:
    """Every fill as a canonical order record — the canonical publisher's `_order_records`.

    `trades` are in the artifact's trade numbering. Fills are ordered by time, then by
    the engine's run-wide fill number, exactly as the canonical ordering key does. A
    portfolio order on an instrument with a rule history carries the same
    `quantity_rule` the canonical publisher records.
    """
    instruments = instruments or {}

    def quantity_rule(order: dict, pair: str) -> dict:
        instrument = instruments.get(pair)
        if instrument is None:
            return {}
        at = datetime.fromtimestamp(order["timestamp"] / 1000, UTC)
        rule = order_quantity_rule(instrument, order.get("tag"), at)
        return {} if rule is None else {"quantity_rule": rule}

    fills = sorted(
        ((order, index) for index, trade in enumerate(trades) for order in trade["orders"]),
        key=lambda fill: (fill[0]["timestamp"], fill[0]["order_id"]),
    )
    return [
        {
            "event_id": f"{run_id}:order:{position:08d}",
            "trade_id": f"{run_id}:trade:{index:08d}",
            "timestamp": _timestamp(order["timestamp"]),
            "effect": order["effect"],
            "requested_price": order["requested_price"],
            "fill_price": order["price"],
            "quantity": order["amount"],
            "realized_pnl": order["realized_pnl"],
            "commission": order["fees"],
            "slippage": order["slippage"],
        }
        | quantity_rule(order, trades[index]["pair"])
        for position, (order, index) in enumerate(fills)
    ]


def _cost_records(run_id: str, trades: list[dict], funding_events: list[dict]) -> list[dict]:
    """Every cost the run charged — the canonical publisher's `_cost_records`.

    Commission and slippage come from each fill; funding from each settlement. Costs at
    one instant are ordered the canonical way: fills before funding (`fill:` sorts
    before `funding:`), fills by their run-wide number, settlements by the position
    they settled. The canonical publisher names a settlement after its ledger position,
    `repr((pair, strategy_id))` followed by a sequence, and two positions open at once
    always differ before the sequence — so the pair and strategy decide the order.
    """
    applications = [
        (order["timestamp"], f"fill:{order['order_id']:020d}:{component}", component, order[field])
        for trade in trades
        for order in trade["orders"]
        for component, field in (("commission", "fees"), ("slippage", "slippage"))
    ]
    applications.extend(
        (
            event["timestamp"],
            f"funding:{(event['pair'], event['strategy_id'])!r}",
            "funding",
            event["amount"],
        )
        for event in funding_events
    )
    applications.sort(key=lambda application: (application[0], application[1]))
    return [
        {
            "event_id": f"{run_id}:cost:{index:08d}",
            "timestamp": _timestamp(moment),
            "component": component,
            "amount": amount,
        }
        for index, (moment, _key, component, amount) in enumerate(applications)
    ]


def _liquidation_records(run_id: str, trades: list[dict]) -> list[dict]:
    """Every forced close — the canonical publisher's `_liquidation_records`."""
    forced = sorted(
        (
            (trade["exit_date"], f"{run_id}:trade:{index:08d}", trade["pair"])
            for index, trade in enumerate(trades)
            if trade["exit_tag"] == "liquidation" and trade["exit_date"] is not None
        ),
    )
    return [
        {
            "event_id": f"{run_id}:liquidation:{index:08d}",
            "timestamp": _timestamp(exit_date),
            "position_id": trade_id,
            "instrument_id": pair,
        }
        for index, (exit_date, trade_id, pair) in enumerate(forced)
    ]


def _candles(frame: DataFrame, pair: str, timeframe: str) -> tuple[np.ndarray, ...]:
    """Open-time milliseconds and the five OHLCV columns as contiguous int64/float64 arrays."""
    # A missing or empty stored frame is not replaced: the Python strategy would
    # fail or read nothing there, so a native stand-in would be a different run.
    if frame.empty:
        raise BackendError(
            "execution_failed", f"no stored {timeframe} candles for {pair} in the run window"
        )
    return (
        _millis_column(frame["date"]),
        *(
            np.ascontiguousarray(frame[name].to_numpy(dtype=np.float64))
            for name in ("open", "high", "low", "close", "volume")
        ),
    )


def _millis_column(dates: Any) -> np.ndarray:
    """`_millis` over a whole column: epoch milliseconds of each UTC open time."""
    nanos = DatetimeIndex(dates).tz_convert(None).as_unit("ns").to_numpy().astype("int64")
    # `_millis` read python datetimes, which carry microseconds: the same precision rule.
    if ((nanos // 1_000) % 1_000).any():
        _unsupported("Rust timestamps require millisecond precision")
    return np.ascontiguousarray(nanos // 1_000_000)
