"""Whole control plane in one process: API -> (direct RPC) -> conductor / agent -> shim -> fake guest."""

import json
import time

import pytest
import webob

from sandredu.agent.manager import AgentManager
from sandredu.api import app as api_app
from sandredu.common import context, exception
from sandredu.conductor.manager import ConductorManager
from sandredu.conf import CONF
from sandredu.db import api as db
from sandredu.placement import client as pclient
from tests.unit.fake_placement import FakePlacement
from tests.unit.fakes import DirectAgentAPI, DirectConductorAPI, FakeEngine


@pytest.fixture
def stack(tmp_path):
    CONF.set_override("shim_mode", "inline", group="agent")
    CONF.set_override("warm_per_template", 2, group="seam")
    fp = FakePlacement()
    fp.add_root("node1", "root-1", {"VCPU": 8, "MEMORY_MB": 8192, "DISK_GB": 100})
    placement = pclient.PlacementClient(adapter=fp)
    agents = {}
    agent_api = DirectAgentAPI(agents)
    conductor = ConductorManager(host="ctl", placement=placement, agent=agent_api, service_project_id="svc",
                                 service_user_id="sandredu")
    conductor_api = DirectConductorAPI(conductor)
    agent = AgentManager(host="node1", placement=placement, conductor=conductor_api,
                         engines={"fake": FakeEngine()})
    agents["node1"] = agent
    agent.report()   # placement providers + host row
    tdir = tmp_path / "tpl"
    tdir.mkdir()
    for f in ("rootfs.ext4", "scratch.ext4", "vmlinux"):
        (tdir / f).write_text("x")
    app = api_app.API(conductor=conductor_api, agent=agent_api)
    # after-answer work (the post_claim cast) runs at once here: on SQLite its database writes in a second thread
    # raced the test's next request ("database is locked", a flaky failure measured in 1 of 7 runs)
    app._after_answer = lambda fn, *args, **kw: fn(*args)
    yield {"app": app, "fp": fp, "conductor": conductor, "agent": agent, "tdir": tdir}
    # background work must end inside its test: a warm fill or cast that outlives it writes into the next test's
    # database (flaky failures, measured)
    app.drain()
    agent.drain()


def call(app, method, path, body=None, project="p1", roles="member,reader", raw=None):
    req = webob.Request.blank(path, method=method)
    req.headers["X-Project-Id"] = project
    req.headers["X-User-Id"] = "alice"
    req.headers["X-Roles"] = roles
    if body is not None:
        req.body = json.dumps(body).encode()
        req.content_type = "application/json"
    if raw is not None:
        req.body = raw
    resp = req.get_response(app)
    try:
        return resp.status_int, resp.json
    except Exception:
        return resp.status_int, resp.body


def wait_warm(n, timeout=10):
    t0 = time.time()
    while time.time() - t0 < timeout:
        rows = db.sandbox_list(context.get_admin_context(), statuses=["warm"], include_warm=True)
        if len(rows) >= n:
            return rows
        time.sleep(0.01)
    raise AssertionError("warm VMs did not become ready")


def test_full_flow_warm_then_cold(stack, monkeypatch):
    # the classic flow with paused warm VMs (keep_warm_running = none); test_warm_vms_can_stay_running covers the other
    CONF.set_override("keep_warm_running", "none", group="agent")
    app = stack["app"]
    st, body = call(app, "POST", "/v1/templates", {"name": "node", "engine": "fake",
                                                    "local_path": str(stack["tdir"]), "warmup": "node -v",
                                                    "vcpus": 1, "memory_mb": 512, "visibility": "public"},
                    roles="admin,member,reader")
    assert st == 201, body
    # conductor plans warm VMs through the seam; the agent fills them
    assert stack["conductor"].plan_warm()["created"] == 2
    wait_warm(2)
    assert len(stack["fp"].allocs) == 2   # warm VMs hold capacity in Placement

    st, body = call(app, "POST", "/v1/sandboxes", {"template": "node"})
    assert st == 201, body
    sb = body["sandbox"]
    assert sb["status"] == "running" and sb["timings"]["path"] == "warm" and sb["project_id"] == "p1"
    # post_claim moved the allocation to the owner, typed SANDBOX (sent beside the answer, so wait for it)
    app.drain()
    assert stack["fp"].allocs[sb["id"]]["project"] == "p1"
    assert stack["fp"].allocs[sb["id"]]["type"] == "SANDBOX"

    st, r = call(app, "POST", f"/v1/sandboxes/{sb['id']}/exec", {"argv": ["node", "-v"]})
    assert st == 200 and r["exit_code"] == 0 and r["stdout"] == "v26.13.0\n", r
    st, r = call(app, "POST", f"/v1/sandboxes/{sb['id']}/exec", {"command": "exit 3"})
    assert st == 200 and r["exit_code"] == 3

    st, r = call(app, "PUT", f"/v1/sandboxes/{sb['id']}/files?path=/root/a.txt", raw=b"hello")
    assert st == 200 and r["bytes"] == 5
    st, r = call(app, "GET", f"/v1/sandboxes/{sb['id']}/files?path=/root/a.txt")
    assert st == 200 and r == b"hello"

    # another project cannot see or use it
    st, _ = call(app, "GET", f"/v1/sandboxes/{sb['id']}", project="p2")
    assert st == 404
    st, _ = call(app, "POST", f"/v1/sandboxes/{sb['id']}/exec", {"argv": ["true"]}, project="p2")
    assert st in (403, 404)
    # a reader cannot exec
    st, _ = call(app, "POST", f"/v1/sandboxes/{sb['id']}/exec", {"argv": ["true"]}, roles="reader")
    assert st == 403

    st, r = call(app, "GET", f"/v1/sandboxes/{sb['id']}/events")
    kinds = [e["kind"] for e in r["events"]]
    assert kinds[:4] == ["shim.start", "vm.restored", "vm.paused", "sandbox.claim"]
    assert "exec.request" in kinds and "exec.result" in kinds and "file.write" in kinds
    guest_rows = [e for e in r["events"] if e["source"] == "guest"]
    assert guest_rows and all(e["trust"] == "guest" for e in guest_rows)
    assert guest_rows[0]["kind"] == "proc.exec" and guest_rows[0]["data"]["cmdline"] == "node -v"

    # second create takes the other warm VM; third has none left: cold path through the conductor
    st, body2 = call(app, "POST", "/v1/sandboxes", {"template": "node"})
    assert st == 201 and body2["sandbox"]["timings"]["path"] == "warm"
    st, body3 = call(app, "POST", "/v1/sandboxes", {"template": "node"})
    assert st == 201 and body3["sandbox"]["timings"]["path"] == "cold", body3
    # the host: admins only (P29)
    st, shown = call(app, "GET", f"/v1/sandboxes/{body3['sandbox']['id']}", roles="admin,member,reader")
    assert "host" not in body3["sandbox"] and shown["sandbox"]["host"] == "node1", (body3, shown)

    st, lst = call(app, "GET", "/v1/sandboxes")
    assert {s["id"] for s in lst["sandboxes"]} == {sb["id"], body2["sandbox"]["id"], body3["sandbox"]["id"]}

    st, _ = call(app, "DELETE", f"/v1/sandboxes/{sb['id']}")
    assert st == 204
    assert sb["id"] not in stack["fp"].allocs
    st, _ = call(app, "GET", f"/v1/sandboxes/{sb['id']}")
    assert st == 404


def test_rules_deny_through_api(stack):
    app = stack["app"]
    call(app, "POST", "/v1/templates", {"name": "t", "engine": "fake", "local_path": str(stack["tdir"]),
                                        "visibility": "public"}, roles="admin,member,reader")
    rules = [{"id": "no-rm", "source": "api", "kind": "exec.request", "match": {"cmdline": "rm -rf"},
              "action": "deny", "message": "not here"}]
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "t", "metadata": {"rules": rules}})
    assert st == 201 and body["sandbox"]["timings"]["path"] == "cold"
    sid = body["sandbox"]["id"]
    st, r = call(app, "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["rm", "-rf", "/"]})
    assert st == 403 and r["errors"][0]["code"] == "denied", r
    st, r = call(app, "GET", f"/v1/sandboxes/{sid}/events")
    assert any(e["kind"] == "rule.deny" and e["data"]["rule"] == "no-rm" for e in r["events"])


def test_bad_env_is_refused_before_anything_is_claimed(stack):
    # a number as an env value failed inside the guest during the claim: the warm VM of a shared pool was deleted
    # and a cold build failed again, on every such request (security review, finding 7)
    app, c = stack["app"], stack["conductor"]
    call(app, "POST", "/v1/templates", {"name": "pub", "engine": "fake", "local_path": str(stack["tdir"]),
                                        "visibility": "public"}, roles="admin,member,reader")
    assert c.plan_warm()["created"] == 2
    wait_warm(2)
    for env in ({"A": 1}, {"A": None}, {"": "x"}, {"A=B": "x"}, {"A": "x\u0000y"}, ["A=1"], "A=1",
                {"BIG": "x" * (api_app.MAX_ENV_BYTES + 1)}):
        st, body = call(app, "POST", "/v1/sandboxes", {"template": "pub", "env": env})
        assert st == 400, (env, st, body)
    assert len(db.sandbox_list(context.get_admin_context(), statuses=["warm"], include_warm=True)) == 2
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "pub", "env": {"A": "1", "PATH": "/usr/bin"}})
    assert st == 201, body
    sid = body["sandbox"]["id"]
    for bad in ({"env": {"A": 2}}, {"stdin": 5}, {"cwd": ["/"]}):
        st, body = call(app, "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["true"], **bad})
        assert st == 400, (bad, st, body)


def test_files_and_bodies_have_size_limits(stack, monkeypatch):
    # finding 10: the API read any body in full; a file larger than one guest frame failed deep in the stack
    app = stack["app"]
    call(app, "POST", "/v1/templates", {"name": "pub", "engine": "fake", "local_path": str(stack["tdir"]),
                                        "visibility": "public"}, roles="admin,member,reader")
    sid = call(app, "POST", "/v1/sandboxes", {"template": "pub"})[1]["sandbox"]["id"]
    st, body = call(app, "PUT", f"/v1/sandboxes/{sid}/files?path=/root/big", raw=b"x" * (api_app.MAX_FILE_BYTES + 1))
    assert st == 413, (st, body)
    st, body = call(app, "PUT", f"/v1/sandboxes/{sid}/files?path=/root/ok", raw=b"x" * 1024)
    assert st == 200 and body["bytes"] == 1024
    # the whole pipeline refuses an oversized body before the API sees it
    from sandredu.common import quota as quota_mod

    monkeypatch.setattr(quota_mod, "warm_up", lambda: None)
    CONF.set_override("auth_strategy", "noauth", group="api")
    try:
        pipeline = api_app.build_app(conductor=object(), agent=object())
        req = webob.Request.blank("/v1/sandboxes", method="POST")
        req.body = b"x" * (api_app.MAX_REQUEST_BODY + 1)
        assert req.get_response(pipeline).status_int == 413
        assert CONF.oslo_middleware.max_request_body_size == api_app.MAX_REQUEST_BODY
    finally:
        CONF.clear_override("auth_strategy", group="api")


def test_validation_and_hosts_admin_only(stack):
    app = stack["app"]
    st, r = call(app, "POST", "/v1/sandboxes", {})
    assert st == 400
    st, r = call(app, "POST", "/v1/sandboxes", {"template": "nope"})
    assert st == 404
    st, r = call(app, "GET", "/v1/hosts")
    assert st == 403
    st, r = call(app, "GET", "/v1/hosts", roles="admin")
    assert st == 200 and r["hosts"][0]["name"] == "node1" and r["hosts"][0]["sandredu_rp_uuid"]
    st, r = call(app, "GET", "/")
    assert st == 200 and r["versions"][0]["id"] == "v1"


def test_reconciler_removes_stuck_builds(stack):
    import datetime
    ctx = context.get_admin_context()
    t = db.template_create(ctx, {"name": "x", "project_id": "p", "engine": "fake", "local_path": "/x"})
    old = datetime.datetime.utcnow() - datetime.timedelta(hours=1)
    db.sandbox_create(ctx, {"id": "stuck-1", "template_id": t["id"], "engine": "fake", "host": "node1", "vcpus": 1,
                            "memory_mb": 512, "disk_gb": 4, "status": "building", "created_at": old})
    db.sandbox_create(ctx, {"id": "fresh-1", "template_id": t["id"], "engine": "fake", "host": "node1", "vcpus": 1,
                            "memory_mb": 512, "disk_gb": 4, "status": "building"})
    assert stack["conductor"].reconcile(ctx)["stuck"] == 1
    statuses = {s["id"]: s["status"] for s in db.sandbox_list(ctx, include_warm=True)}
    assert "stuck-1" not in statuses and statuses["fresh-1"] == "building"


def test_reconciler_removes_abandoned_claims_sooner_than_builds(stack):
    # a claim outlives its API request only when the request failed after the agent claimed the VM
    import datetime
    ctx = context.get_admin_context()
    t = db.template_create(ctx, {"name": "x", "project_id": "p", "engine": "fake", "local_path": "/x"})
    five_min = datetime.datetime.utcnow() - datetime.timedelta(minutes=5)
    three_min = datetime.datetime.utcnow() - datetime.timedelta(minutes=3)
    for sid, status, extra in (("claim-old", "claiming", {"claimed_at": five_min}),
                               ("claim-new", "claiming", {"claimed_at": three_min}),
                               ("build-3min", "building", {"created_at": five_min})):
        db.sandbox_create(ctx, {"id": sid, "template_id": t["id"], "engine": "fake", "host": "node1", "vcpus": 1,
                                "memory_mb": 512, "disk_gb": 4, "status": status, "project_id": "p1", **extra})
    assert stack["conductor"].reconcile(ctx)["stuck"] == 1
    statuses = {s["id"]: s["status"] for s in db.sandbox_list(ctx, include_warm=True)}
    assert "claim-old" not in statuses                          # past create_timeout + rpc_timeout + 120 s
    assert statuses["claim-new"] == "claiming"                  # 3 minutes: a slow claim may still finish
    assert statuses["build-3min"] == "building"                 # builds get 600 s


def test_report_host_cleans_vanished_sandboxes(stack):
    ctx = context.get_admin_context()
    t = db.template_create(ctx, {"name": "y", "project_id": "p", "engine": "fake", "local_path": "/x"})
    import datetime as dt

    old = db._now() - dt.timedelta(minutes=2)                 # made well before the report was built
    for sid, st in (("w-gone", "warm"), ("r-gone", "running"), ("r-live", "running"), ("r-new", "running")):
        db.sandbox_create(ctx, {"id": sid, "template_id": t["id"], "engine": "fake", "host": "node1", "vcpus": 1,
                                "memory_mb": 512, "disk_gb": 4, "status": st, "project_id": "p"})
        if sid != "r-new":
            db.sandbox_update(ctx, sid, {"created_at": old})
    def rows():
        return {s["id"]: s["status"] for s in db.sandbox_list(ctx, include_warm=True,
                                                               statuses=["warm", "running", "error"])}

    stack["conductor"].report_host(ctx, {"name": "node1", "live": ["r-live"]})
    # one report missing a sandbox is not enough: its start may have begun after the report was built (an RPC
    # queue that held it longer than the grace below, a report that came late; sixth review of 2026-11-07)
    assert rows() == {"w-gone": "warm", "r-gone": "running", "r-live": "running", "r-new": "running"}
    stack["conductor"].report_host(ctx, {"name": "node1", "live": ["r-live"]})
    # r-new was made a moment before this report: its start may not have begun when the report was built (third
    # review of 2026-11-07), so this report cannot say it is gone
    assert rows() == {"r-gone": "error", "r-live": "running", "r-new": "running"}


def test_a_sandbox_listed_again_starts_over_as_missing(stack):
    ctx = context.get_admin_context()
    t = db.template_create(ctx, {"name": "y", "project_id": "p", "engine": "fake", "local_path": "/x"})
    import datetime as dt

    db.sandbox_create(ctx, {"id": "r-1", "template_id": t["id"], "engine": "fake", "host": "node1", "vcpus": 1,
                            "memory_mb": 512, "disk_gb": 4, "status": "running", "project_id": "p"})
    db.sandbox_update(ctx, "r-1", {"created_at": db._now() - dt.timedelta(minutes=2)})
    c = stack["conductor"]
    for live in ([], ["r-1"], []):                 # missing, listed, missing: never two reports in a row
        c.report_host(ctx, {"name": "node1", "live": live})
    assert db.sandbox_get(ctx, "r-1")["status"] == "running"


def test_an_agent_clock_ahead_does_not_turn_the_vanish_guard_off(stack):
    # the guard compared the row's creation time (our clock) with the agent's report time: an agent 30 s or more
    # ahead made a sandbox created a moment ago look old enough to be gone (sixth review of 2026-11-07)
    import time

    from sandredu.common.datapath import derive_host_key, report_signature

    ctx = context.get_admin_context()
    t = db.template_create(ctx, {"name": "y", "project_id": "p", "engine": "fake", "local_path": "/x"})
    db.sandbox_create(ctx, {"id": "r-new", "template_id": t["id"], "engine": "fake", "host": "node1", "vcpus": 1,
                            "memory_mb": 512, "disk_gb": 4, "status": "running", "project_id": "p"})
    key = derive_host_key("tests-secret", "node1")
    CONF.set_override("secret", "tests-secret", group="data_path")
    try:
        for ahead in (60, 61):                                  # within 2 x max_skew_s, so both are taken
            report = {"name": "node1", "live": [], "signed_at": time.time() + ahead}
            report["sig"] = report_signature(key, report)
            stack["conductor"].report_host(ctx, report)
    finally:
        CONF.clear_override("secret", group="data_path")
    assert db.sandbox_get(ctx, "r-new")["status"] == "running"


def test_an_unchecked_report_time_far_behind_does_not_hide_gone_sandboxes(stack):
    # without a secret the conductor checks nothing, and an agent clock an hour behind made every sandbox younger
    # than an hour count as too new to be gone
    import datetime as dt
    import time

    ctx = context.get_admin_context()
    t = db.template_create(ctx, {"name": "y", "project_id": "p", "engine": "fake", "local_path": "/x"})
    db.sandbox_create(ctx, {"id": "r-gone", "template_id": t["id"], "engine": "fake", "host": "node1", "vcpus": 1,
                            "memory_mb": 512, "disk_gb": 4, "status": "running", "project_id": "p"})
    db.sandbox_update(ctx, "r-gone", {"created_at": db._now() - dt.timedelta(minutes=5)})
    for _ in range(2):
        stack["conductor"].report_host(ctx, {"name": "node1", "live": [], "signed_at": time.time() - 3600})
    assert db.sandbox_get(ctx, "r-gone")["status"] == "error"


def test_rules_reach_warm_claims(stack):
    app = stack["app"]
    call(app, "POST", "/v1/templates", {"name": "w", "engine": "fake", "local_path": str(stack["tdir"]),
                                        "visibility": "public", "extra": {"warm": 1}}, roles="admin,member,reader")
    stack["conductor"].plan_warm()
    wait_warm(1)
    rules = [{"id": "no-rm", "kind": "exec.request", "match": {"cmdline": "rm -rf"}, "action": "deny"}]
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "w", "metadata": {"rules": rules}})
    assert st == 201 and body["sandbox"]["timings"]["path"] == "warm"
    st, r = call(app, "POST", f"/v1/sandboxes/{body['sandbox']['id']}/exec", {"argv": ["rm", "-rf", "/x"]})
    assert st == 403 and r["errors"][0]["code"] == "denied"


