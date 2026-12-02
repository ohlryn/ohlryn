"""The KIS reads a reference refresh keeps history with: raw daily bars and dividends.

Fixtures are captured from a read-only session on a live account (2026-10-15):
public market data only, kept in the shape the venue answered.
"""

from __future__ import annotations

import asyncio
import copy
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from _kis_fixtures import FakeKisSession, FakeResponse, initialized_client, load

from ohlryn.live.exchange.kis._rest import (
    _DEMO_CALLS_PER_SECOND,
    _DEMO_SHARED_CALLS_PER_SECOND,
    _REAL_CALLS_PER_SECOND,
    _REAL_SHARED_CALLS_PER_SECOND,
)

DAILY = "/uapi/overseas-price/v1/quotations/dailyprice"
RIGHTS = "/uapi/overseas-price/v1/quotations/period-rights"
SUMMARY = "/uapi/overseas-price/v1/quotations/rights-by-ice"
INSTRUMENTS = (("SPY", "4", "1"), ("NVDA", "4", "1"), ("SPYI", "4", "1"))


def session() -> FakeKisSession:
    return FakeKisSession(instruments=INSTRUMENTS)


def empty_rights() -> FakeResponse:
    payload = copy.deepcopy(load("kis-period-rights-dividends.json"))
    payload["output"] = []
    return FakeResponse(payload)


async def test_dividends_are_this_symbols_confirmed_ones_inside_the_window() -> None:
    venue = session()
    rights = copy.deepcopy(load("kis-period-rights-dividends.json"))
    # The venue's own rows, one of them as it reads before it is confirmed.
    expected = copy.deepcopy(rights["output"][-1])
    expected.update(acpl_bass_dt="20260918", dfnt_yn="N")
    rights["output"].append(expected)
    venue.queue(RIGHTS, FakeResponse(rights), empty_rights())
    connector, fake = await initialized_client(venue)

    dividends = await connector.fetch_dividends(
        "SPY", start=date(2025, 6, 1), end=date(2026, 10, 15)
    )

    # SPYI and SPYT arrive by prefix; March 2025 is outside; September 2026 is
    # expected, not confirmed.
    assert [(d.kind, d.ex_date.isoformat(), d.amount) for d in dividends] == [
        ("regular", "2025-06-20", Decimal("1.76112")),
        ("regular", "2025-09-19", Decimal("1.83111")),
        ("regular", "2025-12-19", Decimal("1.99337")),
        ("regular", "2026-03-20", Decimal("1.79700")),
        ("regular", "2026-06-18", Decimal("1.90352")),
    ]
    assert {d.currency for d in dividends} == {"USD"}
    asked = [request["params"] for request in fake.requests if request["path"] == RIGHTS]
    assert [(p["RGHT_TYPE_CD"], p["PDNO"], p["INQR_DVSN_CD"]) for p in asked] == [
        ("03", "SPY", "02"),
        ("75", "SPY", "02"),
    ]
    assert (asked[0]["INQR_STRT_DT"], asked[0]["INQR_END_DT"]) == ("20250601", "20261015")


async def test_a_special_dividend_is_kept_apart_from_a_regular_one_on_the_same_day() -> None:
    venue = session()
    rights = copy.deepcopy(load("kis-period-rights-dividends.json"))
    special = copy.deepcopy(rights)
    special["output"] = [dict(rights["output"][-1], rght_type_cd="75", alct_frcr_unpr="0.50000")]
    venue.queue(RIGHTS, FakeResponse(rights), FakeResponse(special))
    connector, _ = await initialized_client(venue)

    dividends = await connector.fetch_dividends(
        "SPY", start=date(2026, 6, 1), end=date(2026, 6, 30)
    )

    assert [(d.kind, d.amount) for d in dividends] == [
        ("regular", Decimal("1.90352")),
        ("special", Decimal("0.50000")),
    ]


