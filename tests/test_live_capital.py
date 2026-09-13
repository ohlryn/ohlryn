from datetime import UTC, datetime, timedelta

from ohlryn.application.live.operator_observation import (
    OperatorObservationReader,
    OperatorObservationRecorder,
)

NOW = datetime(2026, 9, 13, tzinfo=UTC)


def capital_snapshot(at, equity, *, coverage=True, flows=()):
    return {
        "captured_at": at,
        "strategies": [],
        "capital": {
            "availability": "available",
            "captured_at": at,
            "account": {
                "currency": "USDT",
                "baseline_at": NOW,
                "baseline_equity": 100,
                "total_equity": equity,
                "wallet_balance": equity,
                "free": equity,
                "used": 0,
                "unrealized_pnl": 0,
            },
            "cashflows": {
                "availability": "available" if coverage else "unknown",
                "reason": None,
                "value": {"observed_from": NOW, "observed_to": at, "flows": list(flows)}
                if coverage
                else None,
            },
            "strategies": [],
        },
    }


async def test_account_capital_history_survives_restart_and_removes_deposits(tmp_path):
    recorder = OperatorObservationRecorder(tmp_path)
    await recorder.publish(capital_snapshot(NOW, 100))
    await recorder.publish(capital_snapshot(NOW + timedelta(hours=1), 120))
    deposit = {
        "event_id": "deposit1",
        "kind": "deposit",
        "amount": 50,
        "asset": "USDT",
        "event_time": NOW + timedelta(hours=2),
    }
    restarted = OperatorObservationRecorder(tmp_path)
    await restarted.publish(capital_snapshot(NOW + timedelta(hours=3), 158, flows=(deposit,)))
    value = (await OperatorObservationReader(tmp_path).read_capital()).value
    account = value["account"]
    assert account["basis"]["amount"] == 100
    assert account["basis"]["history_scope"] == "since_baseline"
    assert len(account["equity_history"]) == 3
    assert account["metrics"]["profit_on_baseline_pct"] == 8
    assert account["metrics"]["max_drawdown_pct"] == 10
    assert account["equity_history"][-1]["adjusted_equity"] == 108
    assert value["strategies"] == []


async def test_missing_cashflow_coverage_does_not_fabricate_return_or_drawdown(tmp_path):
    recorder = OperatorObservationRecorder(tmp_path)
    await recorder.publish(capital_snapshot(NOW, 100, coverage=False))
    await recorder.publish(capital_snapshot(NOW + timedelta(hours=1), 120, coverage=False))
    value = (await OperatorObservationReader(tmp_path).read_capital()).value["account"]
    assert value["current_equity"] == 120
    assert value["metrics"]["profit_on_baseline_pct"] is None
    assert value["metrics"]["max_drawdown_pct"] is None
    assert value["cashflows"]["availability"] == "unknown"


async def test_explicit_capital_evidence_is_identity_bound_and_projects_full_history(tmp_path):
    from ohlryn.application.live.capital import capital_evidence_digest

    writer = OperatorObservationRecorder(tmp_path)
    evidence = {
        "runtime_identity": "fixture-runtime",
        "exchange": "fixture",
        "amount": 100,
        "currency": "USDT",
        "effective_at": NOW.isoformat(),
        "history_scope": "full_history",
        "source_reference": "fixture-ledger",
        "equity_history": [
            {"timestamp": NOW.isoformat(), "equity": 100},
            {"timestamp": (NOW + timedelta(hours=1)).isoformat(), "equity": 90},
        ],
        "cashflows": {
            "observed_from": NOW.isoformat(),
            "observed_to": (NOW + timedelta(hours=1)).isoformat(),
            "flows": [],
        },
    }
    evidence["evidence_sha256"] = capital_evidence_digest(evidence)
    await writer.import_capital_evidence(
        evidence,
        runtime_identity="fixture-runtime",
        exchange="fixture",
        currency="USDT",
        strategy_ids={"alpha"},
        earliest_trade_at=NOW,
        now=NOW + timedelta(hours=2),
    )
    result = (await OperatorObservationReader(tmp_path).read_capital()).value["account"]
    assert result["basis"]["certification"] == "operator_attested"
    assert result["basis"]["history_scope"] == "full_history"
    assert result["metrics"]["profit_on_baseline_pct"] == -10
    assert result["metrics"]["max_drawdown_pct"] == 10
    await writer.import_capital_evidence(
        evidence,
        runtime_identity="fixture-runtime",
        exchange="fixture",
        currency="USDT",
        strategy_ids={"alpha"},
        earliest_trade_at=NOW,
        now=NOW + timedelta(hours=2),
    )
    assert (
        len(
            (await OperatorObservationReader(tmp_path).read_capital()).value["account"][
                "equity_history"
            ]
        )
        == 2
    )


