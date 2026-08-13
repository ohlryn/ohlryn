"""Captured Binance and Bybit instrument-metadata responses, replayed offline.

Every byte here came off the public endpoints on 2026-08-13 and was trimmed to
the symbols a test needs. These are the substitute oracle for the snapshot
writer: no instrument metadata has a golden output, so only a captured response
can tell a published-format change from a parser change.

Each fixture was kept for a trait the normaliser has to survive:

- ``binance-spot-exchangeinfo`` — the minimum order value arrives in a
  ``NOTIONAL`` filter under ``minNotional``, and nothing declares a settlement
  currency.
- ``binance-usd-m-exchangeinfo`` — the same value arrives in a ``MIN_NOTIONAL``
  filter under ``notional``, ``pricePrecision`` disagrees with ``tickSize``, and
  the response carries **every** symbol because the endpoint ignores ``symbol``.
- ``bybit-spot-instruments`` — the quantity increment is ``basePrecision`` and
  the minimum order value is ``minOrderAmt``.
- ``bybit-linear-instruments`` — the quantity increment is ``qtyStep``, the
  minimum order value is ``minNotionalValue``, and ``settleCoin`` is published.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import httpx

INSTRUMENT_FIXTURES = Path(__file__).parent / "fixtures" / "instrument_metadata"


def captured(name: str) -> Any:
    """The captured response body, parsed."""

    return json.loads((INSTRUMENT_FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def entry(name: str, symbol: str) -> dict[str, Any]:
    """One symbol's own entry out of a captured response."""

    body = captured(name)
    listing = body["symbols"] if "symbols" in body else body["result"]["list"]
    return next(item for item in listing if item["symbol"] == symbol)


def binance_spot_body(*entries: Mapping[str, Any]) -> dict[str, Any]:
    """A spot ``exchangeInfo`` envelope around the given symbol entries."""

    body = captured("binance-spot-exchangeinfo")
    body["symbols"] = [dict(item) for item in entries]
    return body


def bybit_body(category: str, *entries: Mapping[str, Any]) -> dict[str, Any]:
    """A V5 ``instruments-info`` envelope around the given symbol entries."""

    body = captured(f"bybit-{category}-instruments")
    body["result"]["list"] = [dict(item) for item in entries]
    return body


def serving(
    *,
    spot: Any = None,
    usd_m: Any = None,
    bybit: Mapping[str, Any] | None = None,
    status: int = 200,
) -> tuple[httpx.Client, list[httpx.Request]]:
    """A client answering each metadata endpoint from a captured body.

    ``spot`` and ``bybit`` may be callables, which receive the request so a test
    can answer a second symbol differently from the first.
    """

    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if status != 200:
            return httpx.Response(status, json={"code": -1121, "msg": "Invalid symbol."})
        host = request.url.host
        if host.endswith("bybit.com"):
            category = request.url.params.get("category", "")
            body = (bybit or {}).get(category)
        elif host.startswith("fapi"):
            body = usd_m
        else:
            body = spot
        if body is None:
            raise AssertionError(f"no captured body for {request.url}")
        if callable(body):
            body = body(request)
        return httpx.Response(200, json=body)

    return httpx.Client(transport=httpx.MockTransport(handle)), seen


def replayed(**kwargs: Any) -> httpx.Client:
    """``serving`` when the test does not care what was asked."""

    client, _ = serving(**kwargs)
    return client


def default_client(**overrides: Any) -> httpx.Client:
    """A client answering all four captured markets unless told otherwise."""

    settings: dict[str, Any] = {
        "spot": captured("binance-spot-exchangeinfo"),
        "usd_m": captured("binance-usd-m-exchangeinfo"),
        "bybit": {
            "spot": captured("bybit-spot-instruments"),
            "linear": captured("bybit-linear-instruments"),
        },
    }
    settings.update(overrides)
    return replayed(**settings)


def handler_for(bodies: list[Any]) -> Callable[[httpx.Request], Any]:
    """Answer each successive request with the next body, repeating the last."""

    remaining = list(bodies)

    def answer(_: httpx.Request) -> Any:
        return remaining.pop(0) if len(remaining) > 1 else remaining[0]

    return answer
