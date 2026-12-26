"""What a strategy's ``prepare`` leaves behind (R3r7-01), as digests that can be compared.

The decoys of ``audit.every_bar`` change every number worked out from the bars, but a *choice* made from the whole
history (the best of three windows, long because the last close is above the first) may come out the same on all
of them. So the every-bar audit also notes, for each bar t, what ``prepare`` left behind after seeing only the bars
up to t: on the instance, its members, their classes, and in the modules those are defined in. It then picks the
few bars whose histories between them had every other value of whatever took few values, and the strategy is run as
each of those would have set it.
"""

from __future__ import annotations

import collections
import functools
import hashlib
import logging
import pickle
import sys
import types
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd
from pydantic import BaseModel

FEW_VALUES = 12  # what takes more values than this over the bars is a number: the decoys change it
MAX_DEPTH, MAX_ITEMS = 5, 64  # how far into containers to look; of a larger one, only the size
MAX_ARRAY_BYTES = 1 << 20  # a larger array is a table, not a choice: the decoys alone answer for it

_ARRAYS = (np.ndarray, pd.DataFrame, pd.Series, pd.Index)
_WHOLE = (*_ARRAYS, np.generic, BaseModel, type, types.ModuleType, logging.Logger)  # one digest, not looked into
_FUNCTIONS = (types.FunctionType, types.BuiltinFunctionType, property, classmethod, staticmethod)
_CODE = (type, types.ModuleType, logging.Logger, functools.cached_property, *_FUNCTIONS)


@dataclass
class Kept:
    """Per place, the bars whose history had ``prepare`` leave something else there than all of the bars did, by a
    digest of what."""

    values: dict[str, dict[str, list[int]]] = field(default_factory=dict)

    def note(self, t: int, now: Mapping[str, str], full: Mapping[str, str]) -> None:
        for place in {*now, *full}:
            digest = now.get(place, "")
            if digest != full.get(place, ""):
                self.values.setdefault(place, {}).setdefault(digest, []).append(t)

    def merge(self, other: Kept) -> None:
        for place, by_digest in other.values.items():
            for digest, bars in by_digest.items():
                self.values.setdefault(place, {}).setdefault(digest, []).extend(bars)

    def bars_to_try(self) -> list[tuple[int, str]]:
        """(bar, the places it tests): few bars that between them had every other value of whatever took few."""
        left = {
            (place, digest): bars
            for place, by_digest in self.values.items()
            if len(by_digest) <= FEW_VALUES
            for digest, bars in by_digest.items()
        }
        out = []
        while left:
            votes = collections.Counter(t for bars in left.values() for t in bars)
            best = max(votes, key=lambda t: (votes[t], -t))
            places = sorted({place for (place, _), bars in left.items() if best in bars})
            out.append((best, ", ".join(places[:3])))
            left = {value: bars for value, bars in left.items() if best not in bars}
        return out


def kept_state(strategy: Any, names: Mapping[str, str]) -> dict[str, str]:
    """A digest of everything the strategy and its members can keep, by where it is: an attribute of the instance or
    its class, or a variable of the module a class is defined in, and inside it the key, the position or the
    attribute of what it holds. ``names``: the name each symbol went by in this run; the places are given under the
    symbols' own."""
    out: dict[str, str] = {}
    todo: list[tuple[str, Any]] = [("", strategy)]
    shared: dict[str, Any] = {}
    while todo:
        where, one = todo.pop()
        members = list(one.components()) if callable(getattr(one, "components", None)) else []
        skip = {id(one), *(id(m) for m in members)}  # members are looked at as strategies of their own
        for name, value in _attributes(one).items():
            _digest(f"{where}{name}", value, skip, names, out)
        shared.update(_shared_by(type(one)))
        todo += [(f"{where}member {i} ", m) for i, m in enumerate(members)]
    for place, value in shared.items():
        _digest(place, value, set(), names, out)
    return out


