"""US equity daily bars, splits and dividends from EODHD.

EODHD is a subscription vendor, so a key is required; it is read from
``EODHD_API_KEY`` (see ``ohlryn.acquisition.credentials``) and sent as the
``api_token`` query parameter, never spliced into a URL that the transfer
layer could name in an error.

Three endpoints build one symbol's layer under ``eodhd/us/``:

- ``eod/{SYMBOL}.US`` -- the daily bars, prices as traded, with the vendor's
  own ``adjusted_close``. Only the raw prices are kept; the vendor's adjusted
  close is what the rebuilt adjustment is checked against. EODHD states the
  volume already restated for later splits, and it is kept as stated.
- ``splits/{SYMBOL}.US`` -- each split as ``new/old`` shares.
- ``div/{SYMBOL}.US`` -- each cash dividend with its ex-date, declaration,
  record and payment dates. ``unadjustedValue`` is the amount as paid per share
  then, which is what the adjustment divides by the raw previous close;
  ``value`` is that amount restated for later splits and is not kept.

The bars are refreshed incrementally from the last few stored sessions; the
splits and dividends are asked for whole every time, which is one request each
and the only way a correction to an old event is seen.
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import pandas as pd

from ohlryn.acquisition.credentials import SourceKey
from ohlryn.acquisition.equity_sources import (
    BAR_COLUMNS,
    DIVIDEND_COLUMNS,
    SPLIT_COLUMNS,
    EquitySourceError,
    EquityUpdate,
    actions_frame,
    bars_frame,
    check_adjustment,
    incremental_start,
    last_closed_session,
    merge_action_versions,
    merge_bar_history,
    read_layer,
    require_symbol,
)
from ohlryn.acquisition.errors import AcquisitionError, HttpRefusal
from ohlryn.acquisition.transfer import RequestBudget, TransferPolicy, fetch, open_client
from ohlryn.data.equity_store import (
    DIVIDENDS,
    SPLITS,
    EquityStoreError,
    adjustment_factors,
    source_file,
)

SOURCE: Final = "eodhd"
EODHD_API: Final = "https://eodhd.com/api"
#: EODHD clips ``adjusted_close`` here; rows at or above it cannot check a factor.
VENDOR_ADJUSTED_CAP: Final = 999_999.0
#: EODHD rounds ``adjusted_close`` to four decimals, so half a unit is always allowed.
VENDOR_ADJUSTED_ROUNDING: Final = 0.00005
#: Monthly-dividend funds drift from the vendor by ~0.03% over two decades;
#: 0.05% still refuses a missed split or a missed dividend of 0.1% or more.
DEFAULT_TOLERANCE: Final = 5e-4
#: Where a note says EODHD's adjusted close was outvoted by another source.
SOURCES_DISAGREE: Final = "sources disagree"
#: Another source's word on a rebuild EODHD's adjusted close disagrees with:
#: given the symbol, the traded, rebuilt and EODHD's adjusted closes by date,
#: the name of a source whose own adjustment sides with the rebuild, or ``None``.
SecondOpinion = Callable[[str, pd.Series, pd.Series, pd.Series], str | None]
#: The exchange suffix EODHD files each market's tickers under.
_EXCHANGE_CODES: Final[Mapping[str, str]] = {"us": "US"}
#: Well under the plan's per-minute allowance, shared by every download here.
_BUDGET: Final = RequestBudget(500, 60.0, spacing=0.05)


def _code(symbol: str, market: str) -> str:
    try:
        return f"{symbol}.{_EXCHANGE_CODES[market]}"
    except KeyError:
        raise AcquisitionError(f"EODHD has no market {market!r} here; use one of us") from None


def fetch_eodhd(
    client: Any,
    endpoint: str,
    *,
    key: SourceKey,
    policy: TransferPolicy,
    params: Mapping[str, str] | None = None,
    budget: RequestBudget | None = _BUDGET,
) -> list[dict[str, Any]] | None:
    """One EODHD endpoint's JSON list, or None when it reports no such symbol."""

    query = {"fmt": "json", **(params or {}), "api_token": key.value}
    key.guard_logs()
    try:
        content = fetch(
            client, f"{EODHD_API}/{endpoint}", policy=policy, params=query, budget=budget
        )
    except HttpRefusal as exc:
        # The status says what to do next (401 a bad key, 402 the plan's
        # limit); the body may quote the request, so it is not kept.
        raise HttpRefusal(exc.status, key.redact(f"EODHD {endpoint}")) from None
    except AcquisitionError as exc:
        raise AcquisitionError(key.redact(str(exc))) from None
    if content is None:
        return None
    try:
        payload = json.loads(content)
    except ValueError as exc:
        raise AcquisitionError(f"EODHD {endpoint} answered with something other than JSON") from exc
    if not isinstance(payload, list):
        raise AcquisitionError(
            f"EODHD {endpoint} answered with {type(payload).__name__}, not a list"
        )
    return payload


