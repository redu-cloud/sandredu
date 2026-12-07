"""Work a request starts for later runs once its answer is written (common/later.py; redu's speed plan of 4 Dec 2026, S3,
engine-web-checks E7), and the web layer's `pre` split into its keystonemiddleware and dispatch parts (E11's timer).

What is checked here:
  - outside a request the work runs at once, as before; inside one it waits for the answer's body to be written (the
    chunk after the last asked for, or the body closed), once; a job that cannot start has its mark undone and the others
    still run; a streamed answer, or a dispatch that raised, has the work run at once;
  - each kind: the after-answer casts and the running write (a delete the request may wait for stays at once), the
    template refresh, the stale network check's refresh, the quota's limits and enforcer, the hosts' keep-fresh thread
    (made once while its request's answer is being written);
  - `pre` split: keystonemiddleware's part (`auth`) and the dispatch's, in Server-Timing; no `auth` without it.
"""
import threading
import time
import types

import pytest
import webob

from sandredu.api import app as api_app
from sandredu.common import context, hoststate, later, quota, reqtimer
from sandredu.conf import CONF
from sandredu.db import api as db

from tests.unit.test_api_flow import call, stack  # noqa: F401  (fixture reused)
from tests.unit.test_create_first_exec import _template


@pytest.fixture(autouse=True)
def _no_request_left():
    later.end()
    yield
    later.end()


def _starts(monkeypatch):
    """Names of threads started from now on."""
    started = []
    real = threading.Thread.start

    def start(self):
        started.append(self.name)
        return real(self)
    monkeypatch.setattr(threading.Thread, "start", start)
    return started


# -- the mechanism ---------------------------------------------------------------------------------------------------
def test_outside_a_request_at_once_inside_once_its_answer_is_written():
    ran = []
    later.soon(lambda: ran.append("now"))
    assert ran == ["now"] and not later.active()
    later.begin()
    later.soon(lambda: ran.append("a"))
    later.soon(lambda: ran.append("b"))
    assert ran == ["now"]
    jobs = later.end()
    body = later.ThenClose([b"x", b"y"], lambda: later.run(jobs))
    it = iter(body)
    assert next(it) == b"x" and next(it) == b"y" and ran == ["now"]   # not before the last chunk was written
    with pytest.raises(StopIteration):
        next(it)                                                        # the chunk after the last asked for
    assert ran == ["now", "a", "b"]
    body.close()
    assert ran == ["now", "a", "b"]                                     # once
    closed = []
    early = later.ThenClose([b"x"], lambda: closed.append(1))
    early.close()                                                       # a client gone: closed before the end
    assert closed == [1] and list(early) == [b"x"] and closed == [1]


def test_a_job_that_cannot_start_has_its_mark_undone_and_the_others_run():
    marks, ran = {"refreshing"}, []

    def boom():
        raise RuntimeError("can't start new thread")
    later.run([(boom, lambda: marks.discard("refreshing")), (lambda: ran.append(1), None)])
    assert marks == set() and ran == [1]


def test_a_streamed_answer_or_a_dispatch_that_raised_has_the_work_at_once(monkeypatch):
    ran = []
    streamed = webob.Response(app_iter=iter([b"a"]))
    assert api_app._with_later(streamed, None, [(lambda: ran.append("streamed"), None)]) is streamed
    assert ran == ["streamed"]
    api = api_app.API.__new__(api_app.API)
    api.mapper = types.SimpleNamespace(match=lambda environ: {"action": "boom"})

    def boom(req, ctx):
        later.soon(lambda: ran.append("raised"))
        raise KeyboardInterrupt()
    api.boom = boom
    api._context = lambda req: context.get_admin_context()
    with pytest.raises(KeyboardInterrupt):
        webob.Request.blank("/v1/x").get_response(api)
    assert ran == ["streamed", "raised"] and not later.active()


# -- each kind ----------------------------------------------------------------------------------------------------------
def test_the_running_write_and_the_cast_start_once_the_answer_is_written(stack, monkeypatch):  # noqa: F811
    _template(stack)
    app = stack["app"]
    monkeypatch.setattr(app, "_after_answer", api_app.API._after_answer.__get__(app))   # the real background
    submitted = []
    real = app._running_bg.submit
    monkeypatch.setattr(app._running_bg, "submit", lambda fn, *a: submitted.append(fn) or real(fn, *a))
    req = webob.Request.blank("/v1/sandboxes", method="POST")
    req.headers.update({"X-Project-Id": "p1", "X-User-Id": "alice", "X-Roles": "member,reader"})
    req.body, req.content_type = b'{"template": "node"}', "application/json"
    resp = req.get_response(app)
    assert resp.status_int == 201 and submitted == []                 # answered: nothing started yet
    sid = resp.json["sandbox"]["id"]                                   # its body read (written): now
    assert len(submitted) == 1
    app.drain(5)
    assert db.sandbox_get(context.get_admin_context(), sid)["status"] == "running"