def test_guest_event_rule_kills_sandbox(stack):
    app = stack["app"]
    call(app, "POST", "/v1/templates", {"name": "g", "engine": "fake", "local_path": str(stack["tdir"]),
                                        "visibility": "public"}, roles="admin,member,reader")
    rules = [{"id": "no-miner", "source": "guest", "kind": "proc.exec", "match": {"cmdline": "xmrig"},
              "action": "kill"}]
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "metadata": {"rules": rules}})
    sid = body["sandbox"]["id"]
    st, r = call(app, "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["xmrig", "--donate-level", "1"]})
    # the API exec itself is allowed; the guest-side exec event triggers the kill, which may land before or after
    # the exec returns: 200, or 409 naming the rule (a 500 here was a CI failure)
    assert st == 200 or (st == 409 and "rule no-miner" in json.dumps(r)), (st, r)
    for _ in range(100):
        if stack["agent"].shims.client(sid).call("status")["state"] == "destroyed":
            break
        time.sleep(0.01)
    assert stack["agent"].shims.client(sid).call("status")["state"] == "destroyed"


def test_deleted_template_warm_vms_are_trimmed(stack):
    app = stack["app"]
    st, body = call(app, "POST", "/v1/templates", {"name": "old", "engine": "fake", "local_path": str(stack["tdir"]),
                                                   "visibility": "public", "extra": {"warm": 2}},
                    roles="admin,member,reader")
    tid = body["template"]["id"]
    stack["conductor"].plan_warm()
    wait_warm(2)
    st, _ = call(app, "DELETE", f"/v1/templates/{tid}", roles="admin,member,reader")
    assert st == 204
    assert stack["conductor"].plan_warm()["trimmed"] == 2
    assert db.sandbox_list(context.get_admin_context(), statuses=["warm"], include_warm=True) == []


def test_disable_host_drains_it(stack):
    app = stack["app"]
    st, body = call(app, "POST", "/v1/templates", {"name": "node", "engine": "fake",
                                                    "local_path": str(stack["tdir"]), "warmup": "node -v",
                                                    "vcpus": 1, "memory_mb": 512, "visibility": "public"},
                    roles="admin,member,reader")
    assert st == 201, body
    assert stack["conductor"].plan_warm()["created"] == 2
    wait_warm(2)
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "node"})
    assert st == 201
    running_id = body["sandbox"]["id"]

    assert call(app, "PATCH", "/v1/hosts/node1", {"disabled": True})[0] == 403          # members cannot
    assert call(app, "PATCH", "/v1/hosts/node1", {"disabled": "yes"}, roles="admin")[0] == 400
    assert call(app, "PATCH", "/v1/hosts/nope", {"disabled": True}, roles="admin")[0] == 404
    stack["conductor"]._plan_kick.clear()
    st, body = call(app, "PATCH", "/v1/hosts/node1", {"disabled": True}, roles="admin")
    assert st == 200 and body["host"]["disabled"] is True
    assert stack["conductor"]._plan_kick.is_set()          # the warm planning runs now, not at its next interval

    # the next warm plan places nothing there and trims what is there; the running sandbox stays
    r = stack["conductor"].plan_warm()
    assert r == {"created": 0, "trimmed": 1}, r
    st, hosts = call(app, "GET", "/v1/hosts", roles="admin")
    h = hosts["hosts"][0]
    assert h["disabled"] is True and h["warm"] == {} and h["sandboxes"] == 1
    st, _ = call(app, "POST", f"/v1/sandboxes/{running_id}/exec", {"argv": ["true"]})
    assert st == 200
    st, _ = call(app, "POST", "/v1/sandboxes", {"template": "node"})
    assert st >= 400                                    # no host left for a new sandbox

    assert call(app, "PATCH", "/v1/hosts/node1", {"disabled": False}, roles="admin")[0] == 200
    assert stack["conductor"].plan_warm()["created"] == 2


def test_deleted_template_files_are_pruned_on_hosts(stack):
    import pathlib

    CONF.set_override("template_gc_min_age_s", 0, group="agent")
    app = stack["app"]
    st, body = call(app, "POST", "/v1/templates", {"name": "node", "engine": "fake",
                                                    "local_path": str(stack["tdir"]), "warmup": "node -v",
                                                    "vcpus": 1, "memory_mb": 512, "visibility": "public"},
                    roles="admin,member,reader")
    tid = body["template"]["id"]
    stack["conductor"].plan_warm()
    wait_warm(2)
    sdir = pathlib.Path(CONF.state_path) / "snapshots"
    snaps = [p for p in sdir.iterdir() if (p / "template_id").exists()]
    assert len(snaps) == 1 and (snaps[0] / "template_id").read_text() == tid
    stack["conductor"].reconcile()
    assert snaps[0].exists()                                 # template alive: kept
    assert call(app, "DELETE", f"/v1/templates/{tid}", roles="admin,member,reader")[0] == 204
    stack["conductor"].reconcile()
    assert snaps[0].exists()                                 # its warm VMs still run from it: kept
    stack["conductor"].plan_warm()                           # trims the deleted template's warm VMs
    stack["conductor"].reconcile()
    assert not snaps[0].exists()


def test_template_cache_single_flight_and_refresh(stack, monkeypatch):
    import threading

    from sandredu.api import app as api_mod

    app = stack["app"]
    st, body = call(app, "POST", "/v1/templates", {"name": "node", "engine": "fake",
                                                    "local_path": str(stack["tdir"]), "vcpus": 1, "memory_mb": 512,
                                                    "visibility": "public"}, roles="admin,member,reader")
    real = api_mod.db.template_get
    calls = []

    def slow_get(ctx, ref, project_id=None):
        calls.append(ref)
        time.sleep(0.05)
        return real(ctx, ref, project_id=project_id)

    monkeypatch.setattr(api_mod.db, "template_get", slow_get)
    ctx = context.RequestContext(project_id="p1", user_id="u1")
    barrier = threading.Barrier(10)
    out = []

    def one():
        barrier.wait()
        out.append(app._template(ctx, "node")["name"])

    threads = [threading.Thread(target=one) for _ in range(10)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert out == ["node"] * 10 and len(calls) == 1          # cold: one lookup for ten concurrent creates
    key = ("node", "p1")
    exp, row = app._tpl_cache[key]
    app._tpl_cache[key] = (time.monotonic() - 1, row)        # expired a second ago
    assert app._template(ctx, "node")["name"] == "node"      # served from the cache at once ...
    deadline = time.time() + 5
    while len(calls) < 2 and time.time() < deadline:
        time.sleep(0.01)
    assert len(calls) == 2                                   # ... while one background reload ran


def test_idle_pause_setting_reaches_warm_claims(stack):
    app = stack["app"]
    call(app, "POST", "/v1/templates", {"name": "node", "engine": "fake", "local_path": str(stack["tdir"]),
                                        "vcpus": 1, "memory_mb": 512, "visibility": "public"},
         roles="admin,member,reader")
    stack["conductor"].plan_warm()
    wait_warm(2)
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "node", "metadata": {"idle_pause_s": "soon"}})
    assert st == 400
    assert len(wait_warm(2)) == 2                       # a bad request consumed no warm VM
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "node", "metadata": {"idle_pause_s": 7}})
    assert st == 201 and body["sandbox"]["timings"]["path"] == "warm"
    shim = stack["agent"].shims.clients[body["sandbox"]["id"]].shim
    assert shim.idle_pause_s == 7


def test_fork_works_where_the_engine_snapshots_and_is_refused_where_it_cannot(stack, monkeypatch):
    """Fork answered 501 until decision D14 (2026-11-18): it works where the engine can take a snapshot of a running
    VM (tests/unit/test_snapshots.py has the rest), and answers 409 where it cannot."""
    from sandredu import engines as engines_mod
    app = stack["app"]
    call(app, "POST", "/v1/templates", {"name": "node", "engine": "fake", "local_path": str(stack["tdir"]),
                                        "vcpus": 1, "memory_mb": 512, "visibility": "public"},
         roles="admin,member,reader")
    stack["conductor"].plan_warm()
    wait_warm(2)
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "node"})
    sid = body["sandbox"]["id"]
    st, r = call(app, "POST", f"/v1/sandboxes/{sid}/action", {"action": "fork"})
    assert st == 201 and r["sandbox"]["id"] != sid, r
    monkeypatch.setattr(engines_mod, "can_snapshot", lambda name: False)
    st, r = call(app, "POST", f"/v1/sandboxes/{sid}/action", {"action": "fork"})
    assert st == 409, r
    st, r = call(app, "POST", f"/v1/sandboxes/{sid}/action", {"action": "pause"})
    assert st == 200


