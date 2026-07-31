"""Runner-level behavior of the optional open-interest and taker-volume axes."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pandas as pd
import pytest
from _toy_backtest import build_inputs, entry_and_exit_strategy

_EPOCH = datetime(2026, 1, 1, tzinfo=UTC)
# Flat prices keep the toy entry quantity aligned to the instrument step, so
# these tests fail on the axis under test rather than on order sizing.
_CANDLES = [
    {"open": 100.0, "high": 110.0, "low": 90.0, "close": 100.0} for _ in range(6)
]


def _reading_strategy(kind: str, timeframe: str, record_path: Path) -> str:
    """The shared toy, plus a line recording which series rows it received."""

    method = "load_oi_data" if kind == "open_interest" else "load_taker_volume_data"
    return entry_and_exit_strategy(3).replace(
        "    async def calculate_indicators(self, pair, dataframe):\n",
        "    async def calculate_indicators(self, pair, dataframe):\n"
        f"        import json\n"
        f"        series = self.dp.{method}(pair, {timeframe!r})\n"
        f"        with open({str(record_path)!r}, 'w', encoding='utf-8') as handle:\n"
        "            json.dump([str(value) for value in series['date']], handle)\n",
        1,
    )


def _tabular_run(
    tmp_path: Path,
    *,
    strategy_source: str,
    declared: dict[str, object] | None = None,
    series: dict[tuple[str, str], pd.DataFrame] | None = None,
):
    """Build a feather-storage run whose data directory may carry series files."""

    inputs = build_inputs(
        tmp_path,
        candles=_CANDLES,
        strategy_source=strategy_source,
        data_format="ohlryn-candle-frame-feather-v1",
    )
    for (suffix, timeframe), frame in (series or {}).items():
        frame.to_feather(inputs.data_path / f"TOY-USDT-{timeframe}-{suffix}.feather")
    if declared:
        config = json.loads(inputs.config_path.read_text(encoding="utf-8"))
        config["data"].update(declared)
        inputs.config_path.write_text(json.dumps(config), encoding="utf-8")
    return inputs


def _open_interest_frame() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "date": [_EPOCH, _EPOCH + timedelta(hours=4)],
            "open_interest": [36145.128, 36766.329],
            "open_interest_value": [1.060341e09, 1.069624e09],
        }
    )


def test_a_declared_open_interest_axis_reaches_the_strategy(tmp_path: Path) -> None:
    from ohlryn.backtest import run_backtest

    record = tmp_path / "seen.json"
    inputs = _tabular_run(
        tmp_path,
        strategy_source=_reading_strategy("open_interest", "4h", record),
        declared={"open_interest": True},
        series={("oi", "4h"): _open_interest_frame()},
    )

    run_backtest(inputs)

    # Six hourly candles end at 06:00. The 00:00 open-interest row covers
    # [00:00, 04:00) and has closed; the 04:00 row would not close until 08:00,
    # so the axis is bounded by its own 4h timeframe rather than by the candles.
    assert json.loads(record.read_text(encoding="utf-8")) == ["2026-01-01 00:00:00+00:00"]


def test_taker_volume_reaches_the_strategy_under_the_same_declaration(
    tmp_path: Path,
) -> None:
    from ohlryn.backtest import run_backtest

    record = tmp_path / "seen.json"
    inputs = _tabular_run(
        tmp_path,
        strategy_source=_reading_strategy("taker_volume", "1h", record),
        declared={"taker_volume": True},
        series={
            ("taker_volume", "1h"): pd.DataFrame(
                {
                    "date": [_EPOCH + timedelta(hours=step) for step in range(3)],
                    "volume": [100.0, 110.0, 120.0],
                    "taker_buy_volume": [40.0, 45.0, 50.0],
                    "taker_buy_quote_volume": [4.0e6, 4.5e6, 5.0e6],
                }
            )
        },
    )

    run_backtest(inputs)

    assert len(json.loads(record.read_text(encoding="utf-8"))) == 3


def test_an_undeclared_axis_stays_unavailable_to_the_strategy(tmp_path: Path) -> None:
    from ohlryn.backtest import BacktestRunError, run_backtest

    inputs = _tabular_run(
        tmp_path,
        strategy_source=_reading_strategy("open_interest", "4h", tmp_path / "seen.json"),
        series={("oi", "4h"): _open_interest_frame()},
    )

    # The file being present is not the declaration. A run that never declared
    # the axis must behave exactly as it did before the axis existed.
    with pytest.raises(BacktestRunError, match="open-interest"):
        run_backtest(inputs)


def test_a_declared_axis_missing_its_file_fails_rather_than_reading_empty(
    tmp_path: Path,
) -> None:
    from ohlryn.backtest import BacktestRunError, run_backtest

    inputs = _tabular_run(
        tmp_path,
        strategy_source=_reading_strategy("open_interest", "4h", tmp_path / "seen.json"),
        declared={"open_interest": True},
        series={("oi", "1h"): _open_interest_frame().assign(
            date=[_EPOCH, _EPOCH + timedelta(hours=1)]
        )},
    )

    # Both consuming strategies degrade quietly on an empty frame -- one fills
    # its entry filter with a pass-through constant -- so an empty read here
    # would report success with the filter switched off.
    with pytest.raises(BacktestRunError, match="no open_interest series"):
        run_backtest(inputs)


def test_a_series_declaration_is_rejected_against_the_candle_only_json_format(
    tmp_path: Path,
) -> None:
    from ohlryn.backtest import BacktestRunError, run_backtest

    inputs = build_inputs(tmp_path, candles=_CANDLES)
    config = json.loads(inputs.config_path.read_text(encoding="utf-8"))
    config["data"] = {
        "format": "ohlryn-candle-frame-json-v1",
        "open_interest": True,
    }
    inputs.config_path.write_text(json.dumps(config), encoding="utf-8")

    # The v1 JSON document is a candle schema; it has nowhere to put a series.
    with pytest.raises(BacktestRunError, match="tabular"):
        run_backtest(inputs)


def test_a_series_declaration_must_be_a_boolean(tmp_path: Path) -> None:
    from ohlryn.backtest import BacktestRunError, run_backtest

    inputs = _tabular_run(
        tmp_path,
        strategy_source=_reading_strategy("open_interest", "4h", tmp_path / "seen.json"),
        declared={"open_interest": "4h"},
        series={("oi", "4h"): _open_interest_frame()},
    )

    with pytest.raises(BacktestRunError, match="open_interest"):
        run_backtest(inputs)


def test_a_declared_run_attests_the_series_values_it_consumed(tmp_path: Path) -> None:
    from ohlryn.backtest import run_backtest

    inputs = _tabular_run(
        tmp_path,
        strategy_source=_reading_strategy("open_interest", "4h", tmp_path / "seen.json"),
        declared={"open_interest": True},
        series={("oi", "4h"): _open_interest_frame()},
    )

    manifest = json.loads(
        run_backtest(inputs).artifact.serialized_files()["manifest.json"]
    )

    # The run's result depends on these values, so the artifact has to say which
    # ones it saw rather than only that the axis was switched on.
    assert set(manifest["series_fingerprints"]) == {"TOY-USDT:open_interest:4h"}


def test_a_run_without_series_carries_no_series_provenance(tmp_path: Path) -> None:
    from ohlryn.backtest import run_backtest

    inputs = build_inputs(
        tmp_path, candles=_CANDLES, strategy_source=entry_and_exit_strategy(3)
    )

    manifest = json.loads(
        run_backtest(inputs).artifact.serialized_files()["manifest.json"]
    )

    # Absent rather than empty: a run that never opened this axis has to stay
    # byte-identical to the same run before the axis existed.
    assert "series_fingerprints" not in manifest


def test_an_artifact_from_a_declared_run_is_readable_by_the_reporting_layer(
    tmp_path: Path,
) -> None:
    from ohlryn.backtest import ArtifactReader, run_backtest

    inputs = _tabular_run(
        tmp_path,
        strategy_source=_reading_strategy("open_interest", "4h", tmp_path / "seen.json"),
        declared={"open_interest": True},
        series={("oi", "4h"): _open_interest_frame()},
    )
    result = run_backtest(inputs)

    # The manifest key set is closed, so an axis that adds provenance has to be
    # admitted there too or every artifact it produces becomes unreadable.
    model = ArtifactReader().read(result.artifact_path)

    assert model is not None


def _two_instrument_tabular_run(tmp_path: Path, *, series: dict[str, pd.DataFrame]):
    """A feather run over two instruments whose ids share a prefix."""

    from _toy_backtest import build_multi_instrument_inputs

    instrument_ids = ["TOY-USDT", "TOY-USDT-PERP"]
    inputs = build_multi_instrument_inputs(
        tmp_path,
        candles_by_instrument=dict.fromkeys(instrument_ids, _CANDLES),
        strategy_source=entry_and_exit_strategy(3),
    )
    data_dir = tmp_path / "tabular"
    data_dir.mkdir()
    for instrument_id in instrument_ids:
        pd.DataFrame(
            {
                "date": [_EPOCH + timedelta(hours=step) for step in range(len(_CANDLES))],
                "volume": [10.0] * len(_CANDLES),
                **{
                    name: [float(candle[name]) for candle in _CANDLES]
                    for name in ("open", "high", "low", "close")
                },
            }
        ).to_feather(data_dir / f"{instrument_id}.feather")
    for name, frame in series.items():
        frame.to_feather(data_dir / name)

    config = json.loads(inputs.config_path.read_text(encoding="utf-8"))
    config["data"] = {
        "format": "ohlryn-candle-frame-feather-v1",
        "open_interest": True,
    }
    inputs.config_path.write_text(json.dumps(config), encoding="utf-8")
    return replace(inputs, data_path=data_dir)


def test_a_longer_instrument_id_does_not_capture_its_prefix_siblings_series(
    tmp_path: Path,
) -> None:
    from ohlryn.backtest import run_backtest

    inputs = _two_instrument_tabular_run(
        tmp_path,
        series={
            "TOY-USDT-4h-oi.feather": _open_interest_frame(),
            "TOY-USDT-PERP-4h-oi.feather": _open_interest_frame(),
        },
    )

    manifest = json.loads(
        run_backtest(inputs).artifact.serialized_files()["manifest.json"]
    )

    # "TOY-USDT-PERP-4h-oi" also starts with "TOY-USDT-", so a plain prefix match
    # would read it as instrument TOY-USDT at timeframe "PERP-4h".
    assert set(manifest["series_fingerprints"]) == {
        "TOY-USDT:open_interest:4h",
        "TOY-USDT-PERP:open_interest:4h",
    }
