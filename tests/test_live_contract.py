"""What the public live exchange contract promises regardless of venue.

These are the boundaries the connectors are built inside rather than tests of
any one exchange. Three of them exist because breaking them is silent:

- **Credentials arrive as values.** ``LiveAccountProfile`` already says that
  credential fields carry environment-variable *names* and that "environment
  injection and deployment transport stay outside public core". A connector
  that reads the environment itself would keep working on the machine that
  happens to export the right names, and bind this package to one deployment.
- **The optional dependency says what to install.** Live transport is the only
  part of this package that opens a socket, so its dependency is optional and a
  caller should read one sentence rather than an ``ImportError`` from inside
  a transport layer.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

from ohlryn.live import BinanceFuturesClient, LiveDependencyError, LiveError
from ohlryn.live.exchange.stream import require_websockets

_LIVE_SOURCE = Path(__file__).parents[1] / "ohlryn" / "live"


def _live_modules() -> list[Path]:
    modules = sorted(_LIVE_SOURCE.rglob("*.py"))
    assert modules, "no ohlryn.live sources were found to scan"
    return modules


def test_credentials_are_taken_as_values_not_read_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The caller's injected key is the one used, whatever the environment says.

    A connector that fell back to the environment would pass this suite on a
    developer machine and then trade a different account in deployment.
    """

    monkeypatch.setenv("BINANCE_API_KEY", "environment-key")
    monkeypatch.setenv("BINANCE_SECRET_KEY", "environment-secret")

    client = BinanceFuturesClient(api_key="injected-key", secret_key="injected-secret")

    assert client.api_key == "injected-key"
    assert client.secret_key == "injected-secret"


def test_no_live_module_reads_the_environment() -> None:
    """Reading the environment anywhere in the package defeats the injection.

    The check is on the source rather than on behavior because the failure it
    guards against is a fallback path that only runs when a value is missing —
    exactly the case a test with credentials supplied never reaches.
    """

    offenders = []
    for module in _live_modules():
        tree = ast.parse(module.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr in {"getenv", "environ"}:
                offenders.append(f"{module.name}:{node.lineno} os.{node.attr}")
    assert not offenders, offenders


def test_the_optional_dependency_names_what_to_install(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing transport should read as one sentence, not an ImportError.

    Live access is the only part of this package that opens a socket, so its
    dependency is an extra and a default install reaches this path.
    """

    import builtins

    real_import = builtins.__import__

    def refuse_websockets(name: str, *args: object, **kwargs: object):
        if name == "websockets":
            raise ImportError("no module named 'websockets'")
        return real_import(name, *args, **kwargs)

    monkeypatch.delitem(sys.modules, "websockets", raising=False)
    monkeypatch.setattr(builtins, "__import__", refuse_websockets)

    with pytest.raises(LiveDependencyError, match=r"ohlryn\[live\]"):
        require_websockets()


def test_a_missing_transport_is_not_reported_as_an_unrelated_failure() -> None:
    """The guard is the documented failure, so it is part of the public errors."""

    assert issubclass(LiveDependencyError, LiveError)


def _connect_log(monkeypatch: pytest.MonkeyPatch, endpoint: str) -> str:
    """Attempt a connection with the socket stubbed out, and return the log.

    The transport is replaced so nothing here reaches an exchange; what is
    under test is what gets written down, not whether a connection succeeds.
    """

    import asyncio
    import logging

    import websockets

    from ohlryn.live.exchange import stream as stream_module

    async def refuse(*args: object, **kwargs: object):
        raise OSError("no network in tests")

    monkeypatch.setattr(websockets, "connect", refuse)

    manager = stream_module.ConnectionManager()
    records: list[str] = []
    handler = logging.Handler()
    # The formatted record, not just the message: an exception's own text can
    # carry the URI it failed on, and that is a leak the message alone hides.
    handler.emit = lambda record: records.append(handler.format(record))  # type: ignore[method-assign]
    logger = logging.getLogger("ohlryn.live.exchange.stream")
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    try:
        with pytest.raises(OSError):
            asyncio.run(manager.connect(endpoint))
    finally:
        logger.removeHandler(handler)
    return "\n".join(records)


def test_a_connection_log_does_not_carry_the_credential_in_its_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Binance user-data URL embeds a listen key, and that key is a bearer token.

    Anyone holding it can open the account's private stream and read balances,
    positions and every fill — no signature required. Logging the URL puts it
    in every log aggregator and support bundle the process feeds.
    """

    secret = "1a2b3c4dLISTENKEYshouldNeverAppear"
    logged = _connect_log(monkeypatch, f"wss://fstream.binance.com/private/ws/{secret}")

    assert secret not in logged


def test_a_connection_log_still_names_the_host_it_dialled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Redaction must not make the log useless for diagnosing a connection."""

    logged = _connect_log(monkeypatch, "wss://fstream.binance.com/private/ws/key")

    assert "fstream.binance.com" in logged


async def test_the_stream_family_is_named_by_the_manager_that_knows_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Which stream was opened is written by the caller, not read out of the URL.

    That is the whole trade: the URL is unsafe to log and the manager already
    knows what it is opening, so the useful half comes from the side that
    cannot leak a key.
    """

    import logging

    import websockets

    from ohlryn.live import BinanceStreamManager, StreamType

    async def refuse(*args: object, **kwargs: object):
        raise OSError("no network in tests")

    monkeypatch.setattr(websockets, "connect", refuse)

    records: list[str] = []
    handler = logging.Handler()
    handler.emit = lambda record: records.append(handler.format(record))  # type: ignore[method-assign]
    logger = logging.getLogger("ohlryn.live.exchange.stream")
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    try:
        with pytest.raises(OSError):
            await BinanceStreamManager(stream_type=StreamType.FUTURES).start()
    finally:
        logger.removeHandler(handler)

    logged = "\n".join(records)
    assert "futures" in logged
    assert "fstream.binance.com" in logged


def test_an_error_keeps_the_venues_own_code_rather_than_a_normalised_one() -> None:
    """Two venues number the same refusal differently, and operators look codes up.

    Mapping them onto an invented enum would either lose the number or oblige
    this package to track two changelogs.
    """

    from ohlryn.live import BinanceAPIError, ExchangeAPIError

    error = BinanceAPIError(-2013, "Order does not exist.", status=400)

    assert isinstance(error, ExchangeAPIError)
    assert error.code == -2013
    assert error.status == 400
    assert "binance" in str(error)
    assert "-2013" in str(error)


@pytest.mark.parametrize(
    "path",
    [
        "/private/ws/{secret}",
        # The shallower documented form puts the key one level up...
        "/ws/{secret}",
        # ...and nothing stops a route from putting it at the root.
        "/{secret}",
        "/a/b/c/{secret}",
    ],
)
def test_no_url_shape_lets_a_credential_reach_the_log(
    monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """Redaction cannot depend on how deep a venue buries its key.

    Any "keep the first N segments" rule leaks a key sitting at depth N, and
    does it silently on a live account while tests written against a deeper
    form keep passing. So no part of the path is written down.
    """

    secret = "listenKEYshouldNeverAppear"
    logged = _connect_log(monkeypatch, "wss://fstream.binance.com" + path.format(secret=secret))

    assert secret not in logged


def test_a_credential_in_the_url_authority_is_not_logged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``user:token@host`` hides a secret before the path even starts."""

    logged = _connect_log(monkeypatch, "wss://someone:sup3rSecretToken@example.invalid/a")

    assert "sup3rSecretToken" not in logged
    assert "example.invalid" in logged
