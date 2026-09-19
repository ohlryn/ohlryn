"""Running one allocation backtest from a document.

The engine beside this walks a price history; this is what reads a document,
finds the strategy, loads the candles and reports what came out. It is the
backtest half of the pair — `ohlryn.application.allocation` is the live half,
and both take the same strategy class out of the same workspace.

**Reported like every other run, published like none of them yet.** What this
module contributes is the portfolio prologue; how the run did is drawn by the
renderer a candle run is drawn by, over the model `report.py` builds. Two runs
of one strategy through two engines have to be comparable, and they cannot be
if each engine computes its own ROI — or grows its own way to be asked for.

What is missing is the *artifact*, not the report. A report model is built from
result ledgers; an artifact additionally attests them, and `RunManifest.spec` is
typed to the candle `BacktestSpec` and checked against `spec.instruments`.
Widening that is a change to the artifact contract and to every reader of it, so
it is its own piece of work. Until then this says the run was not published,
rather than writing some other shape `ohlryn report` could not read.
"""

from __future__ import annotations

import math
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeGuard

import pandas as pd

from ohlryn.allocation import IAllocationStrategy
from ohlryn.backtest.allocation.engine import AllocationBacktester
from ohlryn.backtest.allocation.models import AllocationRun


class AllocationBacktestError(ValueError):
    """The document, the workspace or the candle directory will not support a run."""


@dataclass(frozen=True, slots=True)
class AllocationBacktestRequest:
    """One allocation backtest document, checked before anything is loaded."""

    workspace: Path
    strategy_name: str
    strategy_params: dict[str, Any]
    universe: tuple[str, ...]
    data_directory: Path
    initial_capital: float
    commission_rate: float
    slippage_rate: float
    frequency: str
    execution_mode: str
    reporting_currency: str


def is_allocation_document(document: object) -> TypeGuard[dict[str, Any]]:
    """Whether this document describes an allocation run rather than a candle one.

    Read off an ``allocation`` block rather than a ``kind`` field, so every
    candle config that already exists keeps working untouched. A document
    cannot be both: the two describe different runs, and a file holding both
    blocks is a mistake worth naming rather than a precedence rule to learn.

    A `TypeGuard` rather than a `bool`, so a caller that reads its document
    with a parser answering `object` -- which the house JSONC reader does --
    gets the narrowing from the question it already had to ask.
    """

    return isinstance(document, dict) and "allocation" in document


