"""The documentation is run, not only read: the quickstart, every example of the contributor guide, every command and
link, and that no source or dependency is missing from the notices."""

from __future__ import annotations

import asyncio
import importlib
import importlib.util
import pkgutil
import re
import shlex
import sys
import tomllib
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import numpy as np
import pandas as pd
import pytest
import typer.main
from fastapi.testclient import TestClient

import quantradar.radar.collectors as collectors
from quantradar.app.api import create_app
from quantradar.app.cli import app
from quantradar.app.demo import run_demo
from quantradar.core.clock import utcnow
from quantradar.core.config import RadarSettings, load_settings
from quantradar.core.events import RadarAlertEvent
from quantradar.radar.collectors.base import BaseCollector, CollectorContext

ROOT = Path(__file__).resolve().parents[1]
PAGES = [ROOT / n for n in ("README.md", "CONTRIBUTING.md", "SECURITY.md", "THIRD_PARTY_NOTICES.md")]
PAGES += sorted((ROOT / "docs").rglob("*.md"))
README, GUIDE = PAGES[0].read_text(), PAGES[1].read_text()


def blocks(text: str, language: str) -> list[str]:
    return re.findall(rf"```{language}\n(.*?)```", text, re.S)


@pytest.fixture(autouse=True)
def _elsewhere(data_dir: Path) -> None:
    """The examples record trials like any run: not in the data directory of whoever runs the tests."""


# ---------------------------------------------------------------------- the quickstart
def test_the_quickstart_is_short_and_works(tmp_path: Path) -> None:
    commands = [c.strip() for line in blocks(README, "sh")[0].splitlines() for c in line.split("&&") if c.strip()]
    ours = [shlex.split(c)[3:] for c in commands if c.startswith("uv run quantradar")]
    assert len(blocks(README, "sh")[0].strip().splitlines()) <= 5
    demo, serve = ours
    assert demo[:2] == ["demo", "--offline"] and serve[:2] == ["app", "serve"]
    assert demo[demo.index("--out") + 1] == serve[serve.index("--data-dir") + 1]  # the second shows the first's
    report = run_demo(tmp_path / "demo", bars=260)
    assert report.audit_ok
    page = TestClient(create_app(load_settings(None), data_dir=tmp_path / "demo"), base_url="http://127.0.0.1:8000")
    assert page.get("/").status_code == 200 and page.get("/api/portfolio").json()["fills"] == report.fills


# ---------------------------------------------------------------------- commands and links
def _tree(command: Any, path: tuple[str, ...] = ()) -> Iterator[tuple[tuple[str, ...], Any]]:
    if hasattr(command, "commands"):
        for name, sub in command.commands.items():
            yield from _tree(sub, (*path, name))
    else:
        yield path, command


def _mentioned() -> list[tuple[str, str]]:
    """Every ``quantradar ...`` command in a code block or between backquotes."""
    out = []
    for page in [*PAGES, ROOT / "SPEC.md"]:
        text = page.read_text()
        lines = [ln for lang in ("sh", "bash") for b in blocks(text, lang) for ln in b.splitlines()]
        lines += re.findall(r"`((?:uv run )?quantradar [^`\n]+)`", text)
        out += [(page.name, m.group(1)) for ln in lines if (m := re.search(r"\bquantradar ((?:[a-z][\w-]*).*)", ln))]
    return out


def test_every_command_that_is_mentioned_exists() -> None:
    known = {" ".join(path): cmd for path, cmd in _tree(typer.main.get_command(app))}
    groups = {k.split()[0] for k in known if " " in k}
    seen = 0
    for page, said in _mentioned():
        words = said.replace("…", " ").split("#")[0].split()
        name = " ".join(words[:2]) if words[0] in groups and len(words) > 1 else words[0]
        if name in groups or "/" in name or "|" in name or name.startswith("-"):
            continue
        assert name in known, f"{page}: quantradar {said}"
        options = {o for p in known[name].params for o in [*p.opts, *p.secondary_opts]} | {"--help"}
        for word in words:
            if word.startswith("--"):
                assert word.split("=")[0].rstrip(".,;)") in options, f"{page}: {name} has no {word}"
        seen += 1
    assert seen > 15


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
def test_every_link_leads_somewhere(page: Path) -> None:
    links = re.findall(r"\]\(([^)#\s]+)\)|src=\"([^\"]+)\"", page.read_text())
    for target in (a or b for a, b in links):
        if not target.startswith(("http", "mailto")):
            assert (page.parent / target).exists(), target


