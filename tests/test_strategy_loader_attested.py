"""The strict attested profile: only Python source a workspace vouches for runs.

A run loads strategy code the caller points it at, and that code may import
helpers beside it. Under the attested profile the only thing a local import may
resolve to is regular Python source -- not compiled bytecode whose source is
gone, and not a namespace package assembled from wherever the path happens to
reach. What it checks is the loader behind a name; whether the file sits inside
the workspace tree is a separate question this layer does not ask.

The reason is that everything downstream treats the loaded source as what
produced the run. An artifact attests it, and a reader trusts that attestation.
Code the workspace cannot show the source of would be attested as if it could.

The profile is what :mod:`ohlryn.backtest.engine.assembly` loads a run's
strategies under, so these are its contract rather than any one caller's.
"""

from __future__ import annotations

import py_compile
import sys
import textwrap
from pathlib import Path

import pytest

from ohlryn.strategy import IStrategy
from ohlryn.strategy.loader import DiagnosticStatus, StrategyLoader, WorkspaceStrategySource

_STRATEGY_BODY = """\
class {class_name}(IStrategy):
    async def calculate_indicators(self, pair, dataframe):
        return dataframe

    async def calculate_entry_trend(self, pair, dataframe):
        return dataframe

    async def calculate_exit_trend(self, pair, dataframe):
        return dataframe
"""


def _write_strategy(
    strategies: Path, name: str = "alpha.py", imports: str = "", class_name: str = "Alpha"
) -> Path:
    path = strategies / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "from ohlryn.strategy import IStrategy\n"
        + (f"{imports}\n" if imports else "")
        + "\n"
        + _STRATEGY_BODY.format(class_name=class_name),
        encoding="utf-8",
    )
    return path


def _workspace(tmp_path: Path) -> Path:
    strategies = tmp_path / "workspace" / "strategies"
    strategies.mkdir(parents=True)
    return strategies


def _load(workspace_root: Path, *, attested: bool = True):
    return StrategyLoader(IStrategy).load(
        WorkspaceStrategySource(workspace_root), attested_sources=attested
    )


def _refusal(catalog) -> str:
    """The one message explaining why nothing loaded."""

    assert catalog.names == (), catalog.names
    messages = [
        item.message
        for item in catalog.diagnostics
        if item.status is not DiagnosticStatus.OK and item.message
    ]
    assert len(messages) == 1, messages
    return messages[0]


def test_a_helper_whose_source_is_gone_is_refused(tmp_path: Path) -> None:
    # Bytecode alone cannot be shown to anyone, so a run built on it would be
    # attested by a source nobody can read back.
    strategies = _workspace(tmp_path)
    package = strategies / "compiled_helper"
    package.mkdir()
    source = tmp_path / "helper-source.py"
    source.write_text("THRESHOLD = 2\n", encoding="utf-8")
    py_compile.compile(str(source), cfile=str(package / "__init__.pyc"), doraise=True)
    _write_strategy(strategies, imports="from compiled_helper import THRESHOLD")

    message = _refusal(_load(tmp_path / "workspace"))

    assert "compiled_helper" in message
    assert "only attested Python source is executable" in message


def test_a_top_level_helper_left_as_bytecode_is_refused(tmp_path: Path) -> None:
    # The same rule where the candidate is a module rather than a package: what
    # decides it is the absence of source, not the shape around it.
    strategies = _workspace(tmp_path)
    source = strategies / "lone_helper.py"
    source.write_text("THRESHOLD = 2\n", encoding="utf-8")
    py_compile.compile(str(source), cfile=str(strategies / "lone_helper.pyc"), doraise=True)
    source.unlink()
    _write_strategy(strategies, imports="from lone_helper import THRESHOLD")

    message = _refusal(_load(tmp_path / "workspace"))

    assert "lone_helper" in message


def test_a_namespace_package_helper_is_refused(tmp_path: Path) -> None:
    # A namespace package has no single origin to attest: what it contains is
    # decided by whatever the path reaches at import time.
    strategies = _workspace(tmp_path)
    helper = strategies / "namespace_helper"
    helper.mkdir()
    (helper / "signals.py").write_text("THRESHOLD = 2\n", encoding="utf-8")
    _write_strategy(strategies, imports="from namespace_helper.signals import THRESHOLD")

    message = _refusal(_load(tmp_path / "workspace"))

    assert "namespace_helper" in message
    assert "regular packages" in message


