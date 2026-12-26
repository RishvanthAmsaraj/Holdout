"""Which code a strategy class is: a hash of the source that was loaded, and a refusal when the code that runs is not
what that source says (SPEC 4.3, *Identity*).

``code_fingerprint(cls)`` hashes the source of every module the class's code can reach (its class hierarchy's
modules, what they import from ``quantradar``, their own package and packages installed editable) and the versions of
the other libraries they import. It also walks what the class runs: every function, and every name those read from a
module in scope, must be what the source compiles to and binds. Anything patched, swapped, reloaded or without a
source makes the class unverifiable, and ``refusal`` says what it was.

Each module's source is read once per loaded identity, as the class is defined (``observe_loaded``), so a file replaced
under a running process changes nothing here until it is imported again.
"""

from __future__ import annotations

import ast
import collections
import functools
import hashlib
import importlib.machinery
import importlib.metadata
import importlib.util
import inspect
import itertools
import json
import marshal
import math
import secrets
import site
import sys
import sysconfig
import threading
import types
import weakref
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True, eq=False)
class _Snap:
    """A module's source as first read for one loaded identity of it (its import spec), or, for a module not
    imported yet, for one state of its file. ``text`` is None when the module has no Python source (a compiled
    extension, a sourceless ``.pyc``, a frozen module)."""

    seq: int
    text: str | None
    digest: str | None
    is_package: bool
    origin: str | None
    holder: object  # what keys it (the spec, the module or the file's stat), kept alive so its id is not reused


@dataclass(frozen=True)
class _Bound:
    """How a module's (or a class body's) source binds one name at its top level (R3r6-03): ``def``, ``class``,
    ``import`` (value: the module and the attribute, or None), ``literal`` (value: what ``ast.literal_eval``
    gives), ``alias`` (value: the other name) or ``computed`` (anything else: a call, a conditional or repeated
    binding, a name the source itself changes later), which is not compared."""

    kind: str
    value: Any = None
    defaults: tuple[Any, ...] = ()  # def: each positional default as a literal, or _UNKNOWN
    kwdefaults: tuple[tuple[str, Any], ...] = ()
    decorated: bool = False


_UNKNOWN = object()  # a default the source does not give as a literal
_MISSING = object()
_COMPUTED = _Bound("computed")


class _Refused(Exception):
    """Raised inside the identity walk with the reason a class's code cannot be verified."""


_SNAPS: dict[tuple[str, object], _Snap] = {}
_HISTORY: dict[str, list[_Snap]] = {}  # every snapshot of a module, oldest first
_IMPORTS: dict[int, frozenset[str]] = {}  # by id of the snapshot (snapshots are never dropped)
_CLASSES: dict[int, frozenset[str]] = {}  # the class names each snapshot's source defines
_SEEN: dict[str, int] = {}  # name -> id of the identity last read (a fast path for observe_loaded)
_SKIP: dict[str, int] = {}  # name -> id of an identity found not observable (installed or standard library)
_COMPILED: dict[int, dict[str, list[types.CodeType]]] = {}  # by id of the snapshot: its code objects by qualname
_BYTECODE_OK: dict[int, bool] = {}  # by id of the snapshot: does the bytecode it was loaded from match it (N2)?
_PYC: dict[int, bytes] = {}  # by id of the snapshot: the cached bytecode as it was when the snapshot was taken
_BINDINGS: dict[tuple[int, str], dict[str, _Bound]] = {}  # by (id of snapshot, class qualname or ""): what binds
_SEQ = itertools.count(1)
_LOCK = threading.RLock()
_GENERATION = [0]  # snapshots made so far: a cached fingerprint is good until another is made
# a cached fingerprint, with what it was computed against: the snapshot generation, what the walk read (the
# modules in scope, the module bindings and the classes it reached) and their state then (a reload, a
# monkeypatch, a changed default or a mutated literal changes it, R3r5-03/04, R3r6-03)
_FINGERPRINTS: weakref.WeakKeyDictionary[type, tuple[int, str, tuple[Any, ...], tuple[Any, ...]]] = (
    weakref.WeakKeyDictionary()
)
_REASONS: weakref.WeakKeyDictionary[type, str] = weakref.WeakKeyDictionary()  # why a class is unverifiable
COMPUTED_IMPORT = "<computed import>"  # an import_module/__import__ whose module name is not a constant


def _read(origin: str | None) -> str | None:
    if not origin or not origin.endswith(".py"):
        return None
    try:
        return Path(origin).read_text(encoding="utf-8").replace("\r\n", "\n")
    except (OSError, UnicodeDecodeError):
        return None


def _new_snap(name: str, key: tuple[str, object], origin: str | None, is_package: bool, holder: object) -> _Snap:
    text = "" if origin is None and is_package else _read(origin)  # a namespace package has no code at all
    with _LOCK:
        known = _SNAPS.get(key)
        if known is not None and known.holder is holder:
            return known
        digest = None if text is None else hashlib.sha256(text.encode()).hexdigest()
        snap = _Snap(next(_SEQ), text, digest, is_package, origin, holder)
        _SNAPS[key] = snap
        _HISTORY.setdefault(name, []).append(snap)
        _GENERATION[0] += 1
        return snap


