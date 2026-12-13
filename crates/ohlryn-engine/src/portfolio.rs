//! Portfolio rebalancing -- the canonical `ohlryn.backtest.engine.portfolio`
//! stage and the target preparation it runs (`ohlryn.strategy.portfolio`,
//! `ohlryn.strategy.target`).
//!
//! A strategy that enables it declares a rebalance schedule and the history it
//! reads, and answers one question per cycle: which pairs, on which side, at
//! which share of its capital. Every candle, before any position's own lifecycle,
//! the loop prepares that target and walks the account toward it with the
//! ordinary position manager: positions the target dropped or flipped close,
//! then held slots shrink, then new slots open and held ones grow, all sized
//! from one budget fixed when the target was first admitted. The strategy's
//! pairs skip the individual entry and exit stages; liquidation, stops and take
//! profits still apply to what it holds.
//!
//! The stage keeps the canonical backtest semantics only: a target lives as long
//! as the run, and the strategy keeps whatever state it carries between cycles.

use std::collections::{HashMap, HashSet};
use std::ops::Range;

use crate::backtester::{handle_stop_loss, Backtester, StrategyConfig};
use crate::candle_cache::CandleCache;
use crate::data::{self, DataFrame};
use crate::position_manager::{AdjustResult, PositionManager};
use crate::quantity::{quantity_delta, slot_quantity, QuantityError, QuantityRule};
use crate::strategy::{IStrategy, StopLossContext, TakeProfitContext};
use crate::trade::{PositionSide, StopLossTakeProfitContext};

/// The tag a portfolio transaction puts on every order it places.
const REBALANCE_TAG: &str = "portfolio_rebalance";

/// Canonical portfolio sizing and candle-fill policy, resolved by the caller.
#[derive(Debug, Clone, Copy, serde::Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PortfolioExecution {
    pub include_unrealized: bool,
    pub limit_ceiling_bps: Option<f64>,
}

/// Exchange-calendar windows and data prepared by a strategy's native input
/// adapter. Only data travels here: targets are still computed by Rust.
#[derive(Debug, Clone, serde::Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ResolvedPortfolio {
    pub cycles: Vec<PortfolioCycle>,
    pub data: serde_json::Value,
}

#[derive(Debug, Clone, serde::Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PortfolioCycle {
    pub start_ms: i64,
    pub end_ms: i64,
    pub signal_at: Option<i64>,
    pub data_through: i64,
    pub entry_until_ms: i64,
    pub inputs: serde_json::Value,
}

impl Default for PortfolioExecution {
    fn default() -> Self {
        Self { include_unrealized: true, limit_ceiling_bps: None }
    }
}

/// Cycles a fixed interval apart from an anchor -- canonical `IntervalSchedule`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct RebalanceSchedule {
    /// A cycle boundary, epoch milliseconds.
    pub anchor_ms: i64,
    /// Cycle length in milliseconds; must be positive.
    pub interval_ms: i64,
}

impl RebalanceSchedule {
    pub fn new(anchor_ms: i64, interval_ms: i64) -> Self {
        Self { anchor_ms, interval_ms }
    }

    /// `[start, end)` of the cycle `now` falls in.
    pub fn window(&self, now: i64) -> (i64, i64) {
        let start = self.anchor_ms + (now - self.anchor_ms).div_euclid(self.interval_ms) * self.interval_ms;
        (start, start + self.interval_ms)
    }
}

/// What a portfolio strategy reads to decide a cycle -- canonical `PortfolioData`.
#[derive(Debug, Clone, PartialEq)]
pub struct PortfolioData {
    /// Rows of each series a decision sees, ending at the cycle's signal bar.
    pub history_bars: usize,
    /// A cycle is decided once some series holds this many rows through its
    /// signal bar; before that it is skipped.
    pub min_history_bars: usize,
    /// Long slots every target must fill exactly, when set.
    pub long_count: Option<usize>,
    /// Short slots every target must fill exactly, when set.
    pub short_count: Option<usize>,
    /// Whether a decision sees what the strategy holds.
    pub include_holdings: bool,
    /// `(pair, timeframe)` series read beside the strategy's own pairs. The
    /// caller supplies each with `Backtester::with_auxiliary_frames`.
    pub additional_data: Vec<(String, String)>,
}

impl Default for PortfolioData {
    fn default() -> Self {
        Self {
            history_bars: 1,
            min_history_bars: 1,
            long_count: None,
            short_count: None,
            include_holdings: false,
            additional_data: Vec::new(),
        }
    }
}

/// One series as a decision may read it: rows `start..stop` of `frame`, the
/// last of them the newest the cycle can see.
pub struct PortfolioWindow<'a> {
    pub pair: &'a str,
    pub timeframe: &'a str,
    pub frame: &'a DataFrame,
    pub start: usize,
    pub stop: usize,
}

impl PortfolioWindow<'_> {
    pub fn rows(&self) -> Range<usize> {
        self.start..self.stop
    }

    pub fn len(&self) -> usize {
        self.stop - self.start
    }

    pub fn is_empty(&self) -> bool {
        self.stop == self.start
    }
}

/// An open position of the strategy as a decision sees it -- canonical `holding_inputs`.
#[derive(Debug, Clone, PartialEq)]
pub struct PortfolioHolding {
    pub pair: String,
    pub side: PositionSide,
    pub amount: f64,
    pub entry_price: f64,
    pub stake: f64,
}

/// What a decision is given -- canonical `PortfolioContext`.
pub struct PortfolioContext<'a> {
    /// The cycle's signal bar: the last closed candle before its boundary.
    pub as_of: i64,
    /// The boundary; no row at or after it is visible.
    pub data_through: i64,
    /// The strategy's pairs, sorted by name.
    pub price_data: &'a [PortfolioWindow<'a>],
    /// The declared `additional_data`, in declaration order.
    pub additional_data: &'a [PortfolioWindow<'a>],
    /// Open positions, empty unless `include_holdings` is declared.
    pub holdings: &'a [PortfolioHolding],
    /// Immutable external inputs and the active calendar window's metadata.
    pub resolved_data: Option<&'a serde_json::Value>,
    pub cycle_inputs: Option<&'a serde_json::Value>,
}

/// One slot of a target -- canonical `PortfolioWeight`.
#[derive(Debug, Clone, PartialEq)]
pub struct PortfolioWeight {
    pub pair: String,
    pub side: PositionSide,
    /// Share of the strategy's capital; positive and finite.
    pub weight: f64,
}

