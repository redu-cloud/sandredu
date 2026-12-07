#!/usr/bin/env python3
"""Cinder volumes attached to and detached from running sandboxes, live against a deployed cloud with Cinder
(docs/volumes.md):

1. a sandbox from a warm VM takes a new (blank) volume: formatted, mounted at /work, `in-use` in Cinder, a write
   cache in the guest (`write back`);
2. a detach while the guest uses the volume (one process has its working directory there, another an open file)
   is refused (409) naming both, and leaves the volume mounted and attached;
3. a detach with force kills both (signal 9), unmounts, and the volume is `available` with the sandbox still
   running;
4. the volume, attached to a second running sandbox (at `/data 1`), has the file the first wrote, and is not
   formatted again; that sandbox was created with a PATH without the sbin directories, a TMPDIR on the volume, an
   LD_LIBRARY_PATH into it (with a copy of libmount there, which the sandbox's own umount would load) and
   LIBMOUNT_DEBUG, which its commands get and the volume scripts do not: a detach refused there (an overlay on the
   volume) puts the volume and a part of it bound at /part2 back, and leaves no directory or mount of its own in the
   sandbox;
5. a detach of a volume with a tmpfs mounted on it is refused (409, the tmpfs and its file kept); one whose mount a
   process in another mount namespace has is refused (409) and with force kills it (signal 9); one with a loop
   device over it (read-only: the guest's kernel opens no mounted device for writing) is refused also with force
   (409 naming the loop device), with swap in a file on it (409 naming the file), and with an overlay elsewhere
   whose layers (relative paths) are on it (409, also with force, the volume mounted again, also where it was bound
   onto itself, and the overlay still working); with all of them gone it detaches;
6. a plain detach; an attach of a volume in use elsewhere (409, before Cinder); an attach to a paused sandbox
   (409); one more volume than the slots (409);
7. a sandbox deleted with a volume it got while running lets go of it (`available`), also with swap in a file on
   one volume and a loop device over the other (the swap is turned off and that volume unmounts; the other does
   not, and goes with the VM), and its event log has every attach and detach;
8. how long an attach, a detach and a forced detach took (the API's answer), next to the parts the API reports.

Prints one JSON line with every check and `ok`; deletes the sandboxes and the volumes it made.
Usage: check_volumes_running.py --template ubuntu-node-v2
"""

from __future__ import annotations

import argparse
import json
import os
import time

import openstack

from sandredu.client import APIError, Client

# the second sandbox's env: no sbin directories in PATH, TMPDIR on its volume (at /data 1), and (review of a7bf08c)
# a library path into it, where a copy of libmount kept the volume busy for the guest's own umount, and libmount's
# debug output, which filled a 409's reason
ENV2 = {"PATH": "/usr/local/bin:/usr/bin:/bin", "TMPDIR": "/data 1/tmp", "LD_LIBRARY_PATH": "/data 1/lib",
        "LIBMOUNT_DEBUG": "all"}
