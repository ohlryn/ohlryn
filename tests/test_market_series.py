from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest
from _market_series import open_interest_series

from ohlryn._validation import SpecValidationError
from ohlryn.data import (
    InMemoryMarketSeriesReader,
    MarketSeriesFrame,
    empty_market_series_frame,
    validate_market_series_frame,
)

_FOUR_HOURS = timedelta(hours=4)


def _observations(**columns: list[object]) -> pd.DataFrame:
    return pd.DataFrame(columns)


def _open_interest(count: int = 3, timeframe: timedelta = _FOUR_HOURS) -> MarketSeriesFrame:
    return open_interest_series(count=count, timeframe=timeframe)


def test_market_series_read_is_bounded_by_its_own_timeframe() -> None:
    reader = InMemoryMarketSeriesReader([_open_interest()])

    visible = reader.read_series(
        "BTC-USDT",
        "open_interest",
        timedelta(hours=4),
        as_of=datetime(2026, 1, 1, 8, tzinfo=UTC),
    )

    # The 04:00 row aggregates [04:00, 08:00) and is knowable only at 08:00, so
    # a 08:00 read sees it while the still-forming 08:00 row stays hidden.
    assert visible["date"].tolist() == [
        datetime(2026, 1, 1, tzinfo=UTC),
        datetime(2026, 1, 1, 4, tzinfo=UTC),
    ]


def test_funding_is_a_signed_event_series_with_exchange_defined_cadence() -> None:
    series = MarketSeriesFrame(
        "BTC-USDT-PERP",
        "funding",
        timedelta(hours=8),
        _observations(
            date=[
                datetime(2026, 1, 1, 0, tzinfo=UTC),
                datetime(2026, 1, 1, 6, tzinfo=UTC),
                datetime(2026, 1, 1, 10, tzinfo=UTC),
            ],
            funding_rate=[0.0001, -0.0002, 0.0003],
        ),
    )

    # The filename still carries the reader's historical "8h" label, but
    # settlements are events: their cadence can change and each row is known at
    # its own timestamp rather than one label-timeframe later.
    visible = series.visible_through(datetime(2026, 1, 1, 6, tzinfo=UTC))

    assert visible["funding_rate"].tolist() == [0.0001, -0.0002]


@pytest.mark.parametrize("invalid_rate", [float("nan"), float("inf")])
def test_funding_event_values_must_be_finite(invalid_rate: float) -> None:
    with pytest.raises(SpecValidationError, match="funding_rate must contain finite numbers"):
        MarketSeriesFrame(
            "BTC-USDT-PERP",
            "funding",
            timedelta(hours=8),
            _observations(
                date=[datetime(2026, 1, 1, tzinfo=UTC)],
                funding_rate=[invalid_rate],
            ),
        )


def test_market_series_keeps_the_shape_a_real_exchange_file_has() -> None:
    # The shape an exchange open-interest export actually has: companion
    # columns, an interval the exchange recorded as zero, and a real gap.
    frame = MarketSeriesFrame(
        "BTC-USDT",
        "open_interest",
        _FOUR_HOURS,
        _observations(
            date=[
                datetime(2026, 1, 1, 0, tzinfo=UTC),
                datetime(2026, 1, 1, 4, tzinfo=UTC),
                # 08:00 and 12:00 are absent -- the exchange published nothing.
                datetime(2026, 1, 1, 16, tzinfo=UTC),
            ],
            open_interest=[36145.128, 0.0, 37961.358],
            open_interest_value=[1.060341e09, 0.0, 1.112010e09],
        ),
    )

    observations = frame.observations

    assert observations["open_interest"].tolist() == [36145.128, 0.0, 37961.358]
    assert "open_interest_value" in observations.columns
    assert observations.index.tolist() == observations["date"].tolist()


def test_market_series_leaves_a_gap_alone_rather_than_filling_it() -> None:
    frame = MarketSeriesFrame(
        "BTC-USDT",
        "open_interest",
        _FOUR_HOURS,
        _observations(
            date=[
                datetime(2026, 1, 1, 0, tzinfo=UTC),
                datetime(2026, 1, 1, 12, tzinfo=UTC),
            ],
            open_interest=[1000.0, 1300.0],
        ),
    )

    # No 04:00 or 08:00 row is invented, by interpolation or by carrying 1000.0
    # forward, so a strategy sees the absence the exchange reported.
    assert frame.observations["date"].tolist() == [
        datetime(2026, 1, 1, 0, tzinfo=UTC),
        datetime(2026, 1, 1, 12, tzinfo=UTC),
    ]


