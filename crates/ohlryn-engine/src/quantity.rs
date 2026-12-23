//! Portfolio quantity arithmetic -- the canonical `ohlryn.strategy.quantity`.
//!
//! The Python engine sizes, rounds and compares portfolio quantities in
//! `decimal.Decimal`, each float entering as its shortest repr (`Decimal(str(x))`)
//! and every operation rounded to the default context: 28 significant digits,
//! half to even. A lot step makes that visible -- `0.3 / 0.1` is `3` there and
//! `2.9999999999999996` in floats, one lot apart -- so this module computes the
//! same decimal values rather than approximating them in floats.

use std::cmp::Ordering;

/// Significant digits of Python's default decimal context.
const PRECISION: u32 = 28;

/// An unsigned integer of any size: little-endian base-2^32 limbs, no zero limb on top.
#[derive(Clone, Debug, PartialEq, Eq)]
struct Natural(Vec<u32>);

impl Natural {
    fn zero() -> Self {
        Natural(Vec::new())
    }

    fn from_u64(value: u64) -> Self {
        let mut natural = Natural(vec![value as u32, (value >> 32) as u32]);
        natural.trim();
        natural
    }

    fn trim(&mut self) {
        while self.0.last() == Some(&0) {
            self.0.pop();
        }
    }

    fn is_zero(&self) -> bool {
        self.0.is_empty()
    }

    fn is_odd(&self) -> bool {
        self.0.first().is_some_and(|limb| limb & 1 == 1)
    }

    fn compare(&self, other: &Natural) -> Ordering {
        self.0
            .len()
            .cmp(&other.0.len())
            .then_with(|| self.0.iter().rev().cmp(other.0.iter().rev()))
    }

    fn add(&self, other: &Natural) -> Natural {
        let mut limbs = Vec::with_capacity(self.0.len().max(other.0.len()) + 1);
        let mut carry = 0u64;
        for index in 0..self.0.len().max(other.0.len()) {
            let sum = carry
                + u64::from(self.0.get(index).copied().unwrap_or(0))
                + u64::from(other.0.get(index).copied().unwrap_or(0));
            limbs.push(sum as u32);
            carry = sum >> 32;
        }
        limbs.push(carry as u32);
        let mut natural = Natural(limbs);
        natural.trim();
        natural
    }

    /// `self - other`, for `self >= other`.
    fn sub(&self, other: &Natural) -> Natural {
        let mut limbs = Vec::with_capacity(self.0.len());
        let mut borrow = 0i64;
        for index in 0..self.0.len() {
            let mut difference =
                i64::from(self.0[index]) - i64::from(other.0.get(index).copied().unwrap_or(0)) - borrow;
            borrow = 0;
            if difference < 0 {
                difference += 1 << 32;
                borrow = 1;
            }
            limbs.push(difference as u32);
        }
        debug_assert_eq!(borrow, 0, "subtracting a larger natural");
        let mut natural = Natural(limbs);
        natural.trim();
        natural
    }

    fn mul(&self, other: &Natural) -> Natural {
        if self.is_zero() || other.is_zero() {
            return Natural::zero();
        }
        let mut limbs = vec![0u32; self.0.len() + other.0.len()];
        for (i, &left) in self.0.iter().enumerate() {
            let mut carry = 0u64;
            for (j, &right) in other.0.iter().enumerate() {
                let product = u64::from(left) * u64::from(right) + u64::from(limbs[i + j]) + carry;
                limbs[i + j] = product as u32;
                carry = product >> 32;
            }
            limbs[i + other.0.len()] = carry as u32;
        }
        let mut natural = Natural(limbs);
        natural.trim();
        natural
    }

    fn mul_small(&self, factor: u32) -> Natural {
        self.mul(&Natural::from_u64(u64::from(factor)))
    }

    fn pow10(exponent: u32) -> Natural {
        let mut power = Natural::from_u64(1);
        let mut left = exponent;
        while left >= 9 {
            power = power.mul_small(1_000_000_000);
            left -= 9;
        }
        power.mul_small(10u32.pow(left))
    }

