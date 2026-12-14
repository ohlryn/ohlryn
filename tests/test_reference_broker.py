"""A KIS bot's reference refresh keeps its own history current with the bot's key."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from decimal import Decimal
from functools import partial

import pandas as pd
import pytest
from _bot_configs import bot
from _kis_fixtures import load
from test_reference_producer import _producer

from ohlryn.acquisition.equity import (
    BROKER_SOURCE,
    PENDING,
    read_daily,
    read_dividends,
    resolve_daily_file,
    resolve_dividend_file,
)
from ohlryn.application.reference import producer as reference_producer
from ohlryn.application.reference.broker import (
    FIRST_SESSION,
    last_owed_session,
    refresh_broker_history,
)
from ohlryn.application.reference.producer import refresh_bot
from ohlryn.live.exchange.kis._rest import KisDividend, KisDividendAnnouncement, _daily_candle

#: After the 2026-07-20 session's close and the publication grace.
AS_OF = datetime(2026, 7, 21, 1, 0, tzinfo=UTC)


def kis_bot(timeframe: str = "1d") -> dict:
    document = bot(
        account={
            "settlement_currency": "USD",
            "initial_cash": 10000,
            "margin": {"policy": "cash", "max_leverage": 1, "short_enabled": False},
        },
        venue={
            "exchange": "kis",
            "market": "stock",
            "position_mode": "one-way",
            "credentials": {
                "app_key_env": "KIS_APP_KEY",
                "app_secret_env": "KIS_APP_SECRET",
                "account_no_env": "KIS_ACCOUNT_NO",
            },
        },
        data={"exchange": "us"},
        liquidation_policy={"maintenance_margin_rate": 0},
    )
    strategy = document["strategies"][0]
    strategy.update(
        instruments=[
            {"id": "SPY", "currency": "SPY", "settlement_currency": "USD", "type": "spot"}
        ],
        timeframe=timeframe,
        required_history_bars=2,
        calendar="nyse_rth",
        dividends=["SPY"],
    )
    return document


class FakeKis:
    """The connector surface a refresh reads, answering from captured shapes."""

    def __init__(self, sessions: int = 3) -> None:
        self.bars = sorted(
            (bar for row in load("kis-daily-price.json")["output2"] if (bar := _daily_candle(row))),
            key=lambda bar: bar["date"],
        )[-sessions:]
        self.asked: list[tuple] = []
        self.closed = False

    async def initialize(self) -> None:
        return None

    async def close(self) -> None:
        self.closed = True

    async def fetch_daily_history(self, symbol, *, since, adjusted):
        self.asked.append(("daily", symbol, since, adjusted))
        # Adjusted by one factor before the last session, as after a dividend.
        return [
            dict(bar, close=bar["close"] * (0.99 if adjusted and bar is not self.bars[-1] else 1))
            for bar in self.bars
            if bar["date"] >= since
        ]

    async def fetch_dividends(self, symbol, *, start, end):
        self.asked.append(("dividends", symbol, start, end))
        return [KisDividend(symbol, "regular", date(2026, 6, 18), Decimal("1.90352"), "USD")]

    async def fetch_dividend_announcements(self, symbol, *, start, end):
        self.asked.append(("announcements", symbol, start, end))
        return [
            KisDividendAnnouncement(
                symbol, date(2026, 6, 18), date(2026, 6, 18), date(2026, 7, 31), date(2026, 4, 20)
            ),
            KisDividendAnnouncement(
                symbol, date(2026, 7, 20), date(2026, 7, 20), date(2026, 8, 31), date(2026, 6, 1)
            ),
        ]


def refresh(tmp_path, monkeypatch, client, document=None, *, as_of=AS_OF, results=None):
    factory = partial(refresh_broker_history, client_factory=lambda document, config_root: client)
    monkeypatch.setitem(reference_producer._BROKER_HISTORIES, "kis", factory)
    document = document or kis_bot()
    strategy_id = document["strategies"][0]["id"]
    reference_dir = tmp_path / "reference"
    outcomes = refresh_bot(
        document,
        "kis-bot",
        reference_dir,
        config_root=tmp_path,
        data_directory=tmp_path / "data",
        as_of=as_of,
        clock=lambda: as_of,
        run=lambda spec, **_: ([], [], 0.0),
        producers={strategy_id: _producer()},
        result_sink=None if results is None else results.append,
    )
    return outcomes[strategy_id], reference_dir / strategy_id


def test_a_kis_bots_refresh_keeps_its_daily_history_and_dividends_with_its_own_key(
    tmp_path, monkeypatch
):
    client = FakeKis()

    succeeded, stem = refresh(tmp_path, monkeypatch, client)

    failure = stem.with_suffix(".failure.json")
    assert succeeded, failure.exists() and failure.read_text()
    assert client.closed
    data = tmp_path / "data"
    daily = read_daily(resolve_daily_file("SPY", data_dir=data, exchange="us"))
    assert daily["date"].dt.date.tolist() == [
        date(2026, 7, 16),
        date(2026, 7, 17),
        date(2026, 7, 20),
    ]
    assert (daily["source"] == BROKER_SOURCE).all()
    # As traded, and adjusted by the broker's own factor.
    assert daily["close"].tolist() == [500.30, 499.50, 500.70]
    assert daily["adjusted_close"].tolist() == pytest.approx([495.297, 494.505, 500.70])
    dividends = read_dividends(resolve_dividend_file("SPY", data_dir=data, exchange="us"))
    assert [(r.ex_date.date(), r.kind) for r in dividends.itertuples()] == [
        (date(2026, 6, 18), "regular"),
        (date(2026, 7, 20), PENDING),
    ]
    # No research file: history begins where a new series does.
    assert ("daily", "SPY", FIRST_SESSION, False) in client.asked
    assert ("daily", "SPY", FIRST_SESSION, True) in client.asked
    assert ("dividends", "SPY", date(2025, 4, 27), date(2026, 7, 21)) in client.asked
    reference = json.loads(stem.with_suffix(".ref.json").read_text())
    coverage = reference["coverage"]
    assert [row["pair"] for row in coverage["series"]] == ["SPY"]
    assert coverage["series"][0]["venue"] == "us"
    assert coverage["series"][0]["last_open"].startswith("2026-07-20")
    assert [(row["symbol"], row["confirmed"], row["pending"]) for row in coverage["dividends"]] == [
        ("SPY", 1, 1)
    ]


def test_a_session_the_broker_has_not_published_fails_the_refresh_and_writes_nothing(
    tmp_path, monkeypatch
):
    client = FakeKis()
    client.bars = client.bars[:-1]  # 2026-07-20 is owed and missing

    succeeded, stem = refresh(tmp_path, monkeypatch, client)

    assert not succeeded
    reason = json.loads(stem.with_suffix(".failure.json").read_text())["reason"]
    assert "has not published the 2026-07-20 session" in reason
    assert not resolve_daily_file("SPY", data_dir=tmp_path / "data", exchange="us").exists()
    assert client.closed


def test_a_kis_strategy_reading_intraday_candles_is_refused_by_name(tmp_path, monkeypatch):
    succeeded, stem = refresh(tmp_path, monkeypatch, FakeKis(), kis_bot(timeframe="1h"))

    assert not succeeded
    reason = json.loads(stem.with_suffix(".failure.json").read_text())["reason"]
    assert "venue 'kis' keeps daily history only" in reason


@pytest.mark.parametrize(
    ("moment", "owed"),
    [
        # Monday 2026-07-20 closed 20:00 UTC; owed once the grace has passed.
        (datetime(2026, 7, 20, 20, 59, tzinfo=UTC), date(2026, 7, 17)),
        (datetime(2026, 7, 20, 21, 0, tzinfo=UTC), date(2026, 7, 20)),
        # A weekend owes Friday.
        (datetime(2026, 7, 19, 12, 0, tzinfo=UTC), date(2026, 7, 17)),
        # Independence Day observed on Friday 2026-07-03 owes Thursday.
        (datetime(2026, 7, 4, 12, 0, tzinfo=UTC), date(2026, 7, 2)),
    ],
)
def test_the_owed_session_follows_the_nyse_calendar_and_its_publication_grace(moment, owed):
    assert last_owed_session(moment) == owed


def test_unchanged_reads_leave_the_files_untouched(tmp_path):
    import asyncio
    from datetime import timedelta

    from ohlryn.application.reference.broker import refresh_history

    client = FakeKis()
    data = tmp_path / "data"
    moments = iter([AS_OF, AS_OF + timedelta(minutes=15)])

    def once():
        return asyncio.run(
            refresh_history(
                client,
                data_dir=data,
                exchange="us",
                daily=["SPY"],
                dividends=["SPY"],
                moment=next(moments),
            )
        )

    first = once()
    path = resolve_daily_file("SPY", data_dir=data, exchange="us")
    dividends = resolve_dividend_file("SPY", data_dir=data, exchange="us")
    stamps = (path.stat().st_mtime_ns, dividends.stat().st_mtime_ns)

    second = once()

    assert second == first
    assert (path.stat().st_mtime_ns, dividends.stat().st_mtime_ns) == stamps
    assert pd.read_parquet(path).shape[0] == 3


def test_a_venue_without_a_broker_history_reading_another_store_stays_unavailable(
    tmp_path, monkeypatch
):
    document = kis_bot()
    document["venue"]["exchange"] = "acme"

    succeeded, stem = refresh(tmp_path, monkeypatch, FakeKis(), document)

    assert not succeeded
    reason = json.loads(stem.with_suffix(".failure.json").read_text())["reason"]
    assert "reference-unavailable: venue 'acme' reads history from 'us'" in reason


def test_a_bar_of_a_session_still_trading_is_not_kept(tmp_path):
    import asyncio
    from datetime import timedelta

    from ohlryn.application.reference.broker import refresh_history

    client = FakeKis()
    today = dict(client.bars[-1], date=client.bars[-1]["date"] + timedelta(days=1), close=501.0)
    client.bars = [*client.bars, today]
    # Tuesday 2026-07-21, mid-session: Monday is owed, Tuesday is moving.
    moment = datetime(2026, 7, 21, 15, 0, tzinfo=UTC)

    asyncio.run(
        refresh_history(
            client, data_dir=tmp_path, exchange="us", daily=["SPY"], dividends=[], moment=moment
        )
    )

    stored = read_daily(resolve_daily_file("SPY", data_dir=tmp_path, exchange="us"))
    assert stored["date"].max().date() == date(2026, 7, 20)


def test_the_refresh_signs_with_the_bots_key_token_and_a_slice_of_its_budget(tmp_path, monkeypatch):
    from ohlryn.application.live.composition import token_cache_path
    from ohlryn.application.reference.broker import REFERENCE_CALLS_PER_SECOND, kis_client

    for name, value in (
        ("KIS_APP_KEY", "key"),
        ("KIS_APP_SECRET", "secret"),
        ("KIS_ACCOUNT_NO", "12345678-01"),
    ):
        monkeypatch.setenv(name, value)
    document = kis_bot()

    client = kis_client(document, config_root=tmp_path)

    assert client.rate_limiter.max_calls == REFERENCE_CALLS_PER_SECOND == 2
    assert client._auth._token_cache_path == token_cache_path(tmp_path / "runtime")
    # It reads history and dividends: the account is not one of its keys.
    assert client.public_only


def test_a_paper_bot_refreshes_with_the_app_keys_alone(tmp_path, monkeypatch):
    from ohlryn.application.reference.broker import kis_client

    monkeypatch.setenv("KIS_APP_KEY", "key")
    monkeypatch.setenv("KIS_APP_SECRET", "secret")
    document = kis_bot()
    document["venue"]["credentials"] = {
        "app_key_env": "KIS_APP_KEY",
        "app_secret_env": "KIS_APP_SECRET",
    }
    document["venue"]["paper"] = {}
    document["runtime"]["orders"] = "enabled"

    assert kis_client(document, config_root=tmp_path).public_only


def test_a_dividend_file_that_changes_changes_the_history_fingerprint(tmp_path):
    from ohlryn.application.reference.producer import _history_fingerprint

    client = FakeKis()
    import asyncio

    from ohlryn.application.reference.broker import refresh_history

    asyncio.run(
        refresh_history(
            client, data_dir=tmp_path, exchange="us", daily=["SPY"], dividends=["SPY"], moment=AS_OF
        )
    )

    def fingerprint():
        return _history_fingerprint(
            ["SPY"],
            ["1d"],
            [],
            data_dir=tmp_path,
            venue="us",
            through=AS_OF,
            equity=True,
            dividends=("SPY",),
        )

    before = fingerprint()
    path = resolve_dividend_file("SPY", data_dir=tmp_path, exchange="us")
    frame = read_dividends(path)
    frame.loc[0, "amount"] = 2.0
    frame.to_parquet(path, index=False)

    assert fingerprint() != before


# --- a bot that names its sources ------------------------------------------------------


def _layered_bot() -> dict:
    document = kis_bot()
    document["data"] = {
        "exchange": "us",
        "sources": {"bars": "eodhd", "splits": "eodhd", "dividends": "eodhd"},
    }
    return document


def _vendor(
    tmp_path,
    monkeypatch,
    *,
    fails: bool = False,
    ledger: bool = True,
    days: tuple[str, ...] = ("2026-07-16", "2026-07-17"),
    ex_date: str = "2026-07-20",
) -> list[str]:
    """EODHD one session behind the broker: it has not published 2026-07-20 yet.

    The broker's adjusted closes move between 07-17 and 07-20 (a dividend ex
    07-20); with ``ledger`` the vendor's ledger states a dividend ex ``ex_date``.
    """

    from ohlryn.acquisition.equity_sources import (
        EquitySourceError,
        EquityUpdate,
        empty_dividends,
        empty_splits,
    )

    asked: list[str] = []

    def prepare(symbol, *, data_dir, key, full, now=None, second_opinion=None):
        asked.append(symbol)
        assert key.value == "e-key"
        if fails:
            raise EquitySourceError(f"{symbol}: the vendor refused")
        closes = [500.30 - index * 0.8 for index in range(len(days))]
        bars = pd.DataFrame(
            {
                "date": pd.to_datetime(list(days), utc=True),
                "open": closes,
                "high": [close + 1 for close in closes],
                "low": [close - 1 for close in closes],
                "close": closes,
                "volume": [1.0] * len(days),
                "adjusted_close": closes,
            }
        )
        dividends = empty_dividends()
        if ledger:
            dividends = pd.DataFrame(
                {
                    "ex_date": pd.to_datetime([ex_date], utc=True),
                    "kind": ["regular"],
                    "amount": [4.995],
                    "currency": ["USD"],
                    "record_date": pd.to_datetime([ex_date], utc=True),
                    "pay_date": pd.to_datetime(["2026-08-31"], utc=True),
                    "announced_date": pd.to_datetime(["2026-06-01"], utc=True),
                    "confirmed": [True],
                    "withdrawn": [False],
                    "observed_at": pd.to_datetime(["2026-06-02"], utc=True),
                }
            )
        return EquityUpdate("eodhd", "us", symbol, bars, empty_splits(), dividends)

    monkeypatch.setenv("EODHD_API_KEY", "e-key")
    monkeypatch.setattr("ohlryn.application.config_data._preparer", lambda source: prepare)
    return asked


def test_a_bot_naming_its_sources_refreshes_the_vendor_and_keeps_the_broker_in_its_layer(
    tmp_path, monkeypatch
):
    from ohlryn.data.equity_store import source_file

    asked = _vendor(tmp_path, monkeypatch)
    client = FakeKis()

    succeeded, stem = refresh(tmp_path, monkeypatch, client, _layered_bot())

    failure = stem.with_suffix(".failure.json")
    assert succeeded, failure.exists() and failure.read_text()
    assert asked == ["SPY"]
    data = tmp_path / "data"
    assert source_file(data, "eodhd", "us", "1d", "SPY").is_file()
    broker = pd.read_parquet(source_file(data, "kis", "us", "1d", "SPY"))
    assert "adjusted_close" not in broker.columns  # raw bars only
    assert source_file(data, "kis", "us", "dividends", "SPY").is_file()
    # The research layout is not written once sources are named.
    assert not resolve_daily_file("SPY", data_dir=data, exchange="us").exists()
    # The broker fills the session the vendor has not published yet.
    coverage = json.loads(stem.with_suffix(".ref.json").read_text())["coverage"]
    assert coverage["series"][0]["first_open"].startswith("2026-07-16")
    assert coverage["series"][0]["last_open"].startswith("2026-07-20")
    # The broker's adjusted closes are read only to check the sessions it fills.
    assert ("daily", "SPY", FIRST_SESSION, True) in client.asked


def test_a_signal_only_symbol_is_kept_like_a_traded_one(tmp_path, monkeypatch):
    """TLT is read as a signal and never traded: the vendor and the broker still keep it."""

    from ohlryn.data.equity_store import source_file

    asked = _vendor(tmp_path, monkeypatch)
    client = FakeKis()
    document = _layered_bot()
    document["strategies"][0]["signal_inputs"] = [
        {
            "kind": "candles",
            "exchange": "us",
            "source": "eodhd",
            "delivery": "closed",
            "timeframe": "1d",
            "calendar": "nyse_rth",
            "symbols": ["SPY", "TLT"],
        }
    ]

    succeeded, stem = refresh(tmp_path, monkeypatch, client, document)

    failure = stem.with_suffix(".failure.json")
    assert succeeded, failure.exists() and failure.read_text()
    assert sorted(asked) == ["SPY", "TLT"]
    data = tmp_path / "data"
    assert source_file(data, "eodhd", "us", "1d", "TLT").is_file()
    assert source_file(data, "kis", "us", "1d", "TLT").is_file()
    assert any(entry[:2] == ("daily", "TLT") for entry in client.asked)


def test_a_broker_bot_reading_signal_inputs_without_sources_fails_naming_them(
    tmp_path, monkeypatch
):
    """Nothing would keep them: refused where an operator sees it, not read ever staler."""

    asked = _vendor(tmp_path, monkeypatch)
    client = FakeKis()
    document = kis_bot()
    document["strategies"][0]["signal_inputs"] = [
        {
            "kind": "candles",
            "exchange": "us",
            "source": "eodhd",
            "delivery": "closed",
            "timeframe": "1d",
            "calendar": "nyse_rth",
            "symbols": ["TLT"],
        }
    ]

    succeeded, stem = refresh(tmp_path, monkeypatch, client, document)

    assert not succeeded
    reason = stem.with_suffix(".failure.json").read_text()
    assert "reads signal inputs (TLT)" in reason and "name data.sources" in reason
    assert asked == [] and client.asked == []


def test_a_broker_bot_without_sources_keeps_a_signal_input_it_trades(tmp_path, monkeypatch):
    """SPY is traded, so the broker keeps it; its signal view reads that layer."""

    document = kis_bot()
    document["strategies"][0]["signal_inputs"] = [
        {
            "kind": "candles",
            "exchange": "us",
            "source": "eodhd",
            "delivery": "closed",
            "timeframe": "1d",
            "calendar": "nyse_rth",
            "symbols": ["SPY"],
        }
    ]

    succeeded, stem = refresh(tmp_path, monkeypatch, FakeKis(), document)

    failure = stem.with_suffix(".failure.json")
    assert succeeded, failure.exists() and failure.read_text()
    from ohlryn.data.signal_inputs import StoredSignalCandles
    from ohlryn.signal_inputs import parse_signal_inputs

    (declared,) = parse_signal_inputs(document["strategies"][0]["signal_inputs"])
    assert not StoredSignalCandles(tmp_path / "data").read(declared, "SPY").empty


def test_the_sources_deploy_assembles_are_what_the_reference_refreshes(tmp_path, monkeypatch):
    """The data a deployed bot's reference reads is the assembled document's, not a fixture's."""

    from test_deploy_manifest_v2 import _kis_deployment, _with_data

    from ohlryn.application.live.bot_document import assemble_bot_document
    from ohlryn.application.live.deploy import load_deploy_manifest
    from ohlryn.data.equity_store import source_file

    deployment = tmp_path / "deployment"
    deployment.mkdir()
    path = _kis_deployment(deployment)
    for name in ("one.json", "two.json"):
        _with_data(deployment, name, sources=_layered_bot()["data"]["sources"])
    manifest = load_deploy_manifest(path)
    assembled = assemble_bot_document(manifest.bot("alpha_bot"), server=manifest.server("prod"))
    asked = _vendor(tmp_path, monkeypatch)
    document = kis_bot()
    document["data"] = assembled["data"]

    succeeded, stem = refresh(tmp_path, monkeypatch, FakeKis(), document)

    failure = stem.with_suffix(".failure.json")
    assert succeeded, failure.exists() and failure.read_text()
    assert asked == ["SPY"]
    assert source_file(tmp_path / "data", "eodhd", "us", "dividends", "SPY").is_file()


