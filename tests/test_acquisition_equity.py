"""A US equity's daily history continued from a broker, and its dividends.

The NVDA bars are captured from a read-only KIS session (2026-10-15): the 10:1
split took effect on 2024-06-10 and a 0.01 dividend went ex on 2024-06-11.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pandas as pd
import pytest
from _kis_fixtures import load

from ohlryn.acquisition.equity import (
    BROKER_SOURCE,
    PENDING,
    AnnouncedDividend,
    ConfirmedDividend,
    EquityHistoryError,
    atomic_write_parquet,
    empty_dividends,
    merge_dividends,
    read_daily,
    read_dividends,
    rebuild_daily,
    resolve_daily_file,
    resolve_dividend_file,
)
from ohlryn.data.equity_store import latest_versions, load_dividend_history
from ohlryn.live.exchange.kis._rest import _daily_candle


def bars(name: str) -> list[dict]:
    rows = [_daily_candle(row) for row in load(f"kis-daily-price-nvda-{name}.json")["output2"]]
    return sorted((row for row in rows if row is not None), key=lambda row: row["date"])


def research_until(last: date) -> pd.DataFrame:
    """A research file that ends on ``last``, written before the split: its own
    adjusted close equals the close, as a download's newest rows do."""

    rows = [
        {
            "date": pd.Timestamp(bar["date"].date(), tz=UTC),
            "open": bar["open"],
            "high": bar["high"],
            "low": bar["low"],
            "close": bar["close"],
            "volume": bar["volume"],
            "adjusted_close": bar["close"],
        }
        for bar in bars("raw")
        if bar["date"].date() <= last
    ]
    return pd.DataFrame(rows)


def since(last: date, name: str) -> list[dict]:
    return [bar for bar in bars(name) if bar["date"].date() >= last]


def test_research_rows_take_the_brokers_adjustment_and_new_sessions_are_appended_as_traded():
    research = research_until(date(2024, 6, 7))

    rebuilt = rebuild_daily(
        research, since(date(2024, 6, 7), "raw"), since(date(2024, 6, 7), "adjusted")
    )

    adjusted = {bar["date"].date(): bar["close"] for bar in bars("adjusted")}
    for row in rebuilt.itertuples():
        # The backtest's adjusted close is the broker's, to its own rounding.
        assert row.adjusted_close == pytest.approx(adjusted[row.date.date()], rel=2e-6)
    appended = rebuilt.loc[rebuilt["source"] == BROKER_SOURCE]
    assert appended["date"].dt.date.min() == date(2024, 6, 10)
    assert appended["close"].tolist()[0] == 121.79  # as traded, after the split
    assert rebuilt.loc[rebuilt["date"].dt.date == date(2024, 6, 7), "close"].item() == 1208.88
    assert rebuilt["date"].dt.tz is not None
    assert (rebuilt["date"] == rebuilt["date"].dt.normalize()).all()


def test_a_second_refresh_with_the_same_reads_changes_nothing():
    research = research_until(date(2024, 6, 7))
    raw, adjusted = since(date(2024, 6, 7), "raw"), since(date(2024, 6, 7), "adjusted")

    once = rebuild_daily(research, raw, adjusted)
    twice = rebuild_daily(once, raw, adjusted)

    pd.testing.assert_frame_equal(once, twice)


def test_a_later_dividend_rescales_history_once_rather_than_compounding():
    research = research_until(date(2024, 6, 7))
    raw = since(date(2024, 6, 7), "raw")
    adjusted = since(date(2024, 6, 7), "adjusted")
    # The same reads after a further dividend went ex on 2024-06-20: the
    # broker's adjusted close of every earlier session moves by one factor.
    factor = 0.99
    later = [
        dict(bar, close=bar["close"] * factor) if bar["date"].date() < date(2024, 6, 20) else bar
        for bar in adjusted
    ]

    first = rebuild_daily(research, raw, adjusted)
    after = rebuild_daily(first, raw, later)

    assert after["adjusted_close"].tolist() == pytest.approx(
        rebuild_daily(research, raw, later)["adjusted_close"].tolist()
    )
    last_research = first["date"].dt.date == date(2024, 6, 7)
    assert after.loc[last_research, "adjusted_close"].item() == pytest.approx(
        first.loc[last_research, "adjusted_close"].item() * factor
    )


