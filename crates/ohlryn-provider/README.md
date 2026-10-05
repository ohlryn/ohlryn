# ohlryn-provider

Runs a strategy crate's Rust strategies on [`ohlryn-engine`](../ohlryn-engine/README.md)
as the installed `rust` Ohlryn backtest provider. A strategy crate depends on
this one, declares `pub const STRATEGIES: &[Strategy]`, and `ohlryn provider
build` compiles the two into the Python extension the provider loads. See
[Rust providers](../../docs/rust-providers.md).

## What the crate owns

| Item | Contents |
| --- | --- |
| `Strategy`, `Param`, `Catalog` | What a strategy crate declares: class name, constructor, parameter shapes, auxiliary series, timeframes |
| `run` | A resolved run on the candle loop: input columns, Python's informative join, schedule variants, research batches, packed equity |
| `export` (feature `python`) | The extension module surface `ohlryn.backtest.native_provider` calls |

The `python` feature is off by default, so `cargo test` needs no Python
interpreter; the extension `ohlryn provider build` generates turns it on and
pins the PyO3 version. The extension also carries which Ohlryn its crates came
from, and Ohlryn refuses to load it beside another.
