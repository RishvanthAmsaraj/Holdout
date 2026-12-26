"""Packaging metadata and plane independence: every module imports with core dependencies only."""

import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OPTIONAL = [
    "yfinance",
    "ccxt",
    "edgar",
    "exchange_calendars",
    "mcp",
    "jwt",
    "openai",
    "anthropic",
    "google.genai",
    "alpaca",
    "torch",
    "riskfolio",
    "pypfopt",
    "ib_async",
]
# Modules that exist to wrap an optional extra; they may fail to import without it.
EXTRA_GATED = (
    "quantradar.radar.mcp",
    "quantradar.quant.ml.lstm_torch",
    "quantradar.execution.brokers.alpaca",
    "quantradar.execution.brokers.ccxt",
    "quantradar.execution.brokers.ibkr",
)


def test_project_metadata() -> None:
    meta = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    assert meta["name"] == "quantradar"
    assert meta["requires-python"] == ">=3.12"
    extras = meta["optional-dependencies"]
    assert {"data", "mcp", "ml", "portfolio", "brokers", "ibkr", "all"} <= set(extras)
    assert "llm" not in extras  # LLM adapters speak HTTP through httpx (a core dependency); no SDKs needed
    assert "ibkr" not in extras["all"][0]
    assert meta["license"] == "MIT"
    assert "MIT License" in (ROOT / "LICENSE").read_text()


BLOCKER = f"""
import importlib.abc, pkgutil, sys, importlib
BLOCK = {OPTIONAL!r}
class Blocker(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path, target=None):
        if any(name == b or name.startswith(b + ".") for b in BLOCK):
            raise ImportError(f"optional dependency blocked: {{name}}")
        return None
sys.meta_path.insert(0, Blocker())
import quantradar
GATED = {EXTRA_GATED!r}
failed = []
for mod in pkgutil.walk_packages(quantradar.__path__, "quantradar."):
    if any(mod.name == g or mod.name.startswith(g + ".") for g in GATED):
        continue
    try:
        importlib.import_module(mod.name)
    except Exception as exc:
        failed.append(f"{{mod.name}}: {{exc!r}}")
print("\\n".join(failed))
sys.exit(1 if failed else 0)
"""


def test_every_plane_imports_with_core_dependencies_only() -> None:
    result = subprocess.run([sys.executable, "-c", BLOCKER], capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
