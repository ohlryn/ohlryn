"""Durable operator inbox, in the same ledger as the orders it produces.

It was a separate file while a second process appended to it. One process now
accepts and executes, so what is left to make durable is the receipt: a claimed
request is never automatically resubmitted after a crash, and an ambiguous
attempt stays visible for an operator to reconcile against the venue.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_ACTION_FIELDS = {
    "import_capital_baseline": {"evidence"},
    "manual_cash_flow_add": {"observed_from", "observed_to", "flows", "note"},
    "manual_cash_flow_edit": {"window_id", "observed_from", "observed_to", "flows", "note"},
    "manual_cash_flow_delete": {"window_id"},
    "resolve_leverage": {
        "strategy_id",
        "instrument_id",
        "client_order_id",
        "leverage",
        "original_request_id",
    },
    "start": set(),
    "stop": set(),
    # The safety latch, asked of the running bot so it converges on the halt
    # the moment it is latched -- cancelling the entry orders it has resting --
    # rather than finding the latch on its next start.
    "safety_halt": {"reason"},
    "safety_rearm": {"incident_id"},
    "manual_entry": {
        "strategy_id",
        "instrument_id",
        "side",
        "stake_amount",
        "leverage",
        "amount",
        "order_type",
        "price",
        "exits",
    },
    "manual_add": {
        "strategy_id",
        "instrument_id",
        "stake_amount",
        "amount",
        "leverage",
        "order_type",
        "price",
        "exits",
    },
    "manual_reduce": {"strategy_id", "instrument_id", "amount"},
    "close_position": {"strategy_id", "instrument_id"},
    "cancel_order": {"strategy_id", "instrument_id", "client_order_id", "venue_order_id"},
    "cancel_all_orders": {"strategy_id", "instrument_id"},
    "cancel_grid_orders": {"strategy_id", "instrument_id"},
    "close_all_positions": {"strategy_id", "instrument_id"},
    # The operator's own holdings: book an unexplained difference as theirs --
    # or, naming a strategy, as that strategy's -- or forget one. Neither sends
    # an order.
    "adopt_residual": {"instrument_id", "side", "amount", "strategy_id"},
    "release_manual": {"instrument_id"},
    # Every holding of an instrument restated across a split the account
    # already shows: quantities times the ratio, prices divided by it. No order
    # is sent; refused unless the account holds exactly that.
    "restate_split": {"instrument_id", "ratio", "expected_venue_amount"},
    # A closing level of the operator's holding: added, or moved or resized by id.
    "manual_exit_set": {"instrument_id", "exit_id", "role", "kind", "price", "size"},
    "manual_exit_remove": {"instrument_id", "exit_id"},
    "manual_venue_exit_cancel": {
        "instrument_id",
        "venue_order_id",
        "client_order_id",
        "cancel_fingerprint",
        "order_family",
    },
    "manual_venue_order_cancel": {
        "instrument_id",
        "venue_order_id",
        "client_order_id",
        "cancel_fingerprint",
        "order_family",
    },
    # A period of no new entries, for the bot, an instrument or a strategy.
    "block_entries": {
        "scope",
        "target",
        "starts_at",
        "ends_at",
        "duration_seconds",
        "cancel_pending",
        "include_operator",
        "reason",
    },
    "lift_entry_block": {"block_id", "reason"},
    # A portfolio target stopped short -- its session's attempt ended, or its
    # start window passed -- planned again from what the strategy holds.
    "resume_portfolio": {"strategy_id"},
    "manual_watch": {"instrument_id", "watch"},
}


class CommandConflict(ValueError):
    """An existing request id was reused for a different payload."""


def parse_command(body: object) -> dict[str, Any]:
    """Validate the complete wire contract without importing an HTTP framework."""

    if not isinstance(body, dict):
        raise ValueError("command must be a JSON object")
    request_id, action = body.get("request_id"), body.get("action")
    if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", request_id):
        raise ValueError("request_id must contain 1 to 128 letters, digits, underscores or hyphens")
    if not isinstance(action, str) or action not in _ACTION_FIELDS:
        raise ValueError("unsupported command action")
    if set(body) - {"request_id", "action"} - _ACTION_FIELDS[action]:
        raise ValueError("command contains fields not supported by this action")
    command = {key: value for key, value in body.items() if value is not None}
    if (
        action == "manual_venue_order_cancel"
        and not {"instrument_id", "venue_order_id", "order_family", "cancel_fingerprint"}
        <= command.keys()
    ):
        raise ValueError("external order cancellation requires exact reviewed identity")
    if "cancel_fingerprint" in command and (
        not isinstance(command["cancel_fingerprint"], str)
        or not re.fullmatch(r"[0-9a-f]{64}", command["cancel_fingerprint"])
    ):
        raise ValueError("invalid cancellation fingerprint")
    if "order_family" in command and command["order_family"] not in {"ordinary", "algo"}:
        raise ValueError("invalid order family")
    if action == "import_capital_baseline" and not isinstance(command.get("evidence"), dict):
        raise ValueError("capital import requires evidence")
    for key in (
        "strategy_id",
        "instrument_id",
        "client_order_id",
        "venue_order_id",
        "original_request_id",
    ):
        if key in command:
            value = command[key]
            if not isinstance(value, str) or not value.strip() or len(value) > 256:
                raise ValueError(f"{key} must be a nonempty string of at most 256 characters")
    for key in ("amount", "stake_amount", "leverage", "price", "expected_venue_amount"):
        if key in command:
            value = command[key]
            try:
                valid = type(value) in (int, float) and math.isfinite(value) and value > 0
            except OverflowError:
                valid = False
            if not valid:
                raise ValueError(f"{key} must be positive and finite")
            command[key] = float(value)
    if action in {
        "manual_entry",
        "manual_add",
        "manual_reduce",
        "close_position",
        "adopt_residual",
        "release_manual",
        "restate_split",
    }:
        if "instrument_id" not in command:
            raise ValueError("instrument_id is required")
    if action == "resume_portfolio" and "strategy_id" not in command:
        raise ValueError("strategy_id is required")
    if (
        action == "resolve_leverage"
        and not {
            "strategy_id",
            "instrument_id",
            "client_order_id",
            "leverage",
            "original_request_id",
        }
        <= command.keys()
    ):
        raise ValueError("leverage resolution requires original binding identity")
    if action == "safety_halt":
        reason = command.get("reason")
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 500:
            raise ValueError("safety_halt requires a reason of at most 500 characters")
    if action == "safety_rearm":
        incident = command.get("incident_id")
        if not isinstance(incident, str) or not incident.strip() or len(incident) > 256:
            raise ValueError("safety_rearm requires the current incident_id")
    if action in {"manual_entry", "adopt_residual"} and command.get("side") not in (
        "long",
        "short",
    ):
        raise ValueError(f"{action} side must be long or short")
    if action in {"manual_entry", "manual_add"}:
        order_type = command.get("order_type", "market")
        if order_type not in ("market", "limit"):
            raise ValueError(f"{action} order_type must be market or limit")
        if (order_type == "limit") != ("price" in command):
            raise ValueError(f"{action} takes a price exactly when order_type is limit")
    if action in {"manual_exit_set", "manual_exit_remove"}:
        if "exit_id" in command and (
            not isinstance(command["exit_id"], str) or not command["exit_id"].strip()
        ):
            raise ValueError("exit_id must be a nonempty string")
    if (
        action == "manual_venue_exit_cancel"
        and not {"instrument_id", "venue_order_id"} <= command.keys()
    ):
        raise ValueError("manual_venue_exit_cancel requires instrument_id and venue_order_id")
    if action == "manual_exit_remove" and "exit_id" not in command:
        raise ValueError("manual_exit_remove exit_id is required")
    if action == "manual_exit_set":
        _exit_level(command, action)
    for level in command.get("exits") or ():
        _exit_level(level, f"{action} exits")
    if "exits" in command and not isinstance(command["exits"], list):
        raise ValueError(f"{action} exits must be a list")
    if action == "block_entries":
        _entry_block(command)
    if action == "manual_watch":
        if "instrument_id" not in command or type(command.get("watch")) is not bool:
            raise ValueError("manual_watch requires instrument_id and watch true or false")
    if action == "lift_entry_block":
        block_id = command.get("block_id")
        if isinstance(block_id, bool) or not isinstance(block_id, int) or block_id <= 0:
            raise ValueError("block_id must be a positive integer")
    for key in ("reason",):
        if key in command and (not isinstance(command[key], str) or len(command[key]) > 500):
            raise ValueError("reason must be a string of at most 500 characters")
    if action == "restate_split":
        from ohlryn.application.live.splits import parse_ratio, ratio_text

        if "ratio" not in command or "expected_venue_amount" not in command:
            raise ValueError("restate_split requires ratio and expected_venue_amount")
        # Kept as the exact fraction it names, so 0.1 stays one tenth.
        command["ratio"] = ratio_text(parse_ratio(command["ratio"]))
    if action == "adopt_residual" and "amount" not in command:
        raise ValueError("adopt_residual amount is required")
    if action in {"manual_entry", "manual_add"} and {"stake_amount", "amount"} <= command.keys():
        raise ValueError(f"{action} takes stake_amount or amount, not both")
    if action == "manual_add" and not {"stake_amount", "amount"} & command.keys():
        raise ValueError("manual_add stake_amount or amount is required")
    if action == "manual_reduce" and "amount" not in command:
        raise ValueError("manual_reduce amount is required")
    if action == "cancel_order" and not (
        command.get("client_order_id") or command.get("venue_order_id")
    ):
        raise ValueError("cancel_order requires client_order_id or venue_order_id")
    if action in {"manual_cash_flow_add", "manual_cash_flow_edit"}:
        if not isinstance(command.get("observed_from"), str) or not isinstance(
            command.get("observed_to"), str
        ):
            raise ValueError("manual cash-flow window requires observed_from and observed_to")
        if not isinstance(command.get("flows"), list):
            raise ValueError("manual cash-flow window requires a flows list")
        note = command.get("note")
        if note is not None and not isinstance(note, str):
            raise ValueError("manual cash-flow note must be a string")
    if action in {"manual_cash_flow_edit", "manual_cash_flow_delete"}:
        window_id = command.get("window_id")
        if isinstance(window_id, bool) or not isinstance(window_id, int) or window_id <= 0:
            raise ValueError("manual cash-flow window_id must be a positive integer")
    return command


def _entry_block(command: dict[str, Any]) -> None:
    from ohlryn.application.live.entry_blocks import parse_moment

    scope = command.get("scope")
    if scope not in ("bot", "instrument", "strategy"):
        raise ValueError("block_entries scope must be bot, instrument or strategy")
    if (scope == "bot") != ("target" not in command):
        raise ValueError("a bot block names no target; the others name one")
    if "target" in command and (
        not isinstance(command["target"], str) or not command["target"].strip()
    ):
        raise ValueError("block_entries target must be a nonempty string")
    if "ends_at" in command and "duration_seconds" in command:
        raise ValueError("block_entries takes ends_at or duration_seconds, not both")
    for key in ("starts_at", "ends_at"):
        if key in command:
            if not isinstance(command[key], str):
                raise ValueError(f"block_entries {key} must be an ISO-8601 moment")
            parse_moment(command[key])
    if "duration_seconds" in command:
        value = command["duration_seconds"]
        if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
            raise ValueError("block_entries duration_seconds must be positive")
    for key in ("cancel_pending", "include_operator"):
        if key in command and type(command[key]) is not bool:
            raise ValueError(f"block_entries {key} must be true or false")


def _exit_level(level: object, label: str) -> None:
    """One closing level as the wire states it: role, kind, price, and an optional share."""

    if not isinstance(level, dict):
        raise ValueError(f"{label} must be objects")
    if set(level) - {
        "instrument_id",
        "exit_id",
        "role",
        "kind",
        "price",
        "size",
        "request_id",
        "action",
    }:
        raise ValueError(f"{label} carries fields a level does not have")
    if level.get("role") not in ("tp", "sl"):
        raise ValueError(f"{label} role must be tp or sl")
    if level.get("kind") not in ("limit", "market"):
        raise ValueError(f"{label} kind must be limit or market")
    for key in ("price", "size"):
        if key not in level and key == "size":
            continue
        value: Any = level.get(key)
        if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
            raise ValueError(f"{label} {key} must be positive and finite")
        level[key] = float(value)
    if "size" in level and level["size"] > 1:
        raise ValueError(f"{label} size is a share of the holding, at most 1")


def _now() -> str:
    return datetime.now(UTC).isoformat()


def read_control_status(runtime_directory: Path) -> dict[str, Any] | None:
    """Read control state without creating the ledger or writing to it.

    `None` means a run that never opened its ledger, which is not the same as
    one that is running and not paused.
    """

    path = Path(runtime_directory).resolve() / "trades.db"
    if not path.exists():
        return None
    try:
        connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
        try:
            if (
                connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='control_state'"
                ).fetchone()
                is None
            ):
                return None
            values = dict(connection.execute("SELECT key, value FROM control_state").fetchall())
        finally:
            connection.close()
        # An ledger that exists but was never paused is not paused. The row is
        # written the first time the inbox is used, and "nothing has paused this
        # run" is the same answer whether or not that has happened yet.
        paused = json.loads(values.get("paused", "false"))
        if type(paused) is not bool:
            raise ValueError("invalid control pause state")
        return {
            "enabled": True,
            "runtime_identity": hashlib.sha256(
                str(Path(runtime_directory).resolve()).encode()
            ).hexdigest(),
            "paused": paused,
        }
    except (sqlite3.Error, KeyError, json.JSONDecodeError) as error:
        raise ValueError("control state is unavailable or invalid") from error


class ControlStore:
    """Small SQLite transactions shared by observer and the single runtime writer."""

    def __init__(self, runtime_directory: Path) -> None:
        runtime = Path(runtime_directory).resolve()
        self.path = runtime / "trades.db"
        self._prepared = False
        self._preparing = threading.Lock()
        # The runtime directory is the identity. A separate file had to carry a
        # digest of it, because a directory can be pointed at the wrong runtime;
        # the ledger a run opened cannot be some other run's.
        self.runtime_identity = hashlib.sha256(str(runtime).encode()).hexdigest()

    def _prepare(self) -> None:
        """Create the inbox the first time something is actually asked of it.

        Lazily, and on a connection of its own. Nothing is created by a run
        that never receives a command, so a runtime directory named by mistake
        does not quietly gain an empty ledger -- and `executescript` commits,
        which would break a caller that had already opened a transaction.
        """

        # Under a lock because requests arrive on threads: without it eight of
        # them race to run the same `executescript`, and `journal_mode = WAL`
        # wants the file to itself for a moment.
        with self._preparing:
            if self._prepared:
                return
            self._create()
            self._prepared = True

    def _create(self) -> None:
        from ohlryn.application.live.trade_store import CONTROL_SCHEMA

        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=5)
        try:
            # WAL because the run writes fills through its own connection to
            # this same file while an operator request arrives on another.
            connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript(CONTROL_SCHEMA)
            connection.execute("INSERT OR IGNORE INTO control_state VALUES ('paused', 'false')")
            connection.commit()
        finally:
            connection.close()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        self._prepare()
        # The run holds its own connection to this file, so a request may find
        # a fill mid-write. Five seconds is long enough for one.
        connection = sqlite3.connect(self.path, timeout=5)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    @staticmethod
    def _receipt(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "request_id": row["request_id"],
            "action": json.loads(row["payload"])["action"],
            "status": row["status"],
            "accepted_at": row["accepted_at"],
            "updated_at": row["updated_at"],
            "result": json.loads(row["result"]) if row["result"] else None,
            "error": json.loads(row["error"]) if row["error"] else None,
        }

    def accept(self, command: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        command = parse_command(command)
        payload = json.dumps(command, sort_keys=True, separators=(",", ":"), allow_nan=False)
        digest, at = hashlib.sha256(payload.encode()).hexdigest(), _now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT * FROM commands WHERE request_id=?", (command["request_id"],)
            ).fetchone()
            if existing:
                if existing["payload_hash"] != digest:
                    raise CommandConflict("request_id already identifies a different command")
                return self._receipt(existing), False
            connection.execute(
                "INSERT INTO commands VALUES (?, ?, ?, 'queued', ?, ?, NULL, NULL)",
                (command["request_id"], payload, digest, at, at),
            )
            row = connection.execute(
                "SELECT * FROM commands WHERE request_id=?", (command["request_id"],)
            ).fetchone()
            return self._receipt(row), True

    def get(self, request_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM commands WHERE request_id=?", (request_id,)
            ).fetchone()
            return self._receipt(row) if row else None

    def claim(
        self, *, lifecycle_only: bool = False, request_id: str | None = None
    ) -> dict[str, Any] | None:
        """Take a queued command -- the oldest, or the one named -- for execution."""

        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            query = "SELECT * FROM commands WHERE status='queued'"
            arguments: tuple[str, ...] = ()
            if lifecycle_only:
                query += " AND json_extract(payload, '$.action') IN ('start', 'stop')"
            if request_id is not None:
                query += " AND request_id=?"
                arguments = (request_id,)
            row = connection.execute(query + " ORDER BY rowid LIMIT 1", arguments).fetchone()
            if row is None:
                return None
            connection.execute(
                "UPDATE commands SET status='executing', updated_at=? WHERE request_id=?",
                (_now(), row["request_id"]),
            )
            return dict(json.loads(row["payload"]))

    def drain_lifecycle(self) -> None:
        """Carry out every queued pause and resume, in the order they were accepted.

        Neither needs anything a decision holds -- no market view, no order
        book -- so whoever accepted one may carry it out at once rather than
        leave it for the run's next moment. Claimed through the inbox like any
        command, so a
        process that dies part-way leaves it `executing` for
        `recover_interrupted` exactly as before.
        """

        while self._apply_next_lifecycle():
            pass

    def _apply_next_lifecycle(self) -> bool:
        """Claim, apply and complete the oldest queued pause or resume as one write.

        One transaction, so a failure part-way -- the run holding the file
        longer than the timeout -- rolls all three back and leaves the command
        `queued` for whoever looks next, rather than `executing` and unapplied
        where only a restart would find it.
        """

        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM commands WHERE status='queued' "
                "AND json_extract(payload, '$.action') IN ('start', 'stop') "
                "ORDER BY rowid LIMIT 1"
            ).fetchone()
            if row is None:
                return False
            paused = json.loads(row["payload"])["action"] == "stop"
            self._apply_paused(connection, paused)
            connection.execute(
                "UPDATE commands SET status='completed', updated_at=?, result=?, error=NULL "
                "WHERE request_id=?",
                (_now(), json.dumps({"paused": paused, "outcomes": []}), row["request_id"]),
            )
            return True

    def finish(
        self,
        request_id: str,
        status: str,
        *,
        result: dict[str, Any] | None = None,
        error: dict[str, str] | None = None,
    ) -> None:
        if status not in {"executing", "completed", "rejected", "uncertain"}:
            raise ValueError("invalid command result status")
        with self._connect() as connection:
            connection.execute(
                "UPDATE commands SET status=?, updated_at=?, result=?, error=? WHERE request_id=?",
                (
                    status,
                    _now(),
                    json.dumps(result) if result is not None else None,
                    json.dumps(error) if error is not None else None,
                    request_id,
                ),
            )

    def refuse(self, request_id: str, code: str, message: str) -> None:
        """Close a command nobody will carry out, if it is still waiting to be."""

        with self._connect() as connection:
            connection.execute(
                "UPDATE commands SET status='rejected', updated_at=?, error=? "
                "WHERE request_id=? AND status='queued'",
                (_now(), json.dumps({"code": code, "message": message}), request_id),
            )

    def refuse_queued_orders(self, code: str, message: str) -> None:
        """Close every queued command other than a pause or resume.

        An order command is carried out by the request that submitted it or
        refused there; one still queued was accepted when nothing could carry
        it out. Sending it now -- minutes or hours after the operator asked --
        is not what they asked for.
        """

        with self._connect() as connection:
            connection.execute(
                "UPDATE commands SET status='rejected', updated_at=?, error=? "
                "WHERE status='queued' "
                "AND json_extract(payload, '$.action') NOT IN ('start', 'stop')",
                (_now(), json.dumps({"code": code, "message": message})),
            )

    def recover_interrupted(self) -> None:
        """Called only after acquiring the runtime writer lock; never requeue."""
        with self._connect() as connection:
            connection.execute(
                "UPDATE commands SET status='uncertain', updated_at=?, error=? "
                "WHERE status='executing'",
                (
                    _now(),
                    json.dumps(
                        {
                            "code": "runner_interrupted",
                            "message": (
                                "Runner stopped during processing; "
                                "inspect canonical orders before a new request."
                            ),
                        }
                    ),
                ),
            )

    def set_paused(self, paused: bool) -> None:
        with self._connect() as connection:
            self._apply_paused(connection, paused)

    @staticmethod
    def _apply_paused(connection: sqlite3.Connection, paused: bool) -> None:
        connection.execute(
            "UPDATE control_state SET value=? WHERE key='paused'", (json.dumps(paused),)
        )

    def status(self) -> dict[str, Any]:
        with self._connect() as connection:
            values = dict(connection.execute("SELECT key, value FROM control_state").fetchall())
            return {
                "enabled": True,
                "runtime_identity": self.runtime_identity,
                "paused": json.loads(values["paused"]),
            }
