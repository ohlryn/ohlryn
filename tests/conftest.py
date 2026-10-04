"""Suite-wide safety rails.

Nothing here configures pytest itself -- `pyproject.toml` owns that. What lives
here is state a test could otherwise reach *outside* the repository.
"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _ohlryn_root_stays_out_of_the_real_home(tmp_path_factory, monkeypatch) -> None:
    """Keep machine-owned caches and deploy records inside the test run."""

    from ohlryn.application.root import OHLRYN_ROOT_ENV

    monkeypatch.setenv(OHLRYN_ROOT_ENV, str(tmp_path_factory.mktemp("ohlryn-root")))


#: What `git rev-parse --local-env-vars` names: the variables that point git at
#: one particular repository.
_GIT_REPOSITORY_ENV = (
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_CONFIG",
    "GIT_CONFIG_COUNT",
    "GIT_CONFIG_PARAMETERS",
    "GIT_DIR",
    "GIT_GRAFT_FILE",
    "GIT_IMPLICIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_NO_REPLACE_OBJECTS",
    "GIT_OBJECT_DIRECTORY",
    "GIT_PREFIX",
    "GIT_REPLACE_REF_BASE",
    "GIT_SHALLOW_FILE",
    "GIT_WORK_TREE",
)


@pytest.fixture(autouse=True)
def _git_finds_the_test_repository_not_the_caller(monkeypatch) -> None:
    """Let a test's own `git init` repository be the one git operates on.

    A git hook runs the suite with these set to the checkout being pushed, and
    every git call a test makes in its temporary repository would then act on
    that checkout instead -- the pre-push hook failed exactly so.
    """

    for name in _GIT_REPOSITORY_ENV:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def _account_locks_stay_out_of_the_real_home(tmp_path_factory, monkeypatch) -> None:
    """Keep every account lock inside the test's own temporary tree.

    `ohlryn.application.accounts` derives its path from the account alone, on
    purpose: a lock two documents could point at different places cannot stop
    two documents from colliding. The cost of that is a default under the
    operator's home, which a test must never write to -- and must never be able
    to *block*, since a suite holding a real account's lock would refuse a live
    run happening on the same machine.

    Autouse rather than opt-in: the danger is a test that forgets, and forgetting
    is silent until the day it is not.
    """

    import ohlryn.application.accounts as accounts

    root = tmp_path_factory.mktemp("account-locks")
    # The environment variable, not just the module constant: a test that starts
    # the CLI in a real subprocess -- and this suite does -- carries its
    # environment across and cannot carry a monkeypatched attribute.
    monkeypatch.setenv(accounts.ACCOUNT_LOCK_ROOT_ENV, str(root))
    monkeypatch.setattr(accounts, "DEFAULT_ACCOUNT_LOCK_ROOT", root)


@pytest.fixture(autouse=True)
def _deployment_tools_come_from_this_environment(monkeypatch) -> None:
    """Resolve `uv` to the one this environment's test extra pins.

    The capsule builder and the host materializer refuse any uv but the release
    a deploy pins, and the deployment tests drive real uv through `PATH`. The
    operator's own uv is whatever they last installed, so the suite would pass
    or fail by machine. Putting this interpreter's `bin` first makes the
    pinned one answer however pytest was started -- `uv run` does this already,
    a bare `.venv/bin/python -m pytest` does not.
    """

    import os
    import sys
    from pathlib import Path

    tools = str(Path(sys.executable).parent)
    monkeypatch.setenv("PATH", os.pathsep.join([tools, os.environ.get("PATH", "")]))


@pytest.fixture(autouse=True)
def _fresh_request_budgets(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each test starts with the venue budgets unspent and unpaced.

    They are process-wide on purpose, so calls from earlier tests would
    otherwise count against later ones -- and the funding budget's spacing
    would put a real second and a half between a test's mocked requests.
    """

    from collections import deque

    from ohlryn.acquisition.binance._series import FUNDING_RATE_BUDGET
    from ohlryn.acquisition.bybit import BYBIT_BUDGET

    for budget in (FUNDING_RATE_BUDGET, BYBIT_BUDGET):
        monkeypatch.setattr(budget, "_calls", deque())
        monkeypatch.setattr(budget, "spacing", 0.0)


_INDEX_HOST = ("pypi.org", 443)
_index_reachable: bool | None = None


def _can_reach_the_index() -> bool:
    """Once per session: whether the public package index answers at all."""

    global _index_reachable
    if _index_reachable is None:
        import os
        import socket

        if os.environ.get("UV_OFFLINE", "").lower() in {"1", "true", "yes"}:
            _index_reachable = False
        else:
            try:
                socket.create_connection(_INDEX_HOST, timeout=3).close()
                _index_reachable = True
            except OSError:
                _index_reachable = False
    return _index_reachable


def pytest_runtest_setup(item: pytest.Item) -> None:
    if item.get_closest_marker("network") and not _can_reach_the_index():
        pytest.skip("needs the public package index (pypi.org), which cannot be reached")


@pytest.fixture
def demo_credentials(monkeypatch) -> None:
    """The demo venue credentials the shared bot documents name (`_bot_configs`)."""

    monkeypatch.setenv("OHLRYN_DEMO_API_KEY", "demo-key")
    monkeypatch.setenv("OHLRYN_DEMO_SECRET_KEY", "demo-secret")
