"""The API's kept network and group checks (api/app.py _caller_check, [api] caller_check_cache_s): an answer past the
cache's time but within CALLER_CHECK_STALE_MAX_S is given at once while one background request asks Neutron again (3 Dec
2026: a cold check cost 285 to 405 ms of a create, once a minute in each of six API processes). A refresh that finds
nothing removes the entry, so the next create is refused; an entry past the limit is asked again on the request."""
import time

from sandredu.api import app as api_app
from sandredu.common import context
from sandredu.conf import CONF

PATH, KEY = "/v2.0/networks/n1", "network"


def _setup(monkeypatch, answers):
    asked = []

    def as_caller(ctx, path, key):
        asked.append(path)
        return answers[0]
    monkeypatch.setattr(api_app, "_neutron_as_caller", as_caller)
    CONF.set_override("caller_check_cache_s", 60, group="api")
    return asked


def _ctx():
    return context.RequestContext(user_id="u", project_id="p1", roles=["member"])


def _wait_refreshed(timeout=5.0):
    t0 = time.time()
    while api_app._CALLER_REFRESHING and time.time() - t0 < timeout:
        time.sleep(0.01)


def test_a_stale_answer_is_given_at_once_and_renewed_behind(monkeypatch):
    answers = [{"id": "n1", "project_id": "p1"}]
    asked = _setup(monkeypatch, answers)
    try:
        ctx = _ctx()
        assert api_app._caller_check(ctx, "network", "n1", PATH, KEY) == answers[0]   # asked once, kept
        ck = next(iter(api_app._CALLER_CHECKS))
        api_app._CALLER_CHECKS[ck] = (time.monotonic() - 120, answers[0])           # stale: past 60 s
        answers[0] = {"id": "n1", "project_id": "p1", "renewed": True}
        got = api_app._caller_check(ctx, "network", "n1", PATH, KEY)
        assert got.get("renewed") is None                                           # the kept one, at once
        _wait_refreshed()
        assert len(asked) == 2 and api_app._CALLER_CHECKS[ck][1].get("renewed") is True
        assert time.monotonic() - api_app._CALLER_CHECKS[ck][0] < 5                  # renewed now
    finally:
        CONF.clear_override("caller_check_cache_s", group="api")


def test_a_refresh_that_finds_nothing_drops_the_entry_and_the_next_create_is_refused(monkeypatch):
    answers = [{"id": "n1", "project_id": "p1"}]
    asked = _setup(monkeypatch, answers)
    try:
        ctx = _ctx()
        api_app._caller_check(ctx, "network", "n1", PATH, KEY)
        ck = next(iter(api_app._CALLER_CHECKS))
        api_app._CALLER_CHECKS[ck] = (time.monotonic() - 120, answers[0])
        answers[0] = None                                                            # unshared, deleted
        api_app._caller_check(ctx, "network", "n1", PATH, KEY)                      # the stale one, once
        _wait_refreshed()
        assert ck not in api_app._CALLER_CHECKS
        assert api_app._caller_check(ctx, "network", "n1", PATH, KEY) is None       # asked again: refused
        assert len(asked) == 3
    finally:
        CONF.clear_override("caller_check_cache_s", group="api")


def test_an_entry_past_the_limit_is_asked_on_the_request(monkeypatch):
    answers = [{"id": "n1", "project_id": "p1"}]
    asked = _setup(monkeypatch, answers)
    try:
        ctx = _ctx()
        api_app._caller_check(ctx, "network", "n1", PATH, KEY)
        ck = next(iter(api_app._CALLER_CHECKS))
        api_app._CALLER_CHECKS[ck] = (time.monotonic() - api_app.CALLER_CHECK_STALE_MAX_S - 1, answers[0])
        answers[0] = {"id": "n1", "project_id": "p1", "fresh": True}
        assert api_app._caller_check(ctx, "network", "n1", PATH, KEY).get("fresh") is True   # asked now
        assert len(asked) == 2 and not api_app._CALLER_REFRESHING
    finally:
        CONF.clear_override("caller_check_cache_s", group="api")
