"""docs/reference/openapi.yaml stays in step with the API: every route is described and nothing else, and the
fields of a sandbox, a template and an exec result are the ones the API returns."""

import pathlib
import re

import yaml

from sandredu.api import app as api_app
from tests.unit.test_api_flow import call, stack, wait_warm  # noqa: F401  (fixture reused)

SPEC = yaml.safe_load((pathlib.Path(__file__).resolve().parents[2] / "docs" / "reference" / "openapi.yaml").read_text())


def _norm(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "{}", path)


def test_every_route_is_described_and_nothing_else():
    api = api_app.API(conductor=object(), agent=object())
    routes = {(_norm(r.routepath), m.lower()) for r in api.mapper.matchlist for m in r.conditions["method"]}
    described = {(_norm(p), m) for p, ops in SPEC["paths"].items() for m in ops
                 if m in ("get", "post", "put", "patch", "delete")}
    assert described == routes, {"missing from the spec": routes - described, "not routes": described - routes}


def test_fields_match_what_the_api_returns(stack):  # noqa: F811
    app = stack["app"]
    st, body = call(app, "POST", "/v1/templates", {"name": "node", "engine": "fake", "local_path": str(stack["tdir"]),
                                                   "vcpus": 1, "memory_mb": 512, "visibility": "public"},
                    roles="admin,member,reader")
    assert st == 201
    schemas = SPEC["components"]["schemas"]
    assert set(body["template"]) == set(schemas["Template"]["properties"])
    stack["conductor"].plan_warm()
    wait_warm(2)
    st, body = call(app, "POST", "/v1/sandboxes", {"template": "node"})
    # fault_details: admins only, when the fault has more than its line (P28; test_fault_details_is_in_the_schema);
    # host: admins only (P29)
    assert st == 201 and set(body["sandbox"]) == set(schemas["Sandbox"]["properties"]) - {"fault_details", "host"}
    sid = body["sandbox"]["id"]
    for roles, not_given in (("member,reader", {"host"}), ("admin,member,reader", set())):
        st, body = call(app, "GET", f"/v1/sandboxes/{sid}", roles=roles)
        assert set(body["sandbox"]) == set(schemas["Sandbox"]["properties"]) - {"timings", "fault_details"} - not_given
    st, body = call(app, "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["echo", "x"]})
    assert st == 200 and set(body) == set(schemas["ExecResult"]["properties"])
    st, body = call(app, "GET", f"/v1/sandboxes/{sid}/events")
    assert set(body["events"][0]) == set(schemas["Event"]["properties"])
    st, body = call(app, "GET", f"/v1/sandboxes/{sid}/usage")
    assert st == 200 and set(body["usage"]) == set(schemas["Usage"]["properties"])
    st, body = call(app, "GET", "/v1/usage")
    assert st == 200 and set(body["usage"][0]) == set(schemas["Usage"]["properties"])
    st, body = call(app, "GET", "/v1/sandboxes/nope")
    assert set(body["errors"][0]) <= set(schemas["Error"]["properties"]["errors"]["items"]["properties"])


def test_fault_details_is_in_the_schema(stack, monkeypatch):  # noqa: F811
    from sandredu.engines.base import EngineError
    from tests.unit.test_faults import _failed_build, over_rpc

    sid = _failed_build(stack, monkeypatch, over_rpc(EngineError("qemu did not start: x")))
    st, body = call(stack["app"], "GET", f"/v1/sandboxes/{sid}", roles="admin,member,reader")
    assert set(body["sandbox"]) == set(SPEC["components"]["schemas"]["Sandbox"]["properties"]) - {"timings"}


def test_every_reference_resolves():
    refs = set()

    def walk(node):
        if isinstance(node, dict):
            if "$ref" in node:
                refs.add(node["$ref"])
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(SPEC)
    for ref in refs:
        node = SPEC
        for part in ref.lstrip("#/").split("/"):
            assert part in node, ref
            node = node[part]
