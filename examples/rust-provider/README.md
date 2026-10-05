# Rust provider example

`strategies/` ports the guide's crossover strategies
(`examples/guide-walkthrough/workspace/strategies/crossover.py`) to Rust;
`pyproject.toml` is the provider package `ohlryn init` sets up for a project,
pinned to this checkout. From an Ohlryn checkout with a Rust toolchain:

```bash
uv run ohlryn provider build --project examples/rust-provider
uv run ohlryn backtest --engine rust --config examples/rust-provider/config.jsonc --data examples/guide-walkthrough/data --output /tmp/ohlryn-rust
```

The build installs an `example` provider into the current environment; remove
it with `uv pip uninstall example-rust-provider`. See
[Rust providers](../../docs/rust-providers.md).