/// A cycle's answer -- canonical `TargetDecision`.
#[derive(Debug, Clone, PartialEq)]
pub enum TargetDecision {
    /// Hold these slots; the weights and `cash_weight` sum to one.
    Allocate { weights: Vec<PortfolioWeight>, cash_weight: f64 },
    /// Keep the previous target through this cycle.
    Keep,
    /// The cycle cannot be decided; nothing is traded until the next one.
    Unavailable(String),
}

impl TargetDecision {
    /// Everything in cash.
    pub fn cash() -> Self {
        TargetDecision::Allocate { weights: Vec::new(), cash_weight: 1.0 }
    }
}

/// A slot of an admitted target, by global pair index.
#[derive(Debug, Clone)]
struct Slot {
    pair: usize,
    side: PositionSide,
    weight: f64,
}

/// An admitted target -- canonical `PortfolioTarget`. `id` stands for its
/// identity: every target admitted in a run is a different one.
#[derive(Debug, Clone)]
struct Target {
    id: u64,
    next_rebalance_at: i64,
    slots: Vec<Slot>,
}

/// A transaction toward one target -- the canonical `portfolio.backtest.v1` state.
#[derive(Debug, Clone)]
struct Transaction {
    target_id: u64,
    budget: f64,
    /// Quantity each slot is walked to, in target order.
    amounts: Vec<(usize, f64)>,
    // Frozen holdings that cannot be resized or closed at this rebalance.
    retained: HashMap<usize, PositionSide>,
    complete: bool,
    halted: bool,
}

impl Transaction {
    fn amount(&self, pair: usize) -> Option<f64> {
        self.amounts.iter().find(|(held, _)| *held == pair).map(|(_, amount)| *amount)
    }
}

/// One portfolio strategy's declarations and what the run has decided for it.
struct PortfolioRun {
    schedule: Option<RebalanceSchedule>,
    resolved: Option<ResolvedPortfolio>,
    data: PortfolioData,
    timeframe: String,
    timeframe_ms: i64,
    capital_weight: f64,
    /// `(global pair, local pair)` of the strategy's pairs, sorted by name.
    pairs: Vec<(usize, usize)>,
    snapshot: Option<Target>,
    /// `(signal_at, next_rebalance_at)` of the last cycle the strategy kept.
    kept: Option<(i64, i64)>,
    /// Whether the last preparation found a kept cycle -- canonical `_portfolio_kept`.
    kept_now: bool,
    /// Canonical `portfolio_undecided_until`.
    undecided_until: Option<i64>,
    transaction: Option<Transaction>,
    admitted: u64,
}

/// What the portfolio stage reads of the current candle.
pub(crate) struct PortfolioCandle<'a> {
    pub strategies: &'a [(&'a dyn IStrategy, &'a StrategyConfig)],
    pub all_pairs: &'a [String],
    pub prices: &'a [f64],
    pub lows: &'a [f64],
    pub highs: &'a [f64],
    pub market: &'a [Option<usize>],
    /// Whether each strategy's calendar takes orders this step.
    pub strategy_open: &'a [bool],
    pub current_time: i64,
    /// Each strategy's analyzed frame per local pair, as the loop now reads them.
    pub frames: &'a [Vec<&'a DataFrame>],
    pub cache: &'a CandleCache,
    pub cache_indices: &'a [Vec<usize>],
    pub step: usize,
}

impl PortfolioCandle<'_> {
    /// The frame row a callback on this strategy's pair reads -- its previous
    /// valid candle, as the lifecycle stages pass it.
    fn frame_row(&self, strategy: usize, local: usize) -> usize {
        let cache_idx = self.cache_indices[strategy][local];
        if cache_idx == usize::MAX || !self.cache.valid[cache_idx][self.step] {
            return 0;
        }
        let previous = self.cache.prev_valid[cache_idx][self.step];
        if previous < 0 {
            return 0;
        }
        self.cache.df_indices[cache_idx][previous as usize].unwrap_or(0)
    }

    /// This candle's low and high for a pair, the mark where it has none.
    fn range(&self, pair: usize) -> (f64, f64) {
        let mark = self.prices[pair];
        let low = if self.lows[pair] > 0.0 { self.lows[pair] } else { mark };
        let high = if self.highs[pair] > 0.0 { self.highs[pair] } else { mark };
        (low, high)
    }

    fn can_order(&self, strategy: usize, local: usize, pair: usize) -> bool {
        let index = self.cache_indices[strategy][local];
        self.market[pair].is_some()
            && self.strategy_open[strategy]
            && index != usize::MAX
            && self.cache.valid[index][self.step]
    }
}

/// Every portfolio strategy of a run and its transaction state.
pub(crate) struct PortfolioBook<'a> {
    runs: Vec<Option<PortfolioRun>>,
    quantity_rules: &'a HashMap<String, QuantityRule>,
    auxiliary: &'a HashMap<(String, String), DataFrame>,
}

/// A run error: an input the stage cannot work with.
fn invalid(message: String) -> Box<dyn std::error::Error> {
    Box::new(std::io::Error::new(std::io::ErrorKind::InvalidInput, message))
}

impl<'a> PortfolioBook<'a> {
    /// Reads each strategy's declarations, refusing a portfolio strategy the
    /// stage cannot run: no schedule, a non-positive interval, or a declared
    /// auxiliary series the caller did not supply.
    pub(crate) fn new(
        strategies: &[(&dyn IStrategy, &StrategyConfig)],
        run_timeframe: &str,
        pair_index: &HashMap<String, usize>,
        quantity_rules: &'a HashMap<String, QuantityRule>,
        auxiliary: &'a HashMap<(String, String), DataFrame>,
    ) -> Result<Self, Box<dyn std::error::Error>> {
        let mut runs = Vec::with_capacity(strategies.len());
        for (strategy, entry) in strategies {
            if !strategy.portfolio_rebalance_enable() {
                runs.push(None);
                continue;
            }
            if entry.portfolio_execution.limit_ceiling_bps.is_some_and(|v| !v.is_finite() || v <= 0.0 || v >= 10_000.0) {
                return Err(invalid("portfolio limit ceiling must be positive and below 10000 bps".into()));
            }
            let schedule = strategy.portfolio_schedule();
            if schedule.is_none() && entry.resolved_portfolio.is_none() {
                return Err(invalid(format!("portfolio strategy {} declares no rebalance schedule", entry.strategy_id)));
            }
            if schedule.is_some_and(|s| s.interval_ms <= 0) {
                return Err(invalid(format!("portfolio strategy {} needs a positive rebalance interval", entry.strategy_id)));
            }
            if let Some(resolved) = &entry.resolved_portfolio {
                if resolved.cycles.iter().any(|c| c.start_ms >= c.end_ms || c.entry_until_ms < c.start_ms || c.entry_until_ms > c.end_ms
                    || c.data_through > c.start_ms || c.signal_at.is_some_and(|s| s >= c.data_through))
                    || resolved.cycles.windows(2).any(|c| c[0].end_ms > c[1].start_ms) {
                    return Err(invalid("invalid resolved portfolio windows".into()));
                }
            }
            let data = strategy.portfolio_data();
            for (pair, timeframe) in &data.additional_data {
                if !auxiliary.contains_key(&(pair.to_string(), timeframe.to_string())) {
                    return Err(invalid(format!("no auxiliary series supplied for {pair} {timeframe}")));
                }
            }
            let mut pairs: Vec<(usize, usize)> =
                entry.pairs.iter().enumerate().map(|(local, pair)| (pair_index[pair], local)).collect();
            pairs.sort_by(|left, right| entry.pairs[left.1].cmp(&entry.pairs[right.1]));
            let timeframe = entry.timeframe.as_deref().unwrap_or(run_timeframe);
            runs.push(Some(PortfolioRun {
                schedule,
                resolved: entry.resolved_portfolio.clone(),
                data,
                timeframe: timeframe.to_string(),
                timeframe_ms: data::timeframe_to_minutes(timeframe) * 60_000,
                capital_weight: entry.capital_weight,
                pairs,
                snapshot: None,
                kept: None,
                kept_now: false,
                undecided_until: None,
                transaction: None,
                admitted: 0,
            }));
        }
        Ok(Self { runs, quantity_rules, auxiliary })
    }

