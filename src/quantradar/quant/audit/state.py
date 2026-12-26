"""State a strategy keeps outside its instance (R3r5-02), found in fresh processes.

Every case of the look-ahead audit runs in one process, each on a fresh instance, so the audit can vouch only for
a strategy that keeps no state outside the instance (the contract: ``prepare`` starts a run). ``state_carryover``
checks that contract directly: in fresh processes, it runs the strategy on the bars and then on the bars changed
after a cut, and separately on the changed bars alone; if the two results for the changed bars differ, an
earlier run changed a later one (a module-level memo cache, a class attribute), and the audit's comparisons
mean nothing. Certification and ``audit_all`` run it; ``audit_universe`` alone does not.

A fresh process still shares the disk (and any store outside it) with the research before it, so a cache on
disk keyed by the symbol and the dates would hand every run the same entry (R3r6-02). So every run, in the
audit and in the state check, gets symbol names no run has used before (``SPY`` becomes ``SPY.qa<token>``,
its radar signals with it), and a cache keyed by symbol can serve none of them: within the state check's
first process both runs share their names, so a cache that carries the first run's results into the second
is caught as well. A strategy that decides differently under other names (one that trades a list of symbols
it names) is audited under its own names instead, where such a cache would go unseen. A cache keyed by the
content of the data it was computed from is safe; one keyed by the dates alone is beyond the check: keep
caches content-keyed.

A fresh process imports the strategy from disk. If that is no longer the code this process runs (a plugin edited
in an editor while a notebook keeps the old module), the check would vouch for another program, so the fresh
process compares versions first and ``CodeChanged`` says so (R3r7-05).
"""

from __future__ import annotations

import contextlib
import importlib
import os
import pickle
import select
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import IO, Any, cast

import numpy as np
import pandas as pd

from quantradar.core.events import RadarSignalEvent
from quantradar.core.types import Direction
from quantradar.quant.audit.perturb import (
    Finding,
    as_arrays,
    fresh_names,
    perturb_after,
    perturb_radar_after,
    renamed_bars,
    synthetic_radar,
)
from quantradar.quant.strategies import CodeChanged
from quantradar.quant.strategies.base import (
    RadarHistory,
    Strategy,
    VectorizedStrategy,
    own_copy,
    params_of,
    reads_radar,
    replay_decisions,
    universe_targets,
    with_symbol,
)

STATE_CHECK_TIMEOUT_S = 600.0


class StateCheckUnavailable(RuntimeError):
    """The strategy cannot be rebuilt in a fresh process (a class defined in a notebook or inside a function, a
    member id no importable class stands behind, parameters that do not rebuild it), or the fresh process could
    not run: the check for state kept outside the instance did not run."""


def _locate(cls: type) -> tuple[str, str] | None:
    """Where a fresh process finds ``cls``: its module and qualified name, if importing them gives it back."""
    module, qualname = cls.__module__, cls.__qualname__
    if module == "__main__" or "<locals>" in qualname:
        return None
    try:
        found: Any = importlib.import_module(module)
        for part in qualname.split("."):
            found = getattr(found, part)
    except (ImportError, AttributeError):
        return None
    return (module, qualname) if found is cls else None


def _blueprint(strategy: Strategy) -> dict[str, Any] | None:
    """What a fresh process needs to rebuild ``strategy``: its class's import path, its parameters, the version of
    its code (None when that cannot be verified), every registered strategy id a composite may build a member from,
    and the import path."""
    from quantradar.quant.strategies import loaded_version, strategy_classes

    where = _locate(type(strategy))
    if where is None:
        return None
    registry = {sid: loc for sid, cls in strategy_classes().items() if (loc := _locate(cls)) is not None}
    cwd = os.getcwd()
    return {
        "class": where,
        "params": params_of(strategy),
        "version": loaded_version(strategy),
        "registry": registry,
        "sys_path": [p or cwd for p in sys.path],  # "" is the working directory, here and now
        "cwd": cwd,
    }


def _resolve(module: str, qualname: str) -> Any:
    found: Any = importlib.import_module(module)
    for part in qualname.split("."):
        found = getattr(found, part)
    return found