def test_a_broker_without_the_last_research_session_cannot_carry_it():
    research = research_until(date(2024, 6, 7))
    raw = [bar for bar in since(date(2024, 6, 7), "raw") if bar["date"].date() != date(2024, 6, 7)]
    adjusted = [
        bar for bar in since(date(2024, 6, 7), "adjusted") if bar["date"].date() != date(2024, 6, 7)
    ]

    with pytest.raises(EquityHistoryError, match="last research session 2024-06-07"):
        rebuild_daily(research, raw, adjusted)


def test_a_traded_bar_without_its_adjusted_twin_is_refused():
    research = research_until(date(2024, 6, 7))
    adjusted = since(date(2024, 6, 7), "adjusted")[:-1]

    with pytest.raises(EquityHistoryError, match="no adjusted bar"):
        rebuild_daily(research, since(date(2024, 6, 7), "raw"), adjusted)


def test_a_symbol_without_research_history_is_the_brokers_alone():
    rebuilt = rebuild_daily(read_daily(Path("/nonexistent.parquet")), bars("raw"), bars("adjusted"))

    assert (rebuilt["source"] == BROKER_SOURCE).all()
    assert rebuilt["adjusted_close"].tolist() == pytest.approx(
        [bar["close"] for bar in bars("adjusted")], rel=1e-12
    )


def test_the_files_live_beside_the_candles_the_backtest_reads(tmp_path):
    assert resolve_daily_file("SPY", data_dir=tmp_path, exchange="us") == (
        tmp_path / "stocks" / "us" / "1d" / "SPY.parquet"
    )
    assert resolve_dividend_file("SPY", data_dir=tmp_path, exchange="us") == (
        tmp_path / "stocks" / "us" / "dividends" / "SPY.parquet"
    )


def test_a_daily_file_round_trips_through_its_atomic_write(tmp_path):
    path = resolve_daily_file("NVDA", data_dir=tmp_path, exchange="us")
    rebuilt = rebuild_daily(research_until(date(2024, 6, 7)), bars("raw")[3:], bars("adjusted")[3:])

    atomic_write_parquet(rebuilt, path)

    pd.testing.assert_frame_equal(read_daily(path), rebuilt)
    assert [p.name for p in path.parent.iterdir()] == ["NVDA.parquet"]


AT = datetime(2026, 10, 15, 1, 0, tzinfo=UTC)
WINDOW = (date(2025, 10, 1), date(2026, 10, 15))


def regular(day: date, amount: str) -> ConfirmedDividend:
    return ConfirmedDividend("regular", day, Decimal(amount), "USD")


def notice(day: date, paid: date) -> AnnouncedDividend:
    return AnnouncedDividend(day, day, paid, day - timedelta(days=60))


def test_an_announced_dividend_without_an_amount_is_pending_until_it_is_stated():
    first = merge_dividends(
        empty_dividends(),
        confirmed=[regular(date(2026, 6, 18), "1.90352")],
        announced=[
            notice(date(2026, 6, 18), date(2026, 7, 31)),
            notice(date(2026, 9, 18), date(2026, 10, 30)),
        ],
        window=WINDOW,
        observed_at=AT,
    )

    assert [(r.ex_date.date(), r.kind, r.confirmed) for r in first.itertuples()] == [
        (date(2026, 6, 18), "regular", True),
        (date(2026, 9, 18), PENDING, False),
    ]
    pending = first.iloc[1]
    assert pd.isna(pending["amount"]) and pending["pay_date"].date() == date(2026, 10, 30)
    # The confirmed one carries the announcement's dates too.
    assert first.iloc[0]["pay_date"].date() == date(2026, 7, 31)

    later = AT + timedelta(days=20)
    second = merge_dividends(
        first,
        confirmed=[regular(date(2026, 6, 18), "1.90352"), regular(date(2026, 9, 18), "1.95000")],
        announced=[notice(date(2026, 9, 18), date(2026, 10, 30))],
        window=WINDOW,
        observed_at=later,
    )

    current = latest_versions(second)
    assert [(r.ex_date.date(), r.kind, r.amount) for r in current.itertuples()] == [
        (date(2026, 6, 18), "regular", 1.90352),
        (date(2026, 9, 18), "regular", 1.95),
    ]
    # Seen before and unchanged: still dated when it was first seen.
    assert current.iloc[0]["observed_at"] == pd.Timestamp(AT)
    assert current.iloc[1]["observed_at"] == pd.Timestamp(later)
    # The announcement stays as the version it was, beside the one stating it.
    assert [(r.kind, r.observed_at) for r in second.itertuples() if r.ex_date.month == 9] == [
        (PENDING, pd.Timestamp(AT)),
        ("regular", pd.Timestamp(later)),
    ]


