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


def test_verbose_keeps_each_step_and_its_time_and_quiet_does_not():
    steps = (Step("first", ("true",)), Step("second", ("true",)))
    quiet, verbose = io.StringIO(), io.StringIO()
    for stream, wanted in ((quiet, False), (verbose, True)):
        progress = DeployProgress(steps, stream=stream, tty=False, verbose=wanted)
        progress.step(0, "first")
        progress.step_done(1, "first", 0.71)
        progress.finish()
    assert "    1/2 first · 0.7s" in verbose.getvalue()
    assert "first · 0.7s" not in quiet.getvalue()


def test_a_failure_puts_cause_effect_and_next_step_on_their_own_lines():
    steps = (Step("first", ("true",)), Step("second", ("true",)))
    output = io.StringIO()
    progress = DeployProgress(steps, stream=output, tty=False)
    progress.step(1, "second")
    progress.fail(
        2,
        "second",
        "config: /srv/release/payload/bot.json\nrefused: strategy changed",
        impact="unchanged; it still runs candidate aaaaaaaaaaaa",
        next_steps=("fix the cause above, then run deploy apply again",),
    )
    assert output.getvalue().splitlines()[-5:] == [
        "Failed in [1/1] Apply candidate at step 2/2: second",
        "  Cause: config: /srv/release/payload/bot.json",
        "         refused: strategy changed",
        "  Running bot: unchanged; it still runs candidate aaaaaaaaaaaa",
        "  Next: fix the cause above, then run deploy apply again",
    ]
