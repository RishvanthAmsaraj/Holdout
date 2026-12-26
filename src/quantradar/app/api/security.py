"""What keeps the API to its owner: loopback by default, a bearer token for anything else, strict headers.

- ``serve`` refuses a non-loopback bind without a token (``QR_API_TOKEN``), and runs without debug or reload.
- With a token, every ``/api`` route needs ``Authorization: Bearer <token>`` (compared in constant time) and the
  WebSocket needs it as its first message; the static dashboard itself carries no data.
- The Host header must name the bind (or localhost on a loopback bind), so a DNS-rebinding page cannot reach a
  loopback API from a browser; the WebSocket also refuses a browser ``Origin`` other than its own (``ws``).
  There is no CORS middleware: cross-origin scripts cannot read responses, and every route that does something
  also needs a JSON body and a custom header that names it, which a cross-site form cannot send.
- Every response carries a strict Content-Security-Policy (no inline script, no third-party origin), and API
  responses are never cached.
"""

from __future__ import annotations

import hmac
import ipaddress
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urlsplit

from fastapi import Depends, Header, HTTPException, Request
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import Response
from starlette.types import ASGIApp

TOKEN_ENV = "QR_API_TOKEN"  # noqa: S105 - the variable's name, not a token
ACTION_HEADER = "X-Holdout-Action"
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; "
    "font-src 'self'; manifest-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)
TEARSHEET_CSP = "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:; frame-ancestors 'none'"
HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=()",
}


def is_loopback_host(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def token_matches(presented: str | None, token: str) -> bool:
    return presented is not None and hmac.compare_digest(presented.encode("utf-8", "surrogatepass"), token.encode())


def bearer(header: str | None) -> str | None:
    if not header or not header.startswith("Bearer "):
        return None
    return header[len("Bearer ") :].strip() or None


def require_token(token: str | None) -> Callable[[Request], Awaitable[None]]:
    """A FastAPI dependency: with a token configured, the request must present it."""

    async def check(request: Request) -> None:
        if token is not None and not token_matches(bearer(request.headers.get("authorization")), token):
            raise HTTPException(
                status_code=401, detail="a bearer token is required", headers={"WWW-Authenticate": "Bearer"}
            )

    return check


def require_action(name: str) -> Any:
    """A FastAPI dependency for a route that does something: the request must say so in a header, and send JSON."""

    async def check(request: Request, action: str | None = Header(None, alias=ACTION_HEADER)) -> None:  # on no thread
        if action != name:
            raise HTTPException(status_code=400, detail=f"send {ACTION_HEADER}: {name}")
        if "application/json" not in (request.headers.get("content-type") or ""):
            raise HTTPException(status_code=415, detail="a JSON body is required")

    return Depends(check)


def same_origin(origin: str, host: str) -> bool:
    """Is ``origin`` (a browser's Origin header) this server, as named by the request's Host header?"""
    parts = urlsplit(origin)
    return parts.scheme in ("http", "https") and bool(host) and parts.netloc.lower() == host.lower()


def host_only(value: str) -> str:
    """The host of a Host header value, without its port."""
    if value.startswith("["):  # [::1]:8000
        return value.split("]", 1)[0] + "]"
    return value.rsplit(":", 1)[0] if value.count(":") == 1 else value


def allowed_hosts(bind: str) -> set[str]:
    """Host header values accepted for a bind (a port suffix is ignored). A wildcard bind accepts any Host: it
    needs a token (``serve``), which a rebinding page does not have."""
    if is_loopback_host(bind):
        return {"localhost", "127.0.0.1", "[::1]", "::1"}
    wildcard = bind in ("0.0.0.0", "::")  # noqa: S104 - recognising a wildcard bind, not binding to one
    return set() if wildcard else {bind.lower()}


class SecurityHeaders(BaseHTTPMiddleware):
    """Strict headers on every response, and a Host check against DNS rebinding."""

    def __init__(self, app: ASGIApp, *, hosts: set[str]) -> None:
        super().__init__(app)
        self.hosts = hosts

    async def dispatch(self, request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        if self.hosts and host_only(request.headers.get("host") or "").lower() not in self.hosts:
            return Response("unexpected Host header", status_code=400, media_type="text/plain")
        response = await call_next(request)
        response.headers.setdefault("Content-Security-Policy", CSP)
        for name, value in HEADERS.items():
            response.headers.setdefault(name, value)
        if request.url.path.startswith("/api"):
            response.headers["Cache-Control"] = "no-store"
        return response
