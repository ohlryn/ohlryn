use crate::quantity::quantity_sum;
use crate::trade::{EquityPoint, FundingEvent, Order, OrderEffect, PositionSide, TakeProfitResult, Trade};

/// Return value of `adjust_position`
pub enum AdjustResult {
    /// Success (increase or partial close)
    Ok,
    /// A decrease request triggered a full close — handled by `close_position`
    FullClose,
    /// Failure (insufficient capital, no position, etc.)
    Failed,
}

/// Position manager — executes trades and tracks equity
///
/// Capital management (same as the canonical Python engine):
/// - `actual_capital` is initial capital plus cumulative realized PnL. Not deducted on open.
/// - Margin is computed as the sum of open positions' `stake_amount` (across all strategies).
/// - `equity = actual_capital + unrealized_pnl`
///
/// Ensemble support:
/// - Positions are managed by a composite index: `pair_idx * n_strategies + strategy_idx`.
/// - Set the active strategy context with `current_strategy_idx`, then call
///   `get_position`/`open_position` etc.
/// - `get_weighted_capital()` returns `actual_capital * strategy_weights[current_strategy_idx]`.
pub struct PositionManager {
    pub initial_capital: f64,
    /// Actual capital (initial capital + cumulative realized PnL). Kept as current_capital for
    /// legacy compatibility.
    pub current_capital: f64,
    pub commission_rate: f64,
    pub slippage_rate: f64,
    /// Composite index: pair_idx * n_strategies + strategy_idx
    positions: Vec<Option<Trade>>,
    /// Number of strategies
    n_strategies: usize,
    /// Number of pairs
    n_pairs: usize,
    /// Per-strategy weights
    strategy_weights: Vec<f64>,
    /// Currently active strategy index
    current_strategy_idx: usize,
    /// Full trade history
    pub trades: Vec<Trade>,
    /// Equity curve
    pub equity_curve: Vec<EquityPoint>,
    /// Tracks the equity peak (for O(1) drawdown calculation)
    peak_equity: f64,
    /// Last issued fill sequence (the canonical engine numbers fills from 1).
    order_seq: u64,
    /// Every funding settlement, in the order it was applied.
    pub funding_events: Vec<FundingEvent>,
    /// The take profit each open position was last asked for, full or partial,
    /// per slot — canonical `Trade.take_profit_request`. Kept here rather than
    /// on `Trade` so a strategy crate constructing trades is unaffected.
    take_profit_requests: Vec<Option<TakeProfitResult>>,
    /// (commission, slippage) per strategy -- canonical `cost_model_for`. Every
    /// strategy starts on the run's rates.
    strategy_costs: Vec<(f64, f64)>,
    /// When each slot entered the book, 0 for a slot not in it. The canonical
    /// book is a dict a slot joins on its first open attempt and leaves on its
    /// close, and a portfolio transaction walks positions in that order.
    book_order: Vec<u64>,
    /// Last book entry issued.
    book_seq: u64,
    /// Canonical ledger reservations, distinct from the trade mirror's stake.
    /// Adds accumulate notional; reductions release it proportionally.
    reserved_margin: Vec<f64>,
}

impl PositionManager {
    pub fn new(
        initial_capital: f64,
        commission_rate: f64,
        slippage_rate: f64,
        n_pairs: usize,
        n_strategies: usize,
        strategy_weights: Vec<f64>,
    ) -> Self {
        let n_strategies = n_strategies.max(1);
        let weights = if strategy_weights.is_empty() {
            vec![1.0; n_strategies]
        } else {
            strategy_weights
        };
        Self {
            initial_capital,
            current_capital: initial_capital,
            commission_rate,
            slippage_rate,
            positions: vec![None; n_pairs * n_strategies],
            n_strategies,
            n_pairs,
            strategy_weights: weights,
            current_strategy_idx: 0,
            trades: Vec::new(),
            equity_curve: Vec::with_capacity(50_000), // ~1 year of 15m candles ≈ 35K steps
            peak_equity: initial_capital,
            order_seq: 0,
            funding_events: Vec::new(),
            take_profit_requests: vec![None; n_pairs * n_strategies],
            strategy_costs: vec![(commission_rate, slippage_rate); n_strategies],
            book_order: vec![0; n_pairs * n_strategies],
            book_seq: 0,
            reserved_margin: vec![0.0; n_pairs * n_strategies],
        }
    }

    /// Enter the current strategy's slot in the book unless it is already there
    /// -- the canonical `current_trades.setdefault(key, None)` of an open attempt.
    fn enter_book(&mut self, pair_idx: usize) {
        let idx = self.slot_idx(pair_idx);
        if self.book_order[idx] == 0 {
            self.book_seq += 1;
            self.book_order[idx] = self.book_seq;
        }
    }

    /// The pairs one strategy holds open, in the order their slots entered the
    /// book -- canonical `get_all_positions()` filtered to that strategy.
    pub fn book_positions(&self, strategy_idx: usize) -> Vec<usize> {
        let mut held: Vec<(u64, usize)> = (0..self.n_pairs)
            .filter_map(|pair_idx| {
                let idx = pair_idx * self.n_strategies + strategy_idx;
                self.positions[idx].as_ref().filter(|trade| trade.is_open).map(|_| (self.book_order[idx], pair_idx))
            })
            .collect();
        held.sort_unstable();
        held.into_iter().map(|(_, pair_idx)| pair_idx).collect()
    }

    /// Price one strategy's fills with its own rates rather than the run's.
    pub fn set_strategy_costs(&mut self, strategy_idx: usize, commission_rate: f64, slippage_rate: f64) {
        if let Some(costs) = self.strategy_costs.get_mut(strategy_idx) {
            *costs = (commission_rate, slippage_rate);
        }
    }

    /// The commission rate of the strategy now filling.
    fn commission(&self) -> f64 {
        self.strategy_costs.get(self.current_strategy_idx).map_or(self.commission_rate, |costs| costs.0)
    }

    /// The slippage rate of the strategy now filling.
    fn slippage(&self) -> f64 {
        self.strategy_costs.get(self.current_strategy_idx).map_or(self.slippage_rate, |costs| costs.1)
    }

    /// The take profit the current strategy's position on this pair last stated.
    pub fn take_profit_request(&self, pair_idx: usize) -> Option<&TakeProfitResult> {
        self.take_profit_requests.get(self.slot_idx(pair_idx)).and_then(|request| request.as_ref())
    }

    /// Record the take profit the current strategy's position is working, or
    /// clear it -- canonical `Trade.take_profit_request = ...`. The position's
    /// `take_profit` follows it, as canonical `Trade.take_profit` is the
    /// request's price.
    pub fn set_take_profit_request(&mut self, pair_idx: usize, request: Option<TakeProfitResult>) {
        let price = request.as_ref().map(|request| match request {
            TakeProfitResult::FullExit(price) | TakeProfitResult::Partial { price, .. } => *price,
        });
        let idx = self.slot_idx(pair_idx);
        if let Some(slot) = self.take_profit_requests.get_mut(idx) {
            *slot = request;
        }
        if let Some(trade) = self.position_slot_mut(pair_idx) {
            trade.take_profit = price;
        }
    }

    /// Issue the next fill sequence. Called only once a fill is certain to happen.
    fn next_order_id(&mut self) -> u64 {
        self.order_seq += 1;
        self.order_seq
    }

    /// Set the currently active strategy index
    pub fn set_current_strategy(&mut self, strategy_idx: usize) {
        self.current_strategy_idx = strategy_idx;
    }

