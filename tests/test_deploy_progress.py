"""Operator-facing deployment progress keeps completed phases visible."""

import io
import re

from ohlryn.application.live.deploy_progress import DeployProgress
from ohlryn.application.live.rollout import Step


def test_tty_keeps_four_finished_phases_and_erases_active_step():
    steps = (
        Step("prepare the server root", ("true",)),
        Step("assemble the new release without running it", ("true",)),
        Step("activate the candidate for demo", ("true",)),
        Step("install the unit", ("true",)),
        Step("restart the bot on the new release", ("true",)),
        Step("verify it is running", ("true",)),
    )
    output = io.StringIO()
    progress = DeployProgress(steps, stream=output, tty=True)
    for index, step in enumerate(steps):
        progress.step(index, step.label)
    progress.finish()
    text = output.getvalue()
    assert "\r\x1b[2K" in text
    assert "[1/4] Ship release Done" in text
    assert "[2/4] Check and activate Done" in text
    assert "[3/4] Install services Done" in text
    assert "[4/4] Restart and verify Done" in text
    assert re.search(r"\[4/4\] Restart and verify Done · 2 steps · \d+s\n$", text)


def test_non_tty_only_reports_phase_boundaries():
    steps = (Step("first", ("true",)), Step("second", ("true",)))
    output = io.StringIO()
    progress = DeployProgress(steps, stream=output, tty=False)
    for index, step in enumerate(steps):
        progress.step(index, step.label)
    progress.finish()
    lines = output.getvalue().splitlines()
    assert lines[0] == "[1/1] Apply candidate Running"
    assert re.fullmatch(r"\[1/1\] Apply candidate Done · 2 steps · \d+s", lines[1])
    assert len(lines) == 2
