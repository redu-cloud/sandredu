"""The tools of the qemu engine's run without KVM: tools/check_engine_e2e.py's verdict against a fake API, its rules
under the real RuleSet, and scripts/vm-nested.sh's change to a libvirt domain against a fake virsh."""

import importlib.util
import json
import os
import pathlib
import shutil
import subprocess

from sandredu.client import APIError
from sandredu.shim.rules import RuleSet

ROOT = pathlib.Path(__file__).resolve().parents[2]


def _tool():
    spec = importlib.util.spec_from_file_location("check_engine_e2e", ROOT / "tools" / "check_engine_e2e.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FakeAPI:
    def __init__(self, refused_site="000"):
        self.files, self.rules, self.deleted, self.refused_site = {}, None, False, refused_site

    def sandbox_create(self, template, metadata):
        self.rules = metadata["rules"]
        return {"id": "s1", "timings": {"path": "warm"}, "host": "h1"}

    def sandbox_exec(self, sid, argv, timeout_ms=None):
        if argv == ["reboot"]:
            raise APIError(403, "POST", "/v1/sandboxes/s1/exec", {})
        cmd = argv[-1]
        out = ("sandredu-guest\n6.18.56\n QEMU TCG CPU version 2.5+" if cmd.startswith("cat /proc/1/comm")
               else str(len(self.files["/root/e2e/blob.bin"])) if cmd.startswith("stat")
               else "151.101.0.223 pypi.org" if cmd.startswith("getent")
               else "200" if "https://pypi.org/" in cmd
               else self.refused_site if "https://github.com/" in cmd
               else "000")
        return {"exit_code": 0, "stdout": out}

    def file_put(self, sid, path, data):
        self.files[path] = data

    def file_get(self, sid, path):
        return self.files[path]

    def sandbox_events_all(self, sid):                  # a generator, as in sandredu.client
        yield from [{"kind": "egress.connect", "data": {"host": "github.com"}},
                    {"kind": "rule.deny", "data": {"host": "github.com"}},
                    {"kind": "egress.refused", "data": {"reason": "local"}}]

    def sandbox_delete(self, sid):
        self.deleted = True

    def sandbox_get(self, sid):
        raise APIError(404, "GET", "/v1/sandboxes/s1", {})


def _run(monkeypatch, capsys, api):
    tool = _tool()
    monkeypatch.setattr(tool.openstack, "connect", lambda cloud: type("C", (), {"session": None})())
    monkeypatch.setattr(tool, "Client", lambda session: api)
    monkeypatch.setattr("sys.argv", ["check_engine_e2e.py", "--template", "ubuntu-node-qemu"])
    rc = tool.main()
    return rc, json.loads(capsys.readouterr().out)


def test_every_check_passes_and_the_sandbox_is_deleted(monkeypatch, capsys):
    api = FakeAPI()
    rc, out = _run(monkeypatch, capsys, api)
    assert rc == 0 and out["ok"] and api.deleted and out["delete"]["gone"] == 404
    assert out["denied_hosts"] == ["github.com"] and out["refused_reasons"] == ["local"]
    assert out["denied_command"]["status"] == 403 and out["files"]["put_get_equal"]


def test_a_site_the_rule_should_refuse_fails_the_run(monkeypatch, capsys):
    api = FakeAPI(refused_site="200")
    rc, out = _run(monkeypatch, capsys, api)
    assert rc == 1 and not out["ok"] and api.deleted


def test_the_rules_it_sends_allow_only_the_allowed_host(monkeypatch, capsys):
    api = FakeAPI()
    _run(monkeypatch, capsys, api)
    rs = RuleSet(api.rules)
    assert rs.evaluate("net", "egress.connect", {"host": "pypi.org"}).allowed
    for host in ("github.com", "pypi.org.evil.example", "xpypi.org"):
        assert not rs.evaluate("net", "egress.connect", {"host": host}).allowed, host
    assert not rs.evaluate("api", "exec.request", {"cmdline": "reboot"}).allowed


def test_vm_nested_hides_the_flag_and_puts_it_back(tmp_path):
    (tmp_path / "scripts").mkdir()
    shutil.copy(ROOT / "scripts" / "vm-nested.sh", tmp_path / "scripts")
    xml = tmp_path / "domain.xml"
    before = "<domain>\n  <cpu mode='host-passthrough' check='none' migratable='on'/>\n  <clock offset='utc'/>\n</domain>\n"
    xml.write_text(before)
    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "virsh").write_text(f"""#!/bin/sh
for a in "$@"; do last="$a"; done
case " $* " in
  *" dumpxml "*) cat "{xml}" ;;
  *" define "*) cp "$last" "{xml}" ;;
  *" domstate "*) echo "shut off" ;;
esac
""")
    (fake / "virsh").chmod(0o755)
    env = {**os.environ, "PATH": f"{fake}:{os.environ['PATH']}", "NESTED_FLAG": "svm"}

    def run(*args):
        return subprocess.run(["bash", str(tmp_path / "scripts" / "vm-nested.sh"), *args], env=env,
                              capture_output=True, text=True, check=True).stdout

    assert "nested on" in run("status")
    assert "nested off (svm disabled)" in run("off")
    run("off")                                                      # twice: still one feature
    assert xml.read_text().count("<feature policy='disable' name='svm'/>") == 1
    assert "nested on" in run("on")
    assert xml.read_text() == before
    assert list((tmp_path / ".vm").glob("sandredu-aio.domain.*.xml"))  # the XML before each change is kept