    /// Return the weighted capital for the currently active strategy
    ///
    /// Python: `executor.current_capital = actual_capital * weight`
    pub fn get_weighted_capital(&self) -> f64 {
        let weight = self.strategy_weights.get(self.current_strategy_idx).copied().unwrap_or(1.0);
        self.current_capital * weight
    }

    /// Compute the composite index
    #[inline]
    fn slot_idx(&self, pair_idx: usize) -> usize {
        pair_idx * self.n_strategies + self.current_strategy_idx
    }

    pub fn get_position(&self, pair_idx: usize) -> Option<&Trade> {
        let idx = self.slot_idx(pair_idx);
        self.positions
            .get(idx)
            .and_then(|opt| opt.as_ref())
            .filter(|t| t.is_open)
    }

    /// One strategy's open position on a pair, whichever strategy is current.
    pub fn position_of(&self, pair_idx: usize, strategy_idx: usize) -> Option<&Trade> {
        self.positions
            .get(pair_idx * self.n_strategies + strategy_idx)
            .and_then(|slot| slot.as_ref())
            .filter(|trade| trade.is_open)
    }

    pub fn has_position(&self, pair_idx: usize) -> bool {
        self.get_position(pair_idx).is_some()
    }

    /// Mutable reference to a position slot (for setting SL/TP)
    pub fn position_slot_mut(&mut self, pair_idx: usize) -> Option<&mut Trade> {
        let idx = self.slot_idx(pair_idx);
        self.positions
            .get_mut(idx)
            .and_then(|opt| opt.as_mut())
            .filter(|t| t.is_open)
    }

    /// Margin locked up by a single strategy (canonical `_get_strategy_used_margin`)
    fn strategy_used_margin(&self, strategy_idx: usize) -> f64 {
        (0..self.n_pairs)
            .filter_map(|pair_idx| self.positions[pair_idx * self.n_strategies + strategy_idx].as_ref())
            .filter(|trade| trade.is_open)
            .map(|trade| trade.current_stake_amount)
            .sum()
    }

    /// Margin in use (sum of stake_amount across all strategies × all pairs)
    pub fn get_used_margin(&self) -> f64 {
        self.positions
            .iter()
            .flatten()
            .filter(|t| t.is_open)
            .map(|t| t.current_stake_amount)
            .sum()
    }

    /// Sum of maintenance margin across all open positions
    ///
    /// `position_value = current_price * current_amount`
    /// `maintenance_margin = position_value * maintenance_margin_rate`
    ///
    /// `prices`: array of current prices, ordered by global pair_idx
    pub fn get_total_maintenance_margin(&self, prices: &[f64], maintenance_margin_rate: f64) -> f64 {
        let mut total = 0.0;
        for pair_idx in 0..self.n_pairs {
            let price = prices.get(pair_idx).copied().unwrap_or(0.0);
            if price <= 0.0 {
                continue;
            }
            for si in 0..self.n_strategies {
                let slot_idx = pair_idx * self.n_strategies + si;
                if let Some(Some(trade)) = self.positions.get(slot_idx) {
                    if trade.is_open {
                        let position_value = price * trade.current_amount;
                        total += position_value * maintenance_margin_rate;
                    }
                }
            }
        }
        total
    }

    /// Total equity = current_capital + sum of all unrealized PnL
    ///
    /// `prices`: array of current prices, ordered by global pair_idx
    pub fn get_total_equity(&self, prices: &[f64]) -> f64 {
        let mut unrealized_total = 0.0;
        for pair_idx in 0..self.n_pairs {
            let price = prices.get(pair_idx).copied().unwrap_or(0.0);
            if price <= 0.0 {
                continue;
            }
            for si in 0..self.n_strategies {
                let slot_idx = pair_idx * self.n_strategies + si;
                if let Some(Some(trade)) = self.positions.get(slot_idx) {
                    if trade.is_open {
                        unrealized_total += trade.calculate_unrealized_pnl(price);
                    }
                }
            }
        }
        self.current_capital + unrealized_total
    }

    /// Return the number of open positions for a given strategy — used to guard
    /// rank_candidates / max_open_trades
    pub fn count_open_trades_for_strategy(&self, strategy_idx: usize) -> usize {
        let mut count = 0;
        for pair_idx in 0..self.n_pairs {
            let slot_idx = pair_idx * self.n_strategies + strategy_idx;
            if let Some(Some(trade)) = self.positions.get(slot_idx) {
                if trade.is_open {
                    count += 1;
                }
            }
        }
        count
    }

    /// Return all open positions — used for iterating funding-fee application
    ///
    /// A Vec of `(pair_idx, strategy_idx, &Trade)` tuples
    pub fn get_all_positions(&self) -> Vec<(usize, usize, &Trade)> {
        let mut result = Vec::new();
        for pair_idx in 0..self.n_pairs {
            for si in 0..self.n_strategies {
                let slot_idx = pair_idx * self.n_strategies + si;
                if let Some(Some(trade)) = self.positions.get(slot_idx) {
                    if trade.is_open {
                        result.push((pair_idx, si, trade));
                    }
                }
            }
        }
        result
    }

    /// Canonical map order, including slots reserved by unsuccessful entries.
    pub(crate) fn book_trades(&self) -> Vec<&Trade> {
        let mut positions: Vec<_> = self.positions.iter().enumerate()
            .filter_map(|(slot, trade)| trade.as_ref().filter(|t| t.is_open)
                .map(|trade| (self.book_order[slot], trade))).collect();
        positions.sort_by_key(|(order, _)| *order);
        positions.into_iter().map(|(_, trade)| trade).collect()
    }

    /// Canonical `_ledger_open` / `_ledger_increase`: only a round-trip
    /// notional exceeding free margin retries once with 1e-9 less quantity.
    /// The trade mirror keeps its requested stake, whereas the ledger reserves
    /// actual filled notional. Sum its reservations in successful-open order;
    /// reconstructing them from a weighted average can change the last bit.
    fn admitted_quantity(&self, quantity: f64, fill_price: f64, leverage: f64) -> Option<f64> {
        let mut held: Vec<_> = self.positions.iter().enumerate()
            .filter_map(|(slot, trade)| trade.as_ref().filter(|trade| trade.is_open)
                .map(|trade| (trade.orders[0].order_id, self.reserved_margin[slot]))).collect();
        held.sort_by_key(|(order, _)| *order);
        let used = held.into_iter().fold(0.0, |sum, (_, margin)| sum + margin);
        let free = self.current_capital - used;
        [quantity, quantity * (1.0 - 1e-9)].into_iter()
            .find(|amount| fill_price.abs() * amount / leverage <= free)
    }

