"""A new API process warms up in the background (2 Dec 2026): the recent projects' public templates cached, a create's
reads compiled, their limits prefetched. Measured that day on a live cloud after a restart: a first create of a project
in a new process spent 130 to 240 ms fetching its limits and up to 66 ms on a first template lookup."""

import datetime

import pytest

from sandredu.api import app as api_app
from sandredu.common import context, quota
from sandredu.conf import CONF
from sandredu.db import api as db


@pytest.fixture
def unified():
    CONF.set_override("driver", "unified_limits", group="quota")
    yield
    CONF.clear_override("driver", group="quota")


def _now():
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)


def _sandbox(ctx, project_id, status="running", created_ago_days=0.0, claimed_ago_days=None):
    v = {"template_id": "t1", "engine": "fake", "host": "node1", "vcpus": 1, "memory_mb": 512, "disk_gb": 4,
         "status": status, "project_id": project_id,
         "created_at": _now() - datetime.timedelta(days=created_ago_days)}
    if claimed_ago_days is not None:
        v["claimed_at"] = _now() - datetime.timedelta(days=claimed_ago_days)
    return db.sandbox_create(ctx, v)


def test_recent_projects_most_recent_first_within_the_window():
    ctx = context.get_admin_context()
    _sandbox(ctx, "old", created_ago_days=30)
    _sandbox(ctx, "older-but-claimed", created_ago_days=30, claimed_ago_days=0.5)
    _sandbox(ctx, "fresh", created_ago_days=0.1)
    _sandbox(ctx, "fresh", created_ago_days=2)
    _sandbox(ctx, None, status="warm")                     # a warm VM has no project
    assert db.recent_projects(ctx, 7, 10) == ["fresh", "older-but-claimed"]
    assert db.recent_projects(ctx, 7, 1) == ["fresh"]


def test_warm_up_caches_public_templates_and_prefetches_limits(unified, monkeypatch):
    ctx = context.get_admin_context()
    db.template_create(ctx, {"name": "ubuntu-node", "project_id": "ops", "visibility": "public", "status": "active"})
    db.template_create(ctx, {"name": "mine", "project_id": "p1", "visibility": "private", "status": "active"})
    _sandbox(ctx, "p1", created_ago_days=0.1)
    _sandbox(ctx, "p2", created_ago_days=1)
    asked = []
    monkeypatch.setattr(quota, "prefetch", lambda ids: asked.append(list(ids)) or len(ids))
    api = api_app.API(conductor=object(), agent=object())
    api._warm_up_now()
    assert asked == [["p1", "p2"]]
    assert {k for k in api._tpl_cache} == {("ubuntu-node", "p1"), ("ubuntu-node", "p2")}
    # a create's lookup is now a cache hit: no database read
    monkeypatch.setattr(db, "template_get", lambda *a, **k: pytest.fail("the warm-up cached this lookup"))
    assert api._template(context.RequestContext(project_id="p2"), "ubuntu-node")["name"] == "ubuntu-node"


def test_no_warm_up_without_unified_limits(monkeypatch):
    import threading

    monkeypatch.setattr(threading, "Thread", lambda *a, **k: pytest.fail("no warm-up thread without unified limits"))
    api_app.API(conductor=object(), agent=object()).warm_up()
