"""Host flag simulation for tests with external effects already stubbed."""
from types import ModuleType, SimpleNamespace

import pytest


def simulate_linux(monkeypatch: pytest.MonkeyPatch, module: ModuleType) -> None:
    # Copy the module-local sys binding; never mutate interpreter-wide sys.platform.
    # This does not qualify a real platform or grant a real launch authorization.
    monkeypatch.setattr(module, 'sys', SimpleNamespace(**{**vars(module.sys), 'platform': 'linux'}))
