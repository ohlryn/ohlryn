"""Captured Bybit, OKX and Hyperliquid responses, replayed without a network.

Every byte here came off the live endpoints on 2026-08-09 and was trimmed to a
few rows. None of these venues publishes a klines archive and none of them has
a golden output, so a captured response is the only thing that can tell a
format change from a parser change.

Each fixture was chosen for a trait the parser has to survive:

- ``bybit-kline-1d`` — newest-first, seven fields, milliseconds as strings.
- ``bybit-error`` — a refusal delivered with HTTP 200 and ``retCode: 10001``.
- ``okx-history-candles-1d`` — newest-first, nine fields, requested as
  ``1Dutc`` so the opens land on 00:00 UTC rather than Hong Kong midnight.
- ``okx-forming-candle-1h`` — a page whose newest row carries ``confirm: "0"``.
- ``okx-error`` — ``code: "51000"`` for a bar OKX does not publish.
- ``hyperliquid-candle-snapshot-1d`` — objects keyed ``t,T,s,i,o,c,h,l,v,n``,
  which lists close before high.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

VENUE_FIXTURES = Path(__file__).parent / "fixtures" / "venue_rest"


def captured(name: str) -> Any:
    """The captured response body, parsed."""

    return json.loads((VENUE_FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def captured_bytes(name: str) -> bytes:
    """The captured response body, exactly as it arrived."""

    return (VENUE_FIXTURES / f"{name}.json").read_bytes()


def replaying(*names: str) -> httpx.Client:
    """A client answering each request with the next captured body, then empties."""

    remaining = list(names)

    def handle(request: httpx.Request) -> httpx.Response:
        if not remaining:
            return httpx.Response(200, json=_empty_like(request))
        return httpx.Response(200, content=captured_bytes(remaining.pop(0)))

    return httpx.Client(transport=httpx.MockTransport(handle))


def _empty_like(request: httpx.Request) -> Any:
    """The shape each venue uses to say it has nothing more."""

    host = request.url.host
    if host.endswith("bybit.com"):
        return {"retCode": 0, "retMsg": "OK", "result": {"list": []}}
    if host.endswith("okx.com"):
        return {"code": "0", "msg": "", "data": []}
    return []


def recording(handler: Callable[[httpx.Request], httpx.Response]) -> tuple[httpx.Client, list]:
    """A client that keeps every request it was given, for asking what was asked."""

    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    return httpx.Client(transport=httpx.MockTransport(handle)), seen


def windowed(rows_for: Callable[[int, int], list], *, envelope: str) -> Callable:
    """A handler that answers each window from a generated series."""

    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            body = json.loads(request.content)["req"]
            start, end = int(body["startTime"]), int(body["endTime"])
        else:
            params = request.url.params
            if "after" in params:  # OKX brackets a window from both sides
                start, end = int(params["before"]), int(params["after"])
            else:
                start, end = int(params["start"]), int(params["end"])
        rows = rows_for(start, end)
        if envelope == "bybit":
            envelope_body = {"retCode": 0, "retMsg": "OK", "result": {"list": rows}}
            return httpx.Response(200, json=envelope_body)
        if envelope == "okx":
            return httpx.Response(200, json={"code": "0", "msg": "", "data": rows})
        return httpx.Response(200, json=rows)

    return handle
