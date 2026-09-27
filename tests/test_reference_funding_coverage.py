from datetime import UTC, datetime, timedelta

import pandas as pd

from ohlryn.acquisition.coverage import ensure_funding_coverage
from ohlryn.acquisition.result import SeriesAcquisitionResult, UnavailableSegment
from ohlryn.acquisition.series import resolve_series_destination, write_series

PAIR = "XRP/USDT:USDT"
START = datetime(2020, 1, 1, tzinfo=UTC)
END = datetime(2026, 9, 21, 12, tzinfo=UTC)


def frame(dates):
    return pd.DataFrame({"date": pd.to_datetime(dates, utc=True), "funding_rate": 0.001})


def test_unattested_legacy_prefix_is_queried_then_same_window_is_offline(tmp_path):
    path = resolve_series_destination(PAIR, "8h", "funding_rate", data_dir=tmp_path, venue="bybit")
    write_series(frame([END - timedelta(hours=4)]), path, kind="funding_rate", timeframe="8h")
    calls = []

    def download(pair, **kwargs):
        calls.append((kwargs["start"], kwargs["end"]))
        assert kwargs["data_dir"] != tmp_path
        target = resolve_series_destination(
            pair, "8h", "funding_rate", data_dir=kwargs["data_dir"], venue="bybit"
        )
        assert not target.exists(), "legacy rows cannot stand in for source observation"
        data = frame([START, END - timedelta(hours=4)])
        write_series(data, target, kind="funding_rate", timeframe="8h")
        return SeriesAcquisitionResult(target, data, True)

    result = ensure_funding_coverage(
        PAIR, data_dir=tmp_path, venue="bybit", start=START, end=END, as_of=END, download=download
    )
    assert result.complete
    assert calls == [(START, END)]
    assert len(result.frame) == 2
    second = ensure_funding_coverage(
        PAIR, data_dir=tmp_path, venue="bybit", start=START, end=END, as_of=END, download=download
    )
    assert second.complete
    assert calls == [(START, END)]


def test_evidence_written_with_the_old_version_field_is_still_trusted(tmp_path):
    import json

    calls = []

    def download(pair, **kwargs):
        calls.append((kwargs["start"], kwargs["end"]))
        target = resolve_series_destination(
            pair, "8h", "funding_rate", data_dir=kwargs["data_dir"], venue="bybit"
        )
        data = frame([START, END - timedelta(hours=4)])
        write_series(data, target, kind="funding_rate", timeframe="8h")
        return SeriesAcquisitionResult(target, data, True)

    args = {"data_dir": tmp_path, "venue": "bybit", "start": START, "end": END, "as_of": END}
    assert ensure_funding_coverage(PAIR, **args, download=download).complete
    path = resolve_series_destination(PAIR, "8h", "funding_rate", data_dir=tmp_path, venue="bybit")
    evidence_path = path.with_suffix(path.suffix + ".observation.json")
    evidence = json.loads(evidence_path.read_text())
    assert "schema_version" not in evidence

    evidence_path.write_text(json.dumps({"schema_version": 1, **evidence}))
    assert ensure_funding_coverage(PAIR, **args, download=download).complete
    assert calls == [(START, END)]


def test_attested_prefix_fetches_only_suffix_and_failure_does_not_extend_it(tmp_path):
    calls = []
    fail = False

    def download(pair, **kwargs):
        calls.append((kwargs["start"], kwargs["end"]))
        target = resolve_series_destination(
            pair, "8h", "funding_rate", data_dir=kwargs["data_dir"], venue="bybit"
        )
        data = frame([kwargs["start"]])
        if fail:
            return SeriesAcquisitionResult(
                target, data, False, (UnavailableSegment("funding", "HTTP 403"),)
            )
        write_series(data, target, kind="funding_rate", timeframe="8h")
        return SeriesAcquisitionResult(target, data, True)

    args = {"data_dir": tmp_path, "venue": "bybit", "start": START, "download": download}
    assert ensure_funding_coverage(PAIR, **args, end=END, as_of=END).complete
    later = END + timedelta(hours=1)
    fail = True
    assert not ensure_funding_coverage(PAIR, **args, end=later, as_of=later).complete
    fail = False
    assert ensure_funding_coverage(PAIR, **args, end=later, as_of=later).complete
    assert calls == [(START, END), (END, later), (END, later)]


def test_changed_store_invalidates_observation_and_requeries_whole_window(tmp_path):
    calls = []

    def download(pair, **kwargs):
        calls.append(kwargs["start"])
        target = resolve_series_destination(
            pair, "8h", "funding_rate", data_dir=kwargs["data_dir"], venue="bybit"
        )
        data = frame([START])
        write_series(data, target, kind="funding_rate", timeframe="8h")
        return SeriesAcquisitionResult(target, data, True)

    args = {
        "data_dir": tmp_path,
        "venue": "bybit",
        "start": START,
        "end": END,
        "as_of": END,
        "download": download,
    }
    result = ensure_funding_coverage(PAIR, **args)
    write_series(frame([END]), result.path, kind="funding_rate", timeframe="8h")
    assert ensure_funding_coverage(PAIR, **args).complete
    assert calls == [START, START]


def test_real_bybit_downloader_cannot_resume_from_unverified_legacy_row(tmp_path):
    from functools import partial

    import httpx

    from ohlryn.acquisition import download_bybit_funding_rate

    path = resolve_series_destination(PAIR, "8h", "funding_rate", data_dir=tmp_path, venue="bybit")
    write_series(frame([END - timedelta(hours=4)]), path, kind="funding_rate", timeframe="8h")
    queries = []

    def respond(request):
        if request.url.path.endswith("instruments-info"):
            return httpx.Response(
                200,
                json={
                    "retCode": 0,
                    "result": {
                        "list": [
                            {"symbol": "XRPUSDT", "launchTime": str(int(START.timestamp() * 1000))}
                        ]
                    },
                },
            )
        queries.append(request.url.params)
        return httpx.Response(
            200,
            json={
                "retCode": 0,
                "result": {
                    "list": [
                        {
                            "symbol": "XRPUSDT",
                            "fundingRate": "0.001",
                            "fundingRateTimestamp": str(int(START.timestamp() * 1000)),
                        }
                    ]
                },
            },
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = ensure_funding_coverage(
            PAIR,
            data_dir=tmp_path,
            venue="bybit",
            start=START,
            end=END,
            as_of=END,
            download=partial(download_bybit_funding_rate, client=client),
        )
    assert result.complete
    assert int(queries[0]["startTime"]) == int(START.timestamp() * 1000)
    assert result.frame.date.min() == pd.Timestamp(START)
