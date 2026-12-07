#!/usr/bin/env python3
"""Boot test of the docker and desktop-browser templates (templates/), through the API as a project member would, in
the test VM: docs/template-boot-test.md says how to make the templates and what each check shows.

--kind docker: in a sandbox of --template (by default with its egress closed: one rule refusing every connection),
the boot hook's log, dockerd's start time since the VM's boot, Docker's data on the scratch disk's ext4 under an
overlay root, the local image, a container with no network (timed), a container's bridge network, a build and a
compose service with no network, a pull refused (egress closed), stop and start again, memory and disk.

--kind desktop: in a sandbox of --template, the boot hook's log, the desktop's processes (no Firefox before a
password), noVNC's page, VNC on localhost only, a login refused before desktop-password, Firefox's window after it
(timed), a login through noVNC's websocket with one frame saved (tools/rfb_probe.py from the template, run in the
sandbox), a wrong password refused, then port 6080 opening only once the desktop is ready (desktop-stop, then
desktop-start watched every 50 ms), memory.

--boot-hook-only: the template has no warm-up command, so its snapshot is taken as soon as the guest agent answers
and only the boot hook can have started the service: the test first waits (at most 120 s) for the service to answer,
then runs the checks.

Prints one JSON line with every check, timings and `ok`; deletes the sandbox it made (also on failure).
Usage: check_template_boot.py --kind docker|desktop --template <name> [--vcpus 2] [--memory-mb 2048]
       [--egress closed|open] [--boot-hook-only] [--out <dir for the frame>] [--cloud kolla-admin]
"""
from __future__ import annotations

import argparse
import json
import pathlib
import time

import openstack

from sandredu.client import Client

HERE = pathlib.Path(__file__).resolve().parent
PROBE = HERE.parent / "templates" / "desktop-browser" / "tools" / "rfb_probe.py"
X_ENV = "DISPLAY=:1 XAUTHORITY=/home/desktop/.Xauthority"
DENY_ALL_EGRESS = [{"id": "egress-closed", "source": "net", "kind": "egress.connect", "match": {"dst_ip": ".*"},
                    "action": "deny", "message": "egress closed for the boot test"}]

STARTED_AT_BOOT = ("pid=$(pgrep -xo {proc}); [ -n \"$pid\" ] || exit 1; "
                   "echo \"{proc} pid $pid started $(( $(awk '{{print $22}}' /proc/$pid/stat) / $(getconf CLK_TCK) ))"
                   " s after boot; uptime $(cut -d' ' -f1 /proc/uptime) s\"")

# Firefox's browser window (WM_CLASS "Navigator" "firefox") listed in the window tree and viewable (mapped, with its
# window manager frame mapped), timed from now; the tree alone also lists windows that are not on screen.
FIREFOX_VIEWABLE = r"""
X="env DISPLAY=:1 XAUTHORITY=/home/desktop/.Xauthority"
t0=$(date +%s%N); listed=""
for _ in $(seq 1 1200); do
  id=$($X xwininfo -root -tree 2>/dev/null | awk '/\("Navigator" "firefox"\)/ {print $1; exit}')
  if [ -n "$id" ]; then
    [ -n "$listed" ] || listed="listed after $(( ($(date +%s%N) - t0) / 1000000 )) ms"
    if $X xwininfo -id "$id" 2>/dev/null | grep -q 'Map State: IsViewable'; then
      echo "$listed; viewable after $(( ($(date +%s%N) - t0) / 1000000 )) ms"
      $X xwininfo -id "$id" | grep -E 'geometry|Map State'
      exit 0
    fi
  fi
  sleep 0.1
done
echo "${listed:-never listed}; never viewable"; ps -o pid,etimes,rss,args -u desktop | grep -i firefox | head -5
exit 1
"""

# TCP listeners from /proc (the desktop image has no ss): address:port, IPv6 in brackets
LISTENERS = r"""python3 - <<'EOF'
import ipaddress, socket, struct
for path, v6 in (("/proc/net/tcp", False), ("/proc/net/tcp6", True)):
    for line in open(path).readlines()[1:]:
        f = line.split()
        if f[3] != "0A":
            continue
        addr, port = f[1].split(":")
        raw = bytes.fromhex(addr)
        raw = b"".join(struct.pack("<I", w) for w in struct.unpack(">" + "I" * (len(raw) // 4), raw))
        ip = ipaddress.ip_address(raw)
        print(f"[{ip}]:{int(port, 16)}" if v6 else f"{ip}:{int(port, 16)}")
EOF"""

