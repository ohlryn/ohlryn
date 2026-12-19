"""A paper account: the setting, the gate it passes and the venue it is handed.

A paper run is held to everything a funded run is held to before it may write
an order -- the config asks, and every strategy still matches the run that
verified it -- and is then handed a different *kind* of grant. These check
that the grant cannot be spent on the real connector, that the document cannot
name keys for it, and that the whole thing assembles without one.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from _bot_configs import BOT, write_bot
from _paper_fixtures import write_paper_bot
from test_telegram_notifier import telegram  # noqa: F401 - the fixture, shared

from ohlryn.application.live.bot_config import PaperSettings
from ohlryn.application.live.composition import PAPER_BOOK_NAME, compose_live_run
from ohlryn.application.live.config import load_live_run_config
from ohlryn.application.live.doctor import check_live_config
from ohlryn.application.live.errors import LiveConfigError
from ohlryn.application.live.orders import (
    OrderAuthorization,
    PaperAuthorization,
    PaperBook,
    ReadOnlyExchange,
    build_venue,
    decide_order_gate,
)
from ohlryn.application.live.paper import PaperExchange

_SETTINGS = PaperSettings(
    starting_balance=1000.0, maker_fee=0.0002, taker_fee=0.0005, slippage_bps=2
)


@pytest.fixture(autouse=True)
def _no_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing a paper run does may lean on a key being exported."""

    monkeypatch.delenv("OHLRYN_DEMO_API_KEY", raising=False)
    monkeypatch.delenv("OHLRYN_DEMO_SECRET_KEY", raising=False)


def _paper_document(**paper: object) -> dict:
    """A run that sends its orders to a paper account rather than to keys."""

    document = copy.deepcopy(BOT)
    document["venue"].pop("credentials")
    document["venue"]["exchange"] = "binance"
    document["venue"]["paper"] = dict(paper)
    document["runtime"] = {**document["runtime"], "orders": "enabled"}
    return document


# ---- the setting -------------------------------------------------------------


def test_a_paper_document_states_no_keys_and_takes_the_backtest_cash(tmp_path: Path) -> None:
    config = load_live_run_config(write_bot(tmp_path, _paper_document()))

    assert config.order_mode == "paper"
    assert config.orders_requested
    assert config.runtime.orders == "enabled"
    assert config.venue.credential_envs == {}
    # 적지 않은 값은 그 전략을 검증한 백테스트의 가정이다: 시작 현금, 수수료, 슬리피지.
    assert config.venue.paper == PaperSettings(
        starting_balance=10000.0, maker_fee=0.0005, taker_fee=0.0005, slippage_bps=0.0
    )


def test_a_funded_document_trades_the_account_its_keys_open(tmp_path: Path) -> None:
    document = copy.deepcopy(BOT)
    document["runtime"] = {**document["runtime"], "orders": "enabled"}

    config = load_live_run_config(write_bot(tmp_path, document))

    assert config.order_mode == "enabled"
    assert config.venue.paper is None


def test_unstated_costs_are_the_backtests_in_either_spelling(tmp_path: Path) -> None:
    """백테스트 cost_model의 수수료·슬리피지를 그대로 쓴다(축약형도)."""

    document = _paper_document()
    document["cost_model"] = {"commission": 0.0006, "slippage": 0.0002, "funding": True}

    paper = load_live_run_config(write_bot(tmp_path, document)).venue.paper

    assert paper is not None
    assert (paper.maker_fee, paper.taker_fee) == (0.0006, 0.0006)
    assert paper.slippage_bps == pytest.approx(2.0)


def test_a_strategys_own_cost_model_is_the_one_its_backtest_charged(tmp_path: Path) -> None:
    document = _paper_document()
    document["strategies"][0]["cost_model"] = {
        "commission": 0.0004,
        "maker_commission": 0.0002,
        "slippage": 0.0001,
        "funding": False,
    }

    paper = load_live_run_config(write_bot(tmp_path, document)).venue.paper

    assert paper is not None
    assert paper.maker_fee == 0.0002
    assert paper.taker_fee == 0.0004
    assert paper.slippage_bps == pytest.approx(1.0)