def _snapshot(name: str) -> _Snap | None:
    """The source of the module ``name`` as it is loaded now: read once per loaded identity (a reload makes a
    new one), so an edit to the file after the import is not taken for the code that runs (R3r4-05). A module
    that is not imported yet is read from its file (keyed by the file's state). None when ``name`` names no
    module (``from x import y`` where ``y`` is an attribute)."""
    module = sys.modules.get(name)
    if module is not None:
        spec = getattr(module, "__spec__", None)
        holder: object = spec if spec is not None else module  # a script's __main__ has no spec
        with _LOCK:
            known = _SNAPS.get((name, id(holder)))
            if known is not None and known.holder is holder:
                return known
        if spec is not None:
            origin = spec.origin if spec.has_location else None
            is_package = spec.submodule_search_locations is not None
        else:
            origin, is_package = getattr(module, "__file__", None), hasattr(module, "__path__")
        if origin is None and not is_package and spec is not None and spec.origin in ("built-in", "frozen"):
            origin = spec.origin  # no source: _read gives None
        snap = _new_snap(name, (name, id(holder)), origin, is_package, holder)
        _SEEN[name] = id(holder)
        _keep_bytecode(snap, spec)
        return snap
    try:
        found = importlib.util.find_spec(name)
    except (ImportError, ValueError):
        return None
    if found is None:
        return None
    origin = found.origin if found.has_location else None
    is_package = found.submodule_search_locations is not None
    try:
        stat = Path(origin).stat() if origin else None
    except OSError:
        stat = None
    state = ("file", origin, stat.st_mtime_ns if stat else None, stat.st_size if stat else None)
    return _new_snap(name, (name, state), origin, is_package, state)


def _keep_bytecode(snap: _Snap, spec: object) -> None:
    """Keep the cached bytecode of a module the standard source loader imported, as it is now: another process
    that imports an edited file rewrites it, and the module running here was loaded from this one (R3r6-06)."""
    cached = getattr(spec, "cached", None)
    if type(getattr(spec, "loader", None)) is not importlib.machinery.SourceFileLoader or not isinstance(cached, str):
        return
    with _LOCK:
        if id(snap) in _PYC:
            return
    try:
        data = Path(cached).read_bytes()
    except OSError:
        return
    with _LOCK:
        _PYC.setdefault(id(snap), data)


def _observable(module: object) -> bool:
    """A loaded module whose source could be part of a strategy's code: anything loaded from a ``.py`` file
    outside the standard library and the installed distributions (quantradar's own, a plugin's, a helper
    package on ``sys.path``)."""
    origin = getattr(getattr(module, "__spec__", None), "origin", None) or getattr(module, "__file__", None)
    if not isinstance(origin, str) or not origin.endswith(".py"):
        return False
    return not any(origin.startswith(prefix) for prefix in _installed_prefixes())


@functools.cache
def _installed_prefixes() -> tuple[str, ...]:
    paths = sysconfig.get_paths()
    dirs = {paths.get(k) for k in ("stdlib", "platstdlib", "purelib", "platlib")}
    dirs.update(site.getsitepackages() if hasattr(site, "getsitepackages") else [])
    dirs.add(site.getusersitepackages() if hasattr(site, "getusersitepackages") else None)
    return tuple(str(Path(d)) + "/" for d in dirs if d)


def observe_loaded(tops: Iterable[str] = ()) -> int:
    """Read the source of every observable module loaded right now (and of every loaded module of the
    packages ``tops``, wherever installed), for the identity it is loaded with, and return a sequence number
    later than all of them. ``BaseStrategy.__init_subclass__`` calls this as a strategy class is defined,
    which is while its module (and the helpers it imported) are being imported: the files are read as they are
    run, not later, when they may have been replaced (R3r4-05)."""
    wanted = set(tops)
    for name, module in list(sys.modules.items()):
        spec = getattr(module, "__spec__", None)
        ident = id(spec if spec is not None else module)
        if _SEEN.get(name) == ident:  # read already, for this identity
            continue
        if name.split(".")[0] in wanted:
            _snapshot(name)
        elif _SKIP.get(name) != ident:
            if _observable(module):
                _snapshot(name)
            else:
                _SKIP[name] = ident
    return next(_SEQ)


def _imports(snap: _Snap, name: str) -> frozenset[str]:
    with _LOCK:
        cached = _IMPORTS.get(id(snap))
    if cached is not None:
        return cached
    found = frozenset(_imported(ast.parse(snap.text or ""), name, snap.is_package))
    with _LOCK:
        _IMPORTS[id(snap)] = found
    return found


def _imported(tree: ast.Module, module: str, is_package: bool) -> set[str]:
    """Every module the source imports: ``import`` and ``from`` statements, and ``importlib.import_module`` /
    ``__import__`` calls with a constant name (R3r5-05). A call whose name is computed adds
    ``COMPUTED_IMPORT``: what it loads cannot be known from the source."""
    out: set[str] = set()

    def absolute(name: str, level: int) -> str:
        return _absolute(module, is_package, name, level)

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = absolute(node.module or "", node.level)
            out.add(base)
            out.update(f"{base}.{alias.name}" for alias in node.names)  # submodules; attributes are skipped
        elif isinstance(node, ast.Call) and _dynamic_import(node.func):
            arg = node.args[0] if node.args else None
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                name = arg.value
                level = len(name) - len(name.lstrip("."))
                out.add(absolute(name[level:], level) if level else name)
            else:
                out.add(COMPUTED_IMPORT)
    return out


def _absolute(module: str, is_package: bool, name: str, level: int) -> str:
    """The absolute name of a module imported as ``name`` with ``level`` leading dots from ``module``."""
    if not level:
        return name
    parts = (module if is_package else module.rpartition(".")[0]).split(".")
    anchor = ".".join(parts[: len(parts) - level + 1])
    return f"{anchor}.{name}" if name else anchor


def _dynamic_import(func: ast.expr) -> bool:
    name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""
    return name in ("import_module", "__import__")


def _classes_of(snap: _Snap) -> frozenset[str]:
    with _LOCK:
        cached = _CLASSES.get(id(snap))
    if cached is not None:
        return cached
    found = frozenset(_class_names(snap.text or ""))
    with _LOCK:
        _CLASSES[id(snap)] = found
    return found


