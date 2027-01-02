"""Command line entrypoint for Ohlryn."""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import importlib
import io
import json
import logging
import os
import re
import shlex
import sys
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any

from ohlryn import __version__
from ohlryn.backtest.report_render import BACKTEST_RENDERER, DEFAULT_RENDERER, renderer_names

#: What a run that was never written to a store is called in its own report.
#: `ReportSourceIdentity.unpublished` carries empty fingerprints beside it, so
#: nothing can mistake it for a published run.
UNPUBLISHED_RUN_ID = "unpublished"
DEPLOY_ENV = "OHLRYN_DEPLOY"


_DEPLOY_HELP = (
    "The deploy manifest (default: $OHLRYN_DEPLOY, else the project's deploy.toml "
    "beside ohlryn.toml, else ~/.config/ohlryn/deploy.toml)."
)


class DeployManifestAmbiguous(Exception):
    """Two deploy manifests could be meant and nothing names one."""


def _default_deploy_path(start: Path | None = None) -> Path:
    """The deploy manifest a command reads when ``--deploy`` does not name one.

    ``OHLRYN_DEPLOY`` names it outright. Otherwise, inside a project -- below the
    nearest ``ohlryn.toml`` -- it is the ``deploy.toml`` beside that file, which
    ``ohlryn init`` writes, like every other project setting; elsewhere it is the
    operator's ``~/.config/ohlryn/deploy.toml``. A project that has its own while
    the operator's also exists names neither: a deploy must not pick one of two
    servers' worth of bots by the folder it was typed in.
    """

    if DEPLOY_ENV in os.environ:
        return Path(os.environ[DEPLOY_ENV])
    operator = Path.home() / ".config" / "ohlryn" / "deploy.toml"
    here = (start or Path.cwd()).resolve()
    for directory in (here, *here.parents):
        if not (directory / "ohlryn.toml").is_file():
            continue
        project = directory / "deploy.toml"
        if not project.is_file():
            break
        if operator.is_file() and not operator.samefile(project):
            raise DeployManifestAmbiguous(
                f"both {project} and {operator} are deploy manifests; "
                f"name one with --deploy or {DEPLOY_ENV}"
            )
        return project
    return operator


if TYPE_CHECKING:  # pragma: no cover - import shape, not behaviour
    from collections.abc import Callable, Iterable

    from ohlryn.application.live.candidate_progress import CandidateProgress
    from ohlryn.application.live.deploy import BotDeployment, ServerSettings
    from ohlryn.application.live.rollout import DeployPlan, StartupWarning
    from ohlryn.application.live.runner import AttachedService, LiveApplication
    from ohlryn.application.live.running_bot import BotComparison

# What a run opens before it can read a single candle. `doctor` answers for the
# installation, so it has to name the same set the engine reaches for: a check
# that only imports `ohlryn` reports an installation healthy that dies on its
# first run.
_RUNTIME_IMPORTS: tuple[tuple[str, str], ...] = (
    ("pandas", "candle frames and the strategy callback view"),
    ("numpy", "numeric kernels"),
    ("pandas_market_calendars", "exchange trading-calendar profiles"),
    ("pyarrow", "feather and parquet candle files"),
)