async def test_capital_import_rejects_wrong_identity_late_full_history_and_conflicting_observation(
    tmp_path,
):
    import pytest

    from ohlryn.application.live.capital import capital_evidence_digest

    recorder = OperatorObservationRecorder(tmp_path)
    await recorder.publish(capital_snapshot(NOW, 100))
    evidence = {
        "runtime_identity": "fixture-runtime",
        "exchange": "fixture",
        "amount": 100,
        "currency": "USDT",
        "effective_at": NOW.isoformat(),
        "history_scope": "full_history",
        "source_reference": "fixture-ledger",
    }
    arguments = {
        "runtime_identity": "fixture-runtime",
        "exchange": "fixture",
        "currency": "USDT",
        "strategy_ids": {"alpha"},
        "earliest_trade_at": NOW,
        "now": NOW + timedelta(hours=2),
    }
    for changed in (
        {"runtime_identity": "other"},
        {"exchange": "other"},
        {"strategy_id": "other"},
        {"strategy_id": "account"},
        {"strategy_id": ""},
        {"strategy_id": False},
        {"strategy_id": None},
        {"effective_at": (NOW + timedelta(hours=1)).isoformat()},
        {"equity_history": [{"timestamp": NOW.isoformat(), "equity": 99}]},
    ):
        invalid = {**evidence, **changed}
        invalid["evidence_sha256"] = capital_evidence_digest(invalid)
        with pytest.raises(ValueError):
            await recorder.import_capital_evidence(invalid, **arguments)
    evidence["evidence_sha256"] = "bad"
    with pytest.raises(ValueError):
        await recorder.import_capital_evidence(evidence, **arguments)
    assert (await OperatorObservationReader(tmp_path).read_capital()).value["account"]["basis"][
        "source"
    ] == "monitor"


async def test_capital_import_runs_only_in_runner_and_replays_one_receipt(tmp_path):
    from types import SimpleNamespace

    from test_live_operator_control import setup_control

    from ohlryn.application.live.capital import capital_evidence_digest
    from ohlryn.application.live.control import parse_command

    store, _, _, _, _, context, inbox, control = await setup_control(tmp_path)
    app = control.route.__self__
    app._control_store = inbox
    app._operator_recorder = OperatorObservationRecorder(tmp_path / "runtime")
    app._composition.config.venue = SimpleNamespace(exchange="fixture")
    context.market.balance_currency = "USDT"
    control.handlers = {"import_capital_baseline": app._import_capital}
    evidence = {
        "runtime_identity": inbox.runtime_identity,
        "exchange": "fixture",
        "amount": 100,
        "currency": "USDT",
        "effective_at": (context.now - timedelta(days=2)).isoformat(),
        "history_scope": "full_history",
        "source_reference": "fixture-ledger",
    }
    evidence["evidence_sha256"] = capital_evidence_digest(evidence)
    request = parse_command(
        {"request_id": "capital-import", "action": "import_capital_baseline", "evidence": evidence}
    )
    inbox.accept(request)
    assert (await OperatorObservationReader(tmp_path / "runtime").read_capital()).value is None
    await control.consume(context)
    receipt = inbox.get("capital-import")
    assert receipt["status"] == "completed"
    assert receipt["result"]["outcomes"] == []
    assert (await OperatorObservationReader(tmp_path / "runtime").read_capital()).value["account"][
        "basis"
    ]["amount"] == 100
    assert inbox.accept(request)[1] is False
    store.close()


async def test_capital_cashflow_ids_cannot_be_rewritten_by_later_evidence(tmp_path):
    import pytest

    from ohlryn.application.live.capital import capital_evidence_digest

    recorder = OperatorObservationRecorder(tmp_path)
    evidence = {
        "runtime_identity": "fixture",
        "exchange": "fixture",
        "currency": "USDT",
        "amount": 100,
        "effective_at": NOW.isoformat(),
        "history_scope": "full_history",
        "source_reference": "one",
        "cashflows": {
            "observed_from": NOW.isoformat(),
            "observed_to": NOW.isoformat(),
            "flows": [
                {
                    "event_id": "deposit",
                    "event_time": NOW.isoformat(),
                    "kind": "deposit",
                    "amount": 50,
                    "asset": "USDT",
                }
            ],
        },
    }
    kwargs = {
        "runtime_identity": "fixture",
        "exchange": "fixture",
        "currency": "USDT",
        "strategy_ids": {"alpha"},
        "earliest_trade_at": NOW,
        "now": NOW,
    }
    evidence["evidence_sha256"] = capital_evidence_digest(evidence)
    await recorder.import_capital_evidence(evidence, **kwargs)
    evidence["cashflows"]["flows"][0]["amount"] = 500
    evidence["source_reference"] = "two"
    evidence["evidence_sha256"] = capital_evidence_digest(evidence)
    with pytest.raises(ValueError, match="conflicts"):
        await recorder.import_capital_evidence(evidence, **kwargs)
