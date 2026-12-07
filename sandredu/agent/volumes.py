"""Cinder volumes for sandboxes, the host's part (docs/volumes.md).

For each volume of a sandbox: an attachment in Cinder (the attachments API, as Nova uses it) with this host's
connector, the host's connection to the volume through os-brick (iSCSI, RBD, ... whatever the volume's driver
answers; RBD mapped by the host kernel's RBD client, a block device), then the owner process puts the device into one
of the VM's volume slots and mounts it in the guest. When the sandbox goes, in the other order: the guest unmounts,
the host disconnects, the attachment is deleted.

Every attachment is written to `<state_path>/volumes/<sandbox id>.json` as soon as Cinder made it, so a cleanup after
an agent restart, and the garbage collection at agent start, still find what to let go.
"""

from __future__ import annotations

import json
import os
import pathlib
import posixpath
import threading
from typing import Any, Optional

from keystoneauth1 import loading as ks_loading
from oslo_log import log as logging

from sandredu.common import exception
from sandredu.conf import CONF

LOG = logging.getLogger(__name__)
# attachments (3.27), complete (3.44), a mode on create (3.54)
CINDER_VERSION = "volume 3.54"
# Ceph RBD (docs/volumes.md, "Ceph RBD"): a VMM takes a block device, so the host maps the image with the kernel's RBD
# client: os-brick's local attach (`rbd map`, as Nova's [workarounds] rbd_volume_local_attach has it do). os-brick's
# default for RBD is a librbd file object, which no VMM can open (os-brick@7.1.1:
# os_brick/initiator/connectors/rbd.py:254-271)
RBD = "rbd"
# where the kernel's RBD client lists its mappings, one directory per /dev/rbd<N> (the kernel's
# Documentation/ABI/testing/sysfs-bus-rbd: pool, name, pool_ns, current_snap)
SYS_RBD = "/sys/bus/rbd/devices"
DEV = "/dev"


def rbd_device(name: Optional[str], sysfs: Optional[str] = None, dev: Optional[str] = None) -> Optional[str]:
    """The block device the kernel's RBD client mapped `pool/image` to (`/dev/rbd<N>`), read from sysfs; None when
    it mapped none. os-brick answers the udev name `/dev/rbd/<pool>/<image>`, which only Ceph's udev rules on the host
    make: a Kolla host has none (os-brick warns of it, bug 1884114; rbd.py:226-237), so the agent finds the device
    itself. Only a mapping of the image itself (no namespace, no snapshot) counts."""
    sysfs, dev = sysfs or SYS_RBD, dev or DEV
    if not name or name.count("/") != 1:
        return None
    pool, image = name.split("/")

    def read(d: pathlib.Path, key: str) -> str:
        try:
            return (d / key).read_text().strip()
        except OSError:
            return ""

    try:
        entries = sorted(pathlib.Path(sysfs).iterdir(), key=lambda p: p.name)
    except OSError:
        return None
    for d in entries:
        if not d.name.isdigit():
            continue
        if read(d, "pool") == pool and read(d, "name") == image and not read(d, "pool_ns") and \
                read(d, "current_snap") in ("", "-"):
            path = os.path.join(dev, f"rbd{d.name}")
            if os.path.exists(path):
                return path
    return None


def old_style(connection_info: Optional[dict[str, Any]]) -> dict[str, Any]:
    """Cinder's attachments API answers connection_info flat (the driver's data with driver_volume_type and the
    attachment's id beside it); os-brick takes the older shape, {"driver_volume_type", "data"}, as Nova rebuilds it
    (nova@stable/2026.2:nova/volume/cinder.py:344-368). Measured: the flat answer failed the first live attach with
    KeyError 'data' (RUNLOG 2026-11-12)."""
    data = dict(connection_info or {})
    data.pop("attachment_id", None)
    return {"driver_volume_type": data.pop("driver_volume_type", None), "data": data}


def normal_mount_path(path: str) -> str:
    """A mount path as the guest's kernel resolves it: `//work`, `/work/` and `/./work` are `/work` (review of
    959dca9: compared as given, `//work` stacked a second volume on `/work`, and `/./proc` passed the check for the
    system's directories)."""
    norm = posixpath.normpath(path)
    return "/" + norm.lstrip("/") if norm.startswith("/") else norm


def mount_paths_meet(a: str, b: str) -> bool:
    """One mount path is the other or under it: two volumes there would stack, and a detach of the lower one would
    take the upper one (or the guest's own mount) with it."""
    a, b = normal_mount_path(a), normal_mount_path(b)
    return a == b or b.startswith(a.rstrip("/") + "/") or a.startswith(b.rstrip("/") + "/")