def test_a_confirmed_dividend_a_later_read_omits_is_kept_and_a_restatement_is_dated():
    first = merge_dividends(
        empty_dividends(),
        confirmed=[regular(date(2026, 3, 20), "1.79700"), regular(date(2026, 6, 18), "1.90352")],
        announced=[],
        window=WINDOW,
        observed_at=AT,
    )
    later = AT + timedelta(days=1)

    second = merge_dividends(
        first,
        confirmed=[regular(date(2026, 6, 18), "1.90400")],
        announced=[],
        window=WINDOW,
        observed_at=later,
    )

    assert [(r.ex_date.date(), r.amount, r.observed_at) for r in second.itertuples()] == [
        (date(2026, 3, 20), 1.797, pd.Timestamp(AT)),
        (date(2026, 6, 18), 1.90352, pd.Timestamp(AT)),
        (date(2026, 6, 18), 1.904, pd.Timestamp(later)),
    ]
    assert latest_versions(second)["amount"].tolist() == [1.797, 1.904]


def test_pending_rows_a_read_no_longer_answers_inside_its_window_are_withdrawn():
    first = merge_dividends(
        empty_dividends(),
        confirmed=[],
        announced=[
            notice(date(2025, 9, 19), date(2025, 10, 31)),
            notice(date(2026, 9, 18), date(2026, 10, 30)),
        ],
        window=(date(2025, 1, 1), date(2026, 10, 15)),
        observed_at=AT,
    )
    # A narrower read that no longer announces September 2026.
    second = merge_dividends(
        first,
        confirmed=[],
        announced=[],
        window=(date(2026, 1, 1), date(2026, 10, 15)),
        observed_at=AT + timedelta(hours=1),
    )

    assert [(r.ex_date.date(), r.kind) for r in latest_versions(second).itertuples()] == [
        (date(2025, 9, 19), PENDING)
    ]
    # Withdrawn by a version of its own, not erased: until then it was announced.
    assert [(r.ex_date.date(), r.withdrawn, r.observed_at) for r in second.itertuples()] == [
        (date(2025, 9, 19), False, pd.Timestamp(AT)),
        (date(2026, 9, 18), False, pd.Timestamp(AT)),
        (date(2026, 9, 18), True, pd.Timestamp(AT + timedelta(hours=1))),
    ]
    again = merge_dividends(
        second,
        confirmed=[],
        announced=[],
        window=(date(2026, 1, 1), date(2026, 10, 15)),
        observed_at=AT + timedelta(hours=2),
    )
    assert again.equals(second)


def test_a_dividend_announced_before_its_ex_date_is_not_known_early_once_confirmed(tmp_path):
    # KIS announces a dividend with no amount and confirms it weeks after the
    # ex-date. Kept as versions, its first sighting is the announcement, so a
    # read that counts history fetched after the fact from its ex-date still
    # does not know the amount until the confirmation was seen.
    ex_date = date(2026, 9, 18)
    announced_at = datetime(2026, 9, 1, tzinfo=UTC)
    confirmed_at = datetime(2026, 10, 20, tzinfo=UTC)
    first = merge_dividends(
        empty_dividends(),
        confirmed=[],
        announced=[notice(ex_date, date(2026, 10, 30))],
        window=(date(2026, 6, 1), date(2026, 9, 30)),
        observed_at=announced_at,
    )
    second = merge_dividends(
        first,
        confirmed=[regular(ex_date, "1.95000")],
        announced=[],
        window=(date(2026, 7, 20), date(2026, 10, 20)),
        observed_at=confirmed_at,
    )
    atomic_write_parquet(second, resolve_dividend_file("SPY", data_dir=tmp_path, exchange="us"))
    history, _ = load_dividend_history(tmp_path, "us", "SPY", None)

    on_ex_date = history.visible_through(
        datetime(2026, 9, 18, 20, tzinfo=UTC), include_unattested=True
    )
    after = history.visible_through(confirmed_at, include_unattested=True)

    assert on_ex_date["kind"].tolist() == [PENDING]
    assert on_ex_date["amount"].isna().all()
    assert after["amount"].tolist() == [1.95]


