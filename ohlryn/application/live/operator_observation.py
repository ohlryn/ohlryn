"""Runner-owned operator projections and read-only, causal historical queries."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import sqlite3
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, is_dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import Any

from ohlryn.application.live.observation import (
    Availability,
    AvailabilityReason,
    LiveObservationReader,
    ObservationValue,
    ProcessStatus,
)
from ohlryn.application.live.performance import read_funding_availability
from ohlryn.application.live.trade_store import (
    UnsupportedTradeStoreError,
    read_cost_reconcile_snapshot,
    read_live_trade_snapshot,
)

_VERSION = 1


class _UnsupportedOperator(ValueError):
    pass


def json_value(value: Any) -> Any:
    """Keep public scalar data; non-finite/missing analysis becomes JSON null."""
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, datetime):
        # A missing instant is a fact about the analysis, not a broken contract. Higher
        # timeframes are attached one interval late so a candle never sees an unfinished
        # one, which leaves the warmup head of every merged frame without a counterpart
        # -- pandas spells that `NaT`, and `NaT` is a `datetime`. Refusing it lets one
        # row stop the whole run's publication, and the screen then loses positions and
        # performance too. Non-finite floats already become null here for the same
        # reason. An instant that exists but names no timezone is still refused: not
        # knowing when something happened is different from it not having happened.
        return None if value != value else _instant(value)
    if isinstance(value, Enum):
        return json_value(value.value)
    if is_dataclass(value) and not isinstance(value, type):
        return json_value(asdict(value))
    if isinstance(value, Mapping):
        return {str(key): json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_value(item) for item in value]
    if type(value).__module__.startswith("numpy") and callable(getattr(value, "item", None)):
        return json_value(value.item())
    return None


def _instant(value: datetime | str) -> str:
    moment = (
        datetime.fromisoformat(value.replace("Z", "+00:00")) if isinstance(value, str) else value
    )
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise ValueError("operator observation timestamps must have a timezone")
    return moment.astimezone(UTC).isoformat(timespec="microseconds")


@contextmanager
def _connection(path: Path, *, write: bool = False) -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(
        path if write else path.as_uri() + "?mode=ro", uri=not write, timeout=5
    )
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def _prepare(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with _connection(path, write=True) as connection:
        connection.executescript("""
            CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS snapshot (
                id INTEGER PRIMARY KEY CHECK(id=1), payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS history (
                strategy_id TEXT NOT NULL, instrument_id TEXT NOT NULL, timeframe TEXT NOT NULL,
                open_time TEXT NOT NULL, observed_at TEXT NOT NULL, payload TEXT NOT NULL,
                PRIMARY KEY(strategy_id,instrument_id,timeframe,open_time,observed_at));
            CREATE TABLE IF NOT EXISTS capital_history (
                captured_at TEXT PRIMARY KEY, payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS capital_basis (
                scope TEXT PRIMARY KEY, payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS capital_basis_history (
                digest TEXT PRIMARY KEY, payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp TEXT NOT NULL,
                level TEXT NOT NULL, logger TEXT NOT NULL, message TEXT NOT NULL);
        """)
        connection.execute(
            "INSERT OR IGNORE INTO metadata VALUES (?,?)", ("version", str(_VERSION))
        )
        if connection.execute("SELECT value FROM metadata WHERE key='version'").fetchone()[
            0
        ] != str(_VERSION):
            raise _UnsupportedOperator("unsupported operator observation version")


def _current_state(document: dict[str, Any]) -> dict[str, Any]:
    """The document without the analysis archive that `history` already owns.

    Every analysed row reaches `history` in the same transaction, deduplicated,
    and is read back through `read_history`. Carrying the whole frame here as
    well made this one row grow with the run rather than state what is true now
    -- 25MB and 0.4s of serialising on every five-second tick of a live bot.
    """

    return {
        **document,
        "strategies": [
            {
                **strategy,
                "instruments": [
                    {
                        **{key: value for key, value in instrument.items() if key != "rows"},
                        "row_count": len(instrument.get("rows") or ()),
                    }
                    for instrument in strategy.get("instruments", [])
                ],
            }
            for strategy in document.get("strategies", [])
        ],
    }


class OperatorObservationRecorder:
    """Use only inside the existing exclusive runtime writer lifetime."""

    def __init__(self, runtime: Path) -> None:
        self.path = Path(runtime).resolve() / "operator.db"
        _prepare(self.path)

    async def publish(self, snapshot: Mapping[str, Any]) -> None:
        document = json_value(snapshot)
        await asyncio.to_thread(self._publish, document)

    async def import_capital_evidence(
        self,
        evidence: dict[str, Any],
        *,
        runtime_identity: str,
        exchange: str,
        currency: str,
        strategy_ids: set[str],
        earliest_trade_at: datetime | None,
        now: datetime,
    ) -> dict[str, Any]:
        from ohlryn.application.live.capital import validate_capital_evidence

        scope, basis, records = validate_capital_evidence(
            evidence,
            runtime_identity=runtime_identity,
            exchange=exchange,
            currency=currency,
            strategy_ids=strategy_ids,
            earliest_trade_at=earliest_trade_at,
            now=now,
        )

        def operation() -> None:
            with _connection(self.path, write=True) as connection:
                incoming = {
                    event["event_id"]: {**event, "event_time": _instant(event["event_time"])}
                    for event in (evidence.get("cashflows") or {}).get("flows", [])
                }
                for (payload,) in connection.execute("SELECT payload FROM capital_basis_history"):
                    previous_evidence = json.loads(payload)
                    for event in (previous_evidence.get("cashflows") or {}).get("flows", []):
                        normalized = {**event, "event_time": _instant(event["event_time"])}
                        if (
                            event["event_id"] in incoming
                            and incoming[event["event_id"]] != normalized
                        ):
                            raise ValueError(
                                "capital cashflow evidence conflicts with prior evidence"
                            )
                for record in records:
                    at = _instant(record["captured_at"])
                    record["captured_at"] = at
                    existing = connection.execute(
                        "SELECT payload FROM capital_history WHERE captured_at=?", (at,)
                    ).fetchone()
                    if existing is not None:
                        previous = json.loads(existing[0])
                        if (
                            previous.get("account", {}).get("total_equity")
                            != record["account"]["total_equity"]
                        ):
                            raise ValueError(
                                "capital evidence conflicts with an existing equity observation"
                            )
                    else:
                        connection.execute(
                            "INSERT INTO capital_history VALUES (?,?)",
                            (at, json.dumps(record, allow_nan=False)),
                        )
                connection.execute(
                    "INSERT OR IGNORE INTO capital_basis_history VALUES (?,?)",
                    (basis["evidence_sha256"], json.dumps(evidence, allow_nan=False)),
                )
                connection.execute(
                    "INSERT OR REPLACE INTO capital_basis VALUES (?,?)",
                    (scope, json.dumps(basis, allow_nan=False)),
                )

        await asyncio.to_thread(operation)
        return basis

    def _publish(self, document: dict[str, Any]) -> None:
        captured_at = _instant(document["captured_at"])
        document["captured_at"] = captured_at
        with _connection(self.path, write=True) as connection:
            for strategy in document.get("strategies", []):
                for instrument in strategy.get("instruments", []):
                    key = (
                        strategy["strategy_id"],
                        instrument["instrument_id"],
                        instrument["timeframe"],
                    )
                    existing = {
                        row["open_time"]: row["payload"]
                        for row in connection.execute(
                            """
                        SELECT open_time,payload FROM (
                            SELECT open_time,payload,ROW_NUMBER() OVER(
                                PARTITION BY open_time ORDER BY observed_at DESC) AS rank
                            FROM history WHERE strategy_id=? AND instrument_id=? AND timeframe=?
                        ) WHERE rank=1
                    """,
                            key,
                        )
                    }
                    for row in instrument.get("rows", []):
                        opened = _instant(row["date"])
                        payload = json.dumps(
                            {**row, "date": opened}, sort_keys=True, allow_nan=False
                        )
                        if existing.get(opened) != payload:
                            connection.execute(
                                "INSERT OR REPLACE INTO history VALUES (?,?,?,?,?,?)",
                                (*key, opened, captured_at, payload),
                            )
            capital = document.get("capital")
            if isinstance(capital, dict) and capital.get("captured_at") is not None:
                capital["captured_at"] = _instant(capital["captured_at"])
                payload = json.dumps(capital, allow_nan=False)
                # An account answers the same thing most ticks, and `captured_at`
                # is the key, so storing it unconditionally wrote the previous row
                # again under a new time -- 17,280 rows a day on a five-second
                # tick, nearly all of them copies. Candle history already compares
                # before writing; this is the same rule.
                latest = connection.execute(
                    "SELECT payload FROM capital_history ORDER BY captured_at DESC LIMIT 1"
                ).fetchone()
                unchanged = False
                if latest is not None:
                    previous = json.loads(latest["payload"])
                    previous.pop("captured_at", None)
                    current = dict(capital)
                    current.pop("captured_at", None)
                    unchanged = previous == current
                if not unchanged:
                    connection.execute(
                        "INSERT OR REPLACE INTO capital_history VALUES (?,?)",
                        (capital["captured_at"], payload),
                    )
            connection.execute(
                "INSERT OR REPLACE INTO snapshot VALUES (1,?)",
                (json.dumps(_current_state(document), allow_nan=False),),
            )


class OperatorObservationReader:
    def __init__(self, runtime: Path) -> None:
        self.runtime = Path(runtime).resolve()
        self.path = self.runtime / "operator.db"

    def _absent(self) -> ObservationValue[dict[str, Any]] | None:
        if not self.runtime.is_dir():
            return ObservationValue(
                Availability.UNAVAILABLE, None, AvailabilityReason.RUNTIME_MISSING
            )
        if not self.path.is_file():
            return ObservationValue(
                Availability.UNKNOWN, None, AvailabilityReason.ARTIFACT_NOT_RECORDED
            )
        return None

    @contextmanager
    def _read_connection(self) -> Iterator[sqlite3.Connection]:
        with _connection(self.path) as connection:
            row = connection.execute("SELECT value FROM metadata WHERE key='version'").fetchone()
            if row is None or row[0] != str(_VERSION):
                raise _UnsupportedOperator("unsupported operator observation version")
            yield connection

    async def _query(self, operation: Any) -> ObservationValue[dict[str, Any]]:
        absent = self._absent()
        if absent is not None:
            return absent
        try:
            result = await asyncio.to_thread(operation)
            if result is None:
                return ObservationValue(
                    Availability.UNKNOWN, None, AvailabilityReason.ARTIFACT_NOT_RECORDED
                )
            return ObservationValue(Availability.AVAILABLE, result)
        except _UnsupportedOperator:
            return ObservationValue(
                Availability.UNAVAILABLE, None, AvailabilityReason.ARTIFACT_UNSUPPORTED
            )
        except (sqlite3.Error, OSError, TypeError, KeyError, ValueError):
            return ObservationValue(
                Availability.UNAVAILABLE, None, AvailabilityReason.ARTIFACT_CORRUPT
            )

    async def read(
        self, *, captured_at: datetime | None = None
    ) -> ObservationValue[dict[str, Any]]:
        def operation() -> dict[str, Any] | None:
            with self._read_connection() as connection:
                row = connection.execute("SELECT payload FROM snapshot WHERE id=1").fetchone()
                if row is None:
                    return None
                document = json.loads(row[0])
                _instant(document["captured_at"])
                if not isinstance(document.get("strategies"), list):
                    raise ValueError("invalid operator snapshot strategies")
                return document

        result = await self._query(operation)
        if result.value is not None:
            live = await LiveObservationReader(self.runtime).snapshot(captured_at=captured_at)
            if live.process.availability is not Availability.AVAILABLE:
                return ObservationValue(
                    live.process.availability, result.value, live.process.reason
                )
            process = live.process.value
            if process is not None and process.status in {
                ProcessStatus.RUNNING,
                ProcessStatus.UPDATING,
                ProcessStatus.STARTING,
            }:
                published_at = datetime.fromisoformat(result.value["captured_at"])
                age = live.captured_at - published_at
                if age > timedelta(seconds=3 * process.tick_interval_seconds) or age < timedelta(0):
                    return ObservationValue(
                        Availability.UNKNOWN, result.value, AvailabilityReason.RUNTIME_STALE
                    )
        return result

    async def read_history(
        self,
        *,
        strategy_id: str,
        instrument_id: str,
        timeframe: str,
        since: datetime | None = None,
        before: datetime | None = None,
        as_of: datetime | None = None,
        limit: int = 500,
    ) -> ObservationValue[dict[str, Any]]:
        if type(limit) is not int or limit < 0:
            raise ValueError("history limit must be nonnegative; zero reads the retained window")
        since_text = None if since is None else _instant(since)
        before_text = None if before is None else _instant(before)
        as_of_text = None if as_of is None else _instant(as_of)

        def operation() -> dict[str, Any] | None:
            with self._read_connection() as connection:
                connection.execute("BEGIN")
                latest = connection.execute("SELECT payload FROM snapshot WHERE id=1").fetchone()
                if latest is None:
                    return None
                cutoff = as_of_text or json.loads(latest[0])["captured_at"]
                query = """SELECT open_time,payload FROM (
                    SELECT open_time,payload,ROW_NUMBER() OVER(
                        PARTITION BY open_time ORDER BY observed_at DESC) AS rank
                    FROM history WHERE strategy_id=? AND instrument_id=?
                    AND timeframe=? AND observed_at<=?
                ) WHERE rank=1"""
                args: list[Any] = [strategy_id, instrument_id, timeframe, cutoff]
                if since_text is not None:
                    query += " AND open_time>=?"
                    args.append(since_text)
                if before_text is not None:
                    query += " AND open_time<?"
                    args.append(before_text)
                query += " ORDER BY open_time DESC"
                if limit:
                    query += " LIMIT ?"
                    args.append(limit + 1)
                records = connection.execute(query, args).fetchall()
                has_more = bool(limit and len(records) > limit)
                records = records[:limit] if limit else records
                rows = [json.loads(row["payload"]) for row in reversed(records)]
                return {
                    "strategy_id": strategy_id,
                    "instrument_id": instrument_id,
                    "timeframe": timeframe,
                    "columns": list(dict.fromkeys(key for row in rows for key in row)),
                    "rows": rows,
                    "as_of": cutoff,
                    "next_cursor": rows[0]["date"] if has_more else None,
                }

        return await self._query(operation)

    async def read_logs(
        self, *, cursor: str | None = None, limit: int = 200, level: str | None = None
    ) -> ObservationValue[dict[str, Any]]:
        offset = 0 if cursor is None else int(cursor)
        if offset < 0 or type(limit) is not int or not 1 <= limit <= 5000:
            raise ValueError("invalid log cursor or limit")

        levels = {"DEBUG": 10, "INFO": 20, "WARNING": 30, "ERROR": 40, "CRITICAL": 50}
        if level is not None and level.upper() not in levels:
            raise ValueError("invalid minimum log level")

        def operation() -> dict[str, Any] | None:
            with self._read_connection() as connection:
                earliest = connection.execute("SELECT MIN(id) FROM logs").fetchone()[0]
                query = "SELECT * FROM logs WHERE id>?"
                args: list[Any] = [offset]
                if level is not None:
                    allowed = [
                        name
                        for name, severity in levels.items()
                        if severity >= levels[level.upper()]
                    ]
                    query += " AND level IN (" + ",".join("?" for _ in allowed) + ")"
                    args.extend(allowed)
                ordering = " ORDER BY id DESC LIMIT ?" if cursor is None else " ORDER BY id LIMIT ?"
                records = connection.execute(query + ordering, (*args, limit)).fetchall()
                if cursor is None:
                    records.reverse()
                entries = [
                    {
                        "cursor": str(row["id"]),
                        "timestamp": row["timestamp"],
                        "level": row["level"],
                        "logger": row["logger"],
                        "message": row["message"],
                    }
                    for row in records
                ]
                return {
                    "entries": entries,
                    "next_cursor": entries[-1]["cursor"] if entries else cursor,
                    "truncated": cursor is not None
                    and earliest is not None
                    and offset < earliest - 1,
                }

        return await self._query(operation)

    async def read_capital(self) -> ObservationValue[dict[str, Any]]:
        from ohlryn.application.live.capital import project_capital

        def operation() -> dict[str, Any] | None:
            with self._read_connection() as connection:
                connection.execute("BEGIN")
                if (
                    connection.execute(
                        "SELECT 1 FROM sqlite_master WHERE name='capital_history'"
                    ).fetchone()
                    is None
                ):
                    return None
                records = [
                    json.loads(row[0])
                    for row in connection.execute(
                        "SELECT payload FROM capital_history ORDER BY captured_at"
                    )
                ]
                bases = {
                    row[0]: json.loads(row[1])
                    for row in connection.execute("SELECT scope,payload FROM capital_basis")
                }
                account_basis = bases.get("account", {})
                digest = account_basis.get("evidence_sha256")
                if digest is not None:
                    evidence_row = connection.execute(
                        "SELECT payload FROM capital_basis_history WHERE digest=?", (digest,)
                    ).fetchone()
                    evidence = {} if evidence_row is None else json.loads(evidence_row[0])
                    if evidence.get("cashflows") is not None:
                        records.append(
                            {
                                "cashflows": {
                                    "availability": "available",
                                    "value": evidence["cashflows"],
                                }
                            }
                        )
                return project_capital(records, bases)

        return await self._query(operation)

    async def read_costs(
        self, *, limit: int = 200, cursor: str | None = None
    ) -> ObservationValue[dict[str, Any]]:
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("cost limit must be between 1 and 1000")
        offset = 0 if cursor is None else int(cursor)
        if offset < 0:
            raise ValueError("cost cursor must be nonnegative")
        database = self.runtime / "trades.db"
        if not database.is_file():
            return ObservationValue(
                Availability.UNKNOWN, None, AvailabilityReason.ARTIFACT_NOT_RECORDED
            )
        try:
            trades = await read_live_trade_snapshot(database)
            reconciliation = await read_cost_reconcile_snapshot(database)
            funding = await asyncio.to_thread(read_funding_availability, database)
            rows = [
                {
                    "trade_id": trade.id,
                    "strategy_id": trade.strategy_id,
                    "instrument_id": trade.pair,
                    "is_open": trade.is_open,
                    "entry_date": json_value(trade.entry_date),
                    "exit_date": json_value(trade.exit_date),
                    "gross_realized_pnl": trade.pnl,
                    "commission": cost.commission,
                    "commission_status": cost.commission_status,
                    "funding": cost.funding
                    if funding.availability is Availability.AVAILABLE
                    else None,
                    "observed_funding": cost.funding,
                    "funding_availability": funding.availability.value,
                    "funding_reason": None if funding.reason is None else funding.reason.value,
                    "source": "canonical_trade_cost_ledger",
                }
                for trade, cost in trades
            ]
            return ObservationValue(
                Availability.AVAILABLE,
                {
                    "entries": rows[offset : offset + limit],
                    "next_cursor": str(offset + limit) if offset + limit < len(rows) else None,
                    "reconciliation": json_value(reconciliation),
                },
            )
        except UnsupportedTradeStoreError:
            return ObservationValue(
                Availability.UNAVAILABLE, None, AvailabilityReason.ARTIFACT_UNSUPPORTED
            )
        except (sqlite3.Error, OSError, ValueError):
            return ObservationValue(
                Availability.UNAVAILABLE, None, AvailabilityReason.ARTIFACT_CORRUPT
            )


class RuntimeLogHandler(logging.Handler):
    """Bounded durable runtime logs with monotonic cursors across retention rotation."""

    def __init__(
        self, runtime: Path, *, secrets: Sequence[str] = (), max_entries: int = 50_000
    ) -> None:
        super().__init__()
        if max_entries < 1:
            raise ValueError("max_entries must be positive")
        self.path = Path(runtime).resolve() / "operator.db"
        self.secrets = tuple(secret for secret in secrets if secret)
        self.max_entries = max_entries
        self.dropped_records = 0
        _prepare(self.path)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = self.format(record)
            for secret in sorted(self.secrets, key=len, reverse=True):
                message = message.replace(secret, "[REDACTED]")
            message = re.sub(
                r"(?i)(authorization[\"']?\s*[:=]\s*)(?:Bearer|Basic)\s+[^\s,;]+",
                r"\1[REDACTED]",
                message,
            )
            message = re.sub(
                r"(?i)((?:api[_-]?key|secret(?:[_-]?key)?|password|token|authorization|listenkey)"
                r"[\"']?\s*[:=]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s,;]+)",
                r"\1[REDACTED]",
                message,
            )
            message = re.sub(r"(https?://)[^\s/@]+:[^\s/@]+@", r"\1[REDACTED]@", message)
            with _connection(self.path, write=True) as connection:
                connection.execute(
                    "INSERT INTO logs(timestamp,level,logger,message) VALUES (?,?,?,?)",
                    (
                        _instant(datetime.fromtimestamp(record.created, UTC)),
                        record.levelname,
                        record.name,
                        message[:65536],
                    ),
                )
                connection.execute(
                    "DELETE FROM logs WHERE id <= (SELECT MAX(id)-? FROM logs)", (self.max_entries,)
                )
        except Exception:
            # Logging persistence cannot recurse into logging or stop trading.
            self.dropped_records += 1