def test_strategies_charged_differently_are_charged_the_highest(tmp_path: Path) -> None:
    """한 paper 계좌는 주문의 전략을 모르므로, 백테스트 비용이 다르면 가장 높은 값을 쓴다."""

    document = _paper_document()
    document["strategies"][0]["cost_model"] = {
        "commission": 0.0004,
        "slippage": 0.0003,
        "funding": False,
    }
    second = copy.deepcopy(document["strategies"][0])
    second["id"] = "second"
    second["cost_model"] = {"commission": 0.001, "slippage": False, "funding": False}
    document["strategies"].append(second)

    paper = load_live_run_config(write_bot(tmp_path, document)).venue.paper

    assert paper is not None
    assert (paper.maker_fee, paper.taker_fee) == (0.001, 0.001)
    assert paper.slippage_bps == pytest.approx(3.0)


def test_stated_paper_values_replace_the_defaults(tmp_path: Path) -> None:
    document = _paper_document(starting_balance=500, maker_fee=0, taker_fee=0.0004, slippage_bps=0)

    paper = load_live_run_config(write_bot(tmp_path, document)).venue.paper

    assert paper == PaperSettings(
        starting_balance=500.0, maker_fee=0.0, taker_fee=0.0004, slippage_bps=0.0
    )


@pytest.mark.parametrize(
    ("change", "refusal"),
    [
        (lambda d: d["venue"].update(testnet=True), "drop venue.testnet"),
        (
            lambda d: d["venue"].update(credentials={"account_env": "A"}),
            "unknown bot config venue credentials field",
        ),
        (lambda d: d["runtime"].update(orders="disabled"), "traded by a run that sends orders"),
        (lambda d: d["venue"].update(paper={"fee": 1}), "unknown bot config venue paper field"),
        (lambda d: d["venue"].update(paper={"taker_fee": 0.05}), "taker_fee must be a fraction"),
        (lambda d: d["venue"].update(paper={"maker_fee": -0.1}), "maker_fee must be a fraction"),
        (
            lambda d: d["venue"].update(paper={"slippage_bps": -1}),
            "slippage_bps must be from 0 up to 1000",
        ),
        (
            lambda d: d["venue"].update(paper={"slippage_bps": 1000}),
            "slippage_bps must be from 0 up to 1000",
        ),
        (
            lambda d: d["venue"].update(paper={"starting_balance": 0}),
            "starting_balance must be a number above zero",
        ),
        (
            lambda d: d["account"].pop("initial_cash"),
            r"starting_balance \(or account.initial_cash\)",
        ),
    ],
)
def test_a_paper_document_is_refused_for_what_it_cannot_mean(
    tmp_path: Path, change, refusal: str
) -> None:
    document = _paper_document()
    change(document)

    with pytest.raises(LiveConfigError, match=refusal):
        load_live_run_config(write_bot(tmp_path, document))


@pytest.mark.parametrize(
    "runtime",
    [{"orders": "paper"}, {"orders": "paper", "paper": {"slippage_bps": 2}}, {"paper": {}}],
)
def test_the_old_paper_format_says_where_paper_went(tmp_path: Path, runtime: dict) -> None:
    """예전 표기(runtime.orders 'paper', runtime.paper)는 venue.paper로 옮기라고 알려 준다."""

    document = _paper_document()
    document["runtime"] = {**document["runtime"], **runtime}

    with pytest.raises(LiveConfigError, match="venue.paper"):
        load_live_run_config(write_bot(tmp_path, document))


def test_a_funded_document_still_has_to_name_its_keys(tmp_path: Path) -> None:
    document = copy.deepcopy(BOT)
    document["venue"].pop("credentials")

    with pytest.raises(LiveConfigError, match="credentials"):
        load_live_run_config(write_bot(tmp_path, document))


def test_the_published_schema_agrees_with_the_reader(tmp_path: Path) -> None:
    """스키마와 로더가 같은 문서를 같은 판정으로 받는다."""

    from jsonschema import Draft202012Validator
    from referencing import Registry, Resource

    root = Path(__file__).parents[1] / "ohlryn" / "schemas"
    resources = []
    for path in root.rglob("*.schema.json"):
        schema = json.loads(path.read_text(encoding="utf-8"))
        resources.append((schema["$id"], Resource.from_contents(schema)))
    registry = Registry().with_resources(resources)
    schema = json.loads((root / "live" / "v1" / "bot-config.schema.json").read_text())
    validator = Draft202012Validator(schema, registry=registry)

    paper = _paper_document(slippage_bps=1, maker_fee=0, taker_fee=0)
    assert not list(validator.iter_errors(paper))
    with_keys = _paper_document()
    with_keys["venue"]["credentials"] = {"api_key_env": "K", "secret_key_env": "S"}
    assert list(validator.iter_errors(with_keys))
    not_sending = _paper_document()
    not_sending["runtime"]["orders"] = "disabled"
    assert list(validator.iter_errors(not_sending))
    old_mode = _paper_document()
    old_mode["runtime"]["orders"] = "paper"
    assert list(validator.iter_errors(old_mode))
    funded_without_keys = copy.deepcopy(BOT)
    funded_without_keys["venue"].pop("credentials")
    assert list(validator.iter_errors(funded_without_keys))