def _candidate_backend(value: str) -> str:
    """``build-candidate --engine`` once named an engine source; point there."""

    if value.startswith("git+"):
        raise argparse.ArgumentTypeError(
            f"{value!r} is an engine source; use --engine-source for git+URL@COMMIT"
        )
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ohlryn",
        description="Develop, backtest and run trading strategies.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    subcommands = parser.add_subparsers(dest="command", metavar="COMMAND")
    command_help: dict[str, str] = {}

    def add_command(name: str, *, help: str, **kwargs: Any) -> argparse.ArgumentParser:
        command_help[name] = help
        return subcommands.add_parser(name, **kwargs)

    init = add_command("init", help="Create a project with a sample strategy and configuration.")
    init.add_argument("path", type=Path, help="New project directory; must not already exist.")
    init.set_defaults(func=run_init_command)

    doctor = add_command(
        "doctor",
        help="Check your installation or a backtest configuration.",
        description=(
            "Without a config this answers for the installation. With one it "
            "answers the question a run is about to ask anyway -- does this "
            "config resolve, do its strategies load and pass the capability "
            "preflight, and is every candle file where the config says it is -- "
            "and stops before executing anything."
        ),
    )
    doctor.add_argument(
        "--config",
        type=Path,
        help="Check this run's config, strategies and candle files without running it.",
    )
    doctor.add_argument(
        "--data",
        type=Path,
        help="Override the candle and FX data directory for this check.",
    )
    doctor.set_defaults(func=run_doctor)

    backtest = add_command(
        "backtest",
        help="Test strategies on historical prices and save the results.",
        description=(
            "The config states the run: its account, costs, instruments, calendar, "
            "strategies, and where its candles and strategy sources live. The "
            "options below only override where those inputs are read from and "
            "where the artifact is written, so the same config reproduces the "
            "same run wherever it is checked out."
        ),
    )
    backtest_config = backtest.add_mutually_exclusive_group(required=True)
    backtest_config.add_argument(
        "config_path",
        type=Path,
        nargs="?",
        metavar="CONFIG",
        help="Config to run, such as configs/my-strategy.jsonc.",
    )
    backtest_config.add_argument(
        "--config",
        type=Path,
        nargs="+",
        action="extend",
        metavar="PATH",
        help=(
            "Use instead of CONFIG to run several candle configs in one shared "
            "account; repeat or pass several paths. A single path also works."
        ),
    )
    backtest.add_argument(
        "--strategy",
        dest="strategy_ids",
        nargs="+",
        action="extend",
        metavar="ID",
        help="Run only these strategy IDs from the config; repeat or pass several IDs at once.",
    )
    backtest.add_argument(
        "--engine",
        default="python",
        help="Execution backend: python (default) or an installed provider name.",
    )
    backtest.add_argument(
        "--data",
        type=Path,
        help="Override the data directory. A project with ohlryn.toml uses its own by default.",
    )
    backtest.add_argument(
        "--workspace",
        type=Path,
        help="Override the strategy source directory the config declares.",
    )
    backtest.add_argument(
        "--output",
        type=Path,
        help=(
            "Root the run artifact is published under. Defaults to "
            "<ohlryn.toml paths.root>/runs when set, otherwise ./runs."
        ),
    )
    backtest.add_argument("--run-id", help="Name this run. Generated when unstated.")
    backtest.add_argument(
        "--created-at", help="Artifact timestamp as ISO-8601 UTC. Defaults to now."
    )
    backtest.add_argument(
        "--report",
        action="store_true",
        help="Open the completed artifact in a local browser report; Ctrl-C closes the session.",
    )
    backtest.add_argument(
        "--renderer",
        default=None,
        choices=renderer_names(),
        help=(
            "How the finished run is drawn. "
            f"Defaults to {BACKTEST_RENDERER} for a candle backtest -- summary, "
            "statistical checks, year table, per-instrument and per-strategy tables "
            f"and the month grid -- and to {DEFAULT_RENDERER} for an allocation run."
        ),
    )
    backtest.add_argument(
        "--plain",
        action="store_true",
        help="Print the report without colors. Colors are also off when output is not a terminal.",
    )
    backtest.add_argument(
        "--no-report",
        action="store_true",
        help="Publish the artifact without printing the summary.",
    )
    backtest.set_defaults(func=run_backtest_command)

    wfa = add_command(
        "wfa",
        help="Tune settings and test them on later periods.",
        description=(
            "Walk-forward analysis tunes strategy settings on a past period and tests "
            "the chosen settings on the following period, then repeats. The command "
            "reads the search settings from a matching .research.json beside the "
            "strategy config."
        ),
    )
    wfa.add_argument("--config", type=Path, required=True, help="Strategy configuration file.")
    wfa.add_argument(
        "--engine",
        choices=("python", "rust"),
        required=True,
        help="Execution engine; rust requires an installed native batch provider.",
    )
    wfa.add_argument("--data", type=Path, help="Override the existing candle data directory.")
    wfa.add_argument("--workspace", type=Path, help="Override the strategy source directory.")
    wfa.add_argument(
        "--results", type=Path, help="Results JSON; defaults to experiments/<stem>_grid_wfa.json."
    )
    wfa.add_argument("--force", action="store_true", help="Run every window again.")
    wfa.set_defaults(func=run_wfa_command)

    report = add_command(
        "report",
        help="Read the results of a saved backtest.",
        description=(
            "Artifacts are the canonical raw record; a report is a query over one. "
            "Every metric set registered in this package is available here, and "
            "each metric answers with its own availability, so a number this run "
            "cannot support is named rather than reported as zero."
        ),
    )
    report.add_argument(
        "artifact",
        type=Path,
        nargs="?",
        help="Directory one run was published to. Not needed with --list.",
    )
    report.add_argument(
        "--definition",
        help="Metric set to build. Defaults to every registered set.",
    )
    report.add_argument(
        "--list",
        action="store_true",
        help="List the registered metric sets and exit.",
    )
    report.add_argument("--open", action="store_true", help="Open the local interactive viewer.")
    report.add_argument(
        "--workspace",
        type=Path,
        help="Opt in to verified original-source indicator analysis for legacy runs.",
    )
    report.add_argument(
        "--data",
        type=Path,
        help="Original candle input root for verified price charts with --open.",
    )
    report.add_argument(
        "--no-browser", action="store_true", help="Serve --open without launching a browser."
    )
    report.set_defaults(func=run_report_command)
    live = add_command(
        "live",
        help="Check, run or control a paper or live trading bot.",
        description=(
            "A live process is stated by one config: which external strategies "
            "it drives, which account profile it binds, where its durable state "
            "lives, and whether order writes are opened at all. They are closed "
            "unless the config, this command and a release lock all say "
            "otherwise, so the default run cannot reach an order endpoint."
        ),
    )
    live_commands = live.add_subparsers(dest="live_command")
    live.set_defaults(func=lambda args: _print_help(live))

    live_doctor = live_commands.add_parser(
        "doctor",
        help="Assemble a live config and stop, without a network or an order.",
        description=(
            "Answers the questions a live process asks in its first second -- "
            "does this config resolve, do its plugins import, does the account "
            "profile's environment binding exist, is the release lock this "
            "engine's, and is the order gate open -- and stops before opening "
            "anything. Credential values are never printed."
        ),
    )
    live_run = live_commands.add_parser(
        "run",
        help="Run the live process one config states.",
        description=(
            "Assembles the run, acquires the runtime directory, recovers the "
            "last checkpoint, and serves every strategy's candle closes, lead "
            "windows, prices and fills until it is asked to stop. Order writes stay structurally "
            "unreachable unless the config states runtime.orders 'enabled' "
            "and every strategy still matches the backtest run that verified it. "
            "A venue that states paper in place of credentials passes the same "
            "check and fills every order in the run's own book instead of at the venue."
        ),
    )
    for command in (live_doctor, live_run):
        # Not required: a deploy manifest names the documents instead, and one
        # of the two ways has to be chosen rather than both being half-given.
        command.add_argument("--config", type=Path)
        command.add_argument(
            "--deploy",
            type=Path,
            help=(
                "Read this bot's documents, serving and log level from a deploy "
                "manifest instead of naming them. Use with --bot."
            ),
        )
        command.add_argument(
            "--bot",
            help="Which bot in the deploy manifest to act on.",
        )
        command.add_argument(
            "--live",
            type=Path,
            help=(
                "Read venue and runtime from this live config instead of --config, "
                "so one verified strategy document serves several accounts."
            ),
        )
        command.add_argument(
            "--runtime-dir",
            type=Path,
            help="Override the runtime directory the config declares.",
        )
        command.add_argument(
            "--workspace",
            type=Path,
            help="Override the plugin workspace the config declares.",
        )
    live_doctor.set_defaults(func=run_live_doctor_command)
    live_run.add_argument(
        "--log-level",
        default="INFO",
        help=(
            "Level for this run's own log, written to the runtime directory and "
            "to stderr. Diagnostic, not a deployment setting (default: INFO)."
        ),
    )
    # A deployed unit runs one sealed document with no manifest beside it, so
    # the monitor it serves is stated here -- all four together, or none.
    live_run.add_argument("--serve-id", help="Bot id the monitor answers for.")
    live_run.add_argument("--serve-host", help="Address the monitor listens on.")
    live_run.add_argument("--serve-port", type=int, help="Port the monitor listens on.")
    live_run.add_argument(
        "--allow-origin",
        help="Comma-separated browser origins the monitor accepts.",
    )
    live_run.add_argument(
        "--rounds",
        type=int,
        help=(
            "Decide the latest closed candle this many times, running everything due in "
            "between, then stop: a smoke run. Runs until stopped when unstated."
        ),
    )
    live_run.set_defaults(func=run_live_run_command)

    live_allocation = live_commands.add_parser(
        "allocation-dry-run",
        help="Plan one account's rebalance against the live venue, submitting nothing.",
        description=(
            "Reads a live account -- cash, holdings, resting orders -- runs the "
            "allocation strategy this document names over daily candles, and "
            "reports the integer orders a rebalance would ask for. It is a live "
            "read rather than a backtest: it prices the account as it is now. "
            "No order path is opened at any point."
        ),
    )
    live_allocation.add_argument(
        "--config",
        required=True,
        type=Path,
        help="The allocation document stating credentials, strategy and limits.",
    )
    live_allocation.set_defaults(func=run_allocation_dry_run_command)

    live_submit = live_commands.add_parser(
        "allocation-submit",
        help="Submit the orders one confirmed allocation plan asked for.",
        description=(
            "Plans exactly as the dry-run does, then submits -- but only if the "
            "plan it computes still matches the intent hash you confirmed. That "
            "hash digests the account and the policy the plan was built from, so "
            "a mismatch means the account moved and the plan you read no longer "
            "applies. Submission stops at the first order that does not land."
        ),
    )
    live_submit.add_argument(
        "--config",
        required=True,
        type=Path,
        help="The same document the dry-run takes, plus plan.limit_offset_pct.",
    )
    live_submit.add_argument(
        "--confirm",
        required=True,
        metavar="INTENT_HASH",
        help="The intent hash printed by the dry-run you are acting on.",
    )
    live_submit.set_defaults(func=run_allocation_submit_command)

    live_safety = live_commands.add_parser(
        "safety",
        help="Inspect or change the local runtime entry-permission latch.",
        description=(
            "Safety-control is a local durable latch, separate from economic risk policy. "
            "It can halt new exposure without stopping reconciliation, exits, or observation."
        ),
    )
    safety_commands = live_safety.add_subparsers(dest="safety_command")
    live_safety.set_defaults(func=lambda args: _print_help(live_safety))

    safety_status = safety_commands.add_parser("status", help="Show the effective safety state.")
    safety_halt = safety_commands.add_parser(
        "halt", help="Latch an entry halt with a public reason."
    )
    safety_rearm = safety_commands.add_parser(
        "re-arm", help="Arm entries only for the exact current incident id."
    )
    for command in (safety_status, safety_halt, safety_rearm):
        command.add_argument("--config", type=Path, required=True)
        command.add_argument(
            "--live",
            type=Path,
            help="Read the runtime directory from this live config instead of --config.",
        )
        command.set_defaults(func=run_live_safety_command)
    safety_halt.add_argument(
        "--reason",
        required=True,
        help="Public-safe operator reason; observation and status expose it verbatim.",
    )
    safety_rearm.add_argument("--incident-id", required=True)

    deploy = add_command(
        "deploy",
        help="Plan, apply or inspect a bot deployment.",
        description=(
            "Use 'plan' for read-only inspection. Use 'apply --candidate DIGEST' "
            "to deploy a verified candidate after confirmation. Use 'status' at any later time "
            "to check that the bot is up, runs its candidate, has not restarted by itself and "
            "logged no errors: it exits 0 when all hold, 1 on a problem and 2 when something "
            "could not be verified. Use 'cleanup-preview' to see "
            "what the bot's next deploy would remove from the server."
        ),
    )
    deploy.add_argument(
        "deploy_action",
        nargs="?",
        choices=("plan", "apply", "status", "history", "cleanup-preview", "remove-check-runtime"),
        help=(
            "Choose read-only planning, deployment, a read-only check of the deployed bot, "
            "remote registry history, a read-only "
            "look at what the next deploy would remove, or removal of the runtimes earlier "
            "builds installed on the server only to check them (a preview without --yes)."
        ),
    )
    deploy.add_argument("--deploy", dest="manifest", type=Path, help=_DEPLOY_HELP)
    deploy.add_argument("--bot", help="Bot to deploy, or optional history filter.")
    deploy.add_argument(
        "--candidate",
        help=(
            "Select an already verified candidate digest; required for apply. For status, "
            "the candidate the bot should run (default: the registered one)."
        ),
    )
    deploy.add_argument(
        "--since",
        help=(
            "For status: count automatic restarts and error lines from this UTC time on "
            "(ISO 8601 ending in Z). Default: errors since the current process started and "
            "automatic restarts since the bot was last started by hand or by a deploy."
        ),
    )
    deploy.add_argument(
        "--show-commands", action="store_true", help="Show every command in the plan."
    )
    deploy.add_argument(
        "--verbose",
        action="store_true",
        help="Show full candidate metrics and changed fields in plan or apply.",
    )
    deploy.add_argument(
        "--receipt-dir",
        type=Path,
        help=(
            "Directory for JSON plan and deployment receipts. "
            "Defaults to <OHLRYN_ROOT>/deploy-records."
        ),
    )
    deploy.add_argument(
        "--yes",
        action="store_true",
        help="Skip the apply confirmation prompt; does not select an action.",
    )
    deploy.add_argument(
        "--strict",
        action="store_true",
        help=(
            "Exit 3 from apply when the restarted bot logged any WARNING or ERROR while it "
            "started. Without it those lines are printed under 'Startup warnings' and kept "
            "in the receipt, and apply still exits 0. Either way the new release is "
            "already running; nothing is rolled back."
        ),
    )
    deploy.add_argument(
        "--restart",
        action="store_true",
        help="Restart the bot from apply even when it already runs the same content.",
    )
    deploy.add_argument(
        "--start",
        action="store_true",
        help="Let apply start a stopped bot; without it apply refuses.",
    )
    deploy.add_argument(
        "--remove-strategies",
        action="store_true",
        help=(
            "Let apply drop strategies the bot runs that the new settings do not name, "
            "or that cannot be read; without it apply refuses."
        ),
    )
    deploy.add_argument(
        "--json",
        action="store_true",
        help=(
            "Print plan or status as one JSON object: what changed, whether the bot runs, "
            "and why apply would refuse or what status found. Plan requires --candidate."
        ),
    )
    deploy.set_defaults(func=run_deploy_dispatch_command, deploy_parser=deploy)

    rollback = add_command(
        "rollback",
        help="Switch a deployed bot back to a saved version.",
        description=(
            "Ships nothing: the target already has the retained release "
            "materialized from when it was first activated. Re-checks it "
            "with live doctor, swaps the release registry's active pointer, "
            "and re-points/restarts the systemd unit. Requires no local "
            "capsule or candidate files -- everything is read live from the "
            "target over ssh. Prints the plan and does nothing unless --yes "
            "is given."
        ),
    )
    rollback.add_argument("--deploy", dest="manifest", type=Path, help=_DEPLOY_HELP)
    rollback.add_argument("--bot", required=True)
    rollback.add_argument(
        "--to",
        required=True,
        help="A retained candidate's digest, or an unambiguous prefix of one.",
    )
    rollback.add_argument(
        "--show-commands", action="store_true", help="Show every command in the plan."
    )
    rollback.add_argument(
        "--receipt-dir",
        type=Path,
        help=(
            "Directory for JSON plan and deployment receipts. "
            "Defaults to <OHLRYN_ROOT>/deploy-records."
        ),
    )
    rollback.add_argument(
        "--yes",
        action="store_true",
        help="Run the plan. Without this the plan is printed and nothing happens.",
    )
    rollback.set_defaults(func=run_rollback_command)

    build_candidate = add_command(
        "build-candidate",
        help="Package a bot and check it before deployment.",
        description=(
            "Package the bot's strategies, settings and Ohlryn version for later "
            "deployment. By default it backtests the package, saves the checked "
            "version, and prints a result summary and identifiers. It reuses an "
            "identical, already checked package. With backtest = false under "
            "[candidate] in the deployment file, it checks that the strategies "
            "load on the local data. The command leaves the running bot as it is."
        ),
    )
    build_candidate.add_argument("--deploy", dest="manifest", type=Path, help=_DEPLOY_HELP)
    build_candidate.add_argument("--bot", required=True)
    build_candidate.add_argument(
        "--verbose", action="store_true", help="Show per-series and child check details."
    )
    build_candidate.add_argument(
        "--engine",
        type=_candidate_backend,
        choices=("python", "rust"),
        default="python",
        help=(
            "Backend of the verifying local backtest, as for backtest and wfa: "
            "python (default) or rust, the provider installed beside this CLI. "
            "A missing provider is refused, never replaced by python."
        ),
    )
    build_candidate.add_argument(
        "--engine-source",
        metavar="git+URL@COMMIT",
        help="Use an exact git+URL@40-character-commit instead of the installed CLI source.",
    )
    build_candidate.set_defaults(func=run_build_candidate_command)

    candidate_data = add_command(
        "candidate-data",
        help="Prepare and record the market data a deployment will use.",
    )
    candidate_data.add_argument("--config", type=Path, required=True)
    candidate_data.add_argument("--data", type=Path, required=True)
    candidate_data.add_argument("--snapshot", type=Path)
    candidate_data.add_argument("--no-download", action="store_true")
    candidate_data.add_argument(
        "--universe-membership",
        type=Path,
        help="JSON of each selector-only strategy's members, as resolved where it was built.",
    )
    candidate_data.set_defaults(func=run_candidate_data_command)

    candidate_resume = add_command(
        "candidate-resume-check",
        help="Check that resuming a strategy matches running it from the start.",
    )
    candidate_resume.add_argument("--config", type=Path, required=True)
    candidate_resume.add_argument("--data", type=Path, required=True)
    candidate_resume.set_defaults(func=run_candidate_resume_check_command)

    candidate_setup = add_command(
        "candidate-setup-check",
        help="Check that strategies load with the deployment data.",
    )
    candidate_setup.add_argument("--config", type=Path, required=True)
    candidate_setup.add_argument("--data", type=Path, required=True)
    candidate_setup.set_defaults(func=run_candidate_setup_check_command)

    prune_candidates = add_command(
        "prune-candidates",
        help="Remove large backtest files from unused deployment versions.",
        description=(
            "From the local Ohlryn candidate store, deletes "
            "the full raw run artifact (trades/equity/costs) for any "
            "published candidate that no local deployment ref or remote registry "
            "keeps active, pending, or retained. Each candidate's small summary is "
            "kept regardless -- only the heavy artifact is removed. Also removes "
            "the releases and environments under the store's verify-runtime that "
            "no kept candidate's local run used. Explicit only: nothing in this "
            "codebase runs this automatically."
        ),
    )
    prune_candidates.add_argument("--deploy", dest="manifest", type=Path, help=_DEPLOY_HELP)
    prune_candidates.set_defaults(func=run_prune_candidates_command)

    reference = add_command(
        "reference",
        help="Update or adopt a deployed bot's reference backtest.",
    )
    reference_commands = reference.add_subparsers(dest="reference_command", required=True)
    refresh_reference = reference_commands.add_parser(
        "refresh",
        help="Refresh one bot's reference record once.",
        description=(
            "Runs the reference backtest for every strategy in one bot document and "
            "writes the results under <root>/reference/<bot>, reading market data "
            "from <root>/data. Deploy installs a timer that runs this from the bot's "
            "own release. Every strategy's outcome is logged to stderr; the exit "
            "status is 1 when any strategy failed."
        ),
    )
    from ohlryn.application.root import SERVER_DEFAULT_ROOT

    refresh_reference.add_argument("--config", type=Path, required=True, help="The bot document.")
    refresh_reference.add_argument(
        "--bot",
        required=True,
        help="The bot's runtime id: its reference directory and the id its monitor serves.",
    )
    refresh_reference.add_argument(
        "--root",
        type=Path,
        help=f"Overrides OHLRYN_ROOT (server default {SERVER_DEFAULT_ROOT}).",
    )
    refresh_reference.set_defaults(func=run_reference_refresh_command)
    adopt_reference = reference_commands.add_parser(
        "adopt",
        help="Write the vendor read a strategy's refresh refused, as it was shown.",
        description=(
            "A refresh that refuses a vendor read -- an adjusted close its own splits "
            "and dividends do not rebuild -- writes nothing and leaves "
            "<root>/reference/<bot>/<strategy>.attention.json saying what it refused "
            "and by how much. This is a person's word to take that read anyway: the "
            "next refresh asks the vendor at once and lets each refused symbol through "
            "up to the gap the record states, no further. Nothing is downloaded here."
        ),
    )
    adopt_reference.add_argument("--bot", required=True, help="The bot's runtime id.")
    adopt_reference.add_argument("--strategy", required=True, help="The strategy id.")
    adopt_reference.add_argument(
        "--root",
        type=Path,
        help=f"Overrides OHLRYN_ROOT (server default {SERVER_DEFAULT_ROOT}).",
    )
    adopt_reference.set_defaults(func=run_reference_adopt_command)

    provider = add_command(
        "provider",
        help="Set up or build Rust strategies for backtesting.",
    )
    provider_commands = provider.add_subparsers(dest="provider_command", required=True)
    provider_build = provider_commands.add_parser(
        "build",
        help="Build and install this project's Rust provider.",
        description=(
            "Reads [tool.ohlryn.provider] from the project's pyproject.toml, compiles "
            "the named strategy crate with ohlryn-provider into a wheel and installs it "
            "into this Python environment as the provider `--engine rust` selects."
        ),
    )
    provider_build.add_argument(
        "--project",
        type=Path,
        default=Path("."),
        help=(
            "The provider crate directory, or a project installing exactly one "
            "(default: the current directory)."
        ),
    )
    provider_build.add_argument(
        "--out", type=Path, help="Directory for the wheel (default: under the Cargo target)."
    )
    provider_build.add_argument(
        "--no-install", action="store_true", help="Build the wheel without installing it."
    )
    provider_build.set_defaults(func=run_provider_build_command)
    provider_init = provider_commands.add_parser(
        "init",
        help="Set up a provider crate folder in an existing repository.",
        description=(
            "Writes the crate folder's generated provider settings (and, for a folder "
            "without a crate, a Cargo.toml and starter strategies) and prints what the "
            "repository's pyproject.toml and Cargo workspace still need. `ohlryn init` "
            "does all of this for a new project."
        ),
    )
    provider_init.add_argument(
        "--project", type=Path, default=Path("."), help="The repository root (default: here)."
    )
    provider_init.add_argument(
        "--crate",
        help=(
            "The crate folder, relative to the root (default: ohlryn.toml [paths] rust, "
            "else crates/strategies)."
        ),
    )
    provider_init.add_argument(
        "--name", help="The provider's name (default: the repository's [project] name)."
    )
    provider_init.set_defaults(func=run_provider_init_command)

    data_command = add_command("data", help="Inspect the files in a market data directory.")
    data_commands = data_command.add_subparsers(dest="data_command", required=True)
    legacy = data_commands.add_parser(
        "legacy",
        help="Report what of the older stocks/ and macro/ layouts the source layers took over.",
        description=(
            "Say, per file of the older stocks/ and macro/ layouts, whether a source layer "
            "now holds every date it holds (covered), whether a newer macro file is read "
            "instead (shadowed), whether it still fills some date (in-use), or whether no "
            "Ohlryn reader opens it (unread). Nothing is changed: other configs, bots built "
            "from an older engine and other tools may read the same root."
        ),
    )
    legacy.add_argument("--data", type=Path, help="Data root (default: OHLRYN_ROOT/data).")
    legacy.set_defaults(func=run_data_legacy_command)

    universe_metadata = add_command(
        "download-universe-metadata",
        help="Save Binance instrument classifications for historical tests.",
    )
    universe_metadata.add_argument(
        "--data", type=Path, help="Data root (default: OHLRYN_ROOT/data)."
    )
    universe_metadata.add_argument("--venue", default="binance", help="Local source directory.")
    metadata_input = universe_metadata.add_mutually_exclusive_group()
    metadata_input.add_argument(
        "--input", type=Path, help="Import a preserved raw exchangeInfo JSON offline."
    )
    metadata_input.add_argument(
        "--announcements",
        type=Path,
        help="Import an offline historical Binance announcement assessment manifest.",
    )
    universe_metadata.set_defaults(func=run_universe_metadata_command)

    download = add_command(
        "download",
        help="Download market data for a backtest.",
        description=(
            "Downloads exchange candles, US equity history and macro series into the "
            "same layout the backtest loader opens, so a run needs no further "
            "conversion. Existing files "
            "are merged with rather than replaced, and only candles whose "
            "interval has closed are stored. Download dependencies are included "
            "in a normal Ohlryn install."
        ),
    )
    download.add_argument(
        "--config",
        "-c",
        type=Path,
        nargs="+",
        action="extend",
        help="Read instruments, candle timeframes, source, dates and funding from configs.",
    )
    members = download.add_mutually_exclusive_group()
    members.add_argument(
        "--all", action="store_true", help="Download Binance's historical symbol universe."
    )
    download.add_argument(
        "--market-type",
        choices=["spot", "perpetual"],
        help="Market for --all (default: perpetual, or inferred from config).",
    )
    download.add_argument(
        "--quote", help="Quote currency for --all (default: USDT, or inferred from config)."
    )
    download.add_argument(
        "--funding",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Download actual funding events (config cost switch by default).",
    )
    members.add_argument(
        "--pair",
        nargs="+",
        metavar="PAIR",
        help=(
            "Pairs to acquire. BTC/USDT is spot, BTC/USDT:USDT is a USD-margined future. An "
            "equity vendor reads tickers (SPY), fred series codes (UNRATE, or CODE:CADENCE)."
        ),
    )
    download.add_argument(
        "--timeframe",
        nargs="+",
        metavar="TIMEFRAME",
        help="Candle timeframes, such as 1h 4h 1d.",
    )
    download.add_argument(
        "--start",
        help="First day to acquire, as YYYY-MM-DD or an ISO-8601 UTC timestamp ending in Z.",
    )
    download.add_argument(
        "--end",
        help="Last instant to acquire. Defaults to now.",
    )
    download.add_argument(
        "--data",
        type=Path,
        help="Candle directory to write into. Defaults to <OHLRYN_ROOT>/data.",
    )
    download.add_argument(
        "--source",
        default=None,
        choices=sorted([*_DOWNLOADERS, *_EQUITY_SOURCES, _MACRO_SOURCE]),
        help=(
            "Source to read from. Defaults to binance. eodhd reads US equities (--pair SPY), "
            "massive their dividends and splits, and bars with --timeframe, and fred published "
            "macro series (--pair UNRATE T10Y2Y:1d). Their keys are read from EODHD_API_KEY, "
            "MASSIVE_API_KEY or FRED_API_KEY, or ~/.config/ohlryn/.env."
        ),
    )
    download.add_argument(
        "--full",
        action="store_true",
        help=(
            "Equity vendors and fred: fetch each symbol's or series' whole history again, "
            "not only what is new."
        ),
    )
    download.add_argument(
        "--venue",
        help=(
            "Directory name a run declares as its exchange. Defaults to the "
            "source's own name, which is what a run normally declares."
        ),
    )
    download.add_argument(
        "--jobs",
        type=int,
        default=4,
        help="Download jobs running at once (default: 4). Distinct from archive --concurrency.",
    )
    download.add_argument(
        "--concurrency",
        type=int,
        help="Archive files fetched at once per Binance job (default: 8). Separate from --jobs.",
    )
    download.add_argument(
        "--no-verify-checksums",
        action="store_true",
        help=(
            "Accept archives the published checksum cannot be read for. "
            "Corrupted or since-corrected files then reach the run unnoticed. "
            "Only meaningful for binance, the one source with an archive."
        ),
    )
    download.add_argument(
        "--no-instrument-metadata",
        action="store_true",
        help=(
            "Acquire only the candles. By default each pair's published price "
            "and quantity increments are recorded beside them, which costs one "
            "further request per pair. Nothing reads them yet."
        ),
    )
    download.add_argument(
        "--no-universe-metadata",
        action="store_true",
        help=(
            "Do not preserve Binance USDⓈ-M product classifications. By default a "
            "download with a Binance perpetual records the exchangeInfo it already "
            "read whenever it classifies a pair the stored history does not, so a "
            "selector-only strategy can resolve newly listed members offline."
        ),
    )
    download.set_defaults(func=run_download_command)

    command_groups = (
        ("Getting started", ("init", "doctor", "download", "backtest", "report")),
        ("Research and data", ("wfa", "data", "download-universe-metadata", "provider")),
        (
            "Bot operations (paper and live)",
            (
                "live",
                "build-candidate",
                "candidate-data",
                "candidate-setup-check",
                "candidate-resume-check",
                "deploy",
                "rollback",
                "reference",
                "prune-candidates",
            ),
        ),
    )
    width = max(map(len, command_help))
    parser.epilog = "\n\n".join(
        heading + "\n" + "\n".join(f"  {name:<{width}}  {command_help[name]}" for name in names)
        for heading, names in command_groups
    )
    parser.epilog += "\n\nRun ohlryn COMMAND --help for command options."

    return parser


