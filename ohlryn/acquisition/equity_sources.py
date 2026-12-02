"""Writing one source's layer of a US equity's history, whichever vendor it is.

The storage contract is ``ohlryn.data.equity_store``'s: a source keeps its own
raw bars, splits and dividends, and nothing it writes touches another source's
files. What every vendor adapter has in common is decided here once:

- **Bars continue.** An incremental refresh asks again for the last few stored
  sessions as well as the new ones. The vendor's answer replaces what was
  stored for those sessions -- a vendor corrects its recent bars -- and every
  session whose values changed is reported, not just taken.
- **Corporate actions are versioned.** A split or dividend the vendor states
  differently from every stored version of the same event becomes a new
  version with the moment it was observed; nothing stored is removed, so a
  correction keeps the value it corrected and a point-in-time read can tell
  them apart. An event a whole-history read no longer states gets a
  ``withdrawn`` version: a vendor that reclassifies a dividend -- the same
  payment under another kind -- would otherwise leave it in the ledger twice.
- **Adjustment is rebuilt and checked.** ``adjusted_close`` is written as the
  derived value the reader would rebuild from the ledger, and the rebuild is
  compared with the vendor's own adjusted close where the vendor states one. A
  disagreement beyond the vendor's rounding writes nothing: it means a split
  or a dividend is missing from the ledger, and an adjusted series built on it
  would be quietly wrong.
- **A symbol is published whole.** Its bars, splits and dividends are staged
  first and renamed into place only once all three are built, and a batch of
  symbols can be staged together the same way.
"""

from __future__ import annotations

import math
import os
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import numpy as np
import pandas as pd

from ohlryn.acquisition.control import check_cancelled
from ohlryn.acquisition.errors import AcquisitionError
from ohlryn.data.equity_store import DIVIDENDS, SPLITS, is_ticker, source_file

BAR_COLUMNS = ("date", "open", "high", "low", "close", "volume", "adjusted_close")
SPLIT_COLUMNS = ("ex_date", "ratio", "withdrawn", "observed_at")
DIVIDEND_COLUMNS = (
    "ex_date",
    "kind",
    "amount",
    "currency",
    "record_date",
    "pay_date",
    "announced_date",
    "confirmed",
    "withdrawn",
    "observed_at",
)
_DATE_COLUMNS = ("ex_date", "record_date", "pay_date", "announced_date", "observed_at")
#: How many stored sessions an incremental refresh asks for again.
OVERLAP_SESSIONS = 5


class EquitySourceError(AcquisitionError):
    """A vendor's answer cannot be written as this symbol's layer."""


class AdjustmentMismatch(EquitySourceError):
    """The vendor's adjusted close is not what its own splits and dividends rebuild.

    ``gap`` is the largest relative difference, on ``day``; ``allowed`` the
    tolerance it exceeded. Said apart from other refusals so that a person can
    be shown the number and decide whether to take the read anyway.
    """

    def __init__(self, message: str, *, gap: float, allowed: float, day: str) -> None:
        super().__init__(message)
        self.gap, self.allowed, self.day = gap, allowed, day


#: How long after a session closes its daily bar is expected to be published.
DAILY_PUBLICATION_GRACE = timedelta(hours=1)


def last_closed_session(moment: datetime) -> date:
    """The newest NYSE session whose daily bar should be published by ``moment``.

    A bar read while its session trades, or before its close settles, is a
    price still moving; nothing newer than this is asked for or kept.
    """

    from ohlryn.calendar import CalendarId, get_calendar, session_bounds

    calendar = get_calendar(CalendarId.NYSE_RTH.value)
    day = moment.astimezone(UTC).date()
    for _ in range(15):
        bounds = session_bounds(calendar, day)
        if bounds is not None and bounds.closes_at + DAILY_PUBLICATION_GRACE <= moment:
            return day
        day -= timedelta(days=1)
    raise EquitySourceError(f"no NYSE session closed in the fortnight before {moment}")


def require_symbol(symbol: object) -> str:
    """A ticker as the store files it, the same spelling every reader asks for."""

    if not isinstance(symbol, str) or not is_ticker(symbol) or symbol != symbol.upper():
        raise EquitySourceError(f"{symbol!r} is not a ticker as the store files it, such as 'SPY'")
    return symbol


