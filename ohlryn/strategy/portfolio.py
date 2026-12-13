"""One immutable, durable target shared by research and live execution.

Strategies own signal time, input windows and weights. Candle strategies may
delegate request identity to this module. Engines admit targets only after
publishing the whole universe, before any lifecycle callback.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from ohlryn.models.trade import PositionSide
from ohlryn.signal_inputs import signal_payload

if TYPE_CHECKING:
    from ohlryn.data.signal_inputs import SignalData
    from ohlryn.strategy.base import IStrategy


class PortfolioTargetError(ValueError):
    """The full target cannot be established; no position may be mutated."""


def _include_unrealized(capital_basis: str) -> bool:
    """Translate the existing capital_basis setting to get_capital's bool option."""
    if capital_basis not in ("realized", "account_equity"):
        raise PortfolioTargetError("capital_basis must be realized or account_equity")
    return capital_basis == "account_equity"


@dataclass(frozen=True)
class PortfolioRequest:
    signal_at: datetime
    revision: str
    data_fingerprint: str
    data_through: datetime
    long_count: int | None
    short_count: int | None
    deadband: float
    next_rebalance_at: datetime | None = None

    def __post_init__(self) -> None:
        for instant in (self.signal_at, self.data_through):
            if (
                not isinstance(instant, datetime)
                or instant.tzinfo is None
                or instant.utcoffset() is None
            ):
                raise PortfolioTargetError("portfolio timestamps must be timezone aware")
        if self.next_rebalance_at is not None and (
            not isinstance(self.next_rebalance_at, datetime)
            or self.next_rebalance_at.tzinfo is None
            or self.next_rebalance_at.utcoffset() is None
            or self.next_rebalance_at <= self.data_through
        ):
            raise PortfolioTargetError(
                "next rebalance must be timezone aware and after signal availability"
            )
        if self.data_through <= self.signal_at:
            raise PortfolioTargetError("portfolio data must include the closed signal bar")
        if not self.revision or not self.data_fingerprint:
            raise PortfolioTargetError("portfolio needs code/config and data identities")
        if any(
            value is not None and (type(value) is not int or value < 0)
            for value in (self.long_count, self.short_count)
        ):
            raise PortfolioTargetError("portfolio slot counts must be nonnegative integers")
        if not math.isfinite(self.deadband) or not 0 <= self.deadband < 1:
            raise PortfolioTargetError("portfolio deadband must be in [0, 1)")

    def document(self) -> dict[str, Any]:
        document = {
            **asdict(self),
            "signal_at": self.signal_at.isoformat(),
            "data_through": self.data_through.isoformat(),
        }
        # Keep existing v1 targets readable with their original identity.
        if self.next_rebalance_at is None:
            document.pop("next_rebalance_at")
        else:
            document["next_rebalance_at"] = self.next_rebalance_at.isoformat()
        return document


@dataclass(frozen=True)
class PortfolioWeight:
    instrument_id: str
    side: PositionSide
    weight: float