def test_the_layout_in_the_spec_is_the_layout() -> None:
    """Every module that SPEC 4.2 draws exists, and every module that exists is drawn."""
    tree = (ROOT / "SPEC.md").read_text().split("### 4.2 Repository layout", 1)[1].split("```")[1]
    package = tree.split("src/quantradar/", 1)[1].split("integrations/hermes", 1)[0]
    drawn = set(re.findall(r"\b\w+\.py\b", package))
    there = {p.name for p in (ROOT / "src" / "quantradar").rglob("*.py")} - {"__init__.py"}
    assert drawn == there, drawn ^ there


# ---------------------------------------------------------------------- the contributor guide's examples
@pytest.fixture
def example(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The example that defines ``name``, imported as a module of its own."""

    def load(name: str) -> ModuleType:
        [code] = [b for b in blocks(GUIDE, "python") if f"class {name}" in b]
        path = tmp_path / f"example_{name.lower()}.py"
        path.write_text(code)
        spec = importlib.util.spec_from_file_location(path.stem, path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, path.stem, module)
        spec.loader.exec_module(module)
        monkeypatch.syspath_prepend(str(tmp_path))  # an audit runs the strategy again in a fresh process
        return module

    return load


def test_the_strategy_example_passes_the_audits(example: Any) -> None:
    from quantradar.data_hub.synthetic import gbm
    from quantradar.quant.audit.lookahead import audit_all, strategy_factories
    from quantradar.quant.backtest.engine import BacktestEngine

    breakout = example("Breakout").Breakout
    report = audit_all(strategies=strategy_factories({"breakout": breakout}), cuts=2)
    assert report.passed, report.summary()
    assert len(BacktestEngine().run(breakout(), gbm(600, seed=1)).trades) >= 3


def test_the_allocator_example_spreads_the_target(example: Any) -> None:
    from quantradar.quant.allocators.base import Allocator, Constraints

    made = example("InverseRange").InverseRange()
    rng = np.random.default_rng(0)
    returns = pd.DataFrame({s: rng.normal(0, w, 200) for s, w in (("A", 0.01), ("B", 0.03), ("C", 0.02))})
    weights = made.weights(returns, Constraints(max_weight=0.45))
    assert isinstance(made, Allocator) and weights.sum() == pytest.approx(1.0) and weights.max() <= 0.45 + 1e-9
    assert weights["A"] > weights["C"] > weights["B"]


def test_the_collector_example_reads_its_source(example: Any) -> None:
    made = example("PuzzleCollector").PuzzleCollector()
    answer = httpx.MockTransport(lambda request: httpx.Response(200, json={"difficulty": "12.5", "more": "text"}))

    async def read() -> list[Any]:
        async with httpx.AsyncClient(transport=answer) as http:
            ctx = CollectorContext(settings=RadarSettings(), http=http, watchlist=[], now=utcnow, credentials={})
            return list(await made.fetch(ctx))

    [item] = asyncio.run(read())
    assert item.payload == {"difficulty": 12.5} and item.collector == "puzzle"


def test_the_sink_example_sends(example: Any) -> None:
    from quantradar.radar.sinks.base import SinkError

    module, lines = example("PrinterSink"), []
    alert = RadarAlertEvent(ts_event=utcnow(), as_of=utcnow(), source="test", kind="digest")
    asyncio.run(module.PrinterSink(lines.append).send(alert))
    assert len(lines) == 1 and "Daily radar digest" in lines[0]
    with pytest.raises(SinkError) as failed:
        asyncio.run(module.PrinterSink(None).send(alert))
    assert failed.value.retryable is False


# ---------------------------------------------------------------------- notices and terms
def test_every_dependency_is_in_the_notices() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    wanted = list(project["dependencies"])
    for extra, packages in project["optional-dependencies"].items():
        wanted += packages if extra != "all" else []
    listed = re.findall(r"^\| ([\w-]+) \| ([^|]+) \|", (ROOT / "THIRD_PARTY_NOTICES.md").read_text(), re.M)
    names = {re.split(r"[\[<>=~! ]", w)[0].lower() for w in wanted}
    assert names <= {n for n, _ in listed}, names - {n for n, _ in listed}
    assert not [n for n, licence in listed if "GPL" in licence or "Commons Clause" in licence]


def test_every_source_has_its_terms_said() -> None:
    for module in pkgutil.iter_modules(collectors.__path__):
        importlib.import_module(f"{collectors.__name__}.{module.name}")

    def kinds(base: type) -> Iterator[type]:
        for k in base.__subclasses__():
            yield k
            yield from kinds(k)

    ours = {
        k.id: k.terms_note for k in kinds(BaseCollector) if k.__module__.startswith("quantradar.") and "id" in vars(k)
    }  # type: ignore[attr-defined]
    page = (ROOT / "docs" / "data-terms.md").read_text()
    assert len(ours) == 18 and "Eighteen collectors" in README
    for name, terms in ours.items():
        assert terms and f"| `{name}` | {terms} |" in page, name
