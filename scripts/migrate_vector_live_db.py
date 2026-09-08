"""Create an Ohlryn live trade store from a Vector live SQLite database."""

from __future__ import annotations

import argparse
import asyncio
import json
from dataclasses import asdict
from pathlib import Path

from ohlryn.application.live.vector_migration import migrate_vector_live_database


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Copy a Vector live DB into a new Ohlryn DB; the source is never modified."
    )
    parser.add_argument("source", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--backup",
        type=Path,
        help="Required for migration; exact untouched source copy written before conversion.",
    )
    parser.add_argument("--dry-run", action="store_true")
    return parser


def main() -> None:
    parser = _parser()
    arguments = parser.parse_args()
    if not arguments.dry_run and arguments.backup is None:
        parser.error("--backup is required unless --dry-run is used")
    report = asyncio.run(
        migrate_vector_live_database(
            arguments.source,
            arguments.output,
            dry_run=arguments.dry_run,
            backup=arguments.backup,
        )
    )
    print(json.dumps(asdict(report), sort_keys=True))


if __name__ == "__main__":
    main()
