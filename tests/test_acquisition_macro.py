from datetime import UTC, datetime
from pathlib import Path

import pandas as pd

from ohlryn.acquisition.macro import macro_resume_point, publish_macro_series
from ohlryn.backtest.engine.data import resolve_macro_series_file
from ohlryn.data import MacroSeries, MacroSeriesFrame

_T10Y2Y = MacroSeries(source="FRED", code="T10Y2Y", cadence="1d")


def _rows(dates: list[int], values: list[float], released: list[int]) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "date": [datetime(2026, 1, day, tzinfo=UTC) for day in dates],
            "value": values,
            "released_date": [datetime(2026, 1, day, tzinfo=UTC) for day in released],
            "release_attested": [True] * len(dates),
        }
    )


def _publish(tmp_path: Path, frame: pd.DataFrame) -> object:
    return publish_macro_series(series=_T10Y2Y, data_dir=tmp_path, frames=[frame])


def test_a_published_macro_series_is_readable_as_one(tmp_path: Path) -> None:
    result = _publish(tmp_path, _rows([2, 5], [-0.43, -0.51], [2, 5]))

    assert result.path == resolve_macro_series_file(_T10Y2Y, data_dir=tmp_path)
    assert result.written is True
    # The bytes on disk satisfy the reader contract, rather than merely the
    # writer's idea of it.
    stored = MacroSeriesFrame(_T10Y2Y, pd.read_feather(result.path))
    assert stored.observations["value"].tolist() == [-0.43, -0.51]


def test_republishing_the_same_observations_does_not_rewrite(tmp_path: Path) -> None:
    frame = _rows([2, 5], [-0.43, -0.51], [2, 5])
    _publish(tmp_path, frame)

    assert _publish(tmp_path, frame).written is False


def test_a_revision_replaces_the_stored_observation(tmp_path: Path) -> None:
    _publish(tmp_path, _rows([2], [-0.43], [2]))

    # The agency restated 2026-01-02 and said so on the 9th. The stored row is
    # the earlier statement; the fresher one wins, release date included.
    result = _publish(tmp_path, _rows([2], [-0.40], [9]))

    assert result.frame["value"].tolist() == [-0.40]
    assert result.frame["released_date"].tolist() == [pd.Timestamp("2026-01-09", tz="UTC")]


def test_an_incremental_refresh_resumes_at_the_latest_observation(tmp_path: Path) -> None:
    stored = _publish(tmp_path, _rows([2, 5], [-0.43, -0.51], [2, 5])).frame

    # A scheduler hands the same stable lower bound every run; resuming at it
    # would refetch the whole history each time.
    assert macro_resume_point(
        stored, datetime(2026, 1, 1, tzinfo=UTC), incremental=True
    ) == datetime(2026, 1, 5, tzinfo=UTC)
    # An explicit backfill of an older window is honoured instead.
    assert macro_resume_point(
        stored, datetime(2025, 6, 1, tzinfo=UTC), incremental=False
    ) == datetime(2025, 6, 1, tzinfo=UTC)
