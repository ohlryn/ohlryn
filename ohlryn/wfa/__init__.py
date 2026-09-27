"""Public walk-forward analysis contracts."""

from ohlryn.wfa.fitness import (
    CONFIDENCE_SAMPLE_CAP,
    STANDARD_FITNESS,
    FitnessFunction,
    FitnessObservation,
    FitnessScore,
    cagr,
    calmar,
    net_trade_returns,
    resolve_standard_fitness,
    scored,
    sortino,
    sqn,
    unscorable,
)
from ohlryn.wfa.schedule import (
    SearchDiagnostics,
    build_schedule,
    build_witness,
    diagnose,
    witness_fingerprint,
)
from ohlryn.wfa.search import (
    DEFAULT_CHUNK_SIZE,
    CandidateScore,
    SearchResult,
    WalkForwardSearchSpec,
    WindowOutcome,
    search,
)
from ohlryn.wfa.space import (
    ParameterCombination,
    ParameterSpaceSpec,
    ParameterValue,
    expand,
)
from ohlryn.wfa.windows import (
    WalkForwardWindow,
    WalkForwardWindowSpec,
    generate_windows,
    load_walk_forward_window_spec,
)

__all__ = [
    "CONFIDENCE_SAMPLE_CAP",
    "DEFAULT_CHUNK_SIZE",
    "STANDARD_FITNESS",
    "FitnessFunction",
    "FitnessObservation",
    "FitnessScore",
    "CandidateScore",
    "ParameterCombination",
    "ParameterSpaceSpec",
    "ParameterValue",
    "SearchDiagnostics",
    "SearchResult",
    "WalkForwardSearchSpec",
    "WalkForwardWindow",
    "WalkForwardWindowSpec",
    "WindowOutcome",
    "build_schedule",
    "build_witness",
    "cagr",
    "calmar",
    "diagnose",
    "expand",
    "generate_windows",
    "load_walk_forward_window_spec",
    "net_trade_returns",
    "resolve_standard_fitness",
    "search",
    "witness_fingerprint",
    "scored",
    "sortino",
    "sqn",
    "unscorable",
]
