"""Every constraint a venue declares, read the same way and actually consumed.

The reading used to be three idioms, and four of the six declarations answered
differently depending on whether a connector put them on the class or on the
instance -- the two on the order path answering the *permissive* way. This file
pins both halves: one reader, and no declaration without a consumer.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, fields
from pathlib import Path

import pytest

from ohlryn.live import BinanceFuturesClient, BybitFuturesClient, KisUsStockClient, Secret
from ohlryn.live.exchange.base import IExchange
from ohlryn.live.exchange.declarations import (
    VenueDeclarationError,
    VenueDeclarations,
    declared,
)

_REPOSITORY = Path(__file__).parents[1]

#: The name each field reads, so the two halves cannot drift apart silently.
_DECLARATIONS = {
    "required_credentials": "REQUIRED_CREDENTIALS",
    "market_data_credentials": "MARKET_DATA_CREDENTIALS",
    "instrument_catalog_supported": "INSTRUMENT_CATALOG_SUPPORTED",
    "max_account_leverage": "MAX_ACCOUNT_LEVERAGE",
    "margin_supported": "MARGIN_SUPPORTED",
    "short_selling_supported": "SHORT_SELLING_SUPPORTED",
    "client_order_id_supported": "CLIENT_ORDER_ID_SUPPORTED",
    "conditional_orders_supported": "CONDITIONAL_ORDERS_SUPPORTED",
    "market_orders_supported": "MARKET_ORDERS_SUPPORTED",
    "instrument_id_grammar": "INSTRUMENT_ID_GRAMMAR",
}


def _shipped_venues():
    return {
        "binance": BinanceFuturesClient(api_key=Secret("k"), secret_key=Secret("s")),
        "bybit": BybitFuturesClient(api_key=Secret("k"), secret_key=Secret("s")),
        "kis": KisUsStockClient(
            app_key=Secret("k"), app_secret=Secret("s"), account_no=Secret("12345678-01")
        ),
    }


def test_the_record_covers_every_declaration_the_contract_makes() -> None:
    """A declaration added to `IExchange` and not to the record reads as absent.

    `VenueDeclarations.of` answers from the record's fields, so a seventh
    `ClassVar` on the contract would simply never be read -- the same silence
    that let `SHORT_SELLING_SUPPORTED` ship with no consumer at all.
    """

    on_contract = {
        name
        for name, annotation in getattr(IExchange, "__annotations__", {}).items()
        if name.isupper() and "ClassVar" in str(annotation)
    }
    assert on_contract, "the contract's declarations are no longer discoverable this way"
    unread = on_contract - set(_DECLARATIONS.values())
    assert not unread, f"declared on IExchange but not in VenueDeclarations: {unread}"
    assert set(_DECLARATIONS.values()) - on_contract == set()
    assert {field.name for field in fields(VenueDeclarations)} == set(_DECLARATIONS)


@pytest.mark.parametrize("field_name", sorted(_DECLARATIONS))
def test_every_declaration_is_read_by_production_code(field_name: str) -> None:
    """A constraint nobody reads is a comment.

    `SHORT_SELLING_SUPPORTED` was declared on 2026-09-17 and had no production
    consumer until the next day: a cash account's shorts went to the venue and
    the refusal came back from the exchange, which is the arrangement this
    codebase declares constraints in order to avoid.

    **Scanned by field name, and never inside `declarations.py`.** An earlier
    version looked for the constant, which every consumer stopped mentioning the
    moment they started reading `declarations.<field>` -- so the only surviving
    hits were the reader's own prose and its own string literals, and the test
    went green for all six while proving nothing. Deleting the order path's
    short-selling constraint outright still passed it.
    """

    # Two shapes count, because there are two legitimate ones: reading the
    # record's field, and asking `declared()` for the constant where building
    # the whole record would drag in unrelated validation (`missing_credentials`
    # does that deliberately). Neither counts inside the reader itself, whose
    # prose and string literals are what made the earlier version vacuous.
    reader = _REPOSITORY / "ohlryn" / "live" / "exchange" / "declarations.py"
    through_record = rf"\.{field_name}\b"
    through_reader = rf'"{_DECLARATIONS[field_name]}"'
    hits = [
        f"{path.relative_to(_REPOSITORY)}:{number}"
        for path in (_REPOSITORY / "ohlryn").rglob("*.py")
        if path != reader
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if re.search(through_record, line) or re.search(through_reader, line)
    ]
    assert hits, f"{field_name} is declared, carried, and never read"


@pytest.mark.parametrize("venue_name", ["binance", "bybit", "kis"])
def test_the_shipped_venues_answer_what_they_always_answered(venue_name: str) -> None:
    """Behaviour parity, against the idioms this replaced."""

    venue = _shipped_venues()[venue_name]
    declarations = VenueDeclarations.of(venue)

    assert declarations.required_credentials == venue.REQUIRED_CREDENTIALS
    assert declarations.instrument_catalog_supported == venue.INSTRUMENT_CATALOG_SUPPORTED
    assert declarations.max_account_leverage == type(venue).MAX_ACCOUNT_LEVERAGE
    assert declarations.margin_supported == type(venue).MARGIN_SUPPORTED
    assert declarations.short_selling_supported == type(venue).SHORT_SELLING_SUPPORTED
    assert declarations.client_order_id_supported == type(venue).CLIENT_ORDER_ID_SUPPORTED
    assert declarations.market_orders_supported is (venue_name != "kis")


@pytest.mark.parametrize("shape", ["class", "instance", "dataclass", "slots", "property"])
def test_a_constraint_is_honoured_wherever_the_connector_declares_it(shape: str) -> None:
    """The defect this module exists for.

    Four of the six used to answer differently by declaration site, and the two
    on the order path answered permissively -- a venue declaring it cannot short
    in `__init__` had its shorts sent.
    """

    class OnClass:
        SHORT_SELLING_SUPPORTED = False
        CLIENT_ORDER_ID_SUPPORTED = False
        MARGIN_SUPPORTED = False

    class OnInstance:
        def __init__(self) -> None:
            self.SHORT_SELLING_SUPPORTED = False
            self.CLIENT_ORDER_ID_SUPPORTED = False
            self.MARGIN_SUPPORTED = False

    @dataclass
    class AsFields:
        SHORT_SELLING_SUPPORTED: bool = False
        CLIENT_ORDER_ID_SUPPORTED: bool = False
        MARGIN_SUPPORTED: bool = False

    class InSlots:
        __slots__ = ("SHORT_SELLING_SUPPORTED", "CLIENT_ORDER_ID_SUPPORTED", "MARGIN_SUPPORTED")

        def __init__(self) -> None:
            self.SHORT_SELLING_SUPPORTED = False
            self.CLIENT_ORDER_ID_SUPPORTED = False
            self.MARGIN_SUPPORTED = False

    class AsProperty:
        SHORT_SELLING_SUPPORTED = False
        CLIENT_ORDER_ID_SUPPORTED = False

        @property
        def MARGIN_SUPPORTED(self) -> bool:
            return False

    venue = {
        "class": OnClass,
        "instance": OnInstance,
        "dataclass": AsFields,
        "slots": InSlots,
        "property": AsProperty,
    }[shape]()
    declarations = VenueDeclarations.of(venue)

    assert declarations.short_selling_supported is False
    assert declarations.client_order_id_supported is False
    assert declarations.margin_supported is False


def test_a_venue_that_declares_nothing_is_unconstrained() -> None:
    """The guard must not block the ordinary venue, which declares none of this."""

    class Plain:
        pass

    declarations = VenueDeclarations.of(Plain())

    assert declarations.required_credentials == ()
    assert declarations.max_account_leverage is None
    assert declarations.margin_supported is True
    assert declarations.short_selling_supported is True
    assert declarations.client_order_id_supported is True
    assert declarations.instrument_catalog_supported is False


@pytest.mark.parametrize(
    ("name", "value", "message"),
    [
        ("SHORT_SELLING_SUPPORTED", "no", "must be a bool"),
        ("CLIENT_ORDER_ID_SUPPORTED", 0, "must be a bool"),
        ("MAX_ACCOUNT_LEVERAGE", 0, "at least 1"),
        ("MAX_ACCOUNT_LEVERAGE", "1", "at least 1"),
        ("REQUIRED_CREDENTIALS", ["api_key"], "tuple of strings"),
    ],
)
def test_a_malformed_declaration_is_refused_rather_than_read_as_permissive(
    name: str, value: object, message: str
) -> None:
    """`SHORT_SELLING_SUPPORTED = "no"` is truthy, and truthy means "can short"."""

    venue = type("Malformed", (), {name: value})()

    with pytest.raises(TypeError, match=message):
        VenueDeclarations.of(venue)


def test_a_declaration_that_raises_is_not_read_as_absent() -> None:
    """Absence and breakage are different answers, and only one is permissive."""

    class Broken:
        @property
        def SHORT_SELLING_SUPPORTED(self) -> bool:
            raise AttributeError("_environment")

    with pytest.raises(AttributeError):
        VenueDeclarations.of(Broken())

    class Absent:
        pass

    assert declared(Absent(), "SHORT_SELLING_SUPPORTED", True) is True


@pytest.mark.parametrize(
    ("shape", "ceiling"),
    [("int", 2), ("float", 2.0), ("fractional", 2.5)],
)
def test_a_numeric_ceiling_is_taken_as_declared(shape: str, ceiling: object) -> None:
    """`int | None` is the contract, but a float ran yesterday and still should.

    Every consumer of this compares floats -- `_account_leverage_ceiling` calls
    `float()` on it. Refusing a float would turn a connector that worked into a
    startup failure, and that is not what this validation is for: it is here to
    catch a value that means nothing.
    """

    venue = type("Ceilinged", (), {"MAX_ACCOUNT_LEVERAGE": ceiling})()

    assert VenueDeclarations.of(venue).max_account_leverage == ceiling


@pytest.mark.parametrize("shape", ["catch-all __getattr__", "Mock", "MagicMock"])
def test_a_venue_that_answers_for_anything_is_not_read_as_declaring_it(shape: str) -> None:
    """Asking before reading, because reading first believes whatever is invented.

    The old idiom read the *class*, so an instance `__getattr__` was never
    consulted. Reading the instance without asking first meant a connector
    registered virtually rather than subclassed -- and every `Mock` -- answered
    for all six and was refused at composition for declarations it never made.
    """

    from unittest.mock import MagicMock, Mock

    class CatchAll:
        def __getattr__(self, name: str):
            return lambda *a, **k: None

    venue = {"catch-all __getattr__": CatchAll, "Mock": Mock, "MagicMock": MagicMock}[shape]()
    declarations = VenueDeclarations.of(venue)

    # Unconstrained, which is what a venue that declared nothing is.
    assert declarations.max_account_leverage is None
    assert declarations.short_selling_supported is True
    assert declarations.required_credentials == ()


def test_a_credential_check_answers_on_its_own() -> None:
    """It used to build the whole record, so an unrelated malformed declaration
    failed the *credential* question. Its stated virtue is being answerable by
    itself."""

    from ohlryn.application.live.orders import missing_credentials

    malformed = type("Malformed", (), {"REQUIRED_CREDENTIALS": ("k",), "MARGIN_SUPPORTED": "yes"})()

    assert missing_credentials(malformed, {}) == ("k",)


def test_the_readers_defaults_are_the_contracts_own_values() -> None:
    """Two sets of literals in two files, and nothing tying them together.

    `IExchange` declares all six with values, so `hasattr(type(venue), name)` is
    true for every subclassing connector and `declared()` returns the contract's
    value rather than the call-site default -- the default is only ever reached
    by a duck-typed venue. That is harmless exactly while the two agree.

    Tighten `IExchange.SHORT_SELLING_SUPPORTED` to `False` and subclassing
    connectors would start answering `False` while duck-typed ones kept
    answering `True`: the "answers differently depending on where it is
    declared" defect this module was written to kill, reintroduced from the
    other end.
    """

    class DeclaresNothing:
        pass

    # A venue that declares nothing reaches the call-site defaults; a
    # subclassing one reaches `IExchange`'s values. The invariant is that those
    # are the same answer, and `IExchange` is abstract so it is read directly.
    unconstrained = VenueDeclarations.of(DeclaresNothing())

    for field_name, constant in _DECLARATIONS.items():
        assert getattr(unconstrained, field_name) == getattr(IExchange, constant), (
            f"{constant} on IExchange and the reader's default for {field_name} disagree"
        )


@pytest.mark.parametrize(
    ("constant", "value"),
    [
        ("REQUIRED_CREDENTIALS", "app_key"),
        ("MAX_ACCOUNT_LEVERAGE", "1"),
        ("MARGIN_SUPPORTED", "yes"),
        ("MARKET_ORDERS_SUPPORTED", 0),
        ("INSTRUMENT_ID_GRAMMAR", "[A-Z]+"),
    ],
)
def test_any_malformed_declaration_is_refused_the_same_way(constant: str, value: object) -> None:
    """Parametrised because the last round fixed this for one declaration only.

    `REQUIRED_CREDENTIALS` is read first, by `missing_credentials`, and its raise
    sat outside every handler -- so it won the race whenever a connector got two
    declarations wrong, and the test that was supposed to cover this passed only
    because it malformed the one declaration read inside the new `try`.
    """

    venue = type("Malformed", (), {constant: value})()

    with pytest.raises(TypeError, match=constant):
        VenueDeclarations.of(venue)


def test_a_fingerprint_a_venue_answers_dynamically_still_takes_the_lock() -> None:
    """`account_fingerprint` is not a `ClassVar`, so it does not read like one.

    The six are declarations a connector writes down. This one is identity, and
    a connector may well answer it from `__getattr__`. Asking the class first
    would read that as "no account" and drop the lock without a word.
    """

    from ohlryn.application.accounts import account_fingerprint_of

    class Proxy:
        def __getattr__(self, name: str) -> str:
            if name == "account_fingerprint":
                return "c" * 64
            raise AttributeError(name)

    assert account_fingerprint_of(Proxy()) == "c" * 64


async def test_a_read_only_run_keeps_the_venues_constraints() -> None:
    """`build_venue` wraps, and the wrapper declares nothing.

    `ReadOnlyExchange` subclasses `IExchange`, so it answers the permissive
    default for all six -- a cash account's `SHORT_SELLING_SUPPORTED = False`
    becomes `True` inside a coordinator that re-derives from it. The coordinator
    is told the delegate's answers instead.
    """

    from ohlryn.application.live.orders import ReadOnlyExchange, build_venue
    from ohlryn.live import KisUsStockClient, Secret
    from ohlryn.live.execution import LiveExecutionCoordinator

    delegate = KisUsStockClient(
        app_key=Secret("k"), app_secret=Secret("s"), account_no=Secret("12345678-01")
    )
    wrapped = build_venue(delegate, None)
    assert isinstance(wrapped, ReadOnlyExchange)

    # The wrapper genuinely loses them -- that is why telling is necessary.
    assert VenueDeclarations.of(wrapped).short_selling_supported is True
    assert VenueDeclarations.of(delegate).short_selling_supported is False

    told = LiveExecutionCoordinator(
        wrapped,  # type: ignore[arg-type]
        object(),  # type: ignore[arg-type]
        object(),  # type: ignore[arg-type]
        declarations=VenueDeclarations.of(delegate),
    )
    assert told._venue_can_short is False
    assert told._sends_client_order_id is False


def test_a_connectors_own_crash_is_not_dressed_as_a_declaration_fault() -> None:
    """Two different faults, and conflating them deletes the only evidence.

    The translation at composition splices the exception's text into "live
    connector 'x' declares ...". A `TypeError` raised *inside* a connector's own
    property would render as `... declares unsupported operand type(s) for /`,
    with `from None` discarding the traceback that says where it came from. So
    only this module's own refusals carry its type.
    """

    from ohlryn.live.exchange.declarations import VenueDeclarationError

    class Malformed:
        MAX_ACCOUNT_LEVERAGE = "1"

    class Crashing:
        @property
        def MAX_ACCOUNT_LEVERAGE(self) -> int:
            return None / 1  # type: ignore[operator]

    with pytest.raises(VenueDeclarationError):
        VenueDeclarations.of(Malformed())

    with pytest.raises(TypeError) as caught:
        VenueDeclarations.of(Crashing())
    assert not isinstance(caught.value, VenueDeclarationError), (
        "a connector's own crash was reported as a declaration this module could describe"
    )


def test_every_declaration_fault_raises_the_same_type() -> None:
    """One raise left as a bare `TypeError` would slip past the narrowed catch.

    Composition catches `VenueDeclarationError`, not `TypeError` -- so a refusal
    raised with the wrong type reaches an operator as a traceback again, which
    is the defect this whole path has now been fixed for three times.
    """

    for constant, value in (
        ("REQUIRED_CREDENTIALS", "app_key"),
        ("MAX_ACCOUNT_LEVERAGE", "1"),
        ("MARGIN_SUPPORTED", "yes"),
        ("SHORT_SELLING_SUPPORTED", 1),
        ("CLIENT_ORDER_ID_SUPPORTED", "no"),
        ("INSTRUMENT_CATALOG_SUPPORTED", 0),
    ):
        venue = type("Malformed", (), {constant: value})()
        with pytest.raises(VenueDeclarationError):
            VenueDeclarations.of(venue)

    from ohlryn.application.live.orders import missing_credentials

    with pytest.raises(VenueDeclarationError):
        missing_credentials(type("Bad", (), {"REQUIRED_CREDENTIALS": "app_key"})(), {})