def run_outputs(
    factory: Callable[[], Strategy],
    frames: dict[str, pd.DataFrame],
    radar: Sequence[RadarSignalEvent],
    shown: Sequence[str] | None = None,
) -> dict[str, np.ndarray]:
    """Everything a run produces that the audit compares: every symbol's prepared features (one instance, as
    the event path prepares them), the event path's decisions (targets and order prices) and the vectorised
    targets, each on a fresh instance. ``shown``: the symbols' names in the keys, in order (the bars may run
    under other names)."""
    out: dict[str, np.ndarray] = {}
    one = factory()
    for sym, frame in zip(shown or list(frames), frames.values(), strict=True):
        for col, arr in as_arrays(one.prepare(own_copy(frame))).items():
            out[f"feature {col!r} of {sym}"] = np.asarray(arr)
    out["event-path targets and order prices"] = replay_decisions(factory(), frames, radar=radar)
    probe = factory()
    if isinstance(probe, VectorizedStrategy) and (not reads_radar(probe) or isinstance(probe, RadarHistory)):
        out["vectorised targets"] = universe_targets(probe, frames, radar=radar if reads_radar(probe) else ())
    return out


def _outputs_after(
    blueprint: Mapping[str, Any],
    runs: Sequence[tuple[dict[str, pd.DataFrame], list[RadarSignalEvent], list[str]]],
) -> dict[str, np.ndarray]:
    """In a fresh interpreter: rebuild the strategy from ``blueprint`` and run it on each (bars, radar, symbols
    shown) of ``runs`` in turn, returning what the last run produced. One instance is built before the runs,
    so state set up once on construction (not from data) is the same in every process."""
    for path in reversed(blueprint["sys_path"]):
        if path not in sys.path:
            sys.path.insert(0, path)
    try:
        os.chdir(blueprint["cwd"])
        import quantradar.quant.strategies as strategies

        classes = {sid: _resolve(*loc) for sid, loc in blueprint["registry"].items()}
        strategies.strategy_classes = lambda: dict(classes)  # this process only
        cls = _resolve(*blueprint["class"])
        params = dict(blueprint["params"])

        def factory() -> Strategy:
            return cast("Strategy", cls(**params))

        one = factory()
        if blueprint["version"] is not None:
            strategies.same_code(cast("Any", one), blueprint["version"])
    except CodeChanged:
        raise
    except Exception as exc:  # cannot rebuild it here: the check cannot run
        raise StateCheckUnavailable(f"{type(exc).__name__}: {str(exc)[:200]}") from None
    out: dict[str, np.ndarray] = {}
    for frames, radar, shown in runs:
        out = run_outputs(factory, frames, radar, shown)
    return out


# Where the runs happen. Not ``multiprocessing``: its spawn and fork-server children import the caller's main
# script again (``__mp_main__``), so a research script without a ``__name__`` guard would rerun itself there,
# warm every cache before the task, and make the check pass whatever the strategy keeps. Instead, a helper
# interpreter that has imported this module and nothing of the caller's forks one child per task (POSIX): each
# child is as fresh as a new interpreter, at the cost of a fork. Where there is no fork, each task gets a new
# interpreter. BLAS runs single-threaded in both, so forking is safe and the two runs compare like for like.
_CHILD = "from quantradar.quant.audit.state import _child_main; _child_main()"
_ZYGOTE = "from quantradar.quant.audit.state import _zygote_main; _zygote_main()"
_SINGLE_THREADED = {"OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1", "MKL_NUM_THREADS": "1"}
_ZYGOTE_LOCK = threading.Lock()
_ZYGOTE_PROC: dict[int, subprocess.Popen[bytes]] = {}  # by the pid of the process that started it


def _outcome(payload: bytes) -> bytes:
    """Run one pickled (blueprint, runs) task here; the pickled outcome: ("ok", outputs), ("unavailable", why),
    ("changed", why) or ("error", what it raised, as text: a plugin's exception may not pickle)."""
    outcome: tuple[str, Any]
    try:
        blueprint, runs = pickle.loads(payload)  # noqa: S301 - written by the process that started this one
        outcome = ("ok", _outputs_after(blueprint, runs))
    except StateCheckUnavailable as exc:
        outcome = ("unavailable", str(exc))
    except CodeChanged as exc:
        outcome = ("changed", str(exc))
    except BaseException as exc:
        outcome = ("error", f"{type(exc).__name__}: {str(exc)[:200]}")
    return pickle.dumps(outcome)


def _private_stdout() -> IO[bytes]:
    """The result channel: the original stdout, private; anything printed goes to stderr from here on."""
    channel = os.fdopen(os.dup(1), "wb")
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    return channel


def _child_main() -> None:
    """A new interpreter's one task: the pickled task on stdin, the pickled outcome on stdout."""
    channel = _private_stdout()
    channel.write(_outcome(sys.stdin.buffer.read()))
    channel.close()


