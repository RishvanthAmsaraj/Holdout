"""``python -m quantradar.radar.mcp [--transport stdio|http] [--host H] [--port P] [--config FILE]``."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path

import httpx

from quantradar.core.config import Settings, load_settings
from quantradar.core.logging import configure_logging, secret_values
from quantradar.radar.mcp.server import build_http_app, build_server, is_loopback_host, proposal_inbox
from quantradar.radar.mcp.tools import RadarTools
from quantradar.radar.runtime import radar_db
from quantradar.radar.store import RadarStore

log = logging.getLogger("quantradar.mcp")


async def serve(
    settings: Settings, *, transport: str = "stdio", host: str = "127.0.0.1", port: int = 8000, read_only: bool = False
) -> None:
    """``read_only`` hides the watchlist and proposal tools, whatever radar.mcp.allow_writes and allow_proposals say."""
    tools = RadarTools(RadarStore(radar_db(settings)), settings.radar)
    if transport == "stdio":
        server = build_server(tools, read_only=read_only, proposals=proposal_inbox(settings))
        await server.run_stdio_async()
        return
    if transport != "http":
        raise ValueError("transport must be 'stdio' or 'http'")
    import uvicorn

    if not is_loopback_host(host):
        log.warning("radar_mcp is binding to %s (not loopback); bearer auth is enforced", host)
    async with httpx.AsyncClient(timeout=10) as client:
        app = build_http_app(tools, settings, client, host=host, read_only=read_only)
        http = uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level="warning", lifespan="on"))
        await http.serve()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m quantradar.radar.mcp")
    parser.add_argument("--transport", choices=["stdio", "http"], default="stdio")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--config", type=Path)
    parser.add_argument(
        "--read-only", action="store_true", help="hide the tools that change anything (watchlist, proposals)"
    )
    args = parser.parse_args(argv)
    settings = load_settings(args.config)
    configure_logging("WARNING", secrets=secret_values(settings))
    try:
        asyncio.run(serve(settings, transport=args.transport, host=args.host, port=args.port, read_only=args.read_only))
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:  # pragma: no cover
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
