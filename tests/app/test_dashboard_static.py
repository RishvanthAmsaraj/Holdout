"""The dashboard's own rules, checked on its files: nothing is loaded from elsewhere, no text can become markup, every
limit and every rule is said in words, and what is not ours carries its licence."""

from __future__ import annotations

import ast
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from quantradar import NAME
from quantradar.app.api import create_app
from quantradar.app.api.main import WEB_DIR
from quantradar.app.api.security import CSP
from quantradar.core.config import RiskLimitsSettings, Settings

STATIC = WEB_DIR / "static"
OURS = sorted((STATIC / "js").rglob("*.js"))
PAGE = (WEB_DIR / "index.html").read_text()
RULES = WEB_DIR.parents[1] / "execution" / "risk" / "rules.py"
MARKUP = ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function", "srcdoc")


def test_the_content_policy_lets_nothing_in_from_elsewhere() -> None:
    assert "default-src 'none'" in CSP and "script-src 'self'" in CSP and "style-src 'self'" in CSP
    assert "unsafe" not in CSP and "http" not in CSP


def test_the_page_has_no_inline_code_and_loads_only_its_own_files() -> None:
    assert not re.search(r"<script(?![^>]*\bsrc=)", PAGE) and "<style" not in PAGE
    assert not re.search(r"\s(style|on\w+)=", PAGE)
    own = re.findall(r'(?:src|href)="(static/[^"]+)"', PAGE)
    assert len(own) >= 5
    for path in own:
        assert (WEB_DIR / path).is_file(), path
    outside = re.findall(r'(?:src|href)="(https?:[^"]+)"', PAGE)
    assert outside == ["https://www.tradingview.com/"]  # a link the chart library's licence asks for


@pytest.mark.parametrize("path", OURS, ids=lambda p: p.relative_to(STATIC).as_posix())
def test_no_text_can_become_markup_or_code(path: Path) -> None:
    code = re.sub(r"//.*", "", path.read_text())
    for forbidden in MARKUP:
        assert forbidden not in code, forbidden
    for source in re.findall(r'from "([^"]+)"', code):
        assert source.startswith("./") or source.startswith("../"), source
        assert (path.parent / source).resolve().is_file(), source
    assert not re.search(r"https?://(?!www\.w3\.org/2000/svg)", code)


def test_every_module_parses() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    for path in OURS:
        check = [node, "--check", "--input-type=module"]
        done = subprocess.run(check, input=path.read_text(), capture_output=True, text=True, check=False)
        assert done.returncode == 0, (path.name, done.stderr[:400])


