#!/usr/bin/env python3
"""The import contracts, checked from the source alone: nothing of the checked code runs (Phase 1 review R1-17,
R2-03, R3-12, R10-02).

    python -I scripts/check_contracts.py [--root CHECKOUT] [--fresh]

The first layer of the order firewall is that the risk engine cannot import an LLM SDK and that only the OMS
imports a broker adapter. CI runs this on its own, before any step that runs the change's code, in an environment
that holds only the locked third-party packages: the project is not installed and ``src/`` is on no interpreter's
path, so nothing in ``src/`` can decide the result. In order:

1. **Layout.** The graph tools follow regular packages only. A directory without ``__init__.py`` is invisible to
   them, yet Python imports from it (a namespace package), so a module there would escape every contract; so
   would an extension module, sourceless bytecode or a symlink. ``src/`` itself may hold the package and nothing
   else: an editable install puts it on every interpreter's path, where ``src/sitecustomize.py`` would run first.
   ``--fresh`` (CI, a new checkout) also refuses any bytecode: Python runs an unchecked ``.pyc`` unread.
2. **Contracts.** import-linter, with the contracts in ``pyproject.toml``, on a copy of the package in an otherwise
   empty directory (it puts the working directory first on its path).
3. **Brokers.** Every module that imports a broker adapter is the OMS or the broker package itself: this covers
   modules import-linter's source lists do not name (the ``execution`` package's own ``__init__``, a new top-level
   module). A text scan then finds the broker package named in a string or reached as an attribute.
4. **No code by name in the risk engine**: ``importlib``, ``__import__``, ``eval``, ``exec`` and the like there would
   import what no graph shows.

These are static checks. A name assembled at run time is beyond them; what holds then is the runtime firewall:
only the RiskEngine can mint an ``ApprovedOrder``, and every broker refuses anything else.
"""

from __future__ import annotations

import argparse
import ast
import os
import re
import shutil
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

PACKAGE = "quantradar"
RISK = ("execution", "risk")
OMS = "quantradar.execution.oms"
BROKERS = "quantradar.execution.brokers"
NATIVE = {".so", ".pyd", ".dylib", ".dll"}
BROKER_REF = re.compile(
    r"execution[./]brokers|execution\s*\)\s*\.\s*brokers|[\"']brokers[\"']"
    r"|from\s+\.+\s*(?:brokers\b|import\s+[^\n]*\bbrokers\b)|from\s+\.+brokers"  # relative imports (R4-09)
    r"|[\"']\.+(?:execution\.)?brokers\b"  # import_module(".brokers.alpaca", "quantradar.execution")
)
DYNAMIC_MODULES = {"importlib", "imp", "runpy", "pkgutil", "ctypes", "cffi", "code", "codeop"}
DYNAMIC_NAMES = {"__import__", "eval", "exec", "compile", "__builtins__", "__loader__"}


def _walk(directory: Path) -> Iterator[Path]:
    for path in sorted(directory.iterdir()):
        yield path
        if path.is_dir() and not path.is_symlink():
            yield from _walk(path)


def layout(src: Path, *, fresh: bool = False) -> list[str]:
    """Everything below ``src/`` the graph tools would not see, or that does not belong there."""
    out = [
        f"{path.name}: src/ holds the {PACKAGE} package and nothing else"
        for path in sorted(src.iterdir())
        if path.name not in {PACKAGE, "__pycache__"}
    ]
    package = src / PACKAGE
    if not (package / "__init__.py").is_file():
        return [*out, f"{PACKAGE}: no package here"]
    for path in _walk(src):
        rel = path.relative_to(src).as_posix()
        if path.is_symlink():
            out.append(f"{rel}: a symlink")
        elif path.is_dir():
            continue
        elif path.suffix in NATIVE:
            out.append(f"{rel}: an extension module, which no import graph can read")
        elif path.suffix == ".pyc" and (fresh or path.parent.name != "__pycache__"):
            out.append(f"{rel}: bytecode, which Python can run instead of a source")
        elif path.suffix == ".py" and package in path.parents:
            bare = next((d for d in path.parents if package in d.parents and not (d / "__init__.py").is_file()), None)
            if bare is not None:
                out.append(f"{rel}: in {bare.relative_to(src).as_posix()}/, a directory without an __init__.py")
    return out


