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
imports, regular packages, and namespace packages are supported for trusted
workspace helpers. The loader temporarily displaces conflicting preloaded
module trees, removes every new key under the active directory's importable
top-level roots, then restores the exact preloaded snapshot after every
successful or failed import. This key-scoped transaction also covers symlinked
helpers and split namespace packages without deleting unrelated import roots.
Same-named helpers in different nested directories therefore do not share identity.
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