    /// Which strategies hold portfolio targets; their pairs skip the
    /// individual entry and exit stages.
    pub(crate) fn owned(&self) -> Vec<bool> {
        self.runs.iter().map(Option::is_some).collect()
    }

    fn rule(&self, pair: &str) -> QuantityRule {
        self.quantity_rules.get(pair).copied().unwrap_or_default()
    }

    /// Canonical `rebalance_portfolios`: every portfolio strategy, in run order,
    /// prepares its target and walks its positions toward it. Liquidations the
    /// stage's own checks find are added to `liquidated`.
    pub(crate) fn rebalance(
        &mut self,
        engine: &Backtester,
        pm: &mut PositionManager,
        candle: &PortfolioCandle<'_>,
        liquidated: &mut HashSet<(usize, usize)>,
        cross_pending: &mut bool,
    ) -> Result<(), Box<dyn std::error::Error>> {
        for si in 0..self.runs.len() {
            let Some(mut run) = self.runs[si].take() else { continue };
            let result = self.rebalance_one(&mut run, si, engine, pm, candle, liquidated, cross_pending);
            self.runs[si] = Some(run);
            result?;
        }
        Ok(())
    }

    #[allow(clippy::too_many_arguments)]
    fn rebalance_one(
        &self,
        run: &mut PortfolioRun,
        si: usize,
        engine: &Backtester,
        pm: &mut PositionManager,
        candle: &PortfolioCandle<'_>,
        liquidated: &mut HashSet<(usize, usize)>,
        cross_pending: &mut bool,
    ) -> Result<(), Box<dyn std::error::Error>> {
        let now = candle.current_time;
        if run.window(now).is_none() {
            return Ok(());
        }
        let (strategy, entry) = candle.strategies[si];
        let is_cross = engine.is_cross_margin();
        let slippage = pm.slippage_rate;
        let leverage = strategy.custom_leverage();

        // A cycle that could not be decided is asked again only at the next
        // rebalance: nothing it reads changes before then.
        if run.undecided_until.is_some_and(|until| now < until) {
            return Ok(());
        }
        let target = match Self::prepare(run, strategy, si, pm, candle, self.auxiliary) {
            Ok(target) => target,
            Err(_) => {
                if !run.data.include_holdings {
                    run.undecided_until = run.window(now).map(|w| w.1);
                }
                return Ok(());
            }
        };
        let kept = target.is_none() && run.kept_now;
        let target = if kept { run.snapshot.clone() } else { target };
        let Some(target) = target else {
            // No window to decide yet: too little history before this signal.
            run.undecided_until = run.window(now).map(|w| w.1);
            return Ok(());
        };
        run.snapshot = Some(target.clone());

        pm.set_current_strategy(si);
        if let Some(transaction) = run.transaction.as_mut() {
            if transaction.target_id == target.id && (transaction.complete || transaction.halted) {
                if transaction.complete {
                    let positions = pm.book_positions(si);
                    if !self.matches(pm, si, candle, &target, transaction, &positions)? {
                        transaction.complete = false;
                        transaction.halted = true;
                    }
                }
                return Ok(());
            }
        }
        let fresh = run.transaction.as_ref().is_none_or(|transaction| transaction.target_id != target.id);
        if fresh && (kept || !run.rebalance_due(now)) {
            return Ok(());
        }
        if (is_cross && !liquidated.is_empty())
            || target.slots.iter().any(|slot| liquidated.contains(&(slot.pair, si)))
        {
            return Ok(());
        }
        let prices = candle.prices;
        let positions = pm.book_positions(si);
        if target.slots.iter().any(|slot| prices[slot.pair] <= 0.0) || positions.iter().any(|&pair| prices[pair] <= 0.0) {
            return Ok(());
        }
        let slot_of = |pair: usize| target.slots.iter().find(|slot| slot.pair == pair);
        if !target.slots.iter().map(|s| s.pair).chain(positions.iter().copied())
            .any(|pair| candle.can_order(si, run.local(pair), pair)) {
            return Ok(());
        }

        if entry.portfolio_execution.limit_ceiling_bps.is_some_and(|ceiling| slippage * 10_000.0 > ceiling) {
            return Ok(());
        }

        if fresh {
            let capital = if entry.portfolio_execution.include_unrealized {
                pm.get_total_equity(prices)
            } else {
                pm.current_capital
            };
            let budget = capital * run.capital_weight;
            let mut retained = HashMap::new();
            for &pair in &positions {
                let position = pm.position_of(pair, si).unwrap();
                if slot_of(pair).is_some_and(|slot| slot.side == position.side) {
                    continue;
                }
                match self.rule(&candle.all_pairs[pair]).normalize(position.current_amount, prices[pair], false) {
                    Ok(_) => {}
                    Err(QuantityError::BelowMinimum) => {
                        retained.insert(pair, position.side);
                    }
                    Err(_) => return Ok(()),
                }
            }
            let mut amounts = Vec::with_capacity(target.slots.len());
            let mut spendable = budget;
            // Reprice only when another same-side target falls below minimum.
            // Retained holdings have no release credit. Keep each blocked
            // slot's original share in the cash projection.
            loop {
                let previous = retained.len();
                let locked: f64 = positions.iter().filter(|p| retained.contains_key(*p)).map(|&pair| {
                    let p = pm.position_of(pair, si).unwrap();
                    p.current_amount * prices[pair] / p.leverage as f64
                }).sum();
                let investment: f64 = target.slots.iter()
                    .filter(|s| !retained.contains_key(&s.pair))
                    .map(|s| s.weight).sum();
                if locked > 0.0 && investment > 0.0 {
                    spendable = spendable.min((budget - locked).max(0.0) / investment);
                }
                let available: Vec<_> = positions.iter().copied().filter(|p| !retained.contains_key(p)).collect();
                spendable = affordable_spend(pm, si, spendable, &target.slots, &available, prices, leverage);
                if spendable <= 0.0 && retained.is_empty() {
                    return Ok(());
                }
                amounts.clear();
                for slot in &target.slots {
                    if retained.contains_key(&slot.pair) {
                        continue;
                    }
                    let rule = self.rule(&candle.all_pairs[slot.pair]);
                    let wanted = slot_quantity(spendable, slot.weight, f64::from(leverage), prices[slot.pair] * (1.0 + slippage));
                    match rule.normalize(wanted, prices[slot.pair], false) {
                        Ok(amount) => amounts.push((slot.pair, amount)),
                        Err(QuantityError::BelowMinimum) => {
                            if let Some(held) = pm.position_of(slot.pair, si).filter(|p| p.side == slot.side) {
                                retained.insert(slot.pair, held.side);
                            }
                        }
                        Err(_) => return Ok(()),
                    }
                }
                if retained.len() == previous {
                    break;
                }
            }
            for &pair in &positions {
                if retained.contains_key(&pair) {
                    amounts.push((pair, pm.position_of(pair, si).unwrap().current_amount));
                }
            }
            run.transaction = Some(Transaction { target_id: target.id, budget, amounts, retained, complete: false, halted: false });
        }
        let transaction = run.transaction.clone().unwrap();
        let budget = transaction.budget;
        let mut halted = false;

        // Positions the target dropped or flipped close first.
        for &pair in &positions {
            pm.set_current_strategy(si);
            if !candle.can_order(si, run.local(pair), pair) {
                continue;
            }
            let Some(position) = pm.get_position(pair) else { continue };
            if !transaction.retained.contains_key(&pair)
                && slot_of(pair).is_none_or(|slot| slot.side != position.side)
                && pm.close_position(pair, prices[pair], now, Some(REBALANCE_TAG))
            {
                notify_close(pm, strategy, now, &candle.all_pairs[pair]);
            }
        }

        // Amounts were fixed before the first close; every phase spends that one
        // budget, opens included, after realized capital has moved.
        'phases: for adding in [false, true] {
            if adding {
                for slot in &target.slots {
                    pm.set_current_strategy(si);
                    if !candle.can_order(si, run.local(slot.pair), slot.pair) {
                        continue;
                    }
                    if pm.has_position(slot.pair) || transaction.retained.contains_key(&slot.pair) {
                        continue;
                    }
                    let pair_name = candle.all_pairs[slot.pair].as_str();
                    let price = prices[slot.pair];
                    let rule = self.rule(pair_name);
                    let limit = slot_quantity(
                        (budget - marked(pm, si, prices)).max(0.0),
                        1.0,
                        f64::from(leverage),
                        price * (1.0 + slippage),
                    );
                    let Some(wanted) = transaction.amount(slot.pair) else { continue };
                    let opening = rule.normalize(wanted.min(limit), price, true).map_err(run_error)?;
                    if opening == 0.0 {
                        continue;
                    }
                    let local = run.local(slot.pair);
                    engine.validate_entry_side(slot.side)?;
                    engine.validate_leverage(leverage)?;
                    let opened = pm
                        .open_position_quantity(
                            slot.pair,
                            pair_name,
                            slot.side,
                            price,
                            now,
                            leverage,
                            opening,
                            Some(REBALANCE_TAG.to_string()),
                            Some(entry.strategy_id.as_str()),
                        )
                        .is_some();
                    if opened {
                        protect_entry(pm, strategy, candle, si, local, slot.pair, price);
                    }
                    if !protect(engine, pm, strategy, candle, si, local, slot.pair, liquidated, cross_pending, &mut halted, is_cross) {
                        break;
                    }
                }
            }
            if is_cross && !liquidated.is_empty() {
                break 'phases;
            }
            for slot in &target.slots {
                pm.set_current_strategy(si);
                if !candle.can_order(si, run.local(slot.pair), slot.pair) {
                    continue;
                }
                let Some(position) = pm.get_position(slot.pair) else { continue };
                if transaction.retained.contains_key(&slot.pair) || position.side != slot.side {
                    continue;
                }
                let position_leverage = position.leverage;
                let delta = quantity_delta(transaction.amount(slot.pair).unwrap(), position.current_amount);
                if (delta > 0.0) != adding || delta.abs() <= 1e-10 {
                    continue;
                }
                let pair_name = candle.all_pairs[slot.pair].as_str();
                let price = prices[slot.pair];
                let rule = self.rule(pair_name);
                let tradable = rule.normalize(delta.abs(), price, true).map_err(run_error)?;
                if tradable == 0.0 {
                    continue;
                }
                let mut quantity = tradable;
                if adding {
                    let headroom = (budget - marked(pm, si, prices)).max(0.0);
                    let affordable = slot_quantity(headroom, 1.0, f64::from(position_leverage), price * (1.0 + slippage));
                    quantity = rule.normalize(quantity.min(affordable), price, true).map_err(run_error)?;
                    if quantity == 0.0 {
                        continue;
                    }
                }
                let local = run.local(slot.pair);
                let result = pm.adjust_position_quantity(
                    slot.pair,
                    adding,
                    quantity,
                    price,
                    now,
                    Some(REBALANCE_TAG),
                    Some(budget),
                    prices,
                );
                if matches!(result, AdjustResult::Ok) {
                    reprotect(pm, strategy, candle, si, local, slot.pair, price);
                }
                if adding
                    && !protect(engine, pm, strategy, candle, si, local, slot.pair, liquidated, cross_pending, &mut halted, is_cross)
                {
                    break;
                }
            }
        }