def broker_importers(graph: object) -> list[str]:
    """Every module that imports a broker adapter without being the OMS or the broker package itself."""
    targets = {BROKERS} | graph.find_descendants(BROKERS)  # type: ignore[attr-defined]
    importers = {i for t in targets for i in graph.find_modules_that_directly_import(t)}  # type: ignore[attr-defined]
    return sorted(m for m in importers if m not in (OMS, BROKERS) and not m.startswith((f"{OMS}.", f"{BROKERS}.")))


def broker_references(src: Path) -> list[str]:
    """Source files outside the OMS and the broker package that mention the broker package at all: catches
    ``importlib.import_module("quantradar.execution.brokers." + name)``, ``getattr(execution, "brokers")`` and
    attribute access after ``import quantradar.execution``, which no import graph sees, and relative names."""
    package = src / PACKAGE
    brokers = package / "execution" / "brokers"
    out = []
    for path in sorted(package.rglob("*.py")):
        if path == package / "execution" / "oms.py" or brokers in path.parents:
            continue
        if BROKER_REF.search(path.read_text(encoding="utf-8", errors="replace")):
            out.append(path.relative_to(src).as_posix())
    return out


def code_by_name(src: Path) -> list[str]:
    """Places in the risk engine that import or run code by name."""
    out = []
    for path in sorted((src / PACKAGE).joinpath(*RISK).rglob("*.py")):
        rel = path.relative_to(src).as_posix()
        for node in ast.walk(ast.parse(path.read_bytes())):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [a.name.split(".")[0] for a in node.names if a.name.split(".")[0] in DYNAMIC_MODULES]
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                names = [m for m in [node.module.split(".")[0]] if m in DYNAMIC_MODULES]
            elif isinstance(node, ast.Name) and node.id in DYNAMIC_NAMES:
                names = [node.id]
            elif isinstance(node, ast.Attribute) and node.attr in DYNAMIC_NAMES - {"compile"}:
                names = [node.attr]
            out += [f"{rel}:{getattr(node, 'lineno', 0)}: {name}" for name in names]
    return out


def contracts(root: Path) -> list[str]:
    """import-linter and the broker graph, on a copy of the package alone in an empty directory."""
    import grimp
    from importlinter.cli import lint_imports

    here = os.getcwd()
    with tempfile.TemporaryDirectory() as tmp:
        only_sources = shutil.ignore_patterns("__pycache__", "*.pyc")
        shutil.copytree(root / "src" / PACKAGE, Path(tmp) / PACKAGE, ignore=only_sources)
        os.chdir(tmp)
        try:
            out = ["import-linter: a contract is broken (above)"] * (
                lint_imports(config_filename=str(root / "pyproject.toml"), no_cache=True) != 0
            )
            if tmp not in sys.path:
                sys.path.insert(0, tmp)
            graph = grimp.build_graph(PACKAGE, cache_dir=None)
        finally:
            os.chdir(here)
            sys.path[:] = [p for p in sys.path if p != tmp]
    return out + [f"{m}: imports a broker adapter; only the OMS may" for m in broker_importers(graph)]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check the import contracts from the source alone.")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--fresh", action="store_true", help="a new checkout: refuse any bytecode below src/")
    args = parser.parse_args(argv)
    root = args.root.resolve()
    src = root / "src"
    problems = [f"src/{p}" for p in layout(src, fresh=args.fresh)]
    problems += contracts(root)
    problems += [f"src/{p}: names the broker package; only the OMS may" for p in broker_references(src)]
    problems += [f"src/{p} in the risk engine: it may not import or run code by name" for p in code_by_name(src)]
    for p in problems:
        print(p, file=sys.stderr)
    print("import contracts: " + (f"{len(problems)} problem(s)" if problems else "OK"))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
