"""Generic discovery for trusted local Python strategy files."""

from __future__ import annotations

import errno
import hashlib
import importlib.abc
import importlib.machinery
import importlib.util
import inspect
import os
import sys
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType, ModuleType
from typing import TYPE_CHECKING, Protocol

# Where a discovered strategy class records the file it was read from. A
# workspace module is unregistered again once it has run, so nothing downstream
# can ask the import system for that file afterwards.
SOURCE_PATH_ATTRIBUTE = "__ohlryn_source_path__"


class DiagnosticStatus(StrEnum):
    """Outcome of importing and inspecting one strategy file."""

    OK = "OK"
    NO_STRATEGY = "NO_STRATEGY"
    IMPORT_ERROR = "IMPORT_ERROR"
    DUPLICATE_NAME = "DUPLICATE_NAME"
    STRATEGY_NOT_FOUND = "STRATEGY_NOT_FOUND"
    INVALID_STRATEGY = "INVALID_STRATEGY"
    AMBIGUOUS_STRATEGY = "AMBIGUOUS_STRATEGY"


@dataclass(frozen=True, slots=True)
class StrategyDiagnostic:
    """One file-level discovery outcome."""

    status: DiagnosticStatus
    path: Path
    message: str = ""


class DuplicateStrategyNameError(ValueError):
    """Raised when a catalog contains ambiguous class names."""

    status = DiagnosticStatus.AMBIGUOUS_STRATEGY


class StrategyNotFoundError(LookupError):
    """Raised when a requested class name is absent from a valid catalog."""

    status = DiagnosticStatus.STRATEGY_NOT_FOUND


class InvalidStrategyError(TypeError):
    """Raised when a selected class does not implement the injected strategy base."""

    status = DiagnosticStatus.INVALID_STRATEGY


class StrategySourceError(ValueError):
    """Raised when an explicit strategy source cannot be read."""


class StrategySource(Protocol):
    """Provide deterministic Python files to a strategy loader."""

    def files(self) -> tuple[Path, ...]: ...


class _SourceOnlyLoader(importlib.machinery.SourceFileLoader):
    """Compile trusted workspace source without reading or writing bytecode caches."""

    def get_code(self, fullname: str):
        source_path = self.get_filename(fullname)
        return self.source_to_code(self.get_data(source_path), source_path)


class _SourceOnlyWorkspaceFinder(importlib.abc.MetaPathFinder):
    """Bypass bytecode caches and optionally confine one import transaction."""

    def __init__(
        self,
        local_roots: frozenset[str],
        source_root: Path,
        *,
        attested_sources: bool,
    ):
        self.local_roots = local_roots
        self.source_root = Path(os.path.abspath(source_root))
        self.attested_sources = attested_sources

    def find_spec(self, fullname, path=None, target=None):
        if fullname.partition(".")[0] not in self.local_roots:
            return None
        spec = importlib.machinery.PathFinder.find_spec(fullname, path, target)
        if spec is None:
            if not self.attested_sources:
                return None
            raise ImportError(
                f"Local import {fullname!r} could not be resolved inside attested "
                f"strategy source tree {self.source_root}"
            )
        if not self.attested_sources:
            if (
                type(spec.loader) is importlib.machinery.SourceFileLoader
                and spec.origin is not None
            ):
                spec.loader = _SourceOnlyLoader(fullname, spec.origin)
            return spec
        locations = tuple(spec.submodule_search_locations or ())
        if spec.loader is None:
            raise ImportError(
                f"Local import {fullname!r} uses an unsupported namespace package; "
                "the attested strategy profile requires regular packages"
            )
        for location in locations:
            self._require_attested_path(fullname, location, "package search location")
        if type(spec.loader) is not importlib.machinery.SourceFileLoader:
            raise ImportError(
                f"Local import {fullname!r} uses unsupported non-source loader "
                f"{type(spec.loader).__name__}; only attested Python source is executable"
            )
        if spec.origin is None:
            raise ImportError(f"Local import {fullname!r} has no attested source origin")
        self._require_attested_path(fullname, spec.origin, "source origin")
        if Path(spec.origin).suffix != ".py":
            raise ImportError(
                f"Local import {fullname!r} source origin is not attested Python source: "
                f"{spec.origin}"
            )
        spec.loader = _SourceOnlyLoader(fullname, spec.origin)
        return spec

    def _require_attested_path(self, fullname: str, value, kind: str) -> None:
        candidate = Path(os.path.abspath(value))
        try:
            candidate.relative_to(self.source_root)
        except ValueError as exc:
            raise ImportError(
                f"Local import {fullname!r} resolved {kind} outside attested strategy "
                f"source tree {self.source_root}: {candidate}"
            ) from exc