    /// Open a position
    ///
    /// Capital management, same as the canonical Python engine:
    /// - Not deducted from actual_capital
    /// - available = actual_capital - used_margin (shared across strategies)
    /// - If stake_amount > available, it is reduced to available
    pub fn open_position(
        &mut self,
        pair_idx: usize,
        pair_name: &str,
        side: PositionSide,
        price: f64,
        timestamp: i64,
        leverage: i32,
        stake_amount: Option<f64>,
        tag: Option<String>,
        strategy_id: Option<&str>,
    ) -> Option<&Trade> {
        // Read before any slot is borrowed; the rates belong to the strategy now filling.
        let (commission_rate, slippage_rate) = (self.commission(), self.slippage());
        self.enter_book(pair_idx);
        if self.has_position(pair_idx) {
            return None;
        }

        let used_margin = self.get_used_margin();
        let available_capital = self.current_capital - used_margin;

        let stake = stake_amount.unwrap_or(available_capital);
        let actual_stake = stake.min(available_capital);
        if actual_stake <= 0.0 {
            return None;
        }

        // Apply slippage
        let slipped_price = match side {
            PositionSide::Long => price + price.abs() * slippage_rate,
            PositionSide::Short => price - price.abs() * slippage_rate,
        };

        let amount = self.admitted_quantity(actual_stake / slipped_price * leverage as f64, slipped_price, leverage as f64)?;
        let position_value = slipped_price * amount;
        let commission = position_value * commission_rate;

        // Track the dollar cost of slippage
        let entry_slippage = (slipped_price - price).abs() / price * actual_stake * leverage as f64;

        let order = Order {
            timestamp,
            side: "buy".to_string(),
            price: slipped_price,
            amount,
            cost: actual_stake,
            tag: tag.clone(),
            order_id: self.next_order_id(),
            effect: OrderEffect::Open,
            requested_price: price,
            fees: commission,
            slippage: entry_slippage,
            realized_pnl: 0.0,
        };

        let trade = Trade {
            entry_date: timestamp,
            entry_price: slipped_price,
            exit_date: None,
            exit_price: None,
            side,
            stake_amount: actual_stake,
            amount,
            current_amount: amount,
            current_stake_amount: actual_stake,
            max_stake_amount: actual_stake,
            current_average_price: slipped_price,
            leverage,
            stop_loss: None,
            initial_stop_loss: None,
            take_profit: None,
            is_open: true,
            pnl: 0.0,
            pnl_pct: 0.0,
            enter_tag: tag,
            exit_tag: None,
            pair: pair_name.to_string(),
            strategy_id: strategy_id.map(|s| s.to_string()),
            nr_of_successful_entries: 1,
            nr_of_successful_exits: 0,
            commission,
            funding_fee: 0.0,
            slippage: entry_slippage,
            orders: vec![order],
            custom_data: std::collections::HashMap::new(),
        };

        // Python: current_capital -= entry_fees
        self.current_capital -= commission;

        let slot_idx = self.slot_idx(pair_idx);
        self.reserved_margin[slot_idx] = position_value / leverage as f64;
        self.positions[slot_idx] = Some(trade);
        self.take_profit_requests[slot_idx] = None;
        self.positions[slot_idx].as_ref().filter(|t| t.is_open)
    }

    /// Close a position
    ///
    /// Same as the canonical Python engine: current_capital += realized_pnl - exit_fees
    pub fn close_position(
        &mut self,
        pair_idx: usize,
        price: f64,
        timestamp: i64,
        tag: Option<&str>,
    ) -> bool {
        // Read before any slot is borrowed; the rates belong to the strategy now filling.
        let (commission_rate, slippage_rate) = (self.commission(), self.slippage());
        let slot_idx = self.slot_idx(pair_idx);
        if !self.positions[slot_idx].as_ref().is_some_and(|trade| trade.is_open) {
            return false;
        }
        let order_id = self.next_order_id();
        let trade = self.positions[slot_idx].as_mut().unwrap();

        // Apply slippage (exit direction)
        let slipped_price = match trade.side {
            PositionSide::Long => price - price.abs() * slippage_rate,
            PositionSide::Short => price + price.abs() * slippage_rate,
        };

        // Realized PnL
        let realized_pnl = (slipped_price - trade.current_average_price)
            * trade.side.value()
            * trade.current_amount;

        // Exit commission
        let position_value = slipped_price * trade.current_amount;
        let exit_fees = position_value * commission_rate;

        // Track the dollar cost of exit slippage
        let exit_slippage = (slipped_price - price).abs() / price * trade.current_stake_amount * trade.leverage as f64;

        let tag_owned = tag.map(|s| s.to_string());

        trade.exit_date = Some(timestamp);
        trade.exit_price = Some(slipped_price);
        trade.is_open = false;
        // Python: trade.pnl += realized_pnl (includes accumulated PnL from DCA partial closes)
        trade.pnl += realized_pnl;
        trade.pnl_pct = if trade.max_stake_amount > 0.0 {
            trade.pnl / trade.max_stake_amount * 100.0
        } else {
            0.0
        };
        trade.exit_tag = tag_owned.clone();
        trade.commission += exit_fees;
        trade.slippage += exit_slippage;
        trade.nr_of_successful_exits += 1;

        trade.orders.push(Order {
            timestamp,
            side: "sell".to_string(),
            price: slipped_price,
            amount: trade.current_amount,
            cost: trade.current_stake_amount,
            tag: tag_owned,
            order_id,
            effect: OrderEffect::Close,
            requested_price: price,
            fees: exit_fees,
            slippage: exit_slippage,
            realized_pnl,
        });

        // Adjust capital: reflect only realized PnL minus exit commission (same as the
        // canonical Python engine)
        self.current_capital += realized_pnl - exit_fees;

        // Append to trade history
        let closed_trade = self.positions[slot_idx].take().unwrap();
        self.take_profit_requests[slot_idx] = None;
        self.book_order[slot_idx] = 0;
        self.reserved_margin[slot_idx] = 0.0;
        self.trades.push(closed_trade);

        true
    }

    /// Open exactly `quantity` -- the canonical `open_position(quantity=...)` a
    /// portfolio transaction places. The stake is what that quantity costs at
    /// the fill, and an entry the account cannot afford is refused rather than
    /// shrunk.
    #[allow(clippy::too_many_arguments)]
    pub fn open_position_quantity(
        &mut self,
        pair_idx: usize,
        pair_name: &str,
        side: PositionSide,
        price: f64,
        timestamp: i64,
        leverage: i32,
        quantity: f64,
        tag: Option<String>,
        strategy_id: Option<&str>,
    ) -> Option<&Trade> {
        let (commission_rate, slippage_rate) = (self.commission(), self.slippage());
        self.enter_book(pair_idx);
        if self.has_position(pair_idx) {
            return None;
        }
        let slipped_price = match side {
            PositionSide::Long => price + price.abs() * slippage_rate,
            PositionSide::Short => price - price.abs() * slippage_rate,
        };
        let stake = quantity * slipped_price / leverage as f64;
        if stake > self.current_capital - self.get_used_margin() || stake <= 0.0 {
            return None;
        }
        let quantity = self.admitted_quantity(quantity, slipped_price, leverage as f64)?;
        let commission = slipped_price * quantity * commission_rate;
        let entry_slippage = (slipped_price - price).abs() / price * stake * leverage as f64;
        let order = Order {
            timestamp,
            side: "buy".to_string(),
            price: slipped_price,
            amount: quantity,
            cost: stake,
            tag: tag.clone(),
            order_id: self.next_order_id(),
            effect: OrderEffect::Open,
            requested_price: price,
            fees: commission,
            slippage: entry_slippage,
            realized_pnl: 0.0,
        };
        let trade = Trade {
            entry_date: timestamp,
            entry_price: slipped_price,
            exit_date: None,
            exit_price: None,
            side,
            stake_amount: stake,
            amount: quantity,
            current_amount: quantity,
            current_stake_amount: stake,
            max_stake_amount: stake,
            current_average_price: slipped_price,
            leverage,
            stop_loss: None,
            initial_stop_loss: None,
            take_profit: None,
            is_open: true,
            pnl: 0.0,
            pnl_pct: 0.0,
            enter_tag: tag,
            exit_tag: None,
            pair: pair_name.to_string(),
            strategy_id: strategy_id.map(|s| s.to_string()),
            nr_of_successful_entries: 1,
            nr_of_successful_exits: 0,
            commission,
            funding_fee: 0.0,
            slippage: entry_slippage,
            orders: vec![order],
            custom_data: std::collections::HashMap::new(),
        };
        self.current_capital -= commission;
        let slot_idx = self.slot_idx(pair_idx);
        self.reserved_margin[slot_idx] = slipped_price * quantity / leverage as f64;
        self.positions[slot_idx] = Some(trade);
        self.take_profit_requests[slot_idx] = None;
        self.positions[slot_idx].as_ref()
    }