def test_input_validation_answers_400_and_keeps_warm_vms(stack):
    app = stack["app"]
    call(app, "POST", "/v1/templates", {"name": "node", "engine": "fake", "local_path": str(stack["tdir"]),
                                        "vcpus": 1, "memory_mb": 512, "visibility": "public"},
         roles="admin,member,reader")
    stack["conductor"].plan_warm()
    wait_warm(2)
    for body in ({"template": "node", "vcpus": "two"},
                 {"template": "node", "metadata": {"rules": [{"id": "x", "action": "explode"}]}},
                 {"template": "node", "metadata": {"rules": [{"id": "x", "action": "deny", "bogus": 1}]}},
                 {"template": "node", "metadata": "not-an-object"}):
        st, r = call(app, "POST", "/v1/sandboxes", body)
        assert st == 400, (body, r)
    assert len(wait_warm(2)) == 2                                   # no warm VM was used up
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "node"})
    sid = body["sandbox"]["id"]
    assert call(app, "POST", f"/v1/sandboxes/{sid}/exec", {"argv": "ls"})[0] == 400
    assert call(app, "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["true"], "timeout_ms": "soon"})[0] == 400
    assert call(app, "GET", f"/v1/sandboxes/{sid}/events?since=abc")[0] == 400
    st, r = call(app, "GET", f"/v1/sandboxes/{sid}/events?limit=0")
    assert st == 400 and r["errors"][0]["detail"].endswith("limit must be at least 1"), r   # no "and None"
    st, r = call(app, "GET", f"/v1/sandboxes/{sid}/events?since=-1")
    assert st == 400 and r["errors"][0]["detail"].endswith("since must be at least 0"), r
    assert call(app, "PUT", f"/v1/sandboxes/{sid}/files?path=/root/x&mode=rw", raw=b"x")[0] == 400
    st, r = call(app, "PATCH", f"/v1/sandboxes/{sid}")
    assert st == 405, r


def test_deleted_templates_hidden_and_name_reusable(stack):
    app = stack["app"]
    t = {"name": "node", "engine": "fake", "local_path": str(stack["tdir"]), "vcpus": 1, "memory_mb": 512,
         "visibility": "public"}
    st, body = call(app, "POST", "/v1/templates", t, roles="admin,member,reader")
    tid = body["template"]["id"]
    assert call(app, "POST", "/v1/templates", t, roles="admin,member,reader")[0] == 409     # duplicate name
    assert call(app, "DELETE", f"/v1/templates/{tid}", roles="admin,member,reader")[0] == 204
    assert call(app, "DELETE", f"/v1/templates/{tid}", roles="admin,member,reader")[0] == 404
    assert call(app, "GET", f"/v1/templates/{tid}")[0] == 404
    st, lst = call(app, "GET", "/v1/templates")
    assert all(x["id"] != tid for x in lst["templates"])
    assert call(app, "POST", "/v1/templates", t, roles="admin,member,reader")[0] == 201      # the name is free
    st, r = call(app, "POST", "/v1/templates", {"name": "k", "rootfs_image_id": "img"}, roles="admin,member,reader")
    assert st == 400 and "kernel_image_id" in json.dumps(r)


def test_events_readable_after_delete(stack):
    app = stack["app"]
    call(app, "POST", "/v1/templates", {"name": "node", "engine": "fake", "local_path": str(stack["tdir"]),
                                        "vcpus": 1, "memory_mb": 512, "visibility": "public"},
         roles="admin,member,reader")
    stack["conductor"].plan_warm()
    wait_warm(2)
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "node"})
    sid = body["sandbox"]["id"]
    call(app, "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["true"]})
    assert call(app, "DELETE", f"/v1/sandboxes/{sid}")[0] == 204
    st, r = call(app, "GET", f"/v1/sandboxes/{sid}/events")
    assert st == 200 and "exec.result" in [e["kind"] for e in r["events"]], r


def test_failing_warm_builds_back_off(stack, monkeypatch):
    # a template whose VMs fail to build must not be rebuilt on every pass (measured in the VM: 256 failures in
    # 5 minutes); after failures one probe at a time, and the first success ends the pause
    app, c, agent = stack["app"], stack["conductor"], stack["agent"]
    st, body = call(app, "POST", "/v1/templates", {"name": "node", "engine": "fake",
                                                    "local_path": str(stack["tdir"]), "vcpus": 1,
                                                    "memory_mb": 512, "visibility": "public"},
                    roles="admin,member,reader")
    assert st == 201, body
    real_start = agent._start

    def broken(*a, **kw):
        raise RuntimeError("The VM could not boot")

    def failures():
        return max([v["failures"] for v in c.warm_backoff().values()] or [0])

    def wait_failures(n):
        t0 = time.time()
        while failures() < n and time.time() - t0 < 10:
            time.sleep(0.01)
        assert failures() == n

    monkeypatch.setattr(agent, "_start", broken)
    assert c.plan_warm()["created"] == 2
    wait_failures(2)
    (key, state), = c.warm_backoff().items()
    assert state["retry_in_s"] > 0
    assert c.plan_warm()["created"] == 0                  # paused
    # visible outside the conductor: the hosts API and the metrics (issue #7)
    st, r = call(app, "GET", "/v1/hosts", roles="admin")
    (bk, bstate), = r["hosts"][0]["warm_backoff"].items()
    assert bk == f"{key[1]}:1c512m" and bstate["failures"] == 2 and bstate["retry_at"].endswith("Z")
    req = webob.Request.blank("/v1/metrics")
    req.headers.update({"X-Project-Id": "p1", "X-User-Id": "alice", "X-Roles": "admin"})
    metrics = req.get_response(app).body.decode()
    assert f'sandredu_warm_build_failures{{host="node1",template="{key[1]}",size="1c512m"}} 2' in metrics
    # a pause whose target is gone goes with it (a deleted template's pause stayed, RUNLOG 09:39)
    saved = dict(c._warm_backoff)
    c._warm_backoff[("node1", "gone-template", 1, 512)] = (4, time.monotonic() + 300)
    assert c.plan_warm()["created"] == 0
    assert ("node1", "gone-template", 1, 512) not in c._warm_backoff and c._warm_backoff == saved
    st, r = call(app, "GET", "/v1/hosts", roles="admin")
    assert list(r["hosts"][0]["warm_backoff"]) == [f"{key[1]}:1c512m"]
    # a new conductor (empty memory) clears what its predecessor left in the rows (measured RUNLOG 09:41)
    db.host_update(context.get_admin_context(), "node1", {"warm_backoff": {"left-over:1c512m": {"failures": 9}}})
    fresh = ConductorManager(host="ctl2", placement=c.placement, agent=c.agent, service_project_id="svc",
                             service_user_id="sandredu")
    fresh._publish_warm_backoff(context.get_admin_context(), db.host_list(context.get_admin_context()))
    assert not db.host_get(context.get_admin_context(), "node1").get("warm_backoff")
    c._publish_warm_backoff(context.get_admin_context(), db.host_list(context.get_admin_context()))   # back as it was
    c._warm_backoff[key] = (2, 0.0)                       # the pause is over
    assert c.plan_warm()["created"] == 1                  # one probe only
    assert c.plan_warm()["created"] == 0                  # the probe re-armed the pause
    wait_failures(3)
    assert c.warm_backoff()[key]["retry_in_s"] > state["retry_in_s"]    # the pause doubled
    monkeypatch.setattr(agent, "_start", real_start)
    c._warm_backoff[key] = (3, 0.0)
    assert c.plan_warm()["created"] == 1
    wait_warm(1)
    t0 = time.time()
    while c.warm_backoff() and time.time() - t0 < 5:
        time.sleep(0.01)
    assert c.warm_backoff() == {}                         # success ended the pause
    assert c.plan_warm()["created"] == 1                  # and the target fills up again
    wait_warm(2)
    c.plan_warm()                    # the next pass writes it when SQLite was locked by a build's thread in this one
    st, r = call(app, "GET", "/v1/hosts", roles="admin")
    assert not r["hosts"][0]["warm_backoff"]              # and the hosts API says so


def test_warm_vms_of_another_cpu_are_replaced(stack, monkeypatch):
    # [firecracker] cpu_template turned on or off: the host's sandboxes get another CPU, and so do its warm VMs
    # (docs/snapshots-any-host.md), or the next creates' snapshots would start on this host only
    app, c, agent = stack["app"], stack["conductor"], stack["agent"]
    ctx = context.get_admin_context()
    assert call(app, "POST", "/v1/templates", {"name": "node", "engine": "fake", "local_path": str(stack["tdir"]),
                                               "vcpus": 1, "memory_mb": 512, "visibility": "public"},
                roles="admin,member,reader")[0] == 201
    assert c.plan_warm()["created"] == 2
    old = {r["id"] for r in wait_warm(2)}
    assert c.plan_warm() == {"created": 0, "trimmed": 0}
    monkeypatch.setattr(agent.engines["fake"], "host_fingerprint", lambda: "another-cpu")
    agent.report()

    def warm():
        return {r["id"] for r in db.sandbox_list(ctx, statuses=["warm", "building"], include_warm=True)}
    t0 = time.time()
    while warm() & old and time.time() - t0 < 10:
        c.plan_warm()
        time.sleep(0.05)
    wait_warm(2)
    assert not warm() & old and len(warm()) == 2 and c.plan_warm() == {"created": 0, "trimmed": 0}
    # those from before it was recorded have their host's own CPU: they stay until the host gives a cpu_template's
    unsaid = warm()
    for sid in unsaid:
        d = {k: v for k, v in db.sandbox_get(ctx, sid)["decision"].items() if k != "fingerprint"}
        db.sandbox_update(ctx, sid, {"decision": d})
    assert c.plan_warm() == {"created": 0, "trimmed": 0} and warm() == unsaid
    monkeypatch.setattr(agent.engines["fake"], "host_fingerprint", lambda: "fc1.17.0-cpu-0123456789ab")
    agent.report()
    t0 = time.time()
    while warm() & unsaid and time.time() - t0 < 10:
        c.plan_warm()
        time.sleep(0.05)
    wait_warm(2)
    assert not warm() & unsaid and c.plan_warm() == {"created": 0, "trimmed": 0}
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "node"})
    assert st == 201 and "fingerprint" not in json.dumps(body)         # nothing a tenant sees


def test_exec_cut_by_destroy_is_a_conflict(stack, monkeypatch):
    # a destroy closes the guest channel under a running exec: the API says why (409), not 500
    app = stack["app"]
    call(app, "POST", "/v1/templates", {"name": "g", "engine": "fake", "local_path": str(stack["tdir"]),
                                        "visibility": "public"}, roles="admin,member,reader")
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g"})
    sid = body["sandbox"]["id"]
    shim = stack["agent"].shims.client(sid).shim
    real_acquire = shim._acquire

    class Cut:
        def __init__(self, g):
            self.g = g

        def exec(self, *a, **kw):
            shim.destroy(reason="rule no-miner")
            raise ValueError("I/O operation on closed file.")

        def __getattr__(self, name):
            return getattr(self.g, name)

    monkeypatch.setattr(shim, "_acquire", lambda: Cut(real_acquire()))
    st, r = call(app, "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["true"]})
    assert st == 409, (st, r)
    assert "destroyed during exec (rule no-miner)" in json.dumps(r)


def test_exec_result_after_destroy_is_a_conflict(stack, monkeypatch):
    # the other order (measured in CI on 3.10/2025.1): the exec returns, but the destroy has closed the event log
    # before exec.result is written
    app = stack["app"]
    call(app, "POST", "/v1/templates", {"name": "g", "engine": "fake", "local_path": str(stack["tdir"]),
                                        "visibility": "public"}, roles="admin,member,reader")
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g"})
    sid = body["sandbox"]["id"]
    shim = stack["agent"].shims.client(sid).shim
    real_acquire = shim._acquire

    class Late:
        def __init__(self, g):
            self.g = g

        def exec(self, *a, **kw):
            r = self.g.exec(*a, **kw)
            shim.destroy(reason="rule no-miner")
            return r

        def __getattr__(self, name):
            return getattr(self.g, name)

    monkeypatch.setattr(shim, "_acquire", lambda: Late(real_acquire()))
    st, r = call(app, "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["true"]})
    assert st == 409, (st, r)
    assert "destroyed during exec (rule no-miner)" in json.dumps(r)


def test_healthcheck_without_token_and_disable_by_file(tmp_path):
    # /healthcheck answers without a token, as in other OpenStack APIs, and a file takes the process out of a load
    # balancer (oslo.middleware's disable_by_file backend)
    from sandredu.common import quota as quota_mod

    CONF.set_override("auth_strategy", "keystone", group="api")
    flag = tmp_path / "healthcheck_disable"
    orig_warm_up = quota_mod.warm_up
    quota_mod.warm_up = lambda: None
    try:
        api_app.build_app(conductor=object(), agent=object())     # registers [healthcheck]
        CONF.set_override("backends", ["disable_by_file"], group="healthcheck")
        app = api_app.build_app(conductor=object(), agent=object())
        CONF.set_override("disable_by_file_path", str(flag), group="healthcheck")
        assert webob.Request.blank("/healthcheck").get_response(app).status_int == 200
        flag.write_text("")
        assert webob.Request.blank("/healthcheck").get_response(app).status_int == 503
    finally:
        quota_mod.warm_up = orig_warm_up
        CONF.clear_override("backends", group="healthcheck")
        CONF.clear_override("disable_by_file_path", group="healthcheck")
        CONF.clear_override("auth_strategy", group="api")


class _Resp:
    def __init__(self, status, body):
        self.status_code, self._body = status, body

    def json(self):
        return self._body


def test_create_on_another_projects_network_is_refused(stack, monkeypatch):
    # the agent creates ports with the service user, which may use any network: the API allows only the caller's
    # own networks and shared ones (admins: any)
    import sandredu.agent.network as netmod

    nets = {"mine": {"id": "mine", "project_id": "p1", "shared": False},
            "theirs": {"id": "theirs", "project_id": "p2", "shared": False},
            "shared": {"id": "shared", "project_id": "p2", "shared": True}}

    class FakeNeutron:
        class adapter:
            @staticmethod
            def get(path, raise_exc=False):
                n = nets.get(path.rsplit("/", 1)[-1])
                return _Resp(200, {"network": n}) if n else _Resp(404, {})

    monkeypatch.setattr(netmod, "Neutron", FakeNeutron)
    app = stack["app"]
    call(app, "POST", "/v1/templates", {"name": "g", "engine": "fake", "local_path": str(stack["tdir"]),
                                        "visibility": "public"}, roles="admin,member,reader")
    for net, roles, want in (("theirs", "member,reader", 404), ("nope", "member,reader", 404),
                             ("mine", "member,reader", 201), ("shared", "member,reader", 201),
                             ("theirs", "admin,member,reader", 201)):
        st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "network_id": net}, roles=roles)
        assert st == want, (net, roles, st, body)


def test_network_check_asks_neutron_as_the_caller(stack, monkeypatch):
    # Neutron computes `shared` for the project that asks: a network shared (RBAC) only with sandredu's service
    # project looked shared to every member when the service user asked (security review, finding 12)
    import sandredu.agent.network as netmod

    service_view = {"svc-only": {"id": "svc-only", "project_id": "p2", "shared": True}}
    user_view = {("tok-p1", "svc-only"): None,                                   # p1 cannot see it at all
                 ("tok-p1", "rbac-p1"): {"id": "rbac-p1", "project_id": "p2", "shared": True}}
    asked = []

    class FakeNeutron:
        class adapter:
            @staticmethod
            def get(path, raise_exc=False):
                asked.append(("service", path))
                n = service_view.get(path.rsplit("/", 1)[-1])
                return _Resp(200, {"network": n}) if n else _Resp(404, {})

            @staticmethod
            def get_endpoint():
                return "http://neutron:9696/"

            class session:
                @staticmethod
                def get(url, headers=None, authenticated=True, raise_exc=False):
                    assert authenticated is False and url.startswith("http://neutron:9696/v2.0/networks/")
                    asked.append(("user", headers["X-Auth-Token"]))
                    n = user_view.get((headers["X-Auth-Token"], url.rsplit("/", 1)[-1]))
                    return _Resp(200, {"network": n}) if n else _Resp(404, {})

    monkeypatch.setattr(netmod, "Neutron", FakeNeutron)
    app = stack["app"]
    call(app, "POST", "/v1/templates", {"name": "g", "engine": "fake", "local_path": str(stack["tdir"]),
                                        "visibility": "public"}, roles="admin,member,reader")

    def create(net):
        req = webob.Request.blank("/v1/sandboxes", method="POST")
        req.headers.update({"X-Project-Id": "p1", "X-User-Id": "alice", "X-Roles": "member,reader",
                            "X-Auth-Token": "tok-p1"})
        req.body = json.dumps({"template": "g", "network_id": net}).encode()
        req.content_type = "application/json"
        return req.get_response(app).status_int

    assert create("svc-only") == 404          # shared with the service project only: not the caller's to use
    assert create("rbac-p1") == 201           # shared with the caller's project
    assert all(who == "user" for who, _ in asked), asked


def test_template_images_must_be_usable_by_the_callers_project(stack, monkeypatch):
    # the agent downloads images with the service user, which reads every image
    from sandredu.common import glance

    images = {"pub": {"id": "pub", "visibility": "public", "owner": "p9", "disk_format": "aki"},
              "mine": {"id": "mine", "visibility": "private", "owner": "p1", "disk_format": "raw"},
              "theirs": {"id": "theirs", "visibility": "private", "owner": "p2", "disk_format": "raw"},
              "acc": {"id": "acc", "visibility": "shared", "owner": "p2", "disk_format": "raw"},
              "pend": {"id": "pend", "visibility": "shared", "owner": "p2", "disk_format": "raw"}}

    def image(image_id):
        if image_id not in images:
            raise exception.NotFound(f"image {image_id} not found")
        return images[image_id]

    monkeypatch.setattr(glance, "image", image)
    monkeypatch.setattr(glance, "member_status", lambda i, p: "accepted" if i == "acc" else "pending")
    app = stack["app"]
    for n, (rootfs, roles, want) in enumerate((("theirs", "member,reader", 404), ("pend", "member,reader", 404),
                                               ("missing", "member,reader", 404), ("mine", "member,reader", 201),
                                               ("acc", "member,reader", 201), ("theirs", "admin,member,reader", 201))):
        st, body = call(app, "POST", "/v1/templates", {"name": f"t{n}", "engine": "fake", "rootfs_image_id": rootfs,
                                                        "kernel_image_id": "pub"}, roles=roles)
        assert st == want, (rootfs, roles, st, body)