def test_a_broker_session_past_an_action_the_vendor_ledger_lacks_fails_the_refresh(
    tmp_path, monkeypatch
):
    _vendor(tmp_path, monkeypatch, ledger=False)

    succeeded, stem = refresh(tmp_path, monkeypatch, FakeKis(), _layered_bot())

    assert not succeeded
    assert "no main source's ledger holds yet" in stem.with_suffix(".failure.json").read_text()


def test_a_first_vendor_refresh_that_fails_fails_the_reference_before_the_broker_is_asked(
    tmp_path, monkeypatch
):
    """With no vendor history the broker would lay down its whole history unadjusted."""

    _vendor(tmp_path, monkeypatch, fails=True)
    client = FakeKis()

    succeeded, stem = refresh(tmp_path, monkeypatch, client, _layered_bot())

    assert not succeeded
    assert "vendor refresh failed" in stem.with_suffix(".failure.json").read_text()
    assert client.asked == []
    assert not (tmp_path / "data" / "eodhd").exists()


def _again(stem, *names):
    """Clear what makes the next refresh in this slot a skip: as after a failed one."""

    for name in names:
        stem.with_suffix(name).unlink(missing_ok=True)


def test_a_vendor_refresh_that_fails_after_one_succeeded_lets_the_broker_fill_and_says_so(
    tmp_path, monkeypatch
):
    from ohlryn.data.equity_store import source_file

    _vendor(tmp_path, monkeypatch)
    succeeded, stem = refresh(tmp_path, monkeypatch, FakeKis(), _layered_bot())
    assert succeeded
    _again(stem, ".ref.json", ".vendor.json")
    asked = _vendor(tmp_path, monkeypatch, fails=True)
    results: list = []

    succeeded, stem = refresh(tmp_path, monkeypatch, FakeKis(), _layered_bot(), results=results)

    failure = stem.with_suffix(".failure.json")
    assert succeeded, failure.exists() and failure.read_text()
    assert asked == ["SPY"]
    assert source_file(tmp_path / "data", "kis", "us", "1d", "SPY").is_file()
    (warning,) = results[-1].warnings
    assert "the vendor refused" in warning
    assert "filled from the vendor history already stored" in warning
    published = json.loads(stem.with_suffix(".ref.json").read_text())
    assert published["refresh"]["warnings"] == [warning]
    coverage = published["coverage"]
    assert coverage["series"][0]["last_open"].startswith("2026-07-20")