def _zygote_main() -> None:
    """The helper: read length-prefixed tasks from stdin, fork a child for each, write its length-prefixed
    outcome to stdout. It exits when its stdin closes (its parent is gone)."""
    channel = _private_stdout()
    tasks = sys.stdin.buffer
    while True:
        header = tasks.read(8)
        if len(header) < 8:
            return
        payload = tasks.read(int.from_bytes(header, "little"))
        read_end, write_end = os.pipe()
        pid = os.fork()
        if pid == 0:  # the child: a fresh copy of this helper, one task, then gone
            os.close(read_end)
            with os.fdopen(write_end, "wb") as out:
                out.write(_outcome(payload))
            os._exit(0)
        os.close(write_end)
        with os.fdopen(read_end, "rb") as answer:
            result = answer.read()
        os.waitpid(pid, 0)
        channel.write(len(result).to_bytes(8, "little") + result)
        channel.flush()


def _read_exactly(stream: IO[bytes], n: int, deadline: float) -> bytes:
    fd, out = stream.fileno(), b""
    while len(out) < n:
        left = deadline - time.monotonic()
        if left <= 0 or not select.select([fd], [], [], left)[0]:
            raise TimeoutError
        chunk = os.read(fd, n - len(out))
        if not chunk:
            raise EOFError
        out += chunk
    return out


def _via_zygote(payload: bytes, deadline: float) -> bytes:
    with _ZYGOTE_LOCK:
        proc = _ZYGOTE_PROC.get(os.getpid())
        if proc is None or proc.poll() is not None:
            proc = subprocess.Popen(
                [sys.executable, "-P", "-c", _ZYGOTE],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env={**os.environ, **_SINGLE_THREADED},
                start_new_session=True,  # its own process group: a timeout ends the helper and its child
            )
            _ZYGOTE_PROC[os.getpid()] = proc
        assert proc.stdin is not None and proc.stdout is not None
        try:
            proc.stdin.write(len(payload).to_bytes(8, "little") + payload)
            proc.stdin.flush()
            size = int.from_bytes(_read_exactly(proc.stdout, 8, deadline), "little")
            return _read_exactly(proc.stdout, size, deadline)
        except (OSError, TimeoutError, EOFError) as exc:
            with contextlib.suppress(OSError):
                os.killpg(proc.pid, signal.SIGKILL)
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                proc.wait(timeout=5)  # reaped, not left a zombie (N2)
            _ZYGOTE_PROC.pop(os.getpid(), None)
            raise StateCheckUnavailable(f"the fresh process did not finish: {type(exc).__name__}") from None


