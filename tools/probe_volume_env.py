"""By hand, in the test VM (from ~/sandredu-scripts, as volume-checks.sh runs its tools): what the env a sandbox is
created with does to the guest's volume scripts (review of e381d64; the guest agent gives every exec that env). Two
sandboxes: one created with a PATH without the sbin directories (where its commands find blkid, mkfs.ext4 and the
like, with that PATH and with the guest agent's own), attached a blank volume (the mount script needs blkid and
mkfs.ext4); one created with TMPDIR on its volume, with an overlay whose layers are on the volume and a part of the
volume bound at /part, then detached (refused after its unmounts, so the remount needs a directory for the part);
there also the order the guest's kernel lists mounts in when one takes an id freed before. Cases `loader` and
`selfbind` (review of a7bf08c): a sandbox created with LD_LIBRARY_PATH into its volume (a copy of libmount there,
which umount loads when run with that env) and LIBMOUNT_DEBUG, then a plain detach and, if refused, a forced one; and
a volume bound onto itself with an overlay on it, so a detach is refused after its unmounts and the remount must put
back a second mount of the same filesystem at one path. Case `ldenv` (review of 90dd26f): a sandbox created with
LD_DEBUG and LD_DEBUG_OUTPUT into its volume, then a plain detach; case `ldtrace`: one created with
LD_TRACE_LOADED_OBJECTS, then an attach (the scripts must not count as done when they never ran). Prints one JSON line; deletes what it made.
Usage: probe_volume_env.py [template] [cases, comma-separated: path,tmpdir (the default),loader,selfbind,ldenv,
ldtrace]"""
import json
import sys
import time

import openstack
from sandredu.client import APIError, Client

AGENT_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"   # guest/src/main.rs:31
conn = openstack.connect(cloud="kolla-admin")
c, bs = Client(conn.session), conn.block_storage
tpl = sys.argv[1] if len(sys.argv) > 1 else "ubuntu-node-v2"
cases = (sys.argv[2] if len(sys.argv) > 2 else "path,tmpdir").split(",")
out, sids, vids = {}, [], []


def wait(vid, want, limit=120):
    for _ in range(limit):
        if bs.get_volume(vid).status == want:
            return True
        time.sleep(1)
    return False


def call(fn, *a, **kw):
    t0 = time.monotonic()
    try:
        r = {"status": 200, "body": fn(*a, **kw)}
    except APIError as e:
        r = {"status": e.status, "detail": json.dumps(e.body)[:600], "detail_bytes": len(json.dumps(e.body))}
    return {**r, "ms": round((time.monotonic() - t0) * 1000, 1)}


def sh(sid, script, env=None):
    r = c.sandbox_exec(sid, ["sh", "-c", script], env=env)
    return {"exit": r.get("exit_code"), "out": r.get("stdout", "").strip(), "err": r.get("stderr", "").strip()[-300:]}


class Done(Exception):
    """The cases asked for are measured."""


LEFT = ("echo $(ls -d /run/sandredu-volume.* /tmp/sandredu-volume.* /dev/shm/sandredu-volume.* "
        "/dev/sandredu-volume.* 2>/dev/null | wc -l) $(grep -c sandredu-volume /proc/self/mountinfo)")


def loader(vid):
    s = c.sandbox_create(tpl, env={"LD_LIBRARY_PATH": "/work/lib", "LIBMOUNT_DEBUG": "all"})["id"]
    sids.append(s)
    r = {"attach": call(c.volume_attach, s, vid, mount_path="/work")}
    r["libmount"] = sh(s, "mkdir -p /work/lib && cp -L /usr/lib/x86_64-linux-gnu/libmount.so.1 /work/lib/ "
                          "&& ldd /usr/bin/umount | grep -c /work/lib/libmount")
    r["detach"] = call(c.volume_detach, s, vid)
    if r["detach"]["status"] != 200:
        r["forced"] = call(c.volume_detach, s, vid, force=True)
    r["after"] = sh(s, "mountpoint -q /work && echo mounted || echo out")
    r["volume_status"] = bs.get_volume(vid).status
    return r


def selfbind(vid):
    s = c.sandbox_create(tpl)["id"]
    sids.append(s)
    r = {"attach": call(c.volume_attach, s, vid, mount_path="/w")}
    r["setup"] = sh(s, "mount --bind /w /w && mkdir -p /w/lo /w/up /w/wd /m && mount -t overlay overlay "
                       "-o lowerdir=/w/lo,upperdir=/w/up,workdir=/w/wd /m && grep -c ' / /w ' /proc/self/mountinfo")
    r["detach"] = call(c.volume_detach, s, vid)
    r["after"] = sh(s, "grep -c ' / /w ' /proc/self/mountinfo; " + LEFT)
    r["overlay_gone"] = sh(s, "umount /m")
    r["detach_again"] = call(c.volume_detach, s, vid)
    r["volume_status"] = bs.get_volume(vid).status
    return r