def test_a_dividends_file_round_trips(tmp_path):
    path = resolve_dividend_file("SPY", data_dir=tmp_path, exchange="us")
    merged = merge_dividends(
        empty_dividends(),
        confirmed=[regular(date(2026, 6, 18), "1.90352")],
        announced=[notice(date(2026, 9, 18), date(2026, 10, 30))],
        window=WINDOW,
        observed_at=AT,
    )

    atomic_write_parquet(merged, path)

    pd.testing.assert_frame_equal(read_dividends(path), merged)
    assert read_dividends(tmp_path / "absent.parquet").empty


def test_a_pending_dividend_keeps_the_moment_it_was_first_seen_across_refreshes(tmp_path):
    path = resolve_dividend_file("SPY", data_dir=tmp_path, exchange="us")
    announced = [notice(date(2026, 9, 18), date(2026, 10, 30))]
    for hour in range(3):
        merged = merge_dividends(
            read_dividends(path),
            confirmed=[],
            announced=announced,
            window=WINDOW,
            observed_at=AT + timedelta(hours=hour),
        )
        if hour == 0:
            atomic_write_parquet(merged, path)
        # Read back from the file, as the next refresh reads it.
        assert read_dividends(path).equals(merged)
    assert merged.iloc[0]["observed_at"] == pd.Timestamp(AT)


def test_a_dividends_announcement_dates_stay_when_a_later_read_omits_them():
    first = merge_dividends(
        empty_dividends(),
        confirmed=[regular(date(2026, 6, 18), "1.90352")],
        announced=[notice(date(2026, 6, 18), date(2026, 7, 31))],
        window=WINDOW,
        observed_at=AT,
    )
    second = merge_dividends(
        first,
        confirmed=[regular(date(2026, 6, 18), "1.90352")],
        announced=[],
        window=WINDOW,
        observed_at=AT + timedelta(days=1),
    )

    assert second.iloc[0]["pay_date"].date() == date(2026, 7, 31)
    assert second.iloc[0]["record_date"].date() == date(2026, 6, 18)


def test_columns_the_research_file_carries_stay_with_its_rows():
    research = research_until(date(2024, 6, 7))
    research["dividend"] = 0.0

    rebuilt = rebuild_daily(
        research, since(date(2024, 6, 7), "raw"), since(date(2024, 6, 7), "adjusted")
    )

    assert rebuilt.loc[rebuilt["source"].isna(), "dividend"].tolist() == [0.0] * len(research)
    assert rebuilt.loc[rebuilt["source"] == BROKER_SOURCE, "dividend"].isna().all()


def test_a_research_edge_already_adjusted_cannot_be_carried():
    research = research_until(date(2024, 6, 7))
    research.loc[research.index[-1], "adjusted_close"] *= 0.98

    with pytest.raises(EquityHistoryError, match="already adjusted"):
        rebuild_daily(research, since(date(2024, 6, 7), "raw"), since(date(2024, 6, 7), "adjusted"))


def test_research_and_broker_disagreeing_on_the_edge_price_is_refused():
    research = research_until(date(2024, 6, 7))
    research.loc[research.index[-1], ["close", "adjusted_close"]] = 1150.0

    with pytest.raises(EquityHistoryError, match="disagree on the 2024-06-07 close"):
        rebuild_daily(research, since(date(2024, 6, 7), "raw"), since(date(2024, 6, 7), "adjusted"))


@pytest.mark.parametrize(
    "announced", [[], [AnnouncedDividend(date(2026, 9, 18), None, None, None)]]
)
def test_a_dividends_file_without_any_announced_dates_is_not_rewritten(tmp_path, announced):
    path = resolve_dividend_file("SPY", data_dir=tmp_path, exchange="us")
    confirmed = [regular(date(2026, 6, 18), "1.90352")]
    first = merge_dividends(
        empty_dividends(), confirmed=confirmed, announced=announced, window=WINDOW, observed_at=AT
    )
    atomic_write_parquet(first, path)

    again = merge_dividends(
        read_dividends(path),
        confirmed=confirmed,
        announced=announced,
        window=WINDOW,
        observed_at=AT + timedelta(hours=1),
    )

    assert read_dividends(path).equals(again)


