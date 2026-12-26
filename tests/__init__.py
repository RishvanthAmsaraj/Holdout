"""QuantRadar's test suite. Importing this package installs the offline network guard, from source.

Every test module below ``tests/`` imports this package first, whatever config file, conftest or plugin options
pytest was given. So the guard (``tests/_netguard.py``) is installed even if the ``qr_netguard`` pytest plugin
were dropped by a config file's ``addopts`` (Phase 1 review R5-02). It is executed from its source file, never
from cached bytecode, so a planted ``__pycache__`` file cannot stand in for it; the plugin, the conftest and the
tests all share this one module object (``sys.modules["tests._netguard"]``).

The plugin adds what this cannot: proxies dropped for the session, guarded Python subprocesses, and per-test
checks of the guard and of the ``network`` marker. CI also runs the suite in a network namespace that has only
loopback. This file is a guardrail: a human changes it.
"""

from __future__ import annotations

import sys
import types
from pathlib import Path

_GUARD = Path(__file__).resolve().with_name("_netguard.py")


def _guard_from_source() -> types.ModuleType:
    name = f"{__name__}._netguard"
    module = sys.modules.get(name)
    if module is not None and getattr(module, "__qr_source__", None) == str(_GUARD):
        return module
    module = types.ModuleType(name, "the offline network guard, executed from tests/_netguard.py")
    module.__file__ = str(_GUARD)
    module.__package__ = __name__
    module.__qr_source__ = str(_GUARD)  # type: ignore[attr-defined]
    sys.modules[name] = module
    exec(compile(_GUARD.read_bytes(), str(_GUARD), "exec"), module.__dict__)  # noqa: S102 - our own guard file
    return module


_netguard = _guard_from_source()
_netguard.install()  # idempotent: the plugin's later install() is a no-op on the same module
