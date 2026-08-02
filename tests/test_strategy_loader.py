"""Public external-workspace strategy discovery contract."""

from __future__ import annotations

import errno
import importlib
import json
import os
import py_compile
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest


def _write_strategy(path: Path, class_name: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        textwrap.dedent(
            f"""\
            from ohlryn.strategy import IStrategy

            class {class_name}(IStrategy):
                async def calculate_indicators(self, pair, dataframe):
                    return dataframe

                async def calculate_entry_trend(self, pair, dataframe):
                    return dataframe

                async def calculate_exit_trend(self, pair, dataframe):
                    return dataframe
            """
        ),
        encoding="utf-8",
    )


def test_workspace_loader_discovers_and_explicitly_selects_nested_strategy(
    tmp_path: Path,
) -> None:
    from ohlryn.strategy import IStrategy
    from ohlryn.strategy.loader import DiagnosticStatus, StrategyLoader, WorkspaceStrategySource

    workspace = tmp_path / "external-workspace"
    strategy_file = workspace / "strategies" / "nested" / "alpha.py"
    _write_strategy(strategy_file, "NestedStrategy")

    catalog = StrategyLoader(IStrategy).load(WorkspaceStrategySource(workspace))

    assert catalog.names == ("NestedStrategy",)
    assert catalog.select("NestedStrategy").__name__ == "NestedStrategy"
    assert [(item.status, item.path) for item in catalog.diagnostics] == [
        (DiagnosticStatus.OK, strategy_file),
    ]


def test_workspace_loader_supports_sibling_import_and_restores_process_state(
    tmp_path: Path,
) -> None:
    import sys

    from ohlryn.strategy import IStrategy
    from ohlryn.strategy.loader import StrategyLoader, WorkspaceStrategySource

    workspace = tmp_path / "external-workspace"
    strategy_dir = workspace / "strategies" / "nested"
    strategy_dir.mkdir(parents=True)
    helper_name = "external_workspace_loader_helper"
    (strategy_dir / f"{helper_name}.py").write_text("MARKER = 'external'\n", encoding="utf-8")
    strategy_file = strategy_dir / "alpha.py"
    strategy_file.write_text(
        textwrap.dedent(
            f"""\
            from ohlryn.strategy import IStrategy
            from {helper_name} import MARKER

            class SiblingStrategy(IStrategy):
                marker = MARKER

                async def calculate_indicators(self, pair, dataframe):
                    return dataframe

                async def calculate_entry_trend(self, pair, dataframe):
                    return dataframe

                async def calculate_exit_trend(self, pair, dataframe):
                    return dataframe
            """
        ),
        encoding="utf-8",
    )
    original_sys_path = list(sys.path)
    original_meta_path = list(sys.meta_path)

    catalog = StrategyLoader(IStrategy).load(WorkspaceStrategySource(workspace))

    assert catalog.select("SiblingStrategy").marker == "external"
    assert sys.path == original_sys_path
    assert sys.meta_path == original_meta_path
    assert helper_name not in sys.modules


