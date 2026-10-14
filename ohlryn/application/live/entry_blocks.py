"""Periods in which no new exposure is entered: for the bot, an instrument, or a strategy.

Pausing stops a strategy deciding at all, local stop losses included, and the
safety latch stops the account taking exposure. Neither says "no new entries
from now until Friday 9:00, but keep managing what is held". A block does: an
order that would add exposure is not sent while a block covering it is in
force, and the signal behind it is skipped -- not queued to be sent when the
block ends. Everything that takes risk off, every strategy callback and every
observation carries on.

A block may start now or later, end at a time, after a duration, or only when
lifted, and covers the operator's own entries only when it says so. Blocks are
durable and never deleted: setting, lifting and ending stay in the history,
with who asked and why.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

Scope = Literal["bot", "instrument", "strategy"]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS entry_blocks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    payload TEXT NOT NULL
);
"""


@dataclass(frozen=True, slots=True)
class EntryBlock:
    block_id: int
    scope: Scope
    #: The instrument or strategy covered; ``None`` for the whole bot.
    target: str | None
    starts_at: datetime
    #: ``None`` until it is lifted.
    ends_at: datetime | None
    cancel_pending: bool
    include_operator: bool
    reason: str | None
    created_at: datetime
    requested_by: str
    lifted_at: datetime | None = None
    lift_reason: str | None = None
    #: When its resting entries were cancelled, once.
    cancelled_at: datetime | None = None

    def in_force(self, now: datetime) -> bool:
        end = self.lifted_at if self.lifted_at is not None else self.ends_at
        return self.starts_at <= now and (end is None or now < end)

    def status(self, now: datetime) -> str:
        if self.lifted_at is not None and self.lifted_at <= now:
            return "lifted"
        if now < self.starts_at:
            return "scheduled"
        if self.ends_at is not None and self.ends_at <= now:
            return "ended"
        return "active"

    def covers(self, strategy_id: str, symbol: str, *, operator: bool) -> bool:
        """Whether this block holds back an increase by ``strategy_id`` on ``symbol``.

        ``operator`` is an order the operator asked for -- a strategy's manual
        order, or one in the manual owner's name -- which a block covers only
        when it says so. A strategy-scoped block never covers the manual owner.
        """

        if operator and not self.include_operator:
            return False
        if self.scope == "bot":
            return True
        if self.scope == "instrument":
            return symbol == self.target
        return strategy_id == self.target

    def to_dict(self, now: datetime | None = None) -> dict[str, Any]:
        document = {
            "block_id": self.block_id,
            "scope": self.scope,
            "target": self.target,
            "starts_at": self.starts_at.isoformat(),
            "ends_at": None if self.ends_at is None else self.ends_at.isoformat(),
            "cancel_pending": self.cancel_pending,
            "include_operator": self.include_operator,
            "reason": self.reason,
            "created_at": self.created_at.isoformat(),
            "requested_by": self.requested_by,
            "lifted_at": None if self.lifted_at is None else self.lifted_at.isoformat(),
            "lift_reason": self.lift_reason,
            "cancelled_at": None if self.cancelled_at is None else self.cancelled_at.isoformat(),
        }
        if now is not None:
            document["status"] = self.status(now)
        return document

    @classmethod
    def from_dict(cls, block_id: int, value: dict[str, Any]) -> EntryBlock:
        def moment(key: str) -> datetime | None:
            raw = value.get(key)
            return None if raw is None else datetime.fromisoformat(raw)

        return cls(
            block_id=block_id,
            scope=value["scope"],
            target=value.get("target"),
            starts_at=datetime.fromisoformat(value["starts_at"]),
            ends_at=moment("ends_at"),
            cancel_pending=bool(value["cancel_pending"]),
            include_operator=bool(value["include_operator"]),
            reason=value.get("reason"),
            created_at=datetime.fromisoformat(value["created_at"]),
            requested_by=str(value["requested_by"]),
            lifted_at=moment("lifted_at"),
            lift_reason=value.get("lift_reason"),
            cancelled_at=moment("cancelled_at"),
        )


