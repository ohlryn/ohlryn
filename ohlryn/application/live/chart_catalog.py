"""Explicit output metadata for the public canonical indicator allowlist.

Defaults are read from canonical signatures; output semantics stay explicit here.
No import path, expression or executable user input enters this catalog.
"""

from __future__ import annotations

import inspect
import json
import math
from typing import Any

from ohlryn import indicators

OUTPUTS = {
    "ad": ["ad"],
    "adr": ["adr"],
    "adx": ["adx", "plus_di", "minus_di"],
    "adxr": ["adxr"],
    "alma": ["alma"],
    "aroon": ["aroon_down", "aroon_up"],
    "atr": ["atr"],
    "avgdev": ["avgdev"],
    "awesome_oscillator": ["awesome_oscillator"],
    "bandwidth": ["bandwidth"],
    "bear_power": ["bear_power"],
    "beta": ["beta"],
    "bollinger_bands": ["upper", "middle", "lower"],
    "bop": ["bop"],
    "bull_power": ["bull_power"],
    "cci": ["cci"],
    "chaikin_oscillator": ["chaikin_oscillator"],
    "chop": ["chop"],
    "cmf": ["cmf"],
    "cmo": ["cmo"],
    "correlation": ["correlation"],
    "cti": ["cti"],
    "cvi": ["cvi"],
    "dema": ["dema"],
    "dmi": ["plus_di", "minus_di"],
    "donchian": ["upper", "middle", "lower"],
    "dpo": ["dpo"],
    "efi": ["efi"],
    "ema": ["ema"],
    "fibonacci_bollinger_bands": [
        "upper_236",
        "upper_382",
        "upper_500",
        "upper_618",
        "upper_764",
        "upper_1000",
        "lower_236",
        "lower_382",
        "lower_500",
        "lower_618",
        "lower_764",
        "lower_1000",
        "hlc3",
        "basis",
        "deviation",
    ],
    "fwma": ["fwma"],
    "heikin_ashi": ["ha_open", "ha_high", "ha_low", "ha_close"],
    "hl2": ["hl2"],
    "hlc3": ["hlc3"],
    "hlcc4": ["hlcc4"],
    "hma": ["hma"],
    "kama": ["kama"],
    "kdj": ["k", "d", "j"],
    "keltner": ["upper", "middle", "lower"],
    "ker": ["ker"],
    "kst": ["kst", "signal"],
    "linreg": ["linreg"],
    "linreg_angle": ["linreg_angle"],
    "linreg_channel": ["upper_1", "lower_1", "upper_2", "lower_2", "upper_3", "lower_3"],
    "linreg_intercept": ["linreg_intercept"],
    "linreg_slope": ["linreg_slope"],
    "macd": ["macd", "signal", "histogram"],
    "mass_index": ["mass_index"],
    "mfi": ["mfi"],
    "momentum": ["momentum"],
    "mpi": ["mpi"],
    "natr": ["natr"],
    "nvi": ["nvi"],
    "obv": ["obv"],
    "ohlc4": ["ohlc4"],
    "percent_b": ["percent_b"],
    "percent_rank": ["percent_rank"],
    "percentile": ["percentile"],
    "pgo": ["pgo"],
    "ppo": ["ppo", "signal", "histogram"],
    "psl": ["psl"],
    "pvi": ["pvi"],
    "pvo": ["pvo", "signal", "histogram"],
    "pvt": ["pvt"],
    "pwma": ["pwma"],
    "qqe": ["qqe", "rsi", "rsi_ma", "upper", "lower", "trend"],
    "rma": ["rma"],
    "roc": ["roc"],
    "rsi": ["rsi"],
    "rsx": ["rsx"],
    "rvgi": ["rvgi", "signal"],
    "rvi": ["rvi"],
    "rvol": ["rvol"],
    "sinma": ["sinma"],
    "slope": ["slope"],
    "sma": ["sma"],
    "smma": ["smma"],
    "squeeze": ["momentum", "squeezed", "released"],
    "stdev": ["stdev"],
    "stochastic": ["fast_k", "fast_d"],
    "stochastic_k": ["stochastic_k"],
    "stochastic_kd": ["k", "d"],
    "stochastic_rsi": ["k", "d"],
    "supertrend": ["upper", "lower", "in_uptrend", "supertrend"],
    "svapo": ["svapo", "upper", "lower"],
    "swma": ["swma"],
    "t3": ["t3"],
    "tema": ["tema"],
    "trima": ["trima"],
    "trix": ["trix"],
    "tsf": ["tsf"],
    "tsi": ["tsi"],
    "ultimate_oscillator": ["ultimate_oscillator"],
    "variance": ["variance"],
    "vhf": ["vhf"],
    "vortex": ["plus_vi", "minus_vi"],
    "vwap": ["vwap"],
    "vwma": ["vwma"],
    "williams_percent_range": ["williams_percent_range"],
    "wma": ["wma"],
    "zlema": ["zlema"],
    "zscore": ["zscore"],
}

OVERLAYS = set(
    "sma ema wma hma t3 vwma smma tema dema zlema kama alma trima swma sinma rma "
    "pwma linreg fwma bollinger_bands fibonacci_bollinger_bands linreg_channel "
    "supertrend hl2 hlc3 hlcc4 ohlc4 tsf vwap donchian keltner heikin_ashi".split()
)
LIMITS = {
    "instances": 10,
    "series": 100,
    "window_bars": 5000,
    "seed_bars": 5000,
    "input_bars": 10000,
    "venue_pages": 10,
    "spec_bytes": 8192,
    "working_bytes": 256 * 1024 * 1024,
    "calculation_seconds": 15,
}


