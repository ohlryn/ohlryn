"""Which fills on the account the operator made outside Ohlryn, and are theirs.

The account is shared. A fill no Ohlryn order explains is one of three things:
the operator's own order placed in the venue's app or through its API, the
venue closing a position itself (liquidation, auto-deleveraging, delisting
settlement), or a fill this run has not heard about yet. Only the first is the
operator's holding, and only it is booked to the manual owner without asking.
The venue's own closes stay an unexplained difference: nobody chose them, and
reading one as the operator's would hide exactly the event that most needs an
operator to look.

How a venue marks its own orders comes from its documentation:

- Binance futures: a liquidation order's client id begins ``autoclose-`` and
  its type is ``LIQUIDATION``; auto-deleveraging is ``adl_autoclose``; a
  delisting or delivery settlement begins ``settlement_autoclose-``.
- Bybit V5: ``createType`` ``CreateByLiq`` and ``CreateByTakeOver_PassThrough``
  (liquidation), ``CreateByAdl_PassThrough`` (auto-deleveraging),
  ``CreateBySettle`` (delisting) and ``CreateByAdminClosing``.
"""

from __future__ import annotations

from ohlryn.live import ExchangeOrder

#: Client id prefixes a venue gives the orders it places itself.
VENUE_CLIENT_ID_PREFIXES = ("autoclose-", "adl_autoclose", "settlement_autoclose-")

#: ``ExchangeOrder.created_by`` values that name the venue as the order's author.
VENUE_CREATED_BY = frozenset(
    {
        "LIQUIDATION",
        "CreateByLiq",
        "CreateByTakeOver_PassThrough",
        "CreateByAdl_PassThrough",
        "CreateBySettle",
        "CreateByAdminClosing",
    }
)

#: Prefixes of every client id an Ohlryn run generates (``_order_identity``).
_OHLRYN_PREFIXES = ("oh1_", "ohg_")

#: The client id a fill placed outside Ohlryn is booked under: the venue's own
#: order id, which is what makes booking the same fill twice impossible.
EXTERNAL_CLIENT_ID_PREFIX = "external:"


def placed_by_ohlryn(client_order_id: str) -> bool:
    """Whether a client id is one an Ohlryn run generated -- this run or another.

    The compact ids carry a fixed prefix; the identities before them spelled
    ``strategy:symbol:...``, which no venue app generates.
    """

    return client_order_id.startswith(_OHLRYN_PREFIXES) or ":" in client_order_id


def placed_by_the_venue(order: ExchangeOrder) -> bool:
    """Whether the venue placed this order itself: a liquidation, ADL, settlement."""

    return (
        order.client_order_id.startswith(VENUE_CLIENT_ID_PREFIXES)
        or order.created_by in VENUE_CREATED_BY
    )


def external_client_id(order_id: str) -> str:
    return EXTERNAL_CLIENT_ID_PREFIX + order_id


__all__ = [
    "EXTERNAL_CLIENT_ID_PREFIX",
    "VENUE_CLIENT_ID_PREFIXES",
    "VENUE_CREATED_BY",
    "external_client_id",
    "placed_by_ohlryn",
    "placed_by_the_venue",
]