def test_market_series_rejects_a_negative_value() -> None:
    with pytest.raises(SpecValidationError, match="must not be negative"):
        validate_market_series_frame(
            _observations(
                date=[datetime(2026, 1, 1, tzinfo=UTC)],
                open_interest=[-1.0],
            ),
            kind="open_interest",
            timeframe=_FOUR_HOURS,
        )


def test_market_series_rejects_a_non_finite_value() -> None:
    with pytest.raises(SpecValidationError, match="finite numbers"):
        validate_market_series_frame(
            _observations(
                date=[datetime(2026, 1, 1, tzinfo=UTC)],
                open_interest=[float("nan")],
            ),
            kind="open_interest",
            timeframe=_FOUR_HOURS,
        )


def test_market_series_rejects_naive_timestamps() -> None:
    with pytest.raises(SpecValidationError, match="UTC timestamps"):
        validate_market_series_frame(
            _observations(
                date=[datetime(2026, 1, 1)],
                open_interest=[1000.0],
            ),
            kind="open_interest",
            timeframe=_FOUR_HOURS,
        )


def test_market_series_rejects_unordered_or_duplicated_dates() -> None:
    with pytest.raises(SpecValidationError, match="strictly ascending and unique"):
        validate_market_series_frame(
            _observations(
                date=[
                    datetime(2026, 1, 1, 4, tzinfo=UTC),
                    datetime(2026, 1, 1, 0, tzinfo=UTC),
                ],
                open_interest=[1000.0, 1100.0],
            ),
            kind="open_interest",
            timeframe=_FOUR_HOURS,
        )


def test_market_series_rejects_rows_spaced_off_the_declared_timeframe() -> None:
    with pytest.raises(SpecValidationError, match="whole series timeframes"):
        validate_market_series_frame(
            _observations(
                date=[
                    datetime(2026, 1, 1, 0, tzinfo=UTC),
                    datetime(2026, 1, 1, 1, tzinfo=UTC),
                ],
                open_interest=[1000.0, 1100.0],
            ),
            kind="open_interest",
            timeframe=_FOUR_HOURS,
        )


def test_market_series_requires_the_value_column_its_kind_is_named_for() -> None:
    with pytest.raises(SpecValidationError, match="requires column: taker_buy_volume"):
        validate_market_series_frame(
            _observations(
                date=[datetime(2026, 1, 1, tzinfo=UTC)],
                open_interest=[1000.0],
            ),
            kind="taker_volume",
            timeframe=_FOUR_HOURS,
        )


def test_market_series_does_not_impose_the_candle_price_envelope() -> None:
    # A taker file repeats the candle volume, and open interest has no high or
    # low at all; borrowing the OHLCV envelope check would reject both.
    frame = MarketSeriesFrame(
        "BTC-USDT",
        "taker_volume",
        _FOUR_HOURS,
        _observations(
            date=[datetime(2026, 1, 1, tzinfo=UTC)],
            volume=[996111.854],
            taker_buy_volume=[485624.608],
            taker_buy_quote_volume=[1.32e10],
        ),
    )

    assert frame.observations["taker_buy_volume"].tolist() == [485624.608]


def test_market_series_read_before_any_interval_ends_is_the_canonical_empty_view() -> None:
    reader = InMemoryMarketSeriesReader([_open_interest()])

    visible = reader.read_series(
        "BTC-USDT",
        "open_interest",
        _FOUR_HOURS,
        as_of=datetime(2026, 1, 1, 2, tzinfo=UTC),
    )

    assert visible.empty
    assert list(visible.columns) == list(empty_market_series_frame("open_interest").columns)


def test_market_series_read_of_an_absent_series_reports_absence() -> None:
    reader = InMemoryMarketSeriesReader([_open_interest()])

    assert (
        reader.read_series(
            "ETH-USDT",
            "open_interest",
            _FOUR_HOURS,
            as_of=datetime(2026, 1, 2, tzinfo=UTC),
        )
        is None
    )


