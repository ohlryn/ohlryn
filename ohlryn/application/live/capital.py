"""Capital evidence projection with separate cash-flow and equity-path coverage."""

from __future__ import annotations

import asyncio
import copy
import json
import math
import sqlite3
import threading
from bisect import bisect_left, bisect_right
from collections import OrderedDict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from ohlryn.application.live.trade_store import SqliteTradeStore, adopted_account_basis


def _time(value: str) -> datetime:
    result = datetime.fromisoformat(value)
    if result.tzinfo is None:
        raise ValueError("capital time must be timezone aware")
    return result


def _number(value: Any) -> float:
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError("capital values must be finite")
    return float(value)


def _reach(windows: list[tuple[datetime, datetime]], start: datetime) -> tuple[bool, datetime]:
    """How far unbroken observation reaches from `start`, and whether any window met it.

    This answers for the whole series at once. The walk never looks at where a
    caller wants coverage to end, so asking it once per equity point re-sorted
    the same windows and re-merged the same intervals for every point: a run
    recording the account once a minute made that quadratic, and the projection
    it feeds took seconds where the ledger read took milliseconds.
    """

    covered = start
    found = False
    for left, right in sorted(windows):
        if left > covered:
            break
        if right >= covered:
            found = True
            covered = max(covered, right)
    return found, covered


def _covers(windows: list[tuple[datetime, datetime]], start: datetime, end: datetime) -> bool:
    found, covered = _reach(windows, start)
    return found and covered >= end


class _Coverage:
    """The union of observed windows, kept merged as each one arrives.

    `_reach` walks windows from a start and follows them while each one meets
    the last, so what it can reach is decided by their union alone. A series
    records a window per reading and almost every one overlaps the one before,
    which is why this stays a handful of intervals where the list of windows
    grew with the series. A window that ends before it starts covers nothing
    and `_reach` passes over it, so it is not kept.
    """

    __slots__ = ("_spans",)

    def __init__(self) -> None:
        # Disjoint and sorted, so their ends are sorted too.
        self._spans: list[tuple[datetime, datetime]] = []

    def add(self, left: datetime, right: datetime) -> None:
        if right < left:
            return
        spans = self._spans
        # Every span that overlaps or touches this window, as a slice.
        low = bisect_left(spans, left, key=lambda span: span[1])
        high = bisect_right(spans, right, key=lambda span: span[0])
        if low < high:
            left, right = min(left, spans[low][0]), max(right, spans[high - 1][1])
        spans[low:high] = [(left, right)]

    def reach(self, start: datetime) -> tuple[bool, datetime]:
        return _reach(self._spans, start)


_MISSING: Any = object()


def project_capital(
    records: list[dict[str, Any]], bases: dict[str, dict[str, Any]]
) -> dict[str, Any] | None:
    """Project a whole capital series, every equity point included."""

    available = [record for record in records if isinstance(record.get("account"), dict)]
    return _project(
        bases,
        latest=available[-1] if available else None,
        cashflows=(record.get("cashflows") for record in records),
        readings=(
            (
                record.get("captured_at", _MISSING),
                record["account"].get("total_equity", _MISSING),
            )
            for record in available
        ),
        history=True,
    )


