"""Reference refresh planning and execution with deterministic inputs."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from _bot_configs import bot

from ohlryn.application.live.candidate_data import UNIVERSE_MEMBERSHIP_DOCUMENT
from ohlryn.application.reference.producer import (
    ReferenceRefreshContext,
    assess_reference_producer,
    build_reference_producers,
    plan_reference_refresh,
    refresh_bot,
)


def _producer(strategy_revision: str = "strategy-a") -> dict:
    payload = {
        "ohlryn_engine_version": "a" * 64,
        "reference_runner_version": "b" * 64,
        "strategy_source_fingerprint": strategy_revision,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return {**payload, "fingerprint": hashlib.sha256(encoded.encode()).hexdigest()}


@pytest.mark.parametrize("layout", ["direct", "nested"])
def test_reference_producer_reads_workspace_layout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, layout: str
) -> None:
    workspace = tmp_path / "payload" / "strategies"
    source_dir = workspace if layout == "direct" else workspace / "strategies"
    source_dir.mkdir(parents=True)
    (source_dir / "sample.py").write_text(
        "from ohlryn.strategy import IStrategy\n"
        "class SampleStrategy(IStrategy):\n"
        "    async def calculate_indicators(self, pair, dataframe): return dataframe\n"
        "    async def calculate_entry_trend(self, pair, dataframe): return dataframe\n"
        "    async def calculate_exit_trend(self, pair, dataframe): return dataframe\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("ohlryn.application.reference.producer._engine_version", lambda: "a" * 64)

    producers = build_reference_producers(
        {
            "workspace": {"source": "external", "path": "strategies", "layout": layout},
            "strategies": [{"id": "sample", "class_name": "SampleStrategy"}],
        },
        config_root=workspace.parent,
    )

    assert len(producers["sample"]["strategy_source_fingerprint"]) == 64


def test_automatic_reference_refresh_refuses_a_source_without_public_approval(
    tmp_path,
) -> None:
    document = bot()
    document["data"]["exchange"] = "databento"
    document["venue"]["exchange"] = "databento"
    strategy_id = document["strategies"][0]["id"]
    reference_dir = tmp_path / "reference"

    outcomes = refresh_bot(
        document,
        "paid-source-bot",
        reference_dir,
        config_root=tmp_path,
        as_of=datetime(2026, 9, 27, tzinfo=UTC),
        producers={strategy_id: _producer()},
    )

    assert outcomes == {strategy_id: False}
    failure = json.loads((reference_dir / f"{strategy_id}.failure.json").read_text())
    assert "automatic acquisition refuses source 'databento'" in failure["reason"]


def test_hourly_cadence_waits_for_grace_then_becomes_due() -> None:
    artifact = {
        "identity": {"fingerprint": "identity"},
        "producer": {"fingerprint": "producer"},
        "data_end": "2026-09-21T11:00:00+00:00",
        "refresh": {"cadence_slot": "2026-09-21T11:00:00+00:00", "input_fingerprint": "input"},
    }
    base = {
        "runtime_id": "bybit-flat",
        "strategy_id": "flat",
        "primary_timeframe": "15m",
        "expected_identity": artifact["identity"],
        "expected_producer": artifact["producer"],
        "current_artifact": artifact,
    }

    waiting = plan_reference_refresh(
        ReferenceRefreshContext(as_of=datetime(2026, 9, 21, 12, 4, 59, tzinfo=UTC), **base)
    )
    due = plan_reference_refresh(
        ReferenceRefreshContext(as_of=datetime(2026, 9, 21, 12, 5, tzinfo=UTC), **base)
    )

    assert (waiting.mode, waiting.reason) == ("skip", "SKIP_NOT_DUE")
    assert (due.mode, due.reason) == ("full", "FULL_DUE")


@pytest.mark.parametrize(
    ("field", "expected_reason"),
    [
        ("expected_identity", "FULL_IDENTITY_MISMATCH"),
        ("expected_producer", "FULL_PRODUCER_MISMATCH"),
    ],
)
def test_identity_and_producer_mismatch_force_full_before_cadence(
    field: str, expected_reason: str
) -> None:
    artifact = {
        "identity": {"fingerprint": "identity"},
        "producer": {"fingerprint": "producer"},
        "data_end": "2026-09-21T11:00:00+00:00",
        "refresh": {"cadence_slot": "2026-09-21T11:00:00+00:00", "input_fingerprint": "input"},
    }
    base = {
        "runtime_id": "bybit-flat",
        "strategy_id": "flat",
        "primary_timeframe": "15m",
        "as_of": datetime(2026, 9, 21, 12, 5, tzinfo=UTC),
        "expected_identity": artifact["identity"],
        "expected_producer": artifact["producer"],
        "current_artifact": artifact,
    }
    base[field] = {"fingerprint": "something-else"}

    plan = plan_reference_refresh(ReferenceRefreshContext(**base))

    assert (plan.mode, plan.reason) == ("full", expected_reason)


def test_legacy_artifact_without_producer_is_rebuilt_once() -> None:
    artifact = {
        "identity": {"fingerprint": "identity"},
        "data_end": "2026-09-21T11:00:00+00:00",
        "refresh": {"cadence_slot": "2026-09-21T11:00:00+00:00"},
    }
    plan = plan_reference_refresh(
        ReferenceRefreshContext(
            runtime_id="bybit-flat",
            strategy_id="flat",
            primary_timeframe="15m",
            as_of=datetime(2026, 9, 21, 12, 5, tzinfo=UTC),
            expected_identity=artifact["identity"],
            expected_producer={"fingerprint": "producer"},
            current_artifact=artifact,
        )
    )

    assert (plan.mode, plan.reason) == ("full", "FULL_PRODUCER_MISMATCH")


@pytest.mark.parametrize("cadence_slot", ["2026-09-21T11:00:00+00:00", "not-a-timestamp"])
def test_invalid_refresh_metadata_rebuilds_instead_of_skipping_or_failing(
    cadence_slot: str,
) -> None:
    artifact = {
        "identity": {"fingerprint": "identity"},
        "producer": {"fingerprint": "producer"},
        "data_end": "2026-09-21T11:00:00+00:00",
        "refresh": {}
        if cadence_slot == "2026-09-21T11:00:00+00:00"
        else {"cadence_slot": cadence_slot},
    }
    # The first parametrization has valid refresh metadata but with no
    # cadence_slot key at all -- a legacy shape -- the second has a malformed
    # value. Both must rebuild rather than crash or silently skip.
    plan = plan_reference_refresh(
        ReferenceRefreshContext(
            runtime_id="bybit-flat",
            strategy_id="flat",
            primary_timeframe="15m",
            as_of=datetime(2026, 9, 21, 12, 5, tzinfo=UTC),
            expected_identity=artifact["identity"],
            expected_producer=artifact["producer"],
            current_artifact=artifact,
        )
    )

    assert (plan.mode, plan.reason) == ("full", "FULL_REFRESH_METADATA_INVALID")


def test_planner_resumes_when_a_checkpoint_is_available() -> None:
    artifact = {
        "identity": {"fingerprint": "identity"},
        "producer": {"fingerprint": "producer"},
        "data_end": "2026-09-21T11:00:00+00:00",
        "refresh": {
            "cadence_slot": "2026-09-21T11:00:00+00:00",
            "input_fingerprint": "old-input",
            "checkpoint_available": True,
        },
    }
    base = {
        "runtime_id": "bybit-flat",
        "strategy_id": "flat",
        "primary_timeframe": "15m",
        "as_of": datetime(2026, 9, 21, 12, 5, tzinfo=UTC),
        "expected_identity": artifact["identity"],
        "expected_producer": artifact["producer"],
        "current_artifact": artifact,
        "target_data_end": datetime(2026, 9, 21, 12, 0, tzinfo=UTC),
        "input_fingerprint": "new-input",
    }

    resumed = plan_reference_refresh(ReferenceRefreshContext(**base))
    unavailable = {**artifact, "refresh": {**artifact["refresh"], "checkpoint_available": False}}
    replayed = plan_reference_refresh(
        ReferenceRefreshContext(**{**base, "current_artifact": unavailable})
    )

    assert (resumed.mode, resumed.reason) == ("resume", "RESUME_DUE")
    assert (replayed.mode, replayed.reason) == ("full", "FULL_DUE")


def test_resumes_on_same_data_end_with_a_changed_input_fingerprint() -> None:
    artifact = {
        "identity": {"fingerprint": "identity"},
        "producer": {"fingerprint": "producer"},
        "data_end": "2026-09-21T11:00:00+00:00",
        "refresh": {
            "cadence_slot": "2026-09-21T11:00:00+00:00",
            "input_fingerprint": "old-input",
            "checkpoint_available": True,
        },
    }
    plan = plan_reference_refresh(
        ReferenceRefreshContext(
            runtime_id="bybit-flat",
            strategy_id="flat",
            primary_timeframe="15m",
            as_of=datetime(2026, 9, 21, 12, 5, tzinfo=UTC),
            expected_identity=artifact["identity"],
            expected_producer=artifact["producer"],
            current_artifact=artifact,
            target_data_end=datetime(2026, 9, 21, 11, 0, tzinfo=UTC),
            input_fingerprint="new-input",
        )
    )

    assert (plan.mode, plan.reason) == ("resume", "RESUME_INPUT_CHANGED")


def test_unchanged_input_skips() -> None:
    artifact = {
        "identity": {"fingerprint": "identity"},
        "producer": {"fingerprint": "producer"},
        "data_end": "2026-09-21T11:00:00+00:00",
        "refresh": {"cadence_slot": "2026-09-21T11:00:00+00:00", "input_fingerprint": "same-input"},
    }
    base = {
        "runtime_id": "bybit-flat",
        "strategy_id": "flat",
        "primary_timeframe": "15m",
        "as_of": datetime(2026, 9, 21, 12, 5, tzinfo=UTC),
        "expected_identity": artifact["identity"],
        "expected_producer": artifact["producer"],
        "current_artifact": artifact,
        "target_data_end": datetime(2026, 9, 21, 11, 0, tzinfo=UTC),
        "input_fingerprint": "same-input",
    }

    skipped = plan_reference_refresh(ReferenceRefreshContext(**base))

    assert (skipped.mode, skipped.reason) == ("skip", "SKIP_UNCHANGED")


def test_assess_reference_producer_rejects_absent_malformed_or_stale_evidence() -> None:
    expected = _producer("strategy-a")

    assert assess_reference_producer({"producer": expected}, expected) == ("available", None)
    assert assess_reference_producer({}, expected) == ("mismatch", "reference-producer-mismatch")
    assert assess_reference_producer({"producer": _producer("strategy-b")}, expected) == (
        "mismatch",
        "reference-producer-mismatch",
    )
    tampered = {**expected, "fingerprint": "0" * 64}
    assert assess_reference_producer({"producer": tampered}, expected) == (
        "mismatch",
        "reference-producer-mismatch",
    )


_AS_OF = datetime(2026, 9, 27, 12, 30, tzinfo=UTC)
_ENDS = {
    "BTC/USDT:USDT": datetime(2026, 9, 27, 12, tzinfo=UTC),
    # Two hours behind: still being stored, not delisted.
    "ETH/USDT:USDT": datetime(2026, 9, 27, 10, tzinfo=UTC),
    "OLD/USDT:USDT": datetime(2026, 9, 1, tzinfo=UTC),
}


def _refresh_trailing_store(
    tmp_path,
    monkeypatch,
    *,
    trading: set[str],
    downloads: set[str] | None = None,
    quoted_flat: bool = False,
    downloaders: list | None = None,
    selector_only: bool = False,
    membership: dict | None = None,
    signal_inputs: list | None = None,
    signal_gaps_are_attested: bool | None = None,
):
    """Refresh a strategy whose OLD pair stopped 26 days before the others.

    ``trading`` is what the venue's listing says now; ``downloads`` the pairs a
    download actually extends to the refresh instant (all it trades, unless the
    test says otherwise). Every other pair gets nothing past what is on disk.
    ``quoted_flat`` stores OLD as Binance serves a settled contract: its last
    price, no volume, every hour up to BTC's last candle. ``downloaders``
    collects the ``download`` each coverage call was handed. ``selector_only``
    states no list, and lays the document out as a server runs it: in a
    release's payload, beside the candidate ``membership`` when one is given,
    over a data directory holding candles alone.
    """

    extended = trading if downloads is None else downloads

    import pandas as pd

    from ohlryn.acquisition.result import CandleAcquisitionResult
    from ohlryn.acquisition.store import resolve_candle_destination
    from ohlryn.application.reference import producer as reference_producer

    data_dir = tmp_path / "data"
    for pair, end in _ENDS.items():
        dates = pd.date_range(end=end - pd.Timedelta(hours=1), periods=400, freq="1h", tz="UTC")
        frame = pd.DataFrame(
            {"date": dates, "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1.0}
        )
        if quoted_flat and pair == "OLD/USDT:USDT":
            flat = pd.date_range(
                start=end, end=_ENDS["BTC/USDT:USDT"] - pd.Timedelta(hours=1), freq="1h", tz="UTC"
            )
            quoted = pd.DataFrame(
                {"date": flat, "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 0.0}
            )
            frame = pd.concat([frame, quoted])
        path = resolve_candle_destination(pair, "1h", data_dir=data_dir, venue="binance")
        path.parent.mkdir(parents=True, exist_ok=True)
        frame.reset_index(drop=True).to_feather(path)

    asked = {}

    def coverage(pair, timeframe, *, data_dir, venue, as_of, download):
        asked[pair] = as_of
        if downloaders is not None:
            downloaders.append(download)
        path = resolve_candle_destination(pair, timeframe, data_dir=data_dir, venue=venue)
        frame = pd.read_feather(path)
        frame = frame[frame["date"] + pd.Timedelta(hours=1) <= as_of]
        if pair in extended:
            extra = pd.date_range(
                start=frame["date"].max() + pd.Timedelta(hours=1),
                end=as_of - pd.Timedelta(hours=1),
                freq="1h",
                tz="UTC",
            )
            frame = pd.concat([frame, frame.iloc[: len(extra)].assign(date=extra)])
        last = frame["date"].max().to_pydatetime() + pd.Timedelta(hours=1)
        gaps = () if last >= as_of.replace(minute=0) else ((last, as_of),)
        if venue == "bybit" and signal_gaps_are_attested is not None:
            from ohlryn.acquisition.store import find_gaps

            gaps += find_gaps(frame, pd.Timedelta(hours=1))
        return CandleAcquisitionResult(
            path,
            frame,
            False,
            remaining_gaps=gaps,
            source_answered_gaps=venue == "bybit" and bool(signal_gaps_are_attested),
        )

    listings = []

    def listed(venue, pairs):
        listings.append(list(pairs))
        return frozenset(pair for pair in pairs if pair in trading)

    monkeypatch.setattr(reference_producer, "ensure_candle_coverage", coverage)
    monkeypatch.setattr(reference_producer, "_trading_pairs", listed)
    document = bot()
    document["venue"]["exchange"] = document["data"]["exchange"] = "binance"
    document["strategies"][0]["instruments"] = sorted(_ENDS)
    if signal_inputs is not None:
        document["strategies"][0]["signal_inputs"] = signal_inputs
    config_root = tmp_path
    if selector_only:
        del document["strategies"][0]["instruments"]
        document["strategies"][0]["live"]["instrument_universe"] = {
            "source": "exchange",
            "quote": "USDT",
            "contract": "perpetual",
            "status": "trading",
            "refresh_interval_seconds": 300,
        }
        config_root = tmp_path / "release" / "payload"
        config_root.mkdir(parents=True)
        (config_root / "bot.json").write_text(json.dumps(document))
        if membership is not None:
            path = config_root / UNIVERSE_MEMBERSHIP_DOCUMENT
            path.parent.mkdir()
            path.write_text(json.dumps(membership))
        # Candles alone: no listing file, no classification metadata.
        assert {p.suffix for p in data_dir.rglob("*") if p.is_file()} == {".feather"}
    strategy_id = document["strategies"][0]["id"]
    reference_dir = tmp_path / "reference"
    outcomes = refresh_bot(
        document,
        "demo-rank",
        reference_dir,
        config_root=config_root,
        data_directory=data_dir,
        as_of=_AS_OF,
        clock=lambda: _AS_OF,
        run=lambda spec, **_: ([], [], 0.0),
        producers={strategy_id: _producer()},
    )
    return outcomes[strategy_id], reference_dir / strategy_id, asked, listings


def test_a_delisted_instrument_is_referenced_through_its_last_candle(tmp_path, monkeypatch) -> None:
    """A strategy's ``instruments`` are the history it was tested on.

    the ranking example's hold 677 perpetuals, 150 of them long delisted. The refresh asked
    for every one of them through the refresh instant, so a contract that
    stopped trading in 2022 could never be complete and no reference was ever
    published. A pair that trails the others by more than the backtest's
    delisting threshold and that the venue no longer trades is referenced
    through its last candle instead -- and only that pair is asked about.
    """

    succeeded, stem, asked, listings = _refresh_trailing_store(
        tmp_path, monkeypatch, trading={"BTC/USDT:USDT", "ETH/USDT:USDT"}
    )

    failure = stem.with_suffix(".failure.json")
    assert succeeded, failure.exists() and failure.read_text()
    assert listings == [["OLD/USDT:USDT"]]
    assert asked["OLD/USDT:USDT"] == _ENDS["OLD/USDT:USDT"]
    assert asked["ETH/USDT:USDT"] == asked["BTC/USDT:USDT"] == _AS_OF
    artifact = json.loads(stem.with_suffix(".ref.json").read_text())
    series = {row["pair"]: row for row in artifact["coverage"]["series"]}
    assert series["OLD/USDT:USDT"]["historical_end"] == _ENDS["OLD/USDT:USDT"].isoformat()
    assert "historical_end" not in series["ETH/USDT:USDT"]
    assert artifact["data_end"] == datetime(2026, 9, 27, 12, tzinfo=UTC).isoformat()


def test_a_selector_only_strategy_is_referenced_on_its_released_membership(
    tmp_path, monkeypatch
) -> None:
    """No fixed list: the release's candidate membership is the cohort.

    A server's data holds candles and nothing else -- no listing files, no
    classification metadata -- so the cohort comes from the membership the
    candidate resolved and the release carries beside the bot document. Which
    member has delisted is asked as it is for a fixed list.
    """

    strategy_id = bot()["strategies"][0]["id"]
    members = sorted(_ENDS, reverse=True)
    succeeded, stem, asked, listings = _refresh_trailing_store(
        tmp_path,
        monkeypatch,
        trading={"BTC/USDT:USDT", "ETH/USDT:USDT"},
        selector_only=True,
        membership={strategy_id: members, "another": ["XRP/USDT:USDT"]},
    )

    failure = stem.with_suffix(".failure.json")
    assert succeeded, failure.exists() and failure.read_text()
    assert listings == [["OLD/USDT:USDT"]]
    assert asked["OLD/USDT:USDT"] == _ENDS["OLD/USDT:USDT"]
    artifact = json.loads(stem.with_suffix(".ref.json").read_text())
    series = {row["pair"]: row for row in artifact["coverage"]["series"]}
    assert series["OLD/USDT:USDT"]["historical_end"] == _ENDS["OLD/USDT:USDT"].isoformat()
    # Identified by this strategy's members alone: neither their order nor
    # another strategy's entry in the same file moves it.
    assert artifact["coverage"]["universe"] == {
        "basis": "candidate-membership-cohort-v1",
        "members": sorted(_ENDS),
        "source": {"document": UNIVERSE_MEMBERSHIP_DOCUMENT, "strategy": strategy_id},
        "cohort_sha256": hashlib.sha256(
            json.dumps(sorted(_ENDS), separators=(",", ":")).encode()
        ).hexdigest(),
    }
    assert artifact["identity"]["settings"]["strategy"]["instrument_universe"]["quote"] == "USDT"


@pytest.mark.parametrize(
    ("membership", "message"),
    [
        (lambda _strategy: None, "does not exist"),
        (lambda _strategy: {"another": ["BTC/USDT:USDT"]}, "names no members for strategy"),
        (lambda strategy: {strategy: []}, "must be instrument ids"),
    ],
)
def test_a_selector_only_strategy_without_its_membership_fails_naming_it(
    tmp_path, monkeypatch, membership, message
) -> None:
    """Never today's registry or the local store in its place: the refresh fails."""

    strategy_id = bot()["strategies"][0]["id"]
    succeeded, stem, asked, _ = _refresh_trailing_store(
        tmp_path,
        monkeypatch,
        trading=set(_ENDS),
        selector_only=True,
        membership=membership(strategy_id),
    )

    assert not succeeded
    assert asked == {}
    reason = json.loads(stem.with_suffix(".failure.json").read_text())["reason"]
    assert message in reason
    assert repr(strategy_id) in reason
    assert str(tmp_path / "release" / "payload" / UNIVERSE_MEMBERSHIP_DOCUMENT) in reason
    assert not stem.with_suffix(".ref.json").exists()


