"""Check that a candidate's strategies assemble on its data, without a backtest."""

from __future__ import annotations

from pathlib import Path


def check_candidate_setup(config: Path, *, data_dir: Path) -> list[str]:
    """The strategies that assembled; raises what a backtest refuses before its first candle."""

    from ohlryn.backtest.engine.assembly import build_engine
    from ohlryn.config import load_backtest_spec_files

    spec = load_backtest_spec_files([config], data_dir=data_dir)
    engine = build_engine(spec, config_root=config.parent.resolve(), data_dir=data_dir)
    engine.check_setup()
    return [str(strategy.payload["id"]) for strategy in spec.strategies]


__all__ = ["check_candidate_setup"]
