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
import logging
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
from ohlryn.acquisition.equity_sources import DAILY_PUBLICATION_GRACE as _SHARED_GRACE
from ohlryn.data.equity_store import DataSources, bar_date_bounds, latest_versions, source_file

logger = logging.getLogger("ohlryn.reference")

#: The layer a broker's own history is kept in once a run names its sources.
BROKER_LAYER: Final = "kis"

#: The share of an account's per-second budget a refresh asks for. The KIS
#: connector holds it to the slice it sets aside for a process sharing the
#: bot's key (2 live, 1 paper), and the bot's own connector keeps the rest.
REFERENCE_CALLS_PER_SECOND: Final = 2
#: How long after a session closes its daily bar is expected to be published.
#: Before then the previous session is the newest one owed.
DAILY_PUBLICATION_GRACE: Final = _SHARED_GRACE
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

    from ohlryn.acquisition.equity_sources import EquitySourceError, last_closed_session

    try:
        return last_closed_session(moment)
    except EquitySourceError as exc:
        raise EquityHistoryError(str(exc)) from None


async def refresh_history(
    client: Any,
    *,
    data_dir: Path,
    exchange: str,
    daily: Sequence[str],
    dividends: Sequence[str],
    moment: datetime,
    sources: DataSources | None = None,
) -> tuple[dict[str, DailyCoverage], dict[str, DividendCoverage]]:
    """Bring every named symbol's daily file and dividend file up to ``moment``.

    Each file is written only once its read is whole; a symbol whose newest
    owed session the broker has not published yet fails the refresh, and the
    previous reference stands.

    A run that names its ``sources`` keeps the broker's history in a layer of
    its own (``kis/us/...``), raw bars only: the main sources' layers hold the
    research history and the ledger that adjusts it, and the broker fills only
    the sessions they do not have yet. Without sources the research file is
    continued as before.
    """

    owed = last_owed_session(moment)
    if sources is not None:
        covered = await _refresh_layered_daily(
            client, data_dir=data_dir, exchange=exchange, daily=daily, owed=owed, sources=sources
        )
    else:
        covered = await _refresh_research_daily(
            client, data_dir=data_dir, exchange=exchange, daily=daily, owed=owed
        )
    return covered, await _refresh_dividends(
        client,
        data_dir=data_dir,
        exchange=exchange,
        dividends=dividends,
        moment=moment,
        layered=sources is not None,
    )


async def _refresh_research_daily(
    client: Any, *, data_dir: Path, exchange: str, daily: Sequence[str], owed: date
) -> dict[str, DailyCoverage]:
    """Continue each symbol's research file with the broker's sessions (no sources named)."""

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

    return covered


async def _refresh_dividends(
    client: Any,
    *,
    data_dir: Path,
    exchange: str,
    dividends: Sequence[str],
    moment: datetime,
    layered: bool,
) -> dict[str, DividendCoverage]:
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
        path = (
            source_file(data_dir, BROKER_LAYER, exchange, "dividends", symbol)
            if layered
            else resolve_dividend_file(symbol, data_dir=data_dir, exchange=exchange)
        )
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
    return paid


async def _refresh_layered_daily(
    client: Any,
    *,
    data_dir: Path,
    exchange: str,
    daily: Sequence[str],
    owed: date,
    sources: DataSources,
) -> dict[str, DailyCoverage]:
    """Continue each symbol's broker layer and answer the coverage of its merged view.

    The broker's raw bars fill only the sessions after the main source's last
    one, and they are adjusted by the main source's ledger. A split or dividend
    the broker has already priced in over those sessions -- its own adjusted
    and traded closes stop agreeing -- that the main ledger does not hold yet
    would leave them unadjusted beside an adjusted history, so the refresh is
    refused until the main source states it.
    """

    from ohlryn.acquisition.equity_sources import (
        BAR_COLUMNS,
        bars_frame,
        incremental_start,
        merge_bar_history,
        read_layer,
    )

    covered: dict[str, DailyCoverage] = {}
    for symbol in daily:
        path = source_file(data_dir, BROKER_LAYER, exchange, "1d", symbol)
        stored = read_layer(path, BAR_COLUMNS[:-1])
        boundary = main_boundary(data_dir, exchange, symbol, sources)
        since = incremental_start(stored) or FIRST_SESSION
        if boundary is not None:
            since = min(since, datetime(boundary.year, boundary.month, boundary.day, tzinfo=UTC))
        raw = [
            bar
            for bar in await client.fetch_daily_history(symbol, since=since, adjusted=False)
            if _session_of(bar) <= owed
        ]
        if boundary is not None and any(_session_of(bar) > boundary for bar in raw):
            adjusted = await client.fetch_daily_history(symbol, since=since, adjusted=True)
            _refuse_unledgered_action(
                symbol,
                raw,
                adjusted,
                boundary,
                data_dir=data_dir,
                exchange=exchange,
                sources=sources,
            )
        fetched = bars_frame(
            [
                {key: bar[key] for key in ("date", "open", "high", "low", "close", "volume")}
                for bar in raw
            ]
        )
        if not fetched.empty:
            merged, _notes = merge_bar_history(stored, fetched, replace=False)
            if stored is None or not stored[list(merged.columns)].reset_index(drop=True).equals(
                merged
            ):
                atomic_write_parquet(merged, path)
        bounds = bar_date_bounds(data_dir, exchange, symbol, "1d", sources)
        if bounds is None:
            raise EquityHistoryError(f"{symbol} has no daily history in any source")
        first, last = bounds
        if last.date() < owed:
            raise EquityHistoryError(
                f"{symbol}: no source holds the {owed} session yet (newest is {last.date()})"
            )
        covered[symbol] = DailyCoverage(symbol, first, last)
    return covered