# ---- the gate ----------------------------------------------------------------


def test_paper_passes_the_same_gate_and_gets_a_grant_of_its_own() -> None:
    opened = decide_order_gate(account_id="demo", mode="paper", verified=True)

    assert isinstance(opened.authorization, PaperAuthorization)
    assert opened.orders_enabled
    assert opened.paper
    assert opened.mode == opened.summary == "paper"
    # 검증된 run 없이는 paper도 열리지 않는다.
    closed = decide_order_gate(account_id="demo", mode="paper", verified=False)
    assert closed.authorization is None
    assert closed.mode == "disabled"
    with pytest.raises(TypeError, match="decide_order_gate"):
        PaperAuthorization(account_id="demo")


async def test_a_paper_grant_is_never_answered_with_the_connector(tmp_path: Path) -> None:
    """paper 권한으로 받을 수 있는 것은 paper 장부뿐이다."""

    from demo_venue import DemoVenue

    connector = DemoVenue()
    paper = decide_order_gate(account_id="demo", mode="paper", verified=True).authorization
    funded = decide_order_gate(account_id="demo", mode="enabled", verified=True).authorization
    book = PaperBook(settings=_SETTINGS, path=tmp_path / "book.db")

    venue = build_venue(connector, paper, paper=book)
    assert isinstance(venue, PaperExchange)
    assert venue is not connector
    with pytest.raises(TypeError, match="needs the paper book"):
        build_venue(connector, paper)
    with pytest.raises(TypeError, match="not a paper book"):
        build_venue(connector, funded, paper=book)
    with pytest.raises(TypeError, match="needs a paper authorization"):
        build_venue(connector, None, paper=book)
    assert isinstance(funded, OrderAuthorization)
    assert isinstance(build_venue(connector, None), ReadOnlyExchange)


@pytest.fixture(autouse=True)
def _demo_on_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(
        str(Path(__file__).parents[1] / "examples" / "live-walkthrough" / "workspace")
    )


# ---- assembling a run --------------------------------------------------------


@pytest.mark.parametrize(("exchange", "wire"), [("binance", "BTCUSDC"), ("bybit", "BTCPERP")])
def test_one_strategy_can_run_on_two_separate_wallets(tmp_path, exchange, wire):
    venues = []
    for currency in ("USDC", "USDT"):
        pair = f"BTC/{currency}:{currency}"
        path = write_paper_bot(tmp_path / currency, strategy={"instruments": [pair]})
        document = json.loads(path.read_text())
        document["account"]["settlement_currency"] = currency
        document["venue"]["exchange"] = exchange
        document["venue"].pop("connector")
        path.write_text(json.dumps(document))

        composition = compose_live_run(load_live_run_config(path))
        venues.append(composition.venue)
        assert composition.venue.clean_symbol(pair) == (wire if currency == "USDC" else "BTCUSDT")
    assert [venue.balance_currency for venue in venues] == ["USDC", "USDT"]


@pytest.mark.parametrize("mismatch", ["instruments", "instrument_universe"])
def test_one_bot_cannot_trade_another_wallet(tmp_path, mismatch):
    document = _paper_document()
    document["venue"].pop("connector")
    strategy = document["strategies"][0]
    if mismatch == "instruments":
        strategy["instruments"].append("ETH/USDC:USDC")
    else:
        strategy["live"]["instrument_universe"] = {
            "source": "exchange",
            "contract": "perpetual",
            "quote": "USDC",
            "status": "trading",
            "refresh_interval_seconds": 300,
        }
    with pytest.raises(LiveConfigError, match="account.settlement_currency"):
        compose_live_run(load_live_run_config(write_bot(tmp_path, document)))