def setup_os_brick(os_brick) -> None:
    """os-brick's file locks (around iSCSI logins and logouts) take [os_brick] lock_path, which defaults to
    [oslo_concurrency] lock_path only once the service called os_brick.setup(). Without the call os-brick 7.1 warns
    and falls back, and its code marks that fallback for removal (os-brick@7.1.1:
    os_brick/initiator/connectors/base.py:58-64; measured: the warning on every live attach, RUNLOG 2026-11-12). A
    host that sets neither lock path gets `<state_path>/lock`, since os-brick's external locks fail without one."""
    if hasattr(os_brick, "setup"):
        os_brick.setup(CONF)
    if "os_brick" in CONF and not CONF.os_brick.lock_path:
        path = os.path.join(CONF.state_path, "lock")
        os.makedirs(path, mode=0o700, exist_ok=True)
        CONF.set_default("lock_path", path, group="os_brick")


class Cinder:
    """Cinder's attachments API with the agent's service credentials ([cinder], keystoneauth)."""

    def __init__(self, adapter=None):
        self._adapter = adapter

    @property
    def adapter(self):
        if self._adapter is None:
            auth = ks_loading.load_auth_from_conf_options(CONF, "cinder")
            sess = ks_loading.load_session_from_conf_options(CONF, "cinder", auth=auth)
            self._adapter = ks_loading.load_adapter_from_conf_options(CONF, "cinder", session=sess, auth=auth,
                                                                      service_type="block-storage")
        return self._adapter

    def _call(self, method: str, path: str, ok=(200,), **kw) -> Any:
        r = self.adapter.request(path, method, headers={"OpenStack-API-Version": CINDER_VERSION},
                                 raise_exc=False, **kw)
        if r.status_code not in ok:
            raise exception.SandreduException(f"Cinder {method} {path}: {r.status_code} {r.text[:300]}")
        return r.json() if r.content else None

    def attachment_create(self, volume_id: str, instance_uuid: str, connector: dict[str, Any],
                          mode: str = "rw") -> dict[str, Any]:
        """Reserve the volume for the sandbox and export it to this host: the answer carries connection_info."""
        body = {"attachment": {"volume_uuid": volume_id, "instance_uuid": instance_uuid, "connector": connector,
                               "mode": mode}}
        return self._call("POST", "/attachments", json=body)["attachment"]

    def attachment_complete(self, attachment_id: str) -> None:
        """The host uses it now: the volume shows in-use."""
        self._call("POST", f"/attachments/{attachment_id}/action", ok=(200, 202, 204),
                   json={"os-complete": None})

    def attachment_delete(self, attachment_id: str) -> None:
        """Unexport and release; an attachment Cinder no longer has is no error."""
        self._call("DELETE", f"/attachments/{attachment_id}", ok=(200, 202, 204, 404))


