//! Ranking, allocation and risk scaling -- the canonical `ohlryn.strategy.target_stages`.
//!
//! A portfolio strategy may decide its target in three replaceable steps:
//! [`rank`] picks the slots, [`equal_weights`] or [`inverse_volatility_weights`]
//! allocates them, and [`volatility_scale`] sets the exposure, the rest being
//! cash. [`staged_target`] joins them. The steps only compute: scores,
//! estimates, counts and targets are the strategy's. The arithmetic runs in the
//! canonical order, so the same inputs give the same floats as Python.
//! `tests/fixtures/portfolio-target-stages.json` holds the cases both languages run.

use crate::portfolio::{PortfolioWeight, TargetDecision};
use crate::trade::PositionSide;

/// Long the `long_count` highest scores, short the `short_count` lowest.
///
/// Longs run from the highest score down and shorts from the lowest up. Equal
/// scores keep their input order on either side. Shorts are picked from the
/// instruments not taken long, so one instrument is never on both sides.
pub fn rank(
    scores: &[(String, f64)],
    long_count: usize,
    short_count: usize,
) -> Result<Vec<(String, PositionSide)>, String> {
    if scores.iter().any(|(_, score)| !score.is_finite()) {
        return Err("ranking scores must be finite".into());
    }
    if long_count + short_count > scores.len() {
        return Err("ranking counts exceed the scored instruments".into());
    }
    // Stable sorts, so equal scores keep their input order as Python's `sorted` does.
    let mut descending: Vec<_> = scores.iter().collect();
    descending.sort_by(|(_, a), (_, b)| b.total_cmp(a));
    let longs: Vec<_> = descending[..long_count]
        .iter()
        .map(|(pair, _)| (pair.clone(), PositionSide::Long))
        .collect();
    let mut rest: Vec<_> = scores
        .iter()
        .filter(|(pair, _)| !longs.iter().any(|(long, _)| long == pair))
        .collect();
    rest.sort_by(|(_, a), (_, b)| a.total_cmp(b));
    let shorts = rest[..short_count]
        .iter()
        .map(|(pair, _)| (pair.clone(), PositionSide::Short));
    Ok(longs.into_iter().chain(shorts).collect())
}

pub fn equal_weights(selection: &[(String, PositionSide)]) -> Vec<f64> {
    selection
        .iter()
        .map(|_| 1.0 / selection.len() as f64)
        .collect()
}

/// Weights proportional to `1 / volatility`; every slot needs a positive one.
pub fn inverse_volatility_weights(
    selection: &[(String, PositionSide)],
    volatility: impl Fn(&str) -> Option<f64>,
) -> Result<Vec<f64>, String> {
    let mut inverse = Vec::with_capacity(selection.len());
    for (pair, _) in selection {
        match volatility(pair) {
            Some(value) if value.is_finite() && value > 0.0 => inverse.push(1.0 / value),
            _ => return Err(format!("no positive volatility for {pair}")),
        }
    }
    let total: f64 = inverse.iter().sum();
    Ok(inverse.into_iter().map(|value| value / total).collect())
}

/// The exposure that brings `realized` volatility down to `target`, at most 1.
pub fn volatility_scale(realized: f64, target: f64) -> Result<f64, String> {
    if !realized.is_finite() || !target.is_finite() || target <= 0.0 {
        return Err("volatility scaling needs finite values and a positive target".into());
    }
    Ok(if realized <= target {
        1.0
    } else {
        target / realized
    })
}

/// Expose `scale` of the capital over `weights` and hold the rest in cash.
pub fn staged_target(
    selection: &[(String, PositionSide)],
    weights: &[f64],
    scale: f64,
) -> Result<TargetDecision, String> {
    if weights.len() != selection.len() || selection.is_empty() {
        return Err("allocation needs one weight per selected slot".into());
    }
    if (weights.iter().sum::<f64>() - 1.0).abs() > 1e-9 {
        return Err("allocation weights must sum to one".into());
    }
    if !scale.is_finite() || scale <= 0.0 || scale > 1.0 {
        return Err("risk scale must be in (0, 1]".into());
    }
    Ok(TargetDecision::Allocate {
        weights: selection
            .iter()
            .zip(weights)
            .map(|((pair, side), weight)| PortfolioWeight {
                pair: pair.clone(),
                side: *side,
                weight: weight * scale,
            })
            .collect(),
        cash_weight: 1.0 - scale,
    })
}
