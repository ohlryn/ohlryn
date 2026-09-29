"""Execute unpublished WFA variants through Python or one native batch per window."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np

from ohlryn.backtest.backends import (
    PYTHON_IDENTITY,
    BackendError,
    BacktestBackend,
    BacktestRequest,
    CandidateRun,
    CandidateTrade,
    load_backend,
    run_research_batch,
)
from ohlryn.config import load_backtest_spec
from ohlryn.wfa.research import ResearchConfig, research_variant_document
from ohlryn.wfa.research_policy import WindowPolicy
from ohlryn.wfa.research_schedule import apply_derived_params


def merged_research_parameters(config: ResearchConfig, combo: Mapping[str, Any]) -> dict[str, Any]:
    """Include fixed values, grid values, booleans, and derived sidecar rules."""

    base = config.document["strategies"][0].get("strategy_params") or {}
    merged = {**base, **combo}
    for key, values in config.grid.items():
        if key in merged and all(type(value) is bool for value in values):
            merged[key] = bool(merged[key])
    apply_derived_params(merged, config.wfa.get("derived_params", {}))
    return merged


def require_replayable_research_grid(
    config: ResearchConfig,
    workspace_path: Path,
    *,
    engine: str,
    backend: BacktestBackend | None = None,
    combinations: Sequence[Mapping[str, Any]] | None = None,
) -> None:
    """Reject a grid whose output schedule either engine cannot replay."""

    from ohlryn.backtest.engine.assembly import load_workspace_catalog
    from ohlryn.backtest.engine.parameters import (
        StrategyParameterError,
        validate_strategy_parameters,
    )
    from ohlryn.strategy import resolve_parameter_contracts

    strategy = config.document["strategies"][0]
    strategy_name = strategy["class_name"]
    layout = (config.document.get("workspace") or {}).get("layout", "nested")
    strategy_cls = load_workspace_catalog(workspace_path, layout=layout).catalog.select(
        strategy_name
    )
    if combinations is None:
        from itertools import product

        keys = tuple(config.grid)
        combinations = tuple(
            dict(zip(keys, values, strict=True)) for values in product(*config.grid.values())
        )
    scheduled_keys = set(config.grid) | set(config.wfa.get("derived_params", {}))
    try:
        for combo in combinations:
            parameters = merged_research_parameters(config, combo)
            validate_strategy_parameters(strategy_cls, parameters, label="wfa variant")
            validate_strategy_parameters(
                strategy_cls,
                {key: parameters[key] for key in scheduled_keys},
                label="wfa grid",
                scheduled=True,
            )
    except StrategyParameterError as exc:
        contracts = resolve_parameter_contracts(strategy_cls)
        python_allowed = sorted(
            key for key, contract in contracts.items() if contract["schedulable"]
        )
        hint = f"; schedulable keys: {python_allowed}" if contracts else ""
        raise BackendError(
            "unsupported_spec", f"{exc}{hint}; WFA schedule could not be replayed"
        ) from exc
    if engine == "rust":
        if backend is None:
            raise BackendError("unavailable", "Rust WFA requires an installed native provider")
        native_keys = getattr(backend, "schedulable_keys", None)
        if not callable(native_keys):
            raise BackendError(
                "unsupported_spec", "selected provider cannot validate native schedulable keys"
            )
        fixed = {
            key: value
            for key, value in (strategy.get("strategy_params") or {}).items()
            if key not in config.grid
        }
        try:
            native_allowed = set(native_keys(strategy_name, fixed))
        except ValueError as exc:
            raise BackendError(
                "unsupported_spec",
                f"native strategy {strategy_name!r} cannot replay a WFA schedule: {exc}",
            ) from exc
        unsupported = sorted(scheduled_keys - native_allowed)
        if unsupported:
            raise BackendError(
                "unsupported_spec",
                f"{strategy_name} cannot replay {unsupported} from a native schedule; "
                f"schedulable keys: {sorted(native_allowed)}",
            )


def execute_research_candidates(
    config: ResearchConfig,
    combinations: Sequence[Mapping[str, Any]],
    start: datetime,
    end: datetime,
    *,
    engine: str,
    data_dir: Path,
    workspace_path: Path,
    backend: BacktestBackend | None = None,
    prevalidated: bool = False,
) -> tuple[CandidateRun, ...]:
    """Execute one interval, with one native batch call for every Rust candidate."""

    # Research windows are half-open while the candle loader includes `data.end`.
    # The boundary candle must never appear in both fit and OOS runs.
    # The Rust provider accepts millisecond instants, so use the smallest
    # precision both engines can replay.
    inclusive_end = end - timedelta(milliseconds=1)
    if engine == "rust" and not prevalidated:
        require_replayable_research_grid(
            config, workspace_path, engine="rust", backend=backend, combinations=combinations
        )

    created_at = datetime.now(UTC)
    if engine == "rust":
        selected = backend if backend is not None else load_backend("rust")
        base = research_variant_document(config.document, {})
        base["data"] = {
            **base["data"],
            "start": start.isoformat().replace("+00:00", "Z"),
            "end": inclusive_end.isoformat().replace("+00:00", "Z"),
        }
        request = BacktestRequest(
            spec=load_backtest_spec(json.dumps(base, allow_nan=False)),
            data_dir=Path(data_dir).resolve(),
            workspace_path=Path(workspace_path).resolve(),
            run_id=f"wfa-{start:%Y%m%d%H%M%S}",
            created_at=created_at,
        )
        variants = tuple(merged_research_parameters(config, combo) for combo in combinations)
        return run_research_batch(request, variants, backend=selected)
    if engine != "python":
        raise BackendError("unavailable", f"WFA engine {engine!r} is not supported")

    requests: list[BacktestRequest] = []
    for index, combo in enumerate(combinations):
        variant = research_variant_document(
            config.document, merged_research_parameters(config, combo)
        )
        variant["data"] = {
            **variant["data"],
            "start": start.isoformat().replace("+00:00", "Z"),
            "end": inclusive_end.isoformat().replace("+00:00", "Z"),
        }
        spec = load_backtest_spec(json.dumps(variant, allow_nan=False))
        requests.append(
            BacktestRequest(
                spec=spec,
                data_dir=Path(data_dir).resolve(),
                workspace_path=Path(workspace_path).resolve(),
                run_id=f"wfa-{start:%Y%m%d%H%M%S}-{index}",
                created_at=created_at,
            )
        )
    from ohlryn.backtest.engine.assembly import build_engine

    results = []
    for request in requests:
        simulator = build_engine(
            request.spec,
            config_root=config.path.parent,
            data_dir=request.data_dir,
            workspace_path=request.workspace_path,
        )
        trades, equity = simulator.run()
        results.append(
            CandidateRun(
                spec_fingerprint=request.spec.fingerprint(),
                run_id=request.run_id,
                backend=PYTHON_IDENTITY,
                trades=tuple(
                    CandidateTrade(
                        trade.pair, trade.entry_date, float(trade.pnl), float(trade.pnl_pct)
                    )
                    for trade in trades
                ),
                equity=equity["equity"].to_numpy(),
                equity_timestamps=equity.index.to_numpy(dtype="datetime64[ms]"),
                min_equity=(
                    np.asarray(equity["min_equity"], dtype=float)
                    if "min_equity" in equity
                    else None
                ),
            )
        )
    return tuple(results)


def run_research_grid(
    config: ResearchConfig,
    data_start: datetime,
    data_end: datetime,
    *,
    engine: str,
    data_dir: Path,
    workspace_path: Path,
    window_policy: WindowPolicy | None = None,
) -> list[dict[str, Any]]:
    """Fit each planned window and measure the chosen candidate out of sample."""

    from itertools import product

    from ohlryn.wfa.research_policy import (
        WindowCandidate,
        WindowContext,
        load_window_policy,
        score_window,
        validate_policy_selector,
    )
    from ohlryn.wfa.research_score import summarize_candidate
    from ohlryn.wfa.research_update import research_windows

    backend = load_backend("rust") if engine == "rust" else None
    if engine == "rust" and not callable(getattr(backend, "run_batch", None)):
        raise BackendError("unsupported_spec", "selected provider has no native research batch")
    keys = list(config.grid)
    combinations = [
        dict(zip(keys, values, strict=True)) for values in product(*config.grid.values())
    ]
    require_replayable_research_grid(
        config, workspace_path, engine=engine, backend=backend, combinations=combinations
    )
    planned = research_windows(
        data_start, data_end, config.wfa["train_days"], config.wfa["test_days"]
    )
    selector = validate_policy_selector(config.wfa)
    policy = None
    if selector is not None:
        policy = (
            window_policy
            if window_policy is not None
            else load_window_policy(selector, workspace_path=workspace_path)
        )
    decided: list[dict[str, Any]] = []
    for index, (train_start, train_end, test_start, test_end) in enumerate(planned, 1):
        runs = execute_research_candidates(
            config,
            combinations,
            train_start,
            train_end,
            engine=engine,
            data_dir=data_dir,
            workspace_path=workspace_path,
            backend=backend,
            prevalidated=True,
        )
        context = WindowContext(
            start=train_start,
            end=train_end,
            data_dir=Path(data_dir).resolve(),
            workspace_path=Path(workspace_path).resolve(),
            document=config.document,
            options=config.wfa,
        )
        candidates = tuple(
            WindowCandidate(params=combo, run=run)
            for combo, run in zip(combinations, runs, strict=True)
        )
        summaries = tuple(summarize_candidate(run) for run in runs)
        assessments = score_window(candidates, context, policy=policy)
        scored = [
            {
                "params": dict(candidate.params),
                **summary,
                "fitness": assessment.score.value,
                "eligible": assessment.eligible,
            }
            for candidate, summary, assessment in zip(
                candidates, summaries, assessments, strict=True
            )
        ]
        alive = [row for row in scored if row["eligible"]]
        if not alive:
            continue
        winner = max(alive, key=lambda row: (row["fitness"], -row["mdd"], row["total_roi"]))
        test_run = execute_research_candidates(
            config,
            [winner["params"]],
            test_start,
            test_end,
            engine=engine,
            data_dir=data_dir,
            workspace_path=workspace_path,
            backend=backend,
            prevalidated=True,
        )[0]
        measured = summarize_candidate(test_run)
        decided.append(
            {
                "window": index,
                "train": f"{train_start.date()}~{train_end.date()}",
                "test": f"{test_start.date()}~{test_end.date()}",
                "is_fitness": winner["fitness"],
                "oos_roi": measured["total_roi"],
                "oos_mdd": measured["mdd"],
                "oos_trades": measured["trade_count"],
                "best_params": winner["params"],
            }
        )
    return decided