def test_workspace_loader_ignores_stale_bytecode_for_selected_strategy(
    tmp_path: Path,
) -> None:
    from ohlryn.strategy import IStrategy
    from ohlryn.strategy.loader import StrategyLoader, WorkspaceStrategySource

    workspace = tmp_path / "external-workspace"
    strategy_file = workspace / "strategies" / "selected.py"
    strategy_file.parent.mkdir(parents=True)
    initial_source = textwrap.dedent(
        """\
        from ohlryn.strategy import IStrategy

        class SelectedStrategy(IStrategy):
            marker = "old"

            async def calculate_indicators(self, pair, dataframe):
                return dataframe

            async def calculate_entry_trend(self, pair, dataframe):
                return dataframe

            async def calculate_exit_trend(self, pair, dataframe):
                return dataframe
        """
    )
    strategy_file.write_text(initial_source, encoding="utf-8")
    cache_path = Path(py_compile.compile(str(strategy_file), doraise=True))
    cached_bytes = cache_path.read_bytes()

    first = StrategyLoader(IStrategy).load(WorkspaceStrategySource(workspace))
    original_stat = strategy_file.stat()
    strategy_file.write_text(initial_source.replace('"old"', '"new"'), encoding="utf-8")
    os.utime(strategy_file, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
    second = StrategyLoader(IStrategy).load(WorkspaceStrategySource(workspace))

    assert first.select("SelectedStrategy").marker == "old"
    assert second.select("SelectedStrategy").marker == "new"
    assert cache_path.read_bytes() == cached_bytes


def test_workspace_source_is_deterministic_and_does_not_follow_directory_symlinks(
    tmp_path: Path,
) -> None:
    from ohlryn.strategy.loader import WorkspaceStrategySource

    workspace = tmp_path / "external-workspace"
    strategies = workspace / "strategies"
    _write_strategy(strategies / "zeta.py", "ZetaStrategy")
    _write_strategy(strategies / "a" / "alpha.py", "AlphaStrategy")
    (strategies / "__init__.py").write_text("", encoding="utf-8")
    outside = tmp_path / "outside"
    _write_strategy(outside / "linked.py", "LinkedStrategy")
    (strategies / "linked").symlink_to(outside, target_is_directory=True)

    files = WorkspaceStrategySource(workspace).files()

    assert files == (
        strategies / "zeta.py",
        strategies / "a" / "alpha.py",
    )


@pytest.mark.parametrize("yield_readable_root", [False, True], ids=["root", "nested"])
def test_workspace_source_fails_closed_on_traversal_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    yield_readable_root: bool,
) -> None:
    import ohlryn.strategy.loader as loader_module
    from ohlryn.strategy.loader import StrategySourceError, WorkspaceStrategySource

    workspace = tmp_path / "external-workspace"
    strategies = workspace / "strategies"
    _write_strategy(strategies / "good.py", "GoodStrategy")
    unreadable_path = strategies / ("hidden" if yield_readable_root else ".")
    traversal_error = PermissionError(
        errno.EACCES,
        "deterministic traversal failure",
        str(unreadable_path),
    )

    def failing_walk(top, *, onerror=None, followlinks=False):
        assert Path(top) == strategies
        assert followlinks is False
        if yield_readable_root:
            yield str(strategies), [], ["good.py"]
        if onerror is not None:
            onerror(traversal_error)

    monkeypatch.setattr(loader_module.os, "walk", failing_walk)

    with pytest.raises(
        StrategySourceError,
        match=rf"{unreadable_path}.*PermissionError.*deterministic traversal failure",
    ) as exc_info:
        WorkspaceStrategySource(workspace).files()

    assert exc_info.value.__cause__ is traversal_error


def test_import_failure_and_helper_only_file_leave_actionable_diagnostics(
    tmp_path: Path,
) -> None:
    from ohlryn.strategy import IStrategy
    from ohlryn.strategy.loader import DiagnosticStatus, StrategyLoader, WorkspaceStrategySource

    workspace = tmp_path / "external-workspace"
    strategies = workspace / "strategies"
    strategies.mkdir(parents=True)
    broken_file = strategies / "broken.py"
    broken_file.write_text("raise RuntimeError('broken on import')\n", encoding="utf-8")
    helper_file = strategies / "helper.py"
    helper_file.write_text("CONSTANT = 42\n", encoding="utf-8")
    valid_file = strategies / "valid.py"
    _write_strategy(valid_file, "ValidStrategy")

    catalog = StrategyLoader(IStrategy).load(WorkspaceStrategySource(workspace))

    assert catalog.select("ValidStrategy").__name__ == "ValidStrategy"
    assert [(item.status, item.path) for item in catalog.diagnostics] == [
        (DiagnosticStatus.IMPORT_ERROR, broken_file),
        (DiagnosticStatus.NO_STRATEGY, helper_file),
        (DiagnosticStatus.OK, valid_file),
    ]
    assert catalog.diagnostics[0].message == "RuntimeError: broken on import"


def test_missing_workspace_strategy_directory_fails_without_fallback(tmp_path: Path) -> None:
    from ohlryn.strategy import IStrategy
    from ohlryn.strategy.loader import StrategyLoader, StrategySourceError, WorkspaceStrategySource

    workspace = tmp_path / "missing-workspace"
    workspace.mkdir()

    with pytest.raises(StrategySourceError, match=r"expected .*missing-workspace/strategies"):
        StrategyLoader(IStrategy).load(WorkspaceStrategySource(workspace))


