from datetime import UTC, datetime, timedelta

from ohlryn.application.live.capital import read_account_capital
from ohlryn.application.live.trade_store import SqliteTradeStore

NOW = datetime(2026, 9, 13, tzinfo=UTC)


async def record(directory, snapshot):
    """Write one reading of the account the way the runner does."""
    store = SqliteTradeStore(directory / "trades.db")
    try:
        await store.record_capital(snapshot["capital"])
    finally:
        store.close()


async def import_evidence(directory, evidence, **arguments):
    """Establish a basis the way the runner does."""
    store = SqliteTradeStore(directory / "trades.db")
    try:
        return await store.import_capital_evidence(evidence, **arguments)
    finally:
        store.close()


async def read_capital(directory):
    return await read_account_capital(directory / "trades.db")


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
    await record(tmp_path, capital_snapshot(NOW, 100))
    await record(tmp_path, capital_snapshot(NOW + timedelta(hours=1), 120))
    deposit = {
        "event_id": "deposit1",
        "kind": "deposit",
        "amount": 50,
        "asset": "USDT",
        "event_time": NOW + timedelta(hours=2),
    }
    # 재시작해도 시계열은 같은 파일에 남는다.
    await record(tmp_path, capital_snapshot(NOW + timedelta(hours=3), 158, flows=(deposit,)))
    value = await read_capital(tmp_path)
    account = value["account"]
    assert account["basis"]["amount"] == 100
    assert account["basis"]["history_scope"] == "since_baseline"
    assert len(account["equity_history"]) == 3
    assert account["metrics"]["profit_on_baseline_pct"] == 8
    assert account["metrics"]["max_drawdown_pct"] == 10
    assert account["equity_history"][-1]["adjusted_equity"] == 108
    assert value["strategies"] == []


async def test_missing_cashflow_coverage_does_not_fabricate_return_or_drawdown(tmp_path):
    await record(tmp_path, capital_snapshot(NOW, 100, coverage=False))
    await record(tmp_path, capital_snapshot(NOW + timedelta(hours=1), 120, coverage=False))
    value = (await read_capital(tmp_path))["account"]
    assert value["current_equity"] == 120
    assert value["metrics"]["profit_on_baseline_pct"] is None
    assert value["metrics"]["max_drawdown_pct"] is None
    assert value["cashflows"]["availability"] == "unknown"


async def test_explicit_capital_evidence_is_identity_bound_and_projects_full_history(tmp_path):
    from ohlryn.application.live.capital import capital_evidence_digest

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
    await import_evidence(
        tmp_path,
        evidence,
        runtime_identity="fixture-runtime",
        exchange="fixture",
        currency="USDT",
        strategy_ids={"alpha"},
        earliest_trade_at=NOW,
        now=NOW + timedelta(hours=2),
    )
    result = (await read_capital(tmp_path))["account"]
    assert result["basis"]["certification"] == "operator_attested"
    assert result["basis"]["history_scope"] == "full_history"
    assert result["metrics"]["profit_on_baseline_pct"] == -10
    assert result["metrics"]["max_drawdown_pct"] == 10
    await import_evidence(
        tmp_path,
        evidence,
        runtime_identity="fixture-runtime",
        exchange="fixture",
        currency="USDT",
        strategy_ids={"alpha"},
        earliest_trade_at=NOW,
        now=NOW + timedelta(hours=2),
    )
    assert len((await read_capital(tmp_path))["account"]["equity_history"]) == 2


async def test_capital_import_rejects_wrong_identity_late_full_history_and_conflicting_observation(
    tmp_path,
):
    import pytest

    from ohlryn.application.live.capital import capital_evidence_digest

    await record(tmp_path, capital_snapshot(NOW, 100))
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
            await import_evidence(tmp_path, invalid, **arguments)
    evidence["evidence_sha256"] = "bad"
    with pytest.raises(ValueError):
        await import_evidence(tmp_path, evidence, **arguments)
    assert (await read_capital(tmp_path))["account"]["basis"]["source"] == "monitor"


async def test_capital_import_runs_only_in_runner_and_replays_one_receipt(tmp_path):
    from types import SimpleNamespace

    from test_live_operator_control import setup_control

    from ohlryn.application.live.capital import capital_evidence_digest
    from ohlryn.application.live.control import parse_command

    store, _, _, _, _, context, inbox, control = await setup_control(tmp_path)
    app = control.route.__self__
    app._control_store = inbox
    # capital은 이제 거래 원장과 같은 파일에 쌓인다. run()이 열어 두는 그 store를
    # 여기서는 직접 준다.
    app._trade_store = store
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
    # 러너가 쓰는 store가 곧 capital이 쌓이는 파일이다.
    assert (await read_capital(tmp_path)) is None
    await control.consume(context)
    receipt = inbox.get("capital-import")
    assert receipt["status"] == "completed"
    assert receipt["result"]["outcomes"] == []
    assert (await read_capital(tmp_path))["account"]["basis"]["amount"] == 100
    assert inbox.accept(request)[1] is False
    store.close()


async def test_capital_cashflow_ids_cannot_be_rewritten_by_later_evidence(tmp_path):
    import pytest

    from ohlryn.application.live.capital import capital_evidence_digest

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
    await import_evidence(tmp_path, evidence, **kwargs)
    evidence["cashflows"]["flows"][0]["amount"] = 500
    evidence["source_reference"] = "two"
    evidence["evidence_sha256"] = capital_evidence_digest(evidence)
    with pytest.raises(ValueError, match="conflicts"):
        await import_evidence(tmp_path, evidence, **kwargs)


async def test_an_unchanged_account_is_not_stored_again_every_tick(tmp_path):
    """같은 답을 시각만 바꿔 다시 적지 않는다.

    자본 관측은 tick마다 오지만 그 답은 대개 직전과 같다. `captured_at`이 키라서
    같은 답이 tick마다 새 행이 됐고, 5초 tick이면 하루 17,280행이 되며 그중 대부분이
    바로 앞 행의 사본이다. 시계열이 말해야 하는 것은 계좌의 모양이고, 같은 값이
    반복되는 것은 모양을 더하지 않는다.
    """
    store = SqliteTradeStore(tmp_path / "trades.db")
    account = {"currency": "USDT", "equity": 1000.0}

    async def stored() -> int:
        records, _ = await store.read_capital_records()
        return len(records)

    try:
        for second in range(4):
            at = NOW + timedelta(seconds=5 * second)
            await store.record_capital({"captured_at": at.isoformat(), "account": account})
        assert await stored() == 1

        await store.record_capital(
            {
                "captured_at": (NOW + timedelta(seconds=20)).isoformat(),
                "account": {**account, "equity": 1001.0},
            }
        )
        assert await stored() == 2
    finally:
        store.close()


async def test_the_reader_takes_a_path_however_the_caller_spells_it(tmp_path):
    """호출부마다 Path/str가 섞인다. 한쪽에서만 깨지는 reader는 그 자체가 함정이다."""
    await record(tmp_path, capital_snapshot(NOW, 100))

    database = tmp_path / "trades.db"
    assert await read_account_capital(database) == await read_account_capital(str(database))


async def test_a_run_without_a_ledger_says_nothing_rather_than_zero(tmp_path):
    """원장을 연 적 없는 run은 '기록되지 않음'이지 '0'이 아니다."""
    assert await read_account_capital(tmp_path / "trades.db") is None
