"""What of a data root's older layouts the source layers have taken over.

Before sources had directories of their own, US equity history lived in
``stocks/{market}/...`` and macro series in ``macro/``, beside files other
tools wrote there. They are still read -- a run that names no ``data.sources``
reads ``stocks/`` alone, a run that names them reads it as its unlabeled layer,
and a macro series with no file in its source directory is read from
``macro/`` -- so nothing is moved or deleted for them to keep working. This
says, per file, where it still matters:

- ``covered`` -- a source layer holds every date it holds, so a run that names
  ``data.sources`` takes nothing from it. A run that names none still reads it
  as its only input.
- ``shadowed`` -- an older-layout macro file whose series now has a file in its
  source directory, which every current reader opens instead.
- ``in-use`` -- it still answers some date no source layer does.
- ``unread`` -- no Ohlryn reader opens it (other tools' companion files, or a
  macro file in a naming no reader resolves). Something else may open it by
  path.

The report changes nothing. Whether a file can go depends on every reader of
the root -- other configs, bots built from an older engine, other tools --
which no listing of the root can see, so removing one is left to whoever can.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Final

import pandas as pd

from ohlryn.data.equity_store import LEGACY_ROOT, UNLABELED, layer_files

COVERED: Final = "covered"
SHADOWED: Final = "shadowed"
IN_USE: Final = "in-use"
UNREAD: Final = "unread"
STATUSES: Final = (COVERED, SHADOWED, IN_USE, UNREAD)
#: The older macro layout's file name: ``{SOURCE}_{CODE}-{cadence}``.
_OLDER_MACRO: Final = re.compile(
    r"(?P<source>[A-Za-z][A-Za-z0-9-]*)_(?P<code>.+)-(?P<cadence>[^-]+)"
)


@dataclass(frozen=True)
class LegacyFile:
    path: Path
    status: str
    reason: str


def _days(path: Path, column: str) -> set[pd.Timestamp]:
    if path.suffix == ".parquet":
        frame = pd.read_parquet(path, columns=[column])
    else:
        frame = pd.read_feather(path, columns=[column])
    return set(pd.to_datetime(frame[column], utc=True).dt.normalize())


def _stock_file(data_dir: Path, market: str, segment: str, path: Path) -> LegacyFile:
    symbol = path.stem
    column = "ex_date" if segment in {"splits", "dividends"} else "date"
    layers = [
        (source, layer)
        for source, layer in layer_files(data_dir, market, segment, symbol, main=None)
        if source != UNLABELED
    ]
    if not layers:
        return LegacyFile(path, IN_USE, "no source layer holds this symbol")
    held = _days(path, column)
    covered: set[pd.Timestamp] = set()
    for _source, layer in layers:
        covered |= _days(layer, column)
    missing = held - covered
    if missing:
        first = min(missing).date()
        return LegacyFile(
            path, IN_USE, f"{len(missing)} dates no source layer holds (first {first})"
        )
    holders = ", ".join(source for source, _layer in layers)
    return LegacyFile(
        path,
        COVERED,
        f"every date is held by {holders}; a run naming no data.sources still reads it",
    )


def _macro_file(data_dir: Path, path: Path) -> LegacyFile:
    match = _OLDER_MACRO.fullmatch(path.stem)
    if match is None:
        return LegacyFile(path, UNREAD, "no Ohlryn reader resolves this name")
    own = (
        data_dir
        / match["source"].casefold()
        / "macro"
        / f"{match['code']}-{match['cadence']}.parquet"
    )
    if own.is_file():
        return LegacyFile(path, SHADOWED, f"readers open {own.relative_to(data_dir)} instead")
    if path.suffix == ".feather" and path.with_suffix(".parquet").is_file():
        return LegacyFile(
            path, SHADOWED, f"readers open {path.with_suffix('.parquet').name} instead"
        )
    return LegacyFile(path, IN_USE, f"no {own.relative_to(data_dir)} yet")


def _classified(classify: Callable[[], LegacyFile], path: Path) -> LegacyFile:
    try:
        return classify()
    except (OSError, ValueError, KeyError) as exc:
        # The failing file may be a source layer the check compared against.
        return LegacyFile(
            path, IN_USE, f"could not be compared ({type(exc).__name__}: {exc}); kept as in use"
        )


def audit_legacy(data_dir: Path) -> list[LegacyFile]:
    """Classify every file of the older layouts under ``data_dir``."""

    root = Path(data_dir)
    found: list[LegacyFile] = []
    stocks = root / LEGACY_ROOT
    markets = sorted(p for p in stocks.iterdir() if p.is_dir()) if stocks.is_dir() else []
    for market in markets:
        for entry in sorted(market.iterdir()):
            if entry.is_file():
                found.append(LegacyFile(entry, UNREAD, "a companion file no Ohlryn reader opens"))
                continue
            if not entry.is_dir():
                continue
            for path in sorted(entry.glob("*.parquet")):
                found.append(
                    _classified(partial(_stock_file, root, market.name, entry.name, path), path)
                )
    macro = root / "macro"
    entries = sorted(macro.iterdir()) if macro.is_dir() else []
    for path in entries:
        if path.is_file() and path.suffix in {".feather", ".parquet"}:
            found.append(_classified(partial(_macro_file, root, path), path))
    return found


def run_data_legacy(data_dir: Path) -> int:
    """Print the classification. Nothing is changed."""

    findings = audit_legacy(data_dir)
    for item in findings:
        print(f"{item.status:<9} {item.path.relative_to(data_dir)}  -- {item.reason}")
    counts = ", ".join(
        f"{sum(item.status == status for item in findings)} {status}" for status in STATUSES
    )
    print(f"{counts} under {data_dir}; nothing was changed")
    return 0


__all__ = [
    "COVERED",
    "IN_USE",
    "SHADOWED",
    "STATUSES",
    "UNREAD",
    "LegacyFile",
    "audit_legacy",
    "run_data_legacy",
]