    /// Add or take off exactly `quantity` -- the canonical
    /// `adjust_position(quantity=..., target_budget=...)` a portfolio transaction
    /// places. An addition is refused when the account cannot afford it or when
    /// it would carry this strategy's slots, marked at `marks`, past
    /// `target_budget`. A reduction of the whole position closes it, the close
    /// order carrying `tag` while the trade records no exit reason. The held
    /// quantity moves in decimal, so a lot step held stays whole.
    #[allow(clippy::too_many_arguments)]
    pub fn adjust_position_quantity(
        &mut self,
        pair_idx: usize,
        increase: bool,
        quantity: f64,
        price: f64,
        timestamp: i64,
        tag: Option<&str>,
        target_budget: Option<f64>,
        marks: &[f64],
    ) -> AdjustResult {
        let (commission_rate, slippage_rate) = (self.commission(), self.slippage());
        let Some(trade) = self.get_position(pair_idx) else {
            return AdjustResult::Failed;
        };
        let (side, leverage) = (trade.side, trade.leverage as f64);
        let buying = (side == PositionSide::Long) == increase;
        let slipped_price = if buying { price + price.abs() * slippage_rate } else { price - price.abs() * slippage_rate };
        let stake = quantity * slipped_price / leverage;
        let slot_idx = self.slot_idx(pair_idx);

        if increase {
            if stake > self.current_capital - self.get_used_margin() {
                return AdjustResult::Failed;
            }
            let weight = self.strategy_weights.get(self.current_strategy_idx).copied().unwrap_or(1.0);
            let strategy_available = match target_budget {
                // The transaction fixed its equity budget; retained slots are
                // marked rather than capped by realized capital a second time.
                Some(budget) => {
                    let marked: f64 = self
                        .book_positions(self.current_strategy_idx)
                        .into_iter()
                        .map(|held| {
                            let position = self.positions[held * self.n_strategies + self.current_strategy_idx]
                                .as_ref()
                                .unwrap();
                            let mark = marks.get(held).copied().filter(|mark| *mark > 0.0).unwrap_or(position.entry_price);
                            position.current_amount * mark / position.leverage as f64
                        })
                        .sum();
                    budget - marked
                }
                None => self.current_capital * weight - self.strategy_used_margin(self.current_strategy_idx),
            };
            if stake > strategy_available + 1e-10 {
                return AdjustResult::Failed;
            }
            let commission = slipped_price * quantity * commission_rate;
            let add_slippage = (slipped_price - price).abs() / price * stake * leverage;
            let Some(quantity) = self.admitted_quantity(quantity, slipped_price, leverage) else { return AdjustResult::Failed; };
            // Canonical increase orders keep fees computed before a retry;
            // the ledger debits the fee on the smaller actual fill.
            let ledger_commission = slipped_price * quantity * commission_rate;
            let filled_stake = (quantity / leverage) * slipped_price;
            let order_id = self.next_order_id();
            self.reserved_margin[slot_idx] += slipped_price * quantity / leverage;
            let trade = self.positions[slot_idx].as_mut().unwrap();
            let total_value = trade.current_average_price * trade.current_amount + slipped_price * quantity;
            trade.current_amount = quantity_sum(trade.current_amount, quantity);
            trade.current_average_price = total_value / trade.current_amount;
            trade.current_stake_amount = trade.current_average_price * trade.current_amount / leverage;
            if trade.current_stake_amount > trade.max_stake_amount {
                trade.max_stake_amount = trade.current_stake_amount;
            }
            trade.nr_of_successful_entries += 1;
            trade.commission += commission;
            trade.slippage += add_slippage;
            trade.orders.push(Order {
                timestamp,
                side: "buy".to_string(),
                price: slipped_price,
                amount: quantity,
                cost: filled_stake,
                tag: tag.map(|s| s.to_string()),
                order_id,
                effect: OrderEffect::Add,
                requested_price: price,
                fees: commission,
                slippage: add_slippage,
                realized_pnl: 0.0,
            });
            self.current_capital -= ledger_commission;
            return AdjustResult::Ok;
        }

        if quantity >= self.positions[slot_idx].as_ref().unwrap().current_amount {
            self.close_position(pair_idx, price, timestamp, None);
            if let Some(order) = self.trades.last_mut().and_then(|closed| closed.orders.last_mut()) {
                order.tag = tag.map(|s| s.to_string());
            }
            return AdjustResult::FullClose;
        }
        let fees = slipped_price * quantity * commission_rate;
        let reduce_slippage = (slipped_price - price).abs() / price * stake * leverage;
        let order_id = self.next_order_id();
        let trade = self.positions[slot_idx].as_mut().unwrap();
        let average = if trade.current_average_price > 0.0 { trade.current_average_price } else { trade.entry_price };
        let realized_pnl = (slipped_price - average) * side.value() * quantity;
        trade.pnl += realized_pnl;
        let margin = self.reserved_margin[slot_idx];
        self.reserved_margin[slot_idx] = margin - margin * (quantity / trade.current_amount);
        trade.current_amount = quantity_sum(trade.current_amount, -quantity);
        // Canonical Trade.add_order(REDUCE) keeps remaining cost on the entry basis.
        trade.current_stake_amount = average * trade.current_amount / leverage;
        trade.nr_of_successful_exits += 1;
        trade.commission += fees;
        trade.slippage += reduce_slippage;
        trade.orders.push(Order {
            timestamp,
            side: "sell".to_string(),
            price: slipped_price,
            amount: quantity,
            cost: stake,
            tag: tag.map(|s| s.to_string()),
            order_id,
            effect: OrderEffect::Reduce,
            requested_price: price,
            fees,
            slippage: reduce_slippage,
            realized_pnl,
        });
        self.current_capital += realized_pnl - fees;
        AdjustResult::Ok
    }

