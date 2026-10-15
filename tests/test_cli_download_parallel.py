"""Download orchestration contracts, using bounded local fixtures."""

import threading
from datetime import UTC, datetime
from pathlib import Path

import pytest
from test_cli_download import _result

from ohlryn.acquisition import AcquisitionError
from ohlryn.cli import main
from ohlryn.instrument_classification import UniverseMetadataRecord


@pytest.fixture(autouse=True)
def universe(monkeypatch):
    """A perpetual download plans a universe job; keep it off the network here."""

    recorded = []

    def download(**kwargs):
        recorded.append(kwargs)
        return UniverseMetadataRecord(None, 0)

    monkeypatch.setattr("ohlryn.acquisition.download_binance_universe_metadata", download)
    return recorded


def _arguments(*pairs, jobs=2):
    return [
        "download",
        "--pair",
        *pairs,
        "--timeframe",
        "1h",
        "--jobs",
        str(jobs),
        "--start",
        "2025-03-01",
        "--end",
        "2025-03-04",
        "--no-instrument-metadata",
    ]


def test_default_jobs_overlap_and_start_output_precedes_results(monkeypatch, capsys):
    rendezvous = threading.Barrier(2)
    seen = []

    def download(pair, timeframe, **kwargs):
        # Both calls must exist before either can complete.
        try:
            rendezvous.wait(timeout=1)
        except threading.BrokenBarrierError as exc:
            raise AcquisitionError("jobs did not overlap") from exc
        seen.append(pair)
        return _result()

    monkeypatch.setattr("ohlryn.acquisition.download_binance_candles", download)
    assert (
        main(
            [
                "download",
                "--pair",
                "BTC/USDT",
                "ETH/USDT",
                "--timeframe",
                "1h",
                "--start",
                "2025-03-01",
                "--end",
                "2025-03-04",
                "--no-instrument-metadata",
            ]
        )
        == 0
    )
    assert set(seen) == {"BTC/USDT", "ETH/USDT"}
    output = capsys.readouterr().out
    assert output.index("started:") < output.index("3 candles")
    assert "2 jobs" in output


def test_job_limit_is_separate_from_archive_concurrency(monkeypatch):
    barrier = threading.Barrier(2)
    lock = threading.Lock()
    active = peak = 0
    policies = []

    def download(pair, timeframe, **options):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
            policies.append(options["policy"].concurrency)
        barrier.wait(timeout=2)
        with lock:
            active -= 1
        return _result()

    monkeypatch.setattr("ohlryn.acquisition.download_binance_candles", download)
    args = _arguments("BTC/USDT", "ETH/USDT", "SOL/USDT", "XRP/USDT")
    assert main(args + ["--concurrency", "3"]) == 0
    assert peak == 2
    assert policies == [3] * 4


def test_exact_duplicates_are_one_job(monkeypatch, capsys):
    calls = []

    def download(*args, **kwargs):
        calls.append(args)
        return _result(written=False)

    monkeypatch.setattr("ohlryn.acquisition.download_binance_candles", download)
    assert main(_arguments("BTC/USDT", "BTC/USDT")) == 0
    assert calls == [("BTC/USDT", "1h")]
    assert "skip=1" in capsys.readouterr().out


def test_different_windows_serialize_one_destination_but_other_files_overlap(monkeypatch, tmp_path):
    from ohlryn.acquisition.download_config import DownloadBatch

    batches = [
        DownloadBatch(
            "binance",
            "binance",
            ("BTC/USDT",),
            ("1h",),
            "2025-03-01",
            "2025-03-03",
            tmp_path,
            False,
        ),
        DownloadBatch(
            "binance",
            "binance",
            ("BTC/USDT",),
            ("1h",),
            "2025-03-02",
            "2025-03-04",
            tmp_path,
            False,
        ),
        DownloadBatch(
            "binance",
            "binance",
            ("ETH/USDT",),
            ("1h",),
            "2025-03-01",
            "2025-03-03",
            tmp_path,
            False,
        ),
    ]
    monkeypatch.setattr("ohlryn.application.download.config_batches", lambda *a, **kw: batches)
    # The config names exchange strategies only, so the stock and macro plan is empty.
    from ohlryn.application.config_data import ConfigDataPlan

    monkeypatch.setattr(
        "ohlryn.application.config_data.plan_config_data",
        lambda *a, **kw: ConfigDataPlan(tmp_path, market_strategies=1),
    )
    barrier = threading.Barrier(2)
    held = set()
    seen = []
    lock = threading.Lock()

    def download(pair, timeframe, **options):
        with lock:
            assert pair not in held
            held.add(pair)
            seen.append((pair, options["start"]))
        if options["start"] == datetime(2025, 3, 1, tzinfo=UTC):
            barrier.wait(timeout=2)
        with lock:
            held.remove(pair)
        return _result()

    monkeypatch.setattr("ohlryn.acquisition.download_binance_candles", download)
    assert (
        main(["download", "--config", "unused.json", "--jobs", "2", "--no-instrument-metadata"])
        == 0
    )
    assert len(seen) == 3


