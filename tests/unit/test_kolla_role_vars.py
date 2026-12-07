"""Every sandredu_* variable the Kolla role's templates and tasks use comes from somewhere: the role's defaults, the
group variables the installer adds, the passwords snippet, or a result the tasks register or a fact they set. A new
option written into the configuration template without a default would make a deploy fail on an undefined variable."""

import pathlib
import re

import yaml

ROLE = pathlib.Path(__file__).resolve().parents[2] / "kolla" / "ansible" / "roles" / "sandredu"
KOLLA = ROLE.parents[1]


def _names(text: str) -> set[str]:
    return set(re.findall(r"\b(sandredu_[a-z0-9_]+)\b", text))


def test_every_sandredu_variable_the_role_uses_is_defined():
    defined = set(yaml.safe_load((ROLE / "defaults" / "main.yml").read_text()))
    defined |= set(yaml.safe_load((KOLLA / "group_vars" / "sandredu.yml").read_text()))
    defined |= set(yaml.safe_load((KOLLA / "passwords-snippet.yml").read_text()))
    tasks = "\n".join(p.read_text() for p in sorted((ROLE / "tasks").glob("*.yml")))
    defined |= set(re.findall(r"register:\s*(sandredu_[a-z0-9_]+)", tasks))
    for block in re.findall(r"set_fact:\s*\n((?:\s{4,}\S.*\n)+)", tasks):
        defined |= set(re.findall(r"^\s+(sandredu_[a-z0-9_]+):", block, re.M))
    used = set()
    for p in sorted((ROLE / "templates").glob("*")) + sorted((ROLE / "tasks").glob("*.yml")):
        used |= _names(p.read_text())
    # dictionary keys of the role's own service map, not variables
    used -= {"sandredu_api", "sandredu_agent", "sandredu_conductor", "sandredu_vmm"}
    assert sorted(used - defined) == []


def test_the_day_s_opt_in_settings_reach_the_configuration():
    conf = (ROLE / "templates" / "sandredu.conf.j2").read_text()
    for line in ("park_pool_ports = {{ sandredu_park_pool_ports }}", "rename_pool_ports = {{ sandredu_rename_pool_ports }}",
                 "warm_max_per_template = {{ sandredu_warm_max_per_template }}",
                 "capacity_mode = {{ sandredu_capacity_mode }}",
                 "usage_interval_s = {{ sandredu_agent_usage_interval_s }}"):
        assert line in conf, line


def test_the_playbook_configures_the_loadbalancer_before_the_role():
    # without it a deploy with ProxySQL stopped at the database sync and the VIP had no frontend for the API
    # (review for issue #14, 2026-11-12)
    plays = yaml.safe_load((KOLLA / "sandredu.yml").read_text())
    names = [p.get("name") for p in plays]
    lb = names.index("Configure the loadbalancer for sandredu")
    assert lb < names.index("Apply role sandredu")
    assert plays[lb]["hosts"] == ["loadbalancer", "&enable_loadbalancer_True"]
    included = [t["ansible.builtin.include_role"] for t in plays[lb]["tasks"]]
    assert {"name": "sandredu", "tasks_from": "loadbalancer"} in included
    groups = [g for t in plays[names.index("Group hosts based on configuration")]["tasks"] for g in t.get("loop", [])]
    assert any(g.startswith("enable_loadbalancer_") for g in groups)
    assert (ROLE / "tasks" / "loadbalancer.yml").exists()


def test_one_host_name_for_the_configuration_placement_and_the_data_path_key():
    # Nova names the hypervisor after the node name and Kolla the OVN chassis after the FQDN; the short host name
    # differed from both on a host with a domain (review for issue #14)
    tpl = (ROLE / "templates" / "sandredu.conf.j2").read_text()
    assert "ansible_facts.hostname" not in tpl and tpl.count("{{ sandredu_host }}") == 2
    cfg = (ROLE / "tasks" / "config.yml").read_text()
    assert '"{{ sandredu_host }}"' in cfg and "ansible_facts.hostname" not in cfg
    assert yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())["sandredu_host"] == "{{ ansible_facts.nodename }}"
    assert "sandredu_host == (openvswitch_hostname | default(ansible_facts.fqdn))" in (ROLE / "tasks" / "precheck.yml").read_text()


