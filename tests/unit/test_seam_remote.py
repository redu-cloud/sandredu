"""The remote seam against a fake model service: policy-driven size, remote place and warm targets with fallbacks,
batched observations, signed requests."""

import http.server
import json
import threading
import time

import pytest

from sandredu.common.datapath import HEADER, Verifier
from sandredu.conf import CONF
from sandredu.seam import base
from sandredu.seam.remote import RemoteSeam

SECRET = "model-secret"


class FakeModel(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        self.policy = {"templates": {"node": {"vcpus": 2, "memory_mb": 1024}}}
        self.events = []
        self.slow = False
        self.broken = False
        self.unsigned = 0
        self.verifier = Verifier(SECRET, 60)
        super().__init__(("127.0.0.1", 0), Handler)


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _reply(self, payload, status=200):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _check(self, body):
        if self.server.verifier.verify(self.headers.get(HEADER), self.command, self.path, body) is not None:
            self.server.unsigned += 1

    def do_GET(self):
        self._check(b"")
        self._reply(self.server.policy)

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self._check(body)
        req = json.loads(body)
        if self.server.broken:
            return self._reply({"error": "boom"}, 500)
        if self.server.slow:
            time.sleep(2.0)
        if self.path == "/v1/place":
            names = [c["host"] for c in req["candidates"]]
            return self._reply({"hosts": ["not-a-candidate"] + list(reversed(names)), "reason": "model"})
        if self.path == "/v1/warm-targets":
            t = req["view"]["templates"][0]
            return self._reply({"targets": [
                {"host": "h1", "template_id": t["id"], "vcpus": 1, "memory_mb": 512, "count": 7},
                {"host": "unknown", "template_id": t["id"], "vcpus": 1, "memory_mb": 512, "count": 9}]})
        if self.path == "/v1/events":
            self.server.events.extend(req["events"])
            return self._reply({"ok": True})
        self._reply({}, 404)


@pytest.fixture
def model():
    m = FakeModel()
    threading.Thread(target=m.serve_forever, daemon=True).start()
    yield m
    m.shutdown()
    m.server_close()


def seam_for(model):
    return RemoteSeam(url="http://127.0.0.1:%d" % model.server_address[1], secret=SECRET, start_threads=False)


def req(**kw):
    t = {"id": "t-1", "name": "node", "vcpus": 1, "memory_mb": 512, "engine": "firecracker"}
    return base.SandboxRequest(project_id="p", user_id="u", template=t, **kw)


VIEW = base.CloudView(hosts=[{"name": "h1", "engines": ["firecracker"]}],
                      templates=[{"id": "t-1", "name": "node", "status": "active", "vcpus": 1, "memory_mb": 512}],
                      warm={("h1", "t-1", 1, 512): 1})


def test_size_uses_the_published_policy_never_the_network(model):
    s = seam_for(model)
    assert s.size(req(), VIEW).vcpus == 1                     # no policy yet: default answers
    assert s.refresh_policy()
    model.broken = True
    model.shutdown()                                          # the service is gone: size still answers
    d = s.size(req(), VIEW)
    assert (d.vcpus, d.memory_mb, d.reason) == (2, 1024, "remote policy")
    assert s.size(req(vcpus=4), VIEW).vcpus == 4              # an explicit request wins over the policy


def test_place_orders_only_real_candidates_and_falls_back(model):
    s = seam_for(model)
    cands = [base.HostCandidate(host=h, allocation_request={}, summary={}) for h in ("a", "b", "c")]
    size = base.SizeDecision(vcpus=1, memory_mb=512, disk_gb=4, engine="firecracker")
    assert s.place(req(), size, cands, VIEW).hosts == ["c", "b", "a"]      # "not-a-candidate" ignored
    CONF.set_override("place_timeout_ms", 100, group="seam_remote")
    try:
        model.slow = True
        t = time.perf_counter()
        d = s.place(req(), size, cands, VIEW)
        assert time.perf_counter() - t < 1.0 and d.hosts == ["a", "b", "c"]    # timed out: default ordering
        assert s.stats["place_fallbacks"] == 1
    finally:
        CONF.clear_override("place_timeout_ms", group="seam_remote")


def test_warm_targets_validated_and_fallback(model):
    s = seam_for(model)
    out = s.warm_targets(VIEW)
    assert [(t.host, t.count) for t in out] == [("h1", 7)]                 # unknown host dropped
    model.broken = True
    out = s.warm_targets(VIEW)
    assert [(t.host, t.count) for t in out] == [("h1", CONF.seam.warm_per_template)]


def test_observe_batches_and_signs(model):
    s = seam_for(model)
    for i in range(5):
        s.observe({"kind": "claim", "i": i})
    assert s.flush_events() == 5 and [e["i"] for e in model.events] == [0, 1, 2, 3, 4]
    assert model.unsigned == 0
    assert s.flush_events() == 0
