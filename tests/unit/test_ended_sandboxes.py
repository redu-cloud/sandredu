"""A sandbox whose own owner process ended its VM (a rule's kill, the egress proxy's) is deleted, not kept running in
the database with its vCPUs, memory and slot booked until it expires (measured in the test stack on 2026-11-30: the
row stayed running and the allocation held through a report and a reconcile). The owner process leaves
<sandboxes>/.ended/<id> (Shim._end_itself), the agent hands it to the conductor signed (AgentManager.ended_sandboxes),
and the conductor deletes it as the API's delete does once the owner process says destroyed
(ConductorManager.sandbox_ended). Its event log is archived as at any delete: a listed project's to the long
retention (docs/admin/operator-guide.md, section 8)."""

import datetime as dt
import os
import time
import types
import uuid

from sandredu.agent import manager as agent_manager
from sandredu.common import context, exception
from sandredu.conf import CONF
from sandredu.db import api as db
from sandredu.shim import eventlog
from tests.unit.test_api_flow import call, stack, wait_warm  # noqa: F401  (fixture reused)

MPP = "mpp-shared-project"
KILL = [{"id": "no-miner", "source": "guest", "kind": "proc.exec", "match": {"cmdline": "xmrig"}, "action": "kill"}]


def _template(stack):  # noqa: F811
    st, body = call(stack["app"], "POST", "/v1/templates", {"name": "node", "engine": "fake",
                                                            "local_path": str(stack["tdir"]), "visibility": "public"},
                    roles="admin,member,reader")
    assert st == 201, body
    stack["conductor"].plan_warm()
    wait_warm(2)


def _ended(stack, project, rules=KILL, argv=("xmrig", "--donate-level", "1")):  # noqa: F811
    """A sandbox of `project` whose rule ended it: its id, once its owner process says destroyed and has written its
    request (it says destroyed a moment before it writes the request: review of 8d6b16a)."""
    app, agent = stack["app"], stack["agent"]
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "node", "metadata": {"rules": rules},
                                                   "timeout_s": 86400}, project=project)
    assert st == 201, body
    sid = body["sandbox"]["id"]
    call(app, "POST", f"/v1/sandboxes/{sid}/exec", {"argv": list(argv)}, project=project)
    request = agent.shims.dir / ".ended" / sid
    for _ in range(300):
        if agent.shims.client(sid).call("status")["state"] == "destroyed" and request.exists():
            break
        time.sleep(0.01)
    assert agent.shims.client(sid).call("status")["state"] == "destroyed" and request.exists()
    return sid


class _Asked:
    """A conductor that records the sandboxes it is asked to delete."""

    def __init__(self):
        self.asked = []

    def sandbox_ended(self, ctx, request):
        self.asked.append(request["sandbox_id"])


def _requests(agent, n, first_mtime=1_700_000_000):
    """`n` delete requests of sandboxes with a live owner process as the agent sees one (a control socket)."""
    d = agent.shims.dir / ".ended"
    d.mkdir(exist_ok=True)
    sids = []
    for i in range(n):
        sid = str(uuid.uuid4())
        agent.shims.workdir(sid).mkdir()
        (agent.shims.workdir(sid) / "shim.sock").write_text("")      # stands in for the socket
        (d / sid).write_text("{}")
        os.utime(d / sid, (first_mtime + i, first_mtime + i))         # oldest first
        sids.append(sid)
    return sids


def _clock(monkeypatch, start=1000.0):
    """The agent module's monotonic clock, set by the test."""
    now = [start]
    monkeypatch.setattr(agent_manager, "time", types.SimpleNamespace(**{**vars(time), "monotonic": lambda: now[0]}))
    return now