def _print_help(parser: argparse.ArgumentParser) -> int:
    parser.print_help()
    return 0


def _live_boundary_errors() -> tuple[type[BaseException], ...]:
    """Every refusal a caller can cause while assembling or running live.

    `AccountInUse` is listed rather than made a `LiveApplicationError`: it is
    raised by `ohlryn.application.accounts`, which the allocation commands share
    and which therefore must not depend on the live package's error tree. The
    boundary is the place that already knows about both.
    """

    from ohlryn.application.accounts import AccountInUse
    from ohlryn.application.live.errors import LiveApplicationError
    from ohlryn.backtest._validation import SpecValidationError

    return (AccountInUse, LiveApplicationError, SpecValidationError)


def _report_manifest(path: Path) -> int:
    """Answer for a whole manifest: what it deploys, and where two bots collide.

    The one question a single bot cannot be asked. Two bots reading the same
    credentials both start and both believe they own the order book, and nothing
    else in the system is looking at two bots at once.
    """

    from ohlryn.application.live.deploy import check_deployments, load_deploy_manifest

    try:
        manifest = load_deploy_manifest(path)
    except _live_boundary_errors() as exc:
        print(f"live error: {exc}", file=sys.stderr)
        return 2
    print(f"manifest: {manifest.path}")
    for name in sorted(manifest.bots):
        bot = manifest.bots[name]
        where = "local" if bot.is_local else f"server {bot.server}"
        state = "" if bot.enabled else ", disabled"
        served = "no screen" if bot.serving is None else f"{bot.serving.host}:{bot.serving.port}"
        print(f"bot {name}: {where}, {served}{state}")
        print(f"  config {bot.config}")
        if bot.live is not None:
            print(f"  live {bot.live}")
    findings = check_deployments(manifest)
    for finding in findings:
        print(f"collision: {finding}")
    print("status: ok" if not findings else "status: error")
    return 0 if not findings else 1


@dataclass(frozen=True, slots=True)
class _LiveInputs:
    """What one live command acts on, however the caller chose to say it."""

    config: Path
    live: Path | None
    serving: object | None
    log_level: str | None


_SERVE_ARGUMENTS = ("serve_id", "serve_host", "serve_port", "allow_origin")


def _command_line_serving(args: argparse.Namespace) -> object | None:
    """The monitor a ``--config`` run serves, stated wholly on its command line.

    Authentication is the deploy manifest's fixed pair of environment names,
    so a deployed unit serves exactly what the manifest would have.
    """

    from ohlryn.application.live.deploy import ServingSettings
    from ohlryn.application.live.errors import LiveConfigError

    values = [getattr(args, name, None) for name in _SERVE_ARGUMENTS]
    if all(value is None for value in values):
        return None
    if any(value is None for value in values):
        raise LiveConfigError(
            "a monitor needs all of --serve-id, --serve-host, --serve-port and --allow-origin"
        )
    origins = tuple(part.strip() for part in args.allow_origin.split(",") if part.strip())
    if not origins:
        raise LiveConfigError("--allow-origin must name an origin")
    return ServingSettings(
        id=args.serve_id,
        host=args.serve_host,
        port=args.serve_port,
        allow_origins=origins,
        token_env=None,
        username_env="WEB_USERNAME",
        password_env="WEB_PASSWORD",
        operator_writes=False,
    )


def _live_inputs(args: argparse.Namespace) -> _LiveInputs:
    """Resolve --config/--live or --deploy/--bot into one set of inputs.

    One way or the other, never a mixture. A manifest that named the documents
    and a flag that named a different one would leave the reader of a unit file
    unable to tell which won, so the combination is refused rather than ordered.
    """

    from ohlryn.application.live.deploy import (
        check_deployments,
        load_deploy_manifest,
        read_deploy_environment,
    )
    from ohlryn.application.live.errors import LiveConfigError

    if args.deploy is None and args.bot is not None and args.config is None:
        try:
            args.deploy = _default_deploy_path()
        except DeployManifestAmbiguous as exc:
            raise LiveConfigError(str(exc)) from None
    if args.deploy is None:
        if args.bot is not None:
            raise LiveConfigError("--bot names a bot in a --deploy manifest; pass --deploy too")
        if args.config is None:
            raise LiveConfigError("name what to act on: --config, or --deploy with --bot")
        return _LiveInputs(
            config=args.config,
            live=args.live,
            serving=_command_line_serving(args),
            log_level=getattr(args, "log_level", None),
        )
    for flag, value in (("--config", args.config), ("--live", args.live)):
        if value is not None:
            raise LiveConfigError(f"--deploy already names the documents; drop {flag}")
    if any(getattr(args, name, None) is not None for name in _SERVE_ARGUMENTS):
        raise LiveConfigError("--deploy already names the monitor; drop the --serve flags")
    if args.bot is None:
        raise LiveConfigError("--deploy needs --bot to say which bot to act on")
    manifest = load_deploy_manifest(args.deploy)
    findings = check_deployments(manifest)
    if findings:
        raise LiveConfigError(findings[0])
    bot = manifest.bot(args.bot)
    if not bot.enabled:
        # Declared off rather than removed, which is how an operator keeps a
        # bot's settings while it is not running. Starting it anyway would make
        # that declaration mean nothing.
        raise LiveConfigError(f"bots.{bot.name} is declared enabled=false in {args.deploy}")
    from ohlryn.application.live.bot_document import assemble_bot_document, publish_bot_document

    if bot.is_local:
        server = None
        os.environ.update(read_deploy_environment(bot.environment_file))
    else:
        assert bot.server is not None  # noqa: S101 - parsed remote bots name a server
        server = manifest.server(bot.server)
    document = assemble_bot_document(bot, server=server)
    if bot.is_local:
        from ohlryn.application.root import resolve_ohlryn_root

        if resolve_ohlryn_root("local", anchor=bot.repository).project_storage:
            # This local document lives in persistent storage, outside the
            # checkout that owns its strategy plugins. Candidate documents
            # keep their relative workspace for portable release capsules.
            workspace = document["workspace"]
            workspace["path"] = str((bot.repository / workspace["path"]).resolve())
    publish_bot_document(bot.config, document)
    return _LiveInputs(
        config=bot.config,
        live=bot.live,
        serving=bot.serving,
        # The manifest's level is the deployment's own statement, so it is what
        # applies. The flag stays for the run somebody is watching by hand.
        log_level=getattr(args, "log_level", None) or bot.log_level,
    )


def run_allocation_dry_run_command(args: argparse.Namespace) -> int:
    """Read one account and print the rebalance it implies. Submits nothing."""

    import asyncio

    from ohlryn.application.allocation.document import (
        AllocationDocumentError,
        load_strategy,
        read_request,
    )
    from ohlryn.application.allocation.dry_run import execute, render

    _route_diagnostics_to_stderr()
    print(f"Ohlryn {__version__}")
    try:
        request = read_request(args.config)
        strategy = load_strategy(request)
    except AllocationDocumentError as exc:
        print(f"allocation error: {exc}", file=sys.stderr)
        return 2
    try:
        plan, snapshot, masked_account = asyncio.run(execute(request, strategy))
    except Exception as exc:  # noqa: BLE001 - the operator needs the sentence
        print(f"allocation error: {exc}", file=sys.stderr)
        return 1
    print(render(plan, snapshot, masked_account))
    return 0