def test_missing_invalid_and_ambiguous_explicit_selection_are_deterministic(
    tmp_path: Path,
) -> None:
    from ohlryn.strategy import IStrategy
    from ohlryn.strategy.loader import (
        DiagnosticStatus,
        DuplicateStrategyNameError,
        InvalidStrategyError,
        StrategyLoader,
        StrategyNotFoundError,
        WorkspaceStrategySource,
    )

    missing_workspace = tmp_path / "missing-selection"
    _write_strategy(missing_workspace / "strategies" / "available.py", "AvailableStrategy")
    missing_catalog = StrategyLoader(IStrategy).load(WorkspaceStrategySource(missing_workspace))
    with pytest.raises(
        StrategyNotFoundError,
        match=r"MissingStrategy.*AvailableStrategy",
    ) as missing:
        missing_catalog.select("MissingStrategy")
    assert missing.value.status is DiagnosticStatus.STRATEGY_NOT_FOUND

    invalid_workspace = tmp_path / "invalid-selection"
    invalid_file = invalid_workspace / "strategies" / "invalid.py"
    invalid_file.parent.mkdir(parents=True)
    invalid_file.write_text("class InvalidStrategy:\n    pass\n", encoding="utf-8")
    invalid_catalog = StrategyLoader(IStrategy).load(WorkspaceStrategySource(invalid_workspace))
    with pytest.raises(
        InvalidStrategyError,
        match=rf"InvalidStrategy.*{invalid_file}",
    ) as invalid:
        invalid_catalog.select("InvalidStrategy")
    assert invalid.value.status is DiagnosticStatus.INVALID_STRATEGY

    duplicate_workspace = tmp_path / "duplicate-selection"
    first_file = duplicate_workspace / "strategies" / "a" / "first.py"
    second_file = duplicate_workspace / "strategies" / "b" / "second.py"
    _write_strategy(first_file, "DuplicateStrategy")
    _write_strategy(second_file, "DuplicateStrategy")
    duplicate_catalog = StrategyLoader(IStrategy).load(WorkspaceStrategySource(duplicate_workspace))
    with pytest.raises(
        DuplicateStrategyNameError,
        match=rf"DuplicateStrategy.*{first_file}.*{second_file}",
    ) as duplicate:
        duplicate_catalog.select("DuplicateStrategy")
    assert duplicate.value.status is DiagnosticStatus.AMBIGUOUS_STRATEGY


def test_loader_contract_is_reexported_from_public_strategy_package() -> None:
    import ohlryn.strategy as public
    import ohlryn.strategy.loader as canonical

    for name in (
        "DiagnosticStatus",
        "DuplicateStrategyNameError",
        "InvalidStrategyError",
        "StrategyCatalog",
        "StrategyDiagnostic",
        "StrategyLoader",
        "StrategyNotFoundError",
        "StrategySource",
        "StrategySourceError",
        "WorkspaceStrategySource",
    ):
        assert getattr(public, name) is getattr(canonical, name)


def test_same_sibling_module_name_is_isolated_between_strategy_directories(
    tmp_path: Path,
) -> None:
    from ohlryn.strategy import IStrategy
    from ohlryn.strategy.loader import StrategyLoader, WorkspaceStrategySource

    workspace = tmp_path / "external-workspace"
    helper_name = "shared_local_strategy_helper"
    for directory, marker, class_name in (
        ("a", "first", "FirstStrategy"),
        ("b", "second", "SecondStrategy"),
    ):
        strategy_dir = workspace / "strategies" / directory
        strategy_dir.mkdir(parents=True)
        (strategy_dir / f"{helper_name}.py").write_text(f"MARKER = {marker!r}\n", encoding="utf-8")
        strategy_file = strategy_dir / "strategy.py"
        strategy_file.write_text(
            textwrap.dedent(
                f"""\
                from ohlryn.strategy import IStrategy
                from {helper_name} import MARKER

                class {class_name}(IStrategy):
                    marker = MARKER

                    async def calculate_indicators(self, pair, dataframe):
                        return dataframe

                    async def calculate_entry_trend(self, pair, dataframe):
                        return dataframe

                    async def calculate_exit_trend(self, pair, dataframe):
                        return dataframe
                """
            ),
            encoding="utf-8",
        )

    catalog = StrategyLoader(IStrategy).load(WorkspaceStrategySource(workspace))

    assert catalog.select("FirstStrategy").marker == "first"
    assert catalog.select("SecondStrategy").marker == "second"
    assert helper_name not in sys.modules


