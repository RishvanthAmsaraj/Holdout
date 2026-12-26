"""The import contracts fail CLOSED (R1-17, R2-03, R3-12, R10-02): ``scripts/check_contracts.py``, the check CI runs
on its own before anything of the change runs, against copies of the tree with one thing planted in each."""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "check_contracts.py"
IMPORTS_A_BROKER = '"""probe"""\nimport quantradar.execution.brokers.probe_sim  # noqa: F401\n'


def _check() -> Any:
    spec = importlib.util.spec_from_file_location("check_contracts", SCRIPT)
    mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


def _run(tree: Path, *flags: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "--root", str(tree), *flags],
        cwd=tree,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    shutil.copytree(ROOT / "src", tmp_path / "src", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy(ROOT / "pyproject.toml", tmp_path / "pyproject.toml")
    (tmp_path / "src" / "quantradar" / "execution" / "brokers" / "probe_sim.py").write_text('"""probe broker"""\n')
    return tmp_path


def test_the_real_tree_keeps_every_contract(tree: Path) -> None:
    run = _run(tree, "--fresh")
    assert run.returncode == 0 and "import contracts: OK" in run.stdout, run.stdout + run.stderr
    assert "4 kept, 0 broken" in run.stdout


@pytest.mark.parametrize(
    "module",
    [
        "quantradar/execution/portfolio.py",
        "quantradar/app/probe.py",
        "quantradar/execution/risk/probe.py",
        "quantradar/radar/probe.py",
    ],
)
def test_new_module_importing_a_broker_breaks_the_contract(tree: Path, module: str) -> None:
    (tree / "src" / module).write_text(IMPORTS_A_BROKER)
    run = _run(tree)
    assert run.returncode == 1 and "Only the OMS imports broker adapters BROKEN" in run.stdout, run.stdout + run.stderr


@pytest.mark.parametrize(
    "module", ["quantradar/execution/__init__.py", "quantradar/autotrader.py", "quantradar/__main__.py"]
)
def test_importers_that_import_linter_sources_miss_are_found(tree: Path, module: str) -> None:
    """R2-03: the graph check covers EVERY module of the package, not the ones a contract lists."""
    path = tree / "src" / module
    original = path.read_text() if path.exists() else '"""probe"""\n'
    path.write_text(original + "import quantradar.execution.brokers.probe_sim  # noqa: F401\n")
    run = _run(tree)
    name = module.removesuffix(".py").replace("/", ".").removesuffix(".__init__")
    assert run.returncode == 1 and f"{name}: imports a broker adapter" in run.stderr, run.stdout + run.stderr


# ---------------------------------------------------------------- R10-02: what the graph tools would not see
def test_a_directory_without_an_init_cannot_hide_a_module(tree: Path) -> None:
    """import-linter skips a directory without ``__init__.py``, and Python imports from it all the same: an LLM SDK
    imported in ``risk/sub/_llm.py`` kept every contract."""
    hidden = tree / "src" / "quantradar" / "execution" / "risk" / "sub"
    hidden.mkdir()
    (hidden / "_llm.py").write_text("import anthropic\n")
    run = _run(tree)
    assert "4 kept, 0 broken" in run.stdout  # what the contracts alone say
    assert run.returncode == 1 and "execution/risk/sub/_llm.py: in quantradar/execution/risk/sub/" in run.stderr


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("sitecustomize.py", "src/ holds the quantradar package and nothing else"),
        ("apport_python_hook.py", "src/ holds the quantradar package and nothing else"),
        ("anthropic/__init__.py", "src/ holds the quantradar package and nothing else"),
        ("quantradar/execution/risk/fast.cpython-312-x86_64-linux-gnu.so", "an extension module"),
        ("quantradar/execution/risk/old.pyc", "bytecode"),
        ("quantradar/app/web/deep/er/x.py", "a directory without an __init__.py"),
    ],
)
def test_layout_refuses_what_the_graph_cannot_read(tree: Path, path: str, expected: str) -> None:
    mod = _check()
    assert mod.layout(tree / "src", fresh=True) == []
    planted = tree / "src" / path
    planted.parent.mkdir(parents=True, exist_ok=True)
    planted.write_text("")
    found = mod.layout(tree / "src")
    assert found and all(expected in p for p in found), found


def test_layout_refuses_symlinks_and_in_a_fresh_checkout_any_bytecode(tree: Path) -> None:
    mod = _check()
    cache = tree / "src" / "quantradar" / "core" / "__pycache__"
    cache.mkdir()
    (cache / "events.cpython-312.pyc").write_bytes(b"")  # an unchecked-hash .pyc would run in the source's place
    assert mod.layout(tree / "src") == []  # normal in a working tree
    assert mod.layout(tree / "src", fresh=True) == [
        "quantradar/core/__pycache__/events.cpython-312.pyc: bytecode, which Python can run instead of a source"
    ]
    (tree / "src" / "quantradar" / "elsewhere").symlink_to("/tmp")
    assert mod.layout(tree / "src") == ["quantradar/elsewhere: a symlink"]


@pytest.mark.parametrize(
    "line",
    [
        "import importlib\nx = importlib.import_module('anthropic')",
        "from importlib import import_module",
        "x = __import__('anthropic')",
        "exec('import anthropic')",
        "eval(\"__import__('openai')\")",
        "import runpy",
        "import builtins\nx = builtins.__import__('openai')",
    ],
)
def test_the_risk_engine_runs_no_code_by_name(tree: Path, line: str) -> None:
    """What no import graph shows (the contract keeps LLM SDKs out of the risk engine)."""
    mod = _check()
    assert mod.code_by_name(tree / "src") == []
    (tree / "src" / "quantradar" / "execution" / "risk" / "probe.py").write_text(line + "\n")
    assert mod.code_by_name(tree / "src"), line


# ---------------------------------------------------------------- R3-12: dynamic imports and attribute access
def test_no_module_but_the_oms_names_the_broker_package() -> None:
    assert _check().broker_references(ROOT / "src") == []


@pytest.mark.parametrize(
    "line",
    [
        'importlib.import_module("quantradar.execution.brokers." + name)',
        'getattr(quantradar.execution, "brokers")',
        "import quantradar.execution\nquantradar.execution.brokers.alpaca",
        "from .brokers import alpaca",
        "from . import brokers",
        "from ..execution.brokers.sim import SimulatedPaperBroker",
        'importlib.import_module(".brokers.alpaca", "quantradar.execution")',
    ],
)
def test_text_scan_catches_dynamic_broker_access(tree: Path, line: str) -> None:
    probe = tree / "src" / "quantradar" / "app" / "sneaky.py"
    probe.write_text(f'"""probe"""\nimport importlib\nimport quantradar\n{line}\n')
    assert _check().broker_references(tree / "src") == ["quantradar/app/sneaky.py"]
