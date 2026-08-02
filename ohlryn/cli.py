"""Command line entrypoint for Ohlryn."""

from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path

from ohlryn import __version__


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
        "backtest",
        help="Run the backtest one config describes and publish its run artifact.",
        description=(
            "The config states the run: its account, costs, instruments, calendar, "
            "strategies, and where its candles and strategy sources live. The "
            "options below only override where those inputs are read from and "
            "where the artifact is written, so the same config reproduces the "
            "same run wherever it is checked out."
        ),
    )
    backtest.add_argument("--config", type=Path, required=True)
    backtest.add_argument(
        "--data", type=Path, help="Override the candle directory the config declares."
    )
    backtest.add_argument(
        "--workspace",
        type=Path,
        help="Override the strategy source directory the config declares.",
    )
    backtest.add_argument(
        "--output",
        type=Path,
        help="Root the run artifact is published under. Defaults to ./runs.",
    )
    backtest.add_argument("--run-id", help="Name this run. Generated when unstated.")
    backtest.add_argument(
        "--created-at", help="Artifact timestamp as ISO-8601 UTC. Defaults to now."
    )
    backtest.set_defaults(func=run_backtest_command)

    return parser


def run_doctor(_args: argparse.Namespace) -> int:
    print(f"Ohlryn {__version__}")
    print(f"Python {sys.version.split()[0]}")
    print("status: ok")
    return 0


def run_backtest_command(args: argparse.Namespace) -> int:
    from ohlryn.backtest.engine import EngineArtifactError, publish_engine_run
    from ohlryn.backtest.engine.assembly import EngineAssemblyError, build_engine

    try:
        spec = _load_spec(args.config)
        created_at = (
            None if args.created_at is None else _parse_utc_timestamp(args.created_at)
        )
        engine = build_engine(
            spec,
            config_root=args.config.parent.resolve(),
            data_dir=args.data,
            workspace_path=args.workspace,
        )
        engine.run()
        publication = publish_engine_run(
            engine,
            spec=spec,
            output_root=args.output if args.output is not None else Path("runs"),
            run_id=args.run_id,
            created_at=created_at,
        )
    except (EngineAssemblyError, EngineArtifactError) as exc:
        print(f"backtest error: {exc}", file=sys.stderr)
        return 2
    report = publication.report
    print(f"run_id: {publication.artifact.manifest.run_id}")
    print(f"trades: {report['trade_count']}")
    print(f"artifact: {publication.artifact_path}")
    return 0


def _load_spec(path: Path):
    from ohlryn.backtest._validation import SpecValidationError
    from ohlryn.backtest.engine.assembly import EngineAssemblyError
    from ohlryn.config import load_backtest_spec

    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise EngineAssemblyError(f"cannot read config {path}: {exc}") from exc
    try:
        return load_backtest_spec(text)
    except SpecValidationError as exc:
        raise EngineAssemblyError(f"invalid backtest config: {exc}") from exc


def _parse_utc_timestamp(value: str) -> datetime:
    from ohlryn.backtest.engine.assembly import EngineAssemblyError

    if type(value) is not str or not value.endswith("Z"):
        raise EngineAssemblyError(
            "created_at must be an explicit ISO-8601 UTC timestamp ending in Z"
        )
    try:
        return datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as exc:
        raise EngineAssemblyError("created_at must be a valid ISO-8601 UTC timestamp") from exc


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if not hasattr(args, "func"):
        parser.print_help()
        return 0

    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
