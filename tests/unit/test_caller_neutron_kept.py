"""The caller checks' Neutron adapter is kept per process (api/app.py _caller_neutron, 3 Dec 2026): made on every check
before, each cold check first asked Keystone for a new service token (285 to 405 ms on a live cloud). Pinned here:
- the adapter is made once, and Neutron's endpoint read from the catalog once, for every later check;
- a check with the caller's token sends that token, not the service's (authenticated=False), to the kept endpoint;
- without a token (noauth) the service's own view is asked, through the same kept adapter;
- a concurrent first use makes one adapter."""
import threading
import time

from sandredu.agent import network as agent_network
from sandredu.api import app as api_app
from sandredu.common import context


class _Resp:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body

    def json(self):
        return self._body


class _Session:
    def __init__(self, log):
        self.log = log

    def get(self, url, headers=None, authenticated=None, raise_exc=None):
        self.log.append(("session.get", url, (headers or {}).get("X-Auth-Token"), authenticated))
        return _Resp(200, {"network": {"id": "n1", "project_id": "p1"}})


class _Adapter:
    def __init__(self, log):
        self.log = log
        self.session = _Session(log)

    def get_endpoint(self):
        self.log.append(("get_endpoint",))
        return "http://neutron.test:9696/"

    def get(self, path, raise_exc=None):
        self.log.append(("adapter.get", path))
        return _Resp(200, {"network": {"id": "n1", "project_id": "p1"}})


def _fake_neutron(monkeypatch, made, log, build_s=0.0):
    class FakeNeutron:
        def __init__(self):
            made.append(1)
            time.sleep(build_s)       # a real adapter takes a while to build: concurrent first uses overlap

        @property
        def adapter(self):
            return _Adapter(log)
    monkeypatch.setattr(agent_network, "Neutron", FakeNeutron)


def _ctx(token="caller-token"):
    return context.RequestContext(user_id="u", project_id="p1", roles=["member"], auth_token=token)


def test_one_adapter_and_one_endpoint_read_serve_every_later_check(monkeypatch):
    made, log = [], []
    _fake_neutron(monkeypatch, made, log)
    for _ in range(3):
        assert api_app._neutron_as_caller(_ctx(), "/v2.0/networks/n1", "network") == {"id": "n1", "project_id": "p1"}
    assert made == [1]
    assert [e for e in log if e[0] == "get_endpoint"] == [("get_endpoint",)]
    # the caller's own token, to the kept endpoint, never the service's
    assert [e for e in log if e[0] == "session.get"] == \
        [("session.get", "http://neutron.test:9696/v2.0/networks/n1", "caller-token", False)] * 3


def test_without_a_token_the_service_view_through_the_same_adapter(monkeypatch):
    made, log = [], []
    _fake_neutron(monkeypatch, made, log)
    api_app._neutron_as_caller(_ctx(None), "/v2.0/networks/n1", "network")
    api_app._neutron_as_caller(_ctx(), "/v2.0/networks/n1", "network")
    assert made == [1]
    assert log[0] == ("adapter.get", "/v2.0/networks/n1")


def test_a_refusal_is_none(monkeypatch):
    made, log = [], []
    _fake_neutron(monkeypatch, made, log)
    monkeypatch.setattr(_Session, "get", lambda self, url, headers=None, authenticated=None, raise_exc=None: _Resp(404, {}))
    assert api_app._neutron_as_caller(_ctx(), "/v2.0/networks/n9", "network") is None


def test_a_concurrent_first_use_makes_one_adapter(monkeypatch):
    made, log = [], []
    _fake_neutron(monkeypatch, made, log, build_s=0.05)
    start = threading.Barrier(8)

    def run():
        start.wait()
        api_app._neutron_as_caller(_ctx(), "/v2.0/networks/n1", "network")
    threads = [threading.Thread(target=run) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert made == [1]


class _WriteSession(_Session):
    def request(self, url, method, json=None, headers=None, authenticated=None, raise_exc=None):
        self.log.append(("session.request", method, url, (headers or {}).get("X-Auth-Token"), authenticated))

        class R:
            status_code = 201
            content = b"{}"

            def json(self):
                return {"floatingip": {"id": "f1"}}
        return R()


def test_a_floating_ip_write_shares_the_kept_adapter_and_endpoint(monkeypatch):
    made, log = [], []
    _fake_neutron(monkeypatch, made, log)
    monkeypatch.setattr(_Session, "request", _WriteSession.request, raising=False)
    for _ in range(2):          # the write first: it reads the endpoint once and keeps it itself
        assert api_app._neutron_write_as_caller(_ctx(), "POST", "/v2.0/floatingips", {"floatingip": {}}) == \
            (201, {"floatingip": {"id": "f1"}})
    assert made == [1]
    assert [e for e in log if e[0] == "get_endpoint"] == [("get_endpoint",)]
    assert [e for e in log if e[0] == "session.request"] == \
        [("session.request", "POST", "http://neutron.test:9696/v2.0/floatingips", "caller-token", False)] * 2
    api_app._neutron_as_caller(_ctx(), "/v2.0/networks/n1", "network")     # and the checks share both
    assert made == [1]
    assert [e for e in log if e[0] == "get_endpoint"] == [("get_endpoint",)]


def test_a_volume_read_keeps_its_own_adapter_and_root(monkeypatch):
    from sandredu.agent import volumes as agent_volumes
    made, log = [], []

    class CinderSession:
        def get(self, url, headers=None, authenticated=None, auth=None, raise_exc=None):
            log.append(("get", url, (headers or {}).get("X-Auth-Token"), authenticated, auth))
            return _Resp(200, {"volume": {"id": "v1"}})

    class CinderAdapter:
        session = CinderSession()
        auth = "service-auth"

        def get_endpoint(self):
            log.append(("get_endpoint",))
            return "http://cinder.test:8776/v3/abc/"

    class FakeCinder:
        def __init__(self):
            made.append(1)

        @property
        def adapter(self):
            return CinderAdapter()
    monkeypatch.setattr(agent_volumes, "Cinder", FakeCinder)
    assert api_app._cinder_volume_as_caller(_ctx(), "v1") == {"id": "v1"}
    assert api_app._cinder_volume_as_caller(_ctx(None), "v1") == {"id": "v1"}
    assert made == [1]
    assert [e for e in log if e[0] == "get_endpoint"] == [("get_endpoint",)]
    gets = [e for e in log if e[0] == "get"]
    assert gets == [("get", "http://cinder.test:8776/v3/volumes/v1", "caller-token", False, None),
                    ("get", "http://cinder.test:8776/v3/volumes/v1", None, None, "service-auth")]
