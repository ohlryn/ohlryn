"""Candidate rollout plans under the v2 manifest contract."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shlex
import subprocess
from dataclasses import replace
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import pytest
from _bot_configs import BOT, write_bot
from _deployment_fixtures import project, reused_capsule, verification_run, wheel
from test_deployment_contract import attestation_fixture

from ohlryn.application.live.deploy import (
    BotDeployment,
    DeployManifest,
    MonitorSettings,
    ServerSettings,
)
from ohlryn.application.live.deploy_receipt import create_deploy_receipt, upload_deploy_receipt
from ohlryn.application.live.errors import LiveConfigError
from ohlryn.application.live.remote_materialize import MATERIALIZE_STEP_LABEL
from ohlryn.application.live.rollout import build_deploy_plan
from ohlryn.deployment import build_capsule, local_store, read_artifact, runtime_target, seal
from ohlryn.deployment.builder import EngineWheel

_SHIP_CAPSULE = "ship the capsule and candidate.json (verified by bytes)"
_SHIP_RUN = "ship the verified run manifest (verified by bytes)"


def _shipment(step) -> tuple[dict[str, str], str, str, str, dict[str, str]]:
    """Sources, host, target directory, mode and expected digests of one shipment."""

    sources = dict(json.loads(step.argv[4]))
    receiver = step.argv[step.argv.index("ssh") :]
    remote = shlex.split(receiver[2])
    return sources, receiver[1], remote[3], remote[4], dict(json.loads(remote[6]))


@pytest.fixture(autouse=True)
def _remove_cli_logging_handler_after_test():
    """CLI entry points bind stderr; do not retain pytest's closed capture stream."""

    from ohlryn.application.live.runtime_logs import OWNED

    yield
    logger = logging.getLogger("ohlryn")
    for handler in [item for item in logger.handlers if getattr(item, OWNED, False)]:
        logger.removeHandler(handler)


def _candidate(tmp_path: Path, document: dict | None = None) -> tuple[Path, dict]:
    document = BOT if document is None else document

    def build(root: Path) -> Path:
        engine = EngineWheel.from_path(wheel(root / "engine"), git_ref="a" * 40)
        strategy = wheel(root / "strategy", "external", name="sample_strategy", version="1")
        source = project(root / "project", engine.path)
        write_bot(source, document, name="bot.json")
        build_capsule(
            source,
            root / "capsule",
            engine=engine,
            target=runtime_target(),
            source_roots=[],
            strategy_wheel=strategy,
            documents=["bot.json"],
        )
        return root / "capsule"

    built = reused_capsule(
        tmp_path / "capsule", ("deploy-bot", json.dumps(document, sort_keys=True)), build
    )
    capsule = read_artifact(built / "capsule.json")
    run, run_files = verification_run(tmp_path / "run")
    candidate = seal(
        {
            "kind": "deployment-candidate",
            "capsule": capsule,
            "attestation": attestation_fixture(capsule, run_files),
        }
    )
    store = tmp_path / "store"
    local_store.publish_capsule(store, built)
    local_store.publish_candidate(store, candidate)
    local_store.publish_run_artifact(store, candidate["digest"], run)
    return store, candidate


def _manifest(tmp_path: Path, store: Path, *, local: bool = False) -> DeployManifest:
    server = ServerSettings(
        name="prod",
        host="ops@example",
        release_root=None,
        service_user="ohlryn",
        executable="ohlryn",
        managed_root=PurePosixPath("/srv/ohlryn/runtime"),
        reference_root=PurePosixPath("/srv/ohlryn/reference"),
    )
    environment_file = tmp_path / "bot.env"
    environment_file.write_text("BINANCE_API_KEY=x\n", encoding="utf-8")
    environment_file.chmod(0o600)
    environment_digest = hashlib.sha256(environment_file.read_bytes()).hexdigest()
    bot = BotDeployment(
        name="bot_a",
        config=tmp_path / "bot.json",
        live=None,
        server="local" if local else "prod",
        serving=None,
        log_level=None,
        enabled=True,
        env_files=(Path(f"/srv/ohlryn/bot-a/environment-{environment_digest}"),),
        unit_name="ohlryn-bot-a.service",
        sources=(),
        candidate_root=store,
        environment_file=environment_file,
    )
    return DeployManifest(
        path=tmp_path / "deploy.toml",
        repository=tmp_path,
        monitor=MonitorSettings("127.0.0.1", ("http://127.0.0.1:5173",)),
        servers={"prod": server},
        bots={"bot_a": bot},
    )


def _plan(tmp_path: Path):
    store, candidate = _candidate(tmp_path)
    manifest = _manifest(tmp_path, store)
    plan = build_deploy_plan(
        manifest,
        "bot_a",
        environment_files=(manifest.bot("bot_a").environment_file,),
        candidate_digest=candidate["digest"],
    )
    return plan, candidate


def test_candidate_plan_checks_before_activate_and_restart(tmp_path: Path) -> None:
    plan, candidate = _plan(tmp_path)
    labels = [step.label for step in plan.steps]

    assert MATERIALIZE_STEP_LABEL in labels
    assert labels.index("assemble the new release without running it") < labels.index(
        "register and activate the candidate for bot_a"
    )
    assert labels.index("verify the needrestart exclusion") < labels.index(
        "restart the bot on the new release"
    )
    assert plan.candidate_digest == candidate["digest"]


def test_candidate_plan_waits_for_the_bot_to_finish_starting(tmp_path: Path) -> None:
    from ohlryn.application.live.rollout import VERIFY_STARTED_LABEL

    plan, _candidate_document = _plan(tmp_path)

    assert plan.steps[-1].label == VERIFY_STARTED_LABEL


def test_a_plan_that_starts_the_bot_arms_a_runtime_never_armed(tmp_path: Path) -> None:
    """새 봇을 시작하는 plan은 재시작 직전에, 한 번도 켜지 않은 안전 잠금을 켠다."""

    from ohlryn.application.live.rollout import ARM_NEW_RUNTIME_LABEL

    plan, candidate = _plan(tmp_path)
    labels = [step.label for step in plan.steps]

    assert labels.index(ARM_NEW_RUNTIME_LABEL) + 1 == labels.index(
        "restart the bot on the new release"
    )
    argv = plan.steps[labels.index(ARM_NEW_RUNTIME_LABEL)].argv
    release = candidate["capsule"]["digest"]
    words = shlex.split(argv[-1])
    assert f"/srv/ohlryn/runtime/releases/{release}/bin/python" in words
    assert "/srv/ohlryn/bot-a" in words


def test_a_bot_declared_off_is_not_armed(tmp_path: Path) -> None:
    from dataclasses import replace

    from ohlryn.application.live.rollout import ARM_NEW_RUNTIME_LABEL

    store, candidate = _candidate(tmp_path)
    manifest = _manifest(tmp_path, store)
    manifest.bots["bot_a"] = replace(manifest.bot("bot_a"), enabled=False)

    plan = build_deploy_plan(
        manifest,
        "bot_a",
        environment_files=(manifest.bot("bot_a").environment_file,),
        candidate_digest=candidate["digest"],
    )

    assert ARM_NEW_RUNTIME_LABEL not in [step.label for step in plan.steps]


