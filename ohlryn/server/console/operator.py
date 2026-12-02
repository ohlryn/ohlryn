"""Pure projections from native operator observation facts to console DTOs."""

import logging
import re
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
    strategy_id = strategy["strategy_id"].casefold()
    id_parts = re.split(r"[._-]+", strategy_id)
    score_keys = ("score", f"_{strategy_id}", *(f"_{part}" for part in id_parts if part))

    def score(row):
        ranking = row.get("ranking_data") or {}
        for key in score_keys:
            value = ranking.get(key)
            if isinstance(value, int | float) and not isinstance(value, bool):
                return value
        return None

    # Only scored candidates belong to a score-based universe. Keep the full
    # list for strategies that do not publish ranking scores.
    ranked = [(row, score(row)) for row in candidates]
    scored = [(row, value) for row, value in ranked if value is not None]
    for row, value in scored or ranked:
        instrument = row["instrument_id"]
        ranking = row.get("ranking_data") or {}
        entries.append(
            {
                "pair": instrument,
                "score": value,
                "side": selected[instrument]["side"].upper() if instrument in selected else None,
                "is_position": instrument in held,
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
        "last_rebalance": selection.get("last_rebalance"),
        # How many of this strategy's instruments the run has analysis for. The
        # document says whether each one holds analysis rather than carrying it.
        "cached_pairs": sum(instrument["analyzed"] for instrument in strategy["instruments"]),
        "open_positions": len(held),
        "availability": {
            "selection": "available" if recorded else "unavailable",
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