def _number(block: dict[str, Any], field: str, default: float) -> float:
    """One finite number from the document, or the refusal that names it.

    Every other field here is checked and named; these were coerced with a bare
    `float()`, whose `TypeError` escaped `AllocationBacktestError` and reached
    the command's catch-all. The operator then got `could not convert string to
    float: '10k'` and **exit 1**, while a bad `universe` in the same document
    got a written sentence and **exit 2** -- same class of mistake, two exit
    codes, decided by which key was wrong.
    """

    value = block.get(field, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise AllocationBacktestError(f"allocation backtest allocation.{field} must be a number")
    if not math.isfinite(value):
        raise AllocationBacktestError(
            f"allocation backtest allocation.{field} must be a finite number"
        )
    return float(value)


def _word(block: dict[str, Any], field: str, default: str) -> str:
    """One non-blank string from the document, or the refusal that names it."""

    value = block.get(field, default)
    if not isinstance(value, str) or not value.strip():
        raise AllocationBacktestError(
            f"allocation backtest allocation.{field} must be a non-empty string"
        )
    return value.strip()


def read_request(
    document: dict[str, Any], *, data_override: Path | None = None
) -> AllocationBacktestRequest:
    """Check the document and answer what a run needs, without loading it."""

    if "strategies" in document or "instruments" in document:
        raise AllocationBacktestError(
            "this document holds both an allocation block and a candle one; "
            "they describe different runs and one file cannot be both"
        )
    block = document.get("allocation")
    if not isinstance(block, dict):
        raise AllocationBacktestError("allocation backtest requires an allocation object")

    workspace = block.get("workspace")
    name = block.get("strategy")
    universe = block.get("universe")
    if not isinstance(workspace, str) or not workspace.strip():
        raise AllocationBacktestError("allocation backtest requires allocation.workspace")
    if not isinstance(name, str) or not name.strip():
        raise AllocationBacktestError("allocation backtest requires allocation.strategy")
    if (
        not isinstance(universe, list)
        or not universe
        or not all(isinstance(symbol, str) and symbol.strip() for symbol in universe)
    ):
        raise AllocationBacktestError(
            "allocation backtest requires a non-empty allocation.universe"
        )

    directory = data_override
    if directory is None:
        stated = (block.get("data") or {}).get("directory")
        if not isinstance(stated, str) or not stated.strip():
            raise AllocationBacktestError(
                "allocation backtest requires allocation.data.directory, or --data"
            )
        directory = Path(stated)

    return AllocationBacktestRequest(
        workspace=Path(workspace).expanduser(),
        strategy_name=name.strip(),
        strategy_params=dict(block.get("params") or {}),
        universe=tuple(sorted({symbol.strip().upper() for symbol in universe})),
        data_directory=Path(directory).expanduser(),
        initial_capital=_number(block, "initial_capital", 10_000.0),
        commission_rate=_number(block, "commission_rate", 0.001),
        slippage_rate=_number(block, "slippage_rate", 0.0),
        frequency=_word(block, "frequency", "monthly"),
        execution_mode=_word(block, "execution_mode", "close"),
        # What the stored candles are priced in. It labels the report and
        # nothing converts: a universe priced in one currency reports in it,
        # and a document that mixes currencies is a data problem this cannot
        # detect. US ETFs are the case this was built for, so that is the
        # default rather than a currency the run would have to be told.
        reporting_currency=_word(block, "currency", "USD").upper(),
    )


def load_strategy(request: AllocationBacktestRequest) -> IAllocationStrategy:
    """The strategy class this document names, out of its workspace.

    The same call the live dry-run makes. A strategy that backtests here is the
    object that plans there, and one lookup is what keeps that true.
    """

    from ohlryn.strategy.loader import StrategyNotFoundError, load_allocation_strategy

    try:
        return load_allocation_strategy(request.workspace, request.strategy_name)
    except StrategyNotFoundError as exc:
        raise AllocationBacktestError(str(exc)) from None


def load_price_data(request: AllocationBacktestRequest) -> dict[str, pd.DataFrame]:
    """One stored daily frame per instrument, refusing a universe it cannot fill.

    A missing instrument is named rather than dropped. A run that quietly
    planned over four of five instruments would report a return for a portfolio
    nobody asked for.
    """

    frames: dict[str, pd.DataFrame] = {}
    missing: list[str] = []
    for symbol in request.universe:
        for suffix, reader in ((".feather", pd.read_feather), (".parquet", pd.read_parquet)):
            path = request.data_directory / f"{symbol}{suffix}"
            if path.is_file():
                frames[symbol] = reader(path)
                break
        else:
            missing.append(symbol)
    if missing:
        raise AllocationBacktestError(
            f"no stored candles for {', '.join(missing)} under {request.data_directory}"
        )
    return frames


def build(request: AllocationBacktestRequest, strategy: IAllocationStrategy):
    """The loop this document configures, before it has walked anything.

    Separate from `execute` because publishing reads provenance off the engine
    -- the prices it actually loaded, the strategy it actually held -- and an
    engine that has been discarded cannot be asked. The candle side states the
    same reason: datasets and provenance must not be able to come from two
    different runs.
    """

    return AllocationBacktester(
        strategy=strategy,
        price_data=load_price_data(request),
        initial_capital=request.initial_capital,
        commission_rate=request.commission_rate,
        slippage_rate=request.slippage_rate,
        frequency=request.frequency,
        execution_mode=request.execution_mode,
        params=request.strategy_params,
    )


def execute(request: AllocationBacktestRequest, strategy: IAllocationStrategy) -> AllocationRun:
    """Walk the history this document names."""

    return build(request, strategy).run()


#: Said once, on one stream, from one place. The fact is the run's own -- it
#: belongs with what the run reports, not with the flag that happened to ask.
UNPUBLISHED_NOTE = (
    "no run artifact was written: an allocation run has no manifest to be "
    "attested by yet, so this reports without publishing"
)


def describe(run: AllocationRun, request: AllocationBacktestRequest) -> Iterator[str]:
    """What this run was, in the terms only this engine has.

    A portfolio has a universe, a rebalance count and a current weight, and none
    of those are metrics of an equity curve. How the run *did* is drawn by
    `ohlryn.backtest.report_render` over the model `project_allocation_run`
    builds, exactly as a candle run is drawn -- so this module does not know
    what the operator typed, and the renderer stays the one seam.
    """

    yield f"strategy: {request.strategy_name}"
    yield f"universe: {', '.join(request.universe)}"
    yield f"rebalances: {len(run.rebalances)} ({request.frequency}, {request.execution_mode})"
    if len(run.equity_curve):
        # Both ends of the same series the summary computes ROI from, so the
        # two can never disagree. Read off the curve rather than off the
        # document: the first mark is already net of the opening rebalance, and
        # the stated initial capital is not what the run actually began with.
        opened = float(run.equity_curve.iloc[0]["equity"])
        closed = float(run.equity_curve.iloc[-1]["equity"])
        yield f"equity: {opened:,.2f} -> {closed:,.2f} {request.reporting_currency}"
    if run.rebalances:
        last = run.rebalances[-1]
        yield f"last rebalance: {last.execution_at:%Y-%m-%d} -> {_weights(last.target_weights)}"
    if run.final_weights:
        yield f"current: {_weights(run.final_weights)}"


def _weights(weights: Mapping[str, float]) -> str:
    """Held weights, largest first, with the zeroed ones left out."""

    held = sorted(
        ((symbol, float(weight)) for symbol, weight in weights.items() if weight > 0),
        key=lambda pair: (-pair[1], pair[0]),
    )
    return ", ".join(f"{symbol} {weight:.1%}" for symbol, weight in held) or "none"


__all__ = [
    "build",
    "UNPUBLISHED_NOTE",
    "AllocationBacktestError",
    "AllocationBacktestRequest",
    "describe",
    "execute",
    "is_allocation_document",
    "load_price_data",
    "load_strategy",
    "read_request",
]