    fn divmod_small(&self, divisor: u32) -> (Natural, u32) {
        let mut limbs = vec![0u32; self.0.len()];
        let mut remainder = 0u64;
        for index in (0..self.0.len()).rev() {
            let current = (remainder << 32) | u64::from(self.0[index]);
            limbs[index] = (current / u64::from(divisor)) as u32;
            remainder = current % u64::from(divisor);
        }
        let mut natural = Natural(limbs);
        natural.trim();
        (natural, remainder as u32)
    }

    /// Quotient and remainder by binary long division.
    fn divmod(&self, divisor: &Natural) -> (Natural, Natural) {
        assert!(!divisor.is_zero(), "division by zero");
        if self.compare(divisor) == Ordering::Less {
            return (Natural::zero(), self.clone());
        }
        let bits = self.0.len() * 32;
        let mut quotient = vec![0u32; self.0.len()];
        let mut remainder = Natural::zero();
        for bit in (0..bits).rev() {
            // remainder = remainder * 2 + this bit
            let incoming = (self.0[bit / 32] >> (bit % 32)) & 1;
            let mut carry = incoming;
            for limb in remainder.0.iter_mut() {
                let next = *limb >> 31;
                *limb = (*limb << 1) | carry;
                carry = next;
            }
            if carry != 0 {
                remainder.0.push(carry);
            }
            if remainder.compare(divisor) != Ordering::Less {
                remainder = remainder.sub(divisor);
                quotient[bit / 32] |= 1 << (bit % 32);
            }
        }
        let mut quotient = Natural(quotient);
        quotient.trim();
        (quotient, remainder)
    }

    fn to_decimal_string(&self) -> String {
        if self.is_zero() {
            return "0".to_string();
        }
        let mut chunks = Vec::new();
        let mut rest = self.clone();
        while !rest.is_zero() {
            let (quotient, chunk) = rest.divmod_small(1_000_000_000);
            chunks.push(chunk);
            rest = quotient;
        }
        let mut text = chunks.pop().unwrap().to_string();
        for chunk in chunks.iter().rev() {
            text.push_str(&format!("{chunk:09}"));
        }
        text
    }

    fn digits(&self) -> u32 {
        if self.is_zero() { 1 } else { self.to_decimal_string().len() as u32 }
    }
}

/// A Python `decimal.Decimal` value: `(-1)^negative * coefficient * 10^exponent`.
#[derive(Clone, Debug)]
struct Decimal {
    negative: bool,
    coefficient: Natural,
    exponent: i32,
}

impl Decimal {
    /// `Decimal(str(value))` for a finite float: the shortest repr, exactly.
    fn from_f64(value: f64) -> Decimal {
        debug_assert!(value.is_finite());
        // Rust and Python both print the shortest digits that round-trip.
        let text = format!("{:e}", value.abs());
        let (mantissa, exponent) = text.split_once('e').expect("LowerExp writes an exponent");
        let exponent: i32 = exponent.parse().expect("LowerExp writes an integer exponent");
        let (whole, fraction) = mantissa.split_once('.').unwrap_or((mantissa, ""));
        let digits = format!("{whole}{fraction}");
        let coefficient = digits.bytes().fold(Natural::zero(), |natural, digit| {
            natural.mul_small(10).add(&Natural::from_u64(u64::from(digit - b'0')))
        });
        Decimal { negative: value.is_sign_negative(), coefficient, exponent: exponent - fraction.len() as i32 }
    }

    /// The value rounded to `PRECISION` significant digits, half to even. A set
    /// `sticky` says the true value lies strictly above `coefficient` by less
    /// than one unit of its last digit.
    fn rounded(negative: bool, coefficient: Natural, exponent: i32, sticky: bool) -> Decimal {
        let digits = coefficient.digits();
        if digits <= PRECISION {
            debug_assert!(!sticky, "an inexact value carries more digits than the context keeps");
            return Decimal { negative, coefficient, exponent };
        }
        let drop = digits - PRECISION;
        let (mut kept, remainder) = coefficient.divmod(&Natural::pow10(drop));
        let half = Natural::pow10(drop - 1).mul_small(5);
        let round_up = match remainder.compare(&half) {
            Ordering::Greater => true,
            Ordering::Less => false,
            Ordering::Equal => sticky || kept.is_odd(),
        };
        if round_up {
            kept = kept.add(&Natural::from_u64(1));
        }
        Decimal { negative, coefficient: kept, exponent: exponent + drop as i32 }
    }

