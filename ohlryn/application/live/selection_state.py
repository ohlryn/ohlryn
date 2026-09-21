"""Durable observation of the last cross-sectional selection.

Orders, positions, and decision checkpoints have their own runtime owners.  This
document preserves only what the ranking pass concluded, so an operator can see
the same candidate set after the process that calculated it has restarted.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

from ohlryn.application.live.operator_observation import json_value
from ohlryn.models.trade import EntryCandidate, PositionSide

_VERSION = 1
_KEY_PREFIX = "live.selection.v1"


class SelectionStateError(ValueError):
    """A stored selection document cannot describe an engine selection."""


class SelectionStateStore(Protocol):
    async def get_kv(self, key: str) -> Any | None: ...

    async def set_kv(self, key: str, value: Any) -> None: ...


@dataclass(frozen=True)
class SelectionSnapshot:
    captured_at: datetime
    candidates: tuple[EntryCandidate, ...]
    selected_indices: frozenset[int]
    universe_snapshot_identity: str | None

    @property
    def selected(self) -> tuple[EntryCandidate, ...]:
        return tuple(
            candidate
            for index, candidate in enumerate(self.candidates)
            if index in self.selected_indices
        )


def selection_state_key(strategy_id: str) -> str:
    return f"{_KEY_PREFIX}:{strategy_id}"


async def load_selection(
    store: SelectionStateStore, *, strategy_id: str
) -> SelectionSnapshot | None:
    document = await store.get_kv(selection_state_key(strategy_id))
    if document is None:
        return None
    return _parse_snapshot(document, strategy_id=strategy_id)


async def save_selection(
    store: SelectionStateStore,
    *,
    strategy_id: str,
    captured_at: datetime,
    candidates: list[EntryCandidate],
    selected: list[EntryCandidate],
    universe_snapshot_identity: str | None,
) -> None:
    if captured_at.tzinfo is None or captured_at.utcoffset() is None:
        raise SelectionStateError("selection timestamp must have a timezone")
    selected_ids = {id(candidate) for candidate in selected}
    rows = [
        {
            "instrument_id": candidate.pair,
            "strategy_id": candidate.strategy_id,
            "side": "long" if candidate.side is PositionSide.LONG else "short",
            "entry_price": candidate.entry_price,
            "tag": candidate.tag,
            "ranking_data": json_value(candidate.ranking_data),
            "selected": id(candidate) in selected_ids,
        }
        for candidate in candidates
    ]
    await store.set_kv(
        selection_state_key(strategy_id),
        {
            "version": _VERSION,
            "strategy_id": strategy_id,
            "captured_at": captured_at.astimezone(UTC).isoformat(timespec="microseconds"),
            "universe_snapshot_identity": universe_snapshot_identity,
            "candidates": rows,
        },
    )


def _parse_snapshot(document: Any, *, strategy_id: str) -> SelectionSnapshot:
    if (
        not isinstance(document, dict)
        or document.get("version") != _VERSION
        or document.get("strategy_id") != strategy_id
    ):
        raise SelectionStateError("unsupported selection state")
    captured_at = _instant(document.get("captured_at"))
    identity = document.get("universe_snapshot_identity")
    if identity is not None and not isinstance(identity, str):
        raise SelectionStateError("selection universe identity must be a string or null")
    rows = document.get("candidates")
    if not isinstance(rows, list):
        raise SelectionStateError("selection candidates must be a list")

    candidates: list[EntryCandidate] = []
    selected_indices: set[int] = set()
    for index, row in enumerate(rows):
        candidate, selected = _parse_candidate(row, strategy_id=strategy_id)
        candidates.append(candidate)
        if selected:
            selected_indices.add(index)
    return SelectionSnapshot(
        captured_at=captured_at,
        candidates=tuple(candidates),
        selected_indices=frozenset(selected_indices),
        universe_snapshot_identity=identity,
    )


def _parse_candidate(row: Any, *, strategy_id: str) -> tuple[EntryCandidate, bool]:
    if not isinstance(row, dict) or row.get("strategy_id") != strategy_id:
        raise SelectionStateError("selection candidate has the wrong strategy")
    instrument_id = row.get("instrument_id")
    if not isinstance(instrument_id, str) or not instrument_id:
        raise SelectionStateError("selection candidate needs an instrument id")
    side_name = row.get("side")
    if side_name not in ("long", "short"):
        raise SelectionStateError("selection candidate has an invalid side")
    price = row.get("entry_price")
    if isinstance(price, bool) or not isinstance(price, (int, float)) or not math.isfinite(price):
        raise SelectionStateError("selection candidate has an invalid entry price")
    tag = row.get("tag")
    if tag is not None and not isinstance(tag, str):
        raise SelectionStateError("selection candidate tag must be a string or null")
    ranking_data = row.get("ranking_data")
    if ranking_data is not None and not isinstance(ranking_data, dict):
        raise SelectionStateError("selection candidate ranking data must be an object or null")
    selected = row.get("selected")
    if type(selected) is not bool:
        raise SelectionStateError("selection candidate selected flag must be boolean")
    return (
        EntryCandidate(
            pair=instrument_id,
            strategy_id=strategy_id,
            side=PositionSide.LONG if side_name == "long" else PositionSide.SHORT,
            entry_price=float(price),
            tag=tag,
            ranking_data=ranking_data,
        ),
        selected,
    )


def _instant(value: Any) -> datetime:
    if not isinstance(value, str):
        raise SelectionStateError("selection timestamp must be a string")
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise SelectionStateError("selection timestamp is invalid") from exc
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise SelectionStateError("selection timestamp must have a timezone")
    return moment.astimezone(UTC)
