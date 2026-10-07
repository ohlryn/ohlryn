"""Producer-owned chart declarations and analyzed values, bound to an artifact."""

from __future__ import annotations

import hashlib
import io
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

import numpy as np
import pandas as pd

from ohlryn._validation import SpecValidationError


def chart_names(charts: Mapping[str, Any]) -> tuple[str, ...]:
    return tuple(
        dict.fromkeys(
            [
                *charts.get("main_plot", {}),
                *(name for pane in charts.get("sub_plots", {}).values() for name in pane),
            ]
        )
    )


def chart_key(strategy_id: str, pair: str, timeframe: str) -> str:
    return hashlib.sha256(f"{strategy_id}\0{pair}\0{timeframe}".encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class ChartData:
    strategy_id: str
    pair: str
    timeframe: str
    charts: Mapping[str, Any]
    timestamps: np.ndarray
    values: Mapping[str, np.ndarray]
    unavailable: Mapping[str, str]

    def __post_init__(self):
        from ohlryn.backtest.artifacts import _freeze_json
        from ohlryn.data import parse_timeframe

        for text in (self.strategy_id, self.pair, self.timeframe):
            if type(text) is not str or not text or "\0" in text:
                raise SpecValidationError("chart identity must be nonempty text")
        parse_timeframe(self.timeframe)
        charts = _freeze_json(self.charts, "chart declarations")
        if not isinstance(charts, Mapping) or set(charts) - {"main_plot", "sub_plots"}:
            raise SpecValidationError("chart declarations require main_plot/sub_plots")
        if not isinstance(charts.get("sub_plots", {}), Mapping):
            raise SpecValidationError("chart sub_plots must be an object")
        for group in [charts.get("main_plot", {}), *charts.get("sub_plots", {}).values()]:
            if not isinstance(group, Mapping):
                raise SpecValidationError("chart plot must be an object")
            for name, config in group.items():
                if name in {"timestamp", "date"} or not isinstance(config, Mapping):
                    raise SpecValidationError("chart series declaration is invalid")
        times = np.array(self.timestamps, dtype="datetime64[us]", copy=True)
        if (
            times.ndim != 1
            or np.isnat(times).any()
            or (np.diff(times) <= np.timedelta64(0, "us")).any()
        ):
            raise SpecValidationError("chart timestamps must be ordered whole microseconds")
        columns = {}
        declared = set(chart_names(charts))
        if not set(self.values) <= declared or set(self.unavailable) != declared - set(self.values):
            raise SpecValidationError("chart fields must state values or an unavailable reason")
        for name, value in self.values.items():
            data = np.array(value, dtype=np.float64, copy=True)
            if data.ndim != 1 or len(data) != len(times) or np.isinf(data).any():
                raise SpecValidationError(
                    "chart series requires finite or missing values at every timestamp"
                )
            data.setflags(write=False)
            columns[name] = data
        times.setflags(write=False)
        object.__setattr__(self, "charts", charts)
        object.__setattr__(self, "timestamps", times)
        object.__setattr__(self, "values", MappingProxyType(columns))
        object.__setattr__(self, "unavailable", MappingProxyType(dict(self.unavailable)))

    def encoded(self) -> bytes:
        import pyarrow as pa
        import pyarrow.parquet as pq

        arrays = {"timestamp": pa.array(self.timestamps, type=pa.timestamp("us", tz="UTC"))}
        arrays.update(
            {
                name: pa.array(data, type=pa.float64(), from_pandas=True)
                for name, data in sorted(self.values.items())
            }
        )
        sink = io.BytesIO()
        pq.write_table(
            pa.table(arrays),
            sink,
            compression="zstd",
            compression_level=3,
            write_statistics=False,
            row_group_size=65536,
        )
        return sink.getvalue()

    def descriptor(self, payload: bytes) -> dict[str, Any]:
        from ohlryn.backtest.artifacts import _thaw_json

        return {
            "strategy_id": self.strategy_id,
            "pair": self.pair,
            "timeframe": self.timeframe,
            "charts": _thaw_json(self.charts),
            "unavailable": dict(self.unavailable),
            "fields": sorted(self.values),
            "row_count": len(self.timestamps),
            "path": f"data/chart-{chart_key(self.strategy_id, self.pair, self.timeframe)}.parquet",
            "sha256": hashlib.sha256(payload).hexdigest(),
        }

    def merge(self, records: list[dict[str, Any]]) -> None:
        times = (
            pd.DatetimeIndex([row["timestamp"] for row in records])
            .tz_convert(None)
            .as_unit("us")
            .to_numpy()
        )
        indices = np.searchsorted(self.timestamps, times)
        for row, time, index in zip(records, times, indices, strict=True):
            if index >= len(self.timestamps) or self.timestamps[index] != time:
                continue
            for name, values in self.values.items():
                value = values[index]
                if name in {"open", "high", "low", "close", "volume"}:
                    # A declaration may plot a price column, but cannot overwrite attested OHLCV.
                    if np.isfinite(value) and row.get(name) != float(value):
                        raise ValueError("Saved chart price column disagrees with verified OHLCV")
                else:
                    row[name] = float(value) if np.isfinite(value) else None


def capture_chart_data(
    strategy_id: str,
    pair: str,
    timeframe: str,
    charts: Mapping[str, Any],
    frame: pd.DataFrame,
    variants: Sequence[tuple[Any, Any, pd.DataFrame]] = (),
) -> ChartData:
    dates = pd.DatetimeIndex(frame["date"])
    timestamps = (
        pd.DatetimeIndex(frame.get("source_timestamp", frame["date"]))
        .tz_convert(None)
        .as_unit("us")
        .to_numpy()
    )
    values = {}
    unavailable = {}
    for name in chart_names(charts):
        if name not in frame and not any(name in variant for _, _, variant in variants):
            unavailable[name] = "Declared indicator was not produced by the strategy analysis."
            continue
        column = (
            pd.to_numeric(frame[name], errors="raise").to_numpy(dtype=np.float64, copy=True)
            if name in frame
            else np.full(len(frame), np.nan)
        )
        for index, (start, end, variant) in enumerate(variants):
            mask = (dates >= pd.Timestamp(start)) & (dates < pd.Timestamp(end))
            if index == len(variants) - 1:
                # Runtime holds the final scheduled parameter set after its end.
                mask |= dates >= pd.Timestamp(end)
            if name in variant:
                aligned = variant.set_index("date")[name].reindex(dates)
                column[mask] = aligned.to_numpy(dtype=np.float64)[mask]
            else:
                column[mask] = np.nan
        values[name] = column
    return ChartData(strategy_id, pair, timeframe, charts, timestamps, values, unavailable)


def validate_chart_descriptors(value: object) -> list[Mapping[str, Any]]:
    if not isinstance(value, (list, tuple)):
        raise SpecValidationError("chart_frames must be an array")
    required = {
        "strategy_id",
        "pair",
        "timeframe",
        "charts",
        "unavailable",
        "fields",
        "row_count",
        "path",
        "sha256",
    }
    seen = set()
    for item in value:
        if not isinstance(item, Mapping) or set(item) != required:
            raise SpecValidationError("chart frame descriptor is invalid")
        key = chart_key(item["strategy_id"], item["pair"], item["timeframe"])
        if key in seen or item["path"] != f"data/chart-{key}.parquet":
            raise SpecValidationError("chart frame path or identity is invalid")
        seen.add(key)
        if type(item["row_count"]) is not int or not 0 <= item["row_count"] <= 1_000_000_000:
            raise SpecValidationError("chart frame row count is invalid")
        if (
            not isinstance(item["fields"], (list, tuple))
            or len(item["fields"]) > 256
            or len(set(item["fields"])) != len(item["fields"])
        ):
            raise SpecValidationError("chart frame fields are invalid")
        if (
            type(item["sha256"]) is not str
            or len(item["sha256"]) != 64
            or any(c not in "0123456789abcdef" for c in item["sha256"])
        ):
            raise SpecValidationError("chart frame digest is invalid")
        ChartData(
            item["strategy_id"],
            item["pair"],
            item["timeframe"],
            item["charts"],
            np.array([], dtype="datetime64[us]"),
            {name: np.array([]) for name in item["fields"]},
            item["unavailable"],
        )
    return list(value)


def read_chart_data(root: Path, descriptor: Mapping[str, Any]) -> ChartData:
    import pyarrow.parquet as pq

    from ohlryn.backtest.reporting import _read_regular_file

    validate_chart_descriptors([descriptor])
    path = root / descriptor["path"]
    if path.parent.is_symlink() or path.stat().st_size > max(
        2_000_000, descriptor["row_count"] * (len(descriptor["fields"]) + 1) * 32 + 2_000_000
    ):
        raise SpecValidationError("chart frame file exceeds its declared bound")
    payload = _read_regular_file(path)
    if hashlib.sha256(payload).hexdigest() != descriptor["sha256"]:
        raise SpecValidationError("chart frame digest does not match")
    table = pq.read_table(io.BytesIO(payload))
    if table.num_rows != descriptor["row_count"] or set(table.column_names) != {
        "timestamp",
        *descriptor["fields"],
    }:
        raise SpecValidationError("chart frame dimensions do not match")
    times = (
        table["timestamp"].combine_chunks().to_numpy(zero_copy_only=False).astype("datetime64[us]")
    )
    values = {
        name: table[name].combine_chunks().to_numpy(zero_copy_only=False)
        for name in descriptor["fields"]
    }
    return ChartData(
        descriptor["strategy_id"],
        descriptor["pair"],
        descriptor["timeframe"],
        descriptor["charts"],
        times,
        values,
        descriptor["unavailable"],
    )


def producer_chart_declarations(assembly: Any) -> dict[tuple[str, str], Mapping[str, Any]]:
    """Read declared runtime charts on isolated instances; never run trading."""
    import asyncio
    import copy
    from concurrent.futures import ThreadPoolExecutor

    async def collect():
        result = {}
        for (pair, sid), instance in assembly.strategy_map.items():
            clone = copy.copy(instance)
            for name, value in vars(instance).items():
                if isinstance(value, (dict, list, tuple)):
                    setattr(clone, name, copy.deepcopy(value))
            await clone.bot_start()
            if chart_names(clone.charts):
                result[(pair, sid)] = clone.charts
        return result

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(collect())
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(lambda: asyncio.run(collect())).result()


def unpack_native_charts(
    metadata_json: str,
    packed: bytes,
    declarations: Mapping[tuple[str, str], Mapping[str, Any]],
    expected_fingerprints: Mapping[str, str],
) -> tuple[ChartData, ...]:
    import json

    metadata = json.loads(metadata_json)
    if metadata["data_fingerprints"] != dict(expected_fingerprints):
        raise ValueError("Native analysis inputs disagree with the executed input receipt")
    charts = []
    offset = 0
    for frame in metadata["frames"]:
        count = frame["row_count"]
        fields = frame["fields"]
        size = count * 8 * (len(fields) + 1)
        if offset + size > len(packed):
            raise ValueError("Native chart columns are truncated")
        dates = (
            np.frombuffer(packed, dtype="<i8", count=count, offset=offset)
            .astype("datetime64[ms]")
            .astype("datetime64[us]")
        )
        offset += count * 8
        values = {}
        for name in fields:
            values[name] = np.frombuffer(packed, dtype="<f8", count=count, offset=offset)
            offset += count * 8
        key = (frame["pair"], frame["strategy_id"])
        if key not in declarations:
            continue
        config = declarations[key]
        unavailable = {
            name: "Declared indicator was not produced by native analysis."
            for name in chart_names(config)
            if name not in values
        }
        charts.append(
            ChartData(
                frame["strategy_id"],
                frame["pair"],
                frame["timeframe"],
                config,
                dates,
                values,
                unavailable,
            )
        )
    if offset != len(packed):
        raise ValueError("Native chart columns have unexpected trailing bytes")
    return tuple(charts)
