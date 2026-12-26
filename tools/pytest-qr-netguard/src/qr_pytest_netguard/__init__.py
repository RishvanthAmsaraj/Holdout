"""QuantRadar's offline test harness as a pytest plugin (dev-only, never published).

pytest loads this module through its ``pytest11`` entry point (``qr_netguard``) for every run in the project's
environment, whatever the rootdir, the config file or ``confcutdir``. So a config file dropped below
``tests/``, which makes pytest skip ``tests/conftest.py``, cannot switch the network guard off (Phase 1
review R4-02). Only ``-p no:qr_netguard``, ``--disable-plugin-autoload`` or ``PYTEST_DISABLE_PLUGIN_AUTOLOAD``
drop it: the Bash hook refuses those, and ``tests/conftest.py`` refuses to run without the plugin.

At ``pytest_configure`` it installs ``tests/_netguard.py`` from the checkout it was installed from (an editable
install, so this file lives in that checkout), removes proxy variables for the session, and puts a
``sitecustomize`` on ``PYTHONPATH`` so that Python subprocesses started by tests are guarded too. Only tests
marked ``network`` and run with ``QR_ALLOW_NETWORK=1`` may reach the internet. Right before every test call it
checks that the guard is still installed and that its allowance is the one the marker gives, so a fixture or
conftest that removes or widens it fails the test instead of passing silently.

This is the in-process layer. It stops accidents, not deliberate code: a test can always reach the original
socket functions. CI also runs the suite in a network namespace that has only loopback.
"""

from __future__ import annotations

import importlib
import os
import shutil
import sys
import tempfile
from collections.abc import Generator, Iterator
from pathlib import Path
from types import ModuleType

import pytest

PLUGIN_NAME = "qr_netguard"
PROXY_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")
SITECUSTOMIZE = """\
import os
if os.environ.get("QR_TEST_OFFLINE") == "1":
    import _qr_netguard
    _qr_netguard.install()
"""

_saved_env: dict[str, str | None] = {}
_sitedirs: list[Path] = []
_loaded: list[ModuleType] = []


def checkout() -> Path:
    """The QuantRadar checkout this plugin was installed from (the first parent holding tests/_netguard.py)."""
    for parent in Path(__file__).resolve().parents:
        if (parent / "tests" / "_netguard.py").is_file() and (parent / "pyproject.toml").is_file():
            return parent
    raise pytest.UsageError(
        f"{PLUGIN_NAME}: no tests/_netguard.py above {__file__}; install the plugin editable from the "
        "QuantRadar checkout (`uv sync` does)"
    )


def netguard() -> ModuleType:
    """``tests._netguard`` of the checkout, imported once under its package name, so the conftest, the tests
    and this plugin share one module (one ``OfflineError`` class, one allowance)."""
    if not _loaded:
        root = checkout()
        if str(root) not in sys.path:
            sys.path.insert(0, str(root))
        module = importlib.import_module("tests._netguard")
        if Path(module.__file__ or "").resolve() != root / "tests" / "_netguard.py":
            raise pytest.UsageError(f"{PLUGIN_NAME}: `tests._netguard` resolved to {module.__file__}, not {root}")
        _loaded.append(module)
    return _loaded[0]


def network_allowed(item: pytest.Item) -> bool:
    return item.get_closest_marker("network") is not None and os.environ.get("QR_ALLOW_NETWORK") == "1"


def _set_env(name: str, value: str | None) -> None:
    _saved_env.setdefault(name, os.environ.get(name))
    if value is None:
        os.environ.pop(name, None)
    else:
        os.environ[name] = value


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config: pytest.Config) -> None:
    guard = netguard()
    guard.install()
    for var in PROXY_VARS:  # a proxy would tunnel past the loopback rule
        _set_env(var, None)
    site = Path(tempfile.mkdtemp(prefix="qr-offline-site-"))
    shutil.copyfile(guard.__file__ or "", site / "_qr_netguard.py")
    (site / "sitecustomize.py").write_text(SITECUSTOMIZE)
    _sitedirs.append(site)
    _set_env("PYTHONPATH", os.pathsep.join(p for p in (str(site), os.environ.get("PYTHONPATH", "")) if p))
    _set_env("QR_TEST_OFFLINE", "1")


@pytest.hookimpl(trylast=True)
def pytest_unconfigure(config: pytest.Config) -> None:
    if _loaded:
        _loaded[0].uninstall()
    for name, value in _saved_env.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value
    _saved_env.clear()
    for site in _sitedirs:
        shutil.rmtree(site, ignore_errors=True)
    _sitedirs.clear()


@pytest.fixture(autouse=True)
def _network_opt_in(request: pytest.FixtureRequest) -> Iterator[None]:
    guard = netguard()
    guard.allow(isinstance(request.node, pytest.Item) and network_allowed(request.node))
    try:
        yield
    finally:
        guard.allow(False)


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_call(item: pytest.Item) -> Generator[None, object, object]:
    guard = netguard()
    state = getattr(guard, "_state", {})
    if not guard.installed() or state.get("allowed", False) != network_allowed(item):
        raise RuntimeError(f"{PLUGIN_NAME}: the offline test guard was removed or widened before {item.nodeid} ran")
    return (yield)
