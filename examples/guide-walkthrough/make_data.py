"""Regenerate this example's candle and series files.

The prices are a closed formula rather than a sample of a real market: this is a
public repository, and a walkthrough needs a shape that can be described in a
sentence -- a rise, a drawdown deep enough to measure, and a recovery -- more
than it needs a real one. Run it from anywhere; it writes beside itself.

    python examples/guide-walkthrough/make_data.py
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import pandas as pd
import pyarrow as pa
import pyarrow.feather as feather

_ROOT = Path(__file__).resolve().parent
_VENUE = _ROOT / "data" / "demo-venue"
_DAYS = 180
_START = "2026-01-01"


def _closes(base: float, amplitude: float, phase: float) -> list[float]:
    """A rise into a drawdown into a recovery, rounded to a tradable tick."""

    out = []
    for day in range(_DAYS):
        trend = base * (1 + 0.0035 * day)
        cycle = amplitude * math.sin((day / _DAYS) * 4 * math.pi + phase)
        slump = -amplitude * 2.2 * math.exp(-(((day - 96) / 14) ** 2))
        out.append(round(trend + cycle + slump, 2))
    return out


def _frame(closes: list[float]) -> pd.DataFrame:
    dates = pd.date_range(_START, periods=len(closes), freq="1D", tz="UTC")
    opens = [closes[0]] + closes[:-1]
    return pd.DataFrame(
        {
            "date": dates,
            "open": opens,
            "high": [round(max(o, c) * 1.004, 2) for o, c in zip(opens, closes, strict=True)],
            "low": [round(min(o, c) * 0.996, 2) for o, c in zip(opens, closes, strict=True)],
            "close": closes,
            "volume": [round(1_000 + 7 * day, 2) for day in range(len(closes))],
        }
    )


def _write_reproducible_feather(frame: pd.DataFrame, path: Path) -> None:
    """Write Feather without making the writer release part of its identity."""

    table = pa.Table.from_pandas(frame)
    metadata = dict(table.schema.metadata or {})
    pandas_metadata = json.loads(metadata[b"pandas"])
    pandas_metadata["creator"].pop("version", None)
    metadata[b"pandas"] = json.dumps(pandas_metadata).encode()
    feather.write_feather(table.replace_schema_metadata(metadata), path)


def main() -> None:
    (_VENUE / "futures").mkdir(parents=True, exist_ok=True)

    _write_reproducible_feather(_frame(_closes(100.0, 6.0, 0.0)), _VENUE / "DEMO_USDT-1d.feather")
    _write_reproducible_feather(
        _frame(_closes(40.0, 3.5, 1.9)),
        _VENUE / "futures" / "DEMOPERP_USDT_USDT-1d-futures.feather",
    )

    dates = pd.date_range(_START, periods=_DAYS, freq="1D", tz="UTC")
    _write_reproducible_feather(
        pd.DataFrame(
            {
                "date": dates,
                "open_interest": [round(5_000_000 + 12_000 * day, 2) for day in range(_DAYS)],
            }
        ),
        _VENUE / "futures" / "DEMOPERP_USDT_USDT-1d-oi.feather",
    )

    settlement_dates = pd.date_range(f"{_START} 08:00:00", periods=_DAYS * 3, freq="8h", tz="UTC")
    _write_reproducible_feather(
        pd.DataFrame(
            {
                "date": settlement_dates,
                "funding_rate": [0.0001] * len(settlement_dates),
            }
        ),
        _VENUE / "futures" / "DEMOPERP_USDT_USDT-8h-funding_rate.feather",
    )

    print(f"wrote {_DAYS} daily candles and observed derivative series under {_VENUE}")


if __name__ == "__main__":
    main()