    /// DCA: adjust position size
    ///
    /// - `stake_amount > 0`: increase (DCA add-on entry)
    /// - `stake_amount < 0`: decrease (partial close)
    ///
    /// Same logic as Python's `_handle_position_adjustment`.
    pub fn adjust_position(
        &mut self,
        pair_idx: usize,
        stake_amount: f64,
        price: f64,
        timestamp: i64,
        leverage: i32,
        tag: Option<&str>,
    ) -> AdjustResult {
        // Read before any slot is borrowed; the rates belong to the strategy now filling.
        let (commission_rate, slippage_rate) = (self.commission(), self.slippage());
        if !self.has_position(pair_idx) {
            return AdjustResult::Failed;
        }

        let slot_idx = self.slot_idx(pair_idx);

        if stake_amount > 0.0 {
            // Increase: DCA add-on entry. The canonical `EnsemblePositionManager.adjust_position`
            // does not clip the increase — if it exceeds account availability or the strategy's
            // weighted availability (`capital × weight − strategy margin`), the order itself is
            // rejected.
            let used_margin = self.get_used_margin();
            let available = self.current_capital - used_margin;
            if stake_amount > available {
                return AdjustResult::Failed;
            }
            let weight = self.strategy_weights.get(self.current_strategy_idx).copied().unwrap_or(1.0);
            let strategy_available = self.current_capital * weight - self.strategy_used_margin(self.current_strategy_idx);
            if stake_amount > strategy_available + 1e-10 {
                return AdjustResult::Failed;
            }
            let actual_stake = stake_amount;

            let trade = self.positions[slot_idx].as_ref().unwrap();
            let side = trade.side;

            let slipped_price = match side {
                PositionSide::Long => price + price.abs() * slippage_rate,
                PositionSide::Short => price - price.abs() * slippage_rate,
            };

            let requested_amount = actual_stake / slipped_price * leverage as f64;
            let commission = slipped_price * requested_amount * commission_rate;
            let add_slippage =
                (slipped_price - price).abs() / price * actual_stake * leverage as f64;
            let Some(add_amount) = self.admitted_quantity(requested_amount, slipped_price, leverage as f64) else { return AdjustResult::Failed; };
            let position_value = slipped_price * add_amount;
            let ledger_commission = position_value * commission_rate;
            let filled_stake = (add_amount / leverage as f64) * slipped_price;

            let order_id = self.next_order_id();
            self.reserved_margin[slot_idx] += position_value / leverage as f64;
            // Recompute the average price (same as the canonical Python engine)
            {
                let trade = self.positions[slot_idx].as_mut().unwrap();
                let old_amount = trade.current_amount;
                let old_avg = trade.current_average_price;
                let new_total_amount = old_amount + add_amount;
                let new_avg = (old_avg * old_amount + slipped_price * add_amount) / new_total_amount;

                trade.current_amount = new_total_amount;
                trade.current_stake_amount = new_avg * new_total_amount / leverage as f64;
                if trade.current_stake_amount > trade.max_stake_amount {
                    trade.max_stake_amount = trade.current_stake_amount;
                }
                trade.current_average_price = new_avg;
                trade.nr_of_successful_entries += 1;
                trade.commission += commission;
                trade.slippage += add_slippage;
                trade.orders.push(Order {
                    timestamp,
                    side: "buy".to_string(),
                    price: slipped_price,
                    amount: add_amount,
                    cost: filled_stake,
                    tag: tag.map(|s| s.to_string()),
                    order_id,
                    effect: OrderEffect::Add,
                    requested_price: price,
                    fees: commission,
                    slippage: add_slippage,
                    realized_pnl: 0.0,
                });
            }

            // Deduct only the entry commission from capital (same as the canonical Python engine)
            self.current_capital -= ledger_commission;

            AdjustResult::Ok
        } else {
            // Decrease: partial close
            let abs_stake = stake_amount.abs();

            let trade = self.positions[slot_idx].as_ref().unwrap();
            let side = trade.side;
            let avg_price = trade.current_average_price;
            let current_amount = trade.current_amount;

            let slipped_price = match side {
                PositionSide::Long => price - price.abs() * slippage_rate,
                PositionSide::Short => price + price.abs() * slippage_rate,
            };

            let requested_amount = abs_stake * leverage as f64 / slipped_price;

            if requested_amount >= current_amount {
                // Treat as a full close
                self.close_position(pair_idx, price, timestamp, tag);
                return AdjustResult::FullClose;
            }

            // Partial close
            let realized_pnl = (slipped_price - avg_price) * side.value() * requested_amount;
            let position_value = slipped_price * requested_amount;
            let fees = position_value * commission_rate;
            let reduce_slippage =
                (slipped_price - price).abs() / price * abs_stake * leverage as f64;

            let order_id = self.next_order_id();
            let margin = self.reserved_margin[slot_idx];
            self.reserved_margin[slot_idx] = margin - margin * (requested_amount / current_amount);
            {
                let trade = self.positions[slot_idx].as_mut().unwrap();
                trade.current_amount -= requested_amount;
                // Canonical Trade.add_order(REDUCE) keeps remaining cost on the entry basis.
                trade.current_stake_amount = avg_price * trade.current_amount / trade.leverage as f64;
                trade.pnl += realized_pnl;
                trade.nr_of_successful_exits += 1;
                trade.commission += fees;
                trade.slippage += reduce_slippage;
                trade.orders.push(Order {
                    timestamp,
                    side: "sell".to_string(),
                    price: slipped_price,
                    amount: requested_amount,
                    cost: abs_stake,
                    tag: tag.map(|s| s.to_string()),
                    order_id,
                    effect: OrderEffect::Reduce,
                    requested_price: price,
                    fees,
                    slippage: reduce_slippage,
                    realized_pnl,
                });
            }

            // Same as the canonical Python engine: realized PnL minus exit commission
            self.current_capital += realized_pnl - fees;

            AdjustResult::Ok
        }
    }

    /// Apply the funding fee (for a specific pair_idx + the current strategy_idx)
    ///
    /// Same calculation as the canonical Python engine:
    /// - fee = current_amount * current_price * funding_rate * side_value
    /// - Long + positive rate → long pays short → capital decreases
    /// - Short + positive rate → short receives from long → capital increases
    pub fn apply_funding_fee(&mut self, pair_idx: usize, funding_rate: f64, current_price: f64, timestamp: i64) {
        self.apply_funding_fee_at(pair_idx, self.current_strategy_idx, funding_rate, current_price, timestamp);
    }

    /// Apply the funding fee to a specific composite slot (pair_idx, strategy_idx) — used
    /// when iterating via get_all_positions(). Every settlement is recorded in
    /// `funding_events`, the per-application stream the canonical cost ledger publishes.
    pub fn apply_funding_fee_at(
        &mut self,
        pair_idx: usize,
        strategy_idx: usize,
        funding_rate: f64,
        current_price: f64,
        timestamp: i64,
    ) {
        if funding_rate == 0.0 {
            return;
        }
        let slot_idx = pair_idx * self.n_strategies + strategy_idx;
        let Some(trade) = self.positions[slot_idx].as_mut() else {
            return;
        };
        if !trade.is_open {
            return;
        }
        // Long side_value = 1.0, Short side_value = -1.0
        // fee > 0: Long pays (capital decreases), Short receives (capital increases)
        let fee = trade.current_amount * current_price * funding_rate * trade.side.value();
        trade.funding_fee += fee;
        self.funding_events.push(FundingEvent {
            timestamp,
            pair: trade.pair.clone(),
            strategy_id: trade.strategy_id.clone(),
            amount: fee,
        });
        self.current_capital -= fee;
    }

