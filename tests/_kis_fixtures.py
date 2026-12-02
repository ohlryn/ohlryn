"""Deterministic KIS responses, with no network, no credentials and no writes.

The session here is also the write tripwire. Every KIS read is a ``GET``, and
the only two ``POST`` endpoints this connector is allowed to reach are the two
that mint credentials, so any other ``POST`` — and any request to an order
path at all — fails the test that provoked it rather than being asserted about
afterwards.
"""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path
from typing import Any

from _clocks import InstantClock

from ohlryn.live import Secret
from ohlryn.live.exchange.kis import KisUsStockClient
from ohlryn.live.exchange.kis._master import _COLUMNS as _MASTER_COLUMNS

FIXTURES = Path(__file__).parent / "fixtures" / "venue_rest"

#: Paths that place, change or cancel an order. Reaching one is the failure.
WRITE_PATHS = (
    "/uapi/overseas-stock/v1/trading/order",
    "/uapi/overseas-stock/v1/trading/order-rvsecncl",
    "/uapi/overseas-stock/v1/trading/daytime-order",
)

#: The two endpoints that mint credentials: the REST token and the
#: websocket's separate approval key. Every other POST is a write.
_CREDENTIAL_PATHS = ("/oauth2/tokenP", "/oauth2/Approval")

MASTER_HOST = "new.real.download.dws.co.kr"

#: Positions written independently of the parser, so a row built here is a
#: statement about the vendor's format rather than an echo of how it is read.
#: The assertion below is what keeps "independent" from becoming "drifted":
#: without it this module would happily keep writing fields at the old offsets
#: while the parser looked at new ones, and every master test would still pass.
_MASTER_WIDTH = 24
_SYMBOL_COLUMN = 4
_REALTIME_COLUMN = 5
_FLOAT_POSITION_COLUMN = 10
_BID_SIZE_COLUMN = 13
_ASK_SIZE_COLUMN = 14

assert len(_MASTER_COLUMNS) == _MASTER_WIDTH
assert _MASTER_COLUMNS.index("symbol") == _SYMBOL_COLUMN
assert _MASTER_COLUMNS.index("realtime_symbol") == _REALTIME_COLUMN
assert _MASTER_COLUMNS.index("float_position") == _FLOAT_POSITION_COLUMN
assert _MASTER_COLUMNS.index("bid_order_size") == _BID_SIZE_COLUMN
assert _MASTER_COLUMNS.index("ask_order_size") == _ASK_SIZE_COLUMN


class VenueWriteAttempted(AssertionError):
    """A read-only connector reached an endpoint that changes the account."""


def load(name: str) -> dict[str, Any]:
    payload = json.loads((FIXTURES / name).read_text())
    payload.pop("_meta", None)
    return dict(payload)


def master_archive(
    market: str,
    instruments: tuple[tuple[str, str, str], ...] = (("AAPL", "4", "1"), ("SPY", "4", "1")),
) -> bytes:
    """A ``{market}mst.cod.zip`` holding the columns this connector reads.

    Each instrument is ``(symbol, float_position, order_size)``.
    """

    lines = []
    for symbol, float_position, order_size in instruments:
        row = [""] * _MASTER_WIDTH
        row[_SYMBOL_COLUMN] = symbol
        row[_REALTIME_COLUMN] = f"{market.upper()}{symbol.upper()}"
        row[_FLOAT_POSITION_COLUMN] = float_position
        row[_BID_SIZE_COLUMN] = order_size
        row[_ASK_SIZE_COLUMN] = order_size
        lines.append("\t".join(row))
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(f"{market}mst.cod".upper(), "\n".join(lines).encode("cp949"))
    return buffer.getvalue()


class FakeResponse:
    def __init__(
        self,
        payload: Any,
        *,
        status: int = 200,
        tr_cont: str = "",
        raw: bytes | None = None,
    ) -> None:
        self._payload = payload
        self._raw = raw
        self.status = status
        self.headers = {"tr_cont": tr_cont} if tr_cont else {}

    async def read(self) -> bytes:
        if self._raw is not None:
            return self._raw
        return json.dumps(self._payload).encode()

    async def __aenter__(self) -> FakeResponse:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        return None


def token_response(expires: str = "2099-01-01 00:00:00") -> FakeResponse:
    return FakeResponse({"access_token": "test-token", "access_token_token_expired": expires})


def approval_response(key: str = "test-approval-key") -> FakeResponse:
    return FakeResponse({"approval_key": key})


def refusal(msg_cd: str, msg1: str = "refused") -> FakeResponse:
    return FakeResponse({"rt_cd": "1", "msg_cd": msg_cd, "msg1": msg1})