def test_a_paper_run_assembles_without_a_key_and_names_its_book(tmp_path: Path) -> None:
    config = load_live_run_config(write_paper_bot(tmp_path))

    composition = compose_live_run(config)

    assert composition.gate.mode == "paper"
    assert isinstance(composition.venue, PaperExchange)
    assert composition.venue.book_path == config.runtime.directory / PAPER_BOOK_NAME
    # 조립은 아무것도 열지 않는다. 장부 파일은 실행이 디렉터리를 잡은 뒤에 생긴다.
    assert not composition.venue.book_path.exists()


def test_a_paper_run_is_held_to_the_run_that_verified_it(tmp_path: Path) -> None:
    from ohlryn.application.live.errors import LiveApplicationError

    config = load_live_run_config(write_paper_bot(tmp_path, verified=False))

    with pytest.raises(LiveApplicationError, match="verified"):
        compose_live_run(config)


def test_doctor_passes_a_paper_run_without_keys_and_says_so(tmp_path: Path) -> None:
    ok, lines = check_live_config(write_paper_bot(tmp_path))

    assert ok, lines
    assert "orders: paper" in lines
    assert not any("credential" in line for line in lines)


def test_doctor_refuses_a_paper_run_whose_strategy_drifted(tmp_path: Path) -> None:
    config = write_paper_bot(tmp_path)
    source = tmp_path / "workspace" / "strategies" / "probe.py"
    source.write_text(source.read_text() + "\n# edited after verification\n")

    ok, lines = check_live_config(config)

    assert not ok
    assert any("refused" in line for line in lines)


def test_a_connector_that_needs_keys_cannot_be_paper(tmp_path: Path) -> None:
    from ohlryn.application.live.errors import LivePluginError

    keyed = tmp_path / "keyed_venue.py"
    keyed.write_text(
        "from demo_venue import DemoVenue\n\n"
        "def make_connector(api_key, secret_key):\n"
        "    return DemoVenue(api_key, secret_key)\n"
    )
    config = load_live_run_config(
        write_paper_bot(tmp_path, connector_source=keyed, connector_module="keyed_venue")
    )

    with pytest.raises(LivePluginError, match="MARKET_DATA_CREDENTIALS alone"):
        compose_live_run(config)


_SIGNED_MARKET_VENUE = (
    "from demo_venue import DemoVenue\n\n"
    "class SignedMarket(DemoVenue):\n"
    "    MARKET_DATA_CREDENTIALS = ('api_key',)\n\n"
    "def make_connector(api_key=None, secret_key=None):\n"
    "    return SignedMarket(api_key, secret_key)\n"
)


def _signed_market_bot(tmp_path: Path, credentials: dict[str, str]) -> Path:
    import json

    connector = tmp_path / "signed_venue.py"
    connector.write_text(_SIGNED_MARKET_VENUE)
    path = write_paper_bot(tmp_path, connector_source=connector, connector_module="signed_venue")
    document = json.loads(path.read_text())
    document["venue"]["credentials"] = credentials
    path.write_text(json.dumps(document))
    return path


def test_a_venue_whose_quotes_are_signed_is_paper_with_its_market_keys(tmp_path, monkeypatch):
    from ohlryn.application.live.paper import PaperExchange

    monkeypatch.setenv("SIGNED_KEY", "market-key")
    config = load_live_run_config(_signed_market_bot(tmp_path, {"api_key_env": "SIGNED_KEY"}))

    composition = compose_live_run(config)

    assert isinstance(composition.venue, PaperExchange)


def test_a_paper_run_on_a_public_market_holds_no_key(tmp_path, monkeypatch) -> None:
    import json

    monkeypatch.setenv("DEMO_KEY", "k")
    monkeypatch.setenv("DEMO_SECRET", "s")
    path = write_paper_bot(tmp_path)
    document = json.loads(path.read_text())
    document["venue"]["credentials"] = {"api_key_env": "DEMO_KEY", "secret_key_env": "DEMO_SECRET"}
    path.write_text(json.dumps(document))

    with pytest.raises(LiveConfigError, match="and no others"):
        compose_live_run(load_live_run_config(path))