def test_template_images_must_have_formats_sandredu_boots(stack, monkeypatch):
    # the agent uses the files as they are: a qcow2 root filesystem was accepted and failed at the first warm VM
    from sandredu.common import glance

    fmt = {"r-raw": "raw", "r-qcow2": "qcow2", "r-none": None, "k-aki": "aki", "k-raw": "raw", "k-qcow2": "qcow2"}
    monkeypatch.setattr(glance, "image",
                        lambda i: {"id": i, "visibility": "public", "owner": "p9", "disk_format": fmt[i]})
    app = stack["app"]
    for n, (rootfs, kernel, want) in enumerate((("r-raw", "k-aki", 201), ("r-raw", "k-raw", 201),
                                                ("r-qcow2", "k-aki", 400), ("r-none", "k-aki", 400),
                                                ("r-raw", "k-qcow2", 400))):
        st, body = call(app, "POST", "/v1/templates", {"name": f"f{n}", "engine": "fake", "rootfs_image_id": rootfs,
                                                        "kernel_image_id": kernel})
        assert st == want, (rootfs, kernel, st, body)
        if want == 400:
            assert f"has disk_format {fmt[rootfs] if fmt[rootfs] != 'raw' else fmt[kernel]}" in json.dumps(body)


def test_members_cannot_raise_the_warm_count(stack, monkeypatch):
    # warm VMs are owned by the service project, outside the member's quota
    from sandredu.common import glance

    monkeypatch.setattr(glance, "image",
                        lambda i: {"id": i, "visibility": "public", "owner": "p9", "disk_format": "raw"})
    app = stack["app"]
    base = {"engine": "fake", "rootfs_image_id": "r", "kernel_image_id": "k"}
    st, body = call(app, "POST", "/v1/templates", {**base, "name": "a", "extra": {"warm": 50}})
    assert st == 403 and "only admins" in json.dumps(body), body
    st, body = call(app, "POST", "/v1/templates", {**base, "name": "b", "extra": {"warm": 1}})
    assert st == 201, body
    st, body = call(app, "POST", "/v1/templates", {**base, "name": "c", "extra": {"warm": 50}},
                    roles="admin,member,reader")
    assert st == 201, body


def test_api_pause_after_an_idle_pause_is_not_undone_by_the_next_call(stack):
    # after an idle pause and an API resume, the auto-pause flag stayed set, so a later API pause was undone by the
    # next exec (found by code reading, issue #6)
    app = stack["app"]
    call(app, "POST", "/v1/templates", {"name": "g", "engine": "fake", "local_path": str(stack["tdir"]),
                                        "visibility": "public"}, roles="admin,member,reader")
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g"})
    sid = body["sandbox"]["id"]
    shim = stack["agent"].shims.client(sid).shim
    shim.pause(reason="idle")
    shim._auto_paused = True                  # what the idle loop sets after its pause
    assert call(app, "POST", f"/v1/sandboxes/{sid}/action", {"action": "resume"})[0] == 200
    assert call(app, "POST", f"/v1/sandboxes/{sid}/action", {"action": "pause"})[0] == 200
    st, r = call(app, "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["true"]})
    assert st == 409, (st, r)                 # still paused: the owner asked for it


def test_event_log_survives_a_dead_owner_process(stack):
    # cleanup after an owner process died (vmm restart, crash) deleted the sandbox directory with its event log
    from sandredu.agent.shims import ShimSupervisor
    from sandredu.shim.client import ShimError

    sup = stack["agent"].shims
    sid = "dead-owner-0001"
    wd = sup.workdir(sid)
    wd.mkdir(parents=True)
    (wd / "events.jsonl").write_text('{"seq": 1}\n')

    class Gone:
        def call(self, *a, **kw):
            raise ShimError("gone", "no owner process")

        def close(self):
            pass

    with sup._lock:
        sup.clients[sid] = Gone()
    ShimSupervisor.destroy(sup, sid, reason="owner process gone")
    assert not wd.exists()
    from sandredu.shim import eventlog
    kept = eventlog.find_archive(sup.dir, sid)                       # under archive/<UTC day>/ since 2026-11-07
    assert kept is not None and kept.parent.parent.name == "archive" and kept.read_text() == '{"seq": 1}\n'


def test_cold_build_gets_only_the_time_the_api_waits(stack, monkeypatch):
    # the API waited 60 s while the build could take 300 s, so a slow build answered 504 and still left a running
    # sandbox; now the conductor bounds the build by the API's deadline and destroys a failed build
    from sandredu.conf import CONF as conf

    seen = {}
    agent = stack["agent"]
    real_build = agent.build_sandbox

    def slow_build(ctx, sandbox, template, owner, env=None):
        raise TimeoutError("build took too long")

    destroyed = []
    monkeypatch.setattr(agent, "build_sandbox", slow_build)
    monkeypatch.setattr(agent, "destroy", lambda ctx, sid, reason="api": destroyed.append((sid, reason)))
    real_call = stack["conductor"].agent.__class__.__getattr__

    def spy(self, name):
        fn = real_call(self, name)
        if name != "build_sandbox":
            return fn

        def wrapped(ctx, host, *a, **kw):
            seen["timeout"] = kw.get("timeout")
            return fn(ctx, host, *a, **kw)
        return wrapped

    monkeypatch.setattr(stack["conductor"].agent.__class__, "__getattr__", spy)
    call(stack["app"], "POST", "/v1/templates", {"name": "g", "engine": "fake", "local_path": str(stack["tdir"]),
                                                 "visibility": "public", "extra": {"warm": 0}},
         roles="admin,member,reader")
    st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "g"})
    assert st >= 500, (st, body)
    assert seen["timeout"] is not None and seen["timeout"] <= conf.api.create_timeout
    t0 = time.time()
    while not destroyed and time.time() - t0 < 5:
        time.sleep(0.01)
    assert destroyed and destroyed[0][1] == "build failed or timed out"
    del real_build


def test_reconcile_does_a_lost_post_claim(stack):
    # the API sends post_claim after answering; if that process dies first, reconcile does it
    import datetime as dt

    app, c = stack["app"], stack["conductor"]
    call(app, "POST", "/v1/templates", {"name": "node", "engine": "fake", "local_path": str(stack["tdir"]),
                                        "visibility": "public"}, roles="admin,member,reader")
    assert c.plan_warm()["created"] == 2
    wait_warm(2)
    # the cast is lost; the running write, beside the answer since decision P40 (c), lands
    app.conductor.post_claim = lambda *a, **kw: None
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "node"})
    app.drain()
    sid = body["sandbox"]["id"]
    assert stack["fp"].allocs[sid]["project"] == "svc"       # still the warm VM's
    ctx = context.get_admin_context()
    db.sandbox_update(ctx, sid, {"claimed_at": db._now() - dt.timedelta(seconds=120)})
    c.reconcile()
    assert stack["fp"].allocs[sid]["project"] == "p1"
    assert db.sandbox_get(ctx, sid)["decision"]["post_claim_at"] and db.sandbox_get(ctx, sid)["post_claim_at"]
    c.reconcile()                                           # done once, not again


def _warm_claim_without_post_claim(stack):
    import datetime as dt

    app, c = stack["app"], stack["conductor"]
    call(app, "POST", "/v1/templates", {"name": "node", "engine": "fake", "local_path": str(stack["tdir"]),
                                        "visibility": "public"}, roles="admin,member,reader")
    assert c.plan_warm()["created"] == 2
    wait_warm(2)
    # the cast has not come yet; the running write, beside the answer since decision P40 (c), has landed
    app.conductor.post_claim = lambda *a, **kw: None
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "node"})
    app.drain()
    assert st == 201, body
    sid = body["sandbox"]["id"]
    db.sandbox_update(context.get_admin_context(), sid, {"claimed_at": db._now() - dt.timedelta(seconds=120)})
    return sid


def test_a_post_claim_another_conductor_took_sends_nothing(stack, monkeypatch):
    # the reconciler's late run and the cast both passed the read of the decision's mark, which was written only
    # after the work: two create.end for one claim (migration 0006 takes the run with a compare-and-set)
    from sandredu.common import rpc

    c = stack["conductor"]
    sid = _warm_claim_without_post_claim(stack)
    notes = []
    monkeypatch.setattr(rpc, "notify", lambda ctx, ev, payload: notes.append((ev, payload.get("sandbox_id"))))
    ctx = context.get_admin_context()
    assert db.sandbox_take_post_claim(ctx, sid)              # another conductor is in the middle of it
    c.post_claim(ctx, sid)
    c.reconcile()
    assert ("create.end", sid) not in notes, notes


def test_a_post_claim_left_unfinished_by_a_stopped_conductor_is_done_by_the_reconciler(stack, monkeypatch):
    # a conductor took the post-claim and stopped before create.end (restart, crash): with the take set, the
    # reconciler skipped the row and the claim never got its create.end nor its allocation moved to the owner
    import datetime as dt

    from sandredu.common import rpc

    c, fp = stack["conductor"], stack["fp"]
    sid = _warm_claim_without_post_claim(stack)
    notes = []
    monkeypatch.setattr(rpc, "notify", lambda ctx, ev, payload: notes.append((ev, payload.get("sandbox_id"))))
    ctx = context.get_admin_context()
    old = db._now() - dt.timedelta(seconds=c.POST_CLAIM_STALE_S + 60)
    db.sandbox_update(ctx, sid, {"post_claim_at": old})          # taken long ago, never finished
    c.reconcile()
    c.reconcile()
    assert notes.count(("create.end", sid)) == 1, notes
    assert fp.allocs[sid]["project"] == "p1" and db.sandbox_get(ctx, sid)["decision"]["post_claim_at"]


def test_two_takeovers_of_a_stale_post_claim_send_one_create_end(stack, monkeypatch):
    import datetime as dt

    from sandredu.common import rpc

    c = stack["conductor"]
    sid = _warm_claim_without_post_claim(stack)
    notes = []
    monkeypatch.setattr(rpc, "notify", lambda ctx, ev, payload: notes.append((ev, payload.get("sandbox_id"))))
    ctx = context.get_admin_context()
    db.sandbox_update(ctx, sid, {"post_claim_at": db._now() - dt.timedelta(seconds=c.POST_CLAIM_STALE_S + 60)})
    seen = db.sandbox_get(ctx, sid)                             # both conductors read the row before either took it
    monkeypatch.setattr(db, "sandbox_get", lambda ctx_, id_, **kw: dict(seen))
    stale = db._now() - dt.timedelta(seconds=c.POST_CLAIM_STALE_S)
    c.post_claim(ctx, sid, stale_before=stale)
    c.post_claim(ctx, sid, stale_before=stale)
    assert notes.count(("create.end", sid)) == 1, notes


def test_a_post_claim_whose_create_end_failed_is_done_again_by_the_reconciler(stack, monkeypatch):
    from sandredu.common import rpc

    c = stack["conductor"]
    sid = _warm_claim_without_post_claim(stack)
    notes = []

    def notify(ctx, ev, payload):
        if ev == "create.end" and not notes:
            notes.append("failed")
            raise RuntimeError("messaging down")
        notes.append((ev, payload.get("sandbox_id")))

    monkeypatch.setattr(rpc, "notify", notify)
    ctx = context.get_admin_context()
    try:
        c.post_claim(ctx, sid)
        raise AssertionError("the failure was not raised")
    except RuntimeError:
        pass
    assert db.sandbox_get(ctx, sid)["post_claim_at"] is None  # given back
    c.reconcile()
    c.reconcile()
    assert notes.count(("create.end", sid)) == 1, notes


def test_hosts_that_stopped_reporting_get_no_new_work(stack):
    # hosts.last_seen was only displayed: a host whose agent died kept getting warm VMs and cold builds (issue #2)
    import datetime as dt

    app, c = stack["app"], stack["conductor"]
    call(app, "POST", "/v1/templates", {"name": "node", "engine": "fake", "local_path": str(stack["tdir"]),
                                        "visibility": "public"}, roles="admin,member,reader")
    ctx = context.get_admin_context()
    old = db._now() - dt.timedelta(seconds=CONF.conductor.host_down_after_s + 30)
    with db._main.writer.using(ctx) as session:
        from sandredu.db import models
        session.query(models.Host).filter_by(name="node1").update({"last_seen": old})
    assert c.plan_warm()["created"] == 0                     # no warm VMs on a silent host
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "node"})
    assert st == 503, (st, body)                              # and no cold build there
    stack["agent"].report()                                   # the agent is back
    assert c.plan_warm()["created"] == 2
    wait_warm(2)                                              # let the fills finish inside the test


def test_only_one_of_two_conductors_plans_warm_vms(stack):
    # Kolla runs a conductor on every controller; each one planned warm VMs at once (issue #2)
    from sandredu.conductor.manager import ConductorManager

    c1 = stack["conductor"]
    c2 = ConductorManager(host="ctl2", placement=c1.placement, agent=c1.agent, service_project_id="svc",
                          service_user_id="sandredu")
    call(stack["app"], "POST", "/v1/templates", {"name": "node", "engine": "fake", "local_path": str(stack["tdir"]),
                                                 "visibility": "public"}, roles="admin,member,reader")
    assert c1.run_if_leader(c1.plan_warm, 10) is True
    assert c2.run_if_leader(c2.plan_warm, 10) is False        # c1 holds the plan_warm lease
    assert c2.run_if_leader(c2.reconcile, 60) is True         # reconcile has its own lease
    wait_warm(2)
    assert len(db.sandbox_list(context.get_admin_context(), statuses=["warm"], include_warm=True)) == 2


def test_a_sandbox_deleted_while_its_agent_was_down_is_destroyed_on_the_next_report(stack):
    # the row said deleted, the VM kept running: nothing removed such orphans (issue #2)
    import datetime as dt

    app, agent = stack["app"], stack["agent"]
    call(app, "POST", "/v1/templates", {"name": "g", "engine": "fake", "local_path": str(stack["tdir"]),
                                        "visibility": "public"}, roles="admin,member,reader")
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g"})
    sid = body["sandbox"]["id"]
    ctx = context.get_admin_context()
    # the delete the agent missed, two minutes before it reports again (a report within a minute of a delete may
    # have been built before it, so the sweep waits that long: test_cleanup_once.py)
    db.sandbox_update(ctx, sid, {"status": "deleted", "deleted_at": db._now() - dt.timedelta(seconds=120)})
    shim = agent.shims.client(sid).shim
    assert shim.state == "running"
    # what the agent reports when it is back (inline owner logic is not a process, so give the live list here)
    stack["conductor"].report_host(ctx, {"name": "node1", "live": [sid]})
    assert shim.state == "destroyed"


