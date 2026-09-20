"""Read Vector reference artifacts without constructing a runtime RiskManager."""

import json
import math
from datetime import datetime
from pathlib import Path
from typing import Any

from ohlryn.models.trade import Trade
from ohlryn.reference import assess_reference


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError("invalid-reference-number")
    return value


def _trade(trade, *, simulated):
    flags = []
    if simulated:
        flags.append("simulated")
        scale = trade.get_custom_data("risk_scale")
        if scale is not None and _number(scale) < 1:
            flags.append("defensive")
    return {
        "entry_date": trade.entry_date,
        "exit_date": trade.exit_date,
        "pair": trade.pair,
        "side": trade.side.name,
        "entry_price": trade.entry_price,
        "exit_price": trade.exit_price,
        "pnl": trade.pnl,
        "pnl_pct": trade.pnl_pct,
        "amount": trade.amount,
        "stake_amount": trade.stake_amount,
        "leverage": trade.leverage,
        "fees": trade.fees,
        "slippage": trade.slippage,
        "duration": trade.duration.total_seconds() if trade.duration else 0,
        "flags": flags,
    }


def _read_trades(rows):
    if not isinstance(rows, list):
        raise ValueError("invalid-reference-trades")
    result = []
    for row in rows:
        if not isinstance(row, dict) or row.get("side") not in ("LONG", "SHORT"):
            raise ValueError("invalid-reference-trade")
        trade = Trade.from_dict(row)
        for name in (
            "entry_price",
            "pnl",
            "pnl_pct",
            "amount",
            "stake_amount",
            "leverage",
            "fees",
            "slippage",
        ):
            _number(getattr(trade, name))
        if trade.exit_price is not None:
            _number(trade.exit_price)
        result.append(trade)
    return result


def _invalid_constant(value):
    raise ValueError(f"non-finite-reference-value: {value}")


def read_reference_status(
    strategy_id: str,
    directory: Path | None,
    *,
    pair=None,
    include_trades=None,
    expected_identity=None,
):
    """Keep historical reference facts separate from unpublished decision state."""
    result: dict[str, Any] = {
        "strategy_id": strategy_id,
        "enabled": None,
        "state": "unavailable",
        "scale": None,
        "drawdown_pct": None,
        "equity": None,
        "peak": None,
        "has_reference": None,
        "has_simulated": None,
        "reference_trade_count": None,
        "missed_trade_count": None,
        "missed_trades": None,
        "defensive_trade_count": None,
        "vanilla_trades": None,
        "simulated_trades": None,
        "ref_data_end": None,
        "ref_generated_at": None,
        "defensive_trigger_pct": None,
        "cb_trigger_pct": None,
        "cb_resume_pct": None,
        "reconcile_status": None,
        "ensemble_residual": None,
        "reference_drawdown_pct": None,
        "reference_drawdown_basis": "unavailable",
        "reference_equity": None,
        "reference_peak": None,
        "availability": {"runtime": "unavailable", "reference": "unavailable"},
        "reference_reason": "reference-directory-not-configured",
    }
    if directory is None:
        return result
    root = Path(directory).resolve()
    path = (root / f"{strategy_id}.ref.json").resolve()
    if path.parent != root:
        raise ValueError("reference-path-outside-configured-directory")
    failure_path = (root / f"{strategy_id}.failure.json").resolve()
    if failure_path.parent != root:
        raise ValueError("reference-path-outside-configured-directory")
    failure = None
    try:
        with failure_path.open("rb") as source:
            failure_raw = source.read(1024 * 1024 + 1)
        if len(failure_raw) > 1024 * 1024:
            raise ValueError("reference-failure-too-large")
        candidate = json.loads(failure_raw, parse_constant=_invalid_constant)
        if not isinstance(candidate, dict):
            raise ValueError("invalid-reference-failure")
        if candidate.get("identity") == expected_identity and candidate.get("complete") is False:
            failure = {"attempted_at": candidate["attempted_at"], "reason": candidate["reason"]}
    except FileNotFoundError:
        pass
    try:
        with path.open("rb") as source:
            raw = source.read(64 * 1024 * 1024 + 1)
    except FileNotFoundError:
        result.update(has_reference=False, reference_reason="reference-not-found")
        if failure:
            result.update(reference_reason="reference-refresh-failed", reference_failure=failure)
        return result
    if len(raw) > 64 * 1024 * 1024:
        raise ValueError("reference-artifact-too-large")
    document = json.loads(raw, parse_constant=_invalid_constant)
    if not isinstance(document, dict) or not isinstance(document.get("trades"), list):
        raise ValueError("invalid-reference-document")
    result.update(
        has_reference=False,
        ref_data_end=document.get("data_end"),
        ref_generated_at=document.get("generated_at"),
        reference_identity=document.get("identity"),
    )
    state, reason = assess_reference(document, expected_identity)
    if failure:
        generated = document.get("generated_at")
        if generated is None or datetime.fromisoformat(
            failure["attempted_at"]
        ) >= datetime.fromisoformat(generated):
            result.update(reference_reason="reference-refresh-failed", reference_failure=failure)
            return result
    result["availability"]["reference"] = state
    result["reference_reason"] = reason
    if state != "available":
        return result
    trades = _read_trades(document["trades"])
    managed = _read_trades(document.get("risk_managed_trades", []))

    def selected(trade):
        def clean(symbol):
            return symbol.split(":", 1)[0].replace("/", "").replace("-", "").upper()

        return pair is None or clean(trade.pair) == clean(pair)

    curve = document.get("equity_curve") or []
    equity = peak = drawdown = None
    basis = "unavailable"
    if curve:
        values = [_number(point["equity"]) for point in curve]
        equity, peak = values[-1], max(values)
    if document.get("trade_mdd") is not None:
        drawdown, basis = _number(document["trade_mdd"]), "trade_mdd"
    elif equity is not None and peak is not None and peak > 0:
        drawdown, basis = (equity - peak) / peak * 100, "mtm_current"
    result.update(
        has_reference=True,
        has_simulated=bool(managed),
        reference_trade_count=len(trades),
        ref_data_end=document.get("data_end"),
        ref_generated_at=document.get("generated_at"),
        vanilla_trades=[_trade(t, simulated=False) for t in trades if selected(t)]
        if include_trades in ("step1", "both")
        else None,
        simulated_trades=[_trade(t, simulated=True) for t in managed if selected(t)]
        if include_trades in ("step2", "both")
        else None,
        reference_drawdown_pct=drawdown,
        reference_drawdown_basis=basis,
        reference_equity=equity,
        reference_peak=peak,
        reference_reason=None,
        availability={"runtime": "unavailable", "reference": "available"},
    )
    return result
