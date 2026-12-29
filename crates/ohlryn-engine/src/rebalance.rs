//! Target weights to slot quantities -- the canonical `ohlryn.strategy.rebalance`.
//!
//! Every execution path reads its own account and hands what it read to
//! [`size_target`]; budget, target quantities, lot rounding, minimums, kept
//! holdings and the funding projection are decided once. The arithmetic runs in
//! the canonical order, so the same inputs give the same floats as Python.
//! `tests/fixtures/portfolio-sizing.json` holds the cases both languages run.

use std::hash::Hash;

use crate::quantity::{quantity_delta, slot_quantity, QuantityError, QuantityRule};
use crate::trade::PositionSide;

const ROUNDING: f64 = 1e-12;

/// One slot of an admitted target.
#[derive(Debug, Clone)]
pub struct TargetSlot<K> {
    pub instrument: K,
    pub side: PositionSide,
    pub weight: f64,
    pub leverage: f64,
    /// What one unit is sized at: price, contract size and modelled slippage.
    pub sizing_price: f64,
    /// The price a minimum notional is checked at.
    pub notional_price: f64,
    pub rule: QuantityRule,
}

/// A position the strategy holds when the target is admitted.
#[derive(Debug, Clone)]
pub struct Holding<K> {
    pub instrument: K,
    pub side: PositionSide,
    pub amount: f64,
    pub price: f64,
    pub multiplier: f64,
    /// The leverage it was opened at.
    pub leverage: f64,
    /// Margin a full close returns to free funds.
    pub release: f64,
    /// Unrealized PnL a full close adds; zero where free funds already hold it.
    pub profit: f64,
    /// What a full close is held to: without the minimum notional where the
    /// close can go reduce-only, which venues exempt from it.
    pub rule: QuantityRule,
}

/// Free funds as the path observed them, and the cost rates it charges.
#[derive(Debug, Clone, Copy)]
pub struct Funding {
    pub free: f64,
    pub fee_rate: f64,
    pub slippage_rate: f64,
}

/// Canonical `SizedTarget`.
#[derive(Debug, Clone, PartialEq)]
pub struct SizedTarget<K> {
    pub spendable: f64,
    /// Target quantity: slots in target order, then kept holdings.
    pub amounts: Vec<(K, f64)>,
    /// `None` leaves a slot in cash; a side keeps that holding.
    pub skipped: Vec<(K, Option<PositionSide>)>,
}