DOCKERFILE = 'FROM local/busybox:latest\nRUN echo built-in-a-sandbox > /built\n'
COMPOSE = 'services:\n  hello:\n    image: local/busybox:latest\n    command: ["echo", "compose-ran"]\n'

# Port 6080 must not accept before the desktop is ready: desktop-stop, desktop-start detached, then poll the port every
# 50 ms; at the first accept, ask the window manager check and the VNC greeting at once.
PORT_WHEN_READY = r"""
desktop-stop || exit 5
# nothing of the old desktop may answer: no process of the user, port 6080 refused
for _ in $(seq 1 100); do
  ! pgrep -u desktop >/dev/null && ! (exec 3<>/dev/tcp/127.0.0.1/6080) 2>/dev/null && break
  sleep 0.1
done
pgrep -u desktop -l && { echo "old desktop processes left"; exit 6; }
(exec 3<>/dev/tcp/127.0.0.1/6080) 2>/dev/null && { echo "port 6080 still answers after desktop-stop"; exit 7; }
echo "after desktop-stop: no desktop process, port 6080 refused"
setsid -f desktop-start >/tmp/desktop-start-again.log 2>&1 </dev/null
t0=$(date +%s%N)
while :; do
  if (exec 3<>/dev/tcp/127.0.0.1/6080) 2>/dev/null; then
    t1=$(date +%s%N)
    wm=$(DISPLAY=:1 XAUTHORITY=/home/desktop/.Xauthority xprop -root _NET_SUPPORTING_WM_CHECK 2>&1)
    vnc=$(timeout 2 bash -c 'exec 3<>/dev/tcp/127.0.0.1/5901; head -c 12 <&3' 2>&1)
    echo "port 6080 accepted $(( (t1 - t0) / 1000000 )) ms after desktop-start"
    echo "window manager then: $wm"
    echo "vnc greeting then: $vnc"
    break
  fi
  [ $(( ($(date +%s%N) - t0) / 1000000000 )) -lt 90 ] || { echo "port 6080 never accepted"; exit 1; }
  sleep 0.05
done
for _ in $(seq 1 900); do grep -q 'desktop-start: ready' /tmp/desktop-start-again.log && break; sleep 0.1; done
tail -2 /tmp/desktop-start-again.log
case $wm in *"window id #"*) ;; *) exit 3 ;; esac
case $vnc in "RFB 003.008"*) ;; *) exit 4 ;; esac
"""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cloud", default="kolla-admin")
    ap.add_argument("--kind", choices=("docker", "desktop"), required=True)
    ap.add_argument("--template", required=True)
    ap.add_argument("--vcpus", type=int, default=2)
    ap.add_argument("--memory-mb", type=int, default=2048)
    ap.add_argument("--egress", choices=("closed", "open"), default=None,
                    help="docker: closed by default (a rule refusing every connection); desktop: open by default")
    ap.add_argument("--boot-hook-only", action="store_true")
    ap.add_argument("--page-cache-ab", action="store_true",
                    help="desktop: time Firefox's largest file read from the snapshot's page cache, disk, page cache")
    ap.add_argument("--out", default=".")
    a = ap.parse_args()
    egress = a.egress or ("closed" if a.kind == "docker" else "open")
    c = Client(openstack.connect(cloud=a.cloud).session)
    checks: dict[str, object] = {}
    times: dict[str, float] = {}
    sid = None

    def run(name: str, command: str, timeout_s: int = 120, expect: str | None = None, exit_code: int | None = 0,
            fail_expected: bool = False) -> dict:
        t0 = time.monotonic()
        r = c.sandbox_exec(sid, ["bash", "-c", command], timeout_ms=timeout_s * 1000)
        times[name] = round(time.monotonic() - t0, 3)
        out = r.get("stdout") or ""
        if fail_expected:
            ok = r.get("exit_code") not in (0, None)
        else:
            ok = (exit_code is None or r.get("exit_code") == exit_code) and (expect is None or expect in out)
        checks[name] = {"ok": ok, "exit_code": r.get("exit_code"), "stdout": out[-600:],
                        "stderr": (r.get("stderr") or "")[-400:]}
        return r

    def wait_ready(command: str, limit_s: float = 120.0) -> None:
        t0 = time.monotonic()
        while True:
            r = c.sandbox_exec(sid, ["bash", "-c", command], timeout_ms=20000)
            if r.get("exit_code") == 0:
                times["ready_after_create"] = round(time.monotonic() - t0, 2)
                checks["ready_by_the_boot_hook"] = {"ok": True, "stdout": (r.get("stdout") or "")[-200:]}
                return
            if time.monotonic() - t0 > limit_s:
                checks["ready_by_the_boot_hook"] = {"ok": False, "stdout": (r.get("stdout") or "")[-200:],
                                                    "stderr": (r.get("stderr") or "")[-300:]}
                return
            time.sleep(0.5)

    metadata = {"rules": DENY_ALL_EGRESS} if egress == "closed" else None
    first_failure = None
    for attempt in (1, 2):
        t0 = time.monotonic()
        try:
            sb = c.sandbox_create(a.template, vcpus=a.vcpus, memory_mb=a.memory_mb, timeout_s=3600,
                                  metadata=metadata, name=f"template-boot-check-{a.kind}")
            break
        except Exception as e:
            # a cold create builds the template's snapshot first; when that takes longer than the create's RPC
            # limit (measured in the nested test VM: the desktop at 2 vCPUs and 2048 MiB), the build still ends
            # and a second create restores from it. Recorded, never hidden.
            if attempt == 2:
                raise
            first_failure = {"after_s": round(time.monotonic() - t0, 2), "error": str(e)[:300]}
            time.sleep(60)
    sid = sb["id"]
    times["create"] = round(time.monotonic() - t0, 2)
    info = {"template": a.template, "kind": a.kind, "egress": egress, "boot_hook_only": a.boot_hook_only,
            "first_create_failed": first_failure,
            "vcpus": sb.get("vcpus"), "memory_mb": sb.get("memory_mb"), "disk_gb": sb.get("disk_gb"),
            "engine": sb.get("engine"), "path": (sb.get("timings") or {}).get("path"),
            "timings": sb.get("timings")}
    try:
        run("guest", "uname -r; findmnt -no FSTYPE /; cat /proc/uptime", expect="overlay")
        if a.kind == "docker":
            if a.boot_hook_only:
                wait_ready("grep -q 'docker-start: ready' /run/sandredu-boot/50-docker.log && "
                           "docker version --format '{{.Server.Version}}'")
            run("boot_hook_log", "cat /run/sandredu-boot/50-docker.log", expect="docker-start: ready")
            run("dockerd_started_at_boot", STARTED_AT_BOOT.format(proc="dockerd"), expect="after boot")
            run("storage", "findmnt -no FSTYPE /; findmnt -no FSTYPE,SOURCE --mountpoint /var/lib/docker; "
                "docker info --format '{{.Driver}} cgroup {{.CgroupDriver}} v{{.CgroupVersion}} Docker "
                "{{.ServerVersion}}'; df -B1M --output=size,avail /var/lib/docker | tail -1",
                expect="overlay2 cgroup")
            st = checks["storage"]["stdout"].splitlines()
            checks["storage"]["ok"] = bool(checks["storage"]["ok"] and len(st) >= 3 and st[0] == "overlay"
                                           and st[1].startswith("ext4"))
            run("local_images", "docker images --format '{{.Repository}}:{{.Tag}} {{.Size}}'",
                expect="local/busybox:latest")
            run("container_no_network", "docker run --rm local/busybox echo hello-from-a-container",
                expect="hello-from-a-container")
            run("container_again", "docker run --rm local/busybox echo again", expect="again")
            run("container_bridge", "docker run --rm local/busybox ip -4 addr show eth0", expect="inet 172.")
            c.sandbox_exec(sid, ["mkdir", "-p", "/tmp/b", "/tmp/c"])
            c.file_put(sid, "/tmp/b/Dockerfile", DOCKERFILE.encode())
            run("build_no_network", "docker build -q -t sandbox-check:1 /tmp/b >/dev/null && "
                "docker run --rm sandbox-check:1 cat /built", expect="built-in-a-sandbox")
            c.file_put(sid, "/tmp/c/compose.yaml", COMPOSE.encode())
            run("compose_no_network", "cd /tmp/c && docker compose run --rm hello; rc=$?; "
                "docker compose down >/dev/null 2>&1; exit $rc", expect="compose-ran")
            if egress == "closed":
                run("egress_closed_pull_refused", "timeout 60 docker pull hello-world", fail_expected=True)
                run("egress_closed_guest_refused", "curl -sS -m 10 -o /dev/null https://archive.ubuntu.com/ubuntu/",
                    fail_expected=True)
            run("stop_and_start_again", "docker-stop && docker-start | tail -1 && "
                "docker run --rm local/busybox echo after-restart", expect="after-restart")
            run("memory_mb_used_total", "free -m | awk '/^Mem:/ {print $3, $2}'")
        else:
            if a.boot_hook_only:
                # the port answers first; the boot's run then warms Firefox's files before it says ready
                wait_ready("curl -fsS -o /dev/null http://127.0.0.1:6080/vnc.html && "
                           "grep -q 'desktop-start: ready' /run/sandredu-boot/50-desktop.log")
            run("boot_hook_log", "cat /run/sandredu-boot/50-desktop.log", expect="desktop-start: ready")
            run("xvnc_started_at_boot", STARTED_AT_BOOT.format(proc="Xtigervnc"), expect="after boot")
            run("processes_before_password",
                "for p in Xtigervnc xfce4-session xfwm4 websockify; do pgrep -u desktop -f \"$p\" >/dev/null "
                "&& echo \"$p running\" || { echo \"$p MISSING\"; exit 1; }; done; "
                "! pgrep -u desktop -f firefox && echo 'no firefox'; test ! -e /home/desktop/.vnc/passwd "
                "&& echo 'no password'", expect="no password")
            run("novnc_page", "curl -fsS -o /dev/null -w '%{http_code}' http://127.0.0.1:6080/vnc.html", expect="200")
            run("listeners", LISTENERS, expect="0.0.0.0:6080")
            ls = checks["listeners"]["stdout"].split()
            checks["listeners"]["ok"] = bool(checks["listeners"]["ok"] and any(x.endswith(":5901") for x in ls)
                                             and all(x in ("127.0.0.1:5901", "[::1]:5901")
                                                     for x in ls if x.endswith(":5901")))
            c.file_put(sid, "/tmp/rfb_probe.py", PROBE.read_bytes(), mode="0755")
            probe = "python3 /tmp/rfb_probe.py --url ws://127.0.0.1:6080/websockify"
            run("login_refused_before_password", f"{probe} --password nopass12", exit_code=2)
            if a.page_cache_ab:
                # Firefox's largest file read three ways: from the guest's page cache as the snapshot holds it (a
                # restored VM faults those pages in from the snapshot's memory file), from its disk after the page
                # cache is dropped, then from the page cache again
                run("page_cache_ab", "f=/usr/lib/firefox/libxul.so; t() { s=$(date +%s%N); cat \"$f\" >/dev/null; "
                    "echo \"$1 $(( ($(date +%s%N) - s) / 1000000 )) ms\"; }; ls -la \"$f\"; cat /proc/loadavg; "
                    "t from_snapshot_page_cache; sync; echo 3 >/proc/sys/vm/drop_caches; t from_disk; "
                    "t from_page_cache", expect="from_page_cache")
            r = run("desktop_password", "desktop-password", expect="")
            password = (r.get("stdout") or "").strip().split()[-1] if r.get("stdout") else ""
            checks["desktop_password"]["stdout"] = f"<a {len(password)}-character password, not kept>"
            # the browser window on screen: listed in the tree AND viewable (the tree also lists windows not mapped)
            run("firefox_window_after_password", FIREFOX_VIEWABLE, timeout_s=150, expect="viewable after")
            time.sleep(3)                                    # let it paint before the frame
            run("login_with_password", f"{probe} --password '{password}' --screenshot /tmp/desktop.png",
                expect="\"auth\": \"ok\"")
            run("firefox_log", "tail -c 1500 /var/log/desktop/firefox.log; dmesg 2>/dev/null | tail -5", exit_code=None)
            try:
                png = c.file_get(sid, "/tmp/desktop.png")
                outp = pathlib.Path(a.out) / f"template_boot_{a.template}.png"
                outp.write_bytes(png)
                checks["frame_saved"] = {"ok": png[:8] == b"\x89PNG\r\n\x1a\n", "bytes": len(png), "path": str(outp)}
            except Exception as e:                                    # the frame is evidence, not a check of its own
                checks["frame_saved"] = {"ok": False, "error": str(e)[:200]}
            run("wrong_password_refused", f"{probe} --password wrong123", exit_code=2)
            run("firefox_as_desktop_user", "ps -o user=,comm= -C firefox-bin,firefox | sort -u", expect="desktop")
            run("port_opens_only_when_ready", PORT_WHEN_READY, timeout_s=150, expect="window manager then")
            run("login_after_restart", f"{probe} --password '{password}'", expect="\"auth\": \"ok\"")
            run("memory_mb_used_total", "free -m | awk '/^Mem:/ {print $3, $2}'")
    finally:
        t0 = time.monotonic()
        try:
            c.sandbox_delete(sid)
        except Exception as e:                                        # report, never hide the checks above
            checks["delete"] = {"ok": False, "error": str(e)[:200]}
        times["delete"] = round(time.monotonic() - t0, 2)
    ok = all(isinstance(v, dict) and v.get("ok") for v in checks.values())
    print(json.dumps({"ok": ok, "info": info, "times": times, "checks": checks,
                      "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}, default=str))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
