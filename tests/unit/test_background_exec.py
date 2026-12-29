"""Background commands (exec with wait false, proposal P17, issue #13): started at once, their output read in parts
from offsets (a long poll streams it), listed, killed, capped per sandbox, logged; and the owner process's parsing of
the wrapper's pid line and its bounded output."""

import json
import threading
import time

import pytest

from sandredu.api import app as api_app
from sandredu.conf import CONF
from sandredu.shim import core
from tests.unit.test_api_flow import call, stack  # noqa: F401  (fixture reused)


def _sandbox(app, stack):  # noqa: F811
    call(app, "POST", "/v1/templates", {"name": "g", "engine": "fake", "local_path": str(stack["tdir"]),
                                        "visibility": "public"}, roles="admin,member,reader")
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g"})
    assert st == 201, body
    return body["sandbox"]["id"]


def _follow(app, sid, xid):
    """What a client does to stream: ask from the last offsets, waiting for more, until the command has ended."""
    out = {"stdout": "", "stderr": ""}
    off = {"stdout": 0, "stderr": 0}
    for _ in range(100):
        st, body = call(app, "GET", f"/v1/sandboxes/{sid}/execs/{xid}?stdout_offset={off['stdout']}"
                                    f"&stderr_offset={off['stderr']}&wait_ms=2000")
        assert st == 200, body
        x = body["exec"]
        for kind in out:
            out[kind] += x[kind]
            off[kind] = x[f"{kind}_next"]
        if x["status"] != "running" and not x["stdout_more"] and not x["stderr_more"]:
            return x, out
        if not x["stdout"] and not x["stderr"]:
            # The API answers a long poll at once while the only bytes past the offsets are part of a UTF-8 character
            # (the agent counts them as new, the API holds them back), so a client asking again at once spins until
            # the rest comes. It pauses, as a client should; in this one-process stack the spin starved the owner
            # process's reader and the command never ended (6 of 10 runs once the API's checks got faster, 2 Dec 2026)
            time.sleep(0.01)
    raise AssertionError("the command did not end")


