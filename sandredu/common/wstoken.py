"""One-time tokens for streams through sandredu-wsproxy (docs/terminal.md, "The token").

The API mints a token after it authorised the caller for the sandbox; the proxy opens it. A token is `v1.` and the
base64url (no padding) of a 12-byte nonce and the AES-256-GCM encryption of a JSON object, with the token key:
HMAC-SHA256(`[data_path] secret`, "sandredu-wsproxy-token"). The API derives it from the secret it has; the proxy is
given the key itself (`[wsproxy] token_key`), never the secret, so it cannot sign anything an agent accepts: the API
signs the agent's stream request and puts it in the token (security review of the terminals, finding 3).
Every character of a token is allowed in a websocket subprotocol (RFC 6455 and RFC 7230 tokens).

One session per token: the claims carry a nonce `n`, which the proxy and the agent each accept once (UsedNonces).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import threading
import time
from typing import Any, Iterable, Optional

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

PREFIX = "v1."
_INFO = b"sandredu-wsproxy-token"
MAX_TOKEN = 10240         # characters: it travels in a header (HAProxy's default buffer holds a request's in 16 KiB)
MAX_CLAIMS = 7400         # bytes of JSON before encryption, which keeps a token under MAX_TOKEN


class TokenError(Exception):
    """A token that is not one, does not open with any key, has expired, or is for something else. The message is
    for logs; callers answer fixed words."""


def token_key(secret: str) -> str:
    """The token key (hex) derived from `[data_path] secret`: what the proxy is configured with."""
    return hmac.new(secret.encode(), _INFO, hashlib.sha256).hexdigest()


def _key(key_hex: str) -> bytes:
    raw = bytes.fromhex(key_hex)
    if len(raw) != 32:
        raise ValueError("a token key is 32 bytes (64 hex digits)")
    return raw


def _b64e(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def mint(key_hex: str, claims: dict[str, Any], ttl_s: int, now: Optional[float] = None,
         nonce: Optional[str] = None) -> tuple[str, dict[str, Any]]:
    """A token for `claims` (which must not hold `exp`, `n` or `v`), sealed with the token key `key_hex`, valid for
    `ttl_s` seconds. Returns the token and the claims as sealed."""
    if not key_hex:
        raise ValueError("no key to mint a token with")
    now = time.time() if now is None else now
    body = {**claims, "v": 1, "exp": int(now) + int(ttl_s), "n": nonce or os.urandom(16).hex()}
    raw = json.dumps(body, separators=(",", ":"), sort_keys=True).encode()
    if len(raw) > MAX_CLAIMS:
        raise ValueError(f"a token's claims are {len(raw)} bytes; at most {MAX_CLAIMS}")
    nonce = os.urandom(12)
    sealed = AESGCM(_key(key_hex)).encrypt(nonce, raw, PREFIX.encode())
    return PREFIX + _b64e(nonce + sealed), body


def open_token(token: str, keys: Iterable[str], kind: Optional[str] = None,
               now: Optional[float] = None) -> dict[str, Any]:
    """The claims of a token sealed with one of the token keys `keys` (hex; the current one first, then those of a
    rotation), that has not expired and, with `kind`, is of that kind. TokenError otherwise."""
    if not isinstance(token, str) or not token.startswith(PREFIX) or len(token) > MAX_TOKEN:
        raise TokenError("not a token")
    try:
        raw = _b64d(token[len(PREFIX):])
    except (binascii.Error, ValueError) as e:
        raise TokenError("not base64url") from e
    if len(raw) < 12 + 16:
        raise TokenError("too short")
    nonce, sealed = raw[:12], raw[12:]
    body = None
    for k in keys:
        if not k:
            continue
        try:
            body = AESGCM(_key(k)).decrypt(nonce, sealed, PREFIX.encode())
            break
        except (InvalidTag, ValueError):
            continue
    if body is None:
        raise TokenError("does not open with any key")
    try:
        claims = json.loads(body)
    except ValueError as e:
        raise TokenError("claims are not JSON") from e
    if not isinstance(claims, dict) or claims.get("v") != 1:
        raise TokenError("unknown version")
    now = time.time() if now is None else now
    if not isinstance(claims.get("exp"), int) or claims["exp"] < now:
        raise TokenError("expired")
    if not isinstance(claims.get("n"), str) or len(claims["n"]) != 32:
        raise TokenError("no nonce")
    if kind is not None and claims.get("k") != kind:
        raise TokenError(f"a token for {claims.get('k')!r}, not {kind!r}")
    return claims


class UsedNonces:
    """Nonces seen, each kept until its token expires (plus `slack_s`), so a token opens one session. Bounded: past
    `limit` live entries, or `group_limit` of one group (a project), a new one is refused (fail closed) rather than an
    old one forgotten; one project filling it refuses only itself (security review of the terminals, finding 6).
    Expired entries leave in order of expiry (a heap), never in a pass over every entry."""

    def __init__(self, limit: int = 100_000, slack_s: float = 60.0, group_limit: int = 2000):
        import heapq

        self._heapq = heapq
        self.limit = limit
        self.group_limit = group_limit
        self.slack_s = slack_s
        self._seen: dict[str, tuple[float, str]] = {}
        self._heap: list[tuple[float, str]] = []
        self._groups: dict[str, int] = {}
        self._lock = threading.Lock()

    def use(self, nonce: str, exp: float, now: Optional[float] = None, group: str = "") -> bool:
        """True the first time `nonce` is used; False if it was used before (or the table or its group is full)."""
        now = time.time() if now is None else now
        with self._lock:
            while self._heap and self._heap[0][0] <= now:
                _, old = self._heapq.heappop(self._heap)
                hit = self._seen.pop(old, None)
                if hit is not None:
                    left = self._groups.get(hit[1], 1) - 1
                    if left > 0:
                        self._groups[hit[1]] = left
                    else:
                        self._groups.pop(hit[1], None)
            if nonce in self._seen or len(self._seen) >= self.limit or \
                    self._groups.get(group, 0) >= self.group_limit:
                return False
            until = float(exp) + self.slack_s
            self._seen[nonce] = (until, group)
            self._heapq.heappush(self._heap, (until, nonce))
            self._groups[group] = self._groups.get(group, 0) + 1
            return True

    def __len__(self) -> int:
        with self._lock:
            return len(self._seen)
