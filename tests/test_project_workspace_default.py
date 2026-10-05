"""A project owns its shared strategy source location."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from ohlryn.application.live.bot_document import assemble_bot_document
from ohlryn.application.live.deploy import load_deploy_manifest
from ohlryn.config import load_backtest_spec_file

STARTER = Path(__file__).parents[1] / "ohlryn/templates/deploy_starter"


def test_project_workspace_default_serves_backtest_and_deploy(tmp_path: Path) -> None:
    (tmp_path / "strategy_configs").mkdir()
    for name, template_name in (("one", "crossover-spot"), ("two", "crossover-oi")):
        document = json.loads((STARTER / "configs" / f"{template_name}.json").read_text())
        (tmp_path / "strategy_configs" / f"{name}.json").write_text(json.dumps(document))
    (tmp_path / "workspace").mkdir()
    (tmp_path / "deploy.toml").write_text(
        (STARTER / "deploy.toml")
        .read_text()
        .replace("configs/crossover-spot.json", "strategy_configs/one.json")
        .replace("configs/crossover-oi.json", "strategy_configs/two.json")
        .replace("env/demo.env", ".secrets/demo.env")
    )
    (tmp_path / "ohlryn.toml").write_text('[paths]\nstrategies = "workspace"\n')
    (tmp_path / ".secrets").mkdir()
    shutil.copyfile(STARTER / "demo.env.example", tmp_path / ".secrets/demo.env")
    (tmp_path / ".secrets/demo.env").chmod(0o600)

    spec = load_backtest_spec_file(tmp_path / "strategy_configs/one.json")
    assert spec.workspace["path"] == "../workspace"

    bot = load_deploy_manifest(tmp_path / "deploy.toml").bot("demo")
    assembled = assemble_bot_document(bot, server=None)
    assert assembled["workspace"] == {"source": "external", "path": "workspace", "layout": "direct"}


def test_explicit_strategy_workspace_overrides_project_default(tmp_path: Path) -> None:
    (tmp_path / "strategy_configs").mkdir()
    (tmp_path / "ohlryn.toml").write_text('[paths]\nstrategies = "workspace"\n')
    document = json.loads((STARTER / "configs/crossover-spot.json").read_text())
    document["workspace"] = {"source": "external", "path": "../special"}
    (tmp_path / "strategy_configs/one.json").write_text(json.dumps(document))

    spec = load_backtest_spec_file(tmp_path / "strategy_configs/one.json")
    assert spec.workspace["path"] == "../special"


def test_pyproject_ohlryn_settings_do_not_place_strategies(tmp_path: Path) -> None:
    # Strategy locations live in ohlryn.toml only. A provider crate's
    # [tool.ohlryn.provider] -- or a leftover [tool.ohlryn] workspace -- above a
    # config is not read for them.
    (tmp_path / "strategy_configs").mkdir()
    (tmp_path / "pyproject.toml").write_text(
        '[tool.ohlryn]\nworkspace = "workspace"\n[tool.ohlryn.provider]\nname = "p"\n'
    )
    document = json.loads((STARTER / "configs/crossover-spot.json").read_text())
    document.pop("workspace", None)
    (tmp_path / "strategy_configs/one.json").write_text(json.dumps(document))

    spec = load_backtest_spec_file(tmp_path / "strategy_configs/one.json")
    assert "path" not in spec.workspace
