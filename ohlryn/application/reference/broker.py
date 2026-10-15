"""Reference history a broker keeps current, signed with the bot's own key.

A broker such as KIS publishes no public, unauthenticated history, so its
bot's reference refresh reads it with the credentials and token the bot itself
uses: one key, one token, and a slice of the account's request budget small
enough to leave the trading process the rest.

What is kept, and where, is `ohlryn.acquisition.equity`'s: the daily bars as
traded with ``adjusted_close`` rebuilt from the broker's own adjustment, and
the cash dividends. This module only decides what to ask and when a read is
complete enough to publish a reference from.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Final

import pandas as pd

from ohlryn.acquisition.equity import (
    AnnouncedDividend,
    ConfirmedDividend,
    EquityHistoryError,
    atomic_write_parquet,
    merge_dividends,
    read_daily,
    read_dividends,
    rebuild_daily,
    resolve_daily_file,
    resolve_dividend_file,
)
from ohlryn.calendar import CalendarId, get_calendar, session_bounds

#: The share of an account's per-second budget a refresh takes. The bot
#: sharing the key keeps the rest (19 a second on a live account).
REFERENCE_CALLS_PER_SECOND: Final = 2
#: How long after a session closes its daily bar is expected to be published.
#: Before then the previous session is the newest one owed.
DAILY_PUBLICATION_GRACE: Final = timedelta(hours=1)
#: How far back dividends are read on every refresh: a trailing year with a
#: quarter's room, since a dividend may be stated only around its payment.
DIVIDEND_LOOKBACK: Final = timedelta(days=450)
#: Where history begins for a symbol the research store does not hold.
FIRST_SESSION: Final = datetime(2017, 1, 1, tzinfo=UTC)
#: Before T+1 settlement a dividend's record date was not its ex-date.
_T_PLUS_ONE: Final = date(2024, 5, 28)


@dataclass(frozen=True, slots=True)
class DailyCoverage:
    symbol: str
    first_open: datetime
    last_open: datetime


@dataclass(frozen=True, slots=True)
class DividendCoverage:
    symbol: str
    confirmed: int
    pending: int
    latest_ex_date: str | None
    digest: str


def last_owed_session(moment: datetime) -> date:
    """The newest NYSE session whose daily bar should be published by ``moment``."""

    calendar = get_calendar(CalendarId.NYSE_RTH.value)
    day = moment.astimezone(UTC).date()
    for _ in range(15):
        bounds = session_bounds(calendar, day)
        if bounds is not None and bounds.closes_at + DAILY_PUBLICATION_GRACE <= moment:
            return day
        day -= timedelta(days=1)
    raise EquityHistoryError(f"no NYSE session closed in the fortnight before {moment}")


async def refresh_history(
    client: Any,
    *,
    data_dir: Path,
    exchange: str,
    daily: Sequence[str],
    dividends: Sequence[str],
    moment: datetime,
) -> tuple[dict[str, DailyCoverage], dict[str, DividendCoverage]]:
    """Bring every named symbol's daily file and dividend file up to ``moment``.

    Each file is written only once its read is whole; a symbol whose newest
    owed session the broker has not published yet fails the refresh, and the
    previous reference stands.
    """

    owed = last_owed_session(moment)
    covered: dict[str, DailyCoverage] = {}
    for symbol in daily:
        path = resolve_daily_file(symbol, data_dir=data_dir, exchange=exchange)
        stored = read_daily(path)
        research = stored.loc[stored["source"] != "kis"] if "source" in stored.columns else stored
        since = research["date"].max().to_pydatetime() if not research.empty else FIRST_SESSION
        # Nothing newer than the owed session is kept: a bar read while its
        # session trades, or before its close has settled, is a price that is
        # still moving, and a reference built on it would be published wrong.
        raw = [
            bar
            for bar in await client.fetch_daily_history(symbol, since=since, adjusted=False)
            if _session_of(bar) <= owed
        ]
        adjusted = [
            bar
            for bar in await client.fetch_daily_history(symbol, since=since, adjusted=True)
            if _session_of(bar) <= owed
        ]
        rebuilt = rebuild_daily(stored, raw, adjusted)
        if rebuilt.empty:
            raise EquityHistoryError(f"{symbol} has no daily history")
        last = rebuilt["date"].max()
        if last.date() < owed:
            raise EquityHistoryError(
                f"{symbol}: the broker has not published the {owed} session yet "
                f"(newest is {last.date()})"
            )
        if not stored.equals(rebuilt):
            atomic_write_parquet(rebuilt, path)
        covered[symbol] = DailyCoverage(
            symbol, rebuilt["date"].min().to_pydatetime(), last.to_pydatetime()
        )

    start = max(_T_PLUS_ONE, (moment - DIVIDEND_LOOKBACK).astimezone(UTC).date())
    end = moment.astimezone(UTC).date()
    paid: dict[str, DividendCoverage] = {}
    for symbol in dividends:
        confirmed = [
            ConfirmedDividend(item.kind, item.ex_date, item.amount, item.currency)
            for item in await client.fetch_dividends(symbol, start=start, end=end)
        ]
        announced = [
            AnnouncedDividend(item.ex_date, item.record_date, item.pay_date, item.announced_date)
            for item in await client.fetch_dividend_announcements(symbol, start=start, end=end)
        ]
        path = resolve_dividend_file(symbol, data_dir=data_dir, exchange=exchange)
        stored = read_dividends(path)
        merged = merge_dividends(
            stored,
            confirmed=confirmed,
            announced=announced,
            window=(start, end),
            observed_at=moment,
        )
        if not stored.equals(merged):
            atomic_write_parquet(merged, path)
        paid[symbol] = _dividend_coverage(symbol, merged)
    return covered, paid


def _session_of(bar: Mapping[str, Any]) -> date:
    return bar["date"].astimezone(UTC).date()


def _dividend_coverage(symbol: str, frame: pd.DataFrame) -> DividendCoverage:
    import hashlib

    pending = int((~frame["confirmed"]).sum()) if not frame.empty else 0
    latest = None if frame.empty else frame["ex_date"].max().date().isoformat()
    digest = hashlib.sha256(
        pd.util.hash_pandas_object(
            frame[["ex_date", "kind", "amount", "confirmed"]], index=False
        ).values.tobytes()
    ).hexdigest()
    return DividendCoverage(symbol, len(frame) - pending, pending, latest, digest)


def kis_client(document: Mapping[str, Any], *, config_root: Path) -> Any:
    """The bot's own KIS connector: its keys, its token, a slice of its budget."""

    from ohlryn.application.live.account import resolve_credentials
    from ohlryn.application.live.bot_config import read_runtime, read_venue
    from ohlryn.application.live.composition import token_cache_path
    from ohlryn.live.exchange.kis import KisUsStockClient

    venue = read_venue(document)
    runtime = read_runtime(document, config_root)
    credentials = resolve_credentials(venue.credential_envs)
    return KisUsStockClient(
        credentials["app_key"],
        credentials["app_secret"],
        credentials["account_no"],
        hts_id=credentials.get("hts_id"),
        testnet=venue.testnet,
        token_cache_path=token_cache_path(runtime.directory),
        calls_per_second=REFERENCE_CALLS_PER_SECOND,
    )


def refresh_broker_history(
    document: Mapping[str, Any],
    *,
    config_root: Path,
    data_dir: Path,
    exchange: str,
    daily: Sequence[str],
    dividends: Sequence[str],
    moment: datetime,
    client_factory: Callable[..., Any] | None = None,
) -> tuple[dict[str, DailyCoverage], dict[str, DividendCoverage]]:
    """One refresh of a KIS bot's history, from a synchronous producer."""

    client = (client_factory or kis_client)(document, config_root=config_root)

    async def run():
        await client.initialize()
        try:
            return await refresh_history(
                client,
                data_dir=data_dir,
                exchange=exchange,
                daily=daily,
                dividends=dividends,
                moment=moment,
            )
        finally:
            await client.close()

    return asyncio.run(run())


__all__ = [
    "DAILY_PUBLICATION_GRACE",
    "DIVIDEND_LOOKBACK",
    "REFERENCE_CALLS_PER_SECOND",
    "DailyCoverage",
    "DividendCoverage",
    "kis_client",
    "last_owed_session",
    "refresh_broker_history",
    "refresh_history",
]