def _arm(runtime: Path) -> tuple[str, bool]:
    import sys

    from ohlryn.application.live.deploy import ServerSettings
    from ohlryn.application.live.rollout import _arm_new_runtime_step

    launched = runtime.parent / "launched"
    launched.unlink(missing_ok=True)
    python = runtime.parent / "python"
    python.write_text(
        f'#!/bin/sh\ntouch {shlex.quote(str(launched))}\nexec {shlex.quote(sys.executable)} "$@"\n'
    )
    python.chmod(0o755)
    root = PurePosixPath(runtime.parent.as_posix())
    server = ServerSettings("s", "s", None, "ops", "ohlryn", root / "runtime", root / "reference")
    step = _arm_new_runtime_step(
        server, SimpleNamespace(name=runtime.name), PurePosixPath(python.as_posix())
    )
    finished = subprocess.run(
        ["sh", "-c", step.argv[2]], check=True, capture_output=True, text=True
    )
    return finished.stdout, launched.exists()


def _latch(runtime: Path):
    import asyncio

    from ohlryn.application.live.safety import LedgerSafetyRepository

    return asyncio.run(LedgerSafetyRepository(runtime).status())


def test_the_arm_step_arms_only_a_runtime_that_has_no_latch(tmp_path: Path) -> None:
    import asyncio

    from ohlryn.application.live.safety import LedgerSafetyRepository

    runtime = tmp_path / "bot-a"

    output, launched = _arm(runtime)
    armed = _latch(runtime)
    assert launched and "armed a runtime that was never armed" in output
    assert armed.exposure_allowed and armed.revision == 1

    assert _arm(runtime)[1] is False
    assert _latch(runtime) == armed

    halted = asyncio.run(
        LedgerSafetyRepository(runtime).halt(
            trigger="operator", source="test", reason="account observation degraded"
        )
    )
    assert _arm(runtime)[1] is False
    assert _latch(runtime) == halted


def test_the_arm_step_sees_a_halt_a_running_bot_has_not_checkpointed(tmp_path: Path) -> None:
    import asyncio
    import sqlite3

    from ohlryn.application.live.safety import LedgerSafetyRepository

    runtime = tmp_path / "bot-a"
    runtime.mkdir()
    running = sqlite3.connect(runtime / "trades.db")
    running.execute("PRAGMA journal_mode = WAL")
    running.execute("CREATE TABLE trades (id INTEGER)")
    halted = asyncio.run(
        LedgerSafetyRepository(runtime).halt(trigger="operator", source="test", reason="stop")
    )

    assert _arm(runtime)[1] is False
    assert _latch(runtime) == halted
    running.close()


def test_the_arm_step_arms_a_ledger_that_never_held_a_latch(tmp_path: Path) -> None:
    from ohlryn.application.live.trade_store import SqliteTradeStore

    runtime = tmp_path / "bot-a"
    runtime.mkdir()
    store = SqliteTradeStore(runtime / "trades.db")
    store.close()

    output, launched = _arm(runtime)

    assert launched and "armed a runtime that was never armed" in output
    assert _latch(runtime).exposure_allowed


@pytest.mark.parametrize("damage", ["row", "file", "permissions"])
def test_the_arm_step_leaves_a_latch_it_cannot_read(tmp_path: Path, damage: str) -> None:
    import sqlite3

    from ohlryn.application.live.safety import SAFETY_STATE_KEY

    runtime = tmp_path / "bot-a"
    _arm(runtime)
    ledger = runtime / "trades.db"
    if damage == "row":
        connection = sqlite3.connect(ledger)
        connection.execute(
            "UPDATE control_state SET value = ? WHERE key = ?", ("{not json", SAFETY_STATE_KEY)
        )
        connection.commit()
        connection.close()
    elif damage == "file":
        ledger.write_bytes(b"not a database" * 100)
    else:
        ledger.chmod(0)

    output, _launched = _arm(runtime)

    assert "never armed" not in output
    assert not _latch(runtime).exposure_allowed


#: The signal timeout in these tests, shorter than the real one so a silent bot
#: does not cost two minutes of scripted seconds; still past every ``ready_at``.
_TEST_TIMEOUT = 45

#: How the scenarios below behave, one second of the check per `sleep`.
#: ``ready_at``: the tick from which this invocation's journal holds the line.
#: ``inactive_at``/``new_pid_at``: when the unit leaves `active` or swaps process.
_STARTUP_SCENARIOS = {
    "ready": {"ready_at": 8},
    "ready-late": {"ready_at": 40},
    # The 2026-10-04 deploy: recovery refused the checkpoint at about eight
    # seconds and the process was gone at twelve, two seconds after the old
    # ten-second check had called it deployed.
    "exits-after-12s": {"inactive_at": 12},
    "restarted": {"new_pid_at": 3},
    "alive-but-silent": {},
    "an-earlier-run-was-ready": {"ready_at": 0, "invocation": "inv-old"},
}


def _run_startup_check(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    step,
    scenario: str,
    journal: str = "",
    earlier: str = "",
) -> tuple[subprocess.CompletedProcess[str], int]:
    """Run the step's script here, against a scripted systemd and journal."""

    from ohlryn.application.live.config import LIVE_RUN_READY_LINE

    behaviour = _STARTUP_SCENARIOS[scenario]
    commands = tmp_path / "commands"
    commands.mkdir()
    ticks = tmp_path / "ticks"
    ticks.write_text("0")
    systemctl = commands / "systemctl"
    systemctl.write_text(
        "#!/bin/sh\n"
        'ticks=$(cat "$CHECK_TICKS")\n'
        'if [ "$1" = is-active ]; then\n'
        '  if [ -n "$INACTIVE_AT" ] && [ "$ticks" -ge "$INACTIVE_AT" ]; then\n'
        "    echo activating; exit 3\n"
        "  fi\n"
        "  echo active; exit 0\n"
        "fi\n"
        'case "$3" in\n'
        "  MainPID)\n"
        '    if [ -n "$NEW_PID_AT" ] && [ "$ticks" -ge "$NEW_PID_AT" ]; then echo 222;\n'
        "    else echo 111; fi ;;\n"
        "  InvocationID) echo inv-new ;;\n"
        "  *) echo 0 ;;\n"
        "esac\n"
    )
    journalctl = commands / "journalctl"
    journalctl.write_text(
        "#!/bin/sh\n"
        'ticks=$(cat "$CHECK_TICKS")\n'
        # Every run's lines unless asked for one invocation's, as journald does.
        "match=$READY_INVOCATION\n"
        "filtered=\n"
        'for argument in "$@"; do\n'
        '  case "$argument" in _SYSTEMD_INVOCATION_ID=*) match=${argument#*=}; filtered=1 ;; esac\n'
        "done\n"
        'echo "starting"\n'
        # An earlier run's lines, which only an unfiltered read returns.
        'if [ -z "$filtered" ] && [ -n "$EARLIER_LINES" ]; then\n'
        '  printf "%s\\n" "$EARLIER_LINES"\n'
        "fi\n"
        # What a run logged besides the line, for this invocation only.
        'if [ "$match" = inv-new ] && [ -n "$JOURNAL_LINES" ]; then\n'
        '  printf "%s\\n" "$JOURNAL_LINES"\n'
        "fi\n"
        'if [ "$match" = "$READY_INVOCATION" ] &&\n'
        '   [ -n "$READY_AT" ] && [ "$ticks" -ge "$READY_AT" ]; then\n'
        '  echo "$READY_LINE"\n'
        "fi\n"
    )
    sleep = commands / "sleep"
    sleep.write_text(
        '#!/bin/sh\nticks=$(cat "$CHECK_TICKS")\necho $((ticks + 1)) > "$CHECK_TICKS"\n'
    )
    for command in (systemctl, journalctl, sleep):
        command.chmod(0o755)
    monkeypatch.setenv("PATH", f"{commands}:{os.environ['PATH']}")
    monkeypatch.setenv("CHECK_TICKS", str(ticks))
    monkeypatch.setenv("READY_LINE", LIVE_RUN_READY_LINE)
    monkeypatch.setenv("READY_INVOCATION", behaviour.get("invocation", "inv-new"))
    monkeypatch.setenv("JOURNAL_LINES", journal)
    monkeypatch.setenv("EARLIER_LINES", earlier)
    for name, key in (
        ("READY_AT", "ready_at"),
        ("INACTIVE_AT", "inactive_at"),
        ("NEW_PID_AT", "new_pid_at"),
    ):
        monkeypatch.setenv(name, str(behaviour.get(key, "")))

    ssh, _host, remote = step.argv
    assert ssh == "ssh"
    sudo, non_interactive, *command = shlex.split(remote)
    assert (sudo, non_interactive) == ("sudo", "-n")
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    return result, int(ticks.read_text())


