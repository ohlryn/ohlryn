"""Incremental research WFA execution and adjacent schedule updates."""

from __future__ import annotations

import hashlib
import json
import shutil
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from ohlryn._validation import SpecValidationError
from ohlryn.application.root import resolve_ohlryn_root
from ohlryn.backtest.artifacts import BackendIdentity
from ohlryn.backtest.backends import PYTHON_IDENTITY, load_backend
from ohlryn.backtest.engine.assembly import load_workspace_catalog
from ohlryn.backtest.engine.data import get_data_end_date, get_data_start_date
from ohlryn.backtest.inputs import resolve_location
from ohlryn.data import parse_timeframe
from ohlryn.data.equity_store import parse_data_sources
from ohlryn.strategy.loader import SOURCE_PATH_ATTRIBUTE
from ohlryn.wfa.research import ResearchConfig, load_research_config
from ohlryn.wfa.research_policy import load_window_policy, validate_policy_selector
from ohlryn.wfa.research_schedule import (
    detect_update_mode,
    results_to_schedule,
    write_schedule_json,
)


def research_locations(
    config: ResearchConfig, data_override: Path | None, workspace_override: Path | None
) -> tuple[Path, Path]:
    """Resolve the same data and workspace paths a canonical backtest receives."""

    default_data = resolve_ohlryn_root("local", anchor=config.path).data
    data_dir = Path(data_override).resolve() if data_override is not None else default_data
    workspace = config.document.get("workspace") or {}
    workspace_path = resolve_location(
        config.path.parent, workspace.get("path", "."), workspace_override, "workspace path"
    )
    return data_dir, workspace_path


def resolve_research_data_range(
    config: ResearchConfig, data_dir: Path
) -> tuple[datetime, datetime]:
    """Use canonical candle availability without fetching or modifying data."""

    strategy = config.document["strategies"][0]
    pairs = [item["id"] if isinstance(item, dict) else item for item in strategy["instruments"]]
    data = config.document["data"]
    exchange = data["exchange"]
    market_type = data.get("market_type") or ("stock" if exchange == "us" else "crypto")
    args = {
        "data_dir": data_dir,
        "exchange": exchange,
        "market_type": market_type,
        "sources": parse_data_sources(data["sources"]) if "sources" in data else None,
    }
    declared = datetime.strptime(config.wfa.get("data_start", "2020-01-01"), "%Y-%m-%d").replace(
        tzinfo=UTC
    )
    actual_start = get_data_start_date(pairs, strategy["timeframe"], **args)
    last_open = get_data_end_date(pairs, strategy["timeframe"], **args)
    if last_open is None:
        raise SpecValidationError(f"WFA found no stored candles in {data_dir}")
    # The data accessor returns the last candle's open. Research intervals
    # are end-exclusive; extend by one candle so the last stored bar survives
    # the engine's inclusive end minus one millisecond conversion.
    actual_end = last_open + parse_timeframe(strategy["timeframe"])
    start = max(declared, actual_start) if actual_start is not None else declared
    if start >= actual_end:
        raise SpecValidationError("WFA data range is too short for a training window")
    return start, actual_end


def research_windows(
    data_start: datetime, data_end: datetime, train_days: int, test_days: int
) -> list[tuple[datetime, datetime, datetime, datetime]]:
    """Rolling day windows, including a final incomplete out-of-sample interval."""

    windows = []
    boundary = data_start + timedelta(days=train_days)
    while boundary < data_end:
        windows.append(
            (
                boundary - timedelta(days=train_days),
                boundary,
                boundary,
                min(boundary + timedelta(days=test_days), data_end),
            )
        )
        boundary += timedelta(days=test_days)
    return windows


def _research_policy_hash(root: Path) -> str:
    """Fingerprint CLI orchestration and its shipped per-candidate fitness functions."""

    policy = hashlib.sha256()
    for module in sorted((*root.glob("research*.py"), root / "fitness.py")):
        policy.update(module.name.encode())
        policy.update(module.read_bytes())
    return policy.hexdigest()


