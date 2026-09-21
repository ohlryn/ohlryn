"""Pure projections from native operator observation facts to Vector UI DTOs."""

import logging
from datetime import datetime

logger = logging.getLogger(__name__)


def charts_for(strategy, instrument_id):
    for instrument in strategy["instruments"]:
        if instrument["instrument_id"] == instrument_id and "charts" in instrument:
            return instrument["charts"]
    return strategy["charts"]


def selected_instruments(strategy):
    selection = strategy["selection"]
    if selection["capability"] == "cross_sectional":
        return list(
            dict.fromkeys(row["instrument_id"] for row in selection["selected"] + selection["held"])
        )
    return selection["instruments"]


def universe(strategy):
    selection = strategy["selection"]
    held = {row["instrument_id"] for row in selection["held"]}
    selected = {row["instrument_id"]: row for row in selection["selected"]}
    entries = []
    candidates = selection["candidates"]
    scored = [
        row
        for row in candidates
        if isinstance(row.get("ranking_data"), dict) and "_sampletrend" in row["ranking_data"]
    ]
    # sampletrend annotates the whole analyzed pool, then assigns `_sampletrend` only to
    # the policy universe. Once that distinction is present, this sampletrend-shaped
    # endpoint should not turn every analyzed instrument into a universe row.
    for row in scored or candidates:
        instrument = row["instrument_id"]
        ranking = row.get("ranking_data") or {}
        entries.append(
            {
                "pair": instrument,
                "score": ranking.get("_sampletrend"),
                "side": selected[instrument]["side"].upper() if instrument in selected else None,
                "is_position": instrument in held,
                "sl_exited": None,
                "unrealized_pnl_pct": None,
                "avg_dollar_volume": ranking.get("_avg_dollar_volume"),
            }
        )
    # Before the first recorded selection there is no candidate evidence. That is
    # not the same answer as "the universe is empty", and must not erase instruments
    # the ledger confirms are held.
    recorded = selection.get("captured_at") is not None
    for instrument in sorted(held - {row["pair"] for row in entries}):
        entries.append(
            {
                "pair": instrument,
                "score": None,
                "side": None,
                "is_position": True,
                "sl_exited": None,
                "unrealized_pnl_pct": None,
                "avg_dollar_volume": None,
            }
        )
    entries.sort(key=lambda row: (row["score"] is None, -(row["score"] or 0), row["pair"]))
    return {
        "strategy_id": strategy["strategy_id"],
        "entries": entries,
        **({} if recorded else {"reason": "selection-not-recorded"}),
        "universe_snapshot_identity": selection.get("universe_snapshot_identity"),
        "selection_as_of": selection.get("captured_at"),
        "rebal_date": selection.get("rebal_date"),
        "last_rebalance": selection.get("last_rebalance"),
        "next_rebalance": selection.get("next_rebalance"),
        "rebalance_period_days": selection.get("rebalance_period_days"),
        "rebalanced_today": selection.get("rebalanced_today"),
        # How many of this strategy's instruments the run has analysis for. The
        # document states the shape of that analysis rather than carrying it,
        # and an instrument with no frame yet publishes no columns -- which is
        # the same count the removed `row_count` gave, read from the field that
        # still carries it.
        "cached_pairs": sum(bool(instrument["columns"]) for instrument in strategy["instruments"]),
        "open_positions": len(held),
        "availability": {
            "selection": "available" if recorded else "unavailable",
            "rebalance": "unavailable",
            "stop_loss_exits": "unavailable",
        },
    }


def streams(snapshot):
    return [
        {
            "stream_type": name,
            "connection_state": state.get("connection_state", "unknown"),
            **{
                key: state.get(key)
                for key in ("active", "pending", "registered", "expected", "missing_expected")
            },
            "failed": list(state["failed"]) if state.get("failed") is not None else None,
            "availability": state["availability"],
        }
        for name, state in snapshot["streams"].items()
    ]


def merge_risk(reference, snapshot):
    if snapshot is None:
        return reference
    risk = snapshot["risk"]
    for state in risk.get("strategies", []):
        if state["strategy_id"] != reference["strategy_id"]:
            continue
        enabled = state.get("enabled", risk.get("enabled"))
        metadata = {
            ("runtime_" + key if key.startswith("ref_") else key): state[key]
            for key in (
                "defensive_trigger_pct",
                "cb_trigger_pct",
                "cb_resume_pct",
                "ref_data_end",
                "ref_generated_at",
            )
            if key in state
        }
        # 이 다섯은 상태를 주장하려면 반드시 있어야 하는 값이다. 하나라도 없으면
        # 그 전략만 unavailable로 좁힌다 — merge_risk는 엔드포인트의 try 밖이라
        # 여기서 KeyError가 나면 참조 자료가 멀쩡한 다른 전략까지 함께 500이 된다.
        load_bearing = ("entry_scale", "drawdown_pct", "current_value", "peak_value", "as_of")
        if enabled is not False and any(key not in state for key in load_bearing):
            return {
                **reference,
                **metadata,
                "enabled": enabled,
                "state": "unavailable",
                "scale": None,
                "drawdown_pct": None,
                "equity": None,
                "peak": None,
                "risk_as_of": None,
                "reference_as_of": state.get("reference_as_of"),
                "risk_reason": "runtime-risk-contract-mismatch",
                "drawdown_unit": "percentage_points",
                "availability": {**reference["availability"], "runtime": "unavailable"},
            }
        return {
            **reference,
            **metadata,
            "enabled": enabled,
            "state": "disabled" if enabled is False else state.get("state") or "unavailable",
            "scale": state.get("entry_scale"),
            "drawdown_pct": state.get("drawdown_pct"),
            "equity": state.get("current_value"),
            "peak": state.get("peak_value"),
            "risk_as_of": state.get("as_of"),
            "reference_as_of": state.get("reference_as_of"),
            "risk_reason": state.get("reason"),
            "drawdown_unit": "percentage_points",
            "availability": {**reference["availability"], "runtime": "available"},
        }
    if risk.get("enabled") is False:
        return {
            **reference,
            "enabled": False,
            "state": "disabled",
            "availability": {**reference["availability"], "runtime": "available"},
        }
    return reference


def candles(rows, charts):
    names = set((charts or {}).get("main_plot", {}))
    for plot in (charts or {}).get("sub_plots", {}).values():
        names.update(plot)
    projected = {}
    for row in rows:
        at = int(datetime.fromisoformat(row["date"]).timestamp())
        projected[at] = {
            "time": at,
            **{name: row[name] for name in ("open", "high", "low", "close", "volume")},
            "indicators": {name: row[name] for name in sorted(names) if name in row},
            "signals": {
                name: bool(row[name]) if row.get(name) is not None else None
                for name in ("enter_long", "enter_short", "exit_long", "exit_short")
            },
        }
    if len(projected) != len(rows):
        logger.warning(
            "operator history contained %d duplicate chart timestamps", len(rows) - len(projected)
        )
    return [projected[at] for at in sorted(projected)]