def _via_new_interpreter(payload: bytes, deadline: float) -> bytes:
    try:
        done = subprocess.run(
            [sys.executable, "-P", "-c", _CHILD],
            input=payload,
            capture_output=True,
            timeout=max(0.001, deadline - time.monotonic()),
            check=False,
            env={**os.environ, **_SINGLE_THREADED},
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise StateCheckUnavailable(f"the fresh process did not finish: {type(exc).__name__}") from None
    if not done.stdout:
        tail = done.stderr.decode(errors="replace").strip().splitlines()[-1:] or [f"exit {done.returncode}"]
        raise StateCheckUnavailable(f"the fresh process gave no result ({tail[0][:200]})")
    return done.stdout


def _in_fresh_process(task: tuple[Mapping[str, Any], Sequence[Any]], deadline: float) -> dict[str, np.ndarray]:
    """Run one task in a process that holds nothing of this one's memory, by ``deadline`` (monotonic)."""
    payload = pickle.dumps(task)
    answer = _via_zygote(payload, deadline) if hasattr(os, "fork") else _via_new_interpreter(payload, deadline)
    try:
        status, value = pickle.loads(answer)  # noqa: S301 - written by the child this call started
    except Exception:
        raise StateCheckUnavailable("the fresh process gave no readable result") from None
    if status == "unavailable":
        raise StateCheckUnavailable(str(value))
    if status == "changed":
        raise CodeChanged(str(value))
    if status == "error":
        raise RuntimeError(str(value))
    return cast("dict[str, np.ndarray]", value)


def mismatch(a: Mapping[str, np.ndarray], b: Mapping[str, np.ndarray]) -> str | None:
    """The first output that differs between two runs on the same data, if any."""
    for key in sorted(set(a) | set(b)):
        if key not in a or key not in b:
            return key
        x, y = np.asarray(a[key]), np.asarray(b[key])
        if x.shape != y.shape:
            return key
        try:
            same = bool(np.array_equal(x, y, equal_nan=True))
        except TypeError:  # not numeric: NaN cannot occur
            same = bool(np.array_equal(x, y))
        if not same:
            return key
    return None


def state_carryover(
    name: str,
    factory: Callable[[], Strategy],
    frames: Mapping[str, pd.DataFrame],
    *,
    seed: int = 0,
    radar: Sequence[RadarSignalEvent] | None = None,
) -> Finding | None:
    """Does a run's result depend on an earlier run in the same process (R3r5-02)? The audit runs every case in
    one process, so a strategy that keeps state outside its instance (a module-level memo cache keyed by symbol
    and dates, a class attribute) can hand the unchanged bars' results to the changed ones, and no comparison
    then shows a leak. In two fresh processes, run the strategy (rebuilt from its class and parameters) on the
    bars and then on the bars changed after the middle cut, and on the changed bars alone: the second results
    must be identical. A Finding when they differ, or when a run raises; None when they agree. Raises
    ``StateCheckUnavailable`` when the strategy cannot be rebuilt in a fresh process, and ``CodeChanged`` when one
    would run other code than this process does."""
    universe = {str(sym): with_symbol(f, str(sym)) for sym, f in frames.items()}
    strategy = factory()
    blueprint = _blueprint(strategy)
    if blueprint is None:
        raise StateCheckUnavailable(
            f"{type(strategy).__qualname__} cannot be imported by name in a fresh process (defined in a notebook, "
            "a function or exec'd code)"
        )
    cut = max(1, len(next(iter(universe.values()))) // 2)
    rng = np.random.default_rng(seed)
    changed = {sym: perturb_after(f, cut, "perturb", rng) for sym, f in universe.items()}
    history: list[RadarSignalEvent] = []
    changed_history: list[RadarSignalEvent] = []
    if reads_radar(strategy):
        for i, (sym, frame) in enumerate(universe.items()):
            given = [s for s in radar if s.symbol == sym] if radar is not None else None
            own = given if given is not None else synthetic_radar(frame, np.random.default_rng(seed + 1 + i))
            history += own
            changed_history += perturb_radar_after(own, frame, cut, Direction.LONG)
    symbols = list(universe)
    # Under names no run has used (R3r6-02), so a cache on disk keyed by symbol serves neither process: the first
    # process's two runs share theirs (a cache that carries the first run into the second is caught), the second
    # process has its own. Under the symbols' own names when the strategy decides differently under others.
    if _names_matter(factory, universe, history):
        first_names = second_names = None
    else:
        first_names, second_names = fresh_names(symbols), fresh_names(symbols)
    tasks = [
        (
            blueprint,
            [
                (*renamed_bars(universe, history, first_names), symbols),
                (*renamed_bars(changed, changed_history, first_names), symbols),
            ],
        ),
        (blueprint, [(*renamed_bars(changed, changed_history, second_names), symbols)]),
    ]
    try:
        deadline = time.monotonic() + STATE_CHECK_TIMEOUT_S  # one budget for the whole check (N2)
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.map(lambda task: _in_fresh_process(task, deadline), tasks)
    except (StateCheckUnavailable, CodeChanged):
        raise
    except Exception as exc:
        return Finding(name, "state", cut, "carryover", -1, f"raised {exc}"[:240])
    differs = mismatch(first, second)
    if differs is None:
        return None
    return Finding(
        name,
        "state",
        cut,
        "carryover",
        -1,
        f"the {differs} on bars changed after {cut} differ when the same process ran the unchanged bars first: "
        "the strategy keeps state outside the instance (a module-level cache, a class attribute, a cache on "
        "disk keyed by symbol), or its results depend on the symbols' names, so the audit, which runs every "
        "case in one process, cannot vouch for it",
    )


def _names_matter(
    factory: Callable[[], Strategy], frames: Mapping[str, pd.DataFrame], radar: Sequence[RadarSignalEvent]
) -> bool:
    """Does the strategy decide differently when its symbols have other names (one that trades a list of
    symbols it names)? Then it is checked under its own names. A run that raises under other names counts."""
    own = run_outputs(factory, dict(frames), radar)
    try:
        renamed, sigs = renamed_bars(frames, radar, fresh_names(frames))
        other = run_outputs(factory, renamed, sigs, list(frames))
    except Exception:
        return True
    return mismatch(own, other) is not None