class WorkspaceStrategySource:
    """Enumerate ``workspace/strategies/**/*.py`` without following directory symlinks."""

    def __init__(self, workspace: str | Path, *, direct: bool = False):
        self.workspace = Path(workspace)
        self.strategy_dir = self.workspace if direct else self.workspace / "strategies"

    def files(self) -> tuple[Path, ...]:
        if not self.strategy_dir.is_dir():
            raise StrategySourceError(
                f"External strategy workspace is invalid; expected directory {self.strategy_dir}"
            )
        files: list[Path] = []
        try:
            for root, dirs, names in os.walk(
                self.strategy_dir,
                onerror=self._raise_traversal_error,
                followlinks=False,
            ):
                dirs[:] = sorted(name for name in dirs if not (Path(root) / name).is_symlink())
                for name in sorted(names):
                    path = Path(root) / name
                    if name.endswith(".py") and name != "__init__.py":
                        files.append(path)
        except OSError as exc:
            self._raise_traversal_error(exc)
        return tuple(files)

    def _raise_traversal_error(self, error: OSError) -> None:
        raw_path = error.filename
        path = Path(os.fsdecode(raw_path)) if raw_path is not None else self.strategy_dir
        reason = error.strerror or "unknown operating system error"
        raise StrategySourceError(
            f"External strategy workspace traversal failed at {path}: "
            f"{type(error).__name__}: {reason}"
        ) from error


class StrategyCatalog[StrategyT]:
    """Immutable startup snapshot of discovered strategy classes and diagnostics."""

    def __init__(
        self,
        strategies: dict[str, type[StrategyT]],
        diagnostics: list[StrategyDiagnostic],
        duplicate_names: set[str] | None = None,
        *,
        strategy_paths: dict[str, Path] | None = None,
        invalid_candidates: dict[str, tuple[Path, str]] | None = None,
        duplicate_candidates: dict[str, tuple[Path, ...]] | None = None,
    ):
        self.strategies = MappingProxyType(dict(strategies))
        self.diagnostics = tuple(diagnostics)
        self.duplicate_names = frozenset(duplicate_names or ())
        self._strategy_paths = MappingProxyType(dict(strategy_paths or {}))
        self._invalid_candidates = MappingProxyType(dict(invalid_candidates or {}))
        self._duplicate_candidates = MappingProxyType(dict(duplicate_candidates or {}))

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self.strategies))

    def select(self, name: str) -> type[StrategyT]:
        self.ensure_executable()
        strategy_type = self.strategies.get(name)
        if strategy_type is not None:
            return strategy_type
        invalid = self._invalid_candidates.get(name)
        if invalid is not None:
            path, reason = invalid
            raise InvalidStrategyError(f"Invalid strategy class {name!r} in {path}: {reason}")
        available = ", ".join(self.names) if self.names else "<none>"
        raise StrategyNotFoundError(
            f"Strategy {name!r} was not found; available strategies: {available}"
        )

    def source_path(self, name: str) -> Path:
        """Return the selected class's explicit source path after executable preflight."""

        self.select(name)
        return self._strategy_paths[name]

    def ensure_executable(self) -> None:
        if self.duplicate_names:
            details = []
            for name in sorted(self.duplicate_names):
                paths = self._duplicate_candidates.get(name, ())
                locations = ", ".join(str(path) for path in paths) or "multiple source files"
                details.append(f"{name!r} in {locations}")
            raise DuplicateStrategyNameError(
                "Ambiguous strategy names: "
                + "; ".join(details)
                + ". Rename classes so every discovered strategy name is unique."
            )


