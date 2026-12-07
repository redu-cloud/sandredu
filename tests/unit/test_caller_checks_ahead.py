"""A project's kept network checks asked again while the project is active (redu's speed plan of 4 Dec 2026, S5;
analysis E3): after the answer of any request of a project is written, the kept answers of that project and admin flag
that are no longer fresh are asked again with that request's own token, at most once a minute per project and admin
flag in a process. Pinned here, with the security properties first:
- an answer older than CALLER_CHECK_STALE_MAX_S (1 hour) is never served, whatever the renewals did;
- a refusal is never kept: it removes the entry, and the next create asks and is refused;
- no token is kept: nothing holds the request's context once its questions are answered;
- only the request's own project and admin flag, only what is no longer fresh, never twice at once;
- nothing before the answer is written, nothing without a token or where answers are not kept, nothing for a streamed
  body, and the answer's Content-Length unchanged."""

import concurrent.futures
import gc
import time
import weakref

import pytest
import webob

from sandredu.api import app as api_app
from sandredu.common import context
from sandredu.conf import CONF
from tests.unit.test_api_flow import stack  # noqa: F401  (fixture reused)

NET = "11111111-2222-3333-4444-555555555555"
SG1 = "aaaaaaaa-0000-0000-0000-000000000001"
NETWORK = f"/v2.0/networks/{NET}"
GROUP = f"/v2.0/security-groups/{SG1}"
MEMBER_NET = ("p1", False, "network", NET)
FOUND = {"id": NET, "project_id": "p1"}


@pytest.fixture(autouse=True)
def kept():
    CONF.set_override("caller_check_cache_s", 60, group="api")
    yield
    CONF.clear_override("caller_check_cache_s", group="api")


def _neutron(monkeypatch, answer=lambda ctx, path: FOUND):
    asked = []

    def as_caller(ctx, path, key):
        asked.append((ctx.auth_token, path))
        out = answer(ctx, path)
        if isinstance(out, Exception):
            raise out
        return out

    monkeypatch.setattr(api_app, "_neutron_as_caller", as_caller)
    return asked


def _keep(ck, age_s, answer=None):
    api_app._CALLER_CHECKS[ck] = (time.monotonic() - age_s, answer or {"id": ck[3], "project_id": ck[0], "old": True})


def _get(app, token="tok-p1", project="p1", roles="member,reader"):
    req = webob.Request.blank("/v1/sandboxes", method="GET")
    req.headers.update({"X-Project-Id": project, "X-User-Id": "alice", "X-Roles": roles})
    if token:
        req.headers["X-Auth-Token"] = token
    return req.get_response(app)


def _settled(timeout=5.0):
    t0 = time.monotonic()
    while api_app._CALLER_REFRESHING and time.monotonic() - t0 < timeout:
        time.sleep(0.005)
    assert not api_app._CALLER_REFRESHING


def _no_more(asked, n, wait_s=0.5):
    """Still `n` questions after `wait_s`: any the pool would have run by then has."""
    time.sleep(wait_s)
    assert len(asked) == n, asked


def _member(token="tok-p1"):
    return context.RequestContext(user_id="alice", project_id="p1", roles=["member"], auth_token=token)


def test_a_projects_request_renews_its_kept_checks_once_its_answer_is_written(stack, monkeypatch):  # noqa: F811
    asked = _neutron(monkeypatch)
    _keep(MEMBER_NET, 600)
    resp = _get(stack["app"])
    assert resp.status_int == 200 and "Content-Length" in resp.headers
    assert asked == [] and api_app._CALLER_AHEAD == {}            # nothing before the answer is written
    body = resp.body                                                # written, and closed as a server does
    assert resp.content_length == len(body)
    _settled()
    assert asked == [("tok-p1", NETWORK)]                           # with the request's own token
    t, answer = api_app._CALLER_CHECKS[MEMBER_NET]
    assert answer == FOUND and time.monotonic() - t < 5            # renewed now


def test_only_its_own_project_and_admin_flag_and_only_what_is_no_longer_fresh(stack, monkeypatch):  # noqa: F811
    asked = _neutron(monkeypatch)
    _keep(MEMBER_NET, 600)
    _keep(("p1", True, "network", NET), 600)                        # an admin's answer: Neutron shows admins more
    _keep(("p2", False, "network", NET), 600)                       # another project's
    _keep(("p1", False, "security_group", SG1), 10)                 # fresh
    _keep(("p1", False, "port", "x"), 600)                          # a kind never asked again
    _get(stack["app"]).body
    _settled()
    assert asked == [("tok-p1", NETWORK)]
    _get(stack["app"], token="tok-admin", roles="admin,member,reader").body
    _settled()
    assert asked[1:] == [("tok-admin", NETWORK)]                    # the admin's, with the admin's token
    assert api_app._CALLER_CHECKS[("p2", False, "network", NET)][1].get("old") is True


