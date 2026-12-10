"""A template's snapshot build gives Firecracker's PUT /snapshot/create as long as a sandbox snapshot gets: 30 s plus a
second for every 100 MiB of the template's memory, never less than the API timeout. The fixed 10 s API timeout failed
both 2 GiB templates (docker, desktop-browser) on a live cloud, 21 Nov 2026: their memory took longer to write there."""
import pathlib

from sandredu.engines import base
from sandredu.engines.firecracker import FirecrackerEngine


class _Api:
    """Firecracker's API as a build uses it; notes the client's timeout at each request."""

    def __init__(self, timeout):
        self.timeout, self.calls = timeout, []

    def put(self, path, body=None):
        self.calls.append((path, self.timeout))
        if path == "/snapshot/create":
            pathlib.Path(body["snapshot_path"]).write_text("state")
            pathlib.Path(body["mem_file_path"]).write_text("mem")

    def patch(self, path, body=None):
        self.calls.append((path, self.timeout))

    def get(self, path):
        return {}


class _Guest:
    def ping(self):
        return {"agent": "test"}

    def exec(self, argv, timeout_ms=None, **kw):
        return {"exit_code": 0, "stdout": b"", "stderr": b""}

    def close(self):
        pass


def _build(tmp_path, monkeypatch, memory_mb):
    for f in ("vmlinux", "rootfs.ext4", "scratch.ext4"):
        (tmp_path / f).write_text("x")
    engine = FirecrackerEngine()
    api = _Api(engine.api_timeout)
    monkeypatch.setattr(engine, "_spawn", lambda *a, **kw: (None, tmp_path / "api.sock"))
    monkeypatch.setattr(engine, "_wait_api", lambda proc, path: api)
    monkeypatch.setattr(engine, "_connect_guest", lambda path, timeout: _Guest())
    monkeypatch.setattr(engine, "_kill", lambda proc: None)
    monkeypatch.setattr(engine, "version", lambda: "1.17.0")
    monkeypatch.setattr(engine, "host_fingerprint", lambda: "fp")
    tpl = base.TemplateArtifacts(name="t", kernel=tmp_path / "vmlinux", rootfs=tmp_path / "rootfs.ext4",
                                 scratch=tmp_path / "scratch.ext4", boot_args="console=ttyS0", vcpus=2,
                                 memory_mb=memory_mb, network=False, extra={})
    engine.build_snapshot(tpl, tmp_path / "snap")
    return engine, api


def test_a_2_gib_template_build_waits_as_long_as_a_sandbox_snapshot(tmp_path, monkeypatch):
    engine, api = _build(tmp_path, monkeypatch, 2048)
    create = [t for p, t in api.calls if p == "/snapshot/create"]
    assert create == [30.0 + 2048 / 100.0], api.calls
    assert create[0] > engine.api_timeout
    # the boot's requests before it keep the API timeout
    assert [t for p, t in api.calls if p == "/machine-config"] == [engine.api_timeout], api.calls


def test_the_build_never_waits_less_than_the_api_timeout(tmp_path, monkeypatch):
    engine, api = _build(tmp_path, monkeypatch, 128)
    create = [t for p, t in api.calls if p == "/snapshot/create"]
    assert create and create[0] >= engine.api_timeout
