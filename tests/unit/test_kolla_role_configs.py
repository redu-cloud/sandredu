"""Every mode in the Kolla role's container configurations (templates/sandredu-*.json.j2) must parse in each Kolla
release the role supports, the same way.

Kolla 2026.1's kolla_set_configs creates the "directories" entries and reads a 4-character mode by putting an "o"
after its first character, meant for "0775": "2775" became "2o775", int() raised ValueError and the bootstrap
container stopped (measured by the coordinating session on Kolla-Ansible 22.2.0, reported 2026-11-14; RUNLOG).
2025.1 has no "directories" step (its config_files and permissions modes go through the same conversion), and
2026.2 and master accept 3 or 4 octal digits, or the same after "0o". Code, refs in docs/upstream-refs.md:
kolla@7e07f08 (stable/2026.1):docker/base/set_configs.py:260 and 276-280 (the keys a directory needs), 344-354
(create_directories), 394-396 (the conversion); kolla@f1061fd (stable/2026.2):kolla/docker/base/set_configs.py:452-461.
"""

import json
import pathlib
import re

import jinja2
import pytest

ROLE = pathlib.Path(__file__).resolve().parents[2] / "kolla" / "ansible" / "roles" / "sandredu"
CONFIGS = sorted((ROLE / "templates").glob("sandredu-*.json.j2"))


def _render(path: pathlib.Path, **more) -> dict:
    env = jinja2.Environment(undefined=jinja2.StrictUndefined)
    env.filters["bool"] = lambda v: str(v).lower() in ("true", "yes", "1")
    # every optional entry on, so that each mode is seen
    text = env.from_string(path.read_text()).render(**{
        "container_config_directory": "/var/lib/kolla/config_files", "kolla_copy_ca_into_containers": True,
        "sandredu_enable_tls_backend": True, "sandredu_policy_file": "policy.yaml", "sandredu_cinder_rbd": True,
        "sandredu_ceph_cluster": "ceph", "sandredu_ceph_user": "cinder", "sandredu_template_builds": True, **more})
    return json.loads(text)


def test_the_agent_gets_the_ceph_files_only_for_rbd_volumes():
    # docs/volumes.md, "Ceph RBD": the rbd command reads /etc/ceph/<cluster>.conf and the keyring of the user Cinder's
    # connections name (--id), /etc/ceph/<cluster>.client.<user>.keyring
    agent = ROLE / "templates" / "sandredu-agent.json.j2"
    files = {e["dest"]: e for e in _render(agent)["config_files"]}
    for dest in ("/etc/ceph/ceph.conf", "/etc/ceph/ceph.client.cinder.keyring"):
        assert files[dest]["owner"] == "root" and files[dest]["perm"] == "0600", dest
    assert not [d for d in (e["dest"] for e in _render(agent, sandredu_cinder_rbd=False)["config_files"])
                if d.startswith("/etc/ceph/")]


def _kolla_2026_1(perm: str) -> int:
    if len(perm) == 4 and perm[1] != "o":
        perm = "".join([perm[:1], "o", perm[1:]])
    return int(perm, base=0)


def _kolla_2026_2(perm: str) -> int:
    if re.fullmatch(r"[0-7]{3,4}", perm):
        return int(perm, 8)
    if re.fullmatch(r"0o[0-7]{3,4}", perm):
        return int(perm, 0)
    raise ValueError(f"Invalid permission '{perm}'")


def test_the_five_containers_have_a_configuration():
    assert [p.name for p in CONFIGS] == ["sandredu-agent.json.j2", "sandredu-api.json.j2",
                                         "sandredu-conductor.json.j2", "sandredu-vmm.json.j2",
                                         "sandredu-wsproxy.json.j2"]