def ldenv(vid):
    s = c.sandbox_create(tpl, env={"LD_DEBUG": "files", "LD_DEBUG_OUTPUT": "/work/ld"})["id"]
    sids.append(s)
    r = {"attach": call(c.volume_attach, s, vid, mount_path="/work")}
    r["files_on_volume"] = sh(s, "ls /work | grep -c '^ld\\.' || true")
    r["detach"] = call(c.volume_detach, s, vid)
    if r["detach"]["status"] != 200:
        r["forced"] = call(c.volume_detach, s, vid, force=True)
    r["volume_status"] = bs.get_volume(vid).status
    return r


def ldtrace(vid):
    """A sandbox created with LD_TRACE_LOADED_OBJECTS: an attach (and, if it says attached, a detach); then, from
    another sandbox without it, whether the volume holds a filesystem (blkid) and what the first one's guest has
    mounted at /work cannot be asked (every command there only lists libraries)."""
    s2 = c.sandbox_create(tpl, env={"LD_TRACE_LOADED_OBJECTS": "1"})["id"]
    sids.append(s2)
    r = {"attach": call(c.volume_attach, s2, vid, mount_path="/work")}
    r["probe_cmd"] = sh(s2, "echo the-command-ran")
    if r["attach"]["status"] == 200:
        r["detach"] = call(c.volume_detach, s2, vid)
    r["volume_status"] = bs.get_volume(vid).status
    return r


try:
    for name in cases:
        vids.append(bs.create_volume(size=1, name=f"sandredu-probe-env-{name}").id)
    for vid in vids:
        wait(vid, "available")
    vol = dict(zip(cases, vids))
    for name, fn in (("loader", loader), ("selfbind", selfbind), ("ldenv", ldenv), ("ldtrace", ldtrace)):
        if name in vol:
            out[name] = fn(vol[name])
    if "path" not in vol or "tmpdir" not in vol:
        raise Done
    tools = "for t in blkid mkfs.ext4 blockdev swapoff mount umount mktemp; do command -v $t || echo no-$t; done"
    s = c.sandbox_create(tpl, env={"PATH": "/usr/local/bin:/usr/bin:/bin"})["id"]
    sids.append(s)
    out["path"] = {"tools": sh(s, tools), "tools_agent_path": sh(s, tools, env={"PATH": AGENT_PATH}),
                   "attach": call(c.volume_attach, s, vol["path"], mount_path="/work")}
    s = c.sandbox_create(tpl, env={"TMPDIR": "/work/tmp"})["id"]
    sids.append(s)
    # the guest kernel's mountinfo order: /o3 takes the id /o1 freed (lower than /o2's) and is made after /o2
    out["mountinfo_order"] = sh(s, "mkdir -p /o1 /o2 /o3 && mount -t tmpfs o1 /o1 && mount -t tmpfs o2 /o2 "
                                   "&& umount /o1 && mount -t tmpfs o3 /o3 && grep -E ' /o[123] ' /proc/self/mountinfo "
                                   "| cut -d' ' -f1,5; umount /o2 /o3")
    att = call(c.volume_attach, s, vol["tmpdir"], mount_path="/work")
    ov = sh(s, "cd /work && mkdir -p tmp lo up wd sub /m /part && mount -t overlay overlay -o lowerdir=lo,upperdir=up,"
               "workdir=wd /m && mount --bind /work/sub /part && echo $TMPDIR")
    det = call(c.volume_detach, s, vol["tmpdir"])
    after = sh(s, "mountpoint -q /work && echo work; mountpoint -q /part && echo part; ls -d /run/sandredu-volume.* "
                  "/tmp/sandredu-volume.* /work/tmp/sandredu-volume.* 2>/dev/null | wc -l; "
                  "grep -c sandredu-volume /proc/self/mountinfo || true")
    out["tmpdir"] = {"attach": att, "overlay": ov, "detach": det, "after": after, "overlay_gone": sh(s, "umount /m")}
except Done:
    pass
except Exception as e:  # noqa: BLE001 - what was measured before it is still printed
    out["error"] = f"{type(e).__name__}: {e}"
finally:
    for s in sids:
        try:
            c.sandbox_delete(s)
        except Exception as e:  # noqa: BLE001
            out.setdefault("cleanup", []).append(f"delete {s}: {e}")
    for vid in vids:
        if wait(vid, "available"):
            bs.delete_volume(vid)
        else:
            out.setdefault("cleanup", []).append(f"volume {vid} not available")
print(json.dumps(out, default=str))
