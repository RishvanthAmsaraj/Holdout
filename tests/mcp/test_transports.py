"""P2-13: stdio (raw JSON-RPC against a subprocess) and Streamable HTTP with bearer auth (static and JWKS)."""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import jsonschema
import jwt
import mcp.types as mt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from mcp.client import Client
from typer.testing import CliRunner

from quantradar.app.cli import app
from quantradar.core.clock import SystemClock
from quantradar.core.config import Settings
from quantradar.radar.mcp.auth import JWKSTokenVerifier, StaticTokenVerifier
from quantradar.radar.mcp.server import build_http_app, build_server, is_loopback_host
from quantradar.radar.mcp.tools import RadarTools
from tests.mcp.conftest import populate

TOKEN = "static-token-" + "x" * 24
RESOURCE = "http://127.0.0.1:8000/mcp"
ISSUER = "https://issuer.example.test"
JWKS_URL = f"{ISSUER}/.well-known/jwks.json"
ACCEPT = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}},
}


# ---------------------------------------------------------------------------------------------------- stdio
class StdioPeer:
    def __init__(self, data_dir: Path) -> None:
        env = {**os.environ, "QR_DATA_DIR": str(data_dir), "HOME": str(data_dir)}
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "quantradar.radar.mcp", "--transport", "stdio"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            text=True,
            bufsize=1,
        )

    def send(self, msg: dict[str, Any]) -> None:
        assert self.proc.stdin
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()

    def recv(self, want_id: int) -> dict[str, Any]:
        assert self.proc.stdout
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            line = self.proc.stdout.readline()
            if not line:
                break
            msg = json.loads(line)  # stdout must carry JSON-RPC only: anything else fails here
            if msg.get("id") == want_id:
                return msg
        raise AssertionError(
            f"no response for id {want_id}; stderr: {self.proc.stderr.read() if self.proc.stderr else ''}"
        )

    def close(self) -> None:
        if self.proc.stdin:
            self.proc.stdin.close()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()


async def test_stdio_raw_json_rpc(tmp_path: Path) -> None:
    from quantradar.core.clock import SimClock

    data = tmp_path / "data"
    await populate(data, SimClock(datetime.now(UTC)))
    peer = StdioPeer(data)
    try:
        peer.send(INIT)
        init = peer.recv(1)
        mt.InitializeResult.model_validate(init["result"])
        assert init["result"]["serverInfo"]["name"] == "radar_mcp"
        peer.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        peer.send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        listed = mt.ListToolsResult.model_validate(peer.recv(2)["result"])
        schemas = {t.name: t.output_schema for t in listed.tools}
        assert "radar_query_signals" in schemas
        for name, schema in schemas.items():  # R2-19: real schemas, not {"type": "object"}
            assert schema and set(schema.get("required", [])) >= {"as_of", "external_text_notice"}, name
        sig_schema = schemas["radar_query_signals"]
        bogus = {
            "as_of": "x",
            "external_text_notice": "n",
            "count": "three",
            "signals": [],
            "next_cursor": None,
            "truncated": False,
        }
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(bogus, sig_schema)
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate({**bogus, "count": 1, "signals": [{"symbol": "NVDA"}]}, sig_schema)
        for i, fmt in enumerate(("concise", "detailed"), start=3):
            peer.send(
                {
                    "jsonrpc": "2.0",
                    "id": i,
                    "method": "tools/call",
                    "params": {"name": "radar_query_signals", "arguments": {"limit": 3, "response_format": fmt}},
                }
            )
            raw = peer.recv(i)["result"]
            res = mt.CallToolResult.model_validate(raw)
            assert not res.is_error and res.structured_content
            jsonschema.validate(res.structured_content, schemas["radar_query_signals"] or {})
            assert res.structured_content["count"] == 3
            assert ("attribution" in res.structured_content["signals"][0]) is (fmt == "detailed")
        peer.send(
            {
                "jsonrpc": "2.0",
                "id": 9,
                "method": "tools/call",
                "params": {"name": "radar_get_asset_dossier", "arguments": {"symbol": "NOPE"}},
            }
        )
        assert mt.CallToolResult.model_validate(peer.recv(9)["result"]).is_error
    finally:
        peer.close()


# ---------------------------------------------------------------------------------------------------- HTTP
def _settings(data_dir: Path, **mcp: Any) -> Settings:
    return Settings(data_dir=data_dir, radar={"mcp": {"resource_url": RESOURCE, **mcp}})  # type: ignore[arg-type]


