"""What an allocation run declares it was, for its artifact to attest.

`BacktestSpec` is the candle engine's resolved configuration and an allocation
run has nothing like it -- no instruments, no execution policy, no per-strategy
schedule. What a manifest needs is narrower than either: something it can
fingerprint, snapshot into the artifact, and ask what it owes provenance for.
`RunSpec` is that, and this is the allocation answer to it.

The universe takes the place instruments hold on the candle side. It is the
right analogue: both are "the data this run read", which is what
`data_fingerprints` has to cover.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from ohlryn.backtest.spec import (
    SpecProvenance,
    freeze_spec_mapping,
    plain_spec_mapping,
    spec_canonical_json_bytes,
)


@dataclass(frozen=True, slots=True)
class AllocationSpec:
    """One allocation run, as the document that asked for it stated it."""

    strategy: str
    universe: tuple[str, ...]
    initial_capital: float
    commission_rate: float
    slippage_rate: float
    frequency: str
    execution_mode: str
    reporting_currency: str
    params: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "universe", tuple(self.universe))
        # Frozen all the way down, the same way a candle spec freezes its
        # resolved objects. `fingerprint()` is a promise about this mapping, and
        # a shallow copy would keep that promise only at the top level: a caller
        # holding a nested dict could still move the digest after it was taken.
        object.__setattr__(self, "params", freeze_spec_mapping(self.params))

    def snapshot(self) -> Mapping[str, Any]:
        """A detached canonical view, which is what the artifact stores."""

        return {
            "strategy": self.strategy,
            "universe": list(self.universe),
            "initial_capital": self.initial_capital,
            "commission_rate": self.commission_rate,
            "slippage_rate": self.slippage_rate,
            "frequency": self.frequency,
            "execution_mode": self.execution_mode,
            "reporting_currency": self.reporting_currency,
            "params": plain_spec_mapping(self.params),
        }

    def fingerprint(self) -> str:
        """A deterministic digest of the snapshot, the same way a candle spec does it.

        Literally the same way now. This used to reach for
        `reporting.canonical_json_bytes`, which appends a newline and passes
        `ensure_ascii=False` -- a second spelling of "canonical", which the
        reporting module's own docstring warns gives two digests for one
        document. A spec written through one and verified through the other
        disagrees by a byte, and the artifact reader verifies through the
        spec one.
        """

        return hashlib.sha256(spec_canonical_json_bytes(self.snapshot())).hexdigest()

    def copy(self) -> AllocationSpec:
        """A detached copy rehydrated from this spec's own snapshot."""

        return AllocationSpec(**self.snapshot())

    def provenance(self) -> SpecProvenance:
        """One strategy, and the universe as the data this run read."""

        return SpecProvenance(strategy_ids=(self.strategy,), data_ids=self.universe)


__all__ = ["AllocationSpec"]