def _class_names(text: str) -> set[str]:
    """The qualified name of every class the source defines (``f.<locals>.C`` inside a function)."""
    out: set[str] = set()

    def walk(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ClassDef):
                out.add(prefix + child.name)
                walk(child, f"{prefix}{child.name}.")
            elif isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                walk(child, f"{prefix}{child.name}.<locals>.")
            else:
                walk(child, prefix)

    walk(ast.parse(text), "")
    return out


def _in_scope(module: str, roots: set[str]) -> bool:
    return any(module == r or module.startswith(r + ".") for r in roots)


def unverifiable() -> str:
    """A fingerprint unique to each call: the version matches no stored certification, not even its own."""
    return "unverifiable-" + secrets.token_hex(6)


def _defined_where_said(cls: type, snap: _Snap) -> bool:
    """Is ``cls`` defined in its module's source as read, and do the functions in its body come from that
    file? Code ``exec``'d under a module's name, or a class made with ``type()``, is not (R3r4-05)."""
    if snap.text is None or cls.__qualname__ not in _classes_of(snap):
        return False
    origin = Path(snap.origin).resolve() if snap.origin else None
    for value in vars(cls).values():
        fn = value.fget if isinstance(value, property) else getattr(value, "__func__", value)
        try:
            fn = inspect.unwrap(fn) if callable(fn) else fn
        except ValueError:  # a __wrapped__ cycle
            return False
        code = getattr(fn, "__code__", None)
        if code is None or not getattr(fn, "__qualname__", "").startswith(cls.__qualname__ + "."):
            continue  # not a function written in this class's body
        if origin is None or Path(code.co_filename).resolve() != origin:
            return False
    return True


def _changed_since(name: str, snap: _Snap, defined: int) -> bool:
    """Was the module first seen with this identity after the class was defined, with source unlike what was
    seen before? Then the class was defined against other code (a reload, a helper re-imported or replaced
    before its first import): its version cannot say which code runs."""
    if snap.seq <= defined:
        return False
    with _LOCK:
        earlier = [s for s in _HISTORY.get(name, ()) if s.seq < snap.seq]
    return any(s.digest != snap.digest for s in earlier)


def code_fingerprint(cls: type) -> str:
    """A hash of the code behind ``cls``: the source of the module of every class in its MRO and,
    transitively, of every module they import from ``quantradar`` (the core event and type models included,
    N2), from the class's own top-level package (a plugin's) or from a package no installed distribution
    versions (a helper package on ``sys.path``, an editable install), plus the installed version of every other
    third-party distribution those modules import (numpy, pandas, a plugin's model library). Any edit to that
    source, comments and docstrings included, or any upgrade of those libraries changes it, and with it the
    strategy's version, so a certification never carries over to code it did not run (R3r2-09, R3r3-04).

    The source is the code that was loaded, not whatever is on disk now: each module is read once per loaded
    identity, and a strategy class's modules as the class is defined (R3r4-05). So editing a file under a
    running process changes nothing until it is reloaded; a reload makes the reloaded module's new classes a
    new version, and the classes defined before it (and any class whose helper was reloaded or replaced after
    the class was defined) unverifiable.

    Fails closed (a fingerprint unique to each call, which matches no stored certification): a class whose
    module has no source file (a notebook cell, ``exec``'d code, a class made with ``type()``), a class not
    defined in its module's source as read, and any module in scope without Python source (a compiled helper, a
    sourceless ``.pyc``). Keep a strategy you will certify in a module. The standard library is left out: it
    changes with the interpreter, which a deployment pins."""
    with _LOCK:
        cached = _FINGERPRINTS.get(cls)
        generation = _GENERATION[0]
    if cached is not None and cached[0] == generation and _live_state(*cached[2]) == cached[3]:
        return cached[1]
    scope = _code_scope(cls)
    if scope is None:
        return unverifiable()  # never repeated, so never cached
    sources, external, inputs, state = scope
    blob = "\n".join(f"{k}={v}" for k, v in sorted(sources.items()))
    libraries = _library_versions(external)
    blob += "\n" + "\n".join(f"dist:{k}=={v}" for k, v in sorted(libraries.items()))
    found = hashlib.sha256(blob.encode()).hexdigest()[:12]
    with _LOCK:
        _FINGERPRINTS[cls] = (generation, found, inputs, state)
    return found


def refusal(cls: type) -> str | None:
    """Why the code of ``cls`` cannot be verified, or None when it can (R3r6-06)."""
    if "unverifiable-" not in code_fingerprint(cls):
        return None
    with _LOCK:
        return _REASONS.get(cls, f"{cls.__module__}.{cls.__qualname__}: its code cannot be verified")


def _fingerprint(cls: type) -> str:
    """``code_fingerprint`` without the cache."""
    scope = _code_scope(cls)
    if scope is None:
        return unverifiable()
    sources, external, _, _ = scope
    blob = "\n".join(f"{k}={v}" for k, v in sorted(sources.items()))
    libraries = _library_versions(external)
    blob += "\n" + "\n".join(f"dist:{k}=={v}" for k, v in sorted(libraries.items()))
    return hashlib.sha256(blob.encode()).hexdigest()[:12]


def code_scope(cls: type) -> tuple[dict[str, str], set[str]] | None:
    """What ``code_fingerprint`` hashes: ``({module: sha256 of its source}, {modules versioned by their
    distribution})``, or None when the code cannot be verified (see ``code_fingerprint``)."""
    scope = _code_scope(cls)
    return None if scope is None else (scope[0], scope[1])


def _code_scope(cls: type) -> tuple[dict[str, str], set[str], tuple[Any, ...], tuple[Any, ...]] | None:
    """``code_scope`` plus what the walk read and its state (``_live_state``), or None (the reason is kept for
    ``unverifiable_reason``)."""
    try:
        found = _scope_of(cls)
    except _Refused as refused:
        with _LOCK:
            _REASONS[cls] = str(refused)
        return None
    with _LOCK:
        _REASONS.pop(cls, None)
    return found


