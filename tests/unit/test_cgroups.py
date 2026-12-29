"""Per-VM cgroup placement in a Kolla container (own cgroup namespace) and under systemd (delegated unit)."""

import pathlib

import pytest

from sandredu.cmd import vmm
from sandredu.common import cgroups

CONTAINER = "/machine.slice/libpod-1.scope/container"


@pytest.fixture()
def tree(tmp_path, monkeypatch):
    """A host's cgroup tree as this process sees it from a container with the host's cgroup namespace."""
    monkeypatch.setenv(cgroups.VMS_ENV, "")
    monkeypatch.setattr(cgroups, "own_cgroup", lambda text=None: CONTAINER)
    for d in (tmp_path, tmp_path / CONTAINER[1:]):
        d.mkdir(parents=True, exist_ok=True)
        (d / "cgroup.controllers").write_text("cpuset cpu io memory pids\n")
        (d / "cgroup.procs").write_text("")
    return tmp_path


def _kernel_makes(d: pathlib.Path, *files: str) -> None:
    d.mkdir()
    for f in files:
        (d / f).write_text("100\n")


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


def test_the_vms_in_a_cgroup_of_their_own_at_the_top_of_the_hosts_tree(tree, monkeypatch):
    from sandredu.engines.firecracker import FirecrackerEngine

    _kernel_makes(tree / "sandredu", "cpu.weight")
    (tree / "sandredu" / "of-a-vm-from-before").mkdir()
    _kernel_makes(tree / "sandredu" / "still-ending", "cgroup.procs")            # its rmdir fails
    said = vmm.own_vms_cgroup("sandredu", root=str(tree))
    assert said.startswith("the VMs run in a cgroup of their own") and cgroups.vm_parent() == "sandredu"
    assert [(tree / d / "cgroup.subtree_control").read_text() for d in ("", "sandredu")] == ["+cpu +memory +pids"] * 2
    assert sorted(d.name for d in (tree / "sandredu").iterdir() if d.is_dir()) == ["still-ending"]
    assert not (tree / CONTAINER[1:] / "vmm").exists()                           # our own cgroup stays as it is
    assert FirecrackerEngine().parent_cgroup == "sandredu"                       # an owner process inherits the variable
    assert cgroups.set_vms_cpu_weight(10, root=tree) == 10 and (tree / "sandredu" / "cpu.weight").read_text() == "10"
    (tree / "sandredu" / "cpu.weight").chmod(0o400)
    assert cgroups.set_vms_cpu_weight(10, root=tree) == 10                       # not written again
    (tree / "sandredu" / "cpu.weight").chmod(0o600)
    real = pathlib.Path.write_text
    monkeypatch.setattr(pathlib.Path, "write_text", lambda self, text: real(self, "7"))
    assert cgroups.set_vms_cpu_weight(20, root=tree) == 7                        # what the kernel says then, not what was asked


@pytest.mark.parametrize("there", [False, True])
def test_a_new_one_gives_way_before_the_agent_says_so(tree, monkeypatch, there):
    from sandredu.conf import CONF
    d, real = tree / "sandredu", pathlib.Path.mkdir

    def kernel(self, *a, **kw):
        new = self == d and not self.is_dir()
        real(self, *a, **kw)
        if new:
            (d / "cpu.weight").write_text("100")
    if there:
        _kernel_makes(d, "cpu.weight")
        (d / "cpu.weight").write_text("25")
    monkeypatch.setattr(pathlib.Path, "mkdir", kernel)
    vmm.own_vms_cgroup("sandredu", root=str(tree))
    assert (d / "cpu.weight").read_text() == ("25" if there else "10")           # one that is there keeps what it was given
    assert cgroups.VMS_WEIGHT == CONF.agent.sandboxes_cpu_weight


def test_a_weight_of_0_leaves_them_only_what_nothing_else_wants(tree, monkeypatch):
    d, real = tree / "sandredu", pathlib.Path.write_text
    _kernel_makes(d, "cpu.weight")
    vmm.own_vms_cgroup("sandredu", root=str(tree))
    assert cgroups.set_vms_cpu_weight(20, root=tree) == 20                       # a kernel from before cpu.idle
    (d / "cpu.idle").write_text("0\n")
    said = []

    def kernel(self, text):
        said.append((self.name, text))
        if self.name == "cpu.weight" and (d / "cpu.idle").read_text().strip() == "1":
            raise OSError(22, "Invalid argument")                                # as Linux answers a weight for an idle group
        if self.name == "cpu.idle":
            real(d / "cpu.weight", "0" if text == "1" else "100")
        real(self, text)
    monkeypatch.setattr(pathlib.Path, "write_text", kernel)
    assert [cgroups.set_vms_cpu_weight(w, root=tree) for w in (20, 0, 0, 10, 10)] == [20, 0, 0, 10, 10]
    assert said == [("cpu.idle", "1"), ("cpu.idle", "0"), ("cpu.weight", "10")]


@pytest.mark.parametrize("why", ["a namespace of its own", "no cpu controller", "no right to write"])
def test_without_that_the_vms_stay_in_our_own_cgroup(tree, monkeypatch, why):
    own = tree / CONTAINER[1:]
    if why == "a namespace of its own":
        monkeypatch.setattr(cgroups, "own_cgroup", lambda text=None: "/")
        own = tree
        _kernel_makes(tree / "sandredu", "cpu.weight")                           # nothing else would tell it
    elif why == "no cpu controller":
        _kernel_makes(tree / "sandredu")
    else:
        (tree / "sandredu").write_text("")                                       # mkdir fails
    said = vmm.own_vms_cgroup("sandredu", root=str(tree))
    assert said.startswith("the VMs share this service's part of the CPU") and "delegated" in said
    assert (own / "vmm").is_dir() and (own / "sandredu").is_dir() and cgroups.VMS_ENV not in __import__("os").environ
    assert cgroups.vm_parent() == str(own.relative_to(tree) / "sandredu")
    assert cgroups.set_vms_cpu_weight(10, root=tree) is None                     # it would only weigh them against the vmm


@pytest.mark.parametrize("args,env,makes", [
    ([], "sandredu", "sandredu"), (["--vms-cgroup", "ours"], None, "ours"), (["--vms-cgroup", "ours"], "sandredu", "ours"),
    ([], None, None), ([], "", None)])
def test_the_service_makes_the_cgroup_it_is_told_of(monkeypatch, tmp_path, args, env, makes):
    # Kolla's role says it in the environment
    from sandredu.common import debug

    class Enough(Exception):
        pass

    def server(*a):
        raise Enough
    made = []
    monkeypatch.setattr(vmm, "own_vms_cgroup", made.append)
    monkeypatch.setattr(vmm, "prepare_cgroups", lambda: made.append(None))
    monkeypatch.setattr(vmm, "VMMServer", server)
    monkeypatch.setattr(debug, "enable_thread_dumps", lambda: None)
    monkeypatch.setattr(debug, "enable_memory_reports", lambda sink: None)
    monkeypatch.delenv("SANDREDU_VMM_VMS_CGROUP", raising=False)
    if env is not None:
        monkeypatch.setenv("SANDREDU_VMM_VMS_CGROUP", env)
    with pytest.raises(Enough):
        vmm.main(["--log-dir", str(tmp_path), *args])
    assert made == [makes]


def test_the_name_is_one_directory(monkeypatch, capsys):
    for bad in ("a/b", "../x", ".", "a b"):
        with pytest.raises(SystemExit):
            vmm.main(["--vms-cgroup", bad])
        assert "--vms-cgroup is one name" in capsys.readouterr().err