/// Canonical `affordable_spend`: the largest spend up to `budget` that free
/// funds and released margin pay, never spending retained paper gains.
pub fn affordable_spend<K: Eq>(
    budget: f64,
    slots: &[TargetSlot<K>],
    holdings: &[&Holding<K>],
    funding: Funding,
) -> f64 {
    let costs = funding.fee_rate + funding.slippage_rate;
    let remaining = |spend: f64| -> f64 {
        let mut free = funding.free;
        let mut needed = 0.0;
        for holding in holdings {
            let desired = match slots.iter().find(|slot| slot.instrument == holding.instrument) {
                Some(slot) if slot.side == holding.side => {
                    spend * slot.weight * holding.leverage / (holding.price * holding.multiplier)
                }
                _ => 0.0,
            };
            if holding.amount > desired {
                let fraction = 1.0 - desired / holding.amount;
                let released = fraction * holding.release;
                let profit = fraction * holding.profit;
                let cost = fraction * holding.amount * holding.price * holding.multiplier * costs;
                free += released + profit - cost;
            }
        }
        for slot in slots {
            let desired = spend * slot.weight;
            let current = match holdings.iter().find(|holding| holding.instrument == slot.instrument) {
                Some(holding) if holding.side == slot.side => {
                    holding.amount * holding.price * holding.multiplier / slot.leverage
                }
                _ => 0.0,
            };
            if current < desired {
                needed += (desired - current) * (1.0 + slot.leverage * costs);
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

/// Canonical `size_target`: slot quantities for one admitted target, or
/// `None` when nothing can be funded. `funding` of `None` sizes against the
/// budget alone.
pub fn size_target<K: Clone + Eq + Hash>(
    budget: f64,
    slots: &[TargetSlot<K>],
    holdings: &[Holding<K>],
    funding: Option<Funding>,
) -> Result<Option<SizedTarget<K>>, QuantityError> {
    if !budget.is_finite() || budget <= 0.0 {
        return Ok(None);
    }
    let held = |instrument: &K| holdings.iter().find(|holding| &holding.instrument == instrument);
    let mut retained: Vec<(K, PositionSide)> = Vec::new();
    for holding in holdings {
        if slots.iter().any(|slot| slot.instrument == holding.instrument && slot.side == holding.side) {
            continue;
        }
        if holding.rule.normalize(holding.amount, holding.price * holding.multiplier, true)? == 0.0 {
            retained.push((holding.instrument.clone(), holding.side));
        }
    }
    let kept = |retained: &[(K, PositionSide)], instrument: &K| retained.iter().any(|(held, _)| held == instrument);
    let mut spendable = budget;
    let (amounts, skipped) = loop {
        let previous = retained.len();
        let locked: f64 = retained
            .iter()
            .map(|(instrument, _)| {
                let holding = held(instrument).unwrap();
                holding.amount * holding.price * holding.multiplier / holding.leverage
            })
            .sum();
        let investment: f64 = slots.iter().filter(|slot| !kept(&retained, &slot.instrument)).map(|slot| slot.weight).sum();
        if locked != 0.0 && investment != 0.0 {
            spendable = spendable.min((budget - locked).max(0.0) / investment);
        }
        if let Some(funding) = funding {
            let available: Vec<&Holding<K>> =
                holdings.iter().filter(|holding| !kept(&retained, &holding.instrument)).collect();
            spendable = affordable_spend(spendable, slots, &available, funding);
        }
        if investment != 0.0 && spendable <= 0.0 && retained.is_empty() {
            return Ok(None);
        }
        let mut amounts = Vec::with_capacity(slots.len());
        let mut skipped: Vec<(K, Option<PositionSide>)> =
            retained.iter().map(|(instrument, side)| (instrument.clone(), Some(*side))).collect();
        for slot in slots {
            if kept(&retained, &slot.instrument) {
                continue;
            }
            let wanted = slot_quantity(spendable, slot.weight, slot.leverage, slot.sizing_price);
            let quantity = slot.rule.normalize(wanted, slot.notional_price, true)?;
            if quantity == 0.0 {
                skipped.push((slot.instrument.clone(), None));
                if held(&slot.instrument).is_some_and(|holding| holding.side == slot.side) {
                    retained.push((slot.instrument.clone(), slot.side));
                }
                continue;
            }
            amounts.push((slot.instrument.clone(), quantity));
        }
        if retained.len() == previous {
            break (amounts, skipped);
        }
    };
    let mut amounts = amounts;
    for holding in holdings {
        if kept(&retained, &holding.instrument) {
            amounts.push((holding.instrument.clone(), holding.amount));
        }
    }
    within_budget(budget, SizedTarget { spendable, amounts, skipped }, slots, holdings).map(Some)
}

/// Canonical `_within_budget`: what stays held after the reductions, and every
/// opening and increase in the order they are sent, together inside `budget`.
fn within_budget<K: Clone + Eq>(
    budget: f64,
    mut sized: SizedTarget<K>,
    slots: &[TargetSlot<K>],
    holdings: &[Holding<K>],
) -> Result<SizedTarget<K>, QuantityError> {
    let amount_of = |sized: &SizedTarget<K>, instrument: &K| {
        sized.amounts.iter().find(|(name, _)| name == instrument).map(|(_, amount)| *amount)
    };
    let is_skipped = |sized: &SizedTarget<K>, instrument: &K| sized.skipped.iter().any(|(name, _)| name == instrument);
    let resized: Vec<&TargetSlot<K>> = slots
        .iter()
        .filter(|slot| amount_of(&sized, &slot.instrument).is_some() && !is_skipped(&sized, &slot.instrument))
        .collect();
    let growing = |slot: &TargetSlot<K>| {
        holdings.iter().find(|holding| holding.instrument == slot.instrument && holding.side == slot.side)
    };
    let mut committed = 0.0;
    for holding in holdings {
        let mut kept = if is_skipped(&sized, &holding.instrument) { holding.amount } else { 0.0 };
        if let Some(slot) =
            resized.iter().find(|slot| slot.instrument == holding.instrument && slot.side == holding.side)
        {
            let wanted = amount_of(&sized, &holding.instrument).unwrap();
            let excess = quantity_delta(holding.amount, wanted).max(0.0);
            kept = quantity_delta(
                holding.amount,
                slot.rule.normalize(excess, holding.price * holding.multiplier, true)?,
            );
        }
        committed += kept * holding.price * holding.multiplier / holding.leverage;
    }
    let (increases, openings): (Vec<_>, Vec<_>) = resized.into_iter().partition(|slot| growing(slot).is_some());
    for slot in openings.into_iter().chain(increases) {
        let held = growing(slot);
        let current = held.map_or(0.0, |holding| holding.amount);
        let leverage = held.map_or(slot.leverage, |holding| holding.leverage);
        let missing = quantity_delta(amount_of(&sized, &slot.instrument).unwrap(), current).max(0.0);
        let wanted = slot.rule.normalize(missing, slot.notional_price, true)?;
        let room = budget - committed;
        let mut given = wanted;
        if wanted != 0.0 && wanted * slot.sizing_price / leverage > room + budget * ROUNDING {
            given = headroom_quantity(wanted, room, leverage, slot.sizing_price, slot.notional_price, &slot.rule)?;
            if given != 0.0 || held.is_some() {
                let resized = quantity_delta(current, -given);
                sized.amounts.iter_mut().find(|(name, _)| *name == slot.instrument).unwrap().1 = resized;
            } else {
                sized.amounts.retain(|(name, _)| *name != slot.instrument);
                sized.skipped.push((slot.instrument.clone(), None));
            }
        }
        committed += given * slot.notional_price / leverage;
    }
    Ok(sized)
}

/// Canonical `headroom_quantity`: what an opening or increase sends out of the
/// budget left, zero to skip it. Called in target slot order, so the first slot
/// is filled first and no slot is sent more than its own `wanted`.
pub fn headroom_quantity(
    wanted: f64,
    headroom: f64,
    leverage: f64,
    sizing_price: f64,
    notional_price: f64,
    rule: &QuantityRule,
) -> Result<f64, QuantityError> {
    rule.normalize(wanted.min(slot_quantity(headroom.max(0.0), 1.0, leverage, sizing_price)), notional_price, true)
}
