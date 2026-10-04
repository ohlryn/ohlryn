"""Captured Binance responses, replayed without a network.

Every byte the fakes here serve was taken from the live sources on 2026-08-09
and trimmed to the first few rows. That matters more than usual for this
package: there is no golden oracle for a download, so a captured response is
the only thing that can tell a format change from a parser change.
"""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

FIXTURES = Path(__file__).parent / "fixtures"
_ARCHIVES = FIXTURES / "binance_archive"
_REST = FIXTURES / "binance_rest"


@dataclass(frozen=True, slots=True)
class CapturedArchive:
    """One captured archive file and the format it happens to be in."""

    csv_name: str
    zip_name: str
    market_segment: str
    span_start: datetime
    span_end: datetime
    first_open_time: datetime
    candle_count: int
    has_header_row: bool
    epoch_unit: str


def _month(year: int, month: int) -> datetime:
    return datetime(year, month, 1, tzinfo=UTC)


# The four combinations measured across the published history. Header presence
# and epoch unit are independent, and neither is a function of the market.
CAPTURED_ARCHIVES: tuple[CapturedArchive, ...] = (
    CapturedArchive(
        csv_name="futures_um-BTCUSDT-1d-2021-03.csv",
        zip_name="BTCUSDT-1d-2021-03.zip",
        market_segment="futures/um",
        span_start=_month(2021, 3),
        span_end=_month(2021, 4),
        first_open_time=datetime(2021, 3, 1, tzinfo=UTC),
        candle_count=3,
        has_header_row=False,
        epoch_unit="ms",
    ),
    CapturedArchive(
        csv_name="futures_um-BTCUSDT-1d-2025-03.csv",
        zip_name="BTCUSDT-1d-2025-03.zip",
        market_segment="futures/um",
        span_start=_month(2025, 3),
        span_end=_month(2025, 4),
        first_open_time=datetime(2025, 3, 1, tzinfo=UTC),
        candle_count=3,
        has_header_row=True,
        epoch_unit="ms",
    ),
    CapturedArchive(
        csv_name="spot-BTCUSDT-1d-2024-12.csv",
        zip_name="BTCUSDT-1d-2024-12.zip",
        market_segment="spot",
        span_start=_month(2024, 12),
        span_end=_month(2025, 1),
        first_open_time=datetime(2024, 12, 1, tzinfo=UTC),
        candle_count=3,
        has_header_row=False,
        epoch_unit="ms",
    ),
    CapturedArchive(
        csv_name="spot-BTCUSDT-1d-2025-03.csv",
        zip_name="BTCUSDT-1d-2025-03.zip",
        market_segment="spot",
        span_start=_month(2025, 3),
        span_end=_month(2025, 4),
        first_open_time=datetime(2025, 3, 1, tzinfo=UTC),
        candle_count=3,
        has_header_row=False,
        epoch_unit="us",
    ),
)


def captured_rows(csv_name: str) -> bytes:
    """The captured CSV body, exactly as it came out of the published zip."""

    return (_ARCHIVES / csv_name).read_bytes()


def archive_payload(archive: CapturedArchive) -> bytes:
    """Repackage a captured CSV into the single-member zip the archive serves."""

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as published:
        published.writestr(
            archive.zip_name.removesuffix(".zip") + ".csv",
            captured_rows(archive.csv_name),
        )
    return buffer.getvalue()


