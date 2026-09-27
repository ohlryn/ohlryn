"""Schedule ``ohlryn reference refresh-host`` with a systemd timer.

``host_service.run_host_reference_refresh`` (and the ``ohlryn reference
refresh-host`` command that calls it) does the actual work and is already
safe to invoke by hand or from any scheduler. What was missing is a way to
put it on a schedule at all: this module renders one ``.service`` unit (runs
the refresh once) and one ``.timer`` unit (fires it periodically), ships them
to the target host over ssh and installs them -- the same "render unit text,
stage it, install it" shape ``rollout.py`` already uses for a bot's own
service unit, reused here for a host-scoped pair instead of a per-bot one.

Fixed names rather than configurable: there is one reference-refresh loop per
host (``host_service`` already walks every bot the registry names), so unlike
a bot's unit there is no name to collide with -- one host never needs two of
these.
"""

from __future__ import annotations

import shlex
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import PurePosixPath

from ohlryn.application.live.deploy import ServerSettings
from ohlryn.application.live.rollout import UNIT_DIRECTORY, Step

SERVICE_NAME = "ohlryn-reference.service"
TIMER_NAME = "ohlryn-reference.timer"


def _remote(server: ServerSettings, *argv: str) -> tuple[str, ...]:
    return ("ssh", server.host, shlex.join(argv))


def _sudo(server: ServerSettings, *argv: str) -> tuple[str, ...]:
    return ("ssh", server.host, f"sudo -n {shlex.join(argv)}")


def _sudo_tolerant(server: ServerSettings, *argv: str) -> tuple[str, ...]:
    """Like ``_sudo``, but a non-zero exit (the unit is not loaded at all) is
    not a failure -- for ``uninstall``'s ``stop``/``disable`` steps, which
    must succeed as a no-op against a timer that was never installed."""

    return ("ssh", server.host, f"sudo -n {shlex.join(argv)} || true")


_SERVICE_TEMPLATE = """\
[Unit]
Description=Ohlryn reference refresh
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
{user}ExecStart=/usr/bin/env {executable} reference refresh-host --root {root}
"""

_TIMER_TEMPLATE = """\
[Unit]
Description=Periodic Ohlryn reference refresh

[Timer]
OnBootSec={interval_minutes}min
OnUnitActiveSec={interval_minutes}min
Unit={service_name}

[Install]
WantedBy=timers.target
"""


@dataclass(frozen=True, slots=True)
class TimerInstallPlan:
    """What installing the reference-refresh timer will do, in order."""

    server: str
    service_unit_text: str
    timer_unit_text: str
    steps: tuple[Step, ...]


def default_lock_path(managed_root: PurePosixPath) -> PurePosixPath:
    """Where the refresh loop's own concurrency lock lives, derived from the
    managed root alone so no separate flag is needed to keep it consistent
    across an install and every later manual invocation."""

    return managed_root / "reference.lock"


def render_service_unit(server: ServerSettings, *, root: PurePosixPath) -> str:
    """The oneshot unit ``ohlryn-reference.timer`` fires on schedule.

    Runs the operator-installed ``ohlryn`` on this host (``server.executable``),
    not any one bot's materialized release: ``run_host_reference_refresh``
    already re-executes each due bot through its OWN release internally, so
    the top-level invocation only needs ``ohlryn`` importable at all, not any
    particular release. Passes only ``--root`` -- ``refresh-host`` derives
    ``managed_root``/``reference_root``/the shared ``data_root``/the lock path
    from it identically to how a manifest's own ``root`` derives them, so
    nothing here can drift out of step with that command's own flags the way a
    duplicated set of paths already has once.

    ``User=`` matches ``server.service_user`` the same way ``rollout.py``'s
    own unit rendering does -- with no ``User=`` line, systemd runs this as
    root, which would also make the shared ``notify`` CLI look for its config
    under root's home rather than the operator's.
    """

    return _SERVICE_TEMPLATE.format(
        user="" if server.service_user is None else f"User={server.service_user}\n",
        executable=shlex.quote(server.executable),
        root=shlex.quote(root.as_posix()),
    )


def render_timer_unit(*, interval_minutes: int) -> str:
    if interval_minutes <= 0:
        raise ValueError("interval must be a positive number of minutes")
    return _TIMER_TEMPLATE.format(interval_minutes=interval_minutes, service_name=SERVICE_NAME)