class StrategyLoader[StrategyT]:
    """Import source files and collect classes defined against an injected base type."""

    def __init__(self, base_type: type[StrategyT]):
        if not isinstance(base_type, type):
            raise TypeError("base_type must be a class")
        self.base_type = base_type

    def load(
        self,
        source: StrategySource,
        *,
        attested_sources: bool = False,
    ) -> StrategyCatalog[StrategyT]:
        """Load a catalog, optionally restricting local imports to attested source."""

        if type(attested_sources) is not bool:
            raise TypeError("attested_sources must be a boolean")
        strategies: dict[str, type[StrategyT]] = {}
        diagnostics: list[StrategyDiagnostic] = []
        duplicate_names: set[str] = set()
        strategy_paths: dict[str, Path] = {}
        invalid_candidates: dict[str, tuple[Path, str]] = {}
        duplicate_candidates: dict[str, list[Path]] = {}
        source_root = source.strategy_dir if isinstance(source, WorkspaceStrategySource) else None
        if source_root is not None and attested_sources:
            source_root = source_root.resolve()
        for path in source.files():
            module_name = self._module_name(path)
            try:
                module = self._import_file_in_directory_transaction(
                    path,
                    module_name,
                    source_root=source_root or path.parent,
                    attested_sources=attested_sources,
                )
            except Exception as exc:
                diagnostics.append(
                    StrategyDiagnostic(
                        DiagnosticStatus.IMPORT_ERROR,
                        path,
                        f"{type(exc).__name__}: {exc}",
                    )
                )
                continue

            discovered = []
            abstract_strategies: list[type[StrategyT]] = []
            for value in vars(module).values():
                if not isinstance(value, type) or value.__module__ != module.__name__:
                    continue
                if value is self.base_type or not issubclass(value, self.base_type):
                    invalid_candidates.setdefault(
                        value.__name__, (path, f"must subclass {self.base_type.__name__}")
                    )
                    continue
                if inspect.isabstract(value):
                    abstract_strategies.append(value)
                    missing = ", ".join(sorted(getattr(value, "__abstractmethods__", ())))
                    invalid_candidates.setdefault(
                        value.__name__, (path, f"abstract callbacks are not implemented: {missing}")
                    )
                    continue
                # A workspace module is unregistered again once it has run, so
                # the import system can no longer name the file this class came
                # from. Record it here, where it is known, so a later consumer
                # can attest the source of a class that defines no code of its
                # own to be found through.
                try:
                    setattr(value, SOURCE_PATH_ATTRIBUTE, str(path))
                except (AttributeError, TypeError):  # pragma: no cover - exotic metaclass
                    pass
                discovered.append(value)

            file_duplicates = []
            for strategy_type in sorted(discovered, key=lambda candidate: candidate.__name__):
                name = strategy_type.__name__
                if name in strategies:
                    duplicate_names.add(name)
                    file_duplicates.append(name)
                    duplicate_candidates.setdefault(name, [strategy_paths[name]]).append(path)
                else:
                    strategies[name] = strategy_type
                    strategy_paths[name] = path
            if file_duplicates:
                names = ", ".join(sorted(file_duplicates))
                diagnostics.append(
                    StrategyDiagnostic(
                        DiagnosticStatus.DUPLICATE_NAME,
                        path,
                        f"Ambiguous strategy names: {names}",
                    )
                )
            elif abstract_strategies:
                details = "; ".join(
                    f"{candidate.__name__}: abstract callbacks are not implemented: "
                    f"{', '.join(sorted(getattr(candidate, '__abstractmethods__', ())))}"
                    for candidate in sorted(
                        abstract_strategies, key=lambda candidate: candidate.__name__
                    )
                )
                diagnostics.append(
                    StrategyDiagnostic(DiagnosticStatus.INVALID_STRATEGY, path, details)
                )
            else:
                status = DiagnosticStatus.OK if discovered else DiagnosticStatus.NO_STRATEGY
                diagnostics.append(StrategyDiagnostic(status, path))

        return StrategyCatalog(
            strategies,
            diagnostics,
            duplicate_names,
            strategy_paths=strategy_paths,
            invalid_candidates=invalid_candidates,
            duplicate_candidates={
                name: tuple(paths) for name, paths in duplicate_candidates.items()
            },
        )

    @staticmethod
    def _module_name(path: Path) -> str:
        try:
            resolved = path.resolve(strict=True)
        except OSError as exc:
            # Python 3.13 reports cycles only when resolving strictly.
            if exc.errno == errno.ELOOP:
                raise RuntimeError(f"Symlink loop from {path}") from exc
            resolved = path.resolve()
        digest = hashlib.sha256(str(resolved).encode()).hexdigest()[:16]
        return f"_ohlryn_strategy_loader_{digest}_{path.stem}"

    @classmethod
    def _import_file_in_directory_transaction(
        cls,
        path: Path,
        module_name: str,
        *,
        source_root: Path,
        attested_sources: bool,
    ) -> ModuleType:
        original_sys_path = list(sys.path)
        original_meta_path = list(sys.meta_path)
        directory = path.parent.resolve()
        if attested_sources:
            source_root = source_root.resolve()
        local_roots = cls._local_import_roots(
            directory,
            include_non_source_collisions=attested_sources,
        )
        if attested_sources and source_root != directory:
            local_roots |= cls._local_import_roots(
                source_root,
                include_non_source_collisions=True,
            )
        displaced_modules = {
            name: module
            for name, module in sys.modules.items()
            if name == module_name or name.partition(".")[0] in local_roots
        }
        for name in displaced_modules:
            sys.modules.pop(name, None)
        try:
            if attested_sources and source_root != directory:
                sys.path.insert(0, str(source_root))
            sys.path.insert(0, str(directory))
            sys.meta_path.insert(
                0,
                _SourceOnlyWorkspaceFinder(
                    local_roots,
                    source_root,
                    attested_sources=attested_sources,
                ),
            )
            loader = _SourceOnlyLoader(module_name, str(path))
            spec = importlib.util.spec_from_file_location(module_name, path, loader=loader)
            if spec is None or spec.loader is None:
                raise ImportError(f"Could not create import spec for {path}")
            module = importlib.util.module_from_spec(spec)
            sys.modules[module_name] = module
            spec.loader.exec_module(module)
            return module
        finally:
            try:
                cls._remove_local_root_modules(local_roots)
            finally:
                sys.modules.pop(module_name, None)
                for name, previous_module in displaced_modules.items():
                    sys.modules[name] = previous_module
                sys.path[:] = original_sys_path
                sys.meta_path[:] = original_meta_path

    @staticmethod
    def _local_import_roots(
        directory: Path,
        *,
        include_non_source_collisions: bool,
    ) -> frozenset[str]:
        roots: set[str] = set()
        for candidate in directory.iterdir():
            if candidate.is_dir() and candidate.name == "__pycache__":
                continue
            if candidate.is_file() and (candidate.suffix == ".py" or include_non_source_collisions):
                name = candidate.stem
            elif candidate.is_dir():
                name = candidate.name
            elif include_non_source_collisions:
                name = candidate.stem
            else:
                continue
            if name.isidentifier():
                roots.add(name)
        return frozenset(roots)

    @staticmethod
    def _remove_local_root_modules(local_roots: frozenset[str]) -> None:
        for name in tuple(sys.modules):
            if name.partition(".")[0] in local_roots:
                sys.modules.pop(name, None)