def _module_ok(name: str, snap: _Snap, defined: int | None) -> None:
    """Refuse a module in scope with no Python source, reloaded since the class was defined, or loaded from
    bytecode its source does not compile to."""
    if snap.digest is None:
        raise _Refused(f"module {name} has no Python source (a compiled helper, a sourceless .pyc)")
    if defined is not None and _changed_since(name, snap, defined):
        raise _Refused(f"module {name} was reloaded or replaced after the class was defined")
    if not _bytecode_matches(name, snap):  # stale (N2)
        raise _Refused(f"module {name} was loaded from bytecode its source does not compile to (a stale .pyc)")


def _scope_of(cls: type) -> tuple[dict[str, str], set[str], tuple[Any, ...], tuple[Any, ...]]:
    defined = cls.__dict__.get("_qr_defined_seq")
    mro = [c for c in cls.__mro__ if not _stdlib(c.__module__)]
    modules = list(dict.fromkeys(c.__module__ for c in mro))
    for c in mro:
        snap = _snapshot(c.__module__)
        if snap is None or snap.text is None or not _defined_where_said(c, snap):
            raise _Refused(
                f"{c.__module__}.{c.__qualname__} is not defined in a module's source as it was read (a notebook "
                "cell, exec'd code, a class made with type()): keep the strategy in a module"
            )
    roots = {"quantradar", *(m.split(".")[0] for m in modules)}
    queue = list(modules)
    seen: dict[str, str] = {}
    external: set[str] = set()
    while True:
        while queue:
            name = queue.pop()
            if name in seen or not _in_scope(name, roots):
                continue
            snap = _snapshot(name)
            if snap is None:
                continue  # not a module: an attribute imported by name
            _module_ok(name, snap, defined)
            seen[name] = snap.digest or ""
            imported = _imports(snap, name)
            if COMPUTED_IMPORT in imported and not _in_scope(name, {"quantradar"}):
                # a plugin or helper that loads a module its source cannot name (R3r5-05). The platform's own
                # (rebuilding a strategy in a fresh process, loading plugins) loads modules versioned on their own
                raise _Refused(f"module {name} imports a module whose name it computes, which its source cannot name")
            roots.update(top for m in imported if (top := m.split(".")[0]) not in roots and _untracked(top))
            external.update(m for m in imported if not _in_scope(m, roots))
            queue.extend(m for m in imported if _in_scope(m, roots) and m not in seen)
        # the code that runs, not only the code the source names: every function the class reaches through its
        # methods and their globals must be the code its module's source compiles to (R3r5-04), bound where the
        # source binds it, with the data the source gives (R3r6-03), and a module it reaches at run time is in
        # scope like an imported one (R3r5-05)
        reached, watched, classes = _live_code(mro, roots)
        more = [m for m in reached if m not in seen and _in_scope(m, roots)]
        if not more:
            break
        queue.extend(more)
    # importing a module runs its packages' __init__ first: their source is part of the code (N3). Not what they
    # import in turn: a sibling module that changed a function this class reaches is caught by the live-code walk
    for name in list(seen):
        for parent in _parents(name):
            if parent in seen or not _in_scope(parent, roots):
                continue
            snap = _snapshot(parent)
            if snap is None:
                continue
            _module_ok(parent, snap, defined)
            seen[parent] = snap.digest or ""
    inputs = (tuple(sorted(seen)), tuple(dict.fromkeys(watched)), tuple(dict.fromkeys(classes)))
    return seen, external, inputs, _live_state(*inputs)


def _bytecode_matches(name: str, snap: _Snap) -> bool:
    """For a module the standard source loader imported: is its cached bytecode what the source the snapshot
    read compiles to? Python trusts a timestamp ``.pyc`` whose source kept its size and modification second, and
    an unchecked-hash one always, so an edit can run stale code under the edited source's version (N2). A module
    loaded otherwise (no bytecode, or a loader such as pytest's assertion rewriter) is not judged by a ``.pyc``
    it never used."""
    with _LOCK:
        known = _BYTECODE_OK.get(id(snap))
    if known is not None:
        return known
    module = sys.modules.get(name)
    spec = getattr(module, "__spec__", None)
    cached = getattr(spec, "cached", None)
    ok = True
    if (
        snap.text is not None
        and isinstance(cached, str)
        and type(getattr(spec, "loader", None)) is importlib.machinery.SourceFileLoader
    ):
        with _LOCK:
            data = _PYC.get(id(snap))  # as it was when the module's source was read (R3r6-06)
        if data is None:
            try:
                data = Path(cached).read_bytes()
            except OSError:
                data = b""
        if len(data) > 16:
            try:
                loaded = marshal.loads(data[16:])  # noqa: S302 - the bytecode Python itself ran on import
            except (EOFError, ValueError, TypeError):
                loaded = None
            if isinstance(loaded, types.CodeType):
                ok = loaded == compile(snap.text, snap.origin or "<snapshot>", "exec", dont_inherit=True)
    with _LOCK:
        _BYTECODE_OK[id(snap)] = ok
    return ok


def _parents(module: str) -> list[str]:
    parts = module.split(".")
    return [".".join(parts[:i]) for i in range(1, len(parts))]


def _compiled(snap: _Snap) -> dict[str, list[types.CodeType]]:
    """The code objects the snapshot's source compiles to, by qualified name (cached per snapshot)."""
    with _LOCK:
        cached = _COMPILED.get(id(snap))
    if cached is not None:
        return cached
    found: dict[str, list[types.CodeType]] = {}
    stack = [compile(snap.text or "", snap.origin or "<snapshot>", "exec", dont_inherit=True)]
    while stack:
        code = stack.pop()
        found.setdefault(code.co_qualname, []).append(code)
        stack.extend(c for c in code.co_consts if isinstance(c, types.CodeType))
    with _LOCK:
        _COMPILED[id(snap)] = found
    return found