def test_the_qemu_engine_reaches_the_image_the_configuration_and_the_prechecks():
    # the qemu engine runs where there is no KVM: QEMU in the agent's image, a [qemu] section, vhost_vsock loaded,
    # and /dev/kvm required only for engines that need it
    docker = (KOLLA.parent / "docker" / "sandredu" / "sandredu-agent" / "Dockerfile.j2").read_text()
    assert "'qemu-system-x86'" in docker
    tpl = (ROLE / "templates" / "sandredu.conf.j2").read_text()
    assert "[qemu]" in tpl and "accel = {{ sandredu_qemu_accel }}" in tpl
    defaults = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
    assert defaults["sandredu_qemu_accel"] == "tcg"
    pre = (ROLE / "tasks" / "precheck.yml").read_text()
    assert "sandredu_engines | difference(['qemu']) | length > 0" in pre
    cfg = (ROLE / "tasks" / "config.yml").read_text()
    assert "name: vhost_vsock" in cfg and "'qemu' in sandredu_engines" in cfg


def _when_holds(task: dict, **facts) -> bool:
    """Whether every `when` condition of a task holds, evaluated as Ansible would (Jinja expressions, `bool` filter)."""
    import jinja2

    env = jinja2.Environment()
    env.filters["bool"] = lambda v: v if isinstance(v, bool) else str(v).strip().lower() in ("yes", "true", "1", "on")
    conds = task["when"] if isinstance(task["when"], list) else [task["when"]]
    return all(env.compile_expression(c)(**facts) for c in conds)


def test_the_precheck_refuses_ml2_ovs_other_architectures_and_cgroup_v1():
    by = {t["name"]: t for t in yaml.safe_load((ROLE / "tasks" / "precheck.yml").read_text())}
    ovn = by["Checking Neutron uses ML2/OVN for sandredu's sandbox ports"]
    net = {"sandredu_network_enabled": True, "enable_neutron": "yes"}
    assert _when_holds(ovn, neutron_plugin_agent="openvswitch", **net) and ovn["run_once"]
    assert not _when_holds(ovn, neutron_plugin_agent="ovn", **net)
    assert not _when_holds(ovn, neutron_plugin_agent="openvswitch", **{**net, "sandredu_network_enabled": False})
    host = {"inventory_hostname": "h", "groups": {"sandredu-agent": ["h"]}}
    arch = by["Checking sandredu agent hosts are x86_64"]
    assert _when_holds(arch, ansible_facts={"architecture": "aarch64"}, **host)
    assert not _when_holds(arch, ansible_facts={"architecture": "x86_64"}, **host)
    assert by["Checking cgroup v2 on sandredu agent hosts"]["ansible.builtin.stat"]["path"] == \
        "/sys/fs/cgroup/cgroup.controllers"
    cg = by["Fail when per-VM cgroup limits are on without cgroup v2"]
    limits = {"sandredu_use_jailer": True, "sandredu_ch_cgroup_limits": True, "sandredu_qemu_cgroup_limits": True}
    v1 = {"sandredu_cgroup2": {"stat": {"exists": False}}, **host}
    assert _when_holds(cg, sandredu_engines=["firecracker"], **limits, **v1)
    assert _when_holds(cg, sandredu_engines=["qemu"], **limits, **v1)
    assert not _when_holds(cg, sandredu_engines=["qemu"], **{**limits, "sandredu_qemu_cgroup_limits": "false"}, **v1)
    assert not _when_holds(cg, sandredu_engines=["firecracker"], **limits, **{**v1, "sandredu_cgroup2": {
        "stat": {"exists": True}}})
    # every variable these read has a default in the role or comes from Kolla's own group variables
    defaults = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
    for var in ("sandredu_network_enabled", "sandredu_use_jailer", "sandredu_ch_cgroup_limits",
                "sandredu_qemu_cgroup_limits", "sandredu_engines"):
        assert var in defaults, var


