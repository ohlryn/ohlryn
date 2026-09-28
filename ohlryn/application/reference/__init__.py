"""Refreshing reference performance for a bot Ohlryn itself deployed.

A reference is a historical simulation kept current for comparison, not a
live process -- ``ohlryn.reference`` owns the identity a reference is checked
against; this package owns producing one: deciding whether a refresh is due,
and running it (with checkpoint resume and a weekly full-rebuild parity
audit). ``ohlryn reference refresh`` runs it for one bot; deploy schedules that
command per bot, from the bot's own release (``ohlryn.application.live.rollout``).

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
    "ReferenceExecution",
    "ReferenceRefreshContext",
    "ReferenceRefreshPlan",
    "ReferenceRefreshResult",
    "assess_reference_producer",
    "audit_due",
    "build_reference_producers",
    "calculate_trade_mdd",
    "checkpoint_path",
    "equity_curve_points",
    "execute_reference",
    "plan_reference_refresh",
    "publish_generation",
    "reference_cadence_slot",
    "refresh_bot",
]