@pytest.mark.parametrize(
    ("scenario", "passes", "seconds"),
    [
        ("ready", True, 10),
        ("ready-late", True, 40),
        ("exits-after-12s", False, 12),
        ("restarted", False, 3),
        ("alive-but-silent", False, _TEST_TIMEOUT),
        ("an-earlier-run-was-ready", False, _TEST_TIMEOUT),
    ],
)
def test_deploy_succeeds_only_once_the_restarted_bot_says_it_finished_starting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
    passes: bool,
    seconds: int,
) -> None:
    """Alive is not started: a run can be up for seconds and then refuse its checkpoint."""

    monkeypatch.setattr(
        "ohlryn.application.live.rollout.STARTUP_SIGNAL_TIMEOUT_SECONDS", _TEST_TIMEOUT
    )
    plan, _candidate_document = _plan(tmp_path)

    result, elapsed = _run_startup_check(tmp_path, monkeypatch, plan.steps[-1], scenario)

    assert (result.returncode == 0) is passes, result.stderr
    assert elapsed == seconds
    if not passes:
        assert result.stderr.strip()


@pytest.mark.parametrize(
    ("scenario", "passes", "warns"),
    [
        ("ready", True, False),
        ("alive-but-silent", True, True),
        ("exits-after-12s", False, False),
        ("restarted", False, False),
    ],
)
def test_rollback_tolerates_only_a_missing_line_from_an_older_release(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
    passes: bool,
    warns: bool,
) -> None:
    """A rollback target may predate the line; a crash or restart still fails it."""

    from ohlryn.application.live.rollout import _verify_running_step

    monkeypatch.setattr(
        "ohlryn.application.live.rollout.STARTUP_SIGNAL_TIMEOUT_SECONDS", _TEST_TIMEOUT
    )
    plan, _candidate_document = _plan(tmp_path)
    step = _verify_running_step(
        SimpleNamespace(host="ops@example"),  # type: ignore[arg-type]
        plan.unit_name,
        require_ready=False,
    )

    result, _elapsed = _run_startup_check(tmp_path, monkeypatch, step, scenario)

    assert (result.returncode == 0) is passes, result.stderr
    assert ("warning:" in result.stderr) is warns


#: A started run's journal as its stream handler writes it: two startup warnings
#: that explain a stuck account, an unrelated error, and ordinary lines.
_STARTUP_JOURNAL = "\n".join(
    (
        "[2026-10-04 00:00:01,000] [INFO] opening the venue",
        "[2026-10-04 00:00:02,000] [WARNING] the venue reports 4 open order(s) this run "
        "does not own; they are observed and left untouched",
        "[2026-10-04 00:00:02,100] [WARNING] PUMP/USDT:USDT: this run's strategies "
        "together hold -1234 and the venue reports 0, a difference of 1234. The venue "
        "remains authoritative",
        "[2026-10-04 00:00:03,000] [ERROR] strategy demo: SubmitOrder was refused",
        "Traceback (most recent call last):",
        "[2026-10-04 00:00:04,000] [INFO] quoted [venue] [WARNING] text is not a level",
    )
)


