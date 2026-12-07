"""Cinder volumes on Ceph RBD (docs/volumes.md, "Ceph RBD"; production's volumes are RBD). The agent asks os-brick for
its local attach (`rbd map`: the host kernel's RBD client, a block device a VMM can take; its default is a librbd file
object), records that so the release after an agent restart unmaps the same way, and finds the /dev/rbd<N> device in
sysfs where the host has no Ceph udev rules (os-brick's /dev/rbd/<pool>/<image> name is then missing). With fakes: the
kernel, Ceph and os-brick themselves are not run here."""

import json
import os

import pytest

from sandredu.agent import volumes as vol_mod
from sandredu.common import exception

VOL = "0b5c3f00-0000-4000-8000-000000000001"
IMAGE = f"volumes/volume-{VOL}"


class RBDCinder:
    def __init__(self):
        self.calls = []

    def attachment_create(self, volume_id, instance_uuid, connector, mode="rw"):
        self.calls.append(("create", volume_id))
        # what Cinder's RBD driver answers (flat, as the attachments API gives it); no keyring: the host has it
        return {"id": "att-1", "connection_info": {
            "driver_volume_type": "rbd", "name": f"volumes/volume-{volume_id}", "hosts": ["10.0.0.11", "10.0.0.12"],
            "ports": ["6789", "6789"], "cluster_name": "ceph", "auth_enabled": True, "auth_username": "cinder",
            "secret_type": "ceph", "secret_uuid": "5b2a0e1c-0000-4000-8000-0000000000aa", "volume_id": volume_id,
            "discard": True, "keyring": None, "attachment_id": "att-1"}}

    def attachment_complete(self, attachment_id):
        self.calls.append(("complete", attachment_id))

    def attachment_delete(self, attachment_id):
        self.calls.append(("delete", attachment_id))


class RBDBrick:
    """os-brick's RBD connector as it behaves (os-brick@7.1.1 os_brick/initiator/connectors/rbd.py:254-271): with
    do_local_attach a str path, the udev name; without, a librbd file object."""

    def __init__(self, udev_name=None):
        self.calls, self.udev_name = [], udev_name

    def get_connector_properties(self, root_helper, my_ip, multipath, enforce_multipath, host=None):
        return {"host": host, "ip": my_ip, "do_local_attach": False}

    @property
    def InitiatorConnector(self):  # noqa: N802 - os-brick's name
        brick = self

        class Factory:
            @staticmethod
            def factory(protocol, root_helper, **kw):
                class Conn:
                    def connect_volume(self, data):
                        brick.calls.append(("connect", protocol, dict(data)))
                        if not data.get("do_local_attach"):
                            return {"path": object()}            # librbd's RBDVolumeIOWrapper
                        pool, image = data["name"].split("/")
                        return {"path": brick.udev_name or f"/dev/rbd/{pool}/{image}", "type": "block"}

                    def disconnect_volume(self, data, device_info, force=False, ignore_errors=False):
                        brick.calls.append(("disconnect", dict(data), device_info, force))

                return Conn()

        return Factory


@pytest.fixture
def kernel(tmp_path, monkeypatch):
    """A sysfs of the kernel's RBD client and its /dev, in tmp_path: map(n, pool/image, snap, ns) adds a mapping."""
    sysfs, dev = tmp_path / "sys", tmp_path / "dev"
    sysfs.mkdir()
    dev.mkdir()
    monkeypatch.setattr(vol_mod, "SYS_RBD", str(sysfs))
    monkeypatch.setattr(vol_mod, "DEV", str(dev))

    def map_(n, name, snap="-", ns=""):
        d = sysfs / str(n)
        d.mkdir()
        pool, image = name.split("/")
        for k, v in (("pool", pool), ("name", image), ("current_snap", snap), ("pool_ns", ns)):
            (d / k).write_text(v + "\n")
        (dev / f"rbd{n}").write_text("")                         # a block device on a real host
        return str(dev / f"rbd{n}")

    return {"map": map_, "dev": dev, "sysfs": sysfs}