@dataclass(frozen=True)
class PortfolioTarget:
    strategy_id: str
    request: PortfolioRequest
    weights: tuple[PortfolioWeight, ...]
    cash_weight: float = 0.0
    decision_inputs: Mapping[str, Any] | None = None
    diagnostics: Mapping[str, Any] | None = None
    strategy_state: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        if not self.strategy_id or not isinstance(self.weights, tuple):
            raise PortfolioTargetError("portfolio target must be immutable and strategy-owned")
        if len({w.instrument_id for w in self.weights}) != len(self.weights):
            raise PortfolioTargetError("portfolio target contains duplicate instruments")
        for w in self.weights:
            if (
                not w.instrument_id
                or not isinstance(w.side, PositionSide)
                or not math.isfinite(w.weight)
                or w.weight <= 0
            ):
                raise PortfolioTargetError("portfolio weights must be positive finite values")
        if (
            self.request.long_count is not None
            and sum(w.side is PositionSide.LONG for w in self.weights) != self.request.long_count
            or self.request.short_count is not None
            and sum(w.side is PositionSide.SHORT for w in self.weights) != self.request.short_count
        ):
            raise PortfolioTargetError(
                "portfolio target has fewer or different slots than required"
            )
        if not math.isfinite(self.cash_weight) or not 0 <= self.cash_weight <= 1:
            raise PortfolioTargetError("cash weight must be in [0, 1]")
        if not math.isclose(
            sum(w.weight for w in self.weights) + self.cash_weight, 1.0, abs_tol=1e-9
        ):
            raise PortfolioTargetError("portfolio weights must sum to one")

        for name in ("decision_inputs", "diagnostics", "strategy_state"):
            value = getattr(self, name)
            if value is not None:
                try:
                    canonical = json.loads(json.dumps(thaw_document(value), allow_nan=False))
                except (TypeError, ValueError) as exc:
                    raise PortfolioTargetError(f"{name} must contain finite JSON values") from exc
                object.__setattr__(self, name, freeze_document(canonical))

    @property
    def identity(self) -> str:
        return _digest(self.document())

    def document(self) -> dict[str, Any]:
        return {
            "version": 2 if self.decision_inputs is not None or self.cash_weight else 1,
            **({"cash_weight": self.cash_weight} if self.cash_weight else {}),
            **(
                {"decision_inputs": thaw_document(self.decision_inputs)}
                if self.decision_inputs is not None
                else {}
            ),
            **(
                {"diagnostics": thaw_document(self.diagnostics)}
                if self.diagnostics is not None
                else {}
            ),
            **(
                {"strategy_state": thaw_document(self.strategy_state)}
                if self.strategy_state is not None
                else {}
            ),
            "strategy_id": self.strategy_id,
            "request": self.request.document(),
            "weights": [
                {"instrument_id": w.instrument_id, "side": w.side.value, "weight": w.weight}
                for w in self.weights
            ],
        }

    @classmethod
    def parse(cls, document: Any) -> PortfolioTarget:
        try:
            if document["version"] not in (1, 2):
                raise ValueError("unknown version")
            request = dict(document["request"])
            for key in ("signal_at", "data_through"):
                request[key] = datetime.fromisoformat(request[key])
            if request.get("next_rebalance_at") is not None:
                request["next_rebalance_at"] = datetime.fromisoformat(request["next_rebalance_at"])
            return cls(
                document["strategy_id"],
                PortfolioRequest(**request),
                tuple(
                    PortfolioWeight(w["instrument_id"], PositionSide(w["side"]), w["weight"])
                    for w in document["weights"]
                ),
                cash_weight=document.get("cash_weight", 0.0),
                decision_inputs=document.get("decision_inputs"),
                diagnostics=document.get("diagnostics"),
                strategy_state=document.get("strategy_state"),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise PortfolioTargetError(f"invalid saved portfolio target: {exc}") from exc


def _digest(document: Any) -> str:
    return hashlib.sha256(
        json.dumps(document, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()
    ).hexdigest()


def _require_within_universe(
    weights: tuple[PortfolioWeight, ...],
    instrument_ids: tuple[str, ...],
    *,
    signal_symbols: tuple[str, ...] = (),
) -> None:
    outside = {w.instrument_id for w in weights} - set(instrument_ids)
    read_only = sorted(outside & set(signal_symbols))
    if read_only:
        raise PortfolioTargetError(
            f"target gives weight to signal input {', '.join(read_only)}, which the strategy "
            "reads and never trades; give that weight to a configured instrument"
        )
    if outside:
        raise PortfolioTargetError("target contains an instrument outside the analyzed universe")


def strategy_signal_data(strategy: IStrategy) -> SignalData:
    """The signal inputs a strategy's data provider reads, or none."""

    from ohlryn.data.signal_inputs import no_signal_data

    declared = getattr(getattr(strategy, "dp", None), "signal_data", None)
    if declared is not None:
        return declared
    return no_signal_data(lambda: datetime.max.replace(tzinfo=UTC))


def _before_boundary(current_time: datetime, boundary: datetime | str | None) -> bool:
    if boundary is None:
        return False
    if isinstance(boundary, str):
        boundary = datetime.fromisoformat(boundary)
    return current_time < boundary


def analyzed_rows(strategy: IStrategy, pair: str, timeframe: str, current_time, opened_by):
    """A series' analyzed frame and how many leading rows opened by ``opened_by``.

    The frame is returned uncut, with a count, so a caller reading a whole
    universe each cycle cuts only what it keeps: every pandas cut costs the
    same whether the frame holds ten rows or ten thousand, and hundreds of
    series made those cuts most of a universe backtest. Its later rows are
    the future and must never reach a strategy.
    """

    extent = getattr(strategy.dp, "analyzed_extent", None)
    if extent is not None:
        return extent(pair, timeframe, current_time, opened_by)
    frame = strategy.dp.get_analyzed_dataframe(pair, timeframe, current_time)
    if not frame.index.is_monotonic_increasing:
        frame = frame.loc[frame.index <= opened_by]
        return frame, len(frame)
    return frame, int(frame.index.searchsorted(opened_by, side="right"))


#: The data identity a backtest request carries. A live target is stored and
#: read back after a restart, so its request must name the candles it was
#: decided from. A backtest decides and follows its targets inside one process
#: over candles its artifact already fingerprints, and hashing every
#: instrument's window each cycle cost most of a universe run's time.
RUN_ATTESTED_DATA = "attested-by-run"
#: Set on a strategy instance by the engine that attests its candles itself.
_RUN_ATTESTS_INPUTS = "_portfolio_run_attests_inputs"


def target_document_key(strategy_id: str | None) -> str:
    """The repository key holding a strategy's admitted target document."""

    return f"portfolio.target.v1:{strategy_id}"


def run_attests_portfolio_inputs(strategy: IStrategy) -> None:
    """Mark a strategy whose engine fingerprints the candles it reads."""

    vars(strategy)[_RUN_ATTESTS_INPUTS] = True


def _window_fingerprint(
    windows: list[tuple[str, str, Any, int]],
    history_bars: int,
    additional_data: tuple[tuple[str, str], ...],
) -> str:
    import numpy as np
    import pandas as pd

    digest = hashlib.sha256()
    for pair, timeframe, frame, stop in windows:
        visible = frame.iloc[max(stop - history_bars, 0) : stop]
        visible = visible[sorted(visible.columns)]
        numeric = list(visible.select_dtypes(include="number").columns)
        other = [column for column in visible.columns if column not in set(numeric)]
        digest.update(pair.encode())
        if (pair, timeframe) in additional_data:
            digest.update(timeframe.encode())
        digest.update(json.dumps([[str(c) for c in numeric], [str(c) for c in other]]).encode())
        digest.update(pd.DatetimeIndex(visible.index).asi8.tobytes())
        # The values' own bytes, as float64 so an integer column and a float
        # column holding the same numbers identify the same window. Serialising
        # them to text instead took seconds a cycle over a large universe.
        digest.update(np.ascontiguousarray(visible[numeric].to_numpy(dtype="float64")).tobytes())
        if other:
            digest.update(visible[other].to_json(orient="split", date_format="iso").encode())
    return digest.hexdigest()


@dataclass
class _CandleRequestCache:
    source_revision: str
    request: PortfolioRequest | None = None
    contract: tuple[Any, ...] = ()


def candle_portfolio_request(
    strategy: IStrategy,
    current_time: datetime,
    instrument_ids: tuple[str, ...],
    *,
    signal_at: datetime,
    data_through: datetime,
    next_rebalance_at: datetime,
    history_bars: int,
    min_history_bars: int,
    long_count: int | None,
    short_count: int | None,
    deadband: float,
    parameters: dict[str, Any] | None = None,
    additional_data: tuple[tuple[str, str], ...] = (),
) -> PortfolioRequest | None:
    """Identify a closed candle window; reuse it only after durable target admission.

    Strategies declare the window and slot counts. This module owns source/config
    identity, canonical candle hashing and the process-local cache. It is asked
    only when a cycle is being decided: prepare_portfolio_target follows a stored
    target until its next rebalance without deriving a request.
    """
    from ohlryn.backtest.engine.artifact import strategy_source_fingerprint

    if any(type(value) is not int or value <= 0 for value in (history_bars, min_history_bars)):
        raise PortfolioTargetError("candle history lengths must be positive integers")
    cache = getattr(strategy, "_candle_portfolio_cache", None)
    if cache is None:
        cache = _CandleRequestCache(strategy_source_fingerprint(type(strategy)))
        vars(strategy)["_candle_portfolio_cache"] = cache
    parameters = (
        parameters
        if parameters is not None
        else {
            key: getattr(strategy, key)
            for cls in reversed(type(strategy).__mro__)
            for key, default in vars(cls).items()
            if not key.startswith("_") and isinstance(default, (str, bool, int, float, list, dict))
        }
    )
    signal = strategy_signal_data(strategy)
    from ohlryn.strategy.portfolio_execution import LimitLadder, portfolio_execution

    # A ladder is part of what the target is: changed, the same decision is
    # another target. Market orders (the default) add nothing, so a strategy
    # that declares none keeps the identity it had before the declaration.
    execution = portfolio_execution(strategy)
    revision = _digest(
        {
            "source": cache.source_revision,
            "params": parameters,
            "timeframe": strategy.timeframe,
            "history_bars": history_bars,
            "min_history_bars": min_history_bars,
            **({"additional_data": additional_data} if additional_data else {}),
            **(
                {"signal_inputs": signal_payload(signal.inputs, signal.series_inputs)}
                if signal.inputs or signal.series_inputs
                else {}
            ),
            **(
                {
                    "execution": {
                        "limit_ladder": list(execution.offset_steps_bps),
                        "requote_seconds": execution.requote_seconds,
                    }
                }
                if isinstance(execution, LimitLadder)
                else {}
            ),
        }
    )
    contract = (
        revision,
        tuple(sorted(instrument_ids)),
        signal_at,
        data_through,
        next_rebalance_at,
        history_bars,
        min_history_bars,
        long_count,
        short_count,
        deadband,
    )
    if (
        cache.request is not None
        and (
            (
                strategy.portfolio_snapshot is not None
                and strategy.portfolio_snapshot.request.signal_at == cache.request.signal_at
            )
            or getattr(strategy, "_portfolio_keep_signal", None) == cache.request.signal_at
        )
        and cache.request.next_rebalance_at is not None
        and current_time < cache.request.next_rebalance_at
    ):
        if cache.contract != contract:
            raise PortfolioTargetError("portfolio contract changed during an established cycle")
        return cache.request
    from datetime import timedelta

    from ohlryn.strategy.frame import timeframe_to_minutes

    inputs = [(pair, strategy.timeframe) for pair in sorted(instrument_ids)] + sorted(
        additional_data
    )
    windows = []
    eligible = False
    for pair, timeframe in inputs:
        # Positions in the sorted index answer what the window holds without
        # cutting it; only a window that is hashed is cut.
        frame, stop = analyzed_rows(
            strategy,
            pair,
            timeframe,
            data_through,
            data_through - timedelta(minutes=timeframe_to_minutes(timeframe)),
        )
        if (pair, timeframe) in additional_data and stop == 0:
            raise PortfolioTargetError(f"missing declared auxiliary data: {pair}/{timeframe}")
        windows.append((pair, timeframe, frame, stop))
        at = int(frame.index.searchsorted(signal_at))
        eligible |= at < stop and frame.index[at] == signal_at and stop >= min_history_bars
    # Hash only a window that can be decided. One that cannot is asked again on
    # the next tick, and hashing it here would pay for every instrument's
    # window each time without producing a request.
    if not eligible:
        return None
    attested = getattr(strategy, _RUN_ATTESTS_INPUTS, False)
    if not attested and signal.symbols:
        # A restarted live run re-derives this request, so it has to name the
        # signal bars the decision is made on as much as the instruments'.
        from ohlryn.data.signal_inputs import SignalInputUnavailable

        at_through = signal.at(data_through)
        try:
            frames = {key: d.timeframe for d in signal.inputs for key in d.keys}
            for symbol in sorted(signal.symbols):
                frame = at_through.visible(symbol)
                windows.append((f"signal:{symbol}", frames[symbol], frame, len(frame)))
        except SignalInputUnavailable as exc:
            raise PortfolioTargetError(f"signal inputs cannot be read: {exc}") from exc
    request = PortfolioRequest(
        signal_at,
        revision,
        (
            RUN_ATTESTED_DATA
            if attested
            else _window_fingerprint(windows, history_bars, additional_data)
        ),
        data_through,
        long_count,
        short_count,
        deadband,
        next_rebalance_at=next_rebalance_at,
    )
    cache.request, cache.contract = request, contract
    return request


async def prepare_portfolio_target(
    strategy: IStrategy,
    current_time: datetime,
    instrument_ids: tuple[str, ...],
    *,
    capital_weight: float = 1.0,
    holdings: dict[str, Any] | None = None,
) -> PortfolioTarget | None:
    from ohlryn.strategy.target import PortfolioStrategy, decision_context, effective_parameters

    if not math.isfinite(capital_weight) or not 0 < capital_weight <= 1:
        raise PortfolioTargetError("portfolio capital weight must be in (0, 1]")
    vars(strategy)["_portfolio_kept"] = False
    key = target_document_key(strategy.strategy_id)
    current = strategy.portfolio_snapshot
    if current is None:
        stored = await strategy.repository.get_kv(key)
        if stored is not None:
            current = PortfolioTarget.parse(stored)
            if current.strategy_id != strategy.strategy_id:
                raise PortfolioTargetError("saved portfolio belongs to a different strategy")
    keep_key = f"portfolio.keep.v1:{strategy.strategy_id}"
    kept = (
        await strategy.repository.get_kv(keep_key)
        if isinstance(strategy, PortfolioStrategy)
        else None
    )
    # A cycle is decided once, at its rebalance, and followed until the next.
    # Nothing learned in between -- a listing, a delisting, a redeploy -- can
    # change a decision that is no longer being made, so it is not asked for:
    # re-deriving the request here hashed every instrument's window each tick
    # and refused the cycle whenever the venue's universe moved.
    if kept is not None and _before_boundary(current_time, kept.get("next_rebalance_at")):
        vars(strategy)["_portfolio_kept"] = True
        vars(strategy)["_portfolio_keep_signal"] = datetime.fromisoformat(kept["signal_at"])
        # A kept cycle still holds the previous target; it cannot be held
        # once one of its instruments is no longer tradable.
        if current is not None:
            _require_within_universe(current.weights, instrument_ids)
        strategy.portfolio_snapshot = current
        return None
    if current is not None and _before_boundary(current_time, current.request.next_rebalance_at):
        _require_within_universe(current.weights, instrument_ids)
        strategy.portfolio_snapshot = current
        return current
    request = strategy.portfolio_request(current_time, instrument_ids)
    if request is None:
        return None
    request = replace(
        request,
        revision=_digest(
            {
                "strategy_revision": request.revision,
                "capital_weight": float(capital_weight),
                "instrument_ids": sorted(instrument_ids),
            }
        ),
    )
    if request.data_through > current_time:
        raise PortfolioTargetError("portfolio target cannot read future data")
    # Only a document without a stored boundary is still judged by its signal.
    if kept is not None and kept["signal_at"] == request.signal_at.isoformat():
        if kept != request.document():
            raise PortfolioTargetError("input or contract changed during an established cycle")
        vars(strategy)["_portfolio_kept"] = True
        vars(strategy)["_portfolio_keep_signal"] = request.signal_at
        strategy.portfolio_snapshot = current
        return None
    if (
        current is not None
        and current.request.signal_at == request.signal_at
        and current.request != request
    ):
        raise PortfolioTargetError("input or contract changed during an established cycle")
    signal_symbols = strategy_signal_data(strategy).symbols
    if current is None or current.request != request:
        _require_current_signal(strategy, request)
        _require_macro_observed(strategy, request)
        if isinstance(strategy, PortfolioStrategy):
            holdings = holdings if strategy.data.include_holdings else {}
            context = decision_context(
                strategy,
                request,
                instrument_ids,
                holdings=holdings,
                state=current.strategy_state if current else None,
            )
            decision = await strategy.compute_target(context)
            if decision.action == "unavailable":
                raise PortfolioTargetError(
                    str(decision.diagnostics.get("reason", "target unavailable"))
                )
            if decision.action == "keep":
                await strategy.repository.set_kv(keep_key, request.document())
                vars(strategy)["_portfolio_kept"] = True
                vars(strategy)["_portfolio_keep_signal"] = request.signal_at
                return None
            if decision.action != "allocate":
                raise PortfolioTargetError("invalid target decision")
            weights = decision.weights
            current = PortfolioTarget(
                str(strategy.strategy_id),
                request,
                weights,
                decision.cash_weight,
                decision_inputs={
                    "holdings": holdings or {},
                    "params": effective_parameters(strategy),
                },
                diagnostics=dict(decision.diagnostics),
                strategy_state=dict(decision.state),
            )
        else:
            weights = tuple(await strategy.portfolio_weights(request, instrument_ids))
            current = PortfolioTarget(str(strategy.strategy_id), request, weights)
        _require_within_universe(weights, instrument_ids, signal_symbols=signal_symbols)
        # Persistence is part of admission, never best effort. A failed write
        # must not allow a trade whose target a restarted process cannot recover.
        await strategy.repository.set_kv(key, current.document())
    _require_within_universe(current.weights, instrument_ids)
    strategy.portfolio_snapshot = current
    return current


def _require_current_signal(strategy: IStrategy, request: PortfolioRequest) -> None:
    """Refuse a new decision unless every signal input holds its expected session.

    The target is held, not decided on yesterday's data: a backtest logs the
    cycle as incomplete and a live run reports it to the operator and asks
    again on its next decision. A refresh landing while the strategy's
    rebalance is still due is picked up; one landing after it decides a target
    the run reports as not started. A backtest has every session at its close.
    """

    from ohlryn.data.signal_inputs import SignalInputUnavailable

    signal = strategy_signal_data(strategy)
    if not signal.symbols:
        return
    try:
        signal.at(request.data_through).require_current()
    except SignalInputUnavailable as exc:
        raise PortfolioTargetError(f"signal inputs are not current: {exc}") from exc


def _require_macro_observed(strategy: IStrategy, request: PortfolioRequest) -> None:
    """Refuse a new decision while a declared macro series has nothing published yet.

    The floor every source shares: a series with no observation by the
    decision's data has nothing to decide on. How old an observation may be
    depends on the series' release schedule, which the strategy knows and
    judges from ``visible_through``.
    """

    dp = getattr(strategy, "dp", None)
    for series_id in sorted(getattr(dp, "declared_macro", frozenset())):
        try:
            published = dp.load_macro_series(series_id).visible_through(  # type: ignore[union-attr]
                request.data_through, include_unattested=True
            )
        except (ValueError, OSError) as exc:
            raise PortfolioTargetError(f"macro series {series_id} cannot be read: {exc}") from exc
        if not len(published):
            raise PortfolioTargetError(
                f"macro series {series_id} has no observation published by "
                f"{request.data_through.isoformat()}"
            )


def freeze_document(value):
    if isinstance(value, Mapping):
        return MappingProxyType({key: freeze_document(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(freeze_document(item) for item in value)
    return value


def thaw_document(value):
    if isinstance(value, Mapping):
        return {key: thaw_document(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [thaw_document(item) for item in value]
    return value
