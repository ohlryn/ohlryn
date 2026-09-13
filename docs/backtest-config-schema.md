# Backtest Config JSON Schema v1

Ohlryn publishes Draft 2020-12 JSON Schema resources for editor completion,
portable authoring checks, and offline validation. They describe the three
config types accepted by `ohlryn.config`:

| Input surface | Resource | Runtime entry point |
| --- | --- | --- |
| Complete config | `complete-config.schema.json` | `load_backtest_spec` |
| Profile config | `profile.schema.json` | first argument to `compose_backtest_spec` |
| Strategy config | `strategy-config.schema.json` | each ordered strategy document passed to `compose_backtest_spec` |

A composed run uses one Profile config plus one or more ordered Strategy config
files. Each Strategy config owns one `strategy` payload; “ordered” describes the
list supplied to composition, not a different or repeated file format.

`common.schema.json` contains shared definitions and is not an authoring root.
Every resource has a stable identifier under
`https://ohlryn.github.io/ohlryn/schemas/backtest/v1/`. These identifiers define
schema identity and relative-reference bases; they are not fetch endpoints.
Entry schemas reference `common.schema.json` relatively, so validators should
register all four packaged resources locally and perform no network retrieval.

## Input shapes

[Configuration, account and costs](config-and-account.md) contains the full
Complete config example, including every required typed object. Its root owns
`schema_version`, `strategies`, the required Profile config fields, and optional
`data` and `workspace` objects.

A Profile config has the same root as that Complete config with `strategies`
removed -- and, because instruments are declared inside strategies rather than
in a run-wide registry, a Profile config never owns an `instruments` field.
Composition adds Strategy config files in caller-provided order. For example,
these are two complete Strategy config documents:

`breakout.json`:

```json
{
  "schema_version": 1,
  "strategy": {
    "id": "breakout",
    "instruments": ["BTC/USDT:USDT"],
    "params": {"window": 20}
  }
}
```

`redacted_5f7bfad4f8f43baf.json`:

```json
{
  "schema_version": 1,
  "strategy": {
    "id": "redacted_5f7bfad4f8f43baf",
    "instruments": ["BTC/USDT:USDT"],
    "params": {"window": 50}
  }
}
```

Each entry in a strategy's `instruments` array is either a bare id in the
canonical `BASE/QUOTE` (spot) or `BASE/QUOTE:QUOTE` (linear perpetual) form --
currency, settlement currency, and type are derived from the id itself, as
`BTC/USDT:USDT` is above -- or the full instrument object (`id`, `currency`,
`settlement_currency`, `type`, optional `multiplier`) for an id outside that
grammar or a non-unit multiplier. Two strategies may declare the same
instrument id; the runtime requires their resolved metadata to agree exactly.

The order passed to the runtime is explicit:

```python
from pathlib import Path

from ohlryn.config import compose_backtest_spec

profile_text = Path("profile.jsonc").read_text(encoding="utf-8")
strategy_texts = [
    Path("breakout.json").read_text(encoding="utf-8"),
    Path("redacted_5f7bfad4f8f43baf.json").read_text(encoding="utf-8"),
]
spec = compose_backtest_spec(profile_text, strategy_texts)
```

## Packaged resource access

The files ship inside the `ohlryn` wheel and require no runtime JSON Schema
library. Read them with `importlib.resources`:

```python
from importlib.resources import files

schema = files("ohlryn").joinpath(
    "schemas", "backtest", "v1", "complete-config.schema.json"
)
text = schema.read_text(encoding="utf-8")
```

Ohlryn deliberately keeps `jsonschema` out of runtime dependencies. Users who
want Python-based edit-time validation should install a compatible JSON Schema
validator independently, for example `python -m pip install "jsonschema>=4.22,<5"`.
The repository declares that validator only in its test extra; application code
must not rely on the test environment being installed.

## Offline validation example

This complete example registers all four packaged resources in memory and
validates a Strategy config without network access:

```python
import json
from importlib.resources import files

from jsonschema import Draft202012Validator
from referencing import Registry
from referencing.jsonschema import DRAFT202012

root = files("ohlryn").joinpath("schemas", "backtest", "v1")
names = (
    "common.schema.json",
    "complete-config.schema.json",
    "profile.schema.json",
    "strategy-config.schema.json",
)
schemas = {
    name: json.loads(root.joinpath(name).read_text(encoding="utf-8"))
    for name in names
}
registry = Registry().with_resources(
    (schema["$id"], DRAFT202012.create_resource(schema))
    for schema in schemas.values()
)
strategy_config = {
    "schema_version": 1,
    "strategy": {"id": "demo", "instruments": ["BTC/USDT:USDT"]},
}
Draft202012Validator(
    schemas["strategy-config.schema.json"], registry=registry
).validate(strategy_config)
```

