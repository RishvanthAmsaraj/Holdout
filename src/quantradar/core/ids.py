"""ULID identifiers: 48-bit millisecond timestamp + 80 random bits, Crockford base32 (26 chars, sortable)."""

from __future__ import annotations

import hashlib
import re
import secrets
import threading
import time
from datetime import datetime

_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_ULID_RE = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")
_lock = threading.Lock()
_last_ms = -1
_last_rand = 0


def _encode(value: int, length: int) -> str:
    out = []
    for _ in range(length):
        out.append(_ALPHABET[value & 31])
        value >>= 5
    return "".join(reversed(out))


def new_ulid() -> str:
    """Return a new ULID, strictly increasing within one process: two calls in the same millisecond, or a
    wall clock that steps backwards, reuse the last timestamp and increment the random part."""
    global _last_ms, _last_rand
    with _lock:
        ms = time.time_ns() // 1_000_000
        if ms <= _last_ms:
            ms = _last_ms
            _last_rand += 1
            if _last_rand >> 80:  # random part exhausted: move the timestamp on by one millisecond
                ms, _last_rand = ms + 1, secrets.randbits(79)
        else:
            _last_rand = secrets.randbits(79)  # 79 bits leaves headroom for increments
        _last_ms = ms
        return _encode(ms, 10) + _encode(_last_rand, 16)


def ulid_for(ts: datetime, key: str) -> str:
    """A deterministic ULID: the timestamp of ``ts`` plus 80 bits derived from ``key`` (idempotent imports)."""
    ms = int(ts.timestamp() * 1000)
    rand = int.from_bytes(hashlib.sha256(key.encode()).digest()[:10], "big")
    return _encode(ms, 10) + _encode(rand, 16)


def is_ulid(value: str) -> bool:
    return bool(_ULID_RE.match(value))