def test_same_sibling_package_and_submodule_are_isolated_between_directories(
    tmp_path: Path,
) -> None:
    from ohlryn.strategy import IStrategy
    from ohlryn.strategy.loader import StrategyLoader, WorkspaceStrategySource

    workspace = tmp_path / "external-workspace"
    package_name = "directory_local_strategy_package"
    for directory, marker, class_name in (
        ("a", "first", "FirstPackageStrategy"),
        ("b", "second", "SecondPackageStrategy"),
    ):
        strategy_dir = workspace / "strategies" / directory
        package_dir = strategy_dir / package_name
        package_dir.mkdir(parents=True)
        (package_dir / "__init__.py").write_text(
            "from .marker import MARKER\n",
            encoding="utf-8",
        )
        (package_dir / "marker.py").write_text(f"MARKER = {marker!r}\n", encoding="utf-8")
        (strategy_dir / "strategy.py").write_text(
            textwrap.dedent(
                f"""\
                from ohlryn.strategy import IStrategy
                from {package_name} import MARKER

                class {class_name}(IStrategy):
                    marker = MARKER

                    async def calculate_indicators(self, pair, dataframe):
                        return dataframe

                    async def calculate_entry_trend(self, pair, dataframe):
                        return dataframe

                    async def calculate_exit_trend(self, pair, dataframe):
                        return dataframe
                """
            ),
            encoding="utf-8",
        )

    catalog = StrategyLoader(IStrategy).load(WorkspaceStrategySource(workspace))

    assert catalog.select("FirstPackageStrategy").marker == "first"
    assert catalog.select("SecondPackageStrategy").marker == "second"
    assert package_name not in sys.modules
    assert f"{package_name}.marker" not in sys.modules


