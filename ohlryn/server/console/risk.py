"""Read Vector reference artifacts without constructing a runtime RiskManager."""

import json
import math
import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO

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


#: The most a reference artifact may be. The producer writes one per strategy
#: and a long backtest's trade list is most of it.
_MAX_REFERENCE_BYTES = 64 * 1024 * 1024

#: What `assess_reference` reads from a document. A key the document lacks is
#: left out rather than set to None, because "absent" is one of the answers.
_ASSESSED = ("schema_version", "identity", "coverage", "data_start", "data_end", "generated_at")


@dataclass(frozen=True, slots=True)
class _Figures:
    """The numbers a status answer carries, worked out once per document."""

    trade_count: int
    has_simulated: bool
    drawdown: float | None
    basis: str
    equity: float | None
    peak: float | None


@dataclass(frozen=True, slots=True)
class _Summary:
    """What a status answer needs from one reference document, and nothing else.

    `figures` is None for a document whose trades or curve do not validate.
    That failure is only an error when the reference is otherwise available, so
    it is not decided here: such a request reads the file again and raises --
    on every request, as it did before there was a cache.
    """

    metadata: dict[str, Any]
    figures: _Figures | None


#: The status summary of each reference file, with the file it came from. The
#: screen asks for every strategy's status every ten seconds; parsing a file of
#: up to 64MB for that, on a file the producer only replaces when it refreshes
#: the reference, was work repeated on an unchanged file. What is kept is the
#: summary rather than the document: a parsed document is several times the
#: size of its file, held for as long as the process runs, once per strategy.
#:
#: Keyed by the opened file's inode, mtime and size. The producer replaces by
#: rename, which gives every generation a new inode; a file rewritten in place
#: changes its mtime. A request may race another to fill an entry, and the
#: loser has only parsed the same file twice.
_SUMMARIES: dict[Path, tuple[tuple[int, int, int, int], _Summary]] = {}

#: The trades last asked for, by (file, its stamp, pair, step). The chart asks
#: again for the same instrument while it is open; one answer is kept for that,
#: and only for a request naming a pair -- every pair's trades is the document
#: over again.
#:
#: One slot, read once and replaced whole. Requests run on worker threads, and
#: a check that read the slot again to return it could hand back what another
#: request had just put there: another pair's trades, or another strategy's.
_LAST_TRADES: list[tuple[tuple[Any, ...], tuple[list | None, list | None]] | None] = [None]


def _clean(symbol):
    return symbol.split(":", 1)[0].replace("/", "").replace("-", "").upper()


def _figures(document: dict[str, Any]) -> _Figures:
    """The status numbers, validated the way the answer always validated them."""

    trades = _read_trades(document["trades"])
    managed = _read_trades(document.get("risk_managed_trades", []))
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
    return _Figures(len(trades), bool(managed), drawdown, basis, equity, peak)


class _Opened:
    """One open reference file: its stamp, and its document once someone needs it.

    Everything one request learns comes from this file, not from whatever the
    name points at by the time it asks again -- the summary and the trades
    beside it are the same generation.
    """

    __slots__ = ("_document", "_source", "path", "stamp")

    def __init__(self, path: Path, source: BinaryIO) -> None:
        status = os.fstat(source.fileno())
        self.path = path
        self.stamp = (status.st_dev, status.st_ino, status.st_mtime_ns, status.st_size)
        self._source = source
        self._document: dict[str, Any] | None = None

    def document(self) -> dict[str, Any]:
        if self._document is None:
            self._source.seek(0)
            raw = self._source.read(_MAX_REFERENCE_BYTES + 1)
            if len(raw) > _MAX_REFERENCE_BYTES:
                raise ValueError("reference-artifact-too-large")
            document = json.loads(raw, parse_constant=_invalid_constant)
            if not isinstance(document, dict) or not isinstance(document.get("trades"), list):
                raise ValueError("invalid-reference-document")
            self._document = document
        return self._document

    def summary(self) -> _Summary:
        cached = _SUMMARIES.get(self.path)
        if cached is not None and cached[0] == self.stamp:
            return cached[1]
        document = self.document()
        try:
            figures: _Figures | None = _figures(document)
        except Exception:
            figures = None
        summary = _Summary({key: document[key] for key in _ASSESSED if key in document}, figures)
        _SUMMARIES[self.path] = (self.stamp, summary)
        return summary

    def figures(self, summary: _Summary) -> _Figures:
        # A document whose numbers did not validate raises here, as it did
        # before there was a summary to keep.
        return summary.figures or _figures(self.document())

    def trades(
        self, pair, include_trades, *, start=None, end=None
    ) -> tuple[list | None, list | None]:
        key = (
            self.path,
            self.stamp,
            None if pair is None else _clean(pair),
            include_trades,
            start,
            end,
        )
        last = _LAST_TRADES[0]
        if pair is not None and last is not None and last[0] == key:
            return last[1]
        document = self.document()

        def selected(trade):
            if pair is not None and _clean(trade.pair) != _clean(pair):
                return False
            if end is not None and trade.entry_date >= end:
                return False
            if start is not None and trade.exit_date is not None and trade.exit_date < start:
                return False
            return True

        answer = (
            [_trade(t, simulated=False) for t in _read_trades(document["trades"]) if selected(t)]
            if include_trades in ("step1", "both")
            else None,
            [
                _trade(t, simulated=True)
                for t in _read_trades(document.get("risk_managed_trades", []))
                if selected(t)
            ]
            if include_trades in ("step2", "both")
            else None,
        )
        if pair is not None:
            _LAST_TRADES[0] = (key, answer)
        return answer


def read_reference_status(
    strategy_id: str,
    directory: Path | None,
    *,
    pair=None,
    include_trades=None,
    start=None,
    end=None,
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
        source = path.open("rb")
    except FileNotFoundError:
        _SUMMARIES.pop(path, None)
        result.update(has_reference=False, reference_reason="reference-not-found")
        if failure:
            result.update(reference_reason="reference-refresh-failed", reference_failure=failure)
        return result
    with source:
        opened = _Opened(path, source)
        summary = opened.summary()
        metadata = summary.metadata
        result.update(
            has_reference=False,
            ref_data_end=metadata.get("data_end"),
            ref_generated_at=metadata.get("generated_at"),
            reference_identity=metadata.get("identity"),
        )
        state, reason = assess_reference(metadata, expected_identity)
        if failure:
            generated = metadata.get("generated_at")
            if generated is None or datetime.fromisoformat(
                failure["attempted_at"]
            ) >= datetime.fromisoformat(generated):
                result.update(
                    reference_reason="reference-refresh-failed", reference_failure=failure
                )
                return result
        result["availability"]["reference"] = state
        result["reference_reason"] = reason
        if state != "available":
            return result
        figures = opened.figures(summary)
        vanilla, simulated = (
            opened.trades(pair, include_trades, start=start, end=end)
            if include_trades
            else (None, None)
        )
    result.update(
        has_reference=True,
        has_simulated=figures.has_simulated,
        reference_trade_count=figures.trade_count,
        ref_data_end=metadata.get("data_end"),
        ref_generated_at=metadata.get("generated_at"),
        vanilla_trades=vanilla,
        simulated_trades=simulated,
        reference_drawdown_pct=figures.drawdown,
        reference_drawdown_basis=figures.basis,
        reference_equity=figures.equity,
        reference_peak=figures.peak,
        reference_reason=None,
        availability={"runtime": "unavailable", "reference": "available"},
    )
    return result