def test_a_failed_vendor_is_asked_again_only_an_hour_later(tmp_path, monkeypatch):
    from datetime import timedelta

    _vendor(tmp_path, monkeypatch)
    _succeeded, stem = refresh(tmp_path, monkeypatch, FakeKis(), _layered_bot())
    _again(stem, ".ref.json", ".vendor.json")
    asked = _vendor(tmp_path, monkeypatch, fails=True)
    refresh(tmp_path, monkeypatch, FakeKis(), _layered_bot())
    assert asked == ["SPY"]

    results: list = []
    _again(stem, ".ref.json")
    later = AS_OF + timedelta(minutes=15)
    succeeded, _stem = refresh(
        tmp_path, monkeypatch, FakeKis(), _layered_bot(), as_of=later, results=results
    )
    assert succeeded
    assert asked == ["SPY"]  # not asked again
    assert "not asked again before 2026-07-21T02:00:00+00:00" in results[-1].warnings[0]

    _again(stem, ".ref.json")
    refresh(tmp_path, monkeypatch, FakeKis(), _layered_bot(), as_of=AS_OF + timedelta(hours=1))
    assert asked == ["SPY", "SPY"]


def test_a_vendor_that_answered_this_slot_is_not_asked_again_in_it(tmp_path, monkeypatch):
    asked = _vendor(tmp_path, monkeypatch)
    _succeeded, stem = refresh(tmp_path, monkeypatch, FakeKis(), _layered_bot())
    # As when the broker had not published the session yet and the timer retries.
    _again(stem, ".ref.json")

    succeeded, _stem = refresh(tmp_path, monkeypatch, FakeKis(), _layered_bot())

    assert succeeded
    assert asked == ["SPY"]


