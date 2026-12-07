"""By hand, in the test VM (from ~/sandredu-scripts, like the other checks): what the guest allows of a loop device
over a mounted volume and of a swap file on it (the live check's first try at d0df88d: losetup EBUSY, swapon EINVAL).
Prints one JSON line; cleans up."""
import json
import time

import openstack
from sandredu.client import Client

conn = openstack.connect(cloud="kolla-admin")
c, bs = Client(conn.session), conn.block_storage
out = {}
v = bs.create_volume(size=1, name="sandredu-probe-stacked")
sid = None


def run(script):
    r = c.sandbox_exec(sid, ["sh", "-c", script])
    return {"exit": r.get("exit_code"), "out": r.get("stdout", "").strip()[-1500:],
            "err": r.get("stderr", "").strip()[-600:]}


try:
    for _ in range(60):
        if bs.get_volume(v.id).status == "available":
            break
        time.sleep(1)
    sid = c.sandbox_create("ubuntu-node-v2")["id"]
    out["attach"] = c.volume_attach(sid, v.id, mount_path="/scratch")
    out["kernel"] = run("uname -r; getconf PAGESIZE; stat -f -c %T /scratch; grep ' /scratch ' /proc/self/mountinfo")
    out["loop_ro"] = run("losetup -r -f --show /dev/vdc; for b in /sys/block/loop*/loop/backing_file; do "
                         "[ -e $b ] && echo $b $(cat $b); done; losetup -a")
    out["loop_gone"] = run("losetup -D; losetup -a; echo left=$(ls /sys/block/loop*/loop 2>/dev/null | wc -l)")
    out["swap"] = run("f=/scratch/swapfile; dd if=/dev/zero of=$f bs=1M count=16 status=none; chmod 600 $f; "
                      "mkswap $f; swapon $f; echo rc=$?; dmesg | tail -6; cat /proc/swaps")
    out["swap_fallocate"] = run("f=/scratch/swap2; fallocate -l 16M $f; chmod 600 $f; mkswap $f >/dev/null; "
                                "swapon $f; echo rc=$?; dmesg | tail -3; cat /proc/swaps")
    out["swap_tmpfs_img"] = run("sync; swapon --show; free -m | head -3")
finally:
    if sid:
        try:
            out["cleanup_guest"] = run("swapoff -a; losetup -D; echo done")
        except Exception as e:  # noqa: BLE001
            out["cleanup_guest"] = str(e)
        c.sandbox_delete(sid)
    for _ in range(120):
        if bs.get_volume(v.id).status == "available":
            break
        time.sleep(1)
    bs.delete_volume(v.id)
print(json.dumps(out, default=str))