def test_preloaded_same_name_package_is_isolated_and_restored_exactly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ohlryn.strategy import IStrategy
    from ohlryn.strategy.loader import StrategyLoader, WorkspaceStrategySource

    package_name = "preloaded_strategy_package"
    outside_package = tmp_path / "outside" / package_name
    outside_package.mkdir(parents=True)
    (outside_package / "__init__.py").write_text(
        "from . import marker\nMARKER = marker.MARKER\nSTATE = []\n",
        encoding="utf-8",
    )
    (outside_package / "marker.py").write_text("MARKER = 'outside'\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(outside_package.parent))
    importlib.invalidate_caches()
    preloaded_package = importlib.import_module(package_name)
    preloaded_modules = {
        name: module
        for name, module in sys.modules.items()
        if name == package_name or name.startswith(f"{package_name}.")
    }
    preloaded_package_state = dict(vars(preloaded_package))

    workspace = tmp_path / "external-workspace"
    strategy_dir = workspace / "strategies" / "nested"
    local_package = strategy_dir / package_name
    local_package.mkdir(parents=True)
    (local_package / "__init__.py").write_text(
        "from . import marker\nMARKER = marker.MARKER\n",
        encoding="utf-8",
    )
    (local_package / "marker.py").write_text("MARKER = 'local'\n", encoding="utf-8")
    (strategy_dir / "strategy.py").write_text(
        textwrap.dedent(
            f"""\
            from ohlryn.strategy import IStrategy
            from {package_name} import MARKER

            class LocalPackageStrategy(IStrategy):
                marker = MARKER

                async def calculate_indicators(self, pair, dataframe):
                    return dataframe

                async def calculate_entry_trend(self, pair, dataframe):
                    return dataframe

                async def calculate_exit_trend(self, pair, dataframe):
                    return dataframe
            """
        ),
        encoding="utf-8",
    )

    try:
        catalog = StrategyLoader(IStrategy).load(WorkspaceStrategySource(workspace))

        assert catalog.select("LocalPackageStrategy").marker == "local"
        assert {
            name: module
            for name, module in sys.modules.items()
            if name == package_name or name.startswith(f"{package_name}.")
        } == preloaded_modules
        assert vars(preloaded_package) == preloaded_package_state
    finally:
        for name in tuple(sys.modules):
            if name == package_name or name.startswith(f"{package_name}."):
                sys.modules.pop(name, None)


def test_namespace_package_is_isolated_between_strategy_directories(
    tmp_path: Path,
) -> None:
    from ohlryn.strategy import IStrategy
    from ohlryn.strategy.loader import StrategyLoader, WorkspaceStrategySource

    workspace = tmp_path / "external-workspace"
    package_name = "directory_local_namespace_package"
    for directory, marker, class_name in (
        ("a", "first", "FirstNamespaceStrategy"),
        ("b", "second", "SecondNamespaceStrategy"),
    ):
        strategy_dir = workspace / "strategies" / directory
        namespace_package = strategy_dir / package_name
        namespace_package.mkdir(parents=True)
        (namespace_package / "marker.py").write_text(
            f"MARKER = {marker!r}\n",
            encoding="utf-8",
        )
        (strategy_dir / "strategy.py").write_text(
            textwrap.dedent(
                f"""\
                from ohlryn.strategy import IStrategy
                from {package_name}.marker import MARKER

                class {class_name}(IStrategy):
                    marker = MARKER

                    async def calculate_indicators(self, pair, dataframe):
                        return dataframe

                    async def calculate_entry_trend(self, pair, dataframe):
                        return dataframe

                    async def calculate_exit_trend(self, pair, dataframe):
                        return dataframe
                """
            ),
            encoding="utf-8",
        )

    catalog = StrategyLoader(IStrategy).load(WorkspaceStrategySource(workspace))

    assert catalog.select("FirstNamespaceStrategy").marker == "first"
    assert catalog.select("SecondNamespaceStrategy").marker == "second"
    assert package_name not in sys.modules
    assert f"{package_name}.marker" not in sys.modules


def test_failed_namespace_package_import_is_cleaned_deterministically(
    tmp_path: Path,
) -> None:
    from ohlryn.strategy import IStrategy
    from ohlryn.strategy.loader import DiagnosticStatus, StrategyLoader, WorkspaceStrategySource

    workspace = tmp_path / "external-workspace"
    strategy_dir = workspace / "strategies" / "broken"
    package_name = "failing_directory_local_namespace_package"
    namespace_package = strategy_dir / package_name
    namespace_package.mkdir(parents=True)
    (namespace_package / "marker.py").write_text("MARKER = 'local'\n", encoding="utf-8")
    strategy_file = strategy_dir / "strategy.py"
    strategy_file.write_text(
        textwrap.dedent(
            f"""\
            from {package_name}.marker import MARKER

            raise RuntimeError("namespace import failed")
            """
        ),
        encoding="utf-8",
    )

    catalog = StrategyLoader(IStrategy).load(WorkspaceStrategySource(workspace))

    assert catalog.names == ()
    assert [
        (diagnostic.status, diagnostic.path, diagnostic.message)
        for diagnostic in catalog.diagnostics
    ] == [
        (
            DiagnosticStatus.IMPORT_ERROR,
            strategy_file,
            "RuntimeError: namespace import failed",
        ),
        (DiagnosticStatus.NO_STRATEGY, namespace_package / "marker.py", ""),
    ]
    assert package_name not in sys.modules
    assert f"{package_name}.marker" not in sys.modules


def test_symlinked_helper_module_and_package_are_cleaned_after_success(
    tmp_path: Path,
) -> None:
    from ohlryn.strategy import IStrategy
    from ohlryn.strategy.loader import StrategyLoader, WorkspaceStrategySource

    module_name = "symlinked_success_helper"
    package_name = "symlinked_success_package"
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "helper.py").write_text("MARKER = 'module'\n", encoding="utf-8")
    outside_package = outside / "package"
    outside_package.mkdir()
    (outside_package / "__init__.py").write_text(
        "from .marker import MARKER\n",
        encoding="utf-8",
    )
    (outside_package / "marker.py").write_text("MARKER = 'package'\n", encoding="utf-8")

    workspace = tmp_path / "external-workspace"
    strategy_dir = workspace / "strategies" / "nested"
    strategy_dir.mkdir(parents=True)
    (strategy_dir / f"{module_name}.py").symlink_to(outside / "helper.py")
    (strategy_dir / package_name).symlink_to(outside_package, target_is_directory=True)
    (strategy_dir / "strategy.py").write_text(
        textwrap.dedent(
            f"""\
            from ohlryn.strategy import IStrategy
            from {module_name} import MARKER as MODULE_MARKER
            from {package_name} import MARKER as PACKAGE_MARKER

            class SymlinkedHelperStrategy(IStrategy):
                markers = (MODULE_MARKER, PACKAGE_MARKER)

                async def calculate_indicators(self, pair, dataframe):
                    return dataframe

                async def calculate_entry_trend(self, pair, dataframe):
                    return dataframe

                async def calculate_exit_trend(self, pair, dataframe):
                    return dataframe
            """
        ),
        encoding="utf-8",
    )

    try:
        catalog = StrategyLoader(IStrategy).load(WorkspaceStrategySource(workspace))

        assert catalog.select("SymlinkedHelperStrategy").markers == ("module", "package")
        assert module_name not in sys.modules
        assert package_name not in sys.modules
        assert f"{package_name}.marker" not in sys.modules
    finally:
        for name in tuple(sys.modules):
            if name == module_name or name == package_name or name.startswith(f"{package_name}."):
                sys.modules.pop(name, None)


