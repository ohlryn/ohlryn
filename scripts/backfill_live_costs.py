"""Paced offline live-cost backfill; dry-run unless ``--apply`` is explicit."""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime
from pathlib import Path

from ohlryn.application.live.composition import compose_live_run
from ohlryn.application.live.config import load_live_run_config
from ohlryn.application.live.cost_backfill import backup_sqlite, run_cost_backfill
from ohlryn.application.live.persistence import RuntimeDirectory
from ohlryn.application.live.trade_store import SqliteTradeStore


def _moment(value: str) -> datetime:
    moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise argparse.ArgumentTypeError("timestamps must include a UTC offset")
    return moment


async def _run(args: argparse.Namespace) -> int:
    config = load_live_run_config(args.config, runtime_directory=args.runtime_dir)
    composition = compose_live_run(config)
    runtime = RuntimeDirectory(config.runtime.directory)
    with runtime.acquired():
        database = runtime.directory / "trades.db"
        backup = backup_sqlite(database) if args.apply else None
        store = SqliteTradeStore(database, read_only=not args.apply)
        try:
            await composition.venue.initialize()
            try:
                summary = await run_cost_backfill(
                    composition.venue,
                    store,
                    database=database,
                    start=args.start,
                    end=args.end,
                    symbols=args.symbol,
                    apply=args.apply,
                    request_delay=args.sleep_ms / 1000,
                    backup=backup,
                )
            finally:
                await composition.venue.close()
        finally:
            store.close()
    print(
        f"{'applied' if summary.applied else 'dry-run'}: {summary.requests} requests, "
        f"{summary.commission_events} commission, {summary.funding_events} funding, "
        f"{summary.unmatched} unmatched, {summary.orphan} orphan"
    )
    if summary.backup is not None:
        print(f"backup: {summary.backup}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--runtime-dir", type=Path)
    parser.add_argument("--start", type=_moment, required=True)
    parser.add_argument("--end", type=_moment, required=True)
    parser.add_argument("--symbol", action="append", default=[])
    parser.add_argument("--sleep-ms", type=int, default=1500)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    if args.sleep_ms < 0:
        parser.error("--sleep-ms must be non-negative")
    return asyncio.run(_run(args))


if __name__ == "__main__":
    raise SystemExit(main())