def test_an_rbd_volume_is_mapped_by_the_kernel_and_its_device_found_without_udev(tmp_path, kernel):
    cinder, brick = RBDCinder(), RBDBrick()
    kernel["map"](0, "volumes/volume-other")
    want = kernel["map"](3, IMAGE)
    v = vol_mod.Volumes("node1", tmp_path, cinder=cinder, brick=brick)
    rec = v.attach("sb1", VOL, extra={"slot": 0, "mount_path": "/data"})
    assert brick.calls[0][0] == "connect" and brick.calls[0][1] == "rbd" and brick.calls[0][2]["do_local_attach"]
    assert rec["path"] == want                                    # /dev/rbd/<pool>/<image> is missing here
    on_disk = json.loads((tmp_path / "volumes" / "sb1.json").read_text())
    assert on_disk[0]["connection_info"]["data"]["do_local_attach"] is True and on_disk[0]["path"] == want
    # the release (also after an agent restart: from the record) unmaps through the same local attach
    assert v.release("sb1") == 1
    disc = [c for c in brick.calls if c[0] == "disconnect"]
    assert disc and disc[0][1]["do_local_attach"] is True and disc[0][3] is True
    assert ("delete", "att-1") in cinder.calls and not (tmp_path / "volumes" / "sb1.json").exists()


def test_os_bricks_udev_name_is_followed_to_its_device_where_the_host_has_one(tmp_path, kernel):
    real = kernel["map"](5, IMAGE)
    link = tmp_path / "rbd-udev-name"
    os.symlink(real, link)
    v = vol_mod.Volumes("node1", tmp_path, cinder=RBDCinder(), brick=RBDBrick(udev_name=str(link)))
    assert v.attach("sb1", VOL)["path"] == real


def test_an_rbd_volume_the_kernel_did_not_map_is_let_go_and_says_why(tmp_path, kernel):
    cinder, brick = RBDCinder(), RBDBrick()
    kernel["map"](1, IMAGE, snap="snap-1")                        # a snapshot of it is not the volume
    v = vol_mod.Volumes("node1", tmp_path, cinder=cinder, brick=brick)
    with pytest.raises(exception.SandreduException, match="ceph-common"):
        v.attach("sb1", VOL)
    assert [c[0] for c in brick.calls] == ["connect", "disconnect"]
    assert ("delete", "att-1") in cinder.calls and not list((tmp_path / "volumes").glob("*.json"))


def test_the_device_is_the_image_itself_in_its_pool(kernel):
    assert vol_mod.rbd_device(IMAGE) is None
    kernel["map"](2, IMAGE, ns="tenant-a")                        # another namespace
    kernel["map"](4, f"other/volume-{VOL}")                       # another pool
    kernel["map"](6, IMAGE, snap="s1")                            # a snapshot
    (kernel["sysfs"] / "subsystem").mkdir()                       # not a mapping
    assert vol_mod.rbd_device(IMAGE) is None
    want = kernel["map"](11, IMAGE)
    assert vol_mod.rbd_device(IMAGE) == want
    for bad in (None, "", "volume-x", "a/b/c"):
        assert vol_mod.rbd_device(bad) is None
    os.unlink(want)                                               # mapped, but no device node: not found
    assert vol_mod.rbd_device(IMAGE) is None


def test_iscsi_volumes_are_not_touched_by_the_rbd_path(tmp_path):
    from tests.unit.test_volumes import FakeBrick, FakeCinder

    cinder, brick = FakeCinder(), FakeBrick()
    v = vol_mod.Volumes("node1", tmp_path, cinder=cinder, brick=brick)
    rec = v.attach("sb1", VOL)
    assert rec["path"] == "/dev/sdb" and "do_local_attach" not in rec["connection_info"]["data"]
