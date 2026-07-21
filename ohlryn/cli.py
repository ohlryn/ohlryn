"""Command line entrypoint for Ohlryn."""

from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path

from ohlryn import __version__
from ohlryn.backtest import BacktestRunError, BacktestRunInputs, run_backtest


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ohlryn",
        description="Research-to-live trading framework for external strategies.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    subcommands = parser.add_subparsers(dest="command")

    doctor = subcommands.add_parser("doctor", help="Check the local Ohlryn installation.")
    doctor.set_defaults(func=run_doctor)

    backtest = subcommands.add_parser(
        "backtest", help="Run the narrow explicit-input causal bar-event toy tracer."
    )
    backtest.add_argument("--config", type=Path, required=True)
    backtest.add_argument("--workspace", type=Path, required=True)
    backtest.add_argument("--strategy-class", required=True)
    backtest.add_argument("--data", type=Path, required=True)
    backtest.add_argument("--output", type=Path, required=True)
    backtest.add_argument("--run-id", required=True)
    backtest.add_argument("--created-at", required=True)
    backtest.add_argument("--build-version", required=True)
    backtest.add_argument("--seed", type=int, required=True)
    backtest.set_defaults(func=run_backtest_command)

    return parser


def run_doctor(_args: argparse.Namespace) -> int:
    print(f"Ohlryn {__version__}")
    print(f"Python {sys.version.split()[0]}")
    print("status: ok")
    return 0


def run_backtest_command(args: argparse.Namespace) -> int:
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
                build_version=args.build_version,
                seed=args.seed,
            )
        )
    except BacktestRunError as exc:
        print(f"backtest error: {exc}", file=sys.stderr)
        return 2
    print(f"run_id: {result.artifact.manifest.run_id}")
    print(f"status: {result.artifact.report['status']}")
    print(f"trades: {result.artifact.report['trade_count']}")
    print(f"final_cash: {result.artifact.report['final_cash']}")
    print(f"artifact: {result.artifact_path}")
    return 0


def _parse_utc_timestamp(value: str) -> datetime:
    if type(value) is not str or not value.endswith("Z"):
        raise BacktestRunError("created_at must be an explicit ISO-8601 UTC timestamp ending in Z")
    try:
        return datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as exc:
        raise BacktestRunError("created_at must be a valid ISO-8601 UTC timestamp") from exc


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if not hasattr(args, "func"):
        parser.print_help()
        return 0

    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
