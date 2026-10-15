"""The source-layered US equity store: layers, the main-source view, adjustment, PIT."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from ohlryn.backtest.data_paths import read_table
from ohlryn.backtest.engine.data import load_macro_series, load_stock_data
from ohlryn.data import MacroSeries
from ohlryn.data.equity_store import (
    DataSources,
    EquityStoreError,
    adjustment_factors,
    latest_versions,
    layer_files,
    load_adjusted_bars,
    load_dividend_history,
    parse_data_sources,
    read_bar_view,
    source_file,
    unlabeled_file,
)

_START = datetime(2000, 1, 1, tzinfo=UTC)
_END = datetime(2100, 1, 1, tzinfo=UTC)


def _bars(days: list[str], closes: list[float], **extra: list[float]) -> pd.DataFrame:
    frame = pd.DataFrame(
        {
            "date": pd.to_datetime(days, utc=True),
            "open": closes,
            "high": [c + 1 for c in closes],
            "low": [c - 1 for c in closes],
            "close": closes,
            "volume": [100.0] * len(closes),
        }
    )
    for name, values in extra.items():
        frame[name] = values
    return frame


def _write(frame: pd.DataFrame, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    frame.to_parquet(path, index=False)
    return path


def _dividends(rows: list[tuple[str, str, float, str]]) -> pd.DataFrame:
    """(ex_date, kind, amount, observed_at) per version."""

    return pd.DataFrame(
        {
            "ex_date": pd.to_datetime([r[0] for r in rows], utc=True),
            "kind": [r[1] for r in rows],
            "amount": [r[2] for r in rows],
            "currency": ["USD"] * len(rows),
            "observed_at": pd.to_datetime([r[3] for r in rows], utc=True),
        }
    )


def _splits(rows: list[tuple[str, float, str]]) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "ex_date": pd.to_datetime([r[0] for r in rows], utc=True),
            "ratio": [r[1] for r in rows],
            "observed_at": pd.to_datetime([r[2] for r in rows], utc=True),
        }
    )


EODHD = DataSources({"bars": "eodhd", "splits": "eodhd", "dividends": "eodhd"})


# --- declaring main sources ---------------------------------------------------------------


def test_a_symbol_names_its_own_main_source_over_the_default() -> None:
    sources = parse_data_sources(
        {"bars": "eodhd", "dividends": "massive", "symbols": {"AAPL": {"bars": "kis"}}}
    )

    assert sources.main("AAPL", "bars") == "kis"
    assert sources.main("AAPL", "dividends") == "massive"
    assert sources.main("SPY", "bars") == "eodhd"
    assert sources.main("SPY", "splits") is None
    assert parse_data_sources(sources.to_payload()) == sources


@pytest.mark.parametrize(
    "declared",
    [
        {"prices": "eodhd"},
        {"bars": "EODHD"},
        {"bars": "stocks"},
        {"bars": "macro"},
        {"bars": "unlabeled"},
        {"bars": "../elsewhere"},
        {"symbols": {"AAPL": {}}},
        {"symbols": {"AAPL": {"bars": 1}}},
        {"symbols": {"BRK/B": {"bars": "eodhd"}}},
        "eodhd",
    ],
)
def test_a_main_source_that_is_not_a_plain_source_name_is_refused(declared: object) -> None:
    with pytest.raises(ValueError):
        parse_data_sources(declared)


# --- layers ----------------------------------------------------------------------------------


def test_layers_are_read_main_first_then_by_name_then_the_unlabeled_layout(
    tmp_path: Path,
) -> None:
    for source in ("massive", "eodhd", "kis"):
        _write(_bars(["2026-01-02"], [1.0]), source_file(tmp_path, source, "us", "1d", "SPY"))
    _write(_bars(["2026-01-02"], [1.0]), unlabeled_file(tmp_path, "us", "1d", "SPY"))
    (tmp_path / "binance").mkdir()  # a venue directory with no such layer

    assert [source for source, _ in layer_files(tmp_path, "us", "1d", "SPY", main="kis")] == [
        "kis",
        "eodhd",
        "massive",
        "unlabeled",
    ]


def test_the_main_source_keeps_its_rows_and_others_fill_only_the_days_it_lacks(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _write(
        _bars(["2026-01-02", "2026-01-05", "2026-01-06"], [100.0, 101.0, 102.0]),
        source_file(tmp_path, "eodhd", "us", "1d", "SPY"),
    )
    # KIS agrees on the 5th, disagrees by 1% on the 6th, and alone has the 7th.
    _write(
        _bars(["2026-01-05", "2026-01-06", "2026-01-07"], [101.0, 103.02, 104.0]),
        source_file(tmp_path, "kis", "us", "1d", "SPY"),
    )

    with caplog.at_level(logging.WARNING):
        view, receipt = read_bar_view(tmp_path, "us", "SPY", "1d", EODHD)

    assert list(view["close"]) == [100.0, 101.0, 102.0, 104.0]
    assert list(view["source"]) == ["eodhd", "eodhd", "eodhd", "kis"]
    assert [(layer.source, layer.rows) for layer in receipt.layers] == [("eodhd", 3), ("kis", 1)]
    assert len(receipt.layers[0].sha256) == 64
    (overlap,) = receipt.overlaps
    assert (overlap.source, overlap.compared, overlap.differing) == ("kis", 2, 1)
    assert overlap.first_differing == "2026-01-06"
    assert overlap.max_relative_difference == pytest.approx(0.01)
    assert "kis disagrees with the view" in caplog.text


def test_a_main_source_with_no_file_leaves_the_view_to_the_other_layers(tmp_path: Path) -> None:
    _write(_bars(["2026-01-02"], [100.0]), source_file(tmp_path, "kis", "us", "1d", "SPY"))

    view, receipt = read_bar_view(tmp_path, "us", "SPY", "1d", EODHD)

    assert list(view["source"]) == ["kis"]
    assert receipt.main == "eodhd"


def test_broker_rows_of_the_unlabeled_layout_keep_the_source_they_were_stamped_with(
    tmp_path: Path,
) -> None:
    _write(
        _bars(["2026-01-02", "2026-01-05"], [100.0, 101.0], source=[None, "kis"]),
        unlabeled_file(tmp_path, "us", "1d", "SPY"),
    )

    view, _receipt = read_bar_view(tmp_path, "us", "SPY", "1d", EODHD)

    assert list(view["source"]) == ["unlabeled", "kis"]


# --- adjustment --------------------------------------------------------------------------


def test_the_factor_is_rebuilt_from_splits_and_dividends_against_the_previous_close() -> None:
    dates = pd.Series(pd.to_datetime(["2026-01-02", "2026-01-05", "2026-01-06"], utc=True))
    closes = pd.Series([200.0, 100.0, 98.0])
    splits = _splits([("2026-01-05", 2.0, "2026-02-01")])
    # The ex-date falls on a closed day: the previous bar is the 5th.
    dividends = _dividends([("2026-01-06", "regular", 2.0, "2026-02-01")])

    factor = adjustment_factors(dates, closes, splits, dividends)

    assert factor == pytest.approx([0.5 * 0.98, 0.98, 1.0])


def test_a_pending_or_pre_history_dividend_adjusts_nothing() -> None:
    dates = pd.Series(pd.to_datetime(["2026-01-05", "2026-01-06"], utc=True))
    dividends = _dividends(
        [
            ("2026-01-01", "regular", 1.0, "2026-02-01"),
            ("2026-01-06", "pending", np.nan, "2026-02-01"),
        ]
    )

    factor = adjustment_factors(dates, pd.Series([10.0, 10.0]), _splits([]), dividends)

    assert factor == pytest.approx([1.0, 1.0])


def test_an_action_announced_for_after_the_last_bar_adjusts_nothing_yet() -> None:
    dates = pd.Series(pd.to_datetime(["2026-01-05", "2026-01-06"], utc=True))

    factor = adjustment_factors(
        dates,
        pd.Series([10.0, 10.0]),
        _splits([("2026-01-08", 2.0, "2026-01-01")]),
        _dividends([("2026-01-07", "regular", 1.0, "2026-01-01")]),
    )

    assert factor == pytest.approx([1.0, 1.0])
    # On the last bar's own date it has gone ex, and every earlier bar adjusts.
    on_last = adjustment_factors(
        dates,
        pd.Series([10.0, 10.0]),
        _splits([]),
        _dividends([("2026-01-06", "regular", 1.0, "2026-01-01")]),
    )
    assert on_last == pytest.approx([0.9, 1.0])


def test_bars_and_ex_dates_are_compared_as_dates_whatever_instant_they_were_stamped() -> None:
    dates = pd.Series(pd.to_datetime(["2026-01-05", "2026-01-06", "2026-01-07"], utc=True))
    # New York midnight, as a vendor's local-date column might be stored.
    splits = _splits([("2026-01-06T05:00:00Z", 2.0, "2026-01-01")])

    factor = adjustment_factors(dates, pd.Series([10.0, 5.0, 5.0]), splits, _dividends([]))

    assert factor == pytest.approx([0.5, 1.0, 1.0])


def test_a_dividend_not_below_the_previous_close_is_refused() -> None:
    dates = pd.Series(pd.to_datetime(["2026-01-05", "2026-01-06"], utc=True))
    with pytest.raises(EquityStoreError, match="not below the previous close"):
        adjustment_factors(
            dates,
            pd.Series([1.0, 1.0]),
            _splits([]),
            _dividends([("2026-01-06", "regular", 1.0, "2026-02-01")]),
        )


def test_an_appended_session_leaves_no_step_in_the_adjustment(tmp_path: Path) -> None:
    """The fill row is adjusted by the same ledger as the rows before it."""

    _write(
        _bars(["2026-01-02", "2026-01-05"], [100.0, 100.0], adjusted_close=[99.0, 99.0]),
        source_file(tmp_path, "eodhd", "us", "1d", "SPY"),
    )
    _write(
        _bars(["2026-01-06", "2026-01-07"], [100.0, 99.0], adjusted_close=[100.0, 99.0]),
        source_file(tmp_path, "kis", "us", "1d", "SPY"),
    )
    _write(_splits([]), source_file(tmp_path, "eodhd", "us", "splits", "SPY"))
    _write(
        _dividends([("2026-01-07", "regular", 1.0, "2026-01-01")]),
        source_file(tmp_path, "eodhd", "us", "dividends", "SPY"),
    )

    adjusted, receipt = load_adjusted_bars(
        tmp_path, "us", "SPY", "1d", EODHD, start=_START, end=_END
    )

    # Every bar before the ex-date carries the one dividend's factor, the
    # appended KIS session included; the stored adjusted values are not used.
    assert list(adjusted["close"]) == pytest.approx([99.0, 99.0, 99.0, 99.0])
    assert receipt.adjustment == "ledger"
    assert {inputs.segment for inputs in receipt.adjustment_inputs} == {"splits", "dividends"}
    payload = receipt.to_payload()
    assert payload["adjustment"] == "ledger"
    assert payload["layers"][1]["source"] == "kis"


def test_half_a_ledger_is_refused(tmp_path: Path) -> None:
    _write(_bars(["2026-01-02"], [100.0]), source_file(tmp_path, "eodhd", "us", "1d", "SPY"))
    _write(_splits([]), source_file(tmp_path, "eodhd", "us", "splits", "SPY"))

    with pytest.raises(EquityStoreError, match="main dividends source does not"):
        load_adjusted_bars(tmp_path, "us", "SPY", "1d", EODHD, start=_START, end=_END)


def test_a_dividend_with_no_amount_that_is_not_pending_is_refused(tmp_path: Path) -> None:
    _write(
        _dividends([("2026-01-06", "regular", np.nan, "2026-01-01")]),
        source_file(tmp_path, "eodhd", "us", "dividends", "SPY"),
    )

    with pytest.raises(EquityStoreError, match="no amount"):
        load_dividend_history(tmp_path, "us", "SPY", EODHD)


def test_intraday_bars_with_a_ledger_and_no_daily_bars_are_refused(tmp_path: Path) -> None:
    _write(_splits([]), source_file(tmp_path, "eodhd", "us", "splits", "SPY"))
    _write(_dividends([]), source_file(tmp_path, "eodhd", "us", "dividends", "SPY"))
    _write(_bars(["2026-01-05T15:00:00Z"], [100.0]), unlabeled_file(tmp_path, "us", "1h", "SPY"))

    with pytest.raises(EquityStoreError, match="no daily bars"):
        load_adjusted_bars(tmp_path, "us", "SPY", "1h", EODHD, start=_START, end=_END)


def test_intraday_bars_past_the_daily_bars_across_an_action_are_refused(tmp_path: Path) -> None:
    _write(_bars(["2026-01-05"], [100.0]), source_file(tmp_path, "eodhd", "us", "1d", "SPY"))
    _write(
        _splits([("2026-01-06", 2.0, "2026-01-01")]),
        source_file(tmp_path, "eodhd", "us", "splits", "SPY"),
    )
    _write(_dividends([]), source_file(tmp_path, "eodhd", "us", "dividends", "SPY"))
    _write(
        _bars(["2026-01-05T15:00:00Z", "2026-01-06T15:00:00Z"], [100.0, 50.0]),
        unlabeled_file(tmp_path, "us", "1h", "SPY"),
    )

    with pytest.raises(EquityStoreError, match="refresh the daily bars first"):
        load_adjusted_bars(tmp_path, "us", "SPY", "1h", EODHD, start=_START, end=_END)


def test_intraday_past_the_daily_bars_is_read_when_nothing_adjusting_lies_between(
    tmp_path: Path,
) -> None:
    _write(_bars(["2026-01-05"], [100.0]), source_file(tmp_path, "eodhd", "us", "1d", "SPY"))
    _write(
        _splits([("2026-01-07", 2.0, "2026-01-01")]),
        source_file(tmp_path, "eodhd", "us", "splits", "SPY"),
    )
    # A pending dividend between the two adjusts nothing.
    _write(
        _dividends([("2026-01-06", "pending", np.nan, "2026-01-01")]),
        source_file(tmp_path, "eodhd", "us", "dividends", "SPY"),
    )
    _write(
        _bars(
            ["2026-01-05T15:00:00Z", "2026-01-06T15:00:00Z", "2026-01-07T15:00:00Z"],
            [100.0, 100.0, 50.0],
        ),
        unlabeled_file(tmp_path, "us", "1h", "SPY"),
    )

    # A run that ends before the split reads the intraday bars it reaches.
    end = datetime(2026, 1, 6, 23, tzinfo=UTC)
    adjusted, _receipt = load_adjusted_bars(
        tmp_path, "us", "SPY", "1h", EODHD, start=_START, end=end
    )
    assert adjusted["close"].tolist() == [100.0, 100.0]
    with pytest.raises(EquityStoreError, match="refresh the daily bars first"):
        load_adjusted_bars(tmp_path, "us", "SPY", "1h", EODHD, start=_START, end=_END)


def test_a_daily_layer_with_two_bars_on_one_date_is_refused(tmp_path: Path) -> None:
    _write(
        _bars(["2026-01-05T00:00:00Z", "2026-01-05T05:00:00Z"], [100.0, 100.0]),
        source_file(tmp_path, "eodhd", "us", "1d", "SPY"),
    )

    with pytest.raises(EquityStoreError, match="two bars for one date"):
        read_bar_view(tmp_path, "us", "SPY", "1d", EODHD)


def test_without_a_ledger_the_stored_adjustment_is_used_unless_rows_lack_one(
    tmp_path: Path,
) -> None:
    _write(
        _bars(["2026-01-02"], [100.0], adjusted_close=[50.0]),
        source_file(tmp_path, "eodhd", "us", "1d", "SPY"),
    )
    adjusted, receipt = load_adjusted_bars(
        tmp_path, "us", "SPY", "1d", EODHD, start=_START, end=_END
    )
    assert list(adjusted["close"]) == [50.0]
    assert receipt.adjustment == "stored"

    _write(_bars(["2026-01-05"], [100.0]), source_file(tmp_path, "kis", "us", "1d", "SPY"))
    with pytest.raises(EquityStoreError, match="mix adjusted and raw"):
        load_adjusted_bars(tmp_path, "us", "SPY", "1d", EODHD, start=_START, end=_END)


def test_intraday_bars_take_the_daily_ledger_factor_of_their_date(tmp_path: Path) -> None:
    _write(
        _bars(["2026-01-05", "2026-01-06"], [100.0, 100.0]),
        source_file(tmp_path, "eodhd", "us", "1d", "SPY"),
    )
    _write(
        _splits([("2026-01-06", 2.0, "2026-01-01")]),
        source_file(tmp_path, "eodhd", "us", "splits", "SPY"),
    )
    _write(_dividends([]), source_file(tmp_path, "eodhd", "us", "dividends", "SPY"))
    _write(
        _bars(["2026-01-05T15:00:00Z", "2026-01-06T15:00:00Z"], [100.0, 50.0]),
        unlabeled_file(tmp_path, "us", "1h", "SPY"),
    )

    adjusted, receipt = load_adjusted_bars(
        tmp_path, "us", "SPY", "1h", EODHD, start=_START, end=_END
    )

    assert list(adjusted["close"]) == [50.0, 50.0]
    assert receipt.adjustment == "ledger"
    assert receipt.adjustment_inputs[0].segment == "1d"


def test_an_unlabeled_file_reads_as_the_legacy_loader_reads_it(tmp_path: Path) -> None:
    """A run that names sources over the old layout sees the bars a run without them does."""

    _write(
        _bars(
            ["2026-01-02", "2026-01-05", "2026-01-06"],
            [100.0, 101.0, 102.0],
            adjusted_close=[95.0, 97.0, 102.0],
        ),
        unlabeled_file(tmp_path, "us", "1d", "SPY"),
    )

    legacy = load_stock_data("SPY", "1d", _START, _END, data_dir=tmp_path, exchange="us")
    layered, receipt = load_adjusted_bars(
        tmp_path, "us", "SPY", "1d", EODHD, start=_START, end=_END
    )

    # The engine brings every frame to one date resolution before it reads it.
    legacy["date"] = legacy["date"].astype("datetime64[ns, UTC]")
    pd.testing.assert_frame_equal(legacy, layered)
    assert receipt.adjustment == "stored"


# --- point in time ----------------------------------------------------------------------


def test_a_correction_is_a_new_version_and_a_read_as_of_before_it_sees_the_old_one() -> None:
    versions = _dividends(
        [
            ("2026-03-20", "regular", 1.70, "2026-03-01"),
            ("2026-03-20", "regular", 1.797, "2026-04-02"),
        ]
    )

    assert latest_versions(versions)["amount"].tolist() == [1.797]
    early = latest_versions(versions, as_of=datetime(2026, 3, 25, tzinfo=UTC))
    assert early["amount"].tolist() == [1.70]
    assert latest_versions(versions, as_of=datetime(2026, 2, 1, tzinfo=UTC)).empty


def test_history_fetched_after_the_fact_is_visible_from_its_ex_date_only_on_request() -> None:
    versions = _dividends([("2020-03-20", "regular", 1.4, "2026-10-15")])
    as_of = datetime(2020, 3, 31, tzinfo=UTC)

    assert latest_versions(versions, as_of=as_of).empty
    floored = latest_versions(versions, as_of=as_of, include_unattested=True)
    assert floored["amount"].tolist() == [1.4]
    before = datetime(2020, 3, 19, tzinfo=UTC)
    assert latest_versions(versions, as_of=before, include_unattested=True).empty


def test_a_later_correction_of_backfilled_history_is_known_only_once_observed() -> None:
    versions = _dividends(
        [
            ("2023-12-15", "regular", 1.0, "2024-03-01"),
            ("2023-12-15", "regular", 1.5, "2025-06-01"),
        ]
    )
    as_of = datetime(2024, 1, 5, tzinfo=UTC)

    floored = latest_versions(versions, as_of=as_of, include_unattested=True)
    assert floored["amount"].tolist() == [1.0]


def test_an_event_observed_by_its_ex_day_is_never_floored() -> None:
    """Observed live: its observation time is the evidence, with or without the opt-in."""

    versions = _dividends([("2026-09-18", "regular", 1.88, "2026-09-18T14:00:00Z")])
    morning = datetime(2026, 9, 18, 9, tzinfo=UTC)

    assert latest_versions(versions, as_of=morning, include_unattested=True).empty


def test_a_history_known_by_a_moment_holds_nothing_from_after_it() -> None:
    from ohlryn.data.equity_store import DividendHistory

    history = DividendHistory(
        "SPY",
        _dividends(
            [
                ("2026-03-20", "regular", 1.797, "2026-03-01"),
                ("2026-06-18", "regular", 1.903, "2026-06-01"),
            ]
        ),
    )

    known = history.known_by(datetime(2026, 4, 1, tzinfo=UTC))
    assert known.current()["amount"].tolist() == [1.797]
    assert known.versions["known_at"].tolist() == [pd.Timestamp("2026-03-01", tz="UTC")]
    unbounded = history.known_by(None)
    assert len(unbounded.versions) == 2
    with pytest.raises(ValueError, match="visible_through"):
        unbounded.current()
    assert unbounded.visible_through(datetime(2026, 4, 1, tzinfo=UTC))["amount"].tolist() == [1.797]


def test_a_stated_amount_supersedes_the_pending_announcement_of_its_ex_date() -> None:
    versions = _dividends(
        [
            ("2026-09-18", "pending", np.nan, "2026-09-10"),
            ("2026-09-18", "regular", 1.888834, "2026-10-30"),
        ]
    )

    between = latest_versions(versions, as_of=datetime(2026, 10, 1, tzinfo=UTC))
    assert between["kind"].tolist() == ["pending"]
    assert latest_versions(versions)["kind"].tolist() == ["regular"]


def test_dividends_merge_by_ex_date_with_the_main_source_first(tmp_path: Path) -> None:
    _write(
        _dividends([("2026-06-18", "regular", 1.903516, "2026-06-01")]),
        source_file(tmp_path, "massive", "us", "dividends", "SPY"),
    )
    _write(
        _dividends(
            [
                ("2026-06-18", "regular", 1.90352, "2026-06-01"),
                ("2026-09-18", "regular", 1.88883, "2026-09-01"),
            ]
        ),
        source_file(tmp_path, "eodhd", "us", "dividends", "SPY"),
    )

    history, receipt = load_dividend_history(
        tmp_path, "us", "SPY", DataSources({"dividends": "massive"})
    )

    current = history.current()
    assert current["amount"].tolist() == [1.903516, 1.88883]
    assert current["source"].tolist() == ["massive", "eodhd"]
    (overlap,) = receipt.overlaps
    assert (overlap.source, overlap.compared, overlap.differing) == ("eodhd", 1, 0)
    assert history.visible_through(datetime(2026, 7, 1, tzinfo=UTC))["amount"].tolist() == [
        1.903516
    ]


# --- formats ---------------------------------------------------------------------------------


def test_a_parquet_copy_is_read_before_the_feather_and_a_disagreement_is_reported(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    feather = tmp_path / "X-1h.feather"
    frame = _bars(["2026-01-02"], [1.0])
    frame.to_feather(feather)
    assert read_table(feather)["close"].tolist() == [1.0]

    _bars(["2026-01-02"], [2.0]).to_parquet(feather.with_suffix(".parquet"), index=False)
    with caplog.at_level(logging.WARNING):
        assert read_table(feather)["close"].tolist() == [2.0]
    assert "hold different data" in caplog.text


def test_a_macro_series_is_read_from_its_source_directory_before_the_older_layout(
    tmp_path: Path,
) -> None:
    series = MacroSeries(source="FRED", code="UNRATE", cadence="1mo")

    def rows(value: float) -> pd.DataFrame:
        day = pd.to_datetime(["2026-01-01"], utc=True)
        return pd.DataFrame(
            {"date": day, "value": [value], "released_date": day, "release_attested": [True]}
        )

    (tmp_path / "macro").mkdir()
    rows(4.0).to_feather(tmp_path / "macro" / "FRED_UNRATE-1mo.feather")
    window = (_START, _END)
    assert load_macro_series(series, *window, data_dir=tmp_path).observations["value"].tolist() == [
        4.0
    ]

    _write(rows(4.1), tmp_path / "fred" / "macro" / "UNRATE-1mo.parquet")
    assert load_macro_series(series, *window, data_dir=tmp_path).observations["value"].tolist() == [
        4.1
    ]


def test_an_event_whose_latest_version_withdraws_it_is_gone() -> None:
    versions = _dividends(
        [
            ("2026-03-20", "regular", 1.797, "2026-03-01"),
            ("2026-03-20", "regular", 1.797, "2026-04-01"),
        ]
    )
    versions["withdrawn"] = [False, True]

    assert latest_versions(versions).empty
    before = latest_versions(versions, as_of=datetime(2026, 3, 15, tzinfo=UTC))
    assert before["amount"].tolist() == [1.797]
    factor = adjustment_factors(
        pd.Series(pd.to_datetime(["2026-03-19", "2026-03-20"], utc=True)),
        pd.Series([100.0, 100.0]),
        _splits([]),
        versions,
    )
    assert factor == pytest.approx([1.0, 1.0])


def test_a_pending_announcement_is_not_a_disagreement_with_a_stated_amount(
    tmp_path: Path,
) -> None:
    _write(
        _dividends([("2026-01-09", "regular", 1.0, "2026-01-01")]),
        source_file(tmp_path, "eodhd", "us", "dividends", "SPY"),
    )
    _write(
        _dividends([("2026-01-09", "pending", np.nan, "2026-01-01")]),
        unlabeled_file(tmp_path, "us", "dividends", "SPY"),
    )

    _history, receipt = load_dividend_history(tmp_path, "us", "SPY", EODHD)

    assert all(overlap.differing == 0 for overlap in receipt.overlaps)


def test_bars_may_name_a_main_source_per_timeframe() -> None:
    sources = parse_data_sources(
        {
            "bars": {"1d": "eodhd", "1m": "massive"},
            "dividends": "eodhd",
            "symbols": {"QQQ": {"bars": "kis"}, "SPY": {"bars": {"1m": "databento"}}},
        }
    )

    assert sources.main("AAPL", "bars", "1d") == "eodhd"
    assert sources.main("AAPL", "bars", "1m") == "massive"
    assert sources.main("AAPL", "bars", "1h") is None
    assert sources.main("AAPL", "bars") == "eodhd"  # daily unless a timeframe is named
    assert sources.main("QQQ", "bars", "1m") == "kis"
    # A symbol's own timeframe wins; the default answers the timeframes it leaves out.
    assert sources.main("SPY", "bars", "1m") == "databento"
    assert sources.main("SPY", "bars", "1d") == "eodhd"
    assert parse_data_sources(sources.to_payload()) == sources
    with pytest.raises(ValueError, match="spell timeframes"):
        parse_data_sources({"bars": {"daily": "eodhd"}})
    with pytest.raises(ValueError, match="dividends"):
        parse_data_sources({"dividends": {"1d": "eodhd"}})


def test_minute_bars_from_one_source_are_adjusted_by_another_sources_daily_ledger(
    tmp_path: Path,
) -> None:
    sources = parse_data_sources(
        {"bars": {"1d": "eodhd", "1m": "massive"}, "splits": "eodhd", "dividends": "eodhd"}
    )
    _write(
        _bars(["2026-01-05", "2026-01-06"], [100.0, 50.0]),
        source_file(tmp_path, "eodhd", "us", "1d", "SPY"),
    )
    _write(
        _splits([("2026-01-06", 2.0, "2026-01-01")]),
        source_file(tmp_path, "eodhd", "us", "splits", "SPY"),
    )
    _write(_dividends([]), source_file(tmp_path, "eodhd", "us", "dividends", "SPY"))
    _write(
        _bars(["2026-01-05T15:00:00Z", "2026-01-06T15:00:00Z"], [100.0, 50.0]),
        source_file(tmp_path, "massive", "us", "1m", "SPY"),
    )
    # A minute layer of the daily source's is not the minute main and only fills.
    _write(
        _bars(["2026-01-05T15:00:00Z"], [99.0]), source_file(tmp_path, "eodhd", "us", "1m", "SPY")
    )

    adjusted, receipt = load_adjusted_bars(
        tmp_path, "us", "SPY", "1m", sources, start=_START, end=_END
    )

    assert adjusted["close"].tolist() == [50.0, 50.0]
    assert receipt.main == "massive"
    assert receipt.adjustment_inputs[0].main == "eodhd"


def test_two_minute_layers_sharing_a_day_merge_and_compare_bar_by_bar(tmp_path: Path) -> None:
    _write(
        _bars(
            ["2026-01-05T14:30Z", "2026-01-05T14:31Z", "2026-01-05T14:32Z"], [100.0, 101.0, 102.0]
        ),
        source_file(tmp_path, "massive", "us", "1m", "SPY"),
    )
    _write(
        _bars(
            ["2026-01-05T14:30Z", "2026-01-05T14:31Z", "2026-01-06T14:30Z"], [100.0, 150.0, 103.0]
        ),
        unlabeled_file(tmp_path, "us", "1m", "SPY"),
    )

    view, receipt = read_bar_view(tmp_path, "us", "SPY", "1m", DataSources({"bars": "massive"}))

    # The main source's day, whole; the other layer only adds the day it lacks.
    assert view["close"].tolist() == [100.0, 101.0, 102.0, 103.0]
    (overlap,) = receipt.overlaps
    assert (overlap.compared, overlap.differing) == (2, 1)


def test_a_winter_post_market_minute_takes_its_new_york_sessions_factor(tmp_path: Path) -> None:
    _write(
        _bars(["2026-01-05", "2026-01-06"], [100.0, 50.0]),
        source_file(tmp_path, "eodhd", "us", "1d", "SPY"),
    )
    _write(
        _splits([("2026-01-06", 2.0, "2026-01-01")]),
        source_file(tmp_path, "eodhd", "us", "splits", "SPY"),
    )
    _write(_dividends([]), source_file(tmp_path, "eodhd", "us", "dividends", "SPY"))
    # 19:30 New York on the 5th is 00:30 UTC on the 6th: still the 5th's session.
    _write(
        _bars(["2026-01-06T00:30Z", "2026-01-06T15:00Z"], [100.0, 50.0]),
        unlabeled_file(tmp_path, "us", "1m", "SPY"),
    )

    adjusted, _receipt = load_adjusted_bars(
        tmp_path, "us", "SPY", "1m", EODHD, start=_START, end=_END
    )

    assert adjusted["close"].tolist() == [50.0, 50.0]
