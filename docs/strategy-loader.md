---
title: "Strategy loading"
section: "Configuration and data"
purpose: "If loading fails, compare the configured class name with the class in the source."
---

# External Strategy Loader

`ohlryn.strategy.loader` discovers strategy classes from trusted local Python
code. It is a startup catalog boundary: it does not provide an event-driven
backtest engine, instantiate strategies, resolve JSONC, or invoke callbacks.

## Workspace source

`WorkspaceStrategySource(workspace)` requires an explicit workspace path and
enumerates `workspace/strategies/**/*.py` in deterministic directory and file
order. It ignores `__init__.py` and does not follow directory symlinks below
the strategies root. A missing strategies directory is a source error; it
never falls back to a repository-relative or private legacy catalog. A root or
nested traversal error also raises `StrategySourceError` with the failing path
and operating-system error instead of returning a partial catalog.

Each file is imported in an isolated directory-local scope. Bare sibling
imports, regular packages, namespace packages, split namespace packages, and
symlinked helpers remain available to this generic trusted-code loader. A local
module handled by Python's source loader is compiled directly from source
without reading, rewriting, or deleting an existing bytecode cache. The
generic catalog API does not claim that every imported byte is represented by
a runner provenance receipt.

The loader temporarily displaces conflicting preloaded module trees, removes
every new key under the active directory's importable top-level roots, then
restores the exact preloaded snapshot after every successful or failed import.
This key-scoped transaction covers valid symlinked helpers without deleting
unrelated import roots. Same-named helpers in different nested directories
therefore do not share identity.
The caller does not need to run from the Ohlryn repository. An installed
package can discover an absolute external workspace path in a fresh process.

## Catalog and explicit class selection

```python
from ohlryn.strategy import IStrategy, StrategyLoader, WorkspaceStrategySource

catalog = StrategyLoader(IStrategy).load(WorkspaceStrategySource("/srv/research"))
strategy_type = catalog.select("MomentumStrategy")
```

The catalog is an immutable startup snapshot. `names` is sorted, and explicit
class selection is required; there is no first-class or filename default.
Only concrete classes defined by a source module and subclassing the injected
base type are executable candidates. Imported classes are not rediscovered.

### One load for many backtests

Assembling a backtest loads its workspace, which executes every source in it.
A caller that assembles many runs from one workspace -- a parameter grid, a
walk-forward search -- can load it once and hand the result to each run:

```python
from ohlryn.backtest.engine.assembly import build_engine, load_workspace_catalog

catalog = load_workspace_catalog(workspace_path)
engine = build_engine(spec, config_root=config_root, strategy_catalog=catalog)
```

The catalog records the workspace it was read from, and `build_engine` refuses
it for a run whose workspace resolves elsewhere. A source that fails to import
is refused when a run is assembled, with the same message as without a catalog.
The catalog is a snapshot: sources edited after the load are not what the runs
execute, and every run built from it shares the same classes, so a strategy
must keep its state on instances rather than on its class.

## Diagnostics and failure policy

Each source file produces one deterministic `StrategyDiagnostic`:

- `OK`: one or more concrete strategy classes were discovered.
- `NO_STRATEGY`: the file imported but defined no strategy class.
- `IMPORT_ERROR`: import failed; the message includes the exception type.
- `INVALID_STRATEGY`: an intended subclass remains abstract.
- `DUPLICATE_NAME`: the file introduced an already discovered class name.

Missing explicit selection raises `StrategyNotFoundError` and lists available
names. Selecting a defined non-strategy or abstract class raises
`InvalidStrategyError` with its source path and reason. Duplicate names make
the catalog ambiguous and raise `DuplicateStrategyNameError` with every
conflicting path; discovery never applies a first-wins override.

An import failure remains a file diagnostic so an unrelated valid strategy can
still be selected. Callers that use discovery as a migration or release
preflight should separately require zero import, invalid, and duplicate
diagnostics. Strategy source is trusted local Python code and module-level code
executes during discovery; this API is not an untrusted-code sandbox or a hot
reload mechanism.

## Phase 2.1 attested execution profile

The attested strategy profile deliberately accepts a smaller source shape than
the generic loader. It first validates one canonical, non-symlink
`workspace/strategies` tree, then calls the loader with `attested_sources=True`
to prevent an imported local root from falling through to external or
non-source machinery. Only ordinary `.py` modules and regular packages with a
physical `__init__.py` beneath that tree are executable. Namespace packages,
workspace or helper symlinks, sourceless bytecode, extensions, custom or
originless local loaders, and outside-tree local resolution fail before any
strategy callback or artifact publication. Standard-library and installed
imports remain available when no colliding local-root candidate exists.

This profile is a deterministic receipt boundary for cooperative trusted
strategy code, not a sandbox. A strategy module that intentionally mutates
`sys.meta_path` during its own import can alter later resolution before the
transaction restores process state; defending against that self-mutation
requires process isolation outside Phase 2.1.

This stricter profile belongs to the Phase 2.1 runner and its deterministic
whole-source receipt. It does not retroactively narrow generic loader discovery
for trusted migration callers.
