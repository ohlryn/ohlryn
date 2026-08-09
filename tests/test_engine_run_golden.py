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
}

# A digest moves for two different reasons, and telling them apart is the whole
# point of recording one. Either the run decided something else -- which is a
# divergence and needs deciding -- or the artifact attests the same run
# differently. The second happens whenever the contract source changes, because
# a strategy is attested by the source of every class it inherits from. Only the
# per-file comparison separates them, so a re-baseline states which kind it is:
# either the datasets are unchanged and the manifest alone moved, or a
# behavioural divergence was reviewed and decided.
# The digests this artifact produced before the order stream was indexed. Not a
# second golden: nothing re-baselines these, and the additive check below is the
# only reader. It exists so the one refresh that introduced the stream could not
# absorb an unrelated drift, and it can be deleted once that refresh is history.
_PRE_ORDER_STREAM_DIGESTS: dict[str, str] = {
    "levered_liquidation": "f589ffb3b1a07e568b483106b6c46a32bee8183bd6021753d94ee9b6ea1714dd",
    "scale_in": "4d3fb37b8702491b2a1e8254570a57e66a4306bad055982dd872162f5c1f4345",
    "short_round_trip": "3622d1ae516aa99184105d89b9056d8d5f06616031061c9003302764c56f0aba",
    "signal_entry_and_exit": "45eb25dd6a9a1663c38c5886ee53fa95a6aa895346d08d94322c6bfe86ffa735",
}

_EXPECTED_DIGESTS: dict[str, str] = {
    "levered_liquidation": "8492da1bcc05064429a0860608f567a320ed46e564cfb38341cc6c6422a023ec",
    "scale_in": "58a838013e5cab539b8597863a3ef379e40b12201f34de2f7cad7979c001ff82",
    "short_round_trip": "a2342fcd5fffdbe256a2f49ddb7f3a419a4501b53beb010fafa9e3929afcdf64",
    "signal_entry_and_exit": "9163333be350439d8f04afa26aacb1bce7a97a763b5cc3e011040cc9274dd3e5",
}


def _spec(*, naked_short: bool = False, margin_policy: str = "cross"):
    from ohlryn.backtest import (
        AccountSpec,
        BacktestSpec,
        CostComponentSpec,
        CostModelSpec,
        ExecutionPolicySpec,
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
        schema_version=1,
        strategies=(StrategyConfig({"id": "example"}),),
        account=AccountSpec(
            settlement_currency="USDT",
            initial_cash=1_000,
            margin=MarginSpec(
                policy=margin_policy, leverage=50, naked_short_enabled=naked_short
            ),
        ),
        instruments=(
            InstrumentSpec(
                id=_PAIR,
                currency="EXAMPLE",
                settlement_currency="USDT",
                instrument_type="spot",
                multiplier=1,
                tick_size=0.01,
                quantity_step=0.001,
            ),
        ),
        cost_model=CostModelSpec(
            commission=CostComponentSpec(
                enabled=True, model="proportional", rate=_COMMISSION
            ),
            slippage=CostComponentSpec(
                enabled=True, model="proportional", rate=_SLIPPAGE
            ),
            funding=CostComponentSpec(enabled=False, model="none", rate=0),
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
        maintenance_margin_rate=0.01,
        apply_funding_fee=False,
        pair_session_map={_PAIR: "always_open"},
        data_provider=provider,
    )
    engine.run()
    return engine


def _publish_case(case: dict, tmp_path: Path):
    return publish_engine_run(
        _run_case(case),
        spec=_spec(
            naked_short=bool(case.get("naked_short")),
            margin_policy=str(case.get("margin_mode", "cross")),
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
def test_the_published_artifact_bytes_stay_golden(case_name: str, tmp_path: Path) -> None:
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
            f"data/{name}.jsonl": (root / "data" / f"{name}.jsonl").read_bytes()
            for name in ("trades", "equity", "orders", "costs", "liquidations")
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


@pytest.mark.parametrize("case_name", sorted(_CASES))
def test_the_order_stream_only_adds_to_the_artifact(case_name: str, tmp_path: Path) -> None:
    """Strip what this stream introduced and the previous digest has to return.

    A golden digest moving is expected when a new dataset is indexed -- the
    artifact's identity is supposed to follow its contents. What the digest
    cannot tell us is whether anything *else* moved with it. Rebuilding the
    published bytes without the order stream and without the trade field it
    brought, then recomputing the content fingerprint over that, answers it: any
    drift in the numbers already published would survive the stripping and show
    up here.
    """

    published = _publish_case(_CASES[case_name], tmp_path)

    stripped = _digest_before_the_order_stream(published.artifact)

    assert stripped == _PRE_ORDER_STREAM_DIGESTS[case_name]


def _digest_before_the_order_stream(artifact) -> str:
    """Reconstruct the artifact's published bytes as they were before orders."""

    import json as _json

    from ohlryn.backtest.artifacts import (
        _compute_artifact_content_fingerprint,
        _strict_json_bytes,
        _strict_jsonl_bytes,
    )

    files = dict(artifact.serialized_files())
    files.pop("data/orders.jsonl", None)
    trades = [
        {key: value for key, value in record.items() if key != "entry_execution_price"}
        for record in artifact.trades.records
    ]
    files["data/trades.jsonl"] = _strict_jsonl_bytes(trades)

    manifest = _json.loads(files["manifest.json"])
    manifest["datasets"].pop("orders", None)
    manifest["datasets"]["trades"]["sha256"] = hashlib.sha256(
        files["data/trades.jsonl"]
    ).hexdigest()
    manifest.pop("artifact_content_fingerprint")
    manifest["artifact_content_fingerprint"] = _compute_artifact_content_fingerprint(manifest)
    files["manifest.json"] = _strict_json_bytes(manifest)

    # Hashed by the same function the golden uses, so the two cannot drift into
    # comparing digests taken different ways. Removing the order stream leaves
    # exactly the file sequence the artifact had before it existed.
    return _digest_files(files)