    /// Update equity (every candle)
    ///
    /// prices is indexed by pair_idx. Sums positions across all strategies.
    pub fn update_equity(
        &mut self,
        timestamp: i64,
        prices: &[f64],
        low_prices: &[f64],
        high_prices: &[f64],
    ) {
        let mut unrealized_pnl = 0.0;
        let mut min_unrealized_pnl = 0.0;
        let mut max_unrealized_pnl = 0.0;

        for pair_idx in 0..self.n_pairs {
            let price = prices.get(pair_idx).copied().unwrap_or(0.0);
            if price == 0.0 {
                continue;
            }

            for si in 0..self.n_strategies {
                let slot_idx = pair_idx * self.n_strategies + si;
                let Some(Some(trade)) = self.positions.get(slot_idx) else { continue };
                if !trade.is_open {
                    continue;
                }

                // Unrealized PnL based on the close price
                unrealized_pnl += trade.calculate_unrealized_pnl(price);

                // Min/max unrealized PnL based on low/high
                let low = low_prices.get(pair_idx).copied().unwrap_or(0.0);
                let high = high_prices.get(pair_idx).copied().unwrap_or(0.0);
                let (low, high) = if low == 0.0 || high == 0.0 {
                    (price, price)
                } else {
                    (low, high)
                };

                let (min_pnl, max_pnl) = match trade.side {
                    PositionSide::Long => (
                        trade.calculate_unrealized_pnl(low),
                        trade.calculate_unrealized_pnl(high),
                    ),
                    PositionSide::Short => (
                        trade.calculate_unrealized_pnl(high),
                        trade.calculate_unrealized_pnl(low),
                    ),
                };
                min_unrealized_pnl += min_pnl;
                max_unrealized_pnl += max_pnl;
            }
        }

        let equity = self.current_capital + unrealized_pnl;
        let min_equity = self.current_capital + min_unrealized_pnl;
        let max_equity = self.current_capital + max_unrealized_pnl;

        // Drawdown is computed against min_equity (worst case within the candle)
        // Peak tracking: O(1) — updated against max_equity
        if max_equity > self.peak_equity {
            self.peak_equity = max_equity;
        }
        let drawdown = if self.peak_equity > 0.0 {
            (min_equity - self.peak_equity) / self.peak_equity
        } else {
            0.0
        };

        self.equity_curve.push(EquityPoint {
            timestamp,
            equity,
            min_equity,
            max_equity,
            drawdown,
            capital: self.current_capital,
            unrealized_pnl,
        });
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn make_pm() -> PositionManager {
        PositionManager::new(1000.0, 0.0005, 0.0002, 1, 1, vec![1.0])
    }

    #[test]
    fn terminal_book_order_includes_failed_attempts_and_restarts_after_close() {
        let mut pm = PositionManager::new(1000.0, 0.0, 0.0, 2, 1, vec![1.0]);
        assert!(pm.open_position_quantity(0, "A", PositionSide::Long, 100.0, 0, 1, 20.0, None, None).is_none());
        pm.open_position_quantity(1, "B", PositionSide::Long, 100.0, 1, 1, 1.0, None, None);
        pm.open_position_quantity(0, "A", PositionSide::Long, 100.0, 1, 1, 1.0, None, None);
        assert_eq!(pm.book_trades().iter().map(|t| t.pair.as_str()).collect::<Vec<_>>(), ["A", "B"]);
        assert_eq!(pm.book_trades()[0].orders[0].order_id, 2);
        pm.close_position(0, 100.0, 2, None);
        pm.open_position_quantity(0, "A", PositionSide::Long, 100.0, 3, 1, 1.0, None, None);
        assert_eq!(pm.book_trades().iter().map(|t| t.pair.as_str()).collect::<Vec<_>>(), ["B", "A"]);
    }

    // ── Ensemble tests ──────────────────────────────────────────────

    #[test]
    fn test_ensemble_two_strategies_same_pair_independent_positions() {
        // Two strategies can hold independent positions on the same pair (pair_idx=0)
        let mut pm = PositionManager::new(1000.0, 0.0, 0.0, 1, 2, vec![1.0, 1.0]);

        pm.set_current_strategy(0);
        pm.open_position(0, "BTC", PositionSide::Long, 100.0, 0, 1, Some(100.0), None, None);

        pm.set_current_strategy(1);
        pm.open_position(0, "BTC", PositionSide::Short, 100.0, 0, 1, Some(100.0), None, None);

        pm.set_current_strategy(0);
        let pos0 = pm.get_position(0).unwrap();
        assert_eq!(pos0.side, PositionSide::Long);

        pm.set_current_strategy(1);
        let pos1 = pm.get_position(0).unwrap();
        assert_eq!(pos1.side, PositionSide::Short);
    }

    #[test]
    fn test_ensemble_weighted_capital_returns_actual_times_weight() {
        // get_weighted_capital() returns actual_capital * strategy_weight
        let mut pm = PositionManager::new(1000.0, 0.0, 0.0, 1, 2, vec![0.6, 0.4]);

        pm.set_current_strategy(0);
        let wc0 = pm.get_weighted_capital();
        assert!((wc0 - 600.0).abs() < 1e-8, "weighted_capital={}", wc0);

        pm.set_current_strategy(1);
        let wc1 = pm.get_weighted_capital();
        assert!((wc1 - 400.0).abs() < 1e-8, "weighted_capital={}", wc1);
    }

    #[test]
    fn test_ensemble_single_strategy_backwards_compatible() {
        // With n_strategies=1, weight=[1.0], behavior matches the pre-ensemble implementation
        let mut pm = PositionManager::new(1000.0, 0.0, 0.0, 2, 1, vec![1.0]);
        pm.set_current_strategy(0);
        pm.open_position(0, "BTC", PositionSide::Long, 100.0, 0, 1, Some(100.0), None, None);
        pm.open_position(1, "ETH", PositionSide::Long, 50.0, 0, 1, Some(50.0), None, None);

        assert!(pm.get_position(0).is_some());
        assert!(pm.get_position(1).is_some());
        assert!((pm.get_weighted_capital() - 1000.0).abs() < 1e-8);
    }

    #[test]
    fn test_ensemble_available_capital_respects_cross_strategy_margin() {
        // When strategy 0 is using margin, strategy 1's available capital also shrinks
        // (shared capital pool)
        let mut pm = PositionManager::new(1000.0, 0.0, 0.0, 1, 2, vec![0.5, 0.5]);

        pm.set_current_strategy(0);
        pm.open_position(0, "BTC", PositionSide::Long, 100.0, 0, 1, Some(300.0), None, None);

        // Strategy 1's available capital = actual_capital(1000) - used_margin(300) = 700, but
        // with weight 0.5, weighted_capital = 500, so available = min(500, 700) → 500
        // used_margin is the sum across all strategies, so 300 has already been deducted
        pm.set_current_strategy(1);
        let margin = pm.get_used_margin();
        assert!((margin - 300.0).abs() < 1e-8, "used_margin={}", margin);
    }

    #[test]
    fn test_ensemble_get_all_positions_returns_open_positions() {
        // get_all_positions() returns (pair_idx, strategy_idx, &Trade)
        let mut pm = PositionManager::new(1000.0, 0.0, 0.0, 2, 2, vec![1.0, 1.0]);

        pm.set_current_strategy(0);
        pm.open_position(0, "BTC", PositionSide::Long, 100.0, 0, 1, Some(100.0), None, None);
        pm.set_current_strategy(1);
        pm.open_position(1, "ETH", PositionSide::Long, 50.0, 0, 1, Some(100.0), None, None);

        let all = pm.get_all_positions();
        assert_eq!(all.len(), 2);
        // pair_idx=0, strategy_idx=0
        assert!(all.iter().any(|(pi, si, _)| *pi == 0 && *si == 0));
        // pair_idx=1, strategy_idx=1
        assert!(all.iter().any(|(pi, si, _)| *pi == 1 && *si == 1));
    }

    // ── Legacy tests (n_strategies=1 — backward compatibility) ──────────────────

    #[test]
    fn test_apply_funding_fee_long_positive_rate() {
        // Long position + positive funding rate → capital decreases (long pays short)
        let mut pm = make_pm();
        pm.open_position(0, "BTC", PositionSide::Long, 100.0, 0, 1, Some(100.0), None, None);

        let capital_before = pm.current_capital;
        // amount ≈ 100 / 100.0 = ~1.0 (excluding slippage)
        let trade = pm.get_position(0).unwrap();
        let amount = trade.current_amount;
        let expected_fee = amount * 100.0 * 0.001; // rate 0.1%

        pm.apply_funding_fee(0, 0.001, 100.0, 0);

        let capital_after = pm.current_capital;
        assert!(
            (capital_before - capital_after - expected_fee).abs() < 1e-8,
            "capital diff={} expected={}",
            capital_before - capital_after,
            expected_fee
        );

        let trade = pm.get_position(0).unwrap();
        assert!(
            (trade.funding_fee - expected_fee).abs() < 1e-8,
            "funding_fee={}",
            trade.funding_fee
        );
    }

    #[test]
    fn test_apply_funding_fee_short_positive_rate() {
        // Short position + positive funding rate → capital increases (short receives from long)
        let mut pm = make_pm();
        pm.open_position(0, "BTC", PositionSide::Short, 100.0, 0, 1, Some(100.0), None, None);

        let capital_before = pm.current_capital;
        let trade = pm.get_position(0).unwrap();
        let amount = trade.current_amount;
        // fee = amount * price * rate * side_value(-1) → negative → capital increases
        let expected_fee = amount * 100.0 * 0.001 * (-1.0);

        pm.apply_funding_fee(0, 0.001, 100.0, 0);

        let capital_after = pm.current_capital;
        // capital -= fee → capital -= negative → capital increases
        assert!(
            (capital_after - capital_before + expected_fee).abs() < 1e-8,
            "capital_after={} capital_before={}",
            capital_after,
            capital_before
        );
    }

    #[test]
    fn test_apply_funding_fee_zero_rate() {
        // No capital change when the funding rate is 0
        let mut pm = make_pm();
        pm.open_position(0, "BTC", PositionSide::Long, 100.0, 0, 1, Some(100.0), None, None);
        let capital_before = pm.current_capital;

        pm.apply_funding_fee(0, 0.0, 100.0, 0);

        assert_eq!(pm.current_capital, capital_before);
    }

    #[test]
    fn test_apply_funding_fee_no_position() {
        // Safe no-op when there is no position
        let mut pm = make_pm();
        let capital_before = pm.current_capital;
        pm.apply_funding_fee(0, 0.001, 100.0, 0);
        assert_eq!(pm.current_capital, capital_before);
    }

    #[test]
    fn test_adjust_position_increase_updates_avg_price() {
        // Average price is updated correctly on an increase
        // Long: enter $100 at price 100 → add $100 at price 110 → avg = (100*amount1 + 110*amount2) / total
        let mut pm = PositionManager::new(2000.0, 0.0, 0.0, 1, 1, vec![1.0]); // simplified with commission/slippage at 0
        pm.open_position(0, "BTC", PositionSide::Long, 100.0, 0, 1, Some(100.0), None, None);

        let amount1 = pm.get_position(0).unwrap().current_amount; // 100 / 100 = 1.0
        pm.adjust_position(0, 100.0, 110.0, 1, 1, Some("dca"));

        let trade = pm.get_position(0).unwrap();
        let amount2 = 100.0 / 110.0; // amount added at 110
        let expected_avg = (100.0 * amount1 + 110.0 * amount2) / (amount1 + amount2);
        assert!(
            (trade.current_average_price - expected_avg).abs() < 1e-8,
            "avg_price={} expected={}",
            trade.current_average_price,
            expected_avg
        );
        assert_eq!(trade.nr_of_successful_entries, 2);
    }

    #[test]
    fn test_adjust_position_increase_deducts_fees() {
        // Only the entry commission is deducted from capital on an increase
        let mut pm = PositionManager::new(2000.0, 0.001, 0.0, 1, 1, vec![1.0]); // 0.1% commission
        pm.open_position(0, "BTC", PositionSide::Long, 100.0, 0, 1, Some(100.0), None, None);
        let capital_after_entry = pm.current_capital;

        pm.adjust_position(0, 100.0, 100.0, 1, 1, None);

        // Additional entry commission = 100 * leverage * 0.001 = 0.1
        let expected_fee = 100.0 * 1_f64 * 0.001; // stake * leverage / price * price * rate = stake * rate
        let capital_diff = capital_after_entry - pm.current_capital;
        assert!(
            (capital_diff - expected_fee).abs() < 1e-6,
            "capital_diff={} expected_fee={}",
            capital_diff,
            expected_fee
        );
    }

    #[test]
    fn partial_reduce_slippage_is_charged_on_notional_not_quantity() {
        for side in [PositionSide::Long, PositionSide::Short] {
            let mut pm = PositionManager::new(1000.0, 0.0, 0.001, 1, 1, vec![1.0]);
            pm.open_position(0, "BTC", side, 100.0, 0, 10, Some(100.0), None, None);
            let before = pm.get_position(0).unwrap().slippage;
            pm.adjust_position(0, -20.0, 80.0, 1, 10, Some("reduce"));
            // Canonical: 20 margin * 10 leverage * 0.001 slippage = 0.2.
            let cost = pm.get_position(0).unwrap().slippage - before;
            assert!((cost - 0.2).abs() < 1e-12, "reduction slippage={cost}");
        }
    }

    #[test]
    fn reduce_keeps_remaining_margin_on_entry_basis_like_canonical_trade() {
        // Ohlryn Trade.add_order(REDUCE): remaining cost = avg * remaining qty / leverage.
        let mut pm = PositionManager::new(1000.0, 0.0, 0.0, 1, 1, vec![1.0]);
        pm.open_position(0, "BTC", PositionSide::Short, 100.0, 0, 10, Some(100.0), None, None);
        pm.adjust_position(0, -20.0, 80.0, 1, 10, Some("reduce"));
        let trade = pm.get_position(0).unwrap();
        assert_eq!(trade.current_amount, 7.5);
        assert_eq!(trade.current_stake_amount, 75.0);
        // The next 10% reduction must use that remaining cost, not exit proceeds.
        pm.adjust_position(0, -trade.current_stake_amount * 0.1, 75.0, 2, 10, Some("reduce"));
        assert_eq!(pm.get_position(0).unwrap().current_amount, 6.5);
    }

    #[test]
    fn test_adjust_position_decrease_partial_close() {
        // Decrease: close half the position → amount is halved, pnl reflected
        let mut pm = PositionManager::new(1000.0, 0.0, 0.0, 1, 1, vec![1.0]); // commission/slippage at 0
        pm.open_position(0, "BTC", PositionSide::Long, 100.0, 0, 1, Some(100.0), None, None);
        let initial_amount = pm.get_position(0).unwrap().current_amount; // 1.0

        // Close half at price 110 → stake = $50 (passed as negative instead of positive)
        // stake_amount = 50 → requested_amount = 50 / 110 ≈ 0.4545
        pm.adjust_position(0, -50.0, 110.0, 1, 1, Some("partial_exit"));

        let trade = pm.get_position(0).unwrap();
        let removed_amount = 50.0 / 110.0;
        let expected_remaining = initial_amount - removed_amount;
        assert!(
            (trade.current_amount - expected_remaining).abs() < 1e-8,
            "amount={} expected={}",
            trade.current_amount,
            expected_remaining
        );
        // PnL: (110 - 100) * removed_amount = 10 * (50/110)
        let expected_pnl = 10.0 * removed_amount;
        assert!(
            (trade.pnl - expected_pnl).abs() < 1e-8,
            "pnl={} expected={}",
            trade.pnl,
            expected_pnl
        );
        assert_eq!(trade.nr_of_successful_exits, 1);
    }

    #[test]
    fn test_adjust_position_decrease_full_close_triggers_close() {
        // A decrease request greater than or equal to the current amount triggers a full close
        let mut pm = PositionManager::new(1000.0, 0.0, 0.0, 1, 1, vec![1.0]);
        pm.open_position(0, "BTC", PositionSide::Long, 100.0, 0, 1, Some(100.0), None, None);

        // current amount=1.0, price=100 → stake=200 implies amount>1.0, so it triggers a full close
        let result = pm.adjust_position(0, -200.0, 100.0, 1, 1, None);
        assert!(matches!(result, AdjustResult::FullClose));
        assert!(!pm.has_position(0));
        assert_eq!(pm.trades.len(), 1);
    }

    #[test]
    fn test_adjust_position_no_position_returns_failed() {
        // Returns Failed when there is no position
        let mut pm = make_pm();
        let result = pm.adjust_position(0, 100.0, 100.0, 1, 1, None);
        assert!(matches!(result, AdjustResult::Failed));
    }

    // ── Liquidation-related tests ──────────────────────────────────────────────

    #[test]
    fn test_get_total_maintenance_margin_no_positions() {
        // Maintenance margin is 0.0 when there are no positions
        let pm = make_pm();
        let prices = vec![100.0f64];
        let margin = pm.get_total_maintenance_margin(&prices, 0.01);
        assert!((margin - 0.0).abs() < 1e-10);
    }

    #[test]
    fn test_get_total_maintenance_margin_single_long() {
        // One Long position: position_value * mmr
        // stake=100, leverage=10, price=100 → amount=10.0
        // position_value = 100.0 * 10.0 = 1000.0
        // margin = 1000.0 * 0.01 = 10.0
        let mut pm = PositionManager::new(1000.0, 0.0, 0.0, 1, 1, vec![1.0]);
        pm.open_position(0, "BTC", PositionSide::Long, 100.0, 0, 10, Some(100.0), None, None);
        let prices = vec![100.0f64];
        let margin = pm.get_total_maintenance_margin(&prices, 0.01);
        assert!((margin - 10.0).abs() < 1e-10, "margin={}", margin);
    }

    #[test]
    fn test_get_total_maintenance_margin_price_change() {
        // position_value must change when the price changes
        // stake=100, leverage=10, entry_price=100 → amount=10.0
        // current_price=200 → position_value = 200 * 10.0 = 2000
        // margin = 2000 * 0.005 = 10.0
        let mut pm = PositionManager::new(1000.0, 0.0, 0.0, 1, 1, vec![1.0]);
        pm.open_position(0, "BTC", PositionSide::Long, 100.0, 0, 10, Some(100.0), None, None);
        let prices = vec![200.0f64];
        let margin = pm.get_total_maintenance_margin(&prices, 0.005);
        assert!((margin - 10.0).abs() < 1e-10, "margin={}", margin);
    }

    #[test]
    fn test_get_total_equity_no_positions() {
        // equity == current_capital when there are no positions
        let pm = PositionManager::new(1000.0, 0.0, 0.0, 1, 1, vec![1.0]);
        let prices = vec![100.0f64];
        let equity = pm.get_total_equity(&prices);
        assert!((equity - 1000.0).abs() < 1e-10);
    }

    #[test]
    fn test_get_total_equity_long_profit() {
        // equity > current_capital when a Long position is profitable
        // stake=100, leverage=10, entry=100 → amount=10.0
        // current_price=110 → unrealized_pnl = (110-100)*10.0 = 100.0
        // equity = 1000 - commission + 100
        let mut pm = PositionManager::new(1000.0, 0.0, 0.0, 1, 1, vec![1.0]);
        pm.open_position(0, "BTC", PositionSide::Long, 100.0, 0, 10, Some(100.0), None, None);
        let prices = vec![110.0f64];
        let equity = pm.get_total_equity(&prices);
        // unrealized_pnl = (110 - 100) * 1 * 10 = 100
        // equity = current_capital + 100
        assert!(equity > 1000.0, "equity={}", equity);
    }

    #[test]
    fn test_get_total_equity_long_loss() {
        // equity < current_capital when a Long position is losing
        // stake=100, leverage=10, entry=100 → amount=10.0
        // current_price=90 → unrealized_pnl = (90-100)*10 = -100
        let mut pm = PositionManager::new(1000.0, 0.0, 0.0, 1, 1, vec![1.0]);
        pm.open_position(0, "BTC", PositionSide::Long, 100.0, 0, 10, Some(100.0), None, None);
        let prices = vec![90.0f64];
        let equity = pm.get_total_equity(&prices);
        assert!(equity < 1000.0, "equity={}", equity);
    }
    #[test]
    fn a_round_trip_over_free_margin_retries_only_that_quantity() {
        let mut pm = PositionManager::new(1000.0, 0.001, 0.0005, 1, 1, vec![]);
        let trade = pm.open_position(0, "BTC", PositionSide::Short, 80.0, 0, 1, Some(1000.0), None, None).unwrap();
        // Python's 80 - 80*0.0005 and not 80*(1-0.0005): the latter
        // rounds the other way and hides this admission retry.
        assert_eq!(trade.entry_price, 79.96);
        let expected = (1000.0 / 79.96) * (1.0 - 1e-9);
        assert_eq!(trade.amount, expected);
        assert_eq!(trade.stake_amount, 1000.0);
        assert_eq!(trade.orders[0].cost, 1000.0);
        assert_eq!(trade.orders[0].amount, expected);
        assert_eq!(trade.orders[0].fees, 79.96 * expected * 0.001);
        let mut spare = PositionManager::new(2000.0, 0.0, 0.0005, 1, 1, vec![]);
        let trade = spare.open_position(0, "BTC", PositionSide::Short, 80.0, 0, 1, Some(1000.0), None, None).unwrap();
        assert_eq!(trade.amount, 1000.0 / 79.96, "spare margin must not shave any quantity");
    }

    #[test]
    fn an_increase_retry_keeps_mirror_fees_but_debits_the_actual_fill() {
        let mut pm = PositionManager::new(1000.0, 0.001, 0.0005, 1, 1, vec![]);
        pm.open_position(0, "BTC", PositionSide::Long, 121.64724219333291, 0, 1,
            Some(546.8352088856309), None, None).unwrap();
        let available = pm.current_capital - pm.get_used_margin();
        assert_eq!(available, 452.6179559054834);
        let before = pm.current_capital;
        assert!(matches!(pm.adjust_position(0, available, 94.54791499234807, 1, 1, None), AdjustResult::Ok));
        let order = &pm.get_position(0).unwrap().orders[1];
        assert_eq!(order.amount, 4.784788322510251);
        assert_eq!(order.cost, 452.6179554528655);
        assert_eq!(order.fees, 0.4526179559054835);
        let actual_fee = 94.59518894984424 * order.amount * 0.001;
        assert!(actual_fee < order.fees);
        assert_eq!(pm.current_capital, before - actual_fee);
    }
}
