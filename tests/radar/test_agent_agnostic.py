"""P2-14: the radar runs, alerts reach a plain webhook and MCP serves them, with no Hermes anywhere."""

from __future__ import annotations

import os
from pathlib import Path

import httpx
import pytest

from quantradar.core.config import load_settings
from quantradar.radar.runtime import build_radar
from quantradar.radar.sinks.webhook import SIGNATURE_HEADER, WebhookSink, verify_signature

ROOT = Path(__file__).resolve().parents[2]
SECRET = "agent-agnostic-secret-0123456789"  # pragma: allowlist secret


async def test_zero_hermes_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mcp_client = pytest.importorskip("mcp").Client
    from quantradar.radar.mcp.server import build_server
    from quantradar.radar.mcp.tools import RadarTools

    home = tmp_path / "empty-home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for var in [v for v in os.environ if "HERMES" in v.upper()]:
        monkeypatch.delenv(var)
    monkeypatch.setenv("QR_DATA_DIR", str(tmp_path / "data"))
    received: list[httpx.Request] = []

    def hook(request: httpx.Request) -> httpx.Response:
        received.append(request)
        return httpx.Response(204)

    settings = load_settings()
    async with httpx.AsyncClient(transport=httpx.MockTransport(hook)) as hook_client:
        sink = WebhookSink("https://hooks.example.test/radar", SECRET, hook_client)
        radar = build_radar(settings, offline=True, sinks={"webhook": sink}, data_dir=Path(settings.data_dir))
        report = await radar.engine.sweep()
        delivered = await radar.dispatcher.dispatch_once()
        await radar.aclose()
    alert_ids = {a.alert_id for a in report.alerts}
    assert alert_ids and {a for a, _ in delivered.delivered} == alert_ids
    for req in received:
        assert verify_signature(SECRET, req.headers["X-Holdout-Timestamp"], req.content, req.headers[SIGNATURE_HEADER])
    async with mcp_client(build_server(RadarTools(radar.store, settings.radar))) as client:
        got = (
            await client.call_tool("radar_get_alerts", {"consumer_id": "any-agent", "limit": 100, "start": "earliest"})
        ).structured_content
    assert got and {a["alert_id"] for a in got["alerts"]} == alert_ids
    assert list(home.iterdir()) == []  # nothing was written to (or needed from) the home directory


def test_src_has_no_hermes_reference() -> None:
    offenders = [
        str(p.relative_to(ROOT))
        for p in (ROOT / "src").rglob("*")
        if p.is_file()
        and p.suffix in {".py", ".json", ".yaml", ".yml", ".md", ".toml", ".txt"}
        and "hermes" in p.read_text(encoding="utf-8", errors="replace").lower()
    ]
    assert offenders == []  # agent-specific wiring lives only in integrations/