class FakeKisSession:
    """Serves queued responses per endpoint path, refusing writes unless asked.

    Writes are refused by default and a test that means to place or cancel an
    order says ``writes_allowed=True``. That default is what keeps the read-only
    paths read-only now that the connector *has* a write path: the allocation
    dry-run, every account read and every price read are exercised through this
    session, and any of them reaching an order endpoint is a failure rather than
    a test that quietly passes.
    """

    def __init__(
        self,
        responses: dict[str, list[FakeResponse]] | None = None,
        *,
        instruments: tuple[tuple[str, str, str], ...] | None = None,
        master: bytes | None = None,
        master_status: int = 200,
        writes_allowed: bool = False,
    ) -> None:
        self._responses = {path: list(queue) for path, queue in (responses or {}).items()}
        self._repeating: dict[str, FakeResponse] = {}
        self._instruments = instruments
        self._master = master
        self._master_status = master_status
        self.requests: list[dict[str, Any]] = []
        self.closed = False
        self._writes_allowed = writes_allowed

    def queue(self, path: str, *responses: FakeResponse) -> None:
        """Serve these responses for a path, in order, once each.

        Replaces whatever was queued for the path, so a test that wants two
        responses passes both here rather than calling this twice — the second
        call would discard the first, and a refusal that is never served is a
        test that passes with the branch it was written for deleted.
        """

        self._responses[path] = list(responses)

    def always(self, path: str, response: FakeResponse) -> None:
        """Serve one response for a path however often it is asked for.

        For an endpoint a single operation fans out across — a paper account
        reads its balance once per US market — where the request count is the
        connector's business rather than the test's. Everything else uses
        :meth:`queue`, which runs out and says so.
        """

        self._repeating[path] = response

    @property
    def paths(self) -> list[str]:
        return [request["path"] for request in self.requests]

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        if MASTER_HOST in url:
            market = url.rsplit("/", 1)[-1][:3]
            payload = (
                self._master
                if self._master is not None
                else master_archive(market, self._instruments)
                if self._instruments is not None
                else master_archive(market)
            )
            return FakeResponse(None, raw=payload, status=self._master_status)
        return self._serve("GET", url, kwargs)

    def post(self, url: str, **kwargs: Any) -> FakeResponse:
        path = _path_of(url)
        if path not in _CREDENTIAL_PATHS and not (self._writes_allowed and path in WRITE_PATHS):
            raise VenueWriteAttempted(f"read-only connector sent POST {path}")
        self.requests.append({"method": "POST", "path": path, **kwargs})
        queue = self._responses.get(path)
        # A queued response wins, so a test can say what the venue answers
        # about expiry instead of watching its fixture be ignored.
        if queue:
            return queue.pop(0)
        repeating = self._repeating.get(path)
        if repeating is not None:
            return repeating
        if path in WRITE_PATHS:
            raise AssertionError(f"no response was queued for the write to {path}")
        return token_response() if path == "/oauth2/tokenP" else approval_response()

    def _serve(self, method: str, url: str, kwargs: dict[str, Any]) -> FakeResponse:
        path = _path_of(url)
        if path in WRITE_PATHS and not self._writes_allowed:
            raise VenueWriteAttempted(f"read-only connector reached {method} {path}")
        self.requests.append({"method": method, "path": path, **kwargs})
        queue = self._responses.get(path)
        if queue:
            return queue.pop(0)
        repeating = self._repeating.get(path)
        if repeating is not None:
            return repeating
        # Asking more often than the test said is a finding, not a repeat: a
        # pagination walk that looped would otherwise be served its own first
        # page forever and pass.
        raise AssertionError(f"unexpected extra KIS request: {method} {path}")

    async def close(self) -> None:
        self.closed = True


def _path_of(url: str) -> str:
    return "/" + url.split("//", 1)[-1].split("/", 1)[-1]


def client(
    session: FakeKisSession | None = None, **kwargs: Any
) -> tuple[KisUsStockClient, FakeKisSession]:
    """A connector already past ``initialize`` with a fake session attached."""

    # Per-second budgets and rate-refusal backoff pass at once: what is under
    # test is what the connector decides to wait for, not the waiting.
    kwargs.setdefault("clock", InstantClock())
    connector = KisUsStockClient(
        app_key=Secret("test-app-key"),
        app_secret=Secret("test-app-secret"),
        account_no=Secret("12345678-01"),
        **kwargs,
    )
    fake = session if session is not None else FakeKisSession()
    connector.async_session = fake
    return connector, fake


async def initialized_client(
    session: FakeKisSession | None = None, **kwargs: Any
) -> tuple[KisUsStockClient, FakeKisSession]:
    """The same connector, with its token minted and its master loaded."""

    connector, fake = client(session, **kwargs)
    await connector.initialize()
    fake.requests.clear()
    # Startup spends budget too (the first token mint). Tests reason about the
    # calls they make, so they start the window from empty.
    connector.rate_limiter.record.times.clear()
    return connector, fake


__all__ = [
    "FIXTURES",
    "MASTER_HOST",
    "WRITE_PATHS",
    "FakeKisSession",
    "FakeResponse",
    "VenueWriteAttempted",
    "approval_response",
    "client",
    "initialized_client",
    "load",
    "master_archive",
    "refusal",
    "token_response",
]