def _project(
    bases: dict[str, dict[str, Any]],
    *,
    latest: dict[str, Any] | None,
    cashflows: Iterable[Any],
    readings: Iterable[tuple[Any, Any]],
    history: bool,
) -> dict[str, Any] | None:
    """The projection, from a series it is handed one reading at a time.

    `latest` is the newest reading that carries an account; `cashflows` is each
    reading's cash-flow section in order, then any that evidence adds; and
    `readings` is each account reading's time and equity, in order. Each is read
    once and nothing is kept per reading, so a caller that streams them from the
    ledger holds a few numbers rather than the series. `history` keeps every
    equity point; without it only the newest survives, which is all a screen
    has ever been sent.
    """

    if latest is None and not bases:
        return None
    account = {} if latest is None else latest["account"]
    basis = bases.get("account")
    if basis is None and account:
        # A series recorded before the basis had a row of its own still names
        # the point it was measured from, in every reading. Reading it back here
        # keeps an already-published return curve continuous, rather than
        # restarting it at whatever the account is worth now. The rule is the
        # ledger's, not a second copy of it: the run adopts the same value into
        # a durable row, and the two must not answer differently. The newest
        # reading with an account is the one that decides.
        basis = adopted_account_basis([latest])
    if basis is None:
        return {
            "account": None,
            "strategies": [
                {"strategy_id": key, "basis": value}
                for key, value in bases.items()
                if key != "account"
            ],
        }
    start = _time(basis["effective_at"])
    initial = _number(basis["amount"])
    currency = basis["currency"]
    coverage = _Coverage()
    flows: dict[str, dict[str, Any]] = {}
    invalid_flows = False
    for section in cashflows:
        observed = section or {}
        value = observed.get("value")
        if observed.get("availability") != "available" or not isinstance(value, dict):
            continue
        coverage.add(_time(value["observed_from"]), _time(value["observed_to"]))
        for raw_flow in value["flows"]:
            flow = {**raw_flow, "event_time": _time(raw_flow["event_time"]).isoformat()}
            previous = flows.get(flow["event_id"])
            if previous is not None and previous != flow:
                invalid_flows = True
            if flow["asset"] != currency or flow["kind"] not in {"deposit", "withdrawal"}:
                invalid_flows = True
            flows[flow["event_id"]] = flow
    points = []
    first = last = None
    peak: float | None = None
    worst: float | None = None
    complete_path = True
    # Both of these describe the series, not the point being projected, so they
    # are computed once rather than per equity point.
    reached, reach = coverage.reach(start)
    movements = [
        (
            _time(flow["event_time"]),
            _number(flow["amount"]) if flow["kind"] == "deposit" else -_number(flow["amount"]),
        )
        for flow in flows.values()
    ]
    for captured_at, equity in readings:
        if captured_at is _MISSING:
            raise KeyError("captured_at")
        at = _time(captured_at)
        if at < start:
            continue
        if equity is _MISSING:
            raise KeyError("total_equity")
        current = _number(equity)
        complete = not invalid_flows and reached and reach >= at
        net = (
            sum(amount for event_time, amount in movements if start < event_time <= at)
            if complete
            else None
        )
        adjusted = None if net is None else current - net
        profit = None if adjusted is None or initial <= 0 else (adjusted - initial) / initial * 100
        drawdown = None
        if adjusted is not None:
            peak = max(adjusted, peak if peak is not None else adjusted)
            if peak > 0:
                drawdown = max(0.0, (peak - adjusted) / peak * 100)
                worst = max(drawdown, worst or 0.0)
        else:
            complete_path = False
        last = {
            "timestamp": captured_at,
            "equity": current,
            "net_cashflow": net,
            "adjusted_equity": adjusted,
            "profit_on_baseline_pct": profit,
            "drawdown_pct": drawdown,
        }
        if first is None:
            first = last
        if history:
            points.append(last)
    if not history and last is not None:
        points = [last]
    complete = last is not None and last["adjusted_equity"] is not None
    return {
        "account": {
            "basis": basis,
            "current_equity": None if last is None else last["equity"],
            "observed_at": None if last is None else last["timestamp"],
            "equity_history": points,
            "metrics": {
                "profit_on_baseline_pct": None if last is None else last["profit_on_baseline_pct"],
                "max_drawdown_pct": worst if complete_path else None,
                "return_from": basis["effective_at"],
                "drawdown_from": None if first is None else first["timestamp"],
                "to": None if last is None else last["timestamp"],
                "basis": "cashflow_adjusted_account_equity",
                "sampling": "observed_points",
                "drawdown_unit": "positive_percentage_points",
            },
            "cashflows": {
                "availability": "available" if complete else "unknown",
                "reason": None if complete else "account-cashflow-coverage-unavailable",
                "entries": sorted(flows.values(), key=lambda flow: flow["event_time"]),
            },
        },
        "strategies": [
            {"strategy_id": key, "basis": value} for key, value in bases.items() if key != "account"
        ],
    }


