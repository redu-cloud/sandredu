"""Direct data path between sandredu-api and sandredu-agent (proposal P14).

The calls on a sandbox's critical path (claim, exec, files, actions, events) go from the API straight to the agent
on the sandbox's host over HTTP on the internal network, instead of through RabbitMQ. Measured motivation: with
Kolla's quorum queues for requests and replies, one oslo.messaging call cost about 10 ms in the VM (RUNLOG 02:40),
and a create plus first command makes two such calls. Control calls (fill_warm, build, destroy, reports) stay on
RPC.

Authentication: every request carries `X-Sandredu-Auth: v1 <unix time> <nonce> <hex HMAC-SHA256>` over the time,
nonce, method, path and the body's SHA-256, with a secret shared by the API and the agents
(`[data_path] secret`, from Kolla's passwords.yml). The agent rejects a wrong MAC, a clock skew above
`max_skew_s`, and a nonce it has seen within that window (no replay).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import threading
import time
from typing import Optional

HEADER = "X-Sandredu-Auth"
# Host names a key may be derived for: what agents register under (CONF.host). Anything else is refused, so a
# report can never name a host whose key nobody holds.
HOST_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,254}")


def derive_host_key(master: str, host: str) -> str:
    """The key of one agent host: HMAC-SHA256(master, "sandredu-datapath:" + host), hex. Agents hold only their own
    (`[data_path] host_key`), so a compromised host can neither sign requests another agent accepts nor report as
    another host (issue #11); the API and the conductor derive it from the master for the host they deal with."""
    if not HOST_RE.fullmatch(host or ""):
        raise ValueError(f"not a host name: {host!r}")
    return hmac.new(master.encode(), f"sandredu-datapath:{host}".encode(), hashlib.sha256).hexdigest()


def report_signature(key: str, report: dict) -> str:
    """HMAC over an agent's report: everything but `sig`, as canonical JSON (the report carries `signed_at`). The
    agent signs the report in the JSON-primitive form it sends, so the conductor sees the same bytes."""
    body = {k: v for k, v in report.items() if k != "sig"}
    msg = json.dumps(body, sort_keys=True, separators=(",", ":"), default=str)
    return hmac.new(key.encode(), msg.encode(), hashlib.sha256).hexdigest()


def _mac(secret: str, ts: int, nonce: str, method: str, path: str, body: bytes) -> str:
    msg = f"{ts}\n{nonce}\n{method}\n{path}\n{hashlib.sha256(body).hexdigest()}".encode()
    return hmac.new(secret.encode(), msg, hashlib.sha256).hexdigest()


def sign(secret: str, method: str, path: str, body: bytes, ts: Optional[int] = None,
         nonce: Optional[str] = None) -> str:
    ts = int(time.time()) if ts is None else ts
    nonce = nonce or secrets.token_hex(12)
    return f"v1 {ts} {nonce} {_mac(secret, ts, nonce, method, path, body)}"


class Verifier:
    """Checks signatures and remembers nonces for the skew window."""

    def __init__(self, secret: str, max_skew_s: int, previous_secrets: Optional[list[str]] = None):
        self.secret = secret
        # also accepted while a rotation is in progress ([data_path] previous_secrets); signing uses only `secret`
        self.secrets = [x for x in [secret, *(previous_secrets or [])] if x]
        self.max_skew_s = max_skew_s
        self._seen: dict[str, float] = {}
        self._pruned_at = time.time()
        self._lock = threading.Lock()

    def precheck(self, header: Optional[str]) -> Optional[str]:
        """What can be checked before the body is read: a secret is set, the header's form, the clock skew. None
        when the request may be signed correctly, else the reason it is not."""
        if not self.secret:
            return "no secret configured"
        parts = (header or "").split(" ")
        if len(parts) != 4 or parts[0] != "v1":
            return "missing or malformed signature"
        try:
            ts = int(parts[1])
        except ValueError:
            return "bad timestamp"
        if abs(time.time() - ts) > self.max_skew_s:
            return "clock skew too large"
        return None

    def verify(self, header: Optional[str], method: str, path: str, body: bytes) -> Optional[str]:
        """None when the request is authentic, else the reason it is not."""
        reason = self.precheck(header)
        if reason is not None:
            return reason
        _, ts_s, nonce, mac = (header or "").split(" ")
        ts = int(ts_s)
        now = time.time()
        if not any(hmac.compare_digest(mac, _mac(k, ts, nonce, method, path, body)) for k in self.secrets):
            return "bad signature"
        with self._lock:
            if now - self._pruned_at > self.max_skew_s:   # a nonce older than the skew window cannot pass anyway
                cutoff = now - 2 * self.max_skew_s
                self._seen = {n: t for n, t in self._seen.items() if t > cutoff}
                self._pruned_at = now
            if nonce in self._seen:
                return "replayed request"
            self._seen[nonce] = now
        return None
