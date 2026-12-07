"""The hosts a warm claim may go to, kept fresh in one background thread while creates ask (2 Dec 2026): a create
finds them read, never older than before, and a host this process disabled is never in a list read before it."""

import threading
import time

from sandredu.common import context, hoststate
from sandredu.db import api as db

ADMIN = context.get_admin_context()


def _spy(monkeypatch, during=None):
    calls = []
    real = db.host_list

    def host_list(ctx):
        calls.append(threading.current_thread().name)
        rows = real(ctx)
        if during is not None:
            during(len(calls))
        return rows

    monkeypatch.setattr(db, "host_list", host_list)
    return calls


def _wait(cond, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.01)
    return False


def test_asked_lists_are_read_again_in_the_background_and_a_create_reads_none(monkeypatch):
    db.host_upsert(ADMIN, "node1", {})
    monkeypatch.setattr(hoststate, "KEEP_FRESH_S", 1.0)
    calls = _spy(monkeypatch)
    assert hoststate.up_hosts(ADMIN, max_age_s=0.2) == ["node1"]      # the first ask reads on the request
    assert calls == ["MainThread"]
    assert _wait(lambda: len(calls) >= 4)                              # every 0.1 s in the background
    assert set(calls[1:]) == {"hosts-keep-fresh"}
    seen = len(calls)
    for _ in range(5):                                                 # asks within 0.2 s of a read: no read here
        assert hoststate.up_hosts(ADMIN, max_age_s=0.2) == ["node1"]
        time.sleep(0.05)
    assert "MainThread" not in calls[seen:]
    # no ask for KEEP_FRESH_S: the thread ends, and the reads with it
    assert _wait(lambda: not hoststate._FRESH["thread"].is_alive(), timeout=3)
    ended = len(calls)
    time.sleep(0.3)
    assert len(calls) == ended


def test_a_read_a_forget_overtook_is_read_again(monkeypatch):
    # a read that began before this process disabled a host must not be kept: it may hold the host as enabled
    db.host_upsert(ADMIN, "node1", {})
    db.host_upsert(ADMIN, "node2", {})

    def disable_meanwhile(n):
        if n == 1:
            db.host_update(ADMIN, "node2", {"disabled": True})
            hoststate.forget_up()

    calls = _spy(monkeypatch, during=disable_meanwhile)
    assert hoststate.up_hosts(ADMIN) == ["node1"]
    assert len(calls) == 2


def test_off_with_zero(monkeypatch):
    db.host_upsert(ADMIN, "node1", {})
    calls = _spy(monkeypatch)
    hoststate.up_hosts(ADMIN, max_age_s=0.2)
    time.sleep(0.3)
    assert calls == ["MainThread"] and hoststate._FRESH["thread"] is None
