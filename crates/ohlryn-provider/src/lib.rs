//! Runs a strategy crate's Rust strategies as an installed Ohlryn backtest provider.
//!
//! A strategy crate declares what it ports and nothing else:
//!
//! ```ignore
//! use ohlryn_provider::{Param, Strategy};
//!
//! pub const STRATEGIES: &[Strategy] = &[
//!     Strategy::new("CrossoverStrategy", crossover::create)
//!         .parameters(&[Param::positive_int("fast"), Param::positive_int("slow")]),
//! ];
//! ```
//!
//! `ohlryn provider build` compiles that crate together with this one into the
//! Python extension the `rust` provider loads. Everything between Ohlryn's
//! resolved run and `ohlryn-engine` -- reading the candles Ohlryn loaded,
//! joining informative timeframes the way Python does, parameter schedules,
//! research batches, packing results -- lives here, so every strategy crate
//! gets the same, Python-equivalent path. See docs/rust-providers.md.

pub mod run;

#[cfg(feature = "python")]
mod python;

#[cfg(feature = "python")]
pub use python::export;

pub use ohlryn_engine;

use ohlryn_engine::strategy::IStrategy;

/// One Rust strategy, named after the Python strategy class it ports.
///
/// `create` builds an instance from the run's resolved parameters. Ohlryn
/// checks every parameter against `parameters` before calling it, so a port
/// reads only values it declared, in the shape it declared.
#[derive(Clone, Copy)]
pub struct Strategy {
    pub name: &'static str,
    pub create: fn(&serde_json::Value) -> Box<dyn IStrategy>,
    pub parameters: &'static [Param],
    pub auxiliary_series: &'static [&'static str],
    pub timeframes: Option<&'static [&'static str]>,
}

impl Strategy {
    pub const fn new(name: &'static str, create: fn(&serde_json::Value) -> Box<dyn IStrategy>) -> Self {
        Self { name, create, parameters: &[], auxiliary_series: &[], timeframes: None }
    }

    /// The parameters the port reads; any other configured parameter is refused.
    pub const fn parameters(self, parameters: &'static [Param]) -> Self {
        Self { parameters, ..self }
    }

    /// Non-price series the port reads, each joined onto its candles as a
    /// column of that name. Ohlryn supports `open_interest`.
    pub const fn auxiliary_series(self, auxiliary_series: &'static [&'static str]) -> Self {
        Self { auxiliary_series, ..self }
    }

    /// The only candle timeframes the port runs on, when it cannot run on others.
    pub const fn timeframes(self, timeframes: &'static [&'static str]) -> Self {
        Self { timeframes: Some(timeframes), ..self }
    }
}

/// What a declared parameter must look like for the port to read it faithfully.
///
/// Ports decode parameters permissively (a missing or mistyped value falls back
/// to a default), so a value outside its declaration would run as another
/// configuration without an error. Ohlryn refuses it instead.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ParamKind {
    /// An integer from 1 to `i64::MAX`.
    PositiveInt,
    /// An integer from 0 to `i64::MAX`.
    NonNegativeInt,
    /// An integer in `i32`.
    Int32,
    /// A finite number.
    Number,
    OptionalNumber,
    NumberList,
    ExecutionMap,
    Bool,
    Text,
    /// One of the listed strings.
    Choice(&'static [&'static str]),
    /// One of the listed strings after lower-casing, as the port reads it.
    ChoiceIgnoringCase(&'static [&'static str]),
    /// A fixed `m`/`h`/`d`/`w` timeframe such as `4h`.
    Timeframe,
    /// Comma-separated positive integers such as `"10,20,50"`.
    IntList,
    /// A list of strings.
    TextList,
    /// A mapping from non-negative integers below 2**32 to finite numbers.
    IndexedNumbers,
    /// A mapping from strings to finite numbers.
    NamedNumbers,
}

