"""``quantradar demo``: fixtures and synthetic prices through every plane, offline, each stage on record (VR-5)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from typer.testing import CliRunner

from quantradar.app.cli import app
from quantradar.app.demo import DemoReport, run_demo
from quantradar.core.audit import AuditVault
from quantradar.execution.records import compare
from quantradar.execution.store import ExecutionStore


@pytest.fixture(scope="module")
def demo(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, DemoReport]:
    out = tmp_path_factory.mktemp("demo") / "data"
    return out, run_demo(out, bars=300)


def rows(path: Path, sql: str) -> int:
    with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as conn:
        return int(conn.execute(sql).fetchone()[0])


def test_every_stage_leaves_its_records(demo: tuple[Path, DemoReport]) -> None:
    out, report = demo
    assert report.fixture_signals > 5 and report.synthetic_signals > 50
    assert rows(out / "radar.db", "SELECT count(*) FROM signals") == report.radar_signals
    assert (
        report.trials == 9 and rows(out / "research" / "certifications.db", "SELECT count(*) FROM certifications") == 1
    )
    assert report.decisions["APPROVE"] == report.fills == rows(out / "execution.db", "SELECT count(*) FROM fills") > 100
    assert rows(out / "journal.db", "SELECT count(*) FROM episodes") == report.episodes > 20
    assert set(report.stages) == {"radar.signal", "risk.evaluation", "order.transition", "order.fill"}
    assert report.stages["risk.evaluation"] == sum(report.decisions.values())
    assert report.stages["order.fill"] == report.fills and min(report.stages.values()) > 0


def test_the_audit_chain_holds_and_tells_of_the_same_orders(demo: tuple[Path, DemoReport]) -> None:
    out, report = demo
    vault = AuditVault(out / "audit.db")
    checked = vault.verify()
    assert checked.ok and checked.records == report.audit_records == sum(report.stages.values())
    assert compare(ExecutionStore(out / "execution.db"), vault) == []


def test_the_dashboard_reads_all_of_it(demo: tuple[Path, DemoReport]) -> None:
    out, report = demo
    shown = json.loads((out / "dashboard.json").read_text())
    assert shown["portfolio"]["fills"] == report.fills and shown["risk"]["mode"] == "SHADOW"
    assert shown["radar"]["count"] == 50 and shown["journal"]["count"] > 0
    assert shown["certifications"]["certifications"][0]["verdict"] == report.certification["verdict"]


def test_a_synthetic_strategy_does_not_pass(demo: tuple[Path, DemoReport]) -> None:
    """Its signals are right six times in ten, by construction, and still that is not enough on so short a history."""
    assert demo[1].certification["verdict"] == "FAIL"


def test_it_writes_only_into_a_directory_of_its_own(tmp_path: Path) -> None:
    (tmp_path / "mine.txt").write_text("keep")
    refused = CliRunner().invoke(app, ["demo", "--offline", "--out", str(tmp_path)])
    assert refused.exit_code != 0 and [p.name for p in tmp_path.iterdir()] == ["mine.txt"]
