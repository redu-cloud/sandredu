"""sandredu-manage commands run in-process: data-path host-key, db purge, template register, host list, disable and
enable. (db sync, db version and events verify run as subprocesses in other tests.)"""

import datetime
import json

import pytest

from sandredu.cmd import manage
from sandredu.common import context
from sandredu.common.datapath import derive_host_key
from sandredu.conf import CONF
from sandredu.db import api as db


@pytest.fixture(autouse=True)
def _in_process(monkeypatch):
    # main() registers oslo.log's command-line options and parses the configuration, as a new process does; here
    # the test fixture has parsed it already, so oslo.config would refuse new command-line options
    monkeypatch.setattr(manage.logging, "register_options", lambda conf: None)
    monkeypatch.setattr(manage.logging, "setup", lambda conf, name: None)
    monkeypatch.setattr(manage, "CONF", _Reparse(CONF))


class _Reparse:
    """CONF for main(): calling it does not parse again (the fixture's SQLite database stays configured)."""

    def __init__(self, conf):
        self._conf = conf

    def __call__(self, *a, **kw):
        return None

    def __getattr__(self, name):
        return getattr(self._conf, name)


def test_data_path_host_key(capsys):
    CONF.set_override("secret", "s3cret", group="data_path")
    try:
        assert manage.main(["data-path", "host-key", "node1"]) == 0
        assert capsys.readouterr().out.strip() == derive_host_key("s3cret", "node1")
    finally:
        CONF.clear_override("secret", group="data_path")
    assert manage.main(["data-path", "host-key", "node1"]) == 1      # no secret here: says so, prints no key
    assert "not set" in capsys.readouterr().err


def test_db_purge_removes_old_deleted_rows_only(capsys):
    ctx = context.get_admin_context()
    t = db.template_create(ctx, {"name": "t", "project_id": "p", "engine": "fake", "local_path": "/x"})
    old = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None) - datetime.timedelta(days=40)
    now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    for sid, status, deleted_at in (("gone-old", "deleted", old), ("gone-new", "deleted", now),
                                    ("live", "running", None)):
        db.sandbox_create(ctx, {"id": sid, "template_id": t["id"], "engine": "fake", "host": "node1", "vcpus": 1,
                                "memory_mb": 512, "disk_gb": 4, "status": status, "project_id": "p",
                                "created_at": old, "deleted_at": deleted_at})
    assert manage.main(["db", "purge", "--before-days", "30"]) == 0
    assert json.loads(capsys.readouterr().out) == {"sandboxes": 1, "templates": 0}
    assert db.sandbox_get(ctx, "gone-new", include_deleted=True)["status"] == "deleted"   # too recent to purge
    assert db.sandbox_get(ctx, "live")["status"] == "running"
    try:
        db.sandbox_get(ctx, "gone-old", include_deleted=True)
        raise AssertionError("gone-old was not purged")
    except Exception as e:  # noqa: BLE001
        assert type(e).__name__ == "SandboxNotFound", e


def test_template_register(tmp_path, capsys):
    (tmp_path / "template.json").write_text(json.dumps({"boot_args": "console=ttyS0 init=/sbin/x"}))
    assert manage.main(["template", "register", "--name", "node", "--project-id", "p1", "--public",
                        "--engine", "firecracker", "--local-path", str(tmp_path),
                        "--warmup", '[["node", "-v"]]', "--memory-mb", "1024", "--warm", "3"]) == 0
    printed = json.loads(capsys.readouterr().out)
    t = db.template_get(context.get_admin_context(), "node")
    assert printed["id"] == t["id"] and t["visibility"] == "public" and t["memory_mb"] == 1024
    assert t["boot_args"] == "console=ttyS0 init=/sbin/x" and t["warmup"] == [["node", "-v"]]
    assert t["extra"] == {"warm": 3}


def test_host_list_disable_enable(capsys):
    ctx = context.get_admin_context()
    db.host_upsert(ctx, "node1", {"engines": ["firecracker"]})
    assert manage.main(["host", "disable", "node1"]) == 0
    assert "node1 disabled=True" in capsys.readouterr().out
    assert manage.main(["host", "list"]) == 0
    line = capsys.readouterr().out.strip()
    assert line.startswith("node1\tdisabled=True\tengines=firecracker")
    assert manage.main(["host", "enable", "node1"]) == 0
    assert "node1 disabled=False" in capsys.readouterr().out
    assert db.host_get(ctx, "node1")["disabled"] is False