@dataclass(frozen=True)
class EquityUpdate:
    """One symbol's new layer from one source, built and checked, not yet written.

    ``bars`` are the daily bars, None for a source or a refresh that states only
    corporate actions; ``intraday`` holds bars of shorter timeframes by timeframe.
    """

    source: str
    market: str
    symbol: str
    bars: pd.DataFrame | None
    splits: pd.DataFrame
    dividends: pd.DataFrame
    notes: tuple[str, ...] = ()
    checked_rows: int = 0
    worst_adjustment_gap: float = 0.0
    intraday: Mapping[str, pd.DataFrame] = field(default_factory=dict)

    def files(self, data_dir: Path) -> list[tuple[Path, pd.DataFrame]]:
        """Where each part goes, the ledger before the bars it adjusts."""

        def path(segment: str) -> Path:
            return source_file(data_dir, self.source, self.market, segment, self.symbol)

        parts = [(path(SPLITS), self.splits), (path(DIVIDENDS), self.dividends)]
        if self.bars is not None:
            parts.append((path("1d"), self.bars))
        parts.extend((path(timeframe), frame) for timeframe, frame in self.intraday.items())
        return parts


def _utc_day(values: Iterable[object]) -> pd.DatetimeIndex:
    stamps = pd.to_datetime(list(values), utc=True)
    return pd.DatetimeIndex(stamps).normalize().as_unit("ns")


def empty_bars() -> pd.DataFrame:
    frame = pd.DataFrame({column: pd.Series(dtype="float64") for column in BAR_COLUMNS})
    frame["date"] = pd.Series(dtype="datetime64[ns, UTC]")
    return frame


def empty_splits() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "ex_date": pd.Series(dtype="datetime64[ns, UTC]"),
            "ratio": pd.Series(dtype="float64"),
            "withdrawn": pd.Series(dtype="bool"),
            "observed_at": pd.Series(dtype="datetime64[ns, UTC]"),
        }
    )


def empty_dividends() -> pd.DataFrame:
    frame = pd.DataFrame({column: pd.Series(dtype="object") for column in DIVIDEND_COLUMNS})
    for column in _DATE_COLUMNS:
        frame[column] = pd.Series(dtype="datetime64[ns, UTC]")
    frame["amount"] = frame["amount"].astype("float64")
    frame["confirmed"] = frame["confirmed"].astype("bool")
    frame["withdrawn"] = frame["withdrawn"].astype("bool")
    return frame


def bars_frame(rows: Sequence[dict[str, object]], *, daily: bool = True) -> pd.DataFrame:
    """Vendor bars as raw OHLCV: a day's stamped at its session's UTC midnight,
    a shorter bar's at the UTC instant it opened.

    Each row may carry ``vendor_adjusted_close``, which is kept only for the
    check against the rebuilt adjustment and never written.
    """

    if not rows:
        return empty_bars()
    frame = pd.DataFrame(list(rows))
    if daily:
        frame["date"] = _utc_day(frame["date"])
    else:
        frame["date"] = pd.DatetimeIndex(pd.to_datetime(list(frame["date"]), utc=True)).as_unit(
            "ns"
        )
    for column in ("open", "high", "low", "close", "volume"):
        frame[column] = pd.to_numeric(frame[column], errors="coerce").astype("float64")
    if frame["date"].duplicated().any():
        raise EquitySourceError("the vendor stated two bars for one session")
    return frame.sort_values("date", kind="stable").reset_index(drop=True)


def actions_frame(rows: Sequence[dict[str, object]], columns: Sequence[str]) -> pd.DataFrame:
    """Vendor corporate actions in the stored columns, dates at UTC midnight."""

    base = empty_splits() if columns == SPLIT_COLUMNS else empty_dividends()
    if not rows:
        return base
    frame = pd.DataFrame(list(rows))
    if "withdrawn" not in frame.columns:
        frame["withdrawn"] = False
    for column in columns:
        if column not in frame.columns:
            frame[column] = None
    for column in _DATE_COLUMNS:
        if column in frame.columns:
            frame[column] = pd.to_datetime(frame[column], utc=True).astype("datetime64[ns, UTC]")
    for column in ("ratio", "amount"):
        if column in frame.columns:
            frame[column] = pd.to_numeric(frame[column], errors="coerce").astype("float64")
    for column in ("confirmed", "withdrawn"):
        if column in frame.columns:
            frame[column] = frame[column].astype("bool")
    for column in ("kind", "currency"):
        if column in frame.columns:
            frame[column] = frame[column].astype("object").where(frame[column].notna(), None)
    frame["ex_date"] = frame["ex_date"].dt.normalize()
    return frame[list(columns)].sort_values("ex_date", kind="stable").reset_index(drop=True)


