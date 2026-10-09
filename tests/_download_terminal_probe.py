"""Local PTY fixture; never reaches a venue or canonical data directory."""

import logging
import sys
from pathlib import Path

from rich.console import Console
from rich.logging import RichHandler
from test_cli_download import _result

import ohlryn.acquisition as acquisition
from ohlryn.acquisition import AcquisitionError
from ohlryn.acquisition.control import observe, pause
from ohlryn.cli import main

root = Path(sys.argv[1])
logging.getLogger().handlers = [RichHandler(console=Console(file=sys.stderr))]


def download(pair, timeframe, **options):
    name = pair.split("한국어", 1)[0]
    print(f"fixture warning {name}", file=sys.stderr)
    logging.getLogger("ohlryn.acquisition.fixture").warning("logger warning %s", name)
    observe("network")
    while not (root / f"release-{name}").exists():
        pause(0.02)
    if name == "BAD":
        raise AcquisitionError("fixture refusal")
    return _result(
        path=root / ("긴경로" * 30) / f"{name}.feather",
        written=name != "FIRST",
    )


acquisition.download_binance_candles = download
print("original-screen-marker", flush=True)
raise SystemExit(
    main(
        [
            "download",
            "--jobs",
            "3",
            "--pair",
            *[f"{name}한국어{'LONG' * 20}/USDT" for name in ("FIRST", "SECOND", "BAD")],
            "--timeframe",
            "1h",
            "--start",
            "2025-03-01",
            "--end",
            "2025-03-04",
            "--data",
            str(root / "data"),
            "--no-instrument-metadata",
        ]
    )
)
