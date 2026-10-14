"""Drive a live application by hand, the way its queue would, for checks with a fake clock.

The run has no periodic tick: the queue runs what is due. A check that wants
"one turn of everything" -- order deadlines, the safety latch, every strategy
asked and what it answered sent -- asks for one here, with the coordinator,
safety repository and context it built itself.
"""

from __future__ import annotations

from datetime import datetime


async def tick(app, coordinator, safety, context, now: datetime, *, portfolio_only=None) -> None:
    """One turn: reconcile what is due, converge on the latch, decide, submit."""

    app._coordinator = coordinator
    app._safety = safety
    app._live_context = context
    if getattr(app._composition.gate, "orders_enabled", False) and callable(
        getattr(coordinator, "tick", None)
    ):
        await app._run_coordinator(now, ())
    await app._converge_safety(coordinator, safety)
    await app._decide(
        list(app._composition.strategies), "candle", now, portfolio_only=portfolio_only
    )


__all__ = ["tick"]


async def audit(app, coordinator, safety, context):
    """One account audit, as the audit timer would run it."""

    app._coordinator = coordinator
    app._safety = safety
    app._live_context = context
    return await app._audit(getattr(context, "now", app._clock.now()))


async def wait_for_fills(app, coordinator, safety, context, delay: float) -> None:
    """Run whatever the queue has for up to ``delay`` seconds: a fill's protection, a resume."""

    import asyncio

    app._coordinator = coordinator
    app._safety = safety
    app._live_context = context
    loop = asyncio.get_running_loop()
    deadline = loop.time() + delay
    while not app._stopping.is_set() and loop.time() < deadline:
        if await app._scheduler.run_due(app._clock.now()) == 0:
            await asyncio.sleep(0.005)