class ChartQueryError(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def parameter_schema(name: str, default: Any, annotation: Any) -> dict:
    result = {"name": name, "default": default}
    if annotation is bool:
        return {**result, "type": "boolean"}
    if annotation is str:
        return {
            **result,
            "type": "enum",
            "choices": ["fast", "slow", "full", "all"] if name == "stoch_type" else ["ema", "sma"],
        }
    if annotation is int:
        return {**result, "type": "integer", "min": 1, "max": 2000}
    low, high = (
        (0.0, 1.0)
        if name in ("vfactor", "offset")
        else (0.0, 100.0)
        if name == "percent"
        else (0.000001, 10000.0)
    )
    return {**result, "type": "number", "min": low, "max": high}


def catalog() -> list[dict]:
    result = []
    for name in indicators.__all__:
        params = [
            parameter_schema(p.name, p.default, p.annotation)
            for p in inspect.signature(getattr(indicators, name)).parameters.values()
            if p.name != "dataframe"
        ]
        if name == "hma":
            params[0]["min"] = 2
        if name in ("fwma", "pwma"):
            params[0]["max"] = 1474 if name == "fwma" else 1024
            params[0]["reason"] = "Canonical floating-point weights must have a finite sum"
        pane = "main" if name in OVERLAYS else "separate"
        outputs = [
            {
                "column": column,
                "pane": "separate" if name == "supertrend" and column == "in_uptrend" else pane,
                "style": "histogram"
                if column in ("histogram", "in_uptrend", "trend", "squeezed", "released")
                else "candle"
                if name == "heikin_ashi"
                else "line",
            }
            for column in OUTPUTS[name]
        ]
        # stochastic changes its column names with stoch_type; expose both variants.
        result.append(
            {
                "id": name,
                "params": params,
                "outputs": outputs,
                "default_pane": pane,
                "warmup": "bounded_seed",
                "output_variants": {
                    "slow": ["slow_k", "slow_d"],
                    "full": ["full_k", "full_d"],
                    "all": ["fast_k", "fast_d", "slow_k", "slow_d", "full_k", "full_d"],
                }
                if name == "stochastic"
                else {},
                "constraints": ["fast_length < slow_length"]
                if {p["name"] for p in params} >= {"fast_length", "slow_length"}
                else [],
            }
        )
    return result


def parse_specs(raw: str) -> list[dict]:
    if len(raw.encode()) > LIMITS["spec_bytes"]:
        raise ChartQueryError("spec_budget_exceeded")
    try:
        specs = json.loads(raw)
    except (ValueError, TypeError):
        raise ChartQueryError("invalid_specs") from None
    if not isinstance(specs, list) or len(specs) > LIMITS["instances"]:
        raise ChartQueryError("instance_budget_exceeded")
    entries = {entry["id"]: entry for entry in catalog()}
    seen, normalized, outputs = set(), [], 0
    for spec in specs:
        if not isinstance(spec, dict) or set(spec) - {"id", "instance_id", "params", "pane"}:
            raise ChartQueryError("invalid_spec")
        name, instance = spec.get("id"), spec.get("instance_id")
        if not isinstance(name, str) or name not in entries:
            raise ChartQueryError("unknown_indicator")
        if not isinstance(instance, str) or not 1 <= len(instance) <= 64 or instance in seen:
            raise ChartQueryError("invalid_instance_id")
        seen.add(instance)
        entry = entries[name]
        params = spec.get("params", {})
        if not isinstance(params, dict) or set(params) - {p["name"] for p in entry["params"]}:
            raise ChartQueryError("unknown_parameter")
        complete = {}
        for schema in entry["params"]:
            value = params.get(schema["name"], schema["default"])
            kind = schema["type"]
            valid = (
                type(value) is bool
                if kind == "boolean"
                else isinstance(value, str) and value in schema["choices"]
                if kind == "enum"
                else type(value) is int
                if kind == "integer"
                else type(value) in (int, float)
            )
            if (
                not valid
                or kind in ("integer", "number")
                and (not math.isfinite(value) or not schema["min"] <= value <= schema["max"])
            ):
                raise ChartQueryError("invalid_parameter:" + schema["name"])
            complete[schema["name"]] = value
        if (
            "fast_length" in complete
            and "slow_length" in complete
            and complete["fast_length"] >= complete["slow_length"]
        ):
            raise ChartQueryError("fast_length_must_be_less_than_slow_length")
        if (
            name == "ultimate_oscillator"
            and not complete["length_1"] <= complete["length_2"] <= complete["length_3"]
        ):
            raise ChartQueryError("lengths_must_be_ascending")
        if (
            name == "linreg_channel"
            and not complete["multiplier_1"] <= complete["multiplier_2"] <= complete["multiplier_3"]
        ):
            raise ChartQueryError("multipliers_must_be_ascending")
        pane = spec.get("pane", entry["default_pane"])
        if pane not in ("main", "separate"):
            raise ChartQueryError("invalid_pane")
        outputs += len(entry["output_variants"].get(complete.get("stoch_type"), entry["outputs"]))
        normalized.append({"id": name, "instance_id": instance, "params": complete, "pane": pane})
    if outputs > LIMITS["series"]:
        raise ChartQueryError("series_budget_exceeded")
    return normalized