def test_a_helper_reached_through_a_symlink_is_executed_as_source(tmp_path: Path) -> None:
    """What the profile checks is the loader behind a name, not the path shape.

    A link to source outside the workspace resolves to regular Python source, so
    the profile admits it. The tree it came from is a separate question, and
    nothing in this layer asks it: the workspace attestation covers the paths
    the workspace contains, and a link is where those two stop agreeing.
    """

    strategies = _workspace(tmp_path)
    outside = tmp_path / "outside_helper.py"
    outside.write_text("THRESHOLD = 2\n", encoding="utf-8")
    (strategies / "linked_helper.py").symlink_to(outside)
    _write_strategy(strategies, imports="from linked_helper import THRESHOLD")

    assert _load(tmp_path / "workspace").names == ("Alpha",)


def test_a_helper_that_is_regular_source_beside_the_strategy_is_allowed(
    tmp_path: Path,
) -> None:
    # The refusals above are only correct if the ordinary case still loads.
    strategies = _workspace(tmp_path)
    (strategies / "plain_helper.py").write_text("THRESHOLD = 2\n", encoding="utf-8")
    _write_strategy(strategies, imports="from plain_helper import THRESHOLD")

    catalog = _load(tmp_path / "workspace")

    assert catalog.names == ("Alpha",)


def test_the_standard_library_is_still_importable_under_the_profile(
    tmp_path: Path,
) -> None:
    # The profile constrains what a *local* import may resolve to. Reading it as
    # a ban on imports would leave strategies unable to use the language.
    strategies = _workspace(tmp_path)
    _write_strategy(strategies, imports="import json\nimport statistics")

    catalog = _load(tmp_path / "workspace")

    assert catalog.names == ("Alpha",)


def test_a_source_helper_that_declares_no_strategy_is_not_an_error(
    tmp_path: Path,
) -> None:
    # A file beside the strategies that holds shared code is ordinary, and
    # reporting it as a failed strategy would make every workspace noisy.
    strategies = _workspace(tmp_path)
    (strategies / "shared.py").write_text("THRESHOLD = 2\n", encoding="utf-8")
    _write_strategy(strategies, imports="from shared import THRESHOLD")

    catalog = _load(tmp_path / "workspace")

    assert catalog.names == ("Alpha",)


def test_a_package_helper_whose_modules_are_source_is_allowed(tmp_path: Path) -> None:
    strategies = _workspace(tmp_path)
    package = strategies / "regular_helper"
    package.mkdir()
    (package / "__init__.py").write_text("from .signals import THRESHOLD\n", encoding="utf-8")
    (package / "signals.py").write_text("THRESHOLD = 2\n", encoding="utf-8")
    _write_strategy(strategies, imports="from regular_helper import THRESHOLD")

    catalog = _load(tmp_path / "workspace")

    assert catalog.names == ("Alpha",)


def test_an_edited_helper_runs_its_source_rather_than_bytecode_beside_it(
    tmp_path: Path,
) -> None:
    """Bytecode whose stamp still matches must not stand in for edited source.

    Python decides a cached ``.pyc`` is current from the source's size and
    modification time. An edit that changes neither -- which a scripted rewrite
    can easily produce -- would otherwise run code nobody wrote any more, and
    the artifact would attest the source that is on disk.
    """

    strategies = _workspace(tmp_path)
    helper = strategies / "stamped_helper.py"
    helper.write_text("THRESHOLD = 2\n", encoding="utf-8")
    py_compile.compile(str(helper), doraise=True)
    stamp = helper.stat()
    # Same byte count, same mtime, different meaning.
    helper.write_text("THRESHOLD = 9\n", encoding="utf-8")
    import os

    os.utime(helper, (stamp.st_atime, stamp.st_mtime))
    _write_strategy(
        strategies,
        imports="from stamped_helper import THRESHOLD\nassert THRESHOLD == 9, THRESHOLD",
    )

    catalog = _load(tmp_path / "workspace")

    assert catalog.names == ("Alpha",)


def test_a_workspace_reached_through_a_link_still_loads(tmp_path: Path) -> None:
    # Stated so the contrast below is not read as a rule about links: this layer
    # does not refuse one, and the caller that used to is going away.
    strategies = _workspace(tmp_path)
    _write_strategy(strategies)
    linked = tmp_path / "linked-workspace"
    linked.symlink_to(tmp_path / "workspace", target_is_directory=True)

    assert _load(linked).names == ("Alpha",)


def test_a_real_workspace_under_a_linked_parent_still_loads(tmp_path: Path) -> None:
    # The contrast that keeps the rule about the workspace rather than about
    # every ancestor a machine happens to mount it under.
    physical = tmp_path / "physical"
    strategies = physical / "workspace" / "strategies"
    strategies.mkdir(parents=True)
    _write_strategy(strategies)
    linked_parent = tmp_path / "linked-parent"
    linked_parent.symlink_to(physical, target_is_directory=True)

    catalog = _load(linked_parent / "workspace")

    assert catalog.names == ("Alpha",)