        pm.set_current_strategy(si);
        let positions = pm.book_positions(si);
        let mut complete = self.matches(pm, si, candle, &target, &transaction, &positions)?;
        if marked(pm, si, prices) > budget + 1e-10 {
            complete = false;
        }
        let stored = run.transaction.as_mut().unwrap();
        stored.complete = complete;
        stored.halted |= halted;
        Ok(())
    }

    /// Canonical `prepare_portfolio_target` with a `PortfolioStrategy`: the
    /// stored target until its next rebalance, else this cycle's decision.
    /// `Ok(None)` is a cycle with nothing to decide yet, or one the strategy
    /// kept (`kept_now`). `Err` is one that cannot be decided.
    fn prepare(
        run: &mut PortfolioRun,
        strategy: &dyn IStrategy,
        si: usize,
        pm: &PositionManager,
        candle: &PortfolioCandle<'_>,
        auxiliary: &HashMap<(String, String), DataFrame>,
    ) -> Result<Option<Target>, String> {
        let now = candle.current_time;
        if !run.capital_weight.is_finite() || run.capital_weight <= 0.0 || run.capital_weight > 1.0 {
            return Err("portfolio capital weight must be in (0, 1]".to_string());
        }
        run.kept_now = false;
        // A cycle is decided once, at its rebalance, and followed until the next.
        if run.kept.is_some_and(|(_, next)| now < next) {
            run.kept_now = true;
            return Ok(None);
        }
        if let Some(current) = run.snapshot.as_ref().filter(|current| now < current.next_rebalance_at) {
            return Ok(Some(current.clone()));
        }

        let Some((start, next_rebalance_at)) = run.window(now) else { return Ok(None) };
        let duration = run.timeframe_ms;
        let data_through = run.cycle(now).map_or(start.div_euclid(duration) * duration, |c| c.data_through);
        let signal_at = match run.cycle(now) {
            Some(c) => match c.signal_at { Some(at) => at, None => return Ok(None) },
            None => data_through - duration,
        };
        if run.data.history_bars == 0 || run.data.min_history_bars == 0 {
            return Err("candle history lengths must be positive integers".to_string());
        }
        let history = run.data.history_bars;
        let minimum = run.data.min_history_bars;
        // Rows that opened by `opened_by`, the last `history` of them; and
        // whether the series holds the signal bar with enough history to decide.
        let window = |frame: &DataFrame, opened_by: i64| -> (usize, usize, bool) {
            let stop = frame.timestamps.partition_point(|&stamp| stamp <= opened_by);
            let at = frame.timestamps.partition_point(|&stamp| stamp < signal_at);
            let decidable = at < stop && frame.timestamps[at] == signal_at && stop >= minimum;
            (stop.saturating_sub(history), stop, decidable)
        };
        let mut eligible = false;
        let mut price_data = Vec::with_capacity(run.pairs.len());
        for &(global, local) in &run.pairs {
            let frame = candle.frames[si][local];
            let (start, stop, decidable) = window(frame, signal_at);
            eligible |= decidable;
            price_data.push(PortfolioWindow {
                pair: candle.all_pairs[global].as_str(),
                timeframe: run.timeframe.as_str(),
                frame,
                start,
                stop,
            });
        }
        let mut declared: Vec<&(String, String)> = run.data.additional_data.iter().collect();
        declared.sort();
        for key in declared {
            let opened_by = data_through - data::timeframe_to_minutes(&key.1) * 60_000;
            let (_, stop, decidable) = window(&auxiliary[key], opened_by);
            if stop == 0 {
                return Err(format!("missing declared auxiliary data: {}/{}", key.0, key.1));
            }
            eligible |= decidable;
        }
        if !eligible {
            return Ok(None);
        }

        let additional: Vec<PortfolioWindow<'_>> = run
            .data
            .additional_data
            .iter()
            .map(|key| {
                let frame = &auxiliary[key];
                let opened_by = data_through - data::timeframe_to_minutes(&key.1) * 60_000;
                let (start, stop, _) = window(frame, opened_by);
                PortfolioWindow { pair: &key.0, timeframe: &key.1, frame, start, stop }
            })
            .collect();
        let holdings: Vec<PortfolioHolding> = if run.data.include_holdings {
            pm.book_positions(si)
                .into_iter()
                .filter_map(|pair| {
                    let trade = pm.position_of(pair, si)?;
                    Some(PortfolioHolding {
                        pair: candle.all_pairs[pair].clone(),
                        side: trade.side,
                        amount: trade.current_amount,
                        entry_price: trade.entry_price,
                        stake: trade.current_stake_amount,
                    })
                })
                .collect()
        } else {
            Vec::new()
        };
        let context = PortfolioContext {
            as_of: signal_at,
            data_through,
            price_data: &price_data,
            additional_data: &additional,
            holdings: &holdings,
            resolved_data: run.resolved.as_ref().map(|r| &r.data),
            cycle_inputs: run.cycle(now).map(|c| &c.inputs),
        };
        let (weights, cash_weight) = match strategy.compute_portfolio_target(&context) {
            TargetDecision::Unavailable(reason) => return Err(reason),
            TargetDecision::Keep => {
                run.kept = Some((signal_at, next_rebalance_at));
                run.kept_now = true;
                return Ok(None);
            }
            TargetDecision::Allocate { weights, cash_weight } => (weights, cash_weight),
        };
        validate_target(&weights, cash_weight, &run.data)?;
        let slots = weights
            .iter()
            .map(|weight| {
                run.pairs
                    .iter()
                    .find(|(global, _)| candle.all_pairs[*global] == weight.pair)
                    .map(|&(pair, _)| Slot { pair, side: weight.side, weight: weight.weight })
                    .ok_or_else(|| "target contains an instrument outside the analyzed universe".to_string())
            })
            .collect::<Result<Vec<_>, _>>()?;
        run.admitted += 1;
        let target = Target { id: run.admitted, next_rebalance_at, slots };
        run.snapshot = Some(target.clone());
        Ok(Some(target))
    }

    /// Canonical `_matches`: the strategy holds every slot on its side, each
    /// within an untradable remainder of its amount, and nothing else.
    fn matches(
        &self,
        pm: &PositionManager,
        si: usize,
        candle: &PortfolioCandle<'_>,
        target: &Target,
        transaction: &Transaction,
        positions: &[usize],
    ) -> Result<bool, Box<dyn std::error::Error>> {
        let held: HashSet<usize> = positions.iter().copied().collect();
        let wanted: HashSet<usize> = transaction.amounts.iter().map(|(pair, _)| *pair).collect();
        if held != wanted {
            return Ok(false);
        }
        for &(pair, amount) in &transaction.amounts {
            let position = pm.position_of(pair, si).unwrap();
            let side = transaction.retained.get(&pair).copied()
                .or_else(|| target.slots.iter().find(|slot| slot.pair == pair).map(|slot| slot.side));
            if side != Some(position.side) {
                return Ok(false);
            }
            let delta = quantity_delta(amount, position.current_amount);
            // Only floating arithmetic residue, never an investment deadband.
            if delta.abs() <= 1e-10 {
                continue;
            }
            let rule = self.rule(&candle.all_pairs[pair]);
            if rule.normalize(delta.abs(), candle.prices[pair], true).map_err(run_error)? != 0.0 {
                return Ok(false);
            }
        }
        Ok(true)
    }
}