def test_a_delete_the_request_may_wait_for_is_submitted_at_once(stack, monkeypatch):  # noqa: F811
    app = stack["app"]
    later.begin()
    try:
        f = api_app.API._after_answer(app, lambda: None, now=True)
        assert f is not None
        assert api_app.API._after_answer(app, lambda: None) is None    # kept for later
        assert len(later.end()) == 1
    finally:
        later.end()
    f.result(5)


def test_the_template_refresh_starts_once_the_answer_is_written(stack, monkeypatch):  # noqa: F811
    _template(stack, warm=False)
    app = stack["app"]
    ctx = context.RequestContext(project_id="p1", user_id="u", roles=["member"])
    app._template(ctx, "node")
    key = ("node", "p1")
    exp, row = app._tpl_cache[key]
    app._tpl_cache[key] = (time.monotonic() - 1, row)                 # expired: refreshed in the background
    started = _starts(monkeypatch)
    later.begin()
    assert app._template(ctx, "node") == row
    assert "template-refresh" not in started
    jobs = later.end()
    later.run(jobs)
    assert started.count("template-refresh") == 1
    # a refresh that could not start is tried again by the next lookup
    app._tpl_refreshing.clear()
    app._tpl_cache[key] = (time.monotonic() - 1, row)
    later.begin()
    app._template(ctx, "node")
    jobs = later.end()
    monkeypatch.setattr(threading.Thread, "start", lambda self: (_ for _ in ()).throw(RuntimeError("no thread")))
    later.run(jobs)
    assert key not in app._tpl_refreshing


def test_a_stale_network_checks_refresh_starts_once_the_answer_is_written(monkeypatch):
    ck = ("p1", False, "network", "n1")
    monkeypatch.setattr(api_app, "_caller_renew", lambda *a: None)
    started = _starts(monkeypatch)
    later.begin()
    api_app._refresh_caller_check(context.get_admin_context(), ck, "/v2.0/networks/n1", "network")
    assert "caller-check-refresh" not in started and ck in api_app._CALLER_REFRESHING
    jobs = later.end()
    later.run(jobs)
    assert "caller-check-refresh" in started
    time.sleep(0.05)
    api_app._CALLER_REFRESHING.discard(ck)
    later.begin()
    api_app._refresh_caller_check(context.get_admin_context(), ck, "/v2.0/networks/n1", "network")
    jobs = later.end()
    monkeypatch.setattr(threading.Thread, "start", lambda self: (_ for _ in ()).throw(RuntimeError("no thread")))
    later.run(jobs)
    assert ck not in api_app._CALLER_REFRESHING                       # asked again by the next create


def test_the_quotas_refreshes_start_once_the_answer_is_written(monkeypatch):
    CONF.set_override("limits_cache_s", 1, group="quota")
    monkeypatch.setattr(quota, "_refresh", lambda pid: None)
    monkeypatch.setattr(quota, "_rebuild_enforcer", lambda: None)
    quota._LIMITS["p-later"] = (time.monotonic() - 10, {"sandboxes": 3})
    enf = types.SimpleNamespace(model=types.SimpleNamespace(name="flat"))
    monkeypatch.setattr(quota, "_ENFORCER", enf)
    monkeypatch.setattr(quota, "_ENFORCER_AT", time.monotonic() - quota.ENFORCER_MAX_AGE_S - 1)
    monkeypatch.setattr(quota, "_ENFORCER_REBUILDING", False)
    started = _starts(monkeypatch)
    try:
        later.begin()
        assert quota._project_limits("p-later") == {"sandboxes": 3} and quota._enforcer() is enf
        assert "quota-refresh" not in started and "quota-enforcer" not in started
        jobs = later.end()
        later.run(jobs)
        assert "quota-refresh" in started and "quota-enforcer" in started
        # not started: marks undone, so the next request starts them
        quota._REFRESHING.discard("p-later")
        monkeypatch.setattr(quota, "_ENFORCER_REBUILDING", False)
        later.begin()
        quota._project_limits("p-later")
        quota._enforcer()
        jobs = later.end()
        assert "p-later" in quota._REFRESHING and quota._ENFORCER_REBUILDING
        monkeypatch.setattr(threading.Thread, "start", lambda self: (_ for _ in ()).throw(RuntimeError("no thread")))
        later.run(jobs)
        assert "p-later" not in quota._REFRESHING and quota._ENFORCER_REBUILDING is False
    finally:
        quota._LIMITS.pop("p-later", None)
        quota._REFRESHING.discard("p-later")
        CONF.clear_override("limits_cache_s", group="quota")


