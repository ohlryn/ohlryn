---
title: "Trade types"
section: "Configuration and data"
purpose: "Look up the position and trade types passed to strategy callbacks."
---

# Trade runtime contract

The domain types a strategy callback receives and returns, and exactly what each
one does.

`ohlryn.models.trade` owns eleven callback-visible types: `PositionSide`,
`OrderType`, `StopLossTakeProfitContext`, `PositionEffect`, `EntryTargetContext`,
`OrderSpec`, `TakeProfitRequest`, `Order`, `Trade`, `EntryCandidate`, and
`GridEntry`. A strategy meets them through its callbacks — an entry-target
callback receives an `EntryTargetContext`, an entry callback answers with an
`OrderSpec`, a risk callback is handed a `Trade`, a grid callback returns
`GridEntry` values — so this is the reference for what those objects carry and
how they behave.

## Public runtime contract

- `OrderSpec.market(price)` and `OrderSpec.limit(price, time_in_force_seconds=60)`
  remain the public factory helpers.
- `TakeProfitRequest.to_dict()`, `from_dict()`, and `from_result()` preserve the
  legacy consumer shape for scalar or structured take-profit requests.
- `Order.__post_init__()` generates a UUID when `order_id` is falsey.
- `Order.to_dict()` emits the legacy write payload and intentionally omits
  `id` and `order_type`; `Order.from_dict()` defaults missing `order_type` to
  `MARKET`.
- `Trade.add_order()` mutates the position view for `OPEN`, `ADD`, `REDUCE`,
  and `CLOSE` orders, including weighted-average updates, realized PnL,
  successful entry/exit counters, custom tags, and exit state transitions.
- After `ADD`, `REDUCE`, or `CLOSE`, `current_stake_amount` is the remaining
  entry cost: `current_average_price * current_amount * multiplier / leverage`.
  An exit uses the entry-price fallback when the stored average is nonpositive,
  just as realized PnL does. Exit proceeds do not subtract from this cost;
  exhausting the quantity leaves zero cost. `max_stake_amount` records the
  highest entry cost held, while realized PnL and fees remain separate.
- `Order.stake_amount` retains its existing producer-specific meaning: live
  fills and backtest reductions record executed notional divided by leverage;
  a backtest full close records released entry cost. It is not a universal
  cost delta. Backtest reduction requests promote to a full close only when
  their execution-price quantity reaches the held quantity.
- Loading an existing trade preserves its serialized cost, including a legacy
  inconsistent value. These fill rules do not migrate stored trades; an
  existing position is recalculated only when a subsequent adjustment or
  close is applied. Correcting existing stored data is a separate operation.
- `Trade.to_dict()` / `Trade.from_dict()` preserve the legacy codec fields and
  accept the scalar `take_profit` read fallback when `take_profit_request` is
  absent.
- `initial_stop_loss` and `stop_loss`, and
  `initial_take_profit_request`/`initial_take_profit` and
  `take_profit_request`/`take_profit`, are distinct public values. The initial
  value is captured from the first managed entry fill and never moves when a
  later fill or update changes the current value.
- Live stop-loss and take-profit callbacks receive `INITIAL_ENTRY` once for a
  new managed entry fill, `POSITION_ADJUSTMENT` once for each managed add or
  reduction fill, and `UPDATE` otherwise. The handled fill marker is durable,
  so restart does not replay an initial or adjustment context.
- `Trade.from_dict()` reconstructs the dataclass through the public constructor
  path and then restores the serialized dynamic position fields so live
  position state round-trips losslessly within the approved codec fields even
  though the legacy payload still omits `id`.
- `Trade.multiplier` is the base units one contract of `amount` stands for,
  so every notional the position implies is `price * amount * multiplier`.
  It defaults to `1.0`, and `Trade.from_dict()` reads a payload without it
  as `1.0`, which is the position counted directly in its base asset.
- `Trade.calculate_unrealized_pnl()` falls back to `entry_price` when
  `current_average_price <= 0`.
- `Trade.calculate_unrealized_pnl_pct()` fails closed with
  `ValueError("current_average_price must be greater than 0")` when
  `current_average_price <= 0`.
- `Trade.get_entry_orders()`, `get_filled_orders()`, `get_exit_orders()`,
  `duration_str`, and `__str__` remain part of the runtime-facing behavior.
- `GridEntry.to_dict()` / `from_dict()` preserve the grid-level serialization
  shape used by grid-strategy consumers.

## Legacy compatibility notes

The following legacy read/write behaviors are kept for migration parity:

- `Trade.from_dict()` accepts a scalar `take_profit` fallback and converts it to
  `TakeProfitRequest(price=...)` when no structured request exists.
- A payload or schema-one live trade without `initial_take_profit_request`
  reads it as `None`; migration never copies the current target into the
  historical initial field.
- `Trade.to_dict()` still writes both `take_profit_request` and the scalar
  `take_profit` compatibility field.
- `Trade.from_dict()` restores `current_amount`, `current_stake_amount`,
  `current_average_price`, `max_stake_amount`, `nr_of_successful_entries`,
  `nr_of_successful_exits`, `orders`, and `custom_data` from the serialized
  payload after constructor initialization.
- `Trade.from_dict()` accepts missing `funding_fee` as `0.0`.
- `Order.from_dict()` accepts missing `fees`, `slippage`, `is_filled`,
  `tag`, and `realized_pnl` using the legacy defaults.

These compatibility choices are write-side omissions and read-side fallbacks
only. They do not imply a broader public migration adapter, a compatibility
module at the package root, or any consumer-specific DTO surface.

## Explicitly excluded scope

The contract does not add or imply:

- `EntryTarget`, `OrderStatus`, `MarketType`, `MarginMode`, `PendingOrder`, or
  `get_order_position_effect`
- simulator, live, WFA, reporting, exchange, or deployment behavior
- external import compatibility modules or subclass adapters
- additional runtime semantics beyond the exact public constructor, codec, and
  mutation helpers above

The canonical runtime owner is `ohlryn.models.trade`; consumer-specific behavior stays
outside this package boundary. The consuming application owns legacy database migration.