impl PortfolioRun {
    fn cycle(&self, now: i64) -> Option<&PortfolioCycle> {
        let cycles = &self.resolved.as_ref()?.cycles;
        let at = cycles.partition_point(|c| c.start_ms <= now).checked_sub(1)?;
        cycles.get(at).filter(|c| now < c.end_ms)
    }

    fn window(&self, now: i64) -> Option<(i64, i64)> {
        if self.resolved.is_some() {
            self.cycle(now).map(|c| (c.start_ms, c.end_ms))
        } else {
            self.schedule.map(|s| s.window(now))
        }
    }
    /// The strategy's own index of one of its pairs.
    fn local(&self, pair: usize) -> usize {
        self.pairs.iter().find(|(global, _)| *global == pair).map(|(_, local)| *local).unwrap()
    }

    /// Canonical `portfolio_rebalance_due`: the first candle of a cycle.
    fn rebalance_due(&self, now: i64) -> bool {
        if self.resolved.is_some() {
            return self.cycle(now).is_some_and(|c| now < c.entry_until_ms);
        }
        let Some((start, _)) = self.window(now) else { return false };
        start <= now && now < start + self.timeframe_ms
    }
}

fn run_error(error: QuantityError) -> Box<dyn std::error::Error> {
    Box::new(error)
}

