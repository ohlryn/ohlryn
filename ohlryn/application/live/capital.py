"""Capital evidence projection with separate cash-flow and equity-path coverage."""

from __future__ import annotations

import asyncio
import math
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


def project_capital(
    records: list[dict[str, Any]], bases: dict[str, dict[str, Any]]
) -> dict[str, Any] | None:
    available = [record for record in records if isinstance(record.get("account"), dict)]
    if not available and not bases:
        return None
    latest = available[-1] if available else None
    account = {} if latest is None else latest["account"]
    basis = bases.get("account")
    if basis is None and account:
        # A series recorded before the basis had a row of its own still names
        # the point it was measured from, in every reading. Reading it back here
        # keeps an already-published return curve continuous, rather than
        # restarting it at whatever the account is worth now. The rule is the
        # ledger's, not a second copy of it: the run adopts the same value into
        # a durable row, and the two must not answer differently.
        basis = adopted_account_basis(reversed(available))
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
    windows: list[tuple[datetime, datetime]] = []
    flows: dict[str, dict[str, Any]] = {}
    invalid_flows = False
    for record in records:
        observed = record.get("cashflows") or {}
        value = observed.get("value")
        if observed.get("availability") != "available" or not isinstance(value, dict):
            continue
        windows.append((_time(value["observed_from"]), _time(value["observed_to"])))
        for raw_flow in value["flows"]:
            flow = {**raw_flow, "event_time": _time(raw_flow["event_time"]).isoformat()}
            previous = flows.get(flow["event_id"])
            if previous is not None and previous != flow:
                invalid_flows = True
            if flow["asset"] != currency or flow["kind"] not in {"deposit", "withdrawal"}:
                invalid_flows = True
            flows[flow["event_id"]] = flow
    points = []
    peak: float | None = None
    worst: float | None = None
    complete_path = True
    # Both of these describe the series, not the point being projected, so they
    # are computed once rather than per equity point.
    reached, reach = _reach(windows, start)
    movements = [
        (
            _time(flow["event_time"]),
            _number(flow["amount"]) if flow["kind"] == "deposit" else -_number(flow["amount"]),
        )
        for flow in flows.values()
    ]
    for record in available:
        at = _time(record["captured_at"])
        if at < start:
            continue
        current = _number(record["account"]["total_equity"])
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
        points.append(
            {
                "timestamp": record["captured_at"],
                "equity": current,
                "net_cashflow": net,
                "adjusted_equity": adjusted,
                "profit_on_baseline_pct": profit,
                "drawdown_pct": drawdown,
            }
        )
    last = points[-1] if points else None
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
                "drawdown_from": None if not points else points[0]["timestamp"],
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


async def _read_capital_records_with_manual_windows(
    database: Path,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """One read-only open, shared by every caller that needs both series and log.

    Opening the ledger once per caller instead would double an already-cheap
    read for no reason, and risk the two answers landing a write apart.
    """

    store = SqliteTradeStore(database, read_only=True)
    try:
        records, bases = await store.read_capital_records()
        manual_windows = await store.list_manual_cash_flow_windows()
    finally:
        store.close()
    records = await _with_certified_evidence(database, records, bases)
    records = _with_manual_windows(records, manual_windows)
    return records, bases, manual_windows


async def read_account_capital(path: Path | str) -> dict[str, Any] | None:
    """Project the account's capital from the trade store that recorded it.

    The series lives beside the trades that moved it, in the one durable file a
    live run keeps. Reading it here rather than from a separate observation
    database is what lets that second database go: nothing else was left in it
    that a restart had to remember.
    """

    database = Path(path)
    if not database.exists():
        # A run that has not opened its ledger has nothing to say about the
        # account. That is "not recorded", not "zero".
        return None
    records, bases, _manual_windows = await _read_capital_records_with_manual_windows(database)
    # A point per tick adds up to tens of thousands; projecting them is pure
    # Python, and the caller's loop is the one running the trading tick.
    return await asyncio.to_thread(project_capital, records, bases)


async def read_capital_page(path: Path | str) -> dict[str, Any]:
    """Account capital and the manual cash-flow log, for the console's Capital page."""

    database = Path(path)
    if not database.exists():
        return {"account_capital": None, "manual_cash_flow_windows": []}
    records, bases, manual_windows = await _read_capital_records_with_manual_windows(database)
    projected = await asyncio.to_thread(project_capital, records, bases)
    account = None if projected is None else projected.get("account")
    if account is not None:
        # A point per tick -- 17k points and 3.6MB on a live account -- for a
        # page that reads the current one. The metrics above are computed
        # over the whole path before it is dropped, as /performance does.
        account = {**account, "equity_history": account.get("equity_history", [])[-1:]}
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