def test_a_sandbox_its_rule_ended_is_deleted_and_unbooked_at_the_next_report(stack):  # noqa: F811
    app, agent, fp = stack["app"], stack["agent"], stack["fp"]
    _template(stack)
    sid = _ended(stack, "p1")
    ctx = context.get_admin_context()
    assert db.sandbox_get(ctx, sid)["status"] == "running" and fp.allocs.get(sid)     # until the agent's next report
    assert (agent.shims.dir / ".ended" / sid).exists()
    agent.report()
    agent.drain()
    assert db.sandbox_get(ctx, sid, include_deleted=True)["status"] == "deleted"
    assert fp.allocs.get(sid) is None                          # its vCPUs, memory and slot unbooked
    assert call(app, "GET", f"/v1/sandboxes/{sid}")[0] == 404
    assert not (agent.shims.dir / ".ended" / sid).exists()     # the delete took its request away
    p = eventlog.find_archive(agent.shims.dir, sid)            # an unlisted project's log: the short archive
    assert p.parent.parent.name == "archive"
    kinds = [r["kind"] for r in eventlog.iter_records(str(p))]
    assert "rule.match" in kinds and kinds[-1] == "vm.destroyed"
    st, r = call(app, "GET", f"/v1/sandboxes/{sid}/events")
    assert st == 200 and r["events"][-1]["data"]["reason"] == "rule no-miner"
    assert agent.ended_sandboxes(ctx) == []


def test_a_listed_sandbox_its_rule_ended_has_its_log_in_archive_long_at_once(stack):  # noqa: F811
    agent = stack["agent"]
    CONF.set_override("long_retention_projects", [MPP], group="agent")
    _template(stack)
    sid = _ended(stack, MPP)
    agent.report()
    agent.drain()
    p = eventlog.find_archive(agent.shims.dir, sid)
    assert p == agent.shims.dir / "archive-long" / p.parent.name / f"{sid}.events.jsonl"
    st, r = call(stack["app"], "GET", f"/v1/sandboxes/{sid}/events", project=MPP)
    assert st == 200 and r["events"][-1]["kind"] == "vm.destroyed"