/// Canonical `PortfolioTarget` validation.
fn validate_target(weights: &[PortfolioWeight], cash_weight: f64, data: &PortfolioData) -> Result<(), String> {
    let unique: HashSet<&str> = weights.iter().map(|weight| weight.pair.as_str()).collect();
    if unique.len() != weights.len() {
        return Err("portfolio target contains duplicate instruments".to_string());
    }
    if weights.iter().any(|weight| weight.pair.is_empty() || !weight.weight.is_finite() || weight.weight <= 0.0) {
        return Err("portfolio weights must be positive finite values".to_string());
    }
    let count = |side: PositionSide| weights.iter().filter(|weight| weight.side == side).count();
    if data.long_count.is_some_and(|slots| count(PositionSide::Long) != slots)
        || data.short_count.is_some_and(|slots| count(PositionSide::Short) != slots)
    {
        return Err("portfolio target has fewer or different slots than required".to_string());
    }
    if !cash_weight.is_finite() || !(0.0..=1.0).contains(&cash_weight) {
        return Err("cash weight must be in [0, 1]".to_string());
    }
    let total = weights.iter().fold(0.0, |sum, weight| sum + weight.weight) + cash_weight;
    // Python `math.isclose(total, 1.0, abs_tol=1e-9)` with its default relative tolerance.
    if (total - 1.0).abs() > (1e-9 * total.abs().max(1.0)).max(1e-9) {
        return Err("portfolio weights must sum to one".to_string());
    }
    Ok(())
}

/// Margin the strategy's open slots hold at the current marks.
fn marked(pm: &PositionManager, si: usize, prices: &[f64]) -> f64 {
    pm.book_positions(si)
        .into_iter()
        .map(|pair| {
            let position = pm.position_of(pair, si).unwrap();
            position.current_amount * prices[pair] / position.leverage as f64
        })
        .sum()
}

/// Canonical `_affordable_spend`: the largest spend up to `budget` the account
/// can fund, counting cash the closes and reductions release and never
/// spending retained paper gains.
fn affordable_spend(
    pm: &PositionManager,
    si: usize,
    budget: f64,
    slots: &[Slot],
    positions: &[usize],
    prices: &[f64],
    leverage: i32,
) -> f64 {
    let costs = pm.commission_rate + pm.slippage_rate;
    let remaining = |spend: f64| -> f64 {
        let mut free = pm.current_capital - pm.get_used_margin();
        let mut needed = 0.0;
        for &pair in positions {
            let position = pm.position_of(pair, si).unwrap();
            let desired = match slots.iter().find(|slot| slot.pair == pair) {
                Some(slot) if slot.side == position.side => {
                    spend * slot.weight * position.leverage as f64 / prices[pair]
                }
                _ => 0.0,
            };
            if position.current_amount > desired {
                let fraction = 1.0 - desired / position.current_amount;
                let released = fraction * position.current_stake_amount;
                let profit = fraction * position.calculate_unrealized_pnl(prices[pair]);
                let cost = fraction * position.current_amount * prices[pair] * costs;
                free += released + profit - cost;
            }
        }
        for slot in slots {
            let desired = spend * slot.weight;
            let current = match pm.position_of(slot.pair, si) {
                Some(held) if positions.contains(&slot.pair) && held.side == slot.side => {
                    held.current_amount * prices[slot.pair] / f64::from(leverage)
                }
                _ => 0.0,
            };
            if current < desired {
                needed += (desired - current) * (1.0 + f64::from(leverage) * costs);
            }
        }
        free - needed
    };
    if remaining(budget) >= 0.0 {
        return budget;
    }
    let (mut low, mut high) = (0.0, budget);
    for _ in 0..60 {
        let middle = (low + high) / 2.0;
        if remaining(middle) >= 1e-8 {
            low = middle;
        } else {
            high = middle;
        }
    }
    low
}

/// The engine's close notifies the strategy, as every engine close does.
fn notify_close(pm: &PositionManager, strategy: &dyn IStrategy, now: i64, pair: &str) {
    if let Some(closed) = pm.trades.last() {
        strategy.after_close_position(now, pair, closed, pm.current_capital, &pm.trades);
    }
}

/// The stop and target a fresh portfolio entry is given -- the engine's
/// `open_position` asks for them under `INITIAL_ENTRY`.
fn protect_entry(
    pm: &mut PositionManager,
    strategy: &dyn IStrategy,
    candle: &PortfolioCandle<'_>,
    si: usize,
    local: usize,
    pair: usize,
    price: f64,
) {
    let frame = candle.frames[si][local];
    let row = candle.frame_row(si, local);
    let capital = pm.get_weighted_capital();
    let Some(position) = pm.get_position(pair) else { return };
    let stop = strategy.custom_stop_loss(&StopLossContext {
        current_time: candle.current_time,
        trade: position,
        current_rate: price,
        side: position.side,
        context: StopLossTakeProfitContext::InitialEntry,
        dataframe: frame,
        candle_index: row,
        current_capital: capital,
    });
    if let Some(stop) = stop {
        if let Some(trade) = pm.position_slot_mut(pair) {
            if let Some(level) = stop.price.filter(|price| *price != 0.0) {
                trade.stop_loss = Some(level);
                trade.initial_stop_loss = Some(level);
            }
            for (key, value) in stop.custom_data {
                trade.custom_data.insert(key, value);
            }
        }
    }
    let Some(position) = pm.get_position(pair) else { return };
    let profit = strategy.custom_take_profit(&TakeProfitContext {
        current_time: candle.current_time,
        trade: position,
        current_rate: price,
        side: position.side,
        context: StopLossTakeProfitContext::InitialEntry,
        dataframe: frame,
        candle_index: row,
        current_capital: capital,
    });
    if let Some(profit) = profit {
        pm.set_take_profit_request(pair, Some(profit));
    }
}

