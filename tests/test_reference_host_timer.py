"""Rendering and step order for the reference-refresh systemd timer.

Nothing here reaches a network, the same discipline `test_deploy_rollout.py`/
`test_remote_materialize.py` already follow: these are tests about the plan
(what gets rendered, what order the steps run in), not about running one.

An earlier version of this timer rendered an ExecStart line naming flags
(`--managed-root`/`--reference-root`) that `refresh-host` had already stopped
accepting by the time it shipped -- every scheduled run failed in argparse,
silently, before `notify` was ever reached. Nothing here caught it, because
nothing fed the rendered line to the real parser; `test_service_unit_...`
below now does exactly that, and it is the one guard that would have failed.
"""

from __future__ import annotations

import shlex
from pathlib import PurePosixPath

import pytest

from ohlryn.application.live.deploy import ServerSettings
from ohlryn.application.reference.host_timer import (
    SERVICE_NAME,
    TIMER_NAME,
    build_install_timer_plan,
    build_uninstall_timer_plan,
    default_lock_path,
    render_service_unit,
    render_timer_unit,
)
from ohlryn.cli import build_parser

_MANAGED_ROOT = PurePosixPath("/srv/ohlryn/runtime")
_ROOT = PurePosixPath("/srv/ohlryn")

_SERVER = ServerSettings(
    name="server1",
    host="ops@10.0.1.20",
    release_root=None,
    service_user="ohlryn",
    executable="ohlryn",
    managed_root=_MANAGED_ROOT,
    reference_root=PurePosixPath("/srv/ohlryn/reference"),
)


def _exec_start(unit_text: str) -> list[str]:
    line = next(line for line in unit_text.splitlines() if line.startswith("ExecStart="))
    return shlex.split(line.removeprefix("ExecStart="))


def test_default_lock_path_is_derived_from_the_managed_root() -> None:
    assert default_lock_path(_MANAGED_ROOT) == PurePosixPath("/srv/ohlryn/runtime/reference.lock")


def test_service_unit_names_only_root_and_the_real_parser_accepts_it() -> None:
    """The regression this whole file exists to catch: an ExecStart naming a
    flag ``refresh-host`` doesn't accept fails at argparse time, silently, on
    every scheduled run -- so this feeds the rendered line to the actual
    parser rather than just asserting on its text."""

    unit = render_service_unit(_SERVER, root=_ROOT)

    assert "Type=oneshot" in unit
    assert "User=ohlryn" in unit
    assert "reference refresh-host" in unit
    assert "--managed-root" not in unit
    assert "--reference-root" not in unit
    assert f"--root {shlex.quote(_ROOT.as_posix())}" in unit

    argv = _exec_start(unit)
    assert argv[0] == "/usr/bin/env"
    assert argv[1] == "ohlryn"
    args = build_parser().parse_args(argv[2:])
    assert args.func.__name__ == "run_reference_refresh_host_command"
    assert args.root == PurePosixPath("/srv/ohlryn")


def test_service_unit_omits_user_when_the_server_names_none() -> None:
    server = ServerSettings(
        name="server1",
        host="ops@10.0.1.20",
        release_root=None,
        service_user=None,
        executable="ohlryn",
        managed_root=_MANAGED_ROOT,
        reference_root=PurePosixPath("/srv/ohlryn/reference"),
    )

    unit = render_service_unit(server, root=_ROOT)

    assert "User=" not in unit


def test_timer_unit_contains_the_requested_interval() -> None:
    unit = render_timer_unit(interval_minutes=10)

    assert "OnUnitActiveSec=10min" in unit
    assert "OnBootSec=10min" in unit
    assert f"Unit={SERVICE_NAME}" in unit


def test_timer_unit_refuses_a_non_positive_interval() -> None:
    with pytest.raises(ValueError, match="positive"):
        render_timer_unit(interval_minutes=0)


def test_install_plan_ships_both_units_before_installing_either() -> None:
    plan = build_install_timer_plan(_SERVER, managed_root=_MANAGED_ROOT)
    labels = [step.label for step in plan.steps]

    assert labels.index(f"stage {SERVICE_NAME}") < labels.index(f"install {SERVICE_NAME}")
    assert labels.index(f"install {SERVICE_NAME}") < labels.index(f"stage {TIMER_NAME}")
    assert labels.index(f"stage {TIMER_NAME}") < labels.index(f"install {TIMER_NAME}")
    assert labels.index(f"install {TIMER_NAME}") < labels.index("reload the service manager")
    assert labels[-3] == "enable the timer"
    assert labels[-2] == "restart the timer"
    assert labels[-1] == "verify the timer is active"


def test_install_plan_enables_and_restarts_the_timer_not_the_service() -> None:
    plan = build_install_timer_plan(_SERVER, managed_root=_MANAGED_ROOT)
    enable_step = next(step for step in plan.steps if step.label == "enable the timer")
    restart_step = next(step for step in plan.steps if step.label == "restart the timer")

    for step in (enable_step, restart_step):
        assert TIMER_NAME in step.argv[-1]
        assert SERVICE_NAME not in step.argv[-1]


def test_install_plan_uses_the_requested_interval() -> None:
    plan = build_install_timer_plan(_SERVER, managed_root=_MANAGED_ROOT, interval_minutes=30)

    assert "OnUnitActiveSec=30min" in plan.timer_unit_text


def test_uninstall_plan_stops_before_disabling_before_removing() -> None:
    steps = build_uninstall_timer_plan(_SERVER)
    labels = [step.label for step in steps]

    assert labels.index("stop the timer") < labels.index("disable the timer")
    assert labels.index("disable the timer") < labels.index("remove the unit files")
    remove_step = steps[labels.index("remove the unit files")]
    assert TIMER_NAME in remove_step.argv[-1]
    assert SERVICE_NAME in remove_step.argv[-1]


def test_uninstall_plan_tolerates_a_timer_that_was_never_installed() -> None:
    """Stopping/disabling a unit systemd has never heard of exits non-zero --
    uninstalling something not installed must still be a no-op success, not a
    refusal at step one."""

    steps = build_uninstall_timer_plan(_SERVER)
    stop_step = next(step for step in steps if step.label == "stop the timer")
    disable_step = next(step for step in steps if step.label == "disable the timer")

    assert stop_step.argv[-1].rstrip().endswith("|| true")
    assert disable_step.argv[-1].rstrip().endswith("|| true")
