"""One paper bot whose order gate opens, written to disk with the run that verified it.

The gate holds a paper run to the same verified run a funded one is held to,
so a paper composition needs that evidence as much as an authorized one does.
The run artifact written here attests the very strategy class the workspace
holds -- which is what the binding compares against.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from _bot_configs import with_strategy, write_bot

_EXAMPLE = Path(__file__).parents[1] / "examples" / "live-walkthrough"

#: A strategy that never trades unless a check tells it to, for the tests that
#: are about the venue rather than about decisions.
PROBE_STRATEGY = (
    "from ohlryn.strategy import IStrategy\n\n\n"
    "class Probe(IStrategy):\n"
    "    can_short = False\n\n"
    "    async def calculate_indicators(self, pair, dataframe):\n"
    "        return dataframe\n\n"
    "    async def calculate_entry_trend(self, pair, dataframe):\n"
    "        return dataframe\n\n"
    "    async def calculate_exit_trend(self, pair, dataframe):\n"
    "        return dataframe\n"
)


def write_paper_bot(
    tmp_path: Path,
    *,
    mode: str = "paper",
    paper: dict[str, Any] | None = None,
    strategy_source: str = PROBE_STRATEGY,
    class_name: str = "Probe",
    strategy: dict[str, Any] | None = None,
    connector_source: Path | None = None,
    connector_module: str = "probe_venue",
    verified: bool = True,
    runtime: dict[str, Any] | None = None,
) -> Path:
    """Write a bot document in ``mode`` and, unless told not to, the run that verified it.

    ``mode`` is the run's order mode: ``paper`` writes ``runtime.orders: enabled``
    beside a ``venue.paper`` account.
    """

    from ohlryn import __version__
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.fingerprints import resolve_fingerprints

    workspace = tmp_path / "workspace"
    (workspace / "strategies").mkdir(parents=True, exist_ok=True)
    (workspace / "strategies" / "probe.py").write_text(strategy_source, encoding="utf-8")
    # A module is cached by name for the whole process, so a connector whose
    # source differs from the demo's needs a name of its own.
    (workspace / f"{connector_module}.py").write_text(
        (connector_source or _EXAMPLE / "workspace" / "demo_venue.py").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    run = tmp_path / "runs" / "verified"
    document = with_strategy(
        id="probe", class_name=class_name, strategy_params={}, **(strategy or {})
    )
    document["workspace"] = {"source": "external", "path": str(workspace)}
    venue = {**document["venue"], "connector": f"{connector_module}:make_connector"}
    if mode == "paper":
        # A paper account in place of the keys. The demo venue is not one this
        # package knows a fee for.
        venue.pop("credentials")
        venue["paper"] = {"maker_fee": 0.0002, "taker_fee": 0.0005, **(paper or {})}
    document["venue"] = venue
    orders = "enabled" if mode == "paper" else mode
    document["runtime"] = {**document["runtime"], "orders": orders, **(runtime or {})}
    if verified:
        document["strategies"][0]["live"]["verified_run"] = str(run)
    config = write_bot(tmp_path, document)
    if not verified:
        return config

    resolved = load_live_run_config(config)
    attested = resolve_fingerprints(resolved.strategies[0], resolved.workspace)
    attested_strategy = dict(document["strategies"][0])
    attested_strategy.pop("live", None)
    attested_strategy["instrument_ids"] = attested_strategy.pop("instruments")
    run.mkdir(parents=True, exist_ok=True)
    (run / "manifest.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "run_id": "verified",
                "engine_version": __version__,
                "strategy_fingerprints": {"probe": attested.source_only},
                "spec": {"strategies": [attested_strategy]},
            }
        ),
        encoding="utf-8",
    )
    return config
