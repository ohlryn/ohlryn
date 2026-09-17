"""The read routes the bundled Web UI asks for, served from inside the live process.

Not a public API. These shapes answer one consumer -- the dashboard this
project ships -- and say what a screen needs to draw rather than what the run
is: `is_running`, `position_side`, `unrealized_pnl_pct` and `sl_exited` are
that screen's vocabulary, not the engine's. The engine's own contract is
`ohlryn.server.__all__`, and nothing here is in it. Kept apart so that changing
a field this screen reads is changing a screen, not a published promise.
"""

from ohlryn.server.console.router import create_router

__all__ = ["create_router"]