def test_the_wsproxy_runs_the_proxy_with_sandredu_conf_and_haproxy_keeps_its_websockets_open():
    import yaml

    assert _render(CONFIGS[-1])["command"] == "sandredu-wsproxy --config-file /etc/sandredu/sandredu.conf"
    role = pathlib.Path(__file__).resolve().parents[2] / "kolla" / "ansible" / "roles" / "sandredu"
    svc = yaml.safe_load((role / "defaults" / "main.yml").read_text())["sandredu_services"]["sandredu-wsproxy"]
    assert svc["enabled"] == "{{ enable_sandredu_wsproxy | bool }}" and svc["group"] == "sandredu-api"
    for name in ("sandredu_wsproxy", "sandredu_wsproxy_external"):
        assert "timeout tunnel {{ haproxy_sandredu_wsproxy_tunnel_timeout }}" in svc["haproxy"][name]["backend_http_extra"]
    assert "Restart sandredu-wsproxy container" in (role / "handlers" / "main.yml").read_text()


@pytest.mark.parametrize("path", CONFIGS, ids=lambda p: p.name)
def test_every_mode_parses_the_same_in_kolla_2026_1_and_2026_2(path):
    config = _render(path)
    seen = 0
    for section in ("config_files", "directories", "permissions"):
        for entry in config.get(section, []):
            if "perm" not in entry:
                continue
            seen += 1
            where = f"{path.name} {section} {entry.get('path') or entry.get('dest')}: {entry['perm']!r}"
            try:
                old, new = _kolla_2026_1(entry["perm"]), _kolla_2026_2(entry["perm"])
            except ValueError as e:
                pytest.fail(f"{where}: {e}")
            assert old == new, where
    assert seen


@pytest.mark.parametrize("path", CONFIGS, ids=lambda p: p.name)
def test_log_directories_have_the_keys_kolla_2026_1_needs_and_stay_setgid(path):
    directories = _render(path).get("directories", [])
    assert directories
    for d in directories:
        assert {"path", "owner", "perm"} <= set(d), d
        if d["path"].startswith("/var/log/"):       # the conductor's template build directory is private (0o700)
            assert _kolla_2026_1(d["perm"]) == 0o2775, d


def test_the_conductor_gets_the_guest_agent_and_a_private_build_directory_only_for_template_builds():
    conductor = ROLE / "templates" / "sandredu-conductor.json.j2"
    on = _render(conductor)
    guest = [e for e in on["config_files"] if e["dest"] == "/var/lib/sandredu/sandredu-guest"]
    assert guest == [{"source": "/var/lib/kolla/config_files/sandredu-guest", "dest": "/var/lib/sandredu/sandredu-guest",
                      "owner": "root", "perm": "0755"}]
    builds = [d for d in on["directories"] if d["path"] == "/var/lib/sandredu/template-builds"]
    assert builds == [{"path": "/var/lib/sandredu/template-builds", "owner": "sandredu:sandredu", "perm": "0o700"}]
    off = _render(conductor, sandredu_template_builds=False)
    assert not [e for e in off["config_files"] if "sandredu-guest" in e["dest"]]
    assert not [d for d in off["directories"] if "template-builds" in d["path"]]


def test_the_wsproxy_gets_a_config_of_its_own_with_the_token_key_and_no_other_secret():
    import yaml

    tasks = yaml.safe_load((ROLE / "tasks" / "config.yml").read_text())
    shared = next(t for t in tasks if t.get("name") == "Copying over sandredu.conf")
    assert "sandredu-wsproxy" in shared["when"]                    # not rendered from the shared template
    own = (ROLE / "templates" / "sandredu-wsproxy.conf.j2").read_text()
    env = jinja2.Environment(undefined=jinja2.StrictUndefined)
    env.filters["bool"] = lambda v: str(v).lower() in ("true", "yes", "1")
    text = env.from_string(own).render(
        sandredu_logging_debug=False, api_interface_address="10.0.0.1", sandredu_wsproxy_listen_port=9072,
        sandredu_wsproxy_public_url="wss://x:9072", sandredu_wsproxy_token_key={"stdout": "ab" * 32},
        sandredu_wsproxy_allow_plain_agents="no", sandredu_enable_tls_backend=True, openstack_cacert="/ca.pem")
    assert "token_key = " + "ab" * 32 in text and "allow_plain_agents = False" in text
    for secret in ("transport_url", "connection", "password", "secret", "memcache"):
        assert secret not in text.replace("token_key", ""), secret
