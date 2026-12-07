"""A sandbox's `host`, the internal name of the sandredu host it runs on, for admins only (the context_is_admin rule),
as Nova shows a server's host only under its admin-default extended attributes policy (proposal P29 in
docs/decisions.md). Until 2026-11-14 every reader of the sandbox got it, project readers and members included."""

from sandredu.common import policy
from tests.unit.test_api_flow import call, stack, wait_warm  # noqa: F401  (fixture reused)
from tests.unit.test_elastic import elastic  # noqa: F401  (fixture reused)

ADMIN = "admin,member,reader"


def _two_sandboxes(stack) -> set[str]:  # noqa: F811
    """A warm and a cold sandbox of project p1, made by a member: their ids. Neither answer names the host."""
    app = stack["app"]
    st, body = call(app, "POST", "/v1/templates", {"name": "node", "engine": "fake", "local_path": str(stack["tdir"]),
                                                   "vcpus": 1, "memory_mb": 512, "visibility": "public"}, roles=ADMIN)
    assert st == 201, body
    stack["conductor"].plan_warm()
    wait_warm(2)
    ids = set()
    for want, size in (("warm", {}), ("cold", {"vcpus": 2})):         # another size takes the cold path
        st, body = call(app, "POST", "/v1/sandboxes", {"template": "node", **size})
        assert st == 201 and body["sandbox"]["timings"]["path"] == want, body
        assert "host" not in body["sandbox"], body
        ids.add(body["sandbox"]["id"])
    return ids


def test_readers_and_members_do_not_get_the_host_and_admins_do(stack):  # noqa: F811
    app, ids = stack["app"], _two_sandboxes(stack)
    for roles in ("member,reader", "reader"):
        st, listed = call(app, "GET", "/v1/sandboxes", roles=roles)
        assert st == 200 and {s["id"] for s in listed["sandboxes"]} == ids, listed
        assert not [s for s in listed["sandboxes"] if "host" in s], listed
        for sid in ids:
            st, one = call(app, "GET", f"/v1/sandboxes/{sid}", roles=roles)
            assert st == 200 and "host" not in one["sandbox"], one
    # admins: in a list of their project and of every project, in a show, and in a create's answer
    for path in ("/v1/sandboxes", "/v1/sandboxes?all_projects=1"):
        st, listed = call(app, "GET", path, roles=ADMIN)
        assert st == 200 and {s["id"]: s["host"] for s in listed["sandboxes"]} == dict.fromkeys(ids, "node1"), listed
    for sid in ids:
        st, one = call(app, "GET", f"/v1/sandboxes/{sid}", roles=ADMIN)
        assert st == 200 and one["sandbox"]["host"] == "node1", one
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "node"}, roles=ADMIN)
    assert st == 201 and body["sandbox"]["host"] == "node1", body


def test_a_resize_answers_a_member_without_the_host(elastic):  # noqa: F811
    app = elastic["app"]
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "e"})
    assert st == 201 and "host" not in body["sandbox"], body
    sid = body["sandbox"]["id"]
    st, body = call(app, "POST", f"/v1/sandboxes/{sid}/action", {"action": "resize", "vcpus": 2})
    assert st == 200 and body["sandbox"]["vcpus"] == 2 and "host" not in body["sandbox"], body
    st, body = call(app, "POST", f"/v1/sandboxes/{sid}/action", {"action": "resize", "vcpus": 1}, roles=ADMIN)
    assert st == 200 and body["sandbox"]["host"] == "node1", body


def test_the_admin_check_is_the_context_is_admin_rule_of_policy_yaml(stack, tmp_path):  # noqa: F811
    """An operator who names another role in policy.yaml's context_is_admin moves the field with it: the check is
    the rule, not the role name `admin` compared in code."""
    from sandredu.conf import CONF

    ids = _two_sandboxes(stack)
    sid = sorted(ids)[0]
    rules = tmp_path / "policy.yaml"
    rules.write_text('"context_is_admin": "role:cloud_operator"\n')
    policy.get_enforcer()                                # registers the [oslo_policy] options
    CONF.set_override("policy_file", str(rules), group="oslo_policy")
    policy.reset()
    st, one = call(stack["app"], "GET", f"/v1/sandboxes/{sid}", roles="cloud_operator,member,reader")
    assert st == 200 and one["sandbox"]["host"] == "node1", one
    st, one = call(stack["app"], "GET", f"/v1/sandboxes/{sid}", roles=ADMIN)
    assert st == 200 and "host" not in one["sandbox"], one


def test_a_list_asks_the_rule_once_however_many_sandboxes_it_shows(stack, monkeypatch):  # noqa: F811
    """One check took 65.8 us on the build PC (10,000 calls, 2026-11-14): a list of 1000 sandboxes would spend 66 ms
    asking it for each."""
    ids = _two_sandboxes(stack)
    asked = []
    real = policy.is_admin
    monkeypatch.setattr(policy, "is_admin", lambda ctx: asked.append(1) or real(ctx))
    for roles in ("member,reader", ADMIN):
        asked.clear()
        st, listed = call(stack["app"], "GET", "/v1/sandboxes", roles=roles)
        assert st == 200 and len(listed["sandboxes"]) == len(ids) == 2 and len(asked) == 1, (roles, asked, listed)
