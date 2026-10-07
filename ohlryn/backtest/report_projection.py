"""Vector report workflow projected from immutable Ohlryn ledgers.

No strategy import or replay happens here. Selection filters recorded trades;
account equity cannot be split without a persisted attribution path.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import numpy as np
import pandas as pd

from ohlryn.backtest import REPORT_DEFINITIONS, ArtifactReader
from ohlryn.backtest.artifacts import _thaw_json
from ohlryn.backtest.report_definitions import _annualized_r_multiple, _r_multiple_distribution
from ohlryn.backtest.report_summary import report_payload
from ohlryn.backtest.reporting import (
    CanonicalReportModel,
    DatasetAvailability,
    DatasetState,
    EquityPoint,
)

_SELECTION_REASON = (
    "Selected closed-trade net PnL contribution, booked at each final exit, "
    "on the account initial cash. Partial-exit PnL and costs are included at final exit; "
    "this is not intratrade cash timing, MTM equity or an independent strategy backtest."
)
_ALIASES = {
    "yearly_r_multiple": "annualized_r_multiple",
    "mdd": "mtm_mdd",
    "lowest_mdd": "intrabar_mdd",
    "trade_mdd": "realized_mdd",
    "total_commission": "commission_cost_total",
    "total_funding_fee": "funding_cost_total",
}


def _iso(value: Any) -> str | None:
    return value.isoformat() if value is not None else None


def _number(query: dict[str, list[str]], key: str, default: int, minimum: int, maximum: int) -> int:
    value = int(query.get(key, [str(default)])[0])
    if not minimum <= value <= maximum:
        raise ValueError(f"{key} must be between {minimum} and {maximum}")
    return value


class ReportProjection:
    def __init__(
        self, artifact: Path, *, data_dir: Path | None = None, workspace: Path | None = None
    ):
        self.model = ArtifactReader().read(artifact)
        manifest = json.loads((artifact / "manifest.json").read_text("utf-8"))
        self.spec = manifest["spec"]
        self.legacy_charts: Any = None
        self.legacy_chart_error: str | None = None
        self.workspace = workspace
        self.raw_manifest = manifest
        self.data_dir = data_dir.resolve() if data_dir is not None else None
        self.strategies = {s["id"]: s for s in self.spec.get("strategies", [])}
        self.price_cache: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.price_time_index: dict[tuple[str, str], pd.DatetimeIndex] = {}
        self.summary_cache: dict[tuple[tuple[str, ...], tuple[str, ...]], dict[str, Any]] = {}
        self.data_fingerprints = manifest["data_fingerprints"]
        self.artifact_path = artifact
        self.chart_descriptors = {
            (row["pair"], row["strategy_id"]): row for row in manifest.get("chart_frames", [])
        }
        self.chart_data_cache: dict[tuple[str, str], Any] = {}
        self.price_inputs = manifest.get("price_inputs", [])
        self.series_fingerprints = manifest.get("series_fingerprints", {})
        self.manifest: dict[str, Any] = {
            "run_id": self.model.source.run_id,
            "engine": self.model.source.backend.name if self.model.source.backend else "python",
            "start_date": _iso(self.model.equity[0].timestamp) if self.model.equity else "",
            "end_date": _iso(self.model.equity[-1].timestamp) if self.model.equity else "",
            "reporting_currency": self.model.source.reporting_currency,
            "pairs": [i["id"] for i in self.spec.get("instruments", [])],
            "strategies": list(self.strategies),
            "pair_strategies": [
                {"pair": pair, "strategy": sid}
                for sid, strategy in self.strategies.items()
                for pair in strategy.get("instrument_ids", [])
            ],
            "accounting": (
                "Canonical account equity; net trade PnL includes commission and funding. "
                "Slippage is already in fill prices."
            ),
            "chart_support": (
                "Verified run-input OHLCV and recorded strategy chart values. Legacy analysis "
                "requires explicitly selected original sources and matching receipts; "
                "no trading replay."
            ),
        }
        self.orders_by_trade: dict[str, list[Any]] = {}
        for order in self.model.orders:
            if order.trade_id is not None:
                self.orders_by_trade.setdefault(order.trade_id, []).append(order)
        self.r_report = REPORT_DEFINITIONS.build("gross-r-multiple", self.model)
        r_metrics = self.r_report.metrics
        self.r_scores: dict[str, float] = {
            row["trade_id"]: row["r_multiple"]
            for row in cast(list[dict[str, Any]], r_metrics["trade_r_multiples"].value or ())
        }
        self.r_reason = r_metrics["trade_r_multiples"].reason
        self.trades = [self._trade(trade) for trade in self.model.trades]
        self.scope_models: dict[tuple[tuple[str, ...], tuple[str, ...]], CanonicalReportModel] = {}

    def _trade(self, trade: Any) -> dict[str, Any]:
        orders = self.orders_by_trade.get(trade.trade_id, [])
        equity = self.model.equity_columns()
        entry_equity = None
        if trade.opened_at is not None and len(equity):
            index = (
                int(
                    np.searchsorted(
                        equity.timestamps,
                        pd.Timestamp(trade.opened_at).as_unit("us").asm8,
                        side="right",
                    )
                )
                - 1
            )
            entry_equity = float(equity.equity[max(index, 0)])
        return_reason = "Entry account equity or trade result was not recorded."
        closing = [order for order in orders if order.effect in {"reduce", "close"}]
        quantity = sum(float(order.quantity or 0) for order in closing)
        exit_price = (
            sum(float(order.fill_price or 0) * float(order.quantity or 0) for order in closing)
            / quantity
            if quantity
            else None
        )
        return {
            "trade_id": trade.trade_id,
            "pair": trade.instrument_id,
            "strategy_id": trade.strategy_id,
            "side": trade.side,
            "entry_date": _iso(trade.opened_at),
            "exit_date": _iso(trade.closed_at),
            "entry_price": trade.initial_entry_price or trade.entry_execution_price,
            "exit_price": exit_price if trade.closed_at is not None else None,
            "pnl": trade.net_pnl,
            "gross_pnl": trade.gross_pnl,
            "entry_equity": entry_equity,
            "pnl_pct": trade.net_pnl / entry_equity * 100
            if trade.net_pnl is not None and entry_equity
            else None,
            "gross_return_pct": trade.gross_pnl / entry_equity * 100
            if trade.gross_pnl is not None and entry_equity
            else None,
            "r_multiple": self.r_scores.get(trade.trade_id),
            "return_reason": None if trade.net_pnl is not None and entry_equity else return_reason,
            "r_reason": self.r_reason if trade.trade_id not in self.r_scores else None,
            "return_basis": (
                "Net PnL / original account equity at entry; R uses the canonical gross risk score."
            ),
            "orders": [
                {
                    "order_id": order.event_id,
                    "timestamp": _iso(order.timestamp),
                    "position_effect": order.effect,
                    "price": order.requested_price,
                    "avg_price": order.fill_price,
                    "amount": order.quantity,
                    "realized_pnl": order.realized_pnl,
                }
                for order in orders
            ],
        }

    def _scope(self, query: dict[str, list[str]]) -> tuple[list[str], list[str]]:
        def values(name: str) -> list[str]:
            return [item for value in query.get(name, []) for item in value.split(",") if item]

        pairs, strategies = values("pairs"), values("strategies")
        for selected, known, label in (
            (pairs, self.manifest["pairs"], "pair"),
            (strategies, self.manifest["strategies"], "strategy"),
        ):
            if set(selected) - set(known):
                raise ValueError(f"unknown {label} selection")
        return (
            [] if set(pairs) == set(self.manifest["pairs"]) else pairs,
            [] if set(strategies) == set(self.manifest["strategies"]) else strategies,
        )

    def _selected(self, pairs: list[str], strategies: list[str]) -> list[dict[str, Any]]:
        return [
            t
            for t in self.trades
            if (not pairs or t["pair"] in pairs)
            and (not strategies or t["strategy_id"] in strategies)
        ]

    def summary(self, pairs: list[str], strategies: list[str]) -> dict[str, Any]:
        key = (tuple(sorted(set(pairs))), tuple(sorted(set(strategies))))
        if key in self.summary_cache:
            return self.summary_cache[key]
        model = self._scope_model(pairs, strategies)
        selected = self._selected(pairs, strategies)
        trade_context = replace(
            model, equity=self.model.equity, equity_availability=self.model.equity_availability
        )
        reports = []
        for name in REPORT_DEFINITIONS.definition_ids():
            if name == "generic-summary" and not model.equity:
                continue
            context = (
                trade_context
                if name in {"gross-trade-quality", "gross-r-multiple", "trade-quality"}
                else model
            )
            report = REPORT_DEFINITIONS.build(name, context)
            if name == "gross-r-multiple" and (pairs or strategies):
                scores = [
                    self.r_scores[t.trade_id] for t in context.trades if t.trade_id in self.r_scores
                ]
                scored = tuple(t for t in context.trades if t.trade_id in self.r_scores)
                distribution = _r_multiple_distribution(
                    scored, scores or None, self.r_reason or "no-scored-trades"
                )
                r_metrics = {**report.metrics, **distribution}
                r_metrics["annualized_r_multiple"] = _annualized_r_multiple(
                    r_metrics["mean_r_multiple"], r_metrics["annual_trade_frequency"]
                )
                report = replace(report, metrics=r_metrics)
            reports.append(report_payload(report))
        metrics = {name: metric for report in reports for name, metric in report["metrics"].items()}
        # UI counts/wins/profit factor use net results consistently with group tables.
        metrics.update(
            report_payload(REPORT_DEFINITIONS.build("trade-quality", trade_context))["metrics"]
        )
        if not model.equity:
            for name in ("roi", "mtm_mdd"):
                metrics[name] = {
                    "state": "unavailable",
                    "value": None,
                    "reason": model.equity_availability.reason,
                }
        summary = {name: metric["value"] for name, metric in metrics.items()}
        for alias, name in _ALIASES.items():
            summary[alias] = summary.get(name)
            metrics[alias] = metrics[name]
        # Group tables label their net ledger semantics; no filtered replay.
        for field, key_name in (("pair", "pair_stats"), ("strategy_id", "strategy_stats")):
            groups = {}
            for group in dict.fromkeys(t[field] for t in selected if t[field] is not None):
                trades = [t for t in selected if t[field] == group and t["pnl"] is not None]
                winning = sum(t["pnl"] for t in trades if t["pnl"] > 0)
                losing = -sum(t["pnl"] for t in trades if t["pnl"] < 0)
                groups[group] = {
                    "trade_count": len(trades),
                    "win_rate": sum(t["pnl"] > 0 for t in trades) / len(trades) * 100
                    if trades
                    else None,
                    "pnl": sum(t["pnl"] for t in trades),
                    "profit_factor": winning / losing if losing else None,
                    "long_pnl": sum(t["pnl"] for t in trades if t["side"] == "long"),
                    "short_pnl": sum(t["pnl"] for t in trades if t["side"] == "short"),
                }
            summary[key_name] = groups
        # Every unavailable UI field carries a reason, including absent legacy fields.
        for name in ("yearly_r_multiple", "mean_r_multiple", "avg_trade_return"):
            if name not in metrics:
                metrics[name] = {
                    "state": "unavailable",
                    "value": None,
                    "reason": "No equivalent canonical metric is available.",
                }
                summary[name] = None
        summary["availability"] = metrics
        summary["accounting"] = (
            _SELECTION_REASON if pairs or strategies else self.manifest["accounting"]
        )
        summary["curve_basis"] = (
            "closed_trade_net_contribution" if pairs or strategies else "canonical_account"
        )
        summary["trade_return_basis"] = (
            "Average trade return and R are gross; "
            "trade PnL % is net / original entry account equity."
        )
        self.summary_cache[key] = summary
        return summary

    def _scope_model(self, pairs: list[str], strategies: list[str]) -> CanonicalReportModel:
        if not (pairs or strategies):
            return self.model
        key = (tuple(sorted(set(pairs))), tuple(sorted(set(strategies))))
        if key in self.scope_models:
            return self.scope_models[key]
        ids = {t["trade_id"] for t in self._selected(pairs, strategies)}
        trades = tuple(t for t in self.model.trades if t.trade_id in ids)
        reason = None
        initial = self.spec["account"].get("initial_cash")
        if not self.model.equity or not isinstance(initial, (int, float)) or initial <= 0:
            reason = (
                "Contribution requires the original observation window and positive initial cash."
            )
        elif any(t.net_pnl is None or t.closed_at is None for t in trades):
            reason = (
                "Contribution requires net PnL and final exit times for every selected trade; "
                "open-trade cash attribution was not persisted."
            )
        points: list[EquityPoint] = []
        if reason is None:
            start, end = self.model.equity[0].timestamp, self.model.equity[-1].timestamp
            events: dict[Any, float] = {}
            for trade in trades:
                events[trade.closed_at] = events.get(trade.closed_at, 0) + float(
                    cast(float, trade.net_pnl)
                )
            # Preserve exit instants even when the first close precedes the first
            # account mark. A synthetic baseline carries no execution event.
            baseline = min([start, *events])
            if baseline in events:
                baseline -= timedelta(seconds=1)
            # Annual risk rebases at its first observation. Carry the flat
            # contribution into each calendar year so its first later exit
            # is measured as an in-year change rather than discarded as carry.
            for year in range(baseline.year + 1, end.year + 1):
                boundary = datetime(year, 1, 1, tzinfo=UTC)
                events.setdefault(boundary, 0)
            value = float(initial)
            points.append(EquityPoint(baseline, value, realized_equity=value))
            for moment, pnl in sorted(events.items()):
                value += pnl
                points.append(EquityPoint(moment, value, realized_equity=value))
            if points[-1].timestamp < end:
                points.append(EquityPoint(end, value, realized_equity=value))
        model = replace(
            self.model,
            source=replace(self.model.source, account_trade_mdd=False),
            trades=trades,
            orders=tuple(o for o in self.model.orders if o.trade_id in ids),
            equity=tuple(points),
            equity_availability=DatasetAvailability(DatasetState.UNAVAILABLE, reason)
            if reason
            else DatasetAvailability(DatasetState.PRESENT),
            costs=(),
            costs_availability=DatasetAvailability(
                DatasetState.UNAVAILABLE,
                "Commission/funding components lack trade attribution; "
                "selected total cost is gross minus net trade PnL.",
            ),
        )
        self.scope_models[key] = model
        return model

    def periods(self, pairs: list[str], strategies: list[str], period: str) -> list[dict[str, Any]]:
        if period not in {"daily", "weekly", "monthly", "yearly"}:
            raise ValueError("period must be daily, weekly, monthly or yearly")
        selected = self._selected(pairs, strategies)
        model = self._scope_model(pairs, strategies)

        def label(moment: Any) -> str:
            moment = pd.Timestamp(moment)
            if period == "daily":
                return moment.strftime("%Y-%m-%d")
            if period == "weekly":
                return (moment - pd.Timedelta(days=moment.dayofweek)).strftime("%Y-%m-%d")
            return moment.strftime("%Y-%m" if period == "monthly" else "%Y")

        rows: dict[str, dict[str, Any]] = {}
        if model.equity:
            if period in {"monthly", "yearly"}:
                metric = REPORT_DEFINITIONS.build("growth-profile", model).metrics[
                    f"{period}_returns"
                ]
                for point in cast(list[dict[str, Any]], metric.value or ()):
                    rows[point["period"]] = {
                        "period": point["period"],
                        "return_pct": point["return"],
                    }
            else:
                previous = float(model.equity[0].equity) if model.equity else 0
                buckets: dict[str, list[float]] = {}
                for observation in model.equity:
                    buckets.setdefault(label(observation.timestamp), []).append(
                        float(observation.equity)
                    )
                for name, values in buckets.items():
                    rows[name] = {
                        "period": name,
                        "return_pct": (values[-1] / previous - 1) * 100 if previous > 0 else None,
                    }
                    previous = values[-1]
        for trade in selected:
            # Closed-trade period stats: open positions remain in the trade ledger.
            if trade["exit_date"] is None:
                continue
            name = label(trade["exit_date"])
            row = rows.setdefault(
                name, {"period": name, "return_pct": None, "reason": _SELECTION_REASON}
            )
            row.setdefault("trade_count", 0)
            row.setdefault("wins", 0)
            row["trade_count"] += 1
            row["wins"] += bool(trade["pnl"] is not None and trade["pnl"] > 0)
            side = trade["side"]
            if side in {"long", "short"}:
                row[f"{side}_trade_count"] = row.get(f"{side}_trade_count", 0) + 1
                row[f"{side}_wins"] = row.get(f"{side}_wins", 0) + bool(
                    trade["pnl"] is not None and trade["pnl"] > 0
                )
            row["net_pnl"] = row.get("net_pnl", 0) + (trade["pnl"] or 0)
        for row in rows.values():
            count = row.setdefault("trade_count", 0)
            row["win_rate_pct"] = row.pop("wins", 0) / count * 100 if count else None
            for side in ("long", "short"):
                side_count = row.setdefault(f"{side}_trade_count", 0)
                row[f"{side}_win_rate_pct"] = (
                    row.pop(f"{side}_wins", 0) / side_count * 100 if side_count else None
                )
        if period == "yearly":
            risk = REPORT_DEFINITIONS.build("annual-drawdown-profile", model).metrics
            for field, name in (
                ("mdd_pct", "annual_mtm_drawdown"),
                ("lowest_mdd_pct", "annual_intrabar_drawdown"),
                ("trade_mdd_pct", "annual_realized_drawdown"),
            ):
                metric = risk[name]
                risk_values = {
                    r["period"]: r["drawdown"]
                    for r in cast(list[dict[str, Any]], metric.value or ())
                }
                for row in rows.values():
                    row[field] = risk_values.get(row["period"])
                    row.setdefault("availability", {})[field] = (
                        metric.reason or "Year has no measurable equity path."
                        if row[field] is None
                        else None
                    )
        return [rows[key] for key in sorted(rows)]

    def mdd(
        self, pairs: list[str], strategies: list[str], query: dict[str, list[str]]
    ) -> dict[str, Any]:
        mode = query.get("mode", ["equity"])[0]
        if mode not in {"equity", "lowest", "trade"}:
            raise ValueError("mode must be equity, lowest or trade")
        model = self._scope_model(pairs, strategies)
        if not model.equity:
            return {
                "mode": mode,
                "resolution": "raw",
                "max_drawdown_pct": None,
                "points": [],
                "periods": [],
                "reason": model.equity_availability.reason,
            }
        peak = None
        peak_time = None
        episode: dict[str, Any] | None = None
        episodes: list[dict[str, Any]] = []
        points: list[dict[str, Any]] = []
        for point in model.equity:
            value = (
                point.equity
                if mode == "equity" or (mode == "trade" and model.source.account_trade_mdd)
                else point.min_equity
                if mode == "lowest"
                else point.realized_equity
            )
            if value is None:
                return {
                    "mode": mode,
                    "resolution": "raw",
                    "max_drawdown_pct": None,
                    "points": [],
                    "periods": [],
                    "reason": "Requested equity mark was not persisted.",
                }
            benchmark = point.equity if mode == "lowest" else value
            if peak is None or benchmark >= peak:
                peak, peak_time = benchmark, point.timestamp
            drawdown = min(0, (value / peak - 1) * 100) if peak and peak > 0 else None
            points.append(
                {
                    "timestamp": _iso(point.timestamp),
                    "value": value,
                    "hwm": peak,
                    "drawdown_pct": drawdown,
                }
            )
            if drawdown is not None and drawdown < 0:
                if episode is None:
                    episode = {
                        "start": _iso(peak_time),
                        "trough": _iso(point.timestamp),
                        "recovery": None,
                        "drawdown_pct": drawdown,
                    }
                elif drawdown < episode["drawdown_pct"]:
                    episode.update(trough=_iso(point.timestamp), drawdown_pct=drawdown)
            elif episode is not None:
                episode["recovery"] = _iso(point.timestamp)
                episodes.append(episode)
                episode = None
        if episode is not None:
            episodes.append(episode)
        for item in episodes:
            end = item["recovery"] or points[-1]["timestamp"]
            item["duration_days"] = (
                pd.Timestamp(end) - pd.Timestamp(item["start"])
            ).total_seconds() / 86400
        worst = min(
            (p["drawdown_pct"] for p in points if p["drawdown_pct"] is not None), default=None
        )
        resolution = query.get("resolution", ["auto"])[0]
        frequencies = {"1h": "h", "1d": "D", "1w": "W", "1m": "M", "1y": "Y"}
        if resolution not in {"raw", "auto", *frequencies}:
            raise ValueError("unknown drawdown resolution")
        if resolution != "raw" and points:
            # Preserve exact evidence for the worst five episodes, plus global
            # asset extremes, regardless of calendar or budget sampling.
            important = {points[0]["timestamp"], points[-1]["timestamp"]}
            for item in sorted(episodes, key=lambda e: e["drawdown_pct"])[:5]:
                important.update((item["start"], item["trough"], item["recovery"]))
            keep = {i for i, point in enumerate(points) if point["timestamp"] in important}
            keep.add(max(range(len(points)), key=lambda i: points[i]["value"]))
            keep.add(min(range(len(points)), key=lambda i: points[i]["value"]))
            # Lowest marks can be small at the instant the close sets a new
            # high, so the value extrema alone do not preserve this HWM step.
            keep.add(max(range(len(points)), key=lambda i: points[i]["hwm"]))
            buckets: list[list[int]] = []
            if resolution == "auto":
                budget = _number(query, "point_budget", 2000, 50, 10000)
                # Up to five representatives per bucket, with room reserved for
                # episode evidence. Every bucket keeps its original value/HWM/DD.
                count = max(1, (budget - len(keep)) // 5)
                stride = max(1, (len(points) + count - 1) // count)
                buckets = [
                    list(range(i, min(i + stride, len(points))))
                    for i in range(0, len(points), stride)
                ]
            else:
                calendar_buckets: dict[str, list[int]] = {}
                for index, sample in enumerate(points):
                    stamp = pd.Timestamp(sample["timestamp"]).tz_localize(None)
                    calendar_buckets.setdefault(
                        str(stamp.to_period(frequencies[resolution])), []
                    ).append(index)
                buckets = list(calendar_buckets.values())
            for indices in buckets:
                keep.update(
                    (
                        indices[0],
                        indices[-1],
                        min(
                            indices,
                            key=lambda i: (
                                points[i]["drawdown_pct"]
                                if points[i]["drawdown_pct"] is not None
                                else 0
                            ),
                        ),
                        min(indices, key=lambda i: points[i]["value"]),
                        max(indices, key=lambda i: points[i]["value"]),
                    )
                )
            points = [points[i] for i in sorted(keep)]
        return {
            "mode": mode,
            "resolution": resolution,
            "max_drawdown_pct": worst,
            "points": points,
            "periods": episodes,
            "reason": _SELECTION_REASON if pairs or strategies else None,
            "basis": "closed_trade_net_contribution"
            if pairs or strategies
            else "canonical_account",
        }

    def candles(self, query: dict[str, list[str]]) -> dict[str, Any]:
        pair, sid = query.get("pair", [None])[0], query.get("strategy", [None])[0]
        if (
            pair is None
            or sid is None
            or {"pair": pair, "strategy": sid} not in self.manifest["pair_strategies"]
        ):
            raise ValueError("unknown pair/strategy chart")
        strategy = self.strategies[sid]
        key = (pair, sid)
        if key not in self.price_cache:
            self.price_cache[key] = self._load_prices(pair, strategy)
        all_records = self.price_cache[key]
        chart = self.chart_data_cache.get(key)
        if key in self.chart_descriptors:
            if key not in self.chart_data_cache:
                from ohlryn.backtest.report_chart_data import read_chart_data

                restored = read_chart_data(self.artifact_path, self.chart_descriptors[key])
                restored.merge(all_records)
                self.chart_data_cache[key] = restored
            chart = self.chart_data_cache[key]
        indicator_reason = None
        if chart is None and self.workspace is not None and self.data_dir is not None:
            if self.legacy_chart_error is None:
                try:
                    if self.legacy_charts is None:
                        from ohlryn.backtest.report_chart_restore import LegacyChartRestore

                        self.legacy_charts = LegacyChartRestore(
                            self.raw_manifest,
                            self.workspace,
                            self.data_dir,
                            self.manifest["start_date"],
                            self.manifest["end_date"],
                        )
                    chart = self.legacy_charts.read(pair, sid)
                    if chart is not None:
                        chart.merge(all_records)
                        self.chart_data_cache[key] = chart
                except (ValueError, OSError, KeyError) as error:
                    self.legacy_chart_error = str(error)
            indicator_reason = self.legacy_chart_error
        if key not in self.price_time_index:
            self.price_time_index[key] = pd.DatetimeIndex(
                [record["timestamp"] for record in all_records], tz="UTC"
            )
        index = self.price_time_index[key]
        before = query.get("before", [None])[0]
        after = query.get("after", [None])[0]
        if before and after:
            raise ValueError("before and after cannot be combined")
        start, end = 0, len(all_records)
        if before or after:
            cutoff = pd.Timestamp(before or after)
            if cutoff.tz is None:
                raise ValueError("price cursor must carry a timezone")
            if before:
                end = int(index.searchsorted(cutoff, side="left"))
            else:
                start = int(index.searchsorted(cutoff, side="right"))
        limit = _number(query, "limit", 1500, 1, 5000)
        page = (
            all_records[start : min(start + limit, end)]
            if after
            else all_records[max(start, end - limit) : end]
        )
        has_older = bool(page and page[0]["timestamp"] != all_records[0]["timestamp"])
        has_newer = bool(page and page[-1]["timestamp"] != all_records[-1]["timestamp"])
        trades = self._selected([pair], [sid])
        page_start = pd.Timestamp(page[0]["timestamp"]) if page else None
        page_end = pd.Timestamp(page[-1]["timestamp"]) if page else None
        visible_trades = [
            trade
            for trade in trades
            if page
            and (trade["entry_date"] is None or pd.Timestamp(trade["entry_date"]) <= page_end)
            and (trade["exit_date"] is None or pd.Timestamp(trade["exit_date"]) >= page_start)
        ]
        return {
            "pair": pair,
            "strategy": sid,
            "timeframe": strategy["timeframe"],
            "charts": _thaw_json(chart.charts) if chart is not None else {},
            "indicator_unavailable": dict(chart.unavailable)
            if chart is not None
            else {
                "*": indicator_reason
                or "Analysis values were not persisted; "
                "provide --workspace to verify original sources."
            },
            "data": page,
            "has_more": has_older,
            "next_before": page[0]["timestamp"] if has_older else None,
            "has_newer": has_newer,
            "next_after": page[-1]["timestamp"] if has_newer else None,
            "trade_summary": {
                "trade_count": len(trades),
                "win_rate_pct": sum(t["pnl"] is not None and t["pnl"] > 0 for t in trades)
                / len(trades)
                * 100
                if trades
                else None,
                "total_pnl": sum(t["pnl"] or 0 for t in trades),
                "total_pnl_pct": None,
            },
            "trades": visible_trades,
        }

    def _load_prices(self, pair: str, strategy: dict[str, Any]) -> list[dict[str, Any]]:
        if self.data_dir is None:
            raise ValueError(
                "Price chart unavailable: reopen with --data pointing to the original run inputs."
            )
        from ohlryn.backtest.report_prices import verified_prices

        return verified_prices(
            self.spec,
            pair=pair,
            timeframe=strategy["timeframe"],
            data_dir=self.data_dir,
            start=self.manifest["start_date"],
            end=self.manifest["end_date"],
            expected_fingerprint=self.data_fingerprints.get(pair),
            backend=self.manifest["engine"],
            price_inputs=self.price_inputs,
            series_fingerprints=self.series_fingerprints,
        )

    def query(self, route: str, query: dict[str, list[str]]) -> Any:
        pairs, strategies = self._scope(query)
        if route == "manifest":
            return self.manifest
        if route == "summary":
            return self.summary(pairs, strategies)
        if route == "export":
            return {
                "manifest": self.manifest,
                "summary": self.summary(pairs, strategies),
                "trades": self._selected(pairs, strategies),
            }
        if route == "trades":
            trades = self._selected(pairs, strategies)
            limit = _number(query, "limit", 25, 1, 200)
            offset = _number(query, "offset", 0, 0, 1_000_000_000)
            return {
                "data": trades[offset : offset + limit],
                "total": len(trades),
                "offset": offset,
                "limit": limit,
            }
        if route == "periods":
            return self.periods(pairs, strategies, query.get("period", ["monthly"])[0])
        if route == "yearly-detail":
            return self.periods(pairs, strategies, "yearly")
        if route == "equity":
            model = self._scope_model(pairs, strategies)
            return {
                "state": str(model.equity_availability.state),
                "reason": model.equity_availability.reason
                or (_SELECTION_REASON if pairs or strategies else None),
                "basis": "closed_trade_net_contribution"
                if pairs or strategies
                else "canonical_account",
                "points": [
                    {
                        "timestamp": _iso(p.timestamp),
                        "equity": p.equity,
                        "min_equity": p.min_equity,
                        "realized_equity": p.realized_equity,
                    }
                    for p in model.equity
                ],
            }
        if route == "mdd":
            return self.mdd(pairs, strategies, query)
        if route == "candles":
            return self.candles(query)
        raise KeyError(route)
