"""A small, JSON-serializable projection of a completed run's report.

Kept forever beside a candidate in ``ohlryn.deployment.local_store``, unlike
the full raw run artifact (trades/equity), because it costs almost nothing
and is all a before/after comparison at deploy time needs. Reuses the same
``CanonicalReportModel``/``REPORT_DEFINITIONS`` the ``ohlryn backtest``/
``ohlryn report`` commands already build -- no metric here is computed twice,
and ``report_payload`` is the same projection ``ohlryn report`` prints, so
the two commands cannot drift into different shapes for the same report.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pandas as pd

from ohlryn.backtest import REPORT_DEFINITIONS, ArtifactReader
from ohlryn.backtest.report_render import plain_value

__all__ = ["report_payload", "summarize_run"]


def report_payload(report: object) -> dict[str, Any]:
    """Project one report onto plain JSON, keeping each metric's availability.

    A metric that is absent, not applicable, or undefined says so here.
    Flattening those to a number would hand the reader a value the run never
    supported.
    """

    metrics = {
        name: {
            "state": str(metric.state),
            "value": plain_value(metric.value),
            "unit": metric.unit,
            "reason": metric.reason,
        }
        for name, metric in report.metrics.items()  # type: ignore[attr-defined]
    }
    return {
        "definition_id": report.definition_id,  # type: ignore[attr-defined]
        "definition_version": report.definition_version,  # type: ignore[attr-defined]
        "run_id": report.source.run_id,  # type: ignore[attr-defined]
        "reporting_currency": report.source.reporting_currency,  # type: ignore[attr-defined]
        "metrics": metrics,
    }


def summarize_run(run_directory: Path) -> dict[str, Any]:
    """Every report definition's metrics for one run, projected onto plain JSON."""

    model = ArtifactReader().read(run_directory)
    timestamps = model.equity_columns().timestamps
    period = None
    if timestamps.size:
        period = {
            "start": pd.Timestamp(timestamps[0]).tz_localize("UTC").isoformat(),
            "end": pd.Timestamp(timestamps[-1]).tz_localize("UTC").isoformat(),
        }
    return {
        "period": period,
        "reports": [report_payload(report) for report in REPORT_DEFINITIONS.build_all(model)],
    }
