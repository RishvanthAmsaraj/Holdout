"""P2-10: the loss-free legacy alerts_queue.txt contract (RP5 regression)."""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from quantradar.app.cli import app
from quantradar.core.events import Levels, RadarAlertEvent
from quantradar.core.types import Direction
from quantradar.radar.sinks.base import SCHEMA
from quantradar.radar.sinks.jsonl_compat import JsonlCompatSink, drain_queue

T0 = datetime(2026, 3, 2, 12, tzinfo=UTC)


def alert(i: int = 0) -> RadarAlertEvent:
    return RadarAlertEvent(
        ts_event=T0,
        source="t",
        kind="signal",
        symbol="BTC",
        direction=Direction.LONG,
        conviction=0.72,
        horizon="1-3 days",
        levels=Levels(entry=100, stop=95, target=110),
        thesis=f"thesis {i}",
        as_of=T0,
    )


async def test_lines_keep_the_legacy_keys_and_add_id_and_schema(tmp_path: Path) -> None:
    q = tmp_path / "alerts_queue.txt"
    a = alert()
    await JsonlCompatSink(q).send(a)
    (line,) = drain_queue(q)
    assert set(line) == {"kind", "title", "body", "alert_id", "schema"}
    assert line["kind"] == "signal" and line["title"] == "Signal: BTC LONG (conviction 72%)"
    assert line["alert_id"] == a.alert_id and line["schema"] == SCHEMA and "Entry 100" in line["body"]
    assert drain_queue(q) == [] and q.read_text() == ""


def test_concurrent_writer_and_drainer_lose_nothing(tmp_path: Path) -> None:
    """RP5: the legacy read-then-truncate drain lost every line appended in between."""
    q = tmp_path / "alerts_queue.txt"
    sink = JsonlCompatSink(q)
    n = 3000
    alerts = [alert(i) for i in range(n)]
    drained: list[dict[str, str]] = []
    done = threading.Event()

    def writer() -> None:
        for a in alerts:
            sink.write(a)
        done.set()

    def drainer() -> None:
        while not done.is_set():
            drained.extend(drain_queue(q))
        drained.extend(drain_queue(q))

    threads = [threading.Thread(target=writer), threading.Thread(target=drainer)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(120)
    ids = [d["alert_id"] for d in drained]
    assert len(ids) == n and set(ids) == {a.alert_id for a in alerts}  # 0 lost, 0 duplicated


def test_cli_drain_queue_takes_the_same_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QR_DATA_DIR", str(tmp_path))
    sink = JsonlCompatSink(tmp_path / "alerts_queue.txt")
    for i in range(3):
        sink.write(alert(i))
    result = CliRunner().invoke(app, ["radar", "drain-queue"])
    assert result.exit_code == 0, result.output
    lines = [json.loads(x) for x in result.output.splitlines() if x.strip()]
    assert [x["body"].split("\n")[0] for x in lines] == ["thesis 0", "thesis 1", "thesis 2"]
    assert (tmp_path / "alerts_queue.txt").read_text() == ""