def test_a_vendor_is_asked_again_in_the_next_slot(tmp_path, monkeypatch):
    from datetime import timedelta

    asked = _vendor(tmp_path, monkeypatch)
    refresh(tmp_path, monkeypatch, FakeKis(), _layered_bot())

    refresh(tmp_path, monkeypatch, FakeKis(), _layered_bot(), as_of=AS_OF + timedelta(days=1))

    assert asked == ["SPY", "SPY"]


def test_a_refusal_awaiting_the_vendors_ledger_asks_the_vendor_on_the_retry(tmp_path, monkeypatch):
    from datetime import timedelta

    _vendor(tmp_path, monkeypatch, ledger=False)
    succeeded, stem = refresh(tmp_path, monkeypatch, FakeKis(), _layered_bot())
    assert not succeeded
    # The vendor states the dividend; the timer's next tick still waits out the pause.
    asked = _vendor(tmp_path, monkeypatch)
    succeeded, stem = refresh(
        tmp_path, monkeypatch, FakeKis(), _layered_bot(), as_of=AS_OF + timedelta(minutes=15)
    )
    assert not succeeded
    assert asked == []

    succeeded, stem = refresh(
        tmp_path, monkeypatch, FakeKis(), _layered_bot(), as_of=AS_OF + timedelta(hours=1)
    )

    failure = stem.with_suffix(".failure.json")
    assert succeeded, failure.exists() and failure.read_text()
    assert asked == ["SPY"]