def test_failure_does_not_lose_other_jobs_and_summary_is_once(monkeypatch, capsys):
    def download(pair, timeframe, **kwargs):
        if pair.startswith("BAD"):
            raise AcquisitionError("fixture refusal")
        print("worker warning", file=__import__("sys").stderr)
        return _result()

    monkeypatch.setattr("ohlryn.acquisition.download_binance_candles", download)
    assert main(_arguments("BAD/USDT", "BTC/USDT")) == 1
    output = capsys.readouterr()
    assert "fixture refusal" in output.err
    assert "worker warning" in output.err
    assert "3 candles" in output.out
    assert output.out.count("download summary:") == 1
    assert "failed=1" in output.out


@pytest.mark.parametrize("workers", [0, -1])
def test_invalid_job_limit_refuses_before_any_acquisition(monkeypatch, workers):
    def fail(*args, **kwargs):
        raise AssertionError("must validate the plan first")

    monkeypatch.setattr("ohlryn.acquisition.download_binance_candles", fail)
    assert main(_arguments("BTC/USDT", jobs=workers)) == 2


def test_metadata_and_funding_are_once_per_pair_across_duplicate_timeframes(
    monkeypatch, capsys, universe
):
    from types import SimpleNamespace

    from test_cli_download import _instrument

    fund, metadata = [], []

    def funding(pair, **kwargs):
        fund.append(pair)
        return SimpleNamespace(
            row_count=2,
            path=Path("funding.feather"),
            written=True,
            complete=True,
            unavailable_segments=(),
            remaining_gaps=(),
        )

    def instruments(pairs, **kwargs):
        metadata.append(list(pairs))
        return tuple(_instrument(pair) for pair in pairs)

    monkeypatch.setattr("ohlryn.acquisition.download_binance_candles", lambda *a, **kw: _result())
    monkeypatch.setattr("ohlryn.acquisition.download_binance_funding_rate", funding)
    monkeypatch.setattr("ohlryn.acquisition.download_binance_instruments", instruments)
    assert (
        main(
            [
                "download",
                "--pair",
                "BTC/USDT:USDT",
                "BTC/USDT:USDT",
                "--timeframe",
                "1h",
                "1d",
                "1h",
                "--funding",
                "--start",
                "2025-03-01",
                "--end",
                "2025-03-04",
            ]
        )
        == 0
    )
    assert fund == ["BTC/USDT:USDT"]
    assert metadata == [["BTC/USDT:USDT"]]
    assert len(universe) == 1
    # Two candles, one funding, one instrument metadata, one universe.
    assert "5 jobs" in capsys.readouterr().out


