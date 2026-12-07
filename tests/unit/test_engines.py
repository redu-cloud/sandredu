from sandredu.engines import base, load_engine


def test_all_engines_load_and_declare_capabilities():
    caps = {}
    for name in ("firecracker", "cloud-hypervisor", "kernelless"):
        e = load_engine(name)
        assert isinstance(e, base.Engine) and e.name == name
        caps[name] = e.capabilities()
    assert caps["firecracker"].guest == base.GuestKind.LINUX and not caps["firecracker"].gpu
    # the engine configures no GPU or confidential guests and has no snapshot() of a running VM (issue #8)
    assert not caps["cloud-hypervisor"].gpu and not caps["cloud-hypervisor"].fork
    assert caps["cloud-hypervisor"].guest_channel == "vsock"
    assert caps["kernelless"].guest == base.GuestKind.FUNCTION and not caps["kernelless"].network


def test_built_in_engines_load_without_stevedore(monkeypatch):
    # every owner process loads its engine before its socket is bound: a stevedore lookup cost 12 ms each
    import stevedore.driver

    calls = []

    def lookup(namespace, name, **kw):
        calls.append(name)
        raise RuntimeError("no entry points here")

    monkeypatch.setattr(stevedore.driver, "DriverManager", lookup)
    for name in ("firecracker", "cloud-hypervisor", "kernelless"):
        assert load_engine(name).name == name
    assert calls == []


def test_other_engines_load_through_stevedore(monkeypatch):
    import stevedore.driver

    seen = []

    class Lookup:
        def __init__(self, namespace, name, invoke_on_load, invoke_kwds):
            seen.append((namespace, name, invoke_on_load, invoke_kwds))
            self.driver = "a third-party engine"

    monkeypatch.setattr(stevedore.driver, "DriverManager", Lookup)
    assert load_engine("vendor-vmm", socket="/x") == "a third-party engine"
    assert seen == [("sandredu.engines", "vendor-vmm", True, {"socket": "/x"})]


def test_cloud_hypervisor_clone_config_paths_and_landlock(tmp_path):
    import json

    from sandredu.engines import base
    from sandredu.engines.cloud_hypervisor import CloudHypervisorEngine

    built = tmp_path / "snapshots" / "t1"
    (built / "snap").mkdir(parents=True)
    for name in ("rootfs.ext4", "scratch.ext4"):
        (built / name).write_bytes(b"x")
    cfg = {"disks": [{"path": f"{built}/rootfs.ext4"}, {"path": f"{built}/scratch.ext4"}],
           "vsock": {"socket": f"{built}/v.sock"}, "serial": {"file": f"{built}/serial.log"},
           "landlock_enable": True, "landlock_rules": [{"path": str(built), "access": "rw"}]}
    (built / "snap" / "config.json").write_text(json.dumps(cfg))
    (built / "snap" / "state.json").write_text("{}")
    (built / "snap" / "memory-ranges").write_bytes(b"m")
    (built / "snapshot.json").write_text(json.dumps({
        "id": "t1@x", "engine": "cloud-hypervisor", "files": {"snapdir": "snap", "rootfs": "rootfs.ext4",
                                                              "scratch": "scratch.ext4"},
        "host_fingerprint": "x", "vcpus": 1, "memory_mb": 512, "network": False, "meta": {"built_in": str(built)}}))
    snap = base.load_snapshot(built)
    for landlock in (True, False):
        wd = tmp_path / f"sbx-{landlock}"
        rd = CloudHypervisorEngine(landlock=landlock).prepare_workdir(snap, base.VMSpec(sandbox_id="s", workdir=wd))
        out = json.loads((rd / "config.json").read_text())
        assert out["disks"][0]["path"] == f"{wd}/rootfs.ext4" and out["vsock"]["socket"] == f"{wd}/v.sock"
        assert str(built) not in json.dumps(out)        # nothing of the clone points at the template's directory
        assert out["landlock_enable"] is landlock
        assert out["landlock_rules"] == ([{"path": str(wd), "access": "rw"}] if landlock else None)
        assert (rd / "memory-ranges").stat().st_ino == (built / "snap" / "memory-ranges").stat().st_ino  # shared


def test_cloud_hypervisor_landlock_rules_cover_the_tap(tmp_path):
    # CH v54 adds no Landlock rule for net devices; a confined boot must be allowed to read the TAP's sysfs flags
    # and open /dev/net/tun (measured failure before: "Failed to read the TAP flags from sysfs: Permission denied")
    from sandredu.engines.cloud_hypervisor import CloudHypervisorEngine

    rules = CloudHypervisorEngine._landlock_rules(tmp_path, network=True)
    assert {"path": str(tmp_path), "access": "rw"} in rules
    assert {"path": "/dev/net/tun", "access": "rw"} in rules
    assert {"path": "/sys/devices/virtual/net", "access": "r"} in rules
    assert CloudHypervisorEngine._landlock_rules(tmp_path, network=False) == [{"path": str(tmp_path), "access": "rw"}]


def test_vmhandle_to_dict_skips_live_objects(tmp_path):
    import subprocess

    from sandredu.engines import base

    p = subprocess.Popen(["true"])
    p.wait()
    h = base.VMHandle(engine="x", sandbox_id="s", workdir=tmp_path, meta={"_proc": p, "vm_id": "s"})
    d = h.to_dict()
    assert d["meta"] == {"vm_id": "s"} and d["workdir"] == str(tmp_path)
    assert h.meta["_proc"] is p                      # the handle itself is unchanged