def test_symlinked_helpers_are_cleaned_after_strategy_import_failure(
    tmp_path: Path,
) -> None:
    from ohlryn.strategy import IStrategy
    from ohlryn.strategy.loader import DiagnosticStatus, StrategyLoader, WorkspaceStrategySource

    module_name = "symlinked_failure_helper"
    package_name = "symlinked_failure_package"
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "helper.py").write_text("MARKER = 'module'\n", encoding="utf-8")
    outside_package = outside / "package"
    outside_package.mkdir()
    (outside_package / "__init__.py").write_text(
        "from .marker import MARKER\n",
        encoding="utf-8",
    )
    (outside_package / "marker.py").write_text("MARKER = 'package'\n", encoding="utf-8")

    workspace = tmp_path / "external-workspace"
    strategy_dir = workspace / "strategies" / "nested"
    strategy_dir.mkdir(parents=True)
    helper_file = strategy_dir / f"{module_name}.py"
    helper_file.symlink_to(outside / "helper.py")
    (strategy_dir / package_name).symlink_to(outside_package, target_is_directory=True)
    strategy_file = strategy_dir / "strategy.py"
    strategy_file.write_text(
        textwrap.dedent(
            f"""\
            from {module_name} import MARKER as MODULE_MARKER
            from {package_name} import MARKER as PACKAGE_MARKER

            raise RuntimeError("symlink helper import failed")
            """
        ),
        encoding="utf-8",
    )

    try:
        catalog = StrategyLoader(IStrategy).load(WorkspaceStrategySource(workspace))

        assert [
            (diagnostic.status, diagnostic.path, diagnostic.message)
            for diagnostic in catalog.diagnostics
        ] == [
            (
                DiagnosticStatus.IMPORT_ERROR,
                strategy_file,
                "RuntimeError: symlink helper import failed",
            ),
            (DiagnosticStatus.NO_STRATEGY, helper_file, ""),
        ]
        assert module_name not in sys.modules
        assert package_name not in sys.modules
        assert f"{package_name}.marker" not in sys.modules
    finally:
        for name in tuple(sys.modules):
            if name == module_name or name == package_name or name.startswith(f"{package_name}."):
                sys.modules.pop(name, None)