def test_a_ledgered_action_does_not_account_for_another_the_broker_priced(tmp_path, monkeypatch):
    """The broker's factor steps on 07-20; a dividend ex 07-17 is a different action."""

    _vendor(tmp_path, monkeypatch, days=("2026-07-16",), ex_date="2026-07-17")

    succeeded, stem = refresh(tmp_path, monkeypatch, FakeKis(), _layered_bot())

    assert not succeeded
    assert "between 2026-07-17 and 2026-07-20" in stem.with_suffix(".failure.json").read_text()


def test_a_vendor_history_too_far_behind_fails_rather_than_being_filled(tmp_path, monkeypatch):
    days = ("2026-07-09", "2026-07-10")
    _vendor(tmp_path, monkeypatch, days=days)
    _succeeded, stem = refresh(tmp_path, monkeypatch, FakeKis(), _layered_bot())
    _again(stem, ".ref.json", ".vendor.json")
    _vendor(tmp_path, monkeypatch, fails=True, days=days)

    succeeded, stem = refresh(tmp_path, monkeypatch, FakeKis(), _layered_bot())

    assert not succeeded
    reason = stem.with_suffix(".failure.json").read_text()
    assert "more than 5 sessions before 2026-07-20 for SPY (6)" in reason


@pytest.mark.parametrize("named", [False, True])
def test_a_declared_macro_series_is_refreshed_with_or_without_sources(tmp_path, monkeypatch, named):
    from ohlryn.acquisition.macro import macro_destination
    from ohlryn.data.macro import MacroSeries

    asked: list[str] = []

    def fetch(series, *, key, start):
        asked.append(series.code)
        assert key.value == "f-key"
        day = pd.to_datetime(["2026-06-01"], utc=True)
        return pd.DataFrame(
            {"date": day, "value": [4.1], "released_date": day, "release_attested": [True]}
        )

    monkeypatch.setenv("FRED_API_KEY", "f-key")
    monkeypatch.setattr("ohlryn.application.config_data._fetch_fred", fetch)
    document = kis_bot()
    if named:
        document["strategies"][0]["signal_inputs"] = [
            {"id": "jobs", "kind": "series", "source": "fred", "code": "UNRATE", "cadence": "1mo"}
        ]
    else:
        document["strategies"][0]["macro"] = ["FRED:UNRATE:1mo"]

    succeeded, stem = refresh(tmp_path, monkeypatch, FakeKis(), document)

    failure = stem.with_suffix(".failure.json")
    assert succeeded, failure.exists() and failure.read_text()
    assert asked == ["UNRATE"]
    assert macro_destination(
        MacroSeries("FRED", "UNRATE", "1mo"), data_dir=tmp_path / "data"
    ).is_file()


