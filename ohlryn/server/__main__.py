"""Run the private-by-default observation server."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from pathlib import Path

import uvicorn

from ohlryn.server.app import create_app


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Serve registered live runtime observations")
    parser.add_argument(
        "--runtime",
        action="append",
        required=True,
        metavar="ID=PATH",
        help="register one runtime directory under a public id; repeat for more",
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--poll-interval", type=float, default=1.0)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    arguments = parser.parse_args(argv)
    runtimes: dict[str, Path] = {}
    for registration in arguments.runtime:
        runtime_id, separator, raw_path = registration.partition("=")
        if not separator or not runtime_id or not raw_path:
            parser.error("--runtime must be ID=PATH")
        if runtime_id in runtimes:
            parser.error(f"runtime id {runtime_id!r} was registered twice")
        runtimes[runtime_id] = Path(raw_path)
    app = create_app(runtimes, poll_interval_seconds=arguments.poll_interval)
    uvicorn.run(app, host=arguments.host, port=arguments.port)
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised as a module entry point
    raise SystemExit(main())