def test_admins_manage_other_projects_templates_and_admin_is_a_policy_rule(stack, monkeypatch):
    # admin checks compared a role name in code and admins could not reach other projects' private templates (#6)
    from sandredu.common import glance, policy

    monkeypatch.setattr(glance, "image",
                        lambda i: {"id": i, "visibility": "public", "owner": "p9", "disk_format": "raw"})
    app = stack["app"]
    st, body = call(app, "POST", "/v1/templates", {"name": "theirs", "engine": "fake", "rootfs_image_id": "r",
                                                    "kernel_image_id": "k"}, project="p2")
    assert st == 201, body
    tid = body["template"]["id"]
    assert call(app, "GET", f"/v1/templates/{tid}")[0] == 404                         # a member of p1: hidden
    assert call(app, "GET", f"/v1/templates/{tid}", roles="admin,member,reader")[0] == 200
    st, body = call(app, "GET", "/v1/templates", roles="admin,member,reader")
    assert tid not in [t["id"] for t in body["templates"]]                            # own and public by default
    st, body = call(app, "GET", "/v1/templates?all_projects=1", roles="admin,member,reader")
    assert tid in [t["id"] for t in body["templates"]]
    # the admin check is the context_is_admin rule: with an override another role is the admin, and admin is not
    real_is_admin = policy.is_admin
    monkeypatch.setattr(policy, "is_admin", lambda ctx: "cloud_operator" in (ctx.roles or []))
    assert call(app, "GET", f"/v1/templates/{tid}", roles="cloud_operator,member,reader")[0] == 200
    assert call(app, "GET", f"/v1/templates/{tid}", roles="admin,member,reader")[0] == 404
    # not monkeypatch.undo(): that also undid the autouse fixture's fresh database (a flaky 500, CI 2026-11-07)
    monkeypatch.setattr(policy, "is_admin", real_is_admin)
    assert call(app, "DELETE", f"/v1/templates/{tid}", roles="admin,member,reader")[0] == 204
    assert call(app, "GET", f"/v1/templates/{tid}", roles="admin,member,reader")[0] == 404    # deleted


def test_agent_restores_its_provider_after_heal_interval(stack):
    # the provider was written only until the first success: a deleted one (or a config change) needed an agent
    # restart (issue #1)
    agent, fp = stack["agent"], stack["fp"]
    child = agent.rp["child"]
    del fp.rps[child]                                  # someone deleted sandredu's provider
    agent.report()
    assert child not in fp.rps                         # not yet: within heal_interval
    agent._rp_at -= CONF.placement.heal_interval + 1
    agent.report()
    assert child in fp.rps                             # re-asserted


def test_reconcile_heals_allocations_both_ways(stack):
    # nova-manage placement audit --delete can remove a live sandbox's allocation (double booking becomes
    # possible); a failed create can leave one behind (issue #1)
    app, c, fp = stack["app"], stack["conductor"], stack["fp"]
    call(app, "POST", "/v1/templates", {"name": "g", "engine": "fake", "local_path": str(stack["tdir"]),
                                        "visibility": "public"}, roles="admin,member,reader")
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g"})
    sid = body["sandbox"]["id"]
    held = dict(fp.allocs[sid]["allocations"])
    del fp.allocs[sid]                                       # the audit removed it
    r = c.reconcile()
    assert r["allocations_restored"] == 1 and fp.allocs[sid]["allocations"] == held
    assert fp.allocs[sid]["project"] == "p1"                 # under the owner, as post_claim left it
    ctx = context.get_admin_context()
    db.sandbox_update(ctx, sid, {"status": "deleted", "deleted_at": db._now()})   # deleted, allocation left
    r = c.reconcile()
    assert r["allocations_removed"] == 1 and sid not in fp.allocs
    assert c.reconcile()["allocations_removed"] == 0         # stable


def test_reconcile_finishes_deletes_a_conductor_left_half_done(stack, monkeypatch):
    # A conductor restarted between "deleting" and "deleted": the rows stayed deleting and kept their allocations
    # (measured in the test cloud: four warm VMs held 2 GiB of Placement memory after a redeploy)
    import datetime as dt

    from sandredu.common import rpc

    app, c, fp, agent = stack["app"], stack["conductor"], stack["fp"], stack["agent"]
    call(app, "POST", "/v1/templates", {"name": "g", "engine": "fake", "local_path": str(stack["tdir"]),
                                        "visibility": "public"}, roles="admin,member,reader")
    ids = [call(app, "POST", "/v1/sandboxes", {"template": "g"})[1]["sandbox"]["id"] for _ in range(3)]
    ctx = context.get_admin_context()
    old = db._now() - dt.timedelta(seconds=CONF.conductor.delete_timeout + 30)
    db.sandbox_update(ctx, ids[0], {"status": "deleting", "deleted_at": old})        # stopped half way
    db.sandbox_update(ctx, ids[1], {"status": "deleting", "deleted_at": None})       # from before the start was kept
    db.sandbox_update(ctx, ids[2], {"status": "deleting", "deleted_at": db._now()})  # a delete still running
    ends = []
    real_notify = rpc.notify
    monkeypatch.setattr(rpc, "notify", lambda ctx, event, payload: (
        ends.append(payload["sandbox_id"]) if event == "delete.end" else None) or real_notify(ctx, event, payload))
    assert c.reconcile()["deletes_finished"] == 2
    for sid in ids[:2]:
        assert db.sandbox_get(ctx, sid, include_deleted=True)["status"] == "deleted"
        assert sid not in fp.allocs and sid not in agent.shims.live()
    assert sorted(ends) == sorted(ids[:2])
    assert db.sandbox_get(ctx, ids[2])["status"] == "deleting" and ids[2] in fp.allocs
    assert c.reconcile()["deletes_finished"] == 0                                    # stable


def test_a_delete_finished_twice_notifies_once(stack, monkeypatch):
    # reconcile and a slow first delete can both finish one row: only the one that moves it to deleted notifies
    from sandredu.common import rpc

    app, c = stack["app"], stack["conductor"]
    call(app, "POST", "/v1/templates", {"name": "g", "engine": "fake", "local_path": str(stack["tdir"]),
                                        "visibility": "public"}, roles="admin,member,reader")
    sid = call(app, "POST", "/v1/sandboxes", {"template": "g"})[1]["sandbox"]["id"]
    ctx = context.get_admin_context()
    row = db.sandbox_update(ctx, sid, {"status": "deleting", "deleted_at": db._now()})
    ends = []
    monkeypatch.setattr(rpc, "notify", lambda ctx, event, payload: ends.append(event) if event == "delete.end" else None)
    assert c._finish_delete(ctx, row)["status"] == "deleted"
    assert c._finish_delete(ctx, row)["status"] == "deleted"
    assert ends == ["delete.end"]


def test_warm_vms_can_stay_running(stack, monkeypatch):
    # [agent] keep_warm_running: warm VMs of public templates are not paused, and a claim does not resume them
    CONF.set_override("keep_warm_running", "public", group="agent")
    try:
        engine = stack["agent"].engines["fake"]
        calls = []
        real_pause, real_resume = engine.pause, engine.resume
        monkeypatch.setattr(engine, "pause", lambda h: calls.append("pause") or real_pause(h))
        monkeypatch.setattr(engine, "resume", lambda h: calls.append("resume") or real_resume(h))
        app = stack["app"]
        call(app, "POST", "/v1/templates", {"name": "g", "engine": "fake", "local_path": str(stack["tdir"]),
                                            "visibility": "public"}, roles="admin,member,reader")
        assert stack["conductor"].plan_warm()["created"] == 2
        wait_warm(2)
        st, body = call(app, "POST", "/v1/sandboxes", {"template": "g"})
        assert st == 201 and body["sandbox"]["timings"]["path"] == "warm", body
        assert calls == []                                    # neither paused at warm time nor resumed at claim
        st, r = call(app, "POST", f"/v1/sandboxes/{body['sandbox']['id']}/exec", {"argv": ["true"]})
        assert st == 200
    finally:
        CONF.clear_override("keep_warm_running", group="agent")


def test_template_engine_must_be_offered_and_sizes_within_its_limits(stack, monkeypatch):
    # capabilities were declared but never checked (issue #8)
    from sandredu import engines as engines_mod
    from sandredu.engines import base as engine_base

    app = stack["app"]
    base_body = {"local_path": str(stack["tdir"]), "visibility": "public"}
    st, body = call(app, "POST", "/v1/templates", {**base_body, "name": "a", "engine": "nope"},
                    roles="admin,member,reader")
    assert st == 400 and "no host offers engine" in json.dumps(body), body
    monkeypatch.setattr(engines_mod, "capabilities_of", lambda name: engine_base.Capabilities(max_vcpus=2))
    st, body = call(app, "POST", "/v1/templates", {**base_body, "name": "b", "engine": "fake", "vcpus": 4},
                    roles="admin,member,reader")
    assert st == 400 and "more than engine fake allows" in json.dumps(body), body
    st, body = call(app, "POST", "/v1/templates", {**base_body, "name": "c", "engine": "fake", "vcpus": 2},
                    roles="admin,member,reader")
    assert st == 201, body


def test_a_plan_for_an_engine_this_host_no_longer_runs_is_refused_clearly(stack):
    # the conductor reads a host's engines from its agent's last report, so a host whose engines changed got warm
    # fills for one it no longer ran and failed with a bare KeyError (measured in the VM, 2026-11-12)
    with pytest.raises(exception.NoValidHost) as e:
        stack["agent"]._start_vm(context.get_admin_context(), {"id": "s1", "engine": "firecracker"}, {}, warm=True)
    # the host on the second line, which only the logs and admins' fault_details carry (P30)
    assert str(e.value) == ("No host can run this sandbox: engine firecracker is not enabled on the host this "
                            "sandbox was placed on\nhost node1 runs fake")


def test_manage_host_delete_refuses_while_sandboxes_live(stack):
    # there was no way to decommission a host (issue #7)
    from sandredu.cmd import manage
    from sandredu.placement import client as pclient

    app, agent, fp = stack["app"], stack["agent"], stack["fp"]
    placement = pclient.PlacementClient(adapter=fp)
    call(app, "POST", "/v1/templates", {"name": "g", "engine": "fake", "local_path": str(stack["tdir"]),
                                        "visibility": "public"}, roles="admin,member,reader")
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g"})
    ctx = context.get_admin_context()
    try:
        manage.host_delete(ctx, "node1", placement=placement)
        raise AssertionError("must refuse while a sandbox lives on the host")
    except exception.Conflict:
        pass
    assert call(app, "DELETE", f"/v1/sandboxes/{body['sandbox']['id']}")[0] == 204
    child = agent.rp["child"]
    manage.host_delete(ctx, "node1", placement=placement)
    assert child not in fp.rps and "node1" not in [h["name"] for h in db.host_list(ctx)]


def test_the_agent_reports_its_capacity_mode(stack):
    # the conductor took its own mode for every host (issue #21)
    agent = stack["agent"]
    agent.report()
    h = next(x for x in db.host_list(context.get_admin_context()) if x["name"] == "node1")
    assert h["capacity"]["mode"] == "shared"


def test_manage_host_delete_removes_a_dedicated_hosts_own_root_whatever_its_own_mode(stack):
    # the command looked at its own [placement] capacity_mode, so a dedicated host's root provider stayed behind
    # when the conductor's configuration said shared (RUNLOG 2026-11-08 00:05, issue #21)
    from sandredu.cmd import manage
    from sandredu.placement import client as pclient

    fp = stack["fp"]
    placement = pclient.PlacementClient(adapter=fp)
    rp = pclient.report_host(placement, "node9", "dedicated", ["fake"], {"fake": "fake-1"}, 20, 3,
                             partition_vcpus=2, partition_memory_mb=2048)
    ctx = context.get_admin_context()
    db.host_upsert(ctx, "node9", {"sandredu_rp_uuid": rp["child"], "compute_rp_uuid": rp["root"],
                                  "capacity": {"disk_gb": 20, "slots": 3, "mode": "dedicated"}})
    manage.host_delete(ctx, "node9", placement=placement)
    assert rp["child"] not in fp.rps and rp["root"] not in fp.rps
    assert "node9" not in [h["name"] for h in db.host_list(ctx)]


def test_manage_host_delete_never_removes_a_root_sandredu_did_not_make(stack):
    # the mode and the root are the agent's word: a host that says dedicated but names a Nova compute node's
    # provider as its root must not take that provider along (review of issue #21's fix)
    from sandredu.cmd import manage
    from sandredu.placement import client as pclient

    fp = stack["fp"]
    placement = pclient.PlacementClient(adapter=fp)
    nova_root = next(u for u, r in fp.rps.items() if r["parent"] is None)
    ctx = context.get_admin_context()
    db.host_upsert(ctx, "node8", {"sandredu_rp_uuid": None, "compute_rp_uuid": nova_root,
                                  "capacity": {"disk_gb": 20, "slots": 3, "mode": "dedicated"}})
    manage.host_delete(ctx, "node8", placement=placement)
    assert nova_root in fp.rps and "node8" not in [h["name"] for h in db.host_list(ctx)]


def test_a_bigger_disk_grows_the_scratch_disk_at_claim(stack, monkeypatch):
    # disk_gb changed only the Placement allocation; the guest kept the template's 4 GiB scratch disk (issue #3)
    app, agent = stack["app"], stack["agent"]
    engine = agent.engines["fake"]
    call(app, "POST", "/v1/templates", {"name": "g", "engine": "fake", "local_path": str(stack["tdir"]),
                                        "visibility": "public"}, roles="admin,member,reader")
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "disk_gb": 10})
    assert st == 201, body
    sid = body["sandbox"]["id"]
    assert engine.resized == [(sid, 10 << 30)]
    st, ev = call(app, "GET", f"/v1/sandboxes/{sid}/events")
    assert any(e["kind"] == "disk.grown" for e in ev["events"]), [e["kind"] for e in ev["events"]]
    # the default size needs nothing; a guest agent without grow_scratch keeps the old size and says so
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g"})
    assert st == 201 and len(engine.resized) == 1
    from tests.unit.fakes import FakeGuest
    monkeypatch.setattr(FakeGuest, "can_grow", False, raising=False)      # an older guest agent
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "disk_gb": 8})
    assert st == 201, body                                                # the claim does not fail for it
    st, ev = call(app, "GET", f"/v1/sandboxes/{body['sandbox']['id']}/events")
    kinds = [e["kind"] for e in ev["events"]]
    assert "disk.not_grown" in kinds and "disk.grown" not in kinds, kinds


def test_a_warm_claim_books_a_bigger_disk_in_placement_first(stack):
    # security review, finding 2: a warm claim grew the disk to whatever was asked while Placement and the database
    # kept the template's size (2 TiB granted on a 100 GB host, recorded as 4 GB)
    from sandredu.placement import client as pclient

    app, c, fp, agent = stack["app"], stack["conductor"], stack["fp"], stack["agent"]
    engine = agent.engines["fake"]
    ctx = context.get_admin_context()
    child = db.host_list(ctx)[0]["sandredu_rp_uuid"]
    cap = fp.rps[child]["inv"][pclient.RC_DISK]
    call(app, "POST", "/v1/templates", {"name": "g", "engine": "fake", "local_path": str(stack["tdir"]),
                                        "visibility": "public"}, roles="admin,member,reader")
    assert c.plan_warm()["created"] == 2
    wait_warm(2)
    # fits: Placement and the row get the new size before the agent grows the disk
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "disk_gb": 10})
    assert st == 201 and body["sandbox"]["timings"]["path"] == "warm", body
    sid = body["sandbox"]["id"]
    assert fp.allocs[sid]["allocations"][child][pclient.RC_DISK] == 10
    assert db.sandbox_get(ctx, sid)["disk_gb"] == 10 and engine.resized == [(sid, 10 << 30)]
    # does not fit on the host: nothing grows, the warm VM goes back to the warm set, the cold path finds no host
    warm_before = {r["id"] for r in db.sandbox_list(ctx, statuses=["warm"], include_warm=True)}
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "disk_gb": cap + 1})
    assert st == 503, body
    assert {r["id"] for r in db.sandbox_list(ctx, statuses=["warm"], include_warm=True)} == warm_before
    assert all(r["disk_gb"] == 4 and r["project_id"] is None
               for r in db.sandbox_list(ctx, statuses=["warm"], include_warm=True))
    assert len(engine.resized) == 1