def test_a_paper_run_holds_no_key_its_venue_does_not_read_the_market_with(
    tmp_path, monkeypatch
) -> None:
    # The secret signs orders on this venue, not quotes: a paper document
    # naming it is refused rather than handed a key it must never use.
    monkeypatch.setenv("SIGNED_KEY", "market-key")
    monkeypatch.setenv("SIGNED_SECRET", "order-secret")
    config = load_live_run_config(
        _signed_market_bot(
            tmp_path, {"api_key_env": "SIGNED_KEY", "secret_key_env": "SIGNED_SECRET"}
        )
    )

    with pytest.raises(LiveConfigError, match="and no others"):
        compose_live_run(config)


# ---- what a paper run says about itself ------------------------------------


def test_doctor_names_the_book_and_what_it_assumes(tmp_path: Path) -> None:
    ok, lines = check_live_config(
        write_paper_bot(tmp_path, paper={"starting_balance": 2500, "slippage_bps": 1.5})
    )

    assert ok, lines
    paper = lines[lines.index("orders: paper") + 1 :]
    assert paper[0].endswith("runtime/paper_venue.db")
    assert paper[1:] == [
        "  starts with 2500 USDT when the book is new",
        "  fills at demo's public price: maker 0.0200%, taker 0.0500%, market slippage 1.5bp",
        "  no order reaches demo, and no key is read",
    ]


async def test_the_process_observation_carries_the_mode() -> None:
    from datetime import UTC, datetime

    from ohlryn.application.live.observation import RuntimeObservationRecorder
    from ohlryn.server.dto import ProcessDTO

    recorder = RuntimeObservationRecorder()
    await recorder.started(
        at=datetime(2026, 10, 10, tzinfo=UTC),
        orders_enabled=True,
        heartbeat_interval_seconds=30,
        order_mode="paper",
    )
    observed = recorder.observation()

    assert observed is not None
    assert observed.process.order_mode == "paper"
    assert observed.process.orders_enabled
    assert ProcessDTO.model_validate(observed.process).order_mode == "paper"
    with pytest.raises(ValueError, match="does not agree"):
        await RuntimeObservationRecorder().started(
            at=datetime(2026, 10, 10, tzinfo=UTC),
            orders_enabled=False,
            heartbeat_interval_seconds=30,
            order_mode="paper",
        )


def test_telegram_marks_every_message_of_a_paper_run(tmp_path: Path, telegram) -> None:  # noqa: F811
    """시작 알림에 PAPER가 보이고, 서버 이름 머리말로 모든 메시지에 붙는다."""

    from test_telegram_notifier import SETTINGS

    from ohlryn.cli import main

    config = write_paper_bot(tmp_path, runtime={"notifier": SETTINGS})

    assert main(["live", "run", "--config", str(config), "--rounds", "1"]) == 0

    texts = [item["text"] for item in telegram.payloads]
    assert texts == [
        "[fixture-server · PAPER] Live Trader startup complete. PAPER trading: orders fill "
        "in this run's own book and none reaches the venue.",
        "[fixture-server · PAPER] Telegram Notifier stopped.",
    ]


# ---- one runtime directory, one kind of account -----------------------------


def test_a_run_on_the_account_refuses_a_directory_a_paper_run_kept(tmp_path: Path) -> None:
    """paper 장부가 있는 디렉터리는 실계좌·읽기 전용 실행이 이어받지 못한다."""

    from _bot_configs import with_strategy

    config = load_live_run_config(write_paper_bot(tmp_path))
    config.runtime.directory.mkdir(parents=True, exist_ok=True)
    (config.runtime.directory / PAPER_BOOK_NAME).write_bytes(b"")
    for mode in ("enabled", "disabled"):
        document = with_strategy()
        document["runtime"] = {**document["runtime"], "orders": mode}
        # The same runtime directory: `write_bot` points it at this test's own.
        funded = load_live_run_config(write_bot(tmp_path, document, name=f"{mode}.jsonc"))
        assert funded.runtime.directory == config.runtime.directory

        with pytest.raises(LiveConfigError, match="holds a paper book"):
            compose_live_run(funded)


