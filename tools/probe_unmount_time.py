"""By hand, in the test VM (from ~/sandredu-scripts, with the old script's core.py next to it as core_old.py): how
long the guest's volume unmount script takes on an idle volume, this tree's VOLUME_UNMOUNT against an older one,
run in turn in one sandbox (mode 0, the volume mounted again before each run), what one scan of the guest's
processes costs (a stat, a grep and a readlink for each; and one stat for all through xargs), and how many processes
are in which mount namespace. Prints one JSON line; cleans up. Usage: probe_unmount_time.py [runs]"""
import importlib.util
import json
import statistics
import sys
import time

import openstack
from sandredu.client import Client
from sandredu.shim import core

spec = importlib.util.spec_from_file_location("core_old", "core_old.py")
old = importlib.util.module_from_spec(spec)
spec.loader.exec_module(old)
runs = int(sys.argv[1]) if len(sys.argv) > 1 else 7
conn = openstack.connect(cloud="kolla-admin")
c, bs = Client(conn.session), conn.block_storage
out = {"runs": runs}
v = bs.create_volume(size=1, name="sandredu-probe-unmount-time")
sid = None
TIMED = ('mountpoint -q /work || mount /dev/vdc /work; t0=$(date +%s%N); sh -c "$1" sandredu-volume vdc 0 '
         '>/dev/null 2>&1; rc=$?; t1=$(date +%s%N); echo "$rc $(( (t1 - t0) / 1000000 ))"')
BATCH = (r't0=$(date +%s%N); for p in /proc/[0-9]*; do printf "%s\n" "$p/cwd" "$p/root" "$p/exe" "$p"/fd/* '
         r'"$p"/map_files/*; done | xargs stat -L -c "%d %n" 2>/dev/null | awk "\$1 == 1" >/dev/null; '
         r'for p in /proc/[0-9]*; do printf "%s\n" "$p/ns/mnt"; done | xargs stat -L -c "%i %n" 2>/dev/null '
         r'>/dev/null; t1=$(date +%s%N); echo "$(ls -d /proc/[0-9]* | wc -l) $(( (t1 - t0) / 1000000 ))"')
CENSUS = ('echo "self $(stat -L -c %i /proc/self/ns/mnt) pid1 $(stat -L -c %i /proc/1/ns/mnt)"; '
          'stat -L -c %i /proc/[0-9]*/ns/mnt 2>/dev/null | sort | uniq -c')
SCAN = ('t0=$(date +%s%N); for p in /proc/[0-9]*; do stat -L -c %d "$p/cwd" "$p/root" "$p/exe" "$p"/fd/* '
        '"$p"/map_files/* 2>/dev/null | grep -qxF 1; readlink "$p/ns/mnt" >/dev/null; done; t1=$(date +%s%N); '
        'echo "$(ls -d /proc/[0-9]* | wc -l) $(( (t1 - t0) / 1000000 ))"')
try:
    for _ in range(60):
        if bs.get_volume(v.id).status == "available":
            break
        time.sleep(1)
    sid = c.sandbox_create("ubuntu-node-v2")["id"]
    out["attach"] = c.volume_attach(sid, v.id, mount_path="/work")
    res = {"old": [], "new": []}
    for i in range(runs):
        for name, script in (("old", old.VOLUME_UNMOUNT), ("new", core.VOLUME_UNMOUNT)):
            r = c.sandbox_exec(sid, ["sh", "-c", TIMED, "probe", script])
            rc, ms = r["stdout"].split()
            res[name].append((int(rc), int(ms)))
    out["script_ms"] = {k: {"exit": sorted({x[0] for x in v_}), "ms": [x[1] for x in v_],
                            "median": statistics.median(x[1] for x in v_)} for k, v_ in res.items()}
    scans = [c.sandbox_exec(sid, ["sh", "-c", SCAN])["stdout"].split() for _ in range(5)]
    out["scan"] = {"processes": [int(s[0]) for s in scans], "ms": [int(s[1]) for s in scans],
                   "median": statistics.median(int(s[1]) for s in scans)}
    scans = [c.sandbox_exec(sid, ["sh", "-c", BATCH])["stdout"].split() for _ in range(5)]
    out["scan_batched"] = {"processes": [int(s[0]) for s in scans], "ms": [int(s[1]) for s in scans],
                           "median": statistics.median(int(s[1]) for s in scans)}
    out["namespaces"] = c.sandbox_exec(sid, ["sh", "-c", CENSUS])["stdout"].strip()
    c.sandbox_exec(sid, ["sh", "-c", "mountpoint -q /work || mount /dev/vdc /work"])
    out["detach"] = c.volume_detach(sid, v.id)
finally:
    if sid:
        c.sandbox_delete(sid)
    for _ in range(120):
        if bs.get_volume(v.id).status == "available":
            break
        time.sleep(1)
    bs.delete_volume(v.id)
print(json.dumps(out, default=str))