def archive_payload_from_open_times(name: str, *open_times: datetime) -> bytes:
    """Build a deterministic archive fixture around selected candle opens."""

    header = "open_time,open,high,low,close,volume\n"
    rows = "".join(
        f"{int(moment.timestamp() * 1000)},100.00,101.00,99.00,100.50,10.000\n"
        for moment in open_times
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as published:
        published.writestr(name.removesuffix(".zip") + ".csv", (header + rows).encode())
    return buffer.getvalue()


def checksum_body(payload: bytes, name: str, *, trailing_newline: bool = True) -> bytes:
    """The digest line the archive publishes beside a zip.

    Both spellings occur: futures files end with a newline and spot files do
    not (captured bodies for each are in ``tests/fixtures/binance_archive``).
    """

    text = f"{hashlib.sha256(payload).hexdigest()}  {name}"
    return (f"{text}\n" if trailing_newline else text).encode("utf-8")


def captured_klines(market_segment: str) -> list[list[Any]]:
    """A captured ``klines`` response body for the given market."""

    name = "spot-klines-1d.json" if market_segment == "spot" else "futures_um-klines-1d.json"
    return list(json.loads((_REST / name).read_text(encoding="utf-8")))


@dataclass
class FakeBinance:
    """Serves the archive and the klines endpoint from local bytes.

    ``page_ceiling`` reproduces the spot endpoint's silent clamp: a request for
    more rows than it is willing to return comes back short with no error.
    """

    archives: dict[str, bytes]
    checksums: dict[str, bytes]
    klines_first: datetime | None = None
    klines_last: datetime | None = None
    klines_step: timedelta = timedelta(days=1)
    klines_status: int = 200
    klines_error_body: dict[str, Any] | None = None
    page_ceiling: int | None = None
    onboard_date: datetime | None = None
    symbol: str = "BTCUSDT"
    responses: list[httpx.Response] | None = None
    requests: list[httpx.Request] | None = None

    def __post_init__(self) -> None:
        self.requests = []

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handle))

    def handle(self, request: httpx.Request) -> httpx.Response:
        assert self.requests is not None
        self.requests.append(request)
        if self.responses:
            return self.responses.pop(0)
        if request.url.host == "data.binance.vision":
            return self._serve_archive(request)
        if request.url.path == "/fapi/v1/exchangeInfo":
            return self._serve_exchange_info()
        return self._serve_klines(request)

    def _serve_exchange_info(self) -> httpx.Response:
        if self.onboard_date is None:
            return httpx.Response(200, json={"symbols": []})
        return httpx.Response(
            200,
            json={
                "symbols": [
                    {
                        "symbol": self.symbol,
                        "onboardDate": int(self.onboard_date.timestamp() * 1000),
                    }
                ]
            },
        )

    def _serve_archive(self, request: httpx.Request) -> httpx.Response:
        name = request.url.path.rsplit("/", 1)[-1]
        if name.endswith(".CHECKSUM"):
            body = self.checksums.get(name.removesuffix(".CHECKSUM"))
        else:
            body = self.archives.get(name)
        if body is None:
            return httpx.Response(404)
        return httpx.Response(200, content=body)

    def _serve_klines(self, request: httpx.Request) -> httpx.Response:
        if self.klines_status != 200:
            if self.klines_error_body is not None:
                return httpx.Response(self.klines_status, json=self.klines_error_body)
            return httpx.Response(self.klines_status)
        if self.klines_first is None or self.klines_last is None:
            return httpx.Response(200, json=[])
        params = request.url.params
        start = _from_millis(int(params["startTime"]))
        end = _from_millis(int(params["endTime"]))
        limit = int(params["limit"])
        if self.page_ceiling is not None:
            limit = min(limit, self.page_ceiling)

        rows: list[list[Any]] = []
        moment = max(start, self.klines_first)
        # Align to the series grid so a mid-candle start does not shift it.
        offset = (moment - self.klines_first) % self.klines_step
        if offset:
            moment += self.klines_step - offset
        while moment <= min(end, self.klines_last) and len(rows) < limit:
            rows.append(_kline_row(moment, self.klines_step))
            moment += self.klines_step
        return httpx.Response(200, json=rows)


def _kline_row(open_time: datetime, step: timedelta) -> list[Any]:
    """A klines row in the published shape: open time in milliseconds, prices as text."""

    return [
        int(open_time.timestamp() * 1000),
        "100.00",
        "101.00",
        "99.00",
        "100.50",
        "10.000",
        int((open_time + step).timestamp() * 1000) - 1,
        "1000.00",
        42,
        "5.000",
        "500.00",
        "0",
    ]


def _from_millis(value: int) -> datetime:
    return datetime.fromtimestamp(value / 1000, tz=UTC)


def responding(*responses: httpx.Response) -> Callable[[httpx.Request], httpx.Response]:
    """A handler that answers with each response in turn, repeating the last."""

    remaining = list(responses)

    def handle(_request: httpx.Request) -> httpx.Response:
        return remaining.pop(0) if len(remaining) > 1 else remaining[0]

    return handle
