"""Per-VM cgroup placement in a Kolla container (own cgroup namespace) and under systemd (delegated unit)."""

from sandredu.common import cgroups


def test_in_a_container_namespace():
    assert cgroups.base("0::/\n") == "/"
    assert cgroups.vm_parent("0::/\n") == "sandredu"
    assert cgroups.vm_parent("0::/vmm\n") == "sandredu"          # owner processes after the vmm moved to its leaf


def test_under_systemd_delegation():
    unit = "0::/system.slice/sandredu-vmm.service\n"
    assert cgroups.vm_parent(unit) == "system.slice/sandredu-vmm.service/sandredu"
    leaf = "0::/system.slice/sandredu-vmm.service/vmm\n"
    assert cgroups.base(leaf) == "/system.slice/sandredu-vmm.service"
    assert cgroups.vm_parent(leaf) == "system.slice/sandredu-vmm.service/sandredu"


def test_cgroup_v1_lines_ignored():
    text = "12:memory:/user.slice\n0::/system.slice/x.service\n"
    assert cgroups.own_cgroup(text) == "/system.slice/x.service"
