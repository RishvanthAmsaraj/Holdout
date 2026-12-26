"""``/ws/radar``: new radar signals pushed as they are stored (concise views; external text flagged).

Browsers let any page open a WebSocket to any host, with no CORS check, so the handshake is refused (before it is
accepted) unless the Host header names the bind and an ``Origin`` header, which browsers always send, is this
server's own: another site cannot read the stream from a visitor's browser, token or not (cross-site WebSocket
hijacking). With a token configured the first message must be ``{"token": "<token>"}`` within five seconds
(browsers cannot set an Authorization header on a WebSocket, and a token in the URL would end up in logs);
otherwise the socket is closed with 1008 (policy violation).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections import OrderedDict
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from quantradar.app.api.security import host_only, same_origin, token_matches

router = APIRouter()
POLL_S = 5.0
SEEN_MAX = 2_000


async def _authorised(ws: WebSocket, token: str | None) -> bool:
    if token is None:
        return True
    try:
        first = await asyncio.wait_for(ws.receive_text(), timeout=5.0)
        presented = json.loads(first).get("token")
    except (TimeoutError, ValueError, AttributeError, WebSocketDisconnect):
        return False
    return token_matches(presented if isinstance(presented, str) else None, token)


async def _left(ws: WebSocket) -> None:
    """Returns when the reader is gone. Whatever they say meanwhile is not listened to."""
    with contextlib.suppress(WebSocketDisconnect, RuntimeError):
        while True:
            if (await ws.receive())["type"] == "websocket.disconnect":
                return


@router.websocket("/ws/radar")
async def radar_stream(ws: WebSocket) -> None:
    host = ws.headers.get("host") or ""
    hosts: set[str] = getattr(ws.app.state, "allowed_hosts", set())
    origin = ws.headers.get("origin")
    if (hosts and host_only(host).lower() not in hosts) or (origin is not None and not same_origin(origin, host)):
        await ws.close(code=1008)  # before accepting: the handshake is refused (HTTP 403)
        return
    await ws.accept()
    if not await _authorised(ws, ws.app.state.token):
        await ws.close(code=1008)
        return
    ctx = ws.app.state.ctx
    poll = float(getattr(ws.app.state, "ws_poll_s", POLL_S))
    seen: OrderedDict[str, None] = OrderedDict()
    first = True
    gone = asyncio.ensure_future(_left(ws))
    try:
        while not gone.done():
            page: dict[str, Any] = await asyncio.to_thread(ctx.tools.query_signals, limit=50)
            fresh = [s for s in reversed(page.get("signals", [])) if s["signal_id"] not in seen]
            for s in fresh:
                seen[s["signal_id"]] = None
                if len(seen) > SEEN_MAX:
                    seen.popitem(last=False)
            if fresh or first:
                await ws.send_json(
                    {
                        "type": "signals",
                        "snapshot": first,
                        "signals": fresh,
                        "external_text_notice": page.get("external_text_notice"),
                    }
                )
                first = False
            await asyncio.wait([gone], timeout=poll)  # the next look, or the reader leaving, whichever is first
    except WebSocketDisconnect:
        return
    finally:
        gone.cancel()
