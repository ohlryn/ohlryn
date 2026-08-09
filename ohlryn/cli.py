"""Command line entrypoint for Ohlryn."""

from __future__ import annotations

import argparse
import sys
from dataclasses import replace
from datetime import UTC, date, datetime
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

    download = subcommands.add_parser(
        "download",
        help="Acquire public exchange candles into the directory a run reads.",
        description=(
            "Downloads public exchange candles into the same layout the backtest "
            "loader opens, so a run needs no further conversion. Existing files "
            "are merged with rather than replaced, and only candles whose "
            "interval has closed are stored. Needs the optional download "
            "dependency: pip install 'ohlryn[download]'"
        ),
    )
    download.add_argument(
        "--pair",
        nargs="+",
        required=True,
        metavar="PAIR",
        help="Pairs to acquire. BTC/USDT is spot, BTC/USDT:USDT is a USD-margined future.",
    )
    download.add_argument(
        "--timeframe",
        nargs="+",
        required=True,
        metavar="TIMEFRAME",
        help="Candle timeframes, such as 1h 4h 1d.",
    )
    download.add_argument(
        "--start",
        required=True,
        help="First day to acquire, as YYYY-MM-DD or an ISO-8601 UTC timestamp ending in Z.",
    )
    download.add_argument(
        "--end",
        help="Last instant to acquire. Defaults to now.",
    )
    download.add_argument(
        "--data",
        type=Path,
        default=Path("data"),
        help="Candle directory to write into. Defaults to ./data.",
    )
    download.add_argument(
        "--source",
        default="binance",
        choices=sorted(_DOWNLOADERS),
        help="Exchange to read from. Defaults to binance.",
    )
    download.add_argument(
        "--venue",
        help=(
            "Directory name a run declares as its exchange. Defaults to the "
            "source's own name, which is what a run normally declares."
        ),
    )
    download.add_argument(
        "--concurrency",
        type=int,
        help="Archive files fetched at once. Defaults to the transfer policy.",
    )
    download.add_argument(
        "--no-verify-checksums",
        action="store_true",
        help=(
            "Accept archives the published checksum cannot be read for. "
            "Corrupted or since-corrected files then reach the run unnoticed. "
            "Only meaningful for binance, the one source with an archive."
        ),
    )
    download.set_defaults(func=run_download_command)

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


def run_download_command(args: argparse.Namespace) -> int:
    """Acquire every requested pair and timeframe, reporting what is incomplete.

    An incomplete acquisition exits non-zero without being an error: the files
    are written and usable, and the exit code is what lets a caller notice that
    a source did not answer instead of reading the gap as a quiet market.
    """

    from ohlryn.acquisition import AcquisitionError, TransferPolicy

    download = _resolve_downloader(args.source)
    venue = args.venue if args.venue is not None else args.source

    try:
        start = _parse_utc_moment(args.start, label="start")
        end = (
            datetime.now(tz=UTC)
            if args.end is None
            else _parse_utc_moment(args.end, label="end")
        )
    except ValueError as exc:
        print(f"download error: {exc}", file=sys.stderr)
        return 2

    policy = TransferPolicy()
    if args.concurrency is not None:
        try:
            policy = replace(policy, concurrency=args.concurrency)
        except AcquisitionError as exc:
            print(f"download error: {exc}", file=sys.stderr)
            return 2

    # Only the archive-backed source has anything to verify a checksum against.
    checksum_option = (
        {"verify_checksums": not args.no_verify_checksums} if args.source == "binance" else {}
    )
    if args.no_verify_checksums and args.source != "binance":
        print(
            f"download error: {args.source} publishes no archive checksums to skip",
            file=sys.stderr,
        )
        return 2

    incomplete = False
    for pair in args.pair:
        for timeframe in args.timeframe:
            try:
                result = download(
                    pair,
                    timeframe,
                    start=start,
                    end=end,
                    data_dir=args.data,
                    venue=venue,
                    policy=policy,
                    **checksum_option,
                )
            except AcquisitionError as exc:
                print(f"download error: {pair} {timeframe}: {exc}", file=sys.stderr)
                return 2
            print(f"{pair} {timeframe}: {result.candle_count} candles -> {result.path}")
            for segment in result.unavailable_segments:
                print(f"  unavailable: {segment.name}: {segment.reason}", file=sys.stderr)
            for first_missing, last_missing in result.remaining_gaps:
                print(
                    f"  gap: {first_missing.isoformat()} .. {last_missing.isoformat()}",
                    file=sys.stderr,
                )
            incomplete = incomplete or not result.complete
    return 1 if incomplete else 0


# Named here rather than imported at module scope so ``--help`` and every other
# command keep working without the optional download dependency installed.
_DOWNLOADERS: dict[str, str] = {
    "binance": "download_binance_candles",
    "bybit": "download_bybit_candles",
    "hyperliquid": "download_hyperliquid_candles",
    "okx": "download_okx_candles",
}


def _resolve_downloader(source: str):
    import ohlryn.acquisition as acquisition

    return getattr(acquisition, _DOWNLOADERS[source])


def _parse_utc_moment(value: str, *, label: str) -> datetime:
    """Read a bare UTC day or an explicit UTC timestamp.

    A bare day is the common case for a download window and reads as its start
    instant; anything with a time has to state UTC so the window a caller wrote
    down does not depend on the machine that ran it.
    """

    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        pass
    else:
        return datetime(parsed.year, parsed.month, parsed.day, tzinfo=UTC)
    if not value.endswith("Z"):
        raise ValueError(f"{label} must be YYYY-MM-DD or an ISO-8601 UTC timestamp ending in Z")
    try:
        return datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as exc:
        raise ValueError(f"{label} must be a valid ISO-8601 UTC timestamp") from exc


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