def test_local_tabular_market_series_declares_what_the_file_does_not_carry(tmp_path) -> None:
    from ohlryn.data import load_local_tabular_market_series

    path = tmp_path / "BTC-USDT-4h-oi.feather"
    _observations(
        date=[
            datetime(2026, 1, 1, 0, tzinfo=UTC),
            datetime(2026, 1, 1, 4, tzinfo=UTC),
        ],
        open_interest=[36145.128, 36766.329],
        open_interest_value=[1.060341e09, 1.069624e09],
    ).to_feather(path)

    series = load_local_tabular_market_series(
        path,
        storage_format="feather",
        instrument_id="BTC-USDT",
        kind="open_interest",
        timeframe=_FOUR_HOURS,
    )

    # Like its candle sibling, a tabular file stores rows only, so instrument,
    # kind, and timeframe come from the caller that declared it.
    assert series.instrument_id == "BTC-USDT"
    assert series.kind == "open_interest"
    assert series.timeframe == _FOUR_HOURS
    assert series.observations["open_interest"].tolist() == [36145.128, 36766.329]


def test_local_tabular_market_series_rejects_a_missing_file(tmp_path) -> None:
    from ohlryn.data import load_local_tabular_market_series

    with pytest.raises(SpecValidationError, match="not a regular file"):
        load_local_tabular_market_series(
            tmp_path / "absent.feather",
            storage_format="feather",
            instrument_id="BTC-USDT",
            kind="open_interest",
            timeframe=_FOUR_HOURS,
        )


def test_market_series_fingerprint_tracks_its_identity_and_its_values() -> None:
    baseline = _open_interest()

    assert baseline.fingerprint() == _open_interest().fingerprint()
    assert (
        baseline.fingerprint()
        != MarketSeriesFrame(
            "ETH-USDT",
            baseline.kind,
            baseline.timeframe,
            baseline.observations,
        ).fingerprint()
    )
    moved = baseline.observations.copy()
    moved.loc[moved.index[0], "open_interest"] = 999.0
    assert (
        baseline.fingerprint()
        != MarketSeriesFrame(
            baseline.instrument_id,
            baseline.kind,
            baseline.timeframe,
            moved,
        ).fingerprint()
    )


@pytest.mark.parametrize("text", ["1m", "15m", "90m", "1h", "4h", "1d", "7d"])
def test_timeframe_text_round_trips_through_its_duration(text: str) -> None:
    from ohlryn.data import format_timeframe, parse_timeframe

    assert format_timeframe(parse_timeframe(text)) == text


def test_a_sparser_series_is_accepted_because_a_gap_is_legal() -> None:
    # Spacing cannot tell a sparse 1h series from a dense 4h one, and gaps are
    # legal by contract, so this frame is accepted rather than guessed at. The
    # ambiguity is settled by provenance instead: the timeframe comes from the
    # filename and the manifest records what was loaded under it.
    validated = validate_market_series_frame(
        _observations(
            date=[
                datetime(2026, 1, 1, 0, tzinfo=UTC),
                datetime(2026, 1, 1, 4, tzinfo=UTC),
                datetime(2026, 1, 1, 8, tzinfo=UTC),
            ],
            open_interest=[1000.0, 1100.0, 1200.0],
        ),
        kind="open_interest",
        timeframe=timedelta(hours=1),
    )

    assert len(validated) == 3


def test_a_series_reader_rejects_one_series_declared_twice() -> None:
    # A key is (instrument, kind, duration), so "60m" and "1h" files collide
    # here even though their names differ. Keeping the last one silently would
    # drop the other with no error and no trace in the run's provenance.
    with pytest.raises(SpecValidationError, match="declared twice"):
        InMemoryMarketSeriesReader([_open_interest(), _open_interest()])


def test_a_saturating_read_keeps_the_columns_the_source_shipped() -> None:
    series = MarketSeriesFrame(
        "BTC-USDT",
        "open_interest",
        _FOUR_HOURS,
        _observations(
            date=[datetime(2026, 1, 1, tzinfo=UTC)],
            open_interest=[1000.0],
            open_interest_value=[1.0e9],
        ),
    )

    visible = series.visible_through(datetime(2026, 1, 1, tzinfo=UTC))

    assert visible.empty
    assert "open_interest_value" in visible.columns


@pytest.mark.parametrize(
    "index",
    [
        pd.date_range("2019-09-10T08:00", periods=5, freq="8h", tz="UTC"),
        pd.DatetimeIndex(["2026-01-01T00:00:00.5", "2026-01-01T08:00"], tz="UTC"),
        pd.date_range("2026-01-01", periods=2, freq="1h", tz="Asia/Seoul"),
    ],
)
def test_fingerprint_dates_are_spelled_as_timestamps_spell_themselves(index):
    from ohlryn.data.series import _isoformat_dates

    assert _isoformat_dates(index) == [timestamp.isoformat() for timestamp in index]
