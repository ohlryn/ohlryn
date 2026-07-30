"""Cross-margin marking across instruments that share one underlying.

``underlying_netting`` is the account model an exchange calls portfolio margin:
spot collateral supports perpetual margin, so a long and a short on the same
underlying offset each other when the account is marked. Under the conservative
default each position is instead marked at its own worst intrabar price, which
counts the two sides of a hedge as losing at once.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from _toy_backtest import build_multi_instrument_inputs

# One wide candle: the drawdown that a hedge is supposed to survive lives in the
# gap between this low and this high.
_SIGNAL_CANDLE = {"open": 100, "high": 101, "low": 99, "close": 100}
_ENTRY_CANDLE = {"open": 100, "high": 160, "low": 40, "close": 100}
_FLAT_CANDLE = {"open": 100, "high": 101, "low": 99, "close": 100}

_HEDGE_CANDLES = [_SIGNAL_CANDLE, _ENTRY_CANDLE, _FLAT_CANDLE, _FLAT_CANDLE]

# Both signal columns fire, so the payload's direction alone decides the side.
_BOTH_SIDES_STRATEGY = """
from ohlryn.strategy import IStrategy

class ToyStrategy(IStrategy):
    can_short = False

    async def calculate_indicators(self, pair, dataframe):
        return dataframe.copy()

    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["enter_long"] = [position + 1 == (1) for position in range(len(rows))]
        rows["enter_short"] = [position + 1 == (1) for position in range(len(rows))]
        return rows

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = [position + 1 == (3) for position in range(len(rows))]
        rows["exit_short"] = [position + 1 == (3) for position in range(len(rows))]
        return rows