def build_install_timer_plan(
    server: ServerSettings, *, managed_root: PurePosixPath, interval_minutes: int = 15
) -> TimerInstallPlan:
    """Render both units and the steps that ship, install and start them.

    Takes ``managed_root`` (what ``ServerSettings`` already carries, derived
    from one manifest ``root``) rather than ``root`` itself, but the rendered
    service unit only ever names ``root`` (``managed_root.parent`` -- always
    true, since ``_read_server`` derives ``managed_root`` as exactly
    ``root / "runtime"``) -- ``refresh-host`` itself re-derives
    ``reference_root``/the shared ``data_root``/the lock path from that alone,
    the same as a manifest does, so nothing here can name a path that command
    no longer accepts.

    Idempotent rather than refusing a competing install: unlike a bot's own
    unit (which a live trading process is running, and which
    ``_preserve_unit`` backs up before overwriting so a bad rollout can be
    reverted by hand), this unit and timer hold no state of their own --
    reinstalling with a new interval or root is exactly "update the schedule",
    not something that needs a manual escape hatch first. ``restart`` (not
    just ``enable --now``, a no-op against a timer that is already active)
    is what actually guarantees an already-running timer picks up a changed
    interval.
    """

    service_unit_text = render_service_unit(server, root=managed_root.parent)
    timer_unit_text = render_timer_unit(interval_minutes=interval_minutes)
    steps = (
        *_stage_and_install(server, SERVICE_NAME, service_unit_text),
        *_stage_and_install(server, TIMER_NAME, timer_unit_text),
        Step("reload the service manager", _sudo(server, "systemctl", "daemon-reload")),
        Step("enable the timer", _sudo(server, "systemctl", "enable", TIMER_NAME)),
        Step("restart the timer", _sudo(server, "systemctl", "restart", TIMER_NAME)),
        Step("verify the timer is active", _remote(server, "systemctl", "is-active", TIMER_NAME)),
    )
    return TimerInstallPlan(
        server=server.name,
        service_unit_text=service_unit_text,
        timer_unit_text=timer_unit_text,
        steps=steps,
    )


def build_uninstall_timer_plan(server: ServerSettings) -> tuple[Step, ...]:
    """Stop and remove both units, in the order that leaves nothing dangling
    if it is interrupted partway: stop the schedule before disabling it, and
    disable before deleting the files systemd would otherwise still hold
    a reference to.

    Idempotent: uninstalling a timer that was never installed (or already
    removed) is a no-op, not a refusal -- ``stop``/``disable`` on a unit
    systemd doesn't know about exit non-zero, so both are wrapped to tolerate
    that specific case rather than aborting the plan at step one.
    """

    return (
        Step(
            "stop the timer",
            _sudo_tolerant(server, "systemctl", "stop", TIMER_NAME),
        ),
        Step(
            "disable the timer",
            _sudo_tolerant(server, "systemctl", "disable", TIMER_NAME),
        ),
        Step(
            "remove the unit files",
            _sudo(
                server,
                "rm",
                "-f",
                "--",
                (UNIT_DIRECTORY / TIMER_NAME).as_posix(),
                (UNIT_DIRECTORY / SERVICE_NAME).as_posix(),
            ),
        ),
        Step("reload the service manager", _sudo(server, "systemctl", "daemon-reload")),
    )


def _stage_and_install(server: ServerSettings, unit_name: str, unit_text: str) -> Iterator[Step]:
    staged = PurePosixPath("/tmp") / unit_name
    yield Step(
        f"stage {unit_name}",
        ("ssh", server.host, f"cat > {shlex.quote(staged.as_posix())}"),
    )
    yield Step(
        f"install {unit_name}",
        _sudo(
            server,
            "install",
            "-m",
            "0644",
            "--",
            staged.as_posix(),
            (UNIT_DIRECTORY / unit_name).as_posix(),
        ),
    )


__all__ = [
    "SERVICE_NAME",
    "TIMER_NAME",
    "TimerInstallPlan",
    "build_install_timer_plan",
    "build_uninstall_timer_plan",
    "default_lock_path",
    "render_service_unit",
    "render_timer_unit",
]
