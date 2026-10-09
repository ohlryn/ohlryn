"""Cooperative cancellation and observation of a CLI acquisition job.

Library calls outside a job keep their existing behavior. Archive workers
inherit the calling job's scope explicitly; no worker writes terminal output.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from dataclasses import dataclass
from threading import Event
from typing import Any


class AcquisitionCancelled(Exception):
    """Stop a job without treating cancellation as missing market data."""


@dataclass(frozen=True)
class AcquisitionControl:
    cancelled: Event
    observe: Callable[[str, str], None]


_CONTROL: ContextVar[AcquisitionControl | None] = ContextVar("acquisition_control", default=None)


@contextmanager
def acquisition_scope(control: AcquisitionControl) -> Iterator[None]:
    token = _CONTROL.set(control)
    try:
        check_cancelled()
        yield
    finally:
        _CONTROL.reset(token)


def check_cancelled() -> None:
    control = _CONTROL.get()
    if control is not None and control.cancelled.is_set():
        raise AcquisitionCancelled("download cancelled")


def is_controlled() -> bool:
    return _CONTROL.get() is not None


def observe(phase: str, detail: str = "") -> None:
    check_cancelled()
    control = _CONTROL.get()
    if control is not None:
        control.observe(phase, detail)
    check_cancelled()


def worker_output(message: str, *, error: bool) -> bool:
    control = _CONTROL.get()
    if control is None:
        return False
    # Printing a final diagnostic must still work after cancellation.
    control.observe("stderr" if error else "stdout", message)
    return True


def pause(seconds: float, sleep: Callable[[float], Any] = time.sleep) -> None:
    control = _CONTROL.get()
    if control is None or sleep is not time.sleep:
        sleep(seconds)
    elif control.cancelled.wait(max(0.0, seconds)):
        check_cancelled()
    check_cancelled()


def inherit_scope(function: Callable[..., Any]) -> Callable[..., Any]:
    context = copy_context()

    def call(*args: Any, **kwargs: Any) -> Any:
        def run() -> Any:
            check_cancelled()
            return function(*args, **kwargs)

        return context.copy().run(run)

    return call
