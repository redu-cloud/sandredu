import subprocess
import sys

from oslo_upgradecheck import upgradecheck

from sandredu.cmd import status
from sandredu.conf import CONF


def test_individual_checks():
    c = status.Checks()
    # the test database is built from the models, not by alembic: no revision recorded
    assert c._check_schema().code == upgradecheck.Code.FAILURE
    CONF.set_override("data_path", "direct", group="api")
    assert c._check_data_path().code == upgradecheck.Code.FAILURE          # direct without a secret
    CONF.set_override("secret", "s3cret-s3cret-s3cret", group="data_path")
    assert c._check_data_path().code == upgradecheck.Code.WARNING          # signed, not encrypted
    CONF.set_override("network_enabled", True, group="agent")
    r = c._check_isolation()
    assert r.code == upgradecheck.Code.WARNING and "security_groups" in r.details
    CONF.set_override("security_groups", ["sandredu-sandboxes"], group="neutron")
    CONF.set_override("auth_strategy", "keystone", group="api")
    assert c._check_isolation().code == upgradecheck.Code.SUCCESS
    assert c._check_hosts().code == upgradecheck.Code.WARNING              # no host registered


def test_cli_after_db_sync(tmp_path):
    conf = tmp_path / "sandredu.conf"
    conf.write_text(f"[database]\nconnection = sqlite:///{tmp_path}/s.db\n")
    run = [sys.executable, "-m", "sandredu.cmd.manage", "--config-file", str(conf), "db", "sync"]
    assert subprocess.run(run, capture_output=True, text=True).returncode == 0
    r = subprocess.run([sys.executable, "-m", "sandredu.cmd.status", "--config-file", str(conf), "upgrade", "check"],
                       capture_output=True, text=True)
    assert r.returncode == 1, (r.stdout, r.stderr[-1500:])                 # warnings: no hosts yet
    assert "Database schema" in r.stdout and "schema at 0017_sandbox_warm_networks" in r.stdout, r.stdout


def test_agent_key_check_and_the_manage_command():
    # issue #11: an agent should hold its own key, not the shared secret
    from sandredu.common.datapath import derive_host_key

    c = status.Checks()
    assert c._check_agent_key().code == upgradecheck.Code.SUCCESS            # no data path on this host
    CONF.set_override("data_path_port", 9071, group="agent")
    try:
        assert c._check_agent_key().code == upgradecheck.Code.FAILURE        # nothing to verify with
        CONF.set_override("secret", "s3cret-master", group="data_path")
        r = c._check_agent_key()
        assert r.code == upgradecheck.Code.WARNING and "sandredu-manage data-path host-key" in r.details
        CONF.set_override("host_key", "k", group="data_path")
        assert c._check_agent_key().code == upgradecheck.Code.SUCCESS
    finally:
        for k in ("secret", "host_key"):
            CONF.clear_override(k, group="data_path")
        CONF.clear_override("data_path_port", group="agent")
    conf = CONF.state_path + "/manage-dp.conf"
    with open(conf, "w") as f:
        f.write("[data_path]\nsecret = s3cret-master\n")
    run = [sys.executable, "-m", "sandredu.cmd.manage", "--config-file", conf, "data-path", "host-key", "node7"]
    out = subprocess.run(run, capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == derive_host_key("s3cret-master", "node7")


def test_vmm_socket_check(tmp_path):
    c = status.Checks()
    CONF.set_override("shim_mode", "process", group="agent")
    CONF.set_override("shim_launcher", "vmm", group="agent")
    CONF.set_override("vmm_socket", str(tmp_path / "vmm.sock"), group="agent")
    try:
        assert c._check_vmm_socket().code == upgradecheck.Code.WARNING
        (tmp_path / "vmm.sock").write_text("")
        assert c._check_vmm_socket().code == upgradecheck.Code.SUCCESS
    finally:
        for k in ("shim_mode", "shim_launcher", "vmm_socket"):
            CONF.clear_override(k, group="agent")


def test_capacity_mode_check():
    # mixed capacity modes need every agent to report its mode (issue #21)
    from sandredu.common import context
    from sandredu.db import api as db

    c = status.Checks()
    ctx = context.get_admin_context()
    assert c._check_capacity_modes().code == upgradecheck.Code.SUCCESS          # no host yet
    db.host_upsert(ctx, "old", {"capacity": {"disk_gb": 20, "slots": 3}})     # an agent from before 0.1.0
    r = c._check_capacity_modes()
    assert r.code == upgradecheck.Code.SUCCESS and "count as shared" in r.details
    db.host_upsert(ctx, "new", {"capacity": {"disk_gb": 20, "slots": 3, "mode": "dedicated"}})
    r = c._check_capacity_modes()
    assert r.code == upgradecheck.Code.WARNING and "old" in r.details and "dedicated, shared" in r.details
    db.host_upsert(ctx, "old", {"capacity": {"disk_gb": 20, "slots": 3, "mode": "shared"}})
    r = c._check_capacity_modes()
    assert r.code == upgradecheck.Code.SUCCESS and "dedicated, shared" in r.details


def test_the_sandbox_network_and_hosts_without_a_provider_are_warned_about():
    """The course cloud's install (2026-11-14): a controller without [neutron] sandbox_network_id gave sandboxes and
    warm VMs no network, and a host in dedicated mode with no memory left made no Placement provider while it still
    reported, so it got no sandboxes and nothing said so outside its agent's log."""
    from sandredu.common import context
    from sandredu.conf import CONF
    from sandredu.db import api as db

    c = status.Checks()
    r = c._check_sandbox_network()
    assert r.code == upgradecheck.Code.WARNING and "sandbox_network_id" in r.details
    CONF.set_override("sandbox_network_id", "net-1", group="neutron")
    assert c._check_sandbox_network().code == upgradecheck.Code.SUCCESS
    ctx = context.get_admin_context()
    db.host_upsert(ctx, "small", {"capacity": {"disk_gb": 20, "slots": 3, "mode": "dedicated"}})
    r = c._check_hosts()
    assert r.code == upgradecheck.Code.WARNING and "no Placement provider" in r.details and "small" in r.details
    db.host_upsert(ctx, "small", {"sandredu_rp_uuid": "0b5c3f00-0000-4000-8000-0000000000aa"})
    assert c._check_hosts().code == upgradecheck.Code.SUCCESS

