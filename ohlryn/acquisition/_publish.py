"""Mechanics both series stacks publish through.

The market and macro stacks are deliberately separate: their value contracts
differ, so neither validator can serve the other. Atomically replacing a file
and deciding where a refresh resumes are not value contracts. They were
duplicated verbatim, which meant a fix to either -- a different partial-file
scheme, a durability step, a correction to the backfill rule -- would reach one
stack and silently leave the other on the old behaviour.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pandas as pd

from ohlryn.acquisition.control import check_cancelled


def as_utc(value: datetime) -> datetime:
    """Read a moment as UTC, treating a naive one as already being UTC."""

    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def atomic_write_frame(canonical: pd.DataFrame, path: Path) -> None:
    """Publish an already-validated frame so no reader sees a partial file.

    The temporary name carries this process's pid and a fresh uuid, so two
    acquisitions racing on one path cannot write each other's partial, and the
    rename is what makes the new bytes visible all at once.
    """

    check_cancelled()
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(f"{path.name}.{os.getpid()}.{uuid4().hex}.partial")
    try:
        # The destination's suffix names the format: new data is written as
        # parquet, an older feather destination stays feather.
        if path.suffix == ".parquet":
            canonical.to_parquet(partial, index=False, compression="zstd")
        else:
            canonical.to_feather(partial)
        partial.replace(path)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise


def resume_point(
    stored: pd.DataFrame,
    requested_start: datetime,
    *,
    incremental: bool,
) -> datetime:
    """Choose between an explicit backfill and a cheap periodic refresh.

    A requested start before the first stored observation is ambiguous: it can
    mean "backfill this older window", or it can be the stable lower bound a
    scheduler supplies on every refresh. The caller must state which operation
    it is performing. Incremental acquisition trusts the already-published
    prefix and resumes at the latest observation; a backfill honours the older
    start and merges the overlap away.

    The resume point itself is re-fetched rather than skipped, because a source
    may have restated the observation it names since it was stored.
    """

    start = as_utc(requested_start)
    if stored.empty:
        return start
    first = stored["date"].min().to_pydatetime()
    latest = stored["date"].max().to_pydatetime()
    if not incremental and start < first:
        return start
    return max(start, latest)


__all__ = ["as_utc", "atomic_write_frame", "resume_point"]