def test_a_paper_run_refuses_a_directory_that_holds_an_accounts_ledger(tmp_path: Path) -> None:
    from _safety_state import write_running_safety

    from ohlryn.application.live.trade_store import SqliteTradeStore

    config = load_live_run_config(write_paper_bot(tmp_path))
    directory = config.runtime.directory
    # 안전 상태만 초기화된 새 디렉터리는 여전히 새것이다.
    write_running_safety(directory)
    assert isinstance(compose_live_run(config).venue, PaperExchange)

    SqliteTradeStore(directory / "trades.db").close()
    connection = __import__("sqlite3").connect(directory / "trades.db")
    connection.execute(
        "INSERT INTO trades (pair, side, is_open, entry_date, entry_price, amount, stake_amount, "
        "leverage, multiplier, duration_seconds, pnl, pnl_pct, fees, slippage, funding_fee, "
        "current_amount, current_stake_amount, current_average_price, max_stake_amount, "
        "nr_of_successful_entries, nr_of_successful_exits) "
        "VALUES ('BTC/USDT:USDT', 'long', 1, '2026-10-10T00:00:00+00:00', 100, 1, 100, 1, 1, "
        "0, 0, 0, 0, 0, 0, 1, 100, 100, 100, 1, 0)"
    )
    connection.commit()
    connection.close()

    with pytest.raises(LiveConfigError, match="holds the ledger of a run on the account"):
        compose_live_run(config)


def _without_side_files(database: Path) -> None:
    """The ledger as a clean shutdown leaves it on most SQLite builds: no -wal, no -shm."""

    import sqlite3

    connection = sqlite3.connect(database)
    connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    connection.close()
    for suffix in ("-wal", "-shm"):
        database.with_name(database.name + suffix).unlink(missing_ok=True)


def test_the_account_history_check_reads_a_ledger_without_side_files(tmp_path: Path) -> None:
    """Linux에서 정상 종료한 장부(-wal·-shm 없음)도 읽는다. 못 읽으면 이력이 있다고 본다."""

    import sqlite3

    from _safety_state import write_running_safety

    from ohlryn.application.live.composition import _holds_account_history
    from ohlryn.application.live.trade_store import SqliteTradeStore

    fresh = tmp_path / "fresh"
    write_running_safety(fresh)
    SqliteTradeStore(fresh / "trades.db").close()
    _without_side_files(fresh / "trades.db")
    assert not _holds_account_history(fresh)
    assert not (fresh / "trades.db-shm").exists()  # 읽기만 하고 아무것도 만들지 않았다

    traded = tmp_path / "traded"
    traded.mkdir()
    SqliteTradeStore(traded / "trades.db").close()
    connection = sqlite3.connect(traded / "trades.db")
    connection.execute(
        "INSERT INTO trades (pair, side, is_open, entry_date, entry_price, amount, stake_amount, "
        "leverage, multiplier, duration_seconds, pnl, pnl_pct, fees, slippage, funding_fee, "
        "current_amount, current_stake_amount, current_average_price, max_stake_amount, "
        "nr_of_successful_entries, nr_of_successful_exits) "
        "VALUES ('BTC/USDT:USDT', 'long', 1, '2026-10-10T00:00:00+00:00', 100, 1, 100, 1, 1, "
        "0, 0, 0, 0, 0, 0, 1, 100, 100, 100, 1, 0)"
    )
    connection.commit()
    connection.close()
    _without_side_files(traded / "trades.db")
    assert _holds_account_history(traded)

    corrupt = tmp_path / "corrupt"
    corrupt.mkdir()
    (corrupt / "trades.db").write_bytes(b"not a database at all" * 100)
    assert _holds_account_history(corrupt)


def test_the_account_history_check_reads_the_checkpoint(tmp_path: Path) -> None:
    """checkpoint에 주문이 있거나 checkpoint를 읽지 못하면 이력이 있다고 본다."""

    from ohlryn.application.live.composition import _holds_account_history
    from ohlryn.application.live.persistence import CHECKPOINT_FILE

    for name, text, expected in (
        ("empty", '{"orders": {}}', False),
        ("ordered", '{"orders": {"oh1_a": {}}}', True),
        ("torn", '{"orders": {"oh1_', True),
    ):
        directory = tmp_path / name
        directory.mkdir()
        (directory / CHECKPOINT_FILE).write_text(text, encoding="utf-8")
        assert _holds_account_history(directory) is expected, name


def test_doctor_reports_rather_than_crashes_on_an_unreadable_ledger(tmp_path: Path) -> None:
    config = write_paper_bot(tmp_path)
    runtime = tmp_path / "runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    (runtime / "trades.db").write_bytes(b"not a database at all" * 100)

    ok, lines = check_live_config(config)

    assert not ok
    assert any("holds the ledger of a run on the account" in line for line in lines)