/// The stop and target restated after a resize, under `POSITION_ADJUSTMENT`.
fn reprotect(
    pm: &mut PositionManager,
    strategy: &dyn IStrategy,
    candle: &PortfolioCandle<'_>,
    si: usize,
    local: usize,
    pair: usize,
    price: f64,
) {
    let frame = candle.frames[si][local];
    let row = candle.frame_row(si, local);
    let capital = pm.get_weighted_capital();
    let Some(position) = pm.get_position(pair) else { return };
    let stop = strategy.custom_stop_loss(&StopLossContext {
        current_time: candle.current_time,
        trade: position,
        current_rate: price,
        side: position.side,
        context: StopLossTakeProfitContext::PositionAdjustment,
        dataframe: frame,
        candle_index: row,
        current_capital: capital,
    });
    if let Some(stop) = stop {
        if let Some(trade) = pm.position_slot_mut(pair) {
            if let Some(level) = stop.price.filter(|price| *price != 0.0) {
                trade.stop_loss = Some(level);
            }
            for (key, value) in stop.custom_data {
                trade.custom_data.insert(key, value);
            }
        }
    }
    let Some(position) = pm.get_position(pair) else { return };
    let profit = strategy.custom_take_profit(&TakeProfitContext {
        current_time: candle.current_time,
        trade: position,
        current_rate: price,
        side: position.side,
        context: StopLossTakeProfitContext::PositionAdjustment,
        dataframe: frame,
        candle_index: row,
        current_capital: capital,
    });
    if let Some(profit) = profit {
        pm.set_take_profit_request(pair, Some(profit));
    }
}