@pytest.mark.parametrize(
    ("require_ready", "scenario"),
    [(True, "ready"), (False, "ready"), (False, "alive-but-silent")],
    ids=["deploy", "rollback", "rollback-to-a-release-without-the-line"],
)
def test_a_started_bot_reports_its_own_startup_warnings_and_nothing_else(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, require_ready: bool, scenario: str
) -> None:
    """기동 직전 WARNING·ERROR만 그 invocation의 journal에서 텍스트 레벨로 고른다."""

    from ohlryn.application.live.rollout import _verify_running_step

    monkeypatch.setattr(
        "ohlryn.application.live.rollout.STARTUP_SIGNAL_TIMEOUT_SECONDS", _TEST_TIMEOUT
    )
    plan, _candidate_document = _plan(tmp_path)
    step = _verify_running_step(
        SimpleNamespace(host="ops@example"),  # type: ignore[arg-type]
        plan.unit_name,
        require_ready=require_ready,
    )

    result, _elapsed = _run_startup_check(
        tmp_path,
        monkeypatch,
        step,
        scenario,
        journal=_STARTUP_JOURNAL,
        earlier="[2026-10-03 23:00:00,000] [ERROR] the run this one replaced failed",
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == _STARTUP_JOURNAL.splitlines()[1:4]


def test_startup_warnings_name_the_two_that_explain_a_stuck_account_apart() -> None:
    from ohlryn.application.live.rollout import startup_warnings

    warnings = startup_warnings("\n".join(_STARTUP_JOURNAL.splitlines()[1:4]) + "\n\n")

    assert [warning.kind for warning in warnings] == [
        "unowned_venue_orders",
        "position_disagreement",
        "other",
    ]


async def test_the_runs_own_warnings_carry_the_words_a_deploy_names_them_by(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """런타임 경고 문구가 바뀌면 deploy 분류가 조용히 "other"로 떨어진다."""

    from ohlryn.application.live.position_ledger import LivePositionLedger
    from ohlryn.application.live.rollout import startup_warnings
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.application.live.trade_store import SqliteTradeStore
    from ohlryn.live import (
        ExchangePosition,
        ExchangePositionDirection,
        ExchangePositionSide,
        InstrumentSymbols,
    )
    from ohlryn.models.trade import OrderType

    application = LiveApplication.__new__(LiveApplication)
    application._external_order_ids = set()
    application._unowned_conditionals = {}
    application._observed_external_conditionals = {}
    application._manual_exits = None
    application._instrument_symbols = InstrumentSymbols.passthrough()
    application._unmanaged_orders = 0
    store = SqliteTradeStore(tmp_path / "trades.db")
    try:
        with caplog.at_level(logging.WARNING, logger="ohlryn.live"):
            application._remember_external_orders(
                SimpleNamespace(orders=lambda: ()),  # type: ignore[arg-type]
                [
                    SimpleNamespace(
                        symbol="PUMP/USDT:USDT",
                        client_order_id="x",
                        order_id="1",
                        type=OrderType.LIMIT,
                    )
                ],
            )
            LivePositionLedger(store).report_disagreement(
                "PUMP/USDT:USDT",
                ExchangePosition(
                    symbol="PUMP/USDT:USDT",
                    leverage=1.0,
                    mark_price=1.0,
                    avg_price=1.0,
                    position_side=ExchangePositionSide.BOTH,
                    direction=ExchangePositionDirection.SHORT,
                    position_amount=5.0,
                    initial_margin=5.0,
                    maintenance_margin=0.0,
                    unrealized_pnl=0.0,
                ),
            )
    finally:
        store.close()

    lines = "\n".join(f"[t] [WARNING] {record.getMessage()}" for record in caplog.records)
    assert [warning.kind for warning in startup_warnings(lines)] == [
        "unowned_venue_orders",
        "position_disagreement",
    ]


def _apply_with_startup_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stdout: str, *extra: str
) -> tuple[int, dict]:
    from ohlryn.cli import main

    _manifest_document, plan, candidate = _deploy_cli_case(tmp_path, monkeypatch)

    def succeed(argv, **_kwargs):
        last = tuple(argv) == plan.steps[-1].argv
        return subprocess.CompletedProcess(argv, 0, stdout=stdout if last else "", stderr="")

    monkeypatch.setattr(subprocess, "run", succeed)
    monkeypatch.setattr(
        "ohlryn.application.live.deploy_receipt.upload_deploy_receipt",
        lambda _server, _receipt: None,
    )
    monkeypatch.setattr("ohlryn.deployment.local_store.write_deploy_ref", lambda *_args: None)
    receipts = tmp_path / "receipts"
    status = main(
        [
            "deploy",
            "apply",
            "--deploy",
            str(tmp_path / "deploy.toml"),
            "--bot",
            "bot_a",
            "--candidate",
            candidate["digest"],
            "--receipt-dir",
            str(receipts),
            "--yes",
            *extra,
        ]
    )
    receipt = json.loads(next(receipts.glob("*.json")).read_text(encoding="utf-8"))
    return status, receipt


@pytest.mark.parametrize(("strict", "expected"), [(False, 0), (True, 3)], ids=["default", "strict"])
def test_apply_shows_and_keeps_the_startup_warnings_and_fails_on_them_only_when_strict(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    strict: bool,
    expected: int,
) -> None:
    """2026-10-04: 기동 직전 "소유하지 않은 거래소 주문 4개" 경고가 deploy 출력에 없었다."""

    lines = _STARTUP_JOURNAL.splitlines()[1:4]
    status, receipt = _apply_with_startup_output(
        tmp_path, monkeypatch, "\n".join(lines) + "\n", *(["--strict"] if strict else [])
    )

    assert status == expected
    assert receipt["status"] == "deployed"
    assert receipt["startup_warnings"] == [
        {"kind": "unowned_venue_orders", "line": lines[0]},
        {"kind": "position_disagreement", "line": lines[1]},
        {"kind": "other", "line": lines[2]},
    ]
    captured = capsys.readouterr()
    out = captured.out
    assert out.index("Startup warnings (3):") < out.index("Deployment complete:")
    assert (
        out.index("  Venue orders this run does not own:")
        < out.index(f"    {lines[0]}")
        < out.index("  Ledger and venue disagree:")
        < out.index(f"    {lines[1]}")
        < out.index("  Other warnings and errors:")
        < out.index(f"    {lines[2]}")
    )
    assert ("3 startup warning(s)" in captured.err) is strict
    # The summary after the deploy counts them again, without repeating them.
    summary = out[out.index("Deployment complete:") :]
    assert (
        "  Startup warnings: 3, listed above (Venue orders this run does not own: 1; "
        "Ledger and venue disagree: 1; Other warnings and errors: 1)"
    ) in summary
    assert "  To undo: there is no previous candidate to go back to" in summary


def test_apply_without_startup_warnings_says_so_and_succeeds_even_when_strict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    status, receipt = _apply_with_startup_output(tmp_path, monkeypatch, "", "--strict")

    assert status == 0
    assert receipt["startup_warnings"] == []
    assert "Startup warnings: none" in capsys.readouterr().out


def test_candidate_plan_installs_environment_before_doctor(tmp_path: Path) -> None:
    plan, _candidate_document = _plan(tmp_path)
    labels = [step.label for step in plan.steps]

    assert labels.index("install managed environment") < labels.index(
        "assemble the new release without running it"
    )


def test_environment_install_accepts_an_existing_runtime_directory_by_owner(
    tmp_path: Path,
) -> None:
    """An existing runtime directory is held to its owner, not an exact mode.

    Found on a real server: runtime directories an earlier tool made as
    2750 service_user:observer-group were refused by an exact ``700
    owner:owner`` check, although nobody but the owner could write them and
    the environment file itself is installed 0600.
    """

    plan, _candidate_document = _plan(tmp_path)
    labels = [step.label for step in plan.steps]
    command = plan.steps[labels.index("install managed environment")].argv[2]

    assert 'test "$(stat -c %U /srv/ohlryn/bot-a)" = ohlryn' in command
    assert "find /srv/ohlryn/bot-a -maxdepth 0 -perm /022" in command
    assert "%U:%G /srv/ohlryn/bot-a" not in command
    assert "= 700" not in command
    assert "install -m 0600 -o ohlryn -g ohlryn" in command


def test_candidate_plan_prepares_the_server_root_with_sudo_before_shipping(
    tmp_path: Path,
) -> None:
    """Materialize runs as the ssh user, so <root>/runtime must already be its own.

    Found on a real server whose root the old deploy had created as root:root:
    the ssh user could not create <root>/runtime and materialize failed.
    """

    plan, _candidate_document = _plan(tmp_path)
    labels = [step.label for step in plan.steps]
    prepare = plan.steps[labels.index("prepare the server root")]

    assert labels.index("prepare the server root") < labels.index(_SHIP_CAPSULE)
    assert labels.index("prepare the server root") < labels.index(MATERIALIZE_STEP_LABEL)
    assert prepare.argv[0] == "ssh" and prepare.argv[2].startswith("sudo -n ")
    command = prepare.argv[2]
    for directory in (
        "/srv/ohlryn",
        "/srv/ohlryn/runtime",
        "/srv/ohlryn/data",
        "/srv/ohlryn/reference",
    ):
        assert f"install -d -m 0755 -o ohlryn -g ohlryn {directory}" in command
    # An existing directory is left as it is -- never re-owned -- but must be a
    # real directory, not a symlink pointing somewhere else.
    assert "chown" not in command
    assert "test ! -L /srv/ohlryn/runtime" in command


def test_candidate_plan_ships_the_sealed_run_manifest_and_names_it_to_the_bot(
    tmp_path: Path,
) -> None:
    """The bot document is sealed before its verification run exists, so the
    order gate would find no verified_run unless the deploy supplies one."""

    plan, candidate = _plan(tmp_path)
    labels = [step.label for step in plan.steps]
    directory = f"/srv/ohlryn/runtime/verified/{candidate['digest']}"
    sealed = candidate["attestation"]["run_files"]["manifest.json"]

    assert (
        labels.index(_SHIP_CAPSULE)
        < labels.index(_SHIP_RUN)
        < labels.index("assemble the new release without running it")
    )
    sources, host, remote_directory, mode, expected = _shipment(plan.steps[labels.index(_SHIP_RUN)])
    assert host == "ops@example"
    assert (remote_directory, mode) == (directory, "place")
    assert expected == {"manifest.json": sealed}
    assert sources["manifest.json"].endswith(f"runs/{candidate['digest']}/artifact/manifest.json")
    # Only the manifest ships; the run's datasets never leave this machine.
    assert not any(
        "/data/" in " ".join(step.argv) for step in plan.steps if "verified" in step.label
    )

    assert f'Environment="OHLRYN_VERIFIED_RUN={directory}"' in plan.unit_text
    assert f"OHLRYN_VERIFIED_RUN={directory}" in plan.unit_text.split("ExecStart=")[1]
    doctor = plan.steps[labels.index("assemble the new release without running it")].argv[2]
    assert f"--property=Environment=OHLRYN_VERIFIED_RUN={directory}" in doctor


def test_candidate_plan_refuses_a_run_manifest_the_candidate_did_not_seal(
    tmp_path: Path,
) -> None:
    store, candidate = _candidate(tmp_path)
    manifest_path = local_store.run_artifact_directory(store, candidate["digest"]) / "manifest.json"
    manifest_path.chmod(0o600)
    manifest_path.write_text('{"run": "edited"}\n', encoding="utf-8")
    manifest = _manifest(tmp_path, store)

    with pytest.raises(LiveConfigError, match="is not the one its candidate sealed"):
        build_deploy_plan(
            manifest,
            "bot_a",
            environment_files=(manifest.bot("bot_a").environment_file,),
            candidate_digest=candidate["digest"],
        )


def test_candidate_receipt_records_the_shipped_verified_run(tmp_path: Path) -> None:
    store, candidate = _candidate(tmp_path)
    manifest = _manifest(tmp_path, store)
    plan = build_deploy_plan(
        manifest,
        "bot_a",
        environment_files=(manifest.bot("bot_a").environment_file,),
        candidate_digest=candidate["digest"],
    )

    _path, receipt = create_deploy_receipt(tmp_path / "records", manifest, plan)

    assert receipt["verified_runs"] == {
        BOT["strategies"][0]["id"]: f"/srv/ohlryn/runtime/verified/{candidate['digest']}"
    }


def test_a_plan_without_a_backtest_ships_only_the_sealed_candidate_and_records_none(
    tmp_path: Path,
) -> None:
    from test_capsule_only_candidate import capsule_only_candidate

    store, backtested = _candidate(tmp_path)
    candidate = capsule_only_candidate(backtested["capsule"])
    local_store.publish_candidate(store, candidate)
    manifest = _manifest(tmp_path, store)
    plan = build_deploy_plan(manifest, "bot_a", candidate_digest=candidate["digest"])
    directory = f"/srv/ohlryn/runtime/verified/{candidate['digest']}"
    labels = [step.label for step in plan.steps]
    shipping = "ship the sealed candidate evidence, no backtest run (verified by bytes)"

    sources, _host, remote_directory, _mode, _expected = _shipment(
        plan.steps[labels.index(shipping)]
    )
    assert labels.index(shipping) < labels.index("assemble the new release without running it")
    assert remote_directory == directory
    assert set(sources) == {"candidate.json"}
    assert f'Environment="OHLRYN_VERIFIED_RUN={directory}"' in plan.unit_text

    _path, receipt = create_deploy_receipt(tmp_path / "records", manifest, plan)
    assert receipt["verification_backtest"] == "none; sealed without a backtest"
    assert receipt["verified_runs"] == {}


def test_candidate_plan_refuses_a_locally_readable_environment(tmp_path: Path) -> None:
    store, candidate = _candidate(tmp_path)
    manifest = _manifest(tmp_path, store)
    environment = manifest.bot("bot_a").environment_file
    assert environment is not None
    environment.chmod(0o644)

    with pytest.raises(LiveConfigError, match="must have mode 0600"):
        build_deploy_plan(
            manifest,
            "bot_a",
            environment_files=(environment,),
            candidate_digest=candidate["digest"],
        )


def test_candidate_receipt_reads_verified_run_from_the_embedded_document(
    tmp_path: Path,
) -> None:
    document = json.loads(json.dumps(BOT))
    document["strategies"][0]["live"]["verified_run"] = "/verified/run"
    store, candidate = _candidate(tmp_path, document)
    manifest = _manifest(tmp_path, store)
    plan = build_deploy_plan(
        manifest,
        "bot_a",
        environment_files=(manifest.bot("bot_a").environment_file,),
        candidate_digest=candidate["digest"],
    )

    _path, receipt = create_deploy_receipt(tmp_path / "receipts", manifest, plan)

    assert receipt["verified_runs"] == {"demo-momentum": "/verified/run"}
    assert receipt["rollback_unit"] == "/etc/systemd/system/ohlryn-bot-a.service.before"


def test_completed_receipt_is_uploaded_atomically_under_the_server_managed_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan, _candidate_document = _plan(tmp_path)
    store, candidate_document = _candidate(tmp_path / "receipt")
    assert candidate_document
    manifest = _manifest(tmp_path / "receipt", store)
    _path, receipt = create_deploy_receipt(tmp_path / "receipts", manifest, plan)
    _repeat_path, repeated = create_deploy_receipt(tmp_path / "receipts", manifest, plan)
    receipt["status"] = "deployed"
    calls: list[tuple[tuple[str, ...], dict]] = []

    def run(argv, **kwargs):
        calls.append((tuple(argv), kwargs))
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(subprocess, "run", run)

    target = upload_deploy_receipt(manifest.server("prod"), receipt)

    assert repeated["plan_id"] == receipt["plan_id"]
    assert repeated["receipt_id"] != receipt["receipt_id"]
    assert target == PurePosixPath(f"/srv/ohlryn/runtime/receipts/{receipt['receipt_id']}.json")
    assert len(calls) == 1
    argv, kwargs = calls[0]
    assert argv[:2] == ("ssh", "ops@example")
    assert "/srv/ohlryn/runtime/receipts" in argv[2]
    assert json.loads(kwargs["input"]) == receipt
    assert kwargs["check"] is True


def test_a_failed_first_deploy_leaves_the_runtime_root_adoptable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = tmp_path / "srv" / "runtime"
    runtime.mkdir(parents=True)
    server = replace(
        _manifest(tmp_path, tmp_path / "store").server("prod"),
        managed_root=PurePosixPath(runtime.as_posix()),
    )
    real_run = subprocess.run
    monkeypatch.setattr(
        subprocess, "run", lambda argv, **options: real_run(["sh", "-c", argv[2]], **options)
    )
    receipt = {"receipt_id": "a" * 32, "status": "failed"}

    upload_deploy_receipt(server, receipt)
    assert list(runtime.iterdir()) == []

    (runtime / ".owner.json").touch()
    target = upload_deploy_receipt(server, receipt)
    assert json.loads(Path(target).read_text()) == receipt


def test_activate_step_receives_candidate_digest_not_capsule_digest(tmp_path: Path) -> None:
    plan, candidate = _plan(tmp_path)
    assert candidate["digest"] != candidate["capsule"]["digest"]
    activate = next(
        step for step in plan.steps if step.label == "register and activate the candidate for bot_a"
    )

    assert shlex.split(activate.argv[2])[-1] == candidate["digest"]


def test_candidate_plan_orders_publish_check_activate_and_restart(tmp_path: Path) -> None:
    plan, _candidate_document = _plan(tmp_path)
    labels = [step.label for step in plan.steps]

    assert (
        labels.index(_SHIP_CAPSULE)
        < labels.index(MATERIALIZE_STEP_LABEL)
        < labels.index("assemble the new release without running it")
        < labels.index("register and activate the candidate for bot_a")
        < labels.index("restart the bot on the new release")
    )


def test_candidate_unit_uses_release_launcher_and_environment(tmp_path: Path) -> None:
    plan, _candidate_document = _plan(tmp_path)

    assert "/releases/" in plan.unit_text
    assert "/bin/ohlryn live run --config" in plan.unit_text
    assert "EnvironmentFile=/srv/ohlryn/bot-a/environment-" in plan.unit_text
    assert "PYTHONPATH" not in plan.unit_text


def test_candidate_unit_serves_the_monitor_the_manifest_declares(tmp_path: Path) -> None:
    """Read the unit's own command back through the CLI: it must serve exactly
    the monitor the manifest declared, since no manifest ships with the bot."""

    from dataclasses import replace

    from ohlryn.application.live.deploy import ServingSettings
    from ohlryn.cli import _live_inputs, build_parser

    store, candidate = _candidate(tmp_path)
    manifest = _manifest(tmp_path, store)
    serving = ServingSettings(
        id="bot-a",
        host="0.0.0.0",
        port=8015,
        allow_origins=("http://127.0.0.1:5173", "http://localhost:5173"),
        token_env=None,
        username_env="WEB_USERNAME",
        password_env="WEB_PASSWORD",
        operator_writes=False,
    )
    manifest = replace(manifest, bots={"bot_a": replace(manifest.bot("bot_a"), serving=serving)})
    plan = build_deploy_plan(
        manifest,
        "bot_a",
        environment_files=(manifest.bot("bot_a").environment_file,),
        candidate_digest=candidate["digest"],
    )

    command = shlex.split(plan.unit_text.split("ExecStart=")[1].splitlines()[0])
    arguments = command[command.index("live") :]
    assert _live_inputs(build_parser().parse_args(arguments)).serving == serving


def test_unit_backup_is_one_stable_file_per_bot(tmp_path: Path) -> None:
    plan, _candidate_document = _plan(tmp_path)
    preserve = next(step for step in plan.steps if step.label == "preserve the previous unit")

    command = " ".join(preserve.argv)
    assert "ohlryn-bot-a.service.before" in command
    assert ".before-" not in command


def test_needrestart_rule_covers_both_supported_unit_name_shapes(tmp_path: Path) -> None:
    plan, _candidate_document = _plan(tmp_path)
    install = next(step for step in plan.steps if step.label == "install the needrestart exclusion")

    command = " ".join(install.argv)
    assert "qr(^ohlryn-)" in command
    assert "install -m 0644" in command


def test_candidate_plan_refuses_a_local_bot(tmp_path: Path) -> None:
    store, candidate = _candidate(tmp_path)
    manifest = _manifest(tmp_path, store, local=True)

    with pytest.raises(LiveConfigError, match="nothing to materialize"):
        build_deploy_plan(manifest, "bot_a", candidate_digest=candidate["digest"])


def _deploy_cli_case(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from ohlryn.application.live.build_candidate import BuiltCandidate

    store, candidate = _candidate(tmp_path)
    manifest = _manifest(tmp_path, store)
    plan = build_deploy_plan(
        manifest,
        "bot_a",
        environment_files=(manifest.bot("bot_a").environment_file,),
        candidate_digest=candidate["digest"],
    )
    monkeypatch.setattr(
        "ohlryn.application.live.deploy.load_deploy_manifest", lambda _path: manifest
    )
    monkeypatch.setattr("ohlryn.application.live.deploy.check_deployments", lambda _manifest: [])
    monkeypatch.setattr(
        "ohlryn.application.live.build_candidate.build_candidate_for_bot",
        lambda _bot, server: BuiltCandidate(
            capsule_digest=candidate["capsule"]["digest"],
            candidate_digest=candidate["digest"],
            summary={"reports": []},
        ),
    )
    monkeypatch.setattr(
        "ohlryn.application.live.rollout.build_deploy_plan", lambda *_args, **_kwargs: plan
    )
    monkeypatch.setattr(
        "ohlryn.application.live.remote_materialize.read_remote_registry_entry",
        lambda *_args: None,
    )
    monkeypatch.setattr(
        "ohlryn.application.live.running_bot.read_running_bot",
        lambda *_args: {"state": "active", "boot": "enabled", "unit": None},
    )
    return manifest, plan, candidate


def test_deploy_yes_runs_steps_in_order_and_records_the_local_ref(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ohlryn.cli import main

    manifest, plan, candidate = _deploy_cli_case(tmp_path, monkeypatch)
    calls: list[tuple[str, ...]] = []

    def succeed(argv, **_kwargs):
        calls.append(tuple(argv))
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(subprocess, "run", succeed)
    uploaded: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        "ohlryn.application.live.deploy_receipt.upload_deploy_receipt",
        lambda server, receipt: uploaded.append((server.name, dict(receipt))),
    )
    receipts = tmp_path / "receipts"

    assert (
        main(
            [
                "deploy",
                "apply",
                "--deploy",
                str(tmp_path / "deploy.toml"),
                "--bot",
                "bot_a",
                "--candidate",
                candidate["digest"],
                "--receipt-dir",
                str(receipts),
                "--yes",
            ]
        )
        == 0
    )
    assert calls == [step.argv for step in plan.steps]
    receipt = json.loads(next(receipts.glob("*.json")).read_text(encoding="utf-8"))
    assert receipt["status"] == "deployed"
    assert [item["label"] for item in receipt["completed_steps"]] == [
        step.label for step in plan.steps
    ]
    # Every finished step keeps how long it took.
    assert all(
        isinstance(item["seconds"], float) and item["seconds"] >= 0
        for item in receipt["completed_steps"]
    )
    assert [(name, item["status"]) for name, item in uploaded] == [("prod", "deployed")]
    assert (
        local_store.read_deploy_refs(manifest.bot("bot_a").candidate_root)["bot_a"]
        == candidate["digest"]
    )


def test_deploy_failure_stops_at_the_failed_step_and_records_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from ohlryn.cli import main

    _manifest_document, plan, candidate = _deploy_cli_case(tmp_path, monkeypatch)
    calls: list[tuple[str, ...]] = []

    def fail_first(argv, **_kwargs):
        calls.append(tuple(argv))
        return subprocess.CompletedProcess(argv, 23)

    monkeypatch.setattr(subprocess, "run", fail_first)
    uploaded: list[dict] = []
    monkeypatch.setattr(
        "ohlryn.application.live.deploy_receipt.upload_deploy_receipt",
        lambda _server, receipt: uploaded.append(dict(receipt)),
    )
    receipts = tmp_path / "receipts"

    assert (
        main(
            [
                "deploy",
                "apply",
                "--deploy",
                str(tmp_path / "deploy.toml"),
                "--bot",
                "bot_a",
                "--candidate",
                candidate["digest"],
                "--receipt-dir",
                str(receipts),
                "--yes",
            ]
        )
        == 1
    )
    assert calls == [plan.steps[0].argv]
    receipt = json.loads(next(receipts.glob("*.json")).read_text(encoding="utf-8"))
    assert receipt["status"] == "failed"
    seconds = receipt["failed_step"].pop("seconds")
    assert isinstance(seconds, float) and seconds >= 0
    assert receipt["failed_step"] == {
        "index": 1,
        "label": plan.steps[0].label,
        "exit_code": 23,
    }
    assert [item["status"] for item in uploaded] == ["failed"]
    captured = capsys.readouterr()
    assert f"Failed in [1/4] Ship release at step 1/{len(plan.steps)}: " in captured.err
    assert "  Cause: exit 23" in captured.err
    assert "  Running bot: unchanged; no candidate was active and nothing was started" in (
        captured.err
    )
    assert "  Next: fix the cause above, then run deploy apply again" in captured.err
    assert "Receipt:" in captured.err
    assert "Deployment complete:" not in captured.out


@pytest.mark.parametrize("previous", ["a" * 64, None], ids=["previous-candidate", "first-deploy"])
def test_a_bot_that_does_not_finish_starting_fails_the_deploy_with_a_way_back(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    previous: str | None,
) -> None:
    """The failed restart is reported as one, with what was kept to go back to."""

    from ohlryn.application.live.rollout import VERIFY_STARTED_LABEL
    from ohlryn.cli import main

    _manifest_document, plan, candidate = _deploy_cli_case(tmp_path, monkeypatch)
    monkeypatch.setattr(
        "ohlryn.application.live.remote_materialize.read_remote_registry_entry",
        lambda *_args: None if previous is None else {"active": {"candidate_digest": previous}},
    )

    def fail_the_startup_check(argv, **_kwargs):
        failed = tuple(argv) == plan.steps[-1].argv
        return subprocess.CompletedProcess(
            argv,
            1 if failed else 0,
            stdout="",
            stderr="ohlryn-bot-bot_a.service stopped or restarted 12s after the restart"
            if failed
            else "",
        )

    monkeypatch.setattr(subprocess, "run", fail_the_startup_check)
    monkeypatch.setattr(
        "ohlryn.application.live.deploy_receipt.upload_deploy_receipt",
        lambda _server, _receipt: None,
    )
    receipts = tmp_path / "receipts"
    manifest_path = tmp_path / "deploy.toml"

    assert (
        main(
            [
                "deploy",
                "apply",
                "--deploy",
                str(manifest_path),
                "--bot",
                "bot_a",
                "--candidate",
                candidate["digest"],
                "--receipt-dir",
                str(receipts),
                "--yes",
            ]
        )
        == 1
    )
    receipt = json.loads(next(receipts.glob("*.json")).read_text(encoding="utf-8"))
    assert receipt["status"] == "failed"
    assert receipt["failed_step"]["label"] == VERIFY_STARTED_LABEL
    err = capsys.readouterr().err
    assert "12s after the restart" in err
    assert f"/etc/systemd/system/{plan.unit_name}.before" in err
    if previous is None:
        assert "no previous candidate" in err
        assert f"sudo systemctl stop {plan.unit_name}" in err
    else:
        assert f"ohlryn rollback --deploy {manifest_path} --bot bot_a --to {previous}" in err


def _exec_start(unit_text: str) -> list[str]:
    line = next(line for line in unit_text.splitlines() if line.startswith("ExecStart="))
    return shlex.split(line.removeprefix("ExecStart="))


def test_candidate_plan_installs_a_reference_timer_before_the_restart(tmp_path: Path) -> None:
    plan, _candidate_document = _plan(tmp_path)
    labels = [step.label for step in plan.steps]

    assert (
        labels.index("install the unit")
        < labels.index("stage the reference service")
        < labels.index("install the reference service")
        < labels.index("stage the reference timer")
        < labels.index("install the reference timer")
        < labels.index("reload the service manager")
        < labels.index("enable the reference timer")
        < labels.index("start the reference timer")
        < labels.index("restart the bot on the new release")
    )
    steps = {step.label: " ".join(step.argv) for step in plan.steps}
    assert (
        "/etc/systemd/system/ohlryn-reference-bot-a.service"
        in steps["install the reference service"]
    )
    assert (
        "/etc/systemd/system/ohlryn-reference-bot-a.timer" in steps["install the reference timer"]
    )
    assert steps["enable the reference timer"].endswith(
        "systemctl enable ohlryn-reference-bot-a.timer"
    )
    assert steps["start the reference timer"].endswith(
        "systemctl restart ohlryn-reference-bot-a.timer"
    )


def test_a_disabled_bot_stops_its_reference_timer_too(tmp_path: Path) -> None:
    """A bot declared off should not keep spending the host's CPU and the
    exchange's rate limit on refreshing a reference nobody is trading against."""

    from dataclasses import replace

    store, candidate = _candidate(tmp_path)
    manifest = _manifest(tmp_path, store)
    manifest = replace(manifest, bots={"bot_a": replace(manifest.bot("bot_a"), enabled=False)})
    plan = build_deploy_plan(
        manifest,
        "bot_a",
        environment_files=(manifest.bot("bot_a").environment_file,),
        candidate_digest=candidate["digest"],
    )

    steps = {step.label: " ".join(step.argv) for step in plan.steps}
    assert "enable the reference timer" not in steps
    assert "start the reference timer" not in steps
    assert steps["stop the reference timer"].endswith(
        "systemctl disable --now ohlryn-reference-bot-a.timer"
    )


def test_reference_service_runs_the_release_under_the_host_lock(tmp_path: Path) -> None:
    plan, _candidate_document = _plan(tmp_path)
    release = plan.release.as_posix()
    service = plan.reference_unit_text
    assert service is not None

    assert _exec_start(service) == [
        "/usr/bin/flock",
        "-w",
        "900",
        "/srv/ohlryn/runtime/reference.lock",
        f"{release}/bin/ohlryn",
        "reference",
        "refresh",
        "--config",
        f"{release}/payload/bot.json",
        "--bot",
        "bot-a",
    ]
    assert "Type=oneshot" in service
    assert "User=ohlryn\n" in service
    assert 'Environment="OHLRYN_ROOT=/srv/ohlryn"' in service
    timer = plan.reference_timer_text
    assert timer is not None
    assert "OnUnitActiveSec=15min" in timer
    assert "RandomizedDelaySec=2min" in timer
    assert "Unit=ohlryn-reference-bot-a.service" in timer
    assert "WantedBy=timers.target" in timer


@pytest.mark.parametrize(
    ("exchange", "signs"), [("kis", True), ("KIS", True), ("binance", False), (None, False)]
)
def test_a_reference_service_loads_the_bots_keys_only_where_its_history_needs_them(
    tmp_path: Path, exchange: str | None, signs: bool
) -> None:
    """A broker's history is read with the bot's key; a crypto venue's is public."""

    from pathlib import PurePosixPath

    from ohlryn.application.live.rollout import render_reference_unit

    manifest = _manifest(tmp_path, tmp_path / "store")
    bot = manifest.bot("bot_a")
    if exchange is not None:
        bot.environment_file.write_text(f"EXCHANGE={exchange}\nKIS_APP_KEY=x\n", encoding="utf-8")

    service = render_reference_unit(
        manifest.server("prod"),
        bot,
        release=PurePosixPath("/srv/ohlryn/releases/abc"),
        config_document="bot.json",
    )

    (env_file,) = bot.env_files
    assert (f"EnvironmentFile={env_file.as_posix()}\n" in service) is signs


def test_a_reference_service_loads_the_vendor_key_its_signal_inputs_are_fetched_with(
    tmp_path: Path,
) -> None:
    """A crypto bot whose strategy reads a vendor's ETF candles: its refresh
    fetches them with the key the file holds, so the unit must load it."""

    from dataclasses import replace
    from pathlib import PurePosixPath

    from ohlryn.application.live.rollout import render_reference_unit

    manifest = _manifest(tmp_path, tmp_path / "store")
    strategy = tmp_path / "strategy.json"
    bot = replace(manifest.bot("bot_a"), strategies=(strategy,))
    bot.environment_file.write_text("EXCHANGE=binance\nEODHD_API_KEY=x\n", encoding="utf-8")
    document = {"data": {"exchange": "binance"}, "strategies": [{"id": "momentum"}]}
    document["strategies"][0]["signal_inputs"] = [
        {
            "kind": "candles",
            "exchange": "us",
            "source": "eodhd",
            "delivery": "closed",
            "timeframe": "1d",
            "calendar": "nyse_rth",
            "symbols": ["SPY"],
        }
    ]
    strategy.write_text(json.dumps(document), encoding="utf-8")

    service = render_reference_unit(
        manifest.server("prod"),
        bot,
        release=PurePosixPath("/srv/ohlryn/releases/abc"),
        config_document="bot.json",
    )

    (env_file,) = bot.env_files
    assert f"EnvironmentFile={env_file.as_posix()}\n" in service


def test_reference_service_command_parses_as_the_refresh_command(tmp_path: Path) -> None:
    """Read the service's own command back through the CLI parser: a flag the
    command does not accept would fail on the host, every 15 minutes, unseen."""

    from ohlryn.cli import build_parser, run_reference_refresh_command

    plan, _candidate_document = _plan(tmp_path)
    assert plan.reference_unit_text is not None
    command = _exec_start(plan.reference_unit_text)
    arguments = command[command.index("reference") :]

    parsed = build_parser().parse_args(arguments)

    assert parsed.func is run_reference_refresh_command
    assert parsed.config == Path(f"{plan.release.as_posix()}/payload/bot.json")
    assert parsed.bot == "bot-a"
    assert parsed.root is None


def test_deploy_yes_stages_every_unit_on_stdin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ohlryn.cli import main

    _manifest_document, plan, candidate = _deploy_cli_case(tmp_path, monkeypatch)
    inputs: dict[str, str | None] = {}
    labels = {step.argv: step.label for step in plan.steps}

    def succeed(argv, **kwargs):
        inputs[labels[tuple(argv)]] = kwargs.get("input")
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(subprocess, "run", succeed)
    monkeypatch.setattr(
        "ohlryn.application.live.deploy_receipt.upload_deploy_receipt",
        lambda _server, _receipt: None,
    )

    exit_code = main(
        [
            "deploy",
            "apply",
            "--deploy",
            str(tmp_path / "deploy.toml"),
            "--bot",
            "bot_a",
            "--candidate",
            candidate["digest"],
            "--receipt-dir",
            str(tmp_path / "receipts"),
            "--yes",
        ]
    )

    assert exit_code == 0
    assert inputs["stage the unit"] == plan.unit_text
    assert inputs["stage the reference service"] == plan.reference_unit_text
    assert inputs["stage the reference timer"] == plan.reference_timer_text
    staged = {"stage the unit", "stage the reference service", "stage the reference timer"}
    assert all(value is None for label, value in inputs.items() if label not in staged)


def test_local_performance_plan_ships_candidate_evidence_before_doctor(tmp_path, monkeypatch):
    from copy import deepcopy

    from test_local_candidate_verification import data_identity, reseal, target_check

    from ohlryn.deployment import digest

    store, original = _candidate(tmp_path)
    target = original["capsule"]
    execution = deepcopy(target)
    graph = execution["dependencies"]
    graph["target"]["sys_platform"] = "fixture-local"
    graph["dependency_digest"] = digest({k: graph[k] for k in ("target", "extras", "packages")})
    execution = reseal(execution)
    run = tmp_path / "local-run"
    run.mkdir()
    manifest = {
        "spec_fingerprint": "2" * 64,
        "build_attestation": {
            "capsule_digest": execution["digest"],
            "git_ref": execution["engine"]["git_ref"],
            "wheel_sha256": execution["engine"]["wheel"]["sha256"],
        },
    }
    path = run / "manifest.json"
    path.write_text(json.dumps(manifest))
    attestation = attestation_fixture(
        execution, {"manifest.json": hashlib.sha256(path.read_bytes()).hexdigest()}
    )
    candidate = seal(
        {
            "kind": "deployment-candidate",
            "capsule": target,
            "attestation": reseal({**attestation, "scope": "local-performance"}),
            "verification": {
                "mode": "local-performance-target-smoke",
                "execution_capsule": execution,
                "local_inputs": data_identity(),
                "target_check": target_check(target),
            },
        }
    )
    local_store.publish_candidate(store, candidate)
    local_store.publish_run_artifact(store, candidate["digest"], run)
    manifest = _manifest(tmp_path, store)
    plan = build_deploy_plan(manifest, "bot_a", candidate_digest=candidate["digest"])
    labels = [step.label for step in plan.steps]
    shipping = "ship the verified run manifest and local performance evidence (verified by bytes)"
    assert labels.index(shipping) < labels.index("assemble the new release without running it")
    sources, _host, remote_directory, _mode, expected = _shipment(
        plan.steps[labels.index(shipping)]
    )
    assert remote_directory.endswith(f"/verified/{candidate['digest']}")
    assert set(sources) == set(expected) == {"manifest.json", "candidate.json"}
    from ohlryn.application.live.deploy_receipt import candidate_review_lines

    monkeypatch.setattr(
        "ohlryn.application.live.remote_materialize.read_remote_registry_entry",
        lambda *_args: None,
    )
    text = "\n".join(candidate_review_lines(manifest, plan, verbose=True))
    assert "local-performance-target-smoke" in text
    assert "local market data:" in text and "server market data:" in text
    assert "no server backtest" in text


def test_a_retry_after_a_damaged_shipment_plans_again_and_completes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A receipt records a run; it is never resumed. The next apply plans anew."""

    from ohlryn.cli import main

    manifest, plan, candidate = _deploy_cli_case(tmp_path, monkeypatch)
    planned: list[object] = []

    def plan_again(*args, **kwargs):
        planned.append(args)
        return build_deploy_plan(*args, **kwargs)

    monkeypatch.setattr("ohlryn.application.live.rollout.build_deploy_plan", plan_again)
    shipment = [step.label for step in plan.steps].index(_SHIP_CAPSULE)
    damaged = {"once": True}

    def run(argv, **_kwargs):
        if tuple(argv) == plan.steps[shipment].argv and damaged.pop("once", False):
            return subprocess.CompletedProcess(
                argv, 1, stdout="", stderr="capsule bytes differ: payload/strategy.json\n"
            )
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(
        "ohlryn.application.live.deploy_receipt.upload_deploy_receipt", lambda *_args: None
    )
    receipts = tmp_path / "receipts"
    argv = [
        "deploy",
        "apply",
        "--deploy",
        str(tmp_path / "deploy.toml"),
        "--bot",
        "bot_a",
        "--candidate",
        candidate["digest"],
        "--receipt-dir",
        str(receipts),
        "--yes",
    ]

    assert main(argv) == 1
    failed = capsys.readouterr().err
    assert main(argv) == 0

    assert len(planned) == 2
    assert "  Cause: capsule bytes differ: payload/strategy.json" in failed
    assert "  Running bot: unchanged" in failed
    first, second = (
        json.loads(path.read_text(encoding="utf-8")) for path in sorted(receipts.glob("*.json"))
    )
    assert first["status"] == "failed"
    assert first["failed_step"]["label"] == _SHIP_CAPSULE
    assert [item["label"] for item in first["completed_steps"]] == [
        step.label for step in plan.steps[:shipment]
    ]
    assert second["status"] == "deployed"
    assert [item["label"] for item in second["completed_steps"]] == [
        step.label for step in plan.steps
    ]


def test_a_failure_says_what_it_left_running_by_where_it_stopped(tmp_path: Path) -> None:
    from ohlryn.application.live.rollout import deploy_failure_effect

    plan, candidate = _plan(tmp_path)
    labels = [step.label for step in plan.steps]
    gate = labels.index("register and activate the candidate for bot_a")
    restart = labels.index("restart the bot on the new release")
    previous = "b" * 64

    def effect(index: int, previous_candidate: str | None = previous):
        return deploy_failure_effect(
            plan, index, manifest=tmp_path / "deploy.toml", previous_candidate=previous_candidate
        )

    for index in (0, gate - 1, gate):
        impact, next_steps = effect(index)
        assert impact == f"unchanged; it still runs candidate {previous[:12]}"
        assert next_steps == ("fix the cause above, then run deploy apply again",)
    assert effect(0, None)[0] == "unchanged; no candidate was active and nothing was started"

    impact, next_steps = effect(gate + 1)
    assert impact.startswith("still running its previous release until restarted")
    assert f"already names {candidate['digest'][:12]} active" in impact
    assert next_steps[-1].startswith("go back to the previous candidate with: ohlryn rollback")
    assert f"--to {previous}" in next_steps[-1]

    # A first deploy has no previous release running and nothing to go back to.
    impact, next_steps = effect(gate + 1, None)
    assert impact.startswith(
        f"not started yet; the registry already names {candidate['digest'][:12]}"
    )
    assert next_steps == ("fix the cause above, then run deploy apply again",)

    impact, next_steps = effect(restart)
    assert impact == "may not be running: it was being restarted on the new release"
    assert any("journalctl" in line for line in next_steps)

    # Only the receipt is missing once every step, the startup check included, passed.
    impact, next_steps = effect(len(plan.steps))
    assert impact.startswith("running on the new release")
    assert next_steps == ()