if TYPE_CHECKING:
    from ohlryn.allocation import IAllocationStrategy


def load_allocation_strategy(workspace: Path, name: str) -> IAllocationStrategy:
    """The named allocation strategy out of a workspace, instantiated.

    One copy because the backtest and the live dry-run were asking the identical
    question with identical code — same loader, same contract, same catalog
    lookup — and differed only in which error class they wrapped the answer in.
    Two copies of a lookup are two chances for the two engines to disagree about
    which class a name means, which is the one thing they must never do.

    It lives here rather than beside `IAllocationStrategy` because
    `ohlryn.allocation` imports nothing from this package and is worth keeping
    that way: it is a kernel that plans, and reading Python files off a disk is
    not planning.

    Raises the loader's own `StrategyNotFoundError`, which each caller re-wraps
    in the refusal its own boundary promises.
    """

    from ohlryn.allocation import IAllocationStrategy

    # The loader is generic over a base type; a Protocol is what an allocation
    # strategy is measured against, and mypy cannot see that a runtime-checkable
    # one is instantiable here because the concrete class comes from the
    # workspace rather than from this call.
    catalog = StrategyLoader(IAllocationStrategy).load(  # type: ignore[type-abstract]
        WorkspaceStrategySource(workspace)
    )
    return catalog.select(name)()
