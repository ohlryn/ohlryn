"""What a venue declares about itself, read the same way every time.

Ten declarations, and they are not all the same kind of thing -- which is why
what happens downstream of each one differs:

- **A constraint**, which produces a refusal. `MAX_ACCOUNT_LEVERAGE` is the
  venue's own ceiling, `MARGIN_SUPPORTED` says whether the account has a margin
  mode at all, `SHORT_SELLING_SUPPORTED` whether it may sell what it does not
  hold, `INSTRUMENT_ID_GRAMMAR` what a configured instrument id must look like
  there -- a perpetual's pair or a share's ticker. Declaring one is declaring
  that some run, order or binding must be turned away.
- **A facility**, which changes what this framework does rather than forbidding
  anything. `CLIENT_ORDER_ID_SUPPORTED` decides whether an identifier is sent;
  `INSTRUMENT_CATALOG_SUPPORTED` whether a dynamic universe has a source;
  `MARKET_ORDERS_SUPPORTED` whether a portfolio strategy that sends its
  rebalance at market can run here, or must declare it as limits.
- **A construction requirement**: `REQUIRED_CREDENTIALS` names the keywords a
  resolver must supply, before there is a venue to constrain, and
  `MARKET_DATA_CREDENTIALS` the ones a connector built for the public market
  alone is built with.

**Where each is enforced differs on purpose**, and the declarations say why on
themselves; what did not differ on purpose is *how the declaration gets read*,
and that had drifted into three idioms:

    getattr(type(venue), NAME, True)   # class only, and defaults to permissive
    type(venue).NAME                   # class only, and raises when absent
    venue.NAME                         # wherever it is

Four of the six therefore answered differently depending on where a connector
happened to put the declaration, and the two on the order path answered the
*permissive* way: a venue declaring `SHORT_SELLING_SUPPORTED = False` in
`__init__` had its shorts sent. `ClassVar` is the stated contract, but nothing
enforces it on a duck-typed connector -- and `getattr(type(...), ..., True)`
exists precisely because connectors need not subclass.

So this module owns the reading, and callers ask a question instead of knowing
an idiom. A declaration is read from wherever it is, checked for the type it
claims, and a malformed one is refused rather than quietly becoming the
permissive default.

Deliberately not here: `account_fingerprint`. That is identity rather than
capability, it is instance-level by nature, and folding it in would make this
type mean two things.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from ohlryn.live.instruments import LINEAR_PERPETUAL_ID, InstrumentIdGrammar


class VenueDeclarationError(TypeError):
    """A venue declared something that means nothing.

    A `TypeError` so that it reads as what it is, and its own type so a caller
    can catch *this* without also catching a `TypeError` raised from inside a
    connector's own property. Those are different faults: one is a value this
    module can describe, the other is a connector crash whose traceback is the
    only evidence of where it came from.
    """


def declared(venue: object, name: str, default: Any) -> Any:
    """One declaration, from wherever the venue put it.

    `getattr(venue, name, default)` alone cannot tell "nothing declares this"
    from "something declares it and raised", and the one it gets wrong silently
    returns the default -- which for these is the permissive answer. So the
    `AttributeError` is caught and then asked why.
    """

    if not _declares(venue, name):
        # Asked before reading, not after. Reading first would consult a
        # catch-all `__getattr__` -- a `Mock`, or a connector registered
        # virtually rather than subclassed -- and take whatever it invented as
        # a declaration. Asking first means only something the venue really
        # wrote is read.
        return default
    # Declared, so read it: a property, a slot and a dataclass field all resolve
    # here, and an `AttributeError` from *inside* one is a broken venue rather
    # than an absent declaration, so it is left to escape.
    return getattr(venue, name)


def _declares(venue: object, name: str) -> bool:
    """Whether the venue really wrote this down, as opposed to answering for it."""

    return hasattr(type(venue), name) or name in getattr(venue, "__dict__", {})


def _boolean(venue: object, name: str, default: bool) -> bool:
    value = declared(venue, name, default)
    if type(value) is not bool:
        raise VenueDeclarationError(
            f"{type(venue).__name__}.{name} must be a bool, not {type(value).__name__}"
        )
    return value


@dataclass(frozen=True, slots=True)
class VenueDeclarations:
    """Everything one venue declares about itself, read once.

    **One record for three kinds of thing, on purpose.** What is shared is not
    their meaning -- a ceiling, a facility and a construction requirement have
    nothing in common downstream -- it is how the declaration is *found* on a
    venue, which is the part that had drifted into three idioms and answered
    differently depending on where a connector wrote it.

    Splitting them by kind would buy the names and nothing else: no caller asks
    for a group. Every consumer reads exactly one field, and the one that reads
    two reads one of each kind. A grouping nobody consumes is decoration, and
    three types whose construction is identical are three shallow types.

    **Read at construction, not per use** -- while a run is composed, and
    carried on `LiveComposition` from there. A coordinator is told rather than
    asking again, because the venue it holds may be the read-only view. Never on
    a tick and never per order.

    `REQUIRED_CREDENTIALS` is the exception, and deliberately: the credential
    check runs before a delegate is returned, and building the whole record
    there would make it fail on an unrelated malformed declaration. It reads its
    one name through `declared` and is carried here for completeness, so that
    every declaration on the contract has a field and none can be added without
    one.

    That is safe because these are `ClassVar`s. A declaration that changed while
    a run was going would mean the run had been sizing orders against a ceiling
    that no longer held, and no caller is written to survive that.
    """

    #: What a resolver must supply before there is a venue at all. Checked
    #: against a built one anyway, because a connector taking `**kwargs` will
    #: accept a profile that named none of them.
    required_credentials: tuple[str, ...]
    #: What a connector reading only the public market is built with: nothing
    #: on a venue whose quotes are unsigned.
    market_data_credentials: tuple[str, ...]

    #: Facilities -- these change what this framework does, and forbid nothing.
    instrument_catalog_supported: bool
    client_order_id_supported: bool
    #: Whether the venue holds a conditional order -- a stop-market, a
    #: take-profit-market -- on its own book. Where it cannot, a ``venue``
    #: placement is carried out by the engine watching the price instead.
    conditional_orders_supported: bool
    #: Whether the venue takes a market order. Where it does not, a portfolio
    #: strategy runs only if it declares its rebalance as limits
    #: (``execution = LimitLadder(...)``); one sent at market is refused.
    market_orders_supported: bool

    #: Constraints -- each one is some run, order or binding being turned away.
    max_account_leverage: int | float | None
    margin_supported: bool
    short_selling_supported: bool
    #: How a configured instrument id must be spelled on this venue; a run whose
    #: ids are in another grammar is refused at start.
    instrument_id_grammar: InstrumentIdGrammar

    @classmethod
    def of(cls, venue: object) -> VenueDeclarations:
        credentials = credential_names(venue, "REQUIRED_CREDENTIALS")
        ceiling = declared(venue, "MAX_ACCOUNT_LEVERAGE", None)
        if ceiling is not None and (
            type(ceiling) not in (int, float) or not math.isfinite(ceiling) or ceiling < 1
        ):
            # A float is out of contract -- the annotation says `int | None` --
            # but it worked, because every consumer of this ends up comparing
            # floats (`_account_leverage_ceiling` still calls `float()` on it).
            # Refusing it would turn a connector that ran yesterday into a
            # startup failure, which is not what this validation is for: it is
            # here to catch a value that means nothing, like `"1"`, `0` or
            # `True`. `type(...) not in (int, float)` keeps `True` out, since
            # `bool` is a subclass rather than one of these.
            raise VenueDeclarationError(
                f"{type(venue).__name__}.MAX_ACCOUNT_LEVERAGE must be None or a number "
                "of at least 1"
            )
        grammar = declared(venue, "INSTRUMENT_ID_GRAMMAR", LINEAR_PERPETUAL_ID)
        if not isinstance(grammar, InstrumentIdGrammar):
            raise VenueDeclarationError(
                f"{type(venue).__name__}.INSTRUMENT_ID_GRAMMAR must be an InstrumentIdGrammar"
            )
        return cls(
            required_credentials=credentials,
            market_data_credentials=credential_names(venue, "MARKET_DATA_CREDENTIALS"),
            instrument_catalog_supported=_boolean(venue, "INSTRUMENT_CATALOG_SUPPORTED", False),
            max_account_leverage=ceiling,
            margin_supported=_boolean(venue, "MARGIN_SUPPORTED", True),
            short_selling_supported=_boolean(venue, "SHORT_SELLING_SUPPORTED", True),
            client_order_id_supported=_boolean(venue, "CLIENT_ORDER_ID_SUPPORTED", True),
            conditional_orders_supported=_boolean(venue, "CONDITIONAL_ORDERS_SUPPORTED", True),
            market_orders_supported=_boolean(venue, "MARKET_ORDERS_SUPPORTED", True),
            instrument_id_grammar=grammar,
        )


def credential_names(venue: object, name: str) -> tuple[str, ...]:
    """A declared tuple of credential keywords, refused when it is anything else."""

    names = declared(venue, name, ())
    if not isinstance(names, tuple) or not all(type(item) is str for item in names):
        raise VenueDeclarationError(f"{type(venue).__name__}.{name} must be a tuple of strings")
    return names


__all__ = ["VenueDeclarationError", "VenueDeclarations", "credential_names", "declared"]
