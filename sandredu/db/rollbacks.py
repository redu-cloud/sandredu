"""A PyMySQL connection's ROLLBACK not sent when nothing was sent since its last COMMIT or ROLLBACK (2 Dec 2026).

Every transaction of sandredu's ends with its own COMMIT (a writer) or ROLLBACK (a reader): oslo.db's enginefacade ends
it on the Connection, then closes the Connection. SQLAlchemy's pool then rolls the DBAPI connection back again on its
return (reset on return), because the Connection no longer had a transaction to close: one more round trip per
transaction, after the transaction had already ended. Counted on 2 Dec 2026 against MariaDB 11.4 (TLS, as PyMySQL's
preferred mode uses it when the server offers it) with every round trip of PyMySQL counted: a warm create made 14, of them 4
ROLLBACKs, 2 of which ended transactions that had just ended (RUNLOG).

A connection is "clean" from a successful COMMIT or ROLLBACK until the next SQL statement or BEGIN sent on it. On a
clean connection no transaction can be open: with autocommit off, MariaDB and MySQL start one only at a statement
(or an explicit BEGIN), and every statement PyMySQL sends goes through Connection.query (its cursors' execute,
executemany and callproc call it). So a ROLLBACK there would end nothing, and is not sent. Anything else sends it as
before: a connection that ran a statement since, one whose COMMIT or ROLLBACK raised (the server may still hold the
transaction), and a new connection (no clean mark yet). A COMMIT is always sent. Applies to every PyMySQL connection
of the process (the TLS change in tls.py is made the same way).

Each COMMIT and ROLLBACK sent is timed and counted for the API request whose thread sends it, and each ROLLBACK not
sent is counted (common/reqtimer.py: `commit`, `rollback`, `rollback_unsent`; redu's speed plan of 4 Dec 2026). They
are not cursor statements, so the request's `db` phase never had them.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Optional

from sandredu.common import reqtimer

LOG = logging.getLogger(__name__)

_MARK = "_sandredu_clean"
# when it last became clean (time.monotonic): ping.py takes a connection clean a moment ago without its ping (3 Dec 2026)
_AT = "_sandredu_clean_at"


def skip_needless() -> bool:
    """Install it on pymysql's Connection, once per process. False when pymysql is not there or not as known."""
    try:
        import pymysql.connections as pc
    except ImportError:
        return False
    C = pc.Connection
    names = ("query", "begin", "commit", "rollback")
    if not all(callable(getattr(C, n, None)) for n in names):
        LOG.warning("pymysql's Connection is not as known: every pooled connection keeps its rollback on return")
        return False
    if getattr(C.rollback, "_sandredu_skip", False):
        return True
    query, begin, commit, rollback = (getattr(C, n) for n in names)

    def _query(self, *args, **kwargs):
        setattr(self, _MARK, False)
        return query(self, *args, **kwargs)

    def _begin(self, *args, **kwargs):
        setattr(self, _MARK, False)
        return begin(self, *args, **kwargs)

    def _commit(self, *args, **kwargs):
        setattr(self, _MARK, False)
        t0 = time.perf_counter()
        try:
            commit(self, *args, **kwargs)
        finally:
            reqtimer.add("commit", time.perf_counter() - t0, count=1)
        setattr(self, _AT, time.monotonic())
        setattr(self, _MARK, True)

    def _rollback(self, *args, **kwargs):
        if getattr(self, _MARK, False):
            reqtimer.count("rollback_unsent")
            return None                     # nothing sent since the last COMMIT or ROLLBACK: nothing to end
        t0 = time.perf_counter()
        try:
            rollback(self, *args, **kwargs)
        finally:
            reqtimer.add("rollback", time.perf_counter() - t0, count=1)
        setattr(self, _AT, time.monotonic())
        setattr(self, _MARK, True)
        return None

    for fn, name in ((_query, "query"), (_begin, "begin"), (_commit, "commit"), (_rollback, "rollback")):
        fn.__name__ = name
        fn.__wrapped__ = getattr(C, name)
    _rollback._sandredu_skip = True
    C.query, C.begin, C.commit, C.rollback = _query, _begin, _commit, _rollback
    return True


def is_clean(dbapi_connection) -> bool:
    """Whether a ROLLBACK on this connection would be skipped (tests, checks)."""
    return bool(getattr(dbapi_connection, _MARK, False))


def clean_at(dbapi_connection: Any) -> Optional[float]:
    """When its last COMMIT or ROLLBACK succeeded (time.monotonic), while nothing was sent on it since; else None."""
    if not getattr(dbapi_connection, _MARK, False):
        return None
    return getattr(dbapi_connection, _AT, None)