    fn is_zero(&self) -> bool {
        self.coefficient.is_zero()
    }

    /// Both coefficients scaled to the smaller exponent.
    fn aligned(&self, other: &Decimal) -> (Natural, Natural, i32) {
        let exponent = self.exponent.min(other.exponent);
        let scale = |value: &Decimal| value.coefficient.mul(&Natural::pow10((value.exponent - exponent) as u32));
        (scale(self), scale(other), exponent)
    }

    fn add(&self, other: &Decimal) -> Decimal {
        let (left, right, exponent) = self.aligned(other);
        if self.negative == other.negative {
            return Decimal::rounded(self.negative, left.add(&right), exponent, false);
        }
        match left.compare(&right) {
            // An exact zero sum is positive under round-half-even.
            Ordering::Equal => Decimal { negative: false, coefficient: Natural::zero(), exponent },
            Ordering::Greater => Decimal::rounded(self.negative, left.sub(&right), exponent, false),
            Ordering::Less => Decimal::rounded(other.negative, right.sub(&left), exponent, false),
        }
    }

    fn negated(&self) -> Decimal {
        Decimal { negative: !self.negative, ..self.clone() }
    }

    fn sub(&self, other: &Decimal) -> Decimal {
        self.add(&other.negated())
    }

    fn mul(&self, other: &Decimal) -> Decimal {
        Decimal::rounded(
            self.negative != other.negative,
            self.coefficient.mul(&other.coefficient),
            self.exponent + other.exponent,
            false,
        )
    }

    /// The quotient, correctly rounded to the context.
    fn div(&self, other: &Decimal) -> Decimal {
        assert!(!other.is_zero(), "decimal division by zero");
        let negative = self.negative != other.negative;
        if self.is_zero() {
            return Decimal { negative, coefficient: Natural::zero(), exponent: 0 };
        }
        // Scale the dividend so the integer quotient keeps more digits than the
        // context, leaving the rest to the remainder.
        let scale = (other.coefficient.digits() + PRECISION + 1).saturating_sub(self.coefficient.digits());
        let (quotient, remainder) = self.coefficient.mul(&Natural::pow10(scale)).divmod(&other.coefficient);
        Decimal::rounded(negative, quotient, self.exponent - scale as i32 - other.exponent, !remainder.is_zero())
    }

    fn compare(&self, other: &Decimal) -> Ordering {
        let sign = |value: &Decimal| if value.is_zero() { 0 } else if value.negative { -1 } else { 1 };
        match sign(self).cmp(&sign(other)) {
            Ordering::Equal if sign(self) == 0 => Ordering::Equal,
            Ordering::Equal => {
                let (left, right, _) = self.aligned(other);
                let magnitude = left.compare(&right);
                if self.negative { magnitude.reverse() } else { magnitude }
            }
            ordering => ordering,
        }
    }

    /// `to_integral_value(rounding=ROUND_DOWN)`.
    fn truncated(&self) -> Decimal {
        if self.exponent >= 0 {
            return self.clone();
        }
        let (whole, _) = self.coefficient.divmod(&Natural::pow10((-self.exponent) as u32));
        Decimal { negative: self.negative, coefficient: whole, exponent: 0 }
    }

    /// `float(decimal)`: the nearest float to the decimal string.
    fn to_f64(&self) -> f64 {
        let sign = if self.negative { "-" } else { "" };
        format!("{sign}{}e{}", self.coefficient.to_decimal_string(), self.exponent)
            .parse()
            .expect("a decimal string parses as a float")
    }
}

