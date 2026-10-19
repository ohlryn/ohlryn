"""Identity shared by reference producers and the Console consumer.

References are historical simulations. Physical deployment paths are
deliberately outside their identity; simulation settings are not.
"""

from __future__ import annotations

import hashlib
import json
import re
from copy import deepcopy
from typing import Any

from ohlryn.strategy_data import strategy_data_requirements

#: The one reference artifact format the producer writes and every reader accepts.
REFERENCE_ARTIFACT_SCHEMA_VERSION = 2
_COMPONENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}\Z")
_PROFILE = ("account", "cost_model", "execution_policy", "mark_policy", "liquidation_policy")
#: A selector-only strategy is referenced on the members its candidate was
#: verified on, which the release carries beside the bot document.
HISTORICAL_COHORT_BASIS = "candidate-membership-cohort-v1"


def cohort_sha256(members) -> str:
    """The digest a historical cohort is identified by: its sorted members."""

    return hashlib.sha256(json.dumps(sorted(members), separators=(",", ":")).encode()).hexdigest()


def historical_selector(strategy: dict[str, Any]) -> dict[str, Any] | None:
    """The selector a strategy's reference cohort is drawn from, if it has one.

    A strategy stating a fixed list is referenced on that list; its live
    selector only says what it trades today. One stating no list is referenced
    on the cohort its selector describes.
    """

    if "instrument_universe" in strategy:
        return strategy["instrument_universe"]
    live = strategy.get("live") or {}
    if "instruments" not in strategy and "instrument_universe" in live:
        return live["instrument_universe"]
    return None