def research_config_hash(
    config: ResearchConfig,
    workspace_path: Path,
    *,
    engine: str,
    data_dir: Path,
    backend_identity: BackendIdentity,
    window_policy_digest: str | None = None,
) -> str:
    """Bind result reuse to the full execution document and effective inputs."""

    strategy = config.document["strategies"][0]
    layout = (config.document.get("workspace") or {}).get("layout", "nested")
    selected = load_workspace_catalog(workspace_path, layout=layout).catalog.select(
        strategy["class_name"]
    )
    # The trusted workspace loader unregisters its modules after discovery, so
    # inspect.getsource(class) has no module to find. Hash the source it actually
    # loaded instead; this also notices helper edits in the same file.
    source_path = getattr(selected, SOURCE_PATH_ATTRIBUTE, None)
    if not source_path:
        raise SpecValidationError(f"cannot locate source for strategy {strategy['class_name']!r}")
    source_hash = hashlib.sha256(Path(source_path).read_bytes()).hexdigest()
    payload = {
        "wfa": config.wfa,
        "document": config.document,
        "strategy_source_hash": source_hash,
        "engine": engine,
        "backend": {"name": backend_identity.name, "version": backend_identity.version},
        "research_policy_hash": _research_policy_hash(Path(__file__).parent),
        "window_policy_digest": window_policy_digest,
        "data_dir": str(Path(data_dir).resolve()),
        "workspace_path": str(Path(workspace_path).resolve()),
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, default=str, allow_nan=False).encode()
    ).hexdigest()[:16]


def _read_results(path: Path) -> tuple[list[dict[str, Any]], str | None]:
    if not path.exists():
        return [], None
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, list):
        return data, None
    if not isinstance(data, dict) or not isinstance(data.get("windows"), list):
        raise SpecValidationError(f"WFA results {path} must contain windows")
    return data["windows"], data.get("config_hash")


def _incomplete(window: dict[str, Any], test_days: int) -> bool:
    start, end = window["test"].split("~")
    return (datetime.fromisoformat(end) - datetime.fromisoformat(start)).days < test_days


def _trailing_incomplete_count(windows: list[dict[str, Any]], test_days: int) -> int:
    count = 0
    for window in reversed(windows):
        if not _incomplete(window, test_days):
            break
        count += 1
    return count


def _expected_entries(windows: list[dict[str, Any]], config: ResearchConfig) -> int:
    if not windows:
        return 1
    return len(
        results_to_schedule(
            windows,
            data_start=config.wfa.get("data_start", "2020-01-01"),
            bool_params=[
                key
                for key, values in config.grid.items()
                if all(type(value) is bool for value in values)
            ],
            derived_params=config.wfa.get("derived_params"),
            test_days=config.wfa["test_days"],
        )
    )


def _coverage_end(
    config: ResearchConfig, data_start: datetime, data_end: datetime
) -> datetime | None:
    windows = research_windows(
        data_start, data_end, config.wfa["train_days"], config.wfa["test_days"]
    )
    if not windows:
        return None
    return (windows[-1][2] + timedelta(days=config.wfa["test_days"])).replace(
        hour=0, minute=0, second=0, microsecond=0
    )