class Volumes:
    def __init__(self, host: str, state_dir: pathlib.Path, cinder: Optional[Cinder] = None, brick=None):
        self.host = host
        self.dir = pathlib.Path(state_dir) / "volumes"
        self.cinder = cinder or Cinder()
        self._brick = brick              # os_brick.initiator.connector, loaded on first use
        self._connector: Optional[dict[str, Any]] = None
        self._lock = threading.Lock()

    # -- os-brick ---------------------------------------------------------------------------------------------
    def brick(self):
        if self._brick is None:
            import os_brick
            from os_brick.initiator import connector

            setup_os_brick(os_brick)
            if os.geteuid() == 0:
                # the agent runs as root: os-brick's privileged calls run here instead of in a privsep daemon
                # started through sudo (oslo.privsep PrivContext.set_client_mode)
                import os_brick.privileged

                os_brick.privileged.default.set_client_mode(False)
            self._brick = connector
        return self._brick

    def connector(self) -> dict[str, Any]:
        """This host as Cinder exports to it (initiator name, address, ...), as Nova builds it."""
        if self._connector is None:
            self._connector = self.brick().get_connector_properties("sudo", CONF.cinder.my_ip, False, False,
                                                                    host=self.host)
        return self._connector

    @staticmethod
    def _device_path(rec: dict[str, Any], device: dict[str, Any]) -> str:
        """The block device the VMM is given: os-brick's path; for RBD the /dev/rbd<N> its udev name points at or,
        where the host has no such name (no Ceph udev rules), the one sysfs says the kernel mapped the image to."""
        path = device.get("path")
        ci = rec["connection_info"]
        if ci.get("driver_volume_type") != RBD:
            if not path:
                raise exception.SandreduException(f"os-brick gave no device for volume {rec['volume_id']}")
            return path
        if isinstance(path, str) and os.path.exists(path):
            return os.path.realpath(path)
        found = rbd_device(ci["data"].get("name"))
        if found is None:
            raise exception.SandreduException(
                f"volume {rec['volume_id']}: no block device of the kernel's RBD client for image "
                f"{ci['data'].get('name')} (the agent's image needs ceph-common, the host the rbd module)")
        return found

    def _initiator(self, connection_info: dict[str, Any]):
        return self.brick().InitiatorConnector.factory(connection_info["driver_volume_type"], "sudo",
                                                       use_multipath=False, device_scan_attempts=5)

    # -- records ----------------------------------------------------------------------------------------------
    def _path(self, sandbox_id: str) -> pathlib.Path:
        return self.dir / f"{sandbox_id}.json"

    def records(self, sandbox_id: str) -> list[dict[str, Any]]:
        try:
            return json.loads(self._path(sandbox_id).read_text())
        except (OSError, ValueError):
            return []

    def _save(self, sandbox_id: str, records: list[dict[str, Any]]) -> None:
        """The records are what lets go of attachments after a crash, so they are on disk before they count: the
        file synced, renamed over the old one, the directory synced (fifth review of the volume commits: unsynced,
        a power loss could leave an empty file, and its attachments were never released). 0600 from the start:
        connection_info may hold a target's CHAP secret."""
        self.dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not records:
            self._path(sandbox_id).unlink(missing_ok=True)
            return
        tmp = self._path(sandbox_id).with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            os.fchmod(f.fileno(), 0o600)           # a leftover .tmp from a crash keeps its mode through O_TRUNC
            f.write(json.dumps(records))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self._path(sandbox_id))
        dfd = os.open(self.dir, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)

    # -- attach and release -----------------------------------------------------------------------------------
    def attach(self, sandbox_id: str, volume_id: str, mode: str = "rw",
               extra: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        """Cinder's attachment for this host, then the host's connection: the record has the device's path, and
        `extra` (the slot and the mount path it is for). Its state is `attaching` until complete()."""
        att = self.cinder.attachment_create(volume_id, sandbox_id, self.connector(), mode=mode)
        ci = old_style(att.get("connection_info"))
        if ci.get("driver_volume_type") == RBD:
            # mapped by the host's kernel (a block device for the VMM); recorded, so that the release after an agent
            # restart unmaps it the same way
            ci["data"]["do_local_attach"] = True
        rec: dict[str, Any] = {"volume_id": volume_id, "attachment_id": att["id"], "state": "attaching",
                               **(extra or {}), "connection_info": ci}
        try:
            with self._lock:
                self._save(sandbox_id, self.records(sandbox_id) + [rec])
        except Exception:
            try:
                self.cinder.attachment_delete(att["id"])    # nothing records it, so it goes now (third review)
            except Exception as e:  # noqa: BLE001 - the save's error is the cause raised (fourth review)
                LOG.error("sandbox %s: the attachment %s of volume %s has no record and could not be deleted; "
                          "delete it in Cinder: %s", sandbox_id, att["id"], volume_id, e)
            raise
        try:
            if not rec["connection_info"].get("driver_volume_type"):
                raise exception.SandreduException(f"Cinder gave no connection for volume {volume_id}")
            device = self._initiator(rec["connection_info"]).connect_volume(rec["connection_info"]["data"])
            rec["device_info"] = {k: v for k, v in device.items() if isinstance(v, (str, int, float, bool))}
            path = self._device_path(rec, device)
        except Exception:
            try:
                self.release_one(sandbox_id, rec)
            except Exception as e:  # noqa: BLE001 - the connect's error is the one raised; the record stays
                LOG.warning("sandbox %s: letting go of volume %s after its failed connect failed (the cleanup tries "
                            "again): %s", sandbox_id, volume_id, e)
            raise
        rec["path"] = path
        with self._lock:
            recs = self.records(sandbox_id)
            if not any(r["attachment_id"] == rec["attachment_id"] for r in recs):
                recs.append(rec)        # gone meanwhile: the host is connected now, and the record lets go of it
            self._save(sandbox_id, [rec if r["attachment_id"] == rec["attachment_id"] else r for r in recs])
        return rec

    def complete(self, sandbox_id: str, rec: dict[str, Any]) -> None:
        """Cinder's os-complete (the volume shows in-use), then the record says `attached`."""
        self.cinder.attachment_complete(rec["attachment_id"])
        rec["state"] = "attached"
        try:
            with self._lock:
                recs = self.records(sandbox_id)
                if any(r["attachment_id"] == rec["attachment_id"] for r in recs):
                    self._save(sandbox_id, [{**r, "state": "attached"} if r["attachment_id"] == rec["attachment_id"]
                                            else r for r in recs])
        except OSError as e:
            # the state is what volume_list shows; the record itself is on disk since the attach began, and still
            # lets go of the volume
            LOG.warning("sandbox %s: recording volume %s as attached failed: %s", sandbox_id, rec.get("volume_id"), e)

    @staticmethod
    def public(rec: dict[str, Any]) -> dict[str, Any]:
        """A record as the agent reports it (volume_list): no connection details (they may hold a CHAP secret)."""
        return {"volume_id": rec.get("volume_id"), "attachment_id": rec.get("attachment_id"), "slot": rec.get("slot"),
                "mount_path": rec.get("mount_path"), "state": rec.get("state") or "attached",
                "connected": bool(rec.get("path"))}

    def release_one(self, sandbox_id: str, rec: dict[str, Any]) -> None:
        """Disconnect the host and delete the attachment; the record goes when both did. The disconnect runs also
        for a record without device_info: a connect that failed half way, or an agent that died during or right
        after it, may have logged the host in. os-brick finds the sessions and devices from the connection
        properties; device_info only names the path used, as Nova's iSCSI detach shows, which always passes None
        (nova@stable/2026.2:nova/virt/libvirt/volume/iscsi.py:76-77; os-brick 7.1.1
        os_brick/initiator/connectors/iscsi.py:918-1000)."""
        ci = rec.get("connection_info") or {}
        if ci.get("driver_volume_type"):
            self.brick()            # os-brick that does not load raises here: the cleanup runs again
            try:
                conn = self._initiator(ci)
            except Exception as e:  # noqa: BLE001
                if rec.get("device_info"):
                    raise           # it connected with this protocol before: the cleanup runs again
                # no os-brick connector for its protocol here, so nothing on this host connected with it: the
                # attachment goes (second review of the volume commits: it stayed in Cinder for good)
                LOG.warning("sandbox %s: volume %s has no os-brick connector here (%s); its attachment goes",
                            sandbox_id, rec.get("volume_id"), e)
                conn = None
            if conn is not None:
                # force: every step runs even after one failed (the flush, the device's removal, the logout), and
                # the failures are raised at the end, as Nova's detach gets them (it passes force only:
                # nova@stable/2026.2:nova/virt/libvirt/volume/iscsi.py:76-77). With ignore_errors os-brick only
                # logs them (os-brick 7.1.1 os_brick/initiator/connectors/iscsi.py:1018-1022), and the record and
                # the attachment went with the host still logged in (fourth review). Raised, device_info or not (an
                # agent that died during the connect left none, logged in: third review), the record and the
                # attachment stay, and the cleanup runs again.
                conn.disconnect_volume(ci["data"], rec.get("device_info") or None, force=True)
        self.cinder.attachment_delete(rec["attachment_id"])
        with self._lock:
            self._save(sandbox_id, [r for r in self.records(sandbox_id)
                                    if r["attachment_id"] != rec["attachment_id"]])

    def release(self, sandbox_id: str) -> int:
        """Every volume of a sandbox that is gone (its VM stopped). Raises after trying all of them, so the cleanup
        is recorded as failed and runs again."""
        failed: Optional[Exception] = None
        recs = self.records(sandbox_id)
        for rec in recs:
            try:
                self.release_one(sandbox_id, rec)
            except Exception as e:  # noqa: BLE001 - the others still go; this one is tried again
                LOG.warning("sandbox %s: releasing volume %s failed: %s", sandbox_id, rec.get("volume_id"), e)
                failed = e
        if failed is not None:
            raise failed
        return len(recs)

    def sandbox_ids(self) -> list[str]:
        """The sandboxes that have volume records on this host."""
        return sorted(p.stem for p in self.dir.glob("*.json")) if self.dir.is_dir() else []

    def garbage_collect(self, live: set[str]) -> int:
        """At agent start: the volumes of sandboxes that are gone (their records outlived a crash)."""
        n = 0
        for sid in self.sandbox_ids():
            if sid in live:
                continue
            try:
                n += self.release(sid)
            except Exception as e:  # noqa: BLE001
                LOG.warning("garbage collection: the volumes of sandbox %s stay for now: %s", sid, e)
        return n