For an editor, associate local file globs with local copies of the entry schema:
for example, map Profile config files to `profile.schema.json` and Strategy
config files to `strategy-config.schema.json`. Editor configuration is
vendor-specific. Point it to a checked-out or extracted local resource, not the
schema `$id` URL.

## What the schemas validate

The Complete config, Profile config, and Strategy config roots have the same
exact fields and required fields as `ohlryn.config`. Typed account, margin, FX,
instrument, cost, execution, mark, and liquidation objects are closed to
unknown fields. `calendar` is one of the five registry IDs. Strategy payloads
and the optional `data` and `workspace` objects remain open
JSON objects by design.

`cost_model.commission`, `cost_model.slippage`, `cost_model.funding`,
`mark_policy`, and `liquidation_policy` each accept the explicit typed object
shown in the Complete config example, or the equivalent scalar shorthand
described in [Configuration, account and costs](config-and-account.md): a
signed number or `false` for a cost component, `false` or `true` for funding, a
bare policy name for `mark_policy`, and a bare maintenance-margin-rate number
for `liquidation_policy`. Both forms resolve to the identical typed value at
runtime; the schema accepts either.

The schemas express the structural rules that JSON Schema can represent:

- exact enums and positive/non-negative numeric ranges;
- non-empty arrays for Complete config strategies and each strategy's own
  instruments;
- exact commission/slippage enabled/model/rate coupling, signed commission and
  non-negative slippage, plus the funding enabled switch, in both the explicit
  object and scalar-shorthand forms;
- cash, cross, and isolated margin/risk combinations, checked against the
  object form of `mark_policy`/`liquidation_policy` only -- the cross-field
  check does not evaluate against the shorthand form, which is a documented
  runtime-only boundary below;
- `uniqueItems` for one strategy's own `instruments`, complete instrument
  objects, and complete FX-rate objects.

Schema validation does not enable an engine, loader, CLI, or default values.
Successful validation means only that an authoring document satisfies this
versioned structural contract.

The [backtest config field reference](backtest-config-reference.md) lists the
accepted values field by field and distinguishes structural validity from what
the current event-driven runtime executes or refuses.

## JSONC and runtime-only validation

JSON Schema evaluates a parsed JSON value, not JSONC source text. Ohlryn's
runtime parser remains responsible for JSONC comments and trailing commas as
well as lexical and resource checks: duplicate object keys, non-finite numbers,
floating-point overflow, the 512-digit integer limit, 64-level nesting limit,
UTF-8 encodability, and cyclic direct-constructor containers. A schema validator
must not be presented as replacing those checks.

The schemas use `const: 1` for `schema_version`. JSON Schema number equality
treats `1.0` as integer-equivalent to `1`, while Ohlryn runtime validation
requires the exact integer value and rejects `1.0`. The fixture manifest records
this intentional schema-valid/runtime-invalid boundary.

The following relations also remain runtime-only because they depend on a
registry, external knowledge, multiple values, or composition history:

- calendar metadata resolution from the selected registry ID;
- instrument ID uniqueness within one strategy's own instruments, and
  cross-strategy metadata agreement when two strategies share an id;
- a bare instrument id's settlement suffix repeating its quote currency
  (`BTC/USD:USDT` is schema-valid but runtime-rejected);
- the cash/cross/isolated margin-risk cross-field check against the
  `mark_policy`/`liquidation_policy` scalar shorthand forms;
- FX route uniqueness and exact settlement-currency-to-reporting-currency
  coverage;
- `from_currency != to_currency` within an FX rate;
- Strategy config composition order and cross-document identity/reference
  checks;
- resolved-spec canonicalization and fingerprint calculation.

JSON Schema `uniqueItems` compares complete array values. It therefore catches
identical entries but cannot enforce uniqueness by one property such as an
instrument ID or directed FX relation. Runtime validation remains authoritative
for every boundary above.

## Validation lanes

### Edit-time authoring lane

Editors and standalone authoring tools may associate or locally register the
appropriate entry schema. Strict JSON can be validated directly; JSONC must
first be converted to a parsed JSON value by a JSONC-aware tool. This lane is
optional feedback and does not establish runtime validity.

### Authoritative runtime lane

Applications pass the original Complete config to `load_backtest_spec`, or the
original Profile config plus one or more ordered Strategy config files to
`compose_backtest_spec`. Those APIs own JSONC parsing and all authoritative
runtime semantics. They do not require prior schema validation, and callers do
not need to parse the same source twice.
