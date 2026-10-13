"""Local synthetic reference profile; never reads a live account or market store.

Run with a Python environment containing Ohlryn's dependencies and psutil.
Use --source-root to compare a frozen baseline with the working tree, each in
a fresh process. --prepare creates the shared fixture before profiling.
"""

from __future__ import annotations

import argparse
import gc
import hashlib
import json
import sys
import threading
import time
import tracemalloc
import weakref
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
    parser.add_argument("--mode", choices=("full", "resume", "fallback"), default="fallback")
    parser.add_argument("--output", type=Path)
    parser.add_argument(
        "--drop-previous-performance",
        action="store_true",
        help="Model the producer releasing old performance after planning",
    )
    args = parser.parse_args()
    sys.path.insert(0, str(args.source_root.resolve()))

    import numpy as np
    import pandas as pd
    import psutil

    from ohlryn.application.reference.checkpoint import (
        checkpoint_path,
        execute_reference,
        run_checkpointed,
    )
    from ohlryn.application.reference.producer import atomic_json
    from ohlryn.backtest.engine import Backtester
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
    tracemalloc.start()
    worker = threading.Thread(target=sample, daemon=True)
    worker.start()
    old_refs = {}
    old_frame_bytes = {}
    boundaries = []
    original_run = Backtester.run_async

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
        session = kwargs["_checkpoint_session"]
        try:
            return await original_run(self, **kwargs)
        except Exception:
            old_refs["session"] = [weakref.ref(session)]
            old_refs["raw"] = [weakref.ref(v) for v in session.raw_frames.values()]
            old_refs["analyzed"] = [weakref.ref(v) for v in session.analyzed_frames.values()]
            old_refs["source"] = [weakref.ref(v) for v in self.data_provider.dataframes.values()]
            for key, frames in (
                ("raw", session.raw_frames),
                ("analyzed", session.analyzed_frames),
                ("source", self.data_provider.dataframes),
            ):
                old_frame_bytes[key] = sum(
                    int(v.memory_usage(deep=True).sum()) for v in frames.values()
                )
            traceback = sys.exception().__traceback__
            while traceback:
                if traceback.tb_frame.f_code.co_name == "run_async":
                    local = traceback.tb_frame.f_locals
                    old_refs["cache"] = [weakref.ref(local["cache"])]
                traceback = traceback.tb_next
            raise

    Backtester.run_async = observed
    started = time.monotonic()
    current = json.loads(reference.read_text()) if args.mode != "full" else None
    previous_traced = tracemalloc.get_traced_memory()[0]
    if args.drop_previous_performance and current is not None:
        current = {"refresh": current["refresh"]}
        gc.collect()
    performance_released = (
        previous_traced - tracemalloc.get_traced_memory()[0]
        if args.drop_previous_performance
        else 0
    )
    result = execute_reference(
        load_backtest_spec(json.dumps(config)),
        config_root=root,
        data_dir=root / ("original" if args.mode == "resume" else "revised"),
        producer={"fingerprint": "profile"},
        current=current,
        reference_path=reference,
        reason="RESUME_DUE",
        moment=start,
        write=atomic_json,
    )
    duration = time.monotonic() - started
    # Include the actual checkpoint/reference publication's serialization peak.
    output_stem = args.output.stem if args.output else f"profile-{args.mode}"
    atomic_json(root / f"{output_stem}.checkpoint.json", result.checkpoint)
    atomic_json(
        root / f"{output_stem}.result.json",
        {"trades": result.trades, "equity_curve": result.equity},
    )
    traced_current, traced_peak = tracemalloc.get_traced_memory()
    top = [str(stat) for stat in tracemalloc.take_snapshot().statistics("lineno")[:8]]
    stop.set()
    worker.join()
    tracemalloc.stop()
    parity = hashlib.sha256(
        json.dumps(
            [result.trades, result.equity, result.mdd, result.checkpoint["state"]], sort_keys=True
        ).encode()
    ).hexdigest()
    document = {
        "source_root": str(args.source_root),
        "mode": args.mode,
        "state": result.state,
        "reason": result.reason,
        "seconds": duration,
        "parity": parity,
        "initial": {"rss": initial.rss, "uss": initial.uss},
        "peak": peak,
        "traced_current": traced_current,
        "traced_peak": traced_peak,
        "previous_performance_released": performance_released,
        "drop_previous_performance": args.drop_previous_performance,
        "boundaries": boundaries,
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
