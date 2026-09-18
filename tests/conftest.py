"""Suite-wide safety rails.

Nothing here configures pytest itself -- `pyproject.toml` owns that. What lives
here is state a test could otherwise reach *outside* the repository.
"""

from __future__ import annotations

import pytest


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
