"""Host reports are signed with the host's own key (issue #11): a compromised host must not be able to report as
another one (its `live` list would mark that host's sandboxes gone, its `data_url` would draw the API's calls)."""

import time

from sandredu.common import context
from sandredu.common.datapath import derive_host_key, report_signature
from sandredu.conf import CONF
from sandredu.db import api as db
from tests.unit.test_api_flow import call, stack  # noqa: F401  (fixture reused)

SECRET = "master-secret-for-tests"


def _running(app, stack):  # noqa: F811
    call(app, "POST", "/v1/templates", {"name": "g", "engine": "fake", "local_path": str(stack["tdir"]),
                                        "visibility": "public"}, roles="admin,member,reader")
    return call(app, "POST", "/v1/sandboxes", {"template": "g"})[1]["sandbox"]["id"]


def _signed(report, key, at=None):
    report = dict(report, signed_at=time.time() if at is None else at)
    report["sig"] = report_signature(key, report)
    return report


def test_reports_must_come_from_the_host_they_name(stack):  # noqa: F811
    app, c, agent = stack["app"], stack["conductor"], stack["agent"]
    sid = _running(app, stack)
    ctx = context.get_admin_context()
    CONF.set_override("secret", SECRET, group="data_path")
    try:
        # the agent's own signing (inline test mode lists no live sandboxes, so the live list is given here)
        c.report_host(ctx, agent._signed_report({"name": "node1", "live": [sid], "engines": ["fake"]}))
        seen = db.host_get(ctx, "node1")["last_seen"]
        assert db.sandbox_get(ctx, sid)["status"] == "running"
        forged = {"name": "node1", "live": [], "data_url": "http://attacker:9071", "engines": ["fake"]}
        for bad in (_signed(forged, derive_host_key(SECRET, "node2")),        # node2's key
                    forged,                                                     # unsigned
                    _signed(forged, derive_host_key(SECRET, "node1"), at=time.time() - 3600),   # stale
                    _signed(dict(forged, name="node1\u0000x"), derive_host_key(SECRET, "node2"))):   # not a name
            c.report_host(ctx, dict(bad))
        h = db.host_get(ctx, "node1")
        assert h["data_url"] != "http://attacker:9071" and h["last_seen"] == seen
        assert db.sandbox_get(ctx, sid)["status"] == "running"     # its live list was not applied
        good = _signed({"name": "node1", "live": [sid], "engines": ["fake"]}, derive_host_key(SECRET, "node1"))
        c.report_host(ctx, dict(good))
        assert db.host_get(ctx, "node1")["last_seen"] >= seen
        c.report_host(ctx, dict(good))                            # the same report again: a replay, dropped
        assert db.sandbox_get(ctx, sid)["status"] == "running"
    finally:
        CONF.clear_override("secret", group="data_path")


def test_without_a_secret_reports_are_taken_as_before(stack):  # noqa: F811
    app, c, agent = stack["app"], stack["conductor"], stack["agent"]
    ctx = context.get_admin_context()
    agent.report()
    report = agent._signed_report({"name": "node1", "live": [], "engines": ["fake"]})
    assert "sig" not in report                                 # no key configured: nothing to sign with
    c.report_host(ctx, dict(report))
    assert db.host_get(ctx, "node1")["name"] == "node1"
