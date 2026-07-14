"""Command line entrypoint for Ohlryn."""

from __future__ import annotations

import argparse
import sys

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

    return parser


def run_doctor(_args: argparse.Namespace) -> int:
    print(f"Ohlryn {__version__}")
    print(f"Python {sys.version.split()[0]}")
    print("status: ok")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if not hasattr(args, "func"):
        parser.print_help()
        return 0

    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