def test_disk_counts_against_the_quota(stack, monkeypatch):
    from sandredu.common import quota as quota_mod
    from tests.unit.test_quota import FakeEnforcer

    app = stack["app"]
    call(app, "POST", "/v1/templates", {"name": "g", "engine": "fake", "local_path": str(stack["tdir"]),
                                        "visibility": "public"}, roles="admin,member,reader")
    enf = FakeEnforcer({"sandboxes": 10, "sandbox_vcpus": 10, "sandbox_memory_mb": 8192, "sandbox_disk_gb": 12})
    monkeypatch.setattr(quota_mod, "_enforcer", lambda: enf)
    quota_mod.reset_cache()
    CONF.set_override("driver", "unified_limits", group="quota")
    try:
        st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "disk_gb": 10})
        assert st == 201, body
        st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "disk_gb": 4})
        assert st == 413 and "sandbox_disk_gb" in json.dumps(body), body
    finally:
        CONF.clear_override("driver", group="quota")
        quota_mod.reset_cache()


def test_metrics_in_prometheus_format(stack):
    # there was no metrics endpoint (issue #7); counts come from the database, the same in every API process
    app = stack["app"]
    call(app, "POST", "/v1/templates", {"name": "g", "engine": "fake", "local_path": str(stack["tdir"]),
                                        "visibility": "public"}, roles="admin,member,reader")
    assert stack["conductor"].plan_warm()["created"] == 2
    wait_warm(2)
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g"})
    assert st == 201
    assert call(app, "GET", "/v1/metrics")[0] == 403                 # admins only
    st, text = call(app, "GET", "/v1/metrics", roles="admin,member,reader")
    assert st == 200
    text = text.decode() if isinstance(text, bytes) else str(text)
    assert 'sandredu_sandboxes{status="running",engine="fake"} 1' in text, text
    assert 'sandredu_warm_vms{host="node1"' in text and 'sandredu_host_up{host="node1"} 1' in text
    assert "sandredu_templates 1" in text and "# TYPE sandredu_sandboxes gauge" in text


def test_warm_vms_of_private_templates_are_paused(stack, monkeypatch):
    # a member's private image must not run in warm VMs nobody pays for
    from sandredu.common import glance

    monkeypatch.setattr(glance, "image",
                        lambda i: {"id": i, "visibility": "public", "owner": "p9", "disk_format": "raw"})
    engine = stack["agent"].engines["fake"]
    paused = []
    real_pause = engine.pause
    monkeypatch.setattr(engine, "pause", lambda h: paused.append(h.sandbox_id) or real_pause(h))
    st, body = call(stack["app"], "POST", "/v1/templates", {"name": "mine", "engine": "fake", "rootfs_image_id": "r",
                                                             "kernel_image_id": "k"})
    assert st == 201, body                                     # private (a member's)
    template = db.template_get(context.get_admin_context(), body["template"]["id"])
    assert stack["agent"]._pause_warm(template) is True
    assert stack["agent"]._pause_warm({**template, "visibility": "public"}) is False
    CONF.set_override("keep_warm_running", "none", group="agent")
    try:
        assert stack["agent"]._pause_warm({**template, "visibility": "public"}) is True
    finally:
        CONF.clear_override("keep_warm_running", group="agent")


def test_long_execs_cannot_hold_every_worker(stack, monkeypatch):
    # security review, finding 6: an exec holds an API worker thread for up to its timeout, and over RPC a thread of
    # the agent's pool shared by every sandbox on the host
    import threading as th

    app, agent = stack["app"], stack["agent"]
    call(app, "POST", "/v1/templates", {"name": "g", "engine": "fake", "local_path": str(stack["tdir"]),
                                        "visibility": "public"}, roles="admin,member,reader")
    sid = call(app, "POST", "/v1/sandboxes", {"template": "g"})[1]["sandbox"]["id"]
    st, body = call(app, "POST", f"/v1/sandboxes/{sid}/exec",
                    {"argv": ["true"], "timeout_ms": CONF.api.max_exec_timeout_ms + 1})
    assert st == 400, body
    gate, entered = th.Event(), th.Event()
    real_call = agent.shims.client(sid).call

    def slow_call(op, **kw):
        if op == "exec" and kw.get("argv") == ["sleep"]:
            entered.set()
            gate.wait(5)
        return real_call(op, **kw)

    monkeypatch.setattr(agent.shims.client(sid), "call", slow_call)
    CONF.set_override("max_execs_per_project", 1, group="api")
    CONF.set_override("exec_slot_wait_ms", 200, group="api")
    try:
        results = []
        t = th.Thread(target=lambda: results.append(call(app, "POST", f"/v1/sandboxes/{sid}/exec",
                                                         {"argv": ["sleep"]})[0]))
        t.start()
        assert entered.wait(5)
        t0 = time.monotonic()
        st, body = call(app, "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["true"]})
        assert st == 429 and "max_execs_per_project" in json.dumps(body), (st, body)
        assert time.monotonic() - t0 >= 0.19                     # it waited exec_slot_wait_ms for a slot first
        gate.set()
        t.join(5)
        assert results == [200]
        st, _ = call(app, "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["true"]})
        assert st == 200                                          # the slot came back

        # a command that finds the slots taken but one frees within the wait runs instead of failing
        gate.clear()
        entered.clear()
        results.clear()
        t = th.Thread(target=lambda: results.append(call(app, "POST", f"/v1/sandboxes/{sid}/exec",
                                                         {"argv": ["sleep"]})[0]))
        t.start()
        assert entered.wait(5)
        CONF.set_override("exec_slot_wait_ms", 5000, group="api")
        th.Timer(0.3, gate.set).start()
        st, body = call(app, "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["true"]})
        assert st == 200, (st, body)
        t.join(5)
        assert results == [200]
    finally:
        gate.set()
        CONF.clear_override("max_execs_per_project", group="api")
        CONF.clear_override("exec_slot_wait_ms", group="api")
    # the agent's own limit, per sandbox, whatever the API in front of it does
    gate.clear()
    entered.clear()
    CONF.set_override("max_execs_per_sandbox", 1, group="agent")
    try:
        ctx = context.get_admin_context()
        t = th.Thread(target=lambda: agent.exec(ctx, sid, ["sleep"]))
        t.start()
        assert entered.wait(5)
        with pytest.raises(exception.TooManyRequests):
            agent.exec(ctx, sid, ["true"])
        gate.set()
        t.join(5)
        assert agent.exec(ctx, sid, ["true"])["exit_code"] == 0 and agent._execs == {}
    finally:
        gate.set()
        CONF.clear_override("max_execs_per_sandbox", group="agent")


def test_warm_fills_can_pre_touch_guest_memory(stack, monkeypatch):
    # [agent] prefault_memory_mb: warm fills write and free that much guest memory once, before any claim; cold
    # creates never do (it took 852 ms for 64 MiB in the nested test VM)
    app, agent, c = stack["app"], stack["agent"], stack["conductor"]
    seen = []
    real_start = agent.shims.start

    def start(sandbox_id, engine, snapshot, warm, **kw):
        seen.append((warm, kw.get("prefault_argv")))
        return real_start(sandbox_id, engine, snapshot, warm, **kw)

    monkeypatch.setattr(agent.shims, "start", start)
    CONF.set_override("prefault_memory_mb", 64, group="agent")
    CONF.set_override("prefault_cold", True, group="agent")      # off by default since 2026-11-07 (issue #15)
    try:
        call(app, "POST", "/v1/templates", {"name": "g", "engine": "fake", "local_path": str(stack["tdir"]),
                                            "warmup": "node -v", "visibility": "public"}, roles="admin,member,reader")
        assert c.plan_warm()["created"] == 2
        wait_warm(2)
        warm_argv = [a for w, a in seen if w]
        assert warm_argv and all(a[:2] == ["/bin/sh", "-c"] and "head -c 64M /dev/zero" in a[2]
                                 and a[3:] == ["sh", "node", "-v"] for a in warm_argv), warm_argv
        st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "network_id": None, "vcpus": 2})
        assert st == 201 and body["sandbox"]["timings"]["path"] == "cold", body
        cold = [a for w, a in seen if not w]
        assert cold and cold[-1] == ["node", "-v"]                 # no memory touch on the cold path
        # [agent] prefault_cold = false: a cold create answers without running the warm-up command (issue #15)
        CONF.set_override("prefault_cold", False, group="agent")
        st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "network_id": None, "vcpus": 2})
        assert st == 201 and body["sandbox"]["timings"]["path"] == "cold", body
        assert [a for w, a in seen if not w][-1] is None
    finally:
        CONF.clear_override("prefault_memory_mb", group="agent")
        CONF.clear_override("prefault_cold", group="agent")


def test_a_cold_create_wakes_the_warm_planning_after_its_running_write(stack, monkeypatch):
    """redu's speed plan of 4 Dec 2026, S6: a cold create makes its project live on its network for the warm sets, but
    nothing woke the planner, so the next create there waited for the periodic pass (run 26: its second create went
    cold too). Now the cold create kicks it, rate-limited as claims and deletes do, once its row says running."""
    app, c = stack["app"], stack["conductor"]
    call(app, "POST", "/v1/templates", {"name": "g", "engine": "fake", "local_path": str(stack["tdir"]),
                                        "visibility": "public"}, roles="admin,member,reader")
    real, seen = c._kick_all, []

    def kick(ctx):
        seen.append(sorted(r["status"] for r in db.sandbox_list(context.get_admin_context())))
        real(ctx)

    monkeypatch.setattr(c, "_kick_all", kick)
    c._plan_kick.clear()
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g"})
    assert st == 201 and body["sandbox"]["timings"]["path"] == "cold", body
    assert seen == [["running"]] and c._plan_kick.is_set()
    # a kick that fails is never the create's failure
    monkeypatch.setattr(c, "_kick_all", lambda ctx: (_ for _ in ()).throw(RuntimeError("no broker")))
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g"})
    assert st == 201 and body["sandbox"]["timings"]["path"] == "cold", body


def test_claims_and_deletes_wake_the_warm_planning(stack, monkeypatch):
    # with only the periodic pass a used warm VM came back at the next warm_plan_interval (10 s by default; a
    # one-at-a-time 100-run took 8 minutes against 2 with a 2 s interval, RUNLOG 10:40)
    import threading as th

    app, c = stack["app"], stack["conductor"]
    call(app, "POST", "/v1/templates", {"name": "g", "engine": "fake", "local_path": str(stack["tdir"]),
                                        "visibility": "public"}, roles="admin,member,reader")
    assert c.plan_warm()["created"] == 2
    wait_warm(2)
    c._plan_kick.clear()
    sid = call(app, "POST", "/v1/sandboxes", {"template": "g"})[1]["sandbox"]["id"]
    assert c._plan_kick.is_set()                       # post_claim woke the planning
    c._plan_kick.clear()
    call(app, "DELETE", f"/v1/sandboxes/{sid}")
    assert c._plan_kick.is_set()                       # a delete freed capacity
    # the loop: a kick runs the next pass at once instead of after the interval
    passes = []
    monkeypatch.setattr(c, "run_if_leader", lambda fn, interval: passes.append(time.monotonic()) or True)
    CONF.set_override("warm_plan_interval", 30, group="conductor")
    CONF.set_override("warm_plan_min_gap_s", 0.05, group="conductor")
    c._plan_kick.clear()
    t = th.Thread(target=c._plan_loop, daemon=True)
    try:
        t.start()
        t0 = time.monotonic()
        while len(passes) < 1 and time.monotonic() - t0 < 5:
            time.sleep(0.01)
        c.kick_warm_plan()
        while len(passes) < 2 and time.monotonic() - t0 < 5:
            time.sleep(0.01)
        assert len(passes) >= 2 and passes[1] - passes[0] < 5     # not 30 s
    finally:
        c.stop()
        t.join(5)
        CONF.clear_override("warm_plan_interval", group="conductor")
        CONF.clear_override("warm_plan_min_gap_s", group="conductor")
    assert not t.is_alive()


def test_a_full_host_is_logged_once_per_target_and_interval(stack, caplog):
    # one line per target every 5 minutes, not one per warm plan pass (every 10 s by default)
    import logging
    app = stack["app"]
    st, body = call(app, "POST", "/v1/templates", {"name": "big", "engine": "fake", "local_path": str(stack["tdir"]),
                                                   "vcpus": 1, "memory_mb": 4096, "visibility": "public",
                                                   "extra": {"warm": 5}}, roles="admin,member,reader")
    assert st == 201, body
    caplog.set_level(logging.INFO, logger="sandredu.conductor.manager")
    for _ in range(3):
        stack["conductor"].plan_warm()                # 8192 MiB on node1: two fit, the third does not
    lines = [r for r in caplog.records if "not placeable" in r.getMessage() and r.levelno == logging.INFO]
    assert len(lines) == 1, [r.getMessage() for r in lines]


def test_waiting_execs_are_capped_too(stack, monkeypatch):
    # a waiter holds an API thread: without a cap, one project with long commands and a stream of extra execs kept
    # every thread of the process busy (found by review, 2026-11-07). At most half the cap waits; more get 429 at once.
    import threading as th

    app, agent = stack["app"], stack["agent"]
    call(app, "POST", "/v1/templates", {"name": "g", "engine": "fake", "local_path": str(stack["tdir"]),
                                        "visibility": "public"}, roles="admin,member,reader")
    sid = call(app, "POST", "/v1/sandboxes", {"template": "g"})[1]["sandbox"]["id"]
    gate, entered = th.Event(), th.Event()
    real_call = agent.shims.client(sid).call

    def slow_call(op, **kw):
        if op == "exec" and kw.get("argv") == ["sleep"]:
            entered.set()
            gate.wait(10)
        return real_call(op, **kw)

    monkeypatch.setattr(agent.shims.client(sid), "call", slow_call)
    CONF.set_override("max_execs_per_project", 1, group="api")
    CONF.set_override("exec_slot_wait_ms", 5000, group="api")
    results = []
    try:
        running = th.Thread(target=lambda: results.append(call(app, "POST", f"/v1/sandboxes/{sid}/exec",
                                                                {"argv": ["sleep"]})[0]))
        running.start()
        assert entered.wait(5)
        waiter = th.Thread(target=lambda: results.append(call(app, "POST", f"/v1/sandboxes/{sid}/exec",
                                                               {"argv": ["true"]})[0]))
        waiter.start()
        deadline = time.time() + 5
        while not app._exec_waiters.get("p1") and time.time() < deadline:
            time.sleep(0.01)
        assert app._exec_waiters.get("p1") == 1                  # one waits for the slot
        t0 = time.monotonic()
        st, body = call(app, "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["true"]})
        assert st == 429 and time.monotonic() - t0 < 1, body     # the next one does not wait
        gate.set()
        running.join(5)
        waiter.join(5)
        assert sorted(results) == [200, 200] and not app._exec_waiters
    finally:
        gate.set()
        CONF.clear_override("max_execs_per_project", group="api")
        CONF.clear_override("exec_slot_wait_ms", group="api")


def test_expired_sandboxes_in_error_are_deleted_too(stack):
    # an error sandbox (its owner process died) kept its Placement allocation past its lifetime until a user deleted it
    import datetime
    ctx = context.get_admin_context()
    t = db.template_create(ctx, {"name": "x", "project_id": "p", "engine": "fake", "local_path": "/x"})
    past = datetime.datetime.utcnow() - datetime.timedelta(minutes=1)
    future = datetime.datetime.utcnow() + datetime.timedelta(hours=1)
    for sid, status, exp in (("err-old", "error", past), ("err-new", "error", future), ("run-old", "running", past)):
        db.sandbox_create(ctx, {"id": sid, "template_id": t["id"], "engine": "fake", "host": "node1", "vcpus": 1,
                                "memory_mb": 512, "disk_gb": 4, "status": status, "project_id": "p1",
                                "expires_at": exp})
    assert stack["conductor"].reconcile(ctx)["expired"] == 2
    statuses = {s["id"]: s["status"] for s in db.sandbox_list(ctx, include_warm=True)}
    assert "err-old" not in statuses and "run-old" not in statuses and statuses["err-new"] == "error"


def test_post_claim_does_not_bring_back_an_allocation_a_delete_removed(stack, monkeypatch):
    # post_claim (sent after a warm create's answer) read the allocation, the sandbox's delete removed it, and the
    # write that moves it to the owner created it again: it held its room until the reconciler removed it (the
    # 2025.1 soak; RUNLOG 2026-11-07 13:49)
    app, c, fp = stack["app"], stack["conductor"], stack["fp"]
    call(app, "POST", "/v1/templates", {"name": "node", "engine": "fake", "local_path": str(stack["tdir"]),
                                        "visibility": "public"}, roles="admin,member,reader")
    c.plan_warm()
    wait_warm(2)
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "node"})
    assert st == 201, body
    sid = body["sandbox"]["id"]
    assert sid in fp.allocs
    real_get = c.placement.get_allocations
    seen = []

    def racing_get(consumer):
        r = real_get(consumer)
        seen.append(consumer)
        if len(seen) == 1:
            c.placement.delete_allocations(consumer)          # the delete runs right after post_claim's read
        return r

    monkeypatch.setattr(c.placement, "get_allocations", racing_get)
    ctx = context.get_admin_context()
    row = db.sandbox_get(ctx, sid)                             # as if the cast had not run yet
    db.sandbox_update(ctx, sid, {"decision": {k: v for k, v in (row["decision"] or {}).items()
                                              if k != "post_claim_at"}, "post_claim_at": None})
    c.post_claim(ctx, sid)
    assert sid not in fp.allocs
    reads = len(seen)
    c.post_claim(ctx, sid)                                     # a second run (late cast after reconcile) does nothing
    assert len(seen) == reads


