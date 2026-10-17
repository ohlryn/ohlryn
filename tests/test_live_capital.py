from datetime import UTC, datetime, timedelta

import pytest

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


async def whole_projection(directory):
    """The same ledger projected from its whole series, every point kept.

    The readers walk the ledger and keep the newest point; this is the series
    read into memory and handed to `project_capital`, with what evidence and
    manual windows add -- what the readers did before they walked. Where a
    case asks how many readings made the path, or that a reader answers what
    the whole series would, this is the side that still has them all.
    """

    from ohlryn.application.live.capital import (
        _with_certified_evidence,
        _with_manual_windows,
        project_capital,
    )

    path = directory / "trades.db"
    store = SqliteTradeStore(path, read_only=True)
    try:
        records, bases = await store.read_capital_records()
        manual_windows = await store.list_manual_cash_flow_windows()
    finally:
        store.close()
    records = _with_manual_windows(
        await _with_certified_evidence(path, records, bases), manual_windows
    )
    return project_capital(records, bases)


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


def operational_ledger(
    directory,
    rows,
    *,
    hole=False,
    manual=False,
    conflicting=False,
    basis_row=False,
    refused_last=False,
):
    """A ledger shaped like a live bot's, written straight into `capital_history`.

    What a running account leaves behind, rather than three hand-picked rows:

    - a reading every two minutes, each repeating the venue's last thirty days
      of deposits and withdrawals, so every flow is stored hundreds of times;
    - a baseline that moves part-way, as a replaced runtime directory leaves it;
    - a stretch where the venue answered no cash flows, and readings where it
      answered no account at all;
    - with `hole`, a final stretch observed for an hour every two hours -- later
      readings would otherwise cover it again -- which leaves the path uncovered,
      and with `manual`, the operator window that closes it;
    - with `conflicting`, one event id that two readings disagree about;
    - with `basis_row`, a stored account basis instead of an adopted one;
    - with `refused_last`, a newest reading taken while the venue refused the
      balance, so the baseline has to come from the reading before it.

    Written with one `executemany` rather than through `record_capital`: forty
    thousand readings through the writer is forty thousand fsyncs.
    """

    import json
    import math

    from ohlryn.application.live.trade_store import SqliteTradeStore

    path = directory / "trades.db"
    SqliteTradeStore(path).close()
    step = timedelta(minutes=2)
    spacing = step * rows / 12
    flows = [
        {
            "event_id": f"flow-{index}",
            "kind": "deposit" if index % 3 else "withdrawal",
            "amount": round(10 + index * 1.37, 2),
            "asset": "USDT",
            "event_time": (NOW + spacing * (index + 0.5)).isoformat(),
        }
        for index in range(12)
    ]
    moved = rows * 3 // 5
    payloads = []
    for index in range(rows):
        at = NOW + step * index
        late = index >= moved
        record = {"captured_at": at.isoformat(), "strategies": []}
        record["availability"] = "available"
        record["account"] = (
            None
            if index % 997 == 13 or refused_last and index == rows - 1
            else {
                "currency": "USDT",
                "baseline_at": (NOW + step * moved if late else NOW).isoformat(),
                "baseline_equity": 1500.0 if late else 1000.0,
                "total_equity": 1000 + 50 * math.sin(index / 97) + index * 0.013,
                "wallet_balance": 1000.0,
                "free": 900.25,
                "used": 99.75,
                "unrealized_pnl": 0.5,
            }
        )
        quiet = rows // 3 <= index < rows // 3 + rows // 50
        short = hole and index >= rows - rows // 20
        start = at - (timedelta(hours=1) if short else timedelta(days=30))
        if quiet or short and index % 60:
            record["cashflows"] = {"availability": "unknown", "reason": "venue", "value": None}
        else:
            seen = [
                flow for flow in flows if start < datetime.fromisoformat(flow["event_time"]) <= at
            ]
            if conflicting and index == rows - 1 and seen:
                seen = [{**seen[0], "amount": seen[0]["amount"] + 1}, *seen[1:]]
            record["cashflows"] = {
                "availability": "available",
                "reason": None,
                "value": {
                    "observed_from": start.isoformat(),
                    "observed_to": at.isoformat(),
                    "flows": seen,
                },
            }
        payloads.append((record["captured_at"], json.dumps(record, allow_nan=False)))
    connection = __import__("sqlite3").connect(path)
    try:
        connection.executemany("INSERT INTO capital_history VALUES (?,?)", payloads)
        if basis_row:
            connection.execute(
                "INSERT INTO capital_basis VALUES (?,?)",
                (
                    "account",
                    json.dumps(
                        {"effective_at": NOW.isoformat(), "amount": 1000, "currency": "USDT"}
                    ),
                ),
            )
        if manual:
            begin = NOW + step * (rows - rows // 20) - timedelta(days=1)
            connection.execute(
                "INSERT INTO manual_cash_flow_windows (payload, created_at, updated_at) "
                "VALUES (?,?,?)",
                (
                    json.dumps(
                        {
                            "observed_from": begin.isoformat(),
                            "observed_to": (NOW + step * rows).isoformat(),
                            "flows": [],
                        }
                    ),
                    NOW.isoformat(),
                    NOW.isoformat(),
                ),
            )
        connection.commit()
    finally:
        connection.close()
    return path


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
    assert len((await whole_projection(tmp_path))["account"]["equity_history"]) == 3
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
    assert len((await whole_projection(tmp_path))["account"]["equity_history"]) == 2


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

    from _control_fixtures import execute_accepted, setup_control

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
    await execute_accepted(control, context)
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
    full = (await whole_projection(tmp_path))["account"]
    page = (await read_capital_page(tmp_path / "trades.db"))["account_capital"]
    assert page["equity_history"] == full["equity_history"][-1:]
    assert page["metrics"] == full["metrics"]
    assert page["metrics"]["max_drawdown_pct"] == 10


def test_merged_coverage_reaches_exactly_as_far_as_the_windows_it_merged():
    """창을 합쳐 들고 있어도, 창 목록 전체를 걸을 때와 같은 곳까지 닿는다.

    읽을 때마다 창이 하나씩 쌓이던 목록을 합집합으로 바꿨다. 끝점이 맞닿는 창,
    같은 창, 끝이 시작보다 앞인 창, 시작 앞에서 끝나는 창이 섞이도록 좁은 격자에서
    무작위로 뽑아, 아무 시작점에서나 `_reach`가 같은 답을 내는지 본다.
    """

    import random

    from ohlryn.application.live.capital import _Coverage, _reach

    rng = random.Random(20261004)
    minute = timedelta(minutes=1)
    for _ in range(2000):
        windows = []
        coverage = _Coverage()
        for _ in range(rng.randint(0, 12)):
            left = NOW + minute * rng.randint(0, 30)
            right = NOW + minute * rng.randint(0, 30)
            windows.append((left, right))
            coverage.add(left, right)
        for offset in range(-1, 32):
            start = NOW + minute * offset
            assert coverage.reach(start) == _reach(windows, start), (windows, start)
        # Kept as few as the windows allow: no two held intervals overlap or
        # touch, or a series of touching windows would grow it per reading.
        spans = coverage._spans
        assert all(left[1] < right[0] for left, right in zip(spans, spans[1:], strict=False)), spans


@pytest.mark.parametrize(
    "shape",
    [
        {},
        {"hole": True},
        {"hole": True, "manual": True},
        {"conflicting": True},
        {"basis_row": True},
        {"hole": True, "basis_row": True},
        {"refused_last": True},
    ],
    ids=[
        "operational",
        "hole",
        "hole-closed-by-hand",
        "conflicting",
        "basis-row",
        "hole-basis",
        "refused-last",
    ],
)
async def test_walking_the_ledger_answers_what_the_whole_series_answers(tmp_path, shape):
    """원장을 훑어 투영해도, 전체 시계열을 메모리에 올려 투영한 것과 같은 답이다.

    `/capital`과 `/performance`가 쓰는 두 reader가 대상이다. 화면에 나가는 것은
    마지막 점뿐이므로, 전체 쪽은 그 점만 남겨 비교한다. 지표·입출금 목록·기준은
    그대로 비교한다 -- 경로 전체에서 나오는 값이라 훑는 쪽이 하나라도 놓치면
    여기서 갈린다.
    """

    from ohlryn.application.live.capital import read_capital_page

    operational_ledger(tmp_path, 1500, **shape)
    whole = (await whole_projection(tmp_path))["account"]
    expected = {**whole, "equity_history": whole["equity_history"][-1:]}
    # The baseline moves at three fifths, and the path starts there.
    assert len(whole["equity_history"]) > 500
    # Both sides share the projection, so a fault in it would agree with
    # itself. These are checked against the points themselves instead.
    first, last = whole["equity_history"][0], whole["equity_history"][-1]
    assert whole["metrics"]["drawdown_from"] == first["timestamp"]
    assert whole["metrics"]["to"] == whole["observed_at"] == last["timestamp"]

    assert (await read_capital(tmp_path))["account"] == expected
    assert (await read_capital_page(tmp_path / "trades.db"))["account_capital"] == expected


def test_a_capital_request_peak_does_not_grow_with_the_series(tmp_path):
    """자본 요청 한 번의 메모리 최고점이 시계열 길이를 따라 늘지 않는다.

    읽기마다 최근 30일 입출금을 복제해 담은 행을 전부 dict로 올리면, 4만 3천 행에서
    요청 한 번이 244MB까지 올라갔고 할당기는 그걸 돌려주지 않았다. 훑어서 투영하면
    남는 것은 숫자 몇 개와 입출금 목록뿐이다. 행 수를 두 배로 늘려도 최고점이 거의
    같아야 하고, 그 값 자체도 행 수와 무관한 작은 상한 아래여야 한다.
    """

    import asyncio
    import gc
    import tracemalloc

    from ohlryn.application.live import capital
    from ohlryn.application.live.capital import read_capital_page

    def peak(rows):
        directory = tmp_path / str(rows)
        directory.mkdir()
        path = operational_ledger(directory, rows)
        # One request's peak is the series' share plus the interpreter's own
        # state -- free lists, objects a previous request left -- which moves
        # it by a quarter between identical requests. That only ever adds, so
        # the least of a few requests is the share the series is responsible for.
        peaks = []
        for _ in range(5):
            # Each request walks the ledger: a repeat would otherwise be
            # answered from the projection the first one left behind.
            capital._PROJECTIONS.clear()
            gc.collect()
            tracemalloc.start()
            try:
                asyncio.run(read_capital_page(path))
                peaks.append(tracemalloc.get_traced_memory()[1])
            finally:
                tracemalloc.stop()
        return min(peaks)

    small, large = peak(3000), peak(6000)
    assert small < 1_000_000, small
    assert large < small * 1.25, (small, large)


async def test_a_reading_appended_mid_walk_is_in_every_pass_or_in_none(tmp_path, monkeypatch):
    """훑는 도중에 run이 쓴 읽기는 모든 통과에 있거나 어디에도 없다.

    투영은 원장을 두 번 훑는다 -- 입출금을 먼저, 자산 점을 나중에. 그 사이에 쓴
    읽기가 두 번째에만 보이면, 그 점은 자기 관측 구간 없이 계산돼 입출금 미확인으로
    나간다. 한 읽기 트랜잭션이 세 질의를 같은 스냅샷에 묶어 그걸 막는다. 첫 통과가
    끝나는 순간 다른 연결로 행을 하나 써 넣고, 그 행이 이번 답에 없다는 것과 다음
    답에는 있다는 것을 함께 본다.
    """

    import json
    import sqlite3

    from ohlryn.application.live import capital

    path = operational_ledger(tmp_path, 300)
    connection = sqlite3.connect(path)
    try:
        newest = json.loads(
            connection.execute(
                "SELECT payload FROM capital_history ORDER BY captured_at DESC LIMIT 1"
            ).fetchone()[0]
        )
    finally:
        connection.close()
    late = (NOW + timedelta(days=365)).isoformat()
    appended = {
        **newest,
        "captured_at": late,
        "cashflows": {
            **newest["cashflows"],
            "value": {**newest["cashflows"]["value"], "observed_to": late},
        },
    }
    project = capital._project

    def appending_after_the_first_pass(bases, *, latest, cashflows, readings, history):
        def sections():
            yield from cashflows
            writer = sqlite3.connect(path)
            try:
                writer.execute(
                    "INSERT INTO capital_history VALUES (?,?)", (late, json.dumps(appended))
                )
                writer.commit()
            finally:
                writer.close()

        return project(
            bases, latest=latest, cashflows=sections(), readings=readings, history=history
        )

    monkeypatch.setattr(capital, "_project", appending_after_the_first_pass)
    during = (await capital.read_capital_page(path))["account_capital"]
    monkeypatch.undo()
    after = (await capital.read_capital_page(path))["account_capital"]

    assert during["observed_at"] == newest["captured_at"]
    assert during["cashflows"]["availability"] == "available"
    assert after["observed_at"] == late


def _counting_walks(monkeypatch):
    """원장을 실제로 훑은 횟수를 센다 — 캐시가 답한 요청은 세지 않는다."""

    from ohlryn.application.live import capital

    walks = []
    walk = capital._walk_ledger

    def counting(*args, **kwargs):
        walks.append(1)
        return walk(*args, **kwargs)

    monkeypatch.setattr(capital, "_walk_ledger", counting)
    return walks


async def test_an_unchanged_ledger_is_walked_once_and_answers_what_a_walk_would(
    tmp_path, monkeypatch
):
    """입력이 그대로면 원장을 다시 훑지 않고, 그 답은 캐시 없이 훑은 답과 같다.

    Capital과 Performance 화면이 열릴 때마다 수만 점을 다시 계산하던 비용이다.
    두 reader가 같은 투영을 나눠 쓰므로 한 번 훑은 뒤에는 어느 쪽이 물어도 훑지 않는다.
    """

    from ohlryn.application.live import capital

    operational_ledger(tmp_path, 1500, manual=True, hole=True)
    path = tmp_path / "trades.db"
    walks = _counting_walks(monkeypatch)

    first = await capital.read_account_capital(path)
    page = await capital.read_capital_page(path)
    again = await capital.read_account_capital(path)
    assert len(walks) == 1
    capital._PROJECTIONS.clear()
    uncached = await capital.read_account_capital(path)

    assert len(walks) == 2
    assert first == again == uncached
    assert page["account_capital"] == uncached["account"]
    # 받은 쪽이 고쳐도 다음 답은 그대로다 — 캐시는 사본만 내준다.
    again["account"]["metrics"]["profit_on_baseline_pct"] = 12345
    assert await capital.read_account_capital(path) == uncached


async def test_every_input_of_the_projection_makes_it_walk_again(tmp_path, monkeypatch):
    """새 읽기, 같은 시각 읽기의 교체, 수동 입출금 구간의 추가·수정·삭제, 기준 증거가
    각각 다시 훑게 한다.

    낡은 값이 Capital·Performance에 남는 것이 캐시가 틀렸을 때의 증상이다. 입력마다
    답이 바뀌는 값을 골라, 다시 훑었다는 것과 새 답이 맞다는 것을 함께 본다.
    """

    from ohlryn.application.live.capital import capital_evidence_digest

    walks = _counting_walks(monkeypatch)
    later = NOW + timedelta(hours=1)
    await record(tmp_path, capital_snapshot(NOW, 100, coverage=False))
    await record(tmp_path, capital_snapshot(later, 150, coverage=False))
    assert (await read_capital(tmp_path))["account"]["equity_history"][-1]["equity"] == 150
    assert (await read_capital(tmp_path)) is not None
    assert len(walks) == 1

    newest = NOW + timedelta(hours=2)
    await record(tmp_path, capital_snapshot(newest, 160, coverage=False))
    assert (await read_capital(tmp_path))["account"]["equity_history"][-1]["equity"] == 160
    assert len(walks) == 2

    # 같은 시각의 읽기를 고쳐 쓴다: 행 수는 그대로다.
    await record(tmp_path, capital_snapshot(newest, 170, coverage=False))
    assert (await read_capital(tmp_path))["account"]["equity_history"][-1]["equity"] == 170
    assert len(walks) == 3

    window = {
        "observed_from": NOW.isoformat(),
        "observed_to": newest.isoformat(),
        "flows": [],
    }
    window_id = await add_manual_window(tmp_path, window, currency="USDT", now=newest)
    assert (await read_capital(tmp_path))["account"]["metrics"]["profit_on_baseline_pct"] == 70
    assert len(walks) == 4

    deposit = {
        "kind": "deposit",
        "amount": 70,
        "asset": "USDT",
        "event_time": later.isoformat(),
    }
    await update_manual_window(
        tmp_path, window_id, {**window, "flows": [deposit]}, currency="USDT", now=newest
    )
    assert (await read_capital(tmp_path))["account"]["metrics"]["profit_on_baseline_pct"] == 0
    assert len(walks) == 5

    await delete_manual_window(tmp_path, window_id)
    assert (await read_capital(tmp_path))["account"]["metrics"]["profit_on_baseline_pct"] is None
    assert len(walks) == 6

    evidence = {
        "runtime_identity": "fixture-runtime",
        "exchange": "fixture",
        "amount": 100,
        "currency": "USDT",
        "effective_at": NOW.isoformat(),
        "history_scope": "full_history",
        "source_reference": "fixture-ledger",
        # 입출금 없이: 그래야 바뀌는 입력이 기준 하나뿐이다.
        "equity_history": [],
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
        now=newest,
    )
    account = (await read_capital(tmp_path))["account"]
    assert account["basis"]["certification"] == "operator_attested"
    assert len(walks) == 7