def test_a_settled_contract_quoted_flat_is_referenced_through_its_last_trade(
    tmp_path, monkeypatch
) -> None:
    """Binance keeps quoting a settled contract flat, so its store never trails.

    Read as quoted, OLD would be asked for through now and referenced trading
    at a frozen price, which the backtest no longer does. Its flat tail is
    trimmed as the backtest trims it, and it is then as delisted as a contract
    whose candles simply stop.
    """

    succeeded, stem, asked, listings = _refresh_trailing_store(
        tmp_path, monkeypatch, trading={"BTC/USDT:USDT", "ETH/USDT:USDT"}, quoted_flat=True
    )

    assert succeeded, stem.with_suffix(".failure.json").read_text()
    assert listings == [["OLD/USDT:USDT"]]
    assert asked["OLD/USDT:USDT"] == _ENDS["OLD/USDT:USDT"]
    artifact = json.loads(stem.with_suffix(".ref.json").read_text())
    series = {row["pair"]: row for row in artifact["coverage"]["series"]}
    assert series["OLD/USDT:USDT"]["historical_end"] == _ENDS["OLD/USDT:USDT"].isoformat()


def test_a_pair_that_only_fell_behind_fails_the_refresh(tmp_path, monkeypatch) -> None:
    """Trailing is not delisting while the venue still trades the pair.

    A download that kept failing for one pair leaves it as far behind as a
    delisting would. Closing it at its last stored price would publish a
    reference that silently stopped trading a live contract; asking for it
    through now makes the refresh fail where an operator can see it.
    """

    succeeded, stem, asked, _ = _refresh_trailing_store(
        tmp_path,
        monkeypatch,
        trading=set(_ENDS),
        downloads={"BTC/USDT:USDT", "ETH/USDT:USDT"},
    )

    assert not succeeded
    assert asked["OLD/USDT:USDT"] == _AS_OF
    reason = json.loads(stem.with_suffix(".failure.json").read_text())["reason"]
    assert reason.startswith("candle acquisition incomplete: OLD/USDT:USDT")
    assert not stem.with_suffix(".ref.json").exists()