def _python_function(obj: object) -> types.FunctionType | None:
    """The Python function behind a method, property, staticmethod, classmethod or decorator wrapper, if any."""
    if isinstance(obj, property):
        obj = obj.fget
    obj = getattr(obj, "__func__", obj)
    try:
        obj = inspect.unwrap(obj) if callable(obj) else obj
    except ValueError:  # a __wrapped__ cycle
        return None
    return obj if isinstance(obj, types.FunctionType) else None


def _members(cls: type) -> list[object]:
    """Everything in a class's own namespace that may run: its functions, and the data it holds. The dunder
    methods a dataclass, an attrs class or a named tuple generates (code compiled from a string, R3r6-06) are
    made from the class's source, which is hashed, by a versioned library."""
    generated = hasattr(cls, "__dataclass_fields__") or hasattr(cls, "_fields") or hasattr(cls, "__attrs_attrs__")
    out: list[object] = []
    for key, value in vars(cls).items():
        fn = _python_function(value)
        if fn is not None and generated and key.startswith("__") and fn.__code__.co_filename.startswith("<"):
            continue
        if isinstance(value, property):
            out += [f for f in (value.fget, value.fset, value.fdel) if f is not None]
        else:
            out.append(value)
    return out


def _names_read(code: types.CodeType) -> set[str]:
    names = set(code.co_names)
    for const in code.co_consts:
        if isinstance(const, types.CodeType):
            names |= _names_read(const)
    return names


def _module_files() -> dict[str, str]:
    """Loaded modules by the file their code came from."""
    out: dict[str, str] = {}
    for name, module in list(sys.modules.items()):
        spec = getattr(module, "__spec__", None)
        origin = getattr(spec, "origin", None) if spec is not None else getattr(module, "__file__", None)
        if isinstance(origin, str) and origin.endswith(".py"):
            out.setdefault(str(Path(origin).resolve()), name)
    return out


def _versioned_file(path: str) -> bool:
    """Code from the standard library or an installed distribution (versioned), or frozen into the interpreter."""
    return path.startswith("<frozen ") or any(path.startswith(p) for p in _installed_prefixes())


def _live_code(mro: Sequence[type], roots: set[str]) -> tuple[set[str], list[tuple[str, str]], list[type]]:
    """Walk the code the class can run: the functions in its classes' namespaces and, through the names their
    code reads, the functions, classes and modules those resolve to in their globals. Every function must come
    from a file: either a versioned one (standard library, installed distribution) or the source of a module
    in scope as it was loaded, compiling to the very code object that runs. A function patched in from a
    notebook, a script or a test, swapped in place (``__code__``), or run from stale bytecode is refused.

    Every name the code reads from a module in scope, and every name a class in scope binds in its body, must
    still be what the source binds there (R3r6-03): the function the source defines under that name, with the
    defaults it gives; the class; the module or attribute it imports; the literal value it assigns (compared
    by value, so a dict changed in place counts); or, for ``X = other``, the object bound to ``other``. A
    binding the source computes (a call, a conditional or repeated assignment, a name the module's own code
    changes later) is not compared. What a partial, a cached property or a callable instance runs is walked
    too. Raises ``_Refused``; returns the modules in scope the walk reached, the module bindings it read and
    the classes it reached (what ``_live_state`` watches)."""
    files = _module_files()
    stack: list[object] = []
    classes: list[type] = []
    for c in mro:
        _check_class(c, roots)
        classes.append(c)
        stack += _members(c)
    visited: set[int] = set()
    reached: set[str] = set()
    watched: list[tuple[str, str]] = []
    while stack:
        obj = stack.pop()
        if id(obj) in visited:
            continue
        visited.add(id(obj))
        if isinstance(obj, types.ModuleType):
            if _in_scope(obj.__name__, roots):
                reached.add(obj.__name__)
            continue
        if isinstance(obj, type):
            if not _stdlib(obj.__module__) and _in_scope(obj.__module__, roots):
                _check_class(obj, roots)
                classes.append(obj)
                stack.extend(_members(obj))
            continue
        fn = _python_function(obj)
        if fn is None:
            stack.extend(_behind(obj))  # data, or code that is not Python (a builtin, a ufunc, an extension)
            continue
        code = fn.__code__
        path = code.co_filename if code.co_filename.startswith("<") else str(Path(code.co_filename).resolve())
        home = files.get(path)
        if home is None or not _in_scope(home, roots):
            if _versioned_file(path):
                continue
            raise _Refused(
                f"{fn.__module__}.{fn.__qualname__} comes from {path}, which is no module in scope (a notebook cell, "
                "a script, a test or exec'd code)"
            )
        snap = _snapshot(home)
        if snap is None or snap.text is None or not any(c == code for c in _compiled(snap).get(code.co_qualname, ())):
            raise _Refused(
                f"{home}.{code.co_qualname} is not what its module's source compiles to (patched, swapped in place, "
                "or run from stale bytecode)"
            )
        reached.add(home)
        names = _names_read(code)
        globals_ = fn.__globals__
        bindings = _module_bindings(snap, home)
        for name in sorted(names):
            if name not in globals_:
                continue
            value = globals_[name]
            watched.append((home, name))
            _check_bound(name, bindings.get(name), value, home, roots, _module_scope(home, globals_, bindings), 0)
            stack.append(value)
            if isinstance(value, types.ModuleType) and _in_scope(value.__name__, roots):
                inner = _snapshot(value.__name__)
                inner_bindings = (
                    _module_bindings(inner, value.__name__) if inner is not None and inner.text is not None else {}
                )
                for n in sorted(names):  # module.attribute reads
                    if hasattr(value, n):
                        attr = getattr(value, n)
                        watched.append((value.__name__, n))
                        scope = _module_scope(value.__name__, vars(value), inner_bindings)
                        _check_bound(n, inner_bindings.get(n), attr, value.__name__, roots, scope, 0)
                        stack.append(attr)
    return reached, watched, classes


