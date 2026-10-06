"""Operator requests are durable, claimed once, and never retried blindly.

인박스는 이제 run이 여는 원장 안에 있다. 별도 디렉터리를 다른 runtime에 잘못
겨눌 수 없으므로 그 binding 검사도 함께 갔다 — 막던 실수가 구조적으로 불가능하다.
"""

import pytest

from ohlryn.application.live.control import CommandConflict, ControlStore, parse_command


def test_receipt_survives_reopen_and_payload_conflict(tmp_path):
    store = ControlStore(tmp_path / "runtime")
    request = parse_command({"request_id": "request-1", "action": "stop"})
    receipt, created = store.accept(request)
    assert created and receipt["status"] == "queued"
    reopened = ControlStore(tmp_path / "runtime")
    assert reopened.accept(request) == (receipt, False)
    with pytest.raises(CommandConflict):
        reopened.accept(parse_command({"request_id": "request-1", "action": "start"}))


def test_claim_is_once_and_restart_preserves_ambiguity(tmp_path):
    store = ControlStore(tmp_path / "runtime")
    store.accept(parse_command({"request_id": "request-1", "action": "stop"}))
    claimed = store.claim()
    assert claimed["request_id"] == "request-1"
    assert store.claim() is None
    reopened = ControlStore(tmp_path / "runtime")
    assert reopened.get("request-1")["status"] == "executing"
    assert reopened.claim() is None
    reopened.recover_interrupted()
    assert reopened.get("request-1")["status"] == "uncertain"
    assert reopened.claim() is None


def test_pause_and_child_receipts_are_durable(tmp_path):
    store = ControlStore(tmp_path / "runtime")
    store.accept(parse_command({"request_id": "request-1", "action": "stop"}))
    store.claim()
    store.set_paused(True)
    store.finish("request-1", "completed", result={"paused": True, "outcomes": []})
    reopened = ControlStore(tmp_path / "runtime")
    assert reopened.status()["paused"] is True
    assert reopened.get("request-1")["result"]["paused"] is True
    assert reopened.get("missing") is None


@pytest.mark.parametrize(
    "body",
    [
        {"request_id": "x", "action": "unknown"},
        {"request_id": "x", "action": "stop", "amount": 1},
        {"request_id": "x", "action": "manual_add", "instrument_id": "BTCUSDT", "stake_amount": -1},
        {
            "request_id": "x",
            "action": "manual_reduce",
            "instrument_id": "BTCUSDT",
            "amount": float("nan"),
        },
        {"request_id": "x", "action": "cancel_order"},
        {"request_id": "x", "action": "stop", "runtime_path": "/other"},
        {"request_id": "x", "action": "manual_cash_flow_add", "observed_from": "2026-01-01"},
        {
            "request_id": "x",
            "action": "manual_cash_flow_add",
            "observed_from": "2026-01-01T00:00:00+00:00",
            "observed_to": "2026-01-02T00:00:00+00:00",
            "flows": "not-a-list",
        },
        {
            "request_id": "x",
            "action": "manual_cash_flow_edit",
            "observed_from": "2026-01-01T00:00:00+00:00",
            "observed_to": "2026-01-02T00:00:00+00:00",
            "flows": [],
            "window_id": -1,
        },
        {"request_id": "x", "action": "manual_cash_flow_delete"},
        {"request_id": "x", "action": "manual_cash_flow_delete", "window_id": True},
    ],
)
def test_command_validation_is_closed_and_finite(body):
    with pytest.raises(ValueError):
        parse_command(body)


def test_manual_cash_flow_commands_parse_when_well_formed():
    add = parse_command(
        {
            "request_id": "x",
            "action": "manual_cash_flow_add",
            "observed_from": "2026-01-01T00:00:00+00:00",
            "observed_to": "2026-01-02T00:00:00+00:00",
            "flows": [
                {
                    "kind": "deposit",
                    "amount": 10,
                    "asset": "USDT",
                    "event_time": "2026-01-01T12:00:00+00:00",
                }
            ],
        }
    )
    assert add["flows"][0]["kind"] == "deposit"
    delete = parse_command({"request_id": "y", "action": "manual_cash_flow_delete", "window_id": 1})
    assert delete["window_id"] == 1


def test_concurrent_duplicate_accept_and_claim_have_one_winner(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    store = ControlStore(tmp_path / "runtime")
    request = parse_command({"request_id": "concurrent", "action": "stop"})
    with ThreadPoolExecutor(max_workers=4) as workers:
        receipts = list(workers.map(lambda _: store.accept(request), range(8)))
        claims = list(workers.map(lambda _: store.claim(), range(8)))
    assert sum(created for _, created in receipts) == 1
    assert sum(claim is not None for claim in claims) == 1


def test_read_only_status_never_creates_the_ledger(tmp_path):
    """상태 조회가 원장을 만들면 '한 번도 돈 적 없다'가 '멈춰 있지 않다'로 바뀐다."""
    from ohlryn.application.live.control import read_control_status

    runtime = tmp_path / "runtime"
    runtime.mkdir()
    assert read_control_status(runtime) is None
    assert not (runtime / "trades.db").exists()

    store = ControlStore(runtime)
    store.set_paused(True)
    assert read_control_status(runtime)["paused"] is True


def test_queued_pauses_and_resumes_are_all_carried_out_in_the_order_accepted(tmp_path):
    store = ControlStore(tmp_path / "runtime")
    for request_id, action in (("a", "stop"), ("b", "start"), ("c", "stop")):
        store.accept(parse_command({"request_id": request_id, "action": action}))

    store.drain_lifecycle()

    assert [store.get(request_id)["status"] for request_id in "abc"] == ["completed"] * 3
    assert store.status()["paused"] is True


def test_a_pause_that_fails_part_way_is_left_queued_rather_than_stranded(tmp_path, monkeypatch):
    """Claiming it and carrying it out are one write: either both happen or neither.

    Claimed in one transaction and carried out in another, a failure between
    the two -- the run writing the same file for longer than the timeout --
    left the pause `executing` and not applied, which nothing but a restart
    ever looks at again, and a retry under the same ID could not reach.
    """

    import sqlite3

    store = ControlStore(tmp_path / "runtime")
    store.accept(parse_command({"request_id": "s", "action": "stop"}))

    def busy():
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(store, "_apply_paused", lambda connection, paused: busy())
    with pytest.raises(sqlite3.OperationalError):
        store.drain_lifecycle()
    monkeypatch.undo()

    assert store.get("s")["status"] == "queued"
    assert store.status()["paused"] is False
    # Whoever looks next carries it out: the run's tick, or the next request.
    assert store.claim(lifecycle_only=True)["request_id"] == "s"