def read_layer(path: Path, columns: Sequence[str]) -> pd.DataFrame | None:
    """A source's stored layer, or None when it has never been written."""

    if not path.is_file():
        return None
    try:
        frame = pd.read_parquet(path)
    except (OSError, ValueError) as exc:
        raise EquitySourceError(f"cannot read {path}: {exc}") from exc
    for column in _DATE_COLUMNS + ("date",):
        if column in frame.columns:
            frame[column] = pd.to_datetime(frame[column], utc=True).astype("datetime64[ns, UTC]")
    for column in ("kind", "currency"):
        if column in frame.columns:
            frame[column] = frame[column].astype("object").where(frame[column].notna(), None)
    if "withdrawn" in columns and "withdrawn" not in frame.columns:
        frame["withdrawn"] = False
    missing = [column for column in columns if column not in frame.columns]
    if missing:
        raise EquitySourceError(f"{path} has no {missing[0]} column")
    return frame


def incremental_start(
    stored: pd.DataFrame | None, overlap: int = OVERLAP_SESSIONS
) -> datetime | None:
    """The first session an incremental refresh asks for, or None for the whole history."""

    if stored is None or stored.empty:
        return None
    dates = stored["date"].sort_values()
    return dates.iloc[max(len(dates) - overlap, 0)].to_pydatetime()


def merge_bar_history(
    stored: pd.DataFrame | None,
    fetched: pd.DataFrame,
    *,
    replace: bool,
    keep_before: pd.Timestamp | None = None,
) -> tuple[pd.DataFrame, list[str]]:
    """The raw bars after one refresh, and what the refresh changed.

    ``replace`` takes the vendor's answer as the history it was asked for (a
    full refresh); otherwise the answer continues what was stored, its own
    sessions winning. ``keep_before`` bounds what a replace was asked for:
    stored bars before it were not asked for again and are kept as they are.
    """

    notes: list[str] = []
    raw = ["date", "open", "high", "low", "close", "volume"]
    if stored is None or stored.empty:
        return fetched[raw].copy(), notes
    previous = stored[raw]
    if replace:
        asked = previous if keep_before is None else previous.loc[previous["date"] >= keep_before]
        dropped = sorted(set(asked["date"]) - set(fetched["date"]))
        if dropped:
            notes.append(
                f"the vendor no longer states {len(dropped)} stored sessions "
                f"(first {pd.Timestamp(dropped[0]).date()}); a full refresh drops them"
            )
        # Before the window, and not restated by the answer either: a vendor
        # may count a window's first day differently from the store.
        kept = (
            previous.loc[
                (previous["date"] < keep_before) & ~previous["date"].isin(set(fetched["date"]))
            ]
            if keep_before is not None
            else None
        )
        base = (
            fetched[raw]
            if kept is None or kept.empty
            else pd.concat([kept, fetched[raw]], ignore_index=True)
        )
    else:
        window = previous.loc[previous["date"] >= fetched["date"].min(), "date"]
        dropped = sorted(set(window) - set(fetched["date"]))
        if dropped:
            notes.append(
                f"the vendor no longer states {len(dropped)} stored sessions it was asked for "
                f"again (first {pd.Timestamp(dropped[0]).date()}); they are kept as stored"
            )
        base = pd.concat(
            [previous.loc[~previous["date"].isin(set(fetched["date"]))], fetched[raw]],
            ignore_index=True,
        )
    shared = previous.merge(fetched[raw], on="date", suffixes=("_stored", ""))
    differs = np.zeros(len(shared), dtype=bool)
    for column in ("open", "high", "low", "close", "volume"):
        differs |= ~np.isclose(
            shared[f"{column}_stored"], shared[column], rtol=1e-12, atol=0, equal_nan=True
        )
    changed = shared.loc[differs]
    if not changed.empty:
        notes.append(
            f"the vendor restated {len(changed)} stored sessions "
            f"(first {pd.Timestamp(changed['date'].min()).date()}); the restated values are kept"
        )
    merged = base.sort_values("date", kind="stable").reset_index(drop=True)
    return merged, notes


def _same(left: object, right: object) -> bool:
    if isinstance(left, float) or isinstance(right, float):
        try:
            a, b = float(left), float(right)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return False
        return (math.isnan(a) and math.isnan(b)) or math.isclose(a, b, rel_tol=1e-12, abs_tol=0)
    if pd.isna(left) and pd.isna(right):  # type: ignore[call-overload]
        return True
    return bool(left == right)