def test_a_macro_refresh_that_fails_fails_the_reference(tmp_path, monkeypatch):
    monkeypatch.delenv("FRED_API_KEY", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "nowhere"))
    document = kis_bot()
    document["strategies"][0]["macro"] = ["FRED:UNRATE:1mo"]
    client = FakeKis()

    succeeded, stem = refresh(tmp_path, monkeypatch, client, document)

    assert not succeeded
    assert "FRED_API_KEY" in stem.with_suffix(".failure.json").read_text()
    assert client.asked == []


@pytest.mark.parametrize("ledgered", [True, False])
def test_the_brokers_cent_rounding_on_a_cheap_stock_is_not_a_corporate_action(tmp_path, ledgered):
    """A $10 close rounded to the cent moves the factor by ~5e-4; a dividend moves it by more."""

    from ohlryn.acquisition.equity_sources import empty_splits
    from ohlryn.application.reference.broker import (
        UnledgeredActionError,
        _refuse_unledgered_action,
    )
    from ohlryn.data.equity_store import DataSources, source_file

    sessions = ["2026-07-13", "2026-07-14", "2026-07-15", "2026-07-16", "2026-07-17"]
    traded = [10.00, 10.07, 9.93, 10.11, 10.02]
    # Ex 07-17 at 0.10 a share: every earlier close is adjusted by 0.99, to the cent.
    adjusted = [round(close * 0.99, 2) for close in traded[:-1]] + [traded[-1]]
    raw = [
        {"date": datetime.fromisoformat(f"{d}T00:00:00+00:00"), "close": c}
        for d, c in zip(sessions, traded, strict=True)
    ]
    adj = [{"date": bar["date"], "close": c} for bar, c in zip(raw, adjusted, strict=True)]
    data = tmp_path / "data"
    for kind, frame in (
        ("splits", empty_splits()),
        (
            "dividends",
            pd.DataFrame(
                {
                    "ex_date": pd.to_datetime(
                        ["2026-07-17" if ledgered else "2026-06-17"], utc=True
                    ),
                    "kind": ["regular"],
                    "amount": [0.10],
                    "currency": ["USD"],
                    "observed_at": pd.to_datetime(["2026-06-02"], utc=True),
                }
            ),
        ),
    ):
        path = source_file(data, "eodhd", "us", kind, "LOW")
        path.parent.mkdir(parents=True, exist_ok=True)
        frame.to_parquet(path, index=False)
    sources = DataSources({"bars": "eodhd", "splits": "eodhd", "dividends": "eodhd"})

    def check():
        _refuse_unledgered_action(
            "LOW", raw, adj, date(2026, 7, 13), data_dir=data, exchange="us", sources=sources
        )

    if ledgered:
        check()
    else:
        with pytest.raises(UnledgeredActionError, match="between 2026-07-16 and 2026-07-17"):
            check()