def test_a_background_command_streams_its_output_and_ends(stack):  # noqa: F811
    app = stack["app"]
    sid = _sandbox(app, stack)
    st, body = call(app, "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["fake-ticker", "3", "0.05"], "wait": False})
    assert st == 202 and body["exec"]["status"] == "running", body
    xid = body["exec"]["id"]
    x, out = _follow(app, sid, xid)
    assert out == {"stdout": "tick 1\ntick 2\ntick 3\n", "stderr": ""}       # the wrapper's pid line is not output
    assert x["exit_code"] == 0 and x["pid"] and x["stdout_bytes"] == len(out["stdout"])
    st, body = call(app, "GET", f"/v1/sandboxes/{sid}/execs/{xid}?stdout_offset={x['stdout_next']}")
    assert body["exec"]["stdout"] == "" and body["exec"]["stdout_offset"] == x["stdout_next"]
    st, body = call(app, "GET", f"/v1/sandboxes/{sid}/execs")
    assert [e["id"] for e in body["execs"]] == [xid] and body["execs"][0]["cmdline"] == "fake-ticker 3 0.05"
    st, body = call(app, "GET", f"/v1/sandboxes/{sid}/events")
    kinds = [(e["kind"], e["data"].get("exec_id")) for e in body["events"] if e["kind"].startswith("exec.")]
    assert ("exec.request", xid) in kinds and ("exec.result", xid) in kinds


def test_a_kill_signals_the_commands_process_group(stack):  # noqa: F811
    app = stack["app"]
    sid = _sandbox(app, stack)
    st, body = call(app, "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["sleep", "30"], "wait": False})
    xid = body["exec"]["id"]
    st, body = call(app, "DELETE", f"/v1/sandboxes/{sid}/execs/{xid}?signal=SIGTERM")
    assert st == 202 and body["exec"]["kill_sent"] == "TERM", body
    x, _ = _follow(app, sid, xid)
    assert x["status"] == "exited" and x["signal"] == 15 and x["exit_code"] is None
    st, body = call(app, "DELETE", f"/v1/sandboxes/{sid}/execs/{xid}")          # ended: answered as it is
    assert st == 202 and body["exec"]["status"] == "exited"
    st, body = call(app, "DELETE", f"/v1/sandboxes/{sid}/execs/{xid}?signal=STOP")
    assert st == 400 and "signal must be one of" in json.dumps(body)
    st, body = call(app, "GET", f"/v1/sandboxes/{sid}/execs/no-such-exec")
    assert st == 404 and "no background command" in json.dumps(body)


def test_background_commands_are_capped_per_sandbox_and_wait_is_a_boolean(stack):  # noqa: F811
    app = stack["app"]
    sid = _sandbox(app, stack)
    CONF.set_override("max_execs_per_sandbox", 1, group="agent")
    try:
        st, body = call(app, "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["sleep", "30"], "wait": False})
        xid = body["exec"]["id"]
        st, body = call(app, "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["sleep", "30"], "wait": False})
        assert st == 429 and "max_execs_per_sandbox = 1" in json.dumps(body), body
        call(app, "DELETE", f"/v1/sandboxes/{sid}/execs/{xid}")
        _follow(app, sid, xid)
    finally:
        CONF.clear_override("max_execs_per_sandbox", group="agent")
    st, body = call(app, "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["echo", "x"], "wait": "no"})
    assert st == 400 and "wait must be true or false" in json.dumps(body)
    st, body = call(app, "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["echo", "x"]})       # waits, as before
    assert st == 200 and body["stdout"] == "x\n"


def test_a_character_split_between_frames_is_not_mangled(stack):  # noqa: F811
    app = stack["app"]
    sid = _sandbox(app, stack)
    st, body = call(app, "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["fake-utf8"], "wait": False})
    _, out = _follow(app, sid, body["exec"]["id"])
    assert out["stdout"] == "naïve ✓\n"
    assert api_app._utf8_whole("naïve ✓".encode()[:-1]) == "naïve ".encode()      # a cut ✓ waits for the rest
    assert api_app._utf8_whole("naïve".encode()) == "naïve".encode()


def _bare_shim():
    s = core.Shim.__new__(core.Shim)
    s._bg, s._bg_cond = {}, threading.Condition()
    return s


def test_the_pid_line_split_or_joined_with_output_is_parsed():
    s = _bare_shim()
    b = s._bg["x"] = core._Background("x", ["cmd"], 1)
    s._bg_output(b, "stderr", b"sandredu-exec-")
    s._bg_output(b, "stderr", b"pid 4321\nwarning: early\n")
    assert b.pid == 4321 and bytes(b.buf["stderr"]) == b"warning: early\n"
    c = s._bg["y"] = core._Background("y", ["cmd"], 2)
    s._bg_output(c, "stderr", b"x" * 80)                      # no pid line at all (a broken wrapper): kept as output
    assert c.pid is None and bytes(c.buf["stderr"]) == b"x" * 80


def test_output_is_bounded_and_what_was_dropped_is_counted(monkeypatch):
    s = _bare_shim()
    monkeypatch.setattr(core.Shim, "BG_KEEP_BYTES", 10)
    b = s._bg["x"] = core._Background("x", ["cmd"], 1)
    s._bg_output(b, "stdout", b"0123456789abcdef")
    r = s.exec_get("x", stdout_offset=0)
    assert r["stdout_offset"] == 6 and r["stdout_lost"] == 6 and r["stdout_b64"] == "Njc4OWFiY2RlZg=="
    r = s.exec_get("x", stdout_offset=12, max_bytes=2)
    assert r["stdout_offset"] == 12 and r["stdout_lost"] == 0 and r["stdout_more"] is True
    t0 = time.monotonic()
    r = s.exec_get("x", stdout_offset=16, wait_ms=300)        # nothing new: the long poll ends at its deadline
    assert time.monotonic() - t0 >= 0.25 and r["stdout_b64"] == ""
    with pytest.raises(core.UnknownExec):
        s.exec_get("nope")


@pytest.fixture
def slots(stack, monkeypatch):  # noqa: F811
    """A running command of a project with two command slots in this process, both held, and how long each read of it waited at
    the agent."""
    app = stack["app"]
    sid = _sandbox(app, stack)
    xid = call(app, "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["sleep", "30"], "wait": False})[1]["exec"]["id"]
    asked, real = [], app.agent.exec_get
    monkeypatch.setattr(app.agent, "exec_get", lambda *a, wait_ms, **kw: asked.append(wait_ms) or real(*a, wait_ms=0, **kw))
    CONF.set_override("max_execs_per_project", 2, group="api")
    CONF.set_override("exec_slot_wait_ms", 4000, group="api")
    app._execs["p1"] = 2

    def read(wait_ms):
        t0 = time.monotonic()
        st, body = call(app, "GET", f"/v1/sandboxes/{sid}/execs/{xid}?wait_ms={wait_ms}")
        return st, time.monotonic() - t0, body
    yield app, sid, asked, read
    app._execs.pop("p1", None)
    app._exec_waiters.pop("p1", None)


def test_a_read_that_finds_no_slot_answers_what_there_is(slots):
    # with eight commands followed at once some were refused (429), and their client paused for seconds
    app, _, asked, read = slots
    st, took, _ = read(50)                                         # it asked for less than others wait for a slot
    assert st == 200 and 0.04 <= took < 3 and asked == [0]
    CONF.set_override("exec_slot_wait_ms", 200, group="api")
    st, took, body = read(20000)
    assert st == 200 and body["exec"]["status"] == "running" and 0.19 <= took < 10 and asked == [0, 0]
    assert app._execs == {"p1": 2} and not app._exec_waiters       # it held none, and gives none back
    CONF.set_override("exec_slot_wait_ms", 4000, group="api")
    st, took, _ = read(0)                                          # one that does not wait needs none
    assert st == 200 and took < 3 and asked == [0, 0, 0]


def test_a_read_that_gets_a_slot_in_time_waits_for_the_rest_of_its_time(slots):
    app, _, asked, read = slots
    threading.Timer(0.3, app._give_exec_slot, ["p1"]).start()
    held, real = [], app.agent.exec_get
    app.agent.exec_get = lambda *a, **kw: held.append(app._execs["p1"]) or real(*a, **kw)
    assert read(20000)[0] == 200 and 15000 < asked[0] <= 19750 and held == [2]
    assert app._execs == {"p1": 1}                                 # its own given back
    assert read(20000)[0] == 200 and asked[1] > 19750              # one is free: it waits all its time


def test_reads_beyond_the_waiting_places_are_refused_at_once(slots):
    # answered at once they would be back at once; and so when nothing may wait for a slot at all
    app, _, asked, read = slots
    app._exec_waiters["p1"] = 1                                    # half of the slots
    st, took, body = read(20000)
    assert st == 429 and took < 3 and "max_execs_per_project" in json.dumps(body) and app._exec_waiters == {"p1": 1}
    app._exec_waiters.clear()
    CONF.set_override("exec_slot_wait_ms", 0, group="api")
    assert read(20000)[0] == 429 and asked == [] and not app._exec_waiters and app._execs == {"p1": 2}


def test_a_background_command_starts_though_every_slot_is_held(slots):
    app, sid, _, _ = slots
    t0 = time.monotonic()
    st, body = call(app, "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["sleep", "30"], "wait": False})
    assert st == 202 and time.monotonic() - t0 < 3 and app._execs == {"p1": 2}, body
    CONF.set_override("exec_slot_wait_ms", 50, group="api")
    assert call(app, "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["true"]})[0] == 429      # one that is waited for does not