/// Canonical `protect`: after new exposure, liquidation is judged again, then
/// the slot's stop against this candle. `false` stops the phase: a cross
/// liquidation took the account. A slot that was open and is not any more
/// halts the transaction until a new target.
#[allow(clippy::too_many_arguments)]
fn protect(
    engine: &Backtester,
    pm: &mut PositionManager,
    strategy: &dyn IStrategy,
    candle: &PortfolioCandle<'_>,
    si: usize,
    local: usize,
    pair: usize,
    liquidated: &mut HashSet<(usize, usize)>,
    cross_pending: &mut bool,
    halted: &mut bool,
    is_cross: bool,
) -> bool {
    pm.set_current_strategy(si);
    let had_position = pm.has_position(pair);
    liquidated.extend(engine.check_liquidation(
        pm,
        candle.strategies,
        candle.all_pairs,
        candle.prices,
        candle.lows,
        candle.highs,
        candle.market,
        cross_pending,
        candle.current_time,
    ));
    if is_cross && !liquidated.is_empty() {
        *halted = true;
        return false;
    }
    pm.set_current_strategy(si);
    if pm.has_position(pair) {
        let (low, high) = candle.range(pair);
        handle_stop_loss(
            pm,
            strategy,
            pair,
            &candle.all_pairs[pair],
            candle.current_time,
            candle.prices[pair],
            low,
            high,
            candle.frames[si][local],
            0,
            false,
        );
    }
    if had_position && !pm.has_position(pair) {
        *halted = true;
    }
    true
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::backtester::BacktestConfig;
    use std::sync::Mutex;

    const HOUR: i64 = 3_600_000;

    fn hourly(n: usize, start_price: f64) -> DataFrame {
        let mut frame = DataFrame::empty();
        frame.timestamps = (0..n as i64).map(|i| i * HOUR).collect();
        frame.open = (0..n).map(|i| start_price + i as f64).collect();
        frame.high = frame.open.iter().map(|price| price + 0.5).collect();
        frame.low = frame.open.iter().map(|price| price - 0.5).collect();
        frame.close = frame.open.clone();
        frame.volume = vec![1_000.0; n];
        frame
    }

    /// What one decision was shown: `(as_of, data_through, [(pair, first row, last row)])`.
    type Seen = (i64, i64, Vec<(String, i64, i64)>);

    /// Holds the first of two pairs long, all in, every four hours, and
    /// records what each decision was shown.
    struct Recorder {
        schedule: Option<RebalanceSchedule>,
        data: PortfolioData,
        seen: Mutex<Vec<Seen>>,
    }

    impl IStrategy for Recorder {
        fn name(&self) -> &str {
            "recorder"
        }
        fn calculate_indicators(&self, _: &str, _: &mut DataFrame) {}
        fn calculate_entry_trend(&self, _: &str, _: &mut DataFrame) {}
        fn calculate_exit_trend(&self, _: &str, _: &mut DataFrame) {}
        fn portfolio_rebalance_enable(&self) -> bool {
            true
        }
        fn portfolio_schedule(&self) -> Option<RebalanceSchedule> {
            self.schedule
        }
        fn portfolio_data(&self) -> PortfolioData {
            self.data.clone()
        }
        fn compute_portfolio_target(&self, ctx: &PortfolioContext) -> TargetDecision {
            if let Some(data) = ctx.resolved_data {
                assert_eq!(data["source"], "fixture");
                assert_eq!(ctx.cycle_inputs.unwrap()["session"], 7);
            }
            let rows = ctx
                .price_data
                .iter()
                .chain(ctx.additional_data)
                .map(|window| {
                    let stamps = &window.frame.timestamps;
                    (window.pair.to_string(), stamps[window.start], stamps[window.stop - 1])
                })
                .collect();
            self.seen.lock().unwrap().push((ctx.as_of, ctx.data_through, rows));
            TargetDecision::Allocate {
                weights: vec![PortfolioWeight { pair: "AAA".to_string(), side: PositionSide::Long, weight: 1.0 }],
                cash_weight: 0.0,
            }
        }
    }

    fn recorder(schedule: Option<RebalanceSchedule>, additional_data: Vec<(String, String)>) -> Recorder {
        Recorder {
            schedule,
            data: PortfolioData { history_bars: 3, min_history_bars: 3, additional_data, ..PortfolioData::default() },
            seen: Mutex::new(Vec::new()),
        }
    }

    fn run(
        strategy: &Recorder,
        auxiliary: HashMap<(String, String), DataFrame>,
    ) -> Result<crate::backtester::BacktestResult, Box<dyn std::error::Error>> {
        let pairs = vec!["AAA".to_string(), "BBB".to_string()];
        let config = BacktestConfig::single(
            "recorder".to_string(),
            serde_json::json!({}),
            pairs.clone(),
            "1h".to_string(),
            0,
            11 * HOUR,
            1_000.0,
            0.0,
            0.0,
            false,
        );
        let entry = StrategyConfig::new("recorder".to_string(), serde_json::json!({}), pairs, 1.0, "recorder".to_string());
        let frames: HashMap<String, DataFrame> =
            [("AAA".to_string(), hourly(12, 100.0)), ("BBB".to_string(), hourly(12, 200.0))].into();
        Backtester::new(config).with_auxiliary_frames(auxiliary).run_with_analyzed_data(
            &[(strategy as &dyn IStrategy, &entry)],
            &[frames],
        )
    }

    #[test]
    fn resolved_calendar_uses_its_signal_and_entry_deadline() {
        for (start, deadline, expected_trades) in [(0, 6 * HOUR, 1), (6 * HOUR, 6 * HOUR, 0)] {
            let strategy = recorder(None, vec![]);
            let config = BacktestConfig::single("recorder".into(), serde_json::json!({}),
                vec!["AAA".into()], "1h".into(), start, 11 * HOUR, 1000.0, 0.0, 0.0, false);
            let resolved = ResolvedPortfolio { data: serde_json::json!({"source":"fixture"}), cycles: vec![PortfolioCycle {
                start_ms: 4 * HOUR + HOUR / 2, end_ms: 12 * HOUR,
                signal_at: Some(3 * HOUR), data_through: 4 * HOUR + HOUR / 2,
                entry_until_ms: deadline, inputs: serde_json::json!({"session":7}),
            }] };
            let entry = StrategyConfig::new("recorder".into(), serde_json::json!({}), vec!["AAA".into()], 1.0, "recorder".into())
                .with_resolved_portfolio(Some(resolved));
            let result = Backtester::new(config).run_with_analyzed_data(
                &[(&strategy as &dyn IStrategy, &entry)], &[[("AAA".into(), hourly(12,100.0))].into()]).unwrap();
            assert_eq!(result.trades.len(), expected_trades);
            if expected_trades > 0 { assert_eq!(result.trades[0].entry_date, 5 * HOUR); }
            let seen = strategy.seen.lock().unwrap();
            assert_eq!(seen.len(), 1);
            assert_eq!((seen[0].0, seen[0].1), (3 * HOUR, 4 * HOUR + HOUR / 2));
        }
    }

    #[test]
    fn a_portfolio_strategy_needs_its_schedule_and_every_declared_series() {
        let unscheduled = recorder(None, Vec::new());
        assert!(run(&unscheduled, HashMap::new()).is_err());
        let declared = vec![("IDX".to_string(), "4h".to_string())];
        let unsupplied = recorder(Some(RebalanceSchedule::new(0, 4 * HOUR)), declared);
        assert!(run(&unsupplied, HashMap::new()).is_err());
    }

    #[test]
    fn a_decision_sees_its_closed_history_and_the_strategy_holds_its_target() {
        let declared = vec![("IDX".to_string(), "4h".to_string())];
        let strategy = recorder(Some(RebalanceSchedule::new(0, 4 * HOUR)), declared);
        let mut index = DataFrame::empty();
        index.timestamps = (0..3).map(|i| i * 4 * HOUR).collect();
        index.open = vec![1.0; 3];
        index.high = vec![1.0; 3];
        index.low = vec![1.0; 3];
        index.close = vec![1.0; 3];
        index.volume = vec![1.0; 3];
        let result = run(&strategy, [(("IDX".to_string(), "4h".to_string()), index)].into()).unwrap();

        // The cycle from hour 0 has no closed history; the one from hour 4
        // reads hours 1-3 of each pair and the 4h bar that opened at hour 0;
        // the one from hour 8 reads hours 5-7 and the bars from hours 0 and 4.
        let seen = strategy.seen.lock().unwrap().clone();
        let rows = |pairs: [(&str, i64, i64); 3]| -> Vec<(String, i64, i64)> {
            pairs.iter().map(|&(pair, first, last)| (pair.to_string(), first * HOUR, last * HOUR)).collect()
        };
        assert_eq!(
            seen,
            vec![
                (3 * HOUR, 4 * HOUR, rows([("AAA", 1, 3), ("BBB", 1, 3), ("IDX", 0, 0)])),
                (7 * HOUR, 8 * HOUR, rows([("AAA", 5, 7), ("BBB", 5, 7), ("IDX", 0, 4)])),
            ]
        );
        // Entered on the cycle's first candle and held, in this pair only.
        assert_eq!(result.trades.len(), 1);
        let held = &result.trades[0];
        assert_eq!((held.pair.as_str(), held.entry_date), ("AAA", 4 * HOUR));
        assert_eq!(held.orders[0].tag.as_deref(), Some(REBALANCE_TAG));
        assert_eq!(held.exit_tag.as_deref(), Some("end_of_data"));
    }

    #[test]
    fn interval_windows_floor_from_the_anchor_on_both_sides() {
        let schedule = RebalanceSchedule::new(10_000, 3_600_000);
        assert_eq!(schedule.window(10_000), (10_000, 3_610_000));
        assert_eq!(schedule.window(3_609_999), (10_000, 3_610_000));
        assert_eq!(schedule.window(9_999), (-3_590_000, 10_000));
    }

    #[test]
    fn targets_are_validated_like_the_canonical_portfolio_target() {
        let weight = |pair: &str, side, weight| PortfolioWeight { pair: pair.to_string(), side, weight };
        let data = PortfolioData { long_count: Some(1), short_count: Some(1), ..PortfolioData::default() };
        let long = weight("A", PositionSide::Long, 0.5);
        let short = weight("B", PositionSide::Short, 0.4);
        assert_eq!(validate_target(&[long.clone(), short.clone()], 0.1, &data), Ok(()));
        assert!(validate_target(&[long.clone(), long.clone()], 0.0, &PortfolioData::default()).is_err());
        assert!(validate_target(std::slice::from_ref(&long), 0.5, &data).is_err());
        assert!(validate_target(&[long.clone(), short.clone()], 0.2, &data).is_err());
        assert!(validate_target(&[weight("A", PositionSide::Long, 0.0)], 1.0, &PortfolioData::default()).is_err());
        assert_eq!(validate_target(&[], 1.0, &PortfolioData::default()), Ok(()));
    }
}