/// The next float toward zero -- Python `math.nextafter(value, 0)`.
fn toward_zero(value: f64) -> f64 {
    if value == 0.0 || !value.is_finite() {
        return value;
    }
    f64::from_bits(value.to_bits() - 1)
}

/// `left - right` in decimal -- canonical `quantity_delta`.
pub fn quantity_delta(left: f64, right: f64) -> f64 {
    Decimal::from_f64(left).sub(&Decimal::from_f64(right)).to_f64()
}

/// A fill added to a held quantity in decimal -- canonical `Trade._quantity_sum`,
/// so a lot step held stays a whole number of lots.
pub fn quantity_sum(held: f64, change: f64) -> f64 {
    Decimal::from_f64(held).add(&Decimal::from_f64(change)).to_f64()
}

/// The quantity `budget * weight * leverage / price` buys, never rounded up past
/// the decimal value -- canonical `slot_quantity`.
pub fn slot_quantity(budget: f64, weight: f64, leverage: f64, price: f64) -> f64 {
    let raw = Decimal::from_f64(budget)
        .mul(&Decimal::from_f64(weight))
        .mul(&Decimal::from_f64(leverage))
        .div(&Decimal::from_f64(price));
    let value = raw.to_f64();
    if Decimal::from_f64(value).compare(&raw) == Ordering::Greater {
        toward_zero(value)
    } else {
        value
    }
}

/// Why a quantity cannot be traded -- the canonical `PortfolioTargetError` messages.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum QuantityError {
    /// A constraint that is not a finite positive number.
    InvalidConstraint,
    /// Rounding produced a quantity the amount does not allow.
    InvalidQuantity,
    /// Below the lot, minimum quantity or minimum notional.
    BelowMinimum,
}

impl std::fmt::Display for QuantityError {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter.write_str(match self {
            QuantityError::InvalidConstraint => "quantity constraints must be finite and positive",
            QuantityError::InvalidQuantity => "invalid normalized quantity",
            QuantityError::BelowMinimum => "target/order below exchange minimum",
        })
    }
}

impl std::error::Error for QuantityError {}

/// The rule an order at `at` uses -- canonical `rule_at` in the Python
/// backtest. `history` holds `(effective_from_ms, rule)` in increasing order;
/// the last entry effective by `at` applies. Before the first one the rule of
/// the time is unknown and `fixed` stands in.
pub fn rule_at(history: &[(i64, QuantityRule)], fixed: QuantityRule, at: i64) -> QuantityRule {
    let index = history.partition_point(|(effective, _)| *effective <= at);
    if index == 0 { fixed } else { history[index - 1].1 }
}

/// An instrument's lot constraints; an absent one means continuous units --
/// canonical `PortfolioQuantityRule`.
#[derive(Debug, Clone, Copy, Default, PartialEq)]
pub struct QuantityRule {
    step: Option<f64>,
    min_quantity: Option<f64>,
    min_notional: Option<f64>,
}

impl QuantityRule {
    pub fn new(
        step: Option<f64>,
        min_quantity: Option<f64>,
        min_notional: Option<f64>,
    ) -> Result<Self, QuantityError> {
        if [step, min_quantity, min_notional]
            .into_iter()
            .flatten()
            .any(|value| !value.is_finite() || value <= 0.0)
        {
            return Err(QuantityError::InvalidConstraint);
        }
        Ok(Self { step, min_quantity, min_notional })
    }

    /// The rule a reduce-only close is held to: venues waive the minimum notional.
    pub fn reduce_only(self) -> Self {
        Self { min_notional: None, ..self }
    }

