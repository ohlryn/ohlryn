from datetime import UTC, datetime
from pathlib import Path

import pandas as pd

from ohlryn.acquisition.macro import macro_resume_point, read_stored_series
from ohlryn.application.config_data import ConfigDataPlan, apply_config_data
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


_DESTINATION = Path("fred") / "macro" / "T10Y2Y-1d.parquet"


def _publish(tmp_path: Path, frame: pd.DataFrame) -> tuple[pd.DataFrame, bool]:
    """Refresh the series with ``frame`` as FRED's answer; what is stored, and if it was written."""

    lines: list[str] = []
    apply_config_data(
        ConfigDataPlan(tmp_path, macro=["FRED:T10Y2Y:1d"]),
        environ={"FRED_API_KEY": "key"},
        fetch_macro=lambda series, *, key, start: frame,
        report=lines.append,
    )
    return read_stored_series(_T10Y2Y, data_dir=tmp_path), lines[-1] == "1 macro series written"


def test_a_published_macro_series_is_readable_as_one(tmp_path: Path) -> None:
    _stored, written = _publish(tmp_path, _rows([2, 5], [-0.43, -0.51], [2, 5]))

    assert written is True
    # The bytes on disk satisfy the reader contract, rather than merely the
    # writer's idea of it.
    stored = MacroSeriesFrame(_T10Y2Y, pd.read_parquet(tmp_path / _DESTINATION))
    assert stored.observations["value"].tolist() == [-0.43, -0.51]


def test_republishing_the_same_observations_does_not_rewrite(tmp_path: Path) -> None:
    frame = _rows([2, 5], [-0.43, -0.51], [2, 5])
    _publish(tmp_path, frame)

    assert _publish(tmp_path, frame)[1] is False


def test_a_revision_replaces_the_stored_observation(tmp_path: Path) -> None:
    _publish(tmp_path, _rows([2], [-0.43], [2]))

    # The agency restated 2026-01-02 and said so on the 9th. The stored row is
    # the earlier statement; the fresher one wins, release date included.
    stored, _written = _publish(tmp_path, _rows([2], [-0.40], [9]))

    assert stored["value"].tolist() == [-0.40]
    assert stored["released_date"].tolist() == [pd.Timestamp("2026-01-09", tz="UTC")]


def test_an_incremental_refresh_resumes_at_the_latest_observation(tmp_path: Path) -> None:
    stored, _written = _publish(tmp_path, _rows([2, 5], [-0.43, -0.51], [2, 5]))

    # A scheduler hands the same stable lower bound every run; resuming at it
    # would refetch the whole history each time.
    assert macro_resume_point(
        stored, datetime(2026, 1, 1, tzinfo=UTC), incremental=True
    ) == datetime(2026, 1, 5, tzinfo=UTC)
    # An explicit backfill of an older window is honoured instead.
    assert macro_resume_point(
        stored, datetime(2025, 6, 1, tzinfo=UTC), incremental=False
    ) == datetime(2025, 6, 1, tzinfo=UTC)


def test_a_series_held_only_in_the_older_layout_is_continued_into_the_source_directory(
    tmp_path: Path,
) -> None:
    older = resolve_macro_series_file(_T10Y2Y, data_dir=tmp_path)
    older.parent.mkdir(parents=True)
    _rows([2], [-0.43], [2]).to_feather(older)

    stored, written = _publish(tmp_path, _rows([5], [-0.51], [5]))

    assert written is True
    assert pd.read_parquet(tmp_path / _DESTINATION)["value"].tolist() == [-0.43, -0.51]
    assert stored["value"].tolist() == [-0.43, -0.51]
    assert older.is_file()  # left for `ohlryn data legacy` to report