async def test_rights_pages_are_followed_with_the_cursor_the_venue_returned() -> None:
    venue = session()
    first = copy.deepcopy(load("kis-period-rights-dividends.json"))
    first.update(ctx_area_nk50="NEXT-KEY ", ctx_area_fk50="NEXT-FILTER")
    second = copy.deepcopy(first)
    first["output"] = first["output"][:6]
    second["output"] = second["output"][6:]
    venue.queue(RIGHTS, FakeResponse(first, tr_cont="M"), FakeResponse(second), empty_rights())
    connector, fake = await initialized_client(venue)

    dividends = await connector.fetch_dividends(
        "SPY", start=date(2025, 1, 1), end=date(2026, 10, 15)
    )

    assert len(dividends) == 6
    pages = [r for r in fake.requests if r["path"] == RIGHTS][:2]
    assert pages[1]["params"]["CTX_AREA_NK50"] == "NEXT-KEY"
    assert pages[1]["params"]["CTX_AREA_FK50"] == "NEXT-FILTER"
    assert pages[1]["headers"]["tr_cont"] == "N"


async def test_dividends_before_t_plus_one_are_refused_rather_than_misdated() -> None:
    connector, _ = await initialized_client(session())

    with pytest.raises(ValueError, match="2024-05-28"):
        await connector.fetch_dividends("SPY", start=date(2024, 5, 27), end=date(2024, 12, 31))


async def test_announcements_carry_the_dates_of_a_dividend_not_yet_listed_with_an_amount() -> None:
    venue = session()
    venue.queue(SUMMARY, FakeResponse(load("kis-rights-summary-spy.json")))
    connector, fake = await initialized_client(venue)

    announced = await connector.fetch_dividend_announcements(
        "SPY", start=date(2026, 1, 1), end=date(2026, 10, 15)
    )

    assert [(a.ex_date, a.record_date, a.pay_date, a.announced_date) for a in announced] == [
        (date(2026, 3, 20), date(2026, 3, 20), date(2026, 4, 30), date(2026, 1, 20)),
        (date(2026, 6, 18), date(2026, 6, 18), date(2026, 7, 31), date(2026, 4, 20)),
        # Ex on 2026-09-18 and paid 2026-10-30: the period-rights read does
        # not list it yet, and this is how a reader knows it exists.
        (date(2026, 9, 18), date(2026, 9, 18), date(2026, 10, 30), date(2026, 7, 21)),
    ]
    (request,) = [r for r in fake.requests if r["path"] == SUMMARY]
    assert request["params"] == {
        "NCOD": "US",
        "SYMB": "SPY",
        "ST_YMD": "20260101",
        "ED_YMD": "20261015",
    }


async def test_announcements_are_cash_dividends_only() -> None:
    venue = session()
    venue.queue(SUMMARY, FakeResponse(load("kis-rights-summary-nvda.json")))
    connector, _ = await initialized_client(venue)

    announced = await connector.fetch_dividend_announcements(
        "NVDA", start=date(2024, 5, 1), end=date(2025, 3, 31)
    )

    # The 2024-06 split and the 2025-01 tender offer are rights, not dividends.
    assert [a.ex_date.isoformat() for a in announced] == [
        "2024-06-11",
        "2024-09-12",
        "2024-12-05",
        "2025-03-12",
    ]


@pytest.mark.parametrize(
    ("adjusted", "modp", "fixture"), [(False, "0", "raw"), (True, "1", "adjusted")]
)
async def test_daily_history_reads_the_price_that_traded_or_the_adjusted_one(
    adjusted: bool, modp: str, fixture: str
) -> None:
    venue = session()
    venue.queue(DAILY, FakeResponse(load(f"kis-daily-price-nvda-{fixture}.json")))
    connector, fake = await initialized_client(venue)

    bars = await connector.fetch_daily_history(
        "NVDA", since=datetime(2024, 6, 6, tzinfo=UTC), adjusted=adjusted
    )

    assert [request["params"]["MODP"] for request in fake.requests] == [modp]
    assert [bar["date"].isoformat() for bar in bars][:2] == [
        "2024-06-06T00:00:00+00:00",
        "2024-06-07T00:00:00+00:00",
    ]
    # The 10:1 split took effect on 2024-06-10.
    closes = {bar["date"].date().isoformat(): bar["close"] for bar in bars}
    assert closes["2024-06-07"] == (1208.88 if not adjusted else 120.5508)
    assert closes["2024-06-10"] == (121.79 if not adjusted else 121.4503)