def _split_ratio(text: object) -> float:
    """``"4.000000/1.000000"`` -> 4.0: new shares per old."""

    try:
        new, old = (float(part) for part in str(text).split("/"))
    except ValueError:
        raise EquitySourceError(f"EODHD split {text!r} is not new/old shares") from None
    if new <= 0 or old <= 0:
        raise EquitySourceError(f"EODHD split {text!r} is not new/old shares")
    return new / old


def _bars(rows: list[dict[str, Any]]) -> pd.DataFrame:
    frame = bars_frame(
        [
            {
                "date": row["date"],
                "open": row.get("open"),
                "high": row.get("high"),
                "low": row.get("low"),
                "close": row.get("close"),
                "volume": row.get("volume"),
                "vendor_adjusted_close": row.get("adjusted_close"),
            }
            for row in rows
        ]
    )
    if not frame.empty:
        frame["vendor_adjusted_close"] = pd.to_numeric(
            frame["vendor_adjusted_close"], errors="coerce"
        ).astype("float64")
    return frame


def _splits(rows: list[dict[str, Any]], observed_at: datetime) -> pd.DataFrame:
    return actions_frame(
        [
            {
                "ex_date": row["date"],
                "ratio": _split_ratio(row.get("split")),
                "observed_at": observed_at,
            }
            for row in rows
        ],
        SPLIT_COLUMNS,
    )


def _dividends(
    rows: list[dict[str, Any]], observed_at: datetime
) -> tuple[pd.DataFrame, list[str], list[tuple[object, ...]]]:
    """The dividends with an amount, notes on the others, and the events they name."""

    kept: list[dict[str, Any]] = []
    notes: list[str] = []
    mentioned: list[tuple[object, ...]] = []
    for row in rows:
        # Only the amount paid then; ``value`` is restated for later splits
        # and would divide a raw previous close by the wrong share count.
        amount = row.get("unadjustedValue")
        try:
            value = float(amount)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            value = 0.0
        period = str(row.get("period") or "")
        kind = "special" if period.casefold() == "special" else "regular"
        if not value > 0:
            notes.append(f"dividend of {row.get('date')} has no amount and is left out")
            mentioned.append((pd.Timestamp(row["date"], tz="UTC").normalize(), kind))
            continue
        kept.append(
            {
                "ex_date": row["date"],
                "kind": kind,
                "amount": value,
                "currency": row.get("currency"),
                "record_date": row.get("recordDate"),
                "pay_date": row.get("paymentDate"),
                "announced_date": row.get("declarationDate"),
                "confirmed": True,
                "observed_at": observed_at,
            }
        )
    return actions_frame(kept, DIVIDEND_COLUMNS), notes, mentioned


def prepare_eodhd_update(
    symbol: str,
    *,
    data_dir: Path,
    key: SourceKey,
    market: str = "us",
    full: bool = False,
    tolerance: float = DEFAULT_TOLERANCE,
    client: Any = None,
    policy: TransferPolicy | None = None,
    now: datetime | None = None,
    second_opinion: SecondOpinion | None = None,
) -> EquityUpdate:
    """Read, rebuild and check ``symbol``'s EODHD layer without writing it.

    Any failure is an ``EquitySourceError`` naming the symbol, so one bad
    symbol never takes a batch's other symbols down with it.
    """

    require_symbol(symbol)
    owned = client is None
    policy = policy or TransferPolicy()
    client = client or open_client(policy)
    try:
        return _prepare(
            symbol,
            data_dir=Path(data_dir),
            key=key,
            market=market,
            full=full,
            tolerance=tolerance,
            client=client,
            policy=policy,
            observed_at=(now or datetime.now(UTC)).astimezone(UTC),
            second_opinion=second_opinion,
        )
    except EquitySourceError:
        raise
    except (EquityStoreError, KeyError, TypeError, ValueError) as exc:
        raise EquitySourceError(f"EODHD {symbol}: {key.redact(str(exc))}") from None
    finally:
        if owned:
            client.close()


