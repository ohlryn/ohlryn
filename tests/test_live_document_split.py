"""Two documents for one bot, read as a union.

The strategy document holds what a backtest reads; the live document holds what
only a live run reads. The point of the split is that *the file a strategy was
verified against* is the file a live run is given, so one strategy document can
serve several accounts without being copied -- and the checks here are about
that property rather than about either document's own shape.

The union is safe because the two field sets do not overlap. These tests pin
that: what the pair resolves to is what the single document resolves to, a live
block stated in both is refused rather than resolved, and each document's
relative paths resolve against its own file.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from _bot_configs import LIVE_BLOCKS, bot, write_bot, write_split_bot

from ohlryn.application.live.config import load_live_run_config
from ohlryn.application.live.errors import LiveConfigError


def test_split_pair_resolves_to_what_one_document_resolves_to(tmp_path: Path) -> None:
    """The same bot, stated once or twice, is the same run.

    This is the whole contract. Everything else here is a way the property can
    be lost.
    """

    alone = tmp_path / "one"
    alone.mkdir()
    single = load_live_run_config(write_bot(alone, document=bot()))
    strategy, live = write_split_bot(tmp_path / "two")
    pair = load_live_run_config(strategy, live=live)

    assert pair.venue == single.venue
    assert pair.runtime.tick_interval_seconds == single.runtime.tick_interval_seconds
    assert pair.runtime.orders_enabled == single.runtime.orders_enabled
    assert pair.account == single.account
    assert [strategy.strategy_id for strategy in pair.strategies] == [
        strategy.strategy_id for strategy in single.strategies
    ]
    assert pair.live_path == live.resolve()
    assert single.live_path is None


def test_splitting_the_document_does_not_change_what_a_strategy_means(tmp_path: Path) -> None:
    """The fingerprints are content, and the split moves no content a strategy has.

    This is the reason the split is safe to deploy behind an existing pin: a
    ``verified_run`` recorded against the single document still matches after the
    live half moves out, so no bot has to be re-verified to be re-stated.
    """

    from ohlryn.application.live.fingerprints import resolve_fingerprints

    alone = tmp_path / "one"
    alone.mkdir()
    single = load_live_run_config(write_bot(alone, document=bot()))
    strategy, live = write_split_bot(tmp_path / "two")
    pair = load_live_run_config(strategy, live=live)

    def prints(config: object) -> list[object]:
        return [
            resolve_fingerprints(one, config.workspace, config.execution_policy)
            for one in config.strategies
        ]

    assert prints(pair) == prints(single)


def test_one_strategy_document_serves_two_accounts(tmp_path: Path) -> None:
    """Two live documents over one strategy document, differing only in account."""

    strategy, first = write_split_bot(tmp_path, live_name="live-a.jsonc")
    second = tmp_path / "live-b.jsonc"
    document = json.loads(first.read_text(encoding="utf-8"))
    document["venue"]["credentials"]["api_key_env"] = "OHLRYN_B_API_KEY"
    document["runtime"]["directory"] = str(tmp_path / "runtime-b")
    second.write_text(json.dumps(document), encoding="utf-8")

    a = load_live_run_config(strategy, live=first)
    b = load_live_run_config(strategy, live=second)

    assert a.venue.credential_envs["api_key_env"] == "OHLRYN_DEMO_API_KEY"
    assert b.venue.credential_envs["api_key_env"] == "OHLRYN_B_API_KEY"
    assert a.runtime.directory != b.runtime.directory
    # The half that must not differ: both ran the file the backtest verified,
    # down to the params and the class the workspace resolves.
    assert a.config_path == b.config_path
    assert [(one.strategy_id, one.class_name, one.params) for one in a.strategies] == [
        (one.strategy_id, one.class_name, one.params) for one in b.strategies
    ]


@pytest.mark.parametrize("block", LIVE_BLOCKS)
def test_a_live_block_stated_in_both_documents_is_refused(tmp_path: Path, block: str) -> None:
    """Stated twice, it could be stated differently. There is no winner rule."""

    strategy, live = write_split_bot(tmp_path)
    document = json.loads(strategy.read_text(encoding="utf-8"))
    document[block] = json.loads(live.read_text(encoding="utf-8"))[block]
    strategy.write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(LiveConfigError, match=f"must not state {block}"):
        load_live_run_config(strategy, live=live)


def test_the_live_document_cannot_restate_a_strategy(tmp_path: Path) -> None:
    """The one thing the split must not buy: a second place a strategy is written."""

    strategy, live = write_split_bot(tmp_path)
    document = json.loads(live.read_text(encoding="utf-8"))
    document["strategies"] = json.loads(strategy.read_text(encoding="utf-8"))["strategies"]
    live.write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(LiveConfigError, match="unknown live config field: strategies"):
        load_live_run_config(strategy, live=live)


def test_the_live_document_cannot_restate_the_account(tmp_path: Path) -> None:
    """``account`` is what the backtest simulated, so the live half never states it."""

    strategy, live = write_split_bot(tmp_path)
    document = json.loads(live.read_text(encoding="utf-8"))
    document["account"] = json.loads(strategy.read_text(encoding="utf-8"))["account"]
    live.write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(LiveConfigError, match="unknown live config field: account"):
        load_live_run_config(strategy, live=live)


def test_each_document_resolves_its_own_relative_paths(tmp_path: Path) -> None:
    """A live document elsewhere resolves its runtime against itself, not the strategy.

    Without this the two files could not be moved independently: a deployment
    that kept its live document beside its unit would silently place the ledger
    under whichever directory the strategy document happened to sit in.
    """

    strategy, live = write_split_bot(
        tmp_path, live_directory=tmp_path / "deploy", runtime={"directory": "state"}
    )
    config = load_live_run_config(strategy, live=live)

    assert config.runtime.directory == (tmp_path / "deploy" / "state").resolve()


def test_the_live_document_is_held_to_this_engine_version(tmp_path: Path) -> None:
    """Both halves name the same version, so neither can be read by the wrong engine."""

    strategy, live = write_split_bot(tmp_path)
    document = json.loads(live.read_text(encoding="utf-8"))
    document["schema_version"] = 2
    live.write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(LiveConfigError, match="live config requires schema_version 1"):
        load_live_run_config(strategy, live=live)


def test_a_strategy_document_without_live_blocks_is_refused_on_its_own(tmp_path: Path) -> None:
    """The split half is not a bot. Given alone it is refused, not defaulted.

    Matched loosely on purpose: which live block is named first is the loader's
    own order, and pinning that here would make this test about the order rather
    than about the refusal.
    """

    strategy, _ = write_split_bot(tmp_path)

    with pytest.raises(LiveConfigError, match="|".join(LIVE_BLOCKS)):
        load_live_run_config(strategy)


def _validator(name: str):
    """The published schema for one authoring surface, resolved offline.

    Built from the contract test's own registry rather than a second copy: the
    two files must agree about what a reference resolves to, and a private
    registry here is how that agreement would quietly stop holding.
    """

    from jsonschema import Draft202012Validator
    from test_live_config_contract import _registry, _schema

    return Draft202012Validator(_schema("live", "v1", name), registry=_registry())


def test_the_published_schemas_accept_the_pair_the_parser_accepts(tmp_path: Path) -> None:
    """An editor and the command agree about a split pair, or the split is a trap."""

    strategy, live = write_split_bot(tmp_path)
    load_live_run_config(strategy, live=live)

    _validator("strategy-config.schema.json").validate(
        json.loads(strategy.read_text(encoding="utf-8"))
    )
    _validator("live-config.schema.json").validate(json.loads(live.read_text(encoding="utf-8")))


@pytest.mark.parametrize("block", LIVE_BLOCKS)
def test_the_strategy_schema_refuses_the_live_blocks_the_parser_refuses(
    tmp_path: Path, block: str
) -> None:
    """Refused in the schema too, so the mistake is caught while it is being typed."""

    strategy, live = write_split_bot(tmp_path)
    document = json.loads(strategy.read_text(encoding="utf-8"))
    document[block] = json.loads(live.read_text(encoding="utf-8"))[block]

    assert not _validator("strategy-config.schema.json").is_valid(document)


@pytest.mark.parametrize("field", ["strategies", "account", "cost_model", "workspace"])
def test_the_live_schema_refuses_what_the_strategy_document_owns(
    tmp_path: Path, field: str
) -> None:
    """The live half stays closed to everything the verified document states."""

    strategy, live = write_split_bot(tmp_path)
    document = json.loads(live.read_text(encoding="utf-8"))
    document[field] = json.loads(strategy.read_text(encoding="utf-8"))[field]

    assert not _validator("live-config.schema.json").is_valid(document)


def test_the_bot_schema_still_requires_the_live_blocks(tmp_path: Path) -> None:
    """A single-document bot is unchanged: stated alone, it still states everything.

    Relaxing the bot schema to accept a half would make the split free at the
    cost of the thing the schema is for -- an editor telling a reader that a
    document which cannot run is fine.
    """

    strategy, _ = write_split_bot(tmp_path)

    assert not _validator("bot-config.schema.json").is_valid(
        json.loads(strategy.read_text(encoding="utf-8"))
    )
