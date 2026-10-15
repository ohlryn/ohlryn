"""``ohlryn data legacy``: what of the older layouts the source layers have superseded."""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from ohlryn.application.data_legacy import (
    COVERED,
    IN_USE,
    SHADOWED,
    UNREAD,
    audit_legacy,
    run_data_legacy,
)
from ohlryn.data.equity_store import source_file, unlabeled_file


def _bars(days: list[str]) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "date": pd.to_datetime(days, utc=True),
            **{name: [1.0] * len(days) for name in ("open", "high", "low", "close", "volume")},
        }
    )


def _write(frame: pd.DataFrame, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.suffix == ".feather":
        frame.to_feather(path)
    else:
        frame.to_parquet(path, index=False)
    return path


def _macro(days: list[str]) -> pd.DataFrame:
    stamps = pd.to_datetime(days, utc=True)
    return pd.DataFrame(
        {
            "date": stamps,
            "value": [1.0] * len(days),
            "released_date": stamps,
            "release_attested": [True] * len(days),
        }
    )


@pytest.fixture
def root(tmp_path: Path) -> Path:
    # Held whole by EODHD's layer.
    _write(_bars(["2026-01-05", "2026-01-06"]), unlabeled_file(tmp_path, "us", "1d", "SPY"))
    _write(
        _bars(["2026-01-05", "2026-01-06", "2026-01-07"]),
        source_file(tmp_path, "eodhd", "us", "1d", "SPY"),
    )
    # Still answers a session no source layer holds.
    _write(_bars(["2026-01-05", "2026-01-08"]), unlabeled_file(tmp_path, "us", "1d", "QQQ"))
    _write(_bars(["2026-01-05"]), source_file(tmp_path, "eodhd", "us", "1d", "QQQ"))
    # Another tool's companion file.
    _write(pd.DataFrame({"x": [1]}), tmp_path / "stocks" / "us" / "quality_flags.parquet")
    # The older macro layout, superseded; and a name no reader resolves.
    _write(_macro(["2026-01-01"]), tmp_path / "macro" / "FRED_UNRATE-1mo.feather")
    _write(_macro(["2026-01-01", "2026-02-01"]), tmp_path / "fred" / "macro" / "UNRATE-1mo.parquet")
    _write(_macro(["2026-01-01"]), tmp_path / "macro" / "sp500_div_yield.parquet")
    return tmp_path


def test_every_older_file_is_classified_by_what_still_reads_it(root: Path) -> None:
    _write(_macro(["2026-01-01"]), root / "macro" / "FRED_T10Y2Y-1d.parquet")
    statuses = {item.path.relative_to(root).as_posix(): item.status for item in audit_legacy(root)}

    assert statuses == {
        "stocks/us/1d/SPY.parquet": COVERED,
        "stocks/us/1d/QQQ.parquet": IN_USE,
        "stocks/us/quality_flags.parquet": UNREAD,
        "macro/FRED_UNRATE-1mo.feather": SHADOWED,
        # The older naming in parquet is read as well, with no newer file.
        "macro/FRED_T10Y2Y-1d.parquet": IN_USE,
        "macro/sp500_div_yield.parquet": UNREAD,
    }


def test_the_report_changes_nothing_a_run_without_sources_still_reads(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A covered file is still the only input of a run that names no data.sources."""

    from datetime import UTC, datetime

    from ohlryn.backtest.engine.data import load_stock_data

    # The research file a run without sources reads carries its own adjustment.
    legacy = _bars(["2026-01-05", "2026-01-06"]).assign(adjusted_close=[0.5, 1.0])
    _write(legacy, unlabeled_file(root, "us", "1d", "SPY"))
    files = sorted(p for p in root.rglob("*") if p.is_file())
    start, end = datetime(2000, 1, 1, tzinfo=UTC), datetime(2100, 1, 1, tzinfo=UTC)
    before = load_stock_data("SPY", "1d", start, end, data_dir=root, exchange="us")

    assert run_data_legacy(root) == 0

    assert sorted(p for p in root.rglob("*") if p.is_file()) == files
    after = load_stock_data("SPY", "1d", start, end, data_dir=root, exchange="us")
    pd.testing.assert_frame_equal(before, after)
    output = capsys.readouterr().out
    assert "1 covered, 1 shadowed, 1 in-use, 2 unread" in output
    assert "a run naming no data.sources still reads it" in output


def test_an_unreadable_file_is_reported_and_the_audit_goes_on(root: Path) -> None:
    (root / "stocks" / "us" / "1d" / "BAD.parquet").write_bytes(b"not parquet")
    _write(_bars(["2026-01-05"]), source_file(root, "eodhd", "us", "1d", "BAD"))

    statuses = {item.path.name: item.status for item in audit_legacy(root)}

    assert statuses["BAD.parquet"] == IN_USE
    assert statuses["SPY.parquet"] == COVERED


def test_the_command_reads_the_data_root_it_is_given(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from ohlryn.cli import main

    assert main(["data", "legacy", "--data", str(root)]) == 0
    assert "covered   stocks/us/1d/SPY.parquet" in capsys.readouterr().out