class _AdjustedKis:
    """KIS answering its adjusted daily closes, or failing to."""

    def __init__(self, closes: dict, traded: dict | None = None, *, fails: bool = False) -> None:
        self.closes, self.traded, self.fails = closes, traded or {}, fails
        self.asked: list[tuple] = []
        self.closed = False

    async def initialize(self) -> None:
        return None

    async def close(self) -> None:
        self.closed = True

    async def fetch_daily_history(self, symbol, *, since, adjusted):
        self.asked.append((symbol, since, adjusted))
        if self.fails:
            raise RuntimeError("EGW00201")
        closes = self.closes if adjusted else self.traded
        return [{"date": day, "close": close} for day, close in closes.items() if day >= since]


def test_kis_is_asked_from_the_disputed_session_and_sides_with_a_rebuild_it_matches(
    tmp_path,
) -> None:
    """EODHD left out the 11/02 distribution; KIS's adjusted closes (MODP=1) took it."""

    import pandas as pd

    from ohlryn.application.reference.broker import kis_second_opinion

    days = pd.to_datetime(["2026-10-29", "2026-10-30", "2026-11-02", "2026-11-03"], utc=True)
    rebuilt = pd.Series([103.82, 103.87, 103.71, 103.72], index=days)
    eodhd = pd.Series([104.22, 104.27, 103.71, 103.72], index=days)
    traded = eodhd
    agreeing = _AdjustedKis(
        dict(zip(days, rebuilt, strict=True)), dict(zip(days, traded, strict=True))
    )
    failing = _AdjustedKis({}, fails=True)

    def asked(client):
        return kis_second_opinion({}, config_root=tmp_path, client_factory=lambda *_a, **_k: client)

    assert asked(agreeing)("LQD", traded, rebuilt, eodhd) == "KIS"
    since = days[0].to_pydatetime()
    assert agreeing.asked == [("LQD", since, False), ("LQD", since, True)] and agreeing.closed
    # A KIS that cannot be read settles nothing: the read stays refused.
    assert asked(failing)("LQD", traded, rebuilt, eodhd) is None