def merge_action_versions(
    stored: pd.DataFrame | None,
    fetched: pd.DataFrame,
    *,
    keys: Sequence[str],
    observed_at: datetime,
    mentioned: Iterable[tuple[object, ...]] = (),
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Every stored version, plus each fetched event the stored ones do not already state.

    An event whose stated values match its latest stored version is not
    written again: its ``observed_at`` stays the moment it was first seen.
    Returns the versions and the ones new in this read. A read that states one
    event twice is refused: which of the two is the event cannot be told, and
    the reader would keep only one of them.

    The read is the vendor's whole history, so a stored event it no longer
    states is withdrawn with a version of its own. Only events from the read's
    earliest event on are: a read that starts later -- a plan that holds
    less history -- says nothing about what came before it. Events the vendor
    named without a usable value (``mentioned``) are not withdrawn either. A
    read that states nothing at all while events are stored withdraws nothing
    and is refused: an empty answer is as likely a failed one as a history
    that vanished.
    """

    now = pd.Timestamp(observed_at).tz_convert("UTC")
    duplicated = fetched.duplicated(list(keys), keep=False)
    if duplicated.any():
        first = fetched.loc[duplicated].iloc[0]
        what = "/".join(str(first[k]) for k in keys if k != "ex_date") or "events"
        raise EquitySourceError(
            f"the vendor states two {what} on {pd.Timestamp(first['ex_date']).date()}; "
            "one event per date and kind is stored"
        )
    columns = list(fetched.columns)
    values = [column for column in columns if column not in (*keys, "observed_at")]
    versions = (
        stored[columns].copy()
        if stored is not None and not stored.empty
        else fetched.iloc[0:0].copy()
    )
    latest = {
        tuple(row[k] for k in keys): row
        for row in versions.sort_values("observed_at", kind="stable").to_dict("records")
    }
    standing = {key: row for key, row in latest.items() if not bool(row.get("withdrawn", False))}
    mentioned = list(mentioned)
    if fetched.empty and not mentioned and standing:
        raise EquitySourceError(
            f"the vendor stated none of the {len(standing)} stored events; an empty answer "
            "withdraws nothing, so nothing is written"
        )
    fresh = []
    stated = set(mentioned)
    earliest = fetched["ex_date"].min() if not fetched.empty else None
    for row in fetched.to_dict("records"):
        key = tuple(row[k] for k in keys)
        stated.add(key)
        before = latest.get(key)
        if before is not None and all(_same(before[v], row[v]) for v in values):
            continue
        row["observed_at"] = now
        fresh.append(row)
    for key, row in sorted(standing.items(), key=lambda item: str(item[0])):
        if key not in stated and earliest is not None and row["ex_date"] >= earliest:
            fresh.append({**row, "withdrawn": True, "observed_at": now})
    if fresh:
        versions = pd.concat([versions, pd.DataFrame(fresh, columns=columns)], ignore_index=True)
    versions["observed_at"] = pd.to_datetime(versions["observed_at"], utc=True).astype(
        "datetime64[ns, UTC]"
    )
    ordered = versions.sort_values([*keys, "observed_at"], kind="stable").reset_index(drop=True)
    return ordered, pd.DataFrame(fresh, columns=columns)


def check_adjustment(
    rebuilt: pd.Series,
    vendor: pd.Series,
    *,
    tolerance: float,
    rounding: float,
    saturated_at: float | None = None,
) -> tuple[int, float]:
    """Compare a rebuilt adjusted close with the vendor's own, beyond its rounding.

    Returns the rows compared and the largest relative gap; refuses when that
    gap exceeds ``tolerance``. Rows the vendor clipped at ``saturated_at`` say
    nothing about the factor and are left out.
    """

    rebuilt = rebuilt.reindex(vendor.index)
    usable = vendor.notna() & rebuilt.notna() & (vendor > 0)
    if saturated_at is not None:
        usable &= vendor < saturated_at
    if not usable.any():
        return 0, 0.0
    mine = rebuilt[usable].to_numpy(dtype="float64")
    theirs = vendor[usable].to_numpy(dtype="float64")
    relative = np.maximum(np.abs(mine - theirs) - rounding, 0) / theirs
    worst = float(relative.max())
    if worst > tolerance:
        at = vendor[usable].index[int(np.argmax(relative))]
        raise AdjustmentMismatch(
            "the adjustment rebuilt from the splits and dividends differs from the vendor's "
            f"adjusted close by {worst:.4%} (allowed {tolerance:.4%}, on {_day_of(at)}); "
            "a split or dividend is missing or wrong, so nothing is written",
            gap=worst,
            allowed=tolerance,
            day=_day_of(at),
        )
    return int(usable.sum()), worst


def disputed_days(
    rebuilt: pd.Series, vendor: pd.Series, *, tolerance: float, rounding: float
) -> pd.Index:
    """The days a vendor's adjusted close sits beyond ``tolerance`` from the rebuild."""

    rebuilt = rebuilt.dropna()
    vendor = vendor.reindex(rebuilt.index)
    usable = vendor.notna() & (vendor > 0)
    gap = (np.abs(rebuilt[usable] - vendor[usable]) - rounding).clip(lower=0) / vendor[usable]
    return gap[gap > tolerance].index


def confirms_rebuild(
    rebuilt: pd.Series,
    vendor: pd.Series,
    raw: pd.Series,
    other_factor: pd.Series,
    *,
    tolerance: float,
    rounding: float,
) -> bool:
    """Whether a second source's adjustment sides with the rebuild where the vendor's does not.

    The adjusted close Ohlryn keeps is the one it rebuilds from the raw closes
    and the corporate-action ledger; a vendor's own adjusted column is only
    evidence about that ledger. A vendor that applies a dividend weeks late,
    or before its ex-date session has a bar, disagrees with a ledger that is
    right. ``other_factor`` -- another source's adjusted close over its own
    traded close, by session -- settles it when, on every session from the
    earliest the vendor disagrees on to the last the rebuild holds, it is
    stated, finite and within ``tolerance`` of the rebuild's own factor
    (``rebuilt / raw``). The factors themselves are compared, not prices each
    scaled by their own latest one: two sources early with the same dividend
    would scale it away. A session the other source leaves out, or states
    as nothing, settles nothing.
    """

    rebuilt = rebuilt.dropna()
    disputed = disputed_days(rebuilt, vendor, tolerance=tolerance, rounding=rounding)
    if not len(disputed):
        return True
    window = rebuilt.index[rebuilt.index >= min(disputed)]
    theirs = other_factor.reindex(window).to_numpy(dtype="float64")
    mine = (rebuilt[window] / raw.reindex(window)).to_numpy(dtype="float64")
    if not (np.isfinite(theirs).all() and np.isfinite(mine).all()) or (theirs <= 0).any():
        return False
    return bool((np.abs(mine / theirs - 1) <= tolerance).all())


def _day_of(label: object) -> str:
    try:
        return pd.Timestamp(label).date().isoformat()  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return str(label)


def _write_parquet(frame: pd.DataFrame, path: Path) -> None:
    frame.to_parquet(path, index=False, compression="zstd")


def publish_updates(
    updates: Sequence[EquityUpdate],
    data_dir: Path,
    *,
    extra: Sequence[tuple[Path, pd.DataFrame, Callable[[pd.DataFrame, Path], None]]] = (),
) -> list[Path]:
    """Write every update's files, and ``extra`` ones, all staged before any is renamed.

    Every file is built in full before the first rename, so a failure while
    building writes nothing. The renames themselves are one per file: a
    failure between two of them -- the disk itself refusing -- can leave the
    earlier ones in place, which no filesystem lets a set of files avoid.
    """

    staged: list[tuple[Path, Path]] = []
    items: list[tuple[Path, pd.DataFrame, Callable[[pd.DataFrame, Path], None]]] = [
        (path, frame, _write_parquet)
        for update in updates
        for path, frame in update.files(data_dir)
    ]
    items.extend(extra)
    try:
        for path, frame, write in items:
            check_cancelled()
            path.parent.mkdir(parents=True, exist_ok=True)
            partial = path.with_name(f"{path.name}.{os.getpid()}.{uuid4().hex}.partial")
            write(frame, partial)
            staged.append((partial, path))
    except BaseException:
        for partial, _path in staged:
            partial.unlink(missing_ok=True)
        raise
    for index, (partial, path) in enumerate(staged):
        try:
            partial.replace(path)
        except BaseException:
            for left, _path in staged[index:]:
                left.unlink(missing_ok=True)
            raise
    return [path for _partial, path in staged]


__all__ = [
    "BAR_COLUMNS",
    "DIVIDEND_COLUMNS",
    "OVERLAP_SESSIONS",
    "SPLIT_COLUMNS",
    "AdjustmentMismatch",
    "EquitySourceError",
    "EquityUpdate",
    "actions_frame",
    "bars_frame",
    "check_adjustment",
    "confirms_rebuild",
    "disputed_days",
    "empty_bars",
    "empty_dividends",
    "empty_splits",
    "incremental_start",
    "merge_action_versions",
    "merge_bar_history",
    "publish_updates",
    "read_layer",
    "require_symbol",
]