def test_generic_split_namespace_loads_and_restores_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ohlryn.strategy import IStrategy
    from ohlryn.strategy.loader import StrategyLoader, WorkspaceStrategySource

    package_name = "split_transaction_namespace"
    outside_package = tmp_path / "outside" / package_name
    outside_package.mkdir(parents=True)
    (outside_package / "preloaded.py").write_text("MARKER = 'preloaded'\n", encoding="utf-8")
    (outside_package / "external_marker.py").write_text("MARKER = 'external'\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(outside_package.parent))
    importlib.invalidate_caches()
    preloaded_root = importlib.import_module(package_name)
    preloaded_child = importlib.import_module(f"{package_name}.preloaded")
    preloaded_snapshot = {
        name: module
        for name, module in sys.modules.items()
        if name == package_name or name.startswith(f"{package_name}.")
    }
    preloaded_root_state = dict(vars(preloaded_root))

    workspace = tmp_path / "external-workspace"
    strategy_dir = workspace / "strategies" / "nested"
    local_package = strategy_dir / package_name
    local_package.mkdir(parents=True)
    (local_package / "local_marker.py").write_text("MARKER = 'local'\n", encoding="utf-8")
    strategy_file = strategy_dir / "strategy.py"
    strategy_file.write_text(
        (
            "from ohlryn.strategy import IStrategy\n"
            f"from {package_name}.external_marker import MARKER as EXTERNAL_MARKER\n"
            f"from {package_name}.local_marker import MARKER as LOCAL_MARKER\n\n"
            "class SplitNamespaceStrategy(IStrategy):\n"
            "    markers = (LOCAL_MARKER, EXTERNAL_MARKER)\n\n"
            "    async def calculate_indicators(self, pair, dataframe):\n"
            "        return dataframe\n\n"
            "    async def calculate_entry_trend(self, pair, dataframe):\n"
            "        return dataframe\n\n"
            "    async def calculate_exit_trend(self, pair, dataframe):\n"
            "        return dataframe\n"
        ),
        encoding="utf-8",
    )

    try:
        catalog = StrategyLoader(IStrategy).load(WorkspaceStrategySource(workspace))

        assert catalog.select("SplitNamespaceStrategy").markers == ("local", "external")
        assert {
            name: module
            for name, module in sys.modules.items()
            if name == package_name or name.startswith(f"{package_name}.")
        } == preloaded_snapshot
        assert sys.modules[package_name] is preloaded_root
        assert sys.modules[f"{package_name}.preloaded"] is preloaded_child
        assert vars(preloaded_root) == preloaded_root_state
    finally:
        for name in tuple(sys.modules):
            if name == package_name or name.startswith(f"{package_name}."):
                sys.modules.pop(name, None)


def test_abstract_strategy_is_reported_as_invalid_before_selection(tmp_path: Path) -> None:
    from ohlryn.strategy import IStrategy
    from ohlryn.strategy.loader import (
        DiagnosticStatus,
        InvalidStrategyError,
        StrategyLoader,
        WorkspaceStrategySource,
    )

    workspace = tmp_path / "external-workspace"
    strategy_file = workspace / "strategies" / "abstract.py"
    strategy_file.parent.mkdir(parents=True)
    strategy_file.write_text(
        "from ohlryn.strategy import IStrategy\n\nclass AbstractStrategy(IStrategy):\n    pass\n",
        encoding="utf-8",
    )

    catalog = StrategyLoader(IStrategy).load(WorkspaceStrategySource(workspace))

    assert catalog.diagnostics[0].status is DiagnosticStatus.INVALID_STRATEGY
    assert "calculate_indicators" in catalog.diagnostics[0].message
    with pytest.raises(InvalidStrategyError, match="abstract callbacks"):
        catalog.select("AbstractStrategy")


def test_non_strategy_class_name_does_not_shadow_a_valid_strategy(tmp_path: Path) -> None:
    from ohlryn.strategy import IStrategy
    from ohlryn.strategy.loader import StrategyLoader, WorkspaceStrategySource

    workspace = tmp_path / "external-workspace"
    helper_file = workspace / "strategies" / "a_helper.py"
    helper_file.parent.mkdir(parents=True)
    helper_file.write_text("class SelectedStrategy:\n    pass\n", encoding="utf-8")
    _write_strategy(workspace / "strategies" / "selected.py", "SelectedStrategy")

    catalog = StrategyLoader(IStrategy).load(WorkspaceStrategySource(workspace))

    assert catalog.select("SelectedStrategy") is catalog.strategies["SelectedStrategy"]


def test_loader_rejects_a_non_class_base_type_immediately() -> None:
    from ohlryn.strategy.loader import StrategyLoader

    with pytest.raises(TypeError, match="base_type must be a class"):
        StrategyLoader(object())


def test_external_workspace_discovery_works_in_a_fresh_process_outside_repo(
    tmp_path: Path,
) -> None:
    repository = Path(__file__).parents[1]
    workspace = tmp_path / "external-workspace"
    _write_strategy(workspace / "strategies" / "example.py", "FreshProcessStrategy")
    runner_cwd = tmp_path / "fresh-process-cwd"
    runner_cwd.mkdir()
    script = textwrap.dedent(
        """\
        import json
        import sys
        from pathlib import Path

        from ohlryn.strategy import IStrategy, StrategyLoader, WorkspaceStrategySource

        catalog = StrategyLoader(IStrategy).load(WorkspaceStrategySource(Path(sys.argv[1])))
        selected = catalog.select("FreshProcessStrategy")
        print(json.dumps({
            "cwd": str(Path.cwd()),
            "names": catalog.names,
            "selected": selected.__name__,
        }))
        """
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(repository)

    completed = subprocess.run(
        [sys.executable, "-c", script, str(workspace)],
        cwd=runner_cwd,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )

    assert json.loads(completed.stdout) == {
        "cwd": str(runner_cwd),
        "names": ["FreshProcessStrategy"],
        "selected": "FreshProcessStrategy",
    }