async def _with_certified_evidence(
    database: Path, records: list[dict[str, Any]], bases: dict[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    digest = (bases.get("account") or {}).get("evidence_sha256")
    if digest is None:
        return records
    evidence = await _read_capital_evidence(database, digest)
    if evidence.get("cashflows") is None:
        return records
    return [*records, {"cashflows": {"availability": "available", "value": evidence["cashflows"]}}]


def _with_manual_windows(
    records: list[dict[str, Any]], manual_windows: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    extra = []
    for window in manual_windows:
        flows = [
            {**flow, "event_id": f"manual:{window['id']}:{index}"}
            for index, flow in enumerate(window["flows"])
        ]
        extra.append(
            {
                "cashflows": {
                    "availability": "available",
                    "value": {
                        "observed_from": window["observed_from"],
                        "observed_to": window["observed_to"],
                        "flows": flows,
                    },
                }
            }
        )
    return [*records, *extra]


@dataclass(frozen=True)
class _Projection:
    series: tuple[int, int]
    bases: dict[str, dict[str, Any]]
    extras: list[dict[str, Any]]
    projected: dict[str, Any] | None


#: The last projection of each ledger, and what it was projected from. The
#: projection walks every reading the account has -- tens of thousands on a
#: live one, most of a second -- and both the Capital and the Performance page
#: ask for it on every load, while what it is computed from changes only when a
#: reading is recorded or the operator edits a basis or a cash-flow window.
_PROJECTIONS: OrderedDict[Path, _Projection] = OrderedDict()
_PROJECTIONS_MAX = 8
#: One per ledger, held while it is projected: a page asking twice at once
#: computes it once, and the second request is answered from what the first
#: left behind.
_PROJECTING: dict[Path, threading.Lock] = {}
_PROJECTIONS_LOCK = threading.Lock()


def _project_ledger(
    database: Path, bases: dict[str, dict[str, Any]], extras: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """The account's projection, recomputed only when what it is projected from changed.

    The bases and the extra cash-flow records are read on every request
    anyway, and are compared as values. The series is told apart by its
    newest rowid and its row count, read in the same snapshot the projection
    would read: readings are only ever inserted, and one replaced at the same
    instant is deleted and inserted again under a new rowid, so either number
    moves on every write the series takes. Read in the same snapshot, a
    reading recorded meanwhile cannot be cached under a mark that predates it.
    """

    key = database.resolve()
    with _PROJECTIONS_LOCK:
        lock = _PROJECTING.setdefault(key, threading.Lock())
    with lock:
        connection = sqlite3.connect(f"{key.as_uri()}?mode=ro", uri=True)
        try:
            connection.execute("BEGIN")
            series = connection.execute(
                "SELECT coalesce(max(rowid), 0), count(*) FROM capital_history"
            ).fetchone()
            series = (int(series[0]), int(series[1]))
            with _PROJECTIONS_LOCK:
                held = _PROJECTIONS.get(key)
            if (
                held is not None
                and held.series == series
                and held.bases == bases
                and held.extras == extras
            ):
                return copy.deepcopy(held.projected)
            projected = _walk_ledger(connection, bases, extras)
        finally:
            connection.close()
        with _PROJECTIONS_LOCK:
            _PROJECTIONS[key] = _Projection(
                series, copy.deepcopy(bases), copy.deepcopy(extras), projected
            )
            _PROJECTIONS.move_to_end(key)
            while len(_PROJECTIONS) > _PROJECTIONS_MAX:
                _PROJECTIONS.popitem(last=False)
        return copy.deepcopy(projected)


def _walk_ledger(
    connection: sqlite3.Connection,
    bases: dict[str, dict[str, Any]],
    extras: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Project the ledger's series by walking it, keeping only the newest point.

    Reading the series meant parsing every reading into a dict and holding all
    of them at once: forty-three thousand readings, each repeating the venue's
    last thirty days of cash flows, were a 244MB peak for one request, and the
    allocator does not hand that back. The projection needs two passes over the
    series -- every cash flow before any point can be adjusted -- and neither
    needs a reading after it has moved past it. So each pass asks SQLite for the
    one part of the payload it reads, and the rest stays on disk.

    `->` hands back the JSON text of that part exactly as it was written, so
    `json.loads` sees the same characters it did when it parsed the payload whole
    and a number comes back the same float. The caller's read transaction holds
    all three queries to the same snapshot, so a reading the run appends
    meanwhile is in every pass or in none.
    """

    row = connection.execute(
        "SELECT payload FROM capital_history WHERE json_type(payload, '$.account') = 'object' "
        "ORDER BY captured_at DESC LIMIT 1"
    ).fetchone()

    def sections() -> Iterator[Any]:
        for (text,) in connection.execute(
            "SELECT payload -> '$.cashflows' FROM capital_history ORDER BY captured_at"
        ):
            yield None if text is None else json.loads(text)
        for record in extras:
            yield record.get("cashflows")

    def readings() -> Iterator[tuple[Any, Any]]:
        for captured_at, equity in connection.execute(
            "SELECT payload -> '$.captured_at', payload -> '$.account.total_equity' "
            "FROM capital_history WHERE json_type(payload, '$.account') = 'object' "
            "ORDER BY captured_at"
        ):
            yield (
                _MISSING if captured_at is None else json.loads(captured_at),
                _MISSING if equity is None else json.loads(equity),
            )

    return _project(
        bases,
        latest=None if row is None else json.loads(row[0]),
        cashflows=sections(),
        readings=readings(),
        history=False,
    )


async def _project_account(
    database: Path,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """The account's projection, newest equity point only, and the manual cash-flow log."""

    store = SqliteTradeStore(database, read_only=True)
    try:
        bases = await store.read_capital_bases()
        manual_windows = await store.list_manual_cash_flow_windows()
    finally:
        store.close()
    extras = _with_manual_windows(
        await _with_certified_evidence(database, [], bases), manual_windows
    )
    # Pure Python over the whole series, and the caller's loop is the one
    # running the trading tick.
    projected = await asyncio.to_thread(_project_ledger, database, bases, extras)
    return projected, manual_windows


async def read_account_capital(path: Path | str) -> dict[str, Any] | None:
    """Project the account's capital from the trade store that recorded it.

    The series lives beside the trades that moved it, in the one durable file a
    live run keeps. Reading it here rather than from a separate observation
    database is what lets that second database go: nothing else was left in it
    that a restart had to remember.

    `equity_history` carries the newest point only. The metrics are computed
    over the whole path; the path itself is a point per reading -- tens of
    thousands on a live account -- and no caller sends more than the last.
    `project_capital` keeps every point for a caller that has the series.
    """

    database = Path(path)
    if not database.exists():
        # A run that has not opened its ledger has nothing to say about the
        # account. That is "not recorded", not "zero".
        return None
    projected, _manual_windows = await _project_account(database)
    return projected


async def read_capital_page(path: Path | str) -> dict[str, Any]:
    """Account capital and the manual cash-flow log, for the console's Capital page."""

    database = Path(path)
    if not database.exists():
        return {"account_capital": None, "manual_cash_flow_windows": []}
    projected, manual_windows = await _project_account(database)
    account = None if projected is None else projected.get("account")
    return {"account_capital": account, "manual_cash_flow_windows": manual_windows}


async def _read_capital_evidence(database: Path, digest: str) -> dict[str, Any]:
    import json
    import sqlite3

    def operation() -> dict[str, Any]:
        connection = sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True)
        try:
            row = connection.execute(
                "SELECT payload FROM capital_basis_history WHERE digest=?", (digest,)
            ).fetchone()
        finally:
            connection.close()
        return {} if row is None else dict(json.loads(row[0]))

    return await asyncio.to_thread(operation)


def capital_evidence_digest(evidence: dict[str, Any]) -> str:
    """Digest an operator-attested JSON document, excluding its digest field."""
    import hashlib
    import json

    return hashlib.sha256(
        json.dumps(
            {key: value for key, value in evidence.items() if key != "evidence_sha256"},
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode()
    ).hexdigest()


def validate_capital_evidence(
    evidence: Any,
    *,
    runtime_identity: str,
    exchange: str,
    currency: str,
    strategy_ids: set[str],
    earliest_trade_at: datetime | None,
    now: datetime,
) -> tuple[str, dict[str, Any], list[dict[str, Any]]]:
    """Validate identity, chronology and integrity; attestations are not venue verification."""
    import hmac

    required = {
        "runtime_identity",
        "exchange",
        "amount",
        "currency",
        "effective_at",
        "history_scope",
        "source_reference",
        "evidence_sha256",
    }
    optional = {"strategy_id", "equity_history", "cashflows"}
    if (
        not isinstance(evidence, dict)
        or not required <= evidence.keys()
        or evidence.keys() - required - optional
    ):
        raise ValueError("invalid capital evidence fields")
    if (
        evidence["runtime_identity"] != runtime_identity
        or evidence["exchange"] != exchange
        or evidence["currency"] != currency
    ):
        raise ValueError("capital evidence belongs to another runtime or account")
    scope = evidence.get("strategy_id", "account")
    if "strategy_id" in evidence and (
        not isinstance(scope, str) or not scope or scope == "account" or scope not in strategy_ids
    ):
        raise ValueError("capital evidence strategy is not configured")
    if not isinstance(evidence["evidence_sha256"], str) or not hmac.compare_digest(
        evidence["evidence_sha256"], capital_evidence_digest(evidence)
    ):
        raise ValueError("capital evidence digest does not match")
    amount = _number(evidence["amount"])
    effective = _time(evidence["effective_at"])
    if amount <= 0 or effective > now:
        raise ValueError("capital basis must be positive and not in the future")
    history_scope = evidence["history_scope"]
    if history_scope not in {"since_baseline", "full_history"}:
        raise ValueError("invalid capital history scope")
    if (
        history_scope == "full_history"
        and earliest_trade_at is not None
        and effective > earliest_trade_at
    ):
        raise ValueError("full-history capital starts after the first canonical trade")
    reference = evidence["source_reference"]
    if not isinstance(reference, str) or not reference.strip() or len(reference) > 512:
        raise ValueError("capital evidence needs an explicit source reference")
    rows = evidence.get("equity_history", [])
    if not isinstance(rows, list) or len(rows) > 10000:
        raise ValueError("invalid capital equity history")
    records = []
    previous = None
    cashflows = evidence.get("cashflows")
    if cashflows is not None:
        if not isinstance(cashflows, dict) or set(cashflows) != {
            "observed_from",
            "observed_to",
            "flows",
        }:
            raise ValueError("invalid capital cash-flow coverage")
        left, right = _time(cashflows["observed_from"]), _time(cashflows["observed_to"])
        if left > right or right > now or not isinstance(cashflows["flows"], list):
            raise ValueError("invalid capital cash-flow interval")
        ids = set()
        for flow in cashflows["flows"]:
            if not isinstance(flow, dict) or set(flow) != {
                "event_id",
                "event_time",
                "kind",
                "amount",
                "asset",
            }:
                raise ValueError("invalid capital cash-flow event")
            if (
                not isinstance(flow["event_id"], str)
                or not flow["event_id"]
                or flow["event_id"] in ids
            ):
                raise ValueError("duplicate or invalid capital cash-flow event")
            ids.add(flow["event_id"])
            if (
                flow["asset"] != currency
                or flow["kind"] not in {"deposit", "withdrawal"}
                or _number(flow["amount"]) < 0
            ):
                raise ValueError("invalid capital cash-flow units")
            if not left <= _time(flow["event_time"]) <= right:
                raise ValueError("cash-flow event is outside certified coverage")
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"timestamp", "equity"}:
            raise ValueError("invalid capital equity point")
        at, equity = _time(row["timestamp"]), _number(row["equity"])
        if at < effective or at > now or (previous is not None and at <= previous):
            raise ValueError("capital equity history must be chronological and within its basis")
        if previous is None and (at != effective or equity != amount):
            raise ValueError("capital history must start at the stated baseline")
        previous = at
        records.append(
            {
                "availability": "available",
                "captured_at": at.isoformat(),
                "account": {
                    "currency": currency,
                    "baseline_at": effective.isoformat(),
                    "baseline_equity": amount,
                    "total_equity": equity,
                },
                "cashflows": {
                    "availability": "available" if cashflows is not None else "unknown",
                    "reason": None,
                    "value": cashflows,
                },
                "source": "operator_import",
                "evidence_sha256": evidence["evidence_sha256"],
            }
        )
    if scope != "account" and (records or cashflows is not None):
        raise ValueError("per-strategy basis cannot assert account equity or cash flows")
    basis = {
        "amount": amount,
        "currency": currency,
        "effective_at": effective.isoformat(),
        "history_scope": history_scope,
        "source": "operator_import",
        "source_reference": reference,
        "evidence_sha256": evidence["evidence_sha256"],
        "certified": True,
        "certification": "operator_attested",
    }
    return scope, basis, records


def validate_manual_cash_flow_window(
    window: Any, *, currency: str, now: datetime
) -> dict[str, Any]:
    """Validate an operator-entered cash-flow window before it is stored.

    The cash-flow half of :func:`validate_capital_evidence`, without the
    identity/digest checks a one-time certified import needs: this window is
    one row of a log an operator can add, edit or delete at any time, not a
    single attestation the whole return curve is measured from. Each window
    still closes a coverage gap the same way -- ``project_capital`` merges its
    ``observed_from``/``observed_to`` into the same windows list regardless of
    whether the observation came from the venue or an operator.
    """

    if (
        not isinstance(window, dict)
        or window.keys()
        - {
            "observed_from",
            "observed_to",
            "flows",
            "note",
        }
        or not {"observed_from", "observed_to", "flows"} <= window.keys()
    ):
        raise ValueError("invalid manual cash-flow window fields")
    left, right = _time(window["observed_from"]), _time(window["observed_to"])
    if left > right or right > now:
        raise ValueError("invalid manual cash-flow window interval")
    flows = window["flows"]
    # An operator types these in by hand; a few dozen rows is the realistic
    # ceiling. The cap also keeps the encoded command comfortably under the
    # transport's 16 KiB threshold for actions not on its large-body allowlist
    # (`ohlryn/server/control.py`) -- this is a manual log, not a bulk import.
    if not isinstance(flows, list) or len(flows) > 200:
        raise ValueError("invalid manual cash-flow window flows")
    normalized = []
    for flow in flows:
        if not isinstance(flow, dict) or set(flow) != {"event_time", "kind", "amount", "asset"}:
            raise ValueError("invalid manual cash-flow event")
        if flow["asset"] != currency or flow["kind"] not in {"deposit", "withdrawal"}:
            raise ValueError("invalid manual cash-flow units")
        amount = _number(flow["amount"])
        if amount <= 0:
            raise ValueError("manual cash-flow amount must be positive")
        event_time = _time(flow["event_time"])
        if not left <= event_time <= right:
            raise ValueError("manual cash-flow event is outside its stated window")
        normalized.append(
            {
                "event_time": event_time.isoformat(),
                "kind": flow["kind"],
                "amount": amount,
                "asset": flow["asset"],
            }
        )
    note = window.get("note")
    if note is not None and (not isinstance(note, str) or len(note) > 512):
        raise ValueError("manual cash-flow note must be a short string")
    return {
        "observed_from": left.isoformat(),
        "observed_to": right.isoformat(),
        "flows": normalized,
        "note": note,
    }