def build_reference_identity(
    bot_document: dict[str, Any], runtime_id: str, strategy_id: str
) -> dict[str, Any]:
    """Bind a reference to a runtime and its simulation-relevant bot settings."""
    if not _COMPONENT.fullmatch(runtime_id) or not _COMPONENT.fullmatch(strategy_id):
        raise ValueError("invalid-reference-identity-component")
    matches = [s for s in bot_document["strategies"] if s["id"] == strategy_id]
    if len(matches) != 1:
        raise ValueError("reference-strategy-not-unique")
    strategy = deepcopy(matches[0])
    selector = historical_selector(strategy)
    if selector is not None:
        strategy["instrument_universe"] = deepcopy(selector)
    requirements = strategy_data_requirements(strategy)
    strategy.update(
        timeframe=requirements.primary_timeframe,
        informative_timeframes=list(requirements.informative_timeframes),
        required_history_bars={
            tf: requirements.history_bars_for(tf) for tf in requirements.timeframes
        },
        event_timing=requirements.event_timing,
    )
    strategy.pop("live", None)
    strategy.pop("verified_run", None)
    if "instruments" in strategy:
        strategy["instruments"] = sorted(
            strategy["instruments"], key=lambda value: json.dumps(value, sort_keys=True)
        )
    venue = bot_document["venue"]
    settings = {
        "venue": {
            key: venue.get(key) for key in ("exchange", "market", "position_mode", "testnet")
        },
        "strategy": strategy,
        **{key: deepcopy(bot_document[key]) for key in _PROFILE if key in bot_document},
    }
    # An explicit instrument's multiplier/type affects the run. The current
    # dynamic registry does not define the historical candidate cohort.
    if "instrument_universe" not in strategy and "instruments" in bot_document:
        ids = {v if isinstance(v, str) else v["id"] for v in strategy.get("instruments", [])}
        settings["instruments"] = sorted(
            [deepcopy(v) for v in bot_document["instruments"] if v["id"] in ids],
            key=lambda v: v["id"],
        )
    encoded = json.dumps(settings, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return {
        "runtime_id": runtime_id,
        "strategy_id": strategy_id,
        "exchange": venue["exchange"],
        "market": venue["market"],
        "settings": settings,
        "fingerprint": hashlib.sha256(encoded.encode()).hexdigest(),
    }


def assess_reference(document, expected_identity, *, now=None):
    """Return availability and reason without publishing rejected performance.

    Artifact metadata is an external boundary. A malformed producer output must
    not take down a response containing other configured strategies.
    """
    try:
        return _assess_reference(document, expected_identity, now=now)
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
        return "unavailable", "reference-metadata-invalid"


def _assess_reference(document, expected_identity, *, now=None):
    from datetime import UTC, datetime, timedelta

    from ohlryn.data import parse_timeframe

    moment = datetime.now(UTC) if now is None else now.astimezone(UTC)
    if (
        document.get("schema_version") != REFERENCE_ARTIFACT_SCHEMA_VERSION
        or "identity" not in document
    ):
        return "unverified", "reference-provenance-missing"
    if document["identity"] != expected_identity:
        return "mismatch", "reference-identity-mismatch"
    coverage = document.get("coverage")
    if not isinstance(coverage, dict) or coverage.get("complete") is not True:
        return "unavailable", "reference-data-incomplete"
    strategy = expected_identity["settings"]["strategy"]
    requirements = strategy_data_requirements(strategy)
    primary = requirements.primary_timeframe
    timeframes = set(requirements.stored_timeframes)
    pairs = {v if isinstance(v, str) else v["id"] for v in strategy.get("instruments", [])}
    universe = coverage.get("universe")
    if "instrument_universe" in strategy:
        if not isinstance(universe, dict) or universe.get("basis") != HISTORICAL_COHORT_BASIS:
            return "unverified", "reference-historical-universe-missing"
        members = universe.get("members")
        if not isinstance(members, list) or not members or not universe.get("source"):
            return "unverified", "reference-historical-universe-missing"
        pairs = set(members)
        if len(pairs) != len(members) or universe.get("cohort_sha256") != cohort_sha256(pairs):
            return "unverified", "reference-historical-universe-invalid"
    expected_series = {(pair, tf) for pair in pairs for tf in timeframes}
    rows = coverage.get("series", [])
    actual_series = {(r["pair"], r["timeframe"]) for r in rows}
    if not expected_series or actual_series != expected_series or len(rows) != len(actual_series):
        return "unavailable", "reference-coverage-missing"
    if any(r.get("complete") is not True for r in rows):
        return "unavailable", "reference-data-incomplete"

    def timestamp(value):
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if result.tzinfo is None:
            raise ValueError("reference-timezone-required")
        return result.astimezone(UTC)

    # Claimed by the producer, and held to the rule it claims: a pair it closed
    # early must trail the newest pair by more than the backtest's delisting
    # threshold, or it is a pair that simply was not refreshed.
    delisted = {row["pair"] for row in rows if "historical_end" in row}
    if delisted:
        from ohlryn.backtest.engine.data import DELISTED_AFTER

        closes = {
            row["pair"]: timestamp(row["last_close"]) for row in rows if row["timeframe"] == primary
        }
        listed_since = max(closes.values()) - DELISTED_AFTER
        if any(closes.get(pair, listed_since) >= listed_since for pair in delisted):
            return "unavailable", "reference-historical-end-invalid"
    data_end = timestamp(document["data_end"])
    if timestamp(document["data_start"]) >= data_end:
        return "unavailable", "reference-data-window-invalid"
    if timestamp(document["generated_at"]) > moment or data_end > moment:
        return "unavailable", "reference-future-data"
    stale = False
    for row in rows:
        step = parse_timeframe(row["timeframe"])
        opened, closed = timestamp(row["last_open"]), timestamp(row["last_close"])
        if closed != opened + step or closed > moment:
            return "unavailable", "reference-candle-boundary-invalid"
        # A hole the venue never filled is accepted only where it can be one:
        # between two candles it did publish. Anywhere else it is a missing
        # head or tail wearing the name.
        for start, end in row.get("source_gaps", ()):
            if not timestamp(row["first_open"]) < timestamp(start) <= timestamp(end) < opened:
                return "unavailable", "reference-source-gap-invalid"
        if row["pair"] in delisted:
            if closed != timestamp(row.get("historical_end", "")):
                return "unavailable", "reference-historical-end-missing"
            continue
        if row["timeframe"] == requirements.session_bars_from:
            # Read as far as the session candles built from them reach, and
            # refreshed on their cadence: it is theirs, not this row's, that
            # says how fresh the reference is.
            if closed < data_end:
                return "unavailable", "reference-data-end-inconsistent"
            continue
        required = (moment - timedelta(minutes=75)).timestamp()
        required_close = datetime.fromtimestamp(
            required // step.total_seconds() * step.total_seconds(), UTC
        )
        stale |= closed < required_close
    active_closes = [
        timestamp(r["last_close"])
        for r in rows
        if r["timeframe"] == primary and r["pair"] not in delisted
    ]
    if not active_closes or data_end != min(active_closes):
        return "unavailable", "reference-data-end-inconsistent"
    funding_config = expected_identity["settings"].get("cost_model", {}).get("funding", False)
    funding_enabled = (
        funding_config if isinstance(funding_config, bool) else funding_config.get("enabled", False)
    )
    if funding_enabled:
        funding = coverage.get("funding", [])
        perpetuals = {pair for pair in pairs if ":" in pair}
        if {row["pair"] for row in funding} != perpetuals or len(funding) != len(perpetuals):
            return "unavailable", "reference-funding-coverage-missing"
        closes = {r["pair"]: timestamp(r["last_close"]) for r in rows if r["timeframe"] == primary}
        for row in funding:
            if row.get("complete") is not True:
                return "unavailable", "reference-funding-incomplete"
            observed = timestamp(row["observed_through"])
            if observed < closes[row["pair"]] or observed > moment:
                return "unavailable", "reference-funding-incomplete"
    return ("stale", "reference-data-stale") if stale else ("available", None)
