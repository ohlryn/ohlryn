"""Cancellation stops retries, archive workers and publication without losing cleanup."""

import os
import subprocess
import sys
import textwrap
import time
from datetime import UTC, datetime
from pathlib import Path
from threading import Event

import httpx
import pytest
from _binance_fixtures import FakeBinance

from ohlryn.acquisition.binance import download_binance_candles
from ohlryn.acquisition.control import AcquisitionCancelled, AcquisitionControl, acquisition_scope
from ohlryn.acquisition.hyperliquid import download_hyperliquid_candles
from ohlryn.acquisition.transfer import RequestBudget, TransferPolicy, fetch


def test_cancel_between_response_and_publish_leaves_no_file_and_closes_client(
    monkeypatch, tmp_path
):
    cancelled = Event()

    def respond(request):
        cancelled.set()
        return httpx.Response(200, json=[])

    client = httpx.Client(transport=httpx.MockTransport(respond))
    monkeypatch.setattr("ohlryn.acquisition.hyperliquid.open_client", lambda policy: client)
    with acquisition_scope(AcquisitionControl(cancelled, lambda *args: None)):
        with pytest.raises(AcquisitionCancelled):
            download_hyperliquid_candles(
                "BTC/USDC:USDC",
                "1d",
                start=datetime(2025, 3, 1, tzinfo=UTC),
                end=datetime(2025, 3, 3, tzinfo=UTC),
                data_dir=tmp_path,
            )
    assert client.is_closed
    assert not list(tmp_path.rglob("*.feather"))
    assert not list(tmp_path.rglob("*.partial"))


def test_cancel_interrupts_request_budget_wait_without_waiting_for_window():
    budget = RequestBudget(1, 60)
    budget.acquire()
    cancelled = Event()

    def observe(phase, detail):
        if phase == "rate":
            cancelled.set()

    started = time.monotonic()
    with acquisition_scope(AcquisitionControl(cancelled, observe)):
        with pytest.raises(AcquisitionCancelled):
            budget.acquire()
    assert time.monotonic() - started < 1


def test_cancel_stops_a_trickling_response_between_chunks_and_closes_stream():
    cancelled = Event()
    seen = []

    class Body(httpx.SyncByteStream):
        closed = False

        def __iter__(self):
            for number in range(10):
                seen.append(number)
                if number == 1:
                    cancelled.set()
                yield b"chunk"

        def close(self):
            self.closed = True

    body = Body()
    with (
        httpx.Client(
            transport=httpx.MockTransport(lambda request: httpx.Response(200, stream=body))
        ) as client,
        acquisition_scope(AcquisitionControl(cancelled, lambda *args: None)),
    ):
        with pytest.raises(AcquisitionCancelled):
            fetch(client, "https://fixture.invalid", policy=TransferPolicy())
    assert seen == [0, 1]
    assert body.closed


def test_controlled_stream_preserves_decoded_response_bytes():
    import gzip

    expected = b"archive and checksum payload"
    with (
        httpx.Client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    200, content=gzip.compress(expected), headers={"Content-Encoding": "gzip"}
                )
            )
        ) as client,
        acquisition_scope(AcquisitionControl(Event(), lambda *args: None)),
    ):
        assert fetch(client, "https://fixture.invalid", policy=TransferPolicy()) == expected


def test_archive_threads_inherit_cancellation_and_do_not_publish(tmp_path):
    fake = FakeBinance(archives={}, checksums={}, onboard_date=datetime(2019, 1, 1, tzinfo=UTC))
    cancelled = Event()

    def observe(phase, detail):
        if phase == "network" and "data.binance.vision" in detail:
            cancelled.set()

    with fake.client() as client, acquisition_scope(AcquisitionControl(cancelled, observe)):
        with pytest.raises(AcquisitionCancelled):
            download_binance_candles(
                "BTC/USDT:USDT",
                "1d",
                start=datetime(2025, 2, 1, tzinfo=UTC),
                end=datetime(2025, 3, 3, tzinfo=UTC),
                data_dir=tmp_path,
                client=client,
            )
    assert cancelled.is_set()
    assert not list(tmp_path.rglob("*.feather"))


def test_sigint_stops_queued_jobs_and_retry_wait_and_closes_client(tmp_path):
    repository = Path(__file__).parents[1]
    probe = tmp_path / "cancel.py"
    probe.write_text(
        textwrap.dedent("""
        import signal
        import sys
        from concurrent.futures import _base
        from threading import Event

        import httpx

        # A shell that starts a job in the background starts it with SIGINT
        # ignored, and the probe would inherit that; a terminal's Ctrl-C reaches
        # a program that has the default handler, so that is what it gets here.
        signal.signal(signal.SIGINT, signal.default_int_handler)
        import ohlryn.acquisition as acquisition
        from ohlryn.acquisition import transfer
        from ohlryn.acquisition.transfer import TransferPolicy, fetch
        from ohlryn.cli import main

        retry_started, retry_released = Event(), Event()
        real_pause = transfer.pause
        acquire_futures = _base._AcquireFutures.__enter__

        def pause(seconds, sleep):
            retry_started.set()
            retry_released.wait()
            real_pause(seconds, sleep)

        def acquire_and_interrupt(self):
            first_wait = not retry_released.is_set()
            if first_wait:
                retry_started.wait()
            acquire_futures(self)
            if first_wait:
                try:
                    # wait() still owns the future condition here, before its
                    # with statement can arrange to release the lock.
                    signal.raise_signal(signal.SIGINT)
                    print("fixture signal returned", flush=True)
                finally:
                    retry_released.set()

        def respond(request):
            print("fixture request", flush=True)
            return httpx.Response(429, headers={"Retry-After": "60"})

        def download(pair, timeframe, **kwargs):
            client = httpx.Client(transport=httpx.MockTransport(respond))
            try:
                with client:
                    fetch(client, "https://fixture.invalid", policy=TransferPolicy())
            finally:
                assert client.is_closed
                print("fixture client closed", flush=True)

        transfer.pause = pause
        _base._AcquireFutures.__enter__ = acquire_and_interrupt
        acquisition.download_binance_candles = download
        code = main(["download", "--jobs", "1", "--pair", "BTC/USDT", "ETH/USDT",
                     "--timeframe", "1h", "--start", "2025-03-01",
                     "--end", "2025-03-03", "--no-instrument-metadata"])
        assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
        sys.exit(code)
    """)
    )
    process = subprocess.run(
        [sys.executable, str(probe)],
        cwd=tmp_path,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=os.environ | {"PYTHONPATH": str(repository)},
        timeout=8,
    )
    observed = process.stdout
    assert process.returncode == 130, observed
    assert observed.count(b"fixture request") == 1
    assert b"fixture signal returned" in observed
    assert b"fixture client closed" in observed
    assert b"cancelled=2" in observed
    assert observed.count(b"download summary:") == 1