def test_at_most_once_a_minute_per_project_and_admin_flag_and_never_twice_at_once(stack, monkeypatch):  # noqa: F811
    asked = _neutron(monkeypatch)
    _keep(MEMBER_NET, 600)
    _get(stack["app"]).body
    _settled()
    _keep(MEMBER_NET, 600)
    _get(stack["app"]).body
    _settled()
    assert len(asked) == 1                                          # within the minute: not asked again
    api_app._CALLER_AHEAD[("p1", False)] -= api_app.CALLER_AHEAD_EVERY_S + 1
    api_app._CALLER_REFRESHING.add(MEMBER_NET)                      # being asked already (a stale use's refresh)
    _get(stack["app"]).body
    _no_more(asked, 1)
    api_app._CALLER_REFRESHING.clear()
    api_app._CALLER_AHEAD[("p1", False)] -= api_app.CALLER_AHEAD_EVERY_S + 1
    api_app._CALLER_ASKED[MEMBER_NET] = (concurrent.futures.Future(), 0)   # asked early by a create
    _get(stack["app"]).body
    _no_more(asked, 1)
    api_app._CALLER_ASKED.clear()
    api_app._CALLER_AHEAD[("p1", False)] -= api_app.CALLER_AHEAD_EVERY_S + 1
    _get(stack["app"]).body
    _settled()
    assert len(asked) == 2                                          # a minute later


def test_a_refusal_removes_the_entry_and_is_never_kept(stack, monkeypatch):  # noqa: F811
    asked = _neutron(monkeypatch, answer=lambda ctx, path: None)    # unshared or deleted since
    _keep(MEMBER_NET, 600)
    _get(stack["app"]).body
    _settled()
    assert MEMBER_NET not in api_app._CALLER_CHECKS and len(asked) == 1
    # the next create asks on its path, and is refused
    assert api_app._caller_check(_member(), "network", NET, NETWORK, "network") is None
    assert MEMBER_NET not in api_app._CALLER_CHECKS and len(asked) == 2


def test_an_answer_older_than_an_hour_is_never_served(stack, monkeypatch):  # noqa: F811
    old = api_app.CALLER_CHECK_STALE_MAX_S + 60
    now = {"answer": RuntimeError("Neutron: 503")}
    asked = _neutron(monkeypatch, answer=lambda ctx, path: now["answer"])
    _keep(MEMBER_NET, old)
    _get(stack["app"]).body                                         # its renewal fails: the entry stays as it was
    _settled()
    assert len(asked) == 1 and time.monotonic() - api_app._CALLER_CHECKS[MEMBER_NET][0] >= old
    now["answer"] = None                                            # Neutron refuses it now
    assert api_app._caller_check(_member(), "network", NET, NETWORK, "network") is None     # asked, not the old one
    now["answer"] = {"id": NET, "project_id": "p1", "now": True}
    _keep(MEMBER_NET, old)
    assert api_app._caller_check(_member(), "network", NET, NETWORK, "network").get("now") is True
    assert len(asked) == 3


def test_no_token_is_kept(stack, monkeypatch):  # noqa: F811
    asked = _neutron(monkeypatch)
    _keep(MEMBER_NET, 600)
    # oslo.context keeps the last context made in a thread as its "current" one (until the thread's next request):
    # made with overwrite=False under another, it is not kept there, so only what this code holds is measured
    context.RequestContext(user_id="someone", project_id="p0")
    ctx = context.RequestContext(user_id="alice", project_id="p1", roles=["member"], auth_token="tok-secret",
                                 overwrite=False)
    ref = weakref.ref(ctx)
    assert api_app._caller_refresh_ahead(ctx) == 1
    _settled()
    assert asked == [("tok-secret", NETWORK)]
    del ctx
    gc.collect()
    assert ref() is None                                            # nothing holds the request's context
    for kept in (api_app._CALLER_AHEAD, api_app._CALLER_CHECKS, api_app._CALLER_REFRESHING, api_app._CALLER_ASKED):
        assert "tok-secret" not in repr(kept)
    # through the API too: the answer and its questions done, the token is nowhere
    _keep(MEMBER_NET, 600)
    api_app._CALLER_AHEAD.clear()
    _get(stack["app"], token="tok-request").body
    _settled()
    for kept in (api_app._CALLER_AHEAD, api_app._CALLER_CHECKS, api_app._CALLER_REFRESHING, api_app._CALLER_ASKED):
        assert "tok-request" not in repr(kept)


def test_nothing_without_a_token_or_where_answers_are_not_kept_or_for_a_streamed_body(stack, monkeypatch):  # noqa: F811
    asked = _neutron(monkeypatch)
    _keep(MEMBER_NET, 600)
    _get(stack["app"], token=None).body                             # no token: never the service user's view
    assert api_app._caller_refresh_ahead(_member(None)) == 0
    resp = webob.Response(body=b"{}")
    assert isinstance(api_app._with_refresh_ahead(resp, _member(None)).app_iter, list)
    CONF.set_override("caller_check_cache_s", 0, group="api")
    assert isinstance(api_app._with_refresh_ahead(webob.Response(body=b"{}"), _member()).app_iter, list)
    assert api_app._caller_refresh_ahead(_member()) == 0
    CONF.set_override("caller_check_cache_s", 60, group="api")
    body = iter([b"a", b"b"])
    streamed = webob.Response(app_iter=body)
    assert api_app._with_refresh_ahead(streamed, _member()) is streamed and streamed.app_iter is body
    assert asked == [] and api_app._CALLER_AHEAD == {}
    # POSITIVE CONTROL: with a token, the same request asks
    _get(stack["app"]).body
    _settled()
    assert asked == [("tok-p1", NETWORK)]