def test_an_allocation_without_a_row_goes_after_the_grace(stack, monkeypatch):
    # a create allocates a moment before it writes its row, so such allocations were never touched; a write a
    # timeout hid, or a database restored from a backup, left them forever (second review of 2026-11-07)
    c, fp = stack["conductor"], stack["fp"]
    child = db.host_get(context.get_admin_context(), "node1")["sandredu_rp_uuid"]
    c.placement.put_allocations("no-row-1", {child: {"resources": {"CUSTOM_SANDREDU_SLOT": 1}},
                                             "root-1": {"resources": {"MEMORY_MB": 128}}}, "p1", "u1")
    assert "no-row-1" in fp.allocs
    assert c.reconcile()["allocations_removed"] == 0             # first seen: left alone
    assert "no-row-1" in fp.allocs
    monkeypatch.setattr(c, "ROWLESS_GRACE_S", 0.0)
    assert c.reconcile()["allocations_removed"] == 1 and "no-row-1" not in fp.allocs
    assert not c._rowless_seen


def test_a_placement_timeout_in_a_cold_create_answers_503_and_takes_the_write_back(stack, monkeypatch):
    from keystoneauth1 import exceptions as ks_exc

    app, c, fp = stack["app"], stack["conductor"], stack["fp"]
    call(app, "POST", "/v1/templates", {"name": "g", "engine": "fake", "local_path": str(stack["tdir"]),
                                        "visibility": "public", "extra": {"warm": 0}},
         roles="admin,member,reader")
    real = fp.request

    def slow_put(url, method, json=None, headers=None, raise_exc=False):
        if method == "PUT" and url.startswith("/allocations/"):
            real(url, method, json=json, headers=headers)        # applied, but the answer never came
            raise ks_exc.ConnectTimeout("read timed out")
        return real(url, method, json=json, headers=headers, raise_exc=raise_exc)

    monkeypatch.setattr(fp, "request", slow_put)
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g"})
    assert st == 503 and body["errors"][0]["title"] == "Service Unavailable", body
    assert not fp.allocs                                          # the write the timeout hid was taken back


def _broken_warm_claim(stack, monkeypatch, room_at_first: bool):
    """A create whose warm claim fails with the agent answering (not a timeout), its delete slow (0.5 s), the real
    after-answer background, and a cold path that finds no host until that delete is done unless room_at_first."""
    app, c = stack["app"], stack["conductor"]
    call(app, "POST", "/v1/templates", {"name": "g", "engine": "fake", "local_path": str(stack["tdir"]),
                                        "visibility": "public"}, roles="admin,member,reader")
    c.plan_warm()
    wait_warm(2)
    order = []
    real_delete, real_create = c.delete_sandbox, c.create_sandbox

    def slow_delete(ctx, sid):
        time.sleep(0.5)
        r = real_delete(ctx, sid)
        order.append("delete")
        return r

    def create(ctx, req):
        if not room_at_first and "delete" not in order:          # a full host: the failed VM holds the room
            order.append("create: no host")
            raise exception.NoValidHost(reason="no candidates")
        order.append("create")
        return real_create(ctx, req)

    monkeypatch.setattr(app.conductor.m, "delete_sandbox", slow_delete)
    monkeypatch.setattr(app.conductor.m, "create_sandbox", create)
    monkeypatch.setattr(app.agent, "claim", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("guest gone")))
    monkeypatch.setattr(app, "_after_answer", api_app.API._after_answer.__get__(app))   # the real background
    t0 = time.monotonic()
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g"})
    took = time.monotonic() - t0
    app.drain()
    return st, body, order, took


def test_a_broken_warm_vms_delete_does_not_hold_up_the_cold_path(stack, monkeypatch):
    # a claim that failed with its agent answering deleted the VM synchronously before the cold build: up to 120 s
    # (the conductor's delete timeout) on the create's path (speed analysis of 2026-11-20). The delete now runs beside
    # the cold path, and the answer's timings say why the create went cold and how long the claim took.
    st, body, order, took = _broken_warm_claim(stack, monkeypatch, room_at_first=True)
    assert st == 201 and order == ["create", "delete"] and took < 0.5, (st, order, took)
    t = body["sandbox"]["timings"]
    assert t["path"] == "cold" and t["cold_reason"] == "warm_claim_failed", t
    assert t["warm_claim_failed"]["error"] == "RuntimeError" and t["warm_claim_failed"]["ms"] >= 0, t
    assert "cold_retried_after_delete" not in t
    assert not db.sandbox_list(context.get_admin_context(), statuses=["error"], include_warm=True)


def test_a_broken_warm_vms_room_is_waited_for_when_no_host_fits(stack, monkeypatch):
    # on a full host the cold path needs the room the failed warm VM held (second review of 2026-11-07): with the
    # delete off the create's path, a cold create that finds no host waits for that delete and tries once more
    st, body, order, took = _broken_warm_claim(stack, monkeypatch, room_at_first=False)
    assert st == 201 and order == ["create: no host", "delete", "create"], (st, order)
    t = body["sandbox"]["timings"]
    assert t["path"] == "cold" and t["cold_retried_after_delete"] is True, t


def test_a_broken_warm_vms_room_is_freed_when_the_background_is_busy(stack, monkeypatch):
    # The after-answer background has 2 workers, shared with every warm create's post_claim and with the deletes of
    # timed out claims, which wait on their agent (the conductor's delete, up to 120 s). A failed claim's delete
    # queued behind those never started, the cold create waited for it until its deadline and answered 503 on a full
    # host, where the synchronous delete before the cold path had freed the room (review of 24633c6).
    import threading

    app = stack["app"]
    CONF.set_override("create_timeout", 6, group="api")     # the deadline: 4 s from the create
    block = threading.Event()
    busy = [app._bg.submit(block.wait, 30) for _ in range(2)]
    release = threading.Timer(6, block.set)                  # after the deadline: the queued delete then runs
    release.start()
    try:
        st, body, order, took = _broken_warm_claim(stack, monkeypatch, room_at_first=False)
    finally:
        block.set()
        release.cancel()
        for f in busy:
            f.result(5)
        CONF.clear_override("create_timeout", group="api")
    assert st == 201 and order == ["create: no host", "delete", "create"], (st, body, order, took)
    assert body["sandbox"]["timings"]["cold_retried_after_delete"] is True


def test_a_timed_out_claim_does_not_wait_for_its_delete_when_no_host_fits(stack, monkeypatch):
    # an agent that did not answer the claim would hold its VM's delete too: no wait, the 503 comes at once
    import oslo_messaging as messaging

    app, c = stack["app"], stack["conductor"]
    call(app, "POST", "/v1/templates", {"name": "g", "engine": "fake", "local_path": str(stack["tdir"]),
                                        "visibility": "public"}, roles="admin,member,reader")
    c.plan_warm()
    wait_warm(2)
    monkeypatch.setattr(app.conductor.m, "delete_sandbox", lambda ctx, sid: time.sleep(2))
    monkeypatch.setattr(app.conductor.m, "create_sandbox", lambda ctx, req: (_ for _ in ()).throw(
        exception.NoValidHost(reason="no candidates")))
    monkeypatch.setattr(app.agent, "claim", lambda *a, **kw: (_ for _ in ()).throw(messaging.MessagingTimeout("x")))
    monkeypatch.setattr(app, "_after_answer", api_app.API._after_answer.__get__(app))
    t0 = time.monotonic()
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g"})
    assert st == 503 and time.monotonic() - t0 < 1.0, (st, body)
    app.drain()


def test_the_timings_say_which_path_a_create_took_and_why(stack, monkeypatch):
    # redu could not tell a warm create from a cold one, nor a pool miss from a failed claim (speed analysis of
    # 2026-11-20): "path" on both, "cold_reason" on a cold one
    app, c = stack["app"], stack["conductor"]
    call(app, "POST", "/v1/templates", {"name": "g", "engine": "fake", "local_path": str(stack["tdir"]),
                                        "visibility": "public"}, roles="admin,member,reader")
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g"})            # no warm VM yet: a pool miss
    t = body["sandbox"]["timings"]
    assert st == 201 and t["path"] == "cold" and t["cold_reason"] == "no_warm_vm", t
    c.plan_warm()
    wait_warm(2)
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g"})
    t = body["sandbox"]["timings"]
    assert st == 201 and t["path"] == "warm" and "cold_reason" not in t and t["agent_claim_ms"] >= 0, t


def test_the_heal_pass_keeps_a_restored_allocation_of_a_vm_being_claimed(stack, monkeypatch):
    c, fp = stack["conductor"], stack["fp"]
    call(stack["app"], "POST", "/v1/templates", {"name": "g", "engine": "fake", "local_path": str(stack["tdir"]),
                                                 "visibility": "public"}, roles="admin,member,reader")
    c.plan_warm()
    wait_warm(2)
    ctx = context.get_admin_context()
    sid = db.sandbox_list(ctx, statuses=["warm"], include_warm=True)[0]["id"]
    del fp.allocs[sid]                                         # lost (an audit)
    real_put = c.placement.put_allocations

    def put_then_claimed(consumer, *a, **kw):
        r = real_put(consumer, *a, **kw)
        if consumer == sid:                                    # a create claims it right after the restore
            db.sandbox_update(ctx, sid, {"status": "claiming"})
        return r

    monkeypatch.setattr(c.placement, "put_allocations", put_then_claimed)
    assert c.reconcile()["allocations_restored"] >= 1
    assert sid in fp.allocs


def test_the_lease_holder_kicks_itself_and_the_others_fan_out_once_a_second(stack, monkeypatch):
    # every claim and delete sent a fanout kick, even from the conductor that plans: about 2.5 a second in the
    # 2025.1 soak, kept by RabbitMQ in the stream fanout queue (RUNLOG 2026-11-07 14:08)
    from sandredu.common import rpc
    from sandredu.conductor import rpcapi as crpc

    c = stack["conductor"]
    sent = []
    monkeypatch.setattr(rpc, "TRANSPORT", object())
    monkeypatch.setattr(crpc.ConductorAPI, "kick_warm_plan", lambda self, ctx: sent.append(time.monotonic()))
    monkeypatch.setattr(c, "KICK_FANOUT_GAP_S", 0.3)
    ctx = context.get_admin_context()
    c._leading_plan = True
    for _ in range(5):
        c._kick_all(ctx)
    assert sent == [] and c._plan_kick.is_set()               # the lease holder only wakes itself
    c._leading_plan = False
    for _ in range(5):
        c._kick_all(ctx)
    assert len(sent) == 1                                       # one at once
    time.sleep(0.6)
    assert len(sent) == 2 and sent[1] - sent[0] >= 0.25        # the rest in one send when the gap ends


def test_the_sandbox_host_cache_is_bounded():
    # filled on every create, emptied only by a delete through the same API process: with several uWSGI processes
    # and for expired sandboxes its entries stayed for good
    from sandredu.api.app import _BoundedCache

    c = _BoundedCache(3)
    for i in range(5):
        c[f"s{i}"] = ("h", "p")
    assert len(c) == 3 and c.get("s0") is None and c.get("s4") == ("h", "p")
    c["s2"] = ("h2", "p")                                     # a write makes it the newest
    c["s5"] = ("h", "p")
    assert c.get("s2") == ("h2", "p") and c.get("s3") is None and c.pop("s5") == ("h", "p") and len(c) == 2


def test_a_failed_claims_delete_that_fails_does_not_end_the_create(stack, monkeypatch):
    # third review of 2026-11-07: the synchronous delete after a failed claim was not wrapped, so a conductor that
    # timed out turned the create into a 504
    import oslo_messaging as messaging

    app, c = stack["app"], stack["conductor"]
    call(app, "POST", "/v1/templates", {"name": "g", "engine": "fake", "local_path": str(stack["tdir"]),
                                        "visibility": "public"}, roles="admin,member,reader")
    c.plan_warm()
    wait_warm(2)
    monkeypatch.setattr(app.agent, "claim", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("guest gone")))

    def delete_times_out(ctx, sid):
        raise messaging.MessagingTimeout("the conductor did not answer in time")

    monkeypatch.setattr(app.conductor, "delete_sandbox", delete_times_out)
    # the delete runs after the answer now (speed analysis of 2026-11-20): the real background, which logs its error
    monkeypatch.setattr(app, "_after_answer", api_app.API._after_answer.__get__(app))
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g"})
    app.drain()
    assert st == 201, (st, body)


def test_an_agent_that_times_out_a_claim_is_cleaned_up_off_the_create_path(stack, monkeypatch):
    # the conductor's delete would wait on the same unresponsive agent: in the background, as for a silent host
    import oslo_messaging as messaging

    app, c = stack["app"], stack["conductor"]
    call(app, "POST", "/v1/templates", {"name": "g", "engine": "fake", "local_path": str(stack["tdir"]),
                                        "visibility": "public"}, roles="admin,member,reader")
    c.plan_warm()
    wait_warm(2)
    monkeypatch.setattr(app.agent, "claim",
                        lambda *a, **kw: (_ for _ in ()).throw(messaging.MessagingTimeout("agent busy")))
    later = []
    monkeypatch.setattr(app, "_after_answer", lambda fn, *args, **kw: later.append((fn, args)))
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g"})
    assert st == 201 and [fn.__name__ for fn, _ in later][:1] == ["delete_sandbox"], (st, later)


