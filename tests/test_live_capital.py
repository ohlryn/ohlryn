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
    assert (await read_capital(tmp_path))["account"]["basis"]["source"] == "runtime"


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


async def test_adoption_takes_the_baseline_the_projection_is_already_measuring_from(tmp_path):
    """입양이 투영과 다른 레코드를 고르면, 기준점이 durable 해지는 순간 곡선이 움직인다.

    모든 capital 기록은 자기가 잰 기준점을 함께 담는다. 기준점이 시리즈 중간에
    한 번이라도 바뀐 원장 -- runtime 디렉터리가 교체됐는데 시리즈는 살아남은 경우
    -- 에는 그 안에 답이 둘 있다. 투영은 최신을 읽으므로 입양도 최신이어야 한다.
    """

    from ohlryn.application.live.trade_store import SqliteTradeStore

    async def observe(at, baseline_at, baseline_equity, equity):
        snapshot = capital_snapshot(at, equity)
        snapshot["capital"]["account"]["baseline_at"] = baseline_at
        snapshot["capital"]["account"]["baseline_equity"] = baseline_equity
        await record(tmp_path, snapshot)

    await observe(NOW, NOW, 100, 100)
    await observe(NOW + timedelta(days=1), NOW + timedelta(days=1), 400, 420)

    projected = (await read_capital(tmp_path))["account"]["basis"]

    store = SqliteTradeStore(tmp_path / "trades.db")
    try:
        adopted = await store.account_baseline()
        # Adopting wrote the row. Reading again must not move what it says.
        after = (await read_capital(tmp_path))["account"]["basis"]
    finally:
        store.close()

    assert projected["amount"] == 400
    assert adopted is not None
    assert adopted["amount"] == projected["amount"]
    assert adopted["effective_at"] == projected["effective_at"]
    assert after["amount"] == projected["amount"]


async def test_a_damaged_latest_baseline_stops_adoption_instead_of_reaching_past_it(tmp_path):
    """손상이 트리거가 되어 곡선이 움직이면, 이 이전이 막으려던 바로 그 일이다.

    잔고를 못 읽은 tick 의 기록에는 기준점이 아예 없다 -- 그건 지나친다. 기준점을
    담고 있는데 그 값이 깨진 기록은 다른 경우다. 거기서 더 이전 기준점으로 내려가면
    게시된 곡선이 조용히 움직이고, 그 이유가 손상이라는 것을 아무도 모른다.
    """

    from ohlryn.application.live.trade_store import adopted_account_basis

    def reading(baseline_equity):
        return {"account": {"currency": "USDT", "baseline_at": NOW.isoformat(), **baseline_equity}}

    newest_first = [
        reading({"baseline_equity": "not a number"}),
        reading({"baseline_equity": 100}),
    ]
    assert adopted_account_basis(newest_first) is None

    non_finite = [reading({"baseline_equity": float("inf")}), reading({"baseline_equity": 100})]
    assert adopted_account_basis(non_finite) is None

    # A tick the venue refused carries no account. That is absence, not damage,
    # and the reading behind it still decides.
    with_gaps = [{"account": None}, {}, reading({"baseline_equity": 100})]
    adopted = adopted_account_basis(with_gaps)
    assert adopted is not None
    assert adopted["amount"] == 100
    assert adopted["source_reference"] == "trades.db:capital_history.account.baseline"


async def add_manual_window(directory, window, **arguments):
    store = SqliteTradeStore(directory / "trades.db")
    try:
        return await store.add_manual_cash_flow_window(window, **arguments)
    finally:
        store.close()


async def update_manual_window(directory, window_id, window, **arguments):
    store = SqliteTradeStore(directory / "trades.db")
    try:
        await store.update_manual_cash_flow_window(window_id, window, **arguments)
    finally:
        store.close()


async def delete_manual_window(directory, window_id):
    store = SqliteTradeStore(directory / "trades.db")
    try:
        await store.delete_manual_cash_flow_window(window_id)
    finally:
        store.close()