def _digest(place: str, value: Any, skip: set[int], names: Mapping[str, str], out: dict[str, str]) -> None:
    for path, leaf in _leaves(place, value, skip, depth=1):
        try:
            digest = hashlib.blake2b(pickle.dumps(leaf), digest_size=12).hexdigest()
        except Exception:  # noqa: S112 - what cannot be pickled cannot be compared here; the decoys still run
            continue
        for sym, name in names.items():
            path = path.replace(name, sym)
        out[path] = digest


def _shared_by(cls: type) -> dict[str, Any]:
    """What instances of ``cls`` share: data (not code) on it and its bases, and in the modules those are from."""
    out: dict[str, Any] = {}
    for c in cls.__mro__:
        if c.__module__ in ("builtins", "abc", "typing", "quantradar.quant.strategies.base"):
            continue
        spaces = ((f"{c.__name__}.", vars(c)), (f"{c.__module__}.", vars(sys.modules.get(c.__module__, object))))
        for prefix, space in spaces:
            for name, value in list(space.items()):
                if not name.startswith("__") and not isinstance(value, _CODE):
                    out[prefix + name] = value
    return out


def _nbytes(array: Any) -> int:
    size = array.memory_usage() if isinstance(array, pd.DataFrame) else array.nbytes
    return int(np.sum(size))


def _leaves(path: str, value: Any, skip: set[int], *, depth: int) -> Iterator[tuple[str, Any]]:
    if id(value) in skip or (isinstance(value, _ARRAYS) and _nbytes(value) > MAX_ARRAY_BYTES):
        return
    inside = _inside(path, value) if depth < MAX_DEPTH else None
    if inside is None:
        yield path, value
        return
    yield f"{path} (size)", len(inside)
    for at, item in inside.items():
        yield from _leaves(at, item, skip, depth=depth + 1)


def _inside(path: str, value: Any) -> dict[str, Any] | None:
    """What ``value`` holds, by where; None when it is looked at as a whole."""
    if isinstance(value, Mapping | list | tuple | collections.deque) and len(value) > MAX_ITEMS:
        return {f"{path} (items)": len(value)}
    if isinstance(value, Mapping):
        return {f"{path}[{k!r}]": v for k, v in value.items()}
    if isinstance(value, list | tuple | collections.deque):
        return {f"{path}[{i}]": v for i, v in enumerate(value)}
    if isinstance(value, types.FunctionType):  # a lambda that closed over a choice, or has it for a default
        cells = zip(value.__code__.co_freevars, value.__closure__ or (), strict=False)
        held = {f"{path}({name})": c.cell_contents for name, c in cells if _filled(c)}
        defaults = [*(value.__defaults__ or ()), *(value.__kwdefaults__ or {}).values()]
        code = {f"{path} (code)": f"{value.__module__}.{value.__qualname__}:{value.__code__.co_firstlineno}"}
        return {**code, **held, **{f"{path}(default {i})": v for i, v in enumerate(defaults)}}
    if isinstance(value, functools.partial):
        return {f"{path} (function)": value.func, f"{path} (arguments)": value.args, **value.keywords}
    if isinstance(value, types.MethodType):  # which method, and of what (the strategy itself is skipped)
        return {f"{path} (method)": value.__func__.__qualname__, f"{path} (of)": value.__self__}
    if isinstance(value, _WHOLE) or callable(value):
        return None
    attributes = _attributes(value)
    return {f"{path}.{k}": v for k, v in attributes.items()} if attributes else None


def _filled(cell: types.CellType) -> bool:
    try:
        return cell.cell_contents is not cell
    except ValueError:  # an empty cell
        return False


def _attributes(value: Any) -> dict[str, Any]:
    slots = [s for c in type(value).__mro__ for s in _slot_names(vars(c).get("__slots__", ()))]
    return {**{s: getattr(value, s) for s in slots if hasattr(value, s)}, **getattr(value, "__dict__", {})}


def _slot_names(slots: Any) -> list[str]:
    return [s for s in ((slots,) if isinstance(slots, str) else slots) if s not in ("__dict__", "__weakref__")]
