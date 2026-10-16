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


def _receipt(*warnings: dict) -> dict:
    """The shape of the 2026-10-16 redacted_7a6a475244eadee5 receipt, trimmed to five steps."""

    return {
        "completed_steps": [
            {"index": 4, "label": "materialize the capsule", "seconds": 3.32},
            {"index": 13, "label": "assemble the new release without running it", "seconds": 8.01},
            {
                "index": 28,
                "label": "arm safety-control if this runtime was never armed",
                "seconds": 4.16,
            },
            {"index": 29, "label": "restart the bot on the new release", "seconds": 5.84},
            {"index": 30, "label": "verify the bot finishes starting", "seconds": 14.88},
        ],
        "startup_warnings": list(warnings),
    }


def _plan(*, reapply: bool = False):
    from types import SimpleNamespace

    return SimpleNamespace(
        bot="redacted_7a6a475244eadee5", reapply=reapply, candidate_digest="0f665c8b1e65" + "0" * 52, release=""
    )


def test_a_finished_deploy_sums_up_what_changed_how_it_started_and_where_time_went():
    from ohlryn.application.live.deploy_progress import deploy_summary_lines

    lines = deploy_summary_lines(
        _plan(),
        _receipt({"kind": "other", "line": "[WARNING] rate limit reached (8/8), sleeping 1.00s"}),
        previous_candidate="b0a6a276558a" + "0" * 52,
        elapsed="56s",
        way_back="go back to the previous candidate with: ohlryn rollback --to b0a6a276558a",
    )

    assert lines == [
        "Deployment complete: redacted_7a6a475244eadee5 b0a6a276558a -> 0f665c8b1e65 · 56s",
        "  Bot: finished starting on the new release and stayed up 10s",
        "  Startup warnings: 1, listed above (Other warnings and errors: 1)",
        "  Slowest steps:",
        "    14.9s  verify the bot finishes starting",
        "     8.0s  assemble the new release without running it",
        "     5.8s  restart the bot on the new release",
        "  To undo: go back to the previous candidate with: ohlryn rollback --to b0a6a276558a",
    ]


def test_a_first_deploy_and_a_reapply_say_what_they_were():
    from ohlryn.application.live.deploy_progress import deploy_summary_lines

    first = deploy_summary_lines(
        _plan(), _receipt(), previous_candidate=None, elapsed="1m 02s", way_back="stop it"
    )
    assert (
        first[0] == "Deployment complete: redacted_7a6a475244eadee5 (first deployment) -> 0f665c8b1e65 · 1m 02s"
    )
    assert first[2] == "  Startup warnings: none"

    again = deploy_summary_lines(
        _plan(reapply=True), _receipt(), previous_candidate=None, elapsed="9s", way_back="unit"
    )
    assert again[:2] == [
        "Reapplied: redacted_7a6a475244eadee5 -> 0f665c8b1e65 (registry unchanged) · 9s",
        "  Bot: restarted on its active release and stayed up 10s",
    ]


def test_startup_warnings_are_listed_by_kind_with_the_two_that_explain_a_stuck_account_first():
    from ohlryn.application.live.deploy_progress import startup_warning_lines

    assert startup_warning_lines(
        [
            {"kind": "other", "line": "c"},
            {"kind": "position_disagreement", "line": "b"},
            {"kind": "unowned_venue_orders", "line": "a"},
        ]
    ) == [
        "Startup warnings (3):",
        "  Venue orders this run does not own:",
        "    a",
        "  Ledger and venue disagree:",
        "    b",
        "  Other warnings and errors:",
        "    c",
    ]
    assert startup_warning_lines([]) == ["Startup warnings: none"]


def test_the_summary_claims_a_started_bot_only_when_the_startup_check_ran():
    from ohlryn.application.live.deploy_progress import deploy_summary_lines

    receipt = _receipt()
    receipt["completed_steps"] = receipt["completed_steps"][:-1]
    lines = deploy_summary_lines(
        _plan(), receipt, previous_candidate=None, elapsed="1s", way_back="stop it"
    )
    assert lines[1] == "  Bot: start not checked by this plan"