def test_the_hosts_keep_fresh_thread_is_made_once_and_starts_once_the_answer_is_written(monkeypatch):
    monkeypatch.setattr(hoststate, "KEEP_FRESH_S", 1.0)
    monkeypatch.setattr(hoststate, "_keep_fresh", lambda: None)
    monkeypatch.setitem(hoststate._FRESH, "thread", None)
    later.begin()
    hoststate._asked(5.0)
    t = hoststate._FRESH["thread"]
    hoststate._asked(5.0)                                             # starting: not made again
    assert hoststate._FRESH["thread"] is t and t.ident is None
    jobs = later.end()
    later.run(jobs)
    assert t.ident is not None
    t.join(2)
    # one that could not start is forgotten, so the next ask makes another
    monkeypatch.setattr(threading.Thread, "start", lambda self: (_ for _ in ()).throw(RuntimeError("no thread")))
    later.begin()
    hoststate._asked(5.0)
    t2 = hoststate._FRESH["thread"]
    jobs = later.end()
    later.run(jobs)
    assert t2 is not t and hoststate._FRESH["thread"] is None


# -- `pre` split ---------------------------------------------------------------------------------------------------------
def test_pre_is_split_into_keystonemiddlewares_part_and_the_dispatchs(monkeypatch):
    from keystonemiddleware import auth_token

    from tests.unit.test_reqtimer import _call

    class Auth:                                                       # keystonemiddleware's place in the pipeline
        def __init__(self, app, conf):
            self.app = app

        def __call__(self, environ, start_response):
            time.sleep(0.004)                                         # the token from memcached, its MAC and the rest
            environ.update({"HTTP_X_IDENTITY_STATUS": "Confirmed", "HTTP_X_PROJECT_ID": "p1", "HTTP_X_USER_ID": "u",
                            "HTTP_X_ROLES": "reader,member"})
            return self.app(environ, start_response)
    monkeypatch.setattr(auth_token, "AuthProtocol", Auth)
    monkeypatch.setattr(quota, "warm_up", lambda: None)
    monkeypatch.setattr(api_app.API, "warm_up", lambda self: None)
    before = CONF.api.auth_strategy
    CONF.set_override("auth_strategy", "keystone", group="api")
    try:
        seen, _ = _call(api_app.build_app(conductor=object(), agent=object()), path="/v1/sandboxes", method="GET")
    finally:
        CONF.set_override("auth_strategy", before, group="api")
    st = seen["headers"]["Server-Timing"]
    parts = dict(x.split(";dur=") for x in st.split(", ") if ";dur=" in x)
    assert float(parts["auth"]) >= 4 and float(parts["dispatch"]) >= 0 and float(parts["pre"]) >= float(parts["auth"])
    CONF.set_override("auth_strategy", "noauth", group="api")
    try:
        noauth, _ = _call(api_app.build_app(conductor=object(), agent=object()), path="/v1/sandboxes", method="GET")
    finally:
        CONF.set_override("auth_strategy", before, group="api")
    st = noauth["headers"]["Server-Timing"]
    assert "dispatch;dur=" in st and "auth;dur=" not in st


def test_the_marks_make_parts_only_inside_a_request():
    reqtimer.mark("api")
    reqtimer.begin()
    try:
        reqtimer.mark("auth")
        time.sleep(0.002)
        reqtimer.mark("api")
        time.sleep(0.001)
        reqtimer.app_start("x")
        parts = reqtimer.parts()
    finally:
        reqtimer.end()
    assert parts["auth"] >= 2 and parts["dispatch"] >= 1
    reqtimer.begin()
    try:
        reqtimer.app_start("x")                                       # no marks: no parts
        assert reqtimer.parts() == {}
    finally:
        reqtimer.end()