@contextlib.asynccontextmanager
async def served(app_: Any) -> AsyncIterator[Callable[..., Awaitable[httpx.Response]]]:
    """Run the app's lifespan once (the session manager can start only once) and expose a POST helper."""
    async with app_.router.lifespan_context(app_), httpx.AsyncClient(transport=httpx.ASGITransport(app=app_)) as client:

        async def post(body: dict[str, Any], headers: dict[str, str], host: str = "127.0.0.1:8000") -> httpx.Response:
            return await client.post(f"http://{host}/mcp", json=body, headers={**ACCEPT, **headers})

        yield post


async def call_http(post: Callable[..., Awaitable[httpx.Response]], token: str, tool: str, args: dict[str, Any]) -> Any:
    """Initialize a session over HTTP with ``token`` and call ``tool``; the tool's structured result."""
    auth = {"Authorization": f"Bearer {token}"}
    init = await post(INIT, auth)
    assert init.status_code == 200, init.text
    session = {**auth, "mcp-session-id": init.headers["mcp-session-id"], "mcp-protocol-version": "2025-06-18"}
    await post({"jsonrpc": "2.0", "method": "notifications/initialized"}, session)
    resp = await post(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": tool, "arguments": args}}, session
    )
    body = _first_json(resp)
    assert "result" in body and not body["result"].get("isError"), body
    return body["result"]["structuredContent"]


def _first_json(resp: httpx.Response) -> dict[str, Any]:
    if resp.headers.get("content-type", "").startswith("text/event-stream"):
        for line in resp.text.splitlines():
            if line.startswith("data:"):
                return json.loads(line[5:].strip())
    return resp.json()


async def test_http_requires_a_bearer_token(tmp_path: Path) -> None:
    settings = _settings(tmp_path, http_token=TOKEN)
    tools = RadarTools(
        __import__("quantradar.radar.store", fromlist=["RadarStore"]).RadarStore(tmp_path / "r.db"),
        settings.radar,
        clock=SystemClock(),
    )
    async with httpx.AsyncClient() as client, served(build_http_app(tools, settings, client)) as post:
        missing = await post(INIT, {})
        assert missing.status_code == 401 and "bearer" in missing.headers.get("www-authenticate", "").lower()
        assert (await post(INIT, {"Authorization": "Bearer wrong-token-xxxxxxxxxxxxxxx"})).status_code == 401
        ok = await post(INIT, {"Authorization": f"Bearer {TOKEN}"})
        assert ok.status_code == 200 and _first_json(ok)["result"]["serverInfo"]["name"] == "radar_mcp"
        rebinding = await post(INIT, {"Authorization": f"Bearer {TOKEN}"}, host="evil.example")
        assert rebinding.status_code != 200  # DNS-rebinding protection on the loopback server


def test_http_refuses_to_start_without_auth(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QR_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("QR_RADAR__MCP__HTTP_TOKEN", raising=False)
    result = CliRunner().invoke(app, ["mcp", "serve", "--transport", "http"])
    assert result.exit_code == 2 and "requires auth" in result.output
    assert is_loopback_host("127.0.0.1") and is_loopback_host("localhost") and not is_loopback_host("0.0.0.0")  # noqa: S104


def test_static_token_rules() -> None:
    with pytest.raises(ValueError):
        StaticTokenVerifier("short")


# ---------------------------------------------------------------------------------------------------- JWKS
@pytest.fixture(scope="module")
def keys() -> dict[str, Any]:
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private.public_key()))
    return {"private": private, "other": other, "jwks": {"keys": [jwk | {"kid": "k1", "use": "sig", "alg": "RS256"}]}}


def mint(
    key: Any,
    *,
    kid: str = "k1",
    aud: str = RESOURCE,
    iss: str = ISSUER,
    exp_in: int = 300,
    alg: str = "RS256",
    scope: str | None = "radar:read",
    sub: str = "agent-1",
) -> str:
    now = int(time.time())
    claims: dict[str, Any] = {"sub": sub, "aud": aud, "iss": iss, "iat": now, "exp": now + exp_in}
    if scope is not None:
        claims["scope"] = scope
    return jwt.encode(claims, key, algorithm=alg, headers={"kid": kid})