def test_placement_down_during_a_disk_growth_answers_503_and_keeps_the_warm_vm(stack, monkeypatch):
    # third review: a Placement timeout here was taken for "does not fit": the VM went back and the cold path waited
    # for Placement again before its 503
    from keystoneauth1 import exceptions as ks_exc

    app, c, fp = stack["app"], stack["conductor"], stack["fp"]
    call(app, "POST", "/v1/templates", {"name": "g", "engine": "fake", "local_path": str(stack["tdir"]),
                                        "visibility": "public"}, roles="admin,member,reader")
    c.plan_warm()
    wait_warm(2)
    real = fp.request
    cold = []
    monkeypatch.setattr(c, "create_sandbox", lambda ctx, req: cold.append(req) or None)

    def down(url, method, json=None, headers=None, raise_exc=False):
        if url.startswith("/allocations/"):
            raise ks_exc.ConnectTimeout("read timed out")
        return real(url, method, json=json, headers=headers, raise_exc=raise_exc)

    monkeypatch.setattr(fp, "request", down)
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "disk_gb": 8})
    assert st == 503 and body["errors"][0]["title"] == "Service Unavailable" and not cold, (st, body)
    assert len(db.sandbox_list(context.get_admin_context(), statuses=["warm"], include_warm=True)) == 2


def test_a_timed_out_disk_growth_does_not_undo_a_later_growth(stack, monkeypatch):
    # seventh review: the take-back read the generation again and retried, so it wrote the old size over whatever
    # was there; here another claim grew the same VM to 16 GB after the API had given it back
    from keystoneauth1 import exceptions as ks_exc

    app, c, fp = stack["app"], stack["conductor"], stack["fp"]
    call(app, "POST", "/v1/templates", {"name": "g", "engine": "fake", "local_path": str(stack["tdir"]),
                                        "visibility": "public"}, roles="admin,member,reader")
    c.plan_warm()
    wait_warm(2)
    real = fp.request
    seen = {}
    monkeypatch.setattr(c, "create_sandbox", lambda ctx, req: None)

    def applied_then_lost_then_grown_again(url, method, json=None, headers=None, raise_exc=False):
        r = real(url, method, json=json, headers=headers, raise_exc=raise_exc)
        grows = method == "PUT" and url.startswith("/allocations/") and any(
            (a.get("resources") or {}).get(pclient.RC_DISK) == 8 for a in (json or {}).get("allocations", {}).values())
        if grows and "consumer" not in seen:
            consumer = url.rsplit("/", 1)[1]
            seen["consumer"] = consumer
            cur = fp.allocs[consumer]
            later = {"allocations": {rp: {"resources": {**res, **({pclient.RC_DISK: 16} if pclient.RC_DISK in res else {})}}
                                     for rp, res in cur["allocations"].items()},
                     "project_id": cur["project"], "user_id": cur["user"], "consumer_generation": cur["gen"],
                     "consumer_type": cur["type"]}
            assert real(url, "PUT", json=later).status_code == 204         # another claim's growth, meanwhile
            raise ks_exc.ConnectTimeout("read timed out")
        return r

    monkeypatch.setattr(fp, "request", applied_then_lost_then_grown_again)
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "disk_gb": 8})
    assert st == 503, (st, body)
    disks = [r.get(pclient.RC_DISK) for r in fp.allocs[seen["consumer"]]["allocations"].values() if pclient.RC_DISK in r]
    assert disks == [16], disks


def _growth_8(json):
    return any((a.get("resources") or {}).get(pclient.RC_DISK) == 8 for a in (json or {}).get("allocations", {}).values())


def test_a_timed_out_disk_growth_that_lands_late_is_refused(stack, monkeypatch):
    # eighth review: the take-back read the old size and wrote nothing, and the write still on its way landed after
    # it: the warm VM booked 8 GB until deleted. The old size is now written at that generation, so it fails.
    from keystoneauth1 import exceptions as ks_exc

    app, c, fp = stack["app"], stack["conductor"], stack["fp"]
    call(app, "POST", "/v1/templates", {"name": "g", "engine": "fake", "local_path": str(stack["tdir"]),
                                        "visibility": "public"}, roles="admin,member,reader")
    c.plan_warm()
    wait_warm(2)
    real = fp.request
    held = {}
    monkeypatch.setattr(c, "create_sandbox", lambda ctx, req: None)

    def held_on_its_way(url, method, json=None, headers=None, raise_exc=False):
        if method == "PUT" and url.startswith("/allocations/") and _growth_8(json) and not held:
            held.update(url=url, json=json)                         # not applied yet
            raise ks_exc.ConnectTimeout("read timed out")
        return real(url, method, json=json, headers=headers, raise_exc=raise_exc)

    monkeypatch.setattr(fp, "request", held_on_its_way)
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "disk_gb": 8})
    assert st == 503, (st, body)
    assert real(held["url"], "PUT", json=held["json"]).status_code == 409    # it arrives now: refused
    consumer = held["url"].rsplit("/", 1)[1]
    assert [r[pclient.RC_DISK] for r in fp.allocs[consumer]["allocations"].values() if pclient.RC_DISK in r] == [4]


def test_a_disk_growth_is_not_taken_back_once_another_claim_holds_the_vm(stack, monkeypatch):
    # the API gives the VM back when its own call times out, and another claim may take it before Placement answers
    import datetime

    from keystoneauth1 import exceptions as ks_exc

    app, c, fp = stack["app"], stack["conductor"], stack["fp"]
    call(app, "POST", "/v1/templates", {"name": "g", "engine": "fake", "local_path": str(stack["tdir"]),
                                        "visibility": "public"}, roles="admin,member,reader")
    c.plan_warm()
    wait_warm(2)
    real = fp.request
    seen = {}
    monkeypatch.setattr(c, "create_sandbox", lambda ctx, req: None)
    ctx = context.get_admin_context()

    def applied_then_taken_by_another_claim(url, method, json=None, headers=None, raise_exc=False):
        r = real(url, method, json=json, headers=headers, raise_exc=raise_exc)
        if method == "PUT" and url.startswith("/allocations/") and _growth_8(json) and not seen:
            seen["consumer"] = url.rsplit("/", 1)[1]
            later = db._now() + datetime.timedelta(seconds=5)
            db.sandbox_update(ctx, seen["consumer"], {"claimed_at": later})   # another claim's
            raise ks_exc.ConnectTimeout("read timed out")
        return r

    monkeypatch.setattr(fp, "request", applied_then_taken_by_another_claim)
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "disk_gb": 8})
    assert st == 503, (st, body)
    disks = [r[pclient.RC_DISK] for r in fp.allocs[seen["consumer"]]["allocations"].values() if pclient.RC_DISK in r]
    assert disks == [8], disks                                   # left to that claim: more booked than used


def test_a_take_back_stops_when_another_claim_takes_the_vm_during_it(stack, monkeypatch):
    # ninth review: the claim was checked once, before Placement's slow reads; another claim could take the VM and
    # grow it in between, and the take-back then wrote the old size over that claim's
    import datetime

    from keystoneauth1 import exceptions as ks_exc

    app, c, fp = stack["app"], stack["conductor"], stack["fp"]
    call(app, "POST", "/v1/templates", {"name": "g", "engine": "fake", "local_path": str(stack["tdir"]),
                                        "visibility": "public"}, roles="admin,member,reader")
    c.plan_warm()
    wait_warm(2)
    real = fp.request
    seen = {}
    monkeypatch.setattr(c, "create_sandbox", lambda ctx, req: None)
    ctx = context.get_admin_context()

    def growth_applied_then_claim_taken_during_the_take_back(url, method, json=None, headers=None, raise_exc=False):
        if method == "PUT" and url.startswith("/allocations/") and _growth_8(json) and not seen:
            seen["consumer"] = url.rsplit("/", 1)[1]
            real(url, method, json=json, headers=headers, raise_exc=raise_exc)       # applied
            raise ks_exc.ConnectTimeout("read timed out")
        if method == "GET" and seen and url == f"/allocations/{seen['consumer']}" and "reread" not in seen:
            seen["reread"] = True                       # the take-back's read: meanwhile another claim took the VM
            db.sandbox_update(ctx, seen["consumer"], {"claimed_at": db._now() + datetime.timedelta(seconds=5)})
        return real(url, method, json=json, headers=headers, raise_exc=raise_exc)

    monkeypatch.setattr(fp, "request", growth_applied_then_claim_taken_during_the_take_back)
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "disk_gb": 8})
    assert st == 503, (st, body)
    disks = [r[pclient.RC_DISK] for r in fp.allocs[seen["consumer"]]["allocations"].values() if pclient.RC_DISK in r]
    assert disks == [8], disks


def test_a_failed_cold_build_is_destroyed_also_when_placement_fails(stack, monkeypatch):
    # seventh review: the Placement delete ran before the destroy thread started, and its failure skipped the
    # destroy; the VM, claimed by then, ran on unbooked until its row expired
    import threading
    import time

    from sandredu.placement import client as pc

    app, c, agent = stack["app"], stack["conductor"], stack["agent"]
    call(app, "POST", "/v1/templates", {"name": "g", "engine": "fake", "local_path": str(stack["tdir"]),
                                        "visibility": "public", "extra": {"warm": 0}}, roles="admin,member,reader")
    destroyed = []
    got = threading.Event()
    monkeypatch.setattr(agent, "build_sandbox",
                        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("the agent's call timed out")))
    monkeypatch.setattr(agent, "destroy", lambda ctx, sid, reason="api": destroyed.append((sid, reason)) or got.set())
    monkeypatch.setattr(c.placement, "delete_allocations",
                        lambda consumer: (_ for _ in ()).throw(pc.PlacementUnavailable("placement down")))
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g"})
    assert st >= 500, (st, body)
    t0 = time.monotonic()
    got.wait(5)
    assert destroyed and destroyed[0][1] == "build failed or timed out", destroyed
    assert time.monotonic() - t0 < 5


def test_a_disk_growth_whose_write_timed_out_answers_503_and_puts_the_old_size_back(stack, monkeypatch):
    # sixth review: the read worked and the write timed out after Placement applied it. The 503 was not covered by a
    # test (the one above fails the read), and the warm VM went back to the warm set booking the larger disk
    from keystoneauth1 import exceptions as ks_exc

    app, c, fp = stack["app"], stack["conductor"], stack["fp"]
    call(app, "POST", "/v1/templates", {"name": "g", "engine": "fake", "local_path": str(stack["tdir"]),
                                        "visibility": "public"}, roles="admin,member,reader")
    c.plan_warm()
    wait_warm(2)
    real = fp.request
    cold, lost = [], []
    monkeypatch.setattr(c, "create_sandbox", lambda ctx, req: cold.append(req) or None)

    def applied_then_lost(url, method, json=None, headers=None, raise_exc=False):
        r = real(url, method, json=json, headers=headers, raise_exc=raise_exc)
        grows = method == "PUT" and url.startswith("/allocations/") and any(
            (a.get("resources") or {}).get(pclient.RC_DISK) == 8 for a in (json or {}).get("allocations", {}).values())
        if grows and not lost:
            lost.append(url)
            raise ks_exc.ConnectTimeout("read timed out")
        return r

    monkeypatch.setattr(fp, "request", applied_then_lost)
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "g", "disk_gb": 8})
    assert lost and st == 503 and body["errors"][0]["title"] == "Service Unavailable" and not cold, (st, body)
    warm = db.sandbox_list(context.get_admin_context(), statuses=["warm"], include_warm=True)
    assert len(warm) == 2 and all(w["disk_gb"] == 4 for w in warm)
    booked = {sid: a["allocations"] for sid, a in fp.allocs.items()}
    assert all(r.get(pclient.RC_DISK) != 8 for alloc in booked.values() for r in alloc.values()), booked


def test_a_stopping_conductor_gives_its_leases_to_the_others_at_once(stack):
    # with three conductors, a restart left no warm planning until the lease expired (review for issue #14)
    from sandredu.conductor.manager import ConductorManager

    c1 = stack["conductor"]
    c2 = ConductorManager(host="ctl2", placement=c1.placement, agent=c1.agent, service_project_id="svc",
                          service_user_id="sandredu")
    assert c1.run_if_leader(c1.plan_warm, 10) is True
    assert c1.run_if_leader(c1.reconcile, 60) is True
    assert c2.run_if_leader(c2.plan_warm, 10) is False
    c1.stop()
    assert c2.run_if_leader(c2.plan_warm, 10) is True         # at once, not after 35 s
    assert c2.run_if_leader(c2.reconcile, 60) is True
    assert db.lease_release(context.get_admin_context(), c2.lease_holder) == 2


def test_a_warm_build_failure_that_reaches_another_conductor_pauses_the_planner(stack, monkeypatch):
    # several conductors: agents cast a warm build's result to any of them, but the pause lives in the planning
    # conductor's memory, which saw about a third of the failures (review for issue #14)
    from sandredu.common import rpc
    from sandredu.conductor import rpcapi as crpc
    from sandredu.conductor.manager import ConductorManager

    app, c1 = stack["app"], stack["conductor"]
    c2 = ConductorManager(host="ctl2", placement=c1.placement, agent=c1.agent, service_project_id="svc",
                          service_user_id="sandredu")
    st, body = call(app, "POST", "/v1/templates", {"name": "node", "engine": "fake", "local_path": str(stack["tdir"]),
                                                   "visibility": "public"}, roles="admin,member,reader")
    assert st == 201, body
    assert c1.run_if_leader(c1.plan_warm, 10) is True        # c1 plans warm VMs
    wait_warm(2)
    ctx = context.get_admin_context()
    sid = db.sandbox_list(ctx, statuses=["warm"], include_warm=True)[0]["id"]
    sent = []
    monkeypatch.setattr(rpc, "TRANSPORT", object())
    monkeypatch.setattr(crpc.ConductorAPI, "warm_outcome",
                        lambda self, ctx, server, key, failed: (sent.append(server), c1.warm_outcome(ctx, key, failed)))
    c2.warm_failed(ctx, sid, "The VM could not boot")
    assert sent == ["ctl"]                                    # to the lease holder's host
    assert [v["failures"] for v in c1.warm_backoff().values()] == [1]    # the planner pauses that target


def test_a_disabled_hosts_warm_vms_are_not_claimed_before_the_trim(stack):
    """On the course cloud (2026-11-14) two creates of two, 1 s after `openstack sandbox host set --disable`, claimed
    the disabled host's warm VMs: warm claims filtered hosts only by their reports, and the warm planning trims a
    disabled host's warm VMs only when it runs. Claims leave them now (at once in the worker that disabled the host,
    within 5 s in the others)."""
    app = stack["app"]
    st, body = call(app, "POST", "/v1/templates", {"name": "node", "engine": "fake", "local_path": str(stack["tdir"]),
                                                    "vcpus": 1, "memory_mb": 512, "visibility": "public"},
                    roles="admin,member,reader")
    assert st == 201, body
    assert stack["conductor"].plan_warm()["created"] == 2
    wait_warm(2)
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "node"})        # the hosts are read and kept now
    assert st == 201 and body["sandbox"]["timings"]["path"] == "warm", body
    assert stack["conductor"].plan_warm()["created"] == 1
    wait_warm(2)
    assert call(app, "PATCH", "/v1/hosts/node1", {"disabled": True}, roles="admin")[0] == 200
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "node"})        # before the warm planning ran
    assert not (st == 201 and body["sandbox"]["timings"]["path"] == "warm"), body
    assert len(db.sandbox_list(context.get_admin_context(), statuses=["warm"], include_warm=True)) == 2