def _behind(obj: object) -> list[object]:
    """What a callable that is not a function runs: a partial's (or partial method's) function and arguments,
    a cached property's function, and a callable instance's class (its ``__call__``)."""
    if isinstance(obj, functools.partial | functools.partialmethod):
        return [obj.func, *obj.args, *obj.keywords.values()]
    if isinstance(obj, functools.cached_property):
        return [obj.func]
    if callable(obj) and not isinstance(obj, types.BuiltinFunctionType | types.BuiltinMethodType):
        return [type(obj)]
    return []


def _check_class(cls: type, roots: set[str]) -> None:
    """Refuse a class in scope whose namespace no longer holds what its body binds (R3r6-03). Values a
    metaclass makes from the body (an enum's members, a pydantic model's fields, a named tuple's fields) are
    not compared, only functions and classes."""
    module = cls.__module__
    snap = _snapshot(module)
    if snap is None or snap.text is None:
        return
    body = _class_bindings(snap, module, cls.__qualname__)
    if body is None:
        return
    plain = type(cls) is type and not hasattr(cls, "_fields")
    # a dataclass's or an attrs class's fields: their defaults live in the generated __init__ (a slotted class
    # replaces them with descriptors), so the class attribute is not what runs
    fields = set(getattr(cls, "__dataclass_fields__", {})) | {
        getattr(a, "name", "") for a in getattr(cls, "__attrs_attrs__", ())
    }
    loaded = sys.modules.get(module)
    scopes = [
        _Scope(f"{module}.{cls.__qualname__}.", f"{cls.__qualname__}.", vars(cls), body),
        _Scope(f"{module}.", "", vars(loaded) if loaded is not None else {}, _module_bindings(snap, module)),
    ]
    for key, bound in body.items():
        live = scopes[0].namespace.get(key, _MISSING)
        if live is _MISSING or ((not plain or key in fields) and bound.kind in ("literal", "alias")):
            continue
        _check_bound(key, bound, live, module, roots, scopes, 0)


@dataclass(frozen=True)
class _Scope:
    """Where a name is bound: a class body (looked up first) or its module, with the live namespace."""

    where: str  # "module." or "module.Class."
    prefix: str  # the qualified-name prefix of what the body defines ("" or "Class.")
    namespace: Mapping[str, Any]
    bindings: Mapping[str, _Bound]


def _module_scope(module: str, namespace: Mapping[str, Any], bindings: Mapping[str, _Bound]) -> list[_Scope]:
    return [_Scope(f"{module}.", "", namespace, bindings)]


def _check_bound(
    key: str,
    bound: _Bound | None,
    live: Any,
    module: str,
    roots: set[str],
    scopes: Sequence[_Scope],
    at: int,
    depth: int = 0,
) -> None:
    """Refuse ``live`` unless it is what ``bound`` says the body of ``scopes[at]`` binds under ``key``. An alias
    is resolved as Python resolves the name: in a class body first, then in its module."""
    if bound is None or bound.kind == "computed" or depth > 8:
        return
    scope = scopes[at]
    where = scope.where + key
    if bound.kind == "literal":
        if not _same(live, bound.value):
            raise _Refused(f"{where} is {_shown(live)}, not the {_shown(bound.value)} its source gives")
    elif bound.kind == "alias":
        name = bound.value
        home = next((i for i in range(at, len(scopes)) if name in scopes[i].bindings), None)
        if home is None:
            return  # bound nowhere in the source (a builtin): what it runs is walked
        target = scopes[home].namespace.get(name, _MISSING)
        if live is not target:
            raise _Refused(f"{where} is not {name}, which its source binds it to")
        _check_bound(name, scopes[home].bindings.get(name), target, module, roots, scopes, home, depth + 1)
    elif bound.kind == "def":
        fn = _python_function(live)
        if fn is None or fn.__module__ != module or fn.__qualname__ != scope.prefix + key:
            if not bound.decorated:
                shown = f"{fn.__module__}.{fn.__qualname__}" if fn is not None else _shown(live)
                raise _Refused(f"{where} is {shown}, not the function its source defines there")
            return
        defaults = fn.__defaults__ or ()
        if len(defaults) != len(bound.defaults) or any(
            want is not _UNKNOWN and not _same(have, want) for have, want in zip(defaults, bound.defaults, strict=True)
        ):
            raise _Refused(f"{where}'s default arguments are not the ones its source gives")
        kwdefaults = fn.__kwdefaults__ or {}
        for arg, want in bound.kwdefaults:
            if want is not _UNKNOWN and (arg not in kwdefaults or not _same(kwdefaults[arg], want)):
                raise _Refused(f"{where}'s default for {arg} is not the one its source gives")
    elif bound.kind == "class":
        if not bound.decorated and not (
            isinstance(live, type) and live.__module__ == module and live.__qualname__ == scope.prefix + key
        ):
            raise _Refused(f"{where} is not the class its source defines there")
    elif bound.kind == "import":
        source, attr = bound.value
        if not _in_scope(source, roots):
            return  # a library's own objects: what they run is walked, and judged, as they are
        loaded = sys.modules.get(source)
        if loaded is None:
            return
        expected: Any = loaded
        if attr is not None:
            inner = _snapshot(source)
            computed = inner is not None and inner.text is not None
            if computed and _module_bindings(inner, source).get(attr, _COMPUTED).kind == "computed":  # type: ignore[arg-type]
                return  # the source module itself changes it: no fixed object to compare with
            expected = vars(loaded).get(attr, sys.modules.get(f"{source}.{attr}", _MISSING))
        if expected is not _MISSING and live is not expected:
            raise _Refused(f"{where} is not {source}{'.' + attr if attr else ''}, which its source imports")