def test_the_desk_knows_when_the_exchange_is_shut() -> None:
    """The exchange's own published days, two years of them with every kind of exception."""
    days = {
        2026: ("01-01", "01-19", "02-16", "04-03", "05-25", "06-19", "07-03", "09-07", "11-26", "12-25"),
        2027: ("01-01", "01-18", "02-15", "03-26", "05-31", "06-18", "07-05", "09-06", "11-25", "12-24"),
    }
    shut = [f"{year}-{day}" for year, of in days.items() for day in of]
    early = ["2026-11-27", "2026-12-24", "2027-11-26"]
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    asked = """
    const [shut, early] = [[], []];
    for (let t = Date.UTC(2026, 0, 1); t <= Date.UTC(2027, 11, 31); t += 86400000) {
      const day = new Date(t).toISOString().slice(0, 10);
      if (holiday(day)) shut.push(day);
      if (closing(day) < 960) early.push(day);
    }
    console.log(JSON.stringify([shut, early, holiday("2026-12-25")]));
    """
    code = (STATIC / "js" / "exchange.js").read_text() + asked
    done = subprocess.run([node, "--input-type=module"], input=code, capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr[:400]
    assert json.loads(done.stdout) == [shut, early, "Christmas"]


def test_no_module_is_left_over() -> None:
    reached, todo = set(), [STATIC / "js" / "app.js"]
    while todo:
        path = todo.pop().resolve()
        if path not in reached:
            reached.add(path)
            todo += [path.parent / source for source in re.findall(r'from "([^"]+)"', path.read_text()[:4000])]
    assert {p.resolve() for p in OURS} <= reached


def test_every_limit_is_shown_in_words() -> None:
    shown = (STATIC / "js" / "views" / "risk.js").read_text()
    for name in RiskLimitsSettings.model_fields:
        assert re.search(rf"^\s+{name}: \[", shown, re.M), name


def test_every_rule_of_the_risk_engine_is_shown_in_words() -> None:
    """One that is missing here would be shown under its own name; one that is gone would be a word for nothing."""
    rules = set(re.findall(r"^  (\w+): \[", (STATIC / "js" / "limits.js").read_text(), re.M))
    tree = ast.parse(RULES.read_text())
    spelled = {n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
    engine = {n for n in spelled if re.fullmatch(r"[a-z]+(_[a-z]+)*", n)}
    assert rules - {"sizing"} <= engine, rules - engine
    named = re.findall(r'(?:_ok|_no|_soft|_hard|passed|failed|result|check)\w*\(\s*"([a-z_]+)"', RULES.read_text())
    assert set(named) <= rules, set(named) - rules


def test_what_is_not_ours_carries_its_licence() -> None:
    chart = STATIC / "vendor" / "lightweight-charts"
    assert "Apache License" in (chart / "LICENSE").read_text()
    [library] = chart.glob("*.js")
    assert "Copyright (c) 2026 TradingView, Inc." in library.read_text()[:400]
    assert "SIL Open Font License" in (STATIC / "fonts" / "special-gothic-OFL.txt").read_text()
    allowed = {"special-gothic.woff2", "special-gothic-OFL.txt", library.name, "LICENSE"}
    assert {p.name for p in STATIC.rglob("*") if p.is_file() and "js" not in p.parent.parts[-2:]} <= allowed | {
        "app.css", "app.webmanifest", "mark.png", "mark.svg", "wordmark.svg",
    }  # fmt: skip


def test_every_icon_that_is_asked_for_is_drawn() -> None:
    drawn = set(re.findall(r'^  (\w+): "M', (STATIC / "js" / "icons.js").read_text(), re.M))
    code = "".join(p.read_text() for p in OURS)
    asked = set(re.findall(r'(?:icon\(|mark: )"(\w+)"', code))
    shell = (STATIC / "js" / "app.js").read_text()
    places = shell[shell.index("const PLACES") : shell.index("const LOOKS")]
    asked |= set(re.findall(r'\["\w+", "[\w ]+", "(\w+)"\]', places))
    assert asked and asked <= drawn, asked - drawn


def test_the_page_says_what_it_does_as_the_server_wants_it(tmp_path: Path) -> None:
    """Each thing the page can do goes with the header that names it, or the server refuses it."""
    app = create_app(Settings(data_dir=tmp_path), data_dir=tmp_path)
    c = TestClient(app, base_url="http://127.0.0.1:8000")
    code = "\n".join(p.read_text() for p in OURS)
    named = set(re.findall(r'"X-Holdout-Action": "([a-z-]+)"', code))
    posts = {p for p, ops in app.openapi()["paths"].items() if "post" in ops}
    wanted = {str(c.post(p, json={}).json()["detail"]).rsplit(": ", 1)[-1] for p in posts}
    assert len(posts) == 6 and named == wanted


def test_glass_is_frosted_where_it_cannot_bend() -> None:
    """Only Chromium takes a lens for a backdrop. Elsewhere it would draw nothing at all, so it is switched on by the
    script, over a blur that every browser knows."""
    css = (STATIC / "css" / "app.css").read_text()
    glass = css[css.index("\n.glass {") : css.index("\n.glass.bent {")]
    assert "backdrop-filter: blur(" in glass and "var(--lens)" not in glass
    assert css.count("var(--lens)") == 2 and "prefers-reduced-motion" in css


def test_it_goes_by_its_name() -> None:
    assert f"<title>{NAME}</title>" in PAGE and f'aria-label="{NAME}"' in PAGE
    assert "Quant" + "Radar" not in "".join(p.read_text() for p in OURS) + PAGE