class EntryBlockRejection(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class EntryBlocks:
    """Every block this bot has had, kept in its ledger and in memory."""

    def __init__(self, path: Path, now: Callable[[], datetime]) -> None:
        self._path = path
        self._now = now
        self._blocks: dict[int, EntryBlock] = {}
        self._lock = asyncio.Lock()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self._path, timeout=5)
        connection.executescript(_SCHEMA)
        return connection

    async def load(self) -> None:
        def read() -> list[tuple[int, str]]:
            connection = self._connect()
            try:
                return connection.execute("SELECT id, payload FROM entry_blocks").fetchall()
            finally:
                connection.close()

        rows = await asyncio.to_thread(read)
        self._blocks = {
            block_id: EntryBlock.from_dict(block_id, json.loads(payload))
            for block_id, payload in rows
        }

    async def _write(self, block: EntryBlock | None, document: dict[str, Any]) -> int:
        def write() -> int:
            connection = self._connect()
            try:
                with connection:
                    if block is None:
                        cursor = connection.execute(
                            "INSERT INTO entry_blocks (payload) VALUES (?)", (json.dumps(document),)
                        )
                        return int(cursor.lastrowid or 0)
                    connection.execute(
                        "UPDATE entry_blocks SET payload = ? WHERE id = ?",
                        (json.dumps(document), block.block_id),
                    )
                    return block.block_id
            finally:
                connection.close()

        return await asyncio.to_thread(write)

    async def add(
        self,
        *,
        scope: Scope,
        target: str | None,
        starts_at: datetime | None,
        ends_at: datetime | None,
        cancel_pending: bool,
        include_operator: bool,
        reason: str | None,
        requested_by: str,
    ) -> EntryBlock:
        now = self._now()
        start = starts_at or now
        if (scope == "bot") != (target is None):
            raise EntryBlockRejection(
                "invalid_block_target", "a bot block names no target; the others name one"
            )
        if ends_at is not None and ends_at <= max(start, now):
            raise EntryBlockRejection("block_already_over", "a block must end after it starts")
        async with self._lock:
            draft = EntryBlock(
                0,
                scope,
                target,
                start,
                ends_at,
                cancel_pending,
                include_operator,
                reason,
                now,
                requested_by,
            )
            block_id = await self._write(None, draft.to_dict())
            block = replace(draft, block_id=block_id)
            self._blocks[block_id] = block
            return block

    async def lift(self, block_id: int, *, reason: str | None) -> EntryBlock:
        now = self._now()
        async with self._lock:
            block = self._blocks.get(block_id)
            if block is None:
                raise EntryBlockRejection("block_not_found", "no such entry block")
            if block.status(now) in ("lifted", "ended"):
                raise EntryBlockRejection("block_not_in_force", "this block is already over")
            lifted = replace(block, lifted_at=now, lift_reason=reason)
            await self._write(block, lifted.to_dict())
            self._blocks[block_id] = lifted
            return lifted

    async def mark_cancelled(self, block_id: int) -> None:
        async with self._lock:
            block = self._blocks[block_id]
            marked = replace(block, cancelled_at=self._now())
            await self._write(block, marked.to_dict())
            self._blocks[block_id] = marked

    def blocking(self, strategy_id: str, symbol: str, *, operator: bool) -> EntryBlock | None:
        """The block in force now that holds back this increase, if one does."""

        now = self._now()
        return next(
            (
                block
                for block in sorted(self._blocks.values(), key=lambda b: b.block_id)
                if block.in_force(now) and block.covers(strategy_id, symbol, operator=operator)
            ),
            None,
        )

    def next_start(self) -> datetime | None:
        """When the earliest block still to begin begins and has entries to cancel."""

        now = self._now()
        return min(
            (
                block.starts_at
                for block in self._blocks.values()
                if block.starts_at > now
                and block.cancel_pending
                and block.cancelled_at is None
                and block.lifted_at is None
            ),
            default=None,
        )

    def in_force(self) -> list[EntryBlock]:
        now = self._now()
        return [block for block in self._blocks.values() if block.in_force(now)]

    def history(self) -> list[dict[str, Any]]:
        now = self._now()
        return [
            block.to_dict(now)
            for block in sorted(self._blocks.values(), key=lambda b: b.block_id, reverse=True)
        ]


def parse_moment(value: str) -> datetime:
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None:
        raise ValueError("a moment must state its timezone")
    return moment.astimezone(UTC)


__all__ = ["EntryBlock", "EntryBlockRejection", "EntryBlocks", "parse_moment"]