def _same(live: Any, literal: Any) -> bool:
    """Is ``live`` the value of ``literal``, compared by value and type all the way down?"""
    if type(live) is not type(literal):
        return False
    if isinstance(literal, dict):
        return live.keys() == literal.keys() and all(_same(live[k], literal[k]) for k in literal)
    if isinstance(literal, list | tuple):
        return len(live) == len(literal) and all(_same(a, b) for a, b in zip(live, literal, strict=True))
    if isinstance(literal, float) and math.isnan(literal):
        return math.isnan(live)
    return bool(live == literal)


def _shown(value: Any) -> str:
    text = repr(value)
    return text if len(text) <= 60 else text[:57] + "..."


_MUTATORS = frozenset(
    {
        "append", "extend", "insert", "update", "setdefault", "pop", "popitem", "clear", "remove", "discard",
        "add", "sort", "reverse", "appendleft", "extendleft", "rotate", "__setitem__", "__delitem__",
        "difference_update", "intersection_update", "symmetric_difference_update",
    }
)  # fmt: skip


def _changed_names(tree: ast.AST) -> frozenset[str]:
    """Names (and attribute names) the source itself changes after binding them: declared ``global`` or
    ``nonlocal``, augmented, assigned or deleted through an item or an attribute (``X[k] = v``, ``X.a = v``),
    or given to a mutating method (``X.append(v)``). Their bindings are computed: not compared."""
    out: set[str] = set()

    def receiver(node: ast.AST) -> None:
        while isinstance(node, ast.Subscript | ast.Attribute):
            if isinstance(node, ast.Attribute):
                out.add(node.attr)
            node = node.value
        if isinstance(node, ast.Name):
            out.add(node.id)

    for node in ast.walk(tree):
        if isinstance(node, ast.Global | ast.Nonlocal):
            out.update(node.names)
        elif isinstance(node, ast.Assign | ast.Delete):
            for target in node.targets:
                for leaf in ast.walk(target):
                    if isinstance(leaf, ast.Subscript | ast.Attribute):
                        receiver(leaf)
        elif isinstance(node, ast.AugAssign):
            receiver(node.target)  # ``X += 1`` changes X, ``X[k] += 1`` and ``X.a += 1`` change X
        elif isinstance(node, ast.AnnAssign) and not isinstance(node.target, ast.Name):
            receiver(node.target)  # ``X: int = 1`` binds X (not a change); ``X.a: int = 1`` changes X
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in _MUTATORS:
            receiver(node.func.value)
    return frozenset(out)


