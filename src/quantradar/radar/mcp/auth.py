"""Bearer-token verification for the Streamable HTTP transport.

``StaticTokenVerifier`` compares against one operator-configured token in constant time.
``JWKSTokenVerifier`` validates JWTs (RS256/ES256) against an issuer's JWKS: signature, ``exp``, ``iss``
and ``aud`` (the MCP resource URL) are all required. Keys are cached; an unknown ``kid`` triggers a refetch
at most once per ``min_refetch_s`` (single-flight), and unknown ids are negatively cached, so junk tokens
cannot drive outbound fetches. If a refresh fails, the last good key set keeps serving.
Both return ``None`` for anything invalid, which the SDK's middleware turns into HTTP 401.
"""

from __future__ import annotations

import asyncio
import hmac
import time
from typing import Any

import httpx
import jwt
from mcp.server.auth.provider import AccessToken

DEFAULT_SCOPES = ["radar:read"]


class StaticTokenVerifier:
    def __init__(self, token: str, *, client_id: str = "operator", scopes: list[str] | None = None) -> None:
        if len(token) < 16:
            raise ValueError("the MCP HTTP token must be at least 16 characters")
        self._token = token.encode()
        self.client_id, self.scopes = client_id, scopes or list(DEFAULT_SCOPES)

    async def verify_token(self, token: str) -> AccessToken | None:
        if hmac.compare_digest(token.encode(), self._token):
            return AccessToken(token=token, client_id=self.client_id, scopes=list(self.scopes))
        return None


class JWKSTokenVerifier:
    def __init__(
        self,
        jwks_url: str,
        *,
        issuer: str,
        audience: str,
        client: httpx.AsyncClient,
        algorithms: tuple[str, ...] = ("RS256", "ES256"),
        cache_s: float = 300.0,
        leeway_s: float = 30.0,
        min_refetch_s: float = 60.0,
        clock: Any = time.monotonic,
    ) -> None:
        self.jwks_url, self.issuer, self.audience, self.client = jwks_url, issuer, audience, client
        self.algorithms, self.cache_s, self.leeway_s = algorithms, cache_s, leeway_s
        self.min_refetch_s, self._clock = min_refetch_s, clock
        self._keys: dict[str, Any] = {}
        self._fetched = float("-inf")  # last successful fetch
        self._attempted = float("-inf")  # last attempt, successful or not
        self._unknown: dict[str, float] = {}  # kid -> when it was last found missing
        self._lock = asyncio.Lock()
        self.fetches = 0

    async def _refresh(self) -> None:
        """Fetch the key set unless another fetch happened within ``min_refetch_s`` (single-flight)."""
        async with self._lock:
            if self._clock() - self._attempted < self.min_refetch_s:
                return
            self._attempted = self._clock()
            self.fetches += 1
            try:
                resp = await self.client.get(self.jwks_url, timeout=10)
                resp.raise_for_status()
                keyset = jwt.PyJWKSet.from_dict(resp.json())
            except Exception:  # keep serving the last good keys; the next attempt waits min_refetch_s
                return
            self._keys = {k.key_id: k for k in keyset.keys if k.key_id}
            self._fetched = self._clock()
            self._unknown.clear()

    async def _key(self, kid: str) -> Any:
        now = self._clock()
        if not self._keys or now - self._fetched > self.cache_s:
            await self._refresh()
        if kid in self._keys:
            return self._keys[kid]
        if now - self._unknown.get(kid, float("-inf")) < self.min_refetch_s:
            return None  # negatively cached: this id was missing a moment ago
        await self._refresh()  # the issuer may have rotated keys (rate-limited inside)
        if kid not in self._keys:
            if len(self._unknown) > 1024:
                self._unknown.clear()
            self._unknown[kid] = self._clock()
        return self._keys.get(kid)

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            header = jwt.get_unverified_header(token)
            if header.get("alg") not in self.algorithms:
                return None
            key = await self._key(str(header.get("kid", "")))
            if key is None:
                return None
            claims = jwt.decode(
                token,
                key.key,
                algorithms=list(self.algorithms),
                audience=self.audience,
                issuer=self.issuer,
                leeway=self.leeway_s,
                options={"require": ["exp", "iss", "aud"]},
            )
        except (jwt.PyJWTError, httpx.HTTPError, ValueError, KeyError, TypeError):
            return None
        scope = claims.get("scope") or claims.get("scp") or []
        scopes = scope.split() if isinstance(scope, str) else [str(s) for s in scope]
        return AccessToken(
            token=token,
            client_id=str(claims.get("client_id") or claims.get("azp") or claims.get("sub")),
            scopes=scopes,
            expires_at=int(claims["exp"]),
            resource=self.audience,
            subject=claims.get("sub"),
            claims={"iss": claims.get("iss")},
        )
