"""Byte-level golden for the artifact a finished engine run publishes.

Every behavioural check elsewhere asserts one property of one run. This module
asserts all of them at once, on the bytes: the manifest, the trade stream, the
equity stream, the costs and the forced closes are hashed together, so a change
in any of them lands here whether or not some behavioural check happens to
overlap it.

That makes this the guard the transplant is held to. A number that moves without
anyone deciding it should fails here first, and updating a digest is the act of
recording that a divergence was reviewed.

The runs state their own identity and instant, because a golden over
auto-generated provenance would only ever hash a fresh value. Everything else --
the candles, the strategy source, the costs, the account -- is fixed here.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from _engine_backtest import (
    _EPOCH,
    _PAIR,
    _TIMEFRAME,
    Backtester,
    StrategyRun,
    _EnterThenExitStrategy,
    _frame,
    _FrameDataSource,
)
from _golden_strategies import (
    _AddingStrategy,
    _LeveredStrategy,
    _ShortStrategy,
)

from ohlryn.backtest import MarginSpec, RunManifest
from ohlryn.backtest.engine import publish_engine_run
from ohlryn.backtest.engine.market import MarketType

_RUN_ID = "golden-run"
_CREATED_AT = datetime(2026, 1, 2, tzinfo=UTC)
_COMMISSION = 0.0005
_SLIPPAGE = 0.0002

# A candle series with one rise and one fall, so a run that reacts to either
# direction has something to react to.
_CLOSES = [100.0, 100.0, 110.0, 120.0, 120.0]
# Deep enough to run a levered position through its maintenance margin.
_CRASH_CLOSES = [100.0, 100.0, 60.0, 55.0, 55.0]


_CASES: dict[str, dict[str, object]] = {
    "signal_entry_and_exit": {"strategy_cls": _EnterThenExitStrategy, "closes": _CLOSES},
    "scale_in": {"strategy_cls": _AddingStrategy, "closes": _CLOSES},
    "short_round_trip": {
        "strategy_cls": _ShortStrategy,
        "closes": _CLOSES,
        "naked_short": True,
    },
    "levered_liquidation": {
        "strategy_cls": _LeveredStrategy,
        "closes": _CRASH_CLOSES,
        "margin_mode": "isolated",
    },
    # The same run as `signal_entry_and_exit` on a two-unit contract. Sizing is
    # stake-driven, so the money is expected to match that case exactly and the
    # quantities to be half of it; a separate digest is what records that the
    # published bytes differ only where quantity is written down.
    "contract_multiplier": {
        "strategy_cls": _EnterThenExitStrategy,
        "closes": _CLOSES,
        "multiplier": 2,
    },
}

# A digest moves for two different reasons, and telling them apart is the whole
# point of recording one. Either the run decided something else -- which is a
# divergence and needs deciding -- or the artifact attests the same run
# differently. The second happens whenever the contract source changes, because
# a strategy is attested by the source of every class it inherits from. Only the
# per-file comparison separates them, so a re-baseline states which kind it is:
# either the datasets are unchanged and the manifest alone moved, or a
# behavioural divergence was reviewed and decided.
# 2026-08-18 re-baseline, on renaming account permission fields to
# max_leverage/short_enabled. The datasets do not move; only the canonical spec
# and the fingerprints that attest it change.
# 2026-08-18, on the engine reading the declared instrument registry. The four
# cases above are byte-identical over that change: their registries declare
# `multiplier: 1`, and a one-unit contract is what the engine assumed before it
# was told. The new case is the first run on a contract worth more than one unit.
# 2026-09-19, on the manifest recording `reporting_currency`. Every case moves,
# and every case moves for the same reason: one key was added to the manifest,
# so the content fingerprint over it changed. The datasets are byte-identical.
# The reader used to reach `spec.account.settlement_currency` for this, which
# meant reviving the stored spec as a `BacktestSpec` -- "whatever ran, it was a
# candle run" -- and an allocation artifact died on the first key.
# 2026-09-22: IStrategy source changed in b9a47bd (checkpoint callbacks).
# Restoring only the parent contract source reproduces every previous digest.
# Every data/*.jsonl byte is unchanged; only source/content fingerprints move.
# Q15 portfolio callbacks change inherited source identity only. Baseline archive
# comparison confirms all five cases retain byte-identical data/*.jsonl.
# Q15 cycle admission callback: baseline 1994f684 archive comparison again
# confirms byte-identical datasets for every case; manifest identity alone moves.
# 2026-09-27 (Q7b): the equity stream is stored as data/equity.parquet instead of
# data/equity.jsonl. Base 0f4085e comparison: trades, orders, costs and
# liquidations JSONL are byte-identical in every case and every equity record
# reads back equal; the file set, the equity bytes and the manifest move.
# 2026-09-28: the manifest stops writing `schema_version` and every present
# dataset descriptor stops writing `record_schema_version`; neither was ever
# bumped. Putting both keys back into the new manifest and recomputing its
# content fingerprint reproduces every previous digest exactly, so every data
# file is byte-identical and only the manifest moves.
# 2026-09-28: trades, orders, costs and liquidations are stored as
# data/<name>.parquet instead of data/<name>.jsonl. Base 4f276bf comparison:
# every record of every case decodes back equal to the old JSONL record, with
# the same keys, key order and int/float types; equity.parquet is
# byte-identical. The file set, the record-dataset bytes and the manifest move.
# 2026-10-04: IStrategy source changed in 8d3ff60 (schedule metadata), which
# landed without a re-baseline. Base 8d3ff60^ comparison: every data/*.parquet
# byte is unchanged in all five cases; only manifest.json moves, and in it only
# strategy_fingerprints.example and the artifact_content_fingerprint over it.
# 2026-10-04: warmup_bars retired from IStrategy (history is the
# required_history_bars setting). Base cb0ff72 comparison: every data/*.parquet
# byte is unchanged in all five cases; only manifest.json moves, and in it only
# strategy_fingerprints.example and the artifact_content_fingerprint over it.
# 2026-10-10: the checkpoint hooks retired from IStrategy (the engine judges
# strategy state itself). Base e417300 comparison: every data/*.parquet byte is
# unchanged in all five cases; only manifest.json moves, and in it only
# strategy_fingerprints.example and the artifact_content_fingerprint over it.
# 2026-10-16: get_capital True now reads weighted whole-account equity.
# Base ac1f89c2 archive comparison proves every data/*.parquet byte unchanged;
# only strategy_fingerprints and artifact_content_fingerprint in manifest.json move.
# Synthetic fixture rename: all dataset bytes match; the source fingerprints move.
_EXPECTED_DIGESTS: dict[str, str] = {
    "contract_multiplier": "8f598483badebe46bc7f226e9e5a2eea106ef0aca11d50a2fa62f4413f8294e7",
    "levered_liquidation": "240fd7845dcf8fa11dd4837b90762d31f669d1812297440372c5a3b394c4dbfb",
    "scale_in": "c251e8165846b12c19bcc52478b07e6dfb58afcf1013ea21257314bf4dadc269",
    "short_round_trip": "4d930e46658d1b5023d41b668bf0d883b3f042c4d472e1551611511918c2b200",
    "signal_entry_and_exit": "e4fc87dbf79e949afb62735d65e177bcdfbf05c04b889f54264d4ffe00421cde",
}


def _spec(*, naked_short: bool = False, margin_policy: str = "cross", multiplier: int = 1):
    from ohlryn.backtest import (
        AccountSpec,
        BacktestSpec,
        CostComponentSpec,
        CostModelSpec,
        ExecutionPolicySpec,
        FundingCostSpec,
        InstrumentSpec,
        LiquidationPolicySpec,
        MarginSpec,
        MarkPolicySpec,
        StrategyConfig,
        TradingCalendarSpec,
    )
    from ohlryn.calendar import get_calendar

    calendar = get_calendar("always_open")
    return BacktestSpec(
        strategies=(StrategyConfig({"id": "example"}),),
        account=AccountSpec(
            settlement_currency="USDT",
            initial_cash=1_000,
            margin=MarginSpec(policy=margin_policy, max_leverage=50, short_enabled=naked_short),
        ),
        instruments=(
            InstrumentSpec(
                id=_PAIR,
                currency="EXAMPLE",
                settlement_currency="USDT",
                instrument_type="spot",
                multiplier=multiplier,
            ),
        ),
        cost_model=CostModelSpec(
            commission=CostComponentSpec(enabled=True, model="proportional", rate=_COMMISSION),
            slippage=CostComponentSpec(enabled=True, model="proportional", rate=_SLIPPAGE),
            funding=FundingCostSpec(enabled=False),
        ),
        calendar=TradingCalendarSpec(
            id=calendar.id.value,
            kind=calendar.kind.value,
            version=calendar.version,
            timezone=calendar.timezone.key,
        ),
        execution_policy=ExecutionPolicySpec(event_order="candle_event_order_v1"),
        mark_policy=MarkPolicySpec(policy="position_worst"),
        liquidation_policy=LiquidationPolicySpec(maintenance_margin_rate=0.01),
    )


def _run_case(case: dict) -> Backtester:
    closes = list(case["closes"])
    start = _EPOCH
    end = _EPOCH + timedelta(hours=len(closes))
    provider = _FrameDataSource(
        _frame(closes),
        start_date=start,
        end_date=end,
        data_dir="/nonexistent",
        market_type=MarketType.CRYPTO,
        exchange="example-venue",
        pair_session_map={_PAIR: "always_open"},
    )
    engine = Backtester(
        start_date=start,
        end_date=end,
        strategy_runs=[
            StrategyRun(
                timeframe=_TIMEFRAME,
                pairs=[_PAIR],
                strategy_cls=case["strategy_cls"],
                strategy_id="example",
            )
        ],
        data_dir="/nonexistent",
        market_type="crypto",
        exchange="example-venue",
        initial_capital=1_000.0,
        commission_rate=_COMMISSION,
        slippage_rate=_SLIPPAGE,
        margin_mode=case.get("margin_mode", "cross"),
        account_margin=MarginSpec(
            policy=str(case.get("margin_mode", "cross")),
            max_leverage=50,
            short_enabled=bool(case.get("naked_short")),
        ),
        maintenance_margin_rate=0.01,
        apply_funding_fee=False,
        pair_session_map={_PAIR: "always_open"},
        data_provider=provider,
        instruments=_spec(multiplier=int(case.get("multiplier", 1))).instruments,
        settlement_currency="USDT",
    )
    engine.run()
    return engine


def _publish_case(case: dict, tmp_path: Path):
    return publish_engine_run(
        _run_case(case),
        spec=_spec(
            naked_short=bool(case.get("naked_short")),
            margin_policy=str(case.get("margin_mode", "cross")),
            multiplier=int(case.get("multiplier", 1)),
        ),
        output_root=tmp_path / "runs",
        run_id=_RUN_ID,
        created_at=_CREATED_AT,
    )


def artifact_digest(artifact) -> str:
    """Hash every serialized artifact file, name and payload alike."""

    return _digest_files(artifact.serialized_files())


def _digest_files(files) -> str:
    digest = hashlib.sha256()
    for name, payload in files.items():
        digest.update(name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(payload)
        digest.update(b"\0")
    return digest.hexdigest()


@pytest.mark.parametrize("case_name", sorted(_CASES))
def test_the_published_artifact_bytes_stay_golden(
    case_name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Keep the fixture's provenance stable across Git tags and checkout versions.
    monkeypatch.setattr(RunManifest, "engine_version", "0.0.1a0")
    published = _publish_case(_CASES[case_name], tmp_path)

    assert artifact_digest(published.artifact) == _EXPECTED_DIGESTS[case_name]


@pytest.mark.parametrize("case_name", sorted(_CASES))
def test_each_case_publishes_something_worth_hashing(case_name: str, tmp_path: Path) -> None:
    """A digest over an empty run would be stable and would prove nothing."""

    published = _publish_case(_CASES[case_name], tmp_path)

    assert published.artifact.trades.records
    assert published.artifact.equity.records


def test_the_published_files_match_the_in_memory_artifact(tmp_path: Path) -> None:
    """The golden covers what actually lands on disk, not just the in-memory value."""

    published = _publish_case(_CASES["signal_entry_and_exit"], tmp_path)
    root = published.artifact_path

    on_disk = {
        "manifest.json": (root / "manifest.json").read_bytes(),
        **{
            f"data/{name}": (root / "data" / name).read_bytes()
            for name in (
                "trades.parquet",
                "equity.parquet",
                "orders.parquet",
                "costs.parquet",
                "liquidations.parquet",
            )
        },
    }

    assert on_disk == dict(published.artifact.serialized_files())


def test_two_runs_of_one_case_publish_the_same_bytes(tmp_path: Path) -> None:
    """Whatever the digests pin has to be a property of the run, not of the clock."""

    first = _publish_case(_CASES["signal_entry_and_exit"], tmp_path / "first")
    second = _publish_case(_CASES["signal_entry_and_exit"], tmp_path / "second")

    assert artifact_digest(first.artifact) == artifact_digest(second.artifact)


def test_a_changed_run_changes_its_digest(tmp_path: Path) -> None:
    """A digest that did not depend on the numbers would pin nothing."""

    moved = dict(_CASES["signal_entry_and_exit"])
    moved["closes"] = [close + 1.0 for close in _CLOSES]

    assert artifact_digest(
        _publish_case(_CASES["signal_entry_and_exit"], tmp_path / "base").artifact
    ) != artifact_digest(_publish_case(moved, tmp_path / "moved").artifact)