async def test_manual_cash_flow_window_closes_a_coverage_gap_the_venue_never_reached(tmp_path):
    await record(tmp_path, capital_snapshot(NOW, 100, coverage=False))
    await record(tmp_path, capital_snapshot(NOW + timedelta(hours=1), 120, coverage=False))
    assert (await read_capital(tmp_path))["account"]["cashflows"]["availability"] == "unknown"
    await add_manual_window(
        tmp_path,
        {
            "observed_from": NOW.isoformat(),
            "observed_to": (NOW + timedelta(hours=1)).isoformat(),
            "flows": [],
        },
        currency="USDT",
        now=NOW + timedelta(hours=2),
    )
    account = (await read_capital(tmp_path))["account"]
    assert account["cashflows"]["availability"] == "available"
    assert account["metrics"]["profit_on_baseline_pct"] == 20
    assert account["metrics"]["max_drawdown_pct"] == 0


async def test_manual_cash_flow_window_can_be_revised_and_removed(tmp_path):
    await record(tmp_path, capital_snapshot(NOW, 100, coverage=False))
    await record(tmp_path, capital_snapshot(NOW + timedelta(hours=1), 150, coverage=False))
    window_id = await add_manual_window(
        tmp_path,
        {
            "observed_from": NOW.isoformat(),
            "observed_to": (NOW + timedelta(hours=1)).isoformat(),
            "flows": [],
        },
        currency="USDT",
        now=NOW + timedelta(hours=2),
    )
    before = (await read_capital(tmp_path))["account"]
    assert before["metrics"]["profit_on_baseline_pct"] == 50

    # A deposit added after the fact explains where the extra equity came from,
    # so it is no longer counted as profit -- an operator revising a window
    # takes effect immediately, without a new tick.
    await update_manual_window(
        tmp_path,
        window_id,
        {
            "observed_from": NOW.isoformat(),
            "observed_to": (NOW + timedelta(hours=1)).isoformat(),
            "flows": [
                {
                    "kind": "deposit",
                    "amount": 50,
                    "asset": "USDT",
                    "event_time": (NOW + timedelta(minutes=30)).isoformat(),
                }
            ],
        },
        currency="USDT",
        now=NOW + timedelta(hours=2),
    )
    edited = (await read_capital(tmp_path))["account"]
    assert edited["metrics"]["profit_on_baseline_pct"] == 0

    await delete_manual_window(tmp_path, window_id)
    deleted = (await read_capital(tmp_path))["account"]
    assert deleted["cashflows"]["availability"] == "unknown"
    assert deleted["metrics"]["profit_on_baseline_pct"] is None


async def test_manual_cash_flow_window_rejects_a_backwards_interval(tmp_path):
    import pytest

    with pytest.raises(ValueError):
        await add_manual_window(
            tmp_path,
            {
                "observed_from": (NOW + timedelta(hours=1)).isoformat(),
                "observed_to": NOW.isoformat(),
                "flows": [],
            },
            currency="USDT",
            now=NOW + timedelta(hours=2),
        )


async def test_manual_cash_flow_window_rejects_a_flow_in_the_wrong_currency(tmp_path):
    import pytest

    with pytest.raises(ValueError):
        await add_manual_window(
            tmp_path,
            {
                "observed_from": NOW.isoformat(),
                "observed_to": (NOW + timedelta(hours=1)).isoformat(),
                "flows": [
                    {
                        "kind": "deposit",
                        "amount": 10,
                        "asset": "BTC",
                        "event_time": NOW.isoformat(),
                    }
                ],
            },
            currency="USDT",
            now=NOW + timedelta(hours=2),
        )


async def test_a_second_window_cannot_overlap_the_first(tmp_path):
    import pytest

    await add_manual_window(
        tmp_path,
        {
            "observed_from": NOW.isoformat(),
            "observed_to": (NOW + timedelta(hours=2)).isoformat(),
            "flows": [],
        },
        currency="USDT",
        now=NOW + timedelta(hours=3),
    )
    with pytest.raises(ValueError, match="overlaps"):
        await add_manual_window(
            tmp_path,
            {
                "observed_from": (NOW + timedelta(hours=1)).isoformat(),
                "observed_to": (NOW + timedelta(hours=4)).isoformat(),
                "flows": [],
            },
            currency="USDT",
            now=NOW + timedelta(hours=5),
        )