def run_allocation_submit_command(args: argparse.Namespace) -> int:
    """Submit one confirmed allocation plan. This one places real orders."""

    import asyncio

    from ohlryn.application.allocation.document import (
        AllocationDocumentError,
        read_request,
    )
    from ohlryn.application.allocation.document import (
        load_strategy as load_allocation,
    )
    from ohlryn.application.allocation.submit import (
        AllocationSubmitError,
        AllocationSubmitStopped,
        execute,
        render,
    )

    _route_diagnostics_to_stderr()
    print(f"Ohlryn {__version__}")
    try:
        request = read_request(args.config)
        strategy = load_allocation(request)
    except AllocationDocumentError as exc:
        print(f"allocation error: {exc}", file=sys.stderr)
        return 2
    try:
        plan, masked_account, sent = asyncio.run(execute(request, strategy, confirm=args.confirm))
    except AllocationSubmitError as exc:
        # Nothing was sent. This is the arm that refuses before acting.
        print(f"allocation submit refused: {exc}", file=sys.stderr)
        return 2
    except AllocationSubmitStopped as exc:
        # Something was sent. The operator has to know exactly what.
        print(f"allocation submit stopped: {exc}", file=sys.stderr)
        for order in exc.sent:
            print(
                f"  already live: {order.side} {order.quantity} {order.symbol} "
                f"@ {order.limit_price} (venue order {order.venue_order_id})",
                file=sys.stderr,
            )
        print(f"  {exc.unsent} order(s) were not sent", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 - the operator needs the sentence
        # Neither of the two arms above: those say "nothing was sent" and
        # "here is exactly what was sent". This one cannot say either, so it
        # says that -- an operator who reads only the message would otherwise
        # not know to go and look.
        print(f"allocation submit error: {exc}", file=sys.stderr)
        print(
            "  whether any order reached the venue is unknown; read the account "
            "before running this again",
            file=sys.stderr,
        )
        return 1
    print(render(plan, masked_account, sent))
    return 0


def run_live_doctor_command(args: argparse.Namespace) -> int:
    """Assemble the live run this config states, report it, and stop."""

    from ohlryn.application.live.doctor import check_live_config

    _route_diagnostics_to_stderr()
    print(f"Ohlryn {__version__}")
    if args.deploy is not None and args.bot is None:
        return _report_manifest(args.deploy)
    try:
        inputs = _live_inputs(args)
    except _live_boundary_errors() as exc:
        print(f"live error: {exc}", file=sys.stderr)
        return 2
    if "OHLRYN_RUNTIME_CAPSULE_DIGEST" in os.environ:
        import ohlryn.server.app
        import ohlryn.server.deployment
        import ohlryn.server.service  # noqa: F401
    healthy, lines = check_live_config(
        inputs.config,
        live=inputs.live,
        runtime_directory=args.runtime_dir,
        workspace=args.workspace,
    )
    for line in lines:
        print(line)
    print("status: ok" if healthy else "status: error")
    return 0 if healthy else 1


def run_live_run_command(args: argparse.Namespace) -> int:
    """Run the live process this config states until it is asked to stop."""

    import asyncio

    from ohlryn.application.live.runner import run_live_application
    from ohlryn.application.root import OhlrynRootError

    # Narration starts here so a config that does not resolve is still heard.
    # Once the config is read the run installs its own logging over this, which
    # adds the file and removes the credentials.
    _route_diagnostics_to_stderr()
    try:
        inputs = _live_inputs(args)
        return asyncio.run(
            run_live_application(
                inputs.config,
                live=inputs.live,
                log_level=inputs.log_level,
                attach=_serving_attachment(inputs),
                runtime_directory=args.runtime_dir,
                workspace=args.workspace,
                rounds=args.rounds,
            )
        )
    except _live_boundary_errors() + (OhlrynRootError,) as exc:
        print(f"live error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:  # pragma: no cover - delivered by the terminal
        return 0


def _serving_attachment(
    inputs: _LiveInputs,
) -> Callable[[LiveApplication], Iterable[AttachedService]] | None:
    """The screen this run serves, or nothing if the deployment asks for none.

    Imported here rather than at module scope so that a `live run` without a
    manifest never pulls the server package -- and so that the trading command
    keeps working in an install where the transport's extras are absent.
    """

    if inputs.serving is None:
        return None
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.deploy import ServingSettings
    from ohlryn.server.deployment import serving_attachment

    assert isinstance(inputs.serving, ServingSettings)
    # Read once more so the transport is handed the same resolved paths the run
    # will use. Passing the manifest's own strings would let the screen answer
    # for a directory the document had moved.
    config = load_live_run_config(inputs.config, live=inputs.live)
    return serving_attachment(inputs.serving, config)


def run_live_safety_command(args: argparse.Namespace) -> int:
    """Read or change only the runtime directory resolved by one bot config."""

    import asyncio

    from ohlryn.application.live.bot_config import (
        load_bot_document,
        load_live_document,
        read_runtime,
        require_no_live_blocks,
    )
    from ohlryn.application.live.safety import LedgerSafetyRepository, SafetyStatus

    async def operate() -> SafetyStatus:
        if args.live is None:
            document = load_bot_document(args.config)
            root = args.config.parent.resolve()
        else:
            # The bot document is read even though nothing here needs a strategy:
            # it is what refuses a pair that states a live block twice. Without
            # it an operator could latch the directory one document names while
            # the run those same two files describe refuses to start at all.
            require_no_live_blocks(load_bot_document(args.config))
            document = load_live_document(args.live)
            root = args.live.parent.resolve()
        runtime = read_runtime(document, root, None)
        repository = LedgerSafetyRepository(runtime.directory)
        if args.safety_command == "status":
            return await repository.status()
        # A running bot is asked rather than written past: it latches the halt
        # and cancels the entry orders it has resting in the same moment. A
        # bot that is not running has nothing resting to converge on, and the
        # ledger is written directly, as before; it converges when it starts.
        through_api = _running_bot_api(runtime.directory, args.safety_command)
        if through_api is not None:
            from ohlryn.application.live.errors import LiveApplicationError

            before = await _safety_state_or_none(repository)
            try:
                return _safety_through_api(through_api, args)
            except LiveApplicationError as exc:
                # The bot may have carried the command out and only its answer
                # was lost -- a timed-out request, a receipt that could not be
                # read. The ledger says what the bot did; it is read before
                # anything is written or reported as failed, and compared with
                # what it said before the command, so a latch that was already
                # closed does not pass for this halt having landed.
                landed = await _already_landed(repository, args, before)
                if landed is not None:
                    print(
                        f"the running bot's answer could not be read ({exc}), but the ledger "
                        f"shows the {args.safety_command} landed",
                        file=sys.stderr,
                    )
                    return landed
                if args.safety_command != "halt":
                    raise
                # A halt is never refused for want of a channel: the latch is
                # written directly and the running bot converges on it at its
                # next internal sweep. A re-arm, which reopens exposure, is not.
                print(
                    f"the running bot could not be asked to halt ({exc}); the latch is "
                    "written directly and the running bot converges on it at its next "
                    "internal sweep (within 30s)",
                    file=sys.stderr,
                )
        if args.safety_command == "halt":
            return await repository.halt(
                trigger="manual",
                source="operator-cli",
                reason=args.reason,
            )
        if args.safety_command == "re-arm":
            return await repository.rearm(args.incident_id)
        raise AssertionError(f"unknown safety command: {args.safety_command}")

    try:
        status = asyncio.run(operate())
    except _live_boundary_errors() + (ValueError,) as exc:
        print(f"live safety error: {exc}", file=sys.stderr)
        return 2
    _print_safety_status(status)
    return 0


async def _safety_state_or_none(repository: Any) -> Any:
    try:
        return await repository.status()
    except Exception:
        return None


async def _already_landed(repository: Any, args: argparse.Namespace, before: Any) -> Any:
    """The ledger's safety state if it shows this command carried out since ``before``.

    A halt landed when the latch is closed now and was open before, or is
    closed under a new incident; a re-arm landed when exposure is allowed now
    and was not before. Read, never written: a command the bot did carry out
    is reported as what it is rather than written a second time or called a
    failure. A latch that was already closed, or already open, says nothing
    about this command, and ``None`` is answered.
    """

    status = await _safety_state_or_none(repository)
    if status is None or before is None:
        return None
    if args.safety_command == "halt":
        closed_now = not status.exposure_allowed
        if closed_now and (before.exposure_allowed or status.incident_id != before.incident_id):
            return status
        return None
    if args.safety_command == "re-arm":
        if status.exposure_allowed and not before.exposure_allowed:
            return status
        return None
    return None


def _running_bot_api(runtime_directory: Path, command: str = "halt") -> dict[str, Any] | None:
    """Where the bot running on this runtime directory answers, or ``None``.

    ``None`` when no bot holds the directory. A bot that holds it and serves
    no API, or one whose record cannot be read, is said out loud: the ledger
    is written directly then, and the running bot converges on it at its next
    internal sweep rather than at once -- a halt by cancelling its resting
    entries, a re-arm by reading the latch open again.
    """

    import json

    from ohlryn.application.live.errors import LiveRuntimeLockError
    from ohlryn.application.live.persistence import RuntimeDirectory

    try:
        with RuntimeDirectory(runtime_directory).acquired():
            return None
    except LiveRuntimeLockError:
        pass
    written = (
        "the latch is written directly and the running bot converges on it at its next "
        "internal sweep (within 30s)"
        if command == "halt"
        else "the ledger is re-armed directly and the running bot reads it open again at its "
        "next internal sweep (within 30s)"
    )
    record_path = runtime_directory / "api.json"
    try:
        record = json.loads(record_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        print(
            "a bot is running on this runtime directory and serves no API this command can "
            f"reach; {written}",
            file=sys.stderr,
        )
        return None
    if not isinstance(record, dict) or not record.get("operator_writes"):
        print(
            "a bot is running on this runtime directory and its API accepts no operator "
            f"commands; {written}",
            file=sys.stderr,
        )
        return None
    return record


def _safety_through_api(record: dict[str, Any], args: argparse.Namespace) -> Any:
    """Put a halt or a re-arm through the running bot's operator command API."""

    import os
    import uuid

    import httpx

    from ohlryn.application.live.errors import LiveApplicationError
    from ohlryn.application.live.safety import (
        SafetyArtifactStatus,
        SafetyStateName,
        SafetyStatus,
    )

    username = os.environ.get(str(record.get("username_env") or ""), "")
    password = os.environ.get(str(record.get("password_env") or ""), "")
    if not username or not password:
        raise LiveApplicationError(
            "a bot is running on this runtime directory; reaching it needs the operator "
            f"credentials in ${record.get('username_env')} and ${record.get('password_env')}"
        )
    if args.safety_command == "halt":
        command = {"action": "safety_halt", "reason": args.reason}
    else:
        command = {"action": "safety_rearm", "incident_id": args.incident_id}
    request_id = f"cli-{uuid.uuid4().hex[:24]}"
    try:
        host = str(record["host"])
        port = int(record["port"])
    except (KeyError, TypeError, ValueError) as exc:
        raise LiveApplicationError(
            f"the running bot's api.json names no usable address: {exc}"
        ) from exc
    authority = f"[{host}]" if ":" in host else host
    url = f"http://{authority}:{port}/api/v1/commands"
    try:
        response = httpx.post(
            url,
            json={"request_id": request_id, **command},
            auth=(username, password),
            headers={"content-type": "application/json"},
            timeout=30.0,
        )
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        raise LiveApplicationError(
            f"the running bot's API at {url} did not answer {request_id}: {exc}"
        ) from exc
    if response.status_code not in (200, 202):
        raise LiveApplicationError(
            f"the running bot's API refused {request_id} ({response.status_code}): {response.text}"
        )
    try:
        receipt = response.json()
        if not isinstance(receipt, dict):
            raise ValueError("the receipt is not an object")
    except ValueError as exc:
        raise LiveApplicationError(
            f"the running bot's API answered {request_id} with no receipt: {exc}"
        ) from exc
    if receipt.get("status") != "completed":
        error = receipt.get("error") or {}
        code = error.get("code", receipt.get("status")) if isinstance(error, dict) else error
        raise LiveApplicationError(f"the running bot did not carry {request_id} out: {code}")
    result = receipt.get("result") or {}
    safety = result.get("safety") if isinstance(result, dict) else None
    if not isinstance(safety, dict):
        raise LiveApplicationError(
            f"the running bot carried {request_id} out but answered with no safety state"
        )
    occurred = safety.get("occurred_at")
    try:
        return SafetyStatus(
            artifact_status=SafetyArtifactStatus(safety.get("artifact_status", "available")),
            revision=safety.get("revision"),
            state=SafetyStateName(safety.get("state", "running")),
            incident_id=safety.get("incident_id"),
            occurred_at=None if occurred is None else datetime.fromisoformat(occurred),
            trigger=safety.get("trigger"),
            source=safety.get("source"),
            reason=safety.get("reason"),
        )
    except (ValueError, TypeError) as exc:
        raise LiveApplicationError(
            f"the running bot carried {request_id} out but its safety state is malformed: {exc}"
        ) from exc


def _print_safety_status(status: object) -> None:
    from ohlryn.application.live.safety import SafetyStatus

    if not isinstance(status, SafetyStatus):
        raise TypeError("live safety status must be SafetyStatus")
    print(f"state: {status.state.value}")
    print(f"artifact: {status.artifact_status.value}")
    print(f"revision: {status.revision if status.revision is not None else 'unknown'}")
    print(f"incident-id: {status.incident_id or 'none'}")
    print(f"occurred-at: {status.occurred_at.isoformat() if status.occurred_at else 'none'}")
    print(f"trigger: {status.trigger or 'none'}")
    print(f"source: {status.source or 'none'}")
    print(f"reason: {status.reason or 'none'}")
    print(f"exposure: {'allowed' if status.exposure_allowed else 'blocked'}")


def _import_module(name: str) -> ModuleType:
    """Import one runtime dependency. Seam so `doctor` can be tested."""

    return importlib.import_module(name)


def run_doctor(args: argparse.Namespace) -> int:
    from ohlryn.project_init import installed_wheel_commit

    wheel_commit = installed_wheel_commit()
    print(f"Ohlryn {__version__}")
    if wheel_commit:
        print(f"source commit: {wheel_commit}")
    print(f"Python {sys.version.split()[0]}")

    missing: list[str] = []
    for name, purpose in _RUNTIME_IMPORTS:
        try:
            module = _import_module(name)
        except ImportError:
            missing.append(name)
            print(f"  {name}: missing -- {purpose} cannot be read")
            continue
        print(f"  {name} {getattr(module, '__version__', 'unknown')}")

    if missing:
        print("status: error")
        print(f"fix: pip install {' '.join(sorted(missing))}")
        return 1

    if getattr(args, "config", None) is not None and not _check_config(args.config, args.data):
        print("status: error")
        return 1

    _report_runtime_dependencies(Path.cwd())
    if not _report_provider_pins(Path.cwd(), wheel_commit=wheel_commit) or (
        wheel_commit and not _check_installed_rust_provider()
    ):
        print("status: error")
        return 1
    print("status: ok")
    return 0


def _report_runtime_dependencies(start: Path) -> None:
    """Warn when this environment lacks what the project's strategies import.

    ``ohlryn.toml`` ``[runtime] dependencies`` is the one list of them: a
    candidate installs exactly those beside Ohlryn. The environment a
    backtest runs in installs from ``pyproject.toml``, which can hold more but
    has to hold these too, or the run here and the bot would import different
    things.
    """

    from importlib import metadata

    from packaging.requirements import Requirement

    from ohlryn.project import ProjectSettingsError, find_project

    try:
        project = find_project(start)
    except ProjectSettingsError as exc:
        print(f"  warning: {exc}")
        return
    if project is None:
        return
    for item in project.dependencies:
        requirement = Requirement(item)
        if requirement.marker is not None and not requirement.marker.evaluate():
            continue
        try:
            installed = metadata.version(requirement.name)
        except metadata.PackageNotFoundError:
            print(
                f"  warning: ohlryn.toml runtime dependency {item} is not installed here; "
                "add it to pyproject.toml dependencies too"
            )
            continue
        if not requirement.specifier.contains(installed, prereleases=True):
            print(
                f"  warning: ohlryn.toml runtime dependency {item} is installed here as "
                f"{requirement.name} {installed}"
            )


def _report_provider_pins(start: Path, *, wheel_commit: str | None = None) -> bool:
    """Report the project's provider pins and refuse a mismatch with an installed wheel."""

    import tomllib

    from ohlryn.project import ProjectSettingsError
    from ohlryn.provider_build import (
        ProviderBuildError,
        find_provider_workspace,
        provider_layout_problems,
        provider_pin_problems,
        running_ohlryn_build,
        running_pin_problem,
    )

    try:
        found = find_provider_workspace(start)
    except ProjectSettingsError as exc:
        print(f"  warning: {exc}")
        return True
    if found is None:
        return True
    root, members = found
    if running_ohlryn_build() is None:
        print("  error: cannot verify Rust provider compatibility without an Ohlryn source commit")
        return False
    try:
        running = running_pin_problem(root)
    except (OSError, tomllib.TOMLDecodeError):
        running = None
    if running is not None:
        print(f"  warning: {running}")
    compatible = running is None
    for member in members:
        print(f"provider crate: {member}")
        try:
            layout = provider_layout_problems(root, member)
        except (OSError, tomllib.TOMLDecodeError) as exc:
            layout = [f"cannot read where the provider crate is named: {exc}"]
        for problem in layout:
            print(f"  warning: {problem}")
        try:
            problems = provider_pin_problems(root, member, wheel_commit=wheel_commit)
        except (ProviderBuildError, OSError, tomllib.TOMLDecodeError) as exc:
            if not layout:
                print(f"  warning: cannot read the provider pins: {exc}")
            compatible = False
            continue
        for problem in problems:
            print(f"  {'error' if wheel_commit else 'warning'}: {problem}")
        compatible = compatible and not problems
        if not problems:
            print("  pins: the project and its Rust strategies use the same Ohlryn")
    return wheel_commit is None or compatible


def _check_installed_rust_provider() -> bool:
    from ohlryn.backtest.backends import BackendError, load_backend

    try:
        load_backend("rust")
    except BackendError as exc:
        if exc.code != "unavailable":
            print(f"  error: {exc}")
            return False
    return True


def _check_config(path: Path, data_override: Path | None = None) -> bool:
    """Answer whether this config would start, without letting it run.

    Everything a run refuses before executing -- an unread field, a strategy the
    capability manifest will not serve, a candle file that is not where the
    config says -- is decided by assembling the engine. Assembling and stopping
    is therefore the whole check, and it is the one thing a caller could not ask
    for before: the only way to find out was to run the backtest.
    """

    from ohlryn.application.root import OhlrynRootError, resolve_ohlryn_root
    from ohlryn.backtest.engine.assembly import build_engine

    _route_diagnostics_to_stderr()
    print(f"config: {path}")
    try:
        spec = _load_spec(path)
        data_dir = data_override or resolve_ohlryn_root("local", anchor=path).data
        located = _report_declared_inputs(spec, data_dir)
        engine = build_engine(spec, config_root=path.parent.resolve(), data_dir=data_dir)
    except _boundary_errors() + (OhlrynRootError,) as exc:
        print(f"  refused: {exc}")
        return False

    print(f"  window: {_stamp(engine.start_date)} .. {_stamp(engine.data_provider.end_date)}")
    conversion = spec.account.fx_conversion
    if conversion is not None:
        for route in conversion.rates:
            description = (
                f"rate {route.rate:g}"
                if conversion.model == "fixed_rate"
                else f"series {route.series} (max age {route.max_age_seconds}s)"
            )
            print(
                f"  FX {route.from_currency}->{route.to_currency}: "
                f"{conversion.model}, {description}"
            )
    if not located:
        return False
    print("  every strategy loaded and passed the capability preflight")
    return True


def _report_declared_inputs(spec: object, data_dir: Path) -> bool:
    """Print each strategy and the candle file its instruments resolve to.

    The path is assembled from the venue, the instrument id and the strategy's
    timeframe, so a run that finds nothing is usually a config that spelled one
    of the three differently from the directory. Printing the resolved path is
    what turns that into a comparison the caller can make.
    """

    from ohlryn.backtest.data_paths import prefer_parquet
    from ohlryn.backtest.engine.data import resolve_data_file
    from ohlryn.data.equity_store import layer_files, parse_data_sources
    from ohlryn.strategy_data import strategy_data_requirements

    data = dict(spec.data)  # type: ignore[attr-defined]
    exchange = str(data.get("exchange", ""))
    sources = parse_data_sources(data["sources"]) if "sources" in data else None

    complete = True
    for strategy in spec.strategies:  # type: ignore[attr-defined]
        payload = dict(strategy.payload)
        requirements = strategy_data_requirements(payload)
        timeframe = requirements.primary_timeframe
        source = payload.get("data")
        strategy_exchange = (
            source.get("exchange", exchange) if isinstance(source, Mapping) else exchange
        )
        strategy_market_type = "stock" if strategy_exchange == "us" else "crypto"
        print(f"  strategy {payload.get('id')!r} -> {payload.get('class_name')} @ {timeframe}")
        for instrument in payload.get("instrument_ids") or ():
            for timeframe in requirements.stored_timeframes:
                if sources is not None and strategy_market_type == "stock":
                    main = sources.main(str(instrument), "bars", timeframe)
                    layers = layer_files(
                        data_dir, strategy_exchange, timeframe, str(instrument), main=main
                    )
                    complete = complete and bool(layers)
                    if not layers:
                        print(f"    MISSING {instrument} {timeframe} in every source (main {main})")
                    for layer, path in layers:
                        print(f"    ok      {instrument}  {path}  ({layer})")
                    continue
                try:
                    candles = resolve_data_file(
                        str(instrument),
                        timeframe,
                        data_dir=data_dir,
                        exchange=strategy_exchange,
                        market_type=strategy_market_type,
                    )
                except ValueError as exc:
                    print(f"    {instrument}: cannot resolve a candle path -- {exc}")
                    complete = False
                    continue
                candles = prefer_parquet(candles)
                found = candles.exists()
                complete = complete and found
                print(f"    {'ok     ' if found else 'MISSING'} {instrument}  {candles}")
        for series in requirements.series_inputs:
            from ohlryn.backtest.engine.data import locate_macro_series_file
            from ohlryn.data.macro import MacroSeries

            path = locate_macro_series_file(
                MacroSeries("FRED", series.code, series.cadence), data_dir=data_dir
            )
            found = path.is_file()
            complete = complete and found
            print(f"    {'ok' if found else 'MISSING'} signal {series.id} {path}")
        for declared in requirements.candle_inputs:
            # Read, never traded: listed apart from the instruments, each layer
            # its main source reads first.
            for symbol in declared.symbols:
                if declared.market_type:
                    from ohlryn.acquisition.store import resolve_candle_destination

                    path = resolve_candle_destination(
                        symbol, declared.timeframe, data_dir=data_dir, venue=declared.exchange
                    )
                    found = path.is_file()
                    complete = complete and found
                    print(f"    {'ok' if found else 'MISSING'} signal {declared.id} {path}")
                    continue
                layers = layer_files(
                    data_dir, declared.exchange, declared.timeframe, symbol, main=declared.source
                )
                complete = complete and bool(layers)
                if not layers:
                    print(
                        f"    MISSING signal {symbol} {declared.timeframe} in every source "
                        f"(main {declared.source})"
                    )
                for layer, path in layers:
                    name = f"{declared.id} {symbol}" if declared.id else symbol
                    print(f"    signal  {name}  {path}  ({layer})")
    _report_source_keys(data, spec.strategies)  # type: ignore[attr-defined]
    return complete


def _report_source_keys(data: Mapping[str, Any], strategies: Any) -> None:
    """Say where each declared keyed source's key would be read from, never the key.

    A backtest reads only stored files, so a missing key does not fail the
    check; it is what a download or a reference refresh of these inputs needs.
    """

    from ohlryn.acquisition.credentials import declared_sources, source_key_lines

    declared = declared_sources(data, [dict(strategy.payload) for strategy in strategies])
    for line in source_key_lines(declared):
        print(f"  key     {line}")


def _stamp(value: object) -> str:
    return getattr(value, "isoformat", lambda: str(value))()


def _boundary_errors() -> tuple[type[BaseException], ...]:
    """Every refusal a caller can cause, answered as an error rather than a trace.

    The engine refuses from more than one layer -- the spec rejects a field, the
    capability manifest rejects a callback, the schedule rejects an interval --
    and a caller who mis-stated the run has the same thing to fix whichever
    layer caught it. Anything outside this set is a defect in Ohlryn, and a
    traceback is the honest report for that.
    """

    from ohlryn.backtest._validation import SpecValidationError
    from ohlryn.backtest.backends import BackendError
    from ohlryn.backtest.engine import EngineArtifactError
    from ohlryn.backtest.engine.assembly import EngineAssemblyError
    from ohlryn.backtest.engine.data import MissingSeriesError
    from ohlryn.backtest.engine.schedule_params import ScheduleContractError
    from ohlryn.strategy.capabilities import (
        ManifestValidationError,
        UnavailableCapabilityError,
        UnknownCapabilityError,
    )

    return (
        BackendError,
        EngineAssemblyError,
        EngineArtifactError,
        ManifestValidationError,
        MissingSeriesError,
        ScheduleContractError,
        SpecValidationError,
        UnavailableCapabilityError,
        UnknownCapabilityError,
    )


def _report_boundary_errors() -> tuple[type[BaseException], ...]:
    """The refusals reading an artifact adds: the path itself may not be readable."""

    return (*_boundary_errors(), OSError)


def _run_allocation_backtest(args: argparse.Namespace, document: dict) -> int:
    """The other engine: a portfolio walked through rebalances, not a candle loop."""

    from ohlryn.backtest.allocation.artifact import (
        AllocationArtifactError,
        publish_allocation_run,
    )
    from ohlryn.backtest.allocation.report import project_allocation_run
    from ohlryn.backtest.allocation.run import (
        UNPUBLISHED_NOTE,
        AllocationBacktestError,
        build,
        describe,
        load_strategy,
        read_request,
    )
    from ohlryn.backtest.allocation.spec import AllocationSpec
    from ohlryn.backtest.report_render import render

    try:
        request = read_request(document, data_override=args.data)
        strategy = load_strategy(request)
        # Built rather than executed, because publishing reads provenance off
        # the engine and an engine that ran and was discarded cannot be asked.
        engine = build(request, strategy)
        run = engine.run()
    except AllocationBacktestError as exc:
        print(f"allocation backtest error: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 - the operator needs the sentence
        print(f"allocation backtest error: {exc}", file=sys.stderr)
        return 1

    # Same division as the candle path: what the run was is the engine's to say,
    # how it did is the renderer's, and which of them the operator asked for is
    # this command's alone. Nothing under `ohlryn/backtest/` learns a flag name.
    for line in describe(run, request):
        print(line)
    if not args.no_report and len(run.equity_curve):
        model = project_allocation_run(
            run,
            run_id=args.run_id or UNPUBLISHED_RUN_ID,
            reporting_currency=request.reporting_currency,
        )
        with _report_colors(args):
            for line in render(args.renderer or DEFAULT_RENDERER, model, []):
                print(line)
    print("")
    output_root = args.output if args.output is not None else Path("runs") if args.report else None
    if output_root is None:
        # One sentence for one fact, and it is still true when nothing was
        # asked for: this run left no receipt, so nothing can be pointed at
        # afterwards as evidence of it.
        print(UNPUBLISHED_NOTE)
        return 0
    try:
        published = publish_allocation_run(
            engine,
            run,
            spec=AllocationSpec(
                strategy=request.strategy_name,
                universe=tuple(sorted(engine._price_data)),
                initial_capital=request.initial_capital,
                commission_rate=request.commission_rate,
                slippage_rate=request.slippage_rate,
                frequency=str(request.frequency),
                execution_mode=str(request.execution_mode),
                reporting_currency=request.reporting_currency,
                params=request.strategy_params,
            ),
            output_root=output_root,
            run_id=args.run_id,
            created_at=args.created_at,
        )
    except AllocationArtifactError as exc:
        print(f"allocation backtest error: {exc}", file=sys.stderr)
        return 2
    print(f"run_id: {published.artifact.manifest.run_id}")
    print(f"artifact: {published.artifact_path}")
    _finish_backtest_report(args, published.artifact_path)
    return 0


def run_wfa_command(args: argparse.Namespace) -> int:
    """Run the explicit research policy without publishing candidate artifacts."""

    from ohlryn.wfa.research_update import update_research

    try:
        mode, results_path, schedule_path = update_research(
            args.config,
            engine=args.engine,
            data_dir=args.data,
            workspace_path=args.workspace,
            results_path=args.results,
            force=args.force,
        )
    except _boundary_errors() + (OSError, ValueError) as exc:
        print(f"wfa error: {exc}", file=sys.stderr)
        return 2
    print(f"mode: {mode}")
    print(f"results: {results_path}")
    print(f"schedule: {schedule_path}")
    return 0


@contextmanager
def _backtest_progress() -> Iterator[Callable[[int, int, str], None] | None]:
    """Show Rich progress columns on an interactive terminal."""

    if os.environ.get("OHLRYN_PROGRESS") == "jsonl":
        from ohlryn.application.live.candidate_progress import emit_event

        previous_phase = ""
        previous_bucket = -1
        previous_at = 0.0

        def event(current: int, total: int, phase: str) -> None:
            nonlocal previous_phase, previous_bucket, previous_at
            import time

            bucket = int(10 * current / total) if total > 0 else -1
            now = time.monotonic()
            if phase != previous_phase or bucket > previous_bucket or now - previous_at >= 15:
                emit_event(
                    stage="backtest",
                    location="local",
                    activity=phase,
                    current=current,
                    total=total,
                    status="running",
                )
                previous_phase, previous_bucket, previous_at = phase, bucket, now

        yield event
        return

    if os.environ.get("OHLRYN_PROGRESS") == "plain":
        import time

        previous_phase = ""
        previous_percent = -5
        previous_at = 0.0

        def line(current: int, total: int, phase: str) -> None:
            nonlocal previous_phase, previous_percent, previous_at
            percent = min(100, int(100 * current / total)) if total > 0 else 0
            now = time.monotonic()
            if (
                phase != previous_phase
                or (total > 0 and percent >= previous_percent + 5)
                or (total > 0 and current >= total)
                or now - previous_at >= 15
            ):
                portion = f" {current}/{total} ({percent}%)" if total > 0 else ""
                print(f"backtest: {phase}{portion}", file=sys.stderr, flush=True)
                previous_phase, previous_percent, previous_at = phase, percent, now

        yield line
        return

    if not sys.stderr.isatty():
        yield None
        return

    from rich.console import Console
    from rich.progress import (
        BarColumn,
        Progress,
        TextColumn,
        TimeElapsedColumn,
        TimeRemainingColumn,
    )

    with Progress(
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TextColumn("[progress.percentage]{task.percentage:>3.0f}%"),
        TimeElapsedColumn(),
        TimeRemainingColumn(),
        console=Console(file=sys.stderr),
        expand=True,
    ) as progress:
        task_id = progress.add_task("Initializing...", total=100)

        def update(current: int, total: int, phase: str) -> None:
            if total > 0:
                progress.update(task_id, completed=current, total=total, description=phase)
            else:
                progress.update(task_id, description=phase)

        yield update


def run_backtest_command(args: argparse.Namespace) -> int:
    from ohlryn.application.root import OhlrynRootError, resolve_ohlryn_root
    from ohlryn.backtest.allocation.run import is_allocation_document
    from ohlryn.backtest.backends import run_backtest
    from ohlryn.config import load_backtest_spec_files, parse_jsonc
    from ohlryn.project import ProjectSettingsError, find_project

    _route_diagnostics_to_stderr()
    configs = args.config or [args.config_path]
    config = configs[0]
    # One command for both kinds of backtest, because "backtest" is one idea to
    # whoever runs it. Which engine is an implementation detail, and it is read
    # off the document rather than asked for: a candle config that already
    # exists keeps working without learning a new field.
    #
    # Read with the same parser the engine reads with. Every config in this
    # repository is JSONC; routing with strict JSON would send a commented
    # allocation document to the candle engine, which then refuses it as
    # `unknown top-level field: allocation` -- a field it does know, from a
    # document it never reached.
    try:
        document = parse_jsonc(config.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        # A file this cannot parse is left to `_load_spec`, which re-reads it
        # and names the failure. Deciding which engine to route to is not the
        # place to report a syntax error.
        document = None
    if is_allocation_document(document):
        if len(configs) > 1:
            print(
                f"backtest error: config {config}: allocation requires exactly one config",
                file=sys.stderr,
            )
            return 2
        if args.strategy_ids:
            print("backtest error: --strategy requires a candle strategy config", file=sys.stderr)
            return 2
        if args.engine != "python":
            print("backtest error: unsupported_spec: allocation requires python", file=sys.stderr)
            return 2
        return _run_allocation_backtest(args, document)
    try:
        created_at = None if args.created_at is None else _parse_utc_timestamp(args.created_at)
        project = find_project(config)
        needs_root = args.data is None or (
            args.output is None and project is not None and project.storage_root is not None
        )
        local_root = resolve_ohlryn_root("local", anchor=config) if needs_root else None
        if args.data is None:
            assert local_root is not None  # noqa: S101 - required by needs_root
            data_dir = local_root.data
        else:
            data_dir = args.data
        if args.output is None and project is not None and project.storage_root is not None:
            assert local_root is not None  # noqa: S101 - required by needs_root
            output_root = local_root.path / "runs"
        else:
            output_root = args.output if args.output is not None else Path("runs")
        for other in configs[1:]:
            other_project = find_project(other)
            other_root = (
                resolve_ohlryn_root("local", anchor=other)
                if args.data is None or args.output is None
                else None
            )
            if (
                args.data is None
                and other_root is not None
                and other_root.data.resolve() != data_dir.resolve()
            ):
                raise OhlrynRootError(
                    f"config {other}: data root conflicts with config {config}; use --data"
                )
            other_output = (
                other_root.path / "runs"
                if args.output is None
                and other_project is not None
                and other_project.storage_root is not None
                and other_root is not None
                else output_root
                if args.output is not None
                else Path("runs")
            )
            if other_output.resolve() != output_root.resolve():
                raise OhlrynRootError(
                    f"config {other}: output root conflicts with config {config}; use --output"
                )
        spec = load_backtest_spec_files(
            configs,
            strategy_ids=args.strategy_ids,
            workspace_path=args.workspace,
            data_dir=data_dir,
        )
        with _backtest_progress() as show_progress:
            publication = run_backtest(
                spec,
                config_root=config.parent.resolve(),
                data_dir=data_dir,
                workspace_path=args.workspace,
                engine=args.engine,
                output_root=output_root,
                run_id=args.run_id,
                created_at=created_at,
                progress_callback=show_progress,
            )
    except _boundary_errors() + (OhlrynRootError, ProjectSettingsError) as exc:
        inputs = ", ".join(str(path.resolve()) for path in configs)
        print(f"backtest error: {exc} (configs: {inputs})", file=sys.stderr)
        return 2
    print(f"run_id: {publication.artifact.manifest.run_id}")
    print(f"trades: {len(publication.artifact.trades.records)}")
    print(f"artifact: {publication.artifact_path}")
    if not args.no_report:
        try:
            with _report_colors(args):
                _print_run(args.renderer or BACKTEST_RENDERER, [], publication.artifact_path)
        except _report_boundary_errors() as exc:
            print(f"report error: {exc}", file=sys.stderr)
    _finish_backtest_report(args, publication.artifact_path, data_dir=data_dir)
    return 0


def _finish_backtest_report(
    args: argparse.Namespace, artifact: Path, *, data_dir: Path | None = None
) -> None:
    if args.report:
        _open_completed_report(artifact, data_dir=data_dir)
    else:
        command = _report_open_command(artifact, data_dir=data_dir)
        print(f"Open report: {command}", file=sys.stderr if args.no_report else sys.stdout)


def _report_open_command(
    artifact: Path, *, data_dir: Path | None = None, workspace: Path | None = None
) -> str:
    import shlex

    command = ["ohlryn", "report", str(artifact), "--open"]
    if data_dir is not None:
        command.extend(["--data", str(data_dir)])
    if workspace is not None:
        command.extend(["--workspace", str(workspace)])
    return shlex.join(command)


def _open_completed_report(
    artifact: Path,
    *,
    data_dir: Path | None = None,
    no_browser: bool = False,
    workspace: Path | None = None,
) -> None:
    from ohlryn.backtest.report_session import open_report_session

    retry = _report_open_command(
        artifact.resolve(),
        data_dir=data_dir.resolve() if data_dir is not None else None,
        workspace=workspace.resolve() if workspace is not None else None,
    )
    print(f"Reopen report: {retry}", flush=True)
    try:
        open_report_session(artifact, data_dir=data_dir, no_browser=no_browser, workspace=workspace)
    except Exception as exc:  # noqa: BLE001 - viewer failure cannot undo publication
        print(
            f"report viewer error: {exc}; completed artifact: {artifact.resolve()}", file=sys.stderr
        )
        print(f"Retry: {retry}", file=sys.stderr)


def _report_colors(args: argparse.Namespace):  # type: ignore[no-untyped-def]
    """Colors are for a person at a terminal; a file or a pipe gets plain text."""

    from contextlib import nullcontext

    from ohlryn.backtest.report_render import colors_disabled

    if getattr(args, "plain", False) or not sys.stdout.isatty():
        return colors_disabled()
    return nullcontext()


def _print_run(renderer: str, requested: list[str], artifact_path: Path) -> None:
    """Print how the run that just finished did.

    A backtest exists to answer that, so it answers here rather than leaving a
    second command between the caller and the number. Which shape the answer
    takes is the renderer's to decide, not this command's.
    """

    from ohlryn.backtest import ArtifactReader
    from ohlryn.backtest.report_render import render

    model = ArtifactReader().read(artifact_path)
    lines = list(render(renderer, model, requested))
    # The report is set apart from the publication lines above it.
    if lines and lines[0]:
        print("")
    for line in lines:
        print(line)


def run_report_command(args: argparse.Namespace) -> int:
    import json

    from ohlryn.backtest import REPORT_DEFINITIONS, ArtifactReader
    from ohlryn.backtest.report_summary import report_payload

    if args.open and (args.list or args.definition is not None):
        print(
            "report error: --open cannot be combined with --list or --definition", file=sys.stderr
        )
        return 2
    if not args.open and (args.data is not None or args.no_browser or args.workspace is not None):
        print("report error: --data, --workspace and --no-browser require --open", file=sys.stderr)
        return 2
    if args.list:
        for definition_id in REPORT_DEFINITIONS.definition_ids():
            print(definition_id)
        return 0

    if args.artifact is None:
        print("report error: state the artifact directory to read", file=sys.stderr)
        return 2

    _route_diagnostics_to_stderr()
    if args.open:
        try:
            ArtifactReader().read(args.artifact)
        except _report_boundary_errors() as exc:
            print(f"report error: {exc}", file=sys.stderr)
            return 2
        _open_completed_report(
            args.artifact, data_dir=args.data, no_browser=args.no_browser, workspace=args.workspace
        )
        return 0
    try:
        model = ArtifactReader().read(args.artifact)
        if args.definition is None:
            reports = REPORT_DEFINITIONS.build_all(model)
        else:
            reports = (REPORT_DEFINITIONS.build(args.definition, model),)
    except _report_boundary_errors() as exc:
        print(f"report error: {exc}", file=sys.stderr)
        return 2

    print(json.dumps([report_payload(report) for report in reports], indent=2, sort_keys=True))
    return 0


def _route_diagnostics_to_stderr() -> None:
    """Keep the run's own narration off the stream the command's result uses.

    stdout carries what a caller parses; a run that also narrates there cannot be
    piped. Only this entry point decides that, so importing Ohlryn as a library
    still leaves logging configuration to its host.

    A live run replaces this: once its config is read it installs its own
    handlers, which add the log file and remove credentials from every line. The
    marker is shared with that module so the replacement is a takeover rather
    than a second copy of every line.
    """

    from ohlryn.application.live.runtime_logs import OWNED

    logger = logging.getLogger("ohlryn")
    for existing in [h for h in logger.handlers if getattr(h, OWNED, False)]:
        logger.removeHandler(existing)
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(message)s"))
    setattr(handler, OWNED, True)
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)


def run_deploy_dispatch_command(args: argparse.Namespace) -> int:
    """Require an explicit action before the deployment boundary is crossed."""

    explains_as_json = args.deploy_action == "status" or (
        args.deploy_action == "plan" and args.candidate is not None
    )
    if args.json and not explains_as_json:
        print("deploy error: --json is only valid with plan --candidate or status", file=sys.stderr)
        return 2
    if args.since is not None and args.deploy_action != "status":
        print("deploy error: --since is only valid with status", file=sys.stderr)
        return 2
    if args.deploy_action == "history":
        return run_deploy_history_command(args)
    if args.deploy_action is None:
        if args.bot is not None or args.yes or args.candidate is not None:
            print("deploy error: choose 'plan' or 'apply' explicitly", file=sys.stderr)
            return 2
        args.deploy_parser.print_help()
        return 0
    if args.bot is None:
        print("deploy error: --bot is required for every action except history", file=sys.stderr)
        return 2
    if args.deploy_action == "status":
        return run_deploy_status_command(args)
    if args.deploy_action == "cleanup-preview":
        return run_deploy_cleanup_preview_command(args)
    if args.deploy_action == "remove-check-runtime":
        return run_deploy_remove_check_runtime_command(args)
    if args.deploy_action == "plan":
        with contextlib.redirect_stdout(io.StringIO()) if args.json else contextlib.nullcontext():
            status, report = run_deploy_plan_command(args)
        if args.json and report is not None:
            print(json.dumps(report, indent=2, sort_keys=True))
        return status
    if args.candidate is None:
        print("deploy apply error: --candidate is required; build-candidate first", file=sys.stderr)
        return 2
    if not args.yes:
        if not sys.stdin.isatty():
            print(
                "deploy apply error: confirmation requires a terminal; pass --yes", file=sys.stderr
            )
            return 2
    return run_deploy_command(args)


def _stale_pending_line(entry: object) -> str | None:
    """Name a pending candidate that is the active one, so it is not read as waiting.

    An apply that registered the active candidate and then failed to activate
    it leaves it pending. Nothing acts on that pointer, and the next deploy of
    another candidate replaces it; the active release's own registry code has
    no transition that clears it.
    """

    if not isinstance(entry, dict):
        return None
    pending, active = entry.get("pending"), entry.get("active")
    if not isinstance(pending, dict) or not isinstance(active, dict):
        return None
    if pending.get("candidate_digest") != active.get("candidate_digest"):
        return None
    return (
        "Pending candidate: the active one, left pending by an earlier apply that stopped "
        "before activating; nothing waits on it, and the next deploy of another candidate "
        "replaces it"
    )


def _deploy_actions_line(plan: DeployPlan) -> str:
    if plan.reapply:
        return (
            "Ship environment -> check release -> confirm still active -> "
            "restart services -> verify running"
        )
    return (
        "Ship and verify candidate -> check release -> activate -> "
        "restart services -> verify running"
    )


_UNCHANGED_LINE = (
    "The bot already runs this content; apply leaves it running. Pass --restart to restart it"
)


def _compare_with_running(
    args: argparse.Namespace,
    bot: BotDeployment,
    server: ServerSettings,
    plan: DeployPlan,
    active: str | None,
) -> BotComparison:
    from ohlryn.application.live.running_bot import compare_with_running

    return compare_with_running(
        bot,
        server,
        plan,
        active_candidate=active,
        start=args.start,
        remove_strategies=args.remove_strategies,
    )


def run_deploy_plan_command(args: argparse.Namespace) -> tuple[int, dict[str, Any] | None]:
    """Read placement and available artifacts without building or persisting a plan."""

    import subprocess

    from ohlryn.application.live.deploy import check_deployments, load_deploy_manifest
    from ohlryn.application.live.deploy_receipt import candidate_review_lines
    from ohlryn.application.live.errors import LiveConfigError
    from ohlryn.application.live.operator_summary import short_digest
    from ohlryn.application.live.remote_cleanup import cleanup_plan_line
    from ohlryn.application.live.remote_materialize import (
        active_remote_candidate,
        read_remote_registry_entry,
    )
    from ohlryn.application.live.rollout import build_deploy_plan
    from ohlryn.application.live.running_bot import unknown_bot
    from ohlryn.deployment import local_store

    if args.yes:
        print("deploy plan error: --yes is only valid with apply", file=sys.stderr)
        return 2, None
    _route_diagnostics_to_stderr()
    try:
        manifest = load_deploy_manifest(args.manifest)
        findings = check_deployments(manifest)
        if findings:
            raise LiveConfigError(findings[0])
        bot = manifest.bot(args.bot)
    except _live_boundary_errors() as exc:
        print(f"deploy plan error: {exc}", file=sys.stderr)
        return 2, None

    print(f"Deployment plan: {bot.name} -> {'local' if bot.is_local else bot.server}")
    if bot.candidate_root is None:
        print("Candidate: unavailable (no candidate store)")
    elif args.candidate is None:
        directory = bot.candidate_root / "candidates"
        try:
            with os.scandir(directory) as entries:
                count = sum(entry.name.endswith(".json") for entry in entries)
        except FileNotFoundError:
            print("Candidate: none found locally; build or select one")
        except OSError as exc:
            print(f"Candidate: local lookup failed: {exc}")
        else:
            print(f"Candidate: {count} stored locally; select one with --candidate")
    else:
        try:
            candidate = local_store.read_candidate(bot.candidate_root, args.candidate)
            print(
                f"Candidate: {short_digest(candidate['digest'], verbose=args.verbose)} "
                "(stored locally)"
            )
        except (OSError, UnicodeError, ValueError) as exc:
            print(f"Candidate: {args.candidate} unavailable locally: {exc}")

    active = None
    comparison = None
    if bot.is_local:
        print("Target: local execution; deploy apply has no remote target")
    else:
        assert bot.server is not None  # noqa: S101 - non-local bots name a server
        server = manifest.server(bot.server)
        try:
            entry = read_remote_registry_entry(server, server.managed_root, bot.name)
            active = active_remote_candidate(entry)
        except (OSError, subprocess.CalledProcessError, ValueError) as exc:
            comparison = unknown_bot(f"remote registry read failed: {exc}")
            print(f"Active candidate: unknown (remote read failed: {exc})")
        else:
            shown = short_digest(active, verbose=args.verbose)
            print(f"Active candidate: {shown or 'none (first deployment)'}")
            stale = _stale_pending_line(entry)
            if stale is not None:
                print(stale)

    exact_steps = False
    report = None
    if args.candidate is not None and not bot.is_local:
        try:
            plan = build_deploy_plan(
                manifest,
                bot.name,
                environment_files=(() if bot.environment_file is None else (bot.environment_file,)),
                candidate_digest=args.candidate,
                active_candidate_digest=active,
            )
        except _live_boundary_errors() as exc:
            print(f"deploy plan error: exact steps unavailable: {exc}", file=sys.stderr)
            return 2, None
        except (OSError, ValueError) as exc:
            print(f"deploy plan error: exact steps unavailable: {exc}", file=sys.stderr)
            return 2, None
        else:
            exact_steps = True
            if comparison is None:
                comparison = _compare_with_running(args, bot, server, plan, active)
            report = {
                "bot": bot.name,
                "server": server.name,
                "candidate": plan.candidate_digest,
                "active_candidate": active,
                "running": comparison.running,
                "changed": bool(comparison.changes),
                "changes": [dataclasses.asdict(change) for change in comparison.changes],
                "refusals": list(comparison.refusals),
            }
            print()
            print("\n".join(comparison.lines()))
            print("\nReview:")
            for line in candidate_review_lines(manifest, plan, verbose=args.verbose):
                print(line)
            print(f"\nTarget service: {plan.unit_name}")
            print(f"Managed environment files: {len(plan.environment_files)}")
            if not comparison.changes and not args.restart:
                print(_UNCHANGED_LINE)
            elif plan.reapply:
                print(
                    "This candidate is already active; apply reinstalls its environment "
                    "and units and restarts it, registry unchanged"
                )
            print(f"Actions: {len(plan.steps)} exact steps")
            print(f"  {_deploy_actions_line(plan)}")
            cleanup_line = cleanup_plan_line(server, plan)
            if cleanup_line is not None:
                print(cleanup_line)
            if args.verbose or args.show_commands:
                for index, step in enumerate(plan.steps, start=1):
                    print(f"  {index:2}. {step.label}")
                    if args.show_commands:
                        print(f"      {shlex.join(step.argv)}")
    else:
        print("Actions: unavailable; candidate build or selection required")
    if not exact_steps:
        print("No deployment verified or applied")
    else:
        print("No changes applied; apply rechecks the target")
    if args.candidate is None or bot.is_local:
        print(f"Next: ohlryn build-candidate --deploy {args.manifest} --bot {bot.name}")
    else:
        print(
            f"Next: ohlryn deploy apply --deploy {args.manifest} "
            f"--bot {bot.name} --candidate {plan.candidate_digest}"
        )
    return 0, report


def run_deploy_status_command(args: argparse.Namespace) -> int:
    from ohlryn.application.live.bot_status import read_bot_status
    from ohlryn.application.live.deploy import load_deploy_manifest

    _route_diagnostics_to_stderr()
    try:
        if args.yes:
            raise ValueError("--yes is only valid with apply")
        if args.candidate is not None and not re.fullmatch(r"[0-9a-f]{64}", args.candidate):
            raise ValueError("--candidate must be a full candidate digest")
        since = None if args.since is None else _parse_utc_moment(args.since, label="--since")
        if since is not None and since > datetime.now(UTC):
            raise ValueError("--since is in the future")
        manifest = load_deploy_manifest(args.manifest)
        status = read_bot_status(manifest, args.bot, candidate=args.candidate, since=since)
    except _live_boundary_errors() + (OSError, ValueError) as exc:
        print(f"deploy status error: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(status.report(), indent=2, sort_keys=True))
    else:
        print("\n".join(status.lines(since_given=since is not None, verbose=args.verbose)))
    return status.exit_code


def run_deploy_cleanup_preview_command(args: argparse.Namespace) -> int:
    import subprocess

    from ohlryn.application.live.deploy import load_deploy_manifest
    from ohlryn.application.live.remote_cleanup import cleanup_preview_lines, preview_next_cleanup

    if args.candidate is not None or args.yes:
        print(
            "deploy cleanup-preview error: --candidate and --yes do not apply; it changes nothing",
            file=sys.stderr,
        )
        return 2
    _route_diagnostics_to_stderr()
    try:
        manifest = load_deploy_manifest(args.manifest)
        bot = manifest.bot(args.bot)
        if bot.is_local:
            raise ValueError(f"bots.{bot.name} is local and has no server to clean")
        assert bot.server is not None  # noqa: S101 - non-local bots name a server
        server = manifest.server(bot.server)
        if server.keep_rollbacks is None:
            print(
                f"servers.{server.name} sets no keep_rollbacks, so deploys remove nothing. "
                "Set it and run this again; only deploy apply removes anything."
            )
            return 0
        report = preview_next_cleanup(server, bot.name, keep=server.keep_rollbacks)
    except _live_boundary_errors() as exc:
        print(f"deploy cleanup-preview error: {exc}", file=sys.stderr)
        return 2
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        print(f"deploy cleanup-preview error: {exc}", file=sys.stderr)
        return 2
    print("\n".join(cleanup_preview_lines(report, keep=server.keep_rollbacks)))
    return 0


def run_deploy_remove_check_runtime_command(args: argparse.Namespace) -> int:
    import subprocess

    from ohlryn.application.live.deploy import load_deploy_manifest
    from ohlryn.application.live.remote_cleanup import check_runtime_lines, clean_check_runtime

    if args.candidate is not None:
        print("deploy remove-check-runtime error: --candidate does not apply", file=sys.stderr)
        return 2
    _route_diagnostics_to_stderr()
    try:
        manifest = load_deploy_manifest(args.manifest)
        bot = manifest.bot(args.bot)
        if bot.is_local:
            raise ValueError(f"bots.{bot.name} is local and has no server to clean")
        assert bot.server is not None  # noqa: S101 - non-local bots name a server
        report = clean_check_runtime(manifest.server(bot.server), remove=args.yes)
    except _live_boundary_errors() + (OSError, subprocess.SubprocessError, ValueError) as exc:
        print(f"deploy remove-check-runtime error: {exc}", file=sys.stderr)
        return 2
    print("\n".join(check_runtime_lines(report)))
    return 0


def run_deploy_history_command(args: argparse.Namespace) -> int:
    """Print remote registry events as timestamp-ordered JSON Lines."""

    import json
    import subprocess

    from ohlryn.application.live.deploy import load_deploy_manifest
    from ohlryn.application.live.remote_materialize import read_remote_registry_events

    _route_diagnostics_to_stderr()
    try:
        manifest = load_deploy_manifest(args.manifest)
        names = [args.bot] if args.bot is not None else sorted(manifest.bots)
        events: list[dict] = []
        for name in names:
            bot = manifest.bot(name)
            if bot.is_local:
                if args.bot is not None:
                    raise ValueError(f"bots.{name} is local and has no remote deployment history")
                continue
            assert bot.server is not None  # noqa: S101 - non-local bots name a server
            server = manifest.server(bot.server)
            events.extend(read_remote_registry_events(server, server.managed_root, bot.name))
    except _live_boundary_errors() as exc:
        print(f"deploy history error: {exc}", file=sys.stderr)
        return 2
    except (OSError, subprocess.CalledProcessError, ValueError) as exc:
        print(f"deploy history error: {exc}", file=sys.stderr)
        return 2

    events.sort(key=lambda event: (str(event.get("recorded_at", "")), str(event.get("bot", ""))))
    for event in events:
        print(json.dumps(event, sort_keys=True, separators=(",", ":")))
    return 0


def _local_deploy_receipt_root(repository: Path) -> Path:
    """Use an authored storage root; retain the old fallback for older projects."""

    from ohlryn.application.root import resolve_ohlryn_root
    from ohlryn.project import find_project

    project = find_project(repository)
    anchor = repository if project is not None and project.storage_root is not None else None
    return resolve_ohlryn_root("local", anchor=anchor).deploy_records


def run_deploy_command(args: argparse.Namespace) -> int:
    """Review one candidate, confirm, then record and execute its rollout."""

    import subprocess

    from ohlryn.application.live.deploy import check_deployments, load_deploy_manifest
    from ohlryn.application.live.deploy_progress import (
        DeployProgress,
        deploy_summary_lines,
        startup_warning_lines,
    )
    from ohlryn.application.live.deploy_receipt import (
        candidate_review_lines,
        create_deploy_receipt,
        save_deploy_receipt,
        upload_deploy_receipt,
    )
    from ohlryn.application.live.errors import LiveConfigError
    from ohlryn.application.live.operator_summary import short_digest
    from ohlryn.application.live.remote_cleanup import cleanup_plan_line, cleanup_result_lines
    from ohlryn.application.live.remote_materialize import (
        active_remote_candidate,
        read_remote_registry_entry,
    )
    from ohlryn.application.live.rollout import (
        VERIFY_STARTED_LABEL,
        build_deploy_plan,
        deploy_failure_effect,
        startup_warnings,
        way_back,
    )

    _route_diagnostics_to_stderr()
    try:
        manifest = load_deploy_manifest(args.manifest)
        findings = check_deployments(manifest)
        if findings:
            raise LiveConfigError(findings[0])
        bot = manifest.bot(args.bot)
        if bot.is_local:
            server = None
        else:
            assert bot.server is not None  # noqa: S101 - parsed remote bots name a server
            server = manifest.server(bot.server)
    except _live_boundary_errors() as exc:
        print(f"deploy error: {exc}", file=sys.stderr)
        return 2

    # A previous plan is advisory. Read the target again immediately before
    # creating a receipt or attempting any rollout step. The plan is built from
    # this read: a candidate that is already active is reapplied, not activated.
    if server is not None:
        try:
            entry = read_remote_registry_entry(server, server.managed_root, bot.name)
            active = active_remote_candidate(entry)
        except (OSError, subprocess.CalledProcessError, ValueError) as exc:
            print(f"deploy error: cannot recheck remote state: {exc}", file=sys.stderr)
            return 2
    else:
        entry = active = None
    try:
        plan = build_deploy_plan(
            manifest,
            args.bot,
            environment_files=(() if bot.environment_file is None else (bot.environment_file,)),
            candidate_digest=args.candidate,
            active_candidate_digest=active,
        )
    except _live_boundary_errors() as exc:
        print(f"deploy error: {exc}", file=sys.stderr)
        return 2
    assert server is not None  # noqa: S101 - local deploy plans are refused above
    against_running = _compare_with_running(args, bot, server, plan, active)

    # Read before this plan's own steps run -- the target's registry still
    # names the PREVIOUS candidate only until this deploy activates the new
    # one.
    comparison = candidate_review_lines(manifest, plan, verbose=args.verbose)

    print(f"Deployment review: {plan.bot} -> {plan.server}")
    new = short_digest(plan.candidate_digest, verbose=args.verbose)
    shown_active = short_digest(active, verbose=args.verbose)
    print(f"Active candidate: {shown_active or 'none (first deployment)'}")
    print(f"New candidate: {new}")
    stale = _stale_pending_line(entry)
    if stale is not None:
        print(stale)
    print("\n".join(against_running.lines()))
    if against_running.refusals:
        for reason in against_running.refusals:
            print(f"deploy error: {reason}", file=sys.stderr)
        return 2
    if not against_running.changes and not args.restart:
        print(_UNCHANGED_LINE)
        print("No changes have been made.")
        return 0
    if plan.reapply:
        print(
            "This candidate is already active; apply reinstalls its environment and units "
            "and restarts it, registry unchanged"
        )
    print(f"Target service: {plan.unit_name}")
    print(f"Managed environment files: {len(plan.environment_files)}")
    print("Review:")
    for line in comparison:
        print(line)
    print(f"Actions: {len(plan.steps)} steps; {_deploy_actions_line(plan)}")
    cleanup_line = cleanup_plan_line(server, plan)
    if cleanup_line is not None:
        print(cleanup_line)
    if args.show_commands:
        for index, step in enumerate(plan.steps, start=1):
            print(f"  {index:2}. {step.label}")
            print(f"      {shlex.join(step.argv)}")
    print("No changes have been made.", flush=True)
    if not args.yes:
        try:
            answer = input(f"Deploy this candidate to {plan.server}? [y/N] ").strip().lower()
        except EOFError:
            answer = ""
        if answer not in {"y", "yes"}:
            print("Deployment cancelled; no changes made.")
            return 0
    else:
        print("Confirmation skipped (--yes); deployment begins now.", flush=True)

    # The operator may spend time reviewing the preview. A changed active
    # candidate makes that preview stale, so refuse before writing a receipt.
    try:
        current_active = active_remote_candidate(
            read_remote_registry_entry(server, server.managed_root, bot.name)
        )
    except (OSError, subprocess.CalledProcessError, ValueError) as exc:
        print(f"deploy error: cannot recheck remote state: {exc}", file=sys.stderr)
        return 2
    if current_active != active:
        print(
            "deploy error: active candidate changed during review; run apply again", file=sys.stderr
        )
        return 2
    if _compare_with_running(args, bot, server, plan, active) != against_running:
        print("deploy error: the bot changed during review; run apply again", file=sys.stderr)
        return 2

    try:
        receipt_root = args.receipt_dir or _local_deploy_receipt_root(manifest.repository)
        receipt_path, receipt = create_deploy_receipt(receipt_root, manifest, plan)
    except (OSError, ValueError, UnicodeError) as exc:
        print(f"deploy error: cannot write plan receipt: {exc}", file=sys.stderr)
        return 2

    receipt["status"] = "running"
    try:
        save_deploy_receipt(receipt_path, receipt)
    except OSError as exc:
        print(f"deploy error: cannot start receipt: {exc}", file=sys.stderr)
        return 2
    progress = DeployProgress(plan.steps, verbose=args.verbose)
    warnings: tuple[StartupWarning, ...] = ()
    with progress.watch():
        for index, step in enumerate(plan.steps, start=1):
            progress.step(index - 1, step.label)
            # Units are the steps whose input is text rather than a file, so each is
            # fed on stdin. Writing them to a local temporary first would leave a
            # rendered unit on the operator's disk for no reason.
            stdin = plan.stdin_for(step)
            started = time.monotonic()
            try:
                completed = subprocess.run(
                    step.argv, input=stdin, text=True, check=False, capture_output=True
                )
                returncode = completed.returncode
                detail = [
                    line.strip()
                    for line in (completed.stderr or completed.stdout or "").splitlines()
                    if line.strip()
                ]
                reason = "\n".join(detail[-3:]) if detail else f"exit {returncode}"
            except OSError as exc:
                returncode = None
                reason = str(exc)
            seconds = round(time.monotonic() - started, 2)
            if returncode != 0:
                impact, next_steps = deploy_failure_effect(
                    plan, index - 1, manifest=args.manifest, previous_candidate=active
                )
                progress.fail(index, step.label, reason, impact=impact, next_steps=next_steps)
                receipt["status"] = "failed"
                receipt["failed_step"] = {
                    "index": index,
                    "label": step.label,
                    "exit_code": returncode,
                    "seconds": seconds,
                }
                try:
                    save_deploy_receipt(receipt_path, receipt)
                except OSError as exc:
                    print(
                        f"deploy receipt update failed after step {index}: {exc}; "
                        "inspect server state",
                        file=sys.stderr,
                    )
                    print(f"Receipt: {receipt_path}", file=sys.stderr)
                    return 2
                try:
                    upload_deploy_receipt(manifest.server(plan.server), receipt)
                except (OSError, ValueError, subprocess.CalledProcessError) as exc:
                    print(
                        f"deploy failed and server receipt upload also failed: {exc}; "
                        "inspect server state",
                        file=sys.stderr,
                    )
                print(f"Receipt: {receipt_path}", file=sys.stderr)
                return 1
            receipt["completed_steps"].append(
                {"index": index, "label": step.label, "seconds": seconds}
            )
            progress.step_done(index, step.label, seconds)
            if step.label == VERIFY_STARTED_LABEL:
                warnings = startup_warnings(completed.stdout or "")
                receipt["startup_warnings"] = [
                    {"kind": warning.kind, "line": warning.line} for warning in warnings
                ]
            try:
                save_deploy_receipt(receipt_path, receipt)
            except OSError as exc:
                # The step itself ran; what it left is what stopping before the
                # next one leaves.
                impact, next_steps = deploy_failure_effect(
                    plan, index, manifest=args.manifest, previous_candidate=active
                )
                progress.fail(
                    index,
                    step.label,
                    f"the step succeeded, but its receipt update failed: {exc}",
                    impact=impact,
                    next_steps=("inspect server state before anything else", *next_steps),
                )
                print(f"Receipt: {receipt_path}", file=sys.stderr)
                return 2
    progress.finish()
    for line in startup_warning_lines(receipt.get("startup_warnings", [])):
        print(line)
    receipt["status"] = "deployed"
    try:
        save_deploy_receipt(receipt_path, receipt)
    except OSError as exc:
        print(f"deployed, but receipt update failed: {exc}; inspect server state", file=sys.stderr)
        return 2
    if plan.candidate_digest is not None:
        from ohlryn.deployment import local_store

        bot = manifest.bot(plan.bot)
        assert bot.candidate_root is not None  # noqa: S101 - schema pairs them
        try:
            local_store.write_deploy_ref(bot.candidate_root, plan.bot, plan.candidate_digest)
        except OSError as exc:
            print(
                f"deployed, but recording the local store's deploy ref failed: {exc}; "
                "prune-candidates may not protect this candidate",
                file=sys.stderr,
            )
    try:
        upload_deploy_receipt(manifest.server(plan.server), receipt)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(
            f"deployed, but server receipt upload failed: {exc}; inspect server state",
            file=sys.stderr,
        )
        return 2
    # The deploy has succeeded; a summary that cannot be rendered must not
    # make it look otherwise.
    try:
        summary = deploy_summary_lines(
            plan,
            receipt,
            previous_candidate=active,
            elapsed=progress.total_elapsed(),
            way_back=way_back(plan, manifest=args.manifest, previous_candidate=active),
        )
    except (KeyError, TypeError, ValueError) as exc:
        summary = [f"Deployment complete: {plan.bot} -> {new} (summary unavailable: {exc})"]
    print("\n".join(summary))
    print(f"Receipt: {receipt_path}", flush=True)
    if cleanup_line is not None:
        for line in cleanup_result_lines(server, plan.bot):
            print(line)
    if warnings and args.strict:
        print(
            f"deploy apply --strict: the bot logged {len(warnings)} startup warning(s); "
            "the new release is running",
            file=sys.stderr,
        )
        return 3
    return 0


def run_rollback_command(args: argparse.Namespace) -> int:
    """Swap a bot's active candidate for a retained one, printing the plan
    and running it only when asked -- the same "the plan is the product"
    discipline ``ohlryn deploy`` follows, since this also stops and restarts
    a process holding a live account.

    Candidate choice is not stored in the manifest. The remote registry records
    this rollback; a later apply selects an explicit candidate,
    while ``--candidate`` can explicitly select any locally retained candidate.
    """

    import subprocess

    from ohlryn.application.live.deploy import load_deploy_manifest
    from ohlryn.application.live.deploy_receipt import (
        create_deploy_receipt,
        save_deploy_receipt,
        upload_deploy_receipt,
    )
    from ohlryn.application.live.rollout import build_rollback_plan

    _route_diagnostics_to_stderr()
    try:
        manifest = load_deploy_manifest(args.manifest)
        plan = build_rollback_plan(manifest, args.bot, to=args.to)
    except _live_boundary_errors() as exc:
        print(f"rollback error: {exc}", file=sys.stderr)
        return 2

    try:
        receipt_root = args.receipt_dir or _local_deploy_receipt_root(manifest.repository)
        receipt_path, receipt = create_deploy_receipt(receipt_root, manifest, plan)
    except (OSError, ValueError, UnicodeError) as exc:
        print(f"rollback error: cannot write plan receipt: {exc}", file=sys.stderr)
        return 2

    print(f"bot {plan.bot} -> server {plan.server}; unit {plan.unit_name}")
    print(f"rolling back to candidate {plan.candidate_digest}")
    print(f"release {plan.release}")
    print("steps: check without running -> swap the registry pointer -> restart -> verify active")
    if args.show_commands:
        for index, step in enumerate(plan.steps, start=1):
            print(f"{index:2}. {step.label}")
            print(f"    {shlex.join(step.argv)}")
    print(f"receipt {receipt_path}")
    if not args.yes:
        print("server unchanged: pass --yes to run this plan")
        return 0

    receipt["status"] = "running"
    try:
        save_deploy_receipt(receipt_path, receipt)
    except OSError as exc:
        print(f"rollback error: cannot start receipt: {exc}", file=sys.stderr)
        return 2
    for index, step in enumerate(plan.steps, start=1):
        print(f"running {index}: {step.label}", file=sys.stderr)
        started = time.monotonic()
        try:
            completed = subprocess.run(
                step.argv, input=plan.stdin_for(step), text=True, check=False
            )
            returncode = completed.returncode
        except OSError as exc:
            returncode = None
            print(f"rollback step error: {exc}", file=sys.stderr)
        seconds = round(time.monotonic() - started, 2)
        if returncode != 0:
            receipt["status"] = "failed"
            receipt["failed_step"] = {
                "index": index,
                "label": step.label,
                "exit_code": returncode,
                "seconds": seconds,
            }
            try:
                save_deploy_receipt(receipt_path, receipt)
            except OSError as exc:
                print(
                    f"rollback receipt update failed after step {index}: {exc}; "
                    "inspect server state",
                    file=sys.stderr,
                )
                return 2
            try:
                upload_deploy_receipt(manifest.server(plan.server), receipt)
            except (OSError, ValueError, subprocess.CalledProcessError) as exc:
                print(
                    f"rollback failed and server receipt upload also failed: {exc}; "
                    "inspect server state",
                    file=sys.stderr,
                )
            print(
                f"rollback stopped at step {index} ({step.label}): exit {returncode}",
                file=sys.stderr,
            )
            return 1
        receipt["completed_steps"].append({"index": index, "label": step.label, "seconds": seconds})
        try:
            save_deploy_receipt(receipt_path, receipt)
        except OSError as exc:
            print(
                f"rollback receipt update failed after step {index}: {exc}; inspect server state",
                file=sys.stderr,
            )
            return 2
    receipt["status"] = "deployed"
    try:
        save_deploy_receipt(receipt_path, receipt)
    except OSError as exc:
        print(
            f"rolled back, but receipt update failed: {exc}; inspect server state",
            file=sys.stderr,
        )
        return 2

    from ohlryn.deployment import local_store

    bot = manifest.bot(plan.bot)
    assert bot.candidate_root is not None  # noqa: S101 - schema pairs them
    assert plan.candidate_digest is not None  # noqa: S101 - always set by build_rollback_plan
    try:
        local_store.write_deploy_ref(bot.candidate_root, plan.bot, plan.candidate_digest)
    except OSError as exc:
        print(
            f"rolled back, but recording the local store's deploy ref failed: {exc}; "
            "prune-candidates may not protect this candidate",
            file=sys.stderr,
        )
    try:
        upload_deploy_receipt(manifest.server(plan.server), receipt)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(
            f"rolled back, but server receipt upload failed: {exc}; inspect server state",
            file=sys.stderr,
        )
        return 2
    print(f"rolled back to {plan.candidate_digest}; future apply requires an explicit candidate")
    return 0


def run_build_candidate_command(args: argparse.Namespace) -> int:
    """Build, verify and seal one candidate; print the verdict, its backtest and what next."""

    import subprocess

    from ohlryn.application.live.build_candidate import build_candidate_for_bot
    from ohlryn.application.live.candidate_progress import CandidateProgress
    from ohlryn.application.live.deploy import load_deploy_manifest
    from ohlryn.application.live.operator_summary import (
        NO_BACKTEST_LINE,
        full_performance_lines,
        performance_table,
        server_data_sentence,
        short_digest,
    )

    _route_diagnostics_to_stderr()
    progress = CandidateProgress(args.bot, verbose=args.verbose)
    bot = None
    try:
        manifest = load_deploy_manifest(args.manifest)
        bot = manifest.bot(args.bot)
        if bot.is_local:
            server = None
        else:
            assert bot.server is not None  # noqa: S101 - parsed remote bots name a server
            server = manifest.server(bot.server)
        built = build_candidate_for_bot(
            bot,
            server=server,
            backend=args.engine,
            engine_source=args.engine_source,
            backtest=manifest.candidate_backtest,
            progress=progress,
        )
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        reason = str(exc)
        if isinstance(exc, subprocess.CalledProcessError) and exc.stderr:
            error_lines = (
                exc.stderr.decode(errors="replace") if isinstance(exc.stderr, bytes) else exc.stderr
            )
            reason = next(
                (line for line in reversed(error_lines.splitlines()) if line.strip()), reason
            )
        progress.fail(progress.stage or 1, "server" if progress.stage == 4 else "local", reason)
        _keep_build_record(bot, progress, None)
        return 2
    except _live_boundary_errors() as exc:
        progress.fail(progress.stage or 1, "server" if progress.stage == 4 else "local", str(exc))
        _keep_build_record(bot, progress, None)
        return 2
    _keep_build_record(bot, progress, built.candidate_digest)

    print(
        f"\nCandidate ready (not deployed) · built in {progress.total_elapsed()} · "
        f"{short_digest(built.candidate_digest, verbose=args.verbose)}"
    )
    summary = built.summary
    backend = None if summary is None else summary.get("backend")
    if summary is None:
        print(f"{NO_BACKTEST_LINE} (backtest = false in {args.manifest})")
    elif backend is None:
        print("Verification backtest (local; a check, not a forecast):")
    else:
        # A provider's local build tag is in --verbose; the release is what
        # tells one provider from another at a glance.
        version = backend["version"] if args.verbose else backend["version"].split("+", 1)[0]
        print(
            f"Verification backtest (local, {backend['name']} {version}; a check, not a forecast):"
        )
    if summary is not None:
        for line in performance_table([(None, summary)]):
            print(line)
    if args.verbose:
        print(f"Candidate: {built.candidate_digest}")
        print(f"Capsule: {built.capsule_digest}")
        print("Market data:")
        local = built.local_inputs
        if local is not None:
            print(f"  Local: {len(local['files'])} files · {local['data_digest']}")
        if built.server_data is not None:
            print(f"  {server_data_sentence(built.server_data)}")
        if summary is not None:
            print("Full report metrics:")
            for line in full_performance_lines(summary):
                print(line)
        print(f"Candidate store: {manifest.bot(args.bot).candidate_root}")
    deploy_command = f"ohlryn deploy apply --deploy {args.manifest} --bot {args.bot}"
    print(f"Next: {deploy_command} --candidate {built.candidate_digest}")
    plan_command = f"ohlryn deploy plan --deploy {args.manifest} --bot {args.bot}"
    print(f"Optional preview: {plan_command} --candidate {built.candidate_digest}")
    return 0


def _keep_build_record(
    bot: BotDeployment | None, progress: CandidateProgress, candidate_digest: str | None
) -> None:
    """Write the build's stage record into its candidate store; never fail the build."""

    from ohlryn.deployment import local_store

    if bot is None or bot.candidate_root is None:
        return
    if not progress.started:
        return  # Refused before any stage began: nothing was timed or touched.
    try:
        local_store.publish_build_record(bot.candidate_root, progress.record(candidate_digest))
    except (OSError, ValueError, TypeError) as exc:
        print(f"build record not kept: {exc}", file=sys.stderr)


def run_candidate_data_command(args: argparse.Namespace) -> int:
    """Machine-readable data identity with human progress on stderr."""

    import json

    from ohlryn.acquisition import AcquisitionError
    from ohlryn.application.live.candidate_data import prepare_candidate_data

    try:
        membership = (
            None
            if args.universe_membership is None
            else json.loads(args.universe_membership.read_text(encoding="utf-8"))
        )
        result = prepare_candidate_data(
            args.config,
            data_dir=args.data,
            snapshot_dir=args.snapshot,
            acquire=not args.no_download,
            universe_membership=membership,
        )
    except (AcquisitionError, OSError, ValueError, KeyError, TypeError) as exc:
        print(f"candidate-data error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


def run_candidate_resume_check_command(args: argparse.Namespace) -> int:
    """Each strategy's outcome as JSON on stdout; a mismatch fails the command."""

    import json
    from contextlib import redirect_stdout

    from ohlryn.application.live.candidate_resume import check_candidate_resume

    _route_diagnostics_to_stderr()
    try:
        # A strategy may print; only the outcome is this command's stdout.
        with redirect_stdout(sys.stderr):
            outcomes = check_candidate_resume(args.config, data_dir=args.data)
    except _boundary_errors() + (ValueError, KeyError, TypeError) as exc:
        print(f"candidate-resume-check error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(outcomes, sort_keys=True))
    return 0


def run_candidate_setup_check_command(args: argparse.Namespace) -> int:
    """The assembled strategies as JSON on stdout; one that does not assemble fails."""

    import json
    from contextlib import redirect_stdout

    from ohlryn.application.live.candidate_setup import check_candidate_setup

    _route_diagnostics_to_stderr()
    try:
        with redirect_stdout(sys.stderr):
            assembled = check_candidate_setup(args.config, data_dir=args.data)
    except _boundary_errors() + (ValueError, KeyError, TypeError) as exc:
        print(f"candidate-setup-check error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(assembled))
    return 0


def run_prune_candidates_command(args: argparse.Namespace) -> int:
    """Delete run artifacts for candidates nothing currently deploys.

    "Currently deploys" is the union of two sources: each store's own
    ``refs/`` markers (``local_store.read_deploy_refs``, written by
    ``ohlryn deploy`` on every real ``--yes`` run -- the only source
    available for a local, no-server bot), and, for every server-bound bot,
    that bot's ACTUAL remote registry entry read live over ssh (pending,
    active, and every retained rollback target). The local ref alone is not
    enough: it only ever names one digest (whatever this manifest last
    activated), while the remote registry can hold several retained rollback
    targets that a redeploy or an ``ohlryn rollback`` made current at some
    point this manifest's local state never recorded. Trusting only the
    local ref pruned a real rollback target's run artifact during this
    Work Brief's own Q6 rehearsal.

    A ``candidate_root`` may also be shared by more than one deploy manifest
    (a paper and a live copy of the same bot, say); trusting only the
    manifest passed here would delete run artifacts the OTHER manifest's bot
    still has deployed -- the local ref-marker source already covers this,
    since it reads the store's own state rather than this one manifest.

    If a server-bound bot's remote registry cannot be read (host down, ssh
    misconfigured), that store's prune is refused outright rather than
    proceeding with a keep-set known to be incomplete: an under-report here
    deletes something still in use, which is worse than not pruning at all
    this run.
    """

    import subprocess

    from ohlryn.application.live.deploy import load_deploy_manifest
    from ohlryn.application.live.remote_materialize import (
        read_remote_registry_entry,
        registry_candidate_digests,
    )
    from ohlryn.deployment import local_store

    try:
        manifest = load_deploy_manifest(args.manifest)
    except _live_boundary_errors() as exc:
        print(f"prune-candidates error: {exc}", file=sys.stderr)
        return 2

    roots = {bot.candidate_root for bot in manifest.bots.values() if bot.candidate_root is not None}

    if not roots:
        print("no candidate-mode bots in this manifest; nothing to prune")
        return 0

    exit_code = 0
    for root in sorted(roots):
        keep_digests = set(local_store.read_deploy_refs(root).values())
        root_readable = True
        for bot in manifest.bots.values():
            if bot.candidate_root != root or bot.is_local:
                continue
            server = manifest.servers[bot.server or ""]
            try:
                entry = read_remote_registry_entry(server, server.managed_root, bot.name)
            except (OSError, subprocess.CalledProcessError, ValueError) as exc:
                print(
                    f"prune-candidates error: could not read bots.{bot.name}'s remote "
                    f"registry over ssh ({exc}); refusing to prune {root} without its "
                    "full keep-set",
                    file=sys.stderr,
                )
                root_readable = False
                continue
            if entry is not None:
                keep_digests.update(registry_candidate_digests(entry))
        if not root_readable:
            exit_code = 1
            continue
        result = local_store.prune_unreferenced_run_artifacts(
            root, keep_digests=frozenset(keep_digests)
        )
        if not result.pruned and not result.failed:
            print(f"nothing to prune under {root}")
        for digest in result.pruned:
            print(f"pruned run artifact {digest} under {root}")
        for digest, reason in result.failed:
            print(f"prune-candidates error: {digest} under {root}: {reason}", file=sys.stderr)
            exit_code = 1
        try:
            runtime = local_store.prune_verify_runtime(root, keep_digests=frozenset(keep_digests))
        except (OSError, ValueError) as exc:
            print(f"prune-candidates error: {root}'s verify runtime: {exc}", file=sys.stderr)
            exit_code = 1
            continue
        if runtime is None:
            print(f"verify runtime under {root} is in use by a build; left as it is")
        for kind in ("releases", "wheels", "dependencies"):
            for name in (runtime or {}).get(kind, {}).get("removable", ()):
                print(f"pruned verify runtime {kind[:-1]} {name} under {root}")
    return exit_code


def _pyproject_tool(directory: Path) -> dict:
    import tomllib

    try:
        document = tomllib.loads((directory / "pyproject.toml").read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    return document.get("tool", {})


def run_provider_init_command(args: argparse.Namespace) -> int:
    from ohlryn.project_init import init_provider

    return init_provider(args.project, args.crate, args.name)


def run_provider_build_command(args: argparse.Namespace) -> int:
    from ohlryn.project import ProjectSettingsError
    from ohlryn.provider_build import ProviderBuildError, build, find_provider_workspace

    project = args.project
    try:
        if "provider" not in (_pyproject_tool(project).get("ohlryn") or {}):
            found = find_provider_workspace(project)
            if found is not None and len(found[1]) == 1:
                project = found[1][0]
        wheel = build(project, install=not args.no_install, out=args.out)
    except (ProviderBuildError, ProjectSettingsError) as exc:
        print(f"provider build error: {exc}", file=sys.stderr)
        return 2
    print(f"built {wheel}")
    if not args.no_install:
        print("installed; select it with --engine rust")
    return 0


def run_reference_refresh_command(args: argparse.Namespace) -> int:
    """Refresh one bot's reference once, logging every strategy's outcome.

    Success, skip and failure all leave a line, and so does a bot with nothing to
    refresh: a timer whose journal is silent cannot be told from one that never
    ran. The exit status is what makes a failure visible to the service manager.
    """

    from ohlryn.application.reference.producer import refresh_bot
    from ohlryn.application.root import OhlrynRootError, resolve_ohlryn_root
    from ohlryn.config import parse_jsonc

    _route_diagnostics_to_stderr()
    logger = logging.getLogger("ohlryn.reference")
    try:
        root = resolve_ohlryn_root("server", override=args.root)
        document = parse_jsonc(args.config.read_text(encoding="utf-8"))
        if not isinstance(document, dict):
            raise ValueError(f"{args.config} is not a bot document")
        reference_dir = root.reference / args.bot
        reference_dir.mkdir(parents=True, exist_ok=True)
    except (OhlrynRootError, OSError, ValueError) as exc:
        logger.error("reference refresh failed for %s: %s", args.bot, exc)
        return 1

    results: dict[str, tuple[bool, str, str]] = {}

    def record(result) -> None:
        results[result.strategy_id] = (result.success, result.state, result.reason)
        logger.log(
            logging.INFO if result.success else logging.ERROR,
            "reference %s/%s: %s%s",
            args.bot,
            result.strategy_id,
            result.state,
            f" ({result.reason})" if result.reason else "",
        )
        for warning in result.warnings:
            logger.warning("reference %s/%s: %s", args.bot, result.strategy_id, warning)

    try:
        refresh_bot(
            document,
            args.bot,
            reference_dir,
            config_root=args.config.resolve().parent,
            data_directory=root.data,
            result_sink=record,
        )
    except Exception as exc:  # the unit's exit status is the only report
        logger.error("reference refresh failed for %s: %s", args.bot, exc)
        return 1
    failed = sorted(sid for sid, (success, _state, _reason) in results.items() if not success)
    if failed:
        logger.error("reference refresh failed for %s: %s", args.bot, ", ".join(failed))
        return 1
    if not results:
        logger.info("reference refresh for %s: nothing to refresh", args.bot)
        return 0
    summary = ", ".join(f"{sid}={state}" for sid, (_ok, state, _reason) in sorted(results.items()))
    logger.info("reference refresh completed for %s: %s", args.bot, summary)
    return 0


def run_reference_adopt_command(args: argparse.Namespace) -> int:
    """Adopt the vendor read a strategy's reference refresh refused."""

    from ohlryn.application.reference.producer import adopt_vendor_read
    from ohlryn.application.root import OhlrynRootError, resolve_ohlryn_root

    try:
        root = resolve_ohlryn_root("server", override=args.root)
        adopted = adopt_vendor_read(root.reference / args.bot, args.strategy, at=datetime.now(UTC))
    except (OhlrynRootError, OSError, ValueError) as exc:
        print(f"reference adopt error: {exc}", file=sys.stderr)
        return 1
    gaps = ", ".join(f"{symbol} up to {gap:.4%}" for symbol, gap in sorted(adopted.items()))
    print(f"{args.bot}/{args.strategy}: adopted {gaps}; the next refresh writes it")
    return 0


def run_universe_metadata_command(args: argparse.Namespace) -> int:
    """Explicit preparation only: backtest never calls this network path."""
    import json

    from ohlryn.acquisition import AcquisitionError, TransferPolicy
    from ohlryn.application.root import OhlrynRootError, resolve_ohlryn_root
    from ohlryn.instrument_classification import store_binance_universe_metadata

    try:
        data_dir = args.data or resolve_ohlryn_root("local").data
        if args.announcements is not None:
            from ohlryn.universe_announcements import import_binance_announcements

            path = import_binance_announcements(
                args.announcements, data_dir=data_dir, venue=args.venue
            )
            print(f"Binance announcement evidence (not exchangeInfo) -> {path}")
            return 0
        if args.input is not None:
            payload = json.loads(args.input.read_text(encoding="utf-8"))
        else:
            from ohlryn.acquisition.binance._instruments import (
                FUTURES_EXCHANGE_INFO_URL,
                read_exchange_info,
            )
            from ohlryn.acquisition.transfer import open_client

            policy = TransferPolicy()
            with open_client(policy) as client:
                payload = read_exchange_info(
                    client, url=FUTURES_EXCHANGE_INFO_URL, symbol=None, policy=policy
                )
        path = store_binance_universe_metadata(payload, data_dir=data_dir, venue=args.venue)
    except (AcquisitionError, OhlrynRootError, ValueError, OSError) as exc:
        print(f"universe metadata error: {exc}", file=sys.stderr)
        return 2
    print(f"Binance universe metadata -> {path}")
    return 0


def run_data_legacy_command(args: argparse.Namespace) -> int:
    """Classify the older layouts' files; nothing is changed."""

    from ohlryn.application.data_legacy import run_data_legacy
    from ohlryn.application.root import OhlrynRootError, resolve_ohlryn_root

    try:
        data_dir = args.data if args.data is not None else resolve_ohlryn_root("local").data
    except OhlrynRootError as exc:
        print(f"data error: {exc}", file=sys.stderr)
        return 2
    return run_data_legacy(Path(data_dir))


def run_download_command(args: argparse.Namespace) -> int:
    """Plan all batches and execute bounded jobs with one progress renderer."""
    if args.source in _EQUITY_SOURCES:
        from ohlryn.application.equity_download import run_equity_download

        return run_equity_download(args)
    if args.source == _MACRO_SOURCE:
        from ohlryn.application.macro_download import run_macro_download

        return run_macro_download(args)
    if args.config and args.source is None:
        return _run_config_download(args)
    if args.full:
        print(
            "download error: --full is read by an equity vendor's --source and fred only",
            file=sys.stderr,
        )
        return 2
    from ohlryn.application.download import run_download

    return run_download(args)


def _run_config_download(args: argparse.Namespace) -> int:
    """Everything the configs declare: stock layers and macro series, then exchange candles."""

    from ohlryn.application.config_data import ConfigDataError, plan_config_data, run_config_data
    from ohlryn.application.download import run_download
    from ohlryn.application.root import OhlrynRootError

    try:
        plan = plan_config_data(args.config, data_dir=args.data)
        start = None if args.start is None else _parse_utc_moment(args.start, label="--start")
    except (ConfigDataError, OhlrynRootError, ValueError) as exc:
        print(f"download error: {exc}", file=sys.stderr)
        return 2
    if args.full and plan.empty:
        print(
            "download error: --full is read for the equity vendors and macro series a config "
            "declares, and this one declares none",
            file=sys.stderr,
        )
        return 2
    vendor = run_config_data(plan, full=bool(args.full), start=start)
    if not plan.market_strategies:
        return vendor
    return max(vendor, run_download(args))


# The keyed US equity vendors; kept apart from the candle downloaders above
# because their symbols are tickers and their layer is the source's own.
_EQUITY_SOURCES: tuple[str, ...] = ("eodhd", "massive")
# Published macro series; named by code, written under the source's own macro directory.
_MACRO_SOURCE = "fred"


# Named here rather than imported at module scope so ``--help`` and every other
# command avoid loading the network client before it is needed.
_DOWNLOADERS: dict[str, str] = {
    "binance": "download_binance_candles",
    "bybit": "download_bybit_candles",
    "hyperliquid": "download_hyperliquid_candles",
    "okx": "download_okx_candles",
}

# Only the two venues whose published instrument information this package reads.
# A source absent here is said so rather than passed over in silence.
_INSTRUMENT_DOWNLOADERS: dict[str, str] = {
    "binance": "download_binance_instruments",
    "bybit": "download_bybit_instruments",
}


def _resolve_downloader(source: str):
    import ohlryn.acquisition as acquisition

    return getattr(acquisition, _DOWNLOADERS[source])


def _resolve_funding_downloader(source: str):
    if source not in {"binance", "bybit", "okx"}:
        return None
    from ohlryn import acquisition

    return getattr(acquisition, f"download_{source}_funding_rate")


def _resolve_instrument_downloader(source: str):
    import ohlryn.acquisition as acquisition

    name = _INSTRUMENT_DOWNLOADERS.get(source)
    return None if name is None else getattr(acquisition, name)


def _parse_utc_moment(value: str, *, label: str) -> datetime:
    """Read a bare UTC day or an explicit UTC timestamp.

    A bare day is the common case for a download window and reads as its start
    instant; anything with a time has to state UTC so the window a caller wrote
    down does not depend on the machine that ran it.
    """

    if not isinstance(value, str):
        raise ValueError(f"{label} must be a date or UTC timestamp string")
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        pass
    else:
        return datetime(parsed.year, parsed.month, parsed.day, tzinfo=UTC)
    if not value.endswith("Z"):
        raise ValueError(f"{label} must be YYYY-MM-DD or an ISO-8601 UTC timestamp ending in Z")
    try:
        return datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as exc:
        raise ValueError(f"{label} must be a valid ISO-8601 UTC timestamp") from exc


def _load_spec(path: Path, strategy_ids: list[str] | None = None):
    from ohlryn.backtest._validation import SpecValidationError
    from ohlryn.backtest.engine.assembly import EngineAssemblyError
    from ohlryn.config import load_backtest_spec_file

    try:
        return load_backtest_spec_file(path, strategy_ids=strategy_ids)
    except SpecValidationError as exc:
        raise EngineAssemblyError(f"invalid backtest config: {exc}") from exc


def _parse_utc_timestamp(value: str) -> datetime:
    from ohlryn.backtest.engine.assembly import EngineAssemblyError

    if type(value) is not str or not value.endswith("Z"):
        raise EngineAssemblyError(
            "created_at must be an explicit ISO-8601 UTC timestamp ending in Z"
        )
    try:
        return datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as exc:
        raise EngineAssemblyError("created_at must be a valid ISO-8601 UTC timestamp") from exc


def run_init_command(args: argparse.Namespace) -> int:
    from ohlryn.project_init import init_project

    return init_project(args.path)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if not hasattr(args, "func"):
        parser.print_help()
        return 0

    if getattr(args, "manifest", ...) is None:
        try:
            args.manifest = _default_deploy_path()
        except DeployManifestAmbiguous as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
