"""HTTP transfer policy and the guarded HTTP dependency behind it.

The numbers here are transport parameters, not research policy. Changing a
retry count or a concurrency limit does not change *which* candles a caller
ends up with — it changes how quickly and how reliably they arrive — so unlike
the validation gate thresholds these carry defaults instead of being promoted
to required arguments. Rate limiting in particular is a fact the exchange
publishes rather than a choice this package makes, and every consumer that
reimplemented it would earn its own ban.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from ohlryn import __version__
from ohlryn.acquisition.control import check_cancelled, is_controlled, observe, pause
from ohlryn.acquisition.errors import AcquisitionDependencyError, AcquisitionError, HttpRefusal

_USER_AGENT = f"ohlryn/{__version__}"

# Statuses that mean "ask again later" rather than "this will never work".
_RETRYABLE_STATUSES = frozenset({408, 418, 429, 500, 502, 503, 504})


@dataclass(frozen=True, slots=True)
class TransferPolicy:
    """How hard, how fast, and how patiently a source is asked."""

    max_attempts: int = 4
    initial_backoff: float = 1.0
    backoff_multiplier: float = 2.0
    max_backoff: float = 60.0
    timeout: float = 30.0
    concurrency: int = 8

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise AcquisitionError("transfer policy max_attempts must be at least 1")
        if self.concurrency < 1:
            raise AcquisitionError("transfer policy concurrency must be at least 1")
        if self.backoff_multiplier < 1:
            raise AcquisitionError("transfer policy backoff_multiplier must be at least 1")
        for name in ("initial_backoff", "max_backoff", "timeout"):
            value = getattr(self, name)
            if not value >= 0:
                raise AcquisitionError(f"transfer policy {name} must not be negative")

    def backoff_for(self, attempt: int) -> float:
        """Seconds to wait after ``attempt`` failed attempts, capped."""

        delay = self.initial_backoff * (self.backoff_multiplier ** max(attempt - 1, 0))
        return min(delay, self.max_backoff)


class RequestBudget:
    """At most ``max_calls`` requests in any ``period`` seconds, across threads.

    One instance per venue limit, shared by every download in the process. A
    venue counts requests per IP, not per call site, so a budget that each
    download kept for itself would let two of them together spend what one was
    allowed. Waiting here is the cheap side of the trade: past the venue's own
    limit Binance answers 403 for a while and Bybit bans the IP from every
    endpoint for ten minutes -- the live bots on that IP included.
    """

    def __init__(
        self,
        max_calls: int,
        period: float,
        *,
        spacing: float = 0.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if max_calls < 1 or period <= 0 or spacing < 0:
            raise AcquisitionError("request budget needs a positive call count and period")
        self.max_calls = max_calls
        self.period = period
        # The least time between two requests. A window alone lets its whole
        # allowance go out in the first second, and a venue's firewall reads a
        # burst like that as abuse well before the counted limit: a server a few
        # milliseconds from Binance sent 200 funding reads in seconds and was
        # refused with 403 at a fraction of the published 500.
        self.spacing = spacing
        self._clock = clock
        self._sleep = sleep
        self._calls: deque[float] = deque()
        self._lock = threading.Lock()

    def acquire(self) -> None:
        """Return when one more request fits, sleeping out the window if not."""

        while True:
            check_cancelled()
            with self._lock:
                now = self._clock()
                while self._calls and now - self._calls[0] >= self.period:
                    self._calls.popleft()
                gap = self._calls[-1] + self.spacing - now if self._calls else 0.0
                if len(self._calls) < self.max_calls and gap <= 0:
                    self._calls.append(now)
                    return
                wait = (
                    gap if len(self._calls) < self.max_calls else self._calls[0] + self.period - now
                )
            observe("rate")
            pause(max(wait, 0.0), self._sleep)


def require_httpx() -> Any:
    """Return the default HTTP dependency, or diagnose an incomplete install."""

    try:
        import httpx
    except ImportError as exc:
        raise AcquisitionDependencyError(
            "acquiring market data needs httpx, which is included in a normal Ohlryn install. "
            "Repair or reinstall Ohlryn with your package manager to restore its dependencies."
        ) from exc
    return httpx


def open_client(policy: TransferPolicy) -> Any:
    """Open an HTTP client the caller is responsible for closing."""

    httpx = require_httpx()
    return httpx.Client(
        timeout=httpx.Timeout(policy.timeout),
        follow_redirects=True,
        headers={"User-Agent": _USER_AGENT},
    )


def fetch(
    client: Any,
    url: str,
    *,
    policy: TransferPolicy,
    params: Mapping[str, str | int] | None = None,
    json_body: Mapping[str, Any] | None = None,
    retryable_body: Any = None,
    absent_statuses: frozenset[int] = frozenset({404}),
    sleep: Any = time.sleep,
    budget: RequestBudget | None = None,
) -> bytes | None:
    """Retrieve ``url``, returning ``None`` when the source reports absence.

    ``retryable_body`` inspects a 200 body and says whether it is a transient
    refusal; a venue that reports rate limits through its envelope supplies one.

    Absence and failure are kept apart on purpose. A missing archive segment is
    an ordinary answer — the symbol was not listed yet, or that day was never
    published — while an exhausted retry budget means we do not know what is
    there. Collapsing the two is how a download reports a hole in the data as
    a quiet period in the market.
    """

    httpx = require_httpx()
    last_failure = ""
    for attempt in range(1, policy.max_attempts + 1):
        check_cancelled()
        if budget is not None:
            # Every attempt, retries included: the venue counts each one.
            budget.acquire()
        observe("network", url)
        try:
            # A body means the source answers reads over POST, as Hyperliquid
            # does; the retry and back-off rules are the same either way.
            if is_controlled() and isinstance(client, httpx.Client):
                # Check between decoded body chunks too: a continuously trickling
                # archive must not keep a cancelled job alive indefinitely.
                with client.stream(
                    "GET" if json_body is None else "POST",
                    url,
                    params=params if json_body is None else None,
                    json=json_body,
                ) as response:
                    chunks = []
                    for chunk in response.iter_bytes():
                        check_cancelled()
                        chunks.append(chunk)
                    content = b"".join(chunks)
                    status, headers = response.status_code, response.headers
            else:
                response = (
                    client.get(url, params=params)
                    if json_body is None
                    else client.post(url, json=json_body)
                )
                content = bytes(response.content)
                status, headers = response.status_code, response.headers
        except httpx.HTTPError as exc:
            check_cancelled()
            last_failure = f"{type(exc).__name__}: {exc}"
        else:
            observe("processing")
            if status == 200:
                # Some venues report a rate limit inside a 200 body rather than
                # with a status. Without asking the caller about the body, the
                # back-off this policy exists for would never run for them.
                if retryable_body is None or not retryable_body(content):
                    return content
                last_failure = "rate limited in the response envelope"
            elif status in absent_statuses:
                return None
            elif status not in _RETRYABLE_STATUSES:
                raise HttpRefusal(status, url, content)
            else:
                last_failure = f"HTTP {status}"
                retry_after = _retry_after_seconds(headers)
                if retry_after is not None and attempt < policy.max_attempts:
                    observe("retry")
                    pause(min(retry_after, policy.max_backoff), sleep)
                    continue
        if attempt < policy.max_attempts:
            observe("retry")
            pause(policy.backoff_for(attempt), sleep)
    raise AcquisitionError(
        f"gave up on {url} after {policy.max_attempts} attempts ({last_failure})"
    )


def _retry_after_seconds(headers: Mapping[str, str]) -> float | None:
    """Read the wait the exchange asked for, in seconds.

    Binance sends this with 429 and 418 and states it in seconds; a value it
    does not state that way is ignored rather than guessed at.
    """

    raw = headers.get("Retry-After")
    if raw is None:
        return None
    try:
        seconds = float(raw)
    except ValueError:
        return None
    return seconds if seconds >= 0 else None


__all__ = ["RequestBudget", "TransferPolicy", "fetch", "open_client", "require_httpx"]