class UnledgeredActionError(EquityHistoryError):
    """The broker priced a split or dividend the main source's ledger does not hold yet."""


def sessions_after(boundary: date, owed: date) -> int:
    """How many NYSE sessions lie after ``boundary`` up to and including ``owed``."""

    from ohlryn.calendar import get_calendar, session_bounds

    calendar = get_calendar("nyse_rth")
    count, day = 0, boundary + timedelta(days=1)
    while day <= owed:
        count += session_bounds(calendar, day) is not None
        day += timedelta(days=1)
    return count


def main_boundary(data_dir: Path, exchange: str, symbol: str, sources: DataSources) -> date | None:
    """The last session the main bar source holds, or None when it holds none."""

    main = sources.main(symbol, "bars")
    if main is None or main == BROKER_LAYER:
        return None
    path = source_file(data_dir, main, exchange, "1d", symbol)
    if not path.is_file():
        return None
    dates = pd.to_datetime(pd.read_parquet(path, columns=["date"])["date"], utc=True)
    return None if dates.empty else dates.max().date()


def _refuse_unledgered_action(
    symbol: str,
    raw: Sequence[Mapping[str, Any]],
    adjusted: Sequence[Mapping[str, Any]],
    boundary: date,
    *,
    data_dir: Path,
    exchange: str,
    sources: DataSources,
) -> None:
    from ohlryn.data.equity_store import (
        DIVIDENDS,
        PENDING,
        SPLITS,
        latest_versions,
        read_action_view,
    )

    closes = {
        _session_of(bar): (float(bar["close"]), float(adj["close"]))
        for bar in raw
        for adj in adjusted
        if _session_of(adj) == _session_of(bar) and float(bar["close"]) > 0
    }
    factor = {session: adjusted / traded for session, (traded, adjusted) in closes.items()}
    if boundary not in factor:
        raise EquityHistoryError(
            f"{symbol}: the broker has no bar on the main source's last session {boundary}, "
            "so the sessions it fills cannot be checked for a corporate action"
        )
    sessions = sorted(session for session in factor if session >= boundary)
    # Each step of the factor is one action going ex on that session: it has
    # to be in the ledger between the session before and it. A ledgered action
    # elsewhere in the span does not account for this one.
    moved = [
        (before, session)
        for before, session in zip(sessions, sessions[1:], strict=False)
        if _stepped(closes[session], factor[before])
    ]
    if not moved:
        return
    ledgered: list[date] = []
    for kind in (SPLITS, DIVIDENDS):
        actions, _receipt = read_action_view(data_dir, exchange, symbol, kind, sources)
        current = latest_versions(actions)
        if kind == DIVIDENDS and not current.empty:
            current = current.loc[(current["kind"] != PENDING) & (current["amount"] > 0)]
        ledgered.extend(current["ex_date"].dt.date if not current.empty else [])
    for before, session in moved:
        if not any(before < day <= session for day in ledgered):
            raise UnledgeredActionError(
                f"{symbol}: the broker priced a corporate action between {before} and "
                f"{session} that no main source's ledger holds yet; the refresh waits for the "
                "main source to state it"
            )


#: The broker states closes to the cent, so the factor read from one close and
#: applied to another is off by up to about a cent either way: on a $10 stock
#: that is several times a relative 1e-4. Any real dividend or split moves the
#: adjusted close by more than both.
_CENT_TOLERANCE: Final = 0.015
_RELATIVE_TOLERANCE: Final = 1e-4


