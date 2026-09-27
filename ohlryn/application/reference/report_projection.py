"""Reference-artifact report projections, native to Ohlryn's own engine output.

Vector's reference producer used to import ``calculate_trade_mdd``/
``equity_curve_points`` from ``vector_backtester.simulator`` -- but those two
functions never actually touched Vector's own Trade/RiskManager classes. They
operated on the equity frame ``ohlryn.backtest.engine.checkpoint``'s own
``run_checkpointed`` already returns, and ``calculate_trade_mdd`` in
particular was already nothing but a call into Ohlryn's own canonical report
machinery (``build_report_model`` + ``REPORT_DEFINITIONS``). Q4 moves that
one call here instead of through Vector's adapter, so the reference path
never imports ``vector_backtester`` at all.
"""

from __future__ import annotations

from typing import Any

import pandas as pd

from ohlryn.backtest import DRAWDOWN_PROFILE_DEFINITION_ID, REPORT_DEFINITIONS, ReportSourceIdentity
from ohlryn.backtest.reporting import DatasetState, build_report_model

__all__ = ["calculate_trade_mdd", "equity_curve_points"]


def equity_curve_points(equity_curve: pd.DataFrame | None) -> list[dict[str, Any]]:
    """Project a native engine equity frame into ``.ref.json`` observations.

    Field names (``timestamp``/``equity``/``capital``/``min_equity``) match
    what every existing reference artifact already has on disk -- this is a
    read path Console and other consumers depend on, so the shape is fixed by
    that existing contract, not chosen fresh here.
    """

    if equity_curve is None or len(equity_curve) == 0:
        return []
    series = equity_curve["equity"] if "equity" in equity_curve.columns else equity_curve.iloc[:, 0]
    extras = {
        key: equity_curve[key].to_numpy()
        for key in ("capital", "min_equity")
        if key in equity_curve.columns
    }
    points: list[dict[str, Any]] = []
    for index, (timestamp, value) in enumerate(series.items()):
        point: dict[str, Any] = {
            "timestamp": pd.Timestamp(timestamp).isoformat(),
            "equity": float(value),
        }
        for key, values in extras.items():
            point[key] = float(values[index])
        points.append(point)
    return points


def _require_column(equity_curve: pd.DataFrame, name: str) -> pd.Series:
    """Read one equity mark column, refusing a gap instead of reporting no loss.

    Vector's own ``_project_equity`` made this same refusal, for the same
    reason: a missing ``realized_mdd`` narrows to ``0.0`` further down this
    module, which reads as "no drawdown occurred" when the true answer is
    "this could not be computed" -- a dangerous silent default for a risk
    metric. Not live today (Ohlryn's own engine always emits both columns),
    but the fail-closed check should not depend on that staying true forever.
    """

    if name not in equity_curve.columns:
        raise ValueError(f"equity curve is missing required column: {name}")
    column = equity_curve[name]
    if column.isna().any():
        raise ValueError(f"equity curve column has unmarked observations: {name}")
    return column


def _canonical_equity_records(equity_curve: pd.DataFrame) -> list[dict[str, Any]]:
    """The same frame, in the closed record shape ``build_report_model`` reads.

    Distinct from ``equity_curve_points``: that one preserves the on-disk
    ``.ref.json`` field names and timestamp format (``capital``, ``+00:00``),
    this one maps to the canonical dataset's field names (``realized_equity``)
    and its strict ``...Z`` timestamp suffix the report definitions require.
    """

    _require_column(equity_curve, "min_equity")
    _require_column(equity_curve, "capital")
    records: list[dict[str, Any]] = []
    for point in equity_curve_points(equity_curve):
        timestamp = pd.Timestamp(point["timestamp"]).isoformat(timespec="microseconds")
        record = {
            "timestamp": timestamp.replace("+00:00", "Z"),
            "equity": point["equity"],
            "min_equity": point["min_equity"],
            "realized_equity": point["capital"],
        }
        records.append(record)
    return records


def calculate_trade_mdd(equity_curve: pd.DataFrame | None) -> float | None:
    """The realized max drawdown (%) canonical reporting would show for this run.

    Built from **one** report definition, not the full canonical metric set:
    the full set bootstraps unrelated confidence intervals and enforces
    unrelated dataset requirements a bare equity curve cannot satisfy. This
    mirrors exactly what Vector's own ``calculate_trade_mdd`` did, just
    against Ohlryn's own ``build_report_model`` instead of an adapter over it.
    """

    if equity_curve is None or len(equity_curve) == 0:
        return None
    model = build_report_model(
        ReportSourceIdentity.unpublished("reference-in-memory", reporting_currency="USD"),
        trades=[],
        equity=_canonical_equity_records(equity_curve),
    )
    metric = REPORT_DEFINITIONS.build(DRAWDOWN_PROFILE_DEFINITION_ID, model).metrics["realized_mdd"]
    value = metric.value
    if metric.state != DatasetState.PRESENT or not isinstance(value, (int, float)):
        return 0.0
    return round(float(value), 2)
