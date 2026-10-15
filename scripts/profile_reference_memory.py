"""Local synthetic reference profile; never reads a live account or market store.

Run with a Python environment containing Ohlryn's dependencies and psutil.
Use --source-root to compare a frozen baseline with the working tree, each in
a fresh process. --prepare creates the shared fixture before profiling.
"""

from __future__ import annotations

import argparse
import gc
import hashlib
import inspect
import json
import sys
import threading
import time
import tracemalloc
import weakref
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path

STRATEGY = """
from ohlryn.strategy import IStrategy

class ProfileStrategy(IStrategy):
    can_short = False
    custom_leverage = 1

    async def calculate_indicators(self, pair, dataframe):
        result = dataframe.copy()
        for span in range(2, 26):
            result[f"ema_{span}"] = result["close"].ewm(span=span, adjust=False).mean()
        return result

    async def calculate_entry_trend(self, pair, dataframe):
        result = dataframe.copy()
        result["enter_long"] = (result.index % 25 == 1).astype(int)
        return result

    async def calculate_exit_trend(self, pair, dataframe):
        result = dataframe.copy()
        result["exit_long"] = (result.index % 25 == 6).astype(int)
        return result

    async def custom_stake_amount(self, current_time, pair, current_rate, side):
        return 100.0
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", type=Path, required=True)
    parser.add_argument("--fixture", type=Path, required=True)
    parser.add_argument("--prepare", action="store_true")
    parser.add_argument("--bars", type=int, default=2400)
    parser.add_argument("--pairs", type=int, default=3)
    parser.add_argument(
        "--mode", choices=("full", "resume", "fallback", "refresh"), default="fallback"
    )
    parser.add_argument("--output", type=Path)
    parser.add_argument("--strategies", type=int, default=1)
    parser.add_argument("--no-tracemalloc", action="store_true")
    parser.add_argument("--no-checkpoint", action="store_true", help="Full run without capture")
    parser.add_argument("--data-version", choices=("auto", "original", "revised"), default="auto")
    parser.add_argument(
        "--drop-previous-performance",
        action="store_true",
        help="Model the producer releasing old performance after planning",
    )
    args = parser.parse_args()
    if args.strategies < 1:
        parser.error("--strategies must be at least 1")
    if args.no_checkpoint and args.mode != "full":
        parser.error("--no-checkpoint requires --mode full")
    sys.path.insert(0, str(args.source_root.resolve()))

    import numpy as np
    import pandas as pd
    import psutil

    from ohlryn.application.reference import checkpoint as checkpoint_module
    from ohlryn.application.reference import producer as producer_module
    from ohlryn.application.reference.checkpoint import (
        checkpoint_path,
        execute_reference,
        run_checkpointed,
    )
    from ohlryn.application.reference.producer import atomic_json
    from ohlryn.backtest.engine import Backtester
    from ohlryn.backtest.engine.checkpoint import CheckpointSession
    from ohlryn.config import load_backtest_spec

    root = args.fixture.resolve()
    start = datetime(2026, 1, 1, tzinfo=UTC)
    generation = "a" * 32
    reference = root / "profile.ref.json"
    config_path = root / "config.json"
    if args.prepare:
        root.mkdir(parents=True, exist_ok=False)
        strategies = root / "workspace/strategies"
        strategies.mkdir(parents=True)
        (strategies / "profile.py").write_text(STRATEGY)
        instruments = [
            {
                "id": f"COIN{i}/USDT",
                "currency": f"COIN{i}",
                "settlement_currency": "USDT",
                "type": "spot",
                "multiplier": 1,
            }
            for i in range(args.pairs)
        ]
        config = {
            "schema_version": 1,
            "account": {
                "settlement_currency": "USDT",
                "initial_cash": 10000,
                "margin": {"policy": "cross", "max_leverage": 1, "short_enabled": False},
            },
            "cost_model": {
                "commission": {"enabled": True, "model": "proportional", "rate": 0.0007},
                "slippage": {"enabled": True, "model": "proportional", "rate": 0.0003},
                "funding": {"enabled": False},
            },
            "execution_policy": {"event_order": "candle_event_order_v1"},
            "mark_policy": {"policy": "position_worst"},
            "liquidation_policy": {"maintenance_margin_rate": 0.004},
            "data": {
                "exchange": "synthetic",
                "start": start.isoformat().replace("+00:00", "Z"),
                "end": (start + timedelta(hours=args.bars)).isoformat().replace("+00:00", "Z"),
            },
            "workspace": {"source": "external", "path": "workspace"},
            "strategies": [
                {
                    "id": "profile",
                    "class_name": "ProfileStrategy",
                    "instruments": instruments,
                    "timeframe": "1h",
                    "calendar": "always_open",
                    "required_history_bars": 1000,
                }
            ],
        }
        config_path.write_text(json.dumps(config))
        for directory, revised in (("original", False), ("revised", True)):
            data = root / directory / "synthetic"
            data.mkdir(parents=True)
            for i in range(args.pairs):
                close = 100 + i + 5 * np.sin(np.arange(args.bars) / 13)
                if revised and i == 0:
                    close[100] += 0.5
                pd.DataFrame(
                    {
                        "date": pd.date_range(start, periods=args.bars, freq="1h"),
                        "open": close,
                        "high": close + 1,
                        "low": close - 1,
                        "close": close,
                        "volume": np.ones(args.bars),
                    }
                ).to_feather(data / f"COIN{i}_USDT-1h.feather")
        prefix = json.loads(json.dumps(config))
        prefix["data"]["end"] = (
            (start + timedelta(hours=args.bars - 100)).isoformat().replace("+00:00", "Z")
        )
        result = run_checkpointed(
            load_backtest_spec(json.dumps(prefix)),
            config_root=root,
            data_dir=root / "original",
            producer="profile",
            generation=generation,
        )
        assert result.checkpoint is not None
        atomic_json(checkpoint_path(reference, generation), result.checkpoint)
        atomic_json(
            reference,
            {
                "refresh": {
                    "generation_id": generation,
                    "checkpoint_available": True,
                    # A source root from before audits were removed would
                    # otherwise rerun full to audit the resume being measured.
                    "last_full_audit_at": start.isoformat(),
                    "checkpoint_generations": [generation],
                },
                "trades": result.trades,
                "equity_curve": result.equity,
            },
        )
        print(json.dumps({"fixture": str(root), "bars": args.bars, "pairs": args.pairs}))
        return

    config = json.loads(config_path.read_text())
    process = psutil.Process()
    stop = threading.Event()
    peak = {"rss": 0, "uss": 0}

    def sample():
        while not stop.is_set():
            memory = process.memory_full_info()
            for key in peak:
                peak[key] = max(peak[key], getattr(memory, key))
            stop.wait(0.01)

    gc.collect()
    initial = process.memory_full_info()
    if not args.no_tracemalloc:
        tracemalloc.start()
    worker = threading.Thread(target=sample, daemon=True)
    worker.start()
    old_refs = {}
    prior_strategy_refs = []
    strategy_boundaries = []
    phases = []
    max_traced_peak = 0
    old_frame_bytes = {}
    boundaries = []
    original_run = Backtester.run_async
    analyzed_rows = []
    original_analyze = CheckpointSession.analyze

    async def observed_analysis(self, strategy, pair, frame):
        analyzed_rows.append(
            {
                "pair": pair,
                "strategy": strategy.strategy_id,
                "timeframe": strategy.timeframe,
                "rows": len(frame),
                "range_start": frame.index.start
                if isinstance(frame.index, pd.RangeIndex)
                else None,
            }
        )
        return await original_analyze(self, strategy, pair, frame)

    CheckpointSession.analyze = observed_analysis

    async def observed(self, **kwargs):
        gc.collect()
        memory = process.memory_full_info()
        boundaries.append(
            {
                "rss": memory.rss,
                "uss": memory.uss,
                "traced": tracemalloc.get_traced_memory()[0],
                "old_alive": {
                    key: sum(ref() is not None for ref in refs) for key, refs in old_refs.items()
                },
            }
        )
        strategy_boundaries.append(
            {
                "prior_alive": sum(ref() is not None for ref in prior_strategy_refs),
                "rss": memory.rss,
                "uss": memory.uss,
            }
        )
        session = kwargs["_checkpoint_session"]
        try:
            value = await original_run(self, **kwargs)
            prior_strategy_refs.extend(
                [weakref.ref(self), weakref.ref(session), weakref.ref(value[1])]
            )
            prior_strategy_refs.extend(
                weakref.ref(v) for v in self.data_provider.dataframes.values()
            )
            return value
        except Exception:
            old_refs["session"] = [weakref.ref(session)]
            old_refs["raw"] = [weakref.ref(v) for v in session.raw_frames.values()]
            # Source roots from before the analyzed evidence was retired keep these.
            analyzed = getattr(session, "analyzed_frames", {})
            old_refs["analyzed"] = [weakref.ref(v) for v in analyzed.values()]
            old_refs["source"] = [weakref.ref(v) for v in self.data_provider.dataframes.values()]
            for key, frames in (
                ("raw", session.raw_frames),
                ("analyzed", analyzed),
                ("source", self.data_provider.dataframes),
            ):
                old_frame_bytes[key] = sum(
                    int(v.memory_usage(deep=True).sum()) for v in frames.values()
                )
            traceback = sys.exception().__traceback__
            while traceback:
                if traceback.tb_frame.f_code.co_name == "run_async":
                    local = traceback.tb_frame.f_locals
                    # A revision found while scanning raw inputs fails before
                    # the candle cache exists.
                    if "cache" in local:
                        old_refs["cache"] = [weakref.ref(local["cache"])]
                traceback = traceback.tb_next
            raise

    Backtester.run_async = observed

    class ObservedHistory(list):
        pass

    def measured(name, operation):
        def call(*arguments, **keywords):
            nonlocal max_traced_peak
            max_traced_peak = max(max_traced_peak, tracemalloc.get_traced_memory()[1])
            tracemalloc.reset_peak()
            before = process.memory_full_info()
            phase_start = time.monotonic()
            if args.no_checkpoint and name == "engine_encode_projection":
                keywords["capture_checkpoint"] = False
            value = operation(*arguments, **keywords)
            if args.mode == "refresh" and name == "engine_encode_projection":
                value.trades = ObservedHistory(value.trades)
                value.equity = ObservedHistory(value.equity)
                prior_strategy_refs.extend([weakref.ref(value.trades), weakref.ref(value.equity)])
            after = process.memory_full_info()
            traced_peak = tracemalloc.get_traced_memory()[1]
            max_traced_peak = max(max_traced_peak, traced_peak)
            phases.append(
                {
                    "phase": name,
                    "seconds": time.monotonic() - phase_start,
                    "rss_before": before.rss,
                    "rss_after": after.rss,
                    "uss_before": before.uss,
                    "uss_after": after.uss,
                    "traced_peak": traced_peak,
                }
            )
            return value

        return call

    read_checkpoint_for_verification = checkpoint_module._read_checkpoint
    checkpoint_module._read_checkpoint = measured(
        "checkpoint_read", checkpoint_module._read_checkpoint
    )
    checkpoint_module.run_checkpointed = measured(
        "engine_encode_projection", checkpoint_module.run_checkpointed
    )
    atomic_json = measured("publication", atomic_json)
    producer_module.atomic_json = atomic_json
    if hasattr(producer_module, "_atomic_checkpoint"):
        producer_module._atomic_checkpoint = measured(
            "checkpoint_write", producer_module._atomic_checkpoint
        )
    started = time.monotonic()

    def finish_measurement():
        duration = time.monotonic() - started
        traced_current, traced_peak = tracemalloc.get_traced_memory()
        top = (
            [str(stat) for stat in tracemalloc.take_snapshot().statistics("lineno")[:8]]
            if not args.no_tracemalloc
            else []
        )
        stop.set()
        worker.join()
        tracemalloc.stop()
        return duration, traced_current, max(traced_peak, max_traced_peak), top

    current = json.loads(reference.read_text()) if args.mode not in {"full", "refresh"} else None
    previous_traced = tracemalloc.get_traced_memory()[0]
    if args.drop_previous_performance and current is not None:
        current = {"refresh": current["refresh"]}
        gc.collect()
    performance_released = (
        previous_traced - tracemalloc.get_traced_memory()[0]
        if args.drop_previous_performance
        else 0
    )
    if args.mode == "refresh":
        from ohlryn.acquisition.result import CandleAcquisitionResult

        # All strategies replay the same frozen local store through the public
        # producer. Only venue acquisition is replaced, so no network is used.
        document = deepcopy(config)
        document["venue"] = {"exchange": "synthetic", "market": "spot"}
        document["strategies"] = [
            {**deepcopy(config["strategies"][0]), "id": f"profile{i}"}
            for i in range(args.strategies)
        ]
        producer_module._AUTOMATIC_ACQUISITION_SOURCES = frozenset({"synthetic"})
        producer_module._delisted = lambda *a, **k: set()

        def coverage(pair, timeframe, **kwargs):
            path = root / "original/synthetic" / f"{pair.replace('/', '_')}-{timeframe}.feather"
            return CandleAcquisitionResult(path, pd.read_feather(path), False)

        producer_module.ensure_candle_coverage = coverage
        moment = start + timedelta(
            hours=len(pd.read_feather(root / "original/synthetic/COIN0_USDT-1h.feather"))
        )
        output_stem = args.output.stem if args.output else "profile-refresh"
        reference_dir = root / output_stem
        # Each subprocess uses its own publication directory.
        reference_dir.mkdir(exist_ok=False)
        producer = {
            "ohlryn_engine_version": "a" * 64,
            "reference_runner_version": "b" * 64,
            "strategy_source_fingerprint": "c" * 64,
        }
        producer["fingerprint"] = hashlib.sha256(
            json.dumps(producer, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        outcomes = producer_module.refresh_bot(
            document,
            "profile",
            reference_dir,
            config_root=root,
            data_directory=root / "original",
            as_of=moment,
            clock=lambda: moment,
            producers={s["id"]: producer for s in document["strategies"]},
        )
        if not all(outcomes.values()):
            raise RuntimeError(outcomes)
        duration, traced_current, traced_peak, top = finish_measurement()
        performance_hashes = []
        for path in sorted(reference_dir.glob("*.ref.json")):
            published = json.loads(path.read_text())
            saved_payload = read_checkpoint_for_verification(
                checkpoint_path(path, published["refresh"]["generation_id"])
            )
            saved = saved_payload.to_dict() if hasattr(saved_payload, "to_dict") else saved_payload
            performance_hashes.append(
                hashlib.sha256(
                    json.dumps(
                        [
                            published["trades"],
                            published["equity_curve"],
                            published["trade_mdd"],
                            saved["state"],
                        ],
                        sort_keys=True,
                    ).encode()
                ).hexdigest()
            )
        parity = performance_hashes
        state, reason = "FULL_SUCCESS", "refresh"
    else:
        data_version = args.data_version
        if data_version == "auto":
            data_version = "original" if args.mode == "resume" else "revised"
        legacy = {}
        if "moment" in inspect.signature(execute_reference).parameters:
            # A source root from before audits were removed still asks for these.
            legacy = {"moment": start, "write": atomic_json}
        result = execute_reference(
            load_backtest_spec(json.dumps(config)),
            config_root=root,
            data_dir=root / data_version,
            producer={"fingerprint": "profile"},
            current=current,
            reference_path=reference,
            reason="RESUME_DUE",
            **legacy,
        )
        output_stem = args.output.stem if args.output else f"profile-{args.mode}"
        publish_arguments = {"write": atomic_json}
        if hasattr(producer_module, "_atomic_checkpoint"):
            publish_arguments["write_checkpoint"] = producer_module._atomic_checkpoint
        checkpoint_module.publish_generation(
            root / f"{output_stem}.ref.json",
            {
                "refresh": {"generation_id": result.generation},
                "trades": result.trades,
                "equity_curve": result.equity,
            },
            result,
            None,
            **publish_arguments,
        )
        duration, traced_current, traced_peak, top = finish_measurement()
        performance_parity = hashlib.sha256(
            json.dumps([result.trades, result.equity, result.mdd], sort_keys=True).encode()
        ).hexdigest()
        checkpoint = result.checkpoint
        parity = hashlib.sha256(
            json.dumps(
                [
                    result.trades,
                    result.equity,
                    result.mdd,
                    checkpoint["state"] if checkpoint else None,
                ],
                sort_keys=True,
            ).encode()
        ).hexdigest()
        state, reason = result.state, result.reason
    document = {
        "source_root": str(args.source_root),
        "tracemalloc": not args.no_tracemalloc,
        "capture_checkpoint": not args.no_checkpoint,
        "data_version": args.data_version,
        "performance_parity": performance_parity if args.mode != "refresh" else None,
        "mode": args.mode,
        "state": state,
        "reason": reason,
        "seconds": duration,
        "parity": parity,
        "initial": {"rss": initial.rss, "uss": initial.uss},
        "peak": peak,
        "traced_current": traced_current,
        "traced_peak": max(traced_peak, max_traced_peak),
        "previous_performance_released": performance_released,
        "drop_previous_performance": args.drop_previous_performance,
        "boundaries": boundaries,
        "strategy_boundaries": strategy_boundaries,
        "analyzed_rows": analyzed_rows,
        "phases": phases,
        "strategies": args.strategies,
        "traced_top": top,
        "old_frame_bytes": old_frame_bytes,
        "checkpoint_bytes": checkpoint_path(reference, generation).stat().st_size,
        "reference_bytes": reference.stat().st_size,
    }
    output = json.dumps(document, indent=2)
    if args.output:
        args.output.write_text(output + "\n")
    print(output)


if __name__ == "__main__":
    main()
