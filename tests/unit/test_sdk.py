import json

import requests

from sandredu import sdk


def _resp(status, body):
    r = requests.models.Response()
    r.status_code = status
    r._content = json.dumps(body).encode()
    r.headers["Content-Type"] = "application/json"
    return r


class Session:
    def __init__(self):
        self.calls = []

    def post(self, url, json=None, **kw):
        self.calls.append(("POST", url, json))
        return _resp(200, {"exit_code": 0, "stdout": "v26.13.0\n"})

    def get(self, url, params=None, **kw):
        self.calls.append(("GET", url, params))
        return _resp(200, {"events": [{"seq": 1}]})


def test_sandbox_resource_calls_follow_the_rest_api():
    sb = sdk.Sandbox.existing(id="s1")
    s = Session()
    assert sb.execute(s, ["node", "-v"], timeout_ms=None) == {"exit_code": 0, "stdout": "v26.13.0\n"}
    assert s.calls[-1] == ("POST", "sandboxes/s1/exec", {"argv": ["node", "-v"]})
    sb.action(s, "pause")
    assert s.calls[-1] == ("POST", "sandboxes/s1/action", {"action": "pause"})
    assert sb.events(s, since=3) == [{"seq": 1}]
    assert s.calls[-1] == ("GET", "sandboxes/s1/events", {"since": 3, "limit": 1000})


def test_a_sandbox_carries_its_fault_and_an_admin_s_fault_details():
    # fault_details: what the API gives admins beside the one-line fault (P28)
    sb = sdk.Sandbox.existing(id="s1", fault="EngineError: qemu did not start", fault_details="Traceback ...")
    assert (sb.fault, sb.fault_details) == ("EngineError: qemu did not start", "Traceback ...")
    assert sdk.Sandbox.existing(id="s2", fault="x").fault_details is None


def test_service_description_and_resources():
    assert sdk.SandboxService.supported_versions == {"1": sdk.Proxy}
    assert sdk.Sandbox.base_path == "/sandboxes" and sdk.Sandbox.resources_key == "sandboxes"
    assert sdk.Template.base_path == "/templates" and sdk.Template.resource_key == "template"
    for name in ("create_sandbox", "get_sandbox", "delete_sandbox", "sandboxes", "execute", "pause_sandbox",
                 "resume_sandbox", "sandbox_events", "create_template", "templates", "delete_template"):
        assert callable(getattr(sdk.Proxy, name))