def test_an_exec_its_rule_kills_deletes_the_sandbox_too(stack):  # noqa: F811
    # the API paths' kills (exec, terminal and SSH opens) end the VM inside the call, which answers 403
    rules = [{"id": "no-rm", "source": "api", "kind": "exec.request", "match": {"cmdline": "^rm "}, "action": "kill"}]
    app, agent = stack["app"], stack["agent"]
    _template(stack)
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "node", "metadata": {"rules": rules}})
    sid = body["sandbox"]["id"]
    st, r = call(app, "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["rm", "-rf", "/x"]})
    assert st == 403 and r["errors"][0]["code"] == "denied"
    agent.report()
    agent.drain()
    assert db.sandbox_get(context.get_admin_context(), sid, include_deleted=True)["status"] == "deleted"
    assert stack["fp"].allocs.get(sid) is None


def test_the_conductor_deletes_only_what_its_owner_process_says_ended(stack):  # noqa: F811
    conductor, agent, app = stack["conductor"], stack["agent"], stack["app"]
    admin = context.get_admin_context()
    _template(stack)
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "node", "metadata": {"rules": KILL}})
    sid = body["sandbox"]["id"]
    ask = {"name": "node1", "sandbox_id": sid, "kind": "sandbox_ended"}
    assert conductor.sandbox_ended(admin, dict(ask)) == "skipped"               # running: its owner process says so
    assert conductor.sandbox_ended(admin, {**ask, "kind": "traffic_wake"}) == "dropped"
    assert conductor.sandbox_ended(admin, {**ask, "name": "node2"}) == "skipped"  # not that host's
    assert conductor.sandbox_ended(admin, {**ask, "sandbox_id": "nope"}) == "gone"
    assert conductor.sandbox_ended(admin, {**ask, "sandbox_id": 7}) == "dropped"
    assert db.sandbox_get(admin, sid)["status"] == "running"
    call(app, "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["xmrig"]})        # its rule ends it
    for _ in range(300):
        if agent.shims.client(sid).call("status")["state"] == "destroyed":
            break
        time.sleep(0.01)
    assert conductor.sandbox_ended(admin, dict(ask)) == "deleted"
    assert conductor.sandbox_ended(admin, dict(ask)) == "gone"                  # asked again: nothing left


def test_a_signed_request_is_needed_where_hosts_sign(stack):  # noqa: F811
    from sandredu.common.datapath import derive_host_key, report_signature

    conductor = stack["conductor"]
    admin = context.get_admin_context()
    _template(stack)
    sid = _ended(stack, "p1")
    CONF.set_override("secret", "s3cret", group="data_path")
    ask = {"name": "node1", "sandbox_id": sid, "kind": "sandbox_ended"}
    assert conductor.sandbox_ended(admin, dict(ask)) == "dropped"               # unsigned
    signed = {**ask, "signed_at": time.time()}
    signed["sig"] = report_signature(derive_host_key("s3cret", "node2"), signed)
    assert conductor.sandbox_ended(admin, signed) == "dropped"                  # signed by another host's key
    signed["sig"] = report_signature(derive_host_key("s3cret", "node1"), {k: v for k, v in signed.items()
                                                                          if k != "sig"})
    assert conductor.sandbox_ended(admin, signed) == "deleted"


def test_a_request_whose_owner_process_is_gone_is_removed(stack):  # noqa: F811
    agent = stack["agent"]
    d = agent.shims.dir / ".ended"
    d.mkdir()
    gone = "6f1c2b9e-0000-4000-8000-000000000001"
    (d / gone).write_text("{}")
    (d / f".{gone}.tmp").write_text("{}")                     # one being written: left alone
    asked = agent.ended_sandboxes(context.get_admin_context())
    assert asked == [] and sorted(p.name for p in d.iterdir()) == [f".{gone}.tmp"]


def test_an_expired_listed_sandbox_is_deleted_with_its_log_in_archive_long(stack):  # noqa: F811
    # what expiry already did, checked for the long retention: the reconciler's delete moves the log
    agent = stack["agent"]
    CONF.set_override("long_retention_projects", [MPP], group="agent")
    _template(stack)
    st, body = call(stack["app"], "POST", "/v1/sandboxes", {"template": "node"}, project=MPP)
    sid = body["sandbox"]["id"]
    ctx = context.get_admin_context()
    db.sandbox_update(ctx, sid, {"expires_at": db._now() - dt.timedelta(seconds=1)})
    assert stack["conductor"].reconcile()["expired"] == 1
    assert db.sandbox_get(ctx, sid, include_deleted=True)["status"] == "deleted"
    assert stack["fp"].allocs.get(sid) is None
    p = eventlog.find_archive(agent.shims.dir, sid)
    assert p == agent.shims.dir / "archive-long" / p.parent.name / f"{sid}.events.jsonl"
    try:
        db.sandbox_get(ctx, sid)
        raise AssertionError("an expired sandbox is not live")
    except exception.SandboxNotFound:
        pass


def test_the_hand_offs_are_held_to_a_rate_and_each_asked_again_after_30_s(stack, monkeypatch):  # noqa: F811
    # one rule can end many sandboxes at once, and each hand-off costs this agent a status call and a whole delete
    # (review of 8d6b16a): at most ENDED_RATE a second in bursts of ENDED_BURST, the least recently asked first, then
    # the oldest
    agent = stack["agent"]
    now = _clock(monkeypatch)
    agent._ended_tokens, agent._ended_at = float(agent.ENDED_BURST), now[0]
    agent.conductor = conductor = _Asked()
    sids = _requests(agent, 15)
    admin = context.get_admin_context()
    assert agent.ended_sandboxes(admin) == sids[:10] == conductor.asked
    assert agent.ended_sandboxes(admin) == []                  # no token left
    now[0] += 1.0                                               # two tokens: the next two, oldest first
    assert agent.ended_sandboxes(admin) == sids[10:12]
    now[0] += 10.0
    assert agent.ended_sandboxes(admin) == sids[12:15]         # the first ten wait for their 30 s
    now[0] += 30.0
    assert agent.ended_sandboxes(admin) == sids[:10]           # asked again: their deletes did not come
    assert all((agent.shims.dir / ".ended" / sid).exists() for sid in sids)


def test_leftover_requests_are_removed_without_asking(stack, monkeypatch):  # noqa: F811
    app, agent = stack["app"], stack["agent"]
    _template(stack)
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "node"})
    gone = body["sandbox"]["id"]
    assert call(app, "DELETE", f"/v1/sandboxes/{gone}")[0] == 204
    agent.conductor = conductor = _Asked()
    d = agent.shims.dir / ".ended"
    d.mkdir(exist_ok=True)
    (d / gone).write_text("{}")                                # written after the delete took its request away
    wd = agent.shims.workdir(gone)                             # and its directory the cleanup could not remove, with
    wd.mkdir()                                                 # its socket file: asked about every 30 s for good
    (wd / "shim.sock").write_text("")                          # before (review of 8d6b16a)
    st = wd.stat()
    agent.shims.stuck[gone] = (st.st_ino, st.st_ctime_ns)
    old_tmp, new_tmp = f".{uuid.uuid4()}.tmp", f".{uuid.uuid4()}.tmp"
    for name in (old_tmp, new_tmp, ".notes.tmp"):
        (d / name).write_text("{")
    os.utime(d / old_tmp, (time.time() - 2 * agent.ENDED_TMP_MAX_AGE_S,) * 2)
    os.utime(d / ".notes.tmp", (time.time() - 2 * agent.ENDED_TMP_MAX_AGE_S,) * 2)
    assert agent._nothing_left(gone)
    assert agent.ended_sandboxes(context.get_admin_context()) == [] and conductor.asked == []
    assert sorted(p.name for p in d.iterdir()) == sorted([new_tmp, ".notes.tmp"])   # nothing of sandredu's: left