async def test_editing_a_window_does_not_reject_it_for_overlapping_itself(tmp_path):
    window_id = await add_manual_window(
        tmp_path,
        {
            "observed_from": NOW.isoformat(),
            "observed_to": (NOW + timedelta(hours=2)).isoformat(),
            "flows": [],
        },
        currency="USDT",
        now=NOW + timedelta(hours=3),
    )
    # Widening a window's own interval necessarily overlaps its previous
    # self; the exclusion by id is what tells that apart from a real conflict.
    await update_manual_window(
        tmp_path,
        window_id,
        {
            "observed_from": NOW.isoformat(),
            "observed_to": (NOW + timedelta(hours=3)).isoformat(),
            "flows": [],
            "note": "extended",
        },
        currency="USDT",
        now=NOW + timedelta(hours=4),
    )
    store = SqliteTradeStore(tmp_path / "trades.db")
    try:
        windows = await store.list_manual_cash_flow_windows()
    finally:
        store.close()
    assert len(windows) == 1
    assert windows[0]["note"] == "extended"
    assert windows[0]["observed_to"] == (NOW + timedelta(hours=3)).isoformat()


async def test_editing_a_missing_manual_cash_flow_window_is_refused(tmp_path):
    import pytest

    with pytest.raises(KeyError):
        await update_manual_window(
            tmp_path,
            404,
            {
                "observed_from": NOW.isoformat(),
                "observed_to": (NOW + timedelta(hours=1)).isoformat(),
                "flows": [],
            },
            currency="USDT",
            now=NOW + timedelta(hours=2),
        )
    with pytest.raises(KeyError):
        await delete_manual_window(tmp_path, 404)


def test_projection_cost_does_not_grow_with_the_square_of_the_series():
    """A long series must not re-merge its coverage windows once per point.

    Every reading of the account carries the window it was observed over, so a
    run recording once a minute has as many windows as points. Asking "is this
    point covered?" per point re-sorted and re-walked all of them: 3,300 points
    took seven seconds, and the cost quadruples each time the series doubles.
    Twenty thousand points is minutes that way and milliseconds this way, so the
    bound below separates the two without being sensitive to a slow machine.
    """

    import time

    from ohlryn.application.live.capital import project_capital

    count = 20_000
    start = NOW
    records = [
        {
            "captured_at": (at := start + timedelta(minutes=index)).isoformat(),
            "account": {"total_equity": 100 + index},
            "cashflows": {
                "availability": "available",
                "value": {
                    "observed_from": start.isoformat(),
                    "observed_to": at.isoformat(),
                    "flows": [],
                },
            },
        }
        for index in range(count)
    ]
    bases = {"account": {"effective_at": start.isoformat(), "amount": 100, "currency": "USDT"}}

    began = time.perf_counter()
    value = project_capital(records, bases)
    elapsed = time.perf_counter() - began

    account = value["account"]
    assert len(account["equity_history"]) == count
    assert account["equity_history"][-1]["adjusted_equity"] == 100 + count - 1
    assert account["cashflows"]["availability"] == "available"
    assert elapsed < 5, f"projecting {count} points took {elapsed:.1f}s"


async def test_the_capital_page_is_sent_the_latest_equity_point_with_whole_path_metrics(tmp_path):
    # A live account records a point per tick -- 17k points and 3.6MB on a
    # real bot -- and the Capital page reads its current drawdown off the last.
    from ohlryn.application.live.capital import read_capital_page

    await record(tmp_path, capital_snapshot(NOW, 100))
    await record(tmp_path, capital_snapshot(NOW + timedelta(hours=1), 120))
    await record(tmp_path, capital_snapshot(NOW + timedelta(hours=2), 108))
    full = (await read_capital(tmp_path))["account"]
    page = (await read_capital_page(tmp_path / "trades.db"))["account_capital"]
    assert page["equity_history"] == full["equity_history"][-1:]
    assert page["metrics"] == full["metrics"]
    assert page["metrics"]["max_drawdown_pct"] == 10
