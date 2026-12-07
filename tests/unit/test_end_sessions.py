"""The action end_sessions (redu's security and money review of 892a71a, item 2): a sandbox's terminal and SSH sessions
through the engine ended on demand, all of them, those of one kind, or one by its id. An engine terminal is a root
shell, and only its idle timeout or the sandbox's end used to end it."""

import uuid

from sandredu.wsclient import WSClient
from tests.unit.test_api_flow import call
from tests.unit.test_ssh import ALICE
from tests.unit.test_terminal import _closed, _events, _open, _sandbox, _shim, _until, _wait, stack, term  # noqa: F401

ACTION = "/v1/sandboxes/{}/action"


def _end(term, sid, project="p1", **body):
    return call(term["app"], "POST", ACTION.format(sid), {"action": "end_sessions", **body}, project=project)


def _ssh(term, sid):
    assert call(term["app"], "PUT", f"/v1/sandboxes/{sid}/ssh_keys", {"keys": [ALICE]})[0] == 200
    st, r = call(term["app"], "POST", f"/v1/sandboxes/{sid}/ssh", {})
    assert st == 201, r
    c = WSClient.connect(r["ssh"]["url"], r["ssh"]["token"], protocol="sandredu.ssh.v1")
    assert _until(c, b"SSH-2.0-fake")                         # binary from the first message: no ready
    return c, r["ssh"]


def test_all_of_a_sandboxs_sessions_end_at_once(term):
    sid = _sandbox(term)
    t, _ = _open(term, sid)
    assert t.recv(timeout=5)[0] == "text"                     # ready
    s, _ = _ssh(term, sid)
    assert _shim(term, sid).streams_open() == 2
    st, r = _end(term, sid)
    assert st == 200 and r["result"] == {"ended": 2}, r
    assert _closed(t) is not None and _closed(s) is not None
    assert _wait(lambda: _shim(term, sid).streams_open() == 0)
    ev = _events(term, sid)
    assert [e["data"]["reason"] for e in ev if e["kind"] in ("terminal.close", "ssh.close")] == \
        ["ended by request", "ended by request"]
    rec = [e for e in ev if e["kind"] == "sessions.ended"][-1]["data"]
    assert rec["ended"] == 2 and rec["kind"] is None and rec["user_id"]
    st, r = _end(term, sid)                                   # nothing open now
    assert st == 200 and r["result"] == {"ended": 0}, r


def test_one_session_by_its_id_or_one_kind(term):
    sid = _sandbox(term)
    a, ta = _open(term, sid)
    b, _ = _open(term, sid)
    assert a.recv(timeout=5)[0] == "text" and b.recv(timeout=5)[0] == "text"
    s, _ = _ssh(term, sid)
    st, r = _end(term, sid, session_id=ta["id"])
    assert st == 200 and r["result"] == {"ended": 1}, r
    assert _closed(a) is not None
    b.send_bytes(b"echo still-here\n")
    assert _until(b, b"still-here")                           # the other terminal goes on
    st, r = _end(term, sid, kind="ssh")
    assert st == 200 and r["result"] == {"ended": 1}, r
    assert _closed(s) is not None
    b.send_bytes(b"echo and-here\n")
    assert _until(b, b"and-here")
    st, r = _end(term, sid, kind="terminal")
    assert st == 200 and r["result"] == {"ended": 1}, r
    assert _closed(b) is not None


def test_requests_are_checked_and_another_projects_sandbox_is_not_found(term):
    sid = _sandbox(term)
    assert _end(term, sid, kind="shell")[0] == 400
    assert _end(term, sid, session_id="not-an-id")[0] == 400
    assert _end(term, sid, session_id=str(uuid.uuid4()))[1]["result"] == {"ended": 0}
    t, _ = _open(term, sid)
    assert t.recv(timeout=5)[0] == "text"
    assert _end(term, sid, project="p2")[0] == 404
    assert _shim(term, sid).streams_open() == 1               # untouched
    t.close()


def test_a_suspended_sandbox_is_not_woken(term):
    sid = _sandbox(term)
    st, r = call(term["app"], "POST", ACTION.format(sid), {"action": "suspend"})
    assert st == 200, r
    st, r = _end(term, sid)
    assert st == 200 and r["result"] == {"ended": 0}, r
    assert _shim(term, sid).state == "suspended"
    st, r = call(term["app"], "GET", f"/v1/sandboxes/{sid}")
    assert r["sandbox"]["status"] == "suspended"


def test_review_a_session_handed_out_before_its_sandboxs_sessions_ended_does_not_open(term):
    """A token minted before end_sessions opened a working shell after it (the review of the review's fixes,
    finding 5)."""
    from tests.unit.test_terminal import _terminal

    sid = _sandbox(term)
    st, r = _terminal(term, sid)
    assert st == 201, r
    early = r["terminal"]
    st, r = _end(term, sid)
    assert st == 200 and r["result"] == {"ended": 0}, r
    c = WSClient.connect(early["url"], early["token"])
    assert _closed(c)[0] == 4409
    assert _shim(term, sid).streams_open() == 0
    later, _ = _open(term, sid)                               # one asked for after the end opens
    assert later.recv(timeout=5)[0] == "text"
    later.close()
    # ended by its id before it was opened
    st, r = _terminal(term, sid)
    one = r["terminal"]
    assert _end(term, sid, session_id=one["id"])[1]["result"] == {"ended": 0}
    c = WSClient.connect(one["url"], one["token"])
    assert _closed(c)[0] == 4409