def test_actual_binance_jobs_and_metadata_share_single_flight_exchange_info(monkeypatch, tmp_path):
    import httpx
    from _binance_fixtures import FakeBinance

    from ohlryn.acquisition.binance import download_binance_universe_metadata

    monkeypatch.setattr(
        "ohlryn.acquisition.download_binance_universe_metadata", download_binance_universe_metadata
    )

    fake = FakeBinance(
        archives={},
        checksums={},
        onboard_date=datetime(2025, 3, 1, tzinfo=UTC),
        klines_first=datetime(2025, 3, 1, tzinfo=UTC),
        klines_last=datetime(2025, 3, 3, tzinfo=UTC),
    )

    def respond(request):
        response = fake.handle(request)
        if request.url.path.endswith("exchangeInfo"):
            payload = response.json()
            btc = payload["symbols"][0]
            btc.update(
                baseAsset="BTC",
                quoteAsset="USDT",
                marginAsset="USDT",
                contractType="PERPETUAL",
                status="TRADING",
                filters=[
                    {"filterType": "PRICE_FILTER", "tickSize": "0.01"},
                    {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
                    {"filterType": "MIN_NOTIONAL", "notional": "5"},
                ],
            )
            eth = dict(btc, symbol="ETHUSDT", baseAsset="ETH")
            payload["symbols"].append(eth)
            return httpx.Response(200, json=payload)
        return response

    monkeypatch.setattr(
        "ohlryn.acquisition.binance.open_client",
        lambda policy: httpx.Client(transport=httpx.MockTransport(respond)),
    )
    main(
        [
            "download",
            "--pair",
            "BTC/USDT:USDT",
            "ETH/USDT:USDT",
            "--timeframe",
            "1d",
            "--start",
            "2025-03-01",
            "--end",
            "2025-03-03",
            "--data",
            str(tmp_path),
        ]
    )
    assert sum(r.url.path.endswith("exchangeInfo") for r in fake.requests) == 1
    assert len(list(tmp_path.rglob("*-instrument.jsonl"))) == 2
    assert len(list((tmp_path / "binance/futures/universe-metadata").glob("*.json"))) == 1


def test_actual_bybit_jobs_share_the_process_request_budget(monkeypatch, tmp_path):
    import time

    import httpx
    from _venue_fixtures import captured

    from ohlryn.acquisition.transfer import RequestBudget

    seen = []
    rows = captured("bybit-kline-1d")

    def respond(request):
        seen.append(time.monotonic())
        if request.url.path.endswith("instruments-info"):
            return httpx.Response(
                200,
                json={
                    "retCode": 0,
                    "result": {
                        "list": [
                            {"symbol": request.url.params["symbol"], "launchTime": "1740787200000"},
                        ]
                    },
                },
            )
        return httpx.Response(200, json=rows)

    monkeypatch.setattr("ohlryn.acquisition.bybit.BYBIT_BUDGET", RequestBudget(1, 0.04))
    monkeypatch.setattr(
        "ohlryn.acquisition.bybit.open_client",
        lambda policy: httpx.Client(transport=httpx.MockTransport(respond)),
    )
    assert (
        main(
            [
                "download",
                "--source",
                "bybit",
                "--pair",
                "BTC/USDT:USDT",
                "ETH/USDT:USDT",
                "--timeframe",
                "1d",
                "--start",
                "2025-03-01",
                "--end",
                "2025-03-03",
                "--data",
                str(tmp_path),
                "--no-instrument-metadata",
            ]
        )
        == 0
    )
    assert len(seen) >= 4
    assert all(last - first >= 0.025 for first, last in zip(seen, seen[1:], strict=False))


def test_worker_logging_preserves_file_sink_and_restores_console_handlers(
    monkeypatch, tmp_path, capsys
):
    import logging
    import sys

    root = logging.getLogger()
    previous, level = root.handlers, root.level
    file = logging.FileHandler(tmp_path / "download.log")
    handlers = [file, logging.StreamHandler(sys.stderr)]
    root.handlers = handlers
    root.setLevel(logging.WARNING)

    def download(*args, **kwargs):
        logging.getLogger("ohlryn.acquisition.file_fixture").warning("fixture file warning")
        return _result()

    monkeypatch.setattr("ohlryn.acquisition.download_binance_candles", download)
    try:
        assert main(_arguments("BTC/USDT")) == 0
        assert root.handlers is handlers
        file.flush()
        assert "fixture file warning" in (tmp_path / "download.log").read_text()
        error = capsys.readouterr().err
        assert error.count("fixture file warning") == 1, error
    finally:
        file.close()
        root.handlers = previous
        root.setLevel(level)


def test_namespace_console_handler_is_queued_once(monkeypatch, capsys):
    import logging
    import sys

    namespace = logging.getLogger("ohlryn")
    handler = logging.StreamHandler(sys.stderr)
    monkeypatch.setattr(namespace, "handlers", [handler])
    monkeypatch.setattr(namespace, "propagate", True)

    def download(*args, **kwargs):
        logging.getLogger("ohlryn.acquisition.fixture").warning("namespace warning")
        return _result()

    monkeypatch.setattr("ohlryn.acquisition.download_binance_candles", download)
    assert main(_arguments("BTC/USDT")) == 0
    output = capsys.readouterr()
    assert output.err.count("namespace warning") == 1, output.err
    assert namespace.handlers == [handler]


def test_non_tty_wait_log_distinguishes_budget_then_network(monkeypatch, capsys):
    from ohlryn.acquisition.control import observe

    def download(*args, **kwargs):
        observe("rate")
        observe("network")
        return _result()

    monkeypatch.setattr("ohlryn.acquisition.download_binance_candles", download)
    assert main(_arguments("BTC/USDT")) == 0
    output = capsys.readouterr().out
    assert ": rate" in output
    assert ": network" in output