def _names_bound_by(node: ast.AST) -> set[str]:
    """Every name a statement binds anywhere inside it (for a conditional, a loop, a ``with`` or a ``try``)."""
    out: set[str] = set()
    for leaf in ast.walk(node):
        if isinstance(leaf, ast.Name) and isinstance(leaf.ctx, ast.Store):
            out.add(leaf.id)
        elif isinstance(leaf, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            out.add(leaf.name)
        elif isinstance(leaf, ast.Import | ast.ImportFrom):
            out.update((a.asname or a.name).split(".")[0] for a in leaf.names)
        elif isinstance(leaf, ast.ExceptHandler) and leaf.name:
            out.add(leaf.name)
    return out


def _literal(node: ast.expr | None) -> Any:
    if node is None:
        return _UNKNOWN
    try:
        return ast.literal_eval(node)
    except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
        return _UNKNOWN


def _bound_in(body: Sequence[ast.stmt], module: str, is_package: bool, changed: frozenset[str]) -> dict[str, _Bound]:
    """What a module's or a class's body binds at its top level, by name."""
    out: dict[str, _Bound] = {}
    count: collections.Counter[str] = collections.Counter()

    def put(name: str, bound: _Bound) -> None:
        count[name] += 1
        out[name] = bound

    for node in body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            args = node.args
            put(
                node.name,
                _Bound(
                    "def",
                    defaults=tuple(_literal(d) for d in args.defaults),
                    kwdefaults=tuple(
                        (a.arg, _literal(d))
                        for a, d in zip(args.kwonlyargs, args.kw_defaults, strict=True)
                        if d is not None
                    ),
                    decorated=bool(node.decorator_list),
                ),
            )
        elif isinstance(node, ast.ClassDef):
            put(node.name, _Bound("class", decorated=bool(node.decorator_list)))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                name = alias.asname or alias.name.split(".")[0]
                put(name, _Bound("import", (alias.name if alias.asname else name, None)))
        elif isinstance(node, ast.ImportFrom):
            source = _absolute(module, is_package, node.module or "", node.level)
            for alias in node.names:
                if alias.name != "*":
                    put(alias.asname or alias.name, _Bound("import", (source, alias.name)))
        elif isinstance(node, ast.Assign) and all(isinstance(t, ast.Name) for t in node.targets):
            value = node.value
            for target in node.targets:
                assert isinstance(target, ast.Name)
                if isinstance(value, ast.Name):
                    put(target.id, _Bound("alias", value.id))
                else:
                    literal = _literal(value)
                    put(target.id, _COMPUTED if literal is _UNKNOWN else _Bound("literal", literal))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if node.value is not None:
                literal = _literal(node.value)
                if isinstance(node.value, ast.Name):
                    put(node.target.id, _Bound("alias", node.value.id))
                else:
                    put(node.target.id, _COMPUTED if literal is _UNKNOWN else _Bound("literal", literal))
        else:
            for name in _names_bound_by(node):
                put(name, _COMPUTED)
    for name in list(out):
        if count[name] > 1 or name in changed:
            out[name] = _COMPUTED
    return out


def _module_bindings(snap: _Snap, module: str) -> dict[str, _Bound]:
    """What a module's source binds at its top level (cached per snapshot)."""
    key = (id(snap), "")
    with _LOCK:
        cached = _BINDINGS.get(key)
    if cached is not None:
        return cached
    tree = ast.parse(snap.text or "")
    found = _bound_in(tree.body, module, snap.is_package, _changed_names(tree))
    with _LOCK:
        _BINDINGS[key] = found
    return found


def _class_bindings(snap: _Snap, module: str, qualname: str) -> dict[str, _Bound] | None:
    """What a class's body binds, found by its qualified name in its module's source (None when it is not
    there, as for a class defined in a function)."""
    key = (id(snap), qualname)
    with _LOCK:
        if key in _BINDINGS:
            return _BINDINGS[key]
    tree = ast.parse(snap.text or "")
    node: ast.AST | None = tree
    for part in qualname.split("."):
        body = getattr(node, "body", [])
        node = next((n for n in body if isinstance(n, ast.ClassDef) and n.name == part), None)
        if node is None:
            break
    found = (
        _bound_in(node.body, module, snap.is_package, _changed_names(tree)) if isinstance(node, ast.ClassDef) else None
    )
    with _LOCK:
        if found is not None:
            _BINDINGS[key] = found
    return found


def _live_state(modules: Sequence[str], watched: Sequence[tuple[str, str]], classes: Sequence[type]) -> tuple[Any, ...]:
    """The state a cached fingerprint depends on beyond the snapshots: the identity of every loaded module of
    the packages in scope (a reload makes a new one, R3r5-03; a module of another package changes nothing,
    R3r6-07), and every binding the walk read and every class it reached, each with its code object and
    defaults if a function (a monkeypatch, an in-place ``__code__`` swap, new defaults: R3r5-04, R3r6-03) and
    its value if the source gives it as a literal (changed in place, R3r6-03)."""
    tops = {m.partition(".")[0] for m in modules}
    items: list[Any] = sorted(
        (name, id(getattr(loaded, "__spec__", None) or loaded))
        for name, loaded in list(sys.modules.items())
        if name.partition(".")[0] in tops
    )
    for c in classes:
        literal = _literal_names(c.__module__, c.__qualname__)
        for key, value in list(vars(c).items()):
            items.append((id(c), key, *_state_of(value, key in literal)))
    for module, key in watched:
        loaded = sys.modules.get(module)
        value = vars(loaded).get(key, _MISSING) if loaded is not None else _MISSING
        items.append((module, key, *_state_of(value, key in _literal_names(module, ""))))
    return tuple(items)


_LITERALS: dict[tuple[int, str], frozenset[str]] = {}  # by (id of snapshot, class qualname or "")


def _literal_names(module: str, qualname: str) -> frozenset[str]:
    """The names a module's (``qualname`` "") or a class's body binds to a literal."""
    snap = _snapshot(module) if module in sys.modules else None
    if snap is None or snap.text is None:
        return frozenset()
    with _LOCK:
        cached = _LITERALS.get((id(snap), qualname))
    if cached is not None:
        return cached
    bound = _module_bindings(snap, module) if not qualname else _class_bindings(snap, module, qualname) or {}
    found = frozenset(k for k, b in bound.items() if b.kind == "literal")
    with _LOCK:
        _LITERALS[(id(snap), qualname)] = found
    return found


def _state_of(value: Any, literal: bool) -> tuple[Any, ...]:
    fn = _python_function(value)
    content = repr(value) if literal else None
    if fn is None:
        return (id(value), None, None, None, content)
    return (id(value), id(fn.__code__), id(fn.__defaults__), id(fn.__kwdefaults__), content)


def _stdlib(module: str) -> bool:
    return module.split(".")[0] in sys.stdlib_module_names


@functools.cache
def _untracked(top: str) -> bool:
    """A top-level package whose version says nothing about its code: provided by no installed distribution
    (on ``sys.path`` by hand) or by an editable install (edited in place). Its source is hashed instead."""
    if not top or top in sys.stdlib_module_names or top == "quantradar":
        return False
    dists = _distributions().get(top, [])
    if not dists:
        try:
            return importlib.util.find_spec(top) is not None
        except (ImportError, ValueError):
            return False
    for dist in dists:
        try:
            direct = importlib.metadata.distribution(dist).read_text("direct_url.json")
        except importlib.metadata.PackageNotFoundError:
            continue
        if direct and json.loads(direct).get("dir_info", {}).get("editable"):
            return True
    return False


@functools.cache
def _distributions() -> Mapping[str, list[str]]:
    return importlib.metadata.packages_distributions()


@functools.cache
def _dist_version(dist: str) -> str | None:
    """The version of ``dist`` as first read in this process (the one whose code was imported)."""
    try:
        return importlib.metadata.version(dist)
    except importlib.metadata.PackageNotFoundError:
        return None


def _library_versions(modules: Iterable[str]) -> dict[str, str]:
    """The installed version of each third-party distribution behind ``modules`` (stdlib and quantradar's own
    modules skipped; a module no installed distribution provides is skipped too)."""
    out: dict[str, str] = {}
    for top in {m.split(".")[0] for m in modules if m}:
        if top in sys.stdlib_module_names or top == "quantradar":
            continue
        for dist in _distributions().get(top, []):
            version = _dist_version(dist)
            if version is not None:
                out[dist] = version
    return out


def file_digest(path: Path) -> str:
    """The hash of a file's contents, or an unverifiable mark when it cannot be read."""
    try:
        s = path.stat()
        return _contents(path, (s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns))
    except OSError:
        return unverifiable()


@functools.lru_cache(maxsize=256)
def _contents(path: Path, _state: tuple[int, ...]) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()