def _write_outputs(
    windows: list[dict[str, Any]],
    config: ResearchConfig,
    config_hash: str,
    results_path: Path,
    schedule_path: Path,
    coverage_end: datetime | None,
) -> None:
    if not windows:
        raise SpecValidationError("WFA cannot write a schedule without a selected window")
    schedule = results_to_schedule(
        windows,
        data_start=config.wfa.get("data_start", "2020-01-01"),
        bool_params=[
            key
            for key, values in config.grid.items()
            if all(type(value) is bool for value in values)
        ],
        derived_params=config.wfa.get("derived_params"),
        test_days=config.wfa["test_days"],
        coverage_end=coverage_end,
    )
    results_path.parent.mkdir(parents=True, exist_ok=True)
    schedule_path.parent.mkdir(parents=True, exist_ok=True)

    def stage(target: Path) -> Path:
        with tempfile.NamedTemporaryFile(
            prefix=f".{target.name}.", suffix=".tmp", dir=target.parent, delete=False
        ) as temporary:
            return Path(temporary.name)

    schedule_temp = stage(schedule_path)
    results_temp = stage(results_path)
    backup = stage(results_path)
    had_results = results_path.exists()
    try:
        write_schedule_json(schedule, schedule_temp)
        results_temp.write_text(
            json.dumps({"config_hash": config_hash, "windows": windows}, indent=2),
            encoding="utf-8",
        )
        if had_results:
            shutil.copy2(results_path, backup)
        results_temp.replace(results_path)
        try:
            schedule_temp.replace(schedule_path)
        except OSError:
            if had_results:
                backup.replace(results_path)
            else:
                results_path.unlink(missing_ok=True)
            raise
    finally:
        schedule_temp.unlink(missing_ok=True)
        results_temp.unlink(missing_ok=True)
        backup.unlink(missing_ok=True)


def update_research(
    config_path: Path,
    *,
    engine: str,
    data_dir: Path | None = None,
    workspace_path: Path | None = None,
    results_path: Path | None = None,
    force: bool = False,
) -> tuple[str, Path, Path]:
    """Resume, regenerate, or run the WFA and its adjacent execution schedule."""

    from ohlryn.wfa.research_run import run_research_grid

    config = load_research_config(config_path)
    data_root, workspace = research_locations(config, data_dir, workspace_path)
    start, end = resolve_research_data_range(config, data_root)
    identity = PYTHON_IDENTITY if engine == "python" else load_backend(engine).identity
    selector = validate_policy_selector(config.wfa)
    window_policy = load_window_policy(selector, workspace_path=workspace) if selector else None
    policy_digest = window_policy.implementation_digest if window_policy else None
    config_hash = research_config_hash(
        config,
        workspace,
        engine=engine,
        data_dir=data_root,
        backend_identity=identity,
        window_policy_digest=policy_digest,
    )
    result_file = (
        Path(results_path)
        if results_path is not None
        else Path("experiments") / f"{config.path.stem}_grid_wfa.json"
    )
    schedule_file = config.path.with_name(f"{config.path.stem}.schedule.json")
    previous, _ = _read_results(result_file)
    coverage_end = _coverage_end(config, start, end)
    mode = detect_update_mode(
        result_file,
        schedule_file,
        config_hash=config_hash,
        expected_n_entries=_expected_entries(previous, config),
        now=datetime.now(UTC),
        force=force,
    )
    if mode == "skip":
        return mode, result_file, schedule_file
    if mode == "regenerate":
        _write_outputs(previous, config, config_hash, result_file, schedule_file, coverage_end)
        return mode, result_file, schedule_file
    if mode == "full":
        windows = run_research_grid(
            config,
            start,
            end,
            engine=engine,
            data_dir=data_root,
            workspace_path=workspace,
            window_policy=window_policy,
        )
    else:
        drop = _trailing_incomplete_count(previous, config.wfa["test_days"])
        if drop:
            kept = previous[:-drop]
            resume = datetime.fromisoformat(previous[-drop]["test"].split("~")[0]).replace(
                tzinfo=UTC
            )
        else:
            kept = previous
            resume = datetime.fromisoformat(previous[-1]["test"].split("~")[0]).replace(
                tzinfo=UTC
            ) + timedelta(days=config.wfa["test_days"])
        new = run_research_grid(
            config,
            resume - timedelta(days=config.wfa["train_days"]),
            end,
            engine=engine,
            data_dir=data_root,
            workspace_path=workspace,
            window_policy=window_policy,
        )
        if not new:
            return mode, result_file, schedule_file
        windows = kept + new
        for index, window in enumerate(windows, 1):
            window["window"] = index
    _write_outputs(windows, config, config_hash, result_file, schedule_file, coverage_end)
    return mode, result_file, schedule_file
