"""A command-line driver for the narrow toy tracer, for tests only.

The shipped ``ohlryn backtest`` command runs the event-driven engine. The toy
tracer is still reachable as a library call, and a handful of its checks are
about what happens in a *fresh interpreter* -- a stale bytecode file, an ambient
namespace package, a symlinked source -- which an in-process call cannot observe
because the importer state is already warm. Those checks need a process of their
own rather than the shipped entry point, so this driver gives them one.

It deliberately mirrors the exit codes and the ``backtest error:`` prefix the
shipped command used when it was wired to the tracer, so the checks assert on a
surface rather than on an exception type. Nothing outside the test suite imports
it, and it goes away with the tracer.
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path

# Running a file puts that file's directory first on the import path, which
# would place this suite's own modules ahead of everything a check is about.
# The shipped command was launched as `-m` from the repository root, so restore
# exactly that: the repository first, and this directory nowhere.
sys.path[0] = str(Path(__file__).resolve().parents[1])


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="toy-tracer")
    subcommands = parser.add_subparsers(dest="command")
    backtest = subcommands.add_parser("backtest")
    backtest.add_argument("--config", type=Path, required=True)
    backtest.add_argument("--workspace", type=Path, required=True)
    backtest.add_argument("--strategy-class", required=True)
    backtest.add_argument("--data", type=Path, required=True)
    backtest.add_argument("--output", type=Path, required=True)
    backtest.add_argument("--run-id", required=True)
    backtest.add_argument("--created-at", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    from ohlryn.backtest import BacktestRunError, BacktestRunInputs, run_backtest

    args = build_parser().parse_args(argv)
    try:
        created_at = _parse_utc_timestamp(args.created_at)
        result = run_backtest(
            BacktestRunInputs(
                config_path=args.config,
                workspace_path=args.workspace,
                strategy_class_name=args.strategy_class,
                data_path=args.data,
                output_root=args.output,
                run_id=args.run_id,
                created_at=created_at,
            )
        )
    except BacktestRunError as exc:
        print(f"backtest error: {exc}", file=sys.stderr)
        return 2
    print(f"run_id: {result.artifact.manifest.run_id}")
    print(f"status: {result.report['status']}")
    print(f"trades: {result.report['trade_count']}")
    print(f"final_cash: {result.report['final_cash']}")
    print(f"artifact: {result.artifact_path}")
    return 0


def _parse_utc_timestamp(value: str) -> datetime:
    from ohlryn.backtest import BacktestRunError

    if type(value) is not str or not value.endswith("Z"):
        raise BacktestRunError("created_at must be an explicit ISO-8601 UTC timestamp ending in Z")
    try:
        return datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as exc:
        raise BacktestRunError("created_at must be a valid ISO-8601 UTC timestamp") from exc


if __name__ == "__main__":
    raise SystemExit(main())
