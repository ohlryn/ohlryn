"""Price attestation interoperates with the native producer, including history."""

import pandas as pd
import pytest

from ohlryn.backtest.report_prices import verified_prices

# Produced by crates/ohlryn-provider's native_price_receipt_contract test.
NATIVE_RECEIPT = "0ce5c4c59bd49e45e287608b79db75e2b8960d063dc25c6a382a7e33d2dcc497"


@pytest.fixture
def native_prices(tmp_path):
    dates = pd.to_datetime(["2026-01-01T00:00Z", "2026-01-02T00:00Z"])
    frame = pd.DataFrame(
        {"date": dates, **{k: [10.0, 20.0] for k in ("open", "high", "low", "close", "volume")}}
    )
    path = tmp_path / "demo" / "DEMO_USDT-1d.feather"
    path.parent.mkdir()
    frame.to_feather(path)
    spec = {
        "data": {
            "exchange": "demo",
            "start": "2026-01-01T00:00:00Z",
            "end": "2026-01-02T00:00:00Z",
        },
        "strategies": [
            {
                "id": "alpha",
                "class_name": "Example",
                "instrument_ids": ["DEMO/USDT"],
                "timeframe": "1d",
            }
        ],
    }
    return spec, tmp_path, path


def read_prices(spec, root, receipt=NATIVE_RECEIPT, **kwargs):
    return verified_prices(
        spec,
        pair="DEMO/USDT",
        timeframe="1d",
        data_dir=root,
        start=spec["data"]["start"],
        end=spec["data"]["end"],
        expected_fingerprint=receipt,
        backend="example.rust",
        **kwargs,
    )


def test_native_producer_receipt_accepts_original_candles(native_prices):
    spec, root, _ = native_prices
    assert [r["close"] for r in read_prices(spec, root)] == [10.0, 20.0]


@pytest.mark.parametrize("damage", ["tamper", "precision", "missing", "wrong-root"])
def test_native_receipt_refuses_changed_or_missing_inputs(native_prices, damage):
    spec, root, path = native_prices
    if damage == "tamper":
        f = pd.read_feather(path)
        f.loc[0, "volume"] += 1
        f.to_feather(path)
    elif damage == "precision":
        f = pd.read_feather(path)
        f["date"] = pd.to_datetime(f["date"]).astype("datetime64[ns, UTC]")
        f.loc[0, "date"] += pd.Timedelta(microseconds=1)
        f.to_feather(path)
    elif damage == "missing":
        path.unlink()
    else:
        root = root / "wrong"
    with pytest.raises(ValueError, match="does not match|missing"):
        read_prices(spec, root)


def test_native_warmup_attests_history_but_displays_only_run_window(native_prices):
    spec, root, path = native_prices
    spec["data"]["start"] = spec["data"]["end"]
    spec["strategies"][0]["required_history_bars"] = 1
    assert [r["close"] for r in read_prices(spec, root)] == [20.0]
    frame = pd.read_feather(path)
    frame.loc[0, "volume"] += 1
    frame.to_feather(path)
    with pytest.raises(ValueError, match="does not match"):
        read_prices(spec, root)