def jwks_client(jwks: dict[str, Any], calls: list[str]) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(200, json=jwks) if str(request.url) == JWKS_URL else httpx.Response(404)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_jwks_verifier(keys: dict[str, Any]) -> None:
    calls: list[str] = []
    async with jwks_client(keys["jwks"], calls) as client:
        v = JWKSTokenVerifier(JWKS_URL, issuer=ISSUER, audience=RESOURCE, client=client, min_refetch_s=0.0)
        good = await v.verify_token(mint(keys["private"]))
        assert good and good.subject == "agent-1" and good.scopes == ["radar:read"] and good.resource == RESOURCE
        for bad in (
            mint(keys["private"], exp_in=-120),
            mint(keys["private"], aud="https://other/mcp"),
            mint(keys["private"], iss="https://evil"),
            mint(keys["other"]),
            mint(keys["private"], kid="k9"),
            mint("hs-secret-" * 4, alg="HS256"),
            "not.a.jwt",
        ):
            assert await v.verify_token(bad) is None
        assert calls.count(JWKS_URL) >= 2  # an unknown kid triggers one refetch (key rotation)


async def test_http_with_jwks(tmp_path: Path, keys: dict[str, Any]) -> None:
    settings = _settings(tmp_path, jwks_url=JWKS_URL, issuer_url=ISSUER)
    from quantradar.radar.store import RadarStore

    tools = RadarTools(RadarStore(tmp_path / "r.db"), settings.radar, clock=SystemClock())
    async with jwks_client(keys["jwks"], []) as client, served(build_http_app(tools, settings, client)) as post:
        assert (await post(INIT, {"Authorization": f"Bearer {mint(keys['other'])}"})).status_code == 401
        assert (await post(INIT, {"Authorization": f"Bearer {mint(keys['private'], exp_in=-120)}"})).status_code == 401
        ok = await post(INIT, {"Authorization": f"Bearer {mint(keys['private'])}"})
        assert ok.status_code == 200


async def test_http_requires_the_read_scope_and_keeps_principals_apart(tmp_path: Path, keys: dict[str, Any]) -> None:
    """R2b-14: a valid token without ``radar:read`` gets nothing, and two principals using the same consumer_id
    keep separate alert cursors."""
    settings = _settings(tmp_path, jwks_url=JWKS_URL, issuer_url=ISSUER)
    from quantradar.radar.store import RadarStore

    store = RadarStore(tmp_path / "r.db")
    tools = RadarTools(store, settings.radar, clock=SystemClock())
    async with jwks_client(keys["jwks"], []) as client, served(build_http_app(tools, settings, client)) as post:
        no_scope = await post(INIT, {"Authorization": f"Bearer {mint(keys['private'], scope=None)}"})
        assert no_scope.status_code == 403
        wrong = await post(INIT, {"Authorization": f"Bearer {mint(keys['private'], scope='radar:write')}"})
        assert wrong.status_code == 403
        assert (await post(INIT, {"Authorization": f"Bearer {mint(keys['private'])}"})).status_code == 200
    from datetime import UTC, datetime

    from quantradar.core.events import RadarAlertEvent

    now = datetime.now(UTC)
    store.insert_alert(RadarAlertEvent(ts_event=now, source="t", kind="digest", as_of=now, sections={"m": ["x"]}), [])
    # R3-12: through HTTP, so the token's subject is what names the principal (not a direct call)
    async with jwks_client(keys["jwks"], []) as client, served(build_http_app(tools, settings, client)) as post:
        args = {"consumer_id": "shared-name", "start": "earliest"}
        first = await call_http(post, mint(keys["private"], sub="agent-1"), "radar_get_alerts", args)
        second = await call_http(post, mint(keys["private"], sub="agent-2"), "radar_get_alerts", args)
        again = await call_http(post, mint(keys["private"], sub="agent-1"), "radar_get_alerts", args)
    assert first["count"] == second["count"] == 1  # the same consumer name, two separate feeds
    assert again["count"] == 0  # agent-1's cursor moved past the alert; agent-2's did not move agent-1's
    assert store.cursor_count("http:") == 2 and store.cursor_count("stdio/") == 0  # one cursor per principal


def test_read_only_server_hides_the_watchlist_tool(tmp_path: Path) -> None:
    from quantradar.radar.store import RadarStore

    tools = RadarTools(RadarStore(tmp_path / "r.db"), Settings().radar, clock=SystemClock())

    async def names(read_only: bool) -> set[str]:
        async with Client(build_server(tools, read_only=read_only)) as c:
            return {t.name for t in (await c.list_tools()).tools}

    import asyncio

    assert "radar_manage_watchlist" in asyncio.run(names(False))
    assert "radar_manage_watchlist" not in asyncio.run(names(True))