def test_the_conductor_skips_a_claiming_row_and_fails_when_it_cannot_ask(stack, monkeypatch):  # noqa: F811
    conductor = stack["conductor"]
    admin = context.get_admin_context()
    _template(stack)
    sid = _ended(stack, "p1")
    ask = {"name": "node1", "sandbox_id": sid, "kind": "sandbox_ended"}
    db.sandbox_update(admin, sid, {"status": "claiming"})      # a claim still under way: not the conductor's to end
    assert conductor.sandbox_ended(admin, dict(ask)) == "skipped"
    db.sandbox_update(admin, sid, {"status": "running"})

    def unreachable(*a, **kw):
        raise exception.AgentUnavailable(reason="no answer from node1")

    monkeypatch.setattr(conductor.agent, "action", unreachable)
    assert conductor.sandbox_ended(admin, dict(ask)) == "failed"     # asked again by the agent in 30 s
    assert db.sandbox_get(admin, sid)["status"] == "running"


def _queue(stack, monkeypatch):  # noqa: F811
    """The stack's agent with a full bucket of tokens, its clock set by the test and a conductor that never deletes."""
    agent = stack["agent"]
    now = _clock(monkeypatch)
    agent._ended_tokens, agent._ended_at = float(agent.ENDED_BURST), now[0]
    agent.conductor = _Asked()
    return agent, now


def test_requests_the_conductor_never_resolves_hold_no_newer_one_back(stack, monkeypatch):  # noqa: F811
    # before (e0181a5), oldest first: 30 requests whose delete never comes (10 at a 30 s report interval) took every
    # token at every report, so a newer killed sandbox stayed booked until it expired (review of e0181a5, finding 1)
    agent, now = _queue(stack, monkeypatch)
    admin = context.get_admin_context()
    _requests(agent, 30)
    for _ in range(20):                                         # [agent] report_interval 10 s, and the report's time
        agent.ended_sandboxes(admin)
        now[0] += 10.2
    new = _requests(agent, 1, first_mtime=1_800_000_000)[0]
    assert new in agent.ended_sandboxes(admin)                  # never asked: before every request asked again


def test_a_request_past_the_tokens_keeps_its_retry_time(stack, monkeypatch):  # noqa: F811
    # before: a request the loop did not reach lost its 30 s wait and was asked again at once (finding 2)
    agent, now = _queue(stack, monkeypatch)
    admin = context.get_admin_context()
    y = _requests(agent, 1, first_mtime=1_700_000_100)[0]
    assert agent.ended_sandboxes(admin) == [y]                  # t=1000: y is not asked again before 1030
    older = _requests(agent, 11)                                # never asked, and older than y
    now[0] += 10.0                                              # t=1010: 10 tokens
    assert agent.ended_sandboxes(admin) == older[:10]
    assert agent._ended_next[y] == 1030.0
    now[0] += 1.0                                               # t=1011: 2 tokens
    assert agent.ended_sandboxes(admin) == [older[10]]          # y waits for its 30 s


def test_leftovers_are_removed_whatever_the_tokens_left(stack, monkeypatch):  # noqa: F811
    # before: a leftover the loop did not reach (the tokens ran out first) stayed until it did
    agent, now = _queue(stack, monkeypatch)
    _requests(agent, 30)
    gone = str(uuid.uuid4())                                    # no socket and no connection: its owner is gone
    d = agent.shims.dir / ".ended"
    (d / gone).write_text("{}")
    os.utime(d / gone, (1_800_000_000,) * 2)
    agent.ended_sandboxes(context.get_admin_context())         # 10 tokens for 31 requests
    assert not (d / gone).exists()
