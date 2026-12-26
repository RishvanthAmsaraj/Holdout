"""Block every non-loopback network operation (stdlib only).

Installed by ``tests/conftest.py`` at ``pytest_configure`` (so it covers collection and fixtures of every
scope, not just test bodies) and copied into a ``sitecustomize`` on ``PYTHONPATH`` so that Python
subprocesses started by tests are guarded too. TCP connect, UDP sendto/sendmsg and every resolver entry
point are patched, ``_socket.socket`` is pointed at the guarded class, and curl_cffi (libcurl, which yfinance
uses and which never touches Python's socket module) is refused at its session level, patched lazily when it
is imported. Only loopback addresses and ``localhost`` pass.

This is the in-process layer. C clients other than curl_cffi, non-Python subprocesses and interpreters
started with ``-I``/``-E``/``-S`` bypass it, so CI also runs the tests in a network namespace that has only
loopback (``.github/workflows/ci.yml``).
"""

from __future__ import annotations

import _socket
import importlib.abc
import importlib.machinery
import inspect
import ipaddress
import socket
import sys
from typing import Any
from urllib.parse import urlsplit

LOOPBACK_NAMES = frozenset({"localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"})
_INET = (socket.AF_INET, socket.AF_INET6)
_orig: dict[str, Any] = {}
_state = {"allowed": False}


class OfflineError(RuntimeError):
    """Raised when a test tries to reach a non-loopback host."""


def is_loopback(host: Any) -> bool:
    if host is None:
        return True
    if isinstance(host, bytes):
        host = host.decode(errors="replace")
    host = str(host)
    if host in LOOPBACK_NAMES:
        return True
    try:
        return ipaddress.ip_address(host.split("%")[0]).is_loopback
    except ValueError:
        return False


def _check(address: Any, what: str) -> None:
    if _state["allowed"]:
        return
    if isinstance(address, tuple) and address and not is_loopback(address[0]):
        raise OfflineError(f"network access blocked in tests ({what}): {address!r}")


def _guarded_connect(self: socket.socket, address: Any) -> Any:
    if self.family in _INET:
        _check(address, "connect")
    return _orig["connect"](self, address)


def _guarded_connect_ex(self: socket.socket, address: Any) -> Any:
    if self.family in _INET:
        _check(address, "connect_ex")
    return _orig["connect_ex"](self, address)


def _guarded_sendto(self: socket.socket, data: Any, *args: Any) -> Any:
    if self.family in _INET and args:
        _check(args[-1], "sendto")
    return _orig["sendto"](self, data, *args)


def _guarded_sendmsg(self: socket.socket, buffers: Any, ancdata: Any = (), flags: int = 0, address: Any = None) -> Any:
    if self.family in _INET and address is not None:
        _check(address, "sendmsg")
    if address is None:
        return _orig["sendmsg"](self, buffers, ancdata, flags)
    return _orig["sendmsg"](self, buffers, ancdata, flags, address)


def _resolver(name: str) -> Any:
    def guarded(host: Any, *args: Any, **kwargs: Any) -> Any:
        target = host[0] if isinstance(host, tuple) and host else host  # getnameinfo takes a sockaddr
        if not _state["allowed"] and not is_loopback(target):
            raise OfflineError(f"DNS lookup blocked in tests ({name}): {host!r}")
        return _orig[name](host, *args, **kwargs)

    guarded.__name__ = f"_guarded_{name}"
    return guarded


_SOCKET_METHODS = {
    "connect": _guarded_connect,
    "connect_ex": _guarded_connect_ex,
    "sendto": _guarded_sendto,
    "sendmsg": _guarded_sendmsg,
}
_RESOLVERS = ("getaddrinfo", "gethostbyname", "gethostbyname_ex", "gethostbyaddr", "getnameinfo")