def test_a_kis_bots_vendor_refresh_asks_kis_and_keeps_what_it_settled(tmp_path, monkeypatch):
    """EODHD's column disagrees with the ledger; KIS settles it and the refresh goes on."""

    from dataclasses import replace

    from ohlryn.acquisition.eodhd import SOURCES_DISAGREE
    from ohlryn.application import config_data
    from ohlryn.application.reference import producer

    _vendor(tmp_path, monkeypatch)
    answered = config_data._preparer("eodhd")
    asked_kis: list[str] = []

    def kis_opinion(document, *, config_root):
        def opinion(symbol, traded, rebuilt, vendor):
            asked_kis.append(symbol)
            return "KIS"

        return opinion

    def disagreeing(symbol, *, second_opinion=None, **options):
        update = answered(symbol, **options)
        sided = second_opinion(symbol, None, None, None)
        note = f"{SOURCES_DISAGREE}: EODHD's adjusted close differs; {sided} sides with the rebuild"
        return replace(update, notes=(note,))

    monkeypatch.setattr(config_data, "_preparer", lambda source: disagreeing)
    monkeypatch.setattr(producer, "_BROKER_OPINIONS", {"kis": kis_opinion})

    succeeded, stem = refresh(tmp_path, monkeypatch, FakeKis(), _layered_bot())

    assert succeeded, stem.with_suffix(".failure.json").read_text()
    assert asked_kis == ["SPY"]
    (settled,) = json.loads(stem.with_suffix(".vendor.json").read_text())["disagreements"]
    assert "KIS sides with the rebuild" in settled


def test_a_named_kis_signal_is_refreshed_by_the_broker(tmp_path, monkeypatch):
    from ohlryn.data.signal_inputs import SignalData, StoredSignalCandles
    from ohlryn.strategy_data import strategy_data_requirements

    asked = _vendor(tmp_path, monkeypatch)
    client = FakeKis()
    document = _layered_bot()
    strategy = document["strategies"][0]
    strategy["signal_inputs"] = [
        {"id": "bond", "exchange": "us", "source": "kis", "symbol": "TLT", "timeframe": "1d"}
    ]
    succeeded, stem = refresh(tmp_path, monkeypatch, client, document)
    assert succeeded, stem.with_suffix(".failure.json").read_text()
    assert "TLT" not in asked
    req = strategy_data_requirements(strategy)
    view = SignalData(req.signal_inputs, StoredSignalCandles(tmp_path / "data"), lambda: AS_OF)
    assert view.candles("bond")["bond"].index[-1].date().isoformat() == "2026-07-20"