""".lstrip()

# BTC-SPOT and BTC-PERP share the BTC underlying, which is what nets.
_HEDGE_STRATEGIES = [
    {"id": "long-spot", "instrument_ids": ["BTC-SPOT"], "direction": "long_only"},
    {"id": "short-perp", "instrument_ids": ["BTC-PERP"], "direction": "short_only"},
]


def _hedge_inputs(tmp_path: Path, *, mark_policy: str):
    return build_multi_instrument_inputs(
        tmp_path,
        candles_by_instrument={
            "BTC-PERP": list(_HEDGE_CANDLES),
            "BTC-SPOT": list(_HEDGE_CANDLES),
        },
        strategy_source=_BOTH_SIDES_STRATEGY,
        strategies=_HEDGE_STRATEGIES,
        stake_amount=450,
        initial_cash=1000,
        margin_policy="cross",
        leverage=2,
        naked_short=True,
        maintenance_margin_rate=0.1,
        mark_policy=mark_policy,
    )


class TestUnderlyingNetting:
    def test_a_hedge_survives_a_swing_that_the_conservative_mark_liquidates(
        self, tmp_path: Path
    ) -> None:
        from ohlryn.backtest import run_backtest

        conservative = run_backtest(_hedge_inputs(tmp_path / "worst", mark_policy="position_worst"))
        netted = run_backtest(_hedge_inputs(tmp_path / "netted", mark_policy="underlying_netting"))

        assert conservative.report["status"] == "account_stopped"
        assert netted.report["status"] == "completed"

    def test_the_netted_run_closes_both_legs_on_their_signal(self, tmp_path: Path) -> None:
        import json

        from ohlryn.backtest import run_backtest

        result = run_backtest(_hedge_inputs(tmp_path, mark_policy="underlying_netting"))

        payload = result.artifact.serialized_files()["data/trades.jsonl"].decode("utf-8")
        reasons = {
            json.loads(line)["instrument_id"]: json.loads(line)["exit_reason"]
            for line in payload.splitlines()
        }

        assert reasons == {"BTC-PERP": "signal", "BTC-SPOT": "signal"}

    def test_an_unhedged_position_still_marks_at_its_worst_price(
        self, tmp_path: Path
    ) -> None:
        """Netting is not leniency: one-sided exposure nets to itself.

        The stake is larger than the hedge legs above because a single leg is
        half the exposure; what matters is that the netted account still stops
        when the drawdown is real rather than offset.
        """

        from ohlryn.backtest import run_backtest

        inputs = build_multi_instrument_inputs(
            tmp_path,
            candles_by_instrument={"BTC-SPOT": list(_HEDGE_CANDLES)},
            strategy_source=_BOTH_SIDES_STRATEGY,
            strategies=[
                {"id": "long-spot", "instrument_ids": ["BTC-SPOT"], "direction": "long_only"}
            ],
            stake_amount=800,
            initial_cash=1000,
            margin_policy="cross",
            leverage=2,
            naked_short=True,
            maintenance_margin_rate=0.1,
            mark_policy="underlying_netting",
        )

        assert run_backtest(inputs).report["status"] == "account_stopped"


class TestFundingAccrual:
    def test_offsetting_funding_lands_before_the_account_is_judged(
        self, tmp_path: Path
    ) -> None:
        """Funding is account-wide, so a hedge is judged on its funded net.

        Resolving one leg's funding and liquidation to completion before the
        other leg has funded would stop the account on a balance that never
        existed: the debit without its matching credit.
        """

        import json

        from ohlryn.backtest import run_backtest

        flat = [{"open": 100, "high": 101, "low": 99, "close": 100}] * 4
        inputs = build_multi_instrument_inputs(
            tmp_path,
            candles_by_instrument={"BTC-PERPA": list(flat), "BTC-PERPB": list(flat)},
            strategy_source=_BOTH_SIDES_STRATEGY,
            strategies=[
                {"id": "long-leg", "instrument_ids": ["BTC-PERPA"], "direction": "long_only"},
                {"id": "short-leg", "instrument_ids": ["BTC-PERPB"], "direction": "short_only"},
            ],
            stake_amount=200,
            initial_cash=1000,
            margin_policy="cross",
            leverage=2,
            naked_short=True,
            # Deliberately extreme: any single unmatched funding leg breaches it.
            maintenance_margin_rate=0.999,
            mark_policy="position_worst",
        )
        config = json.loads(inputs.config_path.read_text(encoding="utf-8"))
        config["cost_model"]["funding"] = {"enabled": True, "model": "fixed_rate", "rate": 1}
        inputs.config_path.write_text(json.dumps(config), encoding="utf-8")

        result = run_backtest(inputs)

        assert result.report["status"] == "completed"
        assert result.report["trade_count"] == 2


    def test_a_sparser_instrument_funds_only_on_its_own_candles(
        self, tmp_path: Path
    ) -> None:
        """How often a position funds is a property of its own data.

        The funded instrument carries its position across an hour it has no
        candle for. Adding a second instrument that does trade into that hour
        must not accrue funding for the first one there.
        """

        import json

        from ohlryn.backtest import run_backtest

        flat = {"open": 100, "high": 101, "low": 99, "close": 100}
        # Only BTC-PERPA trades; BTC-QUIET exists to put an extra timestamp on
        # the shared timeline, at an hour BTC-PERPA has no candle for.
        entering_only_on_perpa = _BOTH_SIDES_STRATEGY.replace(
            'rows["enter_long"] = [position + 1 == (1) for position in range(len(rows))]',
            'rows["enter_long"] = ['
            'position == 0 and pair == "BTC-PERPA" for position in range(len(rows))]',
        )

        def _funding_total(candles: dict, hours: dict) -> float:
            inputs = build_multi_instrument_inputs(
                tmp_path / str(len(candles)),
                candles_by_instrument=candles,
                hours_by_instrument=hours,
                strategy_source=entering_only_on_perpa,
                strategies=[
                    {
                        "id": "funded",
                        "instrument_ids": sorted(candles),
                        "direction": "long_only",
                    }
                ],
                stake_amount=200,
                initial_cash=1000,
                margin_policy="cross",
                leverage=2,
                maintenance_margin_rate=0.01,
            )
            config = json.loads(inputs.config_path.read_text(encoding="utf-8"))
            config["cost_model"]["funding"] = {
                "enabled": True,
                "model": "fixed_rate",
                "rate": 0.001,
            }
            inputs.config_path.write_text(json.dumps(config), encoding="utf-8")
            return run_backtest(inputs).report["funding_total"]

        alone = _funding_total({"BTC-PERPA": [flat] * 4}, {"BTC-PERPA": [0, 1, 3, 4]})
        alongside = _funding_total(
            {"BTC-PERPA": [flat] * 4, "BTC-QUIET": [flat] * 5},
            {"BTC-PERPA": [0, 1, 3, 4], "BTC-QUIET": [0, 1, 2, 3, 4]},
        )

        assert alone == alongside


class TestMarkPolicyScope:
    @pytest.mark.parametrize("margin_policy", ["cash", "isolated"])
    def test_netting_requires_cross_margin(self, tmp_path: Path, margin_policy: str) -> None:
        """Netting is an account-wide model, so per-position margin cannot use it."""

        from ohlryn.backtest import BacktestRunError, run_backtest

        inputs = build_multi_instrument_inputs(
            tmp_path,
            candles_by_instrument={"BTC-SPOT": list(_HEDGE_CANDLES)},
            strategy_source=_BOTH_SIDES_STRATEGY,
            strategies=[
                {"id": "long-spot", "instrument_ids": ["BTC-SPOT"], "direction": "long_only"}
            ],
            stake_amount=100,
            margin_policy=margin_policy,
            maintenance_margin_rate=0.1 if margin_policy == "isolated" else 0,
            mark_policy="underlying_netting",
        )

        with pytest.raises(BacktestRunError, match="mark_policy position_worst"):
            run_backtest(inputs)