@pytest.mark.parametrize(
    ("testnet", "asked", "allowed"),
    [(False, 1, 1), (False, 50, _REAL_SHARED_CALLS_PER_SECOND), (True, 5, 1)],
)
def test_a_process_sharing_the_key_takes_at_most_the_slice_set_aside(
    testnet: bool, asked: int, allowed: int
) -> None:
    from _kis_fixtures import client

    connector, _ = client(calls_per_second=asked, testnet=testnet)
    bot, _ = client(testnet=testnet)

    assert connector.rate_limiter.max_calls == allowed
    # The bot and the process sharing its key never ask the account for more
    # than it meters together.
    account = _DEMO_CALLS_PER_SECOND if testnet else _REAL_CALLS_PER_SECOND
    shared = _DEMO_SHARED_CALLS_PER_SECOND if testnet else _REAL_SHARED_CALLS_PER_SECOND
    assert bot.rate_limiter.max_calls + shared <= account


def test_clients_built_in_a_row_on_one_key_share_the_slice_rather_than_each_restart_it() -> None:
    from _clocks import InstantClock
    from _kis_fixtures import MASTER_HOST, client

    clock = InstantClock()
    sent_at: list[float] = []

    class TimedSession(FakeKisSession):
        def get(self, url, **kwargs):
            if MASTER_HOST not in url:
                sent_at.append(clock.time())
            return super().get(url, **kwargs)

        def post(self, url, **kwargs):
            sent_at.append(clock.time())
            return super().post(url, **kwargs)

    async def check() -> None:
        # What one KIS check does: a fresh client, its token and socket key,
        # then the plain and the adjusted history.
        venue = TimedSession(instruments=INSTRUMENTS)
        venue.queue(
            DAILY,
            FakeResponse(load("kis-daily-price-nvda-raw.json")),
            FakeResponse(load("kis-daily-price-nvda-adjusted.json")),
        )
        connector, _ = client(venue, calls_per_second=2, clock=clock)
        await connector.initialize()
        since = datetime(2024, 6, 6, tzinfo=UTC)
        await connector.fetch_daily_history("NVDA", since=since, adjusted=False)
        await connector.fetch_daily_history("NVDA", since=since, adjusted=True)

    # Each check on its own event loop, as the refresh asks them.
    for _ in range(3):
        asyncio.run(check())

    assert len(sent_at) == 12
    busiest = max(sum(1 for t in sent_at if start <= t < start + 1.0) for start in sent_at)
    assert busiest <= _REAL_SHARED_CALLS_PER_SECOND


@pytest.mark.parametrize("asked", [0, -1, 1.5, True])
def test_a_budget_that_means_nothing_is_refused(asked) -> None:
    from _kis_fixtures import client

    with pytest.raises(ValueError, match="calls_per_second"):
        client(calls_per_second=asked)


async def test_a_confirmed_dividend_that_cannot_be_read_is_a_failure_not_an_absence() -> None:
    from ohlryn.live.errors import LiveError

    venue = session()
    rights = copy.deepcopy(load("kis-period-rights-dividends.json"))
    rights["output"][-1]["alct_frcr_unpr"] = ""
    venue.queue(RIGHTS, FakeResponse(rights), empty_rights())
    connector, _ = await initialized_client(venue)

    with pytest.raises(LiveError, match="confirmed regular dividend of SPY"):
        await connector.fetch_dividends("SPY", start=date(2025, 6, 1), end=date(2026, 10, 15))
