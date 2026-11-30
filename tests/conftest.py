import os
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".github", "scripts"))
import ghcli  # noqa: E402


@pytest.fixture(autouse=True)
def sleeps(monkeypatch):
    """Retry waits never really wait in tests; each requested wait is recorded instead."""
    waited = []
    monkeypatch.setattr(time, "sleep", waited.append)
    return waited


@pytest.fixture(autouse=True)
def fresh_ghcli():
    """Failures and give-ups noted by one test never reach the next."""
    ghcli.reset()
    yield
    ghcli.reset()