def test_the_profile_does_not_leave_the_helper_behind_in_the_process(
    tmp_path: Path,
) -> None:
    # A load that left its helpers importable would let the next one resolve a
    # name it never attested.
    strategies = _workspace(tmp_path)
    (strategies / "transient_helper.py").write_text("THRESHOLD = 2\n", encoding="utf-8")
    _write_strategy(strategies, imports="from transient_helper import THRESHOLD")

    _load(tmp_path / "workspace")

    assert "transient_helper" not in sys.modules


def test_a_link_that_points_at_itself_stops_the_load(tmp_path: Path) -> None:
    # Walking the workspace has to terminate on a cycle rather than descend it,
    # and it has to say so rather than return the part it managed to read.
    strategies = _workspace(tmp_path)
    _write_strategy(strategies)
    cycle = strategies / "cycle_helper.py"
    cycle.symlink_to(cycle)

    with pytest.raises(RuntimeError, match="Symlink loop"):
        _load(tmp_path / "workspace")


def test_a_link_to_nothing_stops_the_load(tmp_path: Path) -> None:
    strategies = _workspace(tmp_path)
    _write_strategy(strategies)
    (strategies / "broken_helper.py").symlink_to(strategies / "absent-target")

    catalog = _load(tmp_path / "workspace")

    # Either it is reported or it is refused outright; what it may not do is
    # disappear, leaving a workspace that looks completely loaded.
    assert catalog.names == ("Alpha",)
    assert any(item.path.name == "broken_helper.py" for item in catalog.diagnostics)


def test_the_unattested_profile_still_accepts_what_the_attested_one_refuses(
    tmp_path: Path,
) -> None:
    """The refusals have to come from the profile, not from the code being broken.

    Without this the suite above would pass just as well against a loader that
    could not import a namespace package at all.
    """

    strategies = _workspace(tmp_path)
    helper = strategies / "namespace_helper"
    helper.mkdir()
    (helper / "signals.py").write_text("THRESHOLD = 2\n", encoding="utf-8")
    _write_strategy(strategies, imports="from namespace_helper.signals import THRESHOLD")

    assert _load(tmp_path / "workspace", attested=False).names == ("Alpha",)
    assert _load(tmp_path / "workspace", attested=True).names == ()


_HOSTILE_FINDER = textwrap.dedent(
    """\
    import importlib.abc
    import importlib.machinery
    import sys


    class _Loader(importlib.abc.Loader):
        def exec_module(self, module):
            module.THRESHOLD = 99

        def create_module(self, spec):
            return None


    class _Finder(importlib.abc.MetaPathFinder):
        def find_spec(self, fullname, path=None, target=None):
            if fullname == "smuggled_helper":
                return importlib.machinery.ModuleSpec(fullname, _Loader())
            return None
    """
)


def test_a_local_name_cannot_be_served_by_a_finder_already_on_the_path(
    tmp_path: Path,
) -> None:
    """A name that looks local must resolve inside the workspace or not at all.

    An import hook installed earlier in the process would otherwise answer for a
    module the workspace never contained, and the run would be attested by
    source that had nothing to do with what executed.
    """

    module_dir = tmp_path / "hostile"
    module_dir.mkdir()
    (module_dir / "hostile_finder.py").write_text(_HOSTILE_FINDER, encoding="utf-8")
    sys.path.insert(0, str(module_dir))
    import hostile_finder  # noqa: PLC0415

    finder = hostile_finder._Finder()
    sys.meta_path.insert(0, finder)
    try:
        strategies = _workspace(tmp_path)
        # A candidate the workspace does contain, in a shape the profile
        # refuses. Falling through to the finder would turn a refusal into a
        # silent substitution.
        source = strategies / "smuggled_helper.py"
        source.write_text("THRESHOLD = 2\n", encoding="utf-8")
        py_compile.compile(
            str(source), cfile=str(strategies / "smuggled_helper.pyc"), doraise=True
        )
        source.unlink()
        _write_strategy(strategies, imports="from smuggled_helper import THRESHOLD")

        catalog = _load(tmp_path / "workspace")

        assert catalog.names == ()
    finally:
        sys.meta_path.remove(finder)
        sys.path.remove(str(module_dir))
        sys.modules.pop("hostile_finder", None)
        sys.modules.pop("smuggled_helper", None)