# what a remount may leave in a sandbox: its directories and mounts (sandredu-volume.*); prints "0 0" when none
LEFT = ("echo $(ls -d /run/sandredu-volume.* /tmp/sandredu-volume.* /dev/shm/sandredu-volume.* "
        "/dev/sandredu-volume.* 2>/dev/null | wc -l) $(grep -c sandredu-volume /proc/self/mountinfo)")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cloud", default=os.environ.get("OS_CLOUD", "kolla-admin"))
    ap.add_argument("--template", default="ubuntu-node-v2")
    a = ap.parse_args()
    conn = openstack.connect(cloud=a.cloud)
    c = Client(conn.session)
    bs = conn.block_storage
    out: dict = {}
    made: list[str] = []
    vols: list[str] = []

    def status(vid):
        return bs.get_volume(vid).status

    def wait_status(vid, want, limit=90):
        t0 = time.monotonic()
        while time.monotonic() - t0 < limit:
            if status(vid) == want:
                return round(time.monotonic() - t0, 1)
            time.sleep(1)
        return None

    def gone(sid):
        c.sandbox_delete(sid)
        made.remove(sid)
        for _ in range(120):
            try:
                c.sandbox_get(sid)
                time.sleep(0.5)
            except APIError as e:
                if e.status == 404:
                    return

    def timed(fn, *args, **kw):
        t0 = time.monotonic()
        r = fn(*args, **kw)
        return r, round((time.monotonic() - t0) * 1000, 1)

    def sh(sid, script):
        return c.sandbox_exec(sid, ["sh", "-c", script])["stdout"].strip()

    def run(sid, script):
        r = c.sandbox_exec(sid, ["sh", "-c", script])
        return {"exit": r.get("exit_code"), "out": r.get("stdout", "").strip(),
                "err": r.get("stderr", "").strip()[-300:]}

    def refused(fn, *args, **kw):
        try:
            fn(*args, **kw)
            return {"status": 200}
        except APIError as e:
            return {"status": e.status, "detail": json.dumps(e.body)[:400]}

    try:
        for name in ("a", "b", "c"):
            v = bs.create_volume(size=1, name=f"sandredu-check-running-{name}")
            vols.append(v.id)
        for vid in vols:
            wait_status(vid, "available")
        va, vb, vc = vols

        sb1 = c.sandbox_create(a.template)
        made.append(sb1["id"])
        s1 = sb1["id"]
        out["sandbox1_path"] = (sb1.get("timings") or {}).get("path")
        att, ms = timed(c.volume_attach, s1, va, mount_path="/work")
        out["attach"] = {"ms": ms, "volume": att, "cinder": status(va)}
        info = sh(s1, "mount | grep ' /work ' | cut -d' ' -f1,3,5; "
                      "echo kept-$(cat /proc/sys/kernel/random/uuid) > /work/proof.txt; sync; cat /work/proof.txt; "
                      "cat /sys/block/vdc/queue/write_cache").split("\n") + ["", "", ""]
        out["attach"].update({"mount": info[0], "proof": info[1], "write_cache": info[2]})

        # busy: one process with its working directory on the volume, one with a file open there
        cwd = c.exec_start(s1, ["sh", "-c", "cd /work && exec sleep 600"])
        fd = c.exec_start(s1, ["sh", "-c", "exec 3>>/work/held.log; exec sleep 600"])
        time.sleep(1)
        # their pids as the guest reported them (exec_start answers before the command's pid line came)
        pids = [c.exec_get(s1, x["id"]).get("pid") for x in (cwd, fd)]
        busy = refused(c.volume_detach, s1, va)
        out["busy"] = {**busy, "pids": pids, "names_both": all(p and f"{p}(" in busy.get("detail", "") for p in pids),
                       "still_mounted": sh(s1, "mount | grep -c ' /work '"), "cinder": status(va),
                       "listed": [v["status"] for v in c.volume_list(s1)]}
        _, ms = timed(c.volume_detach, s1, va, force=True)
        ends = [c.exec_get(s1, x["id"], wait_ms=5000) for x in (cwd, fd)]
        out["force"] = {"ms": ms, "killed": [(e.get("status"), e.get("signal")) for e in ends],
                        "mounted": sh(s1, "mount | grep -c ' /work ' || true"),
                        "cinder_available_s": wait_status(va, "available"),
                        "sandbox_runs": sh(s1, "echo still-here"), "listed": c.volume_list(s1)}

        # a filesystem mounted on the volume: the detach would take it (and its files) along, so it refuses
        c.volume_attach(s1, vc, mount_path="/scratch")
        sh(s1, "mkdir -p /scratch/cache && mount -t tmpfs tmpfs /scratch/cache && echo x > /scratch/cache/f")
        covered = refused(c.volume_detach, s1, vc, force=True)
        out["covered"] = {**covered, "tmpfs_kept": sh(s1, "cat /scratch/cache/f")}
        sh(s1, "umount /scratch/cache")
        # a copy of the mount in another mount namespace keeps the filesystem in use where an unmount here does not
        # see it: refused without force, killed with it
        ns = c.exec_start(s1, ["unshare", "-m", "--propagation", "private", "sleep", "600"])
        time.sleep(1)
        nsbusy = refused(c.volume_detach, s1, vc)
        out["namespace"] = {**nsbusy, "names_it": str(ns.get("pid")) in nsbusy.get("detail", "")
                            or "another mount namespace" in nsbusy.get("detail", "")}
        _, ms = timed(c.volume_detach, s1, vc, force=True)
        out["namespace"].update({"force_ms": ms, "killed": (c.exec_get(s1, ns["id"], wait_ms=5000).get("signal")),
                                 "cinder_available_s": wait_status(vc, "available")})

        # a device built on the volume, or swap on it, would lose it with nothing else mounted on it: refused naming
        # them, also with force (nothing to kill), and it detaches once they are gone (review of 64c0019)
        dev = c.volume_attach(s1, vc, mount_path="/scratch")["guest_device"]
        # read-only: the guest's kernel refuses to open a mounted device for writing (CONFIG_BLK_DEV_WRITE_MOUNTED is
        # off; the first run at d0df88d: EBUSY). No loop device, no detach: the steps after need the volume attached
        loop = run(s1, f"losetup -r -f --show /dev/{dev}")
        lr = refused(c.volume_detach, s1, vc, force=True) if loop["exit"] == 0 and loop["out"] else {"status": None}
        out["stacked"] = {"loop": loop, "loop_refused": lr, "names_loop": bool(loop["out"]) and loop["out"].rsplit(
            "/", 1)[-1] + ";" in lr.get("detail", ""),
            "loop_gone": run(s1, f"losetup -d {loop['out']}") if loop["out"] else None}
        swap = run(s1, "f=/scratch/swapfile; dd if=/dev/zero of=$f bs=1M count=16 status=none && chmod 600 $f "
                       "&& mkswap $f >/dev/null && swapon $f && grep -c ^$f /proc/swaps")
        sr = refused(c.volume_detach, s1, vc)
        out["stacked"].update({"swap": swap, "swap_refused": sr,
                               "names_swap": "/scratch/swapfile(swap)" in sr.get("detail", ""),
                               "swap_gone": run(s1, "swapoff /scratch/swapfile")})
        # an overlay elsewhere with its layers on the volume, given as relative paths, keeps its filesystem alive after
        # the volume's own unmount: the detach mounts the volume again where it was and answers 409, also with force
        # (review of f5aade0)
        # (and a part of the volume bound elsewhere, which goes back from its own device: review of 3bd4171; and the
        # volume bound onto itself, which the kernel refuses to mount again as a new mount there: review of a7bf08c)
        ov = run(s1, "mkdir -p /scratch/lo /scratch/up /scratch/wd /merged /bindtest && mount --bind /scratch /scratch "
                     "&& cd /scratch && mount -t overlay overlay -o lowerdir=lo,upperdir=up,workdir=wd /merged "
                     "&& echo x > /merged/f && mount --bind /scratch/up /bindtest && cat /scratch/up/f")
        orf = refused(c.volume_detach, s1, vc, force=True)
        out["stacked"].update({"overlay": ov, "overlay_refused": orf,
                               "mounted_again": "it is mounted again at: /scratch /scratch /bindtest" in orf.get(
                                   "detail", ""),
                               "after": run(s1, "mountpoint -q /scratch && cat /scratch/up/f && echo y > /merged/g "
                                                "&& cat /scratch/up/g && mountpoint -q /bindtest && cat /bindtest/g "
                                                "&& grep -c ' /up /bindtest ' /proc/self/mountinfo "
                                                "&& grep -c ' / /scratch ' /proc/self/mountinfo"),
                               # the remount's directory and its mount of the device are gone (review of e381d64)
                               "left": sh(s1, LEFT),
                               "overlay_gone": run(s1, "umount /merged")})
        _, ms = timed(c.volume_detach, s1, vc)
        out["stacked"].update({"detach_ms": ms, "cinder_available_s": wait_status(vc, "available")})

        # created with a PATH without the sbin directories (blkid is in /usr/sbin) and a TMPDIR on the volume: the
        # sandbox's env reaches every exec, and the volume scripts keep their own (review of e381d64)
        sb2 = c.sandbox_create(a.template, env=ENV2)
        made.append(sb2["id"])
        s2 = sb2["id"]
        # a mount path with a space before a digit: mountinfo shows it as `/data\0401`, which the guest's unmount
        # decoded wrongly until the review of d0df88d (the plain detach below then answered 409)
        att2, ms = timed(c.volume_attach, s2, va, mount_path="/data 1")
        out["second"] = {"ms": ms, "volume": att2, "proof": sh(s2, "cat '/data 1/proof.txt'"),
                         "env": sh(s2, 'echo "$PATH $TMPDIR"; command -v blkid || echo no-blkid'),
                         # the sandbox's own umount would load libmount from the volume
                         "libmount": sh(s2, "mkdir -p '/data 1/lib' && cp -L /usr/lib/x86_64-linux-gnu/libmount.so.1 "
                                            "'/data 1/lib/' && ldd /usr/bin/umount | grep -c '/data 1/lib/libmount'")}
        # refused there (an overlay with its layers on the volume) after its unmounts: the volume and a part of it
        # bound at /part2 go back, the part from a mount of its device in a directory of its own, not in TMPDIR
        ov2 = run(s2, "cd '/data 1' && mkdir -p tmp lo up wd sub /m2 /part2 && echo z > sub/z && mount -t overlay "
                      "overlay -o lowerdir=lo,upperdir=up,workdir=wd /m2 && mount --bind '/data 1/sub' /part2 "
                      "&& cat /part2/z")
        r2 = refused(c.volume_detach, s2, va)
        out["second"].update({"overlay": ov2, "refused": r2,
                              "mounted_again": "it is mounted again at: /data 1 /part2" in r2.get("detail", ""),
                              "after": run(s2, "mountpoint -q '/data 1' && cat '/data 1/proof.txt' >/dev/null "
                                               "&& mountpoint -q /part2 && cat /part2/z"),
                              "left": sh(s2, LEFT), "overlay_gone": run(s2, "umount /m2")})
        out["in_use_elsewhere"] = refused(c.volume_attach, s1, va)
        _, ms = timed(c.volume_detach, s2, va)
        out["plain_detach"] = {"ms": ms, "cinder_available_s": wait_status(va, "available")}

        # slots: two volumes, then a third
        a2, b2 = c.volume_attach(s2, va), c.volume_attach(s2, vb)
        out["slots"] = {"first": a2["guest_device"], "second": b2["guest_device"],
                        "third": refused(c.volume_attach, s2, vc)}
        c.sandbox_action(s1, "pause")
        out["paused"] = refused(c.volume_attach, s1, vc)
        c.sandbox_action(s1, "resume")
        # deleted with swap in a file on one volume and a loop device over the other (mkswap, swapon and losetup are
        # in /usr/sbin, which this sandbox's PATH leaves out)
        held = run(s2, f"PATH=/usr/sbin:$PATH; f={a2['mount_path']}/swapfile; dd if=/dev/zero of=$f bs=1M count=16 "
                       "status=none && chmod 600 $f && mkswap $f >/dev/null && swapon $f "
                       f"&& losetup -r -f --show /dev/{b2['guest_device']}")
        gone(s2)
        evs = list(c.sandbox_events_all(s2))
        ev = [e["kind"] for e in evs]
        out["deleted_with_volumes"] = {"held": held,
                                       "events": {k: ev.count(k) for k in ("volume.attached", "volume.detached")},
                                       "unmounted_at_delete": [(e["data"].get("volume_id") == va, e["data"].get(
                                           "unmounted")) for e in evs if e["kind"] == "volume.detached"][-2:],
                                       "a_available_s": wait_status(va, "available"),
                                       "b_available_s": wait_status(vb, "available")}
        gone(s1)
        ev = [e["kind"] for e in c.sandbox_events_all(s1)]
        out["sandbox1_events"] = {k: ev.count(k) for k in ("volume.attached", "volume.detached")}
        out["attachments_left"] = {vid: len(bs.get_volume(vid).attachments or []) for vid in vols}
    except Exception as e:  # noqa: BLE001 - what was measured before it is still printed
        out["error"] = f"{type(e).__name__}: {e}"
    finally:
        for sid in list(made):
            try:
                gone(sid)
            except Exception:  # noqa: BLE001
                pass
        for vid in vols:
            try:
                wait_status(vid, "available", 60)
                bs.delete_volume(vid)
            except Exception as e:  # noqa: BLE001
                out.setdefault("cleanup_error", []).append(f"{type(e).__name__}: {e}")
    at, busy, force = out.get("attach", {}), out.get("busy", {}), out.get("force", {})
    sec, slots = out.get("second", {}), out.get("slots", {})
    dele, stk = out.get("deleted_with_volumes", {}), out.get("stacked", {})
    checks = {
        "warm_sandbox": out.get("sandbox1_path") == "warm",
        "attached": (at.get("volume") or {}).get("formatted") is True and (at.get("volume") or {}).get(
            "guest_device") == "vdc" and at.get("cinder") == "in-use" and at.get("mount", "").startswith(
            "/dev/vdc /work ext4") and at.get("proof", "").startswith("kept-") and at.get("write_cache") == "write back",
        "busy_refused": busy.get("status") == 409 and busy.get("names_both") is True and busy.get(
            "still_mounted") == "1" and busy.get("cinder") == "in-use" and busy.get("listed") == ["attached"],
        "forced": force.get("killed") == [("exited", 9), ("exited", 9)] and force.get("mounted") == "0"
        and force.get("cinder_available_s") is not None and force.get("sandbox_runs") == "still-here"
        and force.get("listed") == [],
        "kept_data": (sec.get("volume") or {}).get("formatted") is False and sec.get("proof") == at.get("proof"),
        "covered_refused": (out.get("covered") or {}).get("status") == 409 and "other filesystems are mounted" in (
            out.get("covered") or {}).get("detail", "") and (out.get("covered") or {}).get("tmpfs_kept") == "x",
        "namespace": (out.get("namespace") or {}).get("status") == 409 and (out.get("namespace") or {}).get(
            "names_it") is True and (out.get("namespace") or {}).get("killed") == 9
        and (out.get("namespace") or {}).get("cinder_available_s") is not None,
        "stacked_refused": stk.get("loop", {}).get("exit") == 0 and (stk.get("loop_refused") or {}).get("status") == 409
        and stk.get("names_loop") is True and (stk.get("loop_gone") or {}).get("exit") == 0
        and (stk.get("swap") or {}).get("out") == "1" and (stk.get("swap_refused") or {}).get("status") == 409
        and stk.get("names_swap") is True and (stk.get("swap_gone") or {}).get("exit") == 0
        and (stk.get("overlay") or {}).get("out") == "x" and (stk.get("overlay_refused") or {}).get("status") == 409
        and stk.get("mounted_again") is True and (stk.get("after") or {}).get("out") == "x\ny\ny\n1\n2"
        and stk.get("left") == "0 0" and (stk.get("overlay_gone") or {}).get("exit") == 0
        and stk.get("cinder_available_s") is not None,
        # the second sandbox's own commands lack blkid, the attach did not; its refused detach put both back
        "own_env": sec.get("env") == f"{ENV2['PATH']} {ENV2['TMPDIR']}\nno-blkid" and sec.get("libmount") == "1"
        and (sec.get("refused") or {}).get("status") == 409 and sec.get("mounted_again") is True
        and (sec.get("after") or {}).get("out") == "z" and sec.get("left") == "0 0"
        and (sec.get("overlay_gone") or {}).get("exit") == 0,
        "in_use_elsewhere_refused": (out.get("in_use_elsewhere") or {}).get("status") == 409,
        "plain_detach": (out.get("plain_detach") or {}).get("cinder_available_s") is not None,
        "slots": slots.get("first") == "vdc" and slots.get("second") == "vdd"
        and (slots.get("third") or {}).get("status") == 409,
        "paused_refused": (out.get("paused") or {}).get("status") == 409,
        "delete_lets_go": dele.get("events") == {"volume.attached": 3, "volume.detached": 3}
        and (dele.get("held") or {}).get("exit") == 0 and sorted(dele.get("unmounted_at_delete") or []) == [
            (False, False), (True, True)]
        and dele.get("a_available_s") is not None and dele.get("b_available_s") is not None,
        "sandbox1_events": out.get("sandbox1_events") == {"volume.attached": 3, "volume.detached": 3},
        "no_attachments_left": set((out.get("attachments_left") or {"x": 1}).values()) == {0},
        "clean": not out.get("error") and not out.get("cleanup_error"),
    }
    out["checks"] = checks
    out["ok"] = all(checks.values())
    print(json.dumps(out, default=str))
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
