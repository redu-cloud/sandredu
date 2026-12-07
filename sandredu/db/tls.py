"""One TLS context for PyMySQL's "preferred" mode, made once per process instead of once per connection (2 Dec 2026).

PyMySQL 2.2 (the release in Kolla 2026.2's images) tries TLS on every connection that has no TLS option of its own
(its preferred mode: TLS when the server offers it, plain otherwise), and builds a NEW ssl.SSLContext for each one with
ssl.create_default_context, which loads the system CA bundle: 41 ms of the CPU of a 45 ms connect, measured with
cProfile in the API container on production that day (set_default_verify_paths 40 ms; the TLS handshake itself 3 ms).
oslo.db replaces a pool connection older than [database] connection_recycle_time (10 s in Kolla) on its next use, so
the first request after 10 quiet seconds paid it: on production, every command that opened a connection took 60 ms
(p50) against 7.7 ms for the others, and they were about 10 % of all commands.

That context verifies nothing: no CA was given, so PyMySQL sets CERT_NONE and no hostname check (pymysql 2.2.8,
Connection._create_ssl_ctx with an empty dict), and the CA bundle it loads is never used. So one context built the same
way, once, is the same context: the connection's TLS is unchanged. Only the empty-options case is kept; explicit TLS
options (a CA, a certificate, verify_mode) build their own context as before, and a context passed in is used as is.
Safe to share between threads (CPython's SSLContext wraps sockets concurrently).
"""

from __future__ import annotations

import logging
import threading

LOG = logging.getLogger(__name__)

_lock = threading.Lock()
_default_ctx = None


def reuse_default_context() -> bool:
    """Install the cache on pymysql's Connection, once per process. False when pymysql is not there or not as known."""
    try:
        import pymysql.connections as pc
    except ImportError:
        return False
    orig = getattr(pc.Connection, "_create_ssl_ctx", None)
    if orig is None:
        LOG.warning("pymysql has no Connection._create_ssl_ctx: every connection keeps building its own TLS context")
        return False
    if getattr(orig, "_sandredu_reused", False):
        return True

    def _create_ssl_ctx(self, sslp):
        global _default_ctx
        if isinstance(sslp, dict) and not sslp:
            ctx = _default_ctx
            if ctx is None:
                with _lock:
                    if _default_ctx is None:
                        _default_ctx = orig(self, {})
                    ctx = _default_ctx
            return ctx
        return orig(self, sslp)

    _create_ssl_ctx._sandredu_reused = True
    pc.Connection._create_ssl_ctx = _create_ssl_ctx
    return True