def test_the_images_refuse_bases_they_cannot_build_on():
    import jinja2

    docker = KOLLA.parent / "docker" / "sandredu"
    for image, var, bad, good in (("sandredu-base", "base_package_type", "rpm", "deb"),
                                  ("sandredu-agent", "base_arch", "aarch64", "x86_64")):
        text = (docker / image / "Dockerfile.j2").read_text()
        block = re.search(r"\{% if " + var + r" is defined.*?\{% endif %\}", text, re.S).group(0)
        tpl = jinja2.Template(block)
        assert "&& false" in tpl.render(**{var: bad, "base_distro": "rocky"}), image
        assert "&& false" not in tpl.render(**{var: good, "base_distro": "ubuntu"}), image
        assert "&& false" not in tpl.render(), image          # a Kolla without the variable: no guard


def test_the_precheck_refuses_an_empty_sandbox_security_group():
    # without one, the shared network's ports got the service project's default group (sandboxes of different
    # projects reached each other, RUNLOG 2026-11-07)
    by = {t["name"]: t for t in yaml.safe_load((ROLE / "tasks" / "precheck.yml").read_text())}
    sg = by["Checking sandbox ports get an isolating security group"]
    assert sg["run_once"] and _when_holds(sg, sandredu_network_enabled=True, sandredu_sandbox_security_group="")
    assert not _when_holds(sg, sandredu_network_enabled=True, sandredu_sandbox_security_group="sandredu-sandboxes")
    assert not _when_holds(sg, sandredu_network_enabled="false", sandredu_sandbox_security_group="")


def test_volumes_come_with_cinder():
    # Cinder volumes (docs/volumes.md): Firecracker's slots and the agent's Cinder credentials only with Cinder, and
    # the agent sees the host's iSCSI initiator name as nova_compute does
    defaults = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
    assert defaults["sandredu_volume_slots"] == "{{ 2 if enable_cinder | bool else 0 }}"
    assert "{{ 'iscsi_info:/etc/iscsi' if enable_iscsid | bool else '' }}" in defaults["sandredu_agent_default_volumes"]
    tpl = (ROLE / "templates" / "sandredu.conf.j2").read_text()
    assert "volume_slots = {{ sandredu_volume_slots }}" in tpl
    assert "+ (['cinder'] if enable_cinder | bool else [])" in tpl and "my_ip = {{ api_interface_address }}" in tpl


def test_rbd_volumes_get_the_rbd_module_the_rbd_command_and_the_ceph_files():
    # docs/volumes.md, "Ceph RBD": Cinder on Ceph (Kolla's cinder_backend_ceph) turns it on; the files come from the
    # role's own custom config or, as nova-compute has them, nova's; the rbd command is in the agent's image
    defaults = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
    assert defaults["sandredu_cinder_rbd"] == "{{ enable_cinder | bool and cinder_backend_ceph | bool }}"
    assert defaults["sandredu_ceph_user"] == "{{ ceph_cinder_user }}"
    tasks = yaml.safe_load((ROLE / "tasks" / "config.yml").read_text())
    load = next(t for t in tasks if t["name"].startswith("Load and persist the rbd module"))
    assert load["vars"]["modules"] == [{"name": "rbd"}] and "sandredu_cinder_rbd | bool" in load["when"]
    copy = next(t for t in tasks if t["name"].startswith("Copy over the Ceph cluster's configuration"))
    assert copy["with_items"] == ["conf", "client.{{ sandredu_ceph_user }}.keyring"]
    assert copy["vars"]["paths"][0].startswith("{{ node_custom_config }}/sandredu/")
    assert copy["vars"]["paths"][-1] == "{{ node_custom_config }}/nova/{{ file }}"
    assert copy["ansible.builtin.template"]["mode"] == "0660" and "sandredu_cinder_rbd | bool" in copy["when"]
    dockerfile = (KOLLA.parent / "docker" / "sandredu" / "sandredu-agent" / "Dockerfile.j2").read_text()
    assert "'ceph-common'," in dockerfile


