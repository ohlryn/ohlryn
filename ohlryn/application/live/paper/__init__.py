"""Paper trading: a live run whose orders fill in a book this process keeps.

See :mod:`ohlryn.application.live.paper._venue` for what the book models and
what it does not.
"""

from ohlryn.application.live.paper._venue import PaperExchange

__all__ = ["PaperExchange"]