def test_dates_a_later_announcement_states_are_written_onto_the_version_it_matches():
    first = merge_dividends(
        empty_dividends(),
        confirmed=[regular(date(2026, 6, 18), "1.90352")],
        announced=[],
        window=WINDOW,
        observed_at=AT,
    )
    second = merge_dividends(
        first,
        confirmed=[regular(date(2026, 6, 18), "1.90352")],
        announced=[notice(date(2026, 6, 18), date(2026, 7, 31))],
        window=WINDOW,
        observed_at=AT + timedelta(days=1),
    )

    # The same dividend, so no new version -- only the dates it lacked.
    assert len(second) == 1
    assert second.iloc[0]["observed_at"] == pd.Timestamp(AT)
    assert second.iloc[0]["pay_date"].date() == date(2026, 7, 31)


def test_the_coverage_of_a_dividends_file_counts_each_dividend_once():
    from ohlryn.application.reference.broker import _dividend_coverage

    first = merge_dividends(
        empty_dividends(),
        confirmed=[],
        announced=[notice(date(2026, 9, 18), date(2026, 10, 30))],
        window=WINDOW,
        observed_at=AT,
    )
    second = merge_dividends(
        first,
        confirmed=[regular(date(2026, 9, 18), "1.95000")],
        announced=[],
        window=WINDOW,
        observed_at=AT + timedelta(days=20),
    )

    coverage = _dividend_coverage("SPY", second)

    # Two versions, one dividend: stated, and no longer pending.
    assert len(second) == 2
    assert (coverage.confirmed, coverage.pending) == (1, 0)


def test_a_dividends_file_written_before_versions_reads_and_stays_unchanged(tmp_path):
    path = resolve_dividend_file("SPY", data_dir=tmp_path, exchange="us")
    current = merge_dividends(
        empty_dividends(),
        confirmed=[regular(date(2026, 6, 18), "1.90352")],
        announced=[notice(date(2026, 9, 18), date(2026, 10, 30))],
        window=WINDOW,
        observed_at=AT,
    )
    path.parent.mkdir(parents=True)
    current.drop(columns=["withdrawn"]).to_parquet(path, index=False)

    stored = read_dividends(path)
    again = merge_dividends(
        stored,
        confirmed=[regular(date(2026, 6, 18), "1.90352")],
        announced=[notice(date(2026, 9, 18), date(2026, 10, 30))],
        window=WINDOW,
        observed_at=AT + timedelta(hours=1),
    )

    assert not stored["withdrawn"].any()
    assert again.equals(stored)


def test_a_pending_dividend_announced_again_after_its_withdrawal_is_pending_again():
    kept: dict = {"window": WINDOW, "confirmed": []}
    announced = [notice(date(2026, 9, 18), date(2026, 10, 30))]
    first = merge_dividends(empty_dividends(), announced=announced, observed_at=AT, **kept)
    withdrawn = merge_dividends(first, announced=[], observed_at=AT + timedelta(hours=1), **kept)
    again = merge_dividends(
        withdrawn, announced=announced, observed_at=AT + timedelta(hours=2), **kept
    )

    assert latest_versions(withdrawn).empty
    assert [(r.withdrawn, r.observed_at) for r in again.itertuples()] == [
        (False, pd.Timestamp(AT)),
        (True, pd.Timestamp(AT + timedelta(hours=1))),
        (False, pd.Timestamp(AT + timedelta(hours=2))),
    ]
    assert latest_versions(again)["kind"].tolist() == [PENDING]


def test_a_read_stating_one_dividend_twice_is_refused():
    with pytest.raises(EquityHistoryError, match="twice"):
        merge_dividends(
            empty_dividends(),
            confirmed=[regular(date(2026, 6, 18), "1.90"), regular(date(2026, 6, 18), "1.95")],
            announced=[],
            window=WINDOW,
            observed_at=AT,
        )