def _prepare(
    symbol: str,
    *,
    data_dir: Path,
    key: SourceKey,
    market: str,
    full: bool,
    tolerance: float,
    client: Any,
    policy: TransferPolicy,
    observed_at: datetime,
    second_opinion: SecondOpinion | None = None,
) -> EquityUpdate:
    code = _code(symbol, market)
    stored_bars = read_layer(source_file(data_dir, SOURCE, market, "1d", symbol), BAR_COLUMNS)
    stored_splits = read_layer(source_file(data_dir, SOURCE, market, SPLITS, symbol), SPLIT_COLUMNS)
    stored_dividends = read_layer(
        source_file(data_dir, SOURCE, market, DIVIDENDS, symbol), DIVIDEND_COLUMNS
    )
    since = None if full else incremental_start(stored_bars)

    def ask(endpoint: str, start: str = "1900-01-01") -> list[dict[str, Any]] | None:
        return fetch_eodhd(client, endpoint, key=key, policy=policy, params={"from": start})

    split_rows = ask(f"splits/{code}")
    dividend_rows = ask(f"div/{code}")
    fetched_dividends, notes, mentioned = _dividends(dividend_rows or [], observed_at)
    splits, new_splits = merge_action_versions(
        stored_splits,
        _splits(split_rows or [], observed_at),
        keys=("ex_date",),
        observed_at=observed_at,
    )
    dividends, new_dividends = merge_action_versions(
        stored_dividends,
        fetched_dividends,
        keys=("ex_date", "kind"),
        observed_at=observed_at,
        mentioned=mentioned,
    )
    fresh = [*new_splits["ex_date"], *new_dividends["ex_date"]]
    if fresh:
        notes.append(
            f"{len(new_splits)} split and {len(new_dividends)} dividend versions newly observed"
        )
    if since is not None and fresh and min(fresh) <= since:
        # The sessions asked for again are adjusted only by what came after
        # them, so they cannot check an action dated before them. Ask for the
        # whole history, and check the change against all of it.
        notes.append(
            f"a corporate action of {min(fresh).date()} changed, before the refreshed "
            "sessions; the whole history was fetched to check it"
        )
        since = None

    # Nothing past the newest session that has closed: a bar of one still
    # trading is a price that is still moving.
    through = last_closed_session(observed_at).isoformat()
    bars_rows = fetch_eodhd(
        client,
        f"eod/{code}",
        key=key,
        policy=policy,
        params={
            "from": since.date().isoformat() if since is not None else "1900-01-01",
            "to": through,
        },
    )
    if bars_rows is None:
        raise EquitySourceError(f"EODHD has no symbol {code}")
    fetched = _bars(bars_rows)
    if fetched.empty:
        raise EquitySourceError(
            f"EODHD stated no bars for {code}"
            + (f" from {since.date()}" if since is not None else "")
        )
    raw, bar_notes = merge_bar_history(stored_bars, fetched, replace=since is None)
    notes.extend(bar_notes)

    factors = adjustment_factors(raw["date"], raw["close"], splits, dividends)
    bars = raw.copy()
    bars["adjusted_close"] = bars["close"].to_numpy(dtype="float64") * factors
    vendor = fetched.set_index("date")["vendor_adjusted_close"]
    rebuilt = bars.set_index("date")["adjusted_close"].reindex(vendor.index)
    try:
        checked, worst = check_adjustment(
            rebuilt,
            vendor,
            tolerance=tolerance,
            rounding=VENDOR_ADJUSTED_ROUNDING,
            saturated_at=VENDOR_ADJUSTED_CAP,
        )
    except EquitySourceError as refused:
        # The rebuild is what is kept; EODHD's adjusted close is evidence
        # about the ledger. Another source siding with the rebuild says the
        # ledger is right and EODHD's column is late or early.
        traded = bars.set_index("date")["close"].reindex(vendor.index)
        sided = None if second_opinion is None else second_opinion(symbol, traded, rebuilt, vendor)
        if sided is None:
            raise
        checked, worst = check_adjustment(
            rebuilt,
            vendor,
            tolerance=math.inf,
            rounding=VENDOR_ADJUSTED_ROUNDING,
            saturated_at=VENDOR_ADJUSTED_CAP,
        )
        notes.append(
            f"{SOURCES_DISAGREE}: EODHD's adjusted close differs from the rebuild by "
            f"{worst:.4%}, beyond {tolerance:.4%} ({refused}); {sided} sides with the "
            "rebuild, which is what is written"
        )
    placeholders = int(
        (
            (fetched["open"] == fetched["close"])
            & (fetched["high"] == fetched["low"])
            & (fetched["volume"] == 0)
        ).sum()
    )
    if placeholders:
        notes.append(
            f"{placeholders} of the bars read have one price and no volume, as the vendor "
            "states them; they are kept and not repaired"
        )
    return EquityUpdate(
        SOURCE,
        market,
        symbol,
        bars[list(BAR_COLUMNS)].reset_index(drop=True),
        splits,
        dividends,
        tuple(notes),
        checked,
        worst,
    )


__all__ = [
    "DEFAULT_TOLERANCE",
    "SOURCES_DISAGREE",
    "SecondOpinion",
    "EODHD_API",
    "SOURCE",
    "VENDOR_ADJUSTED_CAP",
    "VENDOR_ADJUSTED_ROUNDING",
    "fetch_eodhd",
    "prepare_eodhd_update",
]
