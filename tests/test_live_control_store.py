"""Durable operator requests are bound to one runtime and never retried blindly."""

import pytest

from ohlryn.application.live.control import CommandConflict, ControlStore, parse_command


def test_receipt_survives_reopen_and_payload_conflict(tmp_path):
    store = ControlStore(tmp_path / "control", tmp_path / "runtime")
    request = parse_command({"request_id": "request-1", "action": "stop"})
    receipt, created = store.accept(request)
    assert created and receipt["status"] == "queued"
    reopened = ControlStore(tmp_path / "control", tmp_path / "runtime")
    assert reopened.accept(request) == (receipt, False)
    with pytest.raises(CommandConflict):
        reopened.accept(parse_command({"request_id": "request-1", "action": "start"}))
    with pytest.raises(ValueError, match="another runtime"):
        ControlStore(tmp_path / "control", tmp_path / "other")


def test_claim_is_once_and_restart_preserves_ambiguity(tmp_path):
    store = ControlStore(tmp_path / "control", tmp_path / "runtime")
    store.accept(parse_command({"request_id": "request-1", "action": "stop"}))
    claimed = store.claim()
    assert claimed["request_id"] == "request-1"
    assert store.claim() is None
    reopened = ControlStore(tmp_path / "control", tmp_path / "runtime")
    assert reopened.get("request-1")["status"] == "executing"
    assert reopened.claim() is None
    reopened.recover_interrupted()
    assert reopened.get("request-1")["status"] == "uncertain"
    assert reopened.claim() is None


def test_pause_and_child_receipts_are_durable(tmp_path):
    store = ControlStore(tmp_path / "control", tmp_path / "runtime")
    store.accept(parse_command({"request_id": "request-1", "action": "stop"}))
    store.claim()
    store.set_paused(True)
    store.finish("request-1", "completed", result={"paused": True, "outcomes": []})
    reopened = ControlStore(tmp_path / "control", tmp_path / "runtime")
    assert reopened.status()["paused"] is True
    assert reopened.get("request-1")["result"]["paused"] is True
    assert reopened.get("missing") is None


@pytest.mark.parametrize("relative", ["runtime", "runtime/control", "."])
def test_runtime_and_control_directories_must_be_disjoint(tmp_path, relative):
    with pytest.raises(ValueError, match="outside"):
        ControlStore(tmp_path / relative, tmp_path / "runtime")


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
    ],
)
def test_command_validation_is_closed_and_finite(body):
    with pytest.raises(ValueError):
        parse_command(body)


def test_concurrent_duplicate_accept_and_claim_have_one_winner(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    store = ControlStore(tmp_path / "control", tmp_path / "runtime")
    request = parse_command({"request_id": "concurrent", "action": "stop"})
    with ThreadPoolExecutor(max_workers=4) as workers:
        receipts = list(workers.map(lambda _: store.accept(request), range(8)))
        claims = list(workers.map(lambda _: store.claim(), range(8)))
    assert sum(created for _, created in receipts) == 1
    assert sum(claim is not None for claim in claims) == 1


def test_read_only_status_never_creates_control_state_and_checks_binding(tmp_path):
    from ohlryn.application.live.control import read_control_status

    control, runtime = tmp_path / "control", tmp_path / "runtime"
    assert read_control_status(control, runtime) is None
    assert not control.exists()
    store = ControlStore(control, runtime)
    store.set_paused(True)
    assert read_control_status(control, runtime)["paused"] is True
    with pytest.raises(ValueError, match="another runtime"):
        read_control_status(control, tmp_path / "other")
