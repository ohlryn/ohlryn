from datetime import UTC, datetime
from pathlib import Path

import pandas as pd
import pytest

from ohlryn._validation import SpecValidationError
from ohlryn.backtest.engine.data import (
    MissingSeriesError,
    load_macro_series,
    resolve_macro_series_file,
    resolve_series_file,
)
from ohlryn.data import MacroSeries, MacroSeriesFrame

_T10Y2Y = MacroSeries(source="FRED", code="T10Y2Y", cadence="1d")


def _frame() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "date": [datetime(2026, 1, 2, tzinfo=UTC), datetime(2026, 1, 5, tzinfo=UTC)],
            "value": [-0.43, -0.51],
            "released_date": [
                datetime(2026, 1, 2, tzinfo=UTC),
                datetime(2026, 1, 5, tzinfo=UTC),
            ],
            "release_attested": [True, True],
        }
    )


def test_a_macro_series_lives_outside_any_venue(tmp_path: Path) -> None:
    # No exchange segment and no "futures" directory: nothing about a published
    # spread belongs to a venue, and a run does not declare one to read it.
    path = resolve_macro_series_file(_T10Y2Y, data_dir=tmp_path)

    assert path == tmp_path / "macro" / "FRED_T10Y2Y-1d.feather"


def test_the_market_series_layout_is_untouched(tmp_path: Path) -> None:
    assert (
        resolve_series_file("BTC/USDT:USDT", "1h", "oi", data_dir=tmp_path, exchange="binance")
        == tmp_path / "binance" / "futures" / "BTC_USDT_USDT-1h-oi.feather"
    )


def test_reading_a_macro_series_bounds_it_to_the_run_window(tmp_path: Path) -> None:
    path = resolve_macro_series_file(_T10Y2Y, data_dir=tmp_path)
    path.parent.mkdir(parents=True)
    _frame().to_feather(path)

    frame = load_macro_series(
        _T10Y2Y,
        datetime(2026, 1, 3, tzinfo=UTC),
        datetime(2026, 1, 9, tzinfo=UTC),
        data_dir=tmp_path,
    )

    # The loader answers with the frame, not its rows: reading them means
    # naming the moment they are read at.
    assert isinstance(frame, MacroSeriesFrame)
    assert frame.visible_through(datetime(2026, 1, 7, tzinfo=UTC))["value"].tolist() == [-0.51]
    # And the release gate still applies to what it holds.
    assert frame.visible_through(datetime(2026, 1, 5, tzinfo=UTC))["value"].tolist() == []


def test_a_macro_series_this_run_has_no_file_for_is_an_error(tmp_path: Path) -> None:
    # Same rule the market series reader applies: an empty frame is a
    # legitimate answer, so a missing source must not be spelled the same way.
    with pytest.raises(MissingSeriesError, match="FRED:T10Y2Y"):
        load_macro_series(
            _T10Y2Y,
            datetime(2026, 1, 3, tzinfo=UTC),
            datetime(2026, 1, 9, tzinfo=UTC),
            data_dir=tmp_path,
        )


def test_a_run_window_without_a_timezone_is_a_domain_refusal(tmp_path: Path) -> None:
    # Not a pandas comparison error leaking from inside the loader: the window
    # is part of what a caller states, so a naive one is refused the way every
    # other moment in this contract is.
    path = resolve_macro_series_file(_T10Y2Y, data_dir=tmp_path)
    path.parent.mkdir(parents=True)
    _frame().to_feather(path)

    with pytest.raises(SpecValidationError, match="macro series window start"):
        load_macro_series(
            _T10Y2Y, datetime(2026, 1, 3), datetime(2026, 1, 9, tzinfo=UTC), data_dir=tmp_path
        )