impl ParamKind {
    /// The name the Python adapter validates by.
    pub fn label(&self) -> &'static str {
        match self {
            Self::PositiveInt => "positive_int",
            Self::NonNegativeInt => "non_negative_int",
            Self::Int32 => "int32",
            Self::Number => "number",
            Self::OptionalNumber => "optional_number",
            Self::NumberList => "number_list",
            Self::ExecutionMap => "execution_map",
            Self::Bool => "bool",
            Self::Text => "text",
            Self::Choice(_) => "choice",
            Self::ChoiceIgnoringCase(_) => "choice_ignoring_case",
            Self::Timeframe => "timeframe",
            Self::IntList => "int_list",
            Self::TextList => "text_list",
            Self::IndexedNumbers => "indexed_numbers",
            Self::NamedNumbers => "named_numbers",
        }
    }

    pub fn choices(&self) -> &'static [&'static str] {
        match self {
            Self::Choice(choices) | Self::ChoiceIgnoringCase(choices) => choices,
            _ => &[],
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Param {
    pub key: &'static str,
    pub kind: ParamKind,
}

impl Param {
    pub const fn new(key: &'static str, kind: ParamKind) -> Self {
        Self { key, kind }
    }
    pub const fn positive_int(key: &'static str) -> Self {
        Self::new(key, ParamKind::PositiveInt)
    }
    pub const fn non_negative_int(key: &'static str) -> Self {
        Self::new(key, ParamKind::NonNegativeInt)
    }
    pub const fn int32(key: &'static str) -> Self {
        Self::new(key, ParamKind::Int32)
    }
    pub const fn number(key: &'static str) -> Self {
        Self::new(key, ParamKind::Number)
    }
    pub const fn optional_number(key: &'static str) -> Self {
        Self::new(key, ParamKind::OptionalNumber)
    }
    pub const fn number_list(key: &'static str) -> Self {
        Self::new(key, ParamKind::NumberList)
    }
    pub const fn execution_map(key: &'static str) -> Self {
        Self::new(key, ParamKind::ExecutionMap)
    }
    pub const fn boolean(key: &'static str) -> Self {
        Self::new(key, ParamKind::Bool)
    }
    pub const fn text(key: &'static str) -> Self {
        Self::new(key, ParamKind::Text)
    }
    pub const fn choice(key: &'static str, choices: &'static [&'static str]) -> Self {
        Self::new(key, ParamKind::Choice(choices))
    }
    pub const fn choice_ignoring_case(key: &'static str, choices: &'static [&'static str]) -> Self {
        Self::new(key, ParamKind::ChoiceIgnoringCase(choices))
    }
    pub const fn timeframe(key: &'static str) -> Self {
        Self::new(key, ParamKind::Timeframe)
    }
    pub const fn int_list(key: &'static str) -> Self {
        Self::new(key, ParamKind::IntList)
    }
    pub const fn text_list(key: &'static str) -> Self {
        Self::new(key, ParamKind::TextList)
    }
    pub const fn indexed_numbers(key: &'static str) -> Self {
        Self::new(key, ParamKind::IndexedNumbers)
    }
    pub const fn named_numbers(key: &'static str) -> Self {
        Self::new(key, ParamKind::NamedNumbers)
    }
}

/// The strategies one provider build runs, looked up by Python class name.
#[derive(Clone, Copy)]
pub struct Catalog {
    strategies: &'static [Strategy],
}

impl Catalog {
    /// Refuses a catalog that names one class twice: the run would depend on
    /// which entry the lookup found first.
    pub fn new(strategies: &'static [Strategy]) -> Result<Self, String> {
        for (index, strategy) in strategies.iter().enumerate() {
            if strategies[..index].iter().any(|other| other.name == strategy.name) {
                return Err(format!("strategy {} is declared twice", strategy.name));
            }
            if let Some(duplicate) = strategy
                .parameters
                .iter()
                .enumerate()
                .find(|(i, param)| strategy.parameters[..*i].iter().any(|other| other.key == param.key))
            {
                return Err(format!("{} declares parameter {} twice", strategy.name, duplicate.1.key));
            }
        }
        Ok(Self { strategies })
    }

    pub fn names(&self) -> Vec<&'static str> {
        self.strategies.iter().map(|strategy| strategy.name).collect()
    }

    pub fn get(&self, name: &str) -> Result<&'static Strategy, String> {
        self.strategies
            .iter()
            .find(|strategy| strategy.name == name)
            .ok_or_else(|| format!("unknown Rust strategy {name}"))
    }

    pub fn create(&self, name: &str, params: &serde_json::Value) -> Result<Box<dyn IStrategy>, String> {
        Ok((self.get(name)?.create)(params))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use ohlryn_engine::strategy::IStrategy;

    struct Nothing;
    impl IStrategy for Nothing {
        fn name(&self) -> &str {
            "Nothing"
        }
        fn calculate_indicators(&self, _: &str, _: &mut ohlryn_engine::data::DataFrame) {}
        fn calculate_entry_trend(&self, _: &str, _: &mut ohlryn_engine::data::DataFrame) {}
        fn calculate_exit_trend(&self, _: &str, _: &mut ohlryn_engine::data::DataFrame) {}
    }
    fn nothing(_: &serde_json::Value) -> Box<dyn IStrategy> {
        Box::new(Nothing)
    }

    #[test]
    fn a_catalog_finds_each_declared_strategy_by_class_name() {
        static DECLARED: &[Strategy] = &[
            Strategy::new("A", nothing).parameters(&[Param::positive_int("fast")]),
            Strategy::new("B", nothing).timeframes(&["15m"]),
        ];
        let catalog = Catalog::new(DECLARED).unwrap();
        assert_eq!(catalog.names(), ["A", "B"]);
        assert_eq!(catalog.get("A").unwrap().parameters, &[Param::positive_int("fast")]);
        assert_eq!(catalog.get("B").unwrap().timeframes, Some(&["15m"][..]));
        assert_eq!(catalog.get("C").err().unwrap(), "unknown Rust strategy C");
    }

    #[test]
    fn a_catalog_refuses_a_class_or_parameter_declared_twice() {
        static TWICE: &[Strategy] = &[Strategy::new("A", nothing), Strategy::new("A", nothing)];
        assert!(Catalog::new(TWICE).is_err());
        static KEY_TWICE: &[Strategy] =
            &[Strategy::new("A", nothing).parameters(&[Param::number("x"), Param::boolean("x")])];
        assert!(Catalog::new(KEY_TWICE).is_err());
    }
}