def _stepped(closes: tuple[float, float], factor_before: float) -> bool:
    """Whether a session's adjusted close leaves the factor of the session before it."""

    traded, adjusted = closes
    expected = traded * factor_before
    return abs(adjusted - expected) > max(_CENT_TOLERANCE, _RELATIVE_TOLERANCE * expected)


def _session_of(bar: Mapping[str, Any]) -> date:
    return bar["date"].astimezone(UTC).date()


def _dividend_coverage(symbol: str, frame: pd.DataFrame) -> DividendCoverage:
    import hashlib

    # The file keeps every version; what is held is each dividend's latest.
    frame = latest_versions(frame)
    pending = int((~frame["confirmed"]).sum()) if not frame.empty else 0
    latest = None if frame.empty else frame["ex_date"].max().date().isoformat()
    digest = hashlib.sha256(
        pd.util.hash_pandas_object(
            frame[["ex_date", "kind", "amount", "confirmed"]], index=False
        ).values.tobytes()
    ).hexdigest()
    return DividendCoverage(symbol, len(frame) - pending, pending, latest, digest)


def kis_client(document: Mapping[str, Any], *, config_root: Path) -> Any:
    """The bot's own KIS connector: its keys, its token, a slice of its budget.

    Built for the market alone, with no account number: a refresh reads
    history and dividends, and a connector that cannot name the account
    cannot reach an order or an account read. A paper bot's document names no
    account to begin with.
    """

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
    sources: DataSources | None = None,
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
                sources=sources,
            )
        finally:
            await client.close()

    return asyncio.run(run())


def kis_second_opinion(
    document: Mapping[str, Any],
    *,
    config_root: Path,
    client_factory: Callable[..., Any] | None = None,
) -> Callable[[str, pd.Series, pd.Series, pd.Series], str | None]:
    """KIS's own adjustment (``MODP=1`` over ``MODP=0``) as a word on a disputed rebuild.

    Read from the earliest disputed session on, only when asked, with the
    bot's keys and the reference's slice of their budget
    (:data:`REFERENCE_CALLS_PER_SECOND`) -- the same slice the broker's own
    refresh reads with after it. A client is built per check, but the slice's
    record of calls is the key's, so checks in a row and the refresh after them
    share one second's budget rather than each starting a fresh one. A read that fails,
    leaves a session out or states one as nothing settles nothing: the
    refresh then stays refused, as it was.
    """

    from ohlryn.acquisition.eodhd import DEFAULT_TOLERANCE, VENDOR_ADJUSTED_ROUNDING
    from ohlryn.acquisition.equity_sources import confirms_rebuild, disputed_days

    def opinion(
        symbol: str, traded: pd.Series, rebuilt: pd.Series, vendor: pd.Series
    ) -> str | None:
        disputed = disputed_days(
            rebuilt, vendor, tolerance=DEFAULT_TOLERANCE, rounding=VENDOR_ADJUSTED_ROUNDING
        )
        if not len(disputed):
            return None
        since = pd.Timestamp(min(disputed)).to_pydatetime()
        client = (client_factory or kis_client)(document, config_root=config_root)

        async def read() -> tuple[list[Mapping[str, Any]], list[Mapping[str, Any]]]:
            await client.initialize()
            try:
                plain = await client.fetch_daily_history(symbol, since=since, adjusted=False)
                adjusted = await client.fetch_daily_history(symbol, since=since, adjusted=True)
                return plain, adjusted
            finally:
                await client.close()

        try:
            plain, adjusted = asyncio.run(read())
        except Exception as exc:  # no word is a refusal, said in the journal
            logger.warning("KIS could not be asked about %s's adjustment: %s", symbol, exc)
            return None

        def closes(bars: Sequence[Mapping[str, Any]]) -> pd.Series:
            return pd.Series(
                {pd.Timestamp(bar["date"]): float(bar["close"]) for bar in bars}, dtype="float64"
            )

        factor = closes(adjusted) / closes(plain)
        agrees = confirms_rebuild(
            rebuilt,
            vendor,
            traded,
            factor,
            tolerance=DEFAULT_TOLERANCE,
            rounding=VENDOR_ADJUSTED_ROUNDING,
        )
        return "KIS" if agrees else None

    return opinion


__all__ = [
    "BROKER_LAYER",
    "DAILY_PUBLICATION_GRACE",
    "DIVIDEND_LOOKBACK",
    "REFERENCE_CALLS_PER_SECOND",
    "DailyCoverage",
    "DividendCoverage",
    "kis_client",
    "last_owed_session",
    "UnledgeredActionError",
    "main_boundary",
    "sessions_after",
    "kis_second_opinion",
    "refresh_broker_history",
    "refresh_history",
]