def _raw_guard(name: str) -> Any:
    """A method for a subclass of the C ``_socket.socket``: check, then call the C implementation."""

    def method(self: Any, *args: Any) -> Any:
        if self.family in _INET:
            target = args[-1] if name in ("sendto", "sendmsg") else args[0] if args else None
            if name in ("sendto", "sendmsg") and len(args) < 2:
                target = None
            if target is not None:
                _check(target, f"_socket.{name}")
        return getattr(_orig["_socket.socket"], name)(self, *args)

    method.__name__ = name
    return method


# Subclassing (not replacing with socket.socket) matters: socket.py calls `_socket.socket.__init__` by name.
_RAW_METHODS = {name: _raw_guard(name) for name in ("connect", "connect_ex", "sendto", "sendmsg")}
_CURL_MODULE = "curl_cffi.requests.session"


def _check_url(url: Any) -> None:
    if _state["allowed"]:
        return
    host = urlsplit(str(url)).hostname
    if not is_loopback(host):
        raise OfflineError(f"network access blocked in tests (curl_cffi): {url!r}")


def _patch_curl(module: Any) -> None:
    for cls_name in ("Session", "AsyncSession"):
        cls = getattr(module, cls_name, None)
        original = getattr(cls, "request", None)
        if cls is None or original is None or getattr(original, "_qr_guarded", False):
            continue
        if inspect.iscoroutinefunction(original):

            async def guarded_async(self: Any, method: Any, url: Any, *a: Any, _o: Any = original, **kw: Any) -> Any:
                _check_url(url)
                return await _o(self, method, url, *a, **kw)

            guarded: Any = guarded_async
        else:

            def guarded_sync(self: Any, method: Any, url: Any, *a: Any, _o: Any = original, **kw: Any) -> Any:
                _check_url(url)
                return _o(self, method, url, *a, **kw)

            guarded = guarded_sync
        guarded._qr_guarded = True
        _orig[f"curl:{cls_name}"] = (cls, original)
        cls.request = guarded


class _PatchCurlOnImport(importlib.abc.MetaPathFinder):
    """Patch curl_cffi's sessions the moment they are imported (importing it eagerly would slow every
    guarded subprocess)."""

    def find_spec(self, name: str, path: Any, target: Any = None) -> Any:
        if name != _CURL_MODULE:
            return None
        for finder in sys.meta_path:
            if finder is self or not hasattr(finder, "find_spec"):
                continue
            spec = finder.find_spec(name, path, target)
            if spec is not None and spec.loader is not None and hasattr(spec.loader, "exec_module"):
                real_exec = spec.loader.exec_module

                def exec_module(module: Any, _real: Any = real_exec) -> None:
                    _real(module)
                    _patch_curl(module)

                spec.loader.exec_module = exec_module
                return spec
        return None


_FINDER = _PatchCurlOnImport()


def install() -> None:
    if _orig:
        return
    for name, fn in _SOCKET_METHODS.items():
        _orig[name] = getattr(socket.socket, name)
        setattr(socket.socket, name, fn)
    for name in _RESOLVERS:
        _orig[name] = getattr(socket, name)
        setattr(socket, name, _resolver(name))
    raw = _socket.socket
    _orig["_socket.socket"] = raw
    _socket.socket = type("GuardedRawSocket", (raw,), dict(_RAW_METHODS))  # type: ignore[misc]
    if _CURL_MODULE in sys.modules:
        _patch_curl(sys.modules[_CURL_MODULE])
    else:
        sys.meta_path.insert(0, _FINDER)


def uninstall() -> None:
    for name in _SOCKET_METHODS:
        if name in _orig:
            setattr(socket.socket, name, _orig.pop(name))
    for name in _RESOLVERS:
        if name in _orig:
            setattr(socket, name, _orig.pop(name))
    if "_socket.socket" in _orig:
        _socket.socket = _orig.pop("_socket.socket")  # type: ignore[misc]
    for key in [k for k in _orig if k.startswith("curl:")]:
        cls, original = _orig.pop(key)
        cls.request = original
    if _FINDER in sys.meta_path:
        sys.meta_path.remove(_FINDER)


def installed() -> bool:
    return getattr(socket.socket.connect, "__name__", "") == "_guarded_connect"


def allow(flag: bool) -> None:
    _state["allowed"] = flag