def test_the_vmm_has_dimensions_of_its_own():
    # sandredu_vmm holds every sandbox of the host: a memory limit set for the agent must not cap them all
    defaults = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
    services = defaults["sandredu_services"]
    assert services["sandredu-vmm"]["dimensions"] == "{{ sandredu_vmm_dimensions }}"
    assert services["sandredu-agent"]["dimensions"] == "{{ sandredu_agent_dimensions }}"
    assert defaults["sandredu_vmm_dimensions"] == "{{ default_container_dimensions }}"


def test_every_proxysql_rule_names_its_schema():
    """Kolla-Ansible 2025.1's proxysql-config reads `schema` of every rule (2026.x also takes rules with only
    `user`): a user-only rule stopped the three-VM deploy at "Copying over sandredu ProxySQL rules config"
    (RUNLOG 2026-11-13). The rules carry the user too, for 2026.x's per-user routing."""
    shard = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())["sandredu_database_shard"]
    assert shard["rules"] and all("schema" in r and "shard_id" in r for r in shard["rules"]), shard["rules"]
    assert any("user" in r for r in shard["rules"])


def test_the_grouping_play_runs_whatever_tags_are_given():
    # untagged, `--tags loadbalancer` skipped it, no `enable_*_True` group existed, and every later play matched no
    # host (as Kolla's site.yml, the play is tagged always)
    plays = yaml.safe_load((KOLLA / "sandredu.yml").read_text())
    grouping = next(p for p in plays if p.get("name") == "Group hosts based on configuration")
    assert grouping.get("tags") == "always"


def test_haproxy_time_values_are_one_number_and_one_unit():
    # HAProxy 2.8 read the tunnel timeout "4h5m" as 4h with a warning; newer versions refuse it (measured with
    # Ubuntu 24.04's haproxy 2.8.30, RUNLOG 2026-11-27)
    defaults = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
    assert re.fullmatch(r"\d+(us|ms|s|m|h|d)", defaults["haproxy_sandredu_wsproxy_tunnel_timeout"])
    assert defaults["haproxy_sandredu_wsproxy_tunnel_timeout"] == "14700s"     # a little over 4 h, the longest idle


def test_the_builds_deny_list_has_a_variable():
    defaults = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
    assert defaults["sandredu_template_builds_deny_cidrs"] == []
    conf = (ROLE / "templates" / "sandredu.conf.j2").read_text()
    section = conf.split("[template_builds]", 1)[1].split("\n[", 1)[0]      # up to the next section
    assert "deny_cidrs = {{ sandredu_template_builds_deny_cidrs | join(',') }}" in section


def test_genconfig_restarts_nothing():
    # kolla-ansible genconfig (kolla_action config) restarted sandredu_conductor on three hosts and started
    # sandredu_wsproxy on production (27 Nov): three config tasks notified their handlers, which had no guard. The
    # container check restarts what changed on deploy, reconfigure and upgrade, as Kolla's own roles do.
    tasks = yaml.safe_load((ROLE / "tasks" / "config.yml").read_text())
    assert [t.get("name") for t in tasks if "notify" in t] == []
    handlers = yaml.safe_load((ROLE / "handlers" / "main.yml").read_text())
    assert handlers and all('kolla_action != "config"' in (h.get("when") or []) for h in handlers), handlers
    # what the notifies stood for: each file is in its container's config.json, so the check sees it change
    for template, source in (("sandredu-conductor.json.j2", "sandredu-guest"),
                             ("sandredu-api.json.j2", "sandredu-api-uwsgi.ini"),
                             ("sandredu-wsproxy.json.j2", "sandredu.conf")):
        assert "{{ container_config_directory }}/" + source in (ROLE / "templates" / template).read_text(), template


def test_the_wsproxy_health_check_asks_its_http_endpoint():
    # the listen check never passed on production (27 Nov); the proxy answers GET /healthcheck (wsproxy/server.py)
    defaults = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
    assert defaults["sandredu_wsproxy_healthcheck_test"] == [
        "CMD-SHELL", "healthcheck_curl http://{{ api_interface_address | put_address_in_context('url') }}:"
                     "{{ sandredu_wsproxy_listen_port }}/healthcheck"]
    assert "/healthcheck" in (pathlib.Path(__file__).resolve().parents[2] / "sandredu" / "wsproxy" /
                              "server.py").read_text()
