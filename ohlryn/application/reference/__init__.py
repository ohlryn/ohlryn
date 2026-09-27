"""Refreshing reference performance for a bot Ohlryn itself deployed.

A reference is a historical simulation kept current for comparison, not a
live process -- ``ohlryn.reference`` owns the identity a reference is checked
against; this package owns producing one: deciding whether a refresh is due,
running it (with checkpoint resume and a weekly full-rebuild parity audit),
and a host-level loop that reads which candidate is active from
``ohlryn.deployment.registry`` rather than guessing from a running process.

Ported from Vector's ``scripts/native_reference.py`` and
``scripts/reference_checkpoint.py``. See each module's own docstring for
exactly what changed in the port.
"""

from ohlryn.application.reference.checkpoint import (
    ReferenceExecution,
    audit_due,
    checkpoint_path,
    execute_reference,
    publish_generation,
)
from ohlryn.application.reference.host_service import (
    DueBot,
    due_bots,
    host_lock,
    run_host_reference_refresh,
)
from ohlryn.application.reference.producer import (
    ReferenceRefreshContext,
    ReferenceRefreshPlan,
    ReferenceRefreshResult,
    assess_reference_producer,
    build_reference_producers,
    plan_reference_refresh,
    reference_cadence_slot,
    refresh_bot,
)
from ohlryn.application.reference.report_projection import (
    calculate_trade_mdd,
    equity_curve_points,
)

__all__ = [
    "DueBot",
    "ReferenceExecution",
    "ReferenceRefreshContext",
    "ReferenceRefreshPlan",
    "ReferenceRefreshResult",
    "assess_reference_producer",
    "audit_due",
    "build_reference_producers",
    "calculate_trade_mdd",
    "checkpoint_path",
    "due_bots",
    "equity_curve_points",
    "execute_reference",
    "host_lock",
    "plan_reference_refresh",
    "publish_generation",
    "reference_cadence_slot",
    "refresh_bot",
    "run_host_reference_refresh",
]