    /// `amount` rounded down to the step and admitted against the minimums. With
    /// `allow_dust`, a quantity under a minimum is zero instead of an error.
    pub fn normalize(&self, amount: f64, price: f64, allow_dust: bool) -> Result<f64, QuantityError> {
        let rounded = match self.step {
            None => amount,
            Some(step) => {
                let step = Decimal::from_f64(step);
                Decimal::from_f64(amount).div(&step).truncated().mul(&step).to_f64()
            }
        };
        if !(amount.is_finite() && rounded.is_finite() && price.is_finite())
            || price <= 0.0
            || rounded < 0.0
            || rounded > amount
        {
            return Err(QuantityError::InvalidQuantity);
        }
        let below = rounded == 0.0
            || self.min_quantity.is_some_and(|minimum| rounded < minimum)
            || self.min_notional.is_some_and(|notional| {
                Decimal::from_f64(rounded).mul(&Decimal::from_f64(price)).compare(&Decimal::from_f64(notional))
                    == Ordering::Less
            });
        match (below, allow_dust) {
            (false, _) => Ok(rounded),
            (true, true) => Ok(0.0),
            (true, false) => Err(QuantityError::BelowMinimum),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn decimal_differences_are_the_decimal_values_not_the_float_ones() {
        // Values printed by Python's `ohlryn.strategy.quantity.quantity_delta`.
        assert_eq!(quantity_delta(0.3, 0.1), 0.2);
        assert_eq!(quantity_delta(0.013, 0.006), 0.007);
        assert_eq!(quantity_delta(1e20, 1e-20), 1e20);
        assert_eq!(quantity_delta(5.0, 5.0), 0.0);
        assert_eq!(quantity_delta(-0.1, 0.2), -0.3);
        assert_eq!(quantity_sum(0.1, 0.2), 0.3);
        assert_eq!(quantity_sum(123.456, -0.456), 123.0);
    }

    #[test]
    fn slot_quantities_are_never_rounded_up() {
        // Values printed by Python's `ohlryn.strategy.quantity.slot_quantity`.
        assert_eq!(slot_quantity(1000.0, 0.3, 2.0, 100.02), 5.9988002399520095);
        assert_eq!(slot_quantity(9876.54321, 0.123456789, 3.0, 0.0001234), 29643265.26239107);
        assert_eq!(slot_quantity(1.0, 1.0, 1.0, 3.0), 0.3333333333333333);
        assert_eq!(slot_quantity(2.0, 1.0, 1.0, 3.0), 0.6666666666666666);
        assert_eq!(slot_quantity(0.0, 0.5, 2.0, 100.0), 0.0);
    }

    #[test]
    fn steps_floor_in_decimal_and_minimums_admit_or_refuse() {
        let step = QuantityRule::new(Some(0.1), None, None).unwrap();
        assert_eq!(step.normalize(0.3, 1.0, false), Ok(0.3));
        assert_eq!(step.normalize(0.35, 1.0, false), Ok(0.3));
        assert_eq!(step.normalize(0.05, 1.0, true), Ok(0.0));
        assert_eq!(step.normalize(0.05, 1.0, false), Err(QuantityError::BelowMinimum));
        let lots = QuantityRule::new(Some(0.001), Some(0.01), Some(5.0)).unwrap();
        assert_eq!(lots.normalize(0.0459, 200.0, false), Ok(0.045));
        assert_eq!(lots.normalize(0.0099, 1000.0, true), Ok(0.0));
        assert_eq!(lots.normalize(0.049, 100.0, true), Ok(0.0));
        assert_eq!(lots.normalize(0.05, 100.0, false), Ok(0.05));
        let thirds = QuantityRule::new(Some(0.003), None, None).unwrap();
        assert_eq!(thirds.normalize(0.1, 1.0, false), Ok(0.099));
        assert_eq!(thirds.normalize(1.0000000000000002, 1.0, false), Ok(0.999));
        let fine = QuantityRule::new(Some(1e-8), None, None).unwrap();
        assert_eq!(fine.normalize(29643265.26239107, 1.0, false), Ok(29643265.26239107));
        assert_eq!(QuantityRule::default().normalize(0.123, 1.0, false), Ok(0.123));
        assert_eq!(QuantityRule::default().normalize(0.1, 0.0, false), Err(QuantityError::InvalidQuantity));
        assert_eq!(QuantityRule::new(Some(0.0), None, None), Err(QuantityError::InvalidConstraint));
    }
}