def _refresh_with_hole(tmp_path, monkeypatch, *, unavailable=(), hole_at=100):
    """Refresh one pair whose venue never published the candle at ``hole_at``.

    BNX, ICP, TLM and LIT each miss days the venue's archive and its REST
    endpoint both answer for without them -- BNX's 2022-04-17 among them.
    """

    import pandas as pd

    from ohlryn.acquisition.result import CandleAcquisitionResult, UnavailableSegment
    from ohlryn.application.reference import producer as reference_producer

    as_of = _AS_OF
    dates = pd.date_range(
        end=as_of.replace(minute=0) - pd.Timedelta(hours=1), periods=400, freq="1h", tz="UTC"
    )
    frame = (
        pd.DataFrame(
            {"date": dates, "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1.0}
        )
        .drop(index=hole_at)
        .reset_index(drop=True)
    )
    hole = dates[hole_at].to_pydatetime()

    def coverage(pair, timeframe, *, data_dir, venue, as_of, download):
        return CandleAcquisitionResult(
            tmp_path / "unused.feather",
            frame,
            False,
            unavailable_segments=tuple(
                UnavailableSegment(name, "timed out") for name in unavailable
            ),
            remaining_gaps=((hole, hole),),
        )

    monkeypatch.setattr(reference_producer, "ensure_candle_coverage", coverage)
    document = bot()
    document["venue"]["exchange"] = document["data"]["exchange"] = "binance"
    strategy_id = document["strategies"][0]["id"]
    reference_dir = tmp_path / "reference"
    outcomes = refresh_bot(
        document,
        "demo-rank",
        reference_dir,
        config_root=tmp_path,
        as_of=as_of,
        clock=lambda: as_of,
        run=lambda spec, **_: ([], [], 0.0),
        producers={strategy_id: _producer()},
    )
    return outcomes[strategy_id], reference_dir / strategy_id, hole


def test_a_candle_the_venue_never_published_does_not_block_the_reference(
    tmp_path, monkeypatch
) -> None:
    """The backtest steps over it; the reference records it and does the same."""

    succeeded, stem, hole = _refresh_with_hole(tmp_path, monkeypatch)

    assert succeeded, stem.with_suffix(".failure.json").read_text()
    (row,) = json.loads(stem.with_suffix(".ref.json").read_text())["coverage"]["series"]
    assert row["source_gaps"] == [[hole.isoformat(), hole.isoformat()]]


def test_a_hole_is_not_the_venues_while_a_source_failed_to_answer(tmp_path, monkeypatch) -> None:
    succeeded, stem, _ = _refresh_with_hole(tmp_path, monkeypatch, unavailable=("2022-04",))

    assert not succeeded
    assert "candle acquisition incomplete" in stem.with_suffix(".failure.json").read_text()
    assert not stem.with_suffix(".ref.json").exists()


@pytest.mark.parametrize(
    ("venue", "pairs"), [("binance", 677), ("binance", 12), ("bybit", 677), ("binance", None)]
)
def test_a_wide_binance_refresh_shares_one_funding_batch_across_its_pairs(
    tmp_path, monkeypatch, venue, pairs
) -> None:
    from ohlryn.application.reference import producer as reference_producer

    opened: list[object] = []

    class Batch:
        def __init__(self) -> None:
            opened.append(self)
            self.closed = False

        def download(self, *args, **kwargs):  # pragma: no cover - identity only
            raise AssertionError

        def __enter__(self):
            return self

        def __exit__(self, *_exc) -> None:
            self.closed = True

    seen: dict[str, object] = {}

    def inner(document, runtime_id, reference_dir, *, funding, **kwargs):
        seen["funding"] = funding
        return {}

    monkeypatch.setattr(reference_producer, "BinanceFundingBatch", Batch)
    monkeypatch.setattr(reference_producer, "_refresh_bot", inner)
    document = bot()
    document["venue"]["exchange"] = venue
    if pairs is None:
        # Selector-only: the cohort is the venue's perpetuals, not a counted list.
        del document["strategies"][0]["instruments"]
        document["strategies"][0]["live"]["instrument_universe"] = {"quote": "USDT"}
    else:
        document["strategies"][0]["instruments"] = [f"P{i}/USDT:USDT" for i in range(pairs)]

    reference_producer.refresh_bot(document, "bot", tmp_path, config_root=tmp_path)

    if venue == "bybit" or (pairs is not None and pairs < 100):
        assert opened == [] and seen["funding"] is None
        return
    (batch,) = opened
    assert batch.closed
    assert seen["funding"].keywords == {"download": batch.download}


@pytest.mark.parametrize(("venue", "shared"), [("binance", True), ("bybit", False)])
def test_a_binance_refresh_downloads_its_candles_through_one_shared_batch(
    tmp_path, monkeypatch, venue, shared
) -> None:
    from ohlryn.application.reference import producer as reference_producer

    opened: list[object] = []

    class Batch:
        def __init__(self) -> None:
            opened.append(self)
            self.closed = False

        def download(self, *args, **kwargs):  # pragma: no cover - identity only
            raise AssertionError

        def __enter__(self):
            return self

        def __exit__(self, *_exc) -> None:
            self.closed = True

    seen: dict[str, object] = {}

    def inner(document, runtime_id, reference_dir, *, candles=None, **kwargs):
        seen["candles"] = candles
        seen["open_while_running"] = [not batch.closed for batch in opened]
        return {}

    monkeypatch.setattr(reference_producer, "BinanceCandleBatch", Batch)
    monkeypatch.setattr(reference_producer, "_refresh_bot", inner)
    document = bot()
    document["venue"]["exchange"] = venue

    reference_producer.refresh_bot(document, "bot", tmp_path, config_root=tmp_path)

    if not shared:
        assert opened == [] and seen["candles"] is None
        return
    (batch,) = opened
    assert seen["candles"] == batch.download
    assert seen["open_while_running"] == [True]
    assert batch.closed


def test_every_candle_acquisition_of_a_refresh_goes_through_the_batch_downloader(
    tmp_path, monkeypatch
) -> None:
    from ohlryn.application.reference import producer as reference_producer

    class Batch:
        def __enter__(self):
            return self

        def __exit__(self, *_exc) -> None:
            pass

        def download(self, *args, **kwargs):  # pragma: no cover - identity only
            raise AssertionError

    batch = Batch()
    monkeypatch.setattr(reference_producer, "BinanceCandleBatch", lambda: batch)
    downloaders: list = []

    succeeded, stem, asked, _ = _refresh_trailing_store(
        tmp_path,
        monkeypatch,
        trading={"BTC/USDT:USDT", "ETH/USDT:USDT"},
        downloaders=downloaders,
    )

    failure = stem.with_suffix(".failure.json")
    assert succeeded, failure.exists() and failure.read_text()
    assert len(downloaders) == len(asked) > 1
    assert all(download == batch.download for download in downloaders)


@pytest.mark.parametrize(
    "first_outcome", ["success", "skip", "early_skip", "failure", "funding_failure"]
)
def test_refresh_releases_previous_strategy_objects(tmp_path, monkeypatch, first_outcome):
    import gc
    import weakref
    from copy import deepcopy

    import pandas as pd

    from ohlryn.acquisition.result import CandleAcquisitionResult, SeriesAcquisitionResult
    from ohlryn.application.reference import producer as module
    from ohlryn.application.reference.checkpoint import ReferenceExecution

    class History(list):
        pass

    document = bot()
    document["venue"]["exchange"] = document["data"]["exchange"] = "bybit"
    document["cost_model"]["funding"] = {"enabled": True}
    first = document["strategies"][0]
    second = deepcopy(first)
    second["id"] = "second"
    document["strategies"].append(second)
    alive = []
    calls = 0
    funding_calls = 0
    moment = datetime(2026, 9, 27, 12, tzinfo=UTC)

    def coverage(*args, **kwargs):
        nonlocal calls
        calls += 1
        frame = pd.DataFrame({"date": pd.date_range(end=moment, periods=3, freq="1h")[:-1]})
        alive.append(weakref.ref(frame))
        return CandleAcquisitionResult(tmp_path / "candles", frame, False)

    def funding(*args, **kwargs):
        nonlocal funding_calls
        funding_calls += 1
        frame = pd.DataFrame({"date": [moment]})
        alive.append(weakref.ref(frame))
        return SeriesAcquisitionResult(
            tmp_path / "funding",
            frame,
            False,
            remaining_gaps=((moment, moment),) if first_outcome == "funding_failure" else (),
        )

    def execution(spec, **kwargs):
        trades, equity = History(), History()
        alive.extend([weakref.ref(trades), weakref.ref(equity)])
        return ReferenceExecution(trades, equity, 0.0, generation="a" * 32)

    def read_reference(path):
        if path.name == "second.ref.json":
            gc.collect()
            assert alive and all(ref() is None for ref in alive)
        if first_outcome == "early_skip" and path.name == f"{first['id']}.ref.json":
            trades, equity = History(), History()
            alive.extend([weakref.ref(trades), weakref.ref(equity)])
            return {
                "identity": module.build_reference_identity(document, "lifetime", first["id"]),
                "producer": _producer(),
                "refresh": {
                    "cadence_slot": module.reference_cadence_slot(moment, "1h").isoformat()
                },
                "trades": trades,
                "equity_curve": equity,
            }
        return None

    original_plan = module.plan_reference_refresh

    def plan(context):
        result = original_plan(context)
        if (
            first_outcome == "skip"
            and context.strategy_id == first["id"]
            and context.target_data_end
        ):
            return module.ReferenceRefreshPlan(
                "skip",
                "SKIP_UNCHANGED",
                context.runtime_id,
                context.strategy_id,
                context.target_data_end,
                result.cadence_slot,
            )
        return result

    original_publish = module.publish_generation

    def publish(path, *args, **kwargs):
        if first_outcome == "failure" and path.stem.startswith(first["id"]):
            raise ValueError("publication interrupted")
        return original_publish(path, *args, **kwargs)

    monkeypatch.setattr(module, "_read_reference", read_reference)
    monkeypatch.setattr(module, "ensure_candle_coverage", coverage)
    monkeypatch.setattr(module, "_delisted", lambda *a, **k: set())
    monkeypatch.setattr(module, "execute_reference", execution)
    monkeypatch.setattr(module, "plan_reference_refresh", plan)
    monkeypatch.setattr(module, "publish_generation", publish)
    outcomes = refresh_bot(
        document,
        "lifetime",
        tmp_path / "reference",
        config_root=tmp_path,
        as_of=moment,
        clock=lambda: moment,
        funding=funding,
        producers={s["id"]: _producer() for s in document["strategies"]},
    )
    assert outcomes == {
        first["id"]: first_outcome not in {"failure", "funding_failure"},
        second["id"]: first_outcome != "funding_failure",
    }
    assert funding_calls == 1  # Same coverage is reused without retaining its frame.


# --- a venue bot that decides on US fund closes -----------------------------------------------

_FUND_CLOSES = [
    {
        "kind": "candles",
        "exchange": "us",
        "source": "eodhd",
        "delivery": "closed",
        "timeframe": "1d",
        "calendar": "nyse_rth",
        "symbols": ["SPY"],
    }
]


def _fund_vendor(
    monkeypatch, *, fails: bool = False, days: tuple[str, ...] = ("2026-09-24", "2026-09-25")
) -> list[str]:
    import pandas as pd

    from ohlryn.acquisition.equity_sources import (
        EquitySourceError,
        EquityUpdate,
        empty_dividends,
        empty_splits,
    )

    asked: list[str] = []

    def prepare(symbol, *, data_dir, key, full, now=None, timeframes=(), start=None):
        asked.append(symbol)
        assert key.value == "e-key"
        if fails:
            raise EquitySourceError(f"{symbol}: the vendor refused")
        closes = [661.0 + index for index in range(len(days))]
        bars = pd.DataFrame(
            {
                "date": pd.to_datetime(list(days), utc=True),
                "open": closes,
                "high": closes,
                "low": closes,
                "close": closes,
                "volume": [1.0] * len(days),
                "adjusted_close": closes,
            }
        )
        return EquityUpdate("eodhd", "us", symbol, bars, empty_splits(), empty_dividends())

    monkeypatch.setenv("EODHD_API_KEY", "e-key")
    monkeypatch.setattr("ohlryn.application.config_data._preparer", lambda source: prepare)
    return asked


def test_a_venue_bot_refreshes_its_signal_inputs_from_their_source(tmp_path, monkeypatch) -> None:
    """No broker keeps them here, so the reference asks the input's vendor itself."""

    from ohlryn.data.equity_store import source_file

    asked = _fund_vendor(monkeypatch)

    succeeded, stem, _, _ = _refresh_trailing_store(
        tmp_path,
        monkeypatch,
        trading={"BTC/USDT:USDT", "ETH/USDT:USDT"},
        signal_inputs=_FUND_CLOSES,
    )

    failure = stem.with_suffix(".failure.json")
    assert succeeded, failure.exists() and failure.read_text()
    assert asked == ["SPY"]
    data = tmp_path / "data"
    assert source_file(data, "eodhd", "us", "1d", "SPY").is_file()
    state = json.loads(stem.with_suffix(".vendor.json").read_text())
    assert "succeeded_slot" in state and "error" not in state


def test_a_venue_bot_whose_signal_vendor_fails_keeps_its_reference_and_says_so(
    tmp_path, monkeypatch
) -> None:
    """Nothing fills the sessions here; a decision that needs one waits for it."""

    from ohlryn.data.equity_store import source_file

    # Stored by an earlier refresh; a first deploy with none is refused at assembly.
    _fund_vendor(monkeypatch, days=("2026-09-23", "2026-09-24"))
    _refresh_trailing_store(
        tmp_path,
        monkeypatch,
        trading={"BTC/USDT:USDT", "ETH/USDT:USDT"},
        signal_inputs=_FUND_CLOSES,
    )
    stored = source_file(tmp_path / "data", "eodhd", "us", "1d", "SPY")
    before = stored.read_bytes()
    # As in a later slot: neither the reference nor the vendor's answer stands.
    for name in ("demo-momentum.vendor.json", "demo-momentum.ref.json"):
        (tmp_path / "reference" / name).unlink()
    asked = _fund_vendor(monkeypatch, fails=True)

    succeeded, stem, _, _ = _refresh_trailing_store(
        tmp_path,
        monkeypatch,
        trading={"BTC/USDT:USDT", "ETH/USDT:USDT"},
        signal_inputs=_FUND_CLOSES,
    )

    failure = stem.with_suffix(".failure.json")
    assert succeeded, failure.exists() and failure.read_text()
    assert asked == ["SPY"]
    assert stored.read_bytes() == before
    (warning,) = json.loads(stem.with_suffix(".ref.json").read_text())["refresh"]["warnings"]
    assert "the vendor refused" in warning
    assert "signal inputs keep the sessions already stored" in warning


_REFRESH = {"trading": {"BTC/USDT:USDT", "ETH/USDT:USDT"}}


def _refusing_vendor(tmp_path, monkeypatch, gap: list[float]):
    """SPY stored by an earlier refresh, and a vendor whose next read is ``gap[0]`` off.

    Its adjusted close leaves out a dividend its own ledger has; a tolerance
    of at least the gap lets the read through.
    """

    from ohlryn.acquisition.equity_sources import AdjustmentMismatch
    from ohlryn.application import config_data
    from ohlryn.data.equity_store import source_file

    _fund_vendor(monkeypatch, days=("2026-09-23", "2026-09-24"))
    _refresh_trailing_store(tmp_path, monkeypatch, **_REFRESH, signal_inputs=_FUND_CLOSES)
    stored = source_file(tmp_path / "data", "eodhd", "us", "1d", "SPY")
    for name in ("demo-momentum.vendor.json", "demo-momentum.ref.json"):
        (tmp_path / "reference" / name).unlink()
    _fund_vendor(monkeypatch)
    answered = config_data._preparer("eodhd")

    def refusing(symbol, *, tolerance=5e-4, **options):
        if tolerance < gap[0]:
            raise AdjustmentMismatch(
                f"differs by {gap[0]:.4%}", gap=gap[0], allowed=tolerance, day="2026-09-24"
            )
        return answered(symbol, **options)

    monkeypatch.setattr(config_data, "_preparer", lambda source: refusing)
    return stored, stored.read_bytes()


def _refresh_again(tmp_path, monkeypatch):
    # As in a later slot: the reference is due again.
    (tmp_path / "reference" / "demo-momentum.ref.json").unlink(missing_ok=True)
    return _refresh_trailing_store(tmp_path, monkeypatch, **_REFRESH, signal_inputs=_FUND_CLOSES)


def test_a_refused_vendor_read_waits_for_a_person_to_adopt_it(tmp_path, monkeypatch) -> None:
    """A read whose adjusted close its own actions do not rebuild is not written on its own.

    The refusal is a record a person can act on, from the first one; adopting
    it lets exactly what they were shown in on the next refresh.
    """

    from ohlryn.application.reference.producer import adopt_vendor_read

    stored, before = _refusing_vendor(tmp_path, monkeypatch, [0.003835])

    succeeded, stem, _, _ = _refresh_again(tmp_path, monkeypatch)

    assert succeeded
    assert stored.read_bytes() == before
    record = json.loads(stem.with_suffix(".attention.json").read_text())
    assert record["kind"] == "reference_data_rejected"
    assert record["choices"] == ["adopt", "hold"]
    assert record["instruments"] == [
        {
            "instrument_id": "SPY",
            "source": "eodhd",
            "gap": 0.003835,
            "allowed": 0.0005,
            "day": "2026-09-24",
            "reason": "differs by 0.3835%",
        }
    ]

    assert adopt_vendor_read(tmp_path / "reference", "demo-momentum", at=_AS_OF) == {
        "SPY": 0.003835
    }
    succeeded, stem, _, _ = _refresh_again(tmp_path, monkeypatch)

    assert succeeded
    assert stored.read_bytes() != before
    assert not stem.with_suffix(".attention.json").exists()
    assert "adopted" not in json.loads(stem.with_suffix(".vendor.json").read_text())


def test_an_adopted_read_that_got_worse_is_refused_again(tmp_path, monkeypatch) -> None:
    """Adopting is a word on the gap a person saw, not on whatever the vendor says next."""

    from ohlryn.application.reference.producer import adopt_vendor_read

    gap = [0.003835]
    stored, before = _refusing_vendor(tmp_path, monkeypatch, gap)
    _refresh_again(tmp_path, monkeypatch)
    adopt_vendor_read(tmp_path / "reference", "demo-momentum", at=_AS_OF)
    gap[0] = 0.005

    succeeded, stem, _, _ = _refresh_again(tmp_path, monkeypatch)

    assert succeeded
    assert stored.read_bytes() == before
    record = json.loads(stem.with_suffix(".attention.json").read_text())
    assert record["instruments"][0]["gap"] == 0.005


def test_a_venue_bot_whose_vendor_answers_without_the_owed_session_asks_again_after_the_pause(
    tmp_path, monkeypatch
) -> None:
    """An answer is not the session: nothing here fills it, so the slot does not close on it."""

    from datetime import timedelta

    asked = _fund_vendor(monkeypatch, days=("2026-09-23", "2026-09-24"))

    succeeded, stem, _, _ = _refresh_trailing_store(
        tmp_path,
        monkeypatch,
        trading={"BTC/USDT:USDT", "ETH/USDT:USDT"},
        signal_inputs=_FUND_CLOSES,
    )

    failure = stem.with_suffix(".failure.json")
    assert succeeded, failure.exists() and failure.read_text()
    assert asked == ["SPY"]
    (warning,) = json.loads(stem.with_suffix(".ref.json").read_text())["refresh"]["warnings"]
    assert "answered without the 2026-09-25 session for SPY" in warning
    state = json.loads(stem.with_suffix(".vendor.json").read_text())
    assert state["ledger_awaited_at"] == _AS_OF.isoformat()

    # Inside the pause the slot stays closed; past it the vendor is asked again.
    from ohlryn.application.reference import producer as reference_producer

    slot = datetime.fromisoformat(state["succeeded_slot"])
    vendor_state = stem.with_suffix(".vendor.json")
    monkeypatch.setattr(
        reference_producer, "_refresh_declared_data", lambda *a, **k: asked.append("again")
    )
    ask = {"native": None, "data_dir": tmp_path / "data", "slot": slot, "state_path": vendor_state}
    reference_producer._ask_vendor(moment=_AS_OF + timedelta(minutes=30), **ask)
    assert asked == ["SPY"]
    reference_producer._ask_vendor(moment=_AS_OF + timedelta(hours=1, minutes=1), **ask)
    assert asked == ["SPY", "again"]


def test_a_signal_session_landing_later_is_new_input_for_the_reference() -> None:
    from ohlryn.application.reference.producer import _reference_input_fingerprint

    coverage = {"series": [], "funding": []}
    plain = _reference_input_fingerprint(coverage, _AS_OF)
    held = {**coverage, "signals": [{"symbol": "SPY", "last_session": "2026-09-24"}]}
    landed = {**coverage, "signals": [{"symbol": "SPY", "last_session": "2026-09-25"}]}

    assert _reference_input_fingerprint(held, _AS_OF) != plain
    assert _reference_input_fingerprint(landed, _AS_OF) != _reference_input_fingerprint(
        held, _AS_OF
    )


def test_a_venue_bot_without_signal_inputs_asks_no_vendor(tmp_path, monkeypatch) -> None:
    asked = _fund_vendor(monkeypatch)

    succeeded, stem, _, _ = _refresh_trailing_store(
        tmp_path, monkeypatch, trading={"BTC/USDT:USDT", "ETH/USDT:USDT"}
    )

    assert succeeded
    assert asked == []
    assert not stem.with_suffix(".vendor.json").exists()


@pytest.mark.parametrize(
    ("hours", "attested", "failure"),
    [
        ([10, 11], True, None),
        ([7, 9, 10, 11], True, None),
        ([7, 9, 10, 11], False, "signal input incomplete"),
        ([7, 8, 9, 11], True, "signal input too short"),
        ([11], True, "signal input too short"),
        ([10], True, "signal input incomplete"),
    ],
)
def test_reference_requires_the_signal_venues_own_closed_history(
    tmp_path, monkeypatch, hours, attested, failure
):
    import pandas as pd

    from ohlryn.acquisition.store import resolve_candle_destination

    pair = "EXAMPLE/USDT"
    path = resolve_candle_destination(pair, "1h", data_dir=tmp_path / "data", venue="bybit")
    path.parent.mkdir(parents=True)
    dates = [pd.Timestamp(_AS_OF.replace(hour=hour, minute=0)) for hour in hours]
    pd.DataFrame(
        {"date": dates, "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1.0}
    ).to_feather(path)
    signal = {
        "id": "other",
        "exchange": "bybit",
        "market_type": "spot",
        "symbol": pair,
        "timeframe": "1h",
        "required_history_bars": 2,
    }
    ok, stem, requested, _ = _refresh_trailing_store(
        tmp_path,
        monkeypatch,
        trading={"BTC/USDT:USDT", "ETH/USDT:USDT"},
        signal_inputs=[signal],
        signal_gaps_are_attested=attested,
    )
    assert requested[pair] == _AS_OF
    if failure is None:
        assert ok, stem.with_suffix(".failure.json").read_text()
    else:
        assert not ok
        assert failure in stem.with_suffix(".failure.json").read_text()
